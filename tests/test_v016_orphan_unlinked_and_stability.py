"""v0.1.6 regression and REAL OS-kernel E2E tests for unlinked/relocated orphan cleanup and stability."""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import platform
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import feishu_cards as fc
from app import feishu_worker as w
from app import milestone_reminders as mr
from app import notifiers as n
from app import platform_compat as pc
from app.monitor_web import create_app

CSRF = {"X-Monitor-Request": "1"}


def _build_minimal_linux_sleeper_elf(arch: str) -> bytes | None:
    """Build a standalone static ELF64 sleeper binary (zero compiler dependency) for x86_64 or aarch64."""
    arch_norm = arch.lower()
    if arch_norm in {"x86_64", "amd64"}:
        e_machine = 62
        code = bytes([
            0xB8, 0x22, 0x00, 0x00, 0x00,  # mov eax, 34 (__NR_pause)
            0x0F, 0x05,                    # syscall
            0xEB, 0xF7,                    # jmp short -9
        ])
    elif arch_norm in {"aarch64", "arm64"}:
        e_machine = 183
        # ppoll(NULL, 0, NULL, NULL, 0) loop (__NR_ppoll = 73)
        insns = (
            0xD2800000,  # mov x0, #0
            0xD2800001,  # mov x1, #0
            0xD2800002,  # mov x2, #0
            0xD2800003,  # mov x3, #0
            0xD2800004,  # mov x4, #0
            0xD2800928,  # mov x8, #73 (__NR_ppoll)
            0xD4000001,  # svc #0
            0x17FFFFF9,  # b -28
        )
        code = b"".join(struct.pack("<I", insn) for insn in insns)
    else:
        return None

    ehdr_size = 64
    phdr_size = 56
    base_vaddr = 0x400000
    entry = base_vaddr + ehdr_size + phdr_size
    total_size = ehdr_size + phdr_size + len(code)

    ehdr = struct.pack(
        "<16sHHIQQQIHHHHHH",
        b"\x7fELF\x02\x01\x01" + b"\x00" * 9,
        2,              # ET_EXEC
        e_machine,
        1,              # EV_CURRENT
        entry,
        ehdr_size,      # e_phoff
        0,              # e_shoff
        0,              # e_flags
        ehdr_size,
        phdr_size,
        1,              # e_phnum
        0,
        0,
        0,
    )
    phdr = struct.pack(
        "<IIQQQQQQ",
        1,              # PT_LOAD
        5,              # PF_R | PF_X
        0,              # p_offset
        base_vaddr,     # p_vaddr
        base_vaddr,     # p_paddr
        total_size,     # p_filesz
        total_size,     # p_memsz
        0x1000,         # p_align
    )
    return ehdr + phdr + code


