"""Regression tests for v0.1.5 4-layer defense against orphan workers and spurious Feishu alerts."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import openreview

from app import account_failover as af
from app import conference_schedules as cs
from app import desktop_entry
from app import feishu_cards as fc
from app import feishu_worker as w
from app import milestone_reminders as mr
from app import monitor_accounts as ma
from app import paper_progress as pp
from app import platform_compat as pc
from app import score_history as sh
from app.check_diagnostics import RequestFailure
from app.monitor_web import Store, Supervisor, create_app, reconcile_pending_deletes

HEADERS = {"X-Monitor-Request": "1"}


def _make_api_v2_notes(
    pid: str,
    title: str,
    *,
    include_decision: bool = False,
    tmdate_shift: int = 0,
    root_mdate=1700000005000,
):
    raws = [
        {
            "id": pid,
            "forum": pid,
            "cdate": 1700000000000,
            "tcdate": 1700000000000,
            "mdate": root_mdate,
            "tmdate": 1700000005000 + tmdate_shift,
            "pdate": 1700000001000,
            "odate": 1700000002000,
            "ddate": None,
            "invitations": ["ICLR.cc/2026/Conference/-/Submission"],
            "signatures": ["ICLR.cc/2026/Conference/Submission123/Authors"],
            "readers": ["everyone"],
            "writers": ["ICLR.cc/2026/Conference"],
            "content": {
                "title": {"value": title},
                "venue": {"value": "ICLR 2026 Conference Submission"},
                "venueid": {"value": "ICLR.cc/2026/Conference/Submission"},
            },
        },
        {
            "id": f"{pid}_rev1",
            "forum": pid,
            "replyto": pid,
            "cdate": 1700001000000,
            "tcdate": 1700001000000,
            "mdate": None,
            "tmdate": 1700001000000 + tmdate_shift,
            "ddate": None,
            "invitations": ["ICLR.cc/2026/Conference/Submission123/-/Official_Review"],
            "signatures": ["ICLR.cc/2026/Conference/Submission123/Reviewer_ABCD"],
            "readers": ["everyone"],
            "content": {
                "rating": {"value": "6: marginally above the acceptance threshold"},
                "confidence": {"value": "4: You are confident in your assessment"},
                "summary": {"value": "Solid submission."},
            },
        },
        {
            "id": f"{pid}_cmt1",
            "forum": pid,
            "replyto": f"{pid}_rev1",
            "cdate": 1700002000000,
            "tcdate": 1700002000000,
            "mdate": 1700002050000,
            "tmdate": 1700002050000 + tmdate_shift,
            "ddate": None,
            "invitations": ["ICLR.cc/2026/Conference/Submission123/-/Official_Comment"],
            "signatures": ["ICLR.cc/2026/Conference/Submission123/Authors"],
            "readers": ["everyone"],
            "content": {
                "title": {"value": "Rebuttal"},
                "comment": {"value": "Thank you for the helpful review."},
            },
        },
    ]
    if include_decision:
        raws.append({
            "id": f"{pid}_dec1",
            "forum": pid,
            "replyto": pid,
            "cdate": 1700003000000,
            "tcdate": 1700003000000,
            "mdate": 1700003000000,
            "tmdate": 1700003000000 + tmdate_shift,
            "ddate": None,
            "invitations": ["ICLR.cc/2026/Conference/Submission123/-/Decision"],
            "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
            "readers": ["everyone"],
            "content": {"decision": {"value": "Accept (Poster)"}},
        })
    return [openreview.api.Note.from_json(r) for r in raws]


def _v013_normalize(note_json):
    """Exact snapshot serialization used by v0.1.0-v0.1.3."""
    return {
        k: note_json[k]
        for k in (
            "id", "content", "invitations", "invitation", "signatures", "replyto",
            "mdate", "tmdate", "ddate",
        )
        if k in note_json
    }


def _v013_snapshot(notes):
    return {n.id: _v013_normalize(n.to_json()) for n in notes}


def _v013_observe(db, pid, snap13):
    """Exact v0.1.3 byte-equality observe behavior (no backfill guard)."""
    row = db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()
    body = w.canonical(snap13)
    if row and row[0] == body:
        return False
    with db:
        db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, '')", (f"v013-alert:{pid}",))
        db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", (pid, body))
    return True


def _v015_snapshot(notes):
    return {n.id: w._serialize_note(n) for n in notes}


class SnapshotCompatibilityAndSpuriousAlertTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "monitor.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_orphan_v013_and_v015_alternating_polls_produce_zero_pingpong_and_zero_alerts(self):
        papers = [
            ("Paper1", "Paper One", False, 1700000005000),
            ("Paper2", "Paper Two", False, 0),  # P1-6: mdate=0 omitted by openreview-py to_json()
            ("Paper3", "Paper Three", True, 1700000005000),
        ]
        # Seed exact v0.1.3 snapshots into SQLite
        with self.db:
            for pid, title, has_dec, root_mdate in papers:
                snap13 = _v013_snapshot(
                    _make_api_v2_notes(pid, title, include_decision=has_dec, root_mdate=root_mdate)
                )
                self.db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", (pid, w.canonical(snap13)))

        # Alternate v0.1.5 and real v0.1.3 byte-equality observe for 3 cycles,
        # including positive mdate drift on v0.1.5 while content is unchanged (P1-6).
        for cycle in range(3):
            for pid, title, has_dec, root_mdate in papers:
                notes_v13 = _make_api_v2_notes(pid, title, include_decision=has_dec, root_mdate=root_mdate)
                drifted_mdate = (root_mdate + (cycle + 1) * 1000) if root_mdate else 0
                notes_v15 = _make_api_v2_notes(
                    pid, title, include_decision=has_dec, tmdate_shift=(cycle + 1) * 5000, root_mdate=drifted_mdate
                )
                res = w.observe(self.db, pid, _v015_snapshot(notes_v15), lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})

                # Real v0.1.3 worker observes unchanged notes and compares exact canonical bytes
                v13_notified = _v013_observe(self.db, pid, _v013_snapshot(notes_v13))
                self.assertFalse(v13_notified, f"v0.1.3 orphan triggered alert on {pid} cycle {cycle}")

        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        # Verify note_timestamps persisted latest OpenReview timestamps despite preserving snapshots.body
        ts_p3 = w.load_note_timestamps(self.db, "Paper3")
        self.assertEqual(ts_p3["Paper3_rev1"]["tcdate"], 1700001000000)
        self.assertEqual(ts_p3["Paper3_rev1"]["tmdate"], 1700001015000)
        self.assertEqual(ts_p3["Paper3"]["mdate"], 1700000008000)

    def test_v014_migration_concurrent_commit_never_clobbers_newer_snapshot(self):
        """P1-5 regression: concurrent newer commit during v0.1.4 migration must survive intact."""
        with tempfile.TemporaryDirectory() as tmp:
            dbfile = str(Path(tmp) / "race_migrate.sqlite3")
            v014_old = _v015_snapshot(_make_api_v2_notes("P1", "Fixture"))
            raw = sqlite3.connect(dbfile)
            try:
                raw.execute("PRAGMA journal_mode=WAL")
                raw.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE note_timestamps (
                        paper TEXT NOT NULL, note_id TEXT NOT NULL,
                        cdate INTEGER, tcdate INTEGER, mdate INTEGER, tmdate INTEGER,
                        PRIMARY KEY (paper, note_id)
                    );
                    """
                )
                raw.execute("INSERT INTO snapshots VALUES (?, ?)", ("P1", w.canonical(v014_old)))
                raw.commit()
            finally:
                raw.close()

            conn_b = w.connect(dbfile)
            try:
                # Re-seed legacy v0.1.4 body directly so we can test migrate_snapshot_timestamps under concurrency
                with conn_b:
                    conn_b.execute("DELETE FROM note_timestamps")
                    conn_b.execute("UPDATE snapshots SET body=? WHERE paper='P1'", (w.canonical(v014_old),))

                # Conn B holds a write transaction and commits a newer title + tmdate before Conn A migrates
                newer = _v015_snapshot(_make_api_v2_notes("P1", "New title", tmdate_shift=50000))
                conn_b.execute("BEGIN IMMEDIATE")
                conn_b.execute("UPDATE snapshots SET body=? WHERE paper='P1'", (w.canonical(w.strip_extra_timestamps(newer)),))
                w.save_note_timestamps(conn_b, "P1", newer, previous_snapshot=v014_old)

                done = threading.Event()
                errors = []

                def run_migrate():
                    conn_a = sqlite3.connect(dbfile, timeout=5)
                    try:
                        w.migrate_snapshot_timestamps(conn_a)
                    except Exception as exc:  # pragma: no cover
                        errors.append(exc)
                    finally:
                        conn_a.close()
                        done.set()

                t = threading.Thread(target=run_migrate)
                t.start()
                time.sleep(0.08)
                conn_b.commit()
                t.join(timeout=5)

                self.assertEqual(errors, [])
                self.assertTrue(done.is_set())
                snap_after = w.load_snapshot(conn_b, "P1")
                self.assertEqual(snap_after["P1"]["content"]["title"]["value"], "New title")
                self.assertEqual(snap_after["P1"]["tmdate"], 1700000055000)
                # Observing the same newer snapshot emits ZERO duplicate alerts
                res = w.observe(conn_b, "P1", newer, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})
                self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
            finally:
                conn_b.close()

    def test_real_edit_does_not_inherit_stale_tmdate_over_newer_mdate(self):
        """P1-7 regression: after genuine review edit with only mdate=T2, history/details/export all agree on T2."""
        with tempfile.TemporaryDirectory() as app_dir:
            dbfile = Path(app_dir) / "monitor.sqlite3"
            db = w.connect(str(dbfile))
            try:
                snap1 = {
                    "P7": {"id": "P7", "content": {"title": {"value": "Edit Timestamp Paper"}, "venue": {"value": "ICLR 2026"}}},
                    "R1": {
                        "id": "R1",
                        "replyto": "P7",
                        "tcdate": 1700000001000,
                        "tmdate": 1700000005000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_A1"],
                        "content": {"rating": {"value": "6: marginally above"}, "summary": {"value": "Initial."}},
                    },
                }
                w.observe(db, "P7", snap1, silent=True)

                # Genuine edit: score 6 -> 8, payload provides ONLY mdate=1700000010000 (no tmdate, no tcdate)
                snap2 = {
                    "P7": {"id": "P7", "content": {"title": {"value": "Edit Timestamp Paper"}, "venue": {"value": "ICLR 2026"}}},
                    "R1": {
                        "id": "R1",
                        "replyto": "P7",
                        "mdate": 1700000010000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_A1"],
                        "content": {"rating": {"value": "8: accept"}, "summary": {"value": "Updated after rebuttal."}},
                    },
                }
                w.observe(db, "P7", snap2, lang="zh-CN")

                ts = w.load_note_timestamps(db, "P7")["R1"]
                self.assertEqual(ts.get("tcdate"), 1700000001000, "creation tcdate must be preserved across edits")
                self.assertEqual(ts.get("mdate"), 1700000010000)
                self.assertNotIn("tmdate", ts, "stale tmdate from prior version must not mask newer mdate")

                hist = sh.load_score_history(db, "P7")
                self.assertEqual(hist[0]["change_type"], "updated")
                self.assertEqual(hist[0]["recorded_at"], 1700000010.0)
                self.assertEqual(hist[0]["time_source"], "openreview")
            finally:
                db.close()

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {"papers": ["P7"], "paper_accounts": {"P7": None}, "accounts": {}}
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            with patch("app.monitor_web.Supervisor.start"), patch.dict(
                os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False
            ):
                with TestClient(create_app(app_dir)) as client:
                    hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
                    details = client.get("/api/monitors/P7/details", headers=hdr).json()
                    rev = next(n for n in details["notes"] if n["id"] == "R1")
                    self.assertEqual(rev["modified_at"], 1700000010.0)
                    self.assertEqual(details["score_history"][0]["recorded_at"], 1700000010.0)
                    exp = client.get("/api/monitors/P7/export?lang=en", headers=hdr)
                    self.assertEqual(exp.status_code, 200)
                    md_text = exp.json()["markdown"]
                    self.assertIn("Updated after rebuttal.", md_text)
                    self.assertIn("2023-11-14 22:13 UTC", md_text)

    def test_state_details_archive_reminders_hydrate_timestamps_and_read_tx_prevents_torn_reads(self):
        """P1-8 regression: all snapshot readers see hydrated tmdate and hold a consistent SQLite read snapshot."""
        with tempfile.TemporaryDirectory() as app_dir:
            dbfile = Path(app_dir) / "monitor.sqlite3"
            db = w.connect(str(dbfile))
            try:
                # Two decisions where ONLY tmdate distinguishes older Reject (D1) vs newer Accept (D2)
                snap = {
                    "P8": {
                        "id": "P8",
                        "content": {
                            "title": {"value": "Multi-Decision Paper"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    "D1": {
                        "id": "D1",
                        "replyto": "P8",
                        "tmdate": 1700000100000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Decision"],
                        "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
                        "content": {"decision": {"value": "Reject"}},
                    },
                    "D2": {
                        "id": "D2",
                        "replyto": "P8",
                        "tmdate": 1700000200000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Decision"],
                        "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
                        "content": {"decision": {"value": "Accept (Poster)"}},
                    },
                }
                w.observe(db, "P8", snap, silent=True)

                # 1) Dual-connection WAL torn-read test: read_transaction keeps snapshots + note_timestamps from one commit
                with closing(sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True, timeout=2)) as ro:
                    with w.read_transaction(ro):
                        raw_snap = w.load_snapshot(ro, "P8", hydrate=False)
                        # Concurrent writer updates D2 text and bumps tmdate to T3 while ro holds read snapshot
                        snap_v2 = json.loads(json.dumps(snap))
                        snap_v2["D2"]["content"]["decision"]["value"] = "Accept (Oral)"
                        snap_v2["D2"]["tmdate"] = 1700000999000
                        w.observe(db, "P8", snap_v2, silent=True)

                        # Inside same read_transaction, ro still sees old tmdate=1700000200000 matching raw_snap!
                        ts_in_tx = w.load_note_timestamps(ro, "P8")
                        self.assertEqual(raw_snap["D2"]["content"]["decision"]["value"], "Accept (Poster)")
                        self.assertEqual(ts_in_tx["D2"]["tmdate"], 1700000200000)

                # Restore to Accept (Poster) for API consistency checks (explicit baseline reset)
                w.observe(db, "P8", snap, silent=True, allow_baseline_reset=True)
            finally:
                db.close()

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P8"],
                    "paper_accounts": {"P8": None},
                    "paper_metadata": {"P8": {"title": "Multi-Decision Paper", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"}},
                    "accounts": {},
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            with patch("app.monitor_web.Supervisor.start"), patch.dict(
                os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False
            ):
                with TestClient(create_app(app_dir)) as client:
                    hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
                    st = client.get("/api/state", headers=hdr).json()
                    det = client.get("/api/monitors/P8/details", headers=hdr).json()
                    state_dec = st["monitors"][0]["progress"]["detail"]
                    details_dec = det["progress"]["detail"]
                    self.assertEqual(state_dec, "Accept (Poster)")
                    self.assertEqual(details_dec, "Accept (Poster)")

                    # Archive endpoint also consumes hydrated snapshot cleanly
                    arch = client.post("/api/monitors/P8/archive", json={}, headers=hdr)
                    self.assertEqual(arch.status_code, 200, arch.text)

    def test_v014_snapshot_upgrade_migration_preserves_timestamps_and_emits_zero_alerts(self):
        with tempfile.TemporaryDirectory() as app_dir:
            dbfile = Path(app_dir) / "monitor.sqlite3"
            notes = _make_api_v2_notes("P14", "V014 Paper", include_decision=True)
            v014_snap = _v015_snapshot(notes)

            raw = sqlite3.connect(str(dbfile))
            try:
                raw.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE score_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        paper TEXT NOT NULL,
                        recorded_at REAL NOT NULL,
                        review_id TEXT NOT NULL,
                        reviewer TEXT NOT NULL,
                        field TEXT NOT NULL,
                        label TEXT NOT NULL,
                        role TEXT NOT NULL,
                        old_numeric REAL,
                        new_numeric REAL,
                        old_raw TEXT,
                        new_raw TEXT,
                        scale_max REAL,
                        change_type TEXT NOT NULL,
                        time_source TEXT NOT NULL DEFAULT 'sync'
                    );
                    """
                )
                raw.execute("INSERT INTO snapshots VALUES (?, ?)", ("P14", w.canonical(v014_snap)))
                raw.execute(
                    """INSERT INTO score_history (
                        paper, recorded_at, review_id, reviewer, field, label, role,
                        old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type, time_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    ("P14", 1700099999.0, "P14_rev1", "Reviewer ABCD", "rating", "评分", "primary",
                     None, 6.0, None, "6: marginally above the acceptance threshold", 10.0, "initial", "sync"),
                )
                raw.commit()
            finally:
                raw.close()

            migrated = w.connect(str(dbfile))
            try:
                stored_snap = json.loads(migrated.execute("SELECT body FROM snapshots WHERE paper='P14'").fetchone()[0])
                for note in stored_snap.values():
                    for extra in ("cdate", "tcdate", "tmdate"):
                        self.assertNotIn(extra, note)

                res = w.observe(migrated, "P14", v014_snap, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})
                self.assertEqual(migrated.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                hist = sh.load_score_history(migrated, "P14")
                self.assertEqual(len(hist), 1)
                self.assertEqual(hist[0]["recorded_at"], 1700001000.0)
                self.assertEqual(hist[0]["time_source"], "openreview")
            finally:
                migrated.close()

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P14"],
                    "paper_accounts": {"P14": None},
                    "paper_states": {"P14": {"status": "archived", "archived_at": 1700050000.0}},
                    "accounts": {},
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            with patch("app.monitor_web.Supervisor.start"), patch.dict(
                os.environ,
                {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token},
                clear=False,
            ):
                with TestClient(create_app(app_dir)) as client:
                    resp = client.get("/api/monitors/P14/details", headers={**HEADERS, "X-Monitor-Desktop-Token": token})
                    self.assertEqual(resp.status_code, 200, resp.text)
                    payload = resp.json()
                    rev_note = next(n for n in payload["notes"] if n["id"] == "P14_rev1")
                    self.assertEqual(rev_note["modified_at"], 1700001000.0)
                    self.assertEqual(payload["score_history"][0]["recorded_at"], 1700001000.0)
                    self.assertEqual(payload["score_history"][0]["time_source"], "openreview")

    def test_timestamp_only_drift_and_none_to_int_and_key_drop_emit_zero_alerts(self):
        notes_t0 = _make_api_v2_notes("P1", "Volatile Timestamp Paper", include_decision=True, tmdate_shift=0)
        w.observe(self.db, "P1", _v015_snapshot(notes_t0), silent=True)

        notes_t1 = _make_api_v2_notes("P1", "Volatile Timestamp Paper", include_decision=True, tmdate_shift=90000)
        res1 = w.observe(self.db, "P1", _v015_snapshot(notes_t1), lang="zh-CN")
        self.assertEqual(res1, {"changed": False, "notified": False, "silent_resync": False})
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        ts = w.load_note_timestamps(self.db, "P1")
        self.assertEqual(ts["P1_rev1"]["tmdate"], 1700001090000)

        snap_edge = _v015_snapshot(notes_t1)
        snap_edge["P1"]["cdate"] = 1700000999000
        snap_edge["P1"]["mdate"] = 1700000888000
        snap_edge["P1_rev1"].pop("cdate", None)
        snap_edge["P1_rev1"]["mdate"] = 1700001500000
        res2 = w.observe(self.db, "P1", snap_edge, lang="zh-CN")
        self.assertEqual(res2, {"changed": False, "notified": False, "silent_resync": False})
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

        old_v1 = {"id": "N1", "content": {"rating": {"value": "6"}}, "mdate": None, "tmdate": None, "ddate": None}
        new_v1 = {"id": "N1", "content": {"rating": {"value": "6"}}, "cdate": 1700000000000, "tcdate": 1700000000000, "mdate": 1700000005000, "tmdate": 1700000005000, "ddate": None}
        self.assertTrue(fc.notes_semantically_equal(old_v1, new_v1))
        self.assertTrue(fc.notes_semantically_equal(new_v1, old_v1))
        self.assertTrue(w.notes_equal_ignoring_timestamp_backfill(old_v1, new_v1))

    def test_real_semantic_changes_still_trigger_accurate_cards_and_score_history(self):
        base = _v015_snapshot(_make_api_v2_notes("P2", "Real Change Paper", include_decision=False))
        w.observe(self.db, "P2", base, silent=True)

        snap_score = json.loads(json.dumps(base))
        snap_score["P2_rev1"]["content"]["rating"]["value"] = "8: accept, good paper"
        snap_score["P2_rev1"]["tmdate"] = 1700010000000
        snap_score["P2_rev1"]["mdate"] = 1700010000000
        res_score = w.observe(self.db, "P2", snap_score, lang="zh-CN")
        self.assertTrue(res_score["changed"] and res_score["notified"])
        row = self.db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()
        card = json.loads(row[0])["card"]
        self.assertEqual(card["header"]["template"], "orange")
        self.assertIn("6 → 8", json.dumps(card, ensure_ascii=False))
        hist = sh.load_score_history(self.db, "P2")
        self.assertEqual(hist[0]["change_type"], "updated")
        self.assertEqual(hist[0]["recorded_at"], 1700010000.0)
        self.assertEqual(hist[0]["time_source"], "openreview")

        snap_dec = json.loads(json.dumps(snap_score))
        snap_dec["P2_dec1"] = {
            "id": "P2_dec1",
            "replyto": "P2",
            "cdate": 1700020000000,
            "tcdate": 1700020000000,
            "mdate": 1700020000000,
            "tmdate": 1700020000000,
            "invitations": ["ICLR.cc/2026/Conference/Submission123/-/Decision"],
            "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
            "content": {"decision": {"value": "Accept (Oral)"}},
        }
        res_dec = w.observe(self.db, "P2", snap_dec, lang="zh-CN")
        self.assertTrue(res_dec["changed"] and res_dec["notified"])
        card_dec = json.loads(self.db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0])["card"]
        self.assertEqual(card_dec["header"]["template"], "green")

        snap_cmt = json.loads(json.dumps(snap_dec))
        snap_cmt["P2_dec1"]["tmdate"] = 1700029999000
        snap_cmt["P2_cmt2"] = {
            "id": "P2_cmt2",
            "replyto": "P2",
            "cdate": 1700030000000,
            "tcdate": 1700030000000,
            "mdate": 1700030000000,
            "tmdate": 1700030000000,
            "invitations": ["ICLR.cc/2026/Conference/Submission123/-/Official_Comment"],
            "signatures": ["ICLR.cc/2026/Conference/Submission123/Authors"],
            "content": {"comment": {"value": "Camera-ready uploaded."}},
        }
        res_cmt = w.observe(self.db, "P2", snap_cmt, lang="zh-CN")
        self.assertTrue(res_cmt["changed"] and res_cmt["notified"])
        card_cmt = json.loads(self.db.execute("SELECT body FROM outbox ORDER BY id DESC LIMIT 1").fetchone()[0])["card"]
        self.assertEqual(card_cmt["header"]["template"], "blue")
        self.assertIn("Camera-ready uploaded", json.dumps(card_cmt, ensure_ascii=False))


class WorkerLifecycleAndOutboxTests(unittest.TestCase):
    def test_desktop_entry_parent_pipe_watchdog_triggers_shutdown_on_eof(self):
        """P1-2 regression: closing parent stdin pipe write end immediately sets server.should_exit."""
        r_fd, w_fd = os.pipe()
        reader = os.fdopen(r_fd, "rb")
        exited = threading.Event()

        class FakeServer:
            should_exit = False

        server = FakeServer()
        try:
            def _on_eof():
                server.should_exit = True
                exited.set()

            thread = desktop_entry._start_parent_pipe_watchdog(
                server, stream=reader, on_eof=_on_eof, hard_exit_seconds=0
            )
            self.assertIsNotNone(thread)
            time.sleep(0.05)
            self.assertFalse(server.should_exit)
            os.close(w_fd)
            w_fd = -1
            self.assertTrue(exited.wait(timeout=3.0), "watchdog must react immediately to parent pipe EOF")
            self.assertTrue(server.should_exit)
            thread.join(timeout=2.0)
        finally:
            if w_fd >= 0:
                os.close(w_fd)
            reader.close()

    def test_singleton_lock_blocks_second_worker_process_cleanly(self):
        """P1-10 Windows-safe: never open a second read handle on locked bytes while lock is held."""
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "worker.lock"
            lock1 = pc.try_acquire_singleton_lock(lock_path)
            self.assertIsNotNone(lock1)
            try:
                probe_code = (
                    "import sys; from app import platform_compat as pc; "
                    f"lk = pc.try_acquire_singleton_lock({str(lock_path)!r}); "
                    "sys.exit(0 if lk is None else 2)"
                )
                env = os.environ.copy()
                env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "backend")
                res = subprocess.run([sys.executable, "-c", probe_code], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, res.stderr)

                db_path = Path(tmp) / "monitor.sqlite3"
                marker = Path(tmp) / "polled.txt"
                worker_code = f"""
import sys
from pathlib import Path
from app import feishu_worker as w
def should_not_run(*args, **kwargs):
    Path({str(marker)!r}).write_text("polled")
    raise AssertionError("second worker should not poll")
w.fetch_snapshot = should_not_run
sys.argv = ["worker"]
w.main()
"""
                env.update(PAPER_IDS="P1", STATE_DB=str(db_path), FEISHU_WEBHOOK_URL="")
                res2 = subprocess.run([sys.executable, "-c", worker_code], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res2.returncode, 0, res2.stderr)
                self.assertFalse(marker.exists())
            finally:
                lock1.release()

            # Read PID content AFTER releasing lock (safe on Windows msvcrt byte-locked files too)
            self.assertEqual(lock_path.read_text(encoding="ascii").strip(), str(os.getpid()))
            lock2 = pc.try_acquire_singleton_lock(lock_path)
            self.assertIsNotNone(lock2)
            lock2.release()

    def test_singleton_lock_windows_msvcrt_and_fallback_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "win.lock"
            locked_state = {"held": False}

            class FakeMsvcrt:
                LK_NBLCK = 2
                LK_UNLCK = 0

                @staticmethod
                def locking(fd, mode, nbytes):
                    if mode == FakeMsvcrt.LK_NBLCK:
                        if locked_state["held"]:
                            raise OSError("already locked")
                        locked_state["held"] = True
                    elif mode == FakeMsvcrt.LK_UNLCK:
                        locked_state["held"] = False

            with patch.object(pc, "_fcntl", None), patch.object(pc, "_msvcrt", FakeMsvcrt):
                lk1 = pc.try_acquire_singleton_lock(lock_path)
                self.assertIsNotNone(lk1)
                self.assertIsNone(pc.try_acquire_singleton_lock(lock_path))
                lk1.release()
                lk2 = pc.try_acquire_singleton_lock(lock_path)
                self.assertIsNotNone(lk2)
                lk2.release()

            with patch.object(pc, "_fcntl", None), patch.object(pc, "_msvcrt", None):
                fb1 = pc.try_acquire_singleton_lock(lock_path)
                self.assertIsNotNone(fb1)
                self.assertIsNone(pc.try_acquire_singleton_lock(lock_path))
                fb1.release()
                fb2 = pc.try_acquire_singleton_lock(lock_path)
                self.assertIsNotNone(fb2)
                fb2.release()

    def test_parent_death_watchdog_exits_worker_when_parent_dies(self):
        """P1-10 Linux/macOS-safe: detached child I/O + ready handshake before parent exits."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "monitor.sqlite3"
            worker_pid_file = Path(tmp) / "worker.pid"
            ready_file = Path(tmp) / "worker.ready"
            worker_code = f"""
import os, sys
from pathlib import Path
from app import feishu_worker as w
def fake_fetch(pid, with_context=False):
    Path({str(worker_pid_file)!r}).write_text(str(os.getpid()))
    Path({str(ready_file)!r}).write_text("ready")
    snap = {{pid: {{"id": pid, "content": {{"title": {{"value": "Watchdog"}}}}}}}}
    return (snap, None, None) if with_context else snap
w.fetch_snapshot = fake_fetch
sys.argv = ["worker"]
w.main()
"""
            # Parent spawns detached-I/O child worker (no inherited stdout/stderr pipe!), waits until
            # child completes its first poll (ready_file exists), then exits cleanly.
            parent_code = f"""
import os, subprocess, sys, time
from pathlib import Path
env = os.environ.copy()
env["MONITOR_PARENT_PID"] = str(os.getpid())
subprocess.Popen(
    [sys.executable, "-c", {worker_code!r}],
    env=env,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    close_fds=True,
)
deadline = time.monotonic() + 8.0
while not Path({str(ready_file)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.05)
"""
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "backend")
            env.update(PAPER_IDS="P1", STATE_DB=str(db_path), FEISHU_WEBHOOK_URL="", POLL_INTERVAL_SECONDS="300")
            parent = subprocess.run([sys.executable, "-c", parent_code], env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(parent.returncode, 0, parent.stderr)
            self.assertTrue(ready_file.exists(), "child worker must have completed its first poll while parent was alive")
            child_pid = int(worker_pid_file.read_text().strip())

            # Wait up to 15s for the worker's 10s wakeup loop to observe parent death and exit cleanly
            exited = False
            wait_until = time.monotonic() + 15.0
            while time.monotonic() < wait_until:
                if not pc.is_process_alive(child_pid):
                    exited = True
                    break
                time.sleep(0.15)
            if not exited:
                try:
                    os.kill(child_pid, 15)
                except OSError:
                    pass
            self.assertTrue(exited, f"Orphaned child worker PID {child_pid} did not exit via parent-death watchdog")
            # Confirm worker released worker.lock cleanly on exit
            lock = pc.try_acquire_singleton_lock(w.worker_lock_path(db_path))
            self.assertIsNotNone(lock, "worker.lock must be released after watchdog shutdown")
            lock.release()

    def test_legacy_orphan_worker_matcher_requires_exact_exe_argv_and_proven_ownership(self):
        """P1-1 regression: fail-closed on missing env, python wrappers, extra flags, or foreign data dirs."""
        exe = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        self.assertTrue(pc.is_exact_sidecar_worker_argv([exe, "--subcommand", "worker"], exe_path=exe, expected_exe=exe))
        self.assertTrue(pc.is_exact_sidecar_worker_argv([exe, "--subcommand=worker"], exe_path=exe, expected_exe=exe))

        # Must reject extra flags (e.g. --test-notification), python wrappers, wrong exe, or other subcommands
        self.assertFalse(pc.is_exact_sidecar_worker_argv([exe, "--subcommand", "worker", "--test-notification"], exe_path=exe, expected_exe=exe))
        self.assertFalse(pc.is_exact_sidecar_worker_argv(["/usr/bin/python3", "/tmp/openreview-tracker-server", "--subcommand", "worker"], exe_path="/usr/bin/python3"))
        self.assertFalse(pc.is_exact_sidecar_worker_argv([exe, "--subcommand", "check-paper"], exe_path=exe, expected_exe=exe))
        self.assertFalse(pc.is_exact_sidecar_worker_argv([exe, "--desktop-mode"], exe_path=exe, expected_exe=exe))
        self.assertFalse(pc.is_exact_sidecar_worker_argv([exe, "--subcommand", "worker"], exe_path="/other/openreview-tracker-server", expected_exe=exe))

        entries = [
            # 1) Proven orphan matching exe, exact argv, ppid=1, and target STATE_DB -> MATCH
            {"pid": 2001, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": {"MONITOR_SETTINGS_DIR": "/data/ort", "STATE_DB": "/data/ort/monitor.sqlite3"}},
            # 2) Unreadable env (None) -> FAIL-CLOSED SKIP (never guess ownership!)
            {"pid": 2002, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": None},
            # 3) Empty env (missing coordinates) -> FAIL-CLOSED SKIP
            {"pid": 2003, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": {}},
            # 4) Different data directory -> SKIP
            {"pid": 2004, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": {"MONITOR_SETTINGS_DIR": "/other/ort", "STATE_DB": "/other/ort/monitor.sqlite3"}},
            # 5) Python script masquerading as openreview-tracker-server -> SKIP (real exe_path is python3)
            {"pid": 2005, "ppid": 1, "exe_path": "/usr/bin/python3", "argv": ["/tmp/openreview-tracker-server", "--subcommand", "worker"], "env": {"STATE_DB": "/data/ort/monitor.sqlite3"}},
            # 6) Extra --test-notification flag -> SKIP
            {"pid": 2006, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker", "--test-notification"], "env": {"STATE_DB": "/data/ort/monitor.sqlite3"}},
            # 7) Healthy child with live parent (ppid=999 != 1) -> SKIP
            {"pid": 2007, "ppid": 999, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": {"STATE_DB": "/data/ort/monitor.sqlite3"}},
            # 8) Excluded / current PID -> SKIP
            {"pid": 2008, "ppid": 1, "exe_path": exe, "argv": [exe, "--subcommand", "worker"], "env": {"STATE_DB": "/data/ort/monitor.sqlite3"}},
        ]
        matched = pc.find_legacy_orphan_worker_pids(
            entries,
            current_pid=2009,
            exclude_pids=(2008,),
            target_data_dir="/data/ort",
            target_state_db="/data/ort/monitor.sqlite3",
            expected_exe=exe,
            platform_name="darwin",
        )
        self.assertEqual(matched, [2001])

        # Fail-closed when target coordinates are omitted
        self.assertEqual(
            pc.find_legacy_orphan_worker_pids(entries, current_pid=2009, expected_exe=exe, platform_name="darwin"),
            [],
        )

    def test_outbox_atomic_lease_prevents_concurrent_duplicate_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_race.sqlite3")
            with closing(w.connect(db_path)) as db, db:
                db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("hello-card",))

            barrier = threading.Barrier(2)
            delivered = []
            delivered_lock = threading.Lock()
            errors = []

            def worker_deliver():
                conn = w.connect(db_path)
                try:
                    def slow_sender(body):
                        time.sleep(0.15)
                        with delivered_lock:
                            delivered.append(body)

                    barrier.wait(timeout=5)
                    with patch.object(w.stop, "wait"):
                        w.deliver(conn, slow_sender, now=1000.0)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    conn.close()

            t1 = threading.Thread(target=worker_deliver)
            t2 = threading.Thread(target=worker_deliver)
            t1.start()
            t2.start()
            t1.join(timeout=10)
            t2.join(timeout=10)

            self.assertEqual(errors, [])
            self.assertEqual(delivered, ["hello-card"], "Atomic outbox claim must allow exactly one delivery")
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_outbox_cas_blocks_rowid_reuse_cancellation_and_stale_callback_corruption(self):
        """P1-9 regression: covers all 3 Codex interleavings (ROWID reuse, cancelled reminder, expired-lease late callback)."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_cas.sqlite3")
            conn_a = w.connect(db_path)
            conn_b = w.connect(db_path)
            try:
                # --- Interleaving 1: Cancelled reminder + new paper alert reusing same ROWID ---
                with conn_a:
                    conn_a.execute(
                        "INSERT INTO milestone_reminders VALUES ('rem1', 'P1', 900, 1500, 'queued', 1, 900)"
                    )
                    conn_a.execute(
                        "INSERT INTO outbox(id, body, channel_id, next_try, reminder_id, msg_id, lease_token) "
                        "VALUES (1, 'old-reminder', '', 0, 'rem1', 'msg-old-rem', '')"
                    )

                def sender_while_cancelled(body):
                    self.assertEqual(body, "old-reminder")
                    # While Worker A is in-flight, cancel_paper_reminders deletes id=1 and marks rem1='skipped',
                    # then a brand-new paper alert is inserted reusing exact ROWID id=1!
                    mr.cancel_paper_reminders(conn_b, "P1", now=1005.0)
                    with conn_b:
                        conn_b.execute(
                            "INSERT INTO outbox(id, body, channel_id, next_try, reminder_id, msg_id, lease_token) "
                            "VALUES (1, 'new-paper-alert', '', 0, NULL, 'msg-new-alert', '')"
                        )

                with patch.object(w.stop, "wait"):
                    # Only deliver 1 item on conn_a (let's run single-step via _deliver_single_channel on 1st claim)
                    claimed = w._claim_next_due_outbox_row(conn_a, "", 1000.0)
                    self.assertIsNotNone(claimed)
                    oid, body, attempts, rid, msg_id, lease_token = claimed
                    sender_while_cancelled(body)
                    with conn_a:
                        cur = conn_a.execute(
                            "DELETE FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
                            (oid, msg_id, lease_token),
                        )
                        if cur.rowcount == 1:
                            mr.mark_sent(conn_a, oid, 1006.0, reminder_id=rid)

                # Verify new-paper-alert survived AND cancelled reminder stayed 'skipped' (NOT 'sent')!
                remaining = conn_b.execute("SELECT body, msg_id FROM outbox WHERE id=1").fetchone()
                self.assertEqual(remaining, ("new-paper-alert", "msg-new-alert"))
                rem_status = conn_b.execute("SELECT status FROM milestone_reminders WHERE id='rem1'").fetchone()[0]
                self.assertEqual(rem_status, "skipped")

                # --- Interleaving 2: Expired lease -> Worker B claims & delivers; Worker A late success/failure cannot corrupt ---
                # Worker A claims id=1 at t=1000 (lease expires at 1120)
                claimed_a = w._claim_outbox_row(conn_a, 1, 1000.0, lease_seconds=60.0)
                self.assertIsNotNone(claimed_a)
                # At t=1061 Worker B re-claims id=1 with a fresh lease_token_B
                claimed_b = w._claim_outbox_row(conn_b, 1, 1061.0, lease_seconds=60.0)
                self.assertIsNotNone(claimed_b)
                self.assertNotEqual(claimed_a[5], claimed_b[5])

                # Worker A fails late and tries CAS backoff update -> must affect 0 rows (Worker B's lease untouched!)
                with conn_a:
                    cur_fail = conn_a.execute(
                        "UPDATE outbox SET attempts=attempts+1, next_try=9999, lease_token='' "
                        "WHERE id=? AND msg_id=? AND lease_token=?",
                        (claimed_a[0], claimed_a[4], claimed_a[5]),
                    )
                    self.assertEqual(cur_fail.rowcount, 0)
                row_now = conn_b.execute("SELECT attempts, lease_token FROM outbox WHERE id=1").fetchone()
                self.assertEqual(row_now, (0, claimed_b[5]))

                # Worker B finishes delivery and deletes id=1; new message reuses id=1; Worker A's late DELETE affects 0 rows!
                with conn_b:
                    cur_del_b = conn_b.execute(
                        "DELETE FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
                        (claimed_b[0], claimed_b[4], claimed_b[5]),
                    )
                    self.assertEqual(cur_del_b.rowcount, 1)
                    conn_b.execute(
                        "INSERT INTO outbox(id, body, channel_id, next_try, msg_id, lease_token) "
                        "VALUES (1, 'third-alert', '', 0, 'msg-third', '')"
                    )
                with conn_a:
                    cur_del_a = conn_a.execute(
                        "DELETE FROM outbox WHERE id=? AND msg_id=? AND lease_token=?",
                        (claimed_a[0], claimed_a[4], claimed_a[5]),
                    )
                    self.assertEqual(cur_del_a.rowcount, 0)
                self.assertEqual(conn_b.execute("SELECT body FROM outbox WHERE id=1").fetchone()[0], "third-alert")
            finally:
                conn_a.close()
                conn_b.close()

    def test_outbox_lease_expires_after_crashed_sender_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_lease.sqlite3")
            with closing(w.connect(db_path)) as db:
                with db:
                    db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("retry-card",))
                oid = db.execute("SELECT id FROM outbox").fetchone()[0]
                self.assertIsNotNone(w._claim_outbox_row(db, oid, 1000.0, lease_seconds=60.0))
                self.assertIsNone(w._claim_outbox_row(db, oid, 1030.0, lease_seconds=60.0))
                sent = []
                with patch.object(w.stop, "wait"):
                    w.deliver(db, sent.append, now=1061.0)
                self.assertEqual(sent, ["retry-card"])
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r2_p1_1_legacy_orphan_cleanup_escalates_sigkill_and_supervisor_defers_on_survivors(self):
        """R2-P1-1: SIGTERM timeout escalates to SIGKILL with full re-verification; survivors defer Supervisor.start()."""
        exe = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        entry = {
            "pid": 43210,
            "ppid": 1,
            "start_time": "1700000000.123456",
            "exe_path": exe,
            "argv": [exe, "--subcommand", "worker"],
            "env": {"MONITOR_SETTINGS_DIR": "/data/ort", "STATE_DB": "/data/ort/monitor.sqlite3"},
        }

        # 1) SIGTERM times out -> re-verifies -> escalates to SIGKILL -> exits cleanly.
        signals_sent = []
        wait_calls = iter([False, True])
        with (
            patch.object(pc, "_list_process_entries", return_value=[entry]),
            patch.object(pc, "_reverify_posix_orphan", return_value=True) as reverify,
            patch.object(pc.os, "kill", side_effect=lambda p, s: signals_sent.append((p, s))),
            patch.object(pc, "_wait_posix_exit", side_effect=lambda *a, **kw: next(wait_calls)),
            patch.object(pc.sys, "platform", "darwin"),
        ):
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/data/ort",
                target_state_db="/data/ort/monitor.sqlite3",
                expected_exe=exe,
                wait_timeout=0.05,
                kill_wait_timeout=0.05,
            )
        self.assertIsInstance(res, pc.OrphanCleanupResult)
        self.assertEqual(res.terminated_pids, [43210])
        self.assertEqual(res.still_alive_pids, [])
        self.assertFalse(res.has_survivors)
        self.assertEqual(signals_sent, [(43210, pc.signal.SIGTERM), (43210, getattr(pc.signal, "SIGKILL", 9))])
        self.assertEqual(reverify.call_count, 2)

        # 2) If process survives both SIGTERM and SIGKILL, still_alive_pids reports it.
        with (
            patch.object(pc, "_list_process_entries", return_value=[entry]),
            patch.object(pc, "_reverify_posix_orphan", return_value=True),
            patch.object(pc.os, "kill"),
            patch.object(pc, "_wait_posix_exit", return_value=False),
            patch.object(pc.sys, "platform", "darwin"),
        ):
            res_stuck = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/data/ort",
                target_state_db="/data/ort/monitor.sqlite3",
                expected_exe=exe,
                wait_timeout=0.05,
                kill_wait_timeout=0.05,
            )
        self.assertEqual(res_stuck.terminated_pids, [])
        self.assertEqual(res_stuck.still_alive_pids, [43210])
        self.assertTrue(res_stuck.has_survivors)

        # 3) Full pre-signal re-verification rejects PID reuse (changed start_time or wrong DB dir).
        reused_entry = {**entry, "start_time": "1700009999.000000"}
        foreign_entry = {
            **entry,
            "env": {"MONITOR_SETTINGS_DIR": "/other/ort", "STATE_DB": "/other/ort/monitor.sqlite3"},
        }
        with patch.object(pc.sys, "platform", "darwin"):
            with patch.object(pc, "_read_macos_proc_entry", return_value=reused_entry):
                self.assertFalse(
                    pc._reverify_posix_orphan(
                        entry,
                        target_data_dir="/data/ort",
                        target_state_db="/data/ort/monitor.sqlite3",
                        expected_exe=exe,
                    )
                )
            with patch.object(pc, "_read_macos_proc_entry", return_value=foreign_entry):
                self.assertFalse(
                    pc._reverify_posix_orphan(
                        entry,
                        target_data_dir="/data/ort",
                        target_state_db="/data/ort/monitor.sqlite3",
                        expected_exe=exe,
                    )
                )

        # 4) Supervisor.start() MUST defer spawning a competing worker while still_alive_pids is non-empty,
        #    then proceed cleanly once the legacy orphan exits on the next check.
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P1"], "accounts": {}}
                store.save()
            sup = Supervisor(store)
            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-123"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch(
                    "app.monitor_web.cleanup_legacy_orphan_workers",
                    side_effect=[
                        pc.OrphanCleanupResult(terminated_pids=[], still_alive_pids=[43210]),
                        pc.OrphanCleanupResult(terminated_pids=[43210], still_alive_pids=[]),
                    ],
                ),
                patch("app.monitor_web.process_start_time", return_value="1700000000.000001"),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                started_first = sup.start()
                self.assertFalse(started_first)
                self.assertIsNone(sup.process)
                popen_mock.assert_not_called()
                self.assertTrue(sup._deferred_for_legacy_orphan)
                self.assertTrue(any("43210" in line for line in sup.logs))

                fake_proc = popen_mock.return_value
                fake_proc.stdout = iter([])
                fake_proc.poll.return_value = None
                started_second = sup.start()
                self.assertTrue(started_second)
                popen_mock.assert_called_once()
                self.assertFalse(sup._deferred_for_legacy_orphan)

    @unittest.skipUnless(os.name == "posix", "POSIX process-group EOF cleanup test")
    def test_r2_p1_2_eof_shutdown_reaps_inflight_subprocesses_and_process_group_without_orphans(self):
        """R2-P1-2: Desktop stdin EOF reaps in-flight check-paper subprocesses and SIGTERM-ignoring group survivors."""
        repo_backend = str(Path(__file__).resolve().parent.parent / "backend")
        env = os.environ.copy()
        env["PYTHONPATH"] = repo_backend

        # Part A: In-flight tracked subprocess (simulating check-paper) is immediately reaped on EOF.
        with tempfile.TemporaryDirectory() as tmp:
            child_pid_file = Path(tmp) / "inflight.pid"
            ready_file = Path(tmp) / "sidecar.ready"
            sidecar_code = f"""
import os, sys, threading, time
from pathlib import Path
from app import desktop_entry, monitor_web

class FakeServer:
    should_exit = False

server = FakeServer()
desktop_entry._start_parent_pipe_watchdog(
    server,
    on_shutdown=lambda: monitor_web.terminate_active_subprocesses(grace=1.0),
    on_force_shutdown=lambda: monitor_web.terminate_active_subprocesses(grace=0.3),
    hard_exit_seconds=3.0,
)

def run_inflight():
    child_code = (
        "import os, time; from pathlib import Path; "
        f"Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    try:
        monitor_web._run_tracked_subprocess([sys.executable, "-c", child_code], env=os.environ.copy(), timeout=30, text=True)
    except Exception:
        pass

t = threading.Thread(target=run_inflight, daemon=True)
t.start()
deadline = time.monotonic() + 8.0
while not Path({str(child_pid_file)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.05)
Path({str(ready_file)!r}).write_text("ready")
while not server.should_exit:
    time.sleep(0.05)
t.join(timeout=3.0)
"""
            proc = subprocess.Popen(
                [sys.executable, "-c", sidecar_code],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                process_group=0,
            )
            child_pid = None
            try:
                deadline = time.monotonic() + 10.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "sidecar fixture did not become ready")
                child_pid = int(child_pid_file.read_text().strip())
                self.assertTrue(pc.is_process_alive(child_pid))

                # Simulate desktop SIGKILL by closing sidecar stdin pipe write end.
                proc.stdin.close()
                rc = proc.wait(timeout=8.0)
                self.assertEqual(rc, 0)

                gone = False
                end = time.monotonic() + 5.0
                while time.monotonic() < end:
                    if not pc.is_process_alive(child_pid):
                        gone = True
                        break
                    time.sleep(0.05)
                self.assertTrue(gone, f"in-flight child PID {child_pid} survived EOF shutdown as an orphan")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2)
                if proc.stderr is not None:
                    proc.stderr.close()
                if child_pid and pc.is_process_alive(child_pid):
                    try:
                        os.kill(child_pid, pc.signal.SIGKILL)
                    except OSError:
                        pass

        # Part B: Hard-exit POSIX process-group fallback kills untracked SIGTERM-ignoring grandchildren too.
        with tempfile.TemporaryDirectory() as tmp:
            grandchild_pid_file = Path(tmp) / "grandchild.pid"
            ready_file = Path(tmp) / "hard.ready"
            hard_code = f"""
import os, signal, subprocess, sys, time
from pathlib import Path
from app import desktop_entry

signal.signal(signal.SIGTERM, lambda *_: None)

class StuckServer:
    should_exit = False

gc = subprocess.Popen(
    [
        sys.executable,
        "-c",
        "import os, signal, time; from pathlib import Path; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"Path({str(grandchild_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)",
    ],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 8.0
while not Path({str(grandchild_pid_file)!r}).exists() and time.monotonic() < deadline:
    time.sleep(0.05)

desktop_entry._start_parent_pipe_watchdog(StuckServer(), hard_exit_seconds=0.4)
Path({str(ready_file)!r}).write_text("ready")
time.sleep(30)
"""
            proc2 = subprocess.Popen(
                [sys.executable, "-c", hard_code],
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                process_group=0,
            )
            gc_pid = None
            try:
                deadline = time.monotonic() + 10.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(ready_file.exists(), "hard-exit fixture did not become ready")
                gc_pid = int(grandchild_pid_file.read_text().strip())
                self.assertTrue(pc.is_process_alive(gc_pid))

                proc2.stdin.close()
                proc2.wait(timeout=8.0)

                gc_gone = False
                end = time.monotonic() + 5.0
                while time.monotonic() < end:
                    if not pc.is_process_alive(gc_pid):
                        gc_gone = True
                        break
                    time.sleep(0.05)
                self.assertTrue(gc_gone, f"SIGTERM-ignoring grandchild PID {gc_pid} survived EOF hard-exit")
            finally:
                if proc2.poll() is None:
                    proc2.kill()
                    proc2.wait(timeout=2)
                if proc2.stderr is not None:
                    proc2.stderr.close()
                if gc_pid and pc.is_process_alive(gc_pid):
                    try:
                        os.kill(gc_pid, pc.signal.SIGKILL)
                    except OSError:
                        pass

    def test_r2_p1_3_observe_atomic_begin_immediate_blocks_stale_overwrite_and_duplicate_alerts(self):
        """R2-P1-3: Late score-8 observation cannot stamp old time onto score-9; concurrent 9->10 emits 1 alert & 1 history."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "observe_race.sqlite3")
            conn_a = w.connect(db_path)
            conn_b = w.connect(db_path)
            try:
                def _snap(score: int, tmdate_ms: int):
                    return {
                        "P3": {
                            "id": "P3",
                            "content": {"title": {"value": "Race Paper"}, "venue": {"value": "ICLR 2026"}},
                        },
                        "R1": {
                            "id": "R1",
                            "replyto": "P3",
                            "tcdate": 1700000001000,
                            "tmdate": tmdate_ms,
                            "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                            "signatures": ["ICLR.cc/2026/Conference/Reviewer_A1"],
                            "content": {"rating": {"value": f"{score}: score {score}"}, "summary": {"value": f"v{score}"}},
                        },
                    }

                w.observe(conn_a, "P3", _snap(8, 1700000010000), silent=True)

                # Interleaving 1: conn_b holds BEGIN IMMEDIATE and commits rating 9 @ 1700000040000
                # while conn_a is concurrently attempting a late timestamp-only observation of rating 8 @ 1700000030000.
                snap_8_late = _snap(8, 1700000030000)
                snap_9_new = _snap(9, 1700000040000)

                conn_b.execute("BEGIN IMMEDIATE")
                res_b = w.observe(conn_b, "P3", snap_9_new, lang="zh-CN")
                self.assertEqual(res_b, {"changed": True, "notified": True, "silent_resync": False})

                late_results = []
                late_errors = []

                def run_late_a():
                    conn_late = w.connect(db_path)
                    try:
                        late_results.append(w.observe(conn_late, "P3", snap_8_late, lang="zh-CN"))
                    except Exception as exc:  # pragma: no cover
                        late_errors.append(exc)
                    finally:
                        conn_late.close()

                t_late = threading.Thread(target=run_late_a)
                t_late.start()
                time.sleep(0.08)
                conn_b.commit()
                t_late.join(timeout=5.0)

                self.assertEqual(late_errors, [])
                self.assertEqual(late_results, [{"changed": False, "notified": False, "silent_resync": False}])

                loaded = w.load_snapshot(conn_b, "P3")
                self.assertEqual(loaded["R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertEqual(loaded["R1"]["tmdate"], 1700000040000)
                hist = sh.load_score_history(conn_b, "P3")
                latest_9 = [h for h in hist if h["new_numeric"] == 9.0]
                self.assertEqual(len(latest_9), 1)
                self.assertEqual(latest_9[0]["recorded_at"], 1700000040.0)
                self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

                # Interleaving 2: Two concurrent observers (scheduled poll + manual check-paper) submit 9 -> 10 together.
                snap_10 = _snap(10, 1700000050000)
                barrier = threading.Barrier(2)
                outcomes = []
                outcomes_lock = threading.Lock()
                race_errors = []

                def concurrent_observe():
                    conn = w.connect(db_path)
                    try:
                        barrier.wait(timeout=5.0)
                        res = w.observe(conn, "P3", snap_10, lang="zh-CN")
                        with outcomes_lock:
                            outcomes.append(res)
                    except Exception as exc:  # pragma: no cover
                        race_errors.append(exc)
                    finally:
                        conn.close()

                t1 = threading.Thread(target=concurrent_observe)
                t2 = threading.Thread(target=concurrent_observe)
                t1.start()
                t2.start()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)

                self.assertEqual(race_errors, [])
                self.assertEqual(len(outcomes), 2)
                self.assertEqual(sum(1 for o in outcomes if o["notified"]), 1)
                self.assertEqual(sum(1 for o in outcomes if not o["changed"] and not o["notified"]), 1)
                # Total outbox rows: 1 from (8->9) + strictly 1 from (9->10) = 2
                self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)
                hist_10 = [h for h in sh.load_score_history(conn_b, "P3") if h["new_numeric"] == 10.0]
                self.assertEqual(len(hist_10), 1)
                self.assertEqual(hist_10[0]["recorded_at"], 1700000050.0)
            finally:
                conn_a.close()
                conn_b.close()

    def test_r2_p1_4_hydrate_prefers_note_timestamps_over_compat_body_across_state_details_and_reminders(self):
        """R2-P1-4: Updated mdate in note_timestamps overrides stale compat mdate in body for all readers & tick()."""
        with tempfile.TemporaryDirectory() as app_dir:
            dbfile = Path(app_dir) / "monitor.sqlite3"
            db = w.connect(str(dbfile))
            try:
                # Initial snapshot: Accept (200s) is newer than Reject (3s).
                snap_v1 = {
                    "P4": {
                        "id": "P4",
                        "content": {
                            "title": {"value": "Decision Mdate Drift Paper"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    "D_reject": {
                        "id": "D_reject",
                        "replyto": "P4",
                        "mdate": 1700000003000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Decision"],
                        "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
                        "content": {"decision": {"value": "Reject"}},
                    },
                    "D_accept": {
                        "id": "D_accept",
                        "replyto": "P4",
                        "mdate": 1700000200000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Decision"],
                        "signatures": ["ICLR.cc/2026/Conference/Program_Chairs"],
                        "content": {"decision": {"value": "Accept (Poster)"}},
                    },
                }
                w.observe(db, "P4", snap_v1, silent=True)

                # Timestamp-only drift: Reject mdate advances to 1700000330000 (later than Accept!).
                snap_v2 = json.loads(json.dumps(snap_v1))
                snap_v2["D_reject"]["mdate"] = 1700000330000
                res = w.observe(db, "P4", snap_v2, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})

                # Compatibility body retains old mdate=1700000003000 (v0.1.3 safe), while note_timestamps has 1700000330000.
                raw_body = json.loads(db.execute("SELECT body FROM snapshots WHERE paper='P4'").fetchone()[0])
                self.assertEqual(raw_body["D_reject"]["mdate"], 1700000003000)
                self.assertEqual(w.load_note_timestamps(db, "P4")["D_reject"]["mdate"], 1700000330000)

                # Hydrated loader MUST prefer note_timestamps' 1700000330000!
                hydrated = w.load_snapshot(db, "P4")
                self.assertEqual(hydrated["D_reject"]["mdate"], 1700000330000)

                # Real milestone_reminders.tick() sees hydrated Reject mdate=1700000330000 and Reject decision!
                seen_progress = []
                from app import paper_progress as pp

                orig_load_progress = pp.load_progress

                def spy_load_progress(conn, pid, snap, meta, **kw):
                    prog = orig_load_progress(conn, pid, snap, meta, **kw)
                    seen_progress.append((snap["D_reject"].get("mdate"), prog.get("detail")))
                    return prog

                runtime = {
                    "enabled": True,
                    "config": {
                        "papers": ["P4"],
                        "reminders": {"enabled": True, "lead_minutes": [60], "date_only_time": "09:00"},
                        "notification_channels": [{"id": "ch1", "type": "feishu", "enabled": True, "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test"}}],
                        "paper_metadata": {"P4": {"title": "Decision Mdate Drift Paper", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"}},
                    },
                }
                with patch.object(pp, "load_progress", side_effect=spy_load_progress):
                    mr.tick(db, runtime, now=1700000400.0)
                self.assertEqual(seen_progress, [(1700000330000, "Reject")])

                # External legacy v0.1.3 content-edit guard: if body content changes without updating note_timestamps,
                # hydration must NOT stamp stale mdate/tmdate from prior content version onto the new body!
                edited_by_v013 = json.loads(json.dumps(raw_body))
                edited_by_v013["D_reject"]["content"]["decision"]["value"] = "Withdraw"
                edited_by_v013["D_reject"]["mdate"] = 1700000999000
                with db:
                    db.execute("UPDATE snapshots SET body=? WHERE paper='P4'", (w.canonical(edited_by_v013),))
                hydrated_after_v013 = w.load_snapshot(db, "P4")
                self.assertEqual(hydrated_after_v013["D_reject"]["mdate"], 1700000999000)

                # Restore raw_body for HTTP API assertions.
                with db:
                    db.execute("UPDATE snapshots SET body=? WHERE paper='P4'", (w.canonical(raw_body),))
            finally:
                db.close()

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P4"],
                    "paper_accounts": {"P4": None},
                    "paper_metadata": {"P4": {"title": "Decision Mdate Drift Paper", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"}},
                    "accounts": {},
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            with patch("app.monitor_web.Supervisor.start"), patch.dict(
                os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False
            ):
                with TestClient(create_app(app_dir)) as client:
                    hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
                    st = client.get("/api/state", headers=hdr).json()
                    det = client.get("/api/monitors/P4/details", headers=hdr).json()
                    self.assertEqual(st["monitors"][0]["progress"]["detail"], "Reject")
                    self.assertEqual(det["progress"]["detail"], "Reject")
                    rej_note = next(n for n in det["notes"] if n["id"] == "D_reject")
                    self.assertEqual(rej_note["modified_at"], 1700000330.0)

    def test_r2_p1_5_outbox_lease_heartbeat_prevents_duplicate_delivery_during_slow_send(self):
        """R2-P1-5: Active slow send crossing original lease window renews lease so second worker cannot re-deliver."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_heartbeat.sqlite3")
            with closing(w.connect(db_path)) as db, db:
                db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("slow-card",))

            send_started = threading.Event()
            b_checked = threading.Event()
            deliveries = []
            deliveries_lock = threading.Lock()
            errors = []

            def worker_a():
                conn_a = w.connect(db_path)
                try:
                    def slow_sender(body):
                        send_started.set()
                        # Hold send longer than original 0.45s lease so heartbeat must renew it.
                        time.sleep(0.85)
                        b_checked.wait(timeout=3.0)
                        with deliveries_lock:
                            deliveries.append(("A", body))

                    with patch.object(w.stop, "wait"):
                        w.deliver(conn_a, slow_sender, now=1000.0, lease_seconds=0.45)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    conn_a.close()

            def worker_b():
                conn_b = w.connect(db_path)
                try:
                    self.assertTrue(send_started.wait(timeout=3.0))
                    # Wait past original 1000.0 + 0.45 = 1000.45 lease window while Worker A is still sending.
                    time.sleep(0.60)

                    def second_sender(body):
                        with deliveries_lock:
                            deliveries.append(("B", body))

                    with patch.object(w.stop, "wait"):
                        w.deliver(conn_b, second_sender, now=1000.60, lease_seconds=0.45)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    b_checked.set()
                    conn_b.close()

            ta = threading.Thread(target=worker_a)
            tb = threading.Thread(target=worker_b)
            ta.start()
            tb.start()
            ta.join(timeout=10.0)
            tb.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(
                deliveries,
                [("A", "slow-card")],
                "Lease renewal heartbeat must prevent Worker B from re-delivering an active slow send",
            )
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r3_p1_1_reverify_failure_preserves_alive_survivor_and_windows_cim_scan(self):
        """R3-P1-1: Transient re-verification failure retains live survivor to block Supervisor; Windows CIM path verified."""
        exe = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        entry = {
            "pid": 43210,
            "ppid": 1,
            "start_time": "1700000000.123456",
            "exe_path": exe,
            "argv": [exe, "--subcommand", "worker"],
            "env": {"MONITOR_SETTINGS_DIR": "/data/ort", "STATE_DB": "/data/ort/monitor.sqlite3"},
        }

        # 1) Second re-verify before SIGKILL fails transiently while orphan is still alive:
        #    SIGKILL must NOT be sent, AND pid MUST be returned in still_alive_pids!
        signals_sent = []
        reverify_seq = iter([True, False])
        with (
            patch.object(pc, "_list_process_entries", return_value=[entry]),
            patch.object(pc, "_reverify_posix_orphan", side_effect=lambda *a, **kw: next(reverify_seq)),
            patch.object(pc.os, "kill", side_effect=lambda p, s: signals_sent.append((p, s))),
            patch.object(pc, "_wait_posix_exit", return_value=False),
            patch.object(pc, "is_process_alive", return_value=True),
            patch.object(pc.sys, "platform", "darwin"),
        ):
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/data/ort",
                target_state_db="/data/ort/monitor.sqlite3",
                expected_exe=exe,
                wait_timeout=0.05,
                kill_wait_timeout=0.05,
            )
        self.assertEqual(signals_sent, [(43210, pc.signal.SIGTERM)])
        self.assertEqual(res.terminated_pids, [])
        self.assertEqual(res.still_alive_pids, [43210])
        self.assertTrue(res.has_survivors)

        # Feed that exact result into Supervisor.start() -> must defer launch!
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P1"], "accounts": {}}
                store.save()
            sup = Supervisor(store)
            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-123"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch("app.monitor_web.cleanup_legacy_orphan_workers", return_value=res),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()

        # 2) First re-verify before SIGTERM fails transiently while orphan is still alive:
        #    SIGTERM must NOT be sent, AND pid MUST remain in still_alive_pids!
        signals_sent_2 = []
        with (
            patch.object(pc, "_list_process_entries", return_value=[entry]),
            patch.object(pc, "_reverify_posix_orphan", return_value=False),
            patch.object(pc.os, "kill", side_effect=lambda p, s: signals_sent_2.append((p, s))),
            patch.object(pc, "is_process_alive", return_value=True),
            patch.object(pc.sys, "platform", "darwin"),
        ):
            res2 = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/data/ort",
                target_state_db="/data/ort/monitor.sqlite3",
                expected_exe=exe,
                wait_timeout=0.05,
            )
        self.assertEqual(signals_sent_2, [])
        self.assertEqual(res2.terminated_pids, [])
        self.assertEqual(res2.still_alive_pids, [43210])

        # 3) Real 5-column Win32_Process CIM parser + fail-closed matcher (no fake Env/WorkingDirectory!)
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_db = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker\monitor.sqlite3"
        raw_cim = json.dumps([
            {
                "ProcessId": 5001,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "20261216123456.000000+000",
            },
            {
                "ProcessId": 5002,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
            },
        ])
        parsed = pc._parse_windows_cim_processes(raw_cim)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["argv"], [win_exe, "--subcommand", "worker"])
        self.assertEqual(parsed[1]["argv"], [win_exe, "--subcommand", "worker", "--state-db", win_db])
        # Entry 5001 has no --state-db and no matching worker.owner.json -> fail-closed skip;
        # entry 5002 proves exact --state-db in real 5-column CommandLine + dead ppid -> match!
        matched_win = pc.find_legacy_orphan_worker_pids(
            parsed,
            current_pid=6000,
            target_data_dir=r"C:\Users\alice\AppData\Roaming\OpenReviewTracker",
            target_state_db=win_db,
            expected_exe=win_exe,
            platform_name="win32",
            pid_alive_fn=lambda ppid: False,
        )
        self.assertEqual(matched_win, [5002])

    def test_r3_p1_2_fetch_gen_and_stale_guard_reject_deleted_comment_and_silent_regressions(self):
        """R3-P1-2: Stale observations carrying deleted comments or silent=True cannot overwrite newer committed versions."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "fetch_gen.sqlite3")
            conn_a = w.connect(db_path)
            conn_b = w.connect(db_path)
            try:
                def _snap_with(pid: str, score: int, tmdate_ms: int, *, include_comment: bool):
                    snap = {
                        pid: {"id": pid, "content": {"title": {"value": f"Paper {pid}"}, "venue": {"value": "ICLR 2026"}}},
                        f"{pid}_R1": {
                            "id": f"{pid}_R1",
                            "replyto": pid,
                            "tcdate": 1700000001000,
                            "tmdate": tmdate_ms,
                            "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                            "signatures": ["ICLR.cc/2026/Conference/Reviewer_A1"],
                            "content": {"rating": {"value": f"{score}: score {score}"}, "summary": {"value": f"v{score}"}},
                        },
                    }
                    if include_comment:
                        snap[f"{pid}_C1"] = {
                            "id": f"{pid}_C1",
                            "replyto": f"{pid}_R1",
                            "tcdate": 1700000002000,
                            "tmdate": 1700000002000,
                            "invitations": ["ICLR.cc/2026/Conference/-/Official_Comment"],
                            "signatures": ["ICLR.cc/2026/Conference/Authors"],
                            "content": {"comment": {"value": "Old comment later deleted."}},
                        }
                    return snap

                # --- Part A: Per-paper monotonic fetch_gen rejects stale deleted-comment AND silent=True fetches ---
                g0 = w.allocate_fetch_generation(conn_a, "P12A")
                w.observe(conn_a, "P12A", _snap_with("P12A", 8, 1700000008000, include_comment=True), silent=True, fetch_gen=g0)

                gen_a = w.allocate_fetch_generation(conn_a, "P12A")
                gen_b = w.allocate_fetch_generation(conn_b, "P12A")
                self.assertLess(gen_a, gen_b)

                # B commits rating 9 and removes comment C1 first.
                res_b = w.observe(conn_b, "P12A", _snap_with("P12A", 9, 1700000009000, include_comment=False), lang="zh-CN", fetch_gen=gen_b)
                self.assertEqual(res_b, {"changed": True, "notified": True, "silent_resync": False})
                outbox_after_b = conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0]
                self.assertEqual(outbox_after_b, 1)

                # A arrives late with rating 8 + deleted comment C1 (gen_a < gen_b) -> MUST be rejected!
                res_a = w.observe(conn_a, "P12A", _snap_with("P12A", 8, 1700000008000, include_comment=True), lang="zh-CN", fetch_gen=gen_a)
                self.assertEqual(res_a, {"changed": False, "notified": False, "silent_resync": False})

                # A arrives late with silent=True and rating 8 (gen_a < gen_b) -> MUST also be rejected!
                res_a_silent = w.observe(conn_a, "P12A", _snap_with("P12A", 8, 1700000008000, include_comment=False), silent=True, fetch_gen=gen_a)
                self.assertEqual(res_a_silent, {"changed": False, "notified": False, "silent_resync": False})

                loaded_a = w.load_snapshot(conn_b, "P12A")
                self.assertEqual(loaded_a["P12A_R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertNotIn("P12A_C1", loaded_a)
                self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

                # Explicit newer baseline generation (gen_c > gen_b) succeeds normally.
                gen_c = w.allocate_fetch_generation(conn_a, "P12A")
                self.assertGreater(gen_c, gen_b)
                res_c = w.observe(conn_a, "P12A", _snap_with("P12A", 10, 1700000010000, include_comment=False), lang="zh-CN", fetch_gen=gen_c)
                self.assertEqual(res_c, {"changed": True, "notified": True, "silent_resync": False})

                # --- Part B: Direct observe() without fetch_gen also blocks deleted-comment & silent=True regressions ---
                w.observe(conn_a, "P12B", _snap_with("P12B", 8, 1700000008000, include_comment=True), silent=True)
                res_b2 = w.observe(conn_b, "P12B", _snap_with("P12B", 9, 1700000009000, include_comment=False), lang="zh-CN")
                self.assertEqual(res_b2, {"changed": True, "notified": True, "silent_resync": False})
                outbox_before_stale = conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0]

                res_stale_deleted = w.observe(conn_a, "P12B", _snap_with("P12B", 8, 1700000008000, include_comment=True), lang="zh-CN")
                self.assertEqual(res_stale_deleted, {"changed": False, "notified": False, "silent_resync": False})

                res_stale_silent = w.observe(conn_a, "P12B", _snap_with("P12B", 8, 1700000008000, include_comment=False), silent=True)
                self.assertEqual(res_stale_silent, {"changed": False, "notified": False, "silent_resync": False})

                loaded_b = w.load_snapshot(conn_b, "P12B")
                self.assertEqual(loaded_b["P12B_R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertEqual(loaded_b["P12B_R1"]["tmdate"], 1700000009000)
                self.assertNotIn("P12B_C1", loaded_b)
                self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], outbox_before_stale)
            finally:
                conn_a.close()
                conn_b.close()

    def test_r3_p1_3_save_note_timestamps_never_resurrects_stale_tmdate_after_v013_edit(self):
        """R3-P1-3: After legacy v0.1.3 updates body to score 9 + mdate=T9, next v0.1.5 sync must NOT resurrect score-8 tmdate=T8."""
        from app.paper_details import build_paper_details

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "v013_hash.sqlite3")
            conn_new = w.connect(db_path)
            conn_old = sqlite3.connect(db_path, timeout=5.0)
            try:
                snap_v8 = {
                    "P13": {"id": "P13", "content": {"title": {"value": "Cross Version Paper"}, "venue": {"value": "ICLR 2026"}}},
                    "R1": {
                        "id": "R1",
                        "replyto": "P13",
                        "tcdate": 1700000001000,
                        "tmdate": 1700000008000,
                        "mdate": 1700000008000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_X1"],
                        "content": {"rating": {"value": "8: accept"}, "summary": {"value": "Initial v8"}},
                    },
                }
                w.observe(conn_new, "P13", snap_v8, silent=True)

                # Legacy v0.1.3 writer observes score 9 with mdate=1700000009000 (no tmdate, never touches note_timestamps).
                snap_v9_v013 = {
                    "P13": {"id": "P13", "content": {"title": {"value": "Cross Version Paper"}, "venue": {"value": "ICLR 2026"}}},
                    "R1": {
                        "id": "R1",
                        "replyto": "P13",
                        "mdate": 1700000009000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_X1"],
                        "content": {"rating": {"value": "9: strong accept"}, "summary": {"value": "Updated v9"}},
                    },
                }
                self.assertTrue(_v013_observe(conn_old, "P13", snap_v9_v013))

                # First read by v0.1.5 ignores mismatched content_hash tmdate=T8 and sees mdate=T9.
                first_read = w.load_snapshot(conn_new, "P13")
                self.assertEqual(first_read["R1"].get("mdate"), 1700000009000)
                self.assertNotIn("tmdate", first_read["R1"])

                # Next v0.1.5 sync observes the exact same score 9 + mdate=T9 (no tmdate):
                # save_note_timestamps MUST check prev_hash == cur_hash and NEVER re-bind T8 onto score 9!
                res = w.observe(conn_new, "P13", snap_v9_v013, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})

                ts_after = w.load_note_timestamps(conn_new, "P13")["R1"]
                self.assertEqual(ts_after.get("tcdate"), 1700000001000)
                self.assertEqual(ts_after.get("mdate"), 1700000009000)
                self.assertNotIn("tmdate", ts_after, "stale T8 tmdate must never be bound to score-9 content_hash")

                second_read = w.load_snapshot(conn_new, "P13")
                self.assertEqual(second_read["R1"].get("mdate"), 1700000009000)
                self.assertNotIn("tmdate", second_read["R1"])
                details = build_paper_details("P13", second_read)
                rev = next(n for n in details["notes"] if n["id"] == "R1")
                self.assertEqual(rev["modified_at"], 1700000009.0)
            finally:
                conn_old.close()
                conn_new.close()

    def test_r3_p1_4_outbox_monotonic_lease_blocks_wall_clock_forward_jump_and_recovers_dead_owner(self):
        """R3-P1-4: Wall-clock forward jump past 120s cannot cause second sender to steal active realtime lease."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_clock_jump.sqlite3")
            with closing(w.connect(db_path)) as db, db:
                db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("clock-jump-card",))

            wall_clock = {"now": 1000.0}
            a_in_flight = threading.Event()
            b_finished = threading.Event()
            deliveries = []
            deliveries_lock = threading.Lock()
            errors = []

            def fake_time():
                return wall_clock["now"]

            def worker_a():
                conn_a = w.connect(db_path)
                try:
                    def slow_sender(body):
                        a_in_flight.set()
                        # Wait for Worker B to attempt re-claim after wall-clock jumps 1000 -> 1121.
                        self.assertTrue(b_finished.wait(timeout=5.0))
                        with deliveries_lock:
                            deliveries.append(("A", body))

                    w.deliver(conn_a, slow_sender)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    conn_a.close()

            def worker_b():
                conn_b = w.connect(db_path)
                try:
                    self.assertTrue(a_in_flight.wait(timeout=5.0))
                    # Jump wall clock forward beyond default 120s lease before heartbeat even runs!
                    wall_clock["now"] = 1121.0

                    def second_sender(body):
                        with deliveries_lock:
                            deliveries.append(("B", body))

                    w.deliver(conn_b, second_sender)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    b_finished.set()
                    conn_b.close()

            with patch.object(w.time, "time", side_effect=fake_time), patch.object(w.stop, "wait"):
                ta = threading.Thread(target=worker_a)
                tb = threading.Thread(target=worker_b)
                ta.start()
                tb.start()
                ta.join(timeout=10.0)
                tb.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(
                deliveries,
                [("A", "clock-jump-card")],
                "Wall-clock forward jump must NOT allow a second sender to steal an active monotonic lease",
            )
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                # Verify crashed owner recovery (same boot, future lease_mono_until, dead lease_pid -> recoverable).
                with db:
                    db.execute(
                        """INSERT INTO outbox(body, channel_id, next_try, msg_id, lease_token, lease_boot_id, lease_pid, lease_mono_until)
                           VALUES (?, '', ?, 'msg-dead', 'tok-dead', ?, 999999, ?)""",
                        ("dead-owner-card", 9999999999.0, pc.current_boot_id(), time.monotonic() + 120.0),
                    )
                recovered = []
                with patch.object(w, "is_process_alive", return_value=False), patch.object(w.stop, "wait"):
                    w.deliver(db, recovered.append)
                self.assertEqual(recovered, ["dead-owner-card"])
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                # Verify cross-reboot recovery (different boot_id, next_try <= now -> recoverable).
                with db:
                    db.execute(
                        """INSERT INTO outbox(body, channel_id, next_try, msg_id, lease_token, lease_boot_id, lease_pid, lease_mono_until)
                           VALUES (?, '', 1000.0, 'msg-reboot', 'tok-reboot', 'previous-boot-id', ?, ?)""",
                        ("reboot-card", os.getpid(), time.monotonic() + 120.0),
                    )
                reboot_sent = []
                with patch.object(w.stop, "wait"):
                    w.deliver(db, reboot_sent.append, now=1001.0)
                self.assertEqual(reboot_sent, ["reboot-card"])
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r4_p1_1_supervisor_persists_survivors_across_empty_scans_and_real_5col_windows_cim(self):
        """R4-P1-1: Supervisor retains survivor PID+start_time across empty scans; Windows uses real 5-column CIM + owner record."""
        exe = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        with tempfile.TemporaryDirectory() as tmp:
            state_db = str((Path(tmp) / "monitor.sqlite3").resolve())
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P1"], "accounts": {}}
                store.save()
            sup = Supervisor(store)

            entry = {
                "pid": 43210,
                "ppid": 1,
                "start_time": "1700000000.123456",
                "exe_path": exe,
                "argv": [exe, "--subcommand", "worker"],
                "env": {"MONITOR_SETTINGS_DIR": tmp, "STATE_DB": state_db},
            }

            # Round 1: verified orphan found, TERM sent, second re-verify fails transiently while still alive -> deferred!
            # Round 2: _list_process_entries returns [] (timeout/empty scan) while PID 43210 is STILL alive -> STILL deferred!
            # Round 3: PID 43210 finally exits (is_process_alive=False) -> Supervisor clears survivor and starts worker!
            scan_results = iter([[entry], [], []])
            reverify_results = iter([True, False, False])
            alive_state = {"alive": True}
            signals_sent = []

            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-123"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", exe),
                patch.object(pc.sys, "platform", "darwin"),
                patch.object(pc, "_list_process_entries", side_effect=lambda: next(scan_results)),
                patch.object(pc, "_reverify_posix_orphan", side_effect=lambda *a, **kw: next(reverify_results)),
                patch.object(pc.os, "kill", side_effect=lambda p, s: signals_sent.append((p, s))),
                patch.object(pc, "_wait_posix_exit", return_value=False),
                patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: alive_state["alive"]),
                patch("app.monitor_web.is_process_alive", side_effect=lambda p, **kw: alive_state["alive"]),
                patch("app.monitor_web.process_start_time", return_value="1700000000.000001"),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                # Round 1: blocks and remembers (43210 -> start_time)
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertEqual(sup._pending_orphan_survivors, {43210: "1700000000.123456"})

                # Round 2: scan returns [], re-verify still fails, PID 43210 STILL alive -> MUST STILL BLOCK!
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertEqual(sup._pending_orphan_survivors, {43210: "1700000000.123456"})

                # Round 3: PID 43210 exits -> clears block and starts worker with --state-db!
                alive_state["alive"] = False
                fake_proc = popen_mock.return_value
                fake_proc.stdout = iter([])
                fake_proc.poll.return_value = None
                self.assertTrue(sup.start())
                self.assertEqual(sup._pending_orphan_survivors, {})
                popen_mock.assert_called_once()
                spawn_argv = popen_mock.call_args.args[0]
                self.assertIn("--state-db", spawn_argv)
                self.assertIn(state_db, spawn_argv)

        # Windows 5-column Win32_Process CIM + worker.owner.json + CIM CreationDate <-> FILETIME correlation
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_db = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker\monitor.sqlite3"
        cim_ticks_5003 = pc._cim_creation_date_to_filetime_ticks("/Date(1797424496789)/")
        self.assertIsNotNone(cim_ticks_5003)
        self.assertTrue(pc._windows_creation_times_match(str(cim_ticks_5003), str(cim_ticks_5003 + 5_000)))
        self.assertFalse(pc._windows_creation_times_match(str(cim_ticks_5003), str(cim_ticks_5003 + 10_000_000)))

        raw_5col = json.dumps([
            {
                "ProcessId": 5001,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "20261216123456.000000+000",
            },
            {
                "ProcessId": 5002,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "20261216123456.789012+000",
            },
            {
                "ProcessId": 5003,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496789)/",
            },
            {
                "ProcessId": 5004,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797499999000)/",
            },
        ])
        parsed_5col = pc._parse_windows_cim_processes(raw_5col)
        owner_5003 = {
            "pid": 5003,
            "exe_path": win_exe,
            "state_db": win_db,
            "start_time": str(cim_ticks_5003 + 1000),
        }
        matched_5col = pc.find_legacy_orphan_worker_pids(
            parsed_5col,
            current_pid=6000,
            target_data_dir=r"C:\Users\alice\AppData\Roaming\OpenReviewTracker",
            target_state_db=win_db,
            expected_exe=win_exe,
            platform_name="win32",
            pid_alive_fn=lambda ppid: False,
            owner_record=owner_5003,
        )
        # 5001 fails closed (no --state-db, no owner match); 5002 matches --state-db; 5003 matches owner_record;
        # 5004 has wrong pid/CreationDate -> rejected!
        self.assertEqual(matched_5col, [5002, 5003])

    def test_r4_p1_2_purge_tombstone_blocks_inflight_check_with_and_without_readd(self):
        """R4-P1-2: Permanent remove advances monotonic tombstone so in-flight /check cannot pollute DB or overwrite re-added paper."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int, tmdate_ms: int, *, include_c: bool):
                snap = {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Tombstone Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": tmdate_ms,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_T1"],
                        "content": {"rating": {"value": f"{score}: score {score}"}, "summary": {"value": f"v{score}"}},
                    },
                }
                if include_c:
                    snap[f"{pid}_C1"] = {
                        "id": f"{pid}_C1",
                        "replyto": f"{pid}_R1",
                        "tcdate": 1700000002000,
                        "tmdate": 1700000002000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Comment"],
                        "signatures": ["ICLR.cc/2026/Conference/Authors"],
                        "content": {"comment": {"value": "Old comment"}},
                    }
                return snap

            with closing(w.connect(db_path)) as db:
                g1 = w.allocate_fetch_generation(db, "P42A")
                w.observe(db, "P42A", _make_snap("P42A", 8, 1700000008000, include_c=True), silent=True, fetch_gen=g1)
                g2 = w.allocate_fetch_generation(db, "P42B")
                w.observe(db, "P42B", _make_snap("P42B", 8, 1700000008000, include_c=True), silent=True, fetch_gen=g2)

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P42A", "P42B"],
                    "paper_accounts": {"P42A": None, "P42B": None},
                    "paper_metadata": {
                        "P42A": {"title": "Tombstone Paper P42A", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                        "P42B": {"title": "Tombstone Paper P42B", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                    },
                    "accounts": {},
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            # --- Scenario 1: In-flight /check on P42A blocked -> permanent delete (no re-add) -> old /check unblocks ---
            a_started = threading.Event()
            a_release = threading.Event()
            a_resp = {}

            def _sync_p42a(pid, env, *, silent=False):
                with closing(w.connect(db_path)) as conn:
                    def _blocking_fetch(p, with_context=False, **kw):
                        a_started.set()
                        self.assertTrue(a_release.wait(timeout=5.0))
                        snap = _make_snap(p, 8, 1700000008000, include_c=True)
                        return (snap, None, None) if with_context else snap

                    with patch.object(w, "fetch_snapshot", side_effect=_blocking_fetch):
                        return w.check_paper_once(
                            conn,
                            pid,
                            silent=silent,
                            refresh_calendar=False,
                            fetch_gen=int(env["MONITOR_FETCH_GEN"]),
                        )

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.sync_single_paper", side_effect=_sync_p42a),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _call_check_a():
                        a_resp["resp"] = client.post("/api/monitors/P42A/check", json={}, headers=hdr)

                    t_a = threading.Thread(target=_call_check_a)
                    t_a.start()
                    self.assertTrue(a_started.wait(timeout=5.0))

                    # Permanently remove P42A while /check (gen=2) is blocked in-flight.
                    rm_a = client.post("/api/monitors/P42A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm_a.status_code, 200, rm_a.text)

                    a_release.set()
                    t_a.join(timeout=5.0)
                    # Route sees removed paper (404 from paper_details) and DB MUST remain completely clean!
                    self.assertEqual(a_resp["resp"].status_code, 404)

            with closing(w.connect(db_path)) as db:
                self.assertIsNone(db.execute("SELECT body FROM snapshots WHERE paper='P42A'").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM note_timestamps WHERE paper='P42A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM score_history WHERE paper='P42A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM checks WHERE paper='P42A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM check_errors WHERE paper='P42A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                meta_a = db.execute(
                    "SELECT next_fetch_gen, committed_fetch_gen FROM paper_sync_meta WHERE paper='P42A'"
                ).fetchone()
                self.assertEqual(meta_a, (3, 3))

            # --- Scenario 2: In-flight /check on P42B (gen=2) blocked -> purge -> re-add & commit score 9 -> old /check unblocks ---
            b_started = threading.Event()
            b_release = threading.Event()
            b_resp = {}

            def _sync_p42b(pid, env, *, silent=False):
                with closing(w.connect(db_path)) as conn:
                    def _blocking_fetch(p, with_context=False, **kw):
                        b_started.set()
                        self.assertTrue(b_release.wait(timeout=5.0))
                        snap = _make_snap(p, 8, 1700000008000, include_c=True)
                        return (snap, None, None) if with_context else snap

                    with patch.object(w, "fetch_snapshot", side_effect=_blocking_fetch):
                        return w.check_paper_once(
                            conn,
                            pid,
                            silent=silent,
                            refresh_calendar=False,
                            fetch_gen=int(env["MONITOR_FETCH_GEN"]),
                        )

            readd_info = {
                "id": "P42B",
                "title": "Tombstone Paper P42B",
                "venue": "ICLR 2026",
                "venue_id": "ICLR.cc/2026/Conference",
                "visible_notes": 2,
                "access": "public",
            }
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.sync_single_paper", side_effect=_sync_p42b),
                patch("app.monitor_web.detect_paper", return_value=readd_info),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _call_check_b():
                        b_resp["resp"] = client.post("/api/monitors/P42B/check", json={}, headers=hdr)

                    t_b = threading.Thread(target=_call_check_b)
                    t_b.start()
                    self.assertTrue(b_started.wait(timeout=5.0))

                    # Permanently purge P42B, then re-add P42B via real API routes.
                    rm_b = client.post("/api/monitors/P42B/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm_b.status_code, 200, rm_b.text)
                    prev_b = client.post("/api/monitors/preview", json={"url": "P42B"}, headers=hdr)
                    self.assertEqual(prev_b.status_code, 200, prev_b.text)
                    add_b = client.post(
                        "/api/monitors",
                        json={"preview_token": prev_b.json()["preview_token"]},
                        headers=hdr,
                    )
                    self.assertEqual(add_b.status_code, 200, add_b.text)

                    # New monitor sync commits rating 9 (comment C1 removed) on generation 4 (> tombstone 3 > stale 2).
                    with closing(w.connect(db_path)) as conn2:
                        new_gen = w.allocate_fetch_generation(conn2, "P42B")
                        self.assertGreater(new_gen, 3)
                        res_new = w.observe(
                            conn2,
                            "P42B",
                            _make_snap("P42B", 9, 1700000009000, include_c=False),
                            lang="zh-CN",
                            fetch_gen=new_gen,
                        )
                        self.assertTrue(res_new["changed"] and res_new["notified"])
                        outbox_after_readd = conn2.execute("SELECT count(*) FROM outbox").fetchone()[0]

                    # Now unblock the old pre-removal /check (gen=2): MUST NOT regress score 9 or add alerts!
                    b_release.set()
                    t_b.join(timeout=5.0)
                    self.assertEqual(b_resp["resp"].status_code, 200, b_resp["resp"].text)
                    self.assertEqual(b_resp["resp"].json()["sync"]["changed"], False)
                    self.assertEqual(b_resp["resp"].json()["sync"]["notified"], False)

            with closing(w.connect(db_path)) as db:
                snap_b = w.load_snapshot(db, "P42B")
                self.assertEqual(snap_b["P42B_R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertEqual(snap_b["P42B_R1"]["tmdate"], 1700000009000)
                self.assertNotIn("P42B_C1", snap_b)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], outbox_after_readd)

    def test_r4_p1_3_immutable_boot_session_uuid_and_none_boot_id_protect_active_lease(self):
        """R4-P1-3: macOS uses immutable kern.bootsessionuuid; unavailable boot_id returns None (never per-PID) and preserves active lease."""
        # 1) On macOS, verify get_system_boot_id() returns kern.bootsessionuuid across two independent subprocesses.
        if sys.platform == "darwin":
            expected_uuid = subprocess.run(
                ["sysctl", "-n", "kern.bootsessionuuid"],
                capture_output=True,
                text=True,
                timeout=3,
                check=True,
            ).stdout.strip()
            pc._BOOT_ID_CACHE = None
            got = pc.get_system_boot_id()
            self.assertEqual(got, expected_uuid)
            self.assertFalse(got.startswith("darwin-"))
            self.assertFalse(got.startswith("fallback-"))

            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "backend")
            p1 = subprocess.run(
                [sys.executable, "-c", "from app import platform_compat as pc; print(pc.get_system_boot_id())"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.strip()
            p2 = subprocess.run(
                [sys.executable, "-c", "from app import platform_compat as pc; print(pc.get_system_boot_id())"],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.strip()
            self.assertEqual(p1, expected_uuid)
            self.assertEqual(p2, expected_uuid)

        # 2) When system boot ID is unavailable, get_system_boot_id() returns None (never per-PID fallback!).
        orig_cache = pc._BOOT_ID_CACHE
        try:
            pc._BOOT_ID_CACHE = None
            with patch.object(pc, "_read_macos_boot_session_uuid", return_value=None), patch.object(
                pc.sys, "platform", "darwin"
            ):
                self.assertIsNone(pc.get_system_boot_id())
        finally:
            pc._BOOT_ID_CACHE = orig_cache

        # 3) With boot_id=None, wall-clock jump 1000 -> 1121 MUST NOT let Worker B steal active Worker A's monotonic lease.
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_none_boot.sqlite3")
            with closing(w.connect(db_path)) as db, db:
                db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("none-boot-card",))

            wall_clock = {"now": 1000.0}
            a_in_flight = threading.Event()
            b_done = threading.Event()
            deliveries = []
            lock = threading.Lock()
            errors = []

            def worker_a():
                conn_a = w.connect(db_path)
                try:
                    def slow_sender(body):
                        a_in_flight.set()
                        self.assertTrue(b_done.wait(timeout=5.0))
                        with lock:
                            deliveries.append(("A", body))

                    w.deliver(conn_a, slow_sender)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    conn_a.close()

            def worker_b():
                conn_b = w.connect(db_path)
                try:
                    self.assertTrue(a_in_flight.wait(timeout=5.0))
                    wall_clock["now"] = 1121.0

                    def second_sender(body):
                        with lock:
                            deliveries.append(("B", body))

                    w.deliver(conn_b, second_sender)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)
                finally:
                    b_done.set()
                    conn_b.close()

            with (
                patch.object(w, "get_system_boot_id", return_value=None),
                patch.object(w.time, "time", side_effect=lambda: wall_clock["now"]),
                patch.object(w.stop, "wait"),
            ):
                ta = threading.Thread(target=worker_a)
                tb = threading.Thread(target=worker_b)
                ta.start()
                tb.start()
                ta.join(timeout=10.0)
                tb.join(timeout=10.0)

            self.assertEqual(errors, [])
            self.assertEqual(deliveries, [("A", "none-boot-card")])
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r5_p1_1_windows_legacy_v013_v014_peb_env_ownership_and_fail_closed_defer(self):
        """R5-P1-1: Legacy Windows v0.1.3/v0.1.4 workers prove STATE_DB via PEB env; unreadable env fails closed AND defers startup."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"
        foreign_dir = r"C:\Users\alice\AppData\Roaming\OtherInstance"
        foreign_db = foreign_dir + r"\monitor.sqlite3"

        # 1) UTF-16LE Windows PEB environment block parser extracts STATE_DB & MONITOR_SETTINGS_DIR case-insensitively.
        raw_env_bytes = (
            f"Path=C:\\Windows\\System32\x00"
            f"State_Db={win_db}\x00"
            f"MONITOR_SETTINGS_DIR={win_dir}\x00\x00"
        ).encode("utf-16-le")
        parsed_env = pc._parse_windows_env_block_utf16(raw_env_bytes)
        self.assertEqual(parsed_env, {"STATE_DB": win_db, "MONITOR_SETTINGS_DIR": win_dir})

        # 2) Three legacy v0.1.3/v0.1.4 Windows orphans (bare `--subcommand worker`, NO --state-db, NO worker.owner.json):
        #    - 7001: PEB env proves same DB -> terminated cleanly.
        #    - 7002: PEB env proves foreign DB -> untouched and NOT blocking.
        #    - 7003: PEB env unreadable (None) -> fail-closed (NO TerminateProcess), MUST be retained in still_alive_pids!
        ft_7001 = 134103620967890000
        ft_7002 = 134103620968890000
        ft_7003 = 134103620969890000
        raw_cim = json.dumps([
            {
                "ProcessId": 7001,
                "ParentProcessId": 9901,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": ft_7001,
            },
            {
                "ProcessId": 7002,
                "ParentProcessId": 9902,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496889)/",
                "CreationFileTime": ft_7002,
            },
            {
                "ProcessId": 7003,
                "ParentProcessId": 9903,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496989)/",
                "CreationFileTime": ft_7003,
            },
        ])
        entries = pc._parse_windows_cim_processes(raw_cim)

        handle_to_pid = {101: 7001, 102: 7002, 103: 7003}
        pid_to_handle = {v: k for k, v in handle_to_pid.items()}
        handle_ticks = {101: str(ft_7001 + 500), 102: str(ft_7002 + 500), 103: str(ft_7003 + 500)}
        peb_envs = {
            7001: {"STATE_DB": win_db, "MONITOR_SETTINGS_DIR": win_dir},
            7002: {"STATE_DB": foreign_db, "MONITOR_SETTINGS_DIR": foreign_dir},
            7003: None,
        }
        terminated_handles = []
        alive_pids = {7001, 7002, 7003}

        class FakeKernel32:
            def OpenProcess(self, access, inherit, pid):
                return pid_to_handle.get(int(pid), 0)

            def TerminateProcess(self, handle, code):
                terminated_handles.append(handle)
                alive_pids.discard(handle_to_pid[handle])
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(FakeKernel32(), object, object)),
            patch.object(pc, "_windows_handle_creation_time", side_effect=lambda k32, ft, h: handle_ticks.get(h)),
            patch.object(pc, "_read_windows_process_env", side_effect=lambda pid, **kw: peb_envs.get(pid)),
            patch.object(pc, "is_process_alive", side_effect=lambda pid, **kw: int(pid) in alive_pids),
        ):
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )

        self.assertEqual(terminated_handles, [101])
        self.assertEqual(res.terminated_pids, [7001])
        self.assertEqual(res.still_alive_pids, [7003])
        self.assertEqual(res.still_alive_tokens, {7003: str(ft_7003)})

        # 3) Supervisor.start() MUST defer spawning a competing worker while unreadable-env Windows orphan 7003 survives.
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P1"], "accounts": {}}
                store.save()
            sup = Supervisor(store)
            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-123"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch("app.monitor_web.cleanup_legacy_orphan_workers", return_value=res),
                patch("app.monitor_web.process_start_time", return_value="1700000000.000001"),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertEqual(sup._pending_orphan_survivors, {7003: str(ft_7003)})

    def test_r5_p1_2_missing_creation_time_1s_pid_reuse_and_posix_argv_env_conflict(self):
        """R5-P1-2: Missing creation token never terminates; 1s Windows PID reuse is rejected; POSIX explicit --state-db overrides env."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"

        # 1) Windows CreationDate=null + matching --state-db: NEVER calls OpenProcess/TerminateProcess, retains survivor!
        raw_null = json.dumps([
            {
                "ProcessId": 8101,
                "ParentProcessId": 9901,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": None,
                "CreationFileTime": None,
            }
        ])
        entries_null = pc._parse_windows_cim_processes(raw_null)
        self.assertEqual(len(entries_null), 1)
        self.assertIsNone(entries_null[0]["start_time"])

        calls_null = []

        class GuardKernel32:
            def OpenProcess(self, *args):
                calls_null.append(("OpenProcess", args))
                return 201

            def TerminateProcess(self, *args):
                calls_null.append(("TerminateProcess", args))
                return 1

            def WaitForSingleObject(self, *args):
                return 0

            def CloseHandle(self, *args):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_null),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(GuardKernel32(), object, object)),
            patch.object(pc, "is_process_alive", side_effect=lambda pid, **kw: int(pid) == 8101),
        ):
            res_null = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(calls_null, [])
        self.assertEqual(res_null.terminated_pids, [])
        self.assertEqual(res_null.still_alive_pids, [8101])

        # 2) Windows handle GetProcessTimes 1.0s (+10,000,000 ticks) after CIM CreationFileTime -> PID reuse rejected!
        ft_8102 = 134103620967890000
        raw_reuse = json.dumps([
            {
                "ProcessId": 8102,
                "ParentProcessId": 9902,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": ft_8102,
            }
        ])
        entries_reuse = pc._parse_windows_cim_processes(raw_reuse)
        terminated_reuse = []

        class ReuseKernel32:
            def OpenProcess(self, access, inherit, pid):
                return 202

            def TerminateProcess(self, handle, code):
                terminated_reuse.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_reuse),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(ReuseKernel32(), object, object)),
            patch.object(pc, "_windows_handle_creation_time", return_value=str(ft_8102 + 10_000_000)),
            patch.object(pc, "is_process_alive", side_effect=lambda pid, **kw: int(pid) == 8102),
        ):
            res_reuse = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_reuse, [])
        self.assertEqual(res_reuse.terminated_pids, [])
        self.assertEqual(res_reuse.still_alive_pids, [])

        # 3) POSIX argv/env conflict: env says DB A, explicit --state-db says DB B -> NEVER matches A, matches B!
        posix_exe = "/Applications/OpenReview Tracker.app/Contents/MacOS/openreview-tracker-server"
        entry_conflict = {
            "pid": 8201,
            "ppid": 1,
            "start_time": "1700000000.555555",
            "exe_path": posix_exe,
            "argv": [posix_exe, "--subcommand", "worker", "--state-db", "/data/b/monitor.sqlite3"],
            "env": {"MONITOR_SETTINGS_DIR": "/data/a", "STATE_DB": "/data/a/monitor.sqlite3"},
        }
        matched_a = pc.find_legacy_orphan_worker_pids(
            [entry_conflict],
            current_pid=9999,
            target_data_dir="/data/a",
            target_state_db="/data/a/monitor.sqlite3",
            expected_exe=posix_exe,
            platform_name="darwin",
        )
        matched_b = pc.find_legacy_orphan_worker_pids(
            [entry_conflict],
            current_pid=9999,
            target_data_dir="/data/b",
            target_state_db="/data/b/monitor.sqlite3",
            expected_exe=posix_exe,
            platform_name="darwin",
        )
        self.assertEqual(matched_a, [])
        self.assertEqual(matched_b, [8201])

        # 4) POSIX missing start_time -> never signals, returns still_alive while process lives.
        kills = []
        with (
            patch.object(pc.os, "kill", side_effect=lambda p, s: kills.append((p, s))),
            patch.object(pc, "is_process_alive", return_value=True),
        ):
            outcome = pc._attempt_posix_orphan_termination(
                {"pid": 8202, "start_time": None},
                target_data_dir="/data/a",
                target_state_db="/data/a/monitor.sqlite3",
                exclude_pids=(),
                expected_exe=posix_exe,
                wait_timeout=0.1,
                kill_wait_timeout=0.1,
            )
        self.assertEqual(outcome, "still_alive")
        self.assertEqual(kills, [])

    def test_r5_p1_3_check_binds_fetch_gen_at_acceptance_and_blocks_post_delete_failover_and_progress(self):
        """R5-P1-3 + P2: /check binds fetch_gen before subprocess starts; post-delete 403 failover and progress_cache stay blocked."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int, tmdate_ms: int):
                return {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Bound Gen Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": tmdate_ms,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_R5"],
                        "content": {"rating": {"value": f"{score}: score {score}"}, "summary": {"value": f"v{score}"}},
                    },
                }

            with closing(w.connect(db_path)) as db:
                for p in ("P53A", "P53B", "P53C"):
                    g = w.allocate_fetch_generation(db, p)
                    w.observe(db, p, _make_snap(p, 8, 1700000008000), silent=True, fetch_gen=g)

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P53A", "P53B", "P53C"],
                    "paper_accounts": {"P53A": None, "P53B": None, "P53C": "acct1"},
                    "paper_metadata": {
                        "P53A": {"title": "Bound Gen Paper P53A", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                        "P53B": {"title": "Bound Gen Paper P53B", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                        "P53C": {"title": "Bound Gen Paper P53C", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                    },
                    "accounts": {
                        "acct1": {"label": "Primary Acct", "username": "u1@example.com", "password": "pw1"},
                        "acct2": {"label": "Backup Acct", "username": "u2@example.com", "password": "pw2"},
                    },
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            # --- Sub-scenario 1A: /check passes validation and pauses BEFORE subprocess/check_paper_once starts -> purge (no re-add) ---
            p53a_entered = threading.Event()
            p53a_release = threading.Event()
            p53a_resp = {}
            p53a_env_gen = {}

            def _delayed_sync_p53a(pid, env, *, silent=False):
                # Pauses BEFORE check_paper_once even opens the DB!
                p53a_env_gen["gen"] = int(env["MONITOR_FETCH_GEN"])
                p53a_entered.set()
                self.assertTrue(p53a_release.wait(timeout=5.0))
                with closing(w.connect(db_path)) as conn:
                    with patch.object(
                        w,
                        "fetch_snapshot",
                        return_value=(_make_snap(pid, 8, 1700000008000), None, None),
                    ):
                        return w.check_paper_once(
                            conn,
                            pid,
                            silent=silent,
                            refresh_calendar=False,
                            fetch_gen=p53a_env_gen["gen"],
                        )

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.sync_single_paper", side_effect=_delayed_sync_p53a),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    t = threading.Thread(
                        target=lambda: p53a_resp.__setitem__(
                            "resp", client.post("/api/monitors/P53A/check", json={}, headers=hdr)
                        )
                    )
                    t.start()
                    self.assertTrue(p53a_entered.wait(timeout=5.0))
                    self.assertEqual(p53a_env_gen["gen"], 2)

                    rm = client.post("/api/monitors/P53A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 200, rm.text)

                    p53a_release.set()
                    t.join(timeout=5.0)
                    self.assertEqual(p53a_resp["resp"].status_code, 404)

            with closing(w.connect(db_path)) as db:
                self.assertIsNone(db.execute("SELECT body FROM snapshots WHERE paper='P53A'").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM score_history WHERE paper='P53A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM checks WHERE paper='P53A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM check_errors WHERE paper='P53A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE key='P53A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                self.assertEqual(
                    db.execute("SELECT next_fetch_gen, committed_fetch_gen FROM paper_sync_meta WHERE paper='P53A'").fetchone(),
                    (3, 3),
                )

            # --- Sub-scenario 1B: /check pauses BEFORE subprocess starts -> purge + re-add score 9 -> resume -> 0 overwrite ---
            p53b_entered = threading.Event()
            p53b_release = threading.Event()
            p53b_resp = {}

            def _delayed_sync_p53b(pid, env, *, silent=False):
                bound_gen = int(env["MONITOR_FETCH_GEN"])
                p53b_entered.set()
                self.assertTrue(p53b_release.wait(timeout=5.0))
                with closing(w.connect(db_path)) as conn:
                    with patch.object(
                        w,
                        "fetch_snapshot",
                        return_value=(_make_snap(pid, 8, 1700000008000), None, None),
                    ):
                        return w.check_paper_once(
                            conn,
                            pid,
                            silent=silent,
                            refresh_calendar=False,
                            fetch_gen=bound_gen,
                        )

            readd_b = {
                "id": "P53B",
                "title": "Bound Gen Paper P53B",
                "venue": "ICLR 2026",
                "venue_id": "ICLR.cc/2026/Conference",
                "visible_notes": 2,
                "access": "public",
            }
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.sync_single_paper", side_effect=_delayed_sync_p53b),
                patch("app.monitor_web.detect_paper", return_value=readd_b),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    t = threading.Thread(
                        target=lambda: p53b_resp.__setitem__(
                            "resp", client.post("/api/monitors/P53B/check", json={}, headers=hdr)
                        )
                    )
                    t.start()
                    self.assertTrue(p53b_entered.wait(timeout=5.0))

                    self.assertEqual(
                        client.post("/api/monitors/P53B/remove", json={"purge_snapshot": True}, headers=hdr).status_code,
                        200,
                    )
                    prev = client.post("/api/monitors/preview", json={"url": "P53B"}, headers=hdr)
                    self.assertEqual(prev.status_code, 200)
                    self.assertEqual(
                        client.post("/api/monitors", json={"preview_token": prev.json()["preview_token"]}, headers=hdr).status_code,
                        200,
                    )
                    with closing(w.connect(db_path)) as conn2:
                        gen_new = w.allocate_fetch_generation(conn2, "P53B")
                        self.assertEqual(gen_new, 4)
                        w.observe(conn2, "P53B", _make_snap("P53B", 9, 1700000009000), silent=True, fetch_gen=gen_new)

                    p53b_release.set()
                    t.join(timeout=5.0)
                    self.assertEqual(p53b_resp["resp"].status_code, 200)
                    self.assertFalse(p53b_resp["resp"].json()["sync"]["changed"])
                    self.assertFalse(p53b_resp["resp"].json()["sync"]["notified"])

            with closing(w.connect(db_path)) as db:
                snap_b = w.load_snapshot(db, "P53B")
                self.assertEqual(snap_b["P53B_R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

            # --- Sub-scenario 2: Stale gen=2 blocks INSIDE primary fetch_snapshot -> purge+readd(score 9, gen=4) -> 403 triggers failover -> blocked! ---
            c_in_primary = threading.Event()
            c_release_primary = threading.Event()
            failover_fetch_calls = []
            c_result = {}

            def _blocking_primary_403(pid, with_context=False, credentials=None, allow_login=True, **kw):
                username = credentials[0] if isinstance(credentials, tuple) and credentials else ""
                if username == "u2@example.com":
                    failover_fetch_calls.append(username)
                    snap = _make_snap(pid, 8, 1700000008000)
                    return (snap, None, snap[pid]) if with_context else snap
                c_in_primary.set()
                self.assertTrue(c_release_primary.wait(timeout=5.0))
                raise RequestFailure("permission", "/notes", 403)

            with (
                patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir, "STATE_DB": db_path}, clear=False),
                patch.object(w, "fetch_snapshot", side_effect=_blocking_primary_403),
            ):
                with closing(w.connect(db_path)) as conn_alloc:
                    stale_gen = w.allocate_fetch_generation(conn_alloc, "P53C")
                    self.assertEqual(stale_gen, 2)

                def _run_stale_check():
                    with closing(w.connect(db_path)) as conn_stale:
                        c_result["res"] = w.check_paper_once(
                            conn_stale,
                            "P53C",
                            silent=False,
                            refresh_calendar=True,
                            fetch_gen=stale_gen,
                        )

                t_c = threading.Thread(target=_run_stale_check)
                t_c.start()
                self.assertTrue(c_in_primary.wait(timeout=5.0))

                # While old gen=2 is blocked inside primary fetch_snapshot: purge P53C (tombstone -> 3, active=0),
                # re-add bound to acct1 (activate_paper_lifecycle -> active=1, lifecycle_id=3), and commit score 9 (gen=4).
                with closing(w.connect(db_path)) as conn_live:
                    w.finalize_paper_delete(conn_live, "P53C", purge_snapshot=True)
                    new_lc = w.activate_paper_lifecycle(conn_live, "P53C")
                    self.assertEqual(new_lc, 3)
                    gen_4 = w.allocate_fetch_generation(conn_live, "P53C", expected_lifecycle_id=new_lc)
                    self.assertEqual(gen_4, 4)
                    w.observe(
                        conn_live,
                        "P53C",
                        _make_snap("P53C", 9, 1700000009000),
                        silent=True,
                        fetch_gen=gen_4,
                        expected_lifecycle_id=new_lc,
                    )

                # Unblock primary fetch -> raises real 403 -> triggers attempt_account_failover with SAME stale_gen=2!
                c_release_primary.set()
                t_c.join(timeout=5.0)
                self.assertFalse(c_result["res"]["changed"])
                self.assertFalse(c_result["res"]["notified"])

                # Also directly verify stale refresh_progress with a REAL stub client writes 0 paper/venue rows!
                class _StubRoot:
                    domain = "ICLR.cc/2026/Conference"

                    def __init__(self, payload):
                        self._payload = payload

                    def to_json(self):
                        return dict(self._payload)

                class _StubClient:
                    def get_all_invitations(self, replyForum=None):
                        return [{
                            "id": "ICLR.cc/2026/Conference/Submission1/-/Official_Review",
                            "cdate": 1700000000000,
                            "duedate": 1701000000000,
                        }]

                    def get_invitations(self, prefix=None, limit=1000):
                        return []

                with (
                    closing(w.connect(db_path)) as conn_stale,
                    patch.object(
                        cs,
                        "automatic_schedule",
                        return_value={"venue_id": "ICLR.cc/2026/Conference", "events": [], "method": "automatic"},
                    ),
                ):
                    fake_root = _StubRoot(_make_snap("P53C", 8, 1700000008000)["P53C"])
                    pp.refresh_progress(
                        conn_stale,
                        "P53C",
                        _StubClient(),
                        fake_root,
                        now=time.time(),
                        fetch_gen=stale_gen,
                    )

            # Verify backup account was NEVER probed, settings.enc STILL maps P53C -> acct1, gen stayed (4, 4),
            # score 9 intact, 0 progress_cache pollution (paper OR venue!), 0 outbox alerts!
            self.assertEqual(failover_fetch_calls, [])
            reloaded = Store(app_dir)
            self.assertEqual(reloaded.data["config"]["paper_accounts"].get("P53C"), "acct1")
            self.assertNotIn("P53C", reloaded.data["config"].get("paper_failovers", {}))
            with closing(w.connect(db_path)) as db:
                self.assertEqual(
                    db.execute("SELECT next_fetch_gen, committed_fetch_gen FROM paper_sync_meta WHERE paper='P53C'").fetchone(),
                    (4, 4),
                )
                snap_c = w.load_snapshot(db, "P53C")
                self.assertEqual(snap_c["P53C_R1"]["content"]["rating"]["value"], "9: score 9")
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE key='P53C'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE kind='venue'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM check_errors WHERE paper='P53C'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r6_p1_1_windows_cim_timeout_parent_pid_reuse_and_other_db_unblock(self):
        """R6-P1-1: Windows first-scan CIM timeout defers launch; parent PID reuse is detected via CreationDate; proven other-DB unblocks."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"
        foreign_db = r"C:\Users\alice\AppData\Roaming\OtherInstance\monitor.sqlite3"

        # --- Subtest A: First-scan CIM timeout (4s) returns scan_incomplete=True -> Supervisor defers launch (0 spawns) ---
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P61"], "accounts": {}}
                store.save()
            sup = Supervisor(store)

            cim_calls = {"n": 0}

            def _cim_timeout_then_ok(cmd, **kw):
                cim_calls["n"] += 1
                if cim_calls["n"] == 1:
                    raise subprocess.TimeoutExpired(cmd, 4)
                return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true, "processes": []}', stderr="")

            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-61"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", win_exe),
                patch.object(pc.sys, "platform", "win32"),
                patch.object(pc.subprocess, "run", side_effect=_cim_timeout_then_ok),
                patch("app.monitor_web.process_start_time", return_value="134103620967890000"),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                # Round 1: CIM times out on very first scan (still_alive_pids is empty!) -> MUST defer!
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertTrue(sup._deferred_for_legacy_orphan)
                self.assertTrue(any("扫描未完成" in line for line in sup.logs))

                # Round 2: CIM succeeds with clean empty result -> unblocks and launches worker!
                fake_proc = popen_mock.return_value
                fake_proc.stdout = iter([])
                fake_proc.poll.return_value = None
                self.assertTrue(sup.start())
                popen_mock.assert_called_once()
                self.assertFalse(sup._deferred_for_legacy_orphan)

        # --- Subtest B: Windows parent PID reuse detected via CreationDate/CreationFileTime in BOTH filters ---
        t_child = 134103620967890000
        raw_reuse_parent = json.dumps([
            # Worker 7101 whose original parent exited; Windows reused PID 9101 5s LATER (null exe/cmdline like system proc)
            {
                "ProcessId": 7101,
                "ParentProcessId": 9101,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
            {
                "ProcessId": 9101,
                "ParentProcessId": 4,
                "ExecutablePath": None,
                "CommandLine": None,
                "CreationDate": "/Date(1797424501789)/",
                "CreationFileTime": t_child + 50_000_000,
            },
            # Worker 7102 whose genuine parent 9102 started 5s EARLIER -> NOT an orphan!
            {
                "ProcessId": 7102,
                "ParentProcessId": 9102,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
            {
                "ProcessId": 9102,
                "ParentProcessId": 4,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --desktop-mode',
                "CreationDate": "/Date(1797424491789)/",
                "CreationFileTime": t_child - 50_000_000,
            },
        ])
        parsed_parent_reuse = pc._parse_windows_cim_processes(raw_reuse_parent)
        self.assertEqual([e["pid"] for e in parsed_parent_reuse], [7101, 9101, 7102, 9102])

        # Structural filter MUST include 7101 (reused parent) and EXCLUDE 7102 (genuine older parent).
        structural = pc._find_structural_windows_orphan_candidates(
            parsed_parent_reuse,
            current_pid=9999,
            expected_exe=win_exe,
            pid_alive_fn=lambda p: p in {7101, 9101, 7102, 9102},
        )
        self.assertEqual([e["pid"] for e in structural], [7101])

        # Full cleanup MUST open 7101, verify CreationFileTime, read same-DB PEB, and terminate 7101 (never 7102).
        alive_b = {7101, 9101, 7102, 9102}
        terminated_b = []

        class _Kernel32B:
            def OpenProcess(self, access, inherit, pid):
                return 301 if int(pid) == 7101 else 0

            def TerminateProcess(self, handle, code):
                terminated_b.append(handle)
                alive_b.discard(7101)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=parsed_parent_reuse),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_Kernel32B(), object, object)),
            patch.object(pc, "_windows_handle_creation_time", return_value=str(t_child + 100)),
            patch.object(pc, "_read_windows_process_env", return_value={"STATE_DB": win_db}),
            patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: int(p) in alive_b),
        ):
            res_b = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_b, [301])
        self.assertEqual(res_b.terminated_pids, [7101])
        self.assertEqual(res_b.still_alive_pids, [])

        # --- Subtest C: Survivor blocked in Round 1 (PEB unreadable) -> proven foreign DB in Round 2 -> unblocks! ---
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P61C"], "accounts": {}}
                store.save()
            sup = Supervisor(store)

            t_7103 = 134103620969890000
            entries_c = pc._parse_windows_cim_processes(json.dumps([{
                "ProcessId": 7103,
                "ParentProcessId": 9903,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496989)/",
                "CreationFileTime": t_7103,
            }]))
            peb_rounds = iter([None, {"STATE_DB": foreign_db}])
            terminated_c = []

            class _Kernel32C:
                def OpenProcess(self, access, inherit, pid):
                    return 401 if int(pid) == 7103 else 0

                def TerminateProcess(self, handle, code):
                    terminated_c.append(handle)
                    return 1

                def WaitForSingleObject(self, handle, timeout_ms):
                    return 0

                def CloseHandle(self, handle):
                    return 1

            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-61c"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", win_exe),
                patch.object(pc.sys, "platform", "win32"),
                patch.object(pc, "_list_process_entries", return_value=entries_c),
                patch.object(pc, "read_worker_owner_record", return_value=None),
                patch.object(pc, "_get_win32_kernel32", return_value=(_Kernel32C(), object, object)),
                patch.object(pc, "_windows_handle_creation_time", return_value=str(t_7103)),
                patch.object(pc, "_read_windows_process_env", side_effect=lambda *a, **kw: next(peb_rounds)),
                patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: int(p) == 7103),
                patch("app.monitor_web.is_process_alive", side_effect=lambda p, **kw: int(p) == 7103),
                patch("app.monitor_web.process_start_time", return_value=str(t_7103)),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                # Round 1: PEB unreadable -> fail-closed defer, 7103 recorded in _pending_orphan_survivors.
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertEqual(sup._pending_orphan_survivors, {7103: str(t_7103)})

                # Round 2: 7103 STILL alive, PEB proves foreign DB -> proven_other_db_pids unblocks immediately!
                fake_proc = popen_mock.return_value
                fake_proc.stdout = iter([])
                fake_proc.poll.return_value = None
                self.assertTrue(sup.start())
                self.assertEqual(terminated_c, [])
                self.assertEqual(sup._pending_orphan_survivors, {})
                popen_mock.assert_called_once()

    def test_r6_p1_2_windows_peb_settings_dir_only_and_truncated_buffer_fail_closed(self):
        """R6-P1-2: Windows PEB with ONLY MONITOR_SETTINGS_DIR or truncated STATE_DB NEVER terminates and stays deferred."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"

        # 1) Truncated UTF-16LE PEB buffer without trailing NUL MUST drop incomplete trailing STATE_DB entry!
        trunc_only_state = f"Path=C:\\Windows\x00STATE_DB={win_db}".encode("utf-16-le")
        self.assertEqual(pc._parse_windows_env_block_utf16(trunc_only_state), {})

        # Complete MONITOR_SETTINGS_DIR followed by truncated STATE_DB -> STATE_DB dropped, only MONITOR_SETTINGS_DIR left.
        trunc_after_dir = (
            f"MONITOR_SETTINGS_DIR={win_dir}\x00STATE_DB={win_db}"
        ).encode("utf-16-le")
        parsed_trunc = pc._parse_windows_env_block_utf16(trunc_after_dir)
        self.assertEqual(parsed_trunc, {"MONITOR_SETTINGS_DIR": win_dir})
        self.assertNotIn("STATE_DB", parsed_trunc)

        # 2) Real cleanup on two Windows orphans:
        #    - 7201: PEB has ONLY complete MONITOR_SETTINGS_DIR (no STATE_DB) -> MUST NOT terminate, stays in still_alive_pids!
        #    - 7202: PEB was truncated mid-STATE_DB (parsed via _parse_windows_env_block_utf16) -> MUST NOT terminate, stays in still_alive_pids!
        ft_7201 = 134103620967890000
        ft_7202 = 134103620968890000
        entries = pc._parse_windows_cim_processes(json.dumps([
            {
                "ProcessId": 7201,
                "ParentProcessId": 9901,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": ft_7201,
            },
            {
                "ProcessId": 7202,
                "ParentProcessId": 9902,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker',
                "CreationDate": "/Date(1797424496889)/",
                "CreationFileTime": ft_7202,
            },
        ]))
        raw_settings_only = f"MONITOR_SETTINGS_DIR={win_dir}\x00\x00".encode("utf-16-le")
        peb_by_pid = {
            7201: pc._parse_windows_env_block_utf16(raw_settings_only),
            7202: pc._parse_windows_env_block_utf16(trunc_after_dir),
        }
        terminated = []

        class _GuardKernel32:
            def OpenProcess(self, access, inherit, pid):
                return 501 if int(pid) == 7201 else 502

            def TerminateProcess(self, handle, code):
                terminated.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_GuardKernel32(), object, object)),
            patch.object(
                pc,
                "_windows_handle_creation_time",
                side_effect=lambda k32, ft, h: str(ft_7201 if h == 501 else ft_7202),
            ),
            patch.object(pc, "_read_windows_process_env", side_effect=lambda pid, **kw: peb_by_pid[pid]),
            patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: int(p) in {7201, 7202}),
        ):
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )

        self.assertEqual(terminated, [])
        self.assertEqual(res.terminated_pids, [])
        self.assertEqual(res.proven_other_db_pids, {})
        self.assertEqual(res.still_alive_pids, [7201, 7202])

        # Also verify find_legacy_orphan_worker_entries itself rejects MONITOR_SETTINGS_DIR-only on win32!
        self.assertEqual(
            pc.find_legacy_orphan_worker_pids(
                [{**entries[0], "env": {"MONITOR_SETTINGS_DIR": win_dir}}],
                current_pid=9999,
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
                platform_name="win32",
                pid_alive_fn=lambda p: False,
            ),
            [],
        )

    @unittest.skipUnless(os.name == "posix", "POSIX real subprocess SIGTERM lifecycle test")
    def test_r6_p1_3_scheduled_worker_sigterm_before_alloc_and_lifecycle_mismatch_cannot_resurrect(self):
        """R6-P1-3: Real feishu_worker.main() paused before allocate_fetch_generation + FastAPI delete + SIGTERM writes 0 rows."""
        repo_backend = str(Path(__file__).resolve().parent.parent / "backend")
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            ready_file = Path(app_dir) / "worker.ready"
            release_file = Path(app_dir) / "worker.release"

            # Seed P63 and P63B as active papers with lifecycle_id=1.
            with closing(w.connect(db_path)) as db:
                self.assertEqual(w.activate_paper_lifecycle(db, "P63"), 1)
                self.assertEqual(w.activate_paper_lifecycle(db, "P63B"), 1)

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P63", "P63B"],
                    "paper_accounts": {"P63": None, "P63B": None},
                    "paper_metadata": {
                        "P63": {"title": "Resurrection Guard P63", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                        "P63B": {"title": "Resurrection Guard P63B", "venue": "ICLR 2026", "venue_id": "ICLR.cc/2026/Conference"},
                    },
                    "accounts": {},
                }
                store.save()

            # Spawn a REAL POSIX subprocess running real app.feishu_worker.main() paused right BEFORE
            # allocate_fetch_generation() (after passing the loop stop check!).
            child_code = f"""
import json, os, sys, time
from pathlib import Path
from app import feishu_worker as w

ready = Path({str(ready_file)!r})
release = Path({str(release_file)!r})
orig_alloc = w.allocate_fetch_generation

def pausing_alloc(db, pid, *args, **kwargs):
    if pid == "P63" and not ready.exists():
        ready.write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    return orig_alloc(db, pid, *args, **kwargs)

def fake_fetch(pid, with_context=False, **kw):
    snap = {{
        pid: {{"id": pid, "content": {{"title": {{"value": "Should Never Save"}}, "venue": {{"value": "ICLR 2026"}}}}}},
        pid + "_R1": {{
            "id": pid + "_R1", "replyto": pid, "tcdate": 1700000001000, "tmdate": 1700000008000,
            "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
            "signatures": ["ICLR.cc/2026/Conference/Reviewer_Z"],
            "content": {{"rating": {{"value": "8: score 8"}}, "summary": {{"value": "zombie"}}}},
        }},
    }}
    return (snap, None, None) if with_context else snap

w.allocate_fetch_generation = pausing_alloc
w.fetch_snapshot = fake_fetch
w.deliver = lambda *a, **kw: 0
sys.argv = ["app.feishu_worker", "--state-db", {db_path!r}]
w.main()
"""
            env = os.environ.copy()
            env.update({
                "PYTHONPATH": repo_backend,
                "PAPER_IDS": "P63",
                "PAPER_LIFECYCLE_MAP": json.dumps({"P63": 1}),
                "STATE_DB": db_path,
                "MONITOR_SETTINGS_DIR": app_dir,
                "POLL_INTERVAL_SECONDS": "60",
            })
            proc = subprocess.Popen(
                [sys.executable, "-c", child_code],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                deadline = time.monotonic() + 8.0
                while not ready_file.exists() and time.monotonic() < deadline:
                    self.assertIsNone(proc.poll(), "Worker exited prematurely before reaching allocate barrier")
                    time.sleep(0.02)
                self.assertTrue(ready_file.exists(), "Worker did not reach allocate_fetch_generation barrier")

                token = "test-desktop-token-0123456789abcdef"
                hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
                with (
                    patch("app.monitor_web.Supervisor.start"),
                    patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
                ):
                    with TestClient(create_app(app_dir)) as client:
                        # Attach the real subprocess to Supervisor so permanent delete sends real SIGTERM!
                        client.app.state.supervisor.process = proc

                        def _release_soon():
                            time.sleep(0.15)
                            release_file.write_text("go", encoding="utf-8")

                        t_rel = threading.Thread(target=_release_soon)
                        t_rel.start()
                        rm = client.post("/api/monitors/P63/remove", json={"purge_snapshot": True}, headers=hdr)
                        t_rel.join(timeout=5.0)
                        self.assertEqual(rm.status_code, 200, rm.text)

                rc = proc.wait(timeout=8.0)
                self.assertEqual(rc, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

            # Verify ZERO resurrected rows across ALL SQLite tables and active == 0!
            with closing(w.connect(db_path)) as db:
                self.assertIsNone(db.execute("SELECT body FROM snapshots WHERE paper='P63'").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM note_timestamps WHERE paper='P63'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM score_history WHERE paper='P63'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM checks WHERE paper='P63'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM check_errors WHERE paper='P63'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM desktop_events WHERE paper_id='P63'").fetchone()[0], 0)
                meta = db.execute(
                    "SELECT active, lifecycle_id FROM paper_sync_meta WHERE paper='P63'"
                ).fetchone()
                self.assertEqual(meta, (0, 2))

            # --- Part B: Delete -> immediate re-add bumps lifecycle_id (1 -> 2 -> 3); old worker (lifecycle_id=1) blocked even without SIGTERM ---
            with closing(w.connect(db_path)) as db:
                w.finalize_paper_delete(db, "P63B", purge_snapshot=True)
                new_lc = w.activate_paper_lifecycle(db, "P63B")
                self.assertEqual(new_lc, 3)
                # Old worker bound to lifecycle_id=1 MUST be rejected by allocate_fetch_generation AND observe!
                self.assertIsNone(w.allocate_fetch_generation(db, "P63B", expected_lifecycle_id=1))
                new_gen = w.allocate_fetch_generation(db, "P63B", expected_lifecycle_id=3)
                self.assertIsNotNone(new_gen)
                snap_9 = {
                    "P63B": {"id": "P63B", "content": {"title": {"value": "New Life"}, "venue": {"value": "ICLR 2026"}}},
                    "P63B_R1": {
                        "id": "P63B_R1", "replyto": "P63B", "tcdate": 1700000001000, "tmdate": 1700000009000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_1"],
                        "content": {"rating": {"value": "9: score 9"}},
                    },
                }
                w.observe(db, "P63B", snap_9, silent=True, fetch_gen=new_gen, expected_lifecycle_id=3)
                # Even if an old worker held a matching numeric gen, mismatched expected_lifecycle_id=1 MUST be rejected!
                snap_8 = {
                    **snap_9,
                    "P63B_R1": {**snap_9["P63B_R1"], "tmdate": 1700000008000, "content": {"rating": {"value": "8: score 8"}}},
                }
                res_old = w.observe(db, "P63B", snap_8, fetch_gen=new_gen, expected_lifecycle_id=1)
                self.assertFalse(res_old["changed"])
                self.assertFalse(res_old["notified"])
                self.assertEqual(w.load_snapshot(db, "P63B")["P63B_R1"]["content"]["rating"]["value"], "9: score 9")

    def test_r6_p1_4_failover_commit_lock_blocks_interleaved_gen_and_delete_before_os_replace(self):
        """R6-P1-4: Real 403 failover holds SQLite BEGIN IMMEDIATE across os.replace; stale gen or delete before lock aborts."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int, tmdate_ms: int):
                return {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Failover Lock Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": tmdate_ms,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_F1"],
                        "content": {"rating": {"value": f"{score}: score {score}"}},
                    },
                }

            store = Store(app_dir)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P64A", "P64B", "P64C"],
                    "paper_accounts": {"P64A": "acct1", "P64B": "acct1", "P64C": "acct1"},
                    "paper_metadata": {
                        "P64A": {"title": "Paper A"},
                        "P64B": {"title": "Paper B"},
                        "P64C": {"title": "Paper C"},
                    },
                    "accounts": {
                        "acct1": {"label": "Primary", "username": "u1@example.com", "password": "pw1"},
                        "acct2": {"label": "Backup", "username": "u2@example.com", "password": "pw2"},
                    },
                }
                store.save()

            with closing(w.connect(db_path)) as db:
                for p in ("P64A", "P64B", "P64C"):
                    lc = w.activate_paper_lifecycle(db, p)
                    g = w.allocate_fetch_generation(db, p, expected_lifecycle_id=lc)
                    w.observe(db, p, _make_snap(p, 8, 1700000008000), silent=True, fetch_gen=g, expected_lifecycle_id=lc)

            real_403 = RequestFailure("permission", "/notes", 403).as_dict()

            # --- Case 1: Pause right before os.replace -> Connection 2 MUST block on BEGIN IMMEDIATE until os.replace completes ---
            at_replace = threading.Event()
            release_replace = threading.Event()
            conn2_entered = threading.Event()
            conn2_committed = threading.Event()
            orig_replace = ma.os.replace

            def _pausing_replace(src, dst):
                if str(dst).endswith("settings.enc"):
                    at_replace.set()
                    self.assertTrue(release_replace.wait(timeout=5.0))
                return orig_replace(src, dst)

            with closing(w.connect(db_path)) as conn_alloc:
                gen_a = w.allocate_fetch_generation(conn_alloc, "P64A", expected_lifecycle_id=1)
                self.assertEqual(gen_a, 2)
            fo_out = {}

            def _run_failover_a():
                with closing(w.connect(db_path)) as conn1:
                    fo_out["res"] = af.attempt_account_failover(
                        conn1,
                        "P64A",
                        real_403,
                        fetcher=lambda p, creds, allow_login: (_make_snap(p, 8, 1700000008000), None, None),
                        directory=app_dir,
                        fetch_gen=gen_a,
                        lifecycle_id=1,
                    )

            def _run_conn2_higher_gen():
                self.assertTrue(at_replace.wait(timeout=5.0))
                conn2_entered.set()
                with closing(w.connect(db_path)) as conn2:
                    g_new = w.allocate_fetch_generation(conn2, "P64A", expected_lifecycle_id=1)
                    w.observe(conn2, "P64A", _make_snap("P64A", 9, 1700000009000), silent=True, fetch_gen=g_new, expected_lifecycle_id=1)
                conn2_committed.set()

            with patch.object(ma.os, "replace", side_effect=_pausing_replace):
                t1 = threading.Thread(target=_run_failover_a)
                t2 = threading.Thread(target=_run_conn2_higher_gen)
                t1.start()
                t2.start()
                self.assertTrue(conn2_entered.wait(timeout=5.0))
                # Connection 2 MUST NOT commit while Connection 1 holds BEGIN IMMEDIATE across os.replace!
                self.assertFalse(conn2_committed.wait(timeout=0.25))
                release_replace.set()
                t1.join(timeout=5.0)
                t2.join(timeout=5.0)
            self.assertIsNotNone(fo_out["res"])
            self.assertTrue(conn2_committed.is_set())

            # --- Case 2: Connection 2 commits higher fetch_gen + score 9 BEFORE Connection 1 enters commit_lock -> aborts! ---
            probe_done = threading.Event()
            allow_commit = threading.Event()

            def _fetcher_p64b(p, creds, allow_login):
                probe_done.set()
                self.assertTrue(allow_commit.wait(timeout=5.0))
                return (_make_snap(p, 8, 1700000008000), None, None)

            with closing(w.connect(db_path)) as conn_alloc:
                gen_b = w.allocate_fetch_generation(conn_alloc, "P64B", expected_lifecycle_id=1)
                self.assertEqual(gen_b, 2)
            res_b = {}

            def _run_failover_b():
                with closing(w.connect(db_path)) as conn1:
                    res_b["val"] = af.attempt_account_failover(
                        conn1,
                        "P64B",
                        real_403,
                        fetcher=_fetcher_p64b,
                        directory=app_dir,
                        fetch_gen=gen_b,
                        lifecycle_id=1,
                    )

            t_b = threading.Thread(target=_run_failover_b)
            t_b.start()
            self.assertTrue(probe_done.wait(timeout=5.0))

            # Connection 2 allocates higher gen=3 and commits score 9 before Connection 1 enters commit_lock!
            with closing(w.connect(db_path)) as conn2:
                gen_b3 = w.allocate_fetch_generation(conn2, "P64B", expected_lifecycle_id=1)
                self.assertEqual(gen_b3, 3)
                w.observe(conn2, "P64B", _make_snap("P64B", 9, 1700000009000), silent=True, fetch_gen=gen_b3, expected_lifecycle_id=1)

            allow_commit.set()
            t_b.join(timeout=5.0)
            self.assertIsNone(res_b["val"])

            reloaded_b = Store(app_dir)
            self.assertEqual(reloaded_b.data["config"]["paper_accounts"]["P64B"], "acct1")
            self.assertNotIn("P64B", reloaded_b.data["config"].get("paper_failovers", {}))

            # --- Case 3: Connection 2 permanently deletes P64C before Connection 1 enters commit_lock -> aborts! ---
            probe_c_done = threading.Event()
            allow_c_commit = threading.Event()

            def _fetcher_p64c(p, creds, allow_login):
                probe_c_done.set()
                self.assertTrue(allow_c_commit.wait(timeout=5.0))
                return (_make_snap(p, 8, 1700000008000), None, None)

            with closing(w.connect(db_path)) as conn_alloc:
                gen_c = w.allocate_fetch_generation(conn_alloc, "P64C", expected_lifecycle_id=1)
                self.assertEqual(gen_c, 2)
            res_c = {}

            def _run_failover_c():
                with closing(w.connect(db_path)) as conn1:
                    res_c["val"] = af.attempt_account_failover(
                        conn1,
                        "P64C",
                        real_403,
                        fetcher=_fetcher_p64c,
                        directory=app_dir,
                        fetch_gen=gen_c,
                        lifecycle_id=1,
                    )

            t_c = threading.Thread(target=_run_failover_c)
            t_c.start()
            self.assertTrue(probe_c_done.wait(timeout=5.0))

            with closing(w.connect(db_path)) as conn2:
                w.finalize_paper_delete(conn2, "P64C", purge_snapshot=True)

            allow_c_commit.set()
            t_c.join(timeout=5.0)
            self.assertIsNone(res_c["val"])

            reloaded_c = Store(app_dir)
            self.assertEqual(reloaded_c.data["config"]["paper_accounts"]["P64C"], "acct1")
            self.assertNotIn("P64C", reloaded_c.data["config"].get("paper_failovers", {}))

    def test_r6_p1_5_permanent_delete_oserror_preserves_history_and_crash_recovery_reconciles(self):
        """R6-P1-5: os.replace OSError preserves 100% of settings & SQLite history; crash recovery rolls back/forward cleanly."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int):
                return {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Protocol Z Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": 1700000008000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_Z1"],
                        "content": {"rating": {"value": f"{score}: score {score}"}},
                    },
                }

            with closing(w.connect(db_path)) as db:
                for p in ("P65A", "P65B", "P65C"):
                    lc = w.activate_paper_lifecycle(db, p)
                    g = w.allocate_fetch_generation(db, p, expected_lifecycle_id=lc)
                    w.observe(db, p, _make_snap(p, 8), silent=True, fetch_gen=g, expected_lifecycle_id=lc)
                    with db:
                        db.execute("INSERT OR REPLACE INTO checks VALUES (?, ?, 0)", (p, time.time()))

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P65A", "P65B", "P65C"],
                    "paper_accounts": {"P65A": None, "P65B": None, "P65C": None},
                    "paper_metadata": {
                        "P65A": {"title": "Protocol Z Paper P65A"},
                        "P65B": {"title": "Protocol Z Paper P65B"},
                        "P65C": {"title": "Protocol Z Paper P65C"},
                    },
                    "accounts": {},
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            # --- Case 1: Inject OSError at os.replace during FastAPI permanent delete -> HTTP 500, 0 history lost! ---
            orig_replace = ma.os.replace

            def _failing_replace(src, dst):
                if str(dst).endswith("settings.enc"):
                    raise OSError("Simulated ENOSPC on settings.enc replace")
                return orig_replace(src, dst)

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir), raise_server_exceptions=False) as client:
                    with patch.object(ma.os, "replace", side_effect=_failing_replace):
                        rm = client.post("/api/monitors/P65A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 500)
                    # In-memory store MUST also have been rolled back so details still returns 200!
                    det = client.get("/api/monitors/P65A/details", headers=hdr)
                    self.assertEqual(det.status_code, 200, det.text)

            # Re-decrypt settings.enc from disk -> P65A is STILL monitored!
            disk_store = Store(app_dir)
            self.assertIn("P65A", disk_store.data["config"]["papers"])
            with closing(w.connect(db_path)) as db:
                self.assertEqual(w.load_snapshot(db, "P65A")["P65A_R1"]["content"]["rating"]["value"], "8: score 8")
                self.assertGreater(db.execute("SELECT count(*) FROM note_timestamps WHERE paper='P65A'").fetchone()[0], 0)
                self.assertGreater(db.execute("SELECT count(*) FROM score_history WHERE paper='P65A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT active FROM paper_sync_meta WHERE paper='P65A'").fetchone()[0], 1)
                self.assertEqual(db.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P65A'").fetchone()[0], 0)

            # --- Case 2: Crash BEFORE os.replace (pending_paper_deletes row exists, P65B STILL in settings.enc) ---
            with closing(w.connect(db_path)) as db:
                w.mark_pending_paper_delete(db, "P65B", purge_snapshot=True)
                # While delete intent is pending, concurrent allocation & observe MUST be frozen!
                self.assertIsNone(w.allocate_fetch_generation(db, "P65B", expected_lifecycle_id=1))
                frozen_obs = w.observe(db, "P65B", _make_snap("P65B", 9), fetch_gen=1, expected_lifecycle_id=1)
                self.assertFalse(frozen_obs["changed"])

            rec_b = reconcile_pending_deletes(Store(app_dir))
            self.assertEqual(rec_b["rolled_back"], ["P65B"])
            self.assertEqual(rec_b["rolled_forward"], [])
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P65B'").fetchone()[0], 0)
                self.assertEqual(w.load_snapshot(db, "P65B")["P65B_R1"]["content"]["rating"]["value"], "8: score 8")
                self.assertGreater(db.execute("SELECT count(*) FROM note_timestamps WHERE paper='P65B'").fetchone()[0], 0)
                self.assertGreater(db.execute("SELECT count(*) FROM score_history WHERE paper='P65B'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT active FROM paper_sync_meta WHERE paper='P65B'").fetchone()[0], 1)

            # --- Case 3: Crash AFTER os.replace, BEFORE Tx2 (pending_paper_deletes row exists, P65C ABSENT from settings.enc) ---
            with closing(w.connect(db_path)) as db:
                w.mark_pending_paper_delete(db, "P65C", purge_snapshot=True)
            st3 = Store(app_dir)
            with st3.lock:
                st3.data["config"]["papers"] = [p for p in st3.data["config"]["papers"] if p != "P65C"]
                st3.save()

            rec_c = reconcile_pending_deletes(Store(app_dir))
            self.assertEqual(rec_c["rolled_forward"], ["P65C"])
            self.assertEqual(rec_c["rolled_back"], [])
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P65C'").fetchone()[0], 0)
                self.assertIsNone(db.execute("SELECT body FROM snapshots WHERE paper='P65C'").fetchone())
                self.assertEqual(db.execute("SELECT count(*) FROM note_timestamps WHERE paper='P65C'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM score_history WHERE paper='P65C'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM checks WHERE paper='P65C'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT active FROM paper_sync_meta WHERE paper='P65C'").fetchone()[0], 0)

    def test_r6_p2_1_progress_refresh_blocks_both_paper_and_venue_cache_on_concurrent_delete(self):
        """R6-P2-1 + P2-2: Real stub client hitting paper AND venue cache paths writes 0 rows when deleted mid-flight."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "progress_race.sqlite3")
            venue_id = "ICLR.cc/2026/Conference"

            class _RealRoot:
                domain = venue_id

                def __init__(self, pid):
                    self._pid = pid

                def to_json(self):
                    return {
                        "id": self._pid,
                        "content": {"venue": {"value": "ICLR 2026"}, "venueid": {"value": venue_id}},
                    }

            # --- Subtest A: Permanent delete while client.get_all_invitations is blocked -> 0 paper, schema, venue rows ---
            with closing(w.connect(db_path)) as db:
                lc_a = w.activate_paper_lifecycle(db, "P66A")
                gen_a = w.allocate_fetch_generation(db, "P66A", expected_lifecycle_id=lc_a)

            in_paper_fetch = threading.Event()
            release_paper_fetch = threading.Event()
            testcase = self

            class _BlockingPaperClient:
                def get_all_invitations(self, replyForum=None):
                    in_paper_fetch.set()
                    testcase.assertTrue(release_paper_fetch.wait(timeout=5.0))
                    return [{
                        "id": f"{venue_id}/Submission1/-/Official_Review",
                        "cdate": 1700000000000,
                        "duedate": 1701000000000,
                    }]

                def get_invitations(self, prefix=None, limit=1000):
                    return []

            def _run_prog_a():
                with closing(w.connect(db_path)) as conn:
                    pp.refresh_progress(
                        conn,
                        "P66A",
                        _BlockingPaperClient(),
                        _RealRoot("P66A"),
                        now=1700000100.0,
                        fetch_gen=gen_a,
                        lifecycle_id=lc_a,
                    )

            with patch.object(
                cs,
                "automatic_schedule",
                return_value={"venue_id": venue_id, "events": [], "method": "automatic"},
            ):
                ta = threading.Thread(target=_run_prog_a)
                ta.start()
                self.assertTrue(in_paper_fetch.wait(timeout=5.0))
                with closing(w.connect(db_path)) as conn_del:
                    w.finalize_paper_delete(conn_del, "P66A", purge_snapshot=True)
                release_paper_fetch.set()
                ta.join(timeout=5.0)

            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE key='P66A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE kind='venue'").fetchone()[0], 0)

            # --- Subtest B: Permanent delete while conference_schedules.automatic_schedule is blocked -> 0 venue rows! ---
            with closing(w.connect(db_path)) as db:
                lc_b = w.activate_paper_lifecycle(db, "P66B")
                gen_b = w.allocate_fetch_generation(db, "P66B", expected_lifecycle_id=lc_b)

            in_venue_fetch = threading.Event()
            release_venue_fetch = threading.Event()

            class _FastPaperClient:
                def get_all_invitations(self, replyForum=None):
                    return [{
                        "id": f"{venue_id}/Submission2/-/Official_Review",
                        "cdate": 1700000000000,
                        "duedate": 1701000000000,
                    }]

                def get_invitations(self, prefix=None, limit=1000):
                    return []

            def _blocking_auto_schedule(venue, client, source_url=""):
                in_venue_fetch.set()
                self.assertTrue(release_venue_fetch.wait(timeout=5.0))
                return {
                    "venue_id": venue,
                    "events": [{"key": "decision", "label": "Decision", "date": "2026-01-25", "precision": "date"}],
                    "method": "automatic",
                }

            def _run_prog_b():
                with closing(w.connect(db_path)) as conn:
                    pp.refresh_progress(
                        conn,
                        "P66B",
                        _FastPaperClient(),
                        _RealRoot("P66B"),
                        now=1700000200.0,
                        fetch_gen=gen_b,
                        lifecycle_id=lc_b,
                    )

            with patch.object(cs, "automatic_schedule", side_effect=_blocking_auto_schedule):
                tb = threading.Thread(target=_run_prog_b)
                tb.start()
                self.assertTrue(in_venue_fetch.wait(timeout=5.0))
                with closing(w.connect(db_path)) as conn_del:
                    w.finalize_paper_delete(conn_del, "P66B", purge_snapshot=True)
                release_venue_fetch.set()
                tb.join(timeout=5.0)

            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE key='P66B'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE kind='venue'").fetchone()[0], 0)

                # Standalone manual venue refresh (paper_pid=None) STILL works normally!
                with patch.object(
                    cs,
                    "automatic_schedule",
                    return_value={
                        "venue_id": venue_id,
                        "events": [{"key": "decision", "label": "Decision", "date": "2026-01-25", "precision": "date"}],
                        "method": "automatic",
                    },
                ):
                    saved = cs.refresh_shared(db, venue_id, _FastPaperClient(), force=True, now=1700000300.0)
                self.assertIsNotNone(saved)
                self.assertEqual(db.execute("SELECT count(*) FROM progress_cache WHERE kind='venue'").fetchone()[0], 1)

    def test_r7_p1_1_observe_and_permanent_delete_or_failover_never_deadlock_on_lock_order(self):
        """R7-P1-1: Real observe() + permanent delete AND observe() + 403 failover complete promptly with 0 lock inversion."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int, tmdate_ms: int):
                return {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Lock Order Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": tmdate_ms,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_L1"],
                        "content": {"rating": {"value": f"{score}: score {score}"}},
                    },
                }

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P71A", "P71B"],
                    "paper_accounts": {"P71A": None, "P71B": "acct1"},
                    "paper_metadata": {
                        "P71A": {"title": "Lock Order Paper P71A"},
                        "P71B": {"title": "Lock Order Paper P71B"},
                    },
                    "accounts": {
                        "acct1": {"label": "Primary", "username": "u1@example.com", "password": "pw1"},
                        "acct2": {"label": "Backup", "username": "u2@example.com", "password": "pw2"},
                    },
                    "notification_channels": [
                        {
                            "id": "ch-feishu-1",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r7-lock-order"},
                        }
                    ],
                }
                store.save()

            with closing(w.connect(db_path)) as db:
                for p in ("P71A", "P71B"):
                    lc = w.activate_paper_lifecycle(db, p)
                    g = w.allocate_fetch_generation(db, p, expected_lifecycle_id=lc)
                    w.observe(db, p, _make_snap(p, 8, 1700000008000), silent=True, fetch_gen=g, expected_lifecycle_id=lc)

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            # --- Subtest A: Thread A pauses inside observe() AFTER acquiring SQLite BEGIN IMMEDIATE; Thread B runs FastAPI remove ---
            obs_in_tx = threading.Event()
            obs_release = threading.Event()
            obs_err = []
            del_resp = {}
            orig_save_ts = w.save_note_timestamps

            def _pausing_save_ts(db, pid, *args, **kwargs):
                if pid == "P71A" and not obs_in_tx.is_set():
                    obs_in_tx.set()
                    self.assertTrue(obs_release.wait(timeout=5.0))
                return orig_save_ts(db, pid, *args, **kwargs)

            t0 = time.monotonic()
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.object(w, "save_note_timestamps", side_effect=_pausing_save_ts),
                patch.dict(
                    os.environ,
                    {
                        "MONITOR_DESKTOP_MODE": "1",
                        "MONITOR_DESKTOP_TOKEN": token,
                        "MONITOR_SETTINGS_DIR": app_dir,
                        "STATE_DB": db_path,
                    },
                    clear=False,
                ),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _run_observe_a():
                        try:
                            with closing(w.connect(db_path)) as conn_a:
                                g_a = w.allocate_fetch_generation(conn_a, "P71A", expected_lifecycle_id=1)
                                w.observe(conn_a, "P71A", _make_snap("P71A", 9, 1700000009000), fetch_gen=g_a, expected_lifecycle_id=1)
                        except Exception as exc:
                            obs_err.append(exc)

                    def _run_delete_a():
                        self.assertTrue(obs_in_tx.wait(timeout=5.0))
                        del_resp["resp"] = client.post(
                            "/api/monitors/P71A/remove",
                            json={"purge_snapshot": True},
                            headers=hdr,
                        )

                    ta = threading.Thread(target=_run_observe_a)
                    tb = threading.Thread(target=_run_delete_a)
                    ta.start()
                    tb.start()
                    self.assertTrue(obs_in_tx.wait(timeout=5.0))
                    # Let Thread B acquire settings.lock and block on SQLite BEGIN IMMEDIATE briefly,
                    # then release Thread A: previously this deadlocked for ~16s -> HTTP 500!
                    time.sleep(0.15)
                    obs_release.set()
                    ta.join(timeout=5.0)
                    tb.join(timeout=5.0)
            elapsed_a = time.monotonic() - t0

            self.assertEqual(obs_err, [])
            self.assertEqual(del_resp["resp"].status_code, 200, del_resp["resp"].text)
            self.assertLess(elapsed_a, 4.0, f"Expected fast non-deadlocking completion, took {elapsed_a:.2f}s")
            with closing(w.connect(db_path)) as db:
                self.assertIsNone(db.execute("SELECT body FROM snapshots WHERE paper='P71A'").fetchone())
                self.assertEqual(db.execute("SELECT active FROM paper_sync_meta WHERE paper='P71A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P71A'").fetchone()[0], 0)

            # --- Subtest B: Real observe() concurrent with real 403 account failover (settings.lock -> BEGIN IMMEDIATE) ---
            obs_b_in_tx = threading.Event()
            obs_b_release = threading.Event()
            b_errors = []
            fo_out = {}

            def _pausing_save_ts_b(db, pid, *args, **kwargs):
                if pid == "P71B" and not obs_b_in_tx.is_set():
                    obs_b_in_tx.set()
                    self.assertTrue(obs_b_release.wait(timeout=5.0))
                return orig_save_ts(db, pid, *args, **kwargs)

            real_403 = RequestFailure("permission", "/notes", 403).as_dict()
            t1 = time.monotonic()
            with (
                patch.object(w, "save_note_timestamps", side_effect=_pausing_save_ts_b),
                patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir, "STATE_DB": db_path}, clear=False),
            ):
                with closing(w.connect(db_path)) as conn_alloc:
                    gen_b_fo = w.allocate_fetch_generation(conn_alloc, "P71B", expected_lifecycle_id=1)

                def _run_observe_b():
                    try:
                        with closing(w.connect(db_path)) as conn_a:
                            w.observe(conn_a, "P71B", _make_snap("P71B", 9, 1700000009000), fetch_gen=gen_b_fo, expected_lifecycle_id=1)
                    except Exception as exc:
                        b_errors.append(exc)

                def _run_failover_b():
                    try:
                        self.assertTrue(obs_b_in_tx.wait(timeout=5.0))
                        with closing(w.connect(db_path)) as conn_b:
                            fo_out["res"] = af.attempt_account_failover(
                                conn_b,
                                "P71B",
                                real_403,
                                fetcher=lambda p, creds, allow_login: (_make_snap(p, 8, 1700000008000), None, None),
                                directory=app_dir,
                                fetch_gen=gen_b_fo,
                                lifecycle_id=1,
                            )
                    except Exception as exc:
                        b_errors.append(exc)

                t_ob = threading.Thread(target=_run_observe_b)
                t_fo = threading.Thread(target=_run_failover_b)
                t_ob.start()
                t_fo.start()
                self.assertTrue(obs_b_in_tx.wait(timeout=5.0))
                time.sleep(0.15)
                obs_b_release.set()
                t_ob.join(timeout=5.0)
                t_fo.join(timeout=5.0)
            elapsed_b = time.monotonic() - t1

            self.assertEqual(b_errors, [])
            self.assertLess(elapsed_b, 4.0, f"Expected fast completion without deadlock, took {elapsed_b:.2f}s")

            # --- Subtest C: Structural guard blocks implicit settings.lock inside an active SQLite transaction ---
            with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir}, clear=False):
                with closing(w.connect(db_path)) as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        with self.assertRaises(RuntimeError):
                            w.enqueue_messages(db, ["should-fail-in-tx"])
                    finally:
                        db.rollback()

    def test_r7_p1_2_windows_cim_error_envelope_and_tristate_parent_liveness(self):
        """R7-P1-2: Windows CIM error/empty stdout fails closed as scan_incomplete; missing parent CreationDate uses handle fallback or defers."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"
        t_child = 134103620967890000

        # --- Subtest A: Live parent with missing CIM CreationDate + native handle fallback <= child_time -> alive_original! ---
        entries_missing_parent_ts = pc._parse_windows_cim_processes(json.dumps([
            {
                "ProcessId": 7701,
                "ParentProcessId": 9701,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
            {
                "ProcessId": 9701,
                "ParentProcessId": 4,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --desktop-mode',
                "CreationDate": None,
                "CreationFileTime": None,
            },
        ]))
        terminated_a = []

        class _Kernel32Guard:
            def OpenProcess(self, access, inherit, pid):
                return 701

            def TerminateProcess(self, handle, code):
                terminated_a.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_missing_parent_ts),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_Kernel32Guard(), object, object)),
            patch.object(pc, "_windows_handle_creation_time", return_value=str(t_child)),
            # Native Win32 handle fallback on ppid=9701 proves parent started 5s EARLIER -> alive_original!
            patch.object(pc, "process_start_time", side_effect=lambda p: str(t_child - 50_000_000) if int(p) == 9701 else None),
            patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: int(p) in {7701, 9701}),
        ):
            res_a = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_a, [])
        self.assertEqual(res_a.terminated_pids, [])
        self.assertEqual(res_a.still_alive_pids, [])

        # --- Subtest B: Live parent with missing CIM CreationDate + native handle fallback FAILS (None) -> unknown (never kill, defer!) ---
        terminated_b = []

        class _Kernel32GuardB:
            def OpenProcess(self, access, inherit, pid):
                return 702

            def TerminateProcess(self, handle, code):
                terminated_b.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_missing_parent_ts),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_Kernel32GuardB(), object, object)),
            patch.object(pc, "_windows_handle_creation_time", return_value=str(t_child)),
            patch.object(pc, "_read_windows_process_env", return_value={"STATE_DB": win_db}),
            # Native handle fallback returns None while ppid=9701 is alive -> unknown!
            patch.object(pc, "process_start_time", return_value=None),
            patch.object(pc, "is_process_alive", side_effect=lambda p, **kw: int(p) in {7701, 9701}),
        ):
            res_b = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_b, [])
        self.assertEqual(res_b.terminated_pids, [])
        self.assertEqual(res_b.still_alive_pids, [7701])

        # --- Subtest C: PowerShell CIM returns returncode=0, empty stdout, non-empty stderr (provider error) -> scan_incomplete! ---
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {"papers": ["P72"], "accounts": {}}
                store.save()
            sup = Supervisor(store)

            # 1) returncode=0, stdout="", stderr="Provider load failure" -> scan_incomplete=True -> 0 launches!
            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-72"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", win_exe),
                patch.object(pc.sys, "platform", "win32"),
                patch.object(
                    pc.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        ["powershell.exe"], 0, stdout="", stderr="Get-CimInstance : Provider load failure\n"
                    ),
                ),
                patch("app.monitor_web.process_start_time", return_value=str(t_child)),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()
                self.assertTrue(sup._deferred_for_legacy_orphan)

            # 2) returncode=0, stdout="", stderr="" (empty stdout without envelope) -> ALSO scan_incomplete=True!
            with (
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok-72"}, clear=False),
                patch.object(sys, "frozen", True, create=True),
                patch.object(sys, "executable", win_exe),
                patch.object(pc.sys, "platform", "win32"),
                patch.object(
                    pc.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(["powershell.exe"], 0, stdout="", stderr=""),
                ),
                patch("app.monitor_web.process_start_time", return_value=str(t_child)),
                patch("app.monitor_web.subprocess.Popen") as popen_mock,
            ):
                self.assertFalse(sup.start())
                popen_mock.assert_not_called()

    def test_r7_p1_3_milestone_reminders_tick_atomic_lifecycle_guard_and_delivery_defense(self):
        """R7-P1-3: Permanent delete while milestone_reminders.tick() is paused before write tx emits 0 outbox/desktop_events."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            venue_id = "ICLR.cc/2026/Conference"
            event_ts = 1800000000.0  # future timestamp event
            due_60 = event_ts - 60 * 60

            snap = {
                "P73": {
                    "id": "P73",
                    "content": {
                        "title": {"value": "Reminder Race Paper"},
                        "venue": {"value": "ICLR 2026"},
                        "venueid": {"value": venue_id},
                    },
                },
            }

            with closing(w.connect(db_path)) as db:
                lc = w.activate_paper_lifecycle(db, "P73")
                g = w.allocate_fetch_generation(db, "P73", expected_lifecycle_id=lc)
                w.observe(db, "P73", snap, silent=True, fetch_gen=g, expected_lifecycle_id=lc)
                # Populate venue calendar with a timestamped upcoming decision event.
                pp._save(
                    db,
                    "venue",
                    venue_id,
                    {
                        "venue_id": venue_id,
                        "events": [
                            {
                                "key": "decision",
                                "label": "Decision",
                                "precision": "timestamp",
                                "at": event_ts,
                                "source": "official",
                            }
                        ],
                    },
                    now=due_60 - 7200.0,
                    ttl=86400,
                )

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P73"],
                    "paper_accounts": {"P73": None},
                    "paper_metadata": {
                        "P73": {"title": "Reminder Race Paper", "venue": "ICLR 2026", "venue_id": venue_id},
                    },
                    "reminders": {"enabled": True, "lead_minutes": [60], "date_only_time": "09:00"},
                    "notification_channels": [
                        {
                            "id": "ch-feishu-rem",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r7-rem"},
                        }
                    ],
                    "accounts": {},
                }
                store.save()

            runtime = mr.read_runtime() if False else store.data
            # Round 1 tick (before due): creates the pending milestone_reminders row.
            with closing(w.connect(db_path)) as db:
                mr.tick(db, runtime, due_60 - 600.0, paper_lifecycle_map={"P73": 1})
                pending_cnt = db.execute(
                    "SELECT count(*) FROM milestone_reminders WHERE paper='P73' AND status='pending'"
                ).fetchone()[0]
                self.assertEqual(pending_cnt, 1)

            # Round 2 tick (at due_60 + 10): pauses right after reading snapshots & rendering card, BEFORE BEGIN IMMEDIATE!
            tick_paused = threading.Event()
            tick_release = threading.Event()
            tick_errors = []
            orig_reminder_card = mr.reminder_card

            def _pausing_card(*args, **kwargs):
                res = orig_reminder_card(*args, **kwargs)
                tick_paused.set()
                self.assertTrue(tick_release.wait(timeout=5.0))
                return res

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.object(mr, "reminder_card", side_effect=_pausing_card),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _run_tick2():
                        try:
                            with closing(w.connect(db_path)) as conn_tick:
                                mr.tick(conn_tick, runtime, due_60 + 10.0, paper_lifecycle_map={"P73": 1})
                        except Exception as exc:
                            tick_errors.append(exc)

                    t_tick = threading.Thread(target=_run_tick2)
                    t_tick.start()
                    self.assertTrue(tick_paused.wait(timeout=5.0))

                    # Permanent delete on another connection while tick() is paused before write tx!
                    rm = client.post("/api/monitors/P73/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 200, rm.text)

                    with closing(w.connect(db_path)) as db_mid:
                        self.assertEqual(db_mid.execute("SELECT count(*) FROM milestone_reminders").fetchone()[0], 0)
                        self.assertEqual(db_mid.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                        self.assertEqual(db_mid.execute("SELECT count(*) FROM desktop_events").fetchone()[0], 0)

                    # Resume tick() -> MUST see inactive/deleted paper + missing pending row -> 0 outbox, 0 desktop_events!
                    tick_release.set()
                    t_tick.join(timeout=5.0)

            self.assertEqual(tick_errors, [])
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM milestone_reminders").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM desktop_events").fetchone()[0], 0)

                # --- Subtest B: Defense-in-depth on outbox delivery drops orphaned/inactive reminder rows, keeps normal alerts ---
                with db:
                    # 1) Orphaned reminder outbox row (milestone_reminders row was purged)
                    db.execute(
                        "INSERT INTO outbox(body, channel_id, next_try, reminder_id, msg_id, lease_token) "
                        "VALUES ('orphan-rem', '', 0, 'purged-rem-id', 'm1', '')"
                    )
                    # 2) Reminder row still queued, but paper P73 is inactive (active=0)
                    db.execute(
                        "INSERT INTO milestone_reminders VALUES ('inactive-rem-id', 'P73', 900, 9999999999, 'queued', NULL, 900)"
                    )
                    db.execute(
                        "INSERT INTO outbox(body, channel_id, next_try, reminder_id, msg_id, lease_token) "
                        "VALUES ('inactive-paper-rem', '', 0, 'inactive-rem-id', 'm2', '')"
                    )
                    # 3) Normal non-reminder alert (reminder_id=NULL) -> MUST still be delivered!
                    db.execute(
                        "INSERT INTO outbox(body, channel_id, next_try, reminder_id, msg_id, lease_token) "
                        "VALUES ('normal-alert', '', 0, NULL, 'm3', '')"
                    )
                delivered = []
                with patch.object(w.stop, "wait"):
                    w.deliver(db, lambda body: delivered.append(body), now=1000.0)
                self.assertEqual(delivered, ["normal-alert"])
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r7_p2_1_duplicate_check_409_does_not_bump_fetch_gen_or_break_active_failover(self):
        """R7-P2-1: Duplicate /check returns HTTP 409 BEFORE allocate_fetch_generation so active 403 failover succeeds."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")

            def _make_snap(pid: str, score: int):
                return {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Dup Check Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": "ICLR.cc/2026/Conference"},
                        },
                    },
                    f"{pid}_R1": {
                        "id": f"{pid}_R1",
                        "replyto": pid,
                        "tcdate": 1700000001000,
                        "tmdate": 1700000009000,
                        "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                        "signatures": ["ICLR.cc/2026/Conference/Reviewer_D1"],
                        "content": {"rating": {"value": f"{score}: score {score}"}},
                    },
                }

            with closing(w.connect(db_path)) as db:
                lc = w.activate_paper_lifecycle(db, "P74")
                g = w.allocate_fetch_generation(db, "P74", expected_lifecycle_id=lc)
                w.observe(db, "P74", _make_snap("P74", 8), silent=True, fetch_gen=g, expected_lifecycle_id=lc)

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = False
                store.data["config"] = {
                    "papers": ["P74"],
                    "paper_accounts": {"P74": "acct1"},
                    "paper_metadata": {"P74": {"title": "Dup Check Paper P74", "venue": "ICLR 2026"}},
                    "accounts": {
                        "acct1": {"label": "Primary", "username": "u1@example.com", "password": "pw1"},
                        "acct2": {"label": "Backup", "username": "u2@example.com", "password": "pw2"},
                    },
                }
                store.save()

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
            primary_entered = threading.Event()
            primary_release = threading.Event()
            resp1 = {}

            def _sync_p74(pid, env, *, silent=False):
                bound_gen = int(env["MONITOR_FETCH_GEN"])
                bound_lc = int(env["MONITOR_LIFECYCLE_ID"])

                def _fetch_403_then_backup(p, with_context=False, credentials=None, allow_login=True, **kw):
                    user = credentials[0] if isinstance(credentials, tuple) and credentials else ""
                    if user == "u2@example.com":
                        snap = _make_snap(p, 9)
                        return (snap, None, snap[p]) if with_context else snap
                    primary_entered.set()
                    self.assertTrue(primary_release.wait(timeout=5.0))
                    raise RequestFailure("permission", "/notes", 403)

                with (
                    closing(w.connect(db_path)) as conn,
                    patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir, "STATE_DB": db_path}, clear=False),
                    patch.object(w, "fetch_snapshot", side_effect=_fetch_403_then_backup),
                ):
                    return w.check_paper_once(
                        conn,
                        pid,
                        silent=silent,
                        refresh_calendar=False,
                        fetch_gen=bound_gen,
                        lifecycle_id=bound_lc,
                    )

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.sync_single_paper", side_effect=_sync_p74),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    t1 = threading.Thread(
                        target=lambda: resp1.__setitem__(
                            "resp", client.post("/api/monitors/P74/check", json={}, headers=hdr)
                        )
                    )
                    t1.start()
                    self.assertTrue(primary_entered.wait(timeout=5.0))

                    # Duplicate /check MUST return HTTP 409 WITHOUT incrementing next_fetch_gen!
                    dup = client.post("/api/monitors/P74/check", json={}, headers=hdr)
                    self.assertEqual(dup.status_code, 409)
                    with closing(w.connect(db_path)) as db:
                        self.assertEqual(
                            db.execute("SELECT next_fetch_gen FROM paper_sync_meta WHERE paper='P74'").fetchone()[0],
                            2,
                        )

                    primary_release.set()
                    t1.join(timeout=5.0)
                    self.assertEqual(resp1["resp"].status_code, 200, resp1["resp"].text)
                    body1 = resp1["resp"].json()
                    self.assertEqual(body1["sync"]["visible_notes"], 2)
                    self.assertEqual(body1["sync"]["account_failover"]["to_account_id"], "acct2")

    def test_r7_p2_2_stale_venue_refresh_restores_previous_cooldown_for_other_papers(self):
        """R7-P2-2: Stale paper cancelling refresh of an existing venue cache row restores prior next_try so other papers can refresh."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "venue_cooldown.sqlite3")
            venue_id = "ICLR.cc/2026/Conference"
            old_venue_data = {
                "venue_id": venue_id,
                "events": [{"key": "decision", "label": "Decision", "date": "2026-01-20", "precision": "date"}],
                "method": "automatic",
            }
            fresh_venue_data = {
                "venue_id": venue_id,
                "events": [{"key": "decision", "label": "Decision", "date": "2026-01-25", "precision": "date"}],
                "method": "automatic",
            }

            with closing(w.connect(db_path)) as db:
                lc_a = w.activate_paper_lifecycle(db, "P75A")
                gen_a = w.allocate_fetch_generation(db, "P75A", expected_lifecycle_id=lc_a)
                lc_b = w.activate_paper_lifecycle(db, "P75B")
                gen_b = w.allocate_fetch_generation(db, "P75B", expected_lifecycle_id=lc_b)
                # Existing populated venue cache row whose cooldown already expired at 1500.0 (ready at now=2000.0).
                pp._save(db, "venue", venue_id, old_venue_data, now=1000.0, ttl=500.0)

            class _StubRoot:
                domain = venue_id

                def __init__(self, pid):
                    self._pid = pid

                def to_json(self):
                    return {
                        "id": self._pid,
                        "content": {"venue": {"value": "ICLR 2026"}, "venueid": {"value": venue_id}},
                    }

            class _StubClient:
                def get_all_invitations(self, replyForum=None):
                    return []

                def get_invitations(self, prefix=None, limit=1000):
                    return []

            in_sched = threading.Event()
            release_sched = threading.Event()
            sched_calls = []

            def _sched_side_effect(venue, client, source_url=""):
                sched_calls.append(venue)
                if len(sched_calls) == 1:
                    in_sched.set()
                    self.assertTrue(release_sched.wait(timeout=5.0))
                    return {"venue_id": venue, "events": [], "method": "automatic"}
                return fresh_venue_data

            def _run_a():
                with closing(w.connect(db_path)) as conn:
                    pp.refresh_progress(
                        conn, "P75A", _StubClient(), _StubRoot("P75A"),
                        now=2000.0, fetch_gen=gen_a, lifecycle_id=lc_a,
                    )

            with patch.object(cs, "automatic_schedule", side_effect=_sched_side_effect):
                ta = threading.Thread(target=_run_a)
                ta.start()
                self.assertTrue(in_sched.wait(timeout=5.0))
                # Permanently delete P75A while its venue refresh is in-flight!
                with closing(w.connect(db_path)) as conn_del:
                    w.finalize_paper_delete(conn_del, "P75A", purge_snapshot=True)
                release_sched.set()
                ta.join(timeout=5.0)

                # Existing venue data MUST stay intact AND previous next_try (1500.0) MUST be restored (not 23600.0)!
                with closing(w.connect(db_path)) as db:
                    row = pp.cached(db, "venue", venue_id)
                    self.assertIsNotNone(row)
                    self.assertEqual(row["data"], old_venue_data)
                    self.assertEqual(row["next_try"], 1500.0)

                # 5 minutes later (now=2300.0), active paper P75B MUST immediately refresh the same venue!
                with closing(w.connect(db_path)) as db:
                    pp.refresh_progress(
                        db, "P75B", _StubClient(), _StubRoot("P75B"),
                        now=2300.0, fetch_gen=gen_b, lifecycle_id=lc_b,
                    )
                    refreshed = pp.cached(db, "venue", venue_id)
                    self.assertEqual(len(sched_calls), 2)
                    self.assertEqual(refreshed["data"], fresh_venue_data)
                    self.assertEqual(refreshed["checked_at"], 2300.0)

    def test_r8_p1_1_windows_tristate_probe_api_failure_and_missing_ppid_never_terminate(self):
        """R8-P1-1: Win32 GetExitCodeProcess/GetProcessTimes API failure (0) and omitted ParentProcessId both stay unknown and never terminate."""
        win_exe = r"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"
        win_dir = r"C:\Users\alice\AppData\Roaming\OpenReviewTracker"
        win_db = win_dir + r"\monitor.sqlite3"
        t_child = 134103620967890000

        # --- Subtest A: Parent PID 9001 missing CreationDate; OpenProcess succeeds, BOTH GetProcessTimes and GetExitCodeProcess return 0 ---
        entries_api_fail = pc._parse_windows_cim_processes(json.dumps([
            {
                "ProcessId": 5001,
                "ParentProcessId": 9001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
            {
                "ProcessId": 9001,
                "ParentProcessId": 4,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --desktop-mode',
                "CreationDate": None,
                "CreationFileTime": None,
            },
        ]))

        class _FakeFileTime:
            def __init__(self):
                self.dwLowDateTime = 0
                self.dwHighDateTime = 0

        class _FakeDWORD:
            def __init__(self, value=0):
                self.value = value

        class _FakeWinTypes:
            DWORD = _FakeDWORD

        terminated_a = []

        class _FailingParentKernel32:
            def OpenProcess(self, access, inherit, pid):
                return 901 if int(pid) == 9001 else (501 if int(pid) == 5001 else 0)

            def GetExitCodeProcess(self, handle, out_ptr):
                if handle == 901:
                    return 0  # Win32 API failure! MUST NOT collapse to 'exited'!
                out_ptr._obj.value = 259  # STILL_ACTIVE for 5001
                return 1

            def GetProcessTimes(self, handle, creation, exit_t, kernel_t, user_t):
                if handle == 901:
                    return 0  # Win32 API failure!
                creation._obj.dwHighDateTime = (t_child >> 32) & 0xFFFFFFFF
                creation._obj.dwLowDateTime = t_child & 0xFFFFFFFF
                return 1

            def TerminateProcess(self, handle, code):
                terminated_a.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_api_fail),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_FailingParentKernel32(), _FakeFileTime, _FakeWinTypes)),
            patch.object(pc.ctypes, "byref", side_effect=lambda obj: type("_Ptr", (), {"_obj": obj})()),
        ):
            self.assertEqual(pc._probe_windows_process_state(9001), ("unknown", None))
            res_a = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_a, [])
        self.assertEqual(res_a.terminated_pids, [])
        self.assertEqual(res_a.still_alive_pids, [5001])

        # --- Subtest B: CIM omits ParentProcessId completely (and ParentProcessId=None) -> ppid is None -> unknown -> never terminate! ---
        entries_no_ppid = pc._parse_windows_cim_processes(json.dumps([
            {
                "ProcessId": 5001,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
            {
                "ProcessId": 5002,
                "ParentProcessId": None,
                "ExecutablePath": win_exe,
                "CommandLine": f'"{win_exe}" --subcommand worker --state-db "{win_db}"',
                "CreationDate": "/Date(1797424496789)/",
                "CreationFileTime": t_child,
            },
        ]))
        self.assertIsNone(entries_no_ppid[0]["ppid"])
        self.assertIsNone(entries_no_ppid[1]["ppid"])

        terminated_b = []

        class _NoPpidKernel32:
            def OpenProcess(self, access, inherit, pid):
                return 601 if int(pid) in {5001, 5002} else 0

            def GetExitCodeProcess(self, handle, out_ptr):
                out_ptr._obj.value = 259
                return 1

            def GetProcessTimes(self, handle, creation, exit_t, kernel_t, user_t):
                creation._obj.dwHighDateTime = (t_child >> 32) & 0xFFFFFFFF
                creation._obj.dwLowDateTime = t_child & 0xFFFFFFFF
                return 1

            def TerminateProcess(self, handle, code):
                terminated_b.append(handle)
                return 1

            def WaitForSingleObject(self, handle, timeout_ms):
                return 0

            def CloseHandle(self, handle):
                return 1

        with (
            patch.object(pc.sys, "platform", "win32"),
            patch.object(pc, "_list_process_entries", return_value=entries_no_ppid),
            patch.object(pc, "read_worker_owner_record", return_value=None),
            patch.object(pc, "_get_win32_kernel32", return_value=(_NoPpidKernel32(), _FakeFileTime, _FakeWinTypes)),
            patch.object(pc.ctypes, "byref", side_effect=lambda obj: type("_Ptr", (), {"_obj": obj})()),
        ):
            res_b = pc.cleanup_legacy_orphan_workers(
                target_data_dir=win_dir,
                target_state_db=win_db,
                expected_exe=win_exe,
            )
        self.assertEqual(terminated_b, [])
        self.assertEqual(res_b.terminated_pids, [])
        self.assertEqual(res_b.still_alive_pids, [5001, 5002])

    def test_r8_p1_2_pre_transport_linearization_gate_blocks_post_delete_reminder_inproc_and_subprocess(self):
        """R8-P1-2: Pre-transport gate cancels claimed reminder delivery after permanent delete (in-process AND real POSIX subprocess + SIGTERM)."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            venue_id = "ICLR.cc/2026/Conference"
            event_ts = 1800000000.0
            due_60 = event_ts - 60 * 60

            def _seed_paper(pid: str):
                snap = {
                    pid: {
                        "id": pid,
                        "content": {
                            "title": {"value": f"Gate Paper {pid}"},
                            "venue": {"value": "ICLR 2026"},
                            "venueid": {"value": venue_id},
                        },
                    },
                }
                with closing(w.connect(db_path)) as db:
                    lc = w.activate_paper_lifecycle(db, pid)
                    g = w.allocate_fetch_generation(db, pid, expected_lifecycle_id=lc)
                    w.observe(db, pid, snap, silent=True, fetch_gen=g, expected_lifecycle_id=lc)
                    pp._save(
                        db,
                        "venue",
                        venue_id,
                        {
                            "venue_id": venue_id,
                            "events": [
                                {
                                    "key": "decision",
                                    "label": "Decision",
                                    "precision": "timestamp",
                                    "at": event_ts,
                                    "source": "official",
                                }
                            ],
                        },
                        now=due_60 - 7200.0,
                        ttl=86400,
                    )

            _seed_paper("P82A")
            _seed_paper("P82B")

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P82A", "P82B"],
                    "paper_accounts": {"P82A": None, "P82B": None},
                    "paper_metadata": {
                        "P82A": {"title": "Gate Paper P82A", "venue": "ICLR 2026", "venue_id": venue_id},
                        "P82B": {"title": "Gate Paper P82B", "venue": "ICLR 2026", "venue_id": venue_id},
                    },
                    "reminders": {"enabled": True, "lead_minutes": [60], "date_only_time": "09:00"},
                    "notification_channels": [
                        {
                            "id": "ch-feishu-gate",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r8-gate"},
                        }
                    ],
                    "accounts": {},
                }
                store.save()

            # Create pending reminders, then queue them into outbox via real mr.tick()!
            with closing(w.connect(db_path)) as db:
                mr.tick(db, store.data, due_60 - 600.0, paper_lifecycle_map={"P82A": 1, "P82B": 1})
                mr.tick(db, store.data, due_60 + 10.0, paper_lifecycle_map={"P82A": 1, "P82B": 1})
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

            token = "test-desktop-token-0123456789abcdef"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            # --- Subtest A (In-process 2-connection): pause AFTER lease claim commits, BEFORE send_fn -> permanent delete P82A -> 0 sends! ---
            # Keep only P82A in outbox temporarily by delivering P82A first (ordered by id, P82A is row 1).
            claim_committed = threading.Event()
            release_after_delete = threading.Event()
            sent_a = []
            orig_hb = w._outbox_lease_heartbeat

            from contextlib import contextmanager as _cm

            @_cm
            def _pausing_hb(db, oid, msg_id, lease_token, **kw):
                if not claim_committed.is_set():
                    claim_committed.set()
                    self.assertTrue(release_after_delete.wait(timeout=5.0))
                with orig_hb(db, oid, msg_id, lease_token, **kw):
                    yield

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.object(w, "_outbox_lease_heartbeat", side_effect=_pausing_hb),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    # Only pause on P82A (first row), stop after first item via single-channel deliver with P82A only
                    with closing(w.connect(db_path)) as db_hold:
                        # Temporarily defer P82B's outbox row so Subtest A tests P82A cleanly
                        with db_hold:
                            db_hold.execute("UPDATE outbox SET next_try=? WHERE paper_id='P82B'", (due_60 + 9999.0,))

                    def _run_deliver_a():
                        with closing(w.connect(db_path)) as conn_send:
                            w.deliver(conn_send, lambda body: sent_a.append(body), now=due_60 + 20.0)

                    ta = threading.Thread(target=_run_deliver_a)
                    ta.start()
                    self.assertTrue(claim_committed.wait(timeout=5.0))

                    # Permanent delete P82A AFTER lease claim committed and BEFORE send_fn runs!
                    rm_a = client.post("/api/monitors/P82A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm_a.status_code, 200, rm_a.text)
                    with closing(w.connect(db_path)) as db_check:
                        self.assertEqual(db_check.execute("SELECT count(*) FROM outbox WHERE paper_id='P82A'").fetchone()[0], 0)
                        self.assertEqual(db_check.execute("SELECT count(*) FROM milestone_reminders WHERE paper='P82A'").fetchone()[0], 0)

                    release_after_delete.set()
                    ta.join(timeout=5.0)
            self.assertEqual(sent_a, [])

            # --- Subtest B (Real POSIX subprocess): pause AFTER lease claim commits -> FastAPI delete + real Supervisor SIGTERM -> 0 sends! ---
            if os.name == "posix":
                with closing(w.connect(db_path)) as db_hold:
                    with db_hold:
                        db_hold.execute("UPDATE outbox SET next_try=0 WHERE paper_id='P82B'")

                repo_backend = str(Path(__file__).resolve().parent.parent / "backend")
                ready_file = Path(app_dir) / "deliver.ready"
                release_file = Path(app_dir) / "deliver.release"
                sent_log = Path(app_dir) / "deliver.sent"
                child_code = f"""
from contextlib import closing, contextmanager
import os, sys, time
from pathlib import Path
from app import feishu_worker as w
from app.platform_compat import install_signal_handlers

ready = Path({str(ready_file)!r})
release = Path({str(release_file)!r})
sent_log = Path({str(sent_log)!r})
install_signal_handlers(lambda *_: w.stop.set())
orig_hb = w._outbox_lease_heartbeat

@contextmanager
def pausing_hb(db, oid, msg_id, lease_token, **kw):
    ready.write_text(str(os.getpid()), encoding="utf-8")
    deadline = time.monotonic() + 10.0
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    with orig_hb(db, oid, msg_id, lease_token, **kw):
        yield

w._outbox_lease_heartbeat = pausing_hb
with closing(w.connect({db_path!r})) as conn:
    w.deliver(conn, lambda body: sent_log.write_text("SENT", encoding="utf-8"), now={due_60 + 20.0!r})
"""
                env = os.environ.copy()
                env["PYTHONPATH"] = repo_backend
                proc = subprocess.Popen(
                    [sys.executable, "-c", child_code],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                try:
                    deadline = time.monotonic() + 8.0
                    while not ready_file.exists() and time.monotonic() < deadline:
                        self.assertIsNone(proc.poll(), "Subprocess exited before pausing after lease claim")
                        time.sleep(0.02)
                    self.assertTrue(ready_file.exists(), "Subprocess did not reach post-claim pause")

                    with (
                        patch("app.monitor_web.Supervisor.start"),
                        patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
                    ):
                        with TestClient(create_app(app_dir)) as client:
                            client.app.state.supervisor.process = proc

                            def _release_soon():
                                time.sleep(0.15)
                                release_file.write_text("go", encoding="utf-8")

                            t_rel = threading.Thread(target=_release_soon)
                            t_rel.start()
                            rm_b = client.post("/api/monitors/P82B/remove", json={"purge_snapshot": True}, headers=hdr)
                            t_rel.join(timeout=5.0)
                            self.assertEqual(rm_b.status_code, 200, rm_b.text)

                    self.assertEqual(proc.wait(timeout=8.0), 0)
                    self.assertFalse(sent_log.exists(), "send_fn MUST NOT be called after permanent delete + SIGTERM")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

    def test_r8_p2_1_observe_inside_outer_sqlite_tx_never_acquires_settings_lock(self):
        """R8-P2-1: observe() checks db.in_transaction FIRST; refuses implicit settings.lock and succeeds cleanly with pre-resolved args."""
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            store = Store(app_dir)
            with store.lock:
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P83"],
                    "paper_accounts": {"P83": None},
                    "notification_channels": [
                        {
                            "id": "ch-outer-tx",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r8-outer"},
                        }
                    ],
                }
                store.save()

            snap = {
                "P83": {
                    "id": "P83",
                    "content": {
                        "title": {"value": "Outer Tx Paper"},
                        "venue": {"value": "ICLR 2026"},
                        "venueid": {"value": "ICLR.cc/2026/Conference"},
                    },
                },
                "P83_R1": {
                    "id": "P83_R1",
                    "replyto": "P83",
                    "tcdate": 1700000001000,
                    "tmdate": 1700000008000,
                    "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                    "signatures": ["ICLR.cc/2026/Conference/Reviewer_1"],
                    "content": {"rating": {"value": "8: score 8"}},
                },
            }

            with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir}, clear=False):
                # Hold exclusive settings.lock in a background thread to prove observe() NEVER touches it!
                lock_held = threading.Event()
                release_lock = threading.Event()

                def _hold_settings_lock():
                    with ma.settings_file_lock(app_dir, exclusive=True):
                        lock_held.set()
                        release_lock.wait(timeout=5.0)

                t_lock = threading.Thread(target=_hold_settings_lock)
                t_lock.start()
                self.assertTrue(lock_held.wait(timeout=5.0))
                try:
                    with closing(w.connect(db_path)) as db:
                        # 1) Inside outer BEGIN IMMEDIATE without pre-resolved settings -> immediate RuntimeError (< 0.2s, NEVER blocks on settings.lock!)
                        t0 = time.monotonic()
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            with self.assertRaises(RuntimeError):
                                w.observe(db, "P83", snap)
                        finally:
                            db.rollback()
                        self.assertLess(time.monotonic() - t0, 0.5)

                        # 2) Inside outer BEGIN IMMEDIATE WITH pre-resolved lang, channels, venue_prefs -> succeeds cleanly (< 0.5s, 0 settings.lock!)
                        t1 = time.monotonic()
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            res = w.observe(
                                db,
                                "P83",
                                snap,
                                lang="zh-CN",
                                channels=[{"id": "ch-outer-tx", "enabled": True}],
                                venue_prefs=None,
                            )
                            db.commit()
                        except Exception:
                            db.rollback()
                            raise
                        self.assertLess(time.monotonic() - t1, 0.5)
                        self.assertTrue(res["changed"] and res["notified"])
                finally:
                    release_lock.set()
                    t_lock.join(timeout=5.0)

    def test_r8_p2_2_venue_refresh_claim_token_cas_blocks_stale_auto_overwrite_after_force_refresh(self):
        """R8-P2-2: Manual force-refresh supersedes automatic claim_token; stale auto-refresh CAS rejects overwrite AND failure."""
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "venue_cas.sqlite3")
            venue_id = "ICLR.cc/2026/Conference"
            stale_data = {
                "venue_id": venue_id,
                "events": [{"key": "decision", "label": "Old Auto", "date": "2026-01-10", "precision": "date"}],
                "method": "automatic",
            }
            newer_data = {
                "venue_id": venue_id,
                "events": [{"key": "decision", "label": "Fresh Force", "date": "2026-01-25", "precision": "date"}],
                "method": "automatic",
            }

            with closing(w.connect(db_path)) as db:
                lc = w.activate_paper_lifecycle(db, "P84")
                gen = w.allocate_fetch_generation(db, "P84", expected_lifecycle_id=lc)

            class _StubRoot:
                domain = venue_id

                def to_json(self):
                    return {
                        "id": "P84",
                        "content": {"venue": {"value": "ICLR 2026"}, "venueid": {"value": venue_id}},
                    }

            class _StubClient:
                def get_all_invitations(self, replyForum=None):
                    return []

                def get_invitations(self, prefix=None, limit=1000):
                    return []

            auto_in_fetch = threading.Event()
            auto_release = threading.Event()
            call_num = {"n": 0}

            def _auto_vs_force_schedule(venue, client, source_url=""):
                call_num["n"] += 1
                if call_num["n"] == 1:
                    auto_in_fetch.set()
                    self.assertTrue(auto_release.wait(timeout=5.0))
                    return stale_data
                return newer_data

            def _run_auto_1000():
                with closing(w.connect(db_path)) as conn1:
                    pp.refresh_progress(
                        conn1, "P84", _StubClient(), _StubRoot(),
                        now=1000.0, fetch_gen=gen, lifecycle_id=lc,
                    )

            with patch.object(cs, "automatic_schedule", side_effect=_auto_vs_force_schedule):
                t_auto = threading.Thread(target=_run_auto_1000)
                t_auto.start()
                self.assertTrue(auto_in_fetch.wait(timeout=5.0))

                # Second connection runs manual force-refresh at t=1100 and commits newer data!
                with closing(w.connect(db_path)) as conn2:
                    saved = cs.refresh_shared(conn2, venue_id, _StubClient(), force=True, now=1100.0)
                    self.assertEqual(saved, newer_data)

                # Release stale t=1000 auto-refresh (paper P84 is STILL active!): CAS MUST reject overwrite!
                auto_release.set()
                t_auto.join(timeout=5.0)

            with closing(w.connect(db_path)) as db:
                row = pp.cached(db, "venue", venue_id)
                self.assertIsNotNone(row)
                self.assertEqual(row["data"], newer_data)
                self.assertEqual(row["checked_at"], 1100.0)
                self.assertFalse(row["failed"])

                # Also verify a superseded claim's _failed() CANNOT corrupt newer cache!
                pp._failed(db, "venue", venue_id, now=1050.0, paper_pid="P84", fetch_gen=gen, lifecycle_id=lc, claim_token="stale-token")
                row_after_fail = pp.cached(db, "venue", venue_id)
                self.assertEqual(row_after_fail["data"], newer_data)
                self.assertEqual(row_after_fail["checked_at"], 1100.0)
                self.assertFalse(row_after_fail["failed"])

    def test_r9_p1_1_outbox_dispatch_lock_arbitrates_post_gate_handoff_and_concurrency(self):
        """R9-P1-1: Level 2 outbox_dispatch_lock serializes pre-transport verification + send_fn against permanent delete with 0 deadlocks."""
        from fastapi.testclient import TestClient
        from app.monitor_web import create_app

        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            token = "desktop-token-r9-p1-1"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
            target_ts = 1_800_000_000.0
            due_60 = target_ts - 3600.0
            venue_id = "ICLR.cc/2026/Conference"

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P91A", "P91B", "P91C", "P91D"],
                    "accounts": {
                        "acct1": {"username": "u1@example.com", "password": "pw1"},
                        "acct2": {"username": "u2@example.com", "password": "pw2"},
                    },
                    "default_account_id": "acct1",
                    "paper_accounts": {"P91A": "acct1", "P91B": "acct1", "P91C": "acct1", "P91D": "acct1"},
                    "paper_metadata": {
                        p: {"title": f"Paper {p}", "venue": "ICLR 2026", "venue_id": venue_id}
                        for p in ("P91A", "P91B", "P91C", "P91D")
                    },
                    "reminders": {"enabled": True, "lead_minutes": [60], "date_only_time": "09:00"},
                    "notification_channels": [
                        {
                            "id": "ch-r9-p1-1",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r9-p1-1"},
                        }
                    ],
                }
                store.save()

            with closing(w.connect(db_path)) as db:
                lc_map = w.get_paper_lifecycle_map(db, ["P91A", "P91B", "P91C", "P91D"])
                pp._save(
                    db,
                    "venue",
                    venue_id,
                    {
                        "venue_id": venue_id,
                        "events": [
                            {
                                "key": "decision",
                                "label": "Decision",
                                "precision": "timestamp",
                                "at": target_ts,
                                "source": "official",
                            }
                        ],
                    },
                    now=due_60 - 7200.0,
                    ttl=86400,
                )
                for p in ("P91A", "P91B", "P91C", "P91D"):
                    snap = {
                        p: {
                            "id": p,
                            "content": {
                                "title": {"value": f"Paper {p}"},
                                "venue": {"value": "ICLR 2026"},
                                "venueid": {"value": venue_id},
                            },
                        }
                    }
                    g = w.allocate_fetch_generation(db, p, expected_lifecycle_id=lc_map[p])
                    w.observe(db, p, snap, silent=True, fetch_gen=g, expected_lifecycle_id=lc_map[p])
                mr.tick(db, store.data, due_60 - 120.0, paper_lifecycle_map=lc_map)
                mr.tick(db, store.data, due_60 + 5.0, paper_lifecycle_map=lc_map)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 4)
                # Keep only P91A immediately due for Subtest A; defer P91B/C/D temporarily.
                with db:
                    db.execute("UPDATE outbox SET next_try=? WHERE paper_id != 'P91A'", (due_60 + 9999.0,))

            # --- Subtest A (In-process): pause AFTER _verify_outbox_ready_for_transport returns True and BEFORE send_fn ---
            timeline: list[str] = []
            gate_passed = threading.Event()
            release_send = threading.Event()
            delete_done = threading.Event()
            delete_resp = {}
            orig_verify = w._verify_outbox_ready_for_transport

            def _pausing_verify(*args, **kwargs):
                res = orig_verify(*args, **kwargs)
                if res[0] and not gate_passed.is_set():
                    timeline.append("gate_passed")
                    gate_passed.set()
                    self.assertTrue(release_send.wait(timeout=5.0))
                return res

            def _send_a(body):
                timeline.append("send_start")
                time.sleep(0.05)
                timeline.append("send_done")

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.object(w, "_verify_outbox_ready_for_transport", side_effect=_pausing_verify),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _run_deliver():
                        with closing(w.connect(db_path)) as conn_s:
                            w.deliver(conn_s, _send_a, now=due_60 + 10.0)

                    def _run_delete():
                        r = client.post("/api/monitors/P91A/remove", json={"purge_snapshot": True}, headers=hdr)
                        delete_resp["status"] = r.status_code
                        timeline.append("delete_http_200")
                        delete_done.set()

                    t_send = threading.Thread(target=_run_deliver)
                    t_send.start()
                    self.assertTrue(gate_passed.wait(timeout=5.0))

                    t_del = threading.Thread(target=_run_delete)
                    t_del.start()
                    # Permanent delete MUST block on outbox_dispatch_lock (cannot commit Tx2 / return HTTP 200 before send_fn finishes!).
                    self.assertFalse(delete_done.wait(timeout=0.35), "Delete returned HTTP 200 while worker held outbox_dispatch_lock!")

                    # Release worker: send finishes and releases lock -> delete immediately commits Tx2 and returns HTTP 200.
                    release_send.set()
                    t_send.join(timeout=5.0)
                    self.assertTrue(delete_done.wait(timeout=5.0))
                    t_del.join(timeout=5.0)
                    self.assertEqual(delete_resp.get("status"), 200)

            self.assertLess(timeline.index("send_done"), timeline.index("delete_http_200"))
            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE paper_id='P91A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM milestone_reminders WHERE paper='P91A'").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM desktop_events WHERE paper_id='P91A'").fetchone()[0], 0)

            # --- Subtest B (Cross-process POSIX): subprocess holds outbox_dispatch_lock past gate -> FastAPI delete blocks until send finishes ---
            if os.name == "posix":
                with closing(w.connect(db_path)) as db:
                    with db:
                        db.execute("UPDATE outbox SET next_try=0 WHERE paper_id='P91B'")
                repo_backend = str(Path(__file__).resolve().parent.parent / "backend")
                ready_file = Path(app_dir) / "r9_post_gate.ready"
                release_file = Path(app_dir) / "r9_post_gate.release"
                sent_ts_file = Path(app_dir) / "r9_post_gate.sent_ts"
                child_code = f"""
from contextlib import closing
import os, time
from pathlib import Path
from app import feishu_worker as w

ready = Path({str(ready_file)!r})
release = Path({str(release_file)!r})
sent_ts = Path({str(sent_ts_file)!r})
orig_verify = w._verify_outbox_ready_for_transport

def pausing_verify(*args, **kwargs):
    res = orig_verify(*args, **kwargs)
    if res[0] and not ready.exists():
        ready.write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + 10.0
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    return res

w._verify_outbox_ready_for_transport = pausing_verify
with closing(w.connect({db_path!r})) as conn:
    w.deliver(conn, lambda body: sent_ts.write_text(str(time.monotonic()), encoding="utf-8"), now={due_60 + 15.0!r})
"""
                env = os.environ.copy()
                env["PYTHONPATH"] = repo_backend
                proc = subprocess.Popen([sys.executable, "-c", child_code], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 8.0
                    while not ready_file.exists() and time.monotonic() < deadline:
                        self.assertIsNone(proc.poll())
                        time.sleep(0.02)
                    self.assertTrue(ready_file.exists())

                    del_b_done = threading.Event()
                    del_b_res = {}
                    with (
                        patch("app.monitor_web.Supervisor.start"),
                        patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
                    ):
                        with TestClient(create_app(app_dir)) as client:
                            def _del_b():
                                r = client.post("/api/monitors/P91B/remove", json={"purge_snapshot": True}, headers=hdr)
                                del_b_res["status"] = r.status_code
                                del_b_res["done_ts"] = time.monotonic()
                                del_b_done.set()

                            t_del_b = threading.Thread(target=_del_b)
                            t_del_b.start()
                            # Cross-process flock MUST hold FastAPI delete back until child completes send_fn!
                            self.assertFalse(del_b_done.wait(timeout=0.35), "Cross-process delete did NOT wait for outbox_dispatch_lock!")
                            release_file.write_text("go", encoding="utf-8")
                            self.assertTrue(del_b_done.wait(timeout=8.0))
                            t_del_b.join(timeout=5.0)
                            self.assertEqual(del_b_res.get("status"), 200)
                    self.assertEqual(proc.wait(timeout=8.0), 0)
                    self.assertTrue(sent_ts_file.exists())
                    self.assertLessEqual(float(sent_ts_file.read_text(encoding="utf-8")), del_b_res["done_ts"])
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=3.0)
                    if proc.stdout:
                        proc.stdout.close()
                    if proc.stderr:
                        proc.stderr.close()

            # --- Subtest C (Concurrency stress): observe + deliver + failover + permanent delete -> 0 deadlocks ---
            from app import account_failover as af
            with closing(w.connect(db_path)) as db:
                with db:
                    db.execute("UPDATE outbox SET next_try=0 WHERE paper_id='P91C'")
            errors: list[Exception] = []
            t0 = time.monotonic()
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token, "MONITOR_SETTINGS_DIR": app_dir}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    def _do_observe():
                        try:
                            with closing(w.connect(db_path)) as c:
                                for i in range(4):
                                    snap = {
                                        "P91C": {"id": "P91C", "content": {"title": {"value": "Paper P91C"}}},
                                        "R": {"id": "R", "replyto": "P91C", "content": {"rating": {"value": f"{6 + i}: ok"}}},
                                    }
                                    w.observe(c, "P91C", snap)
                        except Exception as exc:
                            errors.append(exc)

                    def _do_deliver():
                        try:
                            with closing(w.connect(db_path)) as c:
                                for _ in range(4):
                                    w.deliver(c, lambda _b: time.sleep(0.01), now=due_60 + 20.0)
                        except Exception as exc:
                            errors.append(exc)

                    def _do_failover():
                        try:
                            with closing(w.connect(db_path)) as c:
                                lc_c = w.activate_paper_lifecycle(c, "P91C")
                                gen_c = w.allocate_fetch_generation(c, "P91C", expected_lifecycle_id=lc_c)
                                af.attempt_account_failover(
                                    c,
                                    "P91C",
                                    RuntimeError("HTTP 403 Forbidden"),
                                    fetcher=lambda _pid, _acct: (
                                        {"P91C": {"id": "P91C", "content": {"title": {"value": "Paper P91C"}}}},
                                        None,
                                        {"id": "P91C"},
                                    ),
                                    directory=app_dir,
                                    fetch_gen=gen_c,
                                    lifecycle_id=lc_c,
                                )
                        except Exception as exc:
                            errors.append(exc)

                    def _do_delete_d():
                        try:
                            r = client.post("/api/monitors/P91D/remove", json={"purge_snapshot": True}, headers=hdr)
                            if r.status_code != 200:
                                errors.append(AssertionError(f"Delete P91D returned {r.status_code}: {r.text}"))
                        except Exception as exc:
                            errors.append(exc)

                    threads = [
                        threading.Thread(target=_do_observe),
                        threading.Thread(target=_do_deliver),
                        threading.Thread(target=_do_failover),
                        threading.Thread(target=_do_delete_d),
                    ]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=8.0)
                        self.assertFalse(th.is_alive(), "Concurrency stress thread deadlocked!")
            self.assertEqual(errors, [])
            self.assertLess(time.monotonic() - t0, 5.0)

    def test_r9_p1_2_legacy_v013_v014_outbox_backfill_blocks_deleted_paper_preserves_active_and_non_paper(self):
        """R9-P1-2: Legacy v0.1.3/v0.1.4 outbox rows are backfilled & filtered on delete while active & non-paper alerts deliver cleanly."""
        from fastapi.testclient import TestClient
        from app.feishu_cards import baseline_card, encode_card, test_card, update_cards
        from app.monitor_web import create_app

        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            token = "desktop-token-r9-p1-2"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P92A", "P92B"],
                    "paper_accounts": {"P92A": None, "P92B": None},
                    "notification_channels": [
                        {
                            "id": "ch-r9-legacy",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r9-legacy"},
                        }
                    ],
                }
                store.save()

            # Build an authentic legacy v0.1.3/v0.1.4 SQLite DB with NO paper_id / lifecycle_id / msg_id / paper_sync_meta!
            legacy_a_card = encode_card(
                baseline_card("P92A", {"P92A": {"id": "P92A", "content": {"title": {"value": "Legacy Paper A"}}}})
            )
            legacy_a_text = "监控拉取异常\n论文: P92A\n请稍后重试"
            legacy_b_card = encode_card(
                update_cards(
                    "P92B",
                    {"P92B": {"id": "P92B", "content": {"title": {"value": "Legacy Paper B"}}}},
                    {
                        "P92B": {"id": "P92B", "content": {"title": {"value": "Legacy Paper B"}}},
                        "R1": {
                            "id": "R1",
                            "replyto": "P92B",
                            "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                            "signatures": ["ICLR.cc/2026/Conference/Reviewer_1"],
                            "content": {"rating": {"value": "8: good"}},
                        },
                    },
                )[0]
            )
            legacy_test_card = encode_card(test_card())
            legacy_system_text = "OpenReview Monitor test message (non-paper)"

            with closing(sqlite3.connect(db_path)) as raw_db:
                raw_db.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT
                    );
                    """
                )
                with raw_db:
                    for body in (legacy_a_card, legacy_a_text, legacy_b_card, legacy_test_card, legacy_system_text):
                        raw_db.execute(
                            "INSERT INTO outbox(body, attempts, next_try, channel_id, reminder_id) VALUES (?, 0, 0, 'ch-r9-legacy', NULL)",
                            (body,),
                        )

            # Open with v0.1.5 connect(): migration backfills paper_id & lifecycle_id for paper rows only!
            with closing(w.connect(db_path)) as db:
                rows = db.execute("SELECT id, paper_id, lifecycle_id FROM outbox ORDER BY id").fetchall()
                self.assertEqual([(r[1], r[2]) for r in rows], [("P92A", 1), ("P92A", 1), ("P92B", 1), ("", 0), ("", 0)])
                # Also seed an explicitly untagged legacy row for P92A (paper_id='') AND a desktop_events row to test Tx2 fallback!
                with db:
                    db.execute(
                        "INSERT INTO outbox(body, attempts, next_try, channel_id, paper_id, lifecycle_id) VALUES (?, 0, 0, 'ch-r9-legacy', '', 0)",
                        (legacy_a_card,),
                    )
                    db.execute(
                        "INSERT INTO desktop_events(created_at, paper_id, kind, title, body, route) VALUES (1000.0, 'P92A', 'paper_update', 'Old A', 'body', '/papers/P92A')"
                    )

            # Permanently delete P92A via real FastAPI route -> MUST purge all P92A outbox rows (tagged + untagged) + desktop_events!
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    rm = client.post("/api/monitors/P92A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 200, rm.text)

            with closing(w.connect(db_path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM desktop_events WHERE paper_id='P92A'").fetchone()[0], 0)
                rem_rows = db.execute("SELECT paper_id FROM outbox ORDER BY id").fetchall()
                self.assertEqual([r[0] for r in rem_rows], ["P92B", "", ""])
                # Even if an untagged legacy row for already-deleted P92A existed, _claim_next_due_outbox_row MUST drop it with 0 sends!
                with db:
                    db.execute(
                        "INSERT INTO outbox(body, attempts, next_try, channel_id, paper_id, lifecycle_id) VALUES (?, 0, 0, 'ch-r9-legacy', '', 0)",
                        (legacy_a_card,),
                    )

                delivered: list[str] = []
                w.deliver(db, lambda body: delivered.append(body), now=2000.0)
                self.assertEqual(len(delivered), 3)
                self.assertTrue(all("P92A" not in msg for msg in delivered), f"Deleted paper P92A leaked into deliveries: {delivered}")
                self.assertEqual(sum(1 for msg in delivered if "P92B" in msg), 1)
                self.assertIn(legacy_test_card, delivered)
                self.assertIn(legacy_system_text, delivered)
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_r9_p2_reversible_pending_delete_pauses_claim_and_preserves_reminder_on_oserror_rollback(self):
        """R9-P2: Reversible Tx1 pending_paper_deletes strictly pauses deliver() and mr.tick(); OSError rollback delivers reminder cleanly."""
        from fastapi.testclient import TestClient
        from app.monitor_web import create_app

        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            token = "desktop-token-r9-p2"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}
            target_ts = 1_800_000_000.0
            due_60 = target_ts - 3600.0
            venue_id = "ICLR.cc/2026/Conference"

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P93A", "P93B"],
                    "paper_accounts": {"P93A": None, "P93B": None},
                    "paper_metadata": {
                        "P93A": {"title": "Reminder Paper A", "venue": "ICLR 2026", "venue_id": venue_id},
                        "P93B": {"title": "Active Paper B", "venue": "ICLR 2026", "venue_id": venue_id},
                    },
                    "reminders": {"enabled": True, "lead_minutes": [60], "date_only_time": "09:00"},
                    "notification_channels": [
                        {
                            "id": "ch-r9-p2",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r9-p2"},
                        }
                    ],
                }
                store.save()

            with closing(w.connect(db_path)) as db:
                lc_map = w.get_paper_lifecycle_map(db, ["P93A", "P93B"])
                pp._save(
                    db,
                    "venue",
                    venue_id,
                    {
                        "venue_id": venue_id,
                        "events": [
                            {
                                "key": "decision",
                                "label": "Decision",
                                "precision": "timestamp",
                                "at": target_ts,
                                "source": "official",
                            }
                        ],
                    },
                    now=due_60 - 7200.0,
                    ttl=86400,
                )
                g93 = w.allocate_fetch_generation(db, "P93A", expected_lifecycle_id=lc_map["P93A"])
                w.observe(
                    db,
                    "P93A",
                    {
                        "P93A": {
                            "id": "P93A",
                            "content": {
                                "title": {"value": "Reminder Paper A"},
                                "venue": {"value": "ICLR 2026"},
                                "venueid": {"value": venue_id},
                            },
                        }
                    },
                    silent=True,
                    fetch_gen=g93,
                    expected_lifecycle_id=lc_map["P93A"],
                )
                mr.tick(db, store.data, due_60 - 120.0, paper_lifecycle_map=lc_map)
                mr.tick(db, store.data, due_60 + 5.0, paper_lifecycle_map=lc_map)
                # Enqueue a normal alert for P93B after P93A's reminder to ensure P93A's pause doesn't starve P93B!
                with db:
                    w.enqueue_messages(
                        db,
                        ["Alert for P93B"],
                        channels=[{"id": "ch-r9-p2", "enabled": True}],
                        paper_id="P93B",
                        lifecycle_id=lc_map["P93B"],
                        record_desktop=False,
                    )
                self.assertEqual(db.execute("SELECT status FROM milestone_reminders WHERE paper='P93A'").fetchone()[0], "queued")
                self.assertEqual(db.execute("SELECT count(*) FROM outbox WHERE paper_id='P93A'").fetchone()[0], 1)

            # Start FastAPI permanent delete for P93A and pause right before os.replace (Tx1 committed, settings.enc untouched!).
            before_replace = threading.Event()
            trigger_oserror = threading.Event()
            delete_resp = {}

            def _failing_atomic_write(path, data):
                before_replace.set()
                self.assertTrue(trigger_oserror.wait(timeout=5.0))
                raise OSError("simulated disk full during settings.enc replace")

            with (
                patch("app.monitor_web.Supervisor.start"),
                patch("app.monitor_web.atomic_write", side_effect=_failing_atomic_write),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir), raise_server_exceptions=False) as client:
                    def _run_del():
                        r = client.post("/api/monitors/P93A/remove", json={"purge_snapshot": True}, headers=hdr)
                        delete_resp["status"] = r.status_code

                    t_del = threading.Thread(target=_run_del)
                    t_del.start()
                    self.assertTrue(before_replace.wait(timeout=5.0))
                    try:
                        # While paused in Tx1 (pending_paper_deletes exists for P93A):
                        with closing(w.connect(db_path)) as db2:
                            self.assertEqual(db2.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P93A'").fetchone()[0], 1)

                            # 1) deliver() MUST NOT send P93A, MUST NOT delete P93A outbox, MUST NOT mark reminder skipped,
                            #    AND MUST still deliver P93B cleanly!
                            sent_during_pause: list[str] = []
                            w.deliver(db2, lambda body: sent_during_pause.append(body), now=due_60 + 10.0)
                            self.assertEqual(sent_during_pause, ["Alert for P93B"])
                            self.assertEqual(db2.execute("SELECT count(*) FROM outbox WHERE paper_id='P93A'").fetchone()[0], 1)
                            self.assertEqual(db2.execute("SELECT status FROM milestone_reminders WHERE paper='P93A'").fetchone()[0], "queued")

                            # 2) mr.tick() during Tx1 pause MUST also preserve P93A's queued reminder & outbox row!
                            mr.tick(db2, store.data, due_60 + 12.0, paper_lifecycle_map=lc_map)
                            self.assertEqual(db2.execute("SELECT count(*) FROM outbox WHERE paper_id='P93A'").fetchone()[0], 1)
                            self.assertEqual(db2.execute("SELECT status FROM milestone_reminders WHERE paper='P93A'").fetchone()[0], "queued")

                            # 3) Pre-transport gate on an already-leased row during Tx1 pause MUST return 'pending_delete' (never revoke)!
                            row_p93a = db2.execute("SELECT id, msg_id, reminder_id FROM outbox WHERE paper_id='P93A'").fetchone()
                            with db2:
                                db2.execute("UPDATE outbox SET lease_token='tok-r9-p2' WHERE id=?", (row_p93a[0],))
                            ready_p, reason_p = w._verify_outbox_ready_for_transport(
                                db2, row_p93a[0], row_p93a[1], "tok-r9-p2", reminder_id=row_p93a[2], now=due_60 + 15.0
                            )
                            self.assertFalse(ready_p)
                            self.assertEqual(reason_p, "pending_delete")
                            with db2:
                                db2.execute("UPDATE outbox SET next_try=0, lease_token='' WHERE id=?", (row_p93a[0],))
                    finally:
                        # Now trigger OSError -> HTTP 500 + full rollback of pending_paper_deletes!
                        trigger_oserror.set()
                        t_del.join(timeout=5.0)
                    self.assertEqual(delete_resp.get("status"), 500)

            # After OSError rollback: P93A is still monitored, pending_paper_deletes is cleared,
            # and deliver() delivers P93A's preserved reminder cleanly!
            with closing(w.connect(db_path)) as db_after:
                self.assertEqual(db_after.execute("SELECT count(*) FROM pending_paper_deletes WHERE paper='P93A'").fetchone()[0], 0)
                self.assertEqual(db_after.execute("SELECT count(*) FROM outbox WHERE paper_id='P93A'").fetchone()[0], 1)
                self.assertEqual(db_after.execute("SELECT status FROM milestone_reminders WHERE paper='P93A'").fetchone()[0], "queued")
                sent_after_rollback: list[str] = []
                w.deliver(db_after, lambda body: sent_after_rollback.append(body), now=due_60 + 20.0)
                self.assertEqual(len(sent_after_rollback), 1)
                self.assertIn("P93A", sent_after_rollback[0])
                self.assertEqual(db_after.execute("SELECT status FROM milestone_reminders WHERE paper='P93A'").fetchone()[0], "sent")
                self.assertEqual(db_after.execute("SELECT count(*) FROM outbox WHERE paper_id='P93A'").fetchone()[0], 0)

    def test_r10_p1_1_legacy_outbox_quoted_paper_url_in_title_and_body_does_not_bypass_delete(self):
        """R10-P1-1: Legacy cards whose title/body quotes another paper's OpenReview URL still extract authoritative target paper_id."""
        from fastapi.testclient import TestClient
        from app.feishu_cards import baseline_card, encode_card, update_cards
        from app.monitor_web import create_app
        from app.notifiers import make_test_message

        # Unit-verify tiered extraction across Feishu, Discord, Telegram, DingTalk, Slack, and localized plain text
        discord_body = json.dumps(
            {
                "embeds": [
                    {
                        "title": "Follow-up to https://openreview.net/forum?id=PaperC",
                        "description": "See https://openreview.net/forum?id=PaperD",
                        "url": "https://openreview.net/forum?id=P10A",
                    }
                ]
            }
        )
        telegram_body = json.dumps(
            {
                "text": "Compare with https://openreview.net/forum?id=PaperC",
                "reply_markup": {"inline_keyboard": [[{"text": "View", "url": "https://openreview.net/forum?id=P10A"}]]},
            }
        )
        dingtalk_body = json.dumps(
            {
                "msgtype": "actionCard",
                "actionCard": {
                    "text": "Related: https://openreview.net/forum?id=PaperC",
                    "singleURL": "https://openreview.net/forum?id=P10A",
                },
            }
        )
        slack_body = json.dumps(
            {
                "blocks": [
                    {"type": "section", "text": {"type": "mrkdwn", "text": "See https://openreview.net/forum?id=PaperC"}},
                    {"type": "actions", "elements": [{"type": "button", "url": "https://openreview.net/forum?id=P10A"}]},
                ]
            }
        )
        plain_de = "Prüffehler\nBeitrag: P10A\nRef: https://openreview.net/forum?id=PaperC"
        for sample in (discord_body, telegram_body, dingtalk_body, slack_body, plain_de):
            self.assertEqual(w._extract_legacy_outbox_paper_id(sample), "P10A")

        test_msg = make_test_message("Feishu")
        self.assertEqual(w._extract_legacy_outbox_paper_id(test_msg), "")

        # Full end-to-end upgrade + multi-channel (Feishu + Discord) permanent delete probe!
        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            token = "desktop-token-r10-p1-1"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P10A", "P10B"],
                    "paper_accounts": {"P10A": None, "P10B": None},
                    "notification_channels": [
                        {
                            "id": "ch-feishu-r10",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r10-feishu"},
                        },
                        {
                            "id": "ch-discord-r10",
                            "type": "discord",
                            "name": "Discord",
                            "enabled": True,
                            "config": {"webhook": "https://discord.com/api/webhooks/123456/test-r10-discord"},
                        },
                    ],
                }
                store.save()

            # Paper A's title AND review body quote other papers' OpenReview URLs (exact Codex probe!)
            snap_a_before = {
                "P10A": {
                    "id": "P10A",
                    "content": {
                        "title": {"value": "Follow-up to https://openreview.net/forum?id=PaperC"},
                        "venue": {"value": "ICLR 2026"},
                    },
                }
            }
            snap_a_after = {
                **snap_a_before,
                "R1": {
                    "id": "R1",
                    "replyto": "P10A",
                    "invitations": ["ICLR.cc/2026/Conference/-/Official_Review"],
                    "signatures": ["ICLR.cc/2026/Conference/Reviewer_1"],
                    "content": {
                        "rating": {"value": "8: good"},
                        "summary": {"value": "Compare with https://openreview.net/forum?id=PaperD and https://openreview.net/pdf?id=PaperE"},
                    },
                },
            }
            card_a_base = encode_card(baseline_card("P10A", snap_a_before))
            card_a_upd = encode_card(update_cards("P10A", snap_a_before, snap_a_after)[0])
            card_b_base = encode_card(
                baseline_card("P10B", {"P10B": {"id": "P10B", "content": {"title": {"value": "Control Paper B"}}}})
            )

            # Seed authentic v0.1.3/v0.1.4 SQLite DB (INTEGER PRIMARY KEY, NO paper_id/lifecycle_id/msg_id)
            with closing(sqlite3.connect(db_path)) as raw_db:
                raw_db.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT
                    );
                    """
                )
                with raw_db:
                    for cid in ("ch-feishu-r10", "ch-discord-r10"):
                        raw_db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, ?)", (card_a_base, cid))
                        raw_db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, ?)", (card_a_upd, cid))
                        raw_db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, ?)", (card_b_base, cid))
                    raw_db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, ?)", (test_msg, "ch-feishu-r10"))

            # Upgrade via connect() -> all 4 P10A rows backfilled to P10A, 2 P10B rows to P10B, test_msg stays ''
            with closing(w.connect(db_path)) as db:
                rows = db.execute("SELECT channel_id, paper_id, lifecycle_id FROM outbox ORDER BY id").fetchall()
                self.assertEqual(
                    rows,
                    [
                        ("ch-feishu-r10", "P10A", 1),
                        ("ch-feishu-r10", "P10A", 1),
                        ("ch-feishu-r10", "P10B", 1),
                        ("ch-discord-r10", "P10A", 1),
                        ("ch-discord-r10", "P10A", 1),
                        ("ch-discord-r10", "P10B", 1),
                        ("ch-feishu-r10", "", 0),
                    ],
                )

            # Permanently delete P10A via real FastAPI
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    rm = client.post("/api/monitors/P10A/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 200, rm.text)

            # Run real multi-channel deliver() with stubbed transport
            dispatched: list[tuple[str, str]] = []
            with (
                patch("app.notifiers.send_channel", side_effect=lambda ch, body, **_kw: dispatched.append((ch["id"], body))),
                patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": app_dir}, clear=False),
            ):
                with closing(w.connect(db_path)) as db:
                    w.deliver(db, now=2000.0)

            self.assertEqual(len(dispatched), 3)
            self.assertTrue(all("P10A" not in body for _cid, body in dispatched), f"Deleted P10A leaked: {dispatched}")
            self.assertEqual([cid for cid, body in dispatched if "P10B" in body], ["ch-discord-r10", "ch-feishu-r10"])
            self.assertEqual(sum(1 for cid, body in dispatched if cid == "ch-feishu-r10" and body == test_msg), 1)

    def test_r10_p1_2_legacy_outbox_backfill_msg_id_cas_prevents_rowid_reuse_aba_clobber(self):
        """R10-P1-2: Migration backfill uses (id, msg_id, empty paper_id) CAS so INTEGER PRIMARY KEY rowid reuse never clobbers new non-paper alerts."""
        from fastapi.testclient import TestClient
        from app.feishu_cards import baseline_card, encode_card
        from app.monitor_web import create_app
        from app.notifiers import make_test_message

        with tempfile.TemporaryDirectory() as app_dir:
            db_path = str(Path(app_dir) / "monitor.sqlite3")
            token = "desktop-token-r10-p1-2"
            hdr = {**HEADERS, "X-Monitor-Desktop-Token": token}

            store = Store(app_dir)
            with store.lock:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                store.data["enabled"] = True
                store.data["config"] = {
                    "papers": ["P10ABA"],
                    "paper_accounts": {"P10ABA": None},
                    "notification_channels": [
                        {
                            "id": "ch-r10-aba",
                            "type": "feishu",
                            "name": "Feishu",
                            "enabled": True,
                            "config": {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-r10-aba"},
                        }
                    ],
                }
                store.save()

            legacy_paper_card = encode_card(
                baseline_card("P10ABA", {"P10ABA": {"id": "P10ABA", "content": {"title": {"value": "Old ABA Paper"}}}})
            )
            test_msg = make_test_message("Feishu")

            # Seed exact v0.1.3/v0.1.4 DDL: id INTEGER PRIMARY KEY (WITHOUT AUTOINCREMENT!)
            with closing(sqlite3.connect(db_path)) as raw_db:
                raw_db.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT
                    );
                    CREATE TABLE milestone_reminders (
                        id TEXT PRIMARY KEY,
                        paper TEXT NOT NULL,
                        due REAL NOT NULL,
                        expires REAL NOT NULL,
                        status TEXT NOT NULL,
                        outbox_id INTEGER,
                        updated_at REAL NOT NULL
                    );
                    """
                )
                with raw_db:
                    raw_db.execute(
                        "INSERT INTO outbox(body, channel_id) VALUES (?, 'ch-r10-aba')",
                        (legacy_paper_card,),
                    )
                    self.assertEqual(raw_db.execute("SELECT id FROM outbox").fetchone()[0], 1)

            # Connection A opens and pauses RIGHT BEFORE _apply_outbox_paper_backfill executes its UPDATE!
            read_done = threading.Event()
            resume_backfill = threading.Event()
            backfill_result: dict[str, int] = {}
            orig_apply = w._apply_outbox_paper_backfill

            def _pausing_apply(db, updates):
                if updates and not read_done.is_set():
                    read_done.set()
                    self.assertTrue(resume_backfill.wait(timeout=5.0))
                res = orig_apply(db, updates)
                backfill_result["updated"] = res
                return res

            conn_a_errors: list[Exception] = []

            def _run_conn_a():
                try:
                    with closing(w.connect(db_path)):
                        pass
                except Exception as exc:
                    conn_a_errors.append(exc)

            with patch.object(w, "_apply_outbox_paper_backfill", side_effect=_pausing_apply):
                t_a = threading.Thread(target=_run_conn_a)
                t_a.start()
                self.assertTrue(read_done.wait(timeout=5.0))
                try:
                    # While Connection A is paused before backfill UPDATE:
                    # Connection B consumes legacy id=1 via deliver(), then inserts a brand-new test notification
                    # that REUSES row id=1 with a DIFFERENT msg_id!
                    with closing(sqlite3.connect(db_path, timeout=15.0)) as conn_b:
                        legacy_msg_id = conn_b.execute("SELECT msg_id FROM outbox WHERE id=1").fetchone()[0]
                        self.assertTrue(legacy_msg_id)
                        consumed: list[str] = []
                        w.deliver(conn_b, lambda body: consumed.append(body), now=1000.0)
                        self.assertEqual(len(consumed), 1)
                        self.assertEqual(conn_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                        with conn_b:
                            w.enqueue_messages(
                                conn_b,
                                [test_msg],
                                channels=[{"id": "ch-r10-aba", "enabled": True}],
                                paper_id="",
                                record_desktop=False,
                            )
                        new_row = conn_b.execute("SELECT id, msg_id, paper_id FROM outbox").fetchone()
                        self.assertEqual(new_row[0], 1, "Expected INTEGER PRIMARY KEY rowid reuse (id=1)")
                        self.assertNotEqual(new_row[1], legacy_msg_id)
                        self.assertEqual(new_row[2], "")
                finally:
                    resume_backfill.set()
                    t_a.join(timeout=5.0)

            self.assertEqual(conn_a_errors, [])
            # Connection A's stale backfill CAS MUST match 0 rows and leave test_msg untagged!
            self.assertEqual(backfill_result.get("updated"), 0)
            with closing(w.connect(db_path)) as db:
                row_after = db.execute("SELECT id, paper_id, body FROM outbox").fetchone()
                self.assertEqual(row_after[0], 1)
                self.assertEqual(row_after[1], "")
                self.assertEqual(row_after[2], test_msg)

            # Permanently delete P10ABA via real FastAPI -> MUST NOT delete the unrelated test_msg at id=1!
            with (
                patch("app.monitor_web.Supervisor.start"),
                patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": token}, clear=False),
            ):
                with TestClient(create_app(app_dir)) as client:
                    rm = client.post("/api/monitors/P10ABA/remove", json={"purge_snapshot": True}, headers=hdr)
                    self.assertEqual(rm.status_code, 200, rm.text)

            # Unrelated test_msg MUST still deliver cleanly (1 time)!
            with closing(w.connect(db_path)) as db:
                delivered: list[str] = []
                w.deliver(db, lambda body: delivered.append(body), now=2000.0)
                self.assertEqual(delivered, [test_msg])

    def test_r11_p2_malformed_scalar_containers_never_crash_connect_or_extractor(self):
        """R11-P2: Malformed scalar container fields (elements: 42, actions: 42, columns: 42) never raise TypeError during connect()."""
        malformed_bodies = [
            json.dumps({"blocks": [{"elements": 42}], "attachments": [{"actions": 42}]}),
            json.dumps({"kind": "feishu_card_v2", "card": {"schema": "2.0", "body": {"elements": [{"tag": "column_set", "columns": 42}]}}}),
        ]
        for body in malformed_bodies:
            self.assertEqual(w._extract_legacy_outbox_paper_id(body), "")

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "malformed_legacy.sqlite3")
            with closing(sqlite3.connect(db_path)) as raw_db:
                raw_db.executescript(
                    """
                    CREATE TABLE snapshots (paper TEXT PRIMARY KEY, body TEXT NOT NULL);
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT
                    );
                    """
                )
                with raw_db:
                    for body in malformed_bodies:
                        raw_db.execute("INSERT INTO outbox(body, channel_id) VALUES (?, '')", (body,))
            with closing(w.connect(db_path)) as db:
                rows = db.execute("SELECT paper_id FROM outbox ORDER BY id").fetchall()
                self.assertEqual(rows, [("",), ("",)])


if __name__ == "__main__":
    unittest.main()
