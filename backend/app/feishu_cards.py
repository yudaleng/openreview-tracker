"""Feishu schema 2.0 cards built from immutable before/after snapshots (6 locales)."""
import html
import json
import re
from urllib.parse import quote

from .i18n import all_localized_values, normalize_locale, notification_copy
from .paper_details import extract_score, note_kind, content_value, score_scale, summarize_snapshot_scores
from .paper_probe import metadata_from_note
from .score_parser import analyze_notes_scores, normalize_field_key


def markdown(value, limit=180):
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False)
    text = str(value)
    if len(text) > limit:
        text = text[:limit] + "…"
    text = html.escape(text, quote=False)
    return re.sub(r"([\\`*_\[\]{}|~])", r"\\\1", text)


def md(content):
    return {"tag": "markdown", "content": content}


def card(title, color, elements):
    return {"schema": "2.0", "header": {"template": color, "title": {"tag": "plain_text", "content": title}},
            "body": {"elements": elements}}


def button(url, label=None, *, lang=None):
    t = notification_copy(lang)
    btn_label = label if label is not None else t["btn_view_paper"]
    return {"tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": btn_label},
            "behaviors": [{"type": "open_url", "default_url": url, "pc_url": url, "ios_url": url, "android_url": url}]}


def average_text(summary, *, lang=None):
    t = notification_copy(lang)
    lines = []
    for g in summary.get("groups", [])[:8]:
        lines.append(
            f"{markdown(g['label'], 40)} **{g['average']:.2f}**"
            + (f" / {g['scale']:g}" if g.get("scale") is not None else "")
            + t["count_reviewers"].format(count=g["count"])
        )
    subscores = summary.get("subscore_averages") or []
    for g in subscores[:6]:
        lines.append(
            f"{markdown(g['label'], 40)} **{g['average']:.2f}**"
            + (f" / {g['scale']:g}" if g.get("scale") is not None else "")
            + t["count_reviewers"].format(count=g["count"])
        )
    if not lines:
        return t["no_numeric_score"]
    return "\n".join(lines)


def average_columns(before, after, *, lang=None):
    t = notification_copy(lang)
    return {"tag": "column_set", "columns": [
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [md(f"**{t['prev_avg_heading']}**\n" + average_text(before, lang=lang))]},
        {"tag": "column", "width": "weighted", "weight": 1, "elements": [md(f"**{t['curr_avg_heading']}**\n" + average_text(after, lang=lang))]},
    ]}


def reviewer_name(note, fallback):
    signatures = note.get("signatures") or []
    return " · ".join(str(s).split("/")[-1].replace("_", " ") for s in signatures) or fallback


def score_text(score, *, lang=None):
    if not score:
        return notification_copy(lang)["not_provided"]
    return str(score["numeric"]) if score["numeric"] is not None else str(score["raw"])


def _delta_suffix(old_item, new_item):
    if (old_item and new_item
            and old_item.get("numeric") is not None and new_item.get("numeric") is not None
            and normalize_field_key(old_item.get("field", "")) == normalize_field_key(new_item.get("field", ""))
            and score_scale(old_item) == score_scale(new_item)):
        delta = new_item["numeric"] - old_item["numeric"]
        if delta:
            return f"　{'↑' if delta > 0 else '↓'} {abs(delta):g}"
    return ""


def _parse_review_pair(before, after, schemas=None, venue_prefs=None):
    """Analyze before and after review notes together so heuristic field discovery stays consistent."""
    schema_map = schemas or {}
    old_parsed, new_parsed = {}, {}
    for target_kind in ("review", "ai_review"):
        combined = []
        for prefix, snap in (("old:", before), ("new:", after)):
            for nid, note in snap.items():
                if note_kind(note) == target_kind:
                    combined.append({**note, "id": prefix + nid})
        if not combined:
            continue
        analysis = analyze_notes_scores(
            combined,
            schema_fields=schema_map.get(target_kind),
            venue_prefs=venue_prefs,
            log_diagnostics=False,
        )
        for key, value in analysis["per_note"].items():
            if key.startswith("old:"):
                old_parsed[key[4:]] = value
            elif key.startswith("new:"):
                new_parsed[key[4:]] = value
    return old_parsed, new_parsed


