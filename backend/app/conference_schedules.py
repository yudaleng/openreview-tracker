"""Shared conference calendars: discovery, conservative parsing and manual overrides."""
from contextlib import redirect_stdout
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from http.client import HTTPSConnection
import ipaddress
import json
import os
import re
import socket
import ssl
import time
from urllib.parse import urljoin, urlparse, quote
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .paper_progress import (LABELS, MONTHS, PROFILES, CalendarHTML, canonical_venue, cached, _attempt, _save, _failed,
                            _millis, event_bounds, invitation_window)

LABELS.update({'submission_start': '论文提交开始', 'abstract_end': '摘要提交截止', 'review_release': '评审结果开放',
               'discussion_start': '评审讨论开始', 'discussion_end': '评审讨论截止', 'meta_review_end': '元评审提交截止',
               'conference_start': '会议开始', 'conference_end': '会议结束'})
KEY_PATTERNS = [
 ('abstract_end', r'abstract.{0,25}(?:deadline|due)|摘要.{0,8}截止'),
 ('response', r'author\s*(?:response|feedback)|rebuttal|作者.{0,5}(?:回复|反馈)|答辩'),
 ('meta_release', r'meta[ -]?reviews?.{0,25}(?:release|notification|available)|元评审.{0,8}(?:公布|发布|开放)'),
 ('review_release', r'(?:reviews?|reviewing results).{0,20}(?:release|available to authors|released to authors)|评审.{0,8}(?:公布|发布|开放)'),
 ('meta_review_end', r'meta[ -]?reviews?.{0,15}(?:due|deadline)|元评审.{0,5}截止'),
 ('decision', r'(?:author|acceptance|paper|final|decision|accept/reject).{0,25}notification|notification.{0,25}(?:accept|reject|decision)|decisions?.{0,15}(?:release|announc|available)|录用.{0,8}(?:通知|公布)|结果公布'),
 ('camera_ready', r'camera[ -]?ready|final(?:\s+paper|\s+version|\s+submission)|终稿.{0,5}(?:截止|提交)'),
 ('review_end', r'(?:reviews?|reviewing).{0,15}(?:due|deadline)|审稿.{0,5}截止'),
 ('discussion', r'(?:reviewer|author|paper)?\s*discussion|讨论'),
 ('submission', r'(?:full\s+)?(?:paper\s+)?submission|(?:full\s+)?papers?.{0,15}(?:due|deadline)|论文.{0,8}(?:提交|截止)|投稿'),
]


def initialize_manual(db):
    db.execute('''CREATE TABLE IF NOT EXISTS conference_schedules (
        venue TEXT PRIMARY KEY, body TEXT NOT NULL, revision INTEGER NOT NULL, updated_at REAL NOT NULL)''')
    db.commit()


def manual_config(db, venue):
    default = {'source_url': '', 'events': [], 'hidden_keys': [], 'revision': 0, 'updated_at': None}
    if db is None: return default
    try:
        row = db.execute('SELECT body,revision,updated_at FROM conference_schedules WHERE venue=?', (canonical_venue(venue),)).fetchone()
        return {**default, **json.loads(row[0]), 'revision': row[1], 'updated_at': row[2]} if row else default
    except Exception:
        return default


def normalized_url(value):
    value = str(value or '').strip()
    if not value: return ''
    if len(value) > 1500 or any(ord(c) < 32 for c in value): raise ValueError('来源链接格式不正确。')
    try:
        parsed = urlparse(value)
        if parsed.scheme not in {'http', 'https'} or not parsed.hostname or parsed.username or parsed.password or parsed.port not in {None, 80, 443}:
            raise ValueError()
        host = parsed.hostname.encode('idna').decode('ascii').lower()
        if host == 'localhost' or host.endswith(('.localhost', '.local', '.internal')): raise ValueError()
        try:
            if not ipaddress.ip_address(host).is_global: raise ValueError()
        except ValueError:
            # A non-IP hostname must still be valid, and is resolved/checked at connection time.
            if re.fullmatch(r'[0-9a-fA-F:.]+', host) or not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', host): raise ValueError()
        return parsed._replace(scheme='https', netloc=('['+host+']') if ':' in host else host, fragment='').geturl()
    except (ValueError, UnicodeError):
        raise ValueError('请填写可公开访问的会议网站 HTTPS 链接。') from None


