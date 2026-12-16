"""Cross-platform primitives for file locking, timeout guards, sleep/wake detection, and OS data dirs."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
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

        # Fail-closed ownership proof: target STATE_DB or MONITOR_SETTINGS_DIR MUST be proven in process env.
        env = entry.get("env")
        if not isinstance(env, dict):
            continue
        proc_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"), platform_name=plat)
        proc_db = _normalize_compare_path(env.get("STATE_DB"), platform_name=plat)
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


def _list_process_entries() -> list[dict]:
    entries: list[dict] = []
    if sys.platform.startswith("win"):
        # Windows does not expose arbitrary process environment blocks without invasive PEB reads;
        # fail-closed rather than guessing ownership. Layer 1 Job Object + Layer 3 byte-compatible
        # snapshots + Layer 4 outbox CAS guarantee safety on Windows.
        return []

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
                ["ps", "-axo", "pid=,ppid=,lstart="],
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
                parts = stripped.split(None, 2)
                if len(parts) < 3:
                    continue
                try:
                    pid = int(parts[0])
                    ppid = int(parts[1])
                except ValueError:
                    continue
                if ppid != 1 or pid <= 1:
                    continue
                start_time = parts[2].strip()
                exe_path, argv, env = _read_macos_proc_details(pid)
                if exe_path and argv and env is not None:
                    entries.append({
                        "pid": pid,
                        "ppid": ppid,
                        "start_time": start_time,
                        "exe_path": exe_path,
                        "argv": argv,
                        "env": env,
                    })
        except Exception:
            return []
        return entries

    return entries


def _reverify_posix_orphan(entry: dict, *, expected_exe=None) -> bool:
    """Re-verify PID creation token, ppid==1, and real exe path right before signaling."""
    pid = entry["pid"]
    expected_start = entry.get("start_time")
    if expected_start:
        actual_start = process_start_time(pid)
        if actual_start is None or actual_start != expected_start:
            return False
    if sys.platform.startswith("linux"):
        fresh = _read_linux_proc_entry(pid)
        if fresh is None:
            return False
        return is_exact_sidecar_worker_argv(
            fresh.get("argv"), exe_path=fresh.get("exe_path"), expected_exe=expected_exe
        )
    if sys.platform == "darwin":
        exe_path, argv, _env = _read_macos_proc_details(pid)
        return is_exact_sidecar_worker_argv(argv, exe_path=exe_path, expected_exe=expected_exe)
    return True


def _wait_posix_exit(pid: int, *, expected_start_time: str | None = None, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + max(0.1, float(timeout))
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
) -> list[int]:
    """Conservatively terminate proven-owned orphaned legacy sidecar worker processes and wait for exit."""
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
        return []

    terminated: list[int] = []
    for entry in orphans:
        pid = entry["pid"]
        start_time = entry.get("start_time")
        try:
            if sys.platform.startswith("win"):
                PROCESS_TERMINATE = 0x0001
                PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
                SYNCHRONIZE = 0x00100000
                kernel32, filetime_cls, _wintypes = _get_win32_kernel32()
                handle = kernel32.OpenProcess(
                    PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                    False,
                    int(pid),
                )
                if not handle:
                    continue
                try:
                    if start_time:
                        actual = _windows_handle_creation_time(kernel32, filetime_cls, handle)
                        if actual is None or actual != start_time:
                            continue
                    if kernel32.TerminateProcess(handle, 1):
                        kernel32.WaitForSingleObject(handle, int(max(100, wait_timeout * 1000)))
                        terminated.append(pid)
                finally:
                    kernel32.CloseHandle(handle)
            else:
                if not _reverify_posix_orphan(entry, expected_exe=expected_exe):
                    continue
                os.kill(pid, signal.SIGTERM)
                if _wait_posix_exit(pid, expected_start_time=start_time, timeout=wait_timeout):
                    terminated.append(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return terminated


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
