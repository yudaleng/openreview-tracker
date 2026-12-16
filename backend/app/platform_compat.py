"""Cross-platform primitives for file locking, timeout guards, sleep/wake detection, and OS data dirs."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import threading
import time

try:
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - Windows
    _fcntl = None

try:
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - POSIX
    _msvcrt = None

_FALLBACK_LOCKS_GUARD = threading.Lock()
_FALLBACK_LOCKS: dict[str, threading.RLock] = {}
_SINGLETON_FALLBACK_LOCKS: dict[str, threading.Lock] = {}


def _fallback_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _FALLBACK_LOCKS_GUARD:
        lock = _FALLBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FALLBACK_LOCKS[key] = lock
        return lock


def _open_lock_handle(lock_path: Path):
    flags = os.O_CREAT | os.O_RDWR
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(lock_path, flags, 0o600)
    return os.fdopen(fd, "r+b")


def _windows_lock(handle, *, timeout: float = 30.0) -> None:
    """Acquire an exclusive byte-range lock on Windows with bounded retry."""
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\x00")
        handle.flush()
    deadline = time.monotonic() + max(0.1, float(timeout))
    delay = 0.01
    while True:
        handle.seek(0)
        try:
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(delay)
            delay = min(0.05, delay * 1.5)


def _windows_unlock(handle) -> None:
    try:
        handle.seek(0)
        _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


@contextmanager
def advisory_file_lock(path, *, exclusive: bool = True, timeout: float = 30.0):
    """Cross-platform advisory file lock (POSIX fcntl.flock / Windows msvcrt.locking)."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _fcntl is not None:
        with _open_lock_handle(lock_path) as handle:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX if exclusive else _fcntl.LOCK_SH)
            try:
                yield
            finally:
                _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        return
    if _msvcrt is not None:
        # Windows msvcrt.locking only supports exclusive byte locks, which safely
        # serializes both shared and exclusive callers across processes and threads.
        thread_lock = _fallback_lock_for(lock_path)
        with thread_lock:
            with _open_lock_handle(lock_path) as handle:
                _windows_lock(handle, timeout=timeout)
                try:
                    yield
                finally:
                    _windows_unlock(handle)
        return
    with _fallback_lock_for(lock_path):
        yield


class SingletonFileLock:
    """Non-blocking cross-platform exclusive process lock (POSIX flock / Windows msvcrt)."""

    def __init__(self, path: Path, handle=None, *, backend: str, fallback_lock=None):
        self.path = Path(path)
        self._handle = handle
        self._backend = backend
        self._fallback_lock = fallback_lock
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        handle = self._handle
        self._handle = None
        fallback_lock = self._fallback_lock
        self._fallback_lock = None
        try:
            if handle is not None:
                try:
                    if self._backend == "fcntl" and _fcntl is not None:
                        try:
                            _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
                        except OSError:
                            pass
                    elif self._backend == "msvcrt" and _msvcrt is not None:
                        _windows_unlock(handle)
                finally:
                    try:
                        handle.close()
                    except OSError:
                        pass
        finally:
            if fallback_lock is not None:
                try:
                    fallback_lock.release()
                except RuntimeError:
                    pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


def try_acquire_singleton_lock(path) -> SingletonFileLock | None:
    """Acquire a non-blocking exclusive lock file and write the current PID, or return None if held."""
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if _fcntl is not None:
        handle = _open_lock_handle(lock_path)
        try:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_EX | _fcntl.LOCK_NB)
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            return None
        try:
            handle.seek(0)
            handle.truncate(0)
            handle.write(f"{os.getpid()}\n".encode("ascii"))
            handle.flush()
        except OSError:
            pass
        return SingletonFileLock(lock_path, handle, backend="fcntl")

    if _msvcrt is not None:
        handle = _open_lock_handle(lock_path)
        try:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\x00")
                handle.flush()
            handle.seek(0)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_NBLCK, 1)
        except OSError:
            try:
                handle.close()
            except OSError:
                pass
            return None
        try:
            handle.seek(0)
            handle.write(f"{os.getpid():<16}\n".encode("ascii"))
            handle.flush()
        except OSError:
            pass
        return SingletonFileLock(lock_path, handle, backend="msvcrt")

    key = str(lock_path.resolve())
    with _FALLBACK_LOCKS_GUARD:
        tlock = _SINGLETON_FALLBACK_LOCKS.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _SINGLETON_FALLBACK_LOCKS[key] = tlock
    if not tlock.acquire(blocking=False):
        return None
    return SingletonFileLock(lock_path, None, backend="fallback", fallback_lock=tlock)