def _comparable_score(item):
    if not item:
        return None
    return (
        normalize_field_key(item.get("field", "")),
        item.get("raw"),
        item.get("numeric"),
        score_scale(item),
    )


def score_change_blocks(before, after, *, schemas=None, venue_prefs=None, lang=None):
    t = notification_copy(lang)
    blocks = []
    old_parsed, new_parsed = _parse_review_pair(before, after, schemas=schemas, venue_prefs=venue_prefs)
    for nid in sorted(set(before) | set(after)):
        old, new = before.get(nid), after.get(nid)
        if not any(note_kind(n) in {"review", "ai_review"} for n in (old, new) if n):
            continue
        old_info = old_parsed.get(nid) or {"score": None, "dimensions": []}
        new_info = new_parsed.get(nid) or {"score": None, "dimensions": []}
        old_score = old_info["score"]
        new_score = new_info["score"]
        primary_changed = _comparable_score(old_score) != _comparable_score(new_score)

        old_dims = {d["normalized_field"]: d for d in old_info.get("dimensions", [])}
        new_dims = {d["normalized_field"]: d for d in new_info.get("dimensions", [])}
        dim_order = list(dict.fromkeys([*(d["normalized_field"] for d in new_info.get("dimensions", [])),
                                        *(d["normalized_field"] for d in old_info.get("dimensions", []))]))
        changed_dims = [
            (old_dims.get(k), new_dims.get(k))
            for k in dim_order
            if _comparable_score(old_dims.get(k)) != _comparable_score(new_dims.get(k))
        ]

        if not primary_changed and not changed_dims:
            continue

        note = new or old
        is_ai = note_kind(note) == "ai_review"
        reviewer = reviewer_name(note, nid)
        heading = markdown(reviewer, 70) + (" · AI Review" if is_ai else "")
        lines = []
        if old is None:
            heading = t["new_review_prefix"] + heading
            if new_score:
                lines.append(f"{t['new_score_label']} **" + markdown(score_text(new_score, lang=lang), 90) + "**")
        elif new is None:
            heading = t["removed_review_prefix"] + heading
            if old_score:
                lines.append(t["prev_score_removed"].format(score=markdown(score_text(old_score, lang=lang), 90)))
        elif primary_changed:
            change = (
                "**"
                + markdown(score_text(old_score, lang=lang), 90)
                + " → "
                + markdown(score_text(new_score, lang=lang), 90)
                + "**"
            )
            change += _delta_suffix(old_score, new_score)
            lines.append(change)

        if primary_changed:
            if old_score:
                lines.append(t["raw_score_old"] + markdown(old_score["raw"], 90))
            if new_score:
                lines.append(t["raw_score_new"] + markdown(new_score["raw"], 90))

        for od, nd in changed_dims:
            label = markdown((nd or od)["label"], 40)
            if old is None and nd:
                lines.append(f"{label}：**{markdown(score_text(nd, lang=lang), 60)}**")
            elif new is None and od:
                lines.append(t["dim_removed"].format(label=label, score=markdown(score_text(od, lang=lang), 60)))
            else:
                delta = _delta_suffix(od, nd)
                lines.append(
                    f"{label}：**{markdown(score_text(od, lang=lang), 60)} → {markdown(score_text(nd, lang=lang), 60)}**{delta}"
                )

        blocks.append(md("**" + heading + "**\n" + "\n".join(lines)))
    return blocks


VOLATILE_TIMESTAMP_KEYS = frozenset(("cdate", "tcdate", "mdate", "tmdate"))
EXTRA_TIMESTAMP_KEYS = frozenset(("cdate", "tcdate", "tmdate"))
_NULLABLE_OPTIONAL_NOTE_KEYS = frozenset(("ddate", "replyto", "invitation"))
_BACKFILL_TIMESTAMP_KEYS = VOLATILE_TIMESTAMP_KEYS


def semantic_note(note):
    """Canonical semantic note view ignoring volatile timestamps and nullable optional metadata."""
    if not isinstance(note, dict):
        return note
    return {
        k: v
        for k, v in note.items()
        if k not in VOLATILE_TIMESTAMP_KEYS
        and not (k in _NULLABLE_OPTIONAL_NOTE_KEYS and v is None)
    }


def _semantic_note(note):
    return semantic_note(note)