def _compile_or_build_real_sleeper_binary(dest: Path) -> bool:
    """Create a real native executable at `dest` that ignores argv and sleeps until SIGTERM/SIGKILL."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        src = dest.with_suffix(".c")
        src.write_text("#include <unistd.h>\nint main(void) { for (;;) { pause(); } return 0; }\n", encoding="utf-8")
        try:
            proc = subprocess.run(
                ["cc", "-O2", "-o", str(dest), str(src)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if proc.returncode != 0:
                return False
        finally:
            src.unlink(missing_ok=True)
        os.chmod(dest, 0o755)
        return True
    if sys.platform.startswith("linux"):
        elf = _build_minimal_linux_sleeper_elf(platform.machine())
        if elf is None:
            return False
        dest.write_bytes(elf)
        os.chmod(dest, 0o755)
        return True
    return False


def _spawn_real_ppid1_orphan(exe_path: Path, argv: list[str], env: dict[str, str]) -> int:
    """Double-fork a real native executable so the OS kernel reparents it to PID 1."""
    launcher = (
        "import json, os, sys\n"
        "exe = sys.argv[1]\n"
        "argv = json.loads(sys.argv[2])\n"
        "env = json.loads(sys.argv[3])\n"
        "r_fd, w_fd = os.pipe()\n"
        "pid1 = os.fork()\n"
        "if pid1 == 0:\n"
        "    os.close(r_fd)\n"
        "    os.setsid()\n"
        "    pid2 = os.fork()\n"
        "    if pid2 > 0:\n"
        "        os.write(w_fd, f'{pid2}\\n'.encode('ascii'))\n"
        "        os.close(w_fd)\n"
        "        os._exit(0)\n"
        "    os.close(w_fd)\n"
        "    devnull = os.open(os.devnull, os.O_RDWR)\n"
        "    for fd in (0, 1, 2):\n"
        "        os.dup2(devnull, fd)\n"
        "    if devnull > 2:\n"
        "        os.close(devnull)\n"
        "    os.execve(exe, argv, env)\n"
        "    os._exit(127)\n"
        "os.close(w_fd)\n"
        "data = b''\n"
        "while True:\n"
        "    chunk = os.read(r_fd, 64)\n"
        "    if not chunk:\n"
        "        break\n"
        "    data += chunk\n"
        "os.close(r_fd)\n"
        "os.waitpid(pid1, 0)\n"
        "sys.stdout.write(data.decode('ascii').strip())\n"
        "sys.stdout.flush()\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", launcher, str(exe_path), json.dumps(argv), json.dumps(env)],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    return int(proc.stdout.strip())


def _wait_for_ppid_1(pid: int, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sys.platform == "darwin":
            bsd = pc._read_macos_proc_bsdinfo(pid)
            if bsd is not None and bsd[0] == 1:
                return True
        elif sys.platform.startswith("linux"):
            try:
                stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat.rfind(")")
                if rparen > 0:
                    fields = stat[rparen + 2:].split()
                    if len(fields) > 1 and int(fields[1]) == 1:
                        return True
            except OSError:
                return False
        time.sleep(0.05)
    return False


def _force_kill_pid(pid: int) -> None:
    if pid <= 1:
        return
    try:
        os.kill(pid, getattr(signal, "SIGKILL", 9))
    except OSError:
        pass


class RealOsKernelOrphanCleanupE2ETests(unittest.TestCase):
    """REAL OS-kernel tests (NO mocks on proc_pidpath / KERN_PROCARGS2 / /proc/pid/exe / kill)."""

    @unittest.skipUnless(sys.platform == "darwin", "Real macOS kernel proc_pidpath/KERN_PROCARGS2 E2E test")
    def test_macos_real_unlinked_binary_orphan_detected_and_terminated(self):
        with tempfile.TemporaryDirectory(prefix="ort_macos_unlinked_") as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            state_db.touch()

            exe_path = root / "OpenReview Tracker.app" / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            self.assertTrue(_compile_or_build_real_sleeper_binary(exe_path), "Failed to compile macOS test binary")

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "MONITOR_SETTINGS_DIR": str(data_dir),
                "STATE_DB": str(state_db),
            }
            orphan_pid = _spawn_real_ppid1_orphan(exe_path, [str(exe_path), "--subcommand", "worker"], env)
            try:
                self.assertTrue(_wait_for_ppid_1(orphan_pid), f"Orphan PID {orphan_pid} was not adopted by PID 1")
                self.assertTrue(pc.is_process_alive(orphan_pid))

                # ACTUALLY unlink the executable on disk while the process is running (mimicking Tauri update).
                exe_path.unlink()
                self.assertFalse(exe_path.exists())

                # Verify macOS kernel proc_pidpath genuinely returns 0 / None while KERN_PROCARGS2 recovers exec_path!
                pidpath, kernel_exec_path, argv, proc_env = pc._read_macos_proc_details_full(orphan_pid)
                self.assertIsNone(pidpath, "Expected real macOS proc_pidpath to fail with ENOENT after unlink")
                self.assertEqual(
                    pc._normalize_compare_path(kernel_exec_path, platform_name="darwin"),
                    pc._normalize_compare_path(exe_path, platform_name="darwin"),
                )
                self.assertEqual(argv, [str(exe_path), "--subcommand", "worker"])
                self.assertEqual(proc_env.get("STATE_DB"), str(state_db))

                # Run REAL cleanup_legacy_orphan_workers() with expected_exe == original app bundle path.
                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_path,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertIn(orphan_pid, res.terminated_pids)
                self.assertEqual(res.still_alive_pids, [])
                self.assertFalse(res.scan_incomplete)
                self.assertFalse(pc.is_process_alive(orphan_pid))
            finally:
                _force_kill_pid(orphan_pid)

    @unittest.skipUnless(sys.platform == "darwin", "Real macOS Tauri staging path E2E test")
    def test_macos_real_tauri_staging_path_terminated_while_foreign_and_unrelated_spared(self):
        with tempfile.TemporaryDirectory(prefix="ort_macos_staged_") as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            foreign_dir = root / "foreign-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            foreign_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            foreign_db = foreign_dir / "monitor.sqlite3"
            state_db.touch()
            foreign_db.touch()

            staged_exe = root / "tauri_updated_appX9kL2p" / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            unrelated_exe = root / "other_app" / "openreview-tracker-server"
            self.assertTrue(_compile_or_build_real_sleeper_binary(staged_exe))
            self.assertTrue(_compile_or_build_real_sleeper_binary(unrelated_exe))

            base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            staged_pid = _spawn_real_ppid1_orphan(
                staged_exe,
                [str(staged_exe), "--subcommand", "worker"],
                {**base_env, "MONITOR_SETTINGS_DIR": str(data_dir), "STATE_DB": str(state_db)},
            )
            foreign_staged_pid = _spawn_real_ppid1_orphan(
                staged_exe,
                [str(staged_exe), "--subcommand", "worker"],
                {**base_env, "MONITOR_SETTINGS_DIR": str(foreign_dir), "STATE_DB": str(foreign_db)},
            )
            unrelated_pid = _spawn_real_ppid1_orphan(
                unrelated_exe,
                [str(unrelated_exe), "--subcommand", "worker"],
                {**base_env, "MONITOR_SETTINGS_DIR": str(data_dir), "STATE_DB": str(state_db)},
            )
            try:
                for p in (staged_pid, foreign_staged_pid, unrelated_pid):
                    self.assertTrue(_wait_for_ppid_1(p), f"PID {p} not adopted by PID 1")

                # proc_pidpath still returns the on-disk Tauri staging path (different from expected_exe!).
                pidpath, _kexec, _argv, _env = pc._read_macos_proc_details_full(staged_pid)
                self.assertEqual(
                    pc._normalize_compare_path(pidpath, platform_name="darwin"),
                    pc._normalize_compare_path(staged_exe, platform_name="darwin"),
                )

                expected_app_exe = Path("/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server")
                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=expected_app_exe,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertIn(staged_pid, res.terminated_pids)
                self.assertNotIn(foreign_staged_pid, res.terminated_pids)
                self.assertNotIn(unrelated_pid, res.terminated_pids)
                self.assertFalse(pc.is_process_alive(staged_pid))
                self.assertTrue(pc.is_process_alive(foreign_staged_pid))
                self.assertTrue(pc.is_process_alive(unrelated_pid))
            finally:
                for p in (staged_pid, foreign_staged_pid, unrelated_pid):
                    _force_kill_pid(p)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Real Linux kernel /proc/pid/exe (deleted) E2E test")
    def test_linux_real_deleted_exe_orphan_detected_and_terminated(self):
        with tempfile.TemporaryDirectory(prefix="ort_linux_deleted_") as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            state_db.touch()

            exe_path = root / "sidecar" / "openreview-tracker-server"
            if not _compile_or_build_real_sleeper_binary(exe_path):
                self.skipTest(f"Unsupported Linux arch for standalone ELF sleeper: {platform.machine()}")

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "MONITOR_SETTINGS_DIR": str(data_dir),
                "STATE_DB": str(state_db),
            }
            orphan_pid = _spawn_real_ppid1_orphan(exe_path, [str(exe_path), "--subcommand", "worker"], env)
            try:
                if not _wait_for_ppid_1(orphan_pid, timeout=3.0):
                    self.skipTest("Linux test container did not reparent double-forked child to PID 1 (run with --init)")

                # ACTUALLY unlink the executable on disk so kernel /proc/{pid}/exe gains ' (deleted)'.
                exe_path.unlink()
                self.assertFalse(exe_path.exists())
                raw_link = os.readlink(f"/proc/{orphan_pid}/exe")
                self.assertTrue(raw_link.endswith(" (deleted)"), f"Expected ' (deleted)' suffix, got: {raw_link!r}")

                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_path,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertIn(orphan_pid, res.terminated_pids)
                self.assertEqual(res.still_alive_pids, [])
                self.assertFalse(res.scan_incomplete)
                self.assertFalse(pc.is_process_alive(orphan_pid))
            finally:
                _force_kill_pid(orphan_pid)


class CrossPlatformOrphanMatchingUnitTests(unittest.TestCase):
    def test_parse_macos_procargs2_recovers_exec_path_argv_and_filtered_env(self):
        exec_path = b"/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        argv = [exec_path, b"--subcommand", b"worker"]
        env = [
            b"SECRET_TOKEN=must-not-leak",
            b"MONITOR_SETTINGS_DIR=/Users/test/AppData",
            b"STATE_DB=/Users/test/AppData/monitor.sqlite3",
        ]
        raw = (
            len(argv).to_bytes(4, sys.byteorder)
            + exec_path
            + b"\x00\x00\x00"
            + b"\x00".join(argv)
            + b"\x00"
            + b"\x00".join(env)
            + b"\x00\x00"
        )
        parsed_exec, parsed_argv, parsed_env = pc._parse_macos_procargs2(raw)
        self.assertEqual(parsed_exec, exec_path.decode("utf-8"))
        self.assertEqual(parsed_argv, [a.decode("utf-8") for a in argv])
        self.assertEqual(
            parsed_env,
            {
                "MONITOR_SETTINGS_DIR": "/Users/test/AppData",
                "STATE_DB": "/Users/test/AppData/monitor.sqlite3",
            },
        )
        self.assertNotIn("SECRET_TOKEN", parsed_env)

    def test_macos_relocated_and_apptranslocation_matching_is_strict(self):
        expected = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        argv = [expected, "--subcommand", "worker"]

        # 1) Moved bundle where KERN_PROCARGS2 exec_path still matches expected_exe.
        self.assertTrue(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/private/var/folders/x_/abc123/T/tauri_updated_appO0kdGQ/Contents/Resources/sidecar/openreview-tracker-server",
                exec_path=expected,
                expected_exe=expected,
                platform_name="darwin",
            )
        )
        # 2) Tauri staging path even without exec_path.
        self.assertTrue(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/private/var/folders/x_/abc123/T/tauri_updated_appO0kdGQ/Contents/Resources/sidecar/openreview-tracker-server",
                expected_exe=expected,
                platform_name="darwin",
            )
        )
        # 3) Gatekeeper AppTranslocation bundle path.
        self.assertTrue(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/private/var/folders/x_/abc123/T/AppTranslocation/UUID-123/d/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server",
                expected_exe=expected,
                platform_name="darwin",
            )
        )
        # 4) Arbitrary unrelated path is STILL rejected!
        self.assertFalse(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/tmp/evil/openreview-tracker-server",
                expected_exe=expected,
                platform_name="darwin",
            )
        )
        # 5) Wrong basename is STILL rejected even if exec_path somehow matched!
        self.assertFalse(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/usr/bin/python3",
                exec_path=expected,
                expected_exe=expected,
                platform_name="darwin",
            )
        )

    def test_linux_deleted_suffix_matching_and_rejection(self):
        expected = "/opt/openreview-tracker/sidecar/openreview-tracker-server"
        argv = [expected, "--subcommand", "worker"]
        self.assertTrue(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path=expected + " (deleted)",
                expected_exe=expected,
                platform_name="linux",
            )
        )
        self.assertFalse(
            pc.is_exact_sidecar_worker_argv(
                argv,
                exe_path="/tmp/other/openreview-tracker-server (deleted)",
                expected_exe=expected,
                platform_name="linux",
            )
        )

    def test_windows_path_normalization_handles_extended_prefix_unc_and_slashes(self):
        norm = lambda p: pc._normalize_compare_path(p, platform_name="win32")
        self.assertEqual(
            norm(r"\\?\C:\Program Files\OpenReview Tracker\sidecar\openreview-tracker-server.exe"),
            norm(r"c:/Program Files/OpenReview Tracker/./sidecar/openreview-tracker-server.exe"),
        )
        self.assertEqual(
            norm(r"\\?\UNC\server\share\App\openreview-tracker-server.exe"),
            norm(r"\\SERVER\share\App\openreview-tracker-server.exe"),
        )
        self.assertTrue(
            pc.is_exact_sidecar_worker_argv(
                [r"C:\App\openreview-tracker-server.exe", "--subcommand", "worker"],
                exe_path=r"\\?\C:\App\openreview-tracker-server.exe",
                expected_exe=r"c:/App/openreview-tracker-server.exe",
                platform_name="win32",
            )
        )


class ZeroExternalChannelOutboxAndReminderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.db_path = str(self.data_dir / "monitor.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_desktop_only_mode_records_desktop_events_without_outbox_pileup(self):
        snap1 = {
            "P1": {"id": "P1", "content": {"title": {"value": "Paper 1"}}},
            "R1": {"id": "R1", "content": {"rating": {"value": "6: Weak Accept"}}, "invitations": ["V/-/Official_Review"]},
        }
        snap2 = {
            "P1": {"id": "P1", "content": {"title": {"value": "Paper 1"}}},
            "R1": {"id": "R1", "content": {"rating": {"value": "8: Accept"}}, "invitations": ["V/-/Official_Review"]},
        }
        env = {"MONITOR_SETTINGS_DIR": str(self.data_dir), "FEISHU_WEBHOOK_URL": ""}
        with patch.dict(os.environ, env, clear=False), patch("app.notifiers.load_runtime_channels", return_value=[]):
            res1 = w.observe(self.db, "P1", snap1)
            res2 = w.observe(self.db, "P1", snap2)

        self.assertTrue(res1["notified"])
        self.assertTrue(res2["notified"])
        # Zero rows piled up in outbox!
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        # Native desktop events still recorded cleanly!
        events = n.fetch_desktop_events(self.db, since_id=0)["events"]
        self.assertEqual([e["kind"] for e in events], ["baseline", "score_change"])

    def test_prune_unrouted_outbox_clears_pileup_but_preserves_leased_and_channel_rows(self):
        with self.db:
            self.db.execute(
                "INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('stale1', '', 'm1', '')"
            )
            self.db.execute(
                "INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('leased', '', 'm2', 'active-lease')"
            )
            self.db.execute(
                "INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('named', 'ch-1', 'm3', '')"
            )
        removed = w.prune_unrouted_outbox(self.db)
        self.assertEqual(removed, 1)
        remaining = self.db.execute("SELECT body, channel_id FROM outbox ORDER BY id ASC").fetchall()
        self.assertEqual(remaining, [("leased", ""), ("named", "ch-1")])

    def test_adding_first_channel_via_api_prunes_legacy_unrouted_outbox_preventing_storm(self):
        with tempfile.TemporaryDirectory() as td:
            app = create_app(td)
            with TestClient(app) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                # Seed legacy v0.1.5 unrouted pileup rows in monitor.sqlite3.
                db_file = Path(td) / "monitor.sqlite3"
                con = w.connect(str(db_file))
                try:
                    with con:
                        con.execute("INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('old1', '', '', '')")
                        con.execute("INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('old2', '', '', '')")
                finally:
                    con.close()

                # User adds their first external channel -> must prune unrouted pileup!
                resp = client.post(
                    "/api/notifications/channels",
                    json={
                        "type": "slack",
                        "name": "Team Slack",
                        "enabled": True,
                        "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/SECRET"},
                    },
                    headers=CSRF,
                )
                self.assertEqual(resp.status_code, 200)
                ch_id = resp.json()["channel"]["id"]

                con = w.connect(str(db_file))
                try:
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    # Seed a channel-specific row, then delete the channel -> orphaned channel row is cleaned up.
                    with con:
                        con.execute(
                            "INSERT INTO outbox(body, channel_id, msg_id, lease_token) VALUES ('chmsg', ?, 'm9', '')",
                            (ch_id,),
                        )
                finally:
                    con.close()

                del_resp = client.delete(f"/api/notifications/channels/{ch_id}", headers=CSRF)
                self.assertEqual(del_resp.status_code, 200)
                con = w.connect(str(db_file))
                try:
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                finally:
                    con.close()

    def test_desktop_mode_milestone_reminders_fire_to_desktop_events_without_outbox(self):
        from app import paper_progress as p

        now = 1_800_000_000.0
        venue = "Example.org/2027/Conf"
        event = {"key": "decision", "label": "Decision", "precision": "timestamp", "at": now + 2 * 86400, "source": "manual"}
        with self.db:
            self.db.execute(
                "INSERT INTO snapshots VALUES (?, ?)",
                ("P1", json.dumps({"P1": {"id": "P1", "content": {"title": "Paper", "venueid": venue}}})),
            )
        p._save(self.db, "venue", venue, {"events": [event]}, now, 21600)
        self.db.commit()

        runtime = {
            "enabled": True,
            "config": {
                "papers": ["P1"],
                "notification_channels": [],
                "feishu_enabled": False,
                "webhook": "",
                "paper_metadata": {"P1": {"title": "Paper", "venue": "Example 2027", "venue_id": venue}},
            },
        }
        with patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1"}, clear=False):
            mr.tick(self.db, runtime, now)
            due = event["at"] - 86400
            mr.tick(self.db, runtime, due)

        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
        events = n.fetch_desktop_events(self.db, since_id=0)["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "milestone_reminder")
        statuses = self.db.execute("SELECT status FROM milestone_reminders WHERE paper='P1'").fetchall()
        self.assertIn(("sent",), statuses)


class FetchGuardAndNullableFieldNormalizationTests(unittest.TestCase):
    def test_fetch_snapshot_rejects_empty_or_rootless_get_all_notes(self):
        root = MagicMock()
        root.id = "P1"
        root.forum = "P1"
        root.to_json.return_value = {"id": "P1", "content": {"title": {"value": "Paper"}}}

        reply = MagicMock()
        reply.id = "R1"
        reply.forum = "P1"
        reply.to_json.return_value = {"id": "R1", "replyto": "P1", "content": {"rating": {"value": "7"}}}

        client_empty = MagicMock()
        client_empty.get_note.return_value = root
        client_empty.get_all_notes.return_value = []
        with patch("app.openreview_sessions.ReadClient", return_value=client_empty):
            with self.assertRaisesRegex(ValueError, "empty forum note list"):
                w._fetch_snapshot("P1", credentials=(None, None))

        client_missing_root = MagicMock()
        client_missing_root.get_note.return_value = root
        client_missing_root.get_all_notes.return_value = [reply]
        with patch("app.openreview_sessions.ReadClient", return_value=client_missing_root):
            with self.assertRaisesRegex(ValueError, "omitted the submission root note"):
                w._fetch_snapshot("P1", credentials=(None, None))

    def test_nullable_optional_fields_never_trigger_spurious_metadata_update(self):
        old_note = {"id": "N1", "content": {"response": {"value": "Thanks"}}, "invitations": ["V/-/Author_Response"]}
        new_note = {
            "id": "N1",
            "content": {"response": {"value": "Thanks"}},
            "invitations": ["V/-/Author_Response"],
            "ddate": None,
            "replyto": None,
            "invitation": None,
        }
        self.assertEqual(w.normalize(new_note), old_note)
        self.assertTrue(fc.notes_semantically_equal(old_note, new_note))
        self.assertTrue(fc.snapshots_semantically_equal({"N1": old_note}, {"N1": new_note}))


if __name__ == "__main__":
    unittest.main()
