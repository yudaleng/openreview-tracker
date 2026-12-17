"""Tests for unified multi-channel notifiers, SSRF guards, secret masking, outbox isolation, and desktop events."""
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from app import feishu_worker as w
from app import milestone_reminders as mr
from app import notifiers as n
from app.feishu_cards import encode_card, update_cards
from app.monitor_web import Store, create_app


CSRF = {"X-Monitor-Request": "1"}


def _mock_http_response(body: bytes = b'{"code":0,"ok":true,"errcode":0}', status: int = 200):
    resp = MagicMock()
    resp.status = status
    resp.read.return_value = body
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


def _sample_event():
    return {
        "kind": "score_change",
        "title": "OpenReview Tracker · 评审评分更新",
        "body": "Reviewer <A> changed rating 4 → 6 & added comments",
        "paper_id": "PaperXYZ",
        "paper_title": "Test Paper <Title>",
        "venue": "ICLR 2027",
        "url": "https://openreview.net/forum?id=PaperXYZ",
        "route": "/papers/PaperXYZ",
        "severity": "warning",
        "fields": [{"name": "最新均分", "value": "5.50 / 10 (2人)"}],
        "timestamp": 1700000000.0,
    }


class NotifierPayloadsAndSecurityTests(unittest.TestCase):
    def test_all_nine_channel_payloads_and_signatures(self):
        ev = _sample_event()

        # 1. Feishu signing
        feishu_payload = n.build_feishu_payload(ev["body"], "feishu-sec", now=1700000000)
        expected_feishu = base64.b64encode(
            hmac.new(b"1700000000\nfeishu-sec", b"", hashlib.sha256).digest()
        ).decode()
        self.assertEqual(feishu_payload["sign"], expected_feishu)
        self.assertEqual(feishu_payload["card"]["schema"], "2.0")

        # 2. Email (EmailMessage plain + HTML)
        email_msg = n.build_email_message(
            ev,
            {"from_addr": "bot@example.org", "to_addrs": ["a@example.org", "b@example.org"]},
        )
        self.assertEqual(email_msg["From"], "bot@example.org")
        self.assertIn("a@example.org", email_msg["To"])
        self.assertEqual(len(email_msg.get_payload()), 2)
        self.assertIn("&lt;A&gt;", email_msg.get_payload()[1].get_content())

        # 3. Telegram HTML escaping
        tg = n.build_telegram_payload(ev, "12345678")
        self.assertEqual(tg["parse_mode"], "HTML")
        self.assertEqual(tg["chat_id"], "12345678")
        self.assertIn("Reviewer &lt;A&gt;", tg["text"])
        self.assertIn("&amp;", tg["text"])

        # 4. Discord Rich Embed
        dc = n.build_discord_payload(ev)
        self.assertEqual(dc["embeds"][0]["color"], n.SEVERITY_COLORS["warning"])
        self.assertEqual(dc["embeds"][0]["url"], ev["url"])
        self.assertEqual(dc["embeds"][0]["fields"][0]["name"], "最新均分")

        # 5. Slack Block Kit
        sl = n.build_slack_payload(ev)
        self.assertEqual(sl["blocks"][0]["type"], "header")
        self.assertTrue(any(b["type"] == "section" for b in sl["blocks"]))

        # 6. DingTalk HMAC-SHA256 signing & Markdown
        dt_url = n.sign_dingtalk_url(
            "https://oapi.dingtalk.com/robot/send?access_token=tok123",
            "SEC_test_secret",
            now=1700000000.0,
        )
        qs = parse_qs(urlparse(dt_url).query)
        self.assertEqual(qs["timestamp"][0], "1700000000000")
        expected_dt = base64.b64encode(
            hmac.new(b"SEC_test_secret", b"1700000000000\nSEC_test_secret", hashlib.sha256).digest()
        ).decode()
        self.assertEqual(qs["sign"][0], expected_dt)
        dt_payload = n.build_dingtalk_payload(ev)
        self.assertEqual(dt_payload["msgtype"], "markdown")

        # 7. WeCom Markdown
        wc = n.build_wecom_payload(ev)
        self.assertEqual(wc["msgtype"], "markdown")
        self.assertIn(ev["url"], wc["markdown"]["content"])

        # 8. Bark JSON
        bk = n.build_bark_payload(ev, {"device_key": "devkey999", "group": "Papers"})
        self.assertEqual(bk["device_key"], "devkey999")
        self.assertEqual(bk["group"], "Papers")
        self.assertEqual(bk["url"], ev["url"])

        # 9. Generic Webhook + X-OpenReview-Tracker-Signature
        raw, headers = n.build_webhook_payload(ev, "whsec_123", now=1700000000)
        expected_sig = "sha256=" + hmac.new(b"whsec_123", raw, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-OpenReview-Tracker-Signature"], expected_sig)
        self.assertEqual(headers["X-OpenReview-Tracker-Event"], "score_change")
        parsed_body = json.loads(raw.decode("utf-8"))
        self.assertEqual(parsed_body["paper_id"], "PaperXYZ")

    def test_send_channel_transports_all_nine_channels(self):
        msg = n.make_test_message("UnitTest")
        http_channels = [
            ("feishu", {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/abc123", "secret": "s1"}, b'{"code":0}'),
            ("telegram", {"bot_token": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234", "chat_id": "-1001"}, b'{"ok":true}'),
            ("discord", {"webhook_url": "https://discord.com/api/webhooks/111/tok"}, b""),
            ("slack", {"webhook_url": "https://hooks.slack.com/services/T0/B0/XXX"}, b"ok"),
            ("dingtalk", {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=abc", "secret": "SEC1"}, b'{"errcode":0}'),
            ("wecom", {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc"}, b'{"errcode":0}'),
            ("bark", {"server_url": "https://api.day.app", "device_key": "dev123", "group": "OR"}, b'{"code":200}'),
            ("webhook", {"url": "https://hooks.example.org/openreview", "secret": "whs"}, b'{"received":true}'),
        ]
        for ctype, cfg, resp_body in http_channels:
            with self.subTest(channel=ctype):
                calls = []
                def fake_open(req, timeout=20):
                    calls.append((req.full_url, req.data, dict(req.header_items())))
                    return _mock_http_response(resp_body, status=200)
                n.send_channel({"type": ctype, "config": cfg}, msg, urlopen_fn=fake_open, verify_dns=False, now=1700000000)
                self.assertEqual(len(calls), 1)

        # Email SSL & STARTTLS
        for use_ssl in (True, False):
            with self.subTest(email_ssl=use_ssl):
                mock_client = MagicMock()
                mock_client.__enter__.return_value = mock_client
                mock_client.has_extn.return_value = True
                cls = MagicMock(return_value=mock_client)
                cfg = {
                    "host": "smtp.example.org",
                    "port": 465 if use_ssl else 587,
                    "username": "user@example.org",
                    "password": "app-password",
                    "from_addr": "user@example.org",
                    "to_addrs": ["dest@example.org"],
                    "use_ssl": use_ssl,
                }
                n.send_channel(
                    {"type": "email", "config": cfg},
                    msg,
                    smtp_ssl_cls=cls,
                    smtp_cls=cls,
                    verify_dns=False,
                )
                mock_client.login.assert_called_once_with("user@example.org", "app-password")
                mock_client.send_message.assert_called_once()
                if not use_ssl:
                    mock_client.starttls.assert_called_once()

    def test_ssrf_and_scheme_validation_blocks_private_targets(self):
        bad_urls = [
            "http://hooks.example.org/notify",
            "https://127.0.0.1/hook",
            "https://localhost/hook",
            "https://10.0.0.1/hook",
            "https://172.16.0.2/hook",
            "https://192.168.1.5/hook",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/hook",
            "file:///etc/passwd",
            "https://user:pass@hooks.example.org/hook",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    n.validate_and_normalize_channel_config("webhook", {"url": url})

        # DNS rebinding check at delivery time
        fake_addrinfo = [(2, 1, 6, "", ("172.16.0.2", 443))]
        with patch.object(n.socket, "getaddrinfo", return_value=fake_addrinfo):
            with self.assertRaises(n.NotificationDeliveryError) as ctx:
                n.send_channel(
                    {"type": "webhook", "config": {"url": "https://hooks.example.org/cb"}},
                    "hello",
                    verify_dns=True,
                )
            self.assertEqual(ctx.exception.category, "ssrf_blocked")

        # SMTP private host and header injection rejected
        with self.assertRaises(ValueError):
            n.validate_and_normalize_channel_config(
                "email",
                {"host": "127.0.0.1", "port": 587, "from_addr": "a@example.org", "to_addrs": ["b@example.org"]},
            )
        with self.assertRaises(ValueError):
            n.validate_and_normalize_channel_config(
                "email",
                {"host": "smtp.example.org", "port": 587, "from_addr": "a@example.org\r\nBcc: evil@example.org", "to_addrs": ["b@example.org"]},
            )

    def test_masking_never_exposes_plaintext_secrets(self):
        secret_samples = [
            ("feishu", {"webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/secret-hook-token-999", "secret": "super-feishu-secret"}),
            ("email", {"host": "smtp.example.org", "port": 465, "username": "u@example.org", "password": "smtp-secret-password", "from_addr": "u@example.org", "to_addrs": ["r@example.org"], "use_ssl": True}),
            ("telegram", {"bot_token": "123456:SuperSecretTelegramBotTokenXYZ", "chat_id": "42"}),
            ("discord", {"webhook_url": "https://discord.com/api/webhooks/1234/SuperSecretDiscordToken"}),
            ("slack", {"webhook_url": "https://hooks.slack.com/services/T1/B2/SuperSecretSlackToken"}),
            ("dingtalk", {"webhook_url": "https://oapi.dingtalk.com/robot/send?access_token=SuperSecretDingToken", "secret": "SEC_SuperSecret"}),
            ("wecom", {"webhook_url": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=SuperSecretWeComKey"}),
            ("bark", {"server_url": "https://api.day.app", "device_key": "SuperSecretBarkKey", "group": "OR"}),
            ("webhook", {"url": "https://hooks.example.org/events?token=SuperSecretQueryToken", "secret": "SuperSecretWebhookHMAC"}),
        ]
        for ctype, cfg in secret_samples:
            masked = n.mask_channel({"id": f"{ctype}-1", "type": ctype, "name": ctype, "enabled": True, "config": cfg})
            dumped = json.dumps(masked)
            self.assertTrue(masked["secret_configured"])
            for field in n.SECRET_CONFIG_FIELDS[ctype]:
                self.assertNotIn(cfg[field], dumped, f"Plaintext secret leaked for {ctype}.{field}")


class MultiChannelOutboxAndDesktopEventsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "state.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_multi_channel_delivery_isolation_on_single_channel_failure(self):
        channels = [
            {"id": "ch-bad", "type": "discord", "enabled": True, "config": {"webhook_url": "https://discord.com/api/webhooks/1/bad"}},
            {"id": "ch-good", "type": "slack", "enabled": True, "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/good"}},
        ]
        with self.db:
            w.enqueue_messages(self.db, [n.make_test_message()], channels=channels, desktop_paper_id="P1", desktop_kind="score_change")

        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 2)

        delivered = []
        def fake_send_channel(ch, body, **kwargs):
            if ch["id"] == "ch-bad":
                raise n.NotificationDeliveryError("network_error", "discord down", channel_type="discord")
            delivered.append((ch["id"], body))

        with patch("app.notifiers.send_channel", side_effect=fake_send_channel), patch.object(w.stop, "wait"):
            w.deliver(self.db, now=1000, channels=channels)

        # ch-good succeeded while ch-bad failed and stayed queued with backoff
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0][0], "ch-good")
        remaining = self.db.execute("SELECT channel_id, attempts, next_try FROM outbox").fetchall()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0][0], "ch-bad")
        self.assertEqual(remaining[0][1], 1)
        self.assertGreater(remaining[0][2], 1000)

    def test_desktop_events_recorded_and_pruned_at_200(self):
        for i in range(215):
            n.record_desktop_event(
                self.db,
                paper_id=f"P{i}",
                kind="score_change",
                title=f"Event {i}",
                body=f"Body {i}",
                route=f"/papers/P{i}",
                created_at=1000 + i,
                commit=True,
            )
        count = self.db.execute("SELECT count(*) FROM desktop_events").fetchone()[0]
        self.assertEqual(count, n.DESKTOP_EVENTS_LIMIT)
        page = n.fetch_desktop_events(self.db, since_id=210, limit=50)
        self.assertEqual(page["latest_event_id"], 215)
        self.assertEqual([e["id"] for e in page["events"]], [211, 212, 213, 214, 215])

    def test_observe_writes_desktop_event(self):
        snap1 = {
            "P1": {"id": "P1", "content": {"title": {"value": "My Paper"}}},
            "R1": {"id": "R1", "content": {"rating": {"value": "5: Borderline"}}, "invitations": ["V/-/Official_Review"]},
        }
        w.observe(self.db, "P1", snap1)
        res = n.fetch_desktop_events(self.db, since_id=0)
        self.assertEqual(len(res["events"]), 1)
        self.assertEqual(res["events"][0]["kind"], "baseline")
        self.assertEqual(res["events"][0]["route"], "/papers/P1")

        snap2 = {
            "P1": {"id": "P1", "content": {"title": {"value": "My Paper"}}},
            "R1": {"id": "R1", "content": {"rating": {"value": "7: Accept"}}, "invitations": ["V/-/Official_Review"]},
        }
        w.observe(self.db, "P1", snap2)
        res2 = n.fetch_desktop_events(self.db, since_id=res["latest_event_id"])
        self.assertEqual(len(res2["events"]), 1)
        self.assertEqual(res2["events"][0]["kind"], "score_change")


class NotificationChannelsWebApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.app = create_app(self.tmp.name)
        self.cm = TestClient(self.app)
        self.client = self.cm.__enter__()
        self.assertEqual(
            self.client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
            200,
        )

    def tearDown(self):
        self.cm.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_legacy_feishu_config_maps_seamlessly_and_crud_never_leaks_secrets(self):
        # Configure via legacy /api/notifications
        r = self.client.post(
            "/api/notifications",
            json={
                "enabled": True,
                "webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/legacy-token-1234",
                "feishu_secret": "legacy-secret-xyz",
            },
            headers=CSRF,
        )
        self.assertEqual(r.status_code, 200)

        # Should seamlessly appear in /api/notifications/channels without plaintext secrets
        ch_resp = self.client.get("/api/notifications/channels")
        self.assertEqual(ch_resp.status_code, 200)
        body = ch_resp.json()
        self.assertEqual(len(body["channels"]), 1)
        ch = body["channels"][0]
        self.assertEqual(ch["id"], n.DEFAULT_FEISHU_CHANNEL_ID)
        self.assertEqual(ch["type"], "feishu")
        self.assertTrue(ch["enabled"])
        self.assertTrue(ch["config"]["webhook_configured"])
        self.assertTrue(ch["config"]["secret_configured"])
        self.assertNotIn("legacy-token-1234", ch_resp.text)
        self.assertNotIn("legacy-secret-xyz", ch_resp.text)

        # Create Telegram + Email + Webhook channels
        tg_resp = self.client.post(
            "/api/notifications/channels",
            json={
                "type": "telegram",
                "name": "My TG",
                "enabled": True,
                "config": {"bot_token": "987654:SecretBotTokenForUnitTests12345", "chat_id": "100200"},
            },
            headers=CSRF,
        )
        self.assertEqual(tg_resp.status_code, 200, tg_resp.text)
        tg_id = tg_resp.json()["channel"]["id"]
        self.assertNotIn("SecretBotTokenForUnitTests12345", tg_resp.text)

        # Update Telegram name without re-sending bot_token -> preserves stored secret
        upd_resp = self.client.put(
            f"/api/notifications/channels/{tg_id}",
            json={"name": "Renamed TG", "enabled": False, "config": {"chat_id": "100201"}},
            headers=CSRF,
        )
        self.assertEqual(upd_resp.status_code, 200)
        self.assertEqual(upd_resp.json()["channel"]["name"], "Renamed TG")
        self.assertFalse(upd_resp.json()["channel"]["enabled"])
        self.assertTrue(upd_resp.json()["channel"]["config"]["bot_token_configured"])

        # Test channel endpoint invokes send_channel
        with patch("app.monitor_web.send_channel") as mocked_send:
            t_resp = self.client.post(f"/api/notifications/channels/{tg_id}/test", headers=CSRF)
            self.assertEqual(t_resp.status_code, 200)
            mocked_send.assert_called_once()
            sent_ch = mocked_send.call_args.args[0]
            self.assertEqual(sent_ch["config"]["bot_token"], "987654:SecretBotTokenForUnitTests12345")

        # Delete Telegram channel
        del_resp = self.client.delete(f"/api/notifications/channels/{tg_id}", headers=CSRF)
        self.assertEqual(del_resp.status_code, 200)
        self.assertEqual(len(self.client.get("/api/notifications/channels").json()["channels"]), 1)

    def test_events_api_returns_incremental_desktop_events(self):
        # Empty DB initially
        r0 = self.client.get("/api/events")
        self.assertEqual(r0.status_code, 200)
        self.assertEqual(
            r0.json(),
            {"events": [], "latest_event_id": 0, "next_cursor": 0, "bootstrap_cursor": 0, "high_watermark": 0},
        )

        # Insert events into monitor.sqlite3
        db = w.connect(str(Path(self.tmp.name) / "monitor.sqlite3"))
        try:
            id1 = n.record_desktop_event(db, paper_id="P1", kind="new_review", title="New Review", body="Score 7", route="/papers/P1", commit=True)
            id2 = n.record_desktop_event(db, paper_id="P1", kind="score_change", title="Score Changed", body="7 → 8", route="/papers/P1", commit=True)
        finally:
            db.close()

        r1 = self.client.get("/api/events?since_id=0&limit=50")
        self.assertEqual(r1.status_code, 200)
        data1 = r1.json()
        self.assertEqual(data1["latest_event_id"], id2)
        self.assertEqual(len(data1["events"]), 2)

        r2 = self.client.get(f"/api/events?since_id={id1}&limit=50")
        data2 = r2.json()
        self.assertEqual(len(data2["events"]), 1)
        self.assertEqual(data2["events"][0]["id"], id2)
        self.assertEqual(data2["events"][0]["kind"], "score_change")


if __name__ == "__main__":
    unittest.main()
