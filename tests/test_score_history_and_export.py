"""Tests for score history tracking, trajectories, recent_score_delta, and Rebuttal Markdown export."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from app import feishu_worker as w
from app import rebuttal_export as rx
from app import score_history as sh
from app.monitor_web import create_app


CSRF = {"X-Monitor-Request": "1"}


def _make_arr_snapshot(rating1="3.5: Fairly good", soundness1="3: Acceptable", rating2=None, with_reply=False, with_decision=False):
    snap = {
        "P1": {
            "id": "P1",
            "content": {
                "title": {"value": "Universal OpenReview Monitoring"},
                "venue": {"value": "ACL ARR 2026"},
                "venueid": {"value": "aclweb.org/ACL/ARR/2026"},
                "abstract": {"value": "We study automated review monitoring."},
                "TLDR": {"value": "A self-hosted monitor for OpenReview."},
                "authors": {"value": ["Alice Zhang", "Bob Li"]},
                "keywords": {"value": ["NLP", "Systems"]},
            },
        },
        "R1": {
            "id": "R1",
            "replyto": "P1",
            "invitations": ["aclweb.org/ACL/ARR/2026/-/Official_Review"],
            "signatures": ["aclweb.org/ACL/ARR/2026/Reviewer_A1"],
            "mdate": 1700000100000,
            "content": {
                "overall_assessment": {"value": rating1},
                "soundness": {"value": soundness1},
                "confidence": {"value": "4: Quite sure"},
                "summary": {"value": "Well-motivated systems paper."},
                "strengths": {"value": "Clean design and strong engineering."},
                "weaknesses": {"value": "Needs more ablations on scaling."},
            },
        },
    }
    if rating2 is not None:
        snap["R2"] = {
            "id": "R2",
            "replyto": "P1",
            "invitations": ["aclweb.org/ACL/ARR/2026/-/Official_Review"],
            "signatures": ["aclweb.org/ACL/ARR/2026/Reviewer_B2"],
            "mdate": 1700000200000,
            "content": {
                "overall_assessment": {"value": rating2},
                "soundness": {"value": "4: Strong"},
                "confidence": {"value": "3: Pretty sure"},
                "summary": {"value": "Solid contribution."},
            },
        }
    if with_reply:
        snap["REP1"] = {
            "id": "REP1",
            "replyto": "R1",
            "invitations": ["aclweb.org/ACL/ARR/2026/-/Official_Comment"],
            "signatures": ["aclweb.org/ACL/ARR/2026/Authors"],
            "mdate": 1700000300000,
            "content": {
                "title": {"value": "Response to Reviewer A1"},
                "comment": {"value": "Thank you! We added Table 4 with full scaling ablations."},
            },
        }
    if with_decision:
        snap["META1"] = {
            "id": "META1",
            "replyto": "P1",
            "invitations": ["aclweb.org/ACL/ARR/2026/-/Meta_Review"],
            "signatures": ["aclweb.org/ACL/ARR/2026/Area_Chair"],
            "mdate": 1700000400000,
            "content": {
                "metareview": {"value": "Reviewers converged positively after rebuttal."},
                "overall_assessment": {"value": "4: Accept"},
            },
        }
    return snap


class ScoreHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "state.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_observe_records_initial_and_updated_primary_and_subscores(self):
        snap1 = _make_arr_snapshot("3.5: Fairly good", "3: Acceptable")
        w.observe(self.db, "P1", snap1)
        hist1 = sh.load_score_history(self.db, "P1")
        self.assertEqual(len(hist1), 2)
        self.assertTrue(all(h["change_type"] == "initial" for h in hist1))
        self.assertIsNone(sh.recent_score_delta_map(self.db, ["P1"])["P1"])

        # Same snapshot -> no duplicate rows
        w.observe(self.db, "P1", snap1)
        self.assertEqual(len(sh.load_score_history(self.db, "P1")), 2)

        # Primary score 3.5 -> 4.0, soundness unchanged
        snap2 = _make_arr_snapshot("4.0: Good", "3: Acceptable")
        w.observe(self.db, "P1", snap2)
        # Primary score 4.0 -> 4.5, soundness 3 -> 4, plus Reviewer B2 added
        snap3 = _make_arr_snapshot("4.5: Very good", "4: Strong", rating2="4.0: Good")
        w.observe(self.db, "P1", snap3)

        hist = sh.load_score_history(self.db, "P1")
        trajectories = sh.build_score_trajectories(hist)
        r1_primary = trajectories["R1"]["overall_assessment"]
        self.assertEqual(r1_primary["values"], [3.5, 4.0, 4.5])
        self.assertEqual(r1_primary["delta"], 1.0)
        self.assertTrue(r1_primary["changed"])

        r1_soundness = trajectories["R1"]["soundness"]
        self.assertEqual(r1_soundness["values"], [3.0, 4.0])
        self.assertEqual(r1_soundness["delta"], 1.0)

        r2_primary = trajectories["R2"]["overall_assessment"]
        self.assertEqual(r2_primary["values"], [4.0])
        self.assertFalse(r2_primary["changed"])

        delta = sh.recent_score_delta_map(self.db, ["P1"])["P1"]
        self.assertIsNotNone(delta)
        self.assertEqual(delta["delta"], 0.5)
        self.assertEqual(delta["old_numeric"], 4.0)
        self.assertEqual(delta["new_numeric"], 4.5)
        self.assertEqual(delta["reviewer"], "Reviewer A1")

    def test_pre_upgrade_first_updated_entry_builds_two_point_trajectory(self):
        # Simulate pre-upgrade paper where snapshot already existed before score_history table
        snap1 = _make_arr_snapshot("3.5: Fairly good")
        snap2 = _make_arr_snapshot("4.5: Very good")
        with self.db:
            sh.record_snapshot_score_changes(self.db, "P1", snap1, snap2, recorded_at=2000.0)
        hist = sh.load_score_history(self.db, "P1")
        trajectories = sh.build_score_trajectories(hist)
        self.assertEqual(trajectories["R1"]["overall_assessment"]["values"], [3.5, 4.5])
        self.assertEqual(trajectories["R1"]["overall_assessment"]["delta"], 1.0)

    def test_real_openreview_timestamps_precedence_and_chronological_order(self):
        # Reviewer A1 submitted earlier (tcdate=1700000100s), Reviewer B2 submitted later (tcdate=1700005000s)
        snap1 = _make_arr_snapshot("3.5: Fairly good", "3: Acceptable", rating2="4.0: Good")
        snap1["R1"]["tcdate"] = 1700000100000
        snap1["R1"]["cdate"] = 1700000150000
        snap1["R1"]["tmdate"] = 1700000200000
        snap1["R1"]["mdate"] = 1700000250000
        # R2 only has cdate (no tcdate)
        snap1["R2"]["cdate"] = 1700005000000
        snap1["R2"]["mdate"] = 1700005500000
        # Add R3 with no OpenReview timestamps at all -> falls back to sync/recorded_at
        snap1["R3"] = {
            "id": "R3",
            "replyto": "P1",
            "invitations": ["aclweb.org/ACL/ARR/2026/-/Official_Review"],
            "signatures": ["aclweb.org/ACL/ARR/2026/Reviewer_C3"],
            "content": {"overall_assessment": {"value": "3.0: Borderline"}},
        }
        with self.db:
            sh.record_snapshot_score_changes(self.db, "P1", None, snap1, recorded_at=1700099999.0)

        hist1 = sh.load_score_history(self.db, "P1")
        by_rev = {}
        for item in hist1:
            by_rev.setdefault(item["review_id"], []).append(item)
        # R1 initial uses tcdate (not cdate, not tmdate, not sync time)
        self.assertTrue(all(it["recorded_at"] == 1700000100.0 for it in by_rev["R1"]))
        self.assertTrue(all(it["time_source"] == "openreview" for it in by_rev["R1"]))
        # R2 initial uses cdate
        self.assertTrue(all(it["recorded_at"] == 1700005000.0 for it in by_rev["R2"]))
        self.assertTrue(all(it["time_source"] == "openreview" for it in by_rev["R2"]))
        # R3 falls back to recorded_at with time_source='sync'
        self.assertEqual(by_rev["R3"][0]["recorded_at"], 1700099999.0)
        self.assertEqual(by_rev["R3"][0]["time_source"], "sync")
        # Strict descending timestamp order: R3 (1700099999) > R2 (1700005000) > R1 (1700000100)
        self.assertEqual([it["review_id"] for it in hist1[:1]], ["R3"])
        self.assertEqual(hist1[-1]["review_id"], "R1")

        # Now R1 updates score at tmdate=1700010000s (mdate=1700010500s)
        snap2 = json.loads(json.dumps(snap1))
        snap2["R1"]["content"]["overall_assessment"]["value"] = "4.5: Very good"
        snap2["R1"]["tmdate"] = 1700010000000
        snap2["R1"]["mdate"] = 1700010500000
        with self.db:
            inserted = sh.record_snapshot_score_changes(self.db, "P1", snap1, snap2, recorded_at=1700200000.0)
        self.assertEqual(len(inserted), 1)
        self.assertEqual(inserted[0]["change_type"], "updated")
        self.assertEqual(inserted[0]["recorded_at"], 1700010000.0)
        self.assertEqual(inserted[0]["time_source"], "openreview")

        # Reject invalid/bool timestamps cleanly
        ts, src = sh.resolve_note_event_timestamp(
            {"tcdate": True, "cdate": -5, "tmdate": "invalid", "mdate": 0},
            change_type="initial",
            fallback_ts=12345.0,
        )
        self.assertEqual((ts, src), (12345.0, "sync"))

    def test_legacy_db_backfill_silent_snapshot_upgrade_and_text_edit_guard(self):
        import sqlite3
        legacy_path = str(Path(self.tmp.name) / "legacy.sqlite3")
        raw_db = sqlite3.connect(legacy_path)
        try:
            # Create pre-upgrade schema (no time_source column) with snapshots having only mdate
            raw_db.executescript(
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
                    change_type TEXT NOT NULL
                );
                """
            )
            legacy_snap = _make_arr_snapshot("3.5: Fairly good", "3: Acceptable", rating2="4.0: Good")
            legacy_snap["R1"]["mdate"] = 1700002000000
            legacy_snap["R2"]["mdate"] = 1700003000000
            raw_db.execute("INSERT INTO snapshots VALUES (?, ?)", ("P1", w.canonical(legacy_snap)))
            # Legacy sync-timed rows:
            # R1: initial synced at 1700005000, updated synced at 1700006000 (later R1 text edited at 1700090000 -> guard!)
            # R2: initial synced at 1700005000 (never updated)
            raw_db.executemany(
                """INSERT INTO score_history (
                    paper, recorded_at, review_id, reviewer, field, label, role,
                    old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    ("P1", 1700005000.0, "R1", "Reviewer A1", "overall_assessment", "综合评估", "primary", None, 3.0, None, "3.0", 5.0, "initial"),
                    ("P1", 1700005000.0, "R1", "Reviewer A1", "soundness", "可靠性", "subscore", None, 3.0, None, "3.0", 5.0, "initial"),
                    ("P1", 1700006000.0, "R1", "Reviewer A1", "overall_assessment", "综合评估", "primary", 3.0, 3.5, "3.0", "3.5", 5.0, "updated"),
                    ("P1", 1700005000.0, "R2", "Reviewer B2", "overall_assessment", "综合评估", "primary", None, 4.0, None, "4.0", 5.0, "initial"),
                ],
            )
            raw_db.commit()

            # 1) Read-only load BEFORE migration still works and backfills R2 initial from mdate in-memory
            ro_hist = sh.load_score_history(raw_db, "P1", snapshot=legacy_snap)
            r2_ro = next(it for it in ro_hist if it["review_id"] == "R2")
            self.assertEqual(r2_ro["recorded_at"], 1700003000.0)
            self.assertEqual(r2_ro["time_source"], "openreview_fallback")
        finally:
            raw_db.close()

        # 2) Opening via connect() migrates schema and persists initial fallback for R2 (not updated)
        migrated_db = w.connect(legacy_path)
        try:
            hist_after_init = sh.load_score_history(migrated_db, "P1")
            r2_init = next(it for it in hist_after_init if it["review_id"] == "R2")
            self.assertEqual(r2_init["recorded_at"], 1700003000.0)
            self.assertEqual(r2_init["time_source"], "openreview_fallback")
            # R1 updated safely backfilled from mdate (1700002000 <= 1700006000 + 300? Wait: R1 initial is still 1700005000, so 1700002000 < 1700005000 is skipped to preserve order!)
            r1_upd = next(it for it in hist_after_init if it["review_id"] == "R1" and it["change_type"] == "updated")
            self.assertEqual(r1_upd["recorded_at"], 1700006000.0)

            # 3) Next poll fetches upgraded snapshot with tcdate/cdate/tmdate ONLY (no content changes)
            upgraded_snap = json.loads(json.dumps(legacy_snap))
            upgraded_snap["R1"]["tcdate"] = 1700001000000
            upgraded_snap["R1"]["cdate"] = 1700001000000
            upgraded_snap["R1"]["tmdate"] = 1700005900000  # 100s before sync_time 1700006000 -> safe to backfill!
            upgraded_snap["R2"]["tcdate"] = 1700002500000  # Refines R2 from mdate (3000) to true tcdate (2500)!
            upgraded_snap["R2"]["cdate"] = 1700002500000
            upgraded_snap["R2"]["tmdate"] = 1700003000000

            outcome = w.observe(migrated_db, "P1", upgraded_snap)
            self.assertEqual(outcome, {"changed": False, "notified": False, "silent_resync": False})
            self.assertEqual(migrated_db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

            hist_final = sh.load_score_history(migrated_db, "P1")
            self.assertEqual(len(hist_final), 4)  # No duplicate rows
            r1_inits = [it for it in hist_final if it["review_id"] == "R1" and it["change_type"] == "initial"]
            self.assertTrue(all(it["recorded_at"] == 1700001000.0 and it["time_source"] == "openreview" for it in r1_inits))
            r1_upd2 = next(it for it in hist_final if it["review_id"] == "R1" and it["change_type"] == "updated")
            self.assertEqual(r1_upd2["recorded_at"], 1700005900.0)
            self.assertEqual(r1_upd2["time_source"], "openreview")
            r2_final = next(it for it in hist_final if it["review_id"] == "R2")
            self.assertEqual(r2_final["recorded_at"], 1700002500.0)
            self.assertEqual(r2_final["time_source"], "openreview")

            # 4) Text-only edit guard: if a legacy updated row has tmdate WAY AFTER its sync time, do not corrupt it
            with migrated_db:
                migrated_db.execute(
                    """INSERT INTO score_history (
                        paper, recorded_at, review_id, reviewer, field, label, role,
                        old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type, time_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    ("P1", 1700007000.0, "R2", "Reviewer B2", "overall_assessment", "综合评估", "primary", 4.0, 4.5, "4.0", "4.5", 5.0, "updated", "sync"),
                )
                late_text_edit_snap = json.loads(json.dumps(upgraded_snap))
                late_text_edit_snap["R2"]["tmdate"] = 1700099000000  # 92000s after sync time -> text edit!
                sh.backfill_score_history_timestamps(migrated_db, "P1", late_text_edit_snap)
            r2_upd = next(it for it in sh.load_score_history(migrated_db, "P1") if it["review_id"] == "R2" and it["change_type"] == "updated")
            self.assertEqual(r2_upd["recorded_at"], 1700007000.0)
            self.assertEqual(r2_upd["time_source"], "sync")
        finally:
            migrated_db.close()

    def test_mixed_timestamp_backfill_and_real_edit_only_reports_changed_review(self):
        from app.feishu_cards import content_change_blocks
        before = _make_arr_snapshot("3.5: Fairly good", "3: Acceptable", rating2="4.0: Good")
        after = json.loads(json.dumps(before))
        # R1 only gains tcdate/cdate/tmdate (no real change)
        after["R1"]["tcdate"] = 1700000100000
        after["R1"]["cdate"] = 1700000100000
        after["R1"]["tmdate"] = 1700000100000
        # R2 actually edits summary text and gains timestamps
        after["R2"]["tcdate"] = 1700000200000
        after["R2"]["tmdate"] = 1700009000000
        after["R2"]["mdate"] = 1700009000000
        after["R2"]["content"]["summary"]["value"] = "Updated summary after rebuttal."

        blocks = content_change_blocks("P1", before, after)
        joined = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("Reviewer B2", joined)
        self.assertNotIn("Reviewer A1", joined)
        desc = w.describe_change("P1", before, after)
        self.assertIn("R2", desc)
        self.assertNotIn("R1", desc)

    def test_ensure_columns_tolerates_concurrent_duplicate_column_error(self):
        class RacingDb:
            def execute(self, sql, params=()):
                if sql.startswith("PRAGMA table_info"):
                    class _Cur:
                        def fetchall(self):
                            return [(0, "id", "INTEGER", 0, None, 1)]
                    return _Cur()
                if "ADD COLUMN time_source" in sql:
                    raise sqlite3.OperationalError("duplicate column name: time_source")
                raise AssertionError(f"Unexpected SQL: {sql}")

        # Must not raise on concurrent duplicate column migration
        sh._ensure_columns(RacingDb())

    def test_paper_details_timestamp_fallback_ignores_non_finite_and_invalid_values(self):
        from app.paper_details import build_paper_details

        snap = _make_arr_snapshot("4.0: Good", "4: Strong")
        snap["R1"]["tmdate"] = float("nan")
        snap["R1"]["mdate"] = True
        snap["R1"]["tcdate"] = -5
        snap["R1"]["cdate"] = 1700002500000
        details = build_paper_details("P1", snap)
        r1 = next(n for n in details["notes"] if n["id"] == "R1")
        self.assertEqual(r1["modified_at"], 1700002500.0)

        snap2 = _make_arr_snapshot("4.0: Good", "4: Strong")
        snap2["R1"]["tmdate"] = float("inf")
        snap2["R1"]["mdate"] = 1700003300000
        details2 = build_paper_details("P1", snap2)
        r1_2 = next(n for n in details2["notes"] if n["id"] == "R1")
        self.assertEqual(r1_2["modified_at"], 1700003300.0)

    def test_load_score_history_backfills_full_rows_before_applying_limit(self):
        db = sqlite3.connect(":memory:")
        try:
            sh.initialize(db)
            # Seed 6 legacy sync rows across two reviews; R_OLD sits below limit=3 by legacy sync ts,
            # but its real OpenReview timestamp (1700099999) is actually the NEWEST event!
            rows = [
                ("P1", 1700001000.0, "R_OLD", "Reviewer Old", "overall_assessment", "Overall", "primary", None, 4.0, None, "4.0", 5.0, "initial", "sync"),
                ("P1", 1700002000.0, "R_A", "Reviewer A", "overall_assessment", "Overall", "primary", None, 3.0, None, "3.0", 5.0, "initial", "sync"),
                ("P1", 1700003000.0, "R_B", "Reviewer B", "overall_assessment", "Overall", "primary", None, 3.5, None, "3.5", 5.0, "initial", "sync"),
                ("P1", 1700004000.0, "R_C", "Reviewer C", "overall_assessment", "Overall", "primary", None, 4.0, None, "4.0", 5.0, "initial", "sync"),
                ("P1", 1700005000.0, "R_D", "Reviewer D", "overall_assessment", "Overall", "primary", None, 4.5, None, "4.5", 5.0, "initial", "sync"),
            ]
            with db:
                db.executemany(
                    """INSERT INTO score_history (
                        paper, recorded_at, review_id, reviewer, field, label, role,
                        old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type, time_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    rows,
                )
            snap = {
                "R_OLD": {"id": "R_OLD", "tcdate": 1700099999000, "tmdate": 1700099999000},
                "R_A": {"id": "R_A", "tcdate": 1700002000000, "tmdate": 1700002000000},
                "R_B": {"id": "R_B", "tcdate": 1700003000000, "tmdate": 1700003000000},
                "R_C": {"id": "R_C", "tcdate": 1700004000000, "tmdate": 1700004000000},
                "R_D": {"id": "R_D", "tcdate": 1700005000000, "tmdate": 1700005000000},
            }
            top3 = sh.load_score_history(db, "P1", limit=3, snapshot=snap)
            self.assertEqual(len(top3), 3)
            self.assertEqual(top3[0]["review_id"], "R_OLD")
            self.assertEqual(top3[0]["recorded_at"], 1700099999.0)
            self.assertEqual(top3[0]["time_source"], "openreview")
        finally:
            db.close()


class ScoreHistoryAndExportApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(self.tmp.name)
        self.cm = TestClient(self.app)
        self.client = self.cm.__enter__()
        self.assertEqual(
            self.client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
            200,
        )
        # Seed config with paper P1 and run two observations to populate score_history
        store = self.app.state.store
        with store.lock:
            store.data["config"] = {
                "papers": ["P1"],
                "paper_metadata": {
                    "P1": {"id": "P1", "title": "Universal OpenReview Monitoring", "venue": "ACL ARR 2026", "venue_id": "aclweb.org/ACL/ARR/2026"}
                },
                "paper_accounts": {"P1": None},
            }
            store.save()
        db = w.connect(str(Path(self.tmp.name) / "monitor.sqlite3"))
        try:
            w.observe(db, "P1", _make_arr_snapshot("3.5: Fairly good", "3: Acceptable"))
            w.observe(
                db,
                "P1",
                _make_arr_snapshot("4.5: Very good", "4: Strong", rating2="4.0: Good", with_reply=True, with_decision=True),
            )
        finally:
            db.close()

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_state_and_details_include_score_delta_history_and_trajectories(self):
        state = self.client.get("/api/state").json()
        mon = next(m for m in state["monitors"] if m["id"] == "P1")
        self.assertIsNotNone(mon["recent_score_delta"])
        self.assertEqual(mon["recent_score_delta"]["delta"], 1.0)
        self.assertEqual(mon["recent_score_delta"]["reviewer"], "Reviewer A1")

        details = self.client.get("/api/monitors/P1/details").json()
        self.assertGreaterEqual(len(details["score_history"]), 4)
        self.assertEqual(details["score_trajectories"]["R1"]["overall_assessment"]["values"], [3.5, 4.5])
        self.assertEqual(details["score_trajectories"]["R1"]["soundness"]["values"], [3.0, 4.0])

    def test_export_rebuttal_markdown_zh_en_and_download_header(self):
        # Legacy "zh" maps transparently to "zh-CN"
        r_zh = self.client.get("/api/monitors/P1/export?format=markdown&lang=zh")
        self.assertEqual(r_zh.status_code, 200)
        data_zh = r_zh.json()
        self.assertEqual(data_zh["lang"], "zh-CN")
        self.assertTrue(data_zh["filename"].endswith("-zh-CN.md"))
        md_zh = data_zh["markdown"]
        for expected in (
            "# Universal OpenReview Monitoring",
            "## 1. 论文元信息",
            "## 2. 多维评分总览",
            "3.5 → 4.5",
            "Reviewer A1",
            "Reviewer B2",
            "Response to Reviewer A1",
            "Reviewers converged positively",
            "Rebuttal Checklist 模板",
        ):
            self.assertIn(expected, md_zh)

        # English download export
        r_en = self.client.get("/api/monitors/P1/export?format=markdown&lang=en&download=1")
        self.assertEqual(r_en.status_code, 200)
        self.assertIn("text/markdown", r_en.headers["content-type"])
        self.assertIn("attachment; filename=", r_en.headers["content-disposition"])
        self.assertIn("## 1. Paper Metadata", r_en.text)
        self.assertIn("## 2. Multi-Dimensional Score Overview", r_en.text)
        self.assertIn("Rebuttal Checklist Template", r_en.text)
        self.assertIn("3.5 → 4.5", r_en.text)

        # Invalid format
        r_bad = self.client.get("/api/monitors/P1/export?format=pdf")
        self.assertEqual(r_bad.status_code, 400)


if __name__ == "__main__":
    unittest.main()
