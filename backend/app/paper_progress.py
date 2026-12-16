"""Read-only workflow windows and source-linked official venue calendars.

Kept outside paper snapshots: refreshing a calendar must not create review alerts.
"""
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import math
import os
import re
import secrets
import sqlite3
import time
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen, HTTPRedirectHandler, build_opener
from zoneinfo import ZoneInfo

from .paper_details import content_value, note_kind
from .paper_probe import metadata_from_note

MONTHS = {name.lower(): i for i, name in enumerate(('January', 'February', 'March', 'April', 'May', 'June',
          'July', 'August', 'September', 'October', 'November', 'December'), 1)}
AAAI = 'https://aaai.org/conference/aaai/aaai-27/'
PROFILES = {
    'AAAI.org/2027/Conference': {'url': AAAI + 'main-technical-track-call/', 'type': 'aaai', 'year': 2026},
    'AAAI.org/2027/Artificial_Intelligence_for_Social_Impact_Track': {'url': AAAI + 'aisi-call/', 'type': 'aaai', 'year': 2026},
    'aclweb.org/ACL/ARR/2026/October': {'url': 'https://aclrollingreview.org/dates', 'type': 'arr', 'cycle': 'October 2026', 'year': 2026},
}
LABELS = {'submission_end': '论文提交截止', 'review_end': '审稿提交截止', 'response_start': '作者回复开始',
          'response_end': '作者回复截止', 'decision': '录用结果公布', 'meta_release': '元评审公布',
          'camera_ready': '终稿提交截止', 'cycle_end': '评审周期结束'}
ANNOUNCEMENTS = {'response_start', 'decision', 'meta_release', 'review_release'}


def canonical_venue(value):
    # Submission venue labels are not the venue group ID used by calendars/invitations.
    return re.sub(r'/(?:Submission|Blind_Submission)$', '', str(value or '').rstrip('/'))


