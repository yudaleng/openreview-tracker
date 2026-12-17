"""v0.1.6 regression and REAL OS-kernel E2E tests for unlinked/relocated orphan cleanup and stability."""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import platform
import plistlib
import signal
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app import feishu_cards as fc
from app import feishu_worker as w
from app import milestone_reminders as mr
from app import monitor_web as mw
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


def _compile_or_build_real_sleeper_binary(dest: Path, *, open_state_db: bool = False) -> bool:
    """Create a real native executable at `dest` that ignores argv, optionally opens STATE_DB, and sleeps."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        src = dest.with_suffix(".c")
        if open_state_db:
            c_code = (
                "#include <fcntl.h>\n"
                "#include <stdlib.h>\n"
                "#include <unistd.h>\n"
                "int main(void) {\n"
                "    const char *db = getenv(\"STATE_DB\");\n"
                "    int fd = (db && db[0]) ? open(db, O_RDONLY) : -1;\n"
                "    (void)fd;\n"
                "    const char *ready = getenv(\"TEST_READY_FILE\");\n"
                "    if (ready && ready[0]) {\n"
                "        int rfd = open(ready, O_WRONLY | O_CREAT | O_TRUNC, 0600);\n"
                "        if (rfd >= 0) { (void)write(rfd, \"1\", 1); close(rfd); }\n"
                "    }\n"
                "    for (;;) { pause(); }\n"
                "    return 0;\n"
                "}\n"
            )
        else:
            c_code = (
                "#include <fcntl.h>\n"
                "#include <stdlib.h>\n"
                "#include <unistd.h>\n"
                "int main(void) {\n"
                "    const char *ready = getenv(\"TEST_READY_FILE\");\n"
                "    if (ready && ready[0]) {\n"
                "        int rfd = open(ready, O_WRONLY | O_CREAT | O_TRUNC, 0600);\n"
                "        if (rfd >= 0) { (void)write(rfd, \"1\", 1); close(rfd); }\n"
                "    }\n"
                "    for (;;) { pause(); }\n"
                "    return 0;\n"
                "}\n"
            )
        src.write_text(c_code, encoding="utf-8")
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
    """Double-fork a real native executable so the OS kernel reparents it to PID 1.

    Uses a CLOEXEC pipe to wait until the grandchild's os.execve() has actually succeeded
    in the kernel before returning, preventing unlink-before-execve races.
    """
    launcher = (
        "import json, os, sys\n"
        "exe = sys.argv[1]\n"
        "argv = json.loads(sys.argv[2])\n"
        "env = json.loads(sys.argv[3])\n"
        "r_fd, w_fd = os.pipe()\n"
        "exec_r, exec_w = os.pipe()\n"
        "os.set_inheritable(exec_w, False)\n"
        "pid1 = os.fork()\n"
        "if pid1 == 0:\n"
        "    os.close(r_fd)\n"
        "    os.close(exec_r)\n"
        "    os.setsid()\n"
        "    pid2 = os.fork()\n"
        "    if pid2 > 0:\n"
        "        os.close(exec_w)\n"
        "        os.write(w_fd, f'{pid2}\\n'.encode('ascii'))\n"
        "        os.close(w_fd)\n"
        "        os._exit(0)\n"
        "    os.close(w_fd)\n"
        "    devnull = os.open(os.devnull, os.O_RDWR)\n"
        "    for fd in (0, 1, 2):\n"
        "        os.dup2(devnull, fd)\n"
        "    if devnull > 2:\n"
        "        os.close(devnull)\n"
        "    try:\n"
        "        os.execve(exe, argv, env)\n"
        "    except BaseException as exc:\n"
        "        try:\n"
        "            os.write(exec_w, repr(exc).encode('utf-8', errors='replace'))\n"
        "        except OSError:\n"
        "            pass\n"
        "        os._exit(127)\n"
        "os.close(w_fd)\n"
        "os.close(exec_w)\n"
        "data = b''\n"
        "while True:\n"
        "    chunk = os.read(r_fd, 64)\n"
        "    if not chunk:\n"
        "        break\n"
        "    data += chunk\n"
        "os.close(r_fd)\n"
        "os.waitpid(pid1, 0)\n"
        "exec_err = b''\n"
        "while True:\n"
        "    chunk = os.read(exec_r, 256)\n"
        "    if not chunk:\n"
        "        break\n"
        "    exec_err += chunk\n"
        "os.close(exec_r)\n"
        "if exec_err:\n"
        "    sys.stderr.write(exec_err.decode('utf-8', errors='replace'))\n"
        "    sys.exit(1)\n"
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


def _wait_for_file(path: Path, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.03)
    return False


def _wait_for_open_fd(pid: int, target_path: Path, timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pc._macos_pid_holds_open_file(pid, target_path):
            return True
        time.sleep(0.05)
    return False


def _force_kill_pid(pid: int) -> None:
    if pid <= 1:
        return
    try:
        os.kill(pid, getattr(signal, "SIGKILL", 9))
    except OSError:
        pass


def _write_macos_bundle_plist(bundle_root: Path, bundle_id: str) -> None:
    plist_path = bundle_root / "Contents" / "Info.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    with plist_path.open("wb") as fh:
        plistlib.dump({"CFBundleIdentifier": bundle_id, "CFBundleShortVersionString": "0.1.5"}, fh)


def _macos_user_temp_parent() -> str | None:
    if sys.platform != "darwin":
        return None
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.confstr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t]
        libc.confstr.restype = ctypes.c_size_t
        CS_DARWIN_USER_TEMP_DIR = 65537
        buf = ctypes.create_string_buffer(1024)
        n = libc.confstr(CS_DARWIN_USER_TEMP_DIR, buf, len(buf))
        if 0 < n < len(buf):
            val = buf.value.decode("utf-8", errors="ignore").strip()
            if val and os.path.isdir(val):
                return val
    except Exception:
        pass
    try:
        proc = subprocess.run(["getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True, text=True, timeout=5)
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if val and os.path.isdir(val):
                return val
    except Exception:
        pass
    return None


class RealOsKernelOrphanCleanupE2ETests(unittest.TestCase):
    """REAL OS-kernel tests (NO mocks on proc_pidpath / KERN_PROCARGS2 / PROC_PIDLISTFDS / /proc/pid/exe / kill)."""

    @unittest.skipUnless(sys.platform == "darwin", "Real macOS kernel proc_pidpath/KERN_PROCARGS2/PROC_PIDLISTFDS E2E")
    def test_macos_real_unlinked_binary_requires_open_fd_and_terminates_proven_worker(self):
        with tempfile.TemporaryDirectory(prefix="ort_macos_unlinked_") as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            state_db.touch()

            exe_with_fd = root / "OpenReview Tracker.app" / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            self.assertTrue(_compile_or_build_real_sleeper_binary(exe_with_fd, open_state_db=True))

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "MONITOR_SETTINGS_DIR": str(data_dir),
                "STATE_DB": str(state_db),
            }
            proven_pid = _spawn_real_ppid1_orphan(exe_with_fd, [str(exe_with_fd), "--subcommand", "worker"], env)
            no_fd_pid = -1
            try:
                self.assertTrue(_wait_for_ppid_1(proven_pid))
                self.assertTrue(_wait_for_open_fd(proven_pid, state_db))

                # Unlink the first binary while running, then compile a second binary at the same path
                # that does NOT open state_db, wait until main() signals readiness (past dyld/AMFI), and unlink it!
                exe_with_fd.unlink()
                self.assertTrue(_compile_or_build_real_sleeper_binary(exe_with_fd, open_state_db=False))
                no_fd_ready = root / "no_fd.ready"
                no_fd_env = {**env, "TEST_READY_FILE": str(no_fd_ready)}
                no_fd_pid = _spawn_real_ppid1_orphan(exe_with_fd, [str(exe_with_fd), "--subcommand", "worker"], no_fd_env)
                self.assertTrue(_wait_for_ppid_1(no_fd_pid))
                self.assertTrue(_wait_for_file(no_fd_ready))
                exe_with_fd.unlink()
                self.assertFalse(exe_with_fd.exists())

                # Verify macOS kernel proc_pidpath genuinely returns None + ENOENT while KERN_PROCARGS2 recovers exec_path!
                pidpath, p_err, kernel_exec_path, argv, proc_env = pc._read_macos_proc_details_full(proven_pid)
                self.assertIsNone(pidpath)
                self.assertEqual(p_err, errno.ENOENT)
                self.assertEqual(
                    pc._normalize_compare_path(kernel_exec_path, platform_name="darwin"),
                    pc._normalize_compare_path(exe_with_fd, platform_name="darwin"),
                )
                self.assertEqual(argv, [str(exe_with_fd), "--subcommand", "worker"])
                self.assertEqual(proc_env.get("STATE_DB"), str(state_db))
                self.assertTrue(pc._macos_pid_holds_open_file(proven_pid, state_db))
                self.assertFalse(pc._macos_pid_holds_open_file(no_fd_pid, state_db))

                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_with_fd,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                # Proven worker (holds real open kernel FD to state_db) IS terminated;
                # unlinked worker WITHOUT open FD proof is NOT terminated and IS retained in still_alive_pids!
                self.assertIn(proven_pid, res.terminated_pids)
                self.assertFalse(pc.is_process_alive(proven_pid))
                self.assertNotIn(no_fd_pid, res.terminated_pids)
                self.assertIn(no_fd_pid, res.still_alive_pids)
                self.assertTrue(pc.is_process_alive(no_fd_pid))
            finally:
                _force_kill_pid(proven_pid)
                _force_kill_pid(no_fd_pid)

    @unittest.skipUnless(sys.platform == "darwin", "Real macOS Tauri staging path E2E test")
    def test_macos_real_tauri_staging_path_terminated_while_foreign_and_unrelated_spared(self):
        user_tmp = _macos_user_temp_parent()
        if not user_tmp:
            self.skipTest("CS_DARWIN_USER_TEMP_DIR unavailable")
        with tempfile.TemporaryDirectory(prefix="ort_macos_staged_", dir=user_tmp) as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            foreign_dir = root / "foreign-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            foreign_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            foreign_db = foreign_dir / "monitor.sqlite3"
            state_db.touch()
            foreign_db.touch()

            installed_bundle = root / "OpenReview Tracker.app"
            installed_exe = installed_bundle / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            _write_macos_bundle_plist(installed_bundle, pc._EXPECTED_MACOS_BUNDLE_ID)
            self.assertTrue(_compile_or_build_real_sleeper_binary(installed_exe))

            foreign_staged_bundle = root / "tauri_updated_appFor999"
            foreign_staged_exe = foreign_staged_bundle / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            _write_macos_bundle_plist(foreign_staged_bundle, pc._EXPECTED_MACOS_BUNDLE_ID)
            self.assertTrue(_compile_or_build_real_sleeper_binary(foreign_staged_exe))

            unrelated_exe = root / "other_app" / "openreview-tracker-server"
            self.assertTrue(_compile_or_build_real_sleeper_binary(unrelated_exe))

            base_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
            staged_pid = _spawn_real_ppid1_orphan(
                installed_exe,
                [str(installed_exe), "--subcommand", "worker"],
                {**base_env, "MONITOR_SETTINGS_DIR": str(data_dir), "STATE_DB": str(state_db)},
            )
            foreign_staged_pid = _spawn_real_ppid1_orphan(
                foreign_staged_exe,
                [str(foreign_staged_exe), "--subcommand", "worker"],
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

                # Mimic Tauri in-place update: rename the running installed .app into tauri_updated_app*
                # inside the per-user macOS /var/folders/.../T/ directory!
                moved_bundle = root / "tauri_updated_appX9kL2p"
                installed_bundle.rename(moved_bundle)
                moved_exe = moved_bundle / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"

                # Recreate installed Info.plist at expected path as if v0.1.6 were installed in place.
                _write_macos_bundle_plist(installed_bundle, pc._EXPECTED_MACOS_BUNDLE_ID)

                pidpath, p_err, kexec, _argv, _env = pc._read_macos_proc_details_full(staged_pid)
                self.assertEqual(p_err, 0)
                self.assertEqual(
                    pc._normalize_compare_path(pidpath, platform_name="darwin"),
                    pc._normalize_compare_path(moved_exe, platform_name="darwin"),
                )
                self.assertEqual(
                    pc._normalize_compare_path(kexec, platform_name="darwin"),
                    pc._normalize_compare_path(installed_exe, platform_name="darwin"),
                )

                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=installed_exe,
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

    @unittest.skipUnless(sys.platform.startswith("linux"), "Real Linux kernel st_nlink==0 same-name conflict E2E test")
    def test_linux_real_deleted_exe_with_same_name_literal_file_conflict_still_terminated(self):
        with tempfile.TemporaryDirectory(prefix="ort_linux_conflict_") as td:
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

                # Unlink running binary AND create a separate unrelated file literally named "<exe_path> (deleted)"!
                exe_path.unlink()
                decoy = Path(f"{exe_path} (deleted)")
                decoy.write_bytes(b"unrelated decoy file")
                self.assertTrue(decoy.exists())
                self.assertEqual(os.stat(f"/proc/{orphan_pid}/exe").st_nlink, 0)

                entry = pc._read_linux_proc_entry(orphan_pid)
                self.assertIsNotNone(entry)
                self.assertTrue(entry["exe_deleted"])
                self.assertEqual(entry["exe_path"], str(exe_path))

                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_path,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertIn(orphan_pid, res.terminated_pids)
                self.assertFalse(pc.is_process_alive(orphan_pid))
            finally:
                _force_kill_pid(orphan_pid)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Real Linux hard-link same-inode ambiguity E2E test")
    def test_r3_p2_1_linux_real_hardlink_ambiguity_defers_then_terminates_after_unlink(self):
        with tempfile.TemporaryDirectory(prefix="ort_linux_hardlink_") as td:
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

                # Create a SAME-INODE hard link named "<exe_path> (deleted)", then unlink original exe_path!
                hardlink = Path(f"{exe_path} (deleted)")
                os.link(exe_path, hardlink)
                exe_path.unlink()
                self.assertEqual(os.stat(f"/proc/{orphan_pid}/exe").st_nlink, 1)

                entry = pc._read_linux_proc_entry(orphan_pid)
                self.assertIsNotNone(entry)
                self.assertFalse(entry["exe_deleted"])
                self.assertTrue(entry["ambiguous_exe"])

                # Round 1: hard-link ambiguity MUST defer fail-closed (0 signals, retained in still_alive_pids).
                res_amb = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_path,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertEqual(res_amb.terminated_pids, [])
                self.assertIn(orphan_pid, res_amb.still_alive_pids)
                self.assertTrue(res_amb.should_defer)
                self.assertTrue(pc.is_process_alive(orphan_pid))

                # Remove hard link -> st_nlink drops to 0 -> now unambiguously unlinked -> cleanly terminated!
                hardlink.unlink()
                self.assertEqual(os.stat(f"/proc/{orphan_pid}/exe").st_nlink, 0)
                res_clean = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=data_dir,
                    target_state_db=state_db,
                    expected_exe=exe_path,
                    wait_timeout=3.0,
                    kill_wait_timeout=2.0,
                )
                self.assertIn(orphan_pid, res_clean.terminated_pids)
                self.assertFalse(pc.is_process_alive(orphan_pid))
            finally:
                _force_kill_pid(orphan_pid)

    @unittest.skipUnless(sys.platform == "darwin", "Real macOS libproc (st_dev, st_ino) mismatch E2E test")
    def test_macos_real_open_fd_rejects_different_inode_at_same_path(self):
        with tempfile.TemporaryDirectory(prefix="ort_macos_ino_") as td:
            root = Path(td).resolve()
            data_dir = root / "app-data"
            data_dir.mkdir(parents=True, exist_ok=True)
            state_db = data_dir / "monitor.sqlite3"
            state_db.write_bytes(b"old-inode")
            old_ino = os.stat(state_db).st_ino

            exe = root / "OpenReview Tracker.app" / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server"
            self.assertTrue(_compile_or_build_real_sleeper_binary(exe, open_state_db=True))
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "MONITOR_SETTINGS_DIR": str(data_dir),
                "STATE_DB": str(state_db),
            }
            pid = _spawn_real_ppid1_orphan(exe, [str(exe), "--subcommand", "worker"], env)
            try:
                self.assertTrue(_wait_for_ppid_1(pid))
                self.assertTrue(_wait_for_open_fd(pid, state_db))
                # Replace state_db at the exact same path with a brand-new inode!
                replacement = data_dir / "monitor.sqlite3.new"
                replacement.write_bytes(b"new-inode")
                replacement.replace(state_db)
                self.assertNotEqual(os.stat(state_db).st_ino, old_ino)
                # Process still holds old inode open, NOT the new inode at state_db -> MUST return False!
                self.assertFalse(pc._macos_pid_holds_open_file(pid, state_db))
            finally:
                _force_kill_pid(pid)


class CrossPlatformOrphanSecurityAndFailClosedTests(unittest.TestCase):
    def test_parse_macos_procargs2_strict_nul_and_utf8(self):
        exec_path = b"/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        argv = [exec_path, b"--subcommand", b"worker"]
        env = [
            b"SECRET_TOKEN=must-not-leak",
            b"MONITOR_SETTINGS_DIR=/Users/test/AppData",
            b"STATE_DB=/Users/test/AppData/monitor.sqlite3",
        ]
        good = (
            len(argv).to_bytes(4, sys.byteorder)
            + exec_path
            + b"\x00\x00\x00"
            + b"\x00".join(argv)
            + b"\x00"
            + b"\x00".join(env)
            + b"\x00\x00"
        )
        parsed_exec, parsed_argv, parsed_env = pc._parse_macos_procargs2(good)
        self.assertEqual(parsed_exec, exec_path.decode("utf-8"))
        self.assertEqual(parsed_argv, [a.decode("utf-8") for a in argv])
        self.assertEqual(parsed_env["STATE_DB"], "/Users/test/AppData/monitor.sqlite3")
        self.assertNotIn("SECRET_TOKEN", parsed_env)

        # Truncated env without trailing NUL MUST fail closed!
        truncated_env = (
            len(argv).to_bytes(4, sys.byteorder)
            + exec_path
            + b"\x00"
            + b"\x00".join(argv)
            + b"\x00"
            + b"STATE_DB=/Users/test/AppData/monitor.sqlite3"  # NO trailing NUL!
        )
        self.assertEqual(pc._parse_macos_procargs2(truncated_env), (None, None, None))

        # Truncated argv without trailing NUL MUST fail closed!
        truncated_argv = (
            len(argv).to_bytes(4, sys.byteorder)
            + exec_path
            + b"\x00"
            + b"\x00".join(argv)  # NO trailing NUL!
        )
        self.assertEqual(pc._parse_macos_procargs2(truncated_argv), (None, None, None))

        # Non-UTF8 bytes in STATE_DB / exec_path / argv MUST fail closed (NO lossy ignore/replace)!
        bad_utf8_env = (
            len(argv).to_bytes(4, sys.byteorder)
            + exec_path
            + b"\x00"
            + b"\x00".join(argv)
            + b"\x00STATE_DB=/tmp/\xff\xfe/monitor.sqlite3\x00\x00"
        )
        self.assertEqual(pc._parse_macos_procargs2(bad_utf8_env), (None, None, None))
        bad_utf8_exec = (
            len(argv).to_bytes(4, sys.byteorder)
            + b"/Applications/\xff/openreview-tracker-server\x00"
            + b"\x00".join(argv)
            + b"\x00\x00"
        )
        self.assertEqual(pc._parse_macos_procargs2(bad_utf8_exec), (None, None, None))

    def test_macos_image_identity_strict_rules_and_negative_cases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            installed_bundle = root / "OpenReview Tracker.app"
            _write_macos_bundle_plist(installed_bundle, pc._EXPECTED_MACOS_BUNDLE_ID)
            expected = str(installed_bundle / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server")
            argv = [expected, "--subcommand", "worker"]

            # 1) Conflicting live proc_pidpath MUST NEVER be overridden by KERN_PROCARGS2 exec_path!
            self.assertFalse(
                pc.is_exact_sidecar_worker_argv(
                    argv,
                    exe_path="/tmp/evil/openreview-tracker-server",
                    exec_path=expected,
                    expected_exe=expected,
                    platform_name="darwin",
                )
            )
            # 2) AppTranslocation with arbitrary .app name MUST be rejected!
            self.assertFalse(
                pc.is_exact_sidecar_worker_argv(
                    argv,
                    exe_path="/private/var/folders/x_/abc123/T/AppTranslocation/11111111-2222-3333-4444-555555555555/d/Evil.app/Contents/Resources/sidecar/openreview-tracker-server",
                    expected_exe=expected,
                    platform_name="darwin",
                )
            )
            # 3) AppTranslocation with exact installed app name requires matching Info.plist when installed has one!
            trans_exe = "/private/var/folders/x_/abc123/T/AppTranslocation/11111111-2222-3333-4444-555555555555/d/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
            # Missing Info.plist -> rejected fail-closed.
            self.assertFalse(
                pc.is_exact_sidecar_worker_argv(
                    argv,
                    exe_path=trans_exe,
                    expected_exe=expected,
                    platform_name="darwin",
                )
            )
            # Mismatched bundle ID -> rejected fail-closed.
            with patch.object(pc, "_read_macos_bundle_id", side_effect=[pc._EXPECTED_MACOS_BUNDLE_ID, "com.evil.other"]):
                self.assertFalse(
                    pc.is_exact_sidecar_worker_argv(
                        argv,
                        exe_path=trans_exe,
                        expected_exe=expected,
                        platform_name="darwin",
                    )
                )
            # Matching exact app name + matching Info.plist CFBundleIdentifier -> accepted.
            with patch.object(pc, "_read_macos_bundle_id", return_value=pc._EXPECTED_MACOS_BUNDLE_ID):
                self.assertTrue(
                    pc.is_exact_sidecar_worker_argv(
                        argv,
                        exe_path=trans_exe,
                        expected_exe=expected,
                        platform_name="darwin",
                    )
                )
            # 4) Tauri staging path under per-user /var/folders/.../T/ with matching KERN_PROCARGS2 exec_path
            #    and matching Info.plist matches, while world-writable /tmp/tauri_updated_app* is REJECTED!
            staged_exe = "/private/var/folders/x_/abc123/T/tauri_updated_appO0kdGQ/Contents/Resources/sidecar/openreview-tracker-server"
            with patch.object(pc, "_read_macos_bundle_id", return_value=pc._EXPECTED_MACOS_BUNDLE_ID):
                self.assertTrue(
                    pc.is_exact_sidecar_worker_argv(
                        argv,
                        exe_path=staged_exe,
                        exec_path=expected,
                        expected_exe=expected,
                        platform_name="darwin",
                    )
                )
                self.assertFalse(
                    pc.is_exact_sidecar_worker_argv(
                        argv,
                        exe_path="/private/tmp/tauri_updated_appO0kdGQ/Contents/Resources/sidecar/openreview-tracker-server",
                        exec_path=expected,
                        expected_exe=expected,
                        platform_name="darwin",
                    )
                )

    def test_r2_p1_1_missing_bundle_ids_missing_db_and_empty_owner_exe_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # 1) When BOTH installed and staged/translocated bundles lack Info.plist -> MUST fail closed!
            no_plist_bundle = root / "OpenReview Tracker.app"
            expected = str(no_plist_bundle / "Contents" / "Resources" / "sidecar" / "openreview-tracker-server")
            argv = [expected, "--subcommand", "worker"]
            staged_exe = "/private/var/folders/x_/abc123/T/tauri_updated_appNOPLIST/Contents/Resources/sidecar/openreview-tracker-server"
            trans_exe = "/private/var/folders/x_/abc123/T/AppTranslocation/11111111-2222-3333-4444-555555555555/d/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
            self.assertFalse(pc._macos_bundle_ids_compatible(root / "missing.app", None))
            self.assertFalse(
                pc.is_exact_sidecar_worker_argv(
                    argv, exe_path=staged_exe, exec_path=expected, expected_exe=expected, platform_name="darwin"
                )
            )
            self.assertFalse(
                pc.is_exact_sidecar_worker_argv(
                    argv, exe_path=trans_exe, expected_exe=expected, platform_name="darwin"
                )
            )

            # 2) Unlinked ENOENT when target_state_db DOES NOT EXIST (cannot stat) -> MUST NOT terminate; MUST defer!
            missing_db = root / "nonexistent" / "monitor.sqlite3"
            uid = os.getuid() if hasattr(os, "getuid") else 501
            unlinked_entry = {
                "pid": 46101,
                "ppid": 1,
                "uid": uid,
                "start_time": "1797486200.000001",
                "exe_path": expected,
                "exec_path": expected,
                "exe_unlinked": True,
                "pbi_name": "openreview-tracker-server",
                "pbi_comm": "openreview-trac",
                "argv": [expected, "--subcommand", "worker"],
                "env": {"STATE_DB": str(missing_db), "MONITOR_SETTINGS_DIR": str(missing_db.parent)},
                "unreadable": False,
            }
            # 3) worker.owner.json with empty/missing exe_path MUST NOT satisfy image proof!
            empty_exe_owner = {
                "pid": 46101,
                "start_time": "1797486200.000001",
                "state_db": str(missing_db),
                "exe_path": "",
            }
            self.assertFalse(
                pc._macos_owner_record_matches(
                    unlinked_entry,
                    empty_exe_owner,
                    norm_db=pc._normalize_compare_path(missing_db, platform_name="darwin"),
                    expected_exe=expected,
                )
            )
            matched = pc.find_legacy_orphan_worker_entries(
                [unlinked_entry],
                current_pid=99999,
                target_data_dir=missing_db.parent,
                target_state_db=missing_db,
                expected_exe=expected,
                platform_name="darwin",
                owner_record=empty_exe_owner,
            )
            self.assertEqual(matched, [])
            with patch.object(sys, "platform", "darwin"), patch.object(
                pc, "_list_process_entries", return_value=pc.ProcessScanList([unlinked_entry], scan_ok=True)
            ), patch.object(pc, "read_worker_owner_record", return_value=empty_exe_owner), patch.object(
                os, "kill"
            ) as mock_kill:
                res = pc.cleanup_legacy_orphan_workers(
                    target_data_dir=missing_db.parent,
                    target_state_db=missing_db,
                    expected_exe=expected,
                )
            mock_kill.assert_not_called()
            self.assertEqual(res.terminated_pids, [])
            self.assertEqual(res.still_alive_pids, [46101])
            self.assertTrue(res.should_defer)

    def test_r2_p1_2_unreadable_staged_bundle_and_eacces_proc_pidpath_defer_on_first_scan(self):
        expected = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        uid = os.getuid() if hasattr(os, "getuid") else 501
        staged_no_plist = "/private/var/folders/x_/abc123/T/tauri_updated_appUNREAD/Contents/Resources/sidecar/openreview-tracker-server"

        # Case 1: proc_pidpath points to Tauri staging path, BOTH Info.plist and KERN_PROCARGS2 are unreadable.
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486300.000001", "pbi_name": "openreview-tracker-server", "pbi_comm": "openreview-trac"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=(staged_no_plist, 0, None, None, None),
        ):
            e_staged_unreadable = pc._read_macos_proc_entry(47001)
        self.assertIsNotNone(e_staged_unreadable)
        self.assertTrue(e_staged_unreadable["unreadable"])

        # Case 2: proc_pidpath returns EACCES (not ENOENT!), same-UID kernel pbi_name matches.
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486301.000001", "pbi_name": "openreview-tracker-server", "pbi_comm": "openreview-trac"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=(None, errno.EACCES, None, None, None),
        ):
            e_eacces = pc._read_macos_proc_entry(47002)
        self.assertIsNotNone(e_eacces)
        self.assertTrue(e_eacces["unreadable"])
        self.assertEqual(e_eacces["pidpath_errno"], errno.EACCES)

        # Case 3: unrelated OS process with EACCES and non-matching pbi_name -> ignored!
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486302.000001", "pbi_name": "launchd_helper", "pbi_comm": "launchd_helper"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=(None, errno.EACCES, None, None, None),
        ):
            self.assertIsNone(pc._read_macos_proc_entry(47003))

        # Both sidecar candidates MUST be deferred on first scan with 0 signals!
        with patch.object(sys, "platform", "darwin"), patch.object(
            pc, "_list_process_entries", return_value=pc.ProcessScanList([e_staged_unreadable, e_eacces], scan_ok=True)
        ), patch.object(pc, "read_worker_owner_record", return_value=None), patch.object(
            os, "kill"
        ) as mock_kill:
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/tmp/target-dir",
                target_state_db="/tmp/target-dir/monitor.sqlite3",
                expected_exe=expected,
                known_survivors={},
            )
        mock_kill.assert_not_called()
        self.assertEqual(res.terminated_pids, [])
        self.assertEqual(sorted(res.still_alive_pids), [47001, 47002])
        self.assertTrue(res.should_defer)

    def test_macos_unlinked_monitor_settings_dir_only_is_not_terminated_but_deferred(self):
        expected = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        uid = os.getuid() if hasattr(os, "getuid") else 501
        entry = {
            "pid": 44101,
            "ppid": 1,
            "uid": uid,
            "start_time": "1797486000.123456",
            "exe_path": expected,
            "exec_path": expected,
            "exe_unlinked": True,
            "pbi_name": "openreview-tracker-server",
            "pbi_comm": "openreview-trac",
            "argv": [expected, "--subcommand", "worker"],
            # MONITOR_SETTINGS_DIR ONLY (no STATE_DB, no --state-db) -> must NOT kill!
            "env": {"MONITOR_SETTINGS_DIR": "/tmp/target-dir"},
            "unreadable": False,
        }
        matched = pc.find_legacy_orphan_worker_entries(
            [entry],
            current_pid=99999,
            target_data_dir="/tmp/target-dir",
            target_state_db="/tmp/target-dir/monitor.sqlite3",
            expected_exe=expected,
            platform_name="darwin",
        )
        self.assertEqual(matched, [])

        with patch.object(sys, "platform", "darwin"), patch.object(
            pc, "_list_process_entries", return_value=pc.ProcessScanList([entry], scan_ok=True)
        ), patch.object(pc, "read_worker_owner_record", return_value=None), patch.object(
            os, "kill"
        ) as mock_kill:
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/tmp/target-dir",
                target_state_db="/tmp/target-dir/monitor.sqlite3",
                expected_exe=expected,
            )
        mock_kill.assert_not_called()
        self.assertEqual(res.terminated_pids, [])
        self.assertEqual(res.still_alive_pids, [44101])
        self.assertTrue(res.should_defer)

    def test_macos_unreadable_sidecar_candidates_never_dropped_on_first_scan_while_unrelated_ignored(self):
        expected = "/Applications/OpenReview Tracker.app/Contents/Resources/sidecar/openreview-tracker-server"
        uid = os.getuid() if hasattr(os, "getuid") else 501

        # Case A: live proc_pidpath matches expected_exe, KERN_PROCARGS2 fails -> unreadable entry preserved!
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486100.000001", "pbi_name": "openreview-tracker-server", "pbi_comm": "openreview-trac"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=(expected, 0, None, None, None),
        ):
            e_live = pc._read_macos_proc_entry(45001)
        self.assertIsNotNone(e_live)
        self.assertTrue(e_live["unreadable"])
        self.assertEqual(e_live["ownership"], "unknown")

        # Case B: proc_pidpath ENOENT + kernel pbi_name matches, KERN_PROCARGS2 fails -> unreadable entry preserved!
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486101.000001", "pbi_name": "openreview-tracker-server", "pbi_comm": "openreview-trac"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=(None, errno.ENOENT, None, None, None),
        ):
            e_unlinked = pc._read_macos_proc_entry(45002)
        self.assertIsNotNone(e_unlinked)
        self.assertTrue(e_unlinked["unreadable"])
        self.assertTrue(e_unlinked["exe_unlinked"])

        # Case C: ordinary unrelated OS process with KERN_PROCARGS2 failure -> returns None (never blocks startup!).
        with patch.object(
            pc,
            "_read_macos_proc_bsdinfo_full",
            return_value={"ppid": 1, "uid": uid, "start_time": "1797486102.000001", "pbi_name": "mdworker_shared", "pbi_comm": "mdworker_shared"},
        ), patch.object(
            pc,
            "_read_macos_proc_details_full",
            return_value=("/usr/libexec/mdworker_shared", 0, None, None, None),
        ):
            self.assertIsNone(pc._read_macos_proc_entry(45003))

        # First scan (known_survivors={}) MUST retain both unreadable candidates in still_alive_pids and NOT signal!
        with patch.object(sys, "platform", "darwin"), patch.object(
            pc, "_list_process_entries", return_value=pc.ProcessScanList([e_live, e_unlinked], scan_ok=True)
        ), patch.object(pc, "read_worker_owner_record", return_value=None), patch.object(
            os, "kill"
        ) as mock_kill:
            res = pc.cleanup_legacy_orphan_workers(
                target_data_dir="/tmp/target-dir",
                target_state_db="/tmp/target-dir/monitor.sqlite3",
                expected_exe=expected,
                known_survivors={},
            )
        mock_kill.assert_not_called()
        self.assertEqual(res.terminated_pids, [])
        self.assertEqual(sorted(res.still_alive_pids), [45001, 45002])
        self.assertTrue(res.should_defer)

        # Supervisor.start() MUST defer launch when cleanup returns unreadable first-scan survivors!
        with tempfile.TemporaryDirectory() as td:
            store = mw.Store(td)
            sup = mw.Supervisor(store)
            with patch.object(mw, "is_desktop_mode", return_value=True), patch.object(
                sys, "frozen", True, create=True
            ), patch.object(mw, "cleanup_legacy_orphan_workers", return_value=res):
                started = sup.start()
            self.assertFalse(started)
            self.assertIsNone(sup.process)
            self.assertTrue(sup._deferred_for_legacy_orphan)

    def test_linux_deleted_suffix_only_stripped_in_procfs_reader_never_in_path_compare(self):
        # _normalize_compare_path MUST NOT strip " (deleted)" from DB or arbitrary paths!
        self.assertTrue(
            pc._normalize_compare_path("/data/monitor.sqlite3 (deleted)", platform_name="linux").endswith(" (deleted)")
        )
        # is_exact_sidecar_worker_argv MUST NOT strip " (deleted)" directly.
        expected = "/opt/openreview-tracker/sidecar/openreview-tracker-server"
        self.assertFalse(
            pc.is_exact_sidecar_worker_argv(
                [expected, "--subcommand", "worker"],
                exe_path=expected + " (deleted)",
                expected_exe=expected,
                platform_name="linux",
            )
        )
        # _read_linux_proc_entry strips " (deleted)" ONLY when os.path.exists(raw_link) is False!
        with tempfile.TemporaryDirectory() as td:
            literal_file = Path(td) / "openreview-tracker-server (deleted)"
            literal_file.write_bytes(b"real file")
            stat_text = "12345 (openreview-trac) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 987654 0 0"
            with patch.object(Path, "read_text", return_value=stat_text), patch.object(
                Path, "read_bytes", side_effect=[b"/x\x00--subcommand\x00worker\x00", b"STATE_DB=/tmp/a.db\x00"]
            ), patch.object(os, "readlink", return_value=str(literal_file)):
                entry_literal = pc._read_linux_proc_entry(12345)
            self.assertIsNotNone(entry_literal)
            self.assertEqual(entry_literal["exe_path"], str(literal_file))
            self.assertFalse(entry_literal["exe_deleted"])

            # Non-existent path ending in " (deleted)" IS stripped and marked exe_deleted=True.
            literal_file.unlink()
            missing_deleted = str(Path(td) / "openreview-tracker-server") + " (deleted)"
            with patch.object(Path, "read_text", return_value=stat_text), patch.object(
                Path, "read_bytes", side_effect=[b"/x\x00--subcommand\x00worker\x00", b"STATE_DB=/tmp/a.db\x00"]
            ), patch.object(os, "readlink", return_value=missing_deleted):
                entry_deleted = pc._read_linux_proc_entry(12345)
            self.assertIsNotNone(entry_deleted)
            self.assertEqual(entry_deleted["exe_path"], str(Path(td) / "openreview-tracker-server"))
            self.assertTrue(entry_deleted["exe_deleted"])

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


class AtomicChannelEpochAndOutboxStormTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.db_path = str(self.data_dir / "monitor.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_all_four_enablement_endpoints_prevent_storm_including_expired_leases_and_concurrency(self):
        endpoints = ("post_channel", "put_channel", "post_notifications", "legacy_post_settings")
        for mode in endpoints:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                app = create_app(td)
                with TestClient(app) as client:
                    self.assertEqual(
                        client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                        200,
                    )
                    ch_disabled_id = None
                    if mode == "put_channel":
                        r_dis = client.post(
                            "/api/notifications/channels",
                            json={
                                "type": "slack",
                                "name": "Disabled Slack",
                                "enabled": False,
                                "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/DIS"},
                            },
                            headers=CSRF,
                        )
                        self.assertEqual(r_dis.status_code, 200)
                        ch_disabled_id = r_dis.json()["channel"]["id"]

                    # Seed BOTH an unleased AND an expired-lease legacy unrouted channel_id='' row!
                    db_file = Path(td) / "monitor.sqlite3"
                    con = w.connect(str(db_file))
                    try:
                        with con:
                            con.execute(
                                "INSERT INTO outbox(body, channel_id, msg_id, lease_token, next_try, routing_source) "
                                "VALUES ('stale_plain', '', 'm1', '', 0, 'unrouted')"
                            )
                            con.execute(
                                "INSERT INTO outbox(body, channel_id, msg_id, lease_token, lease_boot_id, lease_pid, lease_mono_until, next_try, routing_source) "
                                "VALUES ('stale_expired_lease', '', 'm2', 'dead-tok', 'old-boot', 999999, 1.0, 1.0, '')"
                            )
                    finally:
                        con.close()

                    # Race concurrent deliver() threads reading real encrypted settings while enabling the first channel!
                    sent_records = []
                    stop_racer = threading.Event()

                    def _racer():
                        rcon = w.connect(str(db_file))
                        try:
                            with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                                "app.notifiers.send_channel", side_effect=lambda ch, body, **kw: sent_records.append((ch["id"], body))
                            ), patch.object(w.stop, "wait"):
                                while not stop_racer.is_set():
                                    w.deliver(rcon, now=time.time() + 1000)
                                    time.sleep(0.005)
                        finally:
                            rcon.close()

                    racer_t = threading.Thread(target=_racer, daemon=True)
                    racer_t.start()
                    try:
                        if mode == "post_channel":
                            resp = client.post(
                                "/api/notifications/channels",
                                json={
                                    "type": "slack",
                                    "name": "First Slack",
                                    "enabled": True,
                                    "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/FIRST"},
                                },
                                headers=CSRF,
                            )
                        elif mode == "put_channel":
                            resp = client.put(
                                f"/api/notifications/channels/{ch_disabled_id}",
                                json={"enabled": True, "config": {}},
                                headers=CSRF,
                            )
                        elif mode == "post_notifications":
                            resp = client.post(
                                "/api/notifications",
                                json={
                                    "enabled": True,
                                    "webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-token-1234",
                                },
                                headers=CSRF,
                            )
                        else:
                            resp = client.post(
                                "/api/settings",
                                json={
                                    "papers": ["P100"],
                                    "interval": 300,
                                    "webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook-token-5678",
                                },
                                headers=CSRF,
                            )
                        self.assertEqual(resp.status_code, 200, resp.text)
                        time.sleep(0.05)
                    finally:
                        stop_racer.set()
                        racer_t.join(timeout=3.0)

                    self.assertEqual(sent_records, [], f"Historical unrouted rows leaked on {mode}: {sent_records}")
                    con = w.connect(str(db_file))
                    try:
                        self.assertEqual(con.execute("SELECT count(*) FROM outbox WHERE channel_id=''").fetchone()[0], 0)
                    finally:
                        con.close()

    def test_delete_channel_prunes_expired_lease_and_blocks_late_producer(self):
        with tempfile.TemporaryDirectory() as td:
            app = create_app(td)
            with TestClient(app) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r = client.post(
                    "/api/notifications/channels",
                    json={
                        "type": "slack",
                        "name": "Temp Slack",
                        "enabled": True,
                        "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/TEMP"},
                    },
                    headers=CSRF,
                )
                self.assertEqual(r.status_code, 200)
                ch_id = r.json()["channel"]["id"]
                db_file = Path(td) / "monitor.sqlite3"
                con = w.connect(str(db_file))
                try:
                    with con:
                        con.execute(
                            "INSERT INTO outbox(body, channel_id, msg_id, lease_token, lease_boot_id, lease_pid, lease_mono_until, next_try, routing_source) "
                            "VALUES ('expired_named', ?, 'm-del', 'dead-tok', 'old-boot', 999999, 1.0, 1.0, 'channel')",
                            (ch_id,),
                        )
                finally:
                    con.close()

                del_r = client.delete(f"/api/notifications/channels/{ch_id}", headers=CSRF)
                self.assertEqual(del_r.status_code, 200)

                con = w.connect(str(db_file))
                try:
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox WHERE channel_id=?", (ch_id,)).fetchone()[0], 0)
                    # Late producer passing the stale pre-delete channel list MUST enqueue 0 outbox rows!
                    with con:
                        w.enqueue_messages(
                            con,
                            ["late-msg"],
                            channels=[{"id": ch_id, "enabled": True}],
                            desktop_paper_id="P1",
                            desktop_kind="discussion",
                        )
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                finally:
                    con.close()

    def test_channel_cleanup_failure_propagates_and_rolls_back_without_returning_200(self):
        with tempfile.TemporaryDirectory() as td:
            store = mw.Store(td)
            store.data["config"] = {"notification_channels": [], "webhook": "", "feishu_enabled": False}
            store.save()
            with patch.object(mw, "mark_pending_channel_sync", side_effect=sqlite3.OperationalError("disk full")):
                with self.assertRaises(sqlite3.OperationalError):
                    mw.commit_channel_config_change(
                        store,
                        lambda d: d["config"]["notification_channels"].append(
                            {"id": "ch-fail", "type": "slack", "enabled": True, "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/X"}}
                        ),
                    )
            # In-memory store.data and on-disk settings.enc remain cleanly rolled back!
            self.assertEqual(store.data["config"]["notification_channels"], [])

    def test_unmanaged_cli_feishu_webhook_outbox_delivery_and_retry_preserved(self):
        env = {"FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/cli-hook-1234"}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("MONITOR_SETTINGS_DIR", None)
            with self.db:
                w.enqueue_messages(self.db, ["cli-msg"], desktop_paper_id="P1", desktop_kind="discussion")
            row = self.db.execute("SELECT channel_id, routing_source FROM outbox").fetchone()
            self.assertEqual(row, ("", "legacy_env_cli"))
            delivered = []
            with patch.object(w, "send_feishu", side_effect=delivered.append), patch.object(w.stop, "wait"):
                w.deliver(self.db, now=2000.0)
            self.assertEqual(delivered, ["cli-msg"])
            self.assertEqual(self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

    def test_milestone_reminder_revocation_respects_active_live_lease_and_expiry(self):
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

        runtime_with_ch = {
            "enabled": True,
            "config": {
                "papers": ["P1"],
                "notification_channels": [{"id": "ch1", "type": "slack", "enabled": True, "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/A"}}],
                "paper_metadata": {"P1": {"title": "Paper", "venue": "Example 2027", "venue_id": venue}},
            },
        }
        mr.tick(self.db, runtime_with_ch, now)
        due = event["at"] - 86400
        mr.tick(self.db, runtime_with_ch, due)
        oid = self.db.execute("SELECT id FROM outbox").fetchone()[0]
        # Simulate an actively running live-lease transport owned by current process!
        with self.db:
            self.db.execute(
                "UPDATE outbox SET lease_token='live-tok', lease_boot_id=?, lease_pid=?, lease_mono_until=?, lease_owner_start=? WHERE id=?",
                (pc.get_system_boot_id() or "", os.getpid(), time.monotonic() + 300.0, pc.process_start_time(os.getpid()) or "", oid),
            )

        runtime_no_ch = {
            "enabled": True,
            "config": {
                "papers": ["P1"],
                "notification_channels": [],
                "paper_metadata": {"P1": {"title": "Paper", "venue": "Example 2027", "venue_id": venue}},
            },
        }
        with patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1"}, clear=False):
            mr.tick(self.db, runtime_no_ch, due + 10)
        # Active live-lease outbox row MUST NOT be deleted or prematurely marked 'sent'!
        self.assertEqual(self.db.execute("SELECT count(*) FROM outbox WHERE id=?", (oid,)).fetchone()[0], 1)
        self.assertEqual(
            self.db.execute("SELECT status FROM milestone_reminders WHERE outbox_id=?", (oid,)).fetchone()[0],
            "queued",
        )

    def test_r2_p1_3_two_phase_channel_publish_faults_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as td:
            app = create_app(td)
            with TestClient(app, raise_server_exceptions=False) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                db_file = Path(td) / "monitor.sqlite3"
                con = w.connect(str(db_file))
                try:
                    with con:
                        con.execute(
                            "INSERT INTO outbox(body, channel_id, msg_id, lease_token, next_try, routing_source) "
                            "VALUES ('stale-pre-channel', '', 'm-stale', '', 0, 'unrouted')"
                        )
                finally:
                    con.close()

                # (A) Fault at os.replace (store.save_unlocked raises OSError): HTTP 500, disk/memory/DB unchanged,
                #     and pending_channel_sync is cleanly compensated!
                with patch.object(app.state.store, "save_unlocked", side_effect=OSError("disk full")):
                    r_oserr = client.post(
                        "/api/notifications/channels",
                        json={
                            "type": "slack",
                            "name": "FailDisk",
                            "enabled": True,
                            "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/FAIL"},
                        },
                        headers=CSRF,
                    )
                self.assertEqual(r_oserr.status_code, 500)
                self.assertEqual(client.get("/api/notifications/channels").json()["channels"], [])
                con = w.connect(str(db_file))
                try:
                    self.assertFalse(w.has_pending_channel_sync(con))
                finally:
                    con.close()

                # (B) Fault at final db.commit() of Tx2 (AFTER os.replace succeeded):
                #     HTTP 500, pending_channel_sync persists, memory reloaded to match disk (no split-brain),
                #     deliver() sends 0 stale messages while pending_channel_sync exists,
                #     and reconcile_channel_routing_state() rolls forward Tx2 and prunes stale outbox!
                orig_connect = mw.connect_state_db
                commit_calls = {"count": 0}

                class _FailingTx2Conn:
                    def __init__(self, inner):
                        self._inner = inner

                    def commit(self):
                        commit_calls["count"] += 1
                        if commit_calls["count"] >= 2:
                            raise sqlite3.OperationalError("simulated Tx2 commit failure")
                        return self._inner.commit()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                def _wrapping_connect(path):
                    return _FailingTx2Conn(orig_connect(path))

                with patch.object(mw, "connect_state_db", side_effect=_wrapping_connect):
                    r_tx2 = client.post(
                        "/api/notifications/channels",
                        json={
                            "type": "slack",
                            "name": "CommitFail",
                            "enabled": True,
                            "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/TX2"},
                        },
                        headers=CSRF,
                    )
                self.assertEqual(r_tx2.status_code, 500)
                # Memory MUST reflect the committed disk settings (zero split-brain _disk_sig!).
                self.assertEqual(len(client.get("/api/notifications/channels").json()["channels"]), 1)
                con = w.connect(str(db_file))
                try:
                    self.assertTrue(w.has_pending_channel_sync(con))
                    # While pending_channel_sync is present (without MONITOR_SETTINGS_DIR auto-reconcile),
                    # deliver() MUST send 0 stale messages!
                    sent_during_pending = []
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": "", "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                        "app.notifiers.send_channel", side_effect=lambda ch, body, **kw: sent_during_pending.append((ch["id"], body))
                    ), patch.object(w.stop, "wait"):
                        w.deliver(
                            con,
                            now=time.time() + 1000,
                            channels=[{"id": "any", "type": "slack", "enabled": True, "config": {}}],
                        )
                    self.assertEqual(sent_during_pending, [])
                finally:
                    con.close()

                # Reconcile rolls forward Tx2 cleanly: bumps gen, syncs enabled channel, prunes stale outbox, clears pending!
                action = mw.reconcile_channel_routing_state(app.state.store)
                self.assertEqual(action, "rolled_forward")
                con = w.connect(str(db_file))
                try:
                    self.assertFalse(w.has_pending_channel_sync(con))
                    st = w.read_channel_routing_state(con)
                    self.assertEqual(len(st["enabled_channel_ids"]), 1)
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                finally:
                    con.close()

    def test_r2_p1_4_channel_config_hash_aborts_stale_put_and_legacy_cli_isolated_from_managed_slack(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            # Part 1: Unmanaged CLI enqueues legacy_env_cli Feishu row, then same DB opens in managed mode
            #         and creates first Slack channel -> 0 Feishu CLI messages forwarded to Slack!
            con = w.connect(str(db_file))
            try:
                with patch.dict(
                    os.environ,
                    {"MONITOR_SETTINGS_DIR": "", "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/cli"},
                    clear=False,
                ):
                    w.enqueue_messages(con, ["cli-feishu-msg"], record_desktop=False)
                self.assertEqual(
                    con.execute("SELECT routing_source FROM outbox").fetchone()[0],
                    "legacy_env_cli",
                )
            finally:
                con.close()

            app = create_app(td)
            with TestClient(app) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_slack = client.post(
                    "/api/notifications/channels",
                    json={
                        "type": "slack",
                        "name": "Managed Slack",
                        "enabled": True,
                        "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/OLD"},
                    },
                    headers=CSRF,
                )
                self.assertEqual(r_slack.status_code, 200)
                ch_id = r_slack.json()["channel"]["id"]

                con = w.connect(str(db_file))
                try:
                    sent_urls = []
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                    ), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1000)
                    self.assertEqual(sent_urls, [], "legacy_env_cli row MUST NEVER be forwarded to managed Slack!")

                    # Part 2: Enqueue a named Slack message, pre-load pre-PUT channel object, then PUT new URL!
                    w.enqueue_messages(con, ["named-slack-msg"], channel_ids=[ch_id], record_desktop=False)
                    pre_put_channels = n.get_enabled_channels(app.state.store.data["config"])
                    gen_before = w.read_channel_routing_state(con)["channel_config_gen"]

                    r_put = client.put(
                        f"/api/notifications/channels/{ch_id}",
                        json={"enabled": True, "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/NEW"}},
                        headers=CSRF,
                    )
                    self.assertEqual(r_put.status_code, 200)
                    gen_after = w.read_channel_routing_state(con)["channel_config_gen"]
                    self.assertGreater(gen_after, gen_before)

                    # Stale sender holding pre-PUT channel object MUST abort at pre-transport gate (0 sends to OLD URL)!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                    ), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1000, channels=pre_put_channels)
                    self.assertEqual(sent_urls, [], "Stale pre-PUT channel config MUST NOT send to OLD URL!")
                    # Row remains queued with cleared lease; next cycle loads fresh config and delivers to NEW URL!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                    ), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1000)
                    self.assertEqual(sent_urls, [("https://hooks.slack.com/services/T1/B1/NEW", "named-slack-msg")])
                finally:
                    con.close()

    def test_r2_p2_2_direct_enqueue_messages_validates_routing_atomically_in_tx(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            con_b = w.connect(str(db_file))
            try:
                with con_b:
                    w.sync_channel_routing_state_in_tx(
                        con_b,
                        enabled_channel_ids=["ch-del"],
                        channel_hashes={"ch-del": "h1"},
                        settings_dir_managed=True,
                        old_enabled_ids=[],
                    )
                # Con B starts a write tx removing ch-del; producer thread opens its own SQLite connection
                # and calls direct enqueue_messages() (no outer tx) concurrently -> producer's BEGIN IMMEDIATE
                # blocks until Con B commits, then observes ch-del removed inside the same write tx!
                con_b.execute("BEGIN IMMEDIATE")
                w.sync_channel_routing_state_in_tx(
                    con_b,
                    enabled_channel_ids=[],
                    channel_hashes={},
                    settings_dir_managed=True,
                    old_enabled_ids=["ch-del"],
                    prune_removed_ids={"ch-del"},
                )

                enqueue_done = threading.Event()
                errors = []

                def _producer():
                    con_a = w.connect(str(db_file))
                    try:
                        w.enqueue_messages(con_a, ["late-direct"], channel_ids=["ch-del"], record_desktop=False)
                    except Exception as exc:
                        errors.append(exc)
                    finally:
                        con_a.close()
                        enqueue_done.set()

                t = threading.Thread(target=_producer)
                t.start()
                # Direct enqueue_messages() MUST be waiting on BEGIN IMMEDIATE (cannot read pre-delete state yet)!
                self.assertFalse(enqueue_done.wait(timeout=0.15))
                con_b.commit()
                self.assertTrue(enqueue_done.wait(timeout=5.0))
                t.join(timeout=5.0)
                self.assertEqual(errors, [])
                self.assertEqual(con_b.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
            finally:
                con_b.close()

    def test_r2_p2_3_reminder_revocation_never_deletes_unrelated_reused_rowid(self):
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            # Create legacy non-AUTOINCREMENT outbox table so SQLite reuses ROWID=1 after deletion!
            raw = sqlite3.connect(str(db_file))
            try:
                raw.executescript(
                    """
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT,
                        msg_id TEXT NOT NULL DEFAULT '',
                        lease_token TEXT NOT NULL DEFAULT ''
                    );
                    """
                )
                raw.commit()
            finally:
                raw.close()

            con = w.connect(str(db_file))
            try:
                with con:
                    con.execute("INSERT INTO snapshots VALUES ('P1', '{}')")
                    con.execute("INSERT INTO paper_sync_meta(paper, active, lifecycle_id) VALUES ('P1', 1, 1)")
                    w.sync_channel_routing_state_in_tx(
                        con, enabled_channel_ids=[], settings_dir_managed=True, old_enabled_ids=[]
                    )
                    # Reminder points to stale outbox_id=1 (which was already consumed & deleted earlier).
                    con.execute(
                        "INSERT INTO milestone_reminders VALUES ('rem-old', 'P1', 100.0, 200.0, 'queued', 1, 100.0)"
                    )
                    # Unrelated notification reuses ROWID=1 with reminder_id=NULL!
                    con.execute(
                        "INSERT INTO outbox(id, body, channel_id, reminder_id, msg_id, lease_token) "
                        "VALUES (1, 'unrelated-alert', 'ch-other', NULL, 'msg-unrelated', '')"
                    )
                self.assertEqual(con.execute("SELECT id FROM outbox").fetchone()[0], 1)
                with patch.dict(os.environ, {"MONITOR_DESKTOP_MODE": "1"}, clear=False):
                    mr.tick(con, {"enabled": True, "config": {"papers": ["P1"], "channels": []}}, now=500.0)
                # Reminder is expired/skipped, while unrelated ROWID=1 notification MUST remain untouched!
                self.assertEqual(con.execute("SELECT status FROM milestone_reminders WHERE id='rem-old'").fetchone()[0], "skipped")
                rows = con.execute("SELECT id, body, msg_id FROM outbox").fetchall()
                self.assertEqual(rows, [(1, "unrelated-alert", "msg-unrelated")])
            finally:
                con.close()

    def test_r3_p1_1_empty_outbox_deliver_and_observe_reconcile_and_defer_on_unreadable(self):
        with tempfile.TemporaryDirectory() as td:
            app = create_app(td)
            with TestClient(app, raise_server_exceptions=False) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                db_file = Path(td) / "monitor.sqlite3"
                # Seed baseline snapshot for P1 with empty outbox.
                con = w.connect(str(db_file))
                try:
                    w.observe(con, "P1", {"P1": {"id": "P1", "content": {"title": {"value": "Paper 1"}}}})
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                finally:
                    con.close()

                # Inject Tx2 commit failure on 0 -> 1 first Slack channel creation (outbox is EMPTY!).
                orig_connect = mw.connect_state_db
                commit_calls = {"count": 0}

                class _FailTx2:
                    def __init__(self, inner):
                        self._inner = inner

                    def commit(self):
                        commit_calls["count"] += 1
                        if commit_calls["count"] >= 2:
                            raise sqlite3.OperationalError("tx2 commit fail")
                        return self._inner.commit()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                with patch.object(mw, "connect_state_db", side_effect=lambda p: _FailTx2(orig_connect(p))):
                    r = client.post(
                        "/api/notifications/channels",
                        json={
                            "type": "slack",
                            "name": "First Slack",
                            "enabled": True,
                            "config": {"webhook_url": "https://hooks.slack.com/services/T1/B1/R3P11"},
                        },
                        headers=CSRF,
                    )
                self.assertEqual(r.status_code, 500)

                con = w.connect(str(db_file))
                try:
                    self.assertTrue(w.has_pending_channel_sync(con))
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                    # Part A: deliver() on EMPTY outbox MUST still reconcile pending_channel_sync!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False):
                        w.deliver(con, now=time.time() + 1000)
                    self.assertFalse(w.has_pending_channel_sync(con))
                    st = w.read_channel_routing_state(con)
                    self.assertEqual(len(st["enabled_channel_ids"]), 1)

                    # Now observe() enqueues cleanly to the recovered Slack channel!
                    snap_v2 = {
                        "P1": {"id": "P1", "content": {"title": {"value": "Paper 1"}}},
                        "R1": {"id": "R1", "content": {"rating": {"value": "8: Accept"}}, "invitations": ["V/-/Official_Review"]},
                    }
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False):
                        res = w.observe(con, "P1", snap_v2)
                    self.assertTrue(res["notified"])
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

                    # Part B: Unresolved pending_channel_sync + temporarily unreadable settings.enc during observe()
                    #         MUST NOT advance snapshot & drop notification; once readable, retry reconciles & enqueues!
                    with con:
                        con.execute("DELETE FROM outbox")
                    w.mark_pending_channel_sync(
                        con,
                        target_fingerprint=w.settings_routing_fingerprint(app.state.store.data["config"]),
                        old_enabled_ids=[],
                        new_enabled_ids=st["enabled_channel_ids"],
                        new_channel_hashes=st["channel_hashes"],
                        removed_ids=[],
                    )
                    snap_v3 = {
                        "P1": {"id": "P1", "content": {"title": {"value": "Paper 1"}}},
                        "R1": {"id": "R1", "content": {"rating": {"value": "9: Strong Accept"}}, "invitations": ["V/-/Official_Review"]},
                    }
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False), patch(
                        "app.monitor_accounts.read_settings_payload", side_effect=OSError("transient read error")
                    ):
                        with self.assertRaises(RuntimeError):
                            w.observe(con, "P1", snap_v3)
                    # Prior snapshot (v2) MUST remain intact and pending_channel_sync preserved!
                    self.assertTrue(w.has_pending_channel_sync(con))
                    self.assertEqual(w.load_snapshot(con, "P1")["R1"]["content"]["rating"]["value"], "8: Accept")

                    # Once settings.enc is readable again, observe() auto-reconciles, updates snapshot, and enqueues!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": ""}, clear=False):
                        res_ok = w.observe(con, "P1", snap_v3)
                    self.assertTrue(res_ok["notified"])
                    self.assertFalse(w.has_pending_channel_sync(con))
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
                finally:
                    con.close()

    def test_r3_p1_2_unreadable_settings_keeps_pending_sync_and_blocks_startup_env_feishu_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            app = create_app(td)
            with TestClient(app, raise_server_exceptions=False) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                old_url = "https://open.feishu.cn/open-apis/bot/v2/hook/old-r3p12"
                new_url = "https://open.feishu.cn/open-apis/bot/v2/hook/new-r3p12"
                r1 = client.post(
                    "/api/notifications/channels",
                    json={"type": "feishu", "name": "Feishu", "enabled": True, "config": {"webhook": old_url, "secret": ""}},
                    headers=CSRF,
                )
                self.assertEqual(r1.status_code, 200)
                ch_id = r1.json()["channel"]["id"]
                db_file = Path(td) / "monitor.sqlite3"

                # Enqueue a message while old URL is active.
                con = w.connect(str(db_file))
                try:
                    w.enqueue_messages(con, ["msg-r3p12"], channel_ids=[ch_id], record_desktop=False)
                finally:
                    con.close()

                # PUT new Feishu URL -> inject Tx2 db.commit() failure so disk has NEW URL while SQLite has OLD hash + pending!
                orig_connect = mw.connect_state_db
                commit_calls = {"count": 0}

                class _FailTx2:
                    def __init__(self, inner):
                        self._inner = inner

                    def commit(self):
                        commit_calls["count"] += 1
                        if commit_calls["count"] >= 2:
                            raise sqlite3.OperationalError("tx2 commit fail")
                        return self._inner.commit()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                with patch.object(mw, "connect_state_db", side_effect=lambda p: _FailTx2(orig_connect(p))):
                    r_put = client.put(
                        f"/api/notifications/channels/{ch_id}",
                        json={"enabled": True, "config": {"webhook": new_url, "secret": ""}},
                        headers=CSRF,
                    )
                self.assertEqual(r_put.status_code, 500)

                con = w.connect(str(db_file))
                try:
                    sent_urls = []
                    # Inject OSError in read_settings_payload WITH startup FEISHU_WEBHOOK_URL=old_url in env:
                    # pending_channel_sync MUST NOT be cleared and 0 messages may be sent to old_url!
                    with patch.dict(
                        os.environ,
                        {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": old_url},
                        clear=False,
                    ), patch(
                        "app.monitor_accounts.read_settings_payload", side_effect=OSError("EIO settings unreadable")
                    ), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook"), body)),
                    ), patch.object(w, "send_feishu", side_effect=lambda body: sent_urls.append(("env_feishu", body))), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1000)
                        w.deliver(con, now=time.time() + 1005)
                    self.assertTrue(w.has_pending_channel_sync(con), "Unreadable settings MUST preserve pending_channel_sync!")
                    self.assertEqual(sent_urls, [], "Unreadable managed settings MUST NEVER fall back to old env Feishu URL!")

                    # Once settings.enc is readable again, deliver() rolls forward Tx2 and delivers to NEW URL!
                    with patch.dict(
                        os.environ,
                        {"MONITOR_SETTINGS_DIR": td, "FEISHU_WEBHOOK_URL": old_url},
                        clear=False,
                    ), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook"), body)),
                    ), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1010)
                    self.assertFalse(w.has_pending_channel_sync(con))
                    self.assertEqual(sent_urls, [(new_url, "msg-r3p12")])
                finally:
                    con.close()

    def test_r3_p2_2_deliver_never_deletes_unrelated_reused_rowid_or_falsely_marks_reminder_sent(self):
        for case_name, expires_ts in (("expired_old_reminder", 100.0), ("unexpired_old_reminder", 9999999999.0)):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                # Create legacy non-AUTOINCREMENT outbox table so SQLite reuses ROWID=1!
                raw = sqlite3.connect(str(db_file))
                try:
                    raw.executescript(
                        """
                        CREATE TABLE outbox (
                            id INTEGER PRIMARY KEY,
                            body TEXT NOT NULL,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            next_try REAL NOT NULL DEFAULT 0,
                            channel_id TEXT NOT NULL DEFAULT '',
                            reminder_id TEXT,
                            msg_id TEXT NOT NULL DEFAULT '',
                            lease_token TEXT NOT NULL DEFAULT ''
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
                    # Old reminder referenced outbox_id=1; row 1 was already consumed/deleted and reused by a normal alert!
                    raw.execute(
                        "INSERT INTO milestone_reminders VALUES ('rem-reused', 'P1', 50.0, ?, 'queued', 1, 50.0)",
                        (expires_ts,),
                    )
                    raw.execute(
                        "INSERT INTO outbox(id, body, channel_id, reminder_id, msg_id, lease_token) "
                        "VALUES (1, 'normal-paper-update', '', NULL, 'msg-normal-1', '')"
                    )
                    raw.commit()
                finally:
                    raw.close()

                con = w.connect(str(db_file))
                try:
                    delivered = []
                    with patch.object(w.stop, "wait"):
                        w.deliver(con, delivered.append, now=500.0)
                    # Normal notification reusing id=1 MUST be delivered intact, NOT deleted by expired old reminder,
                    # and MUST NOT falsely mark unexpired old reminder as 'sent'!
                    self.assertEqual(delivered, ["normal-paper-update"])
                    self.assertEqual(
                        con.execute("SELECT status FROM milestone_reminders WHERE id='rem-reused'").fetchone()[0],
                        "queued",
                    )
                finally:
                    con.close()

    def test_r4_p1_1_transient_settings_read_error_never_commits_snapshot_or_drops_external_notification(self):
        from fastapi.testclient import TestClient
        from app import monitor_web as mw

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r4p11testsecret"
        pid = "P_R4P11"
        base_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R4P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "6: Weak Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        updated_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R4P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        third_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R4P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "9: Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            app = create_app(td)

            with TestClient(app, raise_server_exceptions=False) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_create = client.post(
                    "/api/notifications/channels",
                    json={"type": "slack", "name": "Slack R4", "enabled": True, "config": {"webhook_url": slack_url}},
                    headers=CSRF,
                )
                self.assertEqual(r_create.status_code, 200)
                slack_ch_id = r_create.json()["channel"]["id"]

                con = w.connect(str(db_file))
                try:
                    self.assertFalse(w.has_pending_channel_sync(con))
                    w.activate_paper_lifecycle(con, pid)
                    # Establish baseline snapshot (rating 6).
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False):
                        w.observe(con, pid, base_snap, silent=True)
                    with con:
                        con.execute("DELETE FROM outbox")
                        con.execute("DELETE FROM desktop_events")

                    # 1) Inject transient OSError on reading managed settings during production check_paper_once():
                    #    MUST defer (NOT commit rating 8 snapshot, 0 desktop_events, 0 outbox rows).
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch.object(
                        w, "fetch_snapshot", return_value=(updated_snap, MagicMock(), updated_snap[pid])
                    ), patch(
                        "app.monitor_accounts.read_settings_payload",
                        side_effect=OSError("transient settings read failure"),
                    ):
                        with self.assertRaises(RuntimeError):
                            w.check_paper_once(con, pid, refresh_calendar=False)

                    stored_after_err = json.loads(
                        con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                    )
                    self.assertEqual(stored_after_err["R1"]["content"]["rating"]["value"], "6: Weak Accept")
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    self.assertEqual(con.execute("SELECT count(*) FROM desktop_events").fetchone()[0], 0)

                    # 2) Temporarily move settings.enc away while Slack channel is active in SQLite (no pending sync):
                    #    MUST ALSO defer and preserve rating 6 snapshot!
                    enc_path = Path(td) / "settings.enc"
                    away_path = Path(td) / "settings.enc.away"
                    enc_path.rename(away_path)
                    try:
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch.object(
                            w, "fetch_snapshot", return_value=(updated_snap, MagicMock(), updated_snap[pid])
                        ):
                            with self.assertRaises(RuntimeError):
                                w.check_paper_once(con, pid, refresh_calendar=False)
                        stored_after_missing = json.loads(
                            con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                        )
                        self.assertEqual(stored_after_missing["R1"]["content"]["rating"]["value"], "6: Weak Accept")
                        self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    finally:
                        away_path.rename(enc_path)

                    # 3) Re-run production check_paper_once() with SAME snapshot after settings recover:
                    #    snapshot updates to rating 8 AND exactly 1 Slack outbox row is created!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch.object(
                        w, "fetch_snapshot", return_value=(updated_snap, MagicMock(), updated_snap[pid])
                    ):
                        res = w.check_paper_once(con, pid, refresh_calendar=False)
                    self.assertTrue(res["changed"])
                    self.assertTrue(res["notified"])
                    stored_recovered = json.loads(
                        con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                    )
                    self.assertEqual(stored_recovered["R1"]["content"]["rating"]["value"], "8: Strong Accept")
                    outbox_rows = con.execute("SELECT channel_id FROM outbox").fetchall()
                    self.assertEqual(outbox_rows, [(slack_ch_id,)])
                    self.assertEqual(con.execute("SELECT count(*) FROM desktop_events").fetchone()[0], 1)

                    # 4) Control: confirmed 0 external channels (readable settings.enc) STILL commits snapshot
                    #    and writes desktop_events with 0 outbox rows!
                    r_del = client.delete(f"/api/notifications/channels/{slack_ch_id}", headers=CSRF)
                    self.assertEqual(r_del.status_code, 200)
                    with con:
                        con.execute("DELETE FROM outbox")
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch.object(
                        w, "fetch_snapshot", return_value=(third_snap, MagicMock(), third_snap[pid])
                    ):
                        res_zero = w.check_paper_once(con, pid, refresh_calendar=False)
                    self.assertTrue(res_zero["changed"])
                    self.assertTrue(res_zero["notified"])
                    stored_zero = json.loads(
                        con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                    )
                    self.assertEqual(stored_zero["R1"]["content"]["rating"]["value"], "9: Accept")
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    self.assertEqual(con.execute("SELECT count(*) FROM desktop_events").fetchone()[0], 2)
                finally:
                    con.close()

    def test_r4_p1_2_missing_and_nondict_settings_preserve_pending_channel_sync_until_restored(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_accounts as ma
        from app import monitor_web as mw

        old_url = "https://open.feishu.cn/open-apis/bot/v2/hook/r4p12-old-hook"
        new_url = "https://open.feishu.cn/open-apis/bot/v2/hook/r4p12-new-hook"

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            app = create_app(td)

            with TestClient(app, raise_server_exceptions=False) as client:
                self.assertEqual(
                    client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_create = client.post(
                    "/api/notifications/channels",
                    json={"type": "feishu", "name": "Feishu R4", "enabled": True, "config": {"webhook": old_url, "secret": ""}},
                    headers=CSRF,
                )
                self.assertEqual(r_create.status_code, 200)
                ch_id = r_create.json()["channel"]["id"]
                store = mw.Store(td)

                con_seed = w.connect(str(db_file))
                try:
                    w.enqueue_messages(con_seed, ["msg-r4p12"], channel_ids=[ch_id], record_desktop=False)
                finally:
                    con_seed.close()

                # Real PUT updates URL from old -> new, injecting Tx2 db.commit() failure -> HTTP 500!
                orig_connect = mw.connect_state_db
                commit_calls = {"count": 0}

                class _FailTx2:
                    def __init__(self, inner):
                        self._inner = inner

                    def commit(self):
                        commit_calls["count"] += 1
                        if commit_calls["count"] >= 2:
                            raise sqlite3.OperationalError("tx2 commit fail")
                        return self._inner.commit()

                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                with patch.object(mw, "connect_state_db", side_effect=lambda p: _FailTx2(orig_connect(p))):
                    r_put = client.put(
                        f"/api/notifications/channels/{ch_id}",
                        json={"enabled": True, "config": {"webhook": new_url, "secret": ""}},
                        headers=CSRF,
                    )
                self.assertEqual(r_put.status_code, 500)

                enc_path = Path(td) / "settings.enc"
                away_path = Path(td) / "settings.enc.moved"
                key_bytes = (Path(td) / "settings.key").read_bytes()

                con = w.connect(str(db_file))
                try:
                    pending = w.read_pending_channel_sync(con)
                    self.assertIsNotNone(pending)
                    self.assertTrue(pending["previous_fingerprint"])
                    self.assertNotEqual(pending["previous_fingerprint"], pending["target_fingerprint"])

                    sent_urls = []
                    # 1) Temporarily move settings.enc away -> deliver() AND both reconcilers MUST preserve pending!
                    enc_path.rename(away_path)
                    try:
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch(
                            "app.notifiers.send_channel",
                            side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook"), body)),
                        ), patch.object(w.stop, "wait"):
                            w.deliver(con, now=time.time() + 1000)
                        self.assertEqual(w.reconcile_channel_routing_state_from_dir(td, str(db_file)), "deferred_unreadable")
                        self.assertEqual(mw.reconcile_channel_routing_state(store), "deferred_unreadable")
                        self.assertTrue(w.has_pending_channel_sync(con), "Missing settings.enc MUST keep pending_channel_sync!")
                        self.assertEqual(sent_urls, [])

                        # 2) Non-dict JSON in settings.enc -> strict read raises ValueError, NEVER folds to {}!
                        enc_path.write_bytes(Fernet(key_bytes).encrypt(json.dumps(["not", "a", "dict"]).encode()))
                        with self.assertRaises(ValueError):
                            ma.read_settings_payload(td, strict=True)
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch(
                            "app.notifiers.send_channel",
                            side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook"), body)),
                        ), patch.object(w.stop, "wait"):
                            w.deliver(con, now=time.time() + 1005)
                        self.assertEqual(w.reconcile_channel_routing_state_from_dir(td, str(db_file)), "deferred_unreadable")
                        self.assertEqual(mw.reconcile_channel_routing_state(store), "deferred_unreadable")
                        self.assertTrue(w.has_pending_channel_sync(con), "Non-dict settings.enc MUST keep pending_channel_sync!")
                        self.assertEqual(sent_urls, [])
                    finally:
                        if enc_path.exists():
                            enc_path.unlink()
                        away_path.rename(enc_path)

                    # 3) Once committed settings.enc returns -> deliver() auto-rolls forward and sends 1x to NEW URL!
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook"), body)),
                    ), patch.object(w.stop, "wait"):
                        w.deliver(con, now=time.time() + 1010)
                    self.assertFalse(w.has_pending_channel_sync(con))
                    self.assertEqual(sent_urls, [(new_url, "msg-r4p12")])
                finally:
                    con.close()

    def test_r4_p2_1_legacy_migration_never_rebinds_real_score_update_card_reusing_rowid(self):
        from app import feishu_cards as fc

        pid = "P_SCORE_R4"
        before_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper Score R4"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        after_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper Score R4"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        score_cards = fc.update_cards(pid, before_snap, after_snap, lang="zh-CN")
        self.assertEqual(len(score_cards), 1)
        self.assertEqual(score_cards[0]["header"]["template"], "orange")
        score_body = fc.encode_card(score_cards[0], lang="zh-CN")
        self.assertIn(f"forum?id={pid}", score_body)

        for case_name, expires_ts in (("expired_old_reminder", 100.0), ("unexpired_old_reminder", 9999999999.0)):
            with self.subTest(case=case_name), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                raw = sqlite3.connect(str(db_file))
                try:
                    raw.executescript(
                        """
                        CREATE TABLE outbox (
                            id INTEGER PRIMARY KEY,
                            body TEXT NOT NULL,
                            attempts INTEGER NOT NULL DEFAULT 0,
                            next_try REAL NOT NULL DEFAULT 0,
                            channel_id TEXT NOT NULL DEFAULT '',
                            reminder_id TEXT,
                            msg_id TEXT NOT NULL DEFAULT '',
                            lease_token TEXT NOT NULL DEFAULT ''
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
                    # Old reminder pointed to outbox_id=1; row 1 was consumed and reused by a REAL orange score card!
                    raw.execute(
                        "INSERT INTO milestone_reminders VALUES ('rem-score-collision', ?, 50.0, ?, 'queued', 1, 50.0)",
                        (pid, expires_ts),
                    )
                    raw.execute(
                        "INSERT INTO outbox(id, body, channel_id, reminder_id, msg_id, lease_token) "
                        "VALUES (1, ?, '', NULL, 'msg-score-1', '')",
                        (score_body,),
                    )
                    raw.commit()
                finally:
                    raw.close()

                con = w.connect(str(db_file))
                try:
                    # Migration MUST NOT rebind real score-update card to old reminder!
                    self.assertIsNone(con.execute("SELECT reminder_id FROM outbox WHERE id=1").fetchone()[0])
                    self.assertIsNone(
                        con.execute("SELECT outbox_id FROM milestone_reminders WHERE id='rem-score-collision'").fetchone()[0]
                    )
                    delivered = []
                    with patch.object(w.stop, "wait"):
                        w.deliver(con, delivered.append, now=500.0)
                    self.assertEqual(delivered, [score_body])
                    self.assertEqual(
                        con.execute("SELECT status FROM milestone_reminders WHERE id='rem-score-collision'").fetchone()[0],
                        "queued",
                    )
                finally:
                    con.close()

        # Positive control: genuine legacy milestone reminder card (v0.1.0-v0.1.5 without envelope metadata)
        # IS accurately rebound during connect() migration!
        legacy_rem_card = mr.reminder_card(
            pid,
            {"title": "Paper Score R4", "venue": "ICLR 2027"},
            {"label": "Rebuttal", "venue_id": "ICLR.cc/2027/Conference"},
            {"key": "rebuttal_end", "label": "Rebuttal Deadline", "precision": "timestamp", "at": 1_800_000_000.0},
            1_800_000_000.0,
            60,
            lang="zh-CN",
        )
        legacy_rem_body = fc.encode_card(legacy_rem_card, lang="zh-CN")
        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            raw = sqlite3.connect(str(db_file))
            try:
                raw.executescript(
                    """
                    CREATE TABLE outbox (
                        id INTEGER PRIMARY KEY,
                        body TEXT NOT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        next_try REAL NOT NULL DEFAULT 0,
                        channel_id TEXT NOT NULL DEFAULT '',
                        reminder_id TEXT,
                        msg_id TEXT NOT NULL DEFAULT '',
                        lease_token TEXT NOT NULL DEFAULT ''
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
                raw.execute(
                    "INSERT INTO milestone_reminders VALUES ('rem-genuine-legacy', ?, 50.0, 9999999999.0, 'queued', 1, 50.0)",
                    (pid,),
                )
                raw.execute(
                    "INSERT INTO outbox(id, body, channel_id, reminder_id, msg_id, lease_token) "
                    "VALUES (1, ?, '', NULL, 'msg-rem-1', '')",
                    (legacy_rem_body,),
                )
                raw.commit()
            finally:
                raw.close()

            con = w.connect(str(db_file))
            try:
                self.assertEqual(
                    con.execute("SELECT reminder_id FROM outbox WHERE id=1").fetchone()[0],
                    "rem-genuine-legacy",
                )
                delivered = []
                with patch.object(w.stop, "wait"):
                    w.deliver(con, delivered.append, now=500.0)
                self.assertEqual(delivered, [legacy_rem_body])
                self.assertEqual(
                    con.execute("SELECT status FROM milestone_reminders WHERE id='rem-genuine-legacy'").fetchone()[0],
                    "sent",
                )
            finally:
                con.close()

    def test_r5_p1_1_startup_sync_preserves_verified_routing_on_missing_or_corrupt_settings_and_recovers(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_web as mw

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r5p11testsecret"
        pid = "P_R5P11"
        base_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R5P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        updated_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R5P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        for fault_mode in ("missing_file", "encrypted_list", "encrypted_bad_config"):
            with self.subTest(fault_mode=fault_mode), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                enc_path = Path(td) / "settings.enc"
                backup_path = Path(td) / "settings.enc.backup"
                key_path = Path(td) / "settings.key"

                # 1) Initial lifespan: setup admin, create Slack channel, seed baseline=5 + 1 queued Slack outbox row.
                app1 = create_app(td)
                with TestClient(app1, raise_server_exceptions=False) as client1:
                    self.assertEqual(
                        client1.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                        200,
                    )
                    r_create = client1.post(
                        "/api/notifications/channels",
                        json={"type": "slack", "name": "Slack R5", "enabled": True, "config": {"webhook_url": slack_url}},
                        headers=CSRF,
                    )
                    self.assertEqual(r_create.status_code, 200)
                    slack_ch_id = r_create.json()["channel"]["id"]

                    con_seed = w.connect(str(db_file))
                    try:
                        w.activate_paper_lifecycle(con_seed, pid)
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False):
                            w.observe(con_seed, pid, base_snap, silent=True)
                        with con_seed:
                            con_seed.execute("DELETE FROM outbox")
                            con_seed.execute("DELETE FROM desktop_events")
                        w.enqueue_messages(
                            con_seed,
                            ["queued-before-restart"],
                            channel_ids=[slack_ch_id],
                            record_desktop=False,
                        )
                        state_before = w.read_channel_routing_state(con_seed)
                        self.assertEqual(state_before["enabled_channel_ids"], [slack_ch_id])
                        self.assertTrue(state_before["synced_fingerprint"])
                        self.assertFalse(w.has_pending_channel_sync(con_seed))
                    finally:
                        con_seed.close()

                # 2) Lifespan 1 is shut down. Inject startup fault before starting Lifespan 2!
                key_bytes = key_path.read_bytes()
                enc_path.rename(backup_path)
                if fault_mode == "encrypted_list":
                    enc_path.write_bytes(Fernet(key_bytes).encrypt(json.dumps([]).encode()))
                elif fault_mode == "encrypted_bad_config":
                    enc_path.write_bytes(Fernet(key_bytes).encrypt(json.dumps({"config": []}).encode()))

                app2 = create_app(td)
                with TestClient(app2, raise_server_exceptions=False) as client2:
                    con_check = w.connect(str(db_file))
                    try:
                        # SQLite verified routing state MUST remain intact (NEVER overwritten to []!).
                        state_during_fault = w.read_channel_routing_state(con_check)
                        self.assertEqual(state_during_fault["enabled_channel_ids"], [slack_ch_id])
                        self.assertEqual(state_during_fault["channel_hashes"], state_before["channel_hashes"])
                        self.assertEqual(state_during_fault["synced_fingerprint"], state_before["synced_fingerprint"])
                        self.assertFalse(w.has_pending_channel_sync(con_check))
                        self.assertEqual(con_check.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)

                        # 3) Restore original settings.enc inside the SAME running Lifespan 2!
                        if enc_path.exists():
                            enc_path.unlink()
                        backup_path.rename(enc_path)

                        # Web Store hot-reloads cleanly on login + GET channels in the same lifespan!
                        r_login = client2.post("/api/login", json={"password": "test-password-123"}, headers=CSRF)
                        self.assertEqual(r_login.status_code, 200)
                        r_list = client2.get("/api/notifications/channels")
                        self.assertEqual(r_list.status_code, 200)
                        self.assertEqual([c["id"] for c in r_list.json()["channels"]], [slack_ch_id])

                        # Real deliver() MUST deliver the 1 historical queued Slack message!
                        sent = []
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch(
                            "app.notifiers.send_channel",
                            side_effect=lambda ch, body, **kw: sent.append((ch["config"].get("webhook_url"), body)),
                        ), patch.object(w.stop, "wait"):
                            w.deliver(con_check, now=time.time() + 1000)
                        self.assertEqual(sent, [(slack_url, "queued-before-restart")])
                        self.assertEqual(con_check.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                        # Real check_paper_once() for score 5 -> 8 updates snapshot AND enqueues 1 new Slack row!
                        with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False), patch.object(
                            w, "fetch_snapshot", return_value=(updated_snap, MagicMock(), updated_snap[pid])
                        ):
                            res = w.check_paper_once(con_check, pid, refresh_calendar=False)
                        self.assertTrue(res["changed"])
                        self.assertTrue(res["notified"])
                        stored = json.loads(
                            con_check.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                        )
                        self.assertEqual(stored["R1"]["content"]["rating"]["value"], "8: Strong Accept")
                        self.assertEqual(
                            con_check.execute("SELECT channel_id FROM outbox").fetchall(),
                            [(slack_ch_id,)],
                        )
                    finally:
                        con_check.close()

        # Control 1: Brand-new first-run directory without settings.enc initializes cleanly with enabled_channel_ids=[].
        with tempfile.TemporaryDirectory() as td_fresh:
            db_fresh = Path(td_fresh) / "monitor.sqlite3"
            with TestClient(create_app(td_fresh), raise_server_exceptions=False):
                con_fresh = w.connect(str(db_fresh))
                try:
                    st_fresh = w.read_channel_routing_state(con_fresh)
                    self.assertIsNotNone(st_fresh)
                    self.assertTrue(st_fresh["settings_dir_managed"])
                    self.assertEqual(st_fresh["enabled_channel_ids"], [])
                finally:
                    con_fresh.close()

        # Control 2: Confirmed valid on-disk settings.enc with 0 enabled channels syncs enabled_channel_ids=[] cleanly!
        with tempfile.TemporaryDirectory() as td_zero:
            db_zero = Path(td_zero) / "monitor.sqlite3"
            enc_zero = Path(td_zero) / "settings.enc"
            key_zero = Path(td_zero) / "settings.key"
            with TestClient(create_app(td_zero), raise_server_exceptions=False) as c_zero:
                self.assertEqual(
                    c_zero.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_ch = c_zero.post(
                    "/api/notifications/channels",
                    json={"type": "slack", "name": "Temp Slack", "enabled": True, "config": {"webhook_url": slack_url}},
                    headers=CSRF,
                )
                self.assertEqual(r_ch.status_code, 200)
                cid_zero = r_ch.json()["channel"]["id"]
            # Replace on-disk settings.enc with a CONFIRMED valid dict having 0 enabled channels.
            cipher_zero = Fernet(key_zero.read_bytes())
            payload_zero = json.loads(cipher_zero.decrypt(enc_zero.read_bytes()))
            payload_zero["config"]["notification_channels"] = []
            payload_zero["config"]["feishu_enabled"] = False
            payload_zero["config"]["webhook"] = ""
            enc_zero.write_bytes(cipher_zero.encrypt(json.dumps(payload_zero).encode()))

            with TestClient(create_app(td_zero), raise_server_exceptions=False):
                con_zero = w.connect(str(db_zero))
                try:
                    st_zero = w.read_channel_routing_state(con_zero)
                    self.assertEqual(st_zero["enabled_channel_ids"], [])
                    self.assertNotIn(cid_zero, st_zero["channel_hashes"])
                    self.assertEqual(
                        st_zero["synced_fingerprint"],
                        w.settings_routing_fingerprint(payload_zero["config"]),
                    )
                finally:
                    con_zero.close()

    def test_r6_desktop_eio_and_missing_settings_never_overwrite_existing_settings_enc_or_lose_notifications(self):
        import errno
        from fastapi.testclient import TestClient
        from app import monitor_web as mw

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r6eiotestsecret"
        desktop_token = "r6-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}
        pid = "P_R6EIO"
        base_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R6 EIO"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        updated_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R6 EIO"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            enc_path = Path(td) / "settings.enc"
            away_path = Path(td) / "settings.enc.away"

            with patch.dict(
                os.environ,
                {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token, "MONITOR_SETTINGS_DIR": td},
                clear=False,
            ):
                # 1) Brand-new desktop first run: GET /api/state auto-initializes cleanly -> HTTP 200.
                with TestClient(create_app(td), raise_server_exceptions=False) as client1:
                    r_init = client1.get("/api/state", headers=desktop_headers)
                    self.assertEqual(r_init.status_code, 200)
                    self.assertTrue(enc_path.exists())

                    # 2) Add Slack channel, seed score-5 baseline + 1 queued Slack outbox row, snapshot raw bytes.
                    r_ch = client1.post(
                        "/api/notifications/channels",
                        json={"type": "slack", "name": "Desktop Slack", "enabled": True, "config": {"webhook_url": slack_url}},
                        headers=desktop_headers,
                    )
                    self.assertEqual(r_ch.status_code, 200)
                    slack_ch_id = r_ch.json()["channel"]["id"]

                    con_seed = w.connect(str(db_file))
                    try:
                        w.activate_paper_lifecycle(con_seed, pid)
                        w.observe(con_seed, pid, base_snap, silent=True)
                        with con_seed:
                            con_seed.execute("DELETE FROM outbox")
                            con_seed.execute("DELETE FROM desktop_events")
                        w.enqueue_messages(
                            con_seed,
                            ["queued-desktop-before-eio"],
                            channel_ids=[slack_ch_id],
                            record_desktop=False,
                        )
                        orig_routing = w.read_channel_routing_state(con_seed)
                        self.assertEqual(orig_routing["enabled_channel_ids"], [slack_ch_id])
                    finally:
                        con_seed.close()

                    orig_enc_bytes = enc_path.read_bytes()

                # 3) Start a new desktop lifespan under transient EIO on settings.enc read (matching Codex's exact tray probe!):
                #    GET /api/state, POST /api/desktop/bootstrap, GET /api/session, POST /api/setup MUST return 503
                #    and NEVER overwrite settings.enc or wipe SQLite routing; clearing EIO in the SAME lifespan
                #    immediately hot-reloads intact settings.enc -> HTTP 200 with Slack channel!
                eio_active = {"on": True}
                real_read_bytes = Path.read_bytes

                def _flaky_read_bytes(self_path):
                    if eio_active["on"] and self_path.name == "settings.enc":
                        raise OSError(errno.EIO, "Input/output error")
                    return real_read_bytes(self_path)

                with patch.object(Path, "read_bytes", _flaky_read_bytes):
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_eio:
                        self.assertEqual(client_eio.get("/api/state", headers=desktop_headers).status_code, 503)
                        self.assertEqual(
                            client_eio.post("/api/desktop/bootstrap", headers=desktop_headers).status_code,
                            503,
                        )
                        self.assertEqual(client_eio.get("/api/session", headers=desktop_headers).status_code, 503)
                        self.assertEqual(
                            client_eio.post("/api/setup", json={"password": "overwrite-attempt-123"}, headers=CSRF).status_code,
                            503,
                        )
                        # settings.enc MUST be byte-for-byte unchanged!
                        self.assertEqual(real_read_bytes(enc_path), orig_enc_bytes)

                        con_eio = w.connect(str(db_file))
                        try:
                            st_eio = w.read_channel_routing_state(con_eio)
                            self.assertEqual(st_eio["enabled_channel_ids"], [slack_ch_id])
                            self.assertEqual(st_eio["synced_fingerprint"], orig_routing["synced_fingerprint"])
                            self.assertEqual(con_eio.execute("SELECT count(*) FROM outbox").fetchone()[0], 1)
                        finally:
                            con_eio.close()

                        # Clear EIO inside the SAME running lifespan -> immediate hot-reload & HTTP 200!
                        eio_active["on"] = False
                        r_same_ok = client_eio.get("/api/state", headers=desktop_headers)
                        self.assertEqual(r_same_ok.status_code, 200)
                        self.assertEqual(
                            [ch["id"] for ch in r_same_ok.json()["notification_channels"]],
                            [slack_ch_id],
                        )
                        self.assertEqual(enc_path.read_bytes(), orig_enc_bytes)

                # 4) Test temporarily missing settings.enc while SQLite already has prior verified Slack routing:
                #    GET /api/state and POST /api/setup MUST return 503 and MUST NOT create a blank settings.enc!
                enc_path.rename(away_path)
                try:
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_missing:
                        self.assertEqual(client_missing.get("/api/state", headers=desktop_headers).status_code, 503)
                        self.assertEqual(
                            client_missing.post("/api/setup", json={"password": "overwrite-missing-123"}, headers=CSRF).status_code,
                            503,
                        )
                        self.assertFalse(enc_path.exists(), "Missing settings.enc MUST NOT be recreated blank!")
                finally:
                    away_path.rename(enc_path)

                # 5) Clear EIO / restore settings.enc: same lifespan or restarted lifespan returns 200 with intact
                #    Slack channel, delivers the historical queued row, and enqueues the new score 5 -> 8 update!
                with TestClient(create_app(td), raise_server_exceptions=False) as client_ok:
                    r_ok = client_ok.get("/api/state", headers=desktop_headers)
                    self.assertEqual(r_ok.status_code, 200)
                    self.assertEqual(
                        [ch["id"] for ch in r_ok.json()["notification_channels"]],
                        [slack_ch_id],
                    )
                    self.assertEqual(enc_path.read_bytes(), orig_enc_bytes)

                    con_ok = w.connect(str(db_file))
                    try:
                        sent = []
                        with patch(
                            "app.notifiers.send_channel",
                            side_effect=lambda ch, body, **kw: sent.append((ch["config"].get("webhook_url"), body)),
                        ), patch.object(w.stop, "wait"):
                            w.deliver(con_ok, now=time.time() + 1000)
                        self.assertEqual(sent, [(slack_url, "queued-desktop-before-eio")])

                        with patch.object(
                            w, "fetch_snapshot", return_value=(updated_snap, MagicMock(), updated_snap[pid])
                        ):
                            res = w.check_paper_once(con_ok, pid, refresh_calendar=False)
                        self.assertTrue(res["changed"])
                        self.assertTrue(res["notified"])
                        self.assertEqual(
                            con_ok.execute("SELECT channel_id FROM outbox").fetchall(),
                            [(slack_ch_id,)],
                        )
                    finally:
                        con_ok.close()

                # 6) Subsequent lifespan restart MUST preserve routing and MUST NOT prune the new valid Slack outbox row!
                with TestClient(create_app(td), raise_server_exceptions=False) as client_restart:
                    self.assertEqual(client_restart.get("/api/state", headers=desktop_headers).status_code, 200)
                    con_restart = w.connect(str(db_file))
                    try:
                        self.assertEqual(
                            w.read_channel_routing_state(con_restart)["enabled_channel_ids"],
                            [slack_ch_id],
                        )
                        self.assertEqual(
                            con_restart.execute("SELECT channel_id FROM outbox").fetchall(),
                            [(slack_ch_id,)],
                        )
                    finally:
                        con_restart.close()

    def test_r7_p1_1_explicit_config_null_rejected_in_cold_start_and_running_desktop_while_omitted_config_allowed(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_accounts as ma

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r7p11testsecret"
        desktop_token = "r7-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}
        pid = "P_R7P11"
        base_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R7P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            enc_path = Path(td) / "settings.enc"
            key_path = Path(td) / "settings.key"

            # Setup initial Slack channel + baseline + 1 queued Slack outbox row.
            with TestClient(create_app(td), raise_server_exceptions=False) as client_init:
                self.assertEqual(
                    client_init.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_ch = client_init.post(
                    "/api/notifications/channels",
                    json={"type": "slack", "name": "Slack R7", "enabled": True, "config": {"webhook_url": slack_url}},
                    headers=CSRF,
                )
                self.assertEqual(r_ch.status_code, 200)
                slack_ch_id = r_ch.json()["channel"]["id"]

                con_seed = w.connect(str(db_file))
                try:
                    w.activate_paper_lifecycle(con_seed, pid)
                    with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False):
                        w.observe(con_seed, pid, base_snap, silent=True)
                    with con_seed:
                        con_seed.execute("DELETE FROM outbox")
                    w.enqueue_messages(con_seed, ["queued-r7p11"], channel_ids=[slack_ch_id], record_desktop=False)
                finally:
                    con_seed.close()

            orig_bytes = enc_path.read_bytes()
            cipher = Fernet(key_path.read_bytes())
            orig_payload = json.loads(cipher.decrypt(orig_bytes))
            null_cfg_payload = dict(orig_payload, config=None)
            null_cfg_bytes = cipher.encrypt(json.dumps(null_cfg_payload).encode())

            # (a) Managed cold start with explicit {"config": null}: MUST start cleanly (no TypeError),
            #     preserve SQLite Slack routing & outbox, and hot-reload in SAME lifespan once restored!
            enc_path.write_bytes(null_cfg_bytes)
            with TestClient(create_app(td), raise_server_exceptions=False) as client_cold:
                self.assertEqual(client_cold.get("/api/session").status_code, 503)
                con_cold = w.connect(str(db_file))
                try:
                    self.assertEqual(w.read_channel_routing_state(con_cold)["enabled_channel_ids"], [slack_ch_id])
                    self.assertEqual(con_cold.execute("SELECT channel_id FROM outbox").fetchall(), [(slack_ch_id,)])
                finally:
                    con_cold.close()
                self.assertEqual(enc_path.read_bytes(), null_cfg_bytes)

                # Restore original settings.enc inside the SAME running lifespan -> hot-reloads cleanly!
                enc_path.write_bytes(orig_bytes)
                self.assertEqual(
                    client_cold.post("/api/login", json={"password": "test-password-123"}, headers=CSRF).status_code,
                    200,
                )
                r_list = client_cold.get("/api/notifications/channels")
                self.assertEqual(r_list.status_code, 200)
                self.assertEqual([c["id"] for c in r_list.json()["channels"]], [slack_ch_id])

            # (b) Running desktop mode encountering explicit {"config": null} on disk:
            #     GET /api/state MUST return HTTP 503 (NOT 200!), NEVER overwrite settings.enc,
            #     and NEVER wipe SQLite Slack routing or delete the queued Slack outbox row!
            with patch.dict(
                os.environ,
                {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token, "MONITOR_SETTINGS_DIR": td},
                clear=False,
            ):
                with TestClient(create_app(td), raise_server_exceptions=False) as client_desk:
                    self.assertEqual(client_desk.get("/api/state", headers=desktop_headers).status_code, 200)
                    enc_path.write_bytes(null_cfg_bytes)
                    self.assertEqual(client_desk.get("/api/state", headers=desktop_headers).status_code, 503)
                    self.assertEqual(enc_path.read_bytes(), null_cfg_bytes)

                    con_desk = w.connect(str(db_file))
                    try:
                        self.assertEqual(w.read_channel_routing_state(con_desk)["enabled_channel_ids"], [slack_ch_id])
                        self.assertEqual(con_desk.execute("SELECT channel_id FROM outbox").fetchall(), [(slack_ch_id,)])
                    finally:
                        con_desk.close()

                    # Restore original settings.enc in SAME desktop lifespan -> HTTP 200 + queued message delivers!
                    enc_path.write_bytes(orig_bytes)
                    r_rec = client_desk.get("/api/state", headers=desktop_headers)
                    self.assertEqual(r_rec.status_code, 200)
                    self.assertEqual([c["id"] for c in r_rec.json()["notification_channels"]], [slack_ch_id])
                    sent = []
                    con_deliv = w.connect(str(db_file))
                    try:
                        with patch(
                            "app.notifiers.send_channel",
                            side_effect=lambda ch, body, **kw: sent.append((ch["config"].get("webhook_url"), body)),
                        ), patch.object(w.stop, "wait"):
                            w.deliver(con_deliv, now=time.time() + 1000)
                        self.assertEqual(sent, [(slack_url, "queued-r7p11")])
                    finally:
                        con_deliv.close()

            # (c) Control: Valid admin-only settings omitting "config" key MUST still pass strict read!
            omitted_cfg_bytes = cipher.encrypt(json.dumps({"admin": orig_payload["admin"]}).encode())
            enc_path.write_bytes(omitted_cfg_bytes)
            loaded, sig = ma.read_settings_payload(td, strict=True)
            self.assertIsNotNone(sig)
            self.assertEqual(loaded, {"admin": orig_payload["admin"]})

    def test_r7_p2_1_cold_start_path_stat_eio_starts_cleanly_in_503_and_recovers_in_same_lifespan(self):
        import errno
        from fastapi.testclient import TestClient

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r7p21testsecret"
        desktop_token = "r7p21-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            enc_path = Path(td) / "settings.enc"

            with patch.dict(
                os.environ,
                {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token, "MONITOR_SETTINGS_DIR": td},
                clear=False,
            ):
                with TestClient(create_app(td), raise_server_exceptions=False) as client1:
                    self.assertEqual(client1.get("/api/state", headers=desktop_headers).status_code, 200)
                    r_ch = client1.post(
                        "/api/notifications/channels",
                        json={"type": "slack", "name": "Slack StatEIO", "enabled": True, "config": {"webhook_url": slack_url}},
                        headers=desktop_headers,
                    )
                    self.assertEqual(r_ch.status_code, 200)
                    slack_ch_id = r_ch.json()["channel"]["id"]
                    con_seed = w.connect(str(db_file))
                    try:
                        w.enqueue_messages(con_seed, ["queued-r7p21"], channel_ids=[slack_ch_id], record_desktop=False)
                    finally:
                        con_seed.close()
                orig_bytes = enc_path.read_bytes()

                # Inject OSError(EIO) directly in Path.stat() ONLY for settings.enc during cold start!
                eio_stat = {"on": True}
                real_stat = Path.stat

                def _flaky_stat(self_path, *args, **kwargs):
                    if eio_stat["on"] and self_path.name == "settings.enc":
                        raise OSError(errno.EIO, "Input/output error")
                    return real_stat(self_path, *args, **kwargs)

                with patch.object(Path, "stat", _flaky_stat):
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_stat_eio:
                        # Cold start MUST NOT crash lifespan; GET /api/state returns HTTP 503!
                        self.assertEqual(client_stat_eio.get("/api/state", headers=desktop_headers).status_code, 503)
                        con_chk = w.connect(str(db_file))
                        try:
                            self.assertEqual(w.read_channel_routing_state(con_chk)["enabled_channel_ids"], [slack_ch_id])
                            self.assertEqual(con_chk.execute("SELECT channel_id FROM outbox").fetchall(), [(slack_ch_id,)])
                        finally:
                            con_chk.close()

                        # Clear Path.stat EIO inside the SAME running lifespan -> recovers HTTP 200 cleanly!
                        eio_stat["on"] = False
                        r_ok = client_stat_eio.get("/api/state", headers=desktop_headers)
                        self.assertEqual(r_ok.status_code, 200)
                        self.assertEqual([c["id"] for c in r_ok.json()["notification_channels"]], [slack_ch_id])
                        self.assertEqual(enc_path.read_bytes(), orig_bytes)

    def test_r7_p2_2_unmanaged_cli_db_with_snapshots_and_meta_upgrades_to_web_setup_cleanly(self):
        from fastapi.testclient import TestClient

        pid = "P_CLI_UPGRADE"
        cli_snap = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "CLI Paper"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "7: Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r7p22cliupgrade"

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            enc_path = Path(td) / "settings.enc"

            # Populate an unmanaged CLI database with real snapshots, paper_sync_meta, and legacy_env_cli outbox!
            con = w.connect(str(db_file))
            try:
                with patch.dict(
                    os.environ,
                    {"MONITOR_SETTINGS_DIR": "", "FEISHU_WEBHOOK_URL": "https://open.feishu.cn/open-apis/bot/v2/hook/cli-r7"},
                    clear=False,
                ):
                    w.activate_paper_lifecycle(con, pid)
                    res = w.observe(con, pid, cli_snap)
                    self.assertTrue(res["notified"])
                self.assertEqual(con.execute("SELECT count(*) FROM snapshots WHERE paper=?", (pid,)).fetchone()[0], 1)
                self.assertEqual(con.execute("SELECT count(*) FROM paper_sync_meta WHERE paper=?", (pid,)).fetchone()[0], 1)
                self.assertEqual(con.execute("SELECT routing_source FROM outbox").fetchone()[0], "legacy_env_cli")
            finally:
                con.close()
            self.assertFalse(enc_path.exists())

            # Upgrade to Web UI on the same directory -> POST /api/setup MUST succeed (HTTP 200, NOT 503!)
            with TestClient(create_app(td), raise_server_exceptions=False) as client:
                r_setup = client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF)
                self.assertEqual(r_setup.status_code, 200, r_setup.text)
                self.assertTrue(enc_path.exists())

                r_ch = client.post(
                    "/api/notifications/channels",
                    json={"type": "slack", "name": "First Slack", "enabled": True, "config": {"webhook_url": slack_url}},
                    headers=CSRF,
                )
                self.assertEqual(r_ch.status_code, 200, r_ch.text)

            # Historical CLI snapshot AND isolated legacy_env_cli outbox row MUST both remain intact!
            con_after = w.connect(str(db_file))
            try:
                self.assertEqual(con_after.execute("SELECT count(*) FROM snapshots WHERE paper=?", (pid,)).fetchone()[0], 1)
                self.assertEqual(
                    con_after.execute("SELECT routing_source FROM outbox WHERE routing_source='legacy_env_cli'").fetchall(),
                    [("legacy_env_cli",)],
                )
            finally:
                con_after.close()

    def test_r8_p1_1_pre_v016_managed_web_and_desktop_upgrade_with_missing_settings_fails_closed_and_recovers(self):
        from fastapi.testclient import TestClient
        from app import monitor_web as mw

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r8p11upgrade"
        desktop_token = "r8p11-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}
        pid = "P_R8_UPGRADE"
        snap_5 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R8 Upgrade"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        snap_8 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R8 Upgrade"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        for mode in ("pre_v016_web", "pre_v016_desktop", "pre_v016_worker_first_recovery"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                enc_path = Path(td) / "settings.enc"
                away_path = Path(td) / "settings.enc.away"
                key_path = Path(td) / "settings.key"

                env_vars = {"MONITOR_SETTINGS_DIR": td}
                if mode == "pre_v016_desktop":
                    env_vars.update({"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token})

                with patch.dict(os.environ, env_vars, clear=False):
                    # 1) Seed a pre-v0.1.6 managed directory: settings.key + settings.enc (Slack + paper) +
                    #    SQLite with score-5 snapshot & paper_sync_meta, empty outbox, and NO channel_routing_state table!
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_seed:
                        if mode == "pre_v016_desktop":
                            self.assertEqual(client_seed.get("/api/state", headers=desktop_headers).status_code, 200)
                            hdrs = desktop_headers
                        else:
                            self.assertEqual(
                                client_seed.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                                200,
                            )
                            hdrs = CSRF
                        r_ch = client_seed.post(
                            "/api/notifications/channels",
                            json={"type": "slack", "name": "Legacy Slack", "enabled": True, "config": {"webhook_url": slack_url}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_ch.status_code, 200)
                        slack_ch_id = r_ch.json()["channel"]["id"]

                    con_legacy = w.connect(str(db_file))
                    try:
                        w.activate_paper_lifecycle(con_legacy, pid)
                        w.observe(con_legacy, pid, snap_5, silent=True)
                        with con_legacy:
                            con_legacy.execute("DELETE FROM outbox")
                            # Strip v0.1.6 routing tables to exactly match an origin/main (v0.1.5) SQLite DB!
                            con_legacy.execute("DROP TABLE IF EXISTS channel_routing_state")
                            con_legacy.execute("DROP TABLE IF EXISTS pending_channel_sync")
                    finally:
                        con_legacy.close()

                    self.assertTrue(key_path.exists())
                    self.assertTrue(enc_path.exists())
                    orig_enc_bytes = enc_path.read_bytes()

                    # 2) Temporarily move settings.enc away (keeping settings.key) and start v0.1.6 lifespan!
                    enc_path.rename(away_path)
                    try:
                        self.assertEqual(
                            mw.sync_channel_routing_state_from_store(mw.Store(td)),
                            "deferred_unreadable",
                        )
                        with TestClient(create_app(td), raise_server_exceptions=False) as client_up:
                            # Both Web POST /api/setup AND Desktop GET /api/state MUST fail closed with HTTP 503
                            # and MUST NOT create a blank settings.enc or commit verified zero-channel routing!
                            self.assertEqual(
                                client_up.post("/api/setup", json={"password": "overwrite-r8-123"}, headers=CSRF).status_code,
                                503,
                            )
                            if mode == "pre_v016_desktop":
                                self.assertEqual(client_up.get("/api/state", headers=desktop_headers).status_code, 503)
                            else:
                                self.assertEqual(client_up.get("/api/session").status_code, 503)
                            self.assertFalse(enc_path.exists(), "Missing pre-v0.1.6 settings.enc MUST NOT be recreated blank!")

                            # Worker check_paper_once() while settings.enc is still missing MUST NOT commit score 8!
                            con_mid = w.connect(str(db_file))
                            try:
                                self.assertIsNone(w.read_channel_routing_state(con_mid))
                                with patch.object(w, "fetch_snapshot", return_value=(snap_8, MagicMock(), snap_8[pid])):
                                    with self.assertRaises(RuntimeError):
                                        w.check_paper_once(con_mid, pid, refresh_calendar=False)
                                stored_mid = json.loads(
                                    con_mid.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                                )
                                self.assertEqual(stored_mid["R1"]["content"]["rating"]["value"], "5: Borderline")
                                self.assertEqual(con_mid.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                            finally:
                                con_mid.close()

                            # 3) Restore original settings.enc inside the SAME running lifespan!
                            away_path.rename(enc_path)
                            self.assertEqual(enc_path.read_bytes(), orig_enc_bytes)

                            if mode == "pre_v016_desktop":
                                r_state = client_up.get("/api/state", headers=desktop_headers)
                                self.assertEqual(r_state.status_code, 200)
                                self.assertEqual(
                                    [c["id"] for c in r_state.json()["notification_channels"]],
                                    [slack_ch_id],
                                )
                            elif mode == "pre_v016_web":
                                self.assertEqual(
                                    client_up.post("/api/login", json={"password": "test-password-123"}, headers=CSRF).status_code,
                                    200,
                                )
                                r_state = client_up.get("/api/state")
                                self.assertEqual(r_state.status_code, 200)
                                self.assertEqual(
                                    [c["id"] for c in r_state.json()["notification_channels"]],
                                    [slack_ch_id],
                                )
                            # (In pre_v016_worker_first_recovery, test worker recovery BEFORE any Web request!)

                            # Real check_paper_once() for score 5 -> 8 commits score 8 AND creates 1 Slack outbox row!
                            con_ok = w.connect(str(db_file))
                            try:
                                with patch.object(w, "fetch_snapshot", return_value=(snap_8, MagicMock(), snap_8[pid])):
                                    res = w.check_paper_once(con_ok, pid, refresh_calendar=False)
                                self.assertTrue(res["changed"])
                                self.assertTrue(res["notified"])
                                stored_ok = json.loads(
                                    con_ok.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                                )
                                self.assertEqual(stored_ok["R1"]["content"]["rating"]["value"], "8: Strong Accept")
                                self.assertEqual(
                                    w.read_channel_routing_state(con_ok)["enabled_channel_ids"],
                                    [slack_ch_id],
                                )
                                self.assertEqual(
                                    con_ok.execute("SELECT channel_id FROM outbox").fetchall(),
                                    [(slack_ch_id,)],
                                )
                            finally:
                                con_ok.close()
                    finally:
                        if away_path.exists() and not enc_path.exists():
                            away_path.rename(enc_path)

        # Control: Store() on a brand-new directory does NOT eagerly write settings.key until first save!
        with tempfile.TemporaryDirectory() as td_lazy:
            store_lazy = mw.Store(td_lazy)
            self.assertFalse((Path(td_lazy) / "settings.key").exists())
            store_lazy.data = {"admin": {"mode": "desktop"}, "config": {}, "enabled": False}
            store_lazy.save()
            self.assertTrue((Path(td_lazy) / "settings.key").exists())
            self.assertTrue((Path(td_lazy) / "settings.enc").exists())

    def test_r9_p1_1_first_save_enospc_and_bare_settings_key_retry_cleanly_while_sessions_enc_fails_closed(self):
        import errno
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_accounts as ma
        from app import monitor_web as mw

        desktop_token = "r9p11-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}

        # 1) First-save ENOSPC on settings.enc (allowing settings.key write) -> HTTP 500 + key rollback ->
        #    same-lifespan retry returns HTTP 200 with valid paired key + settings.enc + synced routing!
        for mode in ("web_setup", "desktop_state"):
            with self.subTest(case="first_save_enospc_rollback", mode=mode), tempfile.TemporaryDirectory() as td:
                enc_path = Path(td) / "settings.enc"
                key_path = Path(td) / "settings.key"
                db_file = Path(td) / "monitor.sqlite3"
                env_vars = {"MONITOR_SETTINGS_DIR": td}
                if mode == "desktop_state":
                    env_vars.update({"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token})

                fail_enc = {"on": True}
                real_atomic = mw.atomic_write

                def _enospc_on_enc(path, data):
                    if fail_enc["on"] and Path(path).name == "settings.enc":
                        raise OSError(errno.ENOSPC, "No space left on device")
                    return real_atomic(path, data)

                with patch.dict(os.environ, env_vars, clear=False), patch.object(mw, "atomic_write", _enospc_on_enc):
                    with TestClient(create_app(td), raise_server_exceptions=False) as client:
                        if mode == "web_setup":
                            r1 = client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF)
                        else:
                            r1 = client.get("/api/state", headers=desktop_headers)
                        self.assertEqual(r1.status_code, 500)
                        self.assertFalse(enc_path.exists())
                        self.assertFalse(key_path.exists(), "Newly created settings.key MUST roll back on ENOSPC!")

                        # Clear ENOSPC -> retry in SAME lifespan -> HTTP 200!
                        fail_enc["on"] = False
                        if mode == "web_setup":
                            r2 = client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF)
                        else:
                            r2 = client.get("/api/state", headers=desktop_headers)
                        self.assertEqual(r2.status_code, 200, r2.text)
                        self.assertTrue(key_path.exists())
                        self.assertTrue(enc_path.exists())
                        loaded, sig = ma.read_settings_payload(td, strict=True)
                        self.assertIsNotNone(sig)
                        self.assertIn("admin", loaded)
                        con = w.connect(str(db_file))
                        try:
                            st = w.read_channel_routing_state(con)
                            self.assertGreaterEqual(st["channel_config_gen"], 1)
                            self.assertTrue(st["synced_fingerprint"])
                        finally:
                            con.close()

        # 2) Bare settings.key left behind on disk (e.g. unconfigured origin/main /health-only boot OR
        #    crash/power-loss after writing settings.key before settings.enc) with zero SQLite activity ->
        #    BOTH Web POST /api/setup and Desktop GET /api/state return HTTP 200 (same lifespan & after restart)!
        for mode in ("web_setup", "desktop_state"):
            with self.subTest(case="bare_key_origin_main_health_only", mode=mode), tempfile.TemporaryDirectory() as td:
                enc_path = Path(td) / "settings.enc"
                key_path = Path(td) / "settings.key"
                preserved_key = Fernet.generate_key()
                key_path.write_bytes(preserved_key)
                env_vars = {"MONITOR_SETTINGS_DIR": td}
                if mode == "desktop_state":
                    env_vars.update({"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token})

                with patch.dict(os.environ, env_vars, clear=False):
                    # First lifespan: only /health (simulating origin/main unconfigured boot or post-crash restart).
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_health:
                        self.assertEqual(client_health.get("/health").status_code, 200)
                        self.assertFalse(enc_path.exists())
                    # Second lifespan: setup / desktop auto-init MUST succeed with HTTP 200 using preserved key!
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_retry:
                        if mode == "web_setup":
                            r_ok = client_retry.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF)
                        else:
                            r_ok = client_retry.get("/api/state", headers=desktop_headers)
                        self.assertEqual(r_ok.status_code, 200, r_ok.text)
                        self.assertEqual(key_path.read_bytes(), preserved_key)
                        loaded, sig = ma.read_settings_payload(td, strict=True)
                        self.assertIsNotNone(sig)
                        self.assertIn("admin", loaded)

        # 3) Control (Condition B): openreview-sessions.enc present on disk with missing settings.enc ->
        #    MUST fail closed with HTTP 503 even if SQLite has zero rows!
        with tempfile.TemporaryDirectory() as td_sess:
            (Path(td_sess) / "settings.key").write_bytes(Fernet.generate_key())
            (Path(td_sess) / "openreview-sessions.enc").write_bytes(b"encrypted-session-blob")
            with patch.dict(
                os.environ,
                {"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token, "MONITOR_SETTINGS_DIR": td_sess},
                clear=False,
            ):
                with TestClient(create_app(td_sess), raise_server_exceptions=False) as client_sess:
                    self.assertEqual(client_sess.get("/api/state", headers=desktop_headers).status_code, 503)
                    self.assertEqual(
                        client_sess.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                        503,
                    )
                    self.assertFalse((Path(td_sess) / "settings.enc").exists())

    def test_r10_p1_1_external_settings_restore_auto_resyncs_drifted_sqlite_routing_and_blocks_stale_sender(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r10p11orig"
        new_slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r10p11new"
        desktop_token = "r10p11-desktop-token-0123456789abcdef"
        desktop_headers = {**CSRF, "X-Monitor-Desktop-Token": desktop_token}
        pid = "P_R10_RESTORE"
        snap_5 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R10"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        snap_8 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R10"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        for mode in ("web_first", "desktop_first", "worker_first"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                enc_path = Path(td) / "settings.enc"
                away_path = Path(td) / "settings.enc.orig"
                key_path = Path(td) / "settings.key"

                env_vars = {"MONITOR_SETTINGS_DIR": td}
                if mode == "desktop_first":
                    env_vars.update({"MONITOR_DESKTOP_MODE": "1", "MONITOR_DESKTOP_TOKEN": desktop_token})

                with patch.dict(os.environ, env_vars, clear=False):
                    # 1) Simulate origin/main configured dir: Slack enabled, 0 papers, NO SQLite DB, NO sessions file!
                    with TestClient(create_app(td), raise_server_exceptions=False) as c_seed:
                        if mode == "desktop_first":
                            self.assertEqual(c_seed.get("/api/state", headers=desktop_headers).status_code, 200)
                            hdrs = desktop_headers
                        else:
                            self.assertEqual(
                                c_seed.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                                200,
                            )
                            hdrs = CSRF
                        r_ch = c_seed.post(
                            "/api/notifications/channels",
                            json={"type": "slack", "name": "Slack R10", "enabled": True, "config": {"webhook_url": slack_url}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_ch.status_code, 200)
                        slack_ch_id = r_ch.json()["channel"]["id"]

                    # Remove SQLite files to exactly match origin/main with 0 papers (only settings.key + settings.enc).
                    for f in Path(td).glob("monitor.sqlite3*"):
                        f.unlink()
                    self.assertTrue(key_path.exists())
                    self.assertTrue(enc_path.exists())
                    orig_bytes = enc_path.read_bytes()

                    # 2) Move settings.enc away (leaving only settings.key), boot lifespan, initialize empty config -> 200!
                    enc_path.rename(away_path)
                    with TestClient(create_app(td), raise_server_exceptions=False) as client_live:
                        if mode == "desktop_first":
                            self.assertEqual(client_live.get("/api/state", headers=desktop_headers).status_code, 200)
                        else:
                            self.assertEqual(
                                client_live.post("/api/setup", json={"password": "temp-password-123"}, headers=CSRF).status_code,
                                200,
                            )
                        con_empty = w.connect(str(db_file))
                        try:
                            st_empty = w.read_channel_routing_state(con_empty)
                            self.assertEqual(st_empty["enabled_channel_ids"], [])
                            self.assertTrue(st_empty["synced_fingerprint"])
                        finally:
                            con_empty.close()

                        # 3) Restore original settings.enc (with Slack) into the SAME running lifespan!
                        away_path.replace(enc_path)
                        self.assertEqual(enc_path.read_bytes(), orig_bytes)

                        if mode == "desktop_first":
                            r_st = client_live.get("/api/state", headers=desktop_headers)
                            self.assertEqual(r_st.status_code, 200)
                            self.assertEqual([c["id"] for c in r_st.json()["notification_channels"]], [slack_ch_id])
                            con_chk = w.connect(str(db_file))
                            try:
                                self.assertEqual(w.read_channel_routing_state(con_chk)["enabled_channel_ids"], [slack_ch_id])
                            finally:
                                con_chk.close()
                        elif mode == "web_first":
                            self.assertEqual(
                                client_live.post("/api/login", json={"password": "test-password-123"}, headers=CSRF).status_code,
                                200,
                            )
                            r_ch_list = client_live.get("/api/notifications/channels")
                            self.assertEqual(r_ch_list.status_code, 200)
                            self.assertEqual([c["id"] for c in r_ch_list.json()["channels"]], [slack_ch_id])
                            con_chk = w.connect(str(db_file))
                            try:
                                self.assertEqual(w.read_channel_routing_state(con_chk)["enabled_channel_ids"], [slack_ch_id])
                            finally:
                                con_chk.close()
                        # (In worker_first, skip Web requests completely and verify worker auto-resyncs!)

                        # 4) Establish score-5 baseline and run real check_paper_once() for score 5 -> 8:
                        #    MUST commit score 8 AND create 1 Slack outbox notification!
                        con_w = w.connect(str(db_file))
                        try:
                            w.activate_paper_lifecycle(con_w, pid)
                            w.observe(con_w, pid, snap_5, silent=True)
                            with con_w:
                                con_w.execute("DELETE FROM outbox")
                            with patch.object(w, "fetch_snapshot", return_value=(snap_8, MagicMock(), snap_8[pid])):
                                res = w.check_paper_once(con_w, pid, refresh_calendar=False)
                            self.assertTrue(res["changed"])
                            self.assertTrue(res["notified"])
                            stored = json.loads(con_w.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0])
                            self.assertEqual(stored["R1"]["content"]["rating"]["value"], "8: Strong Accept")
                            self.assertEqual(w.read_channel_routing_state(con_w)["enabled_channel_ids"], [slack_ch_id])
                            self.assertEqual(con_w.execute("SELECT channel_id FROM outbox").fetchall(), [(slack_ch_id,)])
                        finally:
                            con_w.close()

        # 5) External backup restore changing Slack webhook URL while sender holds stale pre-restore channel object:
        #    drift resync updates SQLite channel_hashes -> 0 sends to old URL, 1 send to new URL!
        with tempfile.TemporaryDirectory() as td_ext:
            db_ext = Path(td_ext) / "monitor.sqlite3"
            enc_ext = Path(td_ext) / "settings.enc"
            key_ext = Path(td_ext) / "settings.key"
            with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td_ext}, clear=False):
                with TestClient(create_app(td_ext), raise_server_exceptions=False) as c_ext:
                    self.assertEqual(
                        c_ext.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                        200,
                    )
                    r_ch = c_ext.post(
                        "/api/notifications/channels",
                        json={"type": "slack", "name": "Ext Slack", "enabled": True, "config": {"webhook_url": slack_url}},
                        headers=CSRF,
                    )
                    self.assertEqual(r_ch.status_code, 200)
                    cid = r_ch.json()["channel"]["id"]

                con_ext = w.connect(str(db_ext))
                try:
                    w.enqueue_messages(con_ext, ["msg-ext-restore"], channel_ids=[cid], record_desktop=False)
                    stale_channels = n.load_runtime_channels(raise_on_error=True)

                    # Externally replace settings.enc with a backup carrying new_slack_url (no HTTP PUT).
                    cipher_ext = Fernet(key_ext.read_bytes())
                    payload_ext = json.loads(cipher_ext.decrypt(enc_ext.read_bytes()))
                    payload_ext["config"]["notification_channels"][0]["config"]["webhook_url"] = new_slack_url
                    enc_ext.write_bytes(cipher_ext.encrypt(json.dumps(payload_ext).encode()))

                    sent_urls = []
                    with patch(
                        "app.notifiers.send_channel",
                        side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                    ), patch.object(w.stop, "wait"):
                        # Stale pre-restore channel object MUST send 0 times (aborted by updated SQLite hash!).
                        w.deliver(con_ext, channels=stale_channels, now=time.time() + 1000)
                        self.assertEqual(sent_urls, [])
                        # Live deliver() sends 1x to new_slack_url!
                        w.deliver(con_ext, now=time.time() + 1005)
                        self.assertEqual(sent_urls, [(new_slack_url, "msg-ext-restore")])
                finally:
                    con_ext.close()

    def test_r11_p1_1_drift_sync_single_eio_preserves_snapshot_until_routing_syncs(self):
        import errno
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_accounts as ma

        slack_url = "https://hooks.slack.com/services/T00000000/B00000000/r11p11"
        pid = "P_R11P11"
        snap_5 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R11P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "5: Borderline"}},
                "invitations": ["V/-/Official_Review"],
            },
        }
        snap_8 = {
            pid: {"id": pid, "forum": pid, "content": {"title": {"value": "Paper R11P11"}}},
            "R1": {
                "id": "R1",
                "forum": pid,
                "replyto": pid,
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
            },
        }

        with tempfile.TemporaryDirectory() as td:
            db_file = Path(td) / "monitor.sqlite3"
            enc_path = Path(td) / "settings.enc"
            key_path = Path(td) / "settings.key"

            with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False):
                # 1) Create verified zero-channel state + score-5 baseline.
                with TestClient(create_app(td), raise_server_exceptions=False) as client:
                    self.assertEqual(
                        client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                        200,
                    )
                con = w.connect(str(db_file))
                try:
                    w.activate_paper_lifecycle(con, pid)
                    w.observe(con, pid, snap_5, silent=True)
                    with con:
                        con.execute("DELETE FROM outbox")
                    self.assertEqual(w.read_channel_routing_state(con)["enabled_channel_ids"], [])
                    self.assertFalse(w.has_pending_channel_sync(con))

                    # 2) Atomically restore settings.enc carrying a valid Slack channel (no pending_channel_sync).
                    cipher = Fernet(key_path.read_bytes())
                    payload = json.loads(cipher.decrypt(enc_path.read_bytes()))
                    slack_ch_id = "ch-r11-slack"
                    payload["config"] = {
                        "papers": [pid],
                        "notification_channels": [
                            {
                                "id": slack_ch_id,
                                "type": "slack",
                                "name": "Restored Slack",
                                "enabled": True,
                                "config": {"webhook_url": slack_url},
                            }
                        ],
                        "feishu_enabled": False,
                        "webhook": "",
                    }
                    ma.atomic_write_bytes(enc_path, cipher.encrypt(json.dumps(payload).encode()))

                    # 3) Inject ONE transient OSError(EIO) ONLY on the first read inside
                    #    sync_managed_channel_routing_if_drifted() (so observe()'s 1st read succeeds,
                    #    drift sync returns 'deferred_unreadable', and any subsequent read succeeds!).
                    real_read = ma.read_settings_payload
                    call_count = {"n": 0}

                    def _eio_on_second_read(*args, **kwargs):
                        call_count["n"] += 1
                        if call_count["n"] == 2:
                            raise OSError(errno.EIO, "Input/output error during drift sync")
                        return real_read(*args, **kwargs)

                    with patch.object(ma, "read_settings_payload", side_effect=_eio_on_second_read), patch.object(
                        w, "fetch_snapshot", return_value=(snap_8, MagicMock(), snap_8[pid])
                    ):
                        with self.assertRaises(RuntimeError):
                            w.check_paper_once(con, pid, refresh_calendar=False)
                    self.assertGreaterEqual(call_count["n"], 2)

                    # Score-5 snapshot MUST remain intact (NOT overwritten to 8!), 0 dropped notifications!
                    stored_after_eio = json.loads(
                        con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                    )
                    self.assertEqual(stored_after_eio["R1"]["content"]["rating"]["value"], "5: Borderline")
                    self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)

                    # 4) Re-run check_paper_once() after EIO clears -> syncs Slack, commits score 8, creates 1 outbox!
                    with patch.object(w, "fetch_snapshot", return_value=(snap_8, MagicMock(), snap_8[pid])):
                        res = w.check_paper_once(con, pid, refresh_calendar=False)
                    self.assertTrue(res["changed"])
                    self.assertTrue(res["notified"])
                    stored_final = json.loads(
                        con.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()[0]
                    )
                    self.assertEqual(stored_final["R1"]["content"]["rating"]["value"], "8: Strong Accept")
                    self.assertEqual(w.read_channel_routing_state(con)["enabled_channel_ids"], [slack_ch_id])
                    self.assertEqual(con.execute("SELECT channel_id FROM outbox").fetchall(), [(slack_ch_id,)])
                finally:
                    con.close()

    def test_r11_p1_2_mid_deliver_external_restore_after_claim_aborts_old_url_and_delivers_to_new_url(self):
        from cryptography.fernet import Fernet
        from fastapi.testclient import TestClient
        from app import monitor_accounts as ma
        from app import platform_compat as pc

        old_url = "https://hooks.slack.com/services/T00000000/B00000000/r11p12old"
        new_url = "https://hooks.slack.com/services/T00000000/B00000000/r11p12new"

        for restore_timing in ("mid_deliver_after_claim", "before_deliver_control"):
            with self.subTest(restore_timing=restore_timing), tempfile.TemporaryDirectory() as td:
                db_file = Path(td) / "monitor.sqlite3"
                enc_path = Path(td) / "settings.enc"
                key_path = Path(td) / "settings.key"

                with patch.dict(os.environ, {"MONITOR_SETTINGS_DIR": td}, clear=False):
                    with TestClient(create_app(td), raise_server_exceptions=False) as client:
                        self.assertEqual(
                            client.post("/api/setup", json={"password": "test-password-123"}, headers=CSRF).status_code,
                            200,
                        )
                        r_ch = client.post(
                            "/api/notifications/channels",
                            json={"type": "slack", "name": "Slack R11P12", "enabled": True, "config": {"webhook_url": old_url}},
                            headers=CSRF,
                        )
                        self.assertEqual(r_ch.status_code, 200)
                        ch_id = r_ch.json()["channel"]["id"]

                    # Prepare encrypted external backup carrying new_url (same channel ID).
                    cipher = Fernet(key_path.read_bytes())
                    backup_payload = json.loads(cipher.decrypt(enc_path.read_bytes()))
                    backup_payload["config"]["notification_channels"][0]["config"]["webhook_url"] = new_url
                    new_enc_bytes = cipher.encrypt(json.dumps(backup_payload).encode())

                    def _restore_external_backup():
                        with ma.settings_file_lock(td, exclusive=True):
                            with pc.outbox_dispatch_lock(db_file):
                                ma.atomic_write_bytes(enc_path, new_enc_bytes)

                    con = w.connect(str(db_file))
                    try:
                        w.enqueue_messages(con, ["msg-r11p12"], channel_ids=[ch_id], record_desktop=False)
                        sent_urls = []

                        if restore_timing == "before_deliver_control":
                            _restore_external_backup()
                            with patch(
                                "app.notifiers.send_channel",
                                side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                            ), patch.object(w.stop, "wait"):
                                w.deliver(con, now=time.time() + 1000)
                            self.assertEqual(sent_urls, [(new_url, "msg-r11p12")])
                            self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                        else:
                            # Hook right after _claim_next_due_outbox_row commits and BEFORE outbox_dispatch_lock!
                            orig_claim = w._claim_next_due_outbox_row
                            restored = {"done": False}

                            def _claim_then_restore(*args, **kwargs):
                                claimed = orig_claim(*args, **kwargs)
                                if claimed is not None and not restored["done"]:
                                    restored["done"] = True
                                    _restore_external_backup()
                                return claimed

                            with patch.object(w, "_claim_next_due_outbox_row", side_effect=_claim_then_restore), patch(
                                "app.notifiers.send_channel",
                                side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                            ), patch.object(w.stop, "wait"):
                                w.deliver(con, now=time.time() + 1000)

                            self.assertTrue(restored["done"])
                            # Mid-deliver restore MUST abort send_fn with 0 sends to old_url and preserve outbox row!
                            self.assertEqual(sent_urls, [])
                            row = con.execute("SELECT channel_id, lease_token FROM outbox").fetchone()
                            self.assertEqual(row, (ch_id, ""))

                            # Next deliver() syncs SQLite to new_url and delivers 1x to new_url, 0x to old_url!
                            with patch(
                                "app.notifiers.send_channel",
                                side_effect=lambda ch, body, **kw: sent_urls.append((ch["config"].get("webhook_url"), body)),
                            ), patch.object(w.stop, "wait"):
                                w.deliver(con, now=time.time() + 1005)
                            self.assertEqual(sent_urls, [(new_url, "msg-r11p12")])
                            self.assertEqual(con.execute("SELECT count(*) FROM outbox").fetchone()[0], 0)
                    finally:
                        con.close()


class DesktopEventRevocationAndLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "monitor.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_default_remove_purge_snapshot_false_revokes_pending_desktop_reminder_preserving_snapshot(self):
        from app import paper_progress as p

        now = 1_800_000_000.0
        venue = "Example.org/2027/Conf"
        event = {"key": "decision", "label": "Decision", "precision": "timestamp", "at": now + 2 * 86400, "source": "manual"}
        lc = w.activate_paper_lifecycle(self.db, "P1")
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
            mr.tick(self.db, runtime, now, paper_lifecycle_map={"P1": lc})
            mr.tick(self.db, runtime, event["at"] - 86400, paper_lifecycle_map={"P1": lc})

        self.assertEqual(len(n.fetch_desktop_events(self.db, since_id=0)["events"]), 1)

        # Default remove monitoring (purge_snapshot=False): snapshot stays, pending desktop reminder is REVOKED!
        w.finalize_paper_delete(self.db, "P1", purge_snapshot=False)
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots WHERE paper='P1'").fetchone()[0], 1)
        self.assertEqual(n.fetch_desktop_events(self.db, since_id=0)["events"], [])

    def test_pending_paper_delete_pauses_desktop_event_and_rollback_restores_without_cursor_skip(self):
        lc = w.activate_paper_lifecycle(self.db, "P2")
        ev_id = n.record_desktop_event(
            self.db,
            paper_id="P2",
            kind="score_change",
            title="Score Update",
            body="7 -> 8",
            route="/papers/P2",
            lifecycle_id=lc,
            commit=True,
        )
        # Enter Tx1 pending delete -> event paused AND latest_event_id does NOT skip past ev_id!
        w.mark_pending_paper_delete(self.db, "P2", purge_snapshot=True)
        paused = n.fetch_desktop_events(self.db, since_id=0)
        self.assertEqual(paused["events"], [])
        self.assertLess(paused["latest_event_id"], ev_id)

        # Simulate OSError rollback clearing pending delete -> next poll delivers the event!
        w.clear_pending_paper_delete(self.db, "P2")
        resumed = n.fetch_desktop_events(self.db, since_id=paused["latest_event_id"])
        self.assertEqual([e["id"] for e in resumed["events"]], [ev_id])

    def test_delete_and_readd_bumping_lifecycle_id_hides_old_lifecycle_desktop_events(self):
        lc1 = w.activate_paper_lifecycle(self.db, "P3")
        n.record_desktop_event(
            self.db,
            paper_id="P3",
            kind="discussion",
            title="Old Lifecycle",
            body="From lc1",
            route="/papers/P3",
            lifecycle_id=lc1,
            commit=True,
        )
        w.finalize_paper_delete(self.db, "P3", purge_snapshot=False)
        lc2 = w.activate_paper_lifecycle(self.db, "P3")
        self.assertGreater(lc2, lc1)
        self.assertEqual(n.fetch_desktop_events(self.db, since_id=0)["events"], [])

    def test_r2_p1_5_and_p2_4_atomic_snapshot_tx1_interleave_pagination_and_no_unsafe_fallback(self):
        # 1) Pagination (R2-P2-4): 25 deliverable events with limit=20 -> next_cursor=20, high_watermark=25;
        #    second poll from next_cursor=20 yields remaining 5 events (0 skipped!).
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "monitor.sqlite3")
            con = w.connect(db_path)
            try:
                with con:
                    con.execute("INSERT INTO paper_sync_meta(paper, active, lifecycle_id) VALUES ('P_PAG', 1, 1)")
                for i in range(1, 26):
                    n.record_desktop_event(
                        con,
                        paper_id="P_PAG",
                        kind="discussion",
                        title=f"Ev {i}",
                        body=f"Body {i}",
                        lifecycle_id=1,
                        created_at=1000 + i,
                        commit=True,
                    )
                p1 = n.fetch_desktop_events(con, since_id=0, limit=20)
                self.assertEqual(len(p1["events"]), 20)
                self.assertEqual(p1["events"][0]["id"], 1)
                self.assertEqual(p1["events"][-1]["id"], 20)
                self.assertEqual(p1["next_cursor"], 20)
                self.assertEqual(p1["latest_event_id"], 20)
                self.assertEqual(p1["high_watermark"], 25)

                p2 = n.fetch_desktop_events(con, since_id=p1["next_cursor"], limit=20)
                self.assertEqual([e["id"] for e in p2["events"]], [21, 22, 23, 24, 25])
                self.assertEqual(p2["next_cursor"], 25)
                self.assertEqual(p2["high_watermark"], 25)
            finally:
                con.close()

        # 2) Concurrent Tx1 interleaving probe (R2-P1-5): commit Tx1 from a second WAL connection
        #    between the first SELECT and second SELECT inside fetch_desktop_events!
        #    Because fetch_desktop_events runs inside ONE atomic BEGIN read snapshot, it MUST NEVER
        #    return an empty list with next_cursor jumping past the paused event!
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "monitor.sqlite3")
            con_w = w.connect(db_path)
            con_r = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            try:
                with con_w:
                    con_w.execute("INSERT INTO paper_sync_meta(paper, active, lifecycle_id) VALUES ('P_TX1', 1, 1)")
                ev_id = n.record_desktop_event(
                    con_w,
                    paper_id="P_TX1",
                    kind="milestone_reminder",
                    title="Deadline",
                    body="1h left",
                    lifecycle_id=1,
                    commit=True,
                )
                interleaved = {"done": False}

                class _InterleavingProxy:
                    def __init__(self, inner):
                        self._inner = inner

                    @property
                    def in_transaction(self):
                        return self._inner.in_transaction

                    def rollback(self):
                        return self._inner.rollback()

                    def execute(self, sql, params=()):
                        res = self._inner.execute(sql, params)
                        if "SELECT MIN(e.id)" in sql and not interleaved["done"]:
                            interleaved["done"] = True
                            # Commit Tx1 on second real WAL connection right after MIN(paused_id) SELECT!
                            w.mark_pending_paper_delete(con_w, "P_TX1", purge_snapshot=True)
                        return res

                snap_res = n.fetch_desktop_events(_InterleavingProxy(con_r), since_id=0, limit=20)
                self.assertTrue(interleaved["done"])
                # Single atomic read snapshot sees pre-Tx1 consistently: event IS delivered (never empty+skipped!).
                self.assertEqual([e["id"] for e in snap_res["events"]], [ev_id])
                self.assertEqual(snap_res["next_cursor"], ev_id)

                # Once Tx1 is visible before BEGIN, event is paused AND next_cursor stops strictly below ev_id!
                paused_res = n.fetch_desktop_events(con_r, since_id=0, limit=20)
                self.assertEqual(paused_res["events"], [])
                self.assertEqual(paused_res["next_cursor"], 0)
                # After OSError rollback, polling from paused_res["next_cursor"] STILL delivers ev_id!
                w.clear_pending_paper_delete(con_w, "P_TX1")
                resumed_res = n.fetch_desktop_events(con_r, since_id=paused_res["next_cursor"], limit=20)
                self.assertEqual([e["id"] for e in resumed_res["events"]], [ev_id])

                # 3) Query error MUST NOT fall back to returning revoked events!
                with con_w:
                    con_w.execute("UPDATE desktop_events SET revoked=1 WHERE id=?", (ev_id,))

                class _BrokenFilteredProxy:
                    def __init__(self, inner):
                        self._inner = inner

                    @property
                    def in_transaction(self):
                        return self._inner.in_transaction

                    def rollback(self):
                        return self._inner.rollback()

                    def execute(self, sql, params=()):
                        if "COALESCE(e.revoked, 0) = 0" in sql and "ORDER BY e.id ASC" in sql:
                            raise sqlite3.OperationalError("simulated filtered query error")
                        return self._inner.execute(sql, params)

                with self.assertRaises(sqlite3.OperationalError):
                    n.fetch_desktop_events(_BrokenFilteredProxy(con_r), since_id=0, limit=20)
            finally:
                con_r.close()
                con_w.close()

    def test_r3_p1_3_bootstrap_cursor_respects_min_paused_id_barrier_and_normal_bootstrap(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = str(Path(td) / "monitor.sqlite3")
            con = w.connect(db_path)
            try:
                with con:
                    con.execute("INSERT INTO paper_sync_meta(paper, active, lifecycle_id) VALUES ('P_PAUSED', 1, 1)")
                    con.execute("INSERT INTO paper_sync_meta(paper, active, lifecycle_id) VALUES ('P_OTHER', 1, 1)")
                id1 = n.record_desktop_event(
                    con, paper_id="P_PAUSED", kind="milestone_reminder", title="R1", body="b1", lifecycle_id=1, commit=True
                )
                id2 = n.record_desktop_event(
                    con, paper_id="P_OTHER", kind="discussion", title="E2", body="b2", lifecycle_id=1, commit=True
                )
                # Pause P_PAUSED under Tx1 -> bootstrap_cursor MUST stop at 0 (id1 - 1), NOT high_watermark=id2!
                w.mark_pending_paper_delete(con, "P_PAUSED", purge_snapshot=True)
                boot = n.fetch_desktop_events(con, since_id=0, limit=1)
                self.assertEqual(boot["events"], [])
                self.assertEqual(boot["next_cursor"], 0)
                self.assertEqual(boot["bootstrap_cursor"], id1 - 1)
                self.assertEqual(boot["high_watermark"], id2)

                # After Tx1 rollback, polling from bootstrap_cursor delivers BOTH id1 and id2!
                w.clear_pending_paper_delete(con, "P_PAUSED")
                after_rb = n.fetch_desktop_events(con, since_id=boot["bootstrap_cursor"], limit=20)
                self.assertEqual([e["id"] for e in after_rb["events"]], [id1, id2])

                # Control: with 0 paused deletes and 5 historical events, bootstrap_cursor == 5 even when limit=1!
                for i in range(3):
                    n.record_desktop_event(
                        con, paper_id="P_OTHER", kind="discussion", title=f"H{i}", body="b", lifecycle_id=1, commit=True
                    )
                normal_boot = n.fetch_desktop_events(con, since_id=0, limit=1)
                self.assertEqual(normal_boot["next_cursor"], id1)
                self.assertEqual(normal_boot["bootstrap_cursor"], 5)
                self.assertEqual(normal_boot["high_watermark"], 5)
            finally:
                con.close()


class SemanticHashMigrationAndTruncatedFetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / "monitor.sqlite3")
        self.db = w.connect(self.db_path)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_nullable_ddate_migration_preserves_known_tmdate_and_blocks_inheritance_on_real_edit(self):
        # Exact Codex SQLite probe: old snapshot with ddate: null and stored (tcdate, tmdate) + legacy hash.
        old_snap = {
            "P1": {"id": "P1", "content": {"title": {"value": "Paper"}}},
            "R1": {
                "id": "R1",
                "content": {"rating": {"value": "7: Accept"}},
                "invitations": ["V/-/Official_Review"],
                "ddate": None,
            },
        }
        legacy_hash_r1 = w._legacy_semantic_note_hash(old_snap["R1"])
        with self.db:
            self.db.execute("INSERT INTO snapshots VALUES (?, ?)", ("P1", w.canonical(old_snap)))
            self.db.execute(
                "INSERT INTO note_timestamps(paper, note_id, cdate, tcdate, mdate, tmdate, content_hash) "
                "VALUES ('P1', 'R1', 1700000000000, 1700000000000, 1700001000000, 1700001000000, ?)",
                (legacy_hash_r1,),
            )

        # Incoming equivalent note omits ddate AND omits tmdate -> 0 alerts, preserves (tcdate, tmdate), upgrades hash!
        incoming_equiv = {
            "P1": {"id": "P1", "content": {"title": {"value": "Paper"}}},
            "R1": {
                "id": "R1",
                "content": {"rating": {"value": "7: Accept"}},
                "invitations": ["V/-/Official_Review"],
                "cdate": 1700000000000,
                "tcdate": 1700000000000,
            },
        }
        res = w.observe(self.db, "P1", incoming_equiv)
        self.assertFalse(res["notified"])
        row = self.db.execute(
            "SELECT tcdate, tmdate, content_hash FROM note_timestamps WHERE paper='P1' AND note_id='R1'"
        ).fetchone()
        self.assertEqual((row[0], row[1]), (1700000000000, 1700001000000))
        self.assertEqual(row[2], w._semantic_note_hash(incoming_equiv["R1"]))

        # Genuine content edit omitting tmdate MUST NOT inherit old tmdate!
        incoming_edited = {
            "P1": {"id": "P1", "content": {"title": {"value": "Paper"}}},
            "R1": {
                "id": "R1",
                "content": {"rating": {"value": "8: Strong Accept"}},
                "invitations": ["V/-/Official_Review"],
                "cdate": 1700000000000,
                "tcdate": 1700000000000,
            },
        }
        res_edit = w.observe(self.db, "P1", incoming_edited)
        self.assertTrue(res_edit["notified"])
        row2 = self.db.execute(
            "SELECT tcdate, tmdate FROM note_timestamps WHERE paper='P1' AND note_id='R1'"
        ).fetchone()
        self.assertEqual(row2, (1700000000000, None))

    def test_root_only_transient_truncation_recovers_on_verification_refetch_while_single_root_baseline_works(self):
        import openreview

        root = openreview.api.Note.from_json({
            "id": "P1",
            "forum": "P1",
            "content": {"title": {"value": "Paper 1"}},
            "invitations": ["V/-/Submission"],
        })
        review = openreview.api.Note.from_json({
            "id": "R1",
            "forum": "P1",
            "replyto": "P1",
            "content": {"rating": {"value": "7: Accept"}},
            "invitations": ["V/-/Official_Review"],
        })

        # (a) Initial single-root baseline succeeds with 1 get_all_notes() call.
        client_init = MagicMock()
        client_init.get_note.return_value = root
        client_init.get_all_notes.return_value = [root]
        with patch("app.openreview_sessions.ReadClient", return_value=client_init):
            s0 = w.check_paper_once(self.db, "P1", refresh_calendar=False)
        self.assertEqual(s0["visible_notes"], 1)
        self.assertEqual(client_init.get_all_notes.call_count, 1)

        # Now add a review to committed snapshot (2 notes).
        client_two = MagicMock()
        client_two.get_note.return_value = root
        client_two.get_all_notes.return_value = [root, review]
        with patch("app.openreview_sessions.ReadClient", return_value=client_two):
            s1 = w.check_paper_once(self.db, "P1", refresh_calendar=False)
        self.assertEqual(s1["visible_notes"], 2)
        self.assertTrue(s1["notified"])

        # (b) Transient root-only first response -> verification re-fetch returns [root, review] -> 0 false deletion alerts!
        client_glitch = MagicMock()
        client_glitch.get_note.return_value = root
        client_glitch.get_all_notes.side_effect = [[root], [root, review]]
        with patch("app.openreview_sessions.ReadClient", return_value=client_glitch):
            s2 = w.check_paper_once(self.db, "P1", refresh_calendar=False)
        self.assertEqual(client_glitch.get_all_notes.call_count, 2)
        self.assertEqual(s2["visible_notes"], 2)
        self.assertFalse(s2["changed"])
        self.assertFalse(s2["notified"])

        # (c) Genuine deletion where BOTH fetches confirm [root] -> cleanly accepted as 1-note snapshot.
        client_real_del = MagicMock()
        client_real_del.get_note.return_value = root
        client_real_del.get_all_notes.side_effect = [[root], [root]]
        with patch("app.openreview_sessions.ReadClient", return_value=client_real_del):
            s3 = w.check_paper_once(self.db, "P1", refresh_calendar=False)
        self.assertEqual(client_real_del.get_all_notes.call_count, 2)
        self.assertEqual(s3["visible_notes"], 1)
        self.assertTrue(s3["changed"])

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


if __name__ == "__main__":
    unittest.main()