def _public_socket(host, port, timeout):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
        raise ValueError('来源地址不能指向本机、内网或保留地址。')
    # Connect to the exact validated address: no DNS re-resolution or environment proxy.
    last = None
    for family, kind, protocol, _, address in addresses:
        connection = socket.socket(family, kind, protocol); connection.settimeout(timeout)
        try:
            connection.connect(address); return connection
        except OSError as exc:
            last = exc; connection.close()
    raise OSError('Calendar source connection failed') from last


class PublicConnection(HTTPSConnection):
    def connect(self):
        self.sock = _public_socket(self.host, self.port, self.timeout)
        try: self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)
        except Exception:
            self.sock.close(); raise


class PublicHTTPS(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(PublicConnection, request, context=ssl.create_default_context())


class PublicRedirect(HTTPRedirectHandler):
    max_redirections = 3
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, normalized_url(newurl))


def fetch_page(url):
    url = normalized_url(url)
    opener = build_opener(ProxyHandler({}), PublicHTTPS(), PublicRedirect())
    with opener.open(Request(url, headers={'User-Agent': 'OpenReviewTracker/1.0', 'Accept': 'text/html,application/xhtml+xml'}), timeout=8) as response:
        if response.headers.get_content_type() not in {'text/html', 'application/xhtml+xml'}:
            raise ValueError('来源不是可识别的网页。')
        raw = response.read(2_000_001)
        if len(raw) > 2_000_000: raise ValueError('日程页面过大。')
        return raw.decode(response.headers.get_content_charset() or 'utf-8', errors='replace'), normalized_url(response.url)


class ScheduleHTML(CalendarHTML):
    def __init__(self):
        super().__init__(); self.links = []; self.anchor = None; self.heading = None; self.titles = []; self.scripts = []; self.ld = None
        self.blocks=[];self.block_stack=[]
    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'a' and not self.skip: self.anchor = [attrs.get('href', ''), []]
        if tag in {'title', 'h1'} and not self.skip: self.heading = []
        if tag == 'script' and attrs.get('type', '').lower() == 'application/ld+json': self.ld = []
        if not self.skip and tag in {'p','li','tr','div'}: self.block_stack.append((tag,[]))
        super().handle_starttag(tag, list(attrs.items()))
    def handle_endtag(self, tag):
        if not self.skip and tag in {'p','li','tr','div'}:
            index=next((i for i in range(len(self.block_stack)-1,-1,-1) if self.block_stack[i][0]==tag),None)
            if index is not None:
                self.blocks += [' '.join(' '.join(parts).split()) for _,parts in self.block_stack[index:]]
                self.block_stack=self.block_stack[:index]
        if tag == 'a' and self.anchor:
            self.links.append((self.anchor[0], ' '.join(self.anchor[1]))); self.anchor = None
        if tag in {'title', 'h1'} and self.heading is not None:
            self.titles.append(' '.join(self.heading)); self.heading = None
        if tag == 'script' and self.ld is not None:
            self.scripts.append(''.join(self.ld)); self.ld = None
        super().handle_endtag(tag)
    def handle_data(self, data):
        if self.ld is not None: self.ld.append(data)
        if not self.skip:
            for _,parts in self.block_stack: parts.append(data)
            if self.anchor: self.anchor[1].append(data)
            if self.heading is not None: self.heading.append(data)
        super().handle_data(data)


DATE_PATTERN = re.compile(
    r'(?P<iso>20\d{2}-\d{1,2}-\d{1,2})(?:[T ](?P<hour>\d{1,2}):(?P<minute>\d{2})(?::\d{2})?(?P<offset>Z|[+-]\d{2}:?\d{2})?)?'
    r'|(?P<month>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:\s*[-–—]\s*(?:(?P<endmonth>[A-Za-z]{3,9})\.?\s+)?(?P<endday>\d{1,2})(?:st|nd|rd|th)?)?\s*,?\s*(?P<year>20\d{2})'
    r'|(?P<dayfirst>\d{1,2})\s+(?P<monthlast>[A-Za-z]{3,9})\.?\s*,?\s*(?P<yearlast>20\d{2})'
    r'|(?P<cyear>20\d{2})年\s*(?P<cmonth>\d{1,2})月\s*(?P<cday>\d{1,2})日?', re.I)


