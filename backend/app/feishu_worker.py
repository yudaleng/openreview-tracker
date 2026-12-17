"""Headless single-process monitor with a durable SQLite notification outbox."""
import base64
from contextlib import closing, contextmanager, redirect_stdout
import hashlib
import hmac
import inspect
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import Request, urlopen

from .feishu_cards import (
    EXTRA_TIMESTAMP_KEYS,
    VOLATILE_TIMESTAMP_KEYS,
    baseline_card,
    decode_card,
    encode_card,
    notes_semantically_equal,
    semantic_note,
    snapshots_semantically_equal,
    test_card,
    update_cards,
)
from .i18n import all_localized_values, load_runtime_locale, normalize_locale, notification_copy
from .platform_compat import (
    adjust_schedules_after_wake,
    alarm_guard,
    clear_worker_owner_record,
    detect_sleep_wake,
    get_system_boot_id,
    install_signal_handlers,
    is_parent_alive,
    is_process_alive,
    outbox_dispatch_lock,
    process_start_time,
    try_acquire_singleton_lock,
    write_worker_owner_record,
)

log = logging.getLogger("monitor")
stop = threading.Event()
notification_ready = threading.Event()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def paper_id(value):
    value = value.strip()
    if value.startswith("https://openreview.net/"):
        value = parse_qs(urlparse(value).query).get("id", [""])[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid paper ID or OpenReview URL")
    return value


_BACKFILL_TIMESTAMP_KEYS = VOLATILE_TIMESTAMP_KEYS
_OUTBOX_CLAIM_LEASE_SECONDS = 120.0
_OPENREVIEW_PAPER_URL_RE = re.compile(
    r"https?://(?:www\.)?openreview\.net/(?:forum|pdf)\?[^\"'\s<>]*?\bid=([A-Za-z0-9_%-]+)",
    re.IGNORECASE,
)
_LEGACY_PAPER_LINE_RE = re.compile(
    r"^(?:论文|論文|Paper|논문|Beitrag)[：:]\s*([A-Za-z0-9_-]{2,80})\s*$",
    re.MULTILINE,
)
_STRUCTURED_ENVELOPE_KEYS = ("event", "payload", "meta", "data", "notification", "actionCard", "link")
_STRUCTURED_ID_KEYS = ("paper_id", "forum_id", "forum")
_STRUCTURED_URL_KEYS = ("url", "forum_url", "link", "action_url", "paper_url", "singleURL", "messageUrl", "actionURL")
_BUTTON_URL_KEYS = ("default_url", "url", "pc_url", "ios_url", "android_url")


def _extract_legacy_outbox_paper_id(body, *, reminder_id=None, db=None) -> str:
    """Extract paper_id from legacy v0.1.0-v0.1.4 outbox payloads lacking an explicit paper_id column.

    Uses strict tiered extraction:
      Tier 0: milestone_reminders.paper via reminder_id (when present).
      Tier 1: Authoritative structured IDs (paper_id/forum_id/forum) and program-generated target
              action/button URLs (Feishu card button behaviors/url/multi_url/card_link, envelope
              url/forum_url, Discord embeds[*].url, Telegram inline_keyboard URLs, Slack action
              buttons, DingTalk actionCard URLs). Free-text titles, markdown bodies, and review
              comments are NEVER inspected in Tier 1, so quoted OpenReview URLs to other papers
              cannot poison ownership extraction.
      Tier 2: Plain-text / unstructured fallback ONLY when Tier 1 found no authoritative target
              (checks explicit Paper/论文 lines first, then single distinct forum/pdf URL).

    Returns '' for genuine non-paper notifications (such as test_card() or system messages).
    """
    if reminder_id and db is not None:
        try:
            row = db.execute(
                "SELECT paper FROM milestone_reminders WHERE id=?",
                (reminder_id,),
            ).fetchone()
            if row and row[0]:
                cand = str(row[0]).strip()
                if re.fullmatch(r"[A-Za-z0-9_-]+", cand):
                    return cand
        except sqlite3.OperationalError:
            pass

    if not isinstance(body, str) or not body.strip():
        return ""

    def _add_id(val, target: set[str]) -> None:
        if not isinstance(val, str):
            return
        cand = unquote(val).strip()
        if cand and re.fullmatch(r"[A-Za-z0-9_-]+", cand):
            target.add(cand)

    def _add_from_url(url_val, target: set[str]) -> None:
        if not isinstance(url_val, str) or not url_val.strip():
            return
        for match in _OPENREVIEW_PAPER_URL_RE.finditer(url_val):
            _add_id(match.group(1), target)

    def _collect_button_dict(btn: dict, target: set[str]) -> None:
        for key in _BUTTON_URL_KEYS:
            _add_from_url(btn.get(key), target)
        multi = btn.get("multi_url")
        if isinstance(multi, dict):
            for key in _BUTTON_URL_KEYS:
                _add_from_url(multi.get(key), target)
        behaviors = btn.get("behaviors")
        if isinstance(behaviors, list):
            for beh in behaviors:
                if isinstance(beh, dict):
                    for key in _BUTTON_URL_KEYS:
                        _add_from_url(beh.get(key), target)

    def _collect_card_buttons(card_obj: dict, target: set[str]) -> bool:
        """Walk ONLY structural card containers for program-generated buttons/card_link (never markdown text)."""
        saw_button = False
        card_link = card_obj.get("card_link")
        if isinstance(card_link, dict):
            saw_button = True
            for key in _BUTTON_URL_KEYS:
                _add_from_url(card_link.get(key), target)

        def _walk_elements(elements) -> None:
            nonlocal saw_button
            if not isinstance(elements, list):
                return
            for el in elements:
                if not isinstance(el, dict):
                    continue
                tag = el.get("tag")
                if tag == "button":
                    saw_button = True
                    _collect_button_dict(el, target)
                elif tag == "action":
                    actions = el.get("actions")
                    if isinstance(actions, list):
                        for act in actions:
                            if isinstance(act, dict) and act.get("tag") == "button":
                                saw_button = True
                                _collect_button_dict(act, target)
                elif tag == "column_set":
                    cols = el.get("columns")
                    if isinstance(cols, list):
                        for col in cols:
                            if isinstance(col, dict):
                                _walk_elements(col.get("elements"))
                elif tag in {"collapsible_panel", "form", "interactive_container"}:
                    _walk_elements(el.get("elements"))

        body_obj = card_obj.get("body")
        if isinstance(body_obj, dict):
            _walk_elements(body_obj.get("elements"))
        _walk_elements(card_obj.get("elements"))
        return saw_button

    def _collect_structured_dict(d: dict, target: set[str], *, depth: int = 0) -> bool:
        """Extract authoritative IDs and program-generated action URLs from structured envelope dicts."""
        has_authoritative_container = False
        for key in _STRUCTURED_ID_KEYS:
            val = d.get(key)
            if isinstance(val, str):
                has_authoritative_container = True
                _add_id(val, target)
        for key in _STRUCTURED_URL_KEYS:
            val = d.get(key)
            if isinstance(val, str) and val.strip():
                has_authoritative_container = True
                _add_from_url(val, target)

        # Discord embeds[*].url (authoritative embed link, never embed title/description)
        embeds = d.get("embeds")
        if isinstance(embeds, list):
            for emb in embeds:
                if isinstance(emb, dict) and isinstance(emb.get("url"), str) and emb["url"].strip():
                    has_authoritative_container = True
                    _add_from_url(emb["url"], target)

        # Telegram reply_markup.inline_keyboard[*][*].url
        reply_markup = d.get("reply_markup")
        if isinstance(reply_markup, dict):
            kb = reply_markup.get("inline_keyboard")
            if isinstance(kb, list):
                for row in kb:
                    if isinstance(row, list):
                        for btn in row:
                            if isinstance(btn, dict) and isinstance(btn.get("url"), str) and btn["url"].strip():
                                has_authoritative_container = True
                                _add_from_url(btn["url"], target)

        # Slack blocks[*].elements[*] / blocks[*].accessory / attachments[*].actions[*] buttons
        blocks = d.get("blocks")
        if isinstance(blocks, list):
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                acc = blk.get("accessory")
                if isinstance(acc, dict) and acc.get("type") == "button" and isinstance(acc.get("url"), str):
                    has_authoritative_container = True
                    _add_from_url(acc["url"], target)
                blk_elements = blk.get("elements")
                if isinstance(blk_elements, list):
                    for sub in blk_elements:
                        if isinstance(sub, dict) and sub.get("type") == "button" and isinstance(sub.get("url"), str):
                            has_authoritative_container = True
                            _add_from_url(sub["url"], target)
        attachments = d.get("attachments")
        if isinstance(attachments, list):
            for att in attachments:
                if isinstance(att, dict):
                    att_actions = att.get("actions")
                    if isinstance(att_actions, list):
                        for act in att_actions:
                            if isinstance(act, dict) and isinstance(act.get("url"), str):
                                has_authoritative_container = True
                                _add_from_url(act["url"], target)

        if depth < 2:
            for env_key in _STRUCTURED_ENVELOPE_KEYS:
                sub = d.get(env_key)
                if isinstance(sub, dict):
                    if _collect_structured_dict(sub, target, depth=depth + 1):
                        has_authoritative_container = True
        return has_authoritative_container

    def _scan_plain_text(text: str) -> str:
        # Prefer explicit Paper/论文 header lines over arbitrary URLs embedded in free text.
        line_ids: set[str] = set()
        for match in _LEGACY_PAPER_LINE_RE.finditer(text):
            _add_id(match.group(1), line_ids)
        if len(line_ids) == 1:
            return next(iter(line_ids))
        url_ids: set[str] = set()
        for match in _OPENREVIEW_PAPER_URL_RE.finditer(text):
            _add_id(match.group(1), url_ids)
        if len(url_ids) == 1:
            return next(iter(url_ids))
        return ""

    stripped = body.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            tier1_ids: set[str] = set()
            has_structured_target = _collect_structured_dict(parsed, tier1_ids)
            card_obj = None
            if isinstance(parsed.get("card"), dict):
                card_obj = parsed["card"]
            elif parsed.get("schema") == "2.0" or isinstance(parsed.get("elements"), list):
                card_obj = parsed
            if isinstance(card_obj, dict):
                if _collect_card_buttons(card_obj, tier1_ids):
                    has_structured_target = True

            if len(tier1_ids) == 1:
                return next(iter(tier1_ids))
            # If the payload already declared explicit authoritative targets (e.g., test_card()'s
            # https://openreview.net button or event.paper_id='' / url='https://openreview.net')
            # and none pointed to a paper forum, do NOT scrape free-text markdown/body content.
            if has_structured_target:
                return ""
            # Unstructured JSON without any target URL/button (e.g. notice_card with no URL):
            # unescape string leaves before falling back to explicit Paper/论文 lines or single forum URL.
            text_leaves: list[str] = []

            def _gather_strings(obj) -> None:
                if isinstance(obj, dict):
                    for v in obj.values():
                        _gather_strings(v)
                elif isinstance(obj, list):
                    for item in obj:
                        _gather_strings(item)
                elif isinstance(obj, str):
                    text_leaves.append(obj)

            _gather_strings(parsed)
            return _scan_plain_text("\n".join(text_leaves))

    return _scan_plain_text(body)


_NULLABLE_OPTIONAL_NOTE_KEYS = frozenset(("ddate", "replyto", "invitation"))


def normalize(note):
    """Track visible content, note kind and timestamps; ignore volatile API details."""
    return {
        k: note[k]
        for k in (
            "id", "content", "invitations", "invitation", "signatures", "replyto",
            "cdate", "tcdate", "mdate", "tmdate", "ddate",
        )
        if k in note and not (k in _NULLABLE_OPTIONAL_NOTE_KEYS and note[k] is None)
    }


def _clean_timestamp_ms(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return int(value)


def _serialize_note(note):
    raw = note.to_json() if hasattr(note, "to_json") else dict(note)
    # openreview-py's api.Note.to_json() omits tcdate and tmdate even though
    # from_json() populates them as instance attributes. Only backfill valid
    # positive timestamps so falsy/zero mdate values match v0.1.3 to_json() rules.
    for key in ("tcdate", "tmdate", "cdate", "mdate"):
        if _clean_timestamp_ms(raw.get(key)) is None:
            val = getattr(note, key, None)
            cleaned = _clean_timestamp_ms(val)
            if cleaned is not None:
                raw[key] = cleaned
            elif key in raw and raw[key] == 0:
                raw.pop(key, None)
    return normalize(raw)


def strip_extra_timestamps(snapshot):
    """Strip cdate/tcdate/tmdate (and falsy mdate=0) so snapshots.body stays v0.1.0-v0.1.3 compatible."""
    if not isinstance(snapshot, dict):
        return snapshot
    cleaned = {}
    for nid, note in snapshot.items():
        if not isinstance(note, dict):
            cleaned[nid] = note
            continue
        out = {}
        for k, v in note.items():
            if k in EXTRA_TIMESTAMP_KEYS:
                continue
            if k == "mdate" and v == 0 and not isinstance(v, bool):
                continue
            out[k] = v
        cleaned[nid] = out
    return cleaned


def extract_note_timestamps(snapshot):
    """Extract validated (cdate, tcdate, mdate, tmdate) tuples for notes in a snapshot."""
    if not isinstance(snapshot, dict):
        return {}
    result = {}
    for nid, note in snapshot.items():
        if not isinstance(note, dict):
            continue
        vals = (
            _clean_timestamp_ms(note.get("cdate")),
            _clean_timestamp_ms(note.get("tcdate")),
            _clean_timestamp_ms(note.get("mdate")),
            _clean_timestamp_ms(note.get("tmdate")),
        )
        if any(v is not None for v in vals):
            result[nid] = vals
    return result


def _legacy_semantic_note_hash(note) -> str:
    """Pre-v0.1.6 content-version hash (retained only for seamless migration of existing DB rows)."""
    if not isinstance(note, dict):
        return ""
    stripped = {k: v for k, v in note.items() if k not in VOLATILE_TIMESTAMP_KEYS}
    return hashlib.sha256(canonical(stripped).encode("utf-8")).hexdigest()[:16]


def _semantic_note_hash(note) -> str:
    """Stable canonical content-version hash sharing semantic_note() normalization."""
    if not isinstance(note, dict):
        return ""
    return hashlib.sha256(canonical(semantic_note(note)).encode("utf-8")).hexdigest()[:16]


def _note_mod_ts_ms(note) -> int | None:
    if not isinstance(note, dict):
        return None
    return _clean_timestamp_ms(note.get("tmdate")) or _clean_timestamp_ms(note.get("mdate"))


def _note_any_ts_ms(note) -> int | None:
    if not isinstance(note, dict):
        return None
    vals = [
        cleaned
        for key in ("tmdate", "mdate", "tcdate", "cdate")
        for cleaned in (_clean_timestamp_ms(note.get(key)),)
        if cleaned is not None
    ]
    return max(vals) if vals else None


def _is_stale_observation(previous_hydrated: dict, incoming: dict) -> bool:
    """Return True if an incoming snapshot is strictly older than already-committed notes.

    Also handles deleted-comment resurrection: an extra note ID present in `incoming` but absent
    from `previous_hydrated` only proves freshness when its timestamp is at least as recent as the
    conflicting newer committed note (or lacks timestamps), never when it predates the newer edit.
    """
    if not isinstance(previous_hydrated, dict) or not isinstance(incoming, dict):
        return False
    conflicting_cur_ts: list[int] = []
    extra_note_ids: list[str] = []
    for nid, inc_note in incoming.items():
        if nid not in previous_hydrated:
            extra_note_ids.append(nid)
            continue
        prev_note = previous_hydrated[nid]
        if notes_semantically_equal(prev_note, inc_note):
            continue
        cur_ts = _note_mod_ts_ms(prev_note)
        inc_ts = _note_mod_ts_ms(inc_note)
        if cur_ts is None or inc_ts is None or inc_ts >= cur_ts:
            return False
        conflicting_cur_ts.append(cur_ts)
    if not conflicting_cur_ts:
        return False
    newest_committed_conflict = max(conflicting_cur_ts)
    for nid in extra_note_ids:
        extra_ts = _note_any_ts_ms(incoming.get(nid))
        if extra_ts is None or extra_ts >= newest_committed_conflict:
            return False
    return True


def _ensure_paper_sync_meta_schema(db) -> None:
    """Idempotently create and migrate paper_sync_meta and pending_paper_deletes tables."""
    db.execute(
        """CREATE TABLE IF NOT EXISTS paper_sync_meta (
               paper TEXT PRIMARY KEY,
               next_fetch_gen INTEGER NOT NULL DEFAULT 0,
               committed_fetch_gen INTEGER NOT NULL DEFAULT 0,
               active INTEGER NOT NULL DEFAULT 1,
               lifecycle_id INTEGER NOT NULL DEFAULT 1
           )"""
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(paper_sync_meta)").fetchall()}
    for col, ddl in (
        ("active", "ALTER TABLE paper_sync_meta ADD COLUMN active INTEGER NOT NULL DEFAULT 1"),
        ("lifecycle_id", "ALTER TABLE paper_sync_meta ADD COLUMN lifecycle_id INTEGER NOT NULL DEFAULT 1"),
    ):
        if col not in cols:
            try:
                db.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    db.execute(
        """CREATE TABLE IF NOT EXISTS pending_paper_deletes (
               paper TEXT PRIMARY KEY,
               purge_snapshot INTEGER NOT NULL DEFAULT 1,
               requested_at REAL NOT NULL DEFAULT 0
           )"""
    )


def _has_pending_paper_delete(db, pid: str) -> bool:
    if db is None:
        return False
    try:
        row = db.execute("SELECT 1 FROM pending_paper_deletes WHERE paper=?", (pid,)).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def _read_paper_sync_meta(db, pid: str) -> tuple[int, int, int, int] | None:
    """Return (next_fetch_gen, committed_fetch_gen, active, lifecycle_id) or None if absent."""
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT next_fetch_gen, committed_fetch_gen, active, lifecycle_id FROM paper_sync_meta WHERE paper=?",
            (pid,),
        ).fetchone()
        if row is None:
            return None
        return (
            int(row[0] or 0),
            int(row[1] or 0),
            int(row[2] if row[2] is not None else 1),
            int(row[3] if row[3] is not None else 1),
        )
    except sqlite3.OperationalError:
        try:
            row = db.execute(
                "SELECT next_fetch_gen, committed_fetch_gen FROM paper_sync_meta WHERE paper=?",
                (pid,),
            ).fetchone()
            if row is None:
                return None
            return (int(row[0] or 0), int(row[1] or 0), 1, 1)
        except sqlite3.OperationalError:
            return None


def activate_paper_lifecycle(db, pid: str) -> int:
    """Ensure paper_sync_meta marks pid active=1, bumping lifecycle_id only on 0->1 transitions."""
    if db is None:
        return 1
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _ensure_paper_sync_meta_schema(db)
        meta = _read_paper_sync_meta(db, pid)
        if meta is None:
            db.execute(
                "INSERT INTO paper_sync_meta(paper, next_fetch_gen, committed_fetch_gen, active, lifecycle_id) "
                "VALUES (?, 0, 0, 1, 1)",
                (pid,),
            )
            lifecycle_id = 1
        else:
            _next_gen, _committed_gen, active, cur_lc = meta
            if active == 0:
                lifecycle_id = cur_lc + 1
                db.execute(
                    "UPDATE paper_sync_meta SET active = 1, lifecycle_id = ? WHERE paper = ?",
                    (lifecycle_id, pid),
                )
            else:
                lifecycle_id = cur_lc
        if started_tx:
            db.commit()
        return lifecycle_id
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def get_paper_lifecycle_map(db, pids) -> dict[str, int]:
    """Return {pid: lifecycle_id} for all monitored papers, ensuring each has an active row."""
    if db is None:
        return {pid: 1 for pid in pids}
    result: dict[str, int] = {}
    for pid in pids:
        result[pid] = activate_paper_lifecycle(db, pid)
    return result


def mark_pending_paper_delete(db, pid: str, *, purge_snapshot: bool = True, requested_at: float | None = None) -> None:
    """Phase 1 (Tx1) of crash-recoverable delete: freeze writes via pending_paper_deletes without losing history."""
    if db is None:
        return
    ts = time.time() if requested_at is None else float(requested_at)
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _ensure_paper_sync_meta_schema(db)
        db.execute(
            """INSERT INTO pending_paper_deletes(paper, purge_snapshot, requested_at)
               VALUES (?, ?, ?)
               ON CONFLICT(paper) DO UPDATE SET
                   purge_snapshot = MAX(purge_snapshot, excluded.purge_snapshot),
                   requested_at = excluded.requested_at""",
            (pid, 1 if purge_snapshot else 0, ts),
        )
        if started_tx:
            db.commit()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def clear_pending_paper_delete(db, pid: str) -> None:
    """Compensating Tx / rollback when settings.enc still monitors pid (preserves 100% of history)."""
    if db is None:
        return
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        try:
            db.execute("DELETE FROM pending_paper_deletes WHERE paper=?", (pid,))
        except sqlite3.OperationalError:
            pass
        if started_tx:
            db.commit()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def finalize_paper_delete(db, pid: str, *, purge_snapshot: bool = True) -> int:
    """Phase 2 (Tx2) of crash-recoverable delete: deactivate, tombstone, purge, and clear delete intent atomically."""
    if db is None:
        return 0
    from .account_failover import clear_failover_cooldown
    from .milestone_reminders import cancel_paper_reminders

    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _ensure_paper_sync_meta_schema(db)
        gen = tombstone_paper_generation(db, pid)
        try:
            cancel_paper_reminders(db, pid)
        except sqlite3.OperationalError:
            pass
        try:
            db.execute("DELETE FROM resync_flags WHERE paper=?", (pid,))
        except sqlite3.OperationalError:
            pass
        try:
            db.execute("DELETE FROM outbox WHERE paper_id=?", (pid,))
        except sqlite3.OperationalError:
            pass
        try:
            legacy_rows = db.execute(
                "SELECT id, msg_id, body, reminder_id FROM outbox WHERE COALESCE(paper_id, '') = ''"
            ).fetchall()
            legacy_targets = [
                (oid, str(mid or ""))
                for oid, mid, body, rid in legacy_rows
                if _extract_legacy_outbox_paper_id(body, reminder_id=rid, db=db) == pid
            ]
            for oid, mid in legacy_targets:
                if mid:
                    db.execute("DELETE FROM outbox WHERE id=? AND msg_id=?", (oid, mid))
                else:
                    db.execute("DELETE FROM outbox WHERE id=? AND COALESCE(msg_id, '') = ''", (oid,))
        except sqlite3.OperationalError:
            pass
        if purge_snapshot:
            for sql, params in (
                ("DELETE FROM snapshots WHERE paper=?", (pid,)),
                ("DELETE FROM note_timestamps WHERE paper=?", (pid,)),
                ("DELETE FROM checks WHERE paper=?", (pid,)),
                ("DELETE FROM check_errors WHERE paper=?", (pid,)),
                ("DELETE FROM milestone_reminders WHERE paper=?", (pid,)),
                ("DELETE FROM desktop_events WHERE paper_id=?", (pid,)),
                ("DELETE FROM score_history WHERE paper=?", (pid,)),
                ("DELETE FROM progress_cache WHERE kind='paper' AND key=?", (pid,)),
                ("DELETE FROM progress_cache WHERE kind='paper_schema' AND key LIKE ?", (f"{pid}:%",)),
            ):
                try:
                    db.execute(sql, params)
                except sqlite3.OperationalError:
                    pass
            try:
                clear_failover_cooldown(db, pid)
            except sqlite3.OperationalError:
                pass
        else:
            # Default remove (purge_snapshot=False): preserve historical snapshots while immediately
            # revoking pending/unconsumed desktop events & reminders for the removed paper.
            try:
                db.execute("UPDATE desktop_events SET revoked=1 WHERE paper_id=?", (pid,))
            except sqlite3.OperationalError:
                pass
        db.execute("DELETE FROM pending_paper_deletes WHERE paper=?", (pid,))
        if started_tx:
            db.commit()
        return gen
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def allocate_fetch_generation(db, pid: str, *, expected_lifecycle_id: int | None = None) -> int | None:
    """Atomically allocate a strictly monotonic per-paper fetch generation before reading OpenReview.

    Returns None (rejecting allocation) if the paper has a pending delete, is deactivated
    (active == 0), or does not match expected_lifecycle_id.
    """
    if db is None:
        return 0
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _ensure_paper_sync_meta_schema(db)
        if _has_pending_paper_delete(db, pid):
            if started_tx:
                db.commit()
            return None
        meta = _read_paper_sync_meta(db, pid)
        if meta is not None:
            _next_gen, _committed_gen, active, lifecycle_id = meta
            if active == 0:
                if started_tx:
                    db.commit()
                return None
            if expected_lifecycle_id is not None and int(lifecycle_id) != int(expected_lifecycle_id):
                if started_tx:
                    db.commit()
                return None
            db.execute(
                "UPDATE paper_sync_meta SET next_fetch_gen = next_fetch_gen + 1 WHERE paper=?",
                (pid,),
            )
        else:
            if expected_lifecycle_id is not None and int(expected_lifecycle_id) != 1:
                if started_tx:
                    db.commit()
                return None
            db.execute(
                "INSERT INTO paper_sync_meta(paper, next_fetch_gen, committed_fetch_gen, active, lifecycle_id) "
                "VALUES (?, 1, 0, 1, 1)",
                (pid,),
            )
        row = db.execute(
            "SELECT next_fetch_gen FROM paper_sync_meta WHERE paper=?",
            (pid,),
        ).fetchone()
        gen = int(row[0]) if row else 1
        if started_tx:
            db.commit()
        return gen
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _read_committed_fetch_gen(db, pid: str) -> int:
    meta = _read_paper_sync_meta(db, pid)
    return meta[1] if meta is not None else 0


def _is_paper_irreversibly_inactive(
    db,
    pid: str,
    *,
    expected_lifecycle_id: int | None = None,
) -> bool:
    """Return True iff paper_sync_meta proves pid was deactivated or moved to a newer lifecycle.

    Deliberately ignores reversible pending_paper_deletes (Tx1 before os.replace) so callers
    can distinguish pause/defer from irreversible deletion/revocation.
    """
    if db is None or not pid:
        return False
    meta = _read_paper_sync_meta(db, pid)
    if meta is not None:
        _next_gen, _committed_gen, active, lifecycle_id = meta
        if active == 0:
            return True
        if expected_lifecycle_id is not None and int(lifecycle_id) != int(expected_lifecycle_id):
            return True
        return False
    if expected_lifecycle_id is not None and int(expected_lifecycle_id) != 1:
        return True
    return False


def is_fetch_generation_current(
    db,
    pid: str,
    fetch_gen: int | None,
    *,
    expected_lifecycle_id: int | None = None,
    require_latest_gen: bool = False,
) -> bool:
    """Return True iff pid is active, has no pending delete, matches lifecycle_id, and fetch_gen is current."""
    if db is None:
        return True
    if _has_pending_paper_delete(db, pid):
        return False
    meta = _read_paper_sync_meta(db, pid)
    if meta is not None:
        next_gen, committed_gen, active, lifecycle_id = meta
        if active == 0:
            return False
        if expected_lifecycle_id is not None and int(lifecycle_id) != int(expected_lifecycle_id):
            return False
        if fetch_gen is not None:
            g = int(fetch_gen)
            if g < committed_gen:
                return False
            if require_latest_gen and g < next_gen:
                return False
    else:
        if expected_lifecycle_id is not None and int(expected_lifecycle_id) != 1:
            return False
    return True


@contextmanager
def hold_paper_commit_lock(
    db,
    pid: str,
    fetch_gen: int | None,
    *,
    expected_lifecycle_id: int | None = None,
):
    """Hold SQLite BEGIN IMMEDIATE write exclusion across a coordinated settings.enc commit.

    Callers MUST obey the universal lock order: acquire settings.lock (Level 1) BEFORE entering
    hold_paper_commit_lock (Level 2) so cross-process deadlocks are impossible.
    """
    if db is None:
        yield True
        return
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    allowed = False
    try:
        allowed = is_fetch_generation_current(
            db,
            pid,
            fetch_gen,
            expected_lifecycle_id=expected_lifecycle_id,
            require_latest_gen=True,
        )
        yield allowed
        if started_tx and db.in_transaction:
            if allowed:
                db.commit()
            else:
                db.rollback()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _advance_committed_fetch_gen(db, pid: str, fetch_gen: int | None) -> None:
    if fetch_gen is None:
        return
    gen = int(fetch_gen)
    try:
        db.execute(
            """INSERT INTO paper_sync_meta(paper, next_fetch_gen, committed_fetch_gen, active, lifecycle_id)
               VALUES (?, ?, ?, 1, 1)
               ON CONFLICT(paper) DO UPDATE SET
                   next_fetch_gen = MAX(next_fetch_gen, excluded.next_fetch_gen),
                   committed_fetch_gen = MAX(committed_fetch_gen, excluded.committed_fetch_gen)""",
            (pid, gen, gen),
        )
    except sqlite3.OperationalError:
        try:
            db.execute(
                """INSERT INTO paper_sync_meta(paper, next_fetch_gen, committed_fetch_gen)
                   VALUES (?, ?, ?)
                   ON CONFLICT(paper) DO UPDATE SET
                       next_fetch_gen = MAX(next_fetch_gen, excluded.next_fetch_gen),
                       committed_fetch_gen = MAX(committed_fetch_gen, excluded.committed_fetch_gen)""",
                (pid, gen, gen),
            )
        except sqlite3.OperationalError:
            pass


def tombstone_paper_generation(db, pid: str) -> int:
    """Monotonically advance tombstone, set active=0, and bump lifecycle_id when removing/purging a paper.

    Caller owns transaction boundaries when already inside BEGIN IMMEDIATE; otherwise acquires
    BEGIN IMMEDIATE. Never deletes the paper_sync_meta row, so any pre-removal worker or in-flight
    request is rejected whether the paper stays removed or is re-added later.
    """
    if db is None:
        return 0
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _ensure_paper_sync_meta_schema(db)
        db.execute(
            """INSERT INTO paper_sync_meta(paper, next_fetch_gen, committed_fetch_gen, active, lifecycle_id)
               VALUES (?, 1, 1, 0, 2)
               ON CONFLICT(paper) DO UPDATE SET
                   next_fetch_gen = MAX(next_fetch_gen, committed_fetch_gen) + 1,
                   committed_fetch_gen = MAX(next_fetch_gen, committed_fetch_gen) + 1,
                   active = 0,
                   lifecycle_id = lifecycle_id + 1""",
            (pid,),
        )
        row = db.execute(
            "SELECT committed_fetch_gen FROM paper_sync_meta WHERE paper=?",
            (pid,),
        ).fetchone()
        gen = int(row[0]) if row else 1
        if started_tx:
            db.commit()
        return gen
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _ensure_note_timestamps_columns(db):
    cols = {row[1] for row in db.execute("PRAGMA table_info(note_timestamps)").fetchall()}
    if "content_hash" not in cols:
        try:
            db.execute("ALTER TABLE note_timestamps ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def _max_ts(a, b):
    if a is not None and b is not None:
        return max(a, b)
    return b if b is not None else a


def save_note_timestamps(db, pid, snapshot, *, previous_snapshot=None):
    """Persist per-note OpenReview timestamps in note_timestamps (caller owns transaction).

    Creation timestamps (cdate/tcdate) may be preserved across edits when omitted by an
    incoming payload, whereas modification timestamps (mdate/tmdate) are only inherited when
    the note's semantic content version did not change—preventing a stale tmdate from masking
    a newer mdate after a genuine edit. Each row also records content_hash so readers never
    attach stale note_timestamps onto a body modified externally by a legacy v0.1.3 worker.
    """
    if db is None or not isinstance(snapshot, dict):
        return 0
    has_hash_col = True
    try:
        existing = {
            row[0]: (row[1], row[2], row[3], row[4], row[5] or "")
            for row in db.execute(
                "SELECT note_id, cdate, tcdate, mdate, tmdate, content_hash FROM note_timestamps WHERE paper=?",
                (pid,),
            ).fetchall()
        }
    except sqlite3.OperationalError:
        has_hash_col = False
        try:
            existing = {
                row[0]: (row[1], row[2], row[3], row[4], "")
                for row in db.execute(
                    "SELECT note_id, cdate, tcdate, mdate, tmdate FROM note_timestamps WHERE paper=?",
                    (pid,),
                ).fetchall()
            }
        except sqlite3.OperationalError:
            return 0

    incoming = extract_note_timestamps(snapshot)
    writes = 0
    for nid, note in snapshot.items():
        if not isinstance(note, dict):
            continue
        prev = existing.get(nid)
        inc_c, inc_tc, inc_m, inc_tm = incoming.get(nid, (None, None, None, None))
        prev_c, prev_tc, prev_m, prev_tm, prev_hash = prev or (None, None, None, None, "")
        note_hash = _semantic_note_hash(note)

        prev_note = previous_snapshot.get(nid) if isinstance(previous_snapshot, dict) else None
        same_content_version = (
            prev_note is not None
            and notes_semantically_equal(prev_note, note)
        )
        hash_proven_same_version = bool(prev_hash) and (
            prev_hash == note_hash
            or prev_hash == _legacy_semantic_note_hash(note)
            or (same_content_version and prev_hash == _legacy_semantic_note_hash(prev_note))
        )
        merged_c = inc_c if inc_c is not None else prev_c
        merged_tc = inc_tc if inc_tc is not None else prev_tc
        if same_content_version and hash_proven_same_version:
            merged_m = _max_ts(prev_m, inc_m)
            merged_tm = _max_ts(prev_tm, inc_tm)
        else:
            # Never inherit mdate/tmdate unless note_timestamps proves the stored row belongs
            # to the exact same semantic content hash (prevents re-binding stale tmdate after
            # an external legacy v0.1.3 writer updated snapshots.body).
            merged_m = inc_m
            merged_tm = inc_tm
        merged = (merged_c, merged_tc, merged_m, merged_tm)

        if any(v is not None for v in merged):
            target_tuple = (*merged, note_hash) if has_hash_col else (*merged, "")
            if prev != target_tuple:
                if has_hash_col:
                    db.execute(
                        """INSERT INTO note_timestamps(paper, note_id, cdate, tcdate, mdate, tmdate, content_hash)
                           VALUES (?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(paper, note_id) DO UPDATE SET
                               cdate=excluded.cdate,
                               tcdate=excluded.tcdate,
                               mdate=excluded.mdate,
                               tmdate=excluded.tmdate,
                               content_hash=excluded.content_hash""",
                        (pid, nid, *merged, note_hash),
                    )
                else:
                    db.execute(
                        """INSERT INTO note_timestamps(paper, note_id, cdate, tcdate, mdate, tmdate)
                           VALUES (?, ?, ?, ?, ?, ?)
                           ON CONFLICT(paper, note_id) DO UPDATE SET
                               cdate=excluded.cdate,
                               tcdate=excluded.tcdate,
                               mdate=excluded.mdate,
                               tmdate=excluded.tmdate""",
                        (pid, nid, *merged),
                    )
                writes += 1
        elif prev is not None:
            db.execute("DELETE FROM note_timestamps WHERE paper=? AND note_id=?", (pid, nid))
            writes += 1

    stale = set(existing) - set(snapshot)
    for nid in stale:
        db.execute("DELETE FROM note_timestamps WHERE paper=? AND note_id=?", (pid, nid))
        writes += 1
    return writes


@contextmanager
def read_transaction(db):
    """Hold a single SQLite read snapshot across multiple SELECT queries to prevent torn reads."""
    if db is None or db.in_transaction:
        yield db
        return
    started = False
    try:
        db.execute("BEGIN")
        started = True
    except sqlite3.OperationalError:
        started = False
    try:
        yield db
    finally:
        if started and db.in_transaction:
            try:
                db.rollback()
            except sqlite3.OperationalError:
                pass


def _load_note_timestamps_with_hashes(db, pid):
    """Load persisted OpenReview timestamps and optional content_hash per note."""
    if db is None:
        return {}, {}
    try:
        rows = db.execute(
            "SELECT note_id, cdate, tcdate, mdate, tmdate, content_hash FROM note_timestamps WHERE paper=?",
            (pid,),
        ).fetchall()
    except sqlite3.OperationalError:
        try:
            rows = [
                (*row, "")
                for row in db.execute(
                    "SELECT note_id, cdate, tcdate, mdate, tmdate FROM note_timestamps WHERE paper=?",
                    (pid,),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            return {}, {}
    ts_map = {}
    hashes = {}
    for nid, cdate, tcdate, mdate, tmdate, content_hash in rows:
        entry = {}
        for key, val in (("cdate", cdate), ("tcdate", tcdate), ("mdate", mdate), ("tmdate", tmdate)):
            cleaned = _clean_timestamp_ms(val)
            if cleaned is not None:
                entry[key] = cleaned
        if entry:
            ts_map[nid] = entry
            if content_hash:
                hashes[nid] = str(content_hash)
    return ts_map, hashes


def load_note_timestamps(db, pid):
    """Load persisted OpenReview timestamps for a paper; degrades cleanly if table absent."""
    ts_map, _hashes = _load_note_timestamps_with_hashes(db, pid)
    return ts_map


def _merge_timestamps_into_snapshot(snapshot, ts_map, *, content_hashes=None):
    if not isinstance(snapshot, dict) or not snapshot or not ts_map:
        return snapshot
    hashes = content_hashes or {}
    hydrated = {}
    for nid, note in snapshot.items():
        if isinstance(note, dict) and nid in ts_map:
            merged = dict(note)
            stored_hash = hashes.get(nid) or ""
            version_matches = (
                (not stored_hash)
                or (stored_hash == _semantic_note_hash(note))
                or (stored_hash == _legacy_semantic_note_hash(note))
            )
            for key, val in ts_map[nid].items():
                cleaned = _clean_timestamp_ms(val)
                if cleaned is None:
                    continue
                if version_matches:
                    # Prefer valid note_timestamps values over compatibility mdate retained in snapshots.body.
                    merged[key] = cleaned
                elif key in ("cdate", "tcdate") and _clean_timestamp_ms(merged.get(key)) is None:
                    # If snapshots.body was edited externally (e.g. legacy v0.1.3 worker), keep creation
                    # timestamps only and never stamp stale mdate/tmdate from a prior content version.
                    merged[key] = cleaned
            hydrated[nid] = merged
        else:
            hydrated[nid] = note
    return hydrated


def hydrate_snapshot_timestamps(db, pid, snapshot):
    """Merge persisted note_timestamps into a snapshot copy for display and score history."""
    if db is None or not isinstance(snapshot, dict) or not snapshot:
        return snapshot
    ts_map, content_hashes = _load_note_timestamps_with_hashes(db, pid)
    return _merge_timestamps_into_snapshot(snapshot, ts_map, content_hashes=content_hashes)


def load_snapshot(db, pid, *, hydrate=True):
    """Load a paper's snapshot, optionally hydrated with note_timestamps."""
    if db is None:
        return {}
    try:
        row = db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()
    except sqlite3.OperationalError:
        return {}
    if not row or not row[0]:
        return {}
    try:
        snap = json.loads(row[0])
    except (TypeError, ValueError):
        return {}
    if not isinstance(snap, dict):
        return {}
    return hydrate_snapshot_timestamps(db, pid, snap) if hydrate else snap


def load_all_snapshots(db, *, hydrate=True):
    """Load all paper snapshots, optionally bulk-hydrated with note_timestamps."""
    if db is None:
        return {}
    try:
        rows = db.execute("SELECT paper, body FROM snapshots").fetchall()
    except sqlite3.OperationalError:
        return {}
    snapshots = {}
    for pid, raw_body in rows:
        try:
            snap = json.loads(raw_body)
        except (TypeError, ValueError):
            continue
        if isinstance(snap, dict):
            snapshots[pid] = snap
    if not hydrate or not snapshots:
        return snapshots
    ts_by_paper = {}
    hashes_by_paper = {}
    try:
        ts_rows = db.execute(
            "SELECT paper, note_id, cdate, tcdate, mdate, tmdate, content_hash FROM note_timestamps"
        ).fetchall()
    except sqlite3.OperationalError:
        try:
            ts_rows = [
                (*row, "")
                for row in db.execute(
                    "SELECT paper, note_id, cdate, tcdate, mdate, tmdate FROM note_timestamps"
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            return snapshots
    for pid, nid, cdate, tcdate, mdate, tmdate, content_hash in ts_rows:
        entry = {}
        for key, val in (("cdate", cdate), ("tcdate", tcdate), ("mdate", mdate), ("tmdate", tmdate)):
            cleaned = _clean_timestamp_ms(val)
            if cleaned is not None:
                entry[key] = cleaned
        if entry:
            ts_by_paper.setdefault(pid, {})[nid] = entry
            if content_hash:
                hashes_by_paper.setdefault(pid, {})[nid] = str(content_hash)
    return {
        pid: _merge_timestamps_into_snapshot(
            snap,
            ts_by_paper.get(pid),
            content_hashes=hashes_by_paper.get(pid),
        )
        for pid, snap in snapshots.items()
    }


def migrate_snapshot_timestamps(db):
    """Idempotently extract v0.1.4 snapshot timestamps to note_timestamps inside BEGIN IMMEDIATE + CAS."""
    if db is None:
        return 0
    try:
        rows = db.execute("SELECT paper, body FROM snapshots").fetchall()
    except sqlite3.OperationalError:
        return 0
    if not any(
        isinstance(raw_body, str) and any(f'"{k}":' in raw_body for k in EXTRA_TIMESTAMP_KEYS)
        for _pid, raw_body in rows
    ):
        return 0

    if db.in_transaction:
        db.commit()
    migrated = 0
    db.execute("BEGIN IMMEDIATE")
    try:
        current_rows = db.execute("SELECT paper, body FROM snapshots").fetchall()
        for pid, raw_body in current_rows:
            try:
                snap = json.loads(raw_body)
            except (TypeError, ValueError):
                continue
            if not isinstance(snap, dict):
                continue
            has_extra = any(
                isinstance(note, dict) and any(k in note for k in EXTRA_TIMESTAMP_KEYS)
                for note in snap.values()
            )
            if not has_extra:
                continue
            normalized_body = canonical(strip_extra_timestamps(snap))
            cur = db.execute(
                "UPDATE snapshots SET body=? WHERE paper=? AND body=?",
                (normalized_body, pid, raw_body),
            )
            if cur.rowcount == 1:
                save_note_timestamps(db, pid, snap, previous_snapshot=snap)
                migrated += 1
        db.commit()
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise
    return migrated


def notes_equal_ignoring_timestamp_backfill(old, new):
    """Backward-compatible alias for semantic note equality ignoring volatile timestamps."""
    return notes_semantically_equal(old, new)


def _is_timestamp_metadata_backfill_only(before, after):
    """Backward-compatible alias for semantic snapshot equality ignoring volatile timestamps."""
    return snapshots_semantically_equal(before, after)


def fetch_snapshot(pid, with_context=False, *, credentials=None, allow_login=True):
    # The SDK prints response bodies on retries; these can contain private data.
    with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
        return _fetch_snapshot(pid, with_context, credentials=credentials, allow_login=allow_login)


def _fetch_snapshot(pid, with_context=False, *, credentials=None, allow_login=True):
    # Reuse each account's encrypted session; read authentication errors refresh it once.
    from .openreview_sessions import ReadClient
    from .monitor_accounts import credentials_for_paper
    if credentials is None:
        username, password = credentials_for_paper(pid)
    else:
        username, password = credentials
    client = ReadClient(
        username=username,
        password=password,
        interactive=False,
        allow_login=allow_login,
    )
    root = client.get_note(pid)
    if root.forum != pid:
        raise ValueError("Configure the submission forum ID, not a reply ID")
    notes = client.get_all_notes(forum=pid)
    if not notes:
        raise ValueError("OpenReview returned an empty forum note list")
    notes_by_id = {n.id: _serialize_note(n) for n in notes}
    if root.id not in notes_by_id:
        raise ValueError("OpenReview forum note list omitted the submission root note")
    notes_by_id[root.id] = _serialize_note(root)
    return (notes_by_id, client, root) if with_context else notes_by_id


def _confirm_if_unexpected_root_only(db, pid: str, snapshot: dict, client, root):
    """When prior snapshot had replies/reviews and a fetch suddenly returns only root, re-fetch once to confirm."""
    if not isinstance(snapshot, dict) or len(snapshot) != 1 or pid not in snapshot or client is None or root is None:
        return snapshot
    if db is None:
        return snapshot
    try:
        row = db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()
        if not row or not row[0]:
            return snapshot
        prev = json.loads(row[0])
    except (sqlite3.Error, TypeError, ValueError):
        return snapshot
    if not isinstance(prev, dict) or len(prev) <= 1:
        return snapshot
    # Previous snapshot had non-root notes (reviews/replies); verify once before accepting disappearance.
    retry_notes = client.get_all_notes(forum=pid)
    if not retry_notes:
        raise ValueError("OpenReview returned an empty forum note list on verification re-fetch")
    retry_by_id = {n.id: _serialize_note(n) for n in retry_notes}
    if root.id not in retry_by_id:
        raise ValueError("OpenReview forum note list omitted the submission root note on verification re-fetch")
    retry_by_id[root.id] = _serialize_note(root)
    return retry_by_id


def _supports_credential_fetch():
    """Respect legacy 2-arg test stubs on fetch_snapshot without bypassing them to live network."""
    try:
        sig = inspect.signature(fetch_snapshot)
    except (TypeError, ValueError):
        return False
    return "credentials" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )


def _fetch_for_failover(pid, creds, allow_login):
    return fetch_snapshot(pid, with_context=True, credentials=creds, allow_login=allow_login)


def describe_change(pid, before, after, *, lang=None):
    t = notification_copy(lang)
    lines = [t["describe_header"], t["worker_alert_paper"].format(pid=pid)]
    for nid, note in sorted(after.items()):
        old = before.get(nid)
        if notes_equal_ignoring_timestamp_backfill(old, note):
            continue
        kind = "/".join(note.get("invitations") or [note.get("invitation", "Note")])
        action = t["action_added"] if old is None else t["action_modified"]
        lines.append(f"{action}{kind.split('/')[-1]} ({nid})")
        content = note.get("content", {})
        old_content = (old or {}).get("content", {})
        for key, raw in content.items():
            if old is not None and old_content.get(key) == raw:
                continue
            val = raw.get("value") if isinstance(raw, dict) else raw
            old_val = old_content.get(key)
            if isinstance(old_val, dict):
                old_val = old_val.get("value")
            prefix = f"{old_val} → " if old is not None and old_val is not None else ""
            lines.append(f"  {key}: {prefix}{str(val)[:350]}")
        if old:
            removed = sorted(set(old_content) - set(content))
            if removed:
                lines.append("  " + t["removed_fields"] + ", ".join(removed))
    for nid in sorted(set(before) - set(after)):
        lines.append(t["describe_removed"].format(nid=nid))
    # Keep below Feishu's message size limit, including multi-byte UTF-8 text.
    body = "\n".join(lines)
    if len(body) > 5000:
        body = body[:5000] + t["describe_more"]
    return body + f"\nhttps://openreview.net/forum?id={pid}"


def send_feishu(message):
    webhook = os.environ["FEISHU_WEBHOOK_URL"]
    payload = {"msg_type": "interactive", "card": decode_card(message)}
    secret = os.getenv("FEISHU_SECRET", "")
    if secret:
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{secret}".encode()
        payload.update(timestamp=timestamp, sign=base64.b64encode(
            hmac.new(key, b"", hashlib.sha256).digest()).decode())
    request = Request(webhook, data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
    except Exception:
        # Never include the request URL, credentials or review content in logs.
        raise RuntimeError("Feishu transport failed") from None
    code = result.get("code", result.get("StatusCode"))
    if code != 0:
        raise RuntimeError(f"Feishu rejected message (code={code})")


def _apply_outbox_paper_backfill(db, updates: list[tuple[str, int, int, str]]) -> int:
    """Apply legacy outbox paper_id/lifecycle_id backfill with strict (id, msg_id, empty paper_id) CAS.

    Because shipped v0.1.3/v0.1.4 databases created outbox with INTEGER PRIMARY KEY (without
    AUTOINCREMENT), row IDs can be reused after queue drain. Requiring msg_id match ensures a
    stale backfill can NEVER clobber a newly inserted notification that reused an old row id.
    """
    if not updates:
        return 0
    updated_count = 0
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        for extracted_pid, lc, oid, msg_id in updates:
            cur = db.execute(
                """UPDATE outbox
                   SET paper_id=?,
                       lifecycle_id=CASE WHEN lifecycle_id <= 0 THEN ? ELSE lifecycle_id END
                   WHERE id=?
                     AND msg_id=?
                     AND COALESCE(paper_id, '') = ''""",
                (extracted_pid, lc, oid, msg_id),
            )
            updated_count += cur.rowcount
        if started_tx:
            db.commit()
        return updated_count
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _migrate_outbox_paper_ownership(db) -> int:
    """Backfill paper_id & lifecycle_id for legacy v0.1.0-v0.1.4 outbox rows using immutable msg_id CAS."""
    untagged = db.execute(
        """SELECT id, msg_id, body, reminder_id, lifecycle_id
           FROM outbox
           WHERE COALESCE(msg_id, '') != ''
             AND COALESCE(paper_id, '') = ''"""
    ).fetchall()
    if not untagged:
        return 0
    updates: list[tuple[str, int, int, str]] = []
    for oid, msg_id, body, rid, cur_lc in untagged:
        extracted_pid = _extract_legacy_outbox_paper_id(body, reminder_id=rid, db=db)
        if not extracted_pid:
            continue
        lc = int(cur_lc or 0)
        if lc <= 0:
            meta = _read_paper_sync_meta(db, extracted_pid)
            lc = int(meta[3]) if meta is not None else 1
        updates.append((extracted_pid, lc, int(oid), str(msg_id)))
    return _apply_outbox_paper_backfill(db, updates)


def channel_config_hash(ch: dict) -> str:
    """Deterministic SHA-256 digest of a channel's destination identity and transport config."""
    if not isinstance(ch, dict):
        return ""
    payload = {
        "id": str(ch.get("id") or ""),
        "type": str(ch.get("type") or ""),
        "enabled": bool(ch.get("enabled", True)),
        "config": ch.get("config") if isinstance(ch.get("config"), dict) else {},
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_channel_hashes(cfg: dict) -> dict[str, str]:
    """Return {channel_id: sha256_config_digest} for all enabled channels in `cfg`."""
    from .notifiers import get_enabled_channels
    hashes: dict[str, str] = {}
    for ch in get_enabled_channels(cfg if isinstance(cfg, dict) else {}):
        cid = str(ch.get("id") or "")
        if cid:
            hashes[cid] = channel_config_hash(ch)
    return hashes


def settings_routing_fingerprint(cfg: dict) -> str:
    """Deterministic SHA-256 fingerprint of all channel routing & destination config in `cfg`."""
    safe_cfg = cfg if isinstance(cfg, dict) else {}
    hashes = compute_channel_hashes(safe_cfg)
    payload = {
        "enabled_channel_ids": sorted(hashes.keys()),
        "channel_hashes": hashes,
        "feishu_enabled": bool(safe_cfg.get("feishu_enabled", True)),
        "webhook": str(safe_cfg.get("webhook") or ""),
        "feishu_secret": str(safe_cfg.get("feishu_secret") or ""),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _ensure_channel_routing_schema(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS channel_routing_state (
               id INTEGER PRIMARY KEY CHECK (id = 1),
               channel_config_gen INTEGER NOT NULL DEFAULT 0,
               enabled_channel_ids_json TEXT NOT NULL DEFAULT '[]',
               settings_dir_managed INTEGER NOT NULL DEFAULT 0,
               updated_at REAL NOT NULL DEFAULT 0,
               channel_hashes_json TEXT NOT NULL DEFAULT '{}',
               synced_fingerprint TEXT NOT NULL DEFAULT ''
           )"""
    )
    cols = {row[1] for row in db.execute("PRAGMA table_info(channel_routing_state)").fetchall()}
    for col, ddl in (
        ("channel_hashes_json", "ALTER TABLE channel_routing_state ADD COLUMN channel_hashes_json TEXT NOT NULL DEFAULT '{}'"),
        ("synced_fingerprint", "ALTER TABLE channel_routing_state ADD COLUMN synced_fingerprint TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cols:
            try:
                db.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    db.execute(
        """CREATE TABLE IF NOT EXISTS pending_channel_sync (
               id INTEGER PRIMARY KEY CHECK (id = 1),
               target_fingerprint TEXT NOT NULL,
               previous_fingerprint TEXT NOT NULL DEFAULT '',
               old_enabled_ids_json TEXT NOT NULL DEFAULT '[]',
               new_enabled_ids_json TEXT NOT NULL DEFAULT '[]',
               new_channel_hashes_json TEXT NOT NULL DEFAULT '{}',
               removed_ids_json TEXT NOT NULL DEFAULT '[]',
               created_at REAL NOT NULL DEFAULT 0
           )"""
    )
    pcols = {row[1] for row in db.execute("PRAGMA table_info(pending_channel_sync)").fetchall()}
    if "previous_fingerprint" not in pcols:
        try:
            db.execute("ALTER TABLE pending_channel_sync ADD COLUMN previous_fingerprint TEXT NOT NULL DEFAULT ''")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def read_channel_routing_state(db) -> dict | None:
    """Return authoritative SQLite channel routing state or None if unmanaged/absent."""
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT channel_config_gen, enabled_channel_ids_json, settings_dir_managed, "
            "channel_hashes_json, synced_fingerprint "
            "FROM channel_routing_state WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        try:
            legacy = db.execute(
                "SELECT channel_config_gen, enabled_channel_ids_json, settings_dir_managed "
                "FROM channel_routing_state WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if legacy is None:
            return None
        row = (legacy[0], legacy[1], legacy[2], "{}", "")
    if row is None:
        return None
    try:
        parsed_ids = json.loads(row[1] or "[]")
        enabled_ids = [str(cid) for cid in parsed_ids if isinstance(cid, str) and cid]
    except (TypeError, ValueError):
        enabled_ids = []
    try:
        parsed_hashes = json.loads(row[3] or "{}")
        channel_hashes = (
            {str(k): str(v) for k, v in parsed_hashes.items() if isinstance(k, str) and k}
            if isinstance(parsed_hashes, dict)
            else {}
        )
    except (TypeError, ValueError):
        channel_hashes = {}
    return {
        "channel_config_gen": int(row[0] or 0),
        "enabled_channel_ids": enabled_ids,
        "settings_dir_managed": bool(row[2]),
        "channel_hashes": channel_hashes,
        "synced_fingerprint": str(row[4] or ""),
    }


def read_pending_channel_sync(db) -> dict | None:
    """Return any crash/commit-interrupted 2-phase channel sync intent, or None."""
    if db is None:
        return None
    try:
        row = db.execute(
            "SELECT target_fingerprint, old_enabled_ids_json, new_enabled_ids_json, "
            "new_channel_hashes_json, removed_ids_json, created_at, previous_fingerprint "
            "FROM pending_channel_sync WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        try:
            legacy = db.execute(
                "SELECT target_fingerprint, old_enabled_ids_json, new_enabled_ids_json, "
                "new_channel_hashes_json, removed_ids_json, created_at "
                "FROM pending_channel_sync WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if legacy is None:
            return None
        row = (*legacy, "")
    if row is None:
        return None
    def _loads(text, default):
        try:
            val = json.loads(text)
            return val if isinstance(val, type(default)) else default
        except (TypeError, ValueError):
            return default
    return {
        "target_fingerprint": str(row[0] or ""),
        "previous_fingerprint": str(row[6] or ""),
        "old_enabled_ids": [str(x) for x in _loads(row[1], []) if isinstance(x, str) and x],
        "new_enabled_ids": [str(x) for x in _loads(row[2], []) if isinstance(x, str) and x],
        "new_channel_hashes": {
            str(k): str(v)
            for k, v in _loads(row[3], {}).items()
            if isinstance(k, str) and k
        },
        "removed_ids": [str(x) for x in _loads(row[4], []) if isinstance(x, str) and x],
        "created_at": float(row[5] or 0.0),
    }


def has_pending_channel_sync(db) -> bool:
    if db is None:
        return False
    try:
        row = db.execute("SELECT 1 FROM pending_channel_sync WHERE id = 1").fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def mark_pending_channel_sync(
    db,
    *,
    target_fingerprint: str,
    previous_fingerprint: str = "",
    old_enabled_ids: list[str],
    new_enabled_ids: list[str],
    new_channel_hashes: dict[str, str],
    removed_ids: set[str] | list[str] | None = None,
    now: float | None = None,
) -> None:
    """Tx1 of 2-phase channel publish: record pending sync intent BEFORE os.replace(settings.enc)."""
    _ensure_channel_routing_schema(db)
    now_ts = float(time.time() if now is None else now)
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        db.execute(
            """INSERT INTO pending_channel_sync(
                   id, target_fingerprint, previous_fingerprint, old_enabled_ids_json,
                   new_enabled_ids_json, new_channel_hashes_json, removed_ids_json, created_at
               ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(id) DO UPDATE SET
                   target_fingerprint=excluded.target_fingerprint,
                   previous_fingerprint=excluded.previous_fingerprint,
                   old_enabled_ids_json=excluded.old_enabled_ids_json,
                   new_enabled_ids_json=excluded.new_enabled_ids_json,
                   new_channel_hashes_json=excluded.new_channel_hashes_json,
                   removed_ids_json=excluded.removed_ids_json,
                   created_at=excluded.created_at""",
            (
                str(target_fingerprint or ""),
                str(previous_fingerprint or ""),
                json.dumps(list(old_enabled_ids or []), separators=(",", ":")),
                json.dumps(list(new_enabled_ids or []), separators=(",", ":")),
                json.dumps(dict(new_channel_hashes or {}), sort_keys=True, separators=(",", ":")),
                json.dumps(sorted(str(x) for x in (removed_ids or ()) if x), separators=(",", ":")),
                now_ts,
            ),
        )
        if started_tx:
            db.commit()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def clear_pending_channel_sync(db) -> None:
    """Compensating Tx: remove pending_channel_sync intent when settings.enc os.replace did not occur."""
    if db is None:
        return
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        db.execute("DELETE FROM pending_channel_sync WHERE id = 1")
        if started_tx:
            db.commit()
    except sqlite3.OperationalError:
        if started_tx and db.in_transaction:
            db.rollback()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _prune_claimable_outbox_rows_in_tx(
    db,
    *,
    channel_ids: set[str],
    now: float | None = None,
    preserve_legacy_env_cli: bool = True,
) -> int:
    """Delete matching outbox rows that are unleased or whose lease is expired/dead (caller holds tx + dispatch lock)."""
    if not channel_ids:
        return 0
    now_ts = float(time.time() if now is None else now)
    cur_boot_id = get_system_boot_id()
    now_mono = time.monotonic()
    placeholders = ",".join("?" for _ in channel_ids)
    try:
        rows = db.execute(
            f"""SELECT id, channel_id, next_try, lease_token, lease_boot_id, lease_pid,
                       lease_mono_until, lease_owner_start, routing_source
                FROM outbox
                WHERE channel_id IN ({placeholders})""",
            tuple(channel_ids),
        ).fetchall()
    except sqlite3.OperationalError:
        rows = db.execute(
            f"""SELECT id, channel_id, next_try, lease_token, lease_boot_id, lease_pid,
                       lease_mono_until, lease_owner_start, ''
                FROM outbox
                WHERE channel_id IN ({placeholders})""",
            tuple(channel_ids),
        ).fetchall()
    deleted = 0
    for (
        oid,
        cid,
        next_try,
        lease_token,
        lease_boot_id,
        lease_pid,
        lease_mono_until,
        lease_owner_start,
        routing_source,
    ) in rows:
        if preserve_legacy_env_cli and cid == "" and str(routing_source or "") == "legacy_env_cli":
            continue
        # When caller holds outbox_dispatch_lock, NO transport is inside the pre-transport gate.
        # Delete unleased rows AND rows with expired/dead leases (and also any unrouted '' row
        # with an invalid/stale pre-transport lease).
        can_delete = (not lease_token) or _is_outbox_row_claimable(
            next_try,
            now_ts,
            lease_token or "",
            lease_boot_id or "",
            int(lease_pid or 0),
            float(lease_mono_until or 0.0),
            cur_boot_id=cur_boot_id,
            now_mono=now_mono,
            lease_owner_start=lease_owner_start or "",
        )
        if can_delete:
            cur = db.execute(
                "DELETE FROM outbox WHERE id=? AND COALESCE(lease_token, '')=?",
                (oid, lease_token or ""),
            )
            deleted += int(cur.rowcount or 0)
    return deleted


def sync_channel_routing_state_in_tx(
    db,
    *,
    enabled_channel_ids: list[str],
    channel_hashes: dict[str, str] | None = None,
    synced_fingerprint: str = "",
    settings_dir_managed: bool = True,
    old_enabled_ids: list[str] | None = None,
    prune_removed_ids: set[str] | None = None,
    now: float | None = None,
) -> tuple[int, int]:
    """Atomically advance channel_config_gen, persist enabled channels & config hashes, and prune stale outbox rows.

    Caller MUST hold Level 1 (settings.lock) -> Level 2 (outbox_dispatch.lock) -> Level 3 (BEGIN IMMEDIATE).
    Returns (new_channel_config_gen, pruned_outbox_count).
    """
    _ensure_channel_routing_schema(db)
    now_ts = float(time.time() if now is None else now)
    prev = read_channel_routing_state(db)
    prev_gen = prev["channel_config_gen"] if prev else 0
    prev_enabled = prev["enabled_channel_ids"] if prev else []
    prev_managed = prev["settings_dir_managed"] if prev else False
    prev_hashes = prev.get("channel_hashes", {}) if prev else {}
    prev_fp = prev.get("synced_fingerprint", "") if prev else ""

    clean_new = list(dict.fromkeys(str(cid) for cid in (enabled_channel_ids or []) if isinstance(cid, str) and cid))
    clean_hashes = (
        {cid: str(channel_hashes.get(cid) or "") for cid in clean_new}
        if isinstance(channel_hashes, dict)
        else {cid: str(prev_hashes.get(cid) or "") for cid in clean_new if cid in prev_hashes}
    )
    eff_old = list(prev_enabled) if old_enabled_ids is None else [str(cid) for cid in old_enabled_ids if cid]
    changed = (
        (prev is None)
        or (clean_new != prev_enabled)
        or (clean_hashes != prev_hashes)
        or (bool(settings_dir_managed) != prev_managed)
        or (bool(synced_fingerprint) and synced_fingerprint != prev_fp)
    )
    next_gen = prev_gen + 1 if changed else prev_gen

    db.execute(
        """INSERT INTO channel_routing_state(
               id, channel_config_gen, enabled_channel_ids_json, settings_dir_managed,
               updated_at, channel_hashes_json, synced_fingerprint
           ) VALUES (1, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
               channel_config_gen=excluded.channel_config_gen,
               enabled_channel_ids_json=excluded.enabled_channel_ids_json,
               settings_dir_managed=excluded.settings_dir_managed,
               updated_at=excluded.updated_at,
               channel_hashes_json=excluded.channel_hashes_json,
               synced_fingerprint=excluded.synced_fingerprint""",
        (
            next_gen,
            json.dumps(clean_new, separators=(",", ":")),
            1 if settings_dir_managed else 0,
            now_ts,
            json.dumps(clean_hashes, sort_keys=True, separators=(",", ":")),
            str(synced_fingerprint or ""),
        ),
    )

    targets_to_prune: set[str] = set()
    if settings_dir_managed:
        if len(clean_new) == 0 or (len(eff_old) == 0 and len(clean_new) > 0):
            targets_to_prune.add("")
        removed_or_disabled = (set(eff_old) - set(clean_new)) | {
            str(cid) for cid in (prune_removed_ids or ()) if cid
        }
        targets_to_prune.update(removed_or_disabled)
    pruned = _prune_claimable_outbox_rows_in_tx(
        db,
        channel_ids=targets_to_prune,
        now=now_ts,
        preserve_legacy_env_cli=True,
    )
    return next_gen, pruned


def finalize_channel_sync_in_tx(
    db,
    *,
    enabled_channel_ids: list[str],
    channel_hashes: dict[str, str] | None = None,
    synced_fingerprint: str = "",
    settings_dir_managed: bool = True,
    old_enabled_ids: list[str] | None = None,
    prune_removed_ids: set[str] | None = None,
    now: float | None = None,
) -> tuple[int, int]:
    """Tx2 of 2-phase channel publish: sync routing state, prune stale outbox, and clear pending intent."""
    res = sync_channel_routing_state_in_tx(
        db,
        enabled_channel_ids=enabled_channel_ids,
        channel_hashes=channel_hashes,
        synced_fingerprint=synced_fingerprint,
        settings_dir_managed=settings_dir_managed,
        old_enabled_ids=old_enabled_ids,
        prune_removed_ids=prune_removed_ids,
        now=now,
    )
    db.execute("DELETE FROM pending_channel_sync WHERE id = 1")
    return res


def reconcile_channel_routing_state_from_dir(settings_dir: str | Path, db_path: str | Path | None) -> str:
    """Reconcile any crash/commit-interrupted pending_channel_sync under strict 1 -> 2 -> 3 lock order.

    Strict decision:
    - Missing (sig is None), unreadable, undecryptable, or non-dict settings.enc -> 'deferred_unreadable' (KEEP pending!)
    - Verified settings.enc matching target_fingerprint -> 'rolled_forward' (Tx2 + clear pending)
    - Verified settings.enc matching previous_fingerprint (or empty legacy previous_fingerprint) -> 'rolled_back' (clear pending)
    - Verified settings.enc differing from both previous and target -> 'rolled_forward' (sync SQLite to live disk config)
    Returns 'none', 'rolled_forward', 'rolled_back', or 'deferred_unreadable'.
    """
    if not settings_dir or not db_path:
        return "none"
    from .monitor_accounts import read_settings_payload, settings_file_lock
    from .notifiers import get_enabled_channels
    from .platform_compat import outbox_dispatch_lock

    with settings_file_lock(settings_dir, exclusive=True):
        with outbox_dispatch_lock(db_path):
            with closing(connect(str(db_path))) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    pending = read_pending_channel_sync(db)
                    if pending is None:
                        db.commit()
                        return "none"
                    try:
                        data, sig = read_settings_payload(settings_dir, locked=False, strict=True)
                    except Exception:
                        # Unreadable / undecryptable / unparseable / non-dict settings.enc: NEVER clear pending_channel_sync!
                        db.commit()
                        return "deferred_unreadable"
                    if sig is None or not isinstance(data, dict):
                        # Missing settings.enc (sig is None) or non-dict payload: NEVER fold to {} or clear pending!
                        db.commit()
                        return "deferred_unreadable"
                    if "config" in data and not isinstance(data["config"], dict):
                        db.commit()
                        return "deferred_unreadable"
                    disk_cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
                    disk_fp = settings_routing_fingerprint(disk_cfg)
                    if disk_fp == pending["target_fingerprint"]:
                        disk_enabled = [ch["id"] for ch in get_enabled_channels(disk_cfg) if ch.get("id")]
                        disk_hashes = compute_channel_hashes(disk_cfg)
                        finalize_channel_sync_in_tx(
                            db,
                            enabled_channel_ids=disk_enabled,
                            channel_hashes=disk_hashes,
                            synced_fingerprint=disk_fp,
                            settings_dir_managed=True,
                            old_enabled_ids=pending["old_enabled_ids"],
                            prune_removed_ids=set(pending["removed_ids"]),
                        )
                        db.commit()
                        return "rolled_forward"
                    prev_fp = pending.get("previous_fingerprint", "")
                    if not prev_fp or disk_fp == prev_fp:
                        db.execute("DELETE FROM pending_channel_sync WHERE id = 1")
                        db.commit()
                        return "rolled_back"
                    # Verified live settings.enc on disk holds a newer valid config differing from both
                    # previous and target: safely sync SQLite routing state to live disk config!
                    disk_enabled = [ch["id"] for ch in get_enabled_channels(disk_cfg) if ch.get("id")]
                    disk_hashes = compute_channel_hashes(disk_cfg)
                    finalize_channel_sync_in_tx(
                        db,
                        enabled_channel_ids=disk_enabled,
                        channel_hashes=disk_hashes,
                        synced_fingerprint=disk_fp,
                        settings_dir_managed=True,
                        old_enabled_ids=pending["old_enabled_ids"],
                        prune_removed_ids=set(pending["removed_ids"]),
                    )
                    db.commit()
                    return "rolled_forward"
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise


def sync_managed_channel_routing_if_drifted(settings_dir: str | Path, db_path: str | Path | None) -> str:
    """Sync SQLite channel_routing_state to live settings.enc whenever unsynced or drifted (e.g. external restore).

    Strict preconditions:
    - Missing, unreadable, undecryptable, or non-dict settings.enc -> returns 'deferred_unreadable'
      without mutating SQLite!
    - Active pending_channel_sync -> delegates to reconcile_channel_routing_state_from_dir()!
    - Steady state (live_disk_fingerprint == sqlite.synced_fingerprint) -> returns 'in_sync' without
      acquiring exclusive settings.lock or outbox_dispatch.lock!
    - Drift or unsynced state -> acquires universal lock order Level 1 (settings.lock exclusive) ->
      Level 2 (outbox_dispatch.lock) -> Level 3 (SQLite BEGIN IMMEDIATE), re-verifies settings.enc
      and pending_channel_sync, bumps channel_config_gen, updates enabled_channel_ids / channel_hashes /
      synced_fingerprint, and prunes unrouted/removed outbox rows!
    """
    if not settings_dir or not db_path:
        return "in_sync"
    from .monitor_accounts import read_settings_payload, settings_file_lock
    from .notifiers import get_enabled_channels
    from .platform_compat import outbox_dispatch_lock

    try:
        probe_data, probe_sig = read_settings_payload(settings_dir, locked=True, strict=True)
    except Exception:
        return "deferred_unreadable"
    if probe_sig is None or not isinstance(probe_data, dict):
        return "deferred_unreadable"
    if "config" in probe_data and not isinstance(probe_data["config"], dict):
        return "deferred_unreadable"
    probe_cfg = probe_data.get("config") if isinstance(probe_data.get("config"), dict) else {}
    probe_fp = settings_routing_fingerprint(probe_cfg)

    with closing(connect(str(db_path))) as probe_db:
        if has_pending_channel_sync(probe_db):
            return reconcile_channel_routing_state_from_dir(settings_dir, db_path)
        cur_state = read_channel_routing_state(probe_db)
        if (
            cur_state is not None
            and cur_state["settings_dir_managed"]
            and cur_state.get("synced_fingerprint", "") == probe_fp
        ):
            return "in_sync"

    pending_present = False
    with settings_file_lock(settings_dir, exclusive=True):
        with outbox_dispatch_lock(db_path):
            with closing(connect(str(db_path))) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    if read_pending_channel_sync(db) is not None:
                        db.commit()
                        pending_present = True
                    else:
                        try:
                            data, sig = read_settings_payload(settings_dir, locked=False, strict=True)
                        except Exception:
                            db.commit()
                            return "deferred_unreadable"
                        if sig is None or not isinstance(data, dict):
                            db.commit()
                            return "deferred_unreadable"
                        if "config" in data and not isinstance(data["config"], dict):
                            db.commit()
                            return "deferred_unreadable"
                        disk_cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
                        disk_fp = settings_routing_fingerprint(disk_cfg)
                        cur_state = read_channel_routing_state(db)
                        if (
                            cur_state is not None
                            and cur_state["settings_dir_managed"]
                            and cur_state.get("synced_fingerprint", "") == disk_fp
                        ):
                            db.commit()
                            return "in_sync"
                        disk_enabled = [ch["id"] for ch in get_enabled_channels(disk_cfg) if ch.get("id")]
                        disk_hashes = compute_channel_hashes(disk_cfg)
                        sync_channel_routing_state_in_tx(
                            db,
                            enabled_channel_ids=disk_enabled,
                            channel_hashes=disk_hashes,
                            synced_fingerprint=disk_fp,
                            settings_dir_managed=True,
                            old_enabled_ids=None,
                        )
                        db.commit()
                        return "synced"
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise
    if pending_present:
        return reconcile_channel_routing_state_from_dir(settings_dir, db_path)
    return "in_sync"


# Backwards-compatible alias
sync_unsynced_channel_routing_from_dir = sync_managed_channel_routing_if_drifted


def _ensure_outbox_columns(db):
    cols = {row[1] for row in db.execute("PRAGMA table_info(outbox)").fetchall()}
    additions = [
        ("channel_id", "ALTER TABLE outbox ADD COLUMN channel_id TEXT NOT NULL DEFAULT ''"),
        ("reminder_id", "ALTER TABLE outbox ADD COLUMN reminder_id TEXT"),
        ("msg_id", "ALTER TABLE outbox ADD COLUMN msg_id TEXT NOT NULL DEFAULT ''"),
        ("lease_token", "ALTER TABLE outbox ADD COLUMN lease_token TEXT NOT NULL DEFAULT ''"),
        ("lease_boot_id", "ALTER TABLE outbox ADD COLUMN lease_boot_id TEXT NOT NULL DEFAULT ''"),
        ("lease_pid", "ALTER TABLE outbox ADD COLUMN lease_pid INTEGER NOT NULL DEFAULT 0"),
        ("lease_mono_until", "ALTER TABLE outbox ADD COLUMN lease_mono_until REAL NOT NULL DEFAULT 0"),
        ("lease_owner_start", "ALTER TABLE outbox ADD COLUMN lease_owner_start TEXT NOT NULL DEFAULT ''"),
        ("paper_id", "ALTER TABLE outbox ADD COLUMN paper_id TEXT NOT NULL DEFAULT ''"),
        ("lifecycle_id", "ALTER TABLE outbox ADD COLUMN lifecycle_id INTEGER NOT NULL DEFAULT 0"),
        ("channel_config_gen", "ALTER TABLE outbox ADD COLUMN channel_config_gen INTEGER NOT NULL DEFAULT 0"),
        ("routing_source", "ALTER TABLE outbox ADD COLUMN routing_source TEXT NOT NULL DEFAULT ''"),
    ]
    for col, ddl in additions:
        if col not in cols:
            try:
                db.execute(ddl)
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc).lower():
                    raise
    missing = db.execute("SELECT id FROM outbox WHERE COALESCE(msg_id, '') = ''").fetchall()
    if missing:
        started_tx = False
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            for (oid,) in missing:
                db.execute(
                    "UPDATE outbox SET msg_id=? WHERE id=? AND COALESCE(msg_id, '') = ''",
                    (secrets.token_hex(16), oid),
                )
            if started_tx:
                db.commit()
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise
    _migrate_outbox_paper_ownership(db)


def connect(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15.0)
    try:
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS note_timestamps (
                paper TEXT NOT NULL,
                note_id TEXT NOT NULL,
                cdate INTEGER,
                tcdate INTEGER,
                mdate INTEGER,
                tmdate INTEGER,
                content_hash TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (paper, note_id)
            );
            CREATE TABLE IF NOT EXISTS paper_sync_meta (
                paper TEXT PRIMARY KEY,
                next_fetch_gen INTEGER NOT NULL DEFAULT 0,
                committed_fetch_gen INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                lifecycle_id INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS pending_paper_deletes (
                paper TEXT PRIMARY KEY,
                purge_snapshot INTEGER NOT NULL DEFAULT 1,
                requested_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                next_try REAL NOT NULL DEFAULT 0, channel_id TEXT NOT NULL DEFAULT '',
                reminder_id TEXT, msg_id TEXT NOT NULL DEFAULT '', lease_token TEXT NOT NULL DEFAULT '',
                lease_boot_id TEXT NOT NULL DEFAULT '', lease_pid INTEGER NOT NULL DEFAULT 0,
                lease_mono_until REAL NOT NULL DEFAULT 0, lease_owner_start TEXT NOT NULL DEFAULT '',
                paper_id TEXT NOT NULL DEFAULT '', lifecycle_id INTEGER NOT NULL DEFAULT 0,
                channel_config_gen INTEGER NOT NULL DEFAULT 0, routing_source TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS channel_routing_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                channel_config_gen INTEGER NOT NULL DEFAULT 0,
                enabled_channel_ids_json TEXT NOT NULL DEFAULT '[]',
                settings_dir_managed INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS checks (
                paper TEXT PRIMARY KEY, last_success REAL, failures INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS resync_flags (
                paper TEXT PRIMARY KEY, mode TEXT NOT NULL DEFAULT 'silent', created_at REAL NOT NULL DEFAULT 0
            );
        """)
        _ensure_paper_sync_meta_schema(db)
        _ensure_channel_routing_schema(db)
        _ensure_note_timestamps_columns(db)
        _ensure_outbox_columns(db)
        migrate_snapshot_timestamps(db)
        from .paper_progress import initialize
        initialize(db)
        from .check_diagnostics import initialize as initialize_diagnostics
        initialize_diagnostics(db)
        from .milestone_reminders import initialize as initialize_reminders
        initialize_reminders(db)
        from .account_failover import initialize as initialize_failover
        initialize_failover(db)
        from .notifiers import initialize_desktop_events
        initialize_desktop_events(db)
        from .score_history import initialize as initialize_score_history
        initialize_score_history(db)
        return db
    except Exception:
        db.close()
        raise


_UNSET = object()


def _load_venue_score_prefs(pid, snapshot):
    """Read per-venue score preferences from encrypted settings OUTSIDE any SQLite write transaction."""
    from .paper_probe import metadata_from_note
    from .paper_progress import canonical_venue
    venue = canonical_venue(metadata_from_note(snapshot.get(pid) or {}).get("venue_id"))
    directory = os.getenv("MONITOR_SETTINGS_DIR")
    if not directory or not venue:
        return None
    try:
        from .monitor_accounts import read_settings_payload
        data, _ = read_settings_payload(directory, locked=True)
        cfg = data.get("config", {}) if isinstance(data, dict) else {}
        return (cfg.get("venue_score_prefs") or {}).get(venue)
    except Exception:
        return None


def _score_context(db, pid, snapshot, *, venue_prefs=_UNSET):
    """Safely load cached score schemas and optional per-venue score preferences.

    When called inside a SQLite write transaction, callers MUST pass pre-resolved `venue_prefs`
    loaded before BEGIN IMMEDIATE to preserve universal lock order (settings.lock -> SQLite).
    """
    from .paper_probe import metadata_from_note
    from .paper_progress import canonical_venue, load_score_schemas
    venue = canonical_venue(metadata_from_note(snapshot.get(pid) or {}).get("venue_id"))
    schemas = load_score_schemas(db, pid, venue)
    if venue_prefs is _UNSET:
        eff_prefs = None if getattr(db, "in_transaction", False) else _load_venue_score_prefs(pid, snapshot)
    else:
        eff_prefs = venue_prefs
    return schemas, eff_prefs


def set_silent_resync(db, pid, now=None):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO resync_flags(paper, mode, created_at) VALUES (?, 'silent', ?)",
            (pid, time.time() if now is None else now),
        )


def clear_silent_resync(db, pid):
    with db:
        db.execute("DELETE FROM resync_flags WHERE paper=?", (pid,))


def has_silent_resync(db, pid):
    try:
        row = db.execute("SELECT mode FROM resync_flags WHERE paper=?", (pid,)).fetchone()
        return bool(row and row[0] == "silent")
    except sqlite3.OperationalError:
        return False


def pending_silent_resyncs(db):
    try:
        return {row[0] for row in db.execute("SELECT paper FROM resync_flags WHERE mode='silent'").fetchall()}
    except sqlite3.OperationalError:
        return set()


def _classify_desktop_event_kind(before, after, cards):
    if not before:
        return "baseline"
    from .paper_details import note_kind
    has_decision = False
    has_meta = False
    has_new_review = False
    for nid, note in after.items():
        if notes_equal_ignoring_timestamp_backfill(before.get(nid), note):
            continue
        kind = note_kind(note)
        if kind == "decision":
            has_decision = True
        elif kind == "meta_review":
            has_meta = True
        elif kind in {"review", "ai_review"} and nid not in before:
            has_new_review = True
    if has_decision:
        return "decision"
    if has_meta:
        return "meta_review"
    score_titles = all_localized_values("title_score_update")
    if any(
        any(st in ((c.get("header") or {}).get("title") or {}).get("content", "") for st in score_titles)
        for c in cards
        if isinstance(c, dict)
    ):
        return "score_change"
    if has_new_review:
        return "new_review"
    return "discussion"


def _target_channel_ids(channels=None):
    if channels is not None:
        return [ch["id"] for ch in channels if ch.get("enabled", True) and ch.get("id")]
    if os.getenv("MONITOR_SETTINGS_DIR", "").strip():
        from .notifiers import load_runtime_channels
        enabled = load_runtime_channels()
        return [ch["id"] for ch in enabled if ch.get("id")]
    return [""]


def _resolve_managed_channel_ids(*, with_hashes: bool = False):
    """Resolve managed runtime channel IDs while preserving missing/unreadable status.

    Returns (channel_ids, state, error) — or (channel_ids, channel_hashes, state, error) when with_hashes=True —
    where state is:
    - 'confirmed': settings.enc was validly read, decrypted, and parsed as a dict
    - 'missing_file': settings.enc does not currently exist on disk (sig is None)
    - 'unreadable': reading/decrypting/parsing settings.enc failed or payload was non-dict
    """
    from .notifiers import ManagedSettingsMissingError, load_runtime_channels

    try:
        enabled = load_runtime_channels(raise_on_error=True, raise_on_missing=True)
        ids = [ch["id"] for ch in enabled if ch.get("id")]
        if with_hashes:
            hashes = {str(ch["id"]): channel_config_hash(ch) for ch in enabled if ch.get("id")}
            return ids, hashes, "confirmed", None
        return ids, "confirmed", None
    except ManagedSettingsMissingError as exc:
        return ([], {}, "missing_file", exc) if with_hashes else ([], "missing_file", exc)
    except Exception as exc:
        return ([], {}, "unreadable", exc) if with_hashes else ([], "unreadable", exc)


def _sqlite_routing_drifted_from_live(db, live_ids: list[str], live_hashes: dict[str, str]) -> bool:
    """Quick SQLite-only check for whether channel_routing_state is unsynced or drifted from live channels."""
    if has_pending_channel_sync(db):
        return False
    cur = read_channel_routing_state(db)
    if cur is None or not cur["settings_dir_managed"] or not cur.get("synced_fingerprint", ""):
        return True
    return cur["enabled_channel_ids"] != live_ids or cur.get("channel_hashes", {}) != live_hashes


_PRIOR_MONITORING_ACTIVITY_TABLES = (
    "snapshots",
    "paper_sync_meta",
    "desktop_events",
    "checks",
    "check_errors",
    "score_history",
    "outbox",
    "milestone_reminders",
    "progress_cache",
)


def has_prior_managed_state(directory: str | Path | None, db=None) -> bool:
    """Return True if `directory` / SQLite records prior configured managed Web/Desktop state.

    Exact 3-condition truth table (fail-closed on stat/SQLite errors):
    (A) Explicit v0.1.6+ SQLite managed routing/sync state: pending_channel_sync exists, OR
        channel_routing_state has synced_fingerprint != '' / channel_config_gen > 0 / non-empty
        enabled_channel_ids, OR outbox has named managed channel rows (channel_id != '').
    (B) Managed session artifact: openreview-sessions.enc exists on disk.
    (C) Pre-v0.1.6 managed key + actual prior SQLite monitoring activity: settings.key exists
        on disk AND SQLite has >= 1 row in snapshots/paper_sync_meta/desktop_events/checks/
        check_errors/score_history/outbox/milestone_reminders/progress_cache.

    Returns False for brand-new directories, unmanaged CLI upgrades (no settings.key),
    failed first-save directories (bare settings.key with zero SQLite activity), and
    unconfigured origin/main /health-only directories (bare settings.key with zero SQLite activity).
    """
    from .monitor_accounts import inspect_managed_directory_artifacts

    root = Path(directory) if directory else None
    has_key, has_sessions, stat_error = inspect_managed_directory_artifacts(root)
    if stat_error or has_sessions:
        return True

    def _check_db(conn) -> bool:
        if has_pending_channel_sync(conn):
            return True
        cur_state = read_channel_routing_state(conn)
        if cur_state is not None and (
            cur_state["channel_config_gen"] > 0
            or bool(cur_state.get("synced_fingerprint", ""))
            or bool(cur_state["enabled_channel_ids"])
        ):
            return True
        try:
            if conn.execute("SELECT 1 FROM outbox WHERE channel_id != '' LIMIT 1").fetchone() is not None:
                return True
        except sqlite3.OperationalError:
            pass
        if has_key:
            for tbl in _PRIOR_MONITORING_ACTIVITY_TABLES:
                try:
                    if conn.execute(f"SELECT 1 FROM {tbl} LIMIT 1").fetchone() is not None:
                        return True
                except sqlite3.OperationalError:
                    continue
        return False

    if db is not None:
        try:
            return _check_db(db)
        except sqlite3.Error:
            return True

    if root is None:
        return False
    dbfile = root / "monitor.sqlite3"
    try:
        db_exists = dbfile.exists()
    except OSError:
        return True
    if not db_exists:
        return False
    try:
        with closing(connect(str(dbfile))) as conn:
            return _check_db(conn)
    except sqlite3.Error:
        return True


def _assert_managed_channel_read_resolvable(
    db,
    channel_read_state: str,
    channel_read_error: Exception | None = None,
    *,
    expected_live_ids: list[str] | None = None,
    expected_live_hashes: dict[str, str] | None = None,
) -> None:
    """Refuse to commit notification-bearing state when managed settings are unreadable, missing, or drifted."""
    if channel_read_state == "unreadable":
        err_name = type(channel_read_error).__name__ if channel_read_error is not None else "error"
        raise RuntimeError(
            f"Managed settings unreadable ({err_name}); deferring snapshot/notification commit for retry"
        ) from channel_read_error
    if channel_read_state == "missing_file":
        if has_pending_channel_sync(db):
            raise RuntimeError(
                "Pending channel routing sync unresolved while settings.enc is missing; deferring commit for retry"
            )
        routing_state = read_channel_routing_state(db)
        if (
            routing_state is not None
            and routing_state["settings_dir_managed"]
            and routing_state["enabled_channel_ids"]
        ):
            raise RuntimeError(
                "Managed settings.enc temporarily missing while channels are configured; "
                "deferring snapshot/notification commit for retry"
            )
        settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
        if settings_dir and has_prior_managed_state(settings_dir, db=db):
            raise RuntimeError(
                "Managed settings.enc temporarily missing while prior managed state exists; "
                "deferring snapshot/notification commit for retry"
            )
        return
    if channel_read_state == "confirmed" and expected_live_ids is not None:
        routing_state = read_channel_routing_state(db)
        if (
            routing_state is not None
            and routing_state["settings_dir_managed"]
            and (
                not routing_state.get("synced_fingerprint", "")
                or routing_state["enabled_channel_ids"] != expected_live_ids
                or (
                    expected_live_hashes is not None
                    and routing_state.get("channel_hashes", {}) != expected_live_hashes
                )
            )
        ):
            raise RuntimeError(
                "Managed SQLite channel_routing_state drifted from live settings; "
                "deferring snapshot/notification commit for retry"
            )


def prune_unrouted_outbox(db, *, now: float | None = None) -> int:
    """Drop unrouted channel_id='' outbox rows (including expired leases; preserving active leases & legacy_env_cli)."""
    if db is None:
        return 0
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        deleted = _prune_claimable_outbox_rows_in_tx(
            db,
            channel_ids={""},
            now=now,
            preserve_legacy_env_cli=True,
        )
        if started_tx:
            db.commit()
        return deleted
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _enqueue_messages_in_tx(
    db,
    messages,
    *,
    channel_ids,
    reminder_id=None,
    paper_id="",
    lifecycle_id=None,
    record_desktop=True,
    desktop_paper_id="",
    desktop_kind="",
    desktop_route="",
    channel_read_state="confirmed",
    channel_read_error=None,
    expected_live_ids=None,
    expected_live_hashes=None,
):
    """Transactional outbox + desktop_events insert using pre-resolved channel_ids (NEVER touches settings.lock)."""
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        _assert_managed_channel_read_resolvable(
            db,
            channel_read_state,
            channel_read_error,
            expected_live_ids=expected_live_ids,
            expected_live_hashes=expected_live_hashes,
        )
        routing_state = read_channel_routing_state(db)
        channel_gen = 0
        managed = False
        if routing_state is not None:
            channel_gen = int(routing_state["channel_config_gen"])
            managed = bool(routing_state["settings_dir_managed"])
        if channel_ids is None:
            if managed and routing_state is not None:
                resolved_ids = list(routing_state["enabled_channel_ids"])
            else:
                resolved_ids = [""]
        else:
            resolved_ids = list(channel_ids)
        if managed and routing_state is not None:
            # Authoritative SQLite routing state gate inside BEGIN IMMEDIATE: reject late producers that
            # resolved channels before a channel was disabled/deleted, and never enqueue unrouted '' under managed settings.
            allowed_set = set(routing_state["enabled_channel_ids"])
            resolved_ids = [cid for cid in resolved_ids if cid and cid in allowed_set]
        eff_paper_id = str(paper_id or desktop_paper_id or "")
        eff_lifecycle_id = int(lifecycle_id) if lifecycle_id is not None and int(lifecycle_id) > 0 else 0
        rows = []
        for body in messages:
            for cid in resolved_ids:
                if cid:
                    rsrc = "channel"
                elif not managed and not os.getenv("MONITOR_SETTINGS_DIR"):
                    rsrc = "legacy_env_cli"
                else:
                    rsrc = "unrouted"
                rows.append((body, cid, reminder_id, rsrc))
        first_oid = None
        for body, cid, rid, rsrc in rows:
            try:
                cur = db.execute(
                    "INSERT INTO outbox(body, channel_id, reminder_id, msg_id, lease_token, paper_id, lifecycle_id, channel_config_gen, routing_source) "
                    "VALUES (?, ?, ?, ?, '', ?, ?, ?, ?)",
                    (body, cid, rid, secrets.token_hex(16), eff_paper_id, eff_lifecycle_id, channel_gen, rsrc),
                )
            except sqlite3.OperationalError:
                try:
                    cur = db.execute(
                        "INSERT INTO outbox(body, channel_id, reminder_id, msg_id, lease_token, paper_id, lifecycle_id) "
                        "VALUES (?, ?, ?, ?, '', ?, ?)",
                        (body, cid, rid, secrets.token_hex(16), eff_paper_id, eff_lifecycle_id),
                    )
                except sqlite3.OperationalError:
                    cur = db.execute(
                        "INSERT INTO outbox(body, channel_id, reminder_id, msg_id, lease_token) VALUES (?, ?, ?, ?, '')",
                        (body, cid, rid, secrets.token_hex(16)),
                    )
            if first_oid is None:
                first_oid = cur.lastrowid
        if record_desktop and messages:
            from .notifiers import record_desktop_event_from_message
            record_desktop_event_from_message(
                db,
                messages[0],
                paper_id=desktop_paper_id,
                kind=desktop_kind,
                route=desktop_route,
                lifecycle_id=eff_lifecycle_id,
                commit=False,
            )
        if started_tx:
            db.commit()
        return first_oid
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def enqueue_messages(
    db,
    messages,
    *,
    channels=None,
    channel_ids=None,
    reminder_id=None,
    paper_id="",
    lifecycle_id=None,
    record_desktop=True,
    desktop_paper_id="",
    desktop_kind="",
    desktop_route="",
):
    """Insert encoded messages into outbox (isolated per enabled channel) and desktop_events.

    Enforces universal lock order (Level 1: settings.lock -> Level 2: SQLite): refuses to
    implicitly acquire settings.lock when called inside an active SQLite transaction.
    """
    settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
    in_outer_tx = bool(getattr(db, "in_transaction", False))
    if not in_outer_tx and settings_dir and has_pending_channel_sync(db):
        reconcile_channel_routing_state_from_dir(settings_dir, _db_file_path(db))
    channel_read_state = "confirmed"
    channel_read_error = None
    expected_live_ids = None
    expected_live_hashes = None
    if channel_ids is None:
        if channels is None and in_outer_tx and settings_dir:
            raise RuntimeError(
                "enqueue_messages() cannot implicitly acquire settings.lock inside an active SQLite "
                "transaction; pre-resolve channels or channel_ids before BEGIN IMMEDIATE"
            )
        if channels is not None:
            resolved_ids = _target_channel_ids(channels)
        elif not settings_dir:
            resolved_ids = None
        else:
            resolved_ids, live_hashes, channel_read_state, channel_read_error = _resolve_managed_channel_ids(with_hashes=True)
            if (
                not in_outer_tx
                and channel_read_state == "confirmed"
                and _sqlite_routing_drifted_from_live(db, resolved_ids, live_hashes)
            ):
                drift_res = sync_managed_channel_routing_if_drifted(settings_dir, _db_file_path(db))
                if drift_res == "deferred_unreadable":
                    channel_read_state = "unreadable"
                    channel_read_error = RuntimeError(
                        "Managed channel routing drift sync deferred because settings.enc was unreadable"
                    )
                else:
                    resolved_ids, live_hashes, channel_read_state, channel_read_error = _resolve_managed_channel_ids(with_hashes=True)
            if channel_read_state == "confirmed":
                expected_live_ids = list(resolved_ids)
                expected_live_hashes = dict(live_hashes)
    else:
        resolved_ids = list(channel_ids)
    return _enqueue_messages_in_tx(
        db,
        messages,
        channel_ids=resolved_ids,
        reminder_id=reminder_id,
        paper_id=paper_id,
        lifecycle_id=lifecycle_id,
        record_desktop=record_desktop,
        desktop_paper_id=desktop_paper_id,
        desktop_kind=desktop_kind,
        desktop_route=desktop_route,
        channel_read_state=channel_read_state,
        channel_read_error=channel_read_error,
        expected_live_ids=expected_live_ids,
        expected_live_hashes=expected_live_hashes,
    )


def observe(
    db,
    pid,
    snapshot,
    *,
    silent=False,
    lang=None,
    fetch_gen=None,
    expected_lifecycle_id=None,
    allow_baseline_reset=False,
    channels=None,
    venue_prefs=_UNSET,
):
    if pid not in snapshot or not all(isinstance(n, dict) and n.get("id") == k
                                     for k, n in snapshot.items()):
        raise ValueError("Incomplete or invalid snapshot")
    stored_snapshot = strip_extra_timestamps(snapshot)
    body = canonical(stored_snapshot)
    # Universal lock order (Level 1: settings.lock -> Level 2: SQLite BEGIN IMMEDIATE):
    # Check db.in_transaction FIRST before resolving ANY settings-backed inputs! When caller
    # already holds a SQLite transaction, NEVER acquire settings.lock or read settings.enc.
    in_outer_tx = bool(getattr(db, "in_transaction", False))
    channel_read_state = "confirmed"
    channel_read_error = None
    expected_live_ids = None
    expected_live_hashes = None
    if in_outer_tx:
        if os.getenv("MONITOR_SETTINGS_DIR") and (
            lang is None
            or (not silent and channels is None)
            or venue_prefs is _UNSET
        ):
            raise RuntimeError(
                "observe() cannot acquire settings.lock inside an active SQLite transaction; "
                "pass pre-resolved lang, channels, and venue_prefs before starting the transaction"
            )
        eff_lang = normalize_locale(lang) if lang else normalize_locale(os.getenv("MONITOR_LANGUAGE"))
        pre_venue_prefs = None if venue_prefs is _UNSET else venue_prefs
        pre_channel_ids = _target_channel_ids(channels) if (not silent and channels is not None) else ([] if silent else None)
    else:
        settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
        if settings_dir and has_pending_channel_sync(db):
            # Reconcile any interrupted 2-phase channel publish BEFORE pre-reading settings/channels
            # and BEFORE entering observe()'s SQLite BEGIN IMMEDIATE (strict 1 -> 2 -> 3 lock order).
            reconcile_channel_routing_state_from_dir(settings_dir, _db_file_path(db))
        if silent:
            pre_channel_ids = []
        elif channels is not None:
            pre_channel_ids = _target_channel_ids(channels)
        elif not settings_dir:
            pre_channel_ids = None
        else:
            # Resolve managed channels strictly BEFORE non-fatal locale/venue reads so transient
            # read failures (including 1-shot I/O errors) are never swallowed as confirmed zero channels.
            pre_channel_ids, live_hashes, channel_read_state, channel_read_error = _resolve_managed_channel_ids(with_hashes=True)
            if channel_read_state == "confirmed" and _sqlite_routing_drifted_from_live(db, pre_channel_ids, live_hashes):
                # External settings.enc restore or unsynced pre-v0.1.6 DB: re-sync SQLite routing atomically
                # under strict 1 -> 2 -> 3 lock order before entering observe()'s BEGIN IMMEDIATE!
                drift_res = sync_managed_channel_routing_if_drifted(settings_dir, _db_file_path(db))
                if drift_res == "deferred_unreadable":
                    channel_read_state = "unreadable"
                    channel_read_error = RuntimeError(
                        "Managed channel routing drift sync deferred because settings.enc was unreadable"
                    )
                else:
                    pre_channel_ids, live_hashes, channel_read_state, channel_read_error = _resolve_managed_channel_ids(with_hashes=True)
            if channel_read_state == "confirmed":
                expected_live_ids = list(pre_channel_ids)
                expected_live_hashes = dict(live_hashes)
        eff_lang = normalize_locale(lang) if lang else load_runtime_locale()
        pre_venue_prefs = _load_venue_score_prefs(pid, snapshot) if venue_prefs is _UNSET else venue_prefs

    from .score_history import backfill_score_history_timestamps, record_snapshot_score_changes

    started_tx = False
    if not in_outer_tx:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    notified = False
    try:
        if not is_fetch_generation_current(
            db,
            pid,
            fetch_gen,
            expected_lifecycle_id=expected_lifecycle_id,
        ):
            # Strictly older fetch generation, pending delete, inactive paper, or stale lifecycle_id
            # (covers deleted comments, scheduled worker post-delete races, and silent=True delayed fetches).
            result = {"changed": False, "notified": False, "silent_resync": False}
            if started_tx:
                db.commit()
            return result

        row = db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()
        silent_flag = has_silent_resync(db, pid)
        previous_snapshot = json.loads(row[0]) if row else None

        if (
            fetch_gen is None
            and not allow_baseline_reset
            and previous_snapshot is not None
            and not snapshots_semantically_equal(previous_snapshot, snapshot)
            and _is_stale_observation(hydrate_snapshot_timestamps(db, pid, previous_snapshot), snapshot)
        ):
            # Direct observe() without fetch_gen whose note timestamps strictly regress an already
            # committed version (including snapshots carrying older deleted comment IDs or silent=True).
            result = {"changed": False, "notified": False, "silent_resync": False}
            if started_tx:
                db.commit()
            return result

        if silent or silent_flag:
            changed = row is None or not snapshots_semantically_equal(previous_snapshot, snapshot)
            schemas, venue_prefs = (
                _score_context(db, pid, snapshot, venue_prefs=pre_venue_prefs) if changed else (None, None)
            )
            if changed:
                record_snapshot_score_changes(db, pid, previous_snapshot, snapshot, schemas=schemas, venue_prefs=venue_prefs)
            save_note_timestamps(db, pid, snapshot, previous_snapshot=previous_snapshot)
            backfill_score_history_timestamps(db, pid, snapshot)
            if changed or row is None or (
                isinstance(previous_snapshot, dict)
                and any(isinstance(n, dict) and any(k in n for k in EXTRA_TIMESTAMP_KEYS) for n in previous_snapshot.values())
            ):
                db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)", (pid, body))
            db.execute("DELETE FROM resync_flags WHERE paper=?", (pid,))
            _advance_committed_fetch_gen(db, pid, fetch_gen)
            result = {"changed": changed, "notified": False, "silent_resync": True}
        elif row and row[0] == body:
            save_note_timestamps(db, pid, snapshot, previous_snapshot=previous_snapshot)
            backfill_score_history_timestamps(db, pid, snapshot)
            _advance_committed_fetch_gen(db, pid, fetch_gen)
            result = {"changed": False, "notified": False, "silent_resync": False}
        elif previous_snapshot is not None and snapshots_semantically_equal(previous_snapshot, snapshot):
            # Timestamp-only drift (e.g. OpenReview tmdate/cdate/mdate update or legacy v0.1.4 snapshot):
            # refresh note_timestamps and score_history without emitting alerts. Only rewrite snapshots.body
            # if the stored row still carries legacy v0.1.4 extra keys—preserving existing v0.1.3-compatible
            # mdate bytes so a lingering v0.1.3 worker cannot ping-pong on mdate drift.
            prev_has_extra = any(
                isinstance(n, dict) and any(k in n for k in EXTRA_TIMESTAMP_KEYS)
                for n in previous_snapshot.values()
            )
            save_note_timestamps(db, pid, snapshot, previous_snapshot=previous_snapshot)
            backfill_score_history_timestamps(db, pid, snapshot)
            if prev_has_extra:
                db.execute(
                    "UPDATE snapshots SET body=? WHERE paper=? AND body=?",
                    (canonical(strip_extra_timestamps(previous_snapshot)), pid, row[0]),
                )
            _advance_committed_fetch_gen(db, pid, fetch_gen)
            result = {"changed": False, "notified": False, "silent_resync": False}
        else:
            if has_pending_channel_sync(db):
                # Channel routing recovery is still unresolved (e.g. settings.enc temporarily unreadable):
                # refuse to advance the snapshot and silently drop this user-visible update; roll back
                # cleanly so the next poll retries after reconcile_channel_routing_state() succeeds!
                raise RuntimeError("Pending channel routing sync unresolved; deferring snapshot commit for retry")
            _assert_managed_channel_read_resolvable(
                db,
                channel_read_state,
                channel_read_error,
                expected_live_ids=expected_live_ids,
                expected_live_hashes=expected_live_hashes,
            )
            schemas, venue_prefs = _score_context(db, pid, snapshot, venue_prefs=pre_venue_prefs)
            if previous_snapshot is not None:
                cards = update_cards(pid, previous_snapshot, snapshot, schemas=schemas, venue_prefs=venue_prefs, lang=eff_lang)
            else:
                cards = [baseline_card(pid, snapshot, schemas=schemas, venue_prefs=venue_prefs, lang=eff_lang)]
            record_snapshot_score_changes(db, pid, previous_snapshot, snapshot, schemas=schemas, venue_prefs=venue_prefs)
            save_note_timestamps(db, pid, snapshot, previous_snapshot=previous_snapshot)
            backfill_score_history_timestamps(db, pid, snapshot)
            # Commit snapshot and notification together. Failed sends remain in outbox.
            desktop_kind = _classify_desktop_event_kind(previous_snapshot, snapshot, cards)
            encoded = [encode_card(c, lang=eff_lang, event_kind=desktop_kind) for c in cards]
            meta_row = _read_paper_sync_meta(db, pid)
            msg_lc = expected_lifecycle_id if expected_lifecycle_id is not None else (meta_row[3] if meta_row else 0)
            _enqueue_messages_in_tx(
                db,
                encoded,
                channel_ids=pre_channel_ids,
                paper_id=pid,
                lifecycle_id=msg_lc,
                desktop_paper_id=pid,
                desktop_kind=desktop_kind,
                desktop_route=f"/papers/{pid}",
            )
            db.execute("INSERT OR REPLACE INTO snapshots VALUES (?,?)", (pid, body))
            _advance_committed_fetch_gen(db, pid, fetch_gen)
            notified = True
            result = {"changed": True, "notified": True, "silent_resync": False}

        if started_tx:
            db.commit()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise
    if notified:
        notification_ready.set()
    return result


def _record_check_success_if_current(
    db,
    pid: str,
    checked_at: float,
    *,
    fetch_gen: int | None,
    expected_lifecycle_id: int | None = None,
    resolved_fn,
    clear_cooldown_fn,
) -> bool:
    """Atomically persist check success only if paper is active and fetch_gen/lifecycle_id remain current."""
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        if not is_fetch_generation_current(
            db,
            pid,
            fetch_gen,
            expected_lifecycle_id=expected_lifecycle_id,
        ):
            if started_tx:
                db.commit()
            return False
        db.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, 0)", (pid, checked_at))
        resolved_fn(db, pid, checked_at)
        clear_cooldown_fn(db, pid)
        if started_tx:
            db.commit()
        return True
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def _record_check_failure_if_current(
    db,
    pid: str,
    error: dict,
    now: float,
    *,
    fetch_gen: int | None,
    expected_lifecycle_id: int | None = None,
    record_fn,
) -> int | None:
    """Atomically persist check failure diagnostics only if paper is active and fetch_gen/lifecycle_id remain current."""
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        if not is_fetch_generation_current(
            db,
            pid,
            fetch_gen,
            expected_lifecycle_id=expected_lifecycle_id,
        ):
            if started_tx:
                db.commit()
            return None
        row = db.execute("SELECT failures FROM checks WHERE paper=?", (pid,)).fetchone()
        failures = (row[0] if row else 0) + 1
        db.execute(
            "INSERT INTO checks(paper, failures) VALUES (?, ?) "
            "ON CONFLICT(paper) DO UPDATE SET failures=excluded.failures",
            (pid, failures),
        )
        record_fn(db, pid, error, now)
        if started_tx:
            db.commit()
        return failures
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


def check_paper_once(
    db,
    pid,
    *,
    silent=False,
    refresh_calendar=True,
    fetch_gen=None,
    lifecycle_id=None,
):
    """Fetch a single paper, update snapshot/checks/progress in SQLite, and return sync metadata."""
    from .account_failover import (
        attempt_account_failover,
        clear_failover_cooldown,
        is_failover_eligible_error,
    )
    from .check_diagnostics import details, record, resolved
    now = time.time()
    failover_meta = None
    bound_gen = int(fetch_gen) if fetch_gen is not None else None
    bound_lc = int(lifecycle_id) if lifecycle_id is not None else None
    try:
        if bound_gen is None:
            bound_gen = allocate_fetch_generation(db, pid, expected_lifecycle_id=bound_lc)
            if bound_gen is None:
                return {
                    "paper_id": pid,
                    "checked_at": time.time(),
                    "visible_notes": 0,
                    "changed": False,
                    "notified": False,
                    "silent_resync": False,
                }
        elif not is_fetch_generation_current(db, pid, bound_gen, expected_lifecycle_id=bound_lc):
            return {
                "paper_id": pid,
                "checked_at": time.time(),
                "visible_notes": 0,
                "changed": False,
                "notified": False,
                "silent_resync": False,
            }
        try:
            snapshot, client, root = fetch_snapshot(pid, with_context=True)
        except Exception as primary_exc:
            primary_error = details(primary_exc)
            failover_result = None
            if is_failover_eligible_error(primary_error) and _supports_credential_fetch():
                # Keep the original bound_gen and bound_lc across failover retries so a pre-removal
                # request can NEVER mint a newer generation above a deletion tombstone!
                failover_result = attempt_account_failover(
                    db,
                    pid,
                    primary_error,
                    fetcher=_fetch_for_failover,
                    now=now,
                    fetch_gen=bound_gen,
                    lifecycle_id=bound_lc,
                )
            if failover_result is None:
                if not is_fetch_generation_current(
                    db,
                    pid,
                    bound_gen,
                    expected_lifecycle_id=bound_lc,
                    require_latest_gen=True,
                ):
                    return {
                        "paper_id": pid,
                        "checked_at": time.time(),
                        "visible_notes": 0,
                        "changed": False,
                        "notified": False,
                        "silent_resync": False,
                    }
                raise
            snapshot = failover_result["snapshot"]
            client = failover_result["client"]
            root = failover_result["root"]
            failover_meta = failover_result["failover"]
        snapshot = _confirm_if_unexpected_root_only(db, pid, snapshot, client, root)
        outcome = observe(
            db,
            pid,
            snapshot,
            silent=silent,
            fetch_gen=bound_gen,
            expected_lifecycle_id=bound_lc,
        )
        checked_at = time.time()
        still_current = _record_check_success_if_current(
            db,
            pid,
            checked_at,
            fetch_gen=bound_gen,
            expected_lifecycle_id=bound_lc,
            resolved_fn=resolved,
            clear_cooldown_fn=clear_failover_cooldown,
        )
        if refresh_calendar and still_current:
            try:
                from .paper_progress import refresh_progress
                refresh_progress(
                    db,
                    pid,
                    client,
                    root,
                    now=checked_at,
                    fetch_gen=bound_gen,
                    lifecycle_id=bound_lc,
                )
            except Exception:
                log.warning("Progress metadata refresh failed for %s; retaining previous calendar", pid)
        summary = {
            "paper_id": pid,
            "checked_at": checked_at,
            "visible_notes": len(snapshot),
            **outcome,
        }
        if failover_meta:
            summary["account_failover"] = failover_meta
        return summary
    except Exception as exc:
        error = details(exc)
        _record_check_failure_if_current(
            db,
            pid,
            error,
            now,
            fetch_gen=bound_gen,
            expected_lifecycle_id=bound_lc,
            record_fn=record,
        )
        raise


def _is_outbox_row_claimable(
    next_try: float,
    now: float,
    lease_token: str,
    lease_boot_id: str,
    lease_pid: int,
    lease_mono_until: float,
    *,
    cur_boot_id: str | None,
    now_mono: float,
    lease_owner_start: str = "",
) -> bool:
    """Decide whether an outbox row may be claimed, insulating active leases from wall-clock jumps."""
    if not lease_token:
        return float(next_try) <= float(now)
    # Only declare a cross-reboot transition when BOTH boot session UUIDs are known and distinct.
    if lease_boot_id and cur_boot_id and lease_boot_id != cur_boot_id:
        return float(next_try) <= float(now)
    # Same boot session OR boot ID unavailable: honor monotonic lease + live owner identity.
    if lease_mono_until and float(lease_mono_until) > 0:
        expected_start = lease_owner_start or None
        owner_alive = (int(lease_pid) == os.getpid()) or (
            int(lease_pid) > 0 and is_process_alive(int(lease_pid), expected_start_time=expected_start)
        )
        if owner_alive and float(lease_mono_until) > float(now_mono):
            # Active live owner within its monotonic lease window: immune to wall-clock jumps
            # and never mistaken for a cross-reboot lease when boot_id is unavailable.
            return False
        # Either the monotonic lease genuinely expired or the owning process exited/crashed.
        return True
    # Synthetic calendar-clock lease (lease_mono_until <= 0): use calendar next_try.
    return float(next_try) <= float(now)


def _claim_outbox_row(
    db,
    oid,
    now,
    *,
    lease_seconds=_OUTBOX_CLAIM_LEASE_SECONDS,
    enforce_monotonic_lease: bool = False,
):
    """Atomically claim a specific due outbox row with a unique lease_token and non-reusable msg_id."""
    lease_until = float(now) + float(lease_seconds)
    lease_token = secrets.token_hex(16)
    fallback_msg_id = secrets.token_hex(16)
    cur_boot_id = get_system_boot_id()
    now_mono = time.monotonic()
    new_boot_id = (cur_boot_id or "") if enforce_monotonic_lease else ""
    new_pid = os.getpid() if enforce_monotonic_lease else 0
    new_mono_until = (now_mono + float(lease_seconds)) if enforce_monotonic_lease else 0.0
    new_owner_start = (process_start_time(os.getpid()) or "") if enforce_monotonic_lease else ""

    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        meta = db.execute(
            """SELECT next_try, lease_token, lease_boot_id, lease_pid, lease_mono_until, lease_owner_start
               FROM outbox WHERE id=?""",
            (oid,),
        ).fetchone()
        if meta is None:
            db.commit()
            return None
        row_next_try, row_lease_token, row_boot_id, row_pid, row_mono_until, row_owner_start = meta
        if not _is_outbox_row_claimable(
            row_next_try,
            float(now),
            row_lease_token or "",
            row_boot_id or "",
            int(row_pid or 0),
            float(row_mono_until or 0.0),
            cur_boot_id=cur_boot_id,
            now_mono=now_mono,
            lease_owner_start=row_owner_start or "",
        ):
            db.commit()
            return None
        cur = db.execute(
            """UPDATE outbox
               SET next_try=?,
                   lease_token=?,
                   lease_boot_id=?,
                   lease_pid=?,
                   lease_mono_until=?,
                   lease_owner_start=?,
                   msg_id=CASE WHEN msg_id='' THEN ? ELSE msg_id END
               WHERE id=? AND lease_token=?""",
            (
                lease_until,
                lease_token,
                new_boot_id,
                new_pid,
                new_mono_until,
                new_owner_start,
                fallback_msg_id,
                oid,
                row_lease_token or "",
            ),
        )
        if cur.rowcount != 1:
            db.commit()
            return None
        row = db.execute(
            "SELECT id, body, attempts, reminder_id, msg_id, lease_token FROM outbox WHERE id=? AND lease_token=?",
            (oid, lease_token),
        ).fetchone()
        db.commit()
        return row
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def _claim_next_due_outbox_row(
    db,
    channel_id,
    now,
    *,
    lease_seconds=_OUTBOX_CLAIM_LEASE_SECONDS,
    enforce_monotonic_lease: bool = False,
    enforce_unrouted_gate: bool = True,
):
    """Atomically select, expire-check, claim, and return the next due outbox row for a channel."""
    from .milestone_reminders import expire_before_send

    lease_until = float(now) + float(lease_seconds)
    cur_boot_id = get_system_boot_id()
    now_mono = time.monotonic()
    new_boot_id = (cur_boot_id or "") if enforce_monotonic_lease else ""
    new_pid = os.getpid() if enforce_monotonic_lease else 0
    new_mono_until = (now_mono + float(lease_seconds)) if enforce_monotonic_lease else 0.0
    new_owner_start = (process_start_time(os.getpid()) or "") if enforce_monotonic_lease else ""

    if db.in_transaction:
        db.commit()
    db.execute("BEGIN IMMEDIATE")
    try:
        if has_pending_channel_sync(db):
            # Pending 2-phase channel publish/reconciliation: pause delivery cleanly.
            db.commit()
            return None
        after_id = 0
        for _ in range(500):
            try:
                row = db.execute(
                    """SELECT id, body, next_try, reminder_id, lease_token, lease_boot_id, lease_pid,
                              lease_mono_until, lease_owner_start, paper_id, lifecycle_id, routing_source
                       FROM outbox
                       WHERE channel_id=? AND id > ? ORDER BY id LIMIT 1""",
                    (channel_id, after_id),
                ).fetchone()
            except sqlite3.OperationalError:
                row = db.execute(
                    """SELECT id, body, next_try, reminder_id, lease_token, lease_boot_id, lease_pid,
                              lease_mono_until, lease_owner_start, '', 0, ''
                       FROM outbox
                       WHERE channel_id=? AND id > ? ORDER BY id LIMIT 1""",
                    (channel_id, after_id),
                ).fetchone()
            if row is None:
                db.commit()
                return None
            (
                oid,
                row_body,
                next_try,
                reminder_id,
                row_lease_token,
                row_boot_id,
                row_pid,
                row_mono_until,
                row_owner_start,
                row_paper_id,
                row_lifecycle_id,
                row_routing_source,
            ) = row
            routing_state = read_channel_routing_state(db)
            if routing_state is not None and routing_state["settings_dir_managed"]:
                enabled_set = set(routing_state["enabled_channel_ids"])
                is_legacy_cli_isolated = (
                    enforce_unrouted_gate
                    and (channel_id == "")
                    and (str(row_routing_source or "") == "legacy_env_cli")
                )
                is_unrouted_stale = (
                    enforce_unrouted_gate
                    and (channel_id == "")
                    and (str(row_routing_source or "") != "legacy_env_cli")
                )
                is_channel_disabled = bool(channel_id) and (channel_id not in enabled_set)
                if is_legacy_cli_isolated or is_unrouted_stale or is_channel_disabled:
                    if is_unrouted_stale and _is_outbox_row_claimable(
                        next_try,
                        float(now),
                        row_lease_token or "",
                        row_boot_id or "",
                        int(row_pid or 0),
                        float(row_mono_until or 0.0),
                        cur_boot_id=cur_boot_id,
                        now_mono=now_mono,
                        lease_owner_start=row_owner_start or "",
                    ):
                        db.execute(
                            "DELETE FROM outbox WHERE id=? AND lease_token=?",
                            (oid, row_lease_token or ""),
                        )
                    else:
                        after_id = oid
                    continue
            eff_paper_id = str(row_paper_id or "").strip() or _extract_legacy_outbox_paper_id(
                row_body, reminder_id=reminder_id, db=db
            )
            eff_lc = int(row_lifecycle_id or 0)
            if eff_paper_id and _has_pending_paper_delete(db, eff_paper_id):
                # Reversible Tx1 delete intent in progress: pause/skip without deleting outbox
                # or marking reminders skipped so OSError rollback preserves 100% of queued items.
                after_id = oid
                continue
            if expire_before_send(db, oid, now, reminder_id=reminder_id, commit=False):
                continue
            if eff_paper_id and _is_paper_irreversibly_inactive(
                db, eff_paper_id, expected_lifecycle_id=(eff_lc if eff_lc > 0 else None)
            ):
                db.execute(
                    "DELETE FROM outbox WHERE id=? AND lease_token=?",
                    (oid, row_lease_token or ""),
                )
                continue
            if not _is_outbox_row_claimable(
                next_try,
                float(now),
                row_lease_token or "",
                row_boot_id or "",
                int(row_pid or 0),
                float(row_mono_until or 0.0),
                cur_boot_id=cur_boot_id,
                now_mono=now_mono,
                lease_owner_start=row_owner_start or "",
            ):
                db.commit()
                return None
            lease_token = secrets.token_hex(16)
            fallback_msg_id = secrets.token_hex(16)
            cur = db.execute(
                """UPDATE outbox
                   SET next_try=?,
                       lease_token=?,
                       lease_boot_id=?,
                       lease_pid=?,
                       lease_mono_until=?,
                       lease_owner_start=?,
                       msg_id=CASE WHEN msg_id='' THEN ? ELSE msg_id END
                   WHERE id=? AND lease_token=?""",
                (
                    lease_until,
                    lease_token,
                    new_boot_id,
                    new_pid,
                    new_mono_until,
                    new_owner_start,
                    fallback_msg_id,
                    oid,
                    row_lease_token or "",
                ),
            )
            if cur.rowcount != 1:
                continue
            claimed = db.execute(
                "SELECT id, body, attempts, reminder_id, msg_id, lease_token FROM outbox WHERE id=? AND lease_token=?",
                (oid, lease_token),
            ).fetchone()
            db.commit()
            return claimed
        db.commit()
        return None
    except Exception:
        if db.in_transaction:
            db.rollback()
        raise


def _db_file_path(db) -> str | None:
    try:
        for _seq, name, filename in db.execute("PRAGMA database_list").fetchall():
            if name == "main" and filename:
                return str(filename)
    except sqlite3.Error:
        pass
    return None


@contextmanager
def _outbox_lease_heartbeat(
    db,
    oid,
    msg_id,
    lease_token,
    *,
    lease_seconds,
    clock,
    enforce_monotonic_lease: bool = False,
):
    """Renew an owned outbox row's calendar and monotonic leases periodically while a send is in-flight."""
    db_path = _db_file_path(db)
    eff_lease = float(lease_seconds)
    if not db_path or eff_lease <= 0:
        yield
        return
    interval = max(0.05, eff_lease / 3.0)
    stop_event = threading.Event()

    def _renew_loop():
        while not stop_event.wait(interval):
            renewed_until = float(clock()) + eff_lease
            renewed_mono = (time.monotonic() + eff_lease) if enforce_monotonic_lease else 0.0
            try:
                with closing(sqlite3.connect(db_path, timeout=5.0)) as conn:
                    with conn:
                        if enforce_monotonic_lease:
                            cur = conn.execute(
                                """UPDATE outbox
                                   SET next_try=?, lease_mono_until=?
                                   WHERE id=? AND msg_id=? AND lease_token=?""",
                                (renewed_until, renewed_mono, oid, msg_id, lease_token),
                            )
                        else:
                            cur = conn.execute(
                                """UPDATE outbox
                                   SET next_try=?
                                   WHERE id=? AND msg_id=? AND lease_token=?""",
                                (renewed_until, oid, msg_id, lease_token),
                            )
                        if cur.rowcount != 1:
                            break
            except sqlite3.Error:
                continue

    thread = threading.Thread(target=_renew_loop, name=f"outbox-lease-{oid}", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop_event.set()
        thread.join(timeout=2.0)


def _load_managed_channels_and_digest(settings_dir: str) -> tuple[list[dict], str | None]:
    """Atomically read enabled managed channels AND the exact SHA-256 of the same settings.enc ciphertext bytes."""
    from .monitor_accounts import read_settings_payload
    from .notifiers import get_enabled_channels

    data, sig, raw_digest = read_settings_payload(
        settings_dir, locked=True, strict=True, return_digest=True
    )
    if sig is None or not isinstance(data, dict):
        return [], None
    if "config" in data and not isinstance(data["config"], dict):
        raise ValueError("Invalid settings config")
    cfg = data.get("config") if isinstance(data.get("config"), dict) else {}
    return get_enabled_channels(cfg), raw_digest


def _verify_outbox_ready_for_transport(
    db,
    oid: int,
    msg_id: str,
    lease_token: str,
    *,
    reminder_id: str | None = None,
    now: float | None = None,
    enforce_unrouted_gate: bool = True,
    expected_channel_hash: str | None = None,
    settings_dir: str | None = None,
    expected_settings_sha256: str | None = None,
) -> tuple[bool, str]:
    """Pre-transport linearization gate executed immediately before EVERY send_fn() invocation.

    Linearization contract: any permanent delete (removing outbox / milestone_reminders / setting
    paper_sync_meta.active=0 / pending_paper_deletes), external settings.enc replacement (verified
    lock-free via SHA-256 digest of raw ciphertext bytes), or SIGTERM (stop.set()) committed before
    transport starts is strictly observed here and cancels external delivery with 0 transport calls.
    NEVER acquires settings.lock -> strictly preserves universal lock order (1 -> 2 -> 3).

    Returns (allowed, reason).
    """
    if stop.is_set():
        return False, "stop"
    if settings_dir and expected_settings_sha256:
        try:
            live_raw = (Path(settings_dir) / "settings.enc").read_bytes()
        except OSError:
            return False, "paused_settings_changed"
        if hashlib.sha256(live_raw).hexdigest() != expected_settings_sha256:
            return False, "paused_settings_changed"
    try:
        row = db.execute(
            "SELECT id, body, reminder_id, paper_id, lifecycle_id, channel_id, routing_source "
            "FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
            (oid, msg_id, lease_token),
        ).fetchone()
    except sqlite3.OperationalError:
        row = db.execute(
            "SELECT id, body, reminder_id, '', 0, channel_id, '' FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
            (oid, msg_id, lease_token),
        ).fetchone()
    if row is None:
        return False, "missing_or_revoked"
    row_body = row[1]
    eff_reminder_id = reminder_id or row[2]
    eff_paper_id = str(row[3] or "").strip()
    eff_lc = int(row[4] or 0)
    row_channel_id = str(row[5] or "")
    row_routing_source = str(row[6] or "")

    if has_pending_channel_sync(db):
        return False, "pending_channel_sync"
    routing_state = read_channel_routing_state(db)
    if routing_state is not None and routing_state["settings_dir_managed"]:
        enabled_set = set(routing_state["enabled_channel_ids"])
        if enforce_unrouted_gate and row_channel_id == "":
            if row_routing_source == "legacy_env_cli":
                return False, "legacy_cli_isolated"
            return False, "channel_revoked"
        if row_channel_id and row_channel_id not in enabled_set:
            return False, "channel_revoked"
        if row_channel_id and expected_channel_hash:
            current_hash = routing_state.get("channel_hashes", {}).get(row_channel_id, "")
            if current_hash and current_hash != expected_channel_hash:
                return False, "channel_config_changed"

    rem = None
    if eff_reminder_id:
        rem = db.execute(
            "SELECT id, paper, expires, status FROM milestone_reminders WHERE id=?",
            (eff_reminder_id,),
        ).fetchone()
        if rem is None or rem[3] != "queued":
            return False, "reminder_revoked"
        if not eff_paper_id:
            eff_paper_id = str(rem[1] or "").strip()

    if not eff_paper_id:
        eff_paper_id = _extract_legacy_outbox_paper_id(row_body, reminder_id=eff_reminder_id, db=db)

    if eff_paper_id and _has_pending_paper_delete(db, eff_paper_id):
        # Reversible Tx1 delete intent: pause cleanly without deleting outbox or skipping reminder.
        return False, "pending_delete"

    if rem is not None and now is not None and float(now) >= float(rem[2]):
        return False, "reminder_revoked"

    if eff_paper_id:
        expected_lc = eff_lc if eff_lc > 0 else None
        if _is_paper_irreversibly_inactive(db, eff_paper_id, expected_lifecycle_id=expected_lc):
            return False, "paper_inactive"

    # Re-check SIGTERM/stop immediately after DB verification right before transport starts.
    if stop.is_set():
        return False, "stop"
    return True, ""


def _deliver_single_channel(
    db,
    channel_id,
    send_fn,
    now,
    realtime,
    *,
    lease_seconds=_OUTBOX_CLAIM_LEASE_SECONDS,
    enforce_unrouted_gate: bool = True,
    expected_channel_hash: str | None = None,
    settings_dir: str | None = None,
    expected_settings_sha256: str | None = None,
):
    from .milestone_reminders import mark_sent
    for _ in range(20):
        if realtime:
            now = time.time()
        if stop.is_set():
            break
        claimed = _claim_next_due_outbox_row(
            db,
            channel_id,
            now,
            lease_seconds=lease_seconds,
            enforce_monotonic_lease=realtime,
            enforce_unrouted_gate=enforce_unrouted_gate,
        )
        if claimed is None:
            break
        oid, body, attempts, reminder_id, msg_id, lease_token = claimed
        if realtime:
            clock = time.time
        else:
            base_now = float(now)
            base_mono = time.monotonic()
            clock = lambda _b=base_now, _m=base_mono: _b + (time.monotonic() - _m)
        db_path = _db_file_path(db)
        cancelled_reason = ""
        try:
            with _outbox_lease_heartbeat(
                db,
                oid,
                msg_id,
                lease_token,
                lease_seconds=lease_seconds,
                clock=clock,
                enforce_monotonic_lease=realtime,
            ):
                # Level 2 cross-process & cross-thread arbitration lock: spans pre-transport
                # verification (short Level 3 read) AND send_fn(body) handoff so permanent delete
                # (Level 1 -> Level 2 -> Level 3) cannot commit Tx2, purge outbox, send SIGTERM,
                # or return HTTP 200 between verification and transport execution.
                with outbox_dispatch_lock(db_path):
                    gate_now = time.time() if realtime else float(now)
                    ready, cancelled_reason = _verify_outbox_ready_for_transport(
                        db,
                        oid,
                        msg_id,
                        lease_token,
                        reminder_id=reminder_id,
                        now=gate_now,
                        enforce_unrouted_gate=enforce_unrouted_gate,
                        expected_channel_hash=expected_channel_hash,
                        settings_dir=settings_dir,
                        expected_settings_sha256=expected_settings_sha256,
                    )
                    if ready and not stop.is_set():
                        send_fn(body)
                    elif ready and stop.is_set():
                        cancelled_reason = "stop"
        except Exception:
            settled_at = time.time() if realtime else float(now)
            retry_at = settled_at + min(3600, 30 * 2 ** min(attempts, 7))
            with db:
                db.execute(
                    """UPDATE outbox
                       SET attempts=attempts+1, next_try=?, lease_token='',
                           lease_boot_id='', lease_pid=0, lease_mono_until=0, lease_owner_start=''
                       WHERE id=? AND msg_id=? AND lease_token=?""",
                    (retry_at, oid, msg_id, lease_token),
                )
            log.warning("Notification delivery failed for channel %s; queued message %s will retry", channel_id or "default", oid)
            break
        if cancelled_reason:
            log.info("Aborted outbox delivery %s at pre-transport gate (%s)", oid, cancelled_reason)
            if cancelled_reason in {"reminder_revoked", "paper_inactive", "channel_revoked"}:
                with db:
                    db.execute(
                        "DELETE FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
                        (oid, msg_id, lease_token),
                    )
                continue
            if cancelled_reason in {
                "stop",
                "pending_delete",
                "pending_channel_sync",
                "channel_config_changed",
                "paused_settings_changed",
                "legacy_cli_isolated",
            }:
                with db:
                    db.execute(
                        """UPDATE outbox
                           SET next_try=0, lease_token='', lease_boot_id='',
                               lease_pid=0, lease_mono_until=0, lease_owner_start=''
                           WHERE id=? AND msg_id=? AND lease_token=?""",
                        (oid, msg_id, lease_token),
                    )
                if cancelled_reason in {
                    "stop",
                    "pending_channel_sync",
                    "channel_config_changed",
                    "paused_settings_changed",
                    "legacy_cli_isolated",
                }:
                    break
                continue
            # missing_or_revoked: row already purged/reclaimed elsewhere
            continue
        settled_at = time.time() if realtime else now
        with db:
            cur = db.execute(
                "DELETE FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
                (oid, msg_id, lease_token),
            )
            if cur.rowcount == 1:
                mark_sent(db, oid, settled_at, reminder_id=reminder_id)
        log.info("Delivered notification %s (channel=%s)", oid, channel_id or "default")
        stop.wait(0.6)  # Avoid bursts against webhook rate limits.


def deliver(db, sender=None, now=None, channels=None, *, lease_seconds=None):
    realtime = now is None
    now = time.time() if now is None else now
    eff_lease = _OUTBOX_CLAIM_LEASE_SECONDS if lease_seconds is None else float(lease_seconds)

    settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
    if sender is None and settings_dir:
        if has_pending_channel_sync(db):
            # Always reconcile interrupted 2-phase channel publishes BEFORE empty-outbox early return
            # so 0->1 enablement failures recover even when outbox is empty!
            reconcile_channel_routing_state_from_dir(settings_dir, _db_file_path(db))
        else:
            drift_res = sync_managed_channel_routing_if_drifted(settings_dir, _db_file_path(db))
            if drift_res == "deferred_unreadable" and channels is None:
                log.warning("Managed settings unreadable; pausing notification delivery for retry")
                return

    distinct_channels = [
        row[0] for row in db.execute("SELECT DISTINCT channel_id FROM outbox ORDER BY channel_id").fetchall()
    ]
    if not distinct_channels:
        return

    if sender is not None:
        # Custom sender callable (used by tests & legacy single-sender callers); still isolated per channel_id.
        for channel_id in distinct_channels:
            if stop.is_set():
                break
            _deliver_single_channel(
                db,
                channel_id,
                sender,
                now,
                realtime,
                lease_seconds=eff_lease,
                enforce_unrouted_gate=False,
            )
        return

    from .notifiers import load_runtime_channels, send_channel
    if has_pending_channel_sync(db):
        return

    expected_settings_sha256 = None
    if channels is None:
        try:
            if settings_dir:
                active_list, expected_settings_sha256 = _load_managed_channels_and_digest(settings_dir)
            else:
                active_list = load_runtime_channels(raise_on_error=False)
        except Exception:
            # Managed-mode settings.enc is unreadable/undecryptable: stay paused cleanly,
            # NEVER fall back to startup FEISHU_WEBHOOK_URL env var!
            log.warning("Managed settings unreadable; pausing notification delivery for retry")
            return
    else:
        active_list = [ch for ch in channels if ch.get("enabled", True)]
    active_by_id = {ch["id"]: ch for ch in active_list if ch.get("id")}
    env_feishu = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    routing_state = read_channel_routing_state(db)
    is_managed_db = bool(settings_dir) or bool(routing_state and routing_state["settings_dir_managed"])

    for channel_id in distinct_channels:
        if stop.is_set():
            break
        if channel_id == "":
            # Strict legacy_env_cli isolation: channel_id == '' may ONLY deliver to an explicit
            # FEISHU_WEBHOOK_URL in unmanaged CLI mode, NEVER forwarded to newly created managed channels!
            if env_feishu and not is_managed_db:
                _deliver_single_channel(db, channel_id, send_feishu, now, realtime, lease_seconds=eff_lease)
            continue

        ch = active_by_id.get(channel_id)
        if not ch:
            # Channel disabled or deleted; keep row untouched without blocking other channels.
            continue
        ch_hash = channel_config_hash(ch)
        _deliver_single_channel(
            db,
            channel_id,
            lambda body, _ch=ch: send_channel(_ch, body, urlopen_fn=urlopen, verify_dns=_ch["type"] in {"webhook", "bark", "email"}),
            now,
            realtime,
            lease_seconds=eff_lease,
            expected_channel_hash=ch_hash,
            settings_dir=settings_dir or None,
            expected_settings_sha256=expected_settings_sha256,
        )


def worker_lock_path(state_db_path) -> Path:
    return Path(state_db_path).expanduser().resolve().parent / "worker.lock"


def _expected_parent_pid() -> int | None:
    raw = os.getenv("MONITOR_PARENT_PID", "").strip()
    if not raw:
        return None
    try:
        pid = int(raw)
        return pid if pid > 0 else None
    except ValueError:
        return None


def _expected_parent_start_time() -> str | None:
    raw = os.getenv("MONITOR_PARENT_START_TIME", "").strip()
    return raw or None


def _check_parent_alive(expected_ppid: int | None, expected_start_time: str | None = None) -> bool:
    if expected_ppid is None:
        return True
    if not is_parent_alive(expected_ppid, expected_start_time=expected_start_time):
        log.warning("Parent supervisor process %s exited; stopping worker cleanly", expected_ppid)
        stop.set()
        notification_ready.set()
        return False
    return True


def notification_loop(path, expected_ppid=None, expected_start_time=None, *, paper_lifecycle_map=None):
    """Use a separate connection so slow source reads cannot block scheduled reminders."""
    from .milestone_reminders import tick, read_runtime
    from .notifiers import has_enabled_channels
    db = connect(path)
    try:
        while not stop.is_set():
            if not _check_parent_alive(expected_ppid, expected_start_time):
                break
            notification_ready.clear()
            try:
                settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
                if settings_dir and has_pending_channel_sync(db):
                    reconcile_channel_routing_state_from_dir(settings_dir, path)
                runtime = read_runtime()
                tick(db, runtime, time.time(), paper_lifecycle_map=paper_lifecycle_map)
                if has_enabled_channels(runtime.get("config", {})) or (
                    not settings_dir and os.getenv("FEISHU_WEBHOOK_URL")
                ):
                    deliver(db)
                elif settings_dir and not has_pending_channel_sync(db):
                    with outbox_dispatch_lock(path):
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            if not has_pending_channel_sync(db):
                                routing_state = read_channel_routing_state(db)
                                if routing_state is None or (
                                    routing_state["settings_dir_managed"] and not routing_state["enabled_channel_ids"]
                                ):
                                    prune_unrouted_outbox(db)
                            db.commit()
                        except Exception:
                            if db.in_transaction:
                                db.rollback()
                            raise
            except Exception:
                # Never deliver queued reminders without reconciling the current settings.
                log.warning("Notification scheduling unavailable; retaining queue for retry")
            notification_ready.wait(10)
    finally:
        db.close()


def healthcheck():
    db = sqlite3.connect(os.getenv("STATE_DB", "/data/monitor.sqlite3"))
    try:
        row = db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
        return 0 if row and time.time() - row[0] < 180 else 1
    finally:
        db.close()


def _parse_paper_lifecycle_map(db, ids: list[str]) -> dict[str, int]:
    """Bind each monitored paper to its persistent lifecycle_id from env or SQLite startup state."""
    env_map: dict[str, int] = {}
    raw = os.getenv("PAPER_LIFECYCLE_MAP", "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k, v in parsed.items():
                    if not isinstance(v, bool) and isinstance(v, int) and v > 0:
                        env_map[str(k)] = int(v)
        except (TypeError, ValueError):
            pass
    bound: dict[str, int] = {}
    for pid in ids:
        if pid in env_map:
            bound[pid] = env_map[pid]
            continue
        meta = _read_paper_sync_meta(db, pid)
        if meta is not None:
            _next_g, _comm_g, active, lc = meta
            # If already inactive at startup, bind an impossible token (-1) so it is always skipped.
            bound[pid] = lc if active == 1 else -1
        else:
            bound[pid] = 1
    return bound


def _run_single_paper_cli(pid, *, silent=False, fetch_gen=None, lifecycle_id=None):
    """Bounded subprocess entrypoint for single-paper sync; outputs structured JSON only."""
    logging.disable(logging.CRITICAL)
    eff_gen = fetch_gen
    if eff_gen is None:
        raw_env_gen = os.getenv("MONITOR_FETCH_GEN", "").strip()
        if raw_env_gen.isdigit() and int(raw_env_gen) > 0:
            eff_gen = int(raw_env_gen)
    eff_lc = lifecycle_id
    if eff_lc is None:
        raw_env_lc = os.getenv("MONITOR_LIFECYCLE_ID", "").strip()
        if raw_env_lc.isdigit() and int(raw_env_lc) > 0:
            eff_lc = int(raw_env_lc)
    db = connect(os.getenv("STATE_DB", "/data/monitor.sqlite3"))
    try:
        with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
            summary = check_paper_once(
                db,
                pid,
                silent=silent,
                refresh_calendar=True,
                fetch_gen=eff_gen,
                lifecycle_id=eff_lc,
            )
        result = {"ok": True, **summary}
    except Exception as exc:
        from .openreview_sessions import RequestFailure
        from .check_diagnostics import details
        error = details(exc)
        category = error["category"]
        status_map = {
            "mfa_required": 428,
            "client_version": 426,
            "rate_limit": 429,
            "authentication": 401,
            "permission": 403,
            "not_found": 404,
            "timeout": 504,
        }
        code = status_map.get(category, 502)
        message = error["summary"]
        if error.get("endpoint") and error.get("http_status"):
            message += f"（接口 {error['endpoint']}，HTTP {error['http_status']}）"
        result = {"ok": False, "status": code, "message": message, "error": error}
    finally:
        db.close()
    print(json.dumps(result, ensure_ascii=False))
    if not result["ok"]:
        raise SystemExit(1)


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--test-notification", action="store_true")
    parser.add_argument("--check-paper", default="")
    parser.add_argument("--silent", action="store_true")
    parser.add_argument("--state-db", default="")
    parser.add_argument("--fetch-gen", type=int, default=None)
    parser.add_argument("--lifecycle-id", type=int, default=None)
    args = parser.parse_args()
    if args.state_db:
        os.environ["STATE_DB"] = args.state_db
    if args.healthcheck:
        raise SystemExit(healthcheck())
    if args.check_paper:
        _run_single_paper_cli(
            paper_id(args.check_paper),
            silent=args.silent,
            fetch_gen=args.fetch_gen,
            lifecycle_id=args.lifecycle_id,
        )
        return
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("openreview").setLevel(logging.CRITICAL)
    url = urlparse(os.environ.get("FEISHU_WEBHOOK_URL", ""))
    if os.getenv("FEISHU_WEBHOOK_URL") and (url.scheme != "https" or url.hostname not in {"open.feishu.cn", "open.larksuite.com"}
            or not url.path.startswith("/open-apis/bot/v2/hook/") or url.username or url.password):
        raise ValueError("Set FEISHU_WEBHOOK_URL to a Feishu/Lark custom robot webhook")
    if args.test_notification:
        send_feishu(test_card(lang=load_runtime_locale()))
        return
    ids = list(dict.fromkeys(paper_id(p) for p in os.getenv("PAPER_IDS", "").split(",") if p.strip()))
    if not ids:
        raise ValueError("PAPER_IDS must contain at least one submission ID or URL")
    if bool(os.getenv("OPENREVIEW_USERNAME")) != bool(os.getenv("OPENREVIEW_PASSWORD")):
        raise ValueError("Set both OPENREVIEW_USERNAME and OPENREVIEW_PASSWORD")
    interval = max(60, int(os.getenv("POLL_INTERVAL_SECONDS", "300")))
    state_db = args.state_db or os.getenv("STATE_DB", "/data/monitor.sqlite3")
    expected_ppid = _expected_parent_pid()
    expected_start_time = _expected_parent_start_time()
    lock_file = worker_lock_path(state_db)
    worker_lock = try_acquire_singleton_lock(lock_file)
    if worker_lock is None:
        log.warning("Another monitor worker is already active for %s; exiting cleanly", lock_file)
        return
    try:
        try:
            write_worker_owner_record(state_db)
        except OSError:
            pass
        db = connect(state_db)
        # A hung SDK call exits the process on POSIX, allowing the supervisor to recover it.
        def deadline(signum, frame):
            os._exit(1)
        install_signal_handlers(lambda *_: stop.set(), on_alarm=deadline)
        due = 0
        last_wall = time.time()
        last_mono = time.monotonic()
        failures = {pid: count for pid,count in db.execute('SELECT paper,failures FROM checks') if count}
        next_checks = {}
        lifecycle_map = _parse_paper_lifecycle_map(db, ids)
        from .account_failover import (
            attempt_account_failover,
            clear_failover_cooldown,
            is_failover_eligible_error,
        )
        from .check_diagnostics import details, record, resolved, retry_delay
        from .monitor_accounts import account_key_for_paper
        dispatcher = threading.Thread(
            target=notification_loop,
            args=(state_db, expected_ppid, expected_start_time),
            kwargs={"paper_lifecycle_map": lifecycle_map},
            daemon=True,
        )
        dispatcher.start()
        try:
            while not stop.is_set():
                if not _check_parent_alive(expected_ppid, expected_start_time):
                    break
                now_wall = time.time()
                now_mono = time.monotonic()
                wake_jump = detect_sleep_wake(last_wall, now_wall, last_mono, now_mono, interval)
                if wake_jump > 0:
                    log.info("Detected sleep/wake time jump (%.0fs); scheduling immediate catch-up check", wake_jump)
                    adjust_schedules_after_wake(next_checks, now_wall - last_wall, now_mono - last_mono)
                    due = now_mono
                last_wall, last_mono = now_wall, now_mono
                if time.monotonic() >= due:
                    blocked_accounts = {}
                    for pid in ids:
                        if stop.is_set() or not _check_parent_alive(expected_ppid, expected_start_time):
                            break
                        paper_lc = lifecycle_map.get(pid)
                        if paper_lc is not None and paper_lc <= 0:
                            continue
                        if time.monotonic() < next_checks.get(pid,0):
                            continue
                        acct_key = account_key_for_paper(pid)
                        if acct_key and acct_key in blocked_accounts:
                            info = blocked_accounts[acct_key]
                            if info["category"] == "mfa_required" and _supports_credential_fetch():
                                context = None
                                switched = False
                                fetch_gen = None
                                with alarm_guard(120):
                                    try:
                                        if stop.is_set() or not _check_parent_alive(expected_ppid, expected_start_time):
                                            break
                                        fetch_gen = allocate_fetch_generation(
                                            db, pid, expected_lifecycle_id=paper_lc
                                        )
                                        if fetch_gen is None:
                                            continue
                                        failover_result = attempt_account_failover(
                                            db,
                                            pid,
                                            info["error"],
                                            fetcher=_fetch_for_failover,
                                            now=time.time(),
                                            fetch_gen=fetch_gen,
                                            lifecycle_id=paper_lc,
                                        )
                                        if failover_result is not None:
                                            snapshot = failover_result["snapshot"]
                                            client = failover_result["client"]
                                            root = failover_result["root"]
                                            observe(
                                                db,
                                                pid,
                                                snapshot,
                                                fetch_gen=fetch_gen,
                                                expected_lifecycle_id=paper_lc,
                                            )
                                            now_ok = time.time()
                                            still_current = _record_check_success_if_current(
                                                db,
                                                pid,
                                                now_ok,
                                                fetch_gen=fetch_gen,
                                                expected_lifecycle_id=paper_lc,
                                                resolved_fn=resolved,
                                                clear_cooldown_fn=clear_failover_cooldown,
                                            )
                                            failures.pop(pid, None)
                                            next_checks[pid] = time.monotonic() + interval
                                            fo = failover_result["failover"]
                                            log.info(
                                                "Auto-switched paper %s account from %s to %s (%s)",
                                                pid, fo["from_label"], fo["to_label"], fo["reason"],
                                            )
                                            if still_current:
                                                context = (client, root)
                                            switched = True
                                    except Exception as exc:
                                        log.warning(
                                            "Failover attempt aborted for %s while primary account blocked: %s",
                                            pid, type(exc).__name__,
                                        )
                                if switched:
                                    if context and not stop.is_set():
                                        with alarm_guard(45):
                                            try:
                                                from .paper_progress import refresh_progress
                                                refresh_progress(
                                                    db,
                                                    pid,
                                                    *context,
                                                    fetch_gen=fetch_gen,
                                                    lifecycle_id=paper_lc,
                                                )
                                            except Exception:
                                                log.warning("Progress metadata refresh failed for %s; retaining previous calendar", pid)
                                    stop.wait(1)
                                    continue
                            next_checks[pid] = time.monotonic() + info["delay"]
                            log.info("Skipping paper %s in current round; shared account blocked (%s)", pid, info["category"])
                            continue
                        context = None
                        with alarm_guard(120):
                            fetch_gen = None
                            try:
                                if stop.is_set() or not _check_parent_alive(expected_ppid, expected_start_time):
                                    break
                                failover_result = None
                                fetch_gen = allocate_fetch_generation(
                                    db, pid, expected_lifecycle_id=paper_lc
                                )
                                if fetch_gen is None:
                                    continue
                                if stop.is_set() or not _check_parent_alive(expected_ppid, expected_start_time):
                                    break
                                try:
                                    snapshot, client, root = fetch_snapshot(pid, with_context=True)
                                except Exception as primary_exc:
                                    primary_error = details(primary_exc)
                                    if acct_key and (
                                        primary_error["category"] == "mfa_required"
                                        or (primary_error["category"] == "rate_limit" and primary_error.get("endpoint") == "/login")
                                    ):
                                        primary_delay = retry_delay(primary_error, failures.get(pid, 0) + 1, interval)
                                        blocked_accounts[acct_key] = {
                                            "category": primary_error["category"],
                                            "delay": primary_delay,
                                            "error": primary_error,
                                        }
                                    if is_failover_eligible_error(primary_error) and _supports_credential_fetch():
                                        # Reuse the original fetch_gen & lifecycle_id across failover so
                                        # tombstoned/deleted papers cannot be overwritten or switched by a stale round.
                                        failover_result = attempt_account_failover(
                                            db,
                                            pid,
                                            primary_error,
                                            fetcher=_fetch_for_failover,
                                            now=time.time(),
                                            fetch_gen=fetch_gen,
                                            lifecycle_id=paper_lc,
                                        )
                                    if failover_result is None:
                                        raise
                                    snapshot = failover_result["snapshot"]
                                    client = failover_result["client"]
                                    root = failover_result["root"]
                                snapshot = _confirm_if_unexpected_root_only(db, pid, snapshot, client, root)
                                observe(
                                    db,
                                    pid,
                                    snapshot,
                                    fetch_gen=fetch_gen,
                                    expected_lifecycle_id=paper_lc,
                                )
                                now_ok = time.time()
                                still_current = _record_check_success_if_current(
                                    db,
                                    pid,
                                    now_ok,
                                    fetch_gen=fetch_gen,
                                    expected_lifecycle_id=paper_lc,
                                    resolved_fn=resolved,
                                    clear_cooldown_fn=clear_failover_cooldown,
                                )
                                failures.pop(pid, None)
                                next_checks[pid] = time.monotonic() + interval
                                if failover_result is not None:
                                    fo = failover_result["failover"]
                                    log.info(
                                        "Auto-switched paper %s account from %s to %s (%s)",
                                        pid, fo["from_label"], fo["to_label"], fo["reason"],
                                    )
                                else:
                                    log.info("Checked paper %s", pid)
                                if still_current:
                                    context = (client, root)
                            except Exception as exc:
                                error = details(exc)
                                recorded_failures = _record_check_failure_if_current(
                                    db,
                                    pid,
                                    error,
                                    time.time(),
                                    fetch_gen=fetch_gen,
                                    expected_lifecycle_id=paper_lc,
                                    record_fn=record,
                                )
                                if recorded_failures is None:
                                    continue
                                failures[pid] = recorded_failures
                                delay=retry_delay(error,failures[pid],interval)
                                next_checks[pid]=time.monotonic()+delay
                                if acct_key and (
                                    error["category"] == "mfa_required"
                                    or (error["category"] == "rate_limit" and error.get("endpoint") == "/login")
                                ):
                                    blocked_accounts[acct_key] = {
                                        "category": error["category"],
                                        "delay": delay,
                                        "error": error,
                                    }
                                log.warning("OpenReview check failed for %s (attempt %s): %s; endpoint=%s HTTP=%s retry_in=%ss",
                                            pid,failures[pid],error['summary'],error['endpoint'],error['http_status'] or 'unknown',delay)
                                if failures[pid] in {3, 12, 48}:
                                    alert_t = notification_copy(load_runtime_locale())
                                    tail = (
                                        alert_t["worker_alert_mfa_tail"]
                                        if error["category"] == "mfa_required"
                                        else alert_t["worker_alert_retry_tail"]
                                    )
                                    alert_text = (
                                        f"{alert_t['worker_alert_header']}\n"
                                        f"{alert_t['worker_alert_paper'].format(pid=pid)}\n"
                                        f"{alert_t['worker_alert_detail'].format(failures=failures[pid], summary=error['summary'], endpoint=error['endpoint'], status=error['http_status'] or alert_t['worker_alert_unknown'])}"
                                        f"{tail}"
                                    )
                                    if os.getenv("MONITOR_SETTINGS_DIR", "").strip():
                                        alert_ids, alert_state, _alert_err = _resolve_managed_channel_ids()
                                        alert_channel_ids = alert_ids if alert_state == "confirmed" else None
                                    else:
                                        alert_channel_ids = _target_channel_ids(None)
                                    enqueued_alert = False
                                    db.execute("BEGIN IMMEDIATE")
                                    try:
                                        if is_fetch_generation_current(
                                            db,
                                            pid,
                                            fetch_gen,
                                            expected_lifecycle_id=paper_lc,
                                        ):
                                            _enqueue_messages_in_tx(
                                                db,
                                                [alert_text],
                                                channel_ids=alert_channel_ids,
                                                paper_id=pid,
                                                lifecycle_id=paper_lc,
                                                desktop_paper_id=pid,
                                                desktop_kind="mfa_required" if error["category"] == "mfa_required" else "check_error",
                                                desktop_route="/settings" if error["category"] == "mfa_required" else f"/papers/{pid}",
                                            )
                                            enqueued_alert = True
                                        db.commit()
                                    except Exception:
                                        if db.in_transaction:
                                            db.rollback()
                                        raise
                                    if enqueued_alert:
                                        notification_ready.set()
                        if context and not stop.is_set():
                            # Save paper changes first. Optional calendar access has its own
                            # deadline and cooldown, so a slow source cannot lose a review alert.
                            with alarm_guard(45):
                                try:
                                    from .paper_progress import refresh_progress
                                    refresh_progress(
                                        db,
                                        pid,
                                        *context,
                                        fetch_gen=fetch_gen,
                                        lifecycle_id=paper_lc,
                                    )
                                except Exception:
                                    log.warning("Progress metadata refresh failed for %s; retaining previous calendar", pid)
                        stop.wait(1)
                    due = min(next_checks.values(),default=time.monotonic()+interval)
                    last_wall, last_mono = time.time(), time.monotonic()
                with db:
                    db.execute("INSERT OR REPLACE INTO meta VALUES ('heartbeat', ?)", (time.time(),))
                stop.wait(10)
        finally:
            notification_ready.set()
            dispatcher.join(timeout=25)
            db.close()
    finally:
        clear_worker_owner_record(state_db, expected_pid=os.getpid())
        worker_lock.release()


if __name__ == "__main__":
    main()
