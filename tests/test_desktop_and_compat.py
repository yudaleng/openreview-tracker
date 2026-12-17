"""Tests for cross-platform compat layer, PyInstaller frozen dispatch, desktop auth, and CLI entry."""
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import desktop_entry, platform_compat, runtime_exec
from app.monitor_web import Store, create_app

HEADERS = {"X-Monitor-Request": "1"}


class PlatformCompatTests(unittest.TestCase):
    def test_advisory_file_lock_real_and_windows_simulated(self):
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "nested" / "test.lock"
            with platform_compat.advisory_file_lock(lock_path, exclusive=True):
                self.assertTrue(lock_path.exists())
            with platform_compat.advisory_file_lock(lock_path, exclusive=False):
                self.assertTrue(lock_path.exists())

            # Simulate Windows msvcrt locking with one transient contention retry.
            calls = []

            class FakeMsvcrt:
                LK_NBLCK = 2
                LK_UNLCK = 0

                @staticmethod
                def locking(fd, mode, nbytes):
                    calls.append((mode, nbytes))
                    if mode == FakeMsvcrt.LK_NBLCK and len(calls) == 1:
                        raise OSError("locked by another process")

            with patch.object(platform_compat, "_fcntl", None), patch.object(
                platform_compat, "_msvcrt", FakeMsvcrt
            ):
                with platform_compat.advisory_file_lock(lock_path, exclusive=True, timeout=2.0):
                    self.assertGreaterEqual(lock_path.stat().st_size, 1)
            self.assertEqual(calls[0], (FakeMsvcrt.LK_NBLCK, 1))
            self.assertEqual(calls[1], (FakeMsvcrt.LK_NBLCK, 1))
            self.assertEqual(calls[-1], (FakeMsvcrt.LK_UNLCK, 1))

            # Fallback lock path when neither fcntl nor msvcrt is available.
            with patch.object(platform_compat, "_fcntl", None), patch.object(platform_compat, "_msvcrt", None):
                with platform_compat.advisory_file_lock(lock_path, exclusive=True):
                    pass

    def test_alarm_guard_degrades_safely_off_main_thread_and_without_sigalrm(self):
        errors = []

        def worker():
            try:
                self.assertFalse(platform_compat.supports_sigalrm())
                with platform_compat.alarm_guard(30):
                    pass
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=2)
        self.assertEqual(errors, [])

        with patch.object(platform_compat, "supports_sigalrm", return_value=False):
            with platform_compat.alarm_guard(120):
                pass

    def test_sleep_wake_detection_and_schedule_adjustment(self):
        # Normal loop iteration (10s) does not trigger sleep/wake jump.
        self.assertEqual(platform_compat.detect_sleep_wake(1000.0, 1010.0, 100.0, 110.0, 300), 0.0)
        # Negative wall-clock NTP adjustment does not trigger false wake jump.
        self.assertEqual(platform_compat.detect_sleep_wake(2000.0, 1000.0, 100.0, 110.0, 300), 0.0)
        # Laptop slept 900s while monotonic only advanced 10s (> 2 * 300 = 600s).
        jump = platform_compat.detect_sleep_wake(1000.0, 1900.0, 100.0, 110.0, 300)
        self.assertAlmostEqual(jump, 900.0)

        next_checks = {"p1": 400.0, "p2": 2000.0}
        platform_compat.adjust_schedules_after_wake(next_checks, wall_delta=900.0, mono_delta=10.0)
        self.assertLess(next_checks["p1"], 110.0)  # Immediately due for catch-up
        self.assertAlmostEqual(next_checks["p2"], 1110.0)  # Long backoff reduced by slept gap

    def test_default_data_dir_per_os(self):
        mac = platform_compat.default_data_dir(platform_name="darwin", home="/Users/alice")
        self.assertEqual(mac, Path("/Users/alice/Library/Application Support/OpenReviewTracker"))

        win_env = platform_compat.default_data_dir(
            platform_name="win32", env={"APPDATA": "/Users/alice/AppData/Roaming"}, home="/Users/alice"
        )
        self.assertEqual(win_env, Path("/Users/alice/AppData/Roaming/OpenReviewTracker"))

        win_fallback = platform_compat.default_data_dir(platform_name="win32", env={}, home="/Users/alice")
        self.assertEqual(win_fallback, Path("/Users/alice/AppData/Roaming/OpenReviewTracker"))

        linux_xdg = platform_compat.default_data_dir(
            platform_name="linux", env={"XDG_DATA_HOME": "/home/alice/.xdg"}, home="/home/alice"
        )
        self.assertEqual(linux_xdg, Path("/home/alice/.xdg/openreview-tracker"))

        linux_default = platform_compat.default_data_dir(platform_name="linux", env={}, home="/Users/alice")
        self.assertEqual(linux_default, Path("/Users/alice/.local/share/openreview-tracker"))