def _month(value):
    return next((number for name, number in MONTHS.items() if name.startswith(value.lower())), None)


def date_values(text, default_timezone=None):
    values = []
    matches=list(DATE_PATTERN.finditer(text))
    for index,match in enumerate(matches):
        parts = match.groupdict()
        fragment=text[match.start():matches[index+1].start() if index+1<len(matches) else len(text)]
        zone_context=(text[:match.start()] if index==0 else '')+fragment
        try:
            if parts['iso']:
                date = datetime.strptime(parts['iso'], '%Y-%m-%d').date().isoformat(); dates = [date]
            elif parts['cyear']:
                dates = [datetime(int(parts['cyear']),int(parts['cmonth']),int(parts['cday'])).date().isoformat()]
            elif parts['dayfirst']:
                dates = [datetime(int(parts['yearlast']),_month(parts['monthlast']),int(parts['dayfirst'])).date().isoformat()]
            else:
                year, month = int(parts['year']), _month(parts['month'])
                dates = [datetime(year, month, int(parts['day'])).date().isoformat()]
                if parts['endday']:
                    endmonth = _month(parts['endmonth']) if parts['endmonth'] else month
                    dates.append(datetime(year + int(endmonth < month), endmonth, int(parts['endday'])).date().isoformat())
            local_zone = 'AoE' if re.search(r'\bAoE\b|anywhere on earth|UTC\s*[-−]\s*12', zone_context, re.I) else default_timezone
            offset_match = re.search(r'(?:UTC|GMT)\s*([+−-]\d{1,2})(?::?(\d{2}))?', zone_context, re.I)
            if offset_match and not (local_zone == 'AoE' and offset_match[1].replace('−','-') == '-12' and not offset_match[2]):
                local_zone = 'UTC' + offset_match[1].replace('−','-') + ':' + (offset_match[2] or '00')
            if re.search(r'\bUTC\b|\bGMT\b', zone_context) and not offset_match: local_zone = 'UTC'
            time_match = re.search(r'(?<!\d)(\d{1,2}):(\d{2})\s*(AM|PM)?', fragment, re.I)
            clock = None
            if time_match and len(dates) == 1:
                hour, minute = int(time_match[1]), int(time_match[2]); meridiem = (time_match[3] or '').upper()
                if meridiem: hour = hour % 12 + (12 if meridiem=='PM' else 0)
                clock = f'{hour:02d}:{minute:02d}'
            if parts.get('offset'):
                value = parts['offset']; local_zone = 'UTC' if value.upper() == 'Z' else 'UTC'+value
            for date in dates:
                event = {'date': date, 'precision': 'date', 'timezone': local_zone}
                if clock and local_zone:
                    event.update(precision='timestamp', at=local_timestamp(date, clock, local_zone), time=clock)
                values.append(event)
        except (ValueError,TypeError,KeyError):
            continue
    return values


def local_timestamp(date, clock, zone):
    local = datetime.fromisoformat(date+'T'+clock)
    if zone == 'AoE': tz = timezone(timedelta(hours=-12))
    elif zone == 'UTC': tz = timezone.utc
    elif re.fullmatch(r'UTC[+-]\d{1,2}:?\d{2}', zone):
        match = re.fullmatch(r'UTC([+-])(\d{1,2}):?(\d{2})',zone)
        tz = timezone((1 if match[1]=='+' else -1)*timedelta(hours=int(match[2]),minutes=int(match[3])))
    else:
        try: tz = ZoneInfo(zone)
        except (ZoneInfoNotFoundError, ValueError): raise ValueError('无法识别该时区。') from None
        if local.replace(tzinfo=tz,fold=0).utcoffset() != local.replace(tzinfo=tz,fold=1).utcoffset():
            raise ValueError('该当地时间处于夏令时切换，请使用 UTC 时间填写。')
    aware = local.replace(tzinfo=tz)
    if aware.astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None) != local:
        raise ValueError('该当地时间不存在，请核对日期和时区。')
    return aware.timestamp()


