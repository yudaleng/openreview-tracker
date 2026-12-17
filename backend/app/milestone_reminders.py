"""Local calendar reminders. No OpenReview requests and no direct transport calls."""
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.fernet import Fernet

from .i18n import get_configured_locale, normalize_locale, notification_copy

SHANGHAI = ZoneInfo("Asia/Shanghai")
GRACE = 300  # A short outage may recover; old reminders must not flood the chat.


def settings(config):
    saved = config.get("reminders", {})
    return {"enabled": saved.get("enabled", True),
            "lead_minutes": sorted(set(saved.get("lead_minutes", [1440, 60])), reverse=True),
            "date_only_time": saved.get("date_only_time", "09:00")}


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS milestone_reminders (
        id TEXT PRIMARY KEY, paper TEXT NOT NULL, due REAL NOT NULL,
        expires REAL NOT NULL, status TEXT NOT NULL, outbox_id INTEGER,
        updated_at REAL NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS reminder_outbox ON milestone_reminders(outbox_id)")
    # Safe legacy migration: backfill outbox.reminder_id ONLY for currently existing legacy reminder
    # outbox rows that genuinely match the reminder's paper and orange milestone-card payload, and clear
    # stale integer outbox_id pointers whose row is gone or was reused by an unrelated notification!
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
                if f"forum?id={pid}" in body_text and '"template":"orange"' in body_text.replace(" ", ""):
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
    data, _ = read_settings_payload(directory, locked=True)
    return data if isinstance(data, dict) else {"enabled": False, "config": {}}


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
    )
    from .notifiers import get_enabled_channels
    from .platform_compat import get_system_boot_id, outbox_dispatch_lock
    import time as _time

    db_path = _db_file_path(db)
    settings_dir = os.getenv("MONITOR_SETTINGS_DIR", "").strip()
    if not getattr(db, "in_transaction", False) and settings_dir and has_pending_channel_sync(db):
        reconcile_channel_routing_state_from_dir(settings_dir, db_path)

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
