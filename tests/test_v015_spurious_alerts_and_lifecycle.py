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

from app import desktop_entry
from app import feishu_cards as fc
from app import feishu_worker as w
from app import milestone_reminders as mr
from app import platform_compat as pc
from app import score_history as sh
from app.monitor_web import Store, create_app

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
                    self.assertIn("Updated after rebuttal.", exp.json()["markdown"])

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

                # Restore to Accept (Poster) for API consistency checks
                w.observe(db, "P8", snap, silent=True)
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


if __name__ == "__main__":
    unittest.main()