def classify(text, dates):
    for key, pattern in KEY_PATTERNS:
        if not re.search(pattern,text,re.I): continue
        if key in {'response','discussion','submission'}:
            if len(dates)>1: return [(key+'_start',dates[0]),(key+'_end',dates[-1])]
            start = re.search(r'\b(?:opens?|starts?|begins?)\b|开始|开放',text,re.I)
            # A lone date labelled only "response" could be an opening or a deadline.
            end = re.search(r'\b(?:ends?|closes?|deadline|due)\b|截止|结束',text,re.I)
            if not start and not end and key in {'response','discussion'}: return []
            return [(key+('_start' if start and not end else '_end'), dates[0])]
        return [(key,dates[-1])]
    return []


def parse_generic(venue, html, url):
    parser=ScheduleHTML();parser.feed(html)
    year = re.search(r'(?:^|/)(20\d{2})(?:/|$)',venue)
    title_years = set(re.findall(r'\b20\d{2}\b',' '.join(parser.titles)))
    if year and title_years and year[1] not in title_years:
        raise ValueError('网页年份与会议年份不同，请提供本年度日程链接。')
    lines=parser.lines; global_zone=None
    if any(re.search(r'(?:all|所有).{0,50}(?:deadlines?|截止).{0,80}(?:AoE|anywhere on earth|UTC\s*[-−]\s*12)',line,re.I) for line in lines): global_zone='AoE'
    candidates=[]
    def consume(text):
        if len(text)>700: return
        dates=date_values(text,global_zone)
        if not dates: return
        for key,date in classify(text,dates):
            candidates.append({**date,'key':key,'label':LABELS[key],'source':'official','source_url':url})
    # Pair labels and dates inside the same HTML block. Neighboring calendar rows
    # are deliberately never paired: the previous date belongs to another phase.
    for line in lines: consume(line)
    for block in parser.blocks:
        kinds={key for key,pattern in KEY_PATTERNS if re.search(pattern,block,re.I)}
        if len(kinds-{'submission'})<=1: consume(block)
    for row in parser.rows:
        if len(row)<=4: consume(' '.join(row))
    def walk(value):
        if isinstance(value,list):
            for item in value: walk(item)
        elif isinstance(value,dict):
            name=str(value.get('name') or '')
            for field,suffix in [('startDate',' begins'),('endDate',' deadline')]:
                if name and isinstance(value.get(field),str): consume(name+suffix+' '+value[field])
            for key in ('@graph','subEvent','subEvents'): walk(value.get(key))
    for script in parser.scripts:
        try: walk(json.loads(script))
        except (ValueError,TypeError): pass
    return {'venue_id':venue,'events':select_unambiguous(candidates)[0], 'conflicts':select_unambiguous(candidates)[1],
            'source_url':url,'links':parser.links,'title':' '.join(parser.titles)[:200]}


def select_unambiguous(events):
    grouped={}
    for event in events:
        signature=(event['precision'],event.get('at') if event['precision']=='timestamp' else event['date'])
        grouped.setdefault(event['key'],{})[signature]=event
    chosen,conflicts=[],[]
    for key,values in grouped.items():
        if len(values)==1: chosen.append(next(iter(values.values())))
        else: conflicts.append({'key':key,'label':LABELS.get(key,key),'candidates':list(values.values())})
    return chosen,conflicts


def group_events(group, venue):
    raw=group.to_json() if hasattr(group,'to_json') else group
    content=raw.get('content') or {}
    def value(key):
        result=content.get(key);return result.get('value') if isinstance(result,dict) and 'value' in result else result
    source='https://openreview.net/group?id='+quote(venue,safe='')
    events=[]
    # Generic public "date" metadata and explicitly named release-date fields.
    if isinstance(value('date'),str):
        segments=re.split(r',\s*(?=[A-Za-z][A-Za-z _-]{2,45}:)',value('date'))
        html=''.join('<p>'+__import__('html').escape(segment)+'</p>' for segment in segments)
        events += [{**e,'source':'openreview'} for e in parse_generic(venue,html,source)['events']]
    for key in content:
        normalized=key.lower().replace('_',' ')
        val=value(key)
        if ('date' in normalized or 'deadline' in normalized) and isinstance(val,(str,int,float)):
            dates=date_values(str(val)) if isinstance(val,str) else []
            number=_millis(val)
            if number: dates=[{'precision':'timestamp','at':number,'date':datetime.fromtimestamp(number,timezone.utc).date().isoformat(),'timezone':'UTC'}]
            for event_key,date in classify(normalized,dates) if dates else []:
                events.append({**date,'key':event_key,'label':LABELS[event_key],'source':'openreview','source_url':source})
    return events,str(value('website') or ''),str(value('title') or venue)