def _get_win32_kernel32():
    """Return a WinDLL handle for kernel32 with explicit argtypes/restype signatures."""
    from ctypes import wintypes

    class FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    return kernel32, FILETIME, wintypes


def _windows_handle_creation_time(kernel32, filetime_cls, handle) -> str | None:
    creation = filetime_cls()
    exit_t = filetime_cls()
    kernel_t = filetime_cls()
    user_t = filetime_cls()
    ok = kernel32.GetProcessTimes(
        handle,
        ctypes.byref(creation),
        ctypes.byref(exit_t),
        ctypes.byref(kernel_t),
        ctypes.byref(user_t),
    )
    if not ok:
        return None
    ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    return str(ticks) if ticks > 0 else None


def _read_macos_proc_bsdinfo(pid: int) -> tuple[int, str] | None:
    """Read (ppid, microsecond start_time token) via macOS libproc proc_pidinfo(PROC_PIDTBSDINFO)."""
    if sys.platform != "darwin":
        return None
    try:
        class _ProcBsdInfo(ctypes.Structure):
            _fields_ = [
                ("pbi_flags", ctypes.c_uint32),
                ("pbi_status", ctypes.c_uint32),
                ("pbi_xstatus", ctypes.c_uint32),
                ("pbi_pid", ctypes.c_uint32),
                ("pbi_ppid", ctypes.c_uint32),
                ("pbi_uid", ctypes.c_uint32),
                ("pbi_gid", ctypes.c_uint32),
                ("pbi_ruid", ctypes.c_uint32),
                ("pbi_rgid", ctypes.c_uint32),
                ("pbi_svuid", ctypes.c_uint32),
                ("pbi_svgid", ctypes.c_uint32),
                ("rfu_1", ctypes.c_uint32),
                ("pbi_comm", ctypes.c_char * 16),
                ("pbi_name", ctypes.c_char * 32),
                ("pbi_nfiles", ctypes.c_uint32),
                ("pbi_pgid", ctypes.c_uint32),
                ("pbi_pjobc", ctypes.c_uint32),
                ("e_tdev", ctypes.c_uint32),
                ("e_tpgid", ctypes.c_uint32),
                ("pbi_nice", ctypes.c_int32),
                ("pbi_start_tvsec", ctypes.c_uint64),
                ("pbi_start_tvusec", ctypes.c_uint64),
            ]

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidinfo.restype = ctypes.c_int
        info = _ProcBsdInfo()
        PROC_PIDTBSDINFO = 3
        n = libc.proc_pidinfo(int(pid), PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
        if n != ctypes.sizeof(info) or int(info.pbi_pid) != int(pid):
            return None
        if info.pbi_start_tvsec == 0 and info.pbi_start_tvusec == 0:
            return None
        return int(info.pbi_ppid), f"{int(info.pbi_start_tvsec)}.{int(info.pbi_start_tvusec):06d}"
    except Exception:
        return None


def process_start_time(pid: int) -> str | None:
    """Return an OS-specific process creation token used to guard against PID reuse."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform.startswith("win"):
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        try:
            kernel32, filetime_cls, _wintypes = _get_win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return None
            try:
                return _windows_handle_creation_time(kernel32, filetime_cls, handle)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return None
    if sys.platform.startswith("linux"):
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
            rparen = stat.rfind(")")
            if rparen < 0:
                return None
            fields = stat[rparen + 2:].split()
            # Field 22 (1-indexed) is starttime -> index 19 after comm
            return fields[19] if len(fields) > 19 else None
        except OSError:
            return None
    if sys.platform == "darwin":
        bsd = _read_macos_proc_bsdinfo(pid)
        if bsd is not None:
            return bsd[1]
    try:
        proc = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except Exception:
        pass
    return None


def is_process_alive(pid: int, *, expected_start_time: str | None = None) -> bool:
    """Return True if a process with the given PID (and optional creation token) is still running."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform.startswith("win"):
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32, filetime_cls, wintypes = _get_win32_kernel32()
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                if not ok or exit_code.value != STILL_ACTIVE:
                    return False
                if expected_start_time:
                    actual = _windows_handle_creation_time(kernel32, filetime_cls, handle)
                    if actual is not None and actual != expected_start_time:
                        return False
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    if expected_start_time:
        actual = process_start_time(pid)
        if actual is not None and actual != expected_start_time:
            return False
    return True


def is_parent_alive(expected_ppid: int | None, *, expected_start_time: str | None = None) -> bool:
    """Return False when the expected parent process has exited (POSIX reparenting or Windows exit)."""
    if expected_ppid is None or isinstance(expected_ppid, bool) or not isinstance(expected_ppid, int) or expected_ppid <= 0:
        return True
    if os.name == "posix":
        if os.getppid() != expected_ppid:
            return False
    return is_process_alive(expected_ppid, expected_start_time=expected_start_time)


def _normalize_compare_path(raw: str | Path | None, *, platform_name: str | None = None) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        return text.replace("/", "\\").rstrip("\\").lower()
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return os.path.normpath(text)


def is_exact_sidecar_worker_argv(
    argv: list[str] | tuple[str, ...] | None,
    *,
    exe_path: str | None = None,
    expected_exe: str | Path | None = None,
    platform_name: str | None = None,
) -> bool:
    """Strictly verify structured OS executable path + exact worker argv without extra flags."""
    if not isinstance(argv, (list, tuple)) or len(argv) not in {2, 3}:
        return False
    if not all(isinstance(part, str) and part for part in argv):
        return False
    if len(argv) == 2:
        if argv[1] != "--subcommand=worker":
            return False
    else:
        if argv[1] != "--subcommand" or argv[2] != "worker":
            return False

    real_exe = str(exe_path or "").strip()
    if not real_exe:
        return False
    basename = real_exe.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if basename not in {"openreview-tracker-server", "openreview-tracker-server.exe"}:
        return False
    if expected_exe:
        if _normalize_compare_path(real_exe, platform_name=platform_name) != _normalize_compare_path(
            expected_exe, platform_name=platform_name
        ):
            return False
    return True


def is_legacy_orphan_worker_command(command: str) -> bool:
    """Compatibility helper matching exact frozen sidecar worker commands with zero extra flags."""
    text = str(command or "").strip()
    if not text:
        return False
    match = re.search(r"\s--subcommand(?:=|\s+)worker$", text)
    if not match:
        return False
    exe_part = text[:match.start()].strip()
    if not exe_part:
        return False
    if (exe_part.startswith('"') and exe_part.endswith('"')) or (
        exe_part.startswith("'") and exe_part.endswith("'")
    ):
        exe_part = exe_part[1:-1].strip()
    if " -" in exe_part or any(ch in exe_part for ch in (";", "|", "&", "\n", "\r")):
        return False
    basename = exe_part.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if basename not in {"openreview-tracker-server", "openreview-tracker-server.exe"}:
        return False
    if "/" not in exe_part and "\\" not in exe_part and exe_part.lower() != basename:
        return False
    return True


def find_legacy_orphan_worker_entries(
    entries: list[dict],
    *,
    current_pid: int,
    exclude_pids=(),
    target_data_dir=None,
    target_state_db=None,
    expected_exe: str | Path | None = None,
    platform_name: str | None = None,
    pid_alive_fn=None,
) -> list[dict]:
    """Identify orphaned legacy desktop worker entries with mandatory OS exe, exact argv, and DB ownership proof."""
    plat = (platform_name or sys.platform).lower()
    excluded = {int(current_pid)} | {int(p) for p in exclude_pids if p}
    norm_dir = _normalize_compare_path(target_data_dir, platform_name=plat)
    norm_db = _normalize_compare_path(target_state_db, platform_name=plat)
    if not norm_dir and not norm_db:
        # Fail-closed: never match processes without explicit target coordinates.
        return []
    alive_checker = pid_alive_fn or is_process_alive

    matched: list[dict] = []
    seen_pids: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        ppid = entry.get("ppid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid in excluded or pid in seen_pids:
            continue
        if isinstance(ppid, bool) or not isinstance(ppid, int):
            continue
        if not is_exact_sidecar_worker_argv(
            entry.get("argv"),
            exe_path=entry.get("exe_path"),
            expected_exe=expected_exe,
            platform_name=plat,
        ):
            continue
        if plat.startswith("win"):
            if ppid > 0 and alive_checker(ppid):
                continue
        else:
            if ppid != 1:
                continue

        # Fail-closed ownership proof: target STATE_DB or MONITOR_SETTINGS_DIR MUST be proven in process env
        # (or on Windows via an explicit working directory matching target_data_dir and distinct from exe dir).
        env = entry.get("env")
        proc_dir = ""
        proc_db = ""
        if isinstance(env, dict):
            proc_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"), platform_name=plat)
            proc_db = _normalize_compare_path(env.get("STATE_DB"), platform_name=plat)
        elif plat.startswith("win") and entry.get("cwd"):
            proc_cwd = _normalize_compare_path(entry.get("cwd"), platform_name=plat)
            exe_dir = _normalize_compare_path(
                str(entry.get("exe_path") or "").rsplit("\\", 1)[0].rsplit("/", 1)[0],
                platform_name=plat,
            )
            if proc_cwd and proc_cwd != exe_dir:
                proc_dir = proc_cwd
        else:
            continue
        if not proc_dir and not proc_db:
            continue
        if proc_db and norm_db and proc_db != norm_db:
            continue
        if proc_dir and norm_dir and proc_dir != norm_dir:
            continue
        if not ((proc_db and norm_db and proc_db == norm_db) or (proc_dir and norm_dir and proc_dir == norm_dir)):
            continue

        seen_pids.add(pid)
        matched.append(entry)
    return sorted(matched, key=lambda item: item["pid"])


def find_legacy_orphan_worker_pids(
    entries: list[dict],
    *,
    current_pid: int,
    exclude_pids=(),
    target_data_dir=None,
    target_state_db=None,
    expected_exe: str | Path | None = None,
    platform_name: str | None = None,
    pid_alive_fn=None,
) -> list[int]:
    return [
        item["pid"]
        for item in find_legacy_orphan_worker_entries(
            entries,
            current_pid=current_pid,
            exclude_pids=exclude_pids,
            target_data_dir=target_data_dir,
            target_state_db=target_state_db,
            expected_exe=expected_exe,
            platform_name=platform_name,
            pid_alive_fn=pid_alive_fn,
        )
    ]


def _read_linux_proc_entry(pid: int) -> dict | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="ignore")
        rparen = stat.rfind(")")
        if rparen < 0:
            return None
        fields = stat[rparen + 2:].split()
        if len(fields) <= 19:
            return None
        ppid = int(fields[1])
        start_time = fields[19]
        if ppid != 1:
            return None
        exe_path = os.readlink(f"/proc/{pid}/exe")
        raw_cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        argv = [p.decode("utf-8", errors="ignore") for p in raw_cmdline.split(b"\x00") if p]
        raw_env = Path(f"/proc/{pid}/environ").read_bytes()
        env: dict[str, str] = {}
        for item in raw_env.split(b"\x00"):
            if b"=" in item:
                k, v = item.split(b"=", 1)
                key = k.decode("utf-8", errors="ignore")
                if key in {"MONITOR_SETTINGS_DIR", "STATE_DB"}:
                    env[key] = v.decode("utf-8", errors="ignore")
        return {
            "pid": pid,
            "ppid": ppid,
            "start_time": start_time,
            "exe_path": exe_path,
            "argv": argv,
            "env": env,
        }
    except (OSError, ValueError):
        return None


def _read_macos_proc_details(pid: int) -> tuple[str | None, list[str] | None, dict[str, str] | None]:
    """Read real exe path, structured argv, and env via macOS libproc + KERN_PROCARGS2 sysctl."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.proc_pidpath.restype = ctypes.c_int
        path_buf = ctypes.create_string_buffer(4096)
        n = libc.proc_pidpath(int(pid), path_buf, len(path_buf))
        exe_path = path_buf.value.decode("utf-8", errors="replace") if n > 0 else None

        libc.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        libc.sysctl.restype = ctypes.c_int
        mib = (ctypes.c_int * 3)(1, 49, int(pid))  # CTL_KERN=1, KERN_PROCARGS2=49
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return exe_path, None, None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return exe_path, None, None
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        if argc <= 0 or argc > 1024:
            return exe_path, None, None
        idx = raw.find(b"\x00", 4)
        if idx < 0:
            return exe_path, None, None
        while idx < len(raw) and raw[idx] == 0:
            idx += 1
        parts = raw[idx:].split(b"\x00")
        if len(parts) < argc:
            return exe_path, None, None
        argv = [p.decode("utf-8", errors="replace") for p in parts[:argc]]
        env: dict[str, str] = {}
        for p in parts[argc:]:
            if not p:
                break
            if b"=" in p:
                k, v = p.split(b"=", 1)
                key = k.decode("utf-8", errors="ignore")
                if key in {"MONITOR_SETTINGS_DIR", "STATE_DB"}:
                    env[key] = v.decode("utf-8", errors="ignore")
        return exe_path, argv, env
    except Exception:
        return None, None, None


def _read_macos_proc_entry(pid: int) -> dict | None:
    """Read full macOS orphan candidate metadata (ppid, microsecond start_time, exe_path, argv, env)."""
    bsd = _read_macos_proc_bsdinfo(pid)
    if bsd is not None:
        ppid, start_time = bsd
    else:
        try:
            proc = subprocess.run(
                ["ps", "-o", "ppid=,lstart=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=2,
            )
            if proc.returncode != 0:
                return None
            parts = proc.stdout.strip().split(None, 1)
            if len(parts) < 2:
                return None
            ppid = int(parts[0])
            start_time = parts[1].strip()
        except Exception:
            return None
    if ppid != 1 or not start_time:
        return None
    exe_path, argv, env = _read_macos_proc_details(pid)
    if not exe_path or not argv or env is None:
        return None
    return {
        "pid": pid,
        "ppid": ppid,
        "start_time": start_time,
        "exe_path": exe_path,
        "argv": argv,
        "env": env,
    }


_BOOT_ID_CACHE: str | None = None


def current_boot_id() -> str:
    """Return an OS boot-cycle identifier shared by all processes in the same boot."""
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE:
        return _BOOT_ID_CACHE
    boot_id = ""
    if sys.platform.startswith("linux"):
        try:
            boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        except OSError:
            boot_id = ""
    elif sys.platform == "darwin":
        try:
            class _Timeval(ctypes.Structure):
                _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]

            libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            libc.sysctl.argtypes = [
                ctypes.POINTER(ctypes.c_int),
                ctypes.c_uint,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_size_t),
                ctypes.c_void_p,
                ctypes.c_size_t,
            ]
            libc.sysctl.restype = ctypes.c_int
            mib = (ctypes.c_int * 2)(1, 21)  # CTL_KERN=1, KERN_BOOTTIME=21
            tv = _Timeval()
            size = ctypes.c_size_t(ctypes.sizeof(tv))
            if libc.sysctl(mib, 2, ctypes.byref(tv), ctypes.byref(size), None, 0) == 0 and tv.tv_sec > 0:
                boot_id = f"darwin-{int(tv.tv_sec)}.{int(tv.tv_usec)}"
        except Exception:
            boot_id = ""
    elif sys.platform.startswith("win"):
        try:
            ntdll = ctypes.WinDLL("ntdll")
            ntdll.NtQuerySystemInformation.argtypes = [
                ctypes.c_uint32,
                ctypes.c_void_p,
                ctypes.c_uint32,
                ctypes.POINTER(ctypes.c_uint32),
            ]
            ntdll.NtQuerySystemInformation.restype = ctypes.c_long
            buf = ctypes.create_string_buffer(48)
            ret_len = ctypes.c_uint32(0)
            # SystemTimeOfDayInformation = 3; first 8 bytes are LARGE_INTEGER BootTime.
            if ntdll.NtQuerySystemInformation(3, buf, len(buf), ctypes.byref(ret_len)) == 0:
                boot_ticks = int.from_bytes(buf.raw[:8], "little", signed=False)
                if boot_ticks > 0:
                    boot_id = f"win-{boot_ticks}"
        except Exception:
            boot_id = ""
    if not boot_id:
        boot_id = f"fallback-{sys.platform}-{os.getpid()}"
    _BOOT_ID_CACHE = boot_id
    return boot_id


def _split_windows_command_line(cmdline: str) -> list[str]:
    """Parse a Windows process CommandLine string into argv tokens preserving quoted paths."""
    text = str(cmdline or "").strip()
    if not text:
        return []
    args: list[str] = []
    buf: list[str] = []
    in_quote = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == '"':
            if in_quote and i + 1 < n and text[i + 1] == '"':
                buf.append('"')
                i += 2
                continue
            in_quote = not in_quote
            i += 1
            continue
        if ch.isspace() and not in_quote:
            if buf:
                args.append("".join(buf))
                buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    if buf:
        args.append("".join(buf))
    return args


def _parse_windows_cim_processes(raw_json: str, *, start_time_fn=None) -> list[dict]:
    """Parse JSON output from PowerShell Get-CimInstance Win32_Process into structured process entries."""
    text = str(raw_json or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return []
    items = [parsed] if isinstance(parsed, dict) else (parsed if isinstance(parsed, list) else [])
    st_fn = start_time_fn or process_start_time
    entries: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = item.get("ProcessId")
        ppid = item.get("ParentProcessId")
        exe_path = item.get("ExecutablePath")
        cmdline = item.get("CommandLine")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
            continue
        if isinstance(ppid, bool) or not isinstance(ppid, int) or ppid < 0:
            continue
        if not isinstance(exe_path, str) or not exe_path.strip():
            continue
        argv = _split_windows_command_line(cmdline if isinstance(cmdline, str) else "")
        if not argv:
            continue
        start_time = st_fn(pid) or (str(item.get("CreationDate") or "").strip() or None)
        entry: dict = {
            "pid": pid,
            "ppid": ppid,
            "start_time": start_time,
            "exe_path": exe_path.strip(),
            "argv": argv,
            "env": item.get("Env") if isinstance(item.get("Env"), dict) else None,
        }
        if isinstance(item.get("WorkingDirectory"), str) and item["WorkingDirectory"].strip():
            entry["cwd"] = item["WorkingDirectory"].strip()
        entries.append(entry)
    return entries


def _list_windows_process_entries() -> list[dict]:
    """Query exact sidecar Windows process metadata via bounded PowerShell CIM without console flash."""
    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='openreview-tracker-server.exe'\" "
        "| Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine,CreationDate "
        "| ConvertTo-Json -Compress"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=4,
            creationflags=creationflags,
        )
        if proc.returncode != 0:
            return []
        return _parse_windows_cim_processes(proc.stdout)
    except Exception:
        return []


def _list_process_entries() -> list[dict]:
    entries: list[dict] = []
    if sys.platform.startswith("win"):
        # Query exact ExecutablePath + CommandLine + PPID + CreationDate via bounded Win32 CIM.
        # Entries without explicit target data-dir / STATE_DB ownership proof still fail-closed in
        # find_legacy_orphan_worker_entries().
        return _list_windows_process_entries()

    if sys.platform.startswith("linux"):
        try:
            for item in Path("/proc").iterdir():
                if not item.name.isdigit():
                    continue
                entry = _read_linux_proc_entry(int(item.name))
                if entry is not None:
                    entries.append(entry)
        except OSError:
            return []
        return entries

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,ppid="],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode != 0:
                return []
            for line in proc.stdout.splitlines():
                stripped = line.strip()
                if not stripped:
                    continue
                parts = stripped.split()
                if len(parts) < 2:
                    continue
                try:
                    pid = int(parts[0])
                    ppid = int(parts[1])
                except ValueError:
                    continue
                if ppid != 1 or pid <= 1:
                    continue
                entry = _read_macos_proc_entry(pid)
                if entry is not None:
                    entries.append(entry)
        except Exception:
            return []
        return entries

    return entries


@dataclass
class OrphanCleanupResult:
    """Structured result distinguishing reaped orphans from verified survivors still running."""

    terminated_pids: list[int] = field(default_factory=list)
    still_alive_pids: list[int] = field(default_factory=list)

    @property
    def has_survivors(self) -> bool:
        return bool(self.still_alive_pids)


def _reverify_posix_orphan(
    entry: dict,
    *,
    target_data_dir,
    target_state_db,
    exclude_pids=(),
    expected_exe=None,
) -> bool:
    """Re-verify PID creation token, ppid==1, real exe, exact argv, and DB/dir ownership right before signaling."""
    pid = entry["pid"]
    expected_start = entry.get("start_time")
    if not expected_start:
        return False
    if sys.platform.startswith("linux"):
        fresh = _read_linux_proc_entry(pid)
    elif sys.platform == "darwin":
        fresh = _read_macos_proc_entry(pid)
    else:
        actual_start = process_start_time(pid)
        return actual_start is not None and actual_start == expected_start
    if fresh is None:
        return False
    if fresh.get("start_time") != expected_start:
        return False
    matched = find_legacy_orphan_worker_entries(
        [fresh],
        current_pid=os.getpid(),
        exclude_pids=exclude_pids,
        target_data_dir=target_data_dir,
        target_state_db=target_state_db,
        expected_exe=expected_exe,
    )
    return len(matched) == 1 and matched[0]["pid"] == pid


def _wait_posix_exit(pid: int, *, expected_start_time: str | None = None, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + max(0.05, float(timeout))
    while time.monotonic() < deadline:
        if not is_process_alive(pid, expected_start_time=expected_start_time):
            return True
        time.sleep(0.05)
    return not is_process_alive(pid, expected_start_time=expected_start_time)


def cleanup_legacy_orphan_workers(
    *,
    target_data_dir,
    target_state_db,
    exclude_pids=(),
    expected_exe: str | Path | None = None,
    wait_timeout: float = 2.0,
    kill_wait_timeout: float = 2.0,
) -> OrphanCleanupResult:
    """Conservatively terminate proven-owned orphaned legacy sidecar worker processes and report survivors."""
    try:
        entries = _list_process_entries()
        orphans = find_legacy_orphan_worker_entries(
            entries,
            current_pid=os.getpid(),
            exclude_pids=exclude_pids,
            target_data_dir=target_data_dir,
            target_state_db=target_state_db,
            expected_exe=expected_exe,
        )
    except Exception:
        return OrphanCleanupResult()

    terminated: list[int] = []
    still_alive: list[int] = []
    for entry in orphans:
        pid = entry["pid"]
        start_time = entry.get("start_time")
        try:
            if sys.platform.startswith("win"):
                PROCESS_TERMINATE = 0x0001
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                SYNCHRONIZE = 0x00100000
                WAIT_OBJECT_0 = 0
                kernel32, filetime_cls, _wintypes = _get_win32_kernel32()
                handle = kernel32.OpenProcess(
                    PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                    False,
                    int(pid),
                )
                if not handle:
                    if is_process_alive(pid, expected_start_time=start_time):
                        still_alive.append(pid)
                    continue
                try:
                    if start_time:
                        actual = _windows_handle_creation_time(kernel32, filetime_cls, handle)
                        if actual is None:
                            # Transiently unable to re-verify creation time; skip termination safely
                            # but retain as survivor if the verified candidate still appears alive.
                            if is_process_alive(pid, expected_start_time=start_time):
                                still_alive.append(pid)
                            continue
                        if actual != start_time:
                            continue
                    if kernel32.TerminateProcess(handle, 1):
                        wait_rc = kernel32.WaitForSingleObject(handle, int(max(100, wait_timeout * 1000)))
                        if wait_rc == WAIT_OBJECT_0 or not is_process_alive(pid, expected_start_time=start_time):
                            terminated.append(pid)
                        else:
                            still_alive.append(pid)
                    elif is_process_alive(pid, expected_start_time=start_time):
                        still_alive.append(pid)
                finally:
                    kernel32.CloseHandle(handle)
            else:
                if not _reverify_posix_orphan(
                    entry,
                    target_data_dir=target_data_dir,
                    target_state_db=target_state_db,
                    exclude_pids=exclude_pids,
                    expected_exe=expected_exe,
                ):
                    # Fail-closed on signaling, but NEVER drop a previously verified same-DB orphan
                    # that is still alive with the same identity token (keeps Supervisor deferred).
                    if is_process_alive(pid, expected_start_time=start_time):
                        still_alive.append(pid)
                    continue
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    terminated.append(pid)
                    continue
                except (PermissionError, OSError):
                    if is_process_alive(pid, expected_start_time=start_time):
                        still_alive.append(pid)
                    continue

                if _wait_posix_exit(pid, expected_start_time=start_time, timeout=wait_timeout):
                    terminated.append(pid)
                    continue

                # Timed out waiting for SIGTERM: re-verify full identity before escalating to SIGKILL.
                if _reverify_posix_orphan(
                    entry,
                    target_data_dir=target_data_dir,
                    target_state_db=target_state_db,
                    exclude_pids=exclude_pids,
                    expected_exe=expected_exe,
                ):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        terminated.append(pid)
                        continue
                    except (PermissionError, OSError):
                        if is_process_alive(pid, expected_start_time=start_time):
                            still_alive.append(pid)
                        continue
                    if _wait_posix_exit(pid, expected_start_time=start_time, timeout=kill_wait_timeout):
                        terminated.append(pid)
                    else:
                        still_alive.append(pid)
                elif not is_process_alive(pid, expected_start_time=start_time):
                    terminated.append(pid)
                else:
                    # Re-verification failed transiently while the verified same-DB orphan is still
                    # running: safely skip SIGKILL AND keep it in still_alive_pids so Supervisor defers!
                    still_alive.append(pid)
        except (ProcessLookupError, PermissionError, OSError):
            if is_process_alive(pid, expected_start_time=start_time):
                still_alive.append(pid)
            continue
    return OrphanCleanupResult(terminated_pids=terminated, still_alive_pids=still_alive)


def supports_sigalrm() -> bool:
    """Return True only on POSIX main thread where SIGALRM + signal.alarm are safe."""
    return (
        hasattr(signal, "SIGALRM")
        and hasattr(signal, "alarm")
        and threading.current_thread() is threading.main_thread()
    )


def install_signal_handlers(on_stop, on_alarm=None) -> None:
    """Install termination and optional alarm signal handlers safely across OSes."""
    if threading.current_thread() is not threading.main_thread():
        return
    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, on_stop)
            except (ValueError, OSError):
                pass
    if on_alarm is not None and supports_sigalrm():
        try:
            signal.signal(signal.SIGALRM, on_alarm)
        except (ValueError, OSError):
            pass


@contextmanager
def alarm_guard(seconds: int):
    """Cross-platform per-operation deadline guard.

    Uses POSIX signal.alarm on the main thread; degrades safely to a no-op on Windows
    or non-main threads (where HTTP socket timeouts still bound network I/O).
    """
    secs = int(seconds or 0)
    use_alarm = secs > 0 and supports_sigalrm()
    if use_alarm:
        signal.alarm(secs)
    try:
        yield
    finally:
        if use_alarm:
            signal.alarm(0)


def detect_sleep_wake(
    prev_wall: float,
    now_wall: float,
    prev_mono: float,
    now_mono: float,
    interval: float,
) -> float:
    """Detect a laptop sleep/wake time jump (> max(120s, 2 * interval)).

    Returns the detected elapsed jump in seconds (> 0) if a sleep/wake jump occurred,
    otherwise 0.0. Negative wall-clock adjustments are ignored.
    """
    wall_delta = float(now_wall) - float(prev_wall)
    mono_delta = float(now_mono) - float(prev_mono)
    threshold = max(120.0, 2.0 * float(interval))
    if wall_delta > threshold:
        return wall_delta
    if mono_delta > threshold:
        return mono_delta
    return 0.0


def adjust_schedules_after_wake(
    next_checks: dict,
    wall_delta: float,
    mono_delta: float,
) -> None:
    """Shift monotonic next_checks earlier by the wall-vs-monotonic sleep gap."""
    sleep_gap = max(0.0, float(wall_delta) - max(0.0, float(mono_delta)))
    if sleep_gap <= 0.0:
        return
    for pid in list(next_checks):
        next_checks[pid] = float(next_checks[pid]) - sleep_gap


def _resolve_home(home=None) -> Path:
    if home is not None:
        return Path(home)
    try:
        return Path.home()
    except RuntimeError:
        return Path.cwd()


def default_data_dir(*, platform_name: str | None = None, env=None, home=None) -> Path:
    """Return the OS-standard per-user application data directory."""
    plat = (platform_name or sys.platform).lower()
    env_map = os.environ if env is None else env
    if plat == "darwin":
        return _resolve_home(home) / "Library" / "Application Support" / "OpenReviewTracker"
    if plat.startswith("win"):
        appdata = str(env_map.get("APPDATA") or "").strip()
        if appdata:
            return Path(appdata) / "OpenReviewTracker"
        return _resolve_home(home) / "AppData" / "Roaming" / "OpenReviewTracker"
    xdg = str(env_map.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "openreview-tracker"
    return _resolve_home(home) / ".local" / "share" / "openreview-tracker"
