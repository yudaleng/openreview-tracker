import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from app.monitor_web import create_app
from app.version import APP_VERSION, DEFAULT_GITHUB_REPO, check_latest_release, is_newer_version, parse_semver


class VersionHelpersTests(unittest.TestCase):
    def test_app_version_matches_pyproject(self):
        self.assertEqual(APP_VERSION, "0.1.5")
        self.assertEqual(DEFAULT_GITHUB_REPO, "yudaleng/openreview-tracker")

    def test_semver_comparison(self):
        self.assertEqual(parse_semver("v0.1.0"), (0, 1, 0, ""))
        self.assertTrue(is_newer_version("v0.2.0", "0.1.0"))
        self.assertTrue(is_newer_version("0.1.1", "0.1.0"))
        self.assertFalse(is_newer_version("0.1.0", "0.1.0"))
        self.assertFalse(is_newer_version("0.0.9", "0.1.0"))
        self.assertTrue(is_newer_version("0.1.0", "0.1.0-rc1"))
        self.assertFalse(is_newer_version("0.1.0-rc1", "0.1.0"))

    def test_check_latest_release_update_available(self):
        fake_resp = mock.Mock()
        fake_resp.status_code = 200
        fake_resp.json.return_value = {
            "tag_name": "v0.2.0",
            "html_url": "https://github.com/yudaleng/openreview-tracker/releases/tag/v0.2.0",
            "body": "New tray popover and custom selects",
            "published_at": "2026-12-16T00:00:00Z",
        }
        with mock.patch("requests.get", return_value=fake_resp):
            res = check_latest_release(current_version="0.1.0", repo_slug="yudaleng/openreview-tracker")
        self.assertTrue(res["update_available"])
        self.assertEqual(res["status"], "update_available")
        self.assertEqual(res["latest_version"], "0.2.0")
        self.assertIn("New tray popover", res["release_notes"])

    def test_check_latest_release_handles_404_as_up_to_date(self):
        fake_resp = mock.Mock()
        fake_resp.status_code = 404
        with mock.patch("requests.get", return_value=fake_resp):
            res = check_latest_release(current_version="0.1.0", repo_slug="yudaleng/openreview-tracker")
        self.assertFalse(res["update_available"])
        self.assertEqual(res["status"], "up_to_date")
        self.assertIsNone(res["error"])

    def test_check_latest_release_handles_network_error(self):
        import requests

        with mock.patch("requests.get", side_effect=requests.Timeout("timed out")):
            res = check_latest_release(current_version="0.1.0", repo_slug="yudaleng/openreview-tracker")
        self.assertFalse(res["update_available"])
        self.assertEqual(res["status"], "error")
        self.assertIn("Timeout", res["error"])


class VersionApiTests(unittest.TestCase):
    def test_state_and_version_check_endpoints_and_tray_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            static_dir = Path(tmp) / "static"
            static_dir.mkdir(parents=True)
            (static_dir / "index.html").write_text("<!doctype html><html><body>SPA</body></html>", encoding="utf-8")
            with mock.patch.dict("os.environ", {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": "tok123"}):
                app = create_app(directory=tmp, static_dir=static_dir)
                with TestClient(app) as client:
                    # /tray serves SPA HTML
                    tray_resp = client.get("/tray")
                    self.assertEqual(tray_resp.status_code, 200)
                    self.assertIn("SPA", tray_resp.text)

                    # Desktop bootstrap + /api/state exposes app_version
                    boot = client.post(
                        "/api/desktop/bootstrap",
                        json={"token": "tok123"},
                        headers={"X-Monitor-Request": "1"},
                    )
                    self.assertEqual(boot.status_code, 200)

                    sess = client.get("/api/session").json()
                    self.assertEqual(sess["app_version"], APP_VERSION)

                    st = client.get("/api/state").json()
                    self.assertEqual(st["app_version"], APP_VERSION)
                    self.assertTrue(st["repo_slug"])

                    fake_payload = {
                        "current_version": APP_VERSION,
                        "latest_version": APP_VERSION,
                        "update_available": False,
                        "status": "up_to_date",
                        "repo_slug": "yudaleng/openreview-tracker",
                        "release_url": "https://github.com/yudaleng/openreview-tracker/releases",
                        "release_notes": "",
                        "published_at": None,
                        "error": None,
                    }
                    with mock.patch("app.monitor_web.check_latest_release", return_value=fake_payload):
                        chk = client.get("/api/version/check")
                        self.assertEqual(chk.status_code, 200)
                        self.assertEqual(chk.json()["status"], "up_to_date")


if __name__ == "__main__":
    unittest.main()