def automatic_schedule(venue, client, source_url=''):
    from .paper_progress import fetch_official
    events, website, title, notices=[], '', venue, []
    try:
        group=client.get_group(venue)
        events,website,title=group_events(group,venue)
    except Exception: notices.append('会议元数据暂不可读')
    configured=normalized_url(source_url)
    try: discovered=normalized_url(website)
    except ValueError:
        discovered='';notices.append('会议官网链接不可用，可手动指定日程来源')
    url=configured or (PROFILES[venue]['url'] if venue in PROFILES else discovered)
    pages=[]; conflicts=[]
    if url:
        try:
            if venue in PROFILES and not configured:
                try:
                    result=fetch_official(venue);pages=[url]; result['conflicts']=[]
                except Exception:
                    html,url=fetch_page(url);result=parse_generic(venue,html,url);pages=[url]
            else:
                html,url=fetch_page(url);result=parse_generic(venue,html,url);pages=[url]
            web_events=result['events'];conflicts=result.get('conflicts',[])
            if not web_events or not any(e['key'] in {'decision','response_start','review_release','meta_release'} for e in web_events):
                for href,label in result.get('links',[]):
                    if len(pages)>=3: break
                    if not re.search(r'important\s+dates|dates\s*(?:and|&)?\s*deadlines|call\s+for\s+papers|日程|重要日期|投稿须知',label,re.I): continue
                    try: target=normalized_url(urljoin(url,href))
                    except ValueError: continue
                    if not target or target in pages: continue
                    try:
                        html,target=fetch_page(target);parsed=parse_generic(venue,html,target);pages.append(target)
                        web_events+=parsed['events'];conflicts+=parsed.get('conflicts',[])
                    except Exception: continue
            # Public calendar dates take priority over generic venue metadata, per-paper windows are merged later.
            web_keys={e['key'] for e in web_events} | {c['key'] for c in conflicts}
            events=[e for e in events if e['key'] not in web_keys]+web_events
        except Exception:
            if not events: raise
            notices.append('官网暂不可用或无法识别，当前保留 OpenReview 中的日期')
    events,more=select_unambiguous(events);conflicts+=more
    conflict_keys={c['key'] for c in conflicts}
    events=[e for e in events if e['key'] not in conflict_keys]
    return {'venue_id':venue,'events':events,'conflicts':conflicts,'source_url':url,'discovered_url':website,
            'title':title,'pages':pages,'notices':notices,'method':'automatic'}


def refresh_shared(db,venue,client,force=False,now=None,*,paper_pid=None,fetch_gen=None,lifecycle_id=None):
    now=time.time() if now is None else now;venue=canonical_venue(venue)
    if not venue: return
    if force:
        with db: db.execute("UPDATE progress_cache SET next_try=0 WHERE kind='venue' AND key=?",(venue,))
    claim_token = _attempt(db,'venue',venue,now,21600,paper_pid=paper_pid,fetch_gen=fetch_gen,lifecycle_id=lifecycle_id)
    if not claim_token: return
    try:
        config=manual_config(db,venue)
        with open(os.devnull,'w') as quiet,redirect_stdout(quiet): data=automatic_schedule(venue,client,config['source_url'])
        if manual_config(db,venue)['source_url'] != config['source_url']:
            if paper_pid is not None:
                from .paper_progress import _is_paper_gen_current, _release_stale_venue_claim
                db.execute("BEGIN IMMEDIATE")
                try:
                    if _is_paper_gen_current(db, paper_pid, fetch_gen, lifecycle_id):
                        db.execute("UPDATE progress_cache SET next_try=0, claim_token='', prev_next_try=0 WHERE kind='venue' AND key=?", (venue,))
                    else:
                        _release_stale_venue_claim(db, venue, claim_token)
                    db.commit()
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise
            else:
                with db: db.execute("UPDATE progress_cache SET next_try=0 WHERE kind='venue' AND key=?",(venue,))
            return None
        if not _save(db,'venue',venue,data,now,21600,paper_pid=paper_pid,fetch_gen=fetch_gen,lifecycle_id=lifecycle_id,claim_token=claim_token):
            return None
        return data
    except Exception:
        _failed(db,'venue',venue,now,paper_pid=paper_pid,fetch_gen=fetch_gen,lifecycle_id=lifecycle_id,claim_token=claim_token)
        raise RuntimeError('暂时无法获取日程。可检查官方链接，或直接手动补充。') from None


