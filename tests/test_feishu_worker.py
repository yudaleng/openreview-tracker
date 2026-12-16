import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

from app import feishu_worker as w


def snapshot(score="6"):
    return {"paper": {"id": "paper", "content": {"title": {"value": "A paper"}}},
            "review": {"id": "review", "content": {"rating": {"value": score}},
                       "invitations": ["Venue/Official_Review"]}}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "state.sqlite3")
        self.db = w.connect(self.path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_initial_baseline_unchanged_and_restart(self):
        w.observe(self.db, "paper", snapshot(), lang="zh-CN")
        sent = []
        with patch.object(w.stop, "wait"):
            w.deliver(self.db, sent.append)
        self.assertEqual(len(sent), 1)
        self.assertIn("监控已就绪", sent[0])
        self.db.close()
        self.db = w.connect(self.path)
        w.observe(self.db, "paper", snapshot())
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_failed_delivery_survives_restart_and_does_not_lose_change(self):
        w.observe(self.db, "paper", snapshot())
        self.db.execute("DELETE FROM outbox")
        self.db.commit()
        w.observe(self.db, "paper", snapshot("8"))
        sender = MagicMock(side_effect=RuntimeError("offline"))
        w.deliver(self.db, sender, now=100)
        self.db.close()
        self.db = w.connect(self.path)
        sent = []
        w.deliver(self.db, sent.append, now=110)
        self.assertEqual(sent, [])
        with patch.object(w.stop, "wait"):
            w.deliver(self.db, sent.append, now=131)
        self.assertEqual(len(sent), 1)
        self.assertIn("6 → 8", sent[0])
        w.observe(self.db, "paper", snapshot("8"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_content_changes_without_edit_timestamp_and_new_comments(self):
        old = snapshot()
        new = snapshot("9")
        new["comment"] = {"id": "comment", "content": {"comment": {"value": "Response"}},
                          "invitations": ["Venue/Official_Comment"]}
        text = w.describe_change("paper", old, new)
        self.assertIn("6 → 9", text)
        self.assertIn("Official_Comment", text)
        self.assertIn("Response", text)

    def test_removed_notes_and_fields_and_length_limit(self):
        text = w.describe_change("paper", snapshot(), {"paper": {"id": "paper", "content": {}}}, lang="zh-CN")
        self.assertIn("不再可见", text)
        self.assertIn("移除字段", text)
        new = snapshot()
        new["review"]["content"] = {str(i): "中" * 500 for i in range(100)}
        self.assertLess(len(w.describe_change("paper", {}, new).encode()), 20000)

    def test_incomplete_fetch_leaves_state_unchanged(self):
        w.observe(self.db, "paper", snapshot())
        with self.assertRaises(ValueError):
            w.observe(self.db, "paper", {})
        self.assertEqual(json.loads(self.db.execute("SELECT body FROM snapshots").fetchone()[0]), snapshot())

    def test_outbox_and_snapshot_are_atomic(self):
        self.db.execute("CREATE TRIGGER fail BEFORE INSERT ON snapshots BEGIN SELECT RAISE(ABORT, 'test'); END")
        with self.assertRaises(Exception):
            w.observe(self.db, "paper", snapshot())
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_feishu_signing_and_application_error(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b'{"code": 0}'
        with patch.dict(os.environ, {"FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/test", "FEISHU_SECRET": "secret"}), patch.object(w.time, "time", return_value=100), patch.object(w, "urlopen", return_value=response) as mocked:
            w.send_feishu("test")
            payload = json.loads(mocked.call_args.args[0].data)
            expected = base64.b64encode(hmac.new(b"100\nsecret", b"", hashlib.sha256).digest()).decode()
            self.assertEqual(payload["sign"], expected)
            self.assertEqual(payload["msg_type"], "interactive")
            self.assertEqual(payload["card"]["schema"], "2.0")
            response.__enter__.return_value.read.return_value = b'{"code": 19021}'
            with self.assertRaises(RuntimeError):
                w.send_feishu("test")

    def test_paper_id_validation(self):
        self.assertEqual(w.paper_id("https://openreview.net/forum?id=abc_123&noteId=foo"), "abc_123")
        with self.assertRaises(ValueError):
            w.paper_id("https://example.com/?id=abc")

    def test_actual_sdk_note_serialization_and_paginated_fetch(self):
        import openreview
        root = openreview.api.Note(
            id="paper",
            forum="paper",
            cdate=1700000000000,
            tcdate=1700000000000,
            mdate=1700000005000,
            tmdate=1700000005000,
            content={"title": {"value": "Title"}},
        )
        review = openreview.api.Note(
            id="review",
            forum="paper",
            replyto="paper",
            cdate=1700000105000,
            tcdate=1700000100000,
            mdate=1700000205000,
            tmdate=1700000200000,
            content={"rating": {"value": "7"}},
            invitations=["Venue/Official_Review"],
        )
        with patch("app.openreview_sessions.ReadClient") as read_client_cls:
            client = read_client_cls.return_value
            client.get_note.return_value = root
            client.get_all_notes.return_value = [root, review]
            result = w.fetch_snapshot("paper")
            client.get_all_notes.assert_called_once_with(forum="paper")
            self.assertEqual(result["review"]["content"]["rating"]["value"], "7")
            # openreview-py's Note.to_json() omits tcdate/tmdate; verify fetch_snapshot preserves them
            self.assertEqual(result["review"]["tcdate"], 1700000100000)
            self.assertEqual(result["review"]["cdate"], 1700000105000)
            self.assertEqual(result["review"]["tmdate"], 1700000200000)
            self.assertEqual(result["review"]["mdate"], 1700000205000)
            client.get_all_notes.side_effect = RuntimeError("offline")
            with self.assertRaises(RuntimeError):
                w.fetch_snapshot("paper")


if __name__ == "__main__":
    unittest.main()