def notes_semantically_equal(old, new):
    """Return True if two note dicts are identical ignoring volatile timestamp metadata."""
    if old == new:
        return True
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    return _semantic_note(old) == _semantic_note(new)


def snapshots_semantically_equal(before, after):
    """Return True if two snapshots have the same note IDs and semantically equal notes."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    if set(before) != set(after):
        return False
    return all(notes_semantically_equal(before[nid], after[nid]) for nid in after)


def _note_unchanged(old, new):
    return notes_semantically_equal(old, new)


def content_change_blocks(pid, before, after, *, schemas=None, venue_prefs=None, lang=None):
    t = notification_copy(lang)
    type_labels = t["type_labels"]
    blocks = []
    old_parsed, new_parsed = _parse_review_pair(before, after, schemas=schemas, venue_prefs=venue_prefs)
    changed = [(nid, before.get(nid), after[nid]) for nid in sorted(after) if not notes_semantically_equal(before.get(nid), after[nid])]
    for nid, old, note in changed:
        kind = t["paper_info"] if nid == pid else type_labels.get(note_kind(note), type_labels["other"])
        who = reviewer_name(note, "")
        heading = (t["action_added"] if old is None else t["action_modified"]) + kind + (" · " + who if who else "")
        fields, old_fields = note.get("content") or {}, (old or {}).get("content") or {}
        structured = any(note_kind(n) in {"review", "ai_review"} for n in (old, note) if n)
        skipped = set()
        if structured:
            for info in (old_parsed.get(nid), new_parsed.get(nid)):
                if not info:
                    continue
                if info.get("score"):
                    skipped.add(info["score"]["field"])
                for dim in info.get("dimensions", []):
                    skipped.add(dim["field"])
        lines = []
        for key in fields:
            if key in skipped or (old is not None and old_fields.get(key) == fields[key]):
                continue
            value = content_value(fields, key)
            previous = content_value(old_fields, key)
            if old is not None and previous is not None:
                line = markdown(key, 45) + "：" + markdown(previous, 100) + " → " + markdown(value, 100)
            else:
                line = markdown(key, 45) + "：" + markdown(value, 160)
            lines.append(line)
            if len(lines) >= 2:
                break
        removed = sorted(set(old_fields) - set(fields))
        if removed:
            lines.append(t["removed_fields"] + markdown(", ".join(removed), 100))
        if lines:
            blocks.append(md("**" + markdown(heading, 100) + "**\n" + "\n".join(lines)))
        elif not skipped and not notes_semantically_equal(old, note):
            blocks.append(md("**" + markdown(heading, 100) + f"**\n{t['metadata_updated']}"))
    for nid in sorted(set(before) - set(after)):
        blocks.append(
            md(
                f"**{t['record_removed_title']}**\n"
                + t["record_removed_body"].format(nid=markdown(nid, 80))
            )
        )
    # Review text can be long; score changes are never omitted by this cap.
    if len(blocks) > 6:
        remaining = len(blocks) - 6
        blocks = blocks[:6] + [md(t["more_updates"].format(remaining=remaining))]
    return blocks


def update_cards(pid, before, after, *, schemas=None, venue_prefs=None, lang=None):
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    meta = metadata_from_note(after.get(pid) or before.get(pid) or {"id": pid})
    url = "https://openreview.net/forum?id=" + quote(pid, safe="")
    old_summary = summarize_snapshot_scores(before, schemas=schemas, venue_prefs=venue_prefs, pid=pid)
    new_summary = summarize_snapshot_scores(after, schemas=schemas, venue_prefs=venue_prefs, pid=pid)
    score_blocks = score_change_blocks(before, after, schemas=schemas, venue_prefs=venue_prefs, lang=norm_lang)
    has_decision_change = any(
        not _note_unchanged(before.get(nid), note) and note_kind(note) == "decision"
        for nid, note in after.items()
    )
    if score_blocks:
        title = t["title_score_update"]
        color = "orange"
    elif has_decision_change:
        title = t["title_decision_update"]
        color = "green"
    else:
        title = t["title_paper_update"]
        color = "blue"
    common = [md("**" + markdown(meta["title"] or pid, 260) + "**\n" + markdown(meta["venue"], 100)),
              {"tag": "hr"}]
    if old_summary["review_count"] or new_summary["review_count"]:
        common += [
            average_columns(old_summary, new_summary, lang=norm_lang),
            md(t["scored_progress"].format(
                old_scored=old_summary["scored_count"],
                old_total=old_summary["review_count"],
                new_scored=new_summary["scored_count"],
                new_total=new_summary["review_count"],
            )),
            {"tag": "hr"},
        ]
    changes = score_blocks + content_change_blocks(pid, before, after, schemas=schemas, venue_prefs=venue_prefs, lang=norm_lang)
    if not changes:
        changes = [md(t["generic_update"])]
    footer = [{"tag": "hr"}, button(url, lang=norm_lang), md(t["footer_snapshot"])]
    pages, current = [], []
    for block in changes:
        candidate = card(title, color, common + current + [block] + footer)
        if current and len(json.dumps(candidate, ensure_ascii=False).encode()) > 17000:
            pages.append(card(title, color, common + current + footer))
            current = []
        current.append(block)
    if current:
        pages.append(card(title, color, common + current + footer))
    if len(pages) > 1:
        for i, page in enumerate(pages, 1):
            page["header"]["title"]["content"] += f" ({i}/{len(pages)})" if norm_lang not in {"zh-CN", "zh-TW", "ja"} else f"（{i}/{len(pages)}）"
    return pages


def _text_has_any_marker(text: str, markers: tuple[str, ...]) -> bool:
    for m in markers:
        tail = m.split("·")[-1].strip() if "·" in m else m
        if m in text or (tail and tail in text):
            return True
    return False


def notice_card(text, *, lang=None):
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    alert = _text_has_any_marker(text, all_localized_values("title_check_error"))
    ready = _text_has_any_marker(text, all_localized_values("title_baseline"))
    title = t["title_check_error"] if alert else (t["title_baseline"] if ready else t["title_notice"])
    urls = re.findall(r"https://openreview\.net/(?:forum\?id=|pdf\?id=)[A-Za-z0-9_-]+", text)
    body = re.sub(r"https://openreview\.net/\S+", "", text).strip()
    elements = [md(markdown(body, 1800))]
    if urls:
        elements += [{"tag": "hr"}, button(urls[-1], lang=norm_lang)]
    return card(title, "red" if alert else "green" if ready else "blue", elements)


def baseline_card(pid, snapshot, *, schemas=None, venue_prefs=None, lang=None):
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    meta = metadata_from_note(snapshot.get(pid) or {"id": pid})
    summary = summarize_snapshot_scores(snapshot, schemas=schemas, venue_prefs=venue_prefs, pid=pid)
    url = "https://openreview.net/forum?id=" + quote(pid, safe="")
    return card(t["title_baseline"], "green", [
        md("**" + markdown(meta["title"] or pid, 260) + "**\n" + markdown(meta["venue"], 100)),
        md(t["baseline_body"].format(count=len(snapshot))),
        {"tag": "hr"},
        md(f"**{t['official_avg_heading']}**\n" + average_text(summary, lang=norm_lang)),
        button(url, lang=norm_lang),
    ])


def test_card(*, lang=None):
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    return card(t["title_test_card"], "blue", [
        md(t["test_card_heading"]), {"tag": "hr"},
        md(t["test_card_sample_reviewer"]),
        md(t["test_card_sample_avg"]),
        {"tag": "hr"}, button("https://openreview.net", t["btn_open_openreview"], lang=norm_lang),
        md(t["test_card_footer"]),
    ])


def encode_card(value, *, lang=None, event_kind=None, reminder_id=None, paper_id=None):
    payload = {"kind": "feishu_card_v2", "card": value}
    if lang is not None:
        payload["lang"] = normalize_locale(lang)
    if event_kind:
        payload["event_kind"] = str(event_kind)
    if reminder_id:
        payload["reminder_id"] = str(reminder_id)
    if paper_id:
        payload["paper_id"] = str(paper_id)
    return json.dumps(payload, ensure_ascii=False)


def decode_card(message, *, lang=None):
    if isinstance(message, dict) and message.get("schema") == "2.0":
        return message
    if isinstance(message, str):
        try:
            envelope = json.loads(message)
        except (ValueError, TypeError):
            envelope = None
        if isinstance(envelope, dict) and envelope.get("kind") == "feishu_card_v2":
            return envelope["card"]
        return notice_card(message, lang=lang)
    raise ValueError("Invalid notification message")
