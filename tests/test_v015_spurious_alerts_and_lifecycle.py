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

from app import feishu_cards as fc
from app import feishu_worker as w
from app import platform_compat as pc
from app import score_history as sh
from app.monitor_web import Store, create_app

HEADERS = {"X-Monitor-Request": "1"}


def _make_api_v2_notes(pid: str, title: str, *, include_decision: bool = False, tmdate_shift: int = 0):
    raws = [
        {
            "id": pid,
            "forum": pid,
            "cdate": 1700000000000,
            "tcdate": 1700000000000,
            "mdate": 1700000005000,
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
            ("Paper1", "Paper One", False),
            ("Paper2", "Paper Two", False),
            ("Paper3", "Paper Three", True),
        ]
        # Seed exact v0.1.3 snapshots into SQLite
        with self.db:
            for pid, title, has_dec in papers:
                snap13 = _v013_snapshot(_make_api_v2_notes(pid, title, include_decision=has_dec))
                self.db.execute("INSERT OR REPLACE INTO snapshots VALUES (?, ?)", (pid, w.canonical(snap13)))

        # Alternate v0.1.5 and simulated legacy v0.1.3 worker polls for 3 cycles
        for _cycle in range(3):
            for pid, title, has_dec in papers:
                notes = _make_api_v2_notes(pid, title, include_decision=has_dec)
                snap15 = _v015_snapshot(notes)
                res = w.observe(self.db, pid, snap15, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})

                # Simulated legacy v0.1.3 orphan reads snapshots.body and compares exact canonical bytes
                stored_body = self.db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                snap13_body = w.canonical(_v013_snapshot(notes))
                self.assertEqual(
                    stored_body,
                    snap13_body,
                    "snapshots.body must stay byte-identical to v0.1.0-v0.1.3 to stop orphan ping-pong",
                )
                stored_obj = json.loads(stored_body)
                for note in stored_obj.values():
                    for extra in ("cdate", "tcdate", "tmdate"):
                        self.assertNotIn(extra, note)

        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        # Verify note_timestamps persisted all real OpenReview timestamps for display & score history
        ts_p3 = w.load_note_timestamps(self.db, "Paper3")
        self.assertEqual(ts_p3["Paper3_rev1"]["tcdate"], 1700001000000)
        self.assertEqual(ts_p3["Paper3_rev1"]["tmdate"], 1700001000000)
        self.assertEqual(ts_p3["Paper3_dec1"]["cdate"], 1700003000000)

    def test_v014_snapshot_upgrade_migration_preserves_timestamps_and_emits_zero_alerts(self):
        with tempfile.TemporaryDirectory() as app_dir:
            dbfile = Path(app_dir) / "monitor.sqlite3"
            notes = _make_api_v2_notes("P14", "V014 Paper", include_decision=True)
            v014_snap = _v015_snapshot(notes)

            # Create a pre-v0.1.5 DB that looks exactly like v0.1.4 (timestamps inside snapshots.body, no note_timestamps)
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

            # Opening via connect() migrates timestamps to note_timestamps, normalizes snapshots.body, and backfills score_history
            migrated = w.connect(str(dbfile))
            try:
                stored_snap = json.loads(migrated.execute("SELECT body FROM snapshots WHERE paper='P14'").fetchone()[0])
                for note in stored_snap.values():
                    for extra in ("cdate", "tcdate", "tmdate"):
                        self.assertNotIn(extra, note)

                # Subsequent poll with v0.1.5 emits ZERO notifications
                res = w.observe(migrated, "P14", v014_snap, lang="zh-CN")
                self.assertEqual(res, {"changed": False, "notified": False, "silent_resync": False})
                self.assertEqual(migrated.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                hist = sh.load_score_history(migrated, "P14")
                self.assertEqual(len(hist), 1)
                self.assertEqual(hist[0]["recorded_at"], 1700001000.0)
                self.assertEqual(hist[0]["time_source"], "openreview")
            finally:
                migrated.close()

            # Verify /api/monitors/{pid}/details (including archived paper!) hydrates timestamps for modified_at & score_history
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

        # 1) OpenReview bumps tmdate on every note without changing content/invitations/signatures
        notes_t1 = _make_api_v2_notes("P1", "Volatile Timestamp Paper", include_decision=True, tmdate_shift=90000)
        res1 = w.observe(self.db, "P1", _v015_snapshot(notes_t1), lang="zh-CN")
        self.assertEqual(res1, {"changed": False, "notified": False, "silent_resync": False})
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        # Updated tmdate IS persisted to note_timestamps
        ts = w.load_note_timestamps(self.db, "P1")
        self.assertEqual(ts["P1_rev1"]["tmdate"], 1700001090000)

        # 2) cdate/mdate changed, None -> int backfilled, or timestamp key dropped -> still 0 alerts
        snap_edge = _v015_snapshot(notes_t1)
        snap_edge["P1"]["cdate"] = 1700000999000
        snap_edge["P1"]["mdate"] = 1700000888000
        snap_edge["P1_rev1"].pop("cdate", None)
        snap_edge["P1_rev1"]["mdate"] = 1700001500000
        res2 = w.observe(self.db, "P1", snap_edge, lang="zh-CN")
        self.assertEqual(res2, {"changed": False, "notified": False, "silent_resync": False})
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

        # 3) Direct semantic equality checks (including None -> int and mdate backfill)
        old_v1 = {"id": "N1", "content": {"rating": {"value": "6"}}, "mdate": None, "tmdate": None, "ddate": None}
        new_v1 = {"id": "N1", "content": {"rating": {"value": "6"}}, "cdate": 1700000000000, "tcdate": 1700000000000, "mdate": 1700000005000, "tmdate": 1700000005000, "ddate": None}
        self.assertTrue(fc.notes_semantically_equal(old_v1, new_v1))
        self.assertTrue(fc.notes_semantically_equal(new_v1, old_v1))
        self.assertTrue(w.notes_equal_ignoring_timestamp_backfill(old_v1, new_v1))

    def test_real_semantic_changes_still_trigger_accurate_cards_and_score_history(self):
        base = _v015_snapshot(_make_api_v2_notes("P2", "Real Change Paper", include_decision=False))
        w.observe(self.db, "P2", base, silent=True)

        # 1) Score change -> orange score card + updated score_history using real tmdate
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

        # 2) New decision -> green decision card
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

        # 3) Unchanged decision (even with tmdate shift) + new comment -> blue card (NOT green)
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
    def test_singleton_lock_blocks_second_worker_process_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "worker.lock"
            lock1 = pc.try_acquire_singleton_lock(lock_path)
            self.assertIsNotNone(lock1)
            try:
                self.assertEqual(lock_path.read_text(encoding="ascii").strip(), str(os.getpid()))
                # Second real subprocess attempting to acquire same lock must receive None immediately
                probe_code = (
                    "import sys; from app import platform_compat as pc; "
                    f"lk = pc.try_acquire_singleton_lock({str(lock_path)!r}); "
                    "sys.exit(0 if lk is None else 2)"
                )
                env = os.environ.copy()
                env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "backend")
                res = subprocess.run([sys.executable, "-c", probe_code], env=env, capture_output=True, text=True, timeout=10)
                self.assertEqual(res.returncode, 0, res.stderr)

                # Second feishu_worker.main() subprocess on same STATE_DB exits cleanly with code 0 and never polls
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

            # Once released, lock can be acquired again cleanly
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
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "monitor.sqlite3"
            worker_pid_file = Path(tmp) / "worker.pid"
            worker_code = f"""
import os, sys, time
from pathlib import Path
from app import feishu_worker as w
Path({str(worker_pid_file)!r}).write_text(str(os.getpid()))
def fake_fetch(pid, with_context=False):
    snap = {{pid: {{"id": pid, "content": {{"title": {{"value": "Watchdog"}}}}}}}}
    return (snap, None, None) if with_context else snap
w.fetch_snapshot = fake_fetch
sys.argv = ["worker"]
w.main()
"""
            # Short-lived parent spawns child worker with MONITOR_PARENT_PID=parent.pid, then exits immediately.
            parent_code = f"""
import os, subprocess, sys, time
env = os.environ.copy()
env["MONITOR_PARENT_PID"] = str(os.getpid())
subprocess.Popen([sys.executable, "-c", {worker_code!r}], env=env)
time.sleep(0.4)
"""
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "backend")
            env.update(PAPER_IDS="P1", STATE_DB=str(db_path), FEISHU_WEBHOOK_URL="", POLL_INTERVAL_SECONDS="300")
            parent = subprocess.run([sys.executable, "-c", parent_code], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(parent.returncode, 0, parent.stderr)

            deadline = time.monotonic() + 3.0
            while not worker_pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(worker_pid_file.exists(), "child worker should have started")
            child_pid = int(worker_pid_file.read_text().strip())

            # Wait up to 15s for the worker's parent-death watchdog (10s wakeup) to cleanly exit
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

    def test_legacy_orphan_worker_matcher_is_strict_and_never_matches_unrelated_processes(self):
        self.assertTrue(pc.is_legacy_orphan_worker_command(
            "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --subcommand worker"
        ))
        self.assertTrue(pc.is_legacy_orphan_worker_command(
            r'"C:\Program Files\OpenReview Tracker\resources\sidecar\openreview-tracker-server.exe" --subcommand worker'
        ))
        self.assertTrue(pc.is_legacy_orphan_worker_command(
            "/opt/ort/openreview-tracker-server --subcommand=worker"
        ))
        # Must NEVER match non-worker subcommands, main sidecar, python dev/test, or shell wrappers
        for bad in (
            "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --desktop-mode --port 0",
            "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --subcommand check-paper P1",
            "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --subcommand probe-paper P1",
            "/usr/bin/python3 -m app.feishu_worker",
            "sh -c /Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --subcommand worker",
            "grep openreview-tracker-server --subcommand worker",
            "",
        ):
            self.assertFalse(pc.is_legacy_orphan_worker_command(bad), f"Must not match: {bad}")

        entries = [
            # 1) Valid POSIX orphan (ppid=1, unreadable env on macOS) -> MATCH
            {"pid": 2001, "ppid": 1, "command": "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server --subcommand worker", "env": None},
            # 2) Valid Linux orphan (ppid=1, matching data dir) -> MATCH
            {"pid": 2002, "ppid": 1, "command": "/opt/ort/openreview-tracker-server --subcommand worker", "env": {"MONITOR_SETTINGS_DIR": "/data/ort", "STATE_DB": "/data/ort/monitor.sqlite3"}},
            # 3) Active healthy child (ppid=999 != 1) -> SKIP
            {"pid": 2003, "ppid": 999, "command": "/opt/ort/openreview-tracker-server --subcommand worker", "env": None},
            # 4) Orphan pointing to a DIFFERENT data dir -> SKIP
            {"pid": 2004, "ppid": 1, "command": "/opt/ort/openreview-tracker-server --subcommand worker", "env": {"MONITOR_SETTINGS_DIR": "/other/dir", "STATE_DB": "/other/dir/monitor.sqlite3"}},
            # 5) Excluded PID (our own managed child) -> SKIP
            {"pid": 2005, "ppid": 1, "command": "/opt/ort/openreview-tracker-server --subcommand worker", "env": None},
            # 6) Current PID -> SKIP
            {"pid": 2006, "ppid": 1, "command": "/opt/ort/openreview-tracker-server --subcommand worker", "env": None},
            # 7) Python dev/test worker -> SKIP
            {"pid": 2007, "ppid": 1, "command": "/usr/bin/python3 -m app.feishu_worker", "env": None},
        ]
        matched = pc.find_legacy_orphan_worker_pids(
            entries,
            current_pid=2006,
            exclude_pids=(2005,),
            target_data_dir="/data/ort",
            target_state_db="/data/ort/monitor.sqlite3",
            platform_name="darwin",
        )
        self.assertEqual(matched, [2001, 2002])

        # Windows mode: orphaned means parent PID is no longer alive
        win_entries = [
            {"pid": 3001, "ppid": 8888, "command": r'"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe" --subcommand worker', "env": None},
            {"pid": 3002, "ppid": 7777, "command": r'"C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe" --subcommand worker', "env": None},
        ]
        win_matched = pc.find_legacy_orphan_worker_pids(
            win_entries,
            current_pid=9999,
            platform_name="win32",
            pid_alive_fn=lambda p: p == 7777,
        )
        self.assertEqual(win_matched, [3001])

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

    def test_outbox_lease_expires_after_crashed_sender_and_allows_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "outbox_lease.sqlite3")
            with closing(w.connect(db_path)) as db:
                with db:
                    db.execute("INSERT INTO outbox(body, channel_id, next_try) VALUES (?, '', 0)", ("retry-card",))
                oid = db.execute("SELECT id FROM outbox").fetchone()[0]
                # Worker A claims row at t=1000 and crashes before deleting or updating backoff
                self.assertTrue(w._claim_outbox_row(db, oid, 1000.0, lease_seconds=60.0))
                # Worker B at t=1030 cannot claim (lease still active)
                self.assertFalse(w._claim_outbox_row(db, oid, 1030.0, lease_seconds=60.0))
                # Worker B at t=1061 (lease expired) delivers cleanly
                sent = []
                with patch.object(w.stop, "wait"):
                    w.deliver(db, sent.append, now=1061.0)
                self.assertEqual(sent, ["retry-card"])
                self.assertEqual(db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