def _ensure_progress_cache_columns(db):
    cols = {row[1] for row in db.execute('PRAGMA table_info(progress_cache)').fetchall()}
    for col, ddl in (
        ('claim_token', "ALTER TABLE progress_cache ADD COLUMN claim_token TEXT NOT NULL DEFAULT ''"),
        ('prev_next_try', 'ALTER TABLE progress_cache ADD COLUMN prev_next_try REAL NOT NULL DEFAULT 0'),
    ):
        if col not in cols:
            try:
                db.execute(ddl)
            except sqlite3.OperationalError as exc:
                if 'duplicate column' not in str(exc).lower():
                    raise


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS progress_cache (
        kind TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL DEFAULT '{}',
        checked_at REAL NOT NULL DEFAULT 0, next_try REAL NOT NULL DEFAULT 0,
        failed INTEGER NOT NULL DEFAULT 0,
        claim_token TEXT NOT NULL DEFAULT '',
        prev_next_try REAL NOT NULL DEFAULT 0,
        PRIMARY KEY(kind,key))''')
    _ensure_progress_cache_columns(db)
    db.commit()
    from .conference_schedules import initialize_manual
    initialize_manual(db)


def cached(db, kind, key):
    if db is None:
        return None
    try:
        row = db.execute('SELECT body,checked_at,next_try,failed FROM progress_cache WHERE kind=? AND key=?', (kind, key)).fetchone()
        return {'data': json.loads(row[0]), 'checked_at': row[1], 'next_try': row[2], 'failed': bool(row[3])} if row else None
    except Exception:
        return None


def _is_paper_gen_current(db, pid, fetch_gen, lifecycle_id=None) -> bool:
    if pid is None or db is None:
        return True
    from .feishu_worker import is_fetch_generation_current
    return is_fetch_generation_current(db, pid, fetch_gen, expected_lifecycle_id=lifecycle_id)


def _release_stale_venue_claim(db, key, claim_token):
    """Restore previous venue cooldown (or remove brand-new empty placeholder) when our claim cancels."""
    if claim_token:
        db.execute(
            "DELETE FROM progress_cache WHERE kind='venue' AND key=? AND claim_token=? AND checked_at=0",
            (key, claim_token),
        )
        db.execute(
            "UPDATE progress_cache SET next_try=prev_next_try, claim_token='', prev_next_try=0 "
            "WHERE kind='venue' AND key=? AND claim_token=?",
            (key, claim_token),
        )
    else:
        db.execute("DELETE FROM progress_cache WHERE kind='venue' AND key=? AND checked_at=0", (key,))


def _attempt(db, kind, key, now, ttl, *, paper_pid=None, fetch_gen=None, lifecycle_id=None):
    row = cached(db, kind, key)
    if row and row['next_try'] > now:
        return ''
    # Persist the cooldown before network access, including when the worker times out.
    if paper_pid is not None:
        started_tx = False
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
            started_tx = True
        try:
            _ensure_progress_cache_columns(db)
            if not _is_paper_gen_current(db, paper_pid, fetch_gen, lifecycle_id):
                if started_tx:
                    db.commit()
                return ''
            existing = db.execute(
                'SELECT next_try FROM progress_cache WHERE kind=? AND key=?',
                (kind, key),
            ).fetchone()
            if existing and float(existing[0] or 0) > now:
                if started_tx:
                    db.commit()
                return ''
            token = secrets.token_hex(12)
            if existing is not None:
                prev_next_try = float(existing[0] or 0)
                db.execute(
                    'UPDATE progress_cache SET next_try=?, claim_token=?, prev_next_try=? WHERE kind=? AND key=?',
                    (now + ttl, token, prev_next_try, kind, key),
                )
            else:
                db.execute(
                    'INSERT INTO progress_cache(kind,key,next_try,claim_token,prev_next_try) VALUES (?,?,?,?,0)',
                    (kind, key, now + ttl, token),
                )
            if started_tx:
                db.commit()
            return token
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise
    token = secrets.token_hex(12)
    with db:
        _ensure_progress_cache_columns(db)
        db.execute(
            "INSERT INTO progress_cache(kind,key,next_try,claim_token,prev_next_try) VALUES (?,?,?,?,0) "
            "ON CONFLICT(kind,key) DO UPDATE SET next_try=excluded.next_try, claim_token='', prev_next_try=0",
            (kind, key, now + ttl, ''),
        )
    return token


def _save(db, kind, key, data, now, ttl, *, paper_pid=None, fetch_gen=None, lifecycle_id=None, claim_token=None):
    if paper_pid is not None:
        started_tx = False
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
            started_tx = True
        try:
            _ensure_progress_cache_columns(db)
            if not _is_paper_gen_current(db, paper_pid, fetch_gen, lifecycle_id):
                if kind == 'venue':
                    _release_stale_venue_claim(db, key, claim_token)
                if started_tx:
                    db.commit()
                return False
            db.execute(
                "INSERT OR REPLACE INTO progress_cache(kind,key,body,checked_at,next_try,failed,claim_token,prev_next_try) "
                "VALUES (?,?,?,?,?,0,'',0)",
                (kind, key, json.dumps(data, ensure_ascii=False), now, now + ttl),
            )
            if started_tx:
                db.commit()
            return True
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise
    with db:
        _ensure_progress_cache_columns(db)
        db.execute(
            "INSERT OR REPLACE INTO progress_cache(kind,key,body,checked_at,next_try,failed,claim_token,prev_next_try) "
            "VALUES (?,?,?,?,?,0,'',0)",
            (kind, key, json.dumps(data, ensure_ascii=False), now, now + ttl),
        )
    return True


def _failed(db, kind, key, now, *, paper_pid=None, fetch_gen=None, lifecycle_id=None, claim_token=None):
    if paper_pid is not None:
        started_tx = False
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
            started_tx = True
        try:
            _ensure_progress_cache_columns(db)
            if not _is_paper_gen_current(db, paper_pid, fetch_gen, lifecycle_id):
                if kind == 'venue':
                    _release_stale_venue_claim(db, key, claim_token)
                if started_tx:
                    db.commit()
                return
            db.execute(
                "UPDATE progress_cache SET failed=1,next_try=?,claim_token='',prev_next_try=0 WHERE kind=? AND key=?",
                (now + 900, kind, key),
            )
            if started_tx:
                db.commit()
            return
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise
    with db:
        _ensure_progress_cache_columns(db)
        db.execute(
            "UPDATE progress_cache SET failed=1,next_try=?,claim_token='',prev_next_try=0 WHERE kind=? AND key=?",
            (now + 900, kind, key),
        )


class CalendarHTML(HTMLParser):
    """Ignore obsolete struck-through dates and retain table cell boundaries."""
    def __init__(self):
        super().__init__()
        self.parts, self.rows, self.row, self.cell = [], [], None, None
        self.skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script', 'style', 'del', 's'}:
            self.skip += 1
        if self.skip:
            return
        self.parts.append('\n' if tag in {'li', 'p', 'div', 'tr', 'td', 'th', 'h1', 'h2', 'h3', 'br'} else ' ')
        if tag == 'tr': self.row = []
        if tag in {'td', 'th'}: self.cell = []

    def handle_endtag(self, tag):
        if tag in {'script', 'style', 'del', 's'}:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in {'td', 'th'} and self.row is not None and self.cell is not None:
            self.row.append(' '.join(' '.join(self.cell).split())); self.cell = None
        if tag == 'tr' and self.row:
            self.rows.append(self.row); self.row = None
        self.parts.append('\n' if tag in {'li', 'p', 'div', 'tr', 'h1', 'h2', 'h3'} else ' ')

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)
            if self.cell is not None: self.cell.append(data)

    @property
    def lines(self):
        return [' '.join(line.split()) for line in ''.join(self.parts).splitlines() if line.strip()]


def _date(month, day, year):
    return datetime(year, MONTHS[month.lower()], int(day)).date().isoformat()


def _event(key, date, url, tz=None):
    return {'key': key, 'label': LABELS[key], 'date': date, 'timezone': tz, 'precision': 'date',
            'source': 'official', 'source_url': url}


def parse_official(venue, html):
    profile = PROFILES[venue]
    parser = CalendarHTML(); parser.feed(html)
    events, url = [], profile['url']
    if profile['type'] == 'aaai':
        text = '\n'.join(parser.lines)
        if 'AAAI-27' not in text and 'AAAI 2027' not in text:
            raise ValueError('Wrong conference year')
        timezone_name = 'AoE' if re.search(r'UTC\s*[-−]\s*12', text, re.I) else None
        pattern = r'([A-Za-z]+)\s+(\d{1,2})(?:\s*[-–—]\s*(\d{1,2}))?\s*,\s*(20\d{2})'
        for label, keys in [('Author feedback window', ('response_start', 'response_end')),
                            ('Notification of final acceptance or rejection', ('decision',)),
                            ('Submission of camera-ready files', ('camera_ready',))]:
            lines = parser.lines
            index = next((i for i, line in enumerate(lines) if label.lower() in line.lower()), None)
            line = lines[index] if index is not None else ''
            if index and not re.search(pattern, line) and re.fullmatch(pattern, lines[index - 1]):
                line = lines[index - 1] + ' ' + line
            match = re.search(pattern, line)
            if not match or int(match[4]) != profile['year'] or match[1].lower() not in MONTHS:
                if label.startswith('Submission'): continue
                raise ValueError('Official schedule format changed')
            for index, key in enumerate(keys):
                events.append(_event(key, _date(match[1], match[3] if index and match[3] else match[2], int(match[4])), url, timezone_name))
    else:
        header = next((row for row in parser.rows if any('reviews due' == cell.lower() for cell in row)), None)
        row = next((row for row in parser.rows if row and row[0] == profile['cycle']), None)
        if not header or not row or len(row) != len(header):
            raise ValueError('Official cycle table unavailable')
        for column, keys in [('Submission', ('submission_end',)), ('Reviews due', ('review_end',)),
                             ('Author Response', ('response_start', 'response_end')),
                             ('Meta-reviews release date', ('meta_release',)), ('Cycle End', ('cycle_end',))]:
            index = next((i for i, cell in enumerate(header) if cell.lower() == column.lower()), None)
            if index is None:
                raise ValueError('Official cycle column unavailable')
            spans = re.findall(r'([A-Za-z]+)\s+(\d{1,2})', row[index])
            if not spans: raise ValueError('Official cycle date unavailable')
            for i, key in enumerate(keys):
                month, day = spans[min(i, len(spans) - 1)]
                events.append(_event(key, _date(month, day, profile['year']), url))
    return {'venue_id': venue, 'events': events, 'source_url': url}


class OfficialRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != 'https' or parsed.hostname not in {'aaai.org', 'www.aaai.org', 'aclrollingreview.org', 'www.aclrollingreview.org'}:
            raise ValueError('Unexpected schedule redirect')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_official(venue):
    request = Request(PROFILES[venue]['url'], headers={'User-Agent': 'OpenReviewTracker/1.0'})
    with build_opener(OfficialRedirect()).open(request, timeout=10) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000: raise ValueError('Calendar page too large')
    return parse_official(venue, raw.decode('utf-8'))


def _millis(value):
    if isinstance(value, bool) or not isinstance(value, (float, int)) or not math.isfinite(value):
        return None
    return value / 1000 if 946684800000 <= value < 4102444800000 else None


def invitation_window(invitation):
    raw = invitation.to_json() if hasattr(invitation, 'to_json') else invitation
    iid = str(raw.get('id') or '')
    leaf = iid.rsplit('/', 1)[-1].lower().replace('-', '_')
    kind = 'response' if leaf in {'rebuttal', 'author_response', 'author_feedback'} else 'review' if leaf in {'review', 'official_review'} else None
    if kind is None or '/AI_Review' in iid or raw.get('ddate'):
        return None
    start, end = _millis(raw.get('cdate')), _millis(raw.get('duedate'))
    if not start or not end or end <= start:
        return None
    # expdate is a hard cutoff/grace period, never the announced deadline.
    return {'kind': kind, 'start': start, 'end': end,
            'source_url': 'https://openreview.net/invitation?id=' + quote(iid, safe='')}


def load_score_schemas(db, pid, venue_id=None):
    """Read cached Invitation score schemas (paper-specific overrides venue-wide)."""
    if db is None:
        return {}
    venue = canonical_venue(venue_id)
    merged = {}
    for kind in ('review', 'meta_review', 'ai_review', 'decision'):
        fields = {}
        if venue:
            venue_row = cached(db, 'schema', f'{venue}:{kind}')
            if venue_row and isinstance(venue_row.get('data'), dict):
                fields.update(venue_row['data'].get('fields') or {})
        if pid:
            paper_row = cached(db, 'paper_schema', f'{pid}:{kind}')
            if paper_row and isinstance(paper_row.get('data'), dict):
                fields.update(paper_row['data'].get('fields') or {})
        if fields:
            merged[kind] = fields
    return merged


def refresh_progress(db, pid, client, root, now=None, *, fetch_gen=None, lifecycle_id=None):
    """Optional metadata fetch; failures never invalidate a successful paper read."""
    if client is None or root is None: return
    if not _is_paper_gen_current(db, pid, fetch_gen, lifecycle_id):
        return
    now = time.time() if now is None else now
    raw = root.to_json() if hasattr(root, 'to_json') else dict(root)
    raw['domain'] = getattr(root, 'domain', None) or raw.get('domain')
    venue = canonical_venue(raw['domain'] or metadata_from_note(raw)['venue_id'])
    if _attempt(db, 'paper', pid, now, 3600, paper_pid=pid, fetch_gen=fetch_gen, lifecycle_id=lifecycle_id):
        try:
            with open(os.devnull, 'w') as quiet, redirect_stdout(quiet):
                invitations = client.get_all_invitations(replyForum=pid)
                venue_invitations = []
                try:
                    venue_invitations = client.get_invitations(prefix=venue + '/-/', limit=1000)
                except Exception:
                    pass  # Per-paper access is more specific than venue-wide templates.
            windows = [w for i in invitations if (w := invitation_window(i))]
            paper_kinds = {w['kind'] for w in windows}
            windows += [w for i in venue_invitations if (w := invitation_window(i)) and w['kind'] not in paper_kinds]
            if not _save(
                db, 'paper', pid, {'venue_id': venue, 'windows': windows}, now, 3600,
                paper_pid=pid, fetch_gen=fetch_gen, lifecycle_id=lifecycle_id,
            ):
                return
            try:
                from .score_parser import extract_schemas_from_invitations
                venue_schemas = extract_schemas_from_invitations([], venue_invitations)
                paper_schemas = extract_schemas_from_invitations(invitations, [])
                if venue:
                    for note_kind_key, fields in venue_schemas.items():
                        _save(
                            db, 'schema', f'{venue}:{note_kind_key}', {'venue_id': venue, 'fields': fields},
                            now, 86400, paper_pid=pid, fetch_gen=fetch_gen, lifecycle_id=lifecycle_id,
                        )
                for note_kind_key, fields in paper_schemas.items():
                    _save(
                        db, 'paper_schema', f'{pid}:{note_kind_key}', {'venue_id': venue, 'fields': fields},
                        now, 86400, paper_pid=pid, fetch_gen=fetch_gen, lifecycle_id=lifecycle_id,
                    )
            except Exception:
                pass  # Schema caching is optional and must never fail progress refresh.
        except Exception:
            _failed(db, 'paper', pid, now, paper_pid=pid, fetch_gen=fetch_gen, lifecycle_id=lifecycle_id)
    if not _is_paper_gen_current(db, pid, fetch_gen, lifecycle_id):
        return
    try:
        from .conference_schedules import refresh_shared
        refresh_shared(
            db,
            venue,
            client,
            now=now,
            paper_pid=pid,
            fetch_gen=fetch_gen,
            lifecycle_id=lifecycle_id,
        )
    except Exception:
        pass  # A shared-calendar error must never invalidate a successful paper read.


def event_bounds(event):
    if event['precision'] == 'timestamp': return event['at'], event['at']
    name = event.get('timezone')
    if name == 'AoE': zone = timezone(timedelta(hours=-12))
    elif name and name.startswith('UTC') and name != 'UTC':
        from .conference_schedules import local_timestamp
        start = local_timestamp(event['date'], '00:00', name)
        return start, start + 86399
    elif name and name != 'UTC': zone = ZoneInfo(name)
    elif name == 'UTC': zone = timezone.utc
    else: zone = ZoneInfo('Asia/Shanghai')
    local = datetime.fromisoformat(event['date']).replace(tzinfo=zone)
    return local.timestamp(), (local + timedelta(days=1)).timestamp() - 1


def present_progress(pid, snapshot, metadata=None, paper_cache=None, venue_cache=None, now=None, manual=None):
    now = time.time() if now is None else now
    metadata = metadata or {}
    windows = (paper_cache or {}).get('data', {}).get('windows', [])
    events = list((venue_cache or {}).get('data', {}).get('events', []))
    responses = [w for w in windows if w['kind'] == 'response']
    if responses:
        events = [e for e in events if e['key'] not in {'response_start', 'response_end'}]
    seen = set()
    for window in windows:
        for key, at in [(window['kind'] + '_start', window['start']), (window['kind'] + '_end', window['end'])]:
            if key not in LABELS or (key, at) in seen: continue
            seen.add((key, at))
            events.append({'key': key, 'label': LABELS[key], 'at': at, 'precision': 'timestamp',
                           'source': 'openreview', 'source_url': window['source_url']})
    if manual:
        from .conference_schedules import merge_events
        events = merge_events(events, manual)
    events.sort(key=lambda e: (event_bounds(e)[0], e['key']))
    # Author-facing next steps: review-submission due dates are not review-release dates.
    future = [e for e in events if event_bounds(e)[1] >= now and e['key'] not in {'review_end', 'camera_ready', 'cycle_end'}]
    next_event = future[0] if future else None
    next_announcement = next((e for e in future if e['key'] in ANNOUNCEMENTS or e.get('announcement')), None)
    by_key = {e['key']: e for e in events}
    kind_counts = {kind: sum(note_kind(note) == kind for nid, note in snapshot.items() if nid != pid)
                   for kind in ('review', 'response', 'meta_review')}
    decisions = [n for nid, n in snapshot.items() if nid != pid and note_kind(n) == 'decision' and content_value(n.get('content') or {}, 'decision')]
    root = snapshot.get(pid, {})
    venue_state = str(content_value(root.get('content') or {}, 'venueid') or '') + ' ' + str(content_value(root.get('content') or {}, 'venue') or '')
    basis, state = 'records', 'unknown'
    label, detail = ('已投稿，阶段待确认', '尚未获取到可核对的阶段时间。') if root else ('等待首次读取', '成功读取后显示投稿阶段。')
    if kind_counts['review']: label = '已收到评审，阶段待确认'
    if kind_counts['response']: label = '已有作者回复，阶段待确认'
    response_event = by_key.get('response_start')
    response_end = by_key.get('response_end')
    if response_event and response_end and event_bounds(response_event)[0] <= now <= event_bounds(response_end)[1]:
        basis = 'manual' if any(e['source']=='manual' for e in (response_event,response_end)) else response_end['source']
        state, label = 'author_response', '作者回复阶段'
        detail = '根据手动维护的会议日程推算。' if basis == 'manual' else '根据官方日程推算；具体操作窗口以 OpenReview 为准。'
    elif response_end and now > event_bounds(response_end)[1]:
        state, label, basis = 'awaiting_decision', '回复已截止，等待后续', response_end['source']
        detail = '截止后不等于决定已发布，以下节点为计划时间。'
        if next_announcement and next_announcement['key'] == 'meta_release': label = '等待元评审'
        elif next_announcement and next_announcement['key'] == 'decision': label = '等待录用决定'
    elif response_event and now < event_bounds(response_event)[0]:
        state, label, basis = 'reviewing', '评审阶段', response_event['source']
        detail = '根据官方日程推算；审稿提交截止不代表评审已向作者开放。'
    active = next((w for w in responses if w['start'] <= now <= w['end']), None)
    manual_response = any(e['key'] in {'response_start','response_end'} for e in (manual or {}).get('events', [])) or bool(set((manual or {}).get('hidden_keys',[])) & {'response_start','response_end'})
    if active and not manual_response:
        state, label, basis = 'author_response', '作者回复阶段', 'openreview'
        detail = '根据该论文可见的 OpenReview 作者回复操作窗口。'
    elif not responses and any(w['kind'] == 'review' and w['start'] <= now <= w['end'] for w in windows) and basis == 'records':
        state, label, basis = 'reviewing', '评审阶段', 'openreview'
        detail = '根据可见的 OpenReview 评审操作窗口。'
    elif by_key.get('submission_end') and now < event_bounds(by_key['submission_end'])[1] and not responses:
        state, label, basis, detail = 'submission', '投稿阶段', 'official', '论文提交窗口尚未截止。'
    if decisions:
        latest = max(decisions, key=lambda n: n.get('mdate') or n.get('tmdate') or 0)
        state, label, basis = 'decision_available', '已读取决定', 'records'
        detail = str(content_value(latest.get('content') or {}, 'decision'))[:180]
        next_event = next_announcement = None
    elif re.search(r'\bwithdrawn\b|/Withdrawn\b', venue_state, re.I):
        state, label, basis, detail = 'withdrawn', '已撤稿', 'records', '论文状态字段显示已撤稿。'
        next_event = next_announcement = None
    elif re.search(r'desk[_ ]rejected', venue_state, re.I):
        state, label, basis, detail = 'desk_rejected', '已被直接拒稿', 'records', '论文状态字段显示直接拒稿。'
        next_event = next_announcement = None
    elif kind_counts['meta_review'] and state in {'unknown', 'awaiting_decision'}:
        state, label, basis, detail = 'meta_review_available', '已收到元评审', 'records', '元评审不等于最终录用决定。'
    sources = []
    for cache, kind in [(paper_cache, 'openreview'), (venue_cache, 'official')]:
        if cache:
            sources.append({'kind': kind, 'checked_at': cache.get('checked_at') or None, 'refresh_failed': bool(cache.get('failed')),
                            'stale': bool(cache.get('checked_at') and now - cache['checked_at'] > (7200 if kind == 'openreview' else 172800))})
    if manual and manual.get('updated_at'):
        sources.append({'kind':'manual','checked_at':manual['updated_at'],'refresh_failed':False,'stale':False})
    return {'timezone': 'Asia/Shanghai',
            'state': state, 'label': label, 'basis': basis, 'detail': detail, 'next_event': next_event,
            'next_announcement': next_announcement, 'timeline': events, 'observed': kind_counts, 'sources': sources,
            'schedule_supported': bool(canonical_venue(metadata.get('venue_id') or (paper_cache or {}).get('data', {}).get('venue_id')))}


def load_progress(db, pid, snapshot, metadata=None, now=None):
    paper = cached(db, 'paper', pid)
    venue = canonical_venue((paper or {}).get('data', {}).get('venue_id') or (metadata or {}).get('venue_id') or metadata_from_note(snapshot.get(pid, {}))['venue_id'])
    from .conference_schedules import manual_config
    result = present_progress(pid, snapshot, metadata, paper, cached(db, 'venue', venue), now, manual_config(db,venue))
    result['venue_id'] = venue
    return result