def merge_events(automatic,config):
    hidden=set(config.get('hidden_keys',[]));manual={e['key']:e for e in config.get('events',[])}
    original={e['key']:e for e in automatic}
    result=[e for e in automatic if e['key'] not in hidden and e['key'] not in manual]
    for event in manual.values():
        merged={**event,'source':'manual'}
        if event['key'] in original: merged['automatic_value']=original[event['key']]
        result.append(merged)
    return sorted(result,key=lambda e:(event_bounds(e)[0],e['key']))


def validate_config(payload):
    source=normalized_url(payload.get('source_url',''))
    hidden=payload.get('hidden_keys',[])
    if len(hidden)>100 or any(not isinstance(k,str) or len(k)>100 for k in hidden): raise ValueError('隐藏节点列表不正确。')
    events=[];keys=set()
    for raw in payload.get('events',[]):
        key=raw.get('key','')
        if key not in LABELS and not re.fullmatch(r'custom-[A-Za-z0-9-]{1,64}',key): raise ValueError('请选择有效的阶段类型。')
        if key in keys: raise ValueError('同一阶段只能保留一个手动日期。')
        keys.add(key)
        label=str(raw.get('label') or LABELS.get(key,'')).strip()
        if not label or len(label)>100: raise ValueError('请填写不超过 100 字的节点名称。')
        date=str(raw.get('date',''));clock=str(raw.get('time') or '');zone=str(raw.get('timezone') or '')
        try:
            if not re.fullmatch(r'20\d{2}-\d{2}-\d{2}',date): raise ValueError()
            datetime.strptime(date,'%Y-%m-%d')
        except ValueError: raise ValueError('请填写有效日期（2000—2099 年）。') from None
        if len(zone)>60: raise ValueError('时区格式不正确。')
        event={'key':key,'label':label,'date':date,'time':clock,'timezone':zone or None,'precision':'date','source':'manual',
               'source_url':normalized_url(raw.get('source_url') or ''),'announcement':bool(raw.get('announcement',False))}
        if clock:
            if not re.fullmatch(r'\d{2}:\d{2}',clock) or not zone: raise ValueError('填写具体时间时，请同时指定时区。')
            event.update(precision='timestamp',at=local_timestamp(date,clock,zone))
        elif zone:
            local_timestamp(date,'12:00',zone)  # Validate date-only time zones too.
        events.append(event)
    if len(events)>50: raise ValueError('每个会议最多保存 50 个手动节点。')
    by_key={e['key']:e for e in events}
    for start,end in [('response_start','response_end'),('submission_start','submission_end'),('discussion_start','discussion_end'),('conference_start','conference_end')]:
        if start in by_key and end in by_key and event_bounds(by_key[start])[0]>event_bounds(by_key[end])[1]:
            raise ValueError('阶段开始日期不能晚于结束日期。')
    return {'source_url':source,'events':events,'hidden_keys':list(dict.fromkeys(hidden))}


def save_config(db,venue,payload,revision,now=None):
    config=validate_config(payload);venue=canonical_venue(venue);now=time.time() if now is None else now
    initialize_manual(db)
    with db:
        if revision==0:
            cursor=db.execute('INSERT OR IGNORE INTO conference_schedules VALUES (?,?,1,?)',(venue,json.dumps(config,ensure_ascii=False),now))
        else:
            cursor=db.execute('UPDATE conference_schedules SET body=?,revision=revision+1,updated_at=? WHERE venue=? AND revision=?',
                              (json.dumps(config,ensure_ascii=False),now,venue,revision))
        if cursor.rowcount!=1: raise ValueError('日程已在其他页面修改，请刷新后再保存。')
        db.execute("UPDATE progress_cache SET next_try=0 WHERE kind='venue' AND key=?",(venue,))
    return manual_config(db,venue)