class RuntimeExecAndEntryTests(unittest.TestCase):
    def test_build_subcommand_normal_vs_frozen(self):
        with patch.object(sys, "frozen", False, create=True):
            self.assertEqual(
                runtime_exec.build_subcommand("worker", "app.feishu_worker"),
                [sys.executable, "-m", "app.feishu_worker"],
            )
            self.assertEqual(
                runtime_exec.build_subcommand("probe-paper", "app.paper_probe", "abc123"),
                [sys.executable, "-m", "app.paper_probe", "abc123"],
            )

        with patch.object(sys, "frozen", True, create=True):
            self.assertEqual(
                runtime_exec.build_subcommand("worker", "app.feishu_worker"),
                [sys.executable, "--subcommand", "worker"],
            )
            self.assertEqual(
                runtime_exec.build_subcommand("check-paper", "app.feishu_worker", "--check-paper", "p1", "--silent"),
                [sys.executable, "--subcommand", "check-paper", "--check-paper", "p1", "--silent"],
            )

    def test_resolve_static_monitor_dir_in_frozen_meipass(self):
        with tempfile.TemporaryDirectory() as tmp:
            meipass = Path(tmp)
            target = meipass / "app" / "static" / "monitor"
            target.mkdir(parents=True)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("MONITOR_STATIC_DIR", None)
                with patch.object(sys, "frozen", True, create=True), patch.object(
                    sys, "_MEIPASS", str(meipass), create=True
                ):
                    self.assertEqual(runtime_exec.resolve_static_monitor_dir(), target)

    def test_desktop_entry_parse_args_and_subcommand_dispatch(self):
        with patch.dict(os.environ, {}, clear=True):
            args = desktop_entry.parse_main_args([])
            self.assertEqual(args.host, "127.0.0.1")
            self.assertEqual(args.port, 8766)
            self.assertFalse(args.desktop_mode)
            self.assertEqual(Path(args.data_dir), platform_compat.default_data_dir())

            desk_args = desktop_entry.parse_main_args(["--desktop-mode", "--data-dir", "/tmp/orm-test"])
            self.assertTrue(desk_args.desktop_mode)
            self.assertEqual(desk_args.port, 0)
            self.assertEqual(desk_args.data_dir, "/tmp/orm-test")

        with patch("app.paper_probe.run") as mock_probe:
            orig_argv = list(sys.argv)
            try:
                desktop_entry.main(["--subcommand", "probe-paper", "paper42"])
                mock_probe.assert_called_once()
                self.assertEqual(sys.argv, ["app.paper_probe", "paper42"])
            finally:
                sys.argv = orig_argv

        with patch("app.feishu_worker.main") as mock_worker:
            orig_argv = list(sys.argv)
            try:
                desktop_entry.main(["--subcommand", "check-paper", "paper42", "--silent"])
                mock_worker.assert_called_once()
                self.assertEqual(sys.argv, ["app.feishu_worker", "--check-paper", "paper42", "--silent"])
            finally:
                sys.argv = orig_argv


class DesktopAuthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patcher = patch("app.monitor_web.Supervisor.start")
        self.start = self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        self.tmp.cleanup()

    def test_bootstrap_returns_404_outside_desktop_mode(self):
        env_clean = {k: v for k, v in os.environ.items() if k not in {"MONITOR_DESKTOP_MODE", "MONITOR_DESKTOP_TOKEN"}}
        with patch.dict(os.environ, env_clean, clear=True):
            with TestClient(create_app(self.tmp.name)) as client:
                sess = client.get("/api/session").json()
                self.assertFalse(sess["desktop_mode"])
                self.assertFalse(sess["authenticated"])

                res = client.post("/api/desktop/bootstrap", json={"token": "anything"}, headers=HEADERS)
                self.assertEqual(res.status_code, 404)

                res_hdr = client.get("/api/state", headers={"X-Monitor-Desktop-Token": "anything"})
                self.assertEqual(res_hdr.status_code, 401)

    def test_desktop_bootstrap_and_direct_token_access_and_toggle(self):
        secret_token = "desktop-test-token-0123456789abcdef"
        with patch.dict(
            os.environ,
            {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": secret_token},
            clear=False,
        ):
            with TestClient(create_app(self.tmp.name)) as client:
                # Wrong token -> 401
                bad = client.post("/api/desktop/bootstrap", json={"token": "wrong-token"}, headers=HEADERS)
                self.assertEqual(bad.status_code, 401)
                self.assertEqual(client.get("/api/state").status_code, 401)

                # Correct token -> 200 + HttpOnly cookie + auto-initialized store
                ok = client.post("/api/desktop/bootstrap", json={"token": secret_token}, headers=HEADERS)
                self.assertEqual(ok.status_code, 200)
                self.assertTrue(ok.json()["authenticated"])
                self.assertTrue(ok.json()["desktop_mode"])
                self.assertIn("monitor_session=", ok.headers.get("set-cookie", ""))
                self.assertIn("httponly", ok.headers.get("set-cookie", "").lower())

                # Cookie now authenticates /api/state and reports desktop_mode=True
                st = client.get("/api/state")
                self.assertEqual(st.status_code, 200)
                body = st.json()
                self.assertTrue(body["desktop_mode"])
                self.assertEqual(body["data_dir"], self.tmp.name)

                # Password login against desktop-initialized admin must safely return 401 (never 500)
                login_res = client.post("/api/login", json={"password": "some-password-123"}, headers=HEADERS)
                self.assertEqual(login_res.status_code, 401)

            # Separate client without cookie uses X-Monitor-Desktop-Token directly (Tauri Rust tray)
            with TestClient(create_app(self.tmp.name)) as tray_client:
                tray_headers = {**HEADERS, "X-Monitor-Desktop-Token": secret_token}
                self.assertEqual(
                    tray_client.get("/api/state", headers={"X-Monitor-Desktop-Token": "bad"}).status_code,
                    401,
                )
                self.assertEqual(tray_client.get("/api/state", headers=tray_headers).status_code, 200)
                ev = tray_client.get("/api/events?since_id=0", headers=tray_headers)
                self.assertEqual(ev.status_code, 200)
                self.assertEqual(
                    ev.json(),
                    {"events": [], "latest_event_id": 0, "next_cursor": 0, "bootstrap_cursor": 0, "high_watermark": 0},
                )

                # Seed a paper to test /api/toggle cleanly
                store = Store(self.tmp.name)
                with store.lock:
                    store.data["config"] = {
                        "papers": ["paperA"],
                        "paper_accounts": {"paperA": None},
                        "accounts": {},
                    }
                    store.data["enabled"] = False
                    store.save()

                t1 = tray_client.post("/api/toggle", headers=tray_headers)
                self.assertEqual(t1.status_code, 200)
                self.assertTrue(t1.json()["enabled"])

                t2 = tray_client.post("/api/toggle", headers=tray_headers)
                self.assertEqual(t2.status_code, 200)
                self.assertFalse(t2.json()["enabled"])


class DesktopPackagingConfigTests(unittest.TestCase):
    def test_tauri_conf_updater_and_macos_window_settings(self):
        import json

        root = Path(__file__).resolve().parent.parent
        tauri_conf = json.loads((root / "desktop" / "src-tauri" / "tauri.conf.json").read_text(encoding="utf-8"))

        # Regression guard: missing plugins.updater caused v0.1.0 to panic on launch.
        updater = tauri_conf.get("plugins", {}).get("updater")
        self.assertIsInstance(updater, dict)
        self.assertIsInstance(updater.get("pubkey"), str)
        endpoints = updater.get("endpoints")
        self.assertIsInstance(endpoints, list)
        self.assertTrue(endpoints)
        for endpoint in endpoints:
            self.assertTrue(str(endpoint).startswith("https://"))

        windows = tauri_conf.get("app", {}).get("windows", [])
        if any(w.get("transparent") is True for w in windows):
            self.assertTrue(tauri_conf.get("app", {}).get("macOSPrivateApi"))

        popover = next((w for w in windows if w.get("label") == "tray-popover"), None)
        self.assertIsNotNone(popover)
        self.assertTrue(popover.get("acceptFirstMouse"))

        cap = json.loads(
            (root / "desktop" / "src-tauri" / "capabilities" / "default.json").read_text(encoding="utf-8")
        )
        self.assertEqual(set(cap.get("windows", [])), {"main", "tray-popover"})
        self.assertTrue(cap.get("local", True))
        remote_urls = cap.get("remote", {}).get("urls", [])
        self.assertTrue(remote_urls)
        for url in remote_urls:
            self.assertTrue(
                url.startswith("http://127.0.0.1:") or url.startswith("http://localhost:"),
                f"Remote ACL URL must stay strictly on loopback, got: {url}",
            )
        perms = set(cap.get("permissions", []))
        for required in (
            "allow-open-main-window",
            "allow-hide-tray-popover",
            "allow-quit-app",
            "allow-get-desktop-info",
            "allow-set-autostart",
            "allow-check-for-updates",
            "allow-install-update",
            "allow-open-external-url",
        ):
            self.assertIn(required, perms)


if __name__ == "__main__":
    unittest.main()
