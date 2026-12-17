"""Local calendar reminders. No OpenReview requests and no direct transport calls."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from .i18n import all_localized_values, get_configured_locale, normalize_locale, notification_copy

SHANGHAI = ZoneInfo("Asia/Shanghai")
GRACE = 300  # A short outage may recover; old reminders must not flood the chat.


def settings(config):
    saved = config.get("reminders", {})
    return {"enabled": saved.get("enabled", True),
            "lead_minutes": sorted(set(saved.get("lead_minutes", [1440, 60])), reverse=True),
            "date_only_time": saved.get("date_only_time", "09:00")}


_NON_MILESTONE_TITLE_KEYS = (
    "title_score_update",
    "title_paper_update",
    "title_decision_update",
    "title_baseline",
    "title_check_error",
    "title_notice",
    "title_test_card",
    "title_test_channel",
)


def _is_legacy_milestone_reminder_payload(
    body_text: str,
    paper_id: str,
    *,
    reminder_id: str | None = None,
) -> bool:
    """Strictly verify that a legacy outbox row payload is an authentic milestone reminder card for `paper_id`.

    NEVER matches merely on orange header template + forum URL (real score-update cards also use
    template='orange' and the same forum URL). Explicitly rejects update/score/decision/baseline
    cards and requires unambiguous milestone reminder identity markers.
    """
    if not body_text or not paper_id:
        return False
    try:
        parsed = json.loads(body_text)
    except (TypeError, ValueError):
        return False
    if not isinstance(parsed, dict):
        return False

    card_obj = None
    if parsed.get("kind") == "feishu_card_v2":
        env_kind = parsed.get("event_kind")
        if env_kind is not None and env_kind != "milestone_reminder":
            return False
        env_rem_id = parsed.get("reminder_id")
        if env_rem_id is not None and reminder_id is not None and str(env_rem_id) != str(reminder_id):
            return False
        env_pid = parsed.get("paper_id")
        if env_pid is not None and str(env_pid) != str(paper_id):
            return False
        explicit_ev = parsed.get("event")
        if isinstance(explicit_ev, dict):
            if explicit_ev.get("kind") != "milestone_reminder":
                return False
            ev_pid = explicit_ev.get("paper_id")
            if ev_pid and str(ev_pid) != str(paper_id):
                return False
        card_obj = parsed.get("card")
    elif parsed.get("schema") == "2.0":
        card_obj = parsed
    else:
        return False

    if not isinstance(card_obj, dict):
        return False
    header = card_obj.get("header")
    if not isinstance(header, dict) or header.get("template") != "orange":
        return False
    title = str(((header.get("title") or {}).get("content")) or "").strip()
    if not title:
        return False

    for key in _NON_MILESTONE_TITLE_KEYS:
        for disallowed in all_localized_values(key):
            if title == disallowed or title.startswith(disallowed):
                return False
            tail = disallowed.split("·")[-1].strip() if "·" in disallowed else ""
            if tail and title.endswith(tail):
                return False

    allowed_titles = set(all_localized_values("title_milestone")) | {"OpenReview Monitor · 节点提醒"}
    if title not in allowed_titles:
        return False

    elements = (card_obj.get("body") or {}).get("elements")
    if not isinstance(elements, list) or not elements:
        return False

    expected_urls = {
        f"https://openreview.net/forum?id={paper_id}",
        f"https://openreview.net/forum?id={quote(str(paper_id), safe='')}",
    }
    stage_markers = tuple(f"**{v}**" for v in all_localized_values("milestone_stage"))
    next_markers = tuple(f"**{v}**" for v in all_localized_values("milestone_next"))
    lead_markers = tuple(f"**{v}**" for v in all_localized_values("milestone_lead"))
    disclaimer_markers = all_localized_values("milestone_disclaimer")
    snapshot_footers = all_localized_values("footer_snapshot")

    has_url = False
    has_stage = False
    has_next_and_lead = False
    has_disclaimer = False

    for el in elements:
        if not isinstance(el, dict):
            continue
        tag = el.get("tag")
        if tag == "markdown":
            content = str(el.get("content") or "")
            if any(footer in content for footer in snapshot_footers):
                return False
            if any(m in content for m in stage_markers):
                has_stage = True
            if any(m in content for m in next_markers) and any(m in content for m in lead_markers):
                has_next_and_lead = True
            if any(d in content for d in disclaimer_markers):
                has_disclaimer = True
        elif tag == "button":
            for beh in el.get("behaviors") or []:
                if isinstance(beh, dict) and str(beh.get("default_url") or "") in expected_urls:
                    has_url = True

    return has_url and has_stage and has_next_and_lead and has_disclaimer


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS milestone_reminders (
        id TEXT PRIMARY KEY, paper TEXT NOT NULL, due REAL NOT NULL,
        expires REAL NOT NULL, status TEXT NOT NULL, outbox_id INTEGER,
        updated_at REAL NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS reminder_outbox ON milestone_reminders(outbox_id)")
    # Safe legacy migration: backfill outbox.reminder_id ONLY for currently existing legacy reminder
    # outbox rows that strictly match an authentic milestone reminder card for this paper (never
    # rebinding score-update or other unrelated cards that reused an old ROWID!), and clear stale
    # integer outbox_id pointers whose row is gone or was reused.
    try:
        legacy_rows = db.execute(
            "SELECT id, paper, outbox_id FROM milestone_reminders WHERE status='queued' AND outbox_id IS NOT NULL"
        ).fetchall()
        for rem_id, pid, oid in legacy_rows:
            has_linked = db.execute("SELECT 1 FROM outbox WHERE reminder_id=? LIMIT 1", (rem_id,)).fetchone()
            if has_linked is not None:
                continue
            cand = db.execute(
                "SELECT id, body, reminder_id FROM outbox WHERE id=?",
                (oid,),
            ).fetchone()
            if cand is not None and cand[2] is None:
                body_text = str(cand[1] or "")
                if _is_legacy_milestone_reminder_payload(body_text, pid, reminder_id=rem_id):
                    db.execute(
                        "UPDATE outbox SET reminder_id=? WHERE id=? AND reminder_id IS NULL",
                        (rem_id, oid),
                    )
                    continue
            db.execute("UPDATE milestone_reminders SET outbox_id=NULL WHERE id=?", (rem_id,))
    except Exception:
        pass
    db.commit()


def read_runtime():
    directory = os.getenv("MONITOR_SETTINGS_DIR")
    if not directory:
        return {"enabled": False, "config": {}}
    from .monitor_accounts import read_settings_payload
    data, sig = read_settings_payload(directory, locked=True, strict=True)
    if sig is None or not isinstance(data, dict):
        raise FileNotFoundError(f"Managed settings.enc missing or unreadable in {directory}")
    return data


def target_time(event, prefs):
    if event.get("precision") == "timestamp":
        return float(event["at"])
    # This is explicitly a reminder reference in Beijing, not a conference deadline.
    return datetime.fromisoformat(event["date"] + "T" + prefs["date_only_time"]).replace(
        tzinfo=SHANGHAI).timestamp()


def identity(pid, event, target, minutes):
    raw = [pid, event["key"], target, minutes, event.get("precision")]
    return hashlib.sha256(json.dumps(raw, separators=(",", ":")).encode()).hexdigest()


def lead_label(minutes, *, lang=None):
    t = notification_copy(lang)
    if minutes % 1440 == 0:
        return t["lead_days"].format(n=minutes // 1440)
    if minutes % 60 == 0:
        return t["lead_hours"].format(n=minutes // 60)
    return t["lead_minutes"].format(n=minutes)


def reminder_card(pid, metadata, progress, event, target, minutes, *, lang=None):
    from .feishu_cards import card, md, markdown, button
    norm_lang = normalize_locale(lang)
    t = notification_copy(norm_lang)
    date_only = event.get("precision") != "timestamp"
    when = datetime.fromtimestamp(target, SHANGHAI).strftime("%Y-%m-%d %H:%M")
    title = metadata.get("title") or pid
    venue = metadata.get("venue") or progress.get("venue_id") or t["milestone_venue_tba"]
    sep = "　" if norm_lang in {"zh-CN", "zh-TW", "ja"} else "  "
    elements = [
        md("**" + markdown(title, 240) + "**\n" + markdown(venue, 100)),
        {"tag": "hr"},
        md(f"**{t['milestone_stage']}**{sep}" + markdown(progress["label"], 100)),
        md(
            f"**{t['milestone_next']}**{sep}" + markdown(event["label"], 100)
            + f"\n**{t['milestone_lead']}**{sep}" + lead_label(minutes, lang=norm_lang)
        ),
        md(
            f"**{t['milestone_ref_time'] if date_only else t['milestone_planned_time']}**{sep}"
            + when + t["milestone_tz_beijing"]
        ),
    ]
    if date_only:
        date_note = t["milestone_date_only_note"].format(date=markdown(event["date"]))
        if event.get("timezone"):
            date_note += t["milestone_source_tz"].format(tz=markdown(event["timezone"], 80))
        elements.append(md(date_note))
    elements.extend([
        md(t["milestone_disclaimer"]),
        button("https://openreview.net/forum?id=" + pid, t["btn_view_paper"], lang=norm_lang),
    ])
    return card(t["title_milestone"], "orange", elements)


def tick(db, runtime, now, *, paper_lifecycle_map=None):
    """Reconcile next events, cancel invalid queued cards, atomically enqueue crossings.

    Enforces universal lock order (all settings/channels/locale resolved before SQLite BEGIN IMMEDIATE)
    and verifies per-paper active state, lifecycle_id, non-pending-delete, and pending-row CAS
    inside the SAME BEGIN IMMEDIATE transaction before inserting into outbox or desktop_events.
    """
    from .paper_lifecycle import active_papers
    from .paper_progress import load_progress
    from .feishu_cards import encode_card
    from .feishu_worker import (
        _db_file_path,
        _enqueue_messages_in_tx,
        _has_pending_paper_delete,
        _is_outbox_row_claimable,
        _is_paper_irreversibly_inactive,
        _target_channel_ids,
        has_pending_channel_sync,
        load_all_snapshots,
        read_channel_routing_state,
        read_transaction,
        reconcile_channel_routing_state_from_dir,
        settings_routing_fingerprint,
        sync_managed_channel_routing_if_drifted,
    )
    from .notifiers import get_enabled_channels
    from .platform_compat import get_system_boot_id, outbox_dispatch_lock
    import time as _time

    db_path = _db_file_path(db)
    settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
    if not getattr(db, "in_transaction", False) and settings_dir:
        if has_pending_channel_sync(db):
            reconcile_channel_routing_state_from_dir(settings_dir, db_path)
        else:
            if sync_managed_channel_routing_if_drifted(settings_dir, db_path) == "deferred_unreadable":
                return

    if not isinstance(runtime, dict):
        raise ValueError("Invalid runtime settings payload")
    if "config" in runtime and not isinstance(runtime["config"], dict):
        raise ValueError("Invalid runtime config payload")
    config = runtime.get("config", {})
    prefs = settings(config)
    enabled_channels = get_enabled_channels(config)
    pre_channel_ids = _target_channel_ids(enabled_channels)
    desktop_mode = os.getenv("MONITOR_DESKTOP_MODE", "").strip().lower() in {"1", "true", "yes"}
    lang = get_configured_locale(config)
    lc_map = paper_lifecycle_map if isinstance(paper_lifecycle_map, dict) else {}

    active = {}
    if runtime.get("enabled") and prefs["enabled"] and (enabled_channels or desktop_mode):
        with read_transaction(db):
            snapshots = load_all_snapshots(db)
            for pid in active_papers(config):
                if pid not in snapshots:
                    continue
                metadata = config.get("paper_metadata", {}).get(pid, {})
                progress = load_progress(db, pid, snapshots[pid], metadata, now=now)
                event = progress.get("next_event")
                if not event:
                    continue
                target = target_time(event, prefs)
                for minutes in prefs["lead_minutes"]:
                    due = target - minutes * 60
                    key = identity(pid, event, target, minutes)
                    # Never deliver a reminder after the next configured threshold.
                    later = [target - m * 60 for m in prefs["lead_minutes"] if m < minutes]
                    expires = min([due + GRACE, target] + later)
                    active[key] = (pid, due, expires, metadata, progress, event, target, minutes)

    # Pre-render encoded cards before opening BEGIN IMMEDIATE (keeps SQLite write tx minimal).
    rendered_cards = {}
    for key, value in active.items():
        pid, due, expires, metadata, progress, event, target, minutes = value
        if due <= now < expires:
            rendered_cards[key] = encode_card(
                reminder_card(pid, metadata, progress, event, target, minutes, lang=lang),
                lang=lang,
                event_kind="milestone_reminder",
                reminder_id=key,
                paper_id=pid,
            )

    # Acquire Level 2 outbox_dispatch_lock BEFORE Level 3 SQLite BEGIN IMMEDIATE when revoking/updating
    # reminder outbox rows, so we NEVER overlap with a transport that already passed the pre-transport gate.
    with outbox_dispatch_lock(db_path):
        started_tx = False
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            if has_pending_channel_sync(db):
                # Channel routing sync is still unresolved: defer reminder transitions cleanly for retry.
                if started_tx:
                    db.commit()
                return
            # Check live lifecycle/active/pending-delete state inside BEGIN IMMEDIATE!
            paper_pending_delete_cache: dict[str, bool] = {}
            paper_allowed_cache: dict[str, bool] = {}
            routing_state = read_channel_routing_state(db)
            if (
                settings_dir
                and routing_state is not None
                and routing_state["settings_dir_managed"]
                and (
                    not routing_state.get("synced_fingerprint", "")
                    or routing_state.get("synced_fingerprint", "") != settings_routing_fingerprint(config)
                )
            ):
                # Live runtime config drifted from SQLite channel_routing_state: defer cleanly for retry.
                if started_tx:
                    db.commit()
                return
            auth_enabled_channels = (
                list(routing_state["enabled_channel_ids"])
                if (routing_state is not None and routing_state["settings_dir_managed"])
                else [ch["id"] for ch in enabled_channels if ch.get("id")]
            )
            cur_boot_id = get_system_boot_id()
            now_mono = _time.monotonic()

            def _delete_claimable_reminder_outbox(rem_key: str) -> int:
                """Delete claimable reminder outbox rows strictly by reminder_id + immutable msg_id.

                NEVER matches by reusable integer outbox.id (prevents deleting unrelated rows on
                legacy non-AUTOINCREMENT outbox tables after ROWID reuse).
                """
                q_rows = db.execute(
                    """SELECT id, msg_id, next_try, lease_token, lease_boot_id, lease_pid,
                              lease_mono_until, lease_owner_start
                       FROM outbox WHERE reminder_id=?""",
                    (rem_key,),
                ).fetchall()
                remaining = 0
                for q_oid, q_msg_id, q_nt, q_tok, q_boot, q_pid, q_mono, q_start in q_rows:
                    if (not q_tok) or _is_outbox_row_claimable(
                        q_nt,
                        float(now),
                        q_tok or "",
                        q_boot or "",
                        int(q_pid or 0),
                        float(q_mono or 0.0),
                        cur_boot_id=cur_boot_id,
                        now_mono=now_mono,
                        lease_owner_start=q_start or "",
                    ):
                        db.execute(
                            "DELETE FROM outbox WHERE id=? AND reminder_id=? AND COALESCE(msg_id, '')=? AND COALESCE(lease_token, '')=?",
                            (q_oid, rem_key, q_msg_id or "", q_tok or ""),
                        )
                    else:
                        remaining += 1
                return remaining

            def _paper_has_pending_delete(pid: str) -> bool:
                if pid not in paper_pending_delete_cache:
                    paper_pending_delete_cache[pid] = _has_pending_paper_delete(db, pid)
                return paper_pending_delete_cache[pid]

            def _paper_is_current(pid: str) -> bool:
                if pid not in paper_allowed_cache:
                    expected_lc = lc_map.get(pid)
                    if expected_lc is not None and int(expected_lc) <= 0:
                        paper_allowed_cache[pid] = False
                    else:
                        paper_allowed_cache[pid] = not _is_paper_irreversibly_inactive(
                            db,
                            pid,
                            expected_lifecycle_id=expected_lc,
                        )
                return paper_allowed_cache[pid]

            rows = {
                row[0]: row[1:]
                for row in db.execute(
                    "SELECT id,paper,due,expires,status,outbox_id,updated_at FROM milestone_reminders"
                ).fetchall()
            }
            for key, row in rows.items():
                pid, due, expires, status, oid, updated = row
                if _paper_has_pending_delete(pid):
                    # Reversible Tx1 delete intent in progress: pause/defer without deleting outbox
                    # or marking reminders skipped so OSError rollback preserves 100% of reminders.
                    continue
                paper_ok = _paper_is_current(pid)
                if key in active and paper_ok and status in {"pending", "queued"}:
                    expires = active[key][2]
                    db.execute("UPDATE milestone_reminders SET expires=? WHERE id=?", (expires, key))
                # Always evaluate expiry / deactivation / cancellation BEFORE desktop-only revocation!
                if status in {"pending", "queued"} and (key not in active or not paper_ok or now >= expires):
                    rem_left = _delete_claimable_reminder_outbox(key)
                    if rem_left == 0:
                        db.execute(
                            "UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?",
                            (now, key),
                        )
                    continue
                if status == "queued" and key in active and paper_ok and not auth_enabled_channels and oid is not None:
                    # External channels are now disabled while desktop mode remains active: retract any
                    # non-in-flight outbox rows under dispatch lock; if an active transport is already
                    # running, let its settlement update status cleanly.
                    rem_left = _delete_claimable_reminder_outbox(key)
                    if rem_left == 0:
                        db.execute(
                            "UPDATE milestone_reminders SET status='sent',outbox_id=NULL,updated_at=? WHERE id=?",
                            (now, key),
                        )
            for key, value in active.items():
                pid, due, expires, metadata, progress, event, target, minutes = value
                if _paper_has_pending_delete(pid) or not _paper_is_current(pid):
                    continue
                row = rows.get(key)
                if row is None:
                    # Start watching future thresholds only; enabling never replays missed alerts.
                    db.execute(
                        "INSERT INTO milestone_reminders VALUES (?,?,?,?,?,NULL,?)",
                        (key, pid, due, expires, "pending" if due > now else "skipped", now),
                    )
                elif row[3] == "skipped" and due > now:
                    db.execute(
                        "UPDATE milestone_reminders SET status='pending',expires=?,updated_at=? WHERE id=?",
                        (expires, now, key),
                    )
                elif row[3] == "pending" and due <= now < expires:
                    # Atomically claim the still-pending row BEFORE inserting into outbox / desktop_events!
                    cur = db.execute(
                        "UPDATE milestone_reminders SET status='queued',updated_at=? "
                        "WHERE id=? AND paper=? AND status='pending'",
                        (now, key, pid),
                    )
                    if cur.rowcount != 1:
                        continue
                    body = rendered_cards[key]
                    eff_channel_ids = list(auth_enabled_channels) if (routing_state is not None and routing_state["settings_dir_managed"]) else pre_channel_ids
                    oid = _enqueue_messages_in_tx(
                        db,
                        [body],
                        channel_ids=eff_channel_ids,
                        reminder_id=key,
                        paper_id=pid,
                        lifecycle_id=lc_map.get(pid),
                        record_desktop=True,
                        desktop_paper_id=pid,
                        desktop_kind="milestone_reminder",
                        desktop_route=f"/papers/{pid}",
                    )
                    if oid is None and not eff_channel_ids:
                        # Desktop-only mode with 0 external channels: already recorded in desktop_events.
                        db.execute(
                            "UPDATE milestone_reminders SET status='sent',outbox_id=NULL,updated_at=? "
                            "WHERE id=? AND status='queued'",
                            (now, key),
                        )
                    else:
                        db.execute(
                            "UPDATE milestone_reminders SET outbox_id=? WHERE id=? AND status='queued'",
                            (oid, key),
                        )
            # Sent/skipped records are only needed while their events could recur in this window.
            db.execute(
                "DELETE FROM milestone_reminders WHERE status IN ('sent','skipped') AND expires < ?",
                (now - 90 * 86400,),
            )
            if started_tx:
                db.commit()
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise


def expire_before_send(db, oid, now, *, reminder_id=None, commit=True):
    """Drop reminder outbox rows that are expired, cancelled, purged, or belong to irreversibly inactive papers.

    Strictly matches ONLY by explicit `reminder_id` — NEVER falls back to querying `milestone_reminders`
    by bare reusable integer `outbox.id` when `reminder_id` is NULL (prevents deleting unrelated normal
    notifications that reused an old ROWID on legacy non-AUTOINCREMENT outbox tables).
    """
    from .feishu_worker import _has_pending_paper_delete, _is_paper_irreversibly_inactive

    if not reminder_id:
        return False

    row = db.execute(
        "SELECT id, paper, expires, status FROM milestone_reminders WHERE id=?",
        (reminder_id,),
    ).fetchone()
    if row is not None and _has_pending_paper_delete(db, row[1]):
        return False
    # Defense-in-depth: outbox carries a reminder_id whose milestone_reminders row was purged
    # (e.g. permanent delete) or is no longer queued, or whose paper is irreversibly inactive.
    should_drop = (
        row is None
        or row[3] != "queued"
        or _is_paper_irreversibly_inactive(db, row[1])
        or now >= row[2]
    )
    if should_drop:
        rid = row[0] if row else reminder_id
        def _drop():
            db.execute("DELETE FROM outbox WHERE reminder_id=?", (rid,))
            if row is not None:
                db.execute(
                    "UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?",
                    (now, rid),
                )
        if commit and not db.in_transaction:
            with db:
                _drop()
        else:
            _drop()
        return True
    return False


def mark_sent(db, oid, now, *, reminder_id=None):
    """Mark a queued milestone reminder as sent strictly by explicit `reminder_id` (never by reusable outbox.id)."""
    if not reminder_id:
        return
    remaining = db.execute("SELECT count(*) FROM outbox WHERE reminder_id=?", (reminder_id,)).fetchone()[0]
    if remaining == 0:
        db.execute(
            "UPDATE milestone_reminders SET status='sent',outbox_id=NULL,updated_at=? "
            "WHERE id=? AND status='queued'",
            (now, reminder_id),
        )


def cancel_paper_reminders(db, pid, now=None):
    """Immediately skip pending/queued reminders for an archived/removed paper and retract outbox rows."""
    import time as _time
    now = _time.time() if now is None else now

    def _apply():
        rows = db.execute(
            "SELECT id, outbox_id FROM milestone_reminders WHERE paper=? AND status IN ('pending','queued')",
            (pid,),
        ).fetchall()
        for key, _oid in rows:
            db.execute("DELETE FROM outbox WHERE reminder_id=?", (key,))
            db.execute(
                "UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?",
                (now, key),
            )
        return len(rows)

    if db.in_transaction:
        return _apply()
    with db:
        return _apply()
