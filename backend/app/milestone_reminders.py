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
    db.commit()


def read_runtime():
    directory = os.getenv("MONITOR_SETTINGS_DIR")
    if not directory:
        return {"enabled": False, "config": {}}
    root = Path(directory)
    return json.loads(Fernet((root / "settings.key").read_bytes()).decrypt(
        (root / "settings.enc").read_bytes()))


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


def tick(db, runtime, now):
    """Reconcile next events, cancel invalid queued cards, atomically enqueue crossings."""
    from .paper_lifecycle import active_papers
    from .paper_progress import load_progress
    from .feishu_cards import encode_card
    from .feishu_worker import enqueue_messages, load_all_snapshots, read_transaction
    from .notifiers import get_enabled_channels
    config = runtime.get("config", {})
    prefs = settings(config)
    enabled_channels = get_enabled_channels(config)
    active = {}
    if runtime.get("enabled") and prefs["enabled"] and enabled_channels:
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
    with db:
        rows = {row[0]: row[1:] for row in db.execute(
            "SELECT id,paper,due,expires,status,outbox_id,updated_at FROM milestone_reminders")}
        for key, row in rows.items():
            pid, due, expires, status, oid, updated = row
            if key in active and status in {"pending", "queued"}:
                expires = active[key][2]
                db.execute("UPDATE milestone_reminders SET expires=? WHERE id=?", (expires, key))
            if status in {"pending", "queued"} and (key not in active or now >= expires):
                if oid is not None:
                    db.execute("DELETE FROM outbox WHERE id=? OR reminder_id=?", (oid, key))
                else:
                    db.execute("DELETE FROM outbox WHERE reminder_id=?", (key,))
                db.execute("UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?", (now, key))
        for key, value in active.items():
            pid, due, expires, metadata, progress, event, target, minutes = value
            row = rows.get(key)
            if row is None:
                # Start watching future thresholds only; enabling never replays missed alerts.
                db.execute("INSERT INTO milestone_reminders VALUES (?,?,?,?,?,NULL,?)",
                           (key, pid, due, expires, "pending" if due > now else "skipped", now))
            elif row[3] == "skipped" and due > now:
                db.execute("UPDATE milestone_reminders SET status='pending',expires=?,updated_at=? WHERE id=?", (expires, now, key))
            elif row[3] == "pending" and due <= now < expires:
                lang = get_configured_locale(config)
                body = encode_card(reminder_card(pid, metadata, progress, event, target, minutes, lang=lang), lang=lang)
                oid = enqueue_messages(
                    db,
                    [body],
                    channels=enabled_channels,
                    reminder_id=key,
                    record_desktop=True,
                    desktop_paper_id=pid,
                    desktop_kind="milestone_reminder",
                    desktop_route=f"/papers/{pid}",
                )
                db.execute("UPDATE milestone_reminders SET status='queued',outbox_id=?,updated_at=? WHERE id=?", (oid, now, key))
        # Sent/skipped records are only needed while their events could recur in this window.
        db.execute("DELETE FROM milestone_reminders WHERE status IN ('sent','skipped') AND expires < ?", (now - 90 * 86400,))


def expire_before_send(db, oid, now, *, reminder_id=None, commit=True):
    row = None
    if reminder_id:
        row = db.execute(
            "SELECT id, expires FROM milestone_reminders WHERE id=? AND status='queued'",
            (reminder_id,),
        ).fetchone()
    if row is None:
        row = db.execute(
            "SELECT id, expires FROM milestone_reminders WHERE outbox_id=? AND status='queued'",
            (oid,),
        ).fetchone()
    if row and now >= row[1]:
        rid = row[0]
        if commit:
            with db:
                db.execute("DELETE FROM outbox WHERE id=? OR reminder_id=?", (oid, rid))
                db.execute("UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?", (now, rid))
        else:
            db.execute("DELETE FROM outbox WHERE id=? OR reminder_id=?", (oid, rid))
            db.execute("UPDATE milestone_reminders SET status='skipped',outbox_id=NULL,updated_at=? WHERE id=?", (now, rid))
        return True
    return False


def mark_sent(db, oid, now, *, reminder_id=None):
    if reminder_id:
        remaining = db.execute("SELECT count(*) FROM outbox WHERE reminder_id=?", (reminder_id,)).fetchone()[0]
        if remaining == 0:
            db.execute(
                "UPDATE milestone_reminders SET status='sent',outbox_id=NULL,updated_at=? "
                "WHERE id=? AND status='queued'",
                (now, reminder_id),
            )
        return
    db.execute(
        "UPDATE milestone_reminders SET status='sent',outbox_id=NULL,updated_at=? "
        "WHERE outbox_id=? AND status='queued'",
        (now, oid),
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
        for key, oid in rows:
            if oid is not None:
                db.execute("DELETE FROM outbox WHERE id=? OR reminder_id=?", (oid, key))
            else:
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
