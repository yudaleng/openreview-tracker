"""Cross-platform primitives for file locking, timeout guards, sleep/wake detection, and OS data dirs."""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import errno as _errno
import json
import ntpath
import os
from pathlib import Path
import plistlib
import posixpath
import re
import signal
import struct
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
_OUTBOX_DISPATCH_LOCKS: dict[str, threading.Lock] = {}


def _fallback_lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _FALLBACK_LOCKS_GUARD:
        lock = _FALLBACK_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FALLBACK_LOCKS[key] = lock
        return lock


def _outbox_thread_lock_for(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _FALLBACK_LOCKS_GUARD:
        lock = _OUTBOX_DISPATCH_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _OUTBOX_DISPATCH_LOCKS[key] = lock
        return lock


def outbox_dispatch_lock_path(state_db_path) -> Path:
    """Derive the deterministic cross-process dispatch arbitration lock path from STATE_DB."""
    resolved = Path(state_db_path).expanduser().resolve()
    return resolved.parent / f"{resolved.name}.outbox_dispatch.lock"


@contextmanager
def outbox_dispatch_lock(state_db_path, *, timeout: float = 60.0):
    """Cross-process AND cross-thread exclusive lock arbitrating outbox transport handoff vs permanent delete.

    Strict global lock hierarchy (deadlock-free DAG):
      Level 1: settings.lock
      Level 2: outbox_dispatch.lock (THIS LOCK)
      Level 3: SQLite BEGIN IMMEDIATE / DB queries
    NEVER acquire settings.lock while holding outbox_dispatch.lock.
    """
    if not state_db_path or str(state_db_path) == ":memory:":
        yield
        return
    lock_path = outbox_dispatch_lock_path(state_db_path)
    thread_lock = _outbox_thread_lock_for(lock_path)
    with thread_lock:
        with advisory_file_lock(lock_path, exclusive=True, timeout=timeout):
            yield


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
    kernel32.ReadProcessMemory.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.ReadProcessMemory.restype = wintypes.BOOL
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.GetLongPathNameW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        wintypes.DWORD,
    ]
    kernel32.GetLongPathNameW.restype = wintypes.DWORD
    return kernel32, FILETIME, wintypes


def _parse_windows_env_block_utf16(raw_bytes: bytes) -> dict[str, str]:
    """Extract complete NUL-terminated STATE_DB and MONITOR_SETTINGS_DIR entries from a UTF-16LE PEB env block."""
    if not raw_bytes:
        return {}
    # Truncate to even byte length for UTF-16LE decoding.
    usable = raw_bytes[: len(raw_bytes) - (len(raw_bytes) % 2)]
    if not usable:
        return {}
    text = usable.decode("utf-16-le", errors="ignore")
    parts = text.split("\x00")
    # If ReadProcessMemory returned a truncated buffer that did not end on a NUL boundary,
    # discard the incomplete trailing element so a cut-off STATE_DB=... is never trusted.
    if not text.endswith("\x00") and parts:
        parts = parts[:-1]
    env: dict[str, str] = {}
    for item in parts:
        if not item:
            break
        if "=" in item:
            k, v = item.split("=", 1)
            key = k.strip().upper()
            if key in {"STATE_DB", "MONITOR_SETTINGS_DIR"}:
                env[key] = v
    return env


def _read_windows_handle_env(kernel32, handle) -> dict[str, str] | None:
    """Safely read STATE_DB / MONITOR_SETTINGS_DIR from a verified 64-bit Windows process handle via PEB."""
    if not handle or ctypes.sizeof(ctypes.c_void_p) != 8:
        return None
    try:
        class _ProcessBasicInformation(ctypes.Structure):
            _fields_ = [
                ("Reserved1", ctypes.c_void_p),
                ("PebBaseAddress", ctypes.c_void_p),
                ("Reserved2", ctypes.c_void_p * 2),
                ("UniqueProcessId", ctypes.c_size_t),
                ("Reserved3", ctypes.c_void_p),
            ]

        ntdll = ctypes.WinDLL("ntdll")
        ntdll.NtQueryInformationProcess.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        ntdll.NtQueryInformationProcess.restype = ctypes.c_long

        pbi = _ProcessBasicInformation()
        ret_len = ctypes.c_uint32(0)
        if ntdll.NtQueryInformationProcess(handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len)) != 0:
            return None
        peb_addr = int(pbi.PebBaseAddress or 0)
        if peb_addr <= 0:
            return None

        def _read_u64(addr: int) -> int | None:
            val = ctypes.c_uint64(0)
            read_n = ctypes.c_size_t(0)
            ok = kernel32.ReadProcessMemory(
                handle,
                ctypes.c_void_p(addr),
                ctypes.byref(val),
                ctypes.sizeof(val),
                ctypes.byref(read_n),
            )
            if not ok or read_n.value != ctypes.sizeof(val):
                return None
            return int(val.value)

        # 64-bit Windows PEB -> ProcessParameters (+0x20), Environment (+0x80), EnvironmentSize (+0x3F0).
        params_addr = _read_u64(peb_addr + 0x20)
        if not params_addr:
            return None
        env_addr = _read_u64(params_addr + 0x80)
        if not env_addr:
            return None
        env_size = _read_u64(params_addr + 0x3F0) or 65536
        env_size = max(512, min(int(env_size), 262144))

        buf = ctypes.create_string_buffer(env_size)
        read_n = ctypes.c_size_t(0)
        ok = kernel32.ReadProcessMemory(
            handle,
            ctypes.c_void_p(env_addr),
            buf,
            env_size,
            ctypes.byref(read_n),
        )
        if not ok or read_n.value < 4:
            return None
        return _parse_windows_env_block_utf16(buf.raw[: read_n.value])
    except Exception:
        return None


def _read_windows_process_env(pid: int, *, kernel32=None, handle=None) -> dict[str, str] | None:
    """Read STATE_DB / MONITOR_SETTINGS_DIR from a Windows process handle (or open read-only if omitted)."""
    if handle is not None and kernel32 is not None:
        return _read_windows_handle_env(kernel32, handle)
    if not sys.platform.startswith("win"):
        return None
    PROCESS_QUERY_INFORMATION = 0x0400
    PROCESS_VM_READ = 0x0010
    try:
        k32, _ft, _wt = _get_win32_kernel32()
        h = k32.OpenProcess(PROCESS_QUERY_INFORMATION | PROCESS_VM_READ, False, int(pid))
        if not h:
            return None
        try:
            return _read_windows_handle_env(k32, h)
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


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


def _read_macos_proc_bsdinfo_full(pid: int) -> dict | None:
    """Read kernel proc_bsdinfo (ppid, uid, start_time, pbi_comm, pbi_name) via macOS PROC_PIDTBSDINFO."""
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

        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidinfo.restype = ctypes.c_int
        info = _ProcBsdInfo()
        PROC_PIDTBSDINFO = 3
        n = libc.proc_pidinfo(int(pid), PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info))
        if n != ctypes.sizeof(info) or int(info.pbi_pid) != int(pid):
            return None
        if info.pbi_start_tvsec == 0 and info.pbi_start_tvusec == 0:
            return None
        pbi_comm = bytes(info.pbi_comm).split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        pbi_name = bytes(info.pbi_name).split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
        return {
            "ppid": int(info.pbi_ppid),
            "uid": int(info.pbi_uid),
            "start_time": f"{int(info.pbi_start_tvsec)}.{int(info.pbi_start_tvusec):06d}",
            "pbi_comm": pbi_comm,
            "pbi_name": pbi_name,
        }
    except Exception:
        return None


def _read_macos_proc_bsdinfo(pid: int) -> tuple[int, str] | None:
    """Read (ppid, microsecond start_time token) via macOS libproc proc_pidinfo(PROC_PIDTBSDINFO)."""
    full = _read_macos_proc_bsdinfo_full(pid)
    if full is None:
        return None
    return full["ppid"], full["start_time"]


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


def _probe_windows_process_state(pid: int) -> tuple[str, str | None]:
    """Return ('alive'|'exited'|'unknown', creation_time_token) using Win32 APIs without collapsing errors.

    - OpenProcess returns NULL: ONLY 'exited' when GetLastError() == ERROR_INVALID_PARAMETER (87);
      ERROR_ACCESS_DENIED (5) or any other/unavailable error returns 'unknown'.
    - GetExitCodeProcess returns 0 (API failure): returns 'unknown' (NEVER 'exited').
    - GetExitCodeProcess succeeds with exit_code != STILL_ACTIVE (259): returns 'exited'.
    - GetExitCodeProcess succeeds with STILL_ACTIVE (259): reads GetProcessTimes and returns ('alive', token_or_None).
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return "unknown", None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    ERROR_INVALID_PARAMETER = 87
    try:
        kernel32, filetime_cls, wintypes = _get_win32_kernel32()
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            err = ctypes.get_last_error()
            return ("exited", None) if err == ERROR_INVALID_PARAMETER else ("unknown", None)
        try:
            exit_code = wintypes.DWORD(0)
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            if not ok:
                # Win32 API failure: NEVER collapse to 'exited'!
                return "unknown", None
            if exit_code.value != STILL_ACTIVE:
                return "exited", None
            actual = _windows_handle_creation_time(kernel32, filetime_cls, handle)
            return "alive", actual
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return "unknown", None


def is_process_alive(pid: int, *, expected_start_time: str | None = None) -> bool:
    """Return True if a process with the given PID (and optional creation token) is still running."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform.startswith("win"):
        state, actual = _probe_windows_process_state(pid)
        if state == "exited":
            return False
        if state == "unknown":
            # Conservative: API failure / access denied must NOT be treated as proven dead.
            return True
        if expected_start_time and actual is not None and not _windows_creation_times_match(expected_start_time, actual):
            return False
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


_ORIG_PROCESS_START_TIME = process_start_time
_ORIG_IS_PROCESS_ALIVE = is_process_alive


def is_parent_alive(expected_ppid: int | None, *, expected_start_time: str | None = None) -> bool:
    """Return False when the expected parent process has exited (POSIX reparenting or Windows exit)."""
    if expected_ppid is None or isinstance(expected_ppid, bool) or not isinstance(expected_ppid, int) or expected_ppid <= 0:
        return True
    if os.name == "posix":
        if os.getppid() != expected_ppid:
            return False
    return is_process_alive(expected_ppid, expected_start_time=expected_start_time)


def _expand_windows_long_path(path_text: str) -> str:
    """Resolve Windows 8.3 short paths (e.g. PROGRA~1) to canonical long paths when available."""
    if not sys.platform.startswith("win") or "~" not in path_text:
        return path_text
    try:
        kernel32, _ft, _wt = _get_win32_kernel32()
        buf = ctypes.create_unicode_buffer(4096)
        n = kernel32.GetLongPathNameW(path_text, buf, len(buf))
        if 0 < n < len(buf):
            return buf.value
    except Exception:
        pass
    return path_text


def _read_windows_process_image_path(pid: int) -> str | None:
    """Fallback to QueryFullProcessImageNameW when Win32_Process.ExecutablePath is empty."""
    if not sys.platform.startswith("win") or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    try:
        kernel32, _ft, wintypes = _get_win32_kernel32()
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return None
        try:
            buf = ctypes.create_unicode_buffer(4096)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)) and size.value > 0:
                return buf.value.strip() or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None
    return None


_EXPECTED_MACOS_BUNDLE_ID = "io.github.yudaleng.openreview-tracker"
_MACOS_TAURI_STAGED_SIDECAR_RE = re.compile(
    r"^/(?:private/)?var/folders/[^/]{2}/[^/]+/T(?:/[^/]+)*/"
    r"(tauri_updated_app[^/]+)/Contents/Resources/sidecar/openreview-tracker-server$"
)
_MACOS_APP_TRANSLOCATION_SIDECAR_RE = re.compile(
    r"^/(?:private/)?var/folders/[^/]{2}/[^/]+/[^/]+/AppTranslocation/[0-9A-Fa-f-]+/d/"
    r"([^/]+\.app)/Contents/Resources/sidecar/openreview-tracker-server$"
)
_MACOS_APP_BUNDLE_SIDECAR_RE = re.compile(
    r"^(.*)/([^/]+\.app)/Contents/Resources/sidecar/openreview-tracker-server$"
)


def _read_macos_bundle_id(bundle_root: Path) -> str | None:
    """Read CFBundleIdentifier from a macOS bundle's Contents/Info.plist if present."""
    plist_path = bundle_root / "Contents" / "Info.plist"
    try:
        if not plist_path.is_file():
            return None
        with plist_path.open("rb") as fh:
            data = plistlib.load(fh)
        if isinstance(data, dict):
            val = data.get("CFBundleIdentifier")
            if isinstance(val, str) and val.strip():
                return val.strip()
    except Exception:
        return None
    return None


def _macos_expected_bundle_info(norm_expected: str) -> tuple[str | None, str | None]:
    """Return (expected_app_name, expected_bundle_id) from expected sidecar executable path."""
    m = _MACOS_APP_BUNDLE_SIDECAR_RE.fullmatch(norm_expected)
    if not m:
        return None, None
    app_name = m.group(2)
    bundle_root = Path(f"{m.group(1)}/{app_name}")
    bundle_id = _read_macos_bundle_id(bundle_root)
    return app_name, bundle_id


def _macos_bundle_ids_compatible(candidate_bundle_root: Path, expected_bundle_id: str | None) -> bool:
    """Fail-closed bundle CFBundleIdentifier verification: BOTH bundles must have matching non-empty IDs."""
    if not expected_bundle_id:
        return False
    cand_id = _read_macos_bundle_id(candidate_bundle_root)
    return bool(cand_id and cand_id == expected_bundle_id)


def _macos_proc_name_matches(
    pbi_name: str | None,
    pbi_comm: str | None,
    expected_basename: str = "openreview-tracker-server",
) -> bool:
    """Verify kernel struct proc name (pbi_name up to 31 bytes / pbi_comm up to 15 bytes)."""
    name = str(pbi_name or "").strip().lower()
    comm = str(pbi_comm or "").strip().lower()
    target = expected_basename.strip().lower()
    if not target:
        return False
    if name:
        return name == target[:31]
    if comm:
        return comm == target[:15]
    return False


def _macos_pid_holds_open_file(pid: int, target_path: str | Path | None) -> bool:
    """Verify via macOS libproc (PROC_PIDLISTFDS + PROC_PIDFDVNODEPATHINFO) that `pid` holds `target_path` open."""
    if sys.platform != "darwin" or not target_path or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    try:
        st = os.stat(target_path)
    except OSError:
        return False
    target_dev = int(st.st_dev) & 0xFFFFFFFF
    target_ino = int(st.st_ino)
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidinfo.restype = ctypes.c_int
        libc.proc_pidfdinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        libc.proc_pidfdinfo.restype = ctypes.c_int

        PROC_PIDLISTFDS = 1
        PROC_PIDFDVNODEPATHINFO = 2
        PROX_FDTYPE_VNODE = 1
        VNODE_FDINFO_SIZE = 1200

        nbytes = libc.proc_pidinfo(int(pid), PROC_PIDLISTFDS, 0, None, 0)
        if nbytes <= 0:
            return False
        buf = ctypes.create_string_buffer(nbytes + 128)
        got = libc.proc_pidinfo(int(pid), PROC_PIDLISTFDS, 0, buf, len(buf))
        if got <= 0:
            return False
        raw = buf.raw[:got]
        vbuf = ctypes.create_string_buffer(VNODE_FDINFO_SIZE)
        for off in range(0, len(raw) - (len(raw) % 8), 8):
            fd, fdtype = struct.unpack_from("<iI", raw, off)
            if fdtype != PROX_FDTYPE_VNODE:
                continue
            vgot = libc.proc_pidfdinfo(int(pid), fd, PROC_PIDFDVNODEPATHINFO, vbuf, VNODE_FDINFO_SIZE)
            if vgot != VNODE_FDINFO_SIZE:
                continue
            vraw = vbuf.raw
            vst_dev = struct.unpack_from("<I", vraw, 24)[0]
            vst_ino = struct.unpack_from("<Q", vraw, 32)[0]
            # Strict vnode identity match ONLY: never accept mere path-text match on a different inode/device.
            if vst_dev == target_dev and vst_ino == target_ino:
                return True
    except Exception:
        return False
    return False


def _normalize_compare_path(raw: str | Path | None, *, platform_name: str | None = None) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    plat = (platform_name or sys.platform).lower()
    if plat.startswith("win"):
        text = text.replace("/", "\\")
        low = text.lower()
        if low.startswith("\\\\?\\unc\\"):
            text = "\\\\" + text[8:]
        elif low.startswith("\\\\?\\"):
            text = text[4:]
        text = ntpath.normpath(text)
        text = _expand_windows_long_path(text)
        text = ntpath.normpath(text)
        return text.rstrip("\\").lower()
    if os.name == "nt":
        return posixpath.normpath(text.replace("\\", "/"))
    try:
        return str(Path(text).expanduser().resolve())
    except OSError:
        return os.path.normpath(text)


def _extract_state_db_arg(argv: list[str] | tuple[str, ...] | None) -> str | None:
    """Extract optional --state-db <path> / --state-db=<path> value from exact worker argv."""
    if not isinstance(argv, (list, tuple)) or len(argv) < 2:
        return None
    idx = 2 if argv[1] == "--subcommand=worker" else (3 if len(argv) >= 3 and argv[1] == "--subcommand" and argv[2] == "worker" else -1)
    if idx < 0:
        return None
    rest = list(argv[idx:])
    if not rest:
        return None
    if len(rest) == 1 and rest[0].startswith("--state-db="):
        val = rest[0].split("=", 1)[1].strip()
        return val or None
    if len(rest) == 2 and rest[0] == "--state-db":
        val = rest[1].strip()
        return val or None
    return None


def _is_macos_sidecar_candidate_path(norm_cand: str, norm_expected: str) -> bool:
    """Broad candidate-retention matcher (defer-only, 0 signals) decoupled from termination authorization."""
    if not norm_cand:
        return False
    if norm_expected and norm_cand == norm_expected:
        return True
    if _MACOS_TAURI_STAGED_SIDECAR_RE.fullmatch(norm_cand):
        return True
    m_trans = _MACOS_APP_TRANSLOCATION_SIDECAR_RE.fullmatch(norm_cand)
    if m_trans:
        expected_app_name, _ = _macos_expected_bundle_info(norm_expected) if norm_expected else (None, None)
        required_app_name = expected_app_name or "OpenReview Tracker.app"
        return m_trans.group(1) == required_app_name
    if not norm_expected and norm_cand.rsplit("/", 1)[-1].lower() == "openreview-tracker-server":
        return True
    return False


def _macos_staged_or_translocated_matches(
    norm_real: str,
    norm_expected: str,
    *,
    norm_exec: str = "",
) -> bool:
    """Strictly verify macOS Tauri update staging or Gatekeeper AppTranslocation sidecar identity.

    Fail-closed: BOTH installed and staged/translocated bundles MUST have readable Info.plist
    with matching non-empty CFBundleIdentifier.
    """
    expected_base = norm_expected.rsplit("/", 1)[-1].lower()
    if expected_base != "openreview-tracker-server":
        return False
    expected_app_name, expected_bundle_id = _macos_expected_bundle_info(norm_expected)
    if not expected_bundle_id:
        return False

    m_staged = _MACOS_TAURI_STAGED_SIDECAR_RE.fullmatch(norm_real)
    if m_staged:
        staged_bundle_root = Path(norm_real).parents[3]  # .../tauri_updated_appXXXX
        if not _macos_bundle_ids_compatible(staged_bundle_root, expected_bundle_id):
            return False
        # Require kernel exec_path == expected_exe when available (moved during live Tauri in-place update).
        return bool(not norm_exec or norm_exec == norm_expected)

    m_trans = _MACOS_APP_TRANSLOCATION_SIDECAR_RE.fullmatch(norm_real)
    if m_trans:
        if not expected_app_name or m_trans.group(1) != expected_app_name:
            return False
        trans_bundle_root = Path(norm_real).parents[3]  # .../<AppName>.app
        return _macos_bundle_ids_compatible(trans_bundle_root, expected_bundle_id)

    return False


def is_exact_sidecar_worker_argv(
    argv: list[str] | tuple[str, ...] | None,
    *,
    exe_path: str | None = None,
    exec_path: str | None = None,
    expected_exe: str | Path | None = None,
    platform_name: str | None = None,
    exe_unlinked: bool = False,
) -> bool:
    """Strictly verify structured OS executable path + exact worker argv (optional --state-db only)."""
    if not isinstance(argv, (list, tuple)) or len(argv) < 2 or len(argv) > 5:
        return False
    if not all(isinstance(part, str) and part for part in argv):
        return False
    if argv[1] == "--subcommand=worker":
        rest = list(argv[2:])
    elif len(argv) >= 3 and argv[1] == "--subcommand" and argv[2] == "worker":
        rest = list(argv[3:])
    else:
        return False

    if rest:
        if len(rest) == 1:
            if not rest[0].startswith("--state-db=") or not rest[0].split("=", 1)[1].strip():
                return False
        elif len(rest) == 2:
            if rest[0] != "--state-db" or not rest[1].strip():
                return False
        else:
            return False

    plat = (platform_name or sys.platform).lower()
    real_exe = str(exe_path or "").strip()
    if not real_exe:
        return False
    basename = real_exe.rsplit("/", 1)[-1].rsplit("\\", 1)[-1].lower()
    if basename not in {"openreview-tracker-server", "openreview-tracker-server.exe"}:
        return False
    if expected_exe:
        norm_real = _normalize_compare_path(real_exe, platform_name=plat)
        norm_expected = _normalize_compare_path(expected_exe, platform_name=plat)
        if norm_real != norm_expected:
            if plat == "darwin" and not exe_unlinked:
                # proc_pidpath is authoritative when live: NEVER let KERN_PROCARGS2 exec_path
                # override a conflicting live binary outside strict Tauri staging / AppTranslocation.
                norm_exec = _normalize_compare_path(exec_path, platform_name=plat) if exec_path else ""
                if _macos_staged_or_translocated_matches(norm_real, norm_expected, norm_exec=norm_exec):
                    return True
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


_WINDOWS_FILETIME_EPOCH_OFFSET_100NS = 116444736000000000
_WINDOWS_CREATION_TOLERANCE_100NS = 10_000  # 1 millisecond (strictly rejects 1s PID reuse substitutes)


def _cim_creation_date_to_filetime_ticks(raw) -> int | None:
    """Convert Win32_Process.CreationDate (DMTF, /Date(ms)/, ISO-8601, or tick string) to Windows FILETIME 100ns ticks."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit() and len(text) >= 17:
        val = int(text)
        return val if val > 0 else None
    # PowerShell ConvertTo-Json DateTime: "/Date(1797424496789)/" or "/Date(1797424496789+0800)/"
    m_ms = re.fullmatch(r"/Date\((-?\d+)(?:[+-]\d{4})?\)/", text)
    if m_ms:
        ms = int(m_ms.group(1))
        return ms * 10_000 + _WINDOWS_FILETIME_EPOCH_OFFSET_100NS
    # WMI DMTF: "YYYYMMDDHHMMSS.mmmmmm+OOO" or "-OOO"
    m_dmtf = re.fullmatch(r"(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})(\d{2})\.(\d{6})([+-])(\d{3})", text)
    if m_dmtf:
        yr, mo, dy, hr, mn, sc, us, sign, off_min = m_dmtf.groups()
        offset = timedelta(minutes=int(off_min)) * (1 if sign == "+" else -1)
        dt = datetime(int(yr), int(mo), int(dy), int(hr), int(mn), int(sc), int(us), tzinfo=timezone(offset))
        delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        us_total = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        return us_total * 10 + _WINDOWS_FILETIME_EPOCH_OFFSET_100NS
    # ISO-8601 string
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        us_total = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        return us_total * 10 + _WINDOWS_FILETIME_EPOCH_OFFSET_100NS
    except ValueError:
        return None


def _windows_creation_times_match(expected_token: str | None, actual_token: str | None) -> bool:
    """Compare a CIM snapshot creation token against a Win32 handle FILETIME tick token."""
    if not expected_token or not actual_token:
        return False
    if str(expected_token) == str(actual_token):
        return True
    exp_ticks = _cim_creation_date_to_filetime_ticks(expected_token)
    act_ticks = _cim_creation_date_to_filetime_ticks(actual_token)
    if exp_ticks is None or act_ticks is None:
        return False
    return abs(exp_ticks - act_ticks) <= _WINDOWS_CREATION_TOLERANCE_100NS


def worker_owner_path(state_db_path) -> Path:
    return Path(state_db_path).expanduser().resolve().parent / "worker.owner.json"


def write_worker_owner_record(
    state_db_path,
    *,
    pid: int | None = None,
    exe_path: str | Path | None = None,
    start_time: str | None = None,
) -> Path:
    """Write lightweight active worker ownership metadata beside STATE_DB for upgrade handover verification."""
    owner_file = worker_owner_path(state_db_path)
    owner_file.parent.mkdir(parents=True, exist_ok=True)
    cur_pid = os.getpid() if pid is None else int(pid)
    record = {
        "pid": cur_pid,
        "exe_path": str(exe_path or sys.executable),
        "state_db": str(Path(state_db_path).expanduser().resolve()),
        "start_time": start_time if start_time is not None else process_start_time(cur_pid),
    }
    tmp = owner_file.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, owner_file)
    return owner_file


def read_worker_owner_record(state_db_path) -> dict | None:
    if not state_db_path:
        return None
    try:
        owner_file = worker_owner_path(state_db_path)
        if not owner_file.is_file():
            return None
        data = json.loads(owner_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def clear_worker_owner_record(state_db_path, *, expected_pid: int | None = None) -> None:
    if not state_db_path:
        return
    try:
        owner_file = worker_owner_path(state_db_path)
        if expected_pid is not None:
            rec = read_worker_owner_record(state_db_path)
            if isinstance(rec, dict) and rec.get("pid") != int(expected_pid):
                return
        owner_file.unlink(missing_ok=True)
    except OSError:
        pass


class ProcessScanList(list):
    """List of process metadata entries carrying explicit scan completeness status."""

    def __init__(self, items=(), *, scan_ok: bool = True, error: str | None = None):
        super().__init__(items)
        self.scan_ok = bool(scan_ok)
        self.error = error


def _classify_windows_parent_liveness(
    child_rec: dict,
    pid_map: dict[int, dict],
    *,
    pid_alive_fn=None,
    pid_start_time_fn=None,
) -> str:
    """Classify a Windows worker's parent liveness into three explicit states:

    - 'alive_original': parent PID exists and proven creation_time <= child creation_time -> NOT an orphan.
    - 'dead_or_reused': parent PID is proven exited/non-existent, or ppid == pid, or proven parent
      creation_time > child creation_time (PID reused by newer process) -> PROVEN orphan.
    - 'unknown': ParentProcessId is missing/invalid (None or <= 0), or Win32 probing failed /
      creation time could not be proven -> FAIL-CLOSED (NEVER call TerminateProcess!).
    """
    pid = child_rec.get("pid")
    ppid = child_rec.get("ppid")
    if ppid is None or isinstance(ppid, bool) or not isinstance(ppid, int) or ppid <= 0:
        return "unknown"
    if ppid == pid:
        return "dead_or_reused"
    child_ticks = _cim_creation_date_to_filetime_ticks(child_rec.get("start_time"))
    use_native_probe = (
        pid_alive_fn is None
        and pid_start_time_fn is None
        and process_start_time is _ORIG_PROCESS_START_TIME
        and is_process_alive is _ORIG_IS_PROCESS_ALIVE
    )

    parent_rec = pid_map.get(ppid)
    if parent_rec is not None:
        parent_ticks = _cim_creation_date_to_filetime_ticks(parent_rec.get("start_time"))
        if parent_ticks is None:
            if use_native_probe:
                # True 3-state Win32 probe: API failures (GetExitCodeProcess==0 / GetProcessTimes==0)
                # stay 'unknown' and NEVER collapse into 'dead_or_reused'!
                p_state, p_start = _probe_windows_process_state(ppid)
                if p_state == "exited":
                    return "dead_or_reused"
                if p_state == "unknown":
                    return "unknown"
                parent_ticks = _cim_creation_date_to_filetime_ticks(p_start)
            else:
                start_checker = pid_start_time_fn or process_start_time
                alive_checker = pid_alive_fn or is_process_alive
                parent_ticks = _cim_creation_date_to_filetime_ticks(start_checker(ppid))
                if parent_ticks is None and not alive_checker(ppid):
                    return "dead_or_reused"
        if parent_ticks is not None and child_ticks is not None:
            return "alive_original" if parent_ticks <= child_ticks else "dead_or_reused"
        return "unknown"

    if use_native_probe:
        p_state, p_start = _probe_windows_process_state(ppid)
        if p_state == "exited":
            return "dead_or_reused"
        if p_state == "unknown":
            return "unknown"
        parent_ticks = _cim_creation_date_to_filetime_ticks(p_start)
        if parent_ticks is not None and child_ticks is not None:
            return "alive_original" if parent_ticks <= child_ticks else "dead_or_reused"
        return "unknown"

    alive_checker = pid_alive_fn or is_process_alive
    if not alive_checker(ppid):
        return "dead_or_reused"
    start_checker = pid_start_time_fn or process_start_time
    parent_ticks = _cim_creation_date_to_filetime_ticks(start_checker(ppid))
    if parent_ticks is not None and child_ticks is not None:
        return "alive_original" if parent_ticks <= child_ticks else "dead_or_reused"
    return "unknown"


def _macos_owner_record_matches(
    entry: dict,
    owner_record: dict | None,
    *,
    norm_db: str,
    expected_exe: str | Path | None = None,
) -> bool:
    """Strictly verify POSIX worker.owner.json matches (pid, start_time, state_db) AND non-empty exe_path."""
    if not isinstance(owner_record, dict) or not norm_db:
        return False
    pid = entry.get("pid")
    start_time = entry.get("start_time")
    if not start_time or owner_record.get("pid") != pid:
        return False
    if str(owner_record.get("start_time") or "") != str(start_time):
        return False
    owner_db = _normalize_compare_path(owner_record.get("state_db"), platform_name="darwin")
    if not owner_db or owner_db != norm_db:
        return False
    owner_exe = _normalize_compare_path(owner_record.get("exe_path"), platform_name="darwin")
    if not owner_exe:
        return False
    norm_expected = _normalize_compare_path(expected_exe, platform_name="darwin") if expected_exe else ""
    if norm_expected and owner_exe != norm_expected:
        return False
    cand_exe = _normalize_compare_path(
        entry.get("exec_path") or entry.get("exe_path"),
        platform_name="darwin",
    )
    if cand_exe and owner_exe != cand_exe:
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
    pid_start_time_fn=None,
    owner_record: dict | None = None,
    macos_open_fd_fn=None,
) -> list[dict]:
    """Identify orphaned legacy desktop worker entries with mandatory OS exe, exact argv, and DB ownership proof."""
    plat = (platform_name or sys.platform).lower()
    excluded = {int(current_pid)} | {int(p) for p in exclude_pids if p}
    norm_dir = _normalize_compare_path(target_data_dir, platform_name=plat)
    norm_db = _normalize_compare_path(target_state_db, platform_name=plat)
    if not norm_dir and not norm_db:
        # Fail-closed: never match processes without explicit target coordinates.
        return []
    pid_map: dict[int, dict] = {}
    for item in entries:
        if isinstance(item, dict):
            ipid = item.get("pid")
            if not isinstance(ipid, bool) and isinstance(ipid, int) and ipid > 0:
                pid_map[ipid] = item

    matched: list[dict] = []
    seen_pids: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get("unreadable"):
            # Unreadable candidates must NEVER be terminated; cleanup_legacy_orphan_workers retains them as survivors.
            continue
        pid = entry.get("pid")
        ppid = entry.get("ppid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid in excluded or pid in seen_pids:
            continue
        if isinstance(ppid, bool) or not isinstance(ppid, int):
            continue
        is_unlinked_macos = plat == "darwin" and bool(entry.get("exe_unlinked"))
        if is_unlinked_macos:
            # Unlinked macOS (proc_pidpath == ENOENT) requires ALL 5 kernel + strict proofs:
            # (1) same UID & ppid==1, (2) kernel pbi_name/pbi_comm match, (3) strict KERN_PROCARGS2
            # exec_path == expected_exe & exact worker argv, (4) explicit STATE_DB / --state-db / owner_record
            # (NEVER MONITOR_SETTINGS_DIR-only!), and (5) open kernel FD to target_state_db OR owner_record.
            entry_uid = entry.get("uid")
            if hasattr(os, "getuid") and (isinstance(entry_uid, bool) or not isinstance(entry_uid, int) or entry_uid != os.getuid()):
                continue
            if not _macos_proc_name_matches(entry.get("pbi_name"), entry.get("pbi_comm"), "openreview-tracker-server"):
                continue
            exec_p = str(entry.get("exec_path") or "").strip()
            if not exec_p:
                continue
            if not is_exact_sidecar_worker_argv(
                entry.get("argv"),
                exe_path=exec_p,
                exec_path=exec_p,
                expected_exe=expected_exe,
                platform_name=plat,
                exe_unlinked=True,
            ):
                continue
        else:
            if not is_exact_sidecar_worker_argv(
                entry.get("argv"),
                exe_path=entry.get("exe_path"),
                exec_path=entry.get("exec_path"),
                expected_exe=expected_exe,
                platform_name=plat,
                exe_unlinked=False,
            ):
                continue
        if plat.startswith("win"):
            if (
                _classify_windows_parent_liveness(
                    entry,
                    pid_map,
                    pid_alive_fn=pid_alive_fn,
                    pid_start_time_fn=pid_start_time_fn,
                )
                != "dead_or_reused"
            ):
                continue
        else:
            if ppid != 1:
                continue

        # Fail-closed ownership proof:
        # 1) Explicit --state-db <path> in argv ALWAYS takes strict precedence over inherited env
        #    (matching feishu_worker.main() priority, so env=A + argv=--state-db B never matches A);
        # 2) On Windows AND unlinked macOS (ENOENT), MONITOR_SETTINGS_DIR alone NEVER proves DB path.
        #    Require explicit --state-db, complete STATE_DB, or verified worker.owner.json.
        # 3) On regular POSIX with live proc_pidpath / /proc/pid/exe, accept STATE_DB or MONITOR_SETTINGS_DIR.
        env = entry.get("env")
        argv_db = _normalize_compare_path(_extract_state_db_arg(entry.get("argv")), platform_name=plat)
        proc_dir = ""
        proc_db = ""
        if argv_db:
            proc_db = argv_db
        elif isinstance(env, dict):
            proc_db = _normalize_compare_path(env.get("STATE_DB"), platform_name=plat)
            if not plat.startswith("win") and not is_unlinked_macos:
                proc_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"), platform_name=plat)
        owner_matched_macos = False
        if (
            not argv_db
            and not proc_db
            and not proc_dir
            and plat.startswith("win")
            and isinstance(owner_record, dict)
            and owner_record.get("pid") == pid
        ):
            owner_exe = _normalize_compare_path(owner_record.get("exe_path"), platform_name=plat)
            entry_exe = _normalize_compare_path(entry.get("exe_path"), platform_name=plat)
            owner_db = _normalize_compare_path(owner_record.get("state_db"), platform_name=plat)
            if (
                owner_exe
                and owner_exe == entry_exe
                and owner_db
                and norm_db
                and owner_db == norm_db
                and _windows_creation_times_match(entry.get("start_time"), owner_record.get("start_time"))
            ):
                proc_db = owner_db
        elif is_unlinked_macos and _macos_owner_record_matches(
            entry, owner_record, norm_db=norm_db, expected_exe=expected_exe
        ):
            owner_matched_macos = True
            if not proc_db:
                proc_db = norm_db

        if plat.startswith("win") or is_unlinked_macos:
            if not (proc_db and norm_db and proc_db == norm_db):
                continue
            if is_unlinked_macos and not owner_matched_macos:
                # Mandatory kernel open-FD (st_dev, st_ino) vnode proof: NEVER skip when DB is missing/unstatable!
                if not target_state_db:
                    continue
                fd_checker = macos_open_fd_fn or _macos_pid_holds_open_file
                if not fd_checker(pid, target_state_db):
                    continue
        else:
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
    pid_start_time_fn=None,
    owner_record: dict | None = None,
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
            pid_start_time_fn=pid_start_time_fn,
            owner_record=owner_record,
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
        raw_exe_link = os.readlink(f"/proc/{pid}/exe")
        exe_deleted = False
        ambiguous_exe = False
        stripped_exe_path: str | None = None
        if raw_exe_link.endswith(" (deleted)"):
            # Distinguish Linux kernel-deleted vnode (st_nlink == 0 or different inode from disk path)
            # from same-inode hard-link / literal " (deleted)" filename ambiguity.
            is_kernel_deleted = False
            try:
                exe_st = os.stat(f"/proc/{pid}/exe")
                if exe_st.st_nlink == 0:
                    is_kernel_deleted = True
                else:
                    try:
                        disk_st = os.stat(raw_exe_link)
                        if (exe_st.st_dev, exe_st.st_ino) != (disk_st.st_dev, disk_st.st_ino):
                            is_kernel_deleted = True
                        else:
                            # Same (st_dev, st_ino) with st_nlink > 0: could be an unlinked original binary
                            # with a remaining hard link named "<path> (deleted)", OR a live literal-suffix binary.
                            ambiguous_exe = True
                            stripped_exe_path = raw_exe_link[: -len(" (deleted)")]
                    except OSError:
                        is_kernel_deleted = True
            except OSError:
                is_kernel_deleted = not os.path.exists(raw_exe_link)
            if is_kernel_deleted:
                exe_path = raw_exe_link[: -len(" (deleted)")]
                exe_deleted = True
            else:
                exe_path = raw_exe_link
        else:
            exe_path = raw_exe_link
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
            "exe_deleted": exe_deleted,
            "ambiguous_exe": ambiguous_exe,
            "stripped_exe_path": stripped_exe_path,
            "argv": argv,
            "env": env,
        }
    except (OSError, ValueError):
        return None


def _parse_macos_procargs2(raw: bytes) -> tuple[str | None, list[str] | None, dict[str, str] | None]:
    """Strictly parse macOS KERN_PROCARGS2 buffer into (exec_path, argv, filtered env).

    Fail-closed rules:
    - exec_path, every argv item, and every env item MUST be explicitly NUL-terminated
      (truncated trailing bytes with no NUL terminator are rejected completely).
    - exec_path, every argv item, and STATE_DB / MONITOR_SETTINGS_DIR values MUST decode
      as lossless UTF-8 (no errors='ignore' or errors='replace').
    """
    if not raw or len(raw) < 8:
        return None, None, None
    argc = int.from_bytes(raw[:4], sys.byteorder)
    if argc <= 0 or argc > 1024:
        return None, None, None
    exec_end = raw.find(b"\x00", 4)
    if exec_end <= 4:
        return None, None, None
    try:
        exec_path = raw[4:exec_end].decode("utf-8").strip()
    except UnicodeDecodeError:
        return None, None, None
    if not exec_path:
        return None, None, None

    pos = exec_end
    while pos < len(raw) and raw[pos] == 0:
        pos += 1

    argv: list[str] = []
    for _ in range(argc):
        if pos >= len(raw):
            return None, None, None
        nxt = raw.find(b"\x00", pos)
        if nxt < 0:
            # Missing NUL terminator on argv item -> truncated buffer.
            return None, None, None
        try:
            argv.append(raw[pos:nxt].decode("utf-8"))
        except UnicodeDecodeError:
            return None, None, None
        pos = nxt + 1

    env: dict[str, str] = {}
    while pos < len(raw):
        nxt = raw.find(b"\x00", pos)
        if nxt < 0:
            # Trailing non-NUL-terminated env bytes -> truncated buffer -> fail-closed!
            return None, None, None
        if nxt == pos:
            # Double-NUL sentinel marks clean end of env block.
            break
        item = raw[pos:nxt]
        pos = nxt + 1
        if b"=" not in item:
            continue
        k_bytes, v_bytes = item.split(b"=", 1)
        if k_bytes in (b"MONITOR_SETTINGS_DIR", b"STATE_DB"):
            try:
                key = k_bytes.decode("ascii")
                val = v_bytes.decode("utf-8")
            except UnicodeDecodeError:
                return None, None, None
            env[key] = val
    return exec_path, argv, env


def _read_macos_proc_pidpath(pid: int) -> tuple[str | None, int]:
    """Read authoritative live vnode executable path via libproc proc_pidpath(pid) plus exact errno."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        libc.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
        libc.proc_pidpath.restype = ctypes.c_int
        path_buf = ctypes.create_string_buffer(4096)
        ctypes.set_errno(0)
        n = libc.proc_pidpath(int(pid), path_buf, len(path_buf))
        if n > 0:
            raw_path = path_buf.raw[:n].split(b"\x00", 1)[0]
            try:
                decoded = raw_path.decode("utf-8").strip()
            except UnicodeDecodeError:
                return None, _errno.EILSEQ
            return (decoded or None), 0
        return None, int(ctypes.get_errno() or 0)
    except Exception:
        return None, _errno.EIO


def _read_macos_proc_details_full(
    pid: int,
) -> tuple[str | None, int, str | None, list[str] | None, dict[str, str] | None]:
    """Read (proc_pidpath, pidpath_errno, KERN_PROCARGS2 exec_path, argv, env) via macOS libproc + sysctl."""
    pidpath, pidpath_errno = _read_macos_proc_pidpath(pid)
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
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
            return pidpath, pidpath_errno, None, None, None
        buf = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0 or size.value < 8:
            return pidpath, pidpath_errno, None, None, None
        kernel_exec_path, argv, env = _parse_macos_procargs2(buf.raw[:size.value])
        return pidpath, pidpath_errno, kernel_exec_path, argv, env
    except Exception:
        return pidpath, pidpath_errno, None, None, None


def _read_macos_proc_details(pid: int) -> tuple[str | None, list[str] | None, dict[str, str] | None]:
    """Read real exe path (falling back to KERN_PROCARGS2 exec_path only on ENOENT), argv, and env."""
    pidpath, pidpath_errno, kernel_exec_path, argv, env = _read_macos_proc_details_full(pid)
    exe_path = pidpath if pidpath else (kernel_exec_path if pidpath_errno == _errno.ENOENT else None)
    return exe_path, argv, env


def _read_macos_proc_entry(pid: int) -> dict | None:
    """Read full macOS orphan candidate metadata, retaining unreadable sidecar candidates fail-closed."""
    bsd = _read_macos_proc_bsdinfo_full(pid)
    if bsd is not None:
        ppid = bsd["ppid"]
        start_time = bsd["start_time"]
        uid = bsd["uid"]
        pbi_name = bsd["pbi_name"]
        pbi_comm = bsd["pbi_comm"]
    else:
        uid = None
        pbi_name = ""
        pbi_comm = ""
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

    pidpath, pidpath_errno, kernel_exec_path, argv, env = _read_macos_proc_details_full(pid)
    is_unlinked = pidpath is None and pidpath_errno == _errno.ENOENT
    has_sidecar_pidpath = bool(pidpath and pidpath.rsplit("/", 1)[-1].lower() == "openreview-tracker-server")
    has_sidecar_procname = (
        pidpath is None
        and uid is not None
        and (not hasattr(os, "getuid") or uid == os.getuid())
        and _macos_proc_name_matches(pbi_name, pbi_comm, "openreview-tracker-server")
    )

    if not argv or env is None or (pidpath is None and not (is_unlinked and kernel_exec_path)):
        # Never silently drop a ppid==1 process that already shows clear sidecar evidence!
        # Emit an explicit unreadable candidate so cleanup_legacy_orphan_workers retains it
        # in still_alive_pids on the very first scan without signaling it.
        if has_sidecar_pidpath or has_sidecar_procname:
            return {
                "pid": pid,
                "ppid": ppid,
                "uid": uid,
                "start_time": start_time,
                "exe_path": pidpath or "",
                "exec_path": kernel_exec_path,
                "exe_unlinked": is_unlinked,
                "pidpath_errno": pidpath_errno,
                "pbi_name": pbi_name,
                "pbi_comm": pbi_comm,
                "argv": None,
                "env": None,
                "unreadable": True,
                "ownership": "unknown",
            }
        return None

    return {
        "pid": pid,
        "ppid": ppid,
        "uid": uid,
        "start_time": start_time,
        "exe_path": pidpath if pidpath else (kernel_exec_path or ""),
        "exec_path": kernel_exec_path,
        "exe_unlinked": is_unlinked,
        "pidpath_errno": pidpath_errno,
        "pbi_name": pbi_name,
        "pbi_comm": pbi_comm,
        "argv": argv,
        "env": env,
        "unreadable": False,
    }


_BOOT_ID_CACHE: str | None = None


def _read_macos_boot_session_uuid() -> str | None:
    """Read immutable XNU kern.bootsessionuuid (never shifts on wall-clock/NTP/DST adjustments)."""
    try:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        libc.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        libc.sysctlbyname.restype = ctypes.c_int
        size = ctypes.c_size_t(0)
        if libc.sysctlbyname(b"kern.bootsessionuuid", None, ctypes.byref(size), None, 0) == 0 and size.value > 1:
            buf = ctypes.create_string_buffer(size.value)
            if libc.sysctlbyname(b"kern.bootsessionuuid", buf, ctypes.byref(size), None, 0) == 0:
                uuid_str = buf.value.decode("ascii", errors="ignore").strip()
                if uuid_str:
                    return uuid_str
    except Exception:
        pass
    try:
        proc = subprocess.run(
            ["sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            uuid_str = proc.stdout.strip()
            if uuid_str:
                return uuid_str
    except Exception:
        pass
    return None


def get_system_boot_id() -> str | None:
    """Return an immutable OS boot-session identifier shared across all processes, or None if unavailable.

    Never fabricates a per-PID fallback string, so unrelated processes can never mistake an active
    in-boot lease for a cross-reboot lease.
    """
    global _BOOT_ID_CACHE
    if _BOOT_ID_CACHE:
        return _BOOT_ID_CACHE
    boot_id: str | None = None
    if sys.platform.startswith("linux"):
        try:
            val = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
            boot_id = val or None
        except OSError:
            boot_id = None
    elif sys.platform == "darwin":
        boot_id = _read_macos_boot_session_uuid()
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
            boot_id = None
    if boot_id:
        _BOOT_ID_CACHE = boot_id
    return boot_id


def current_boot_id() -> str | None:
    """Backward-compatible alias for get_system_boot_id()."""
    return get_system_boot_id()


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


def _parse_windows_cim_processes(raw_json: str, *, require_envelope: bool = False) -> ProcessScanList:
    """Parse Win32_Process JSON (ProcessId, ParentProcessId, ExecutablePath, CommandLine, CreationDate/CreationFileTime).

    When require_envelope=True (used for live PowerShell CIM output), requires the explicit
    {"ok": true, "processes": [...]} sentinel envelope and NEVER treats empty stdout as a clean
    empty process list. Retains parent records even with null ExecutablePath/CommandLine so parent
    PID reuse can be checked via creation times.
    """
    text = str(raw_json or "").strip()
    if not text:
        if require_envelope:
            return ProcessScanList([], scan_ok=False, error="cim_empty_stdout")
        return ProcessScanList([], scan_ok=True)
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return ProcessScanList([], scan_ok=False, error="invalid_cim_json")
    if isinstance(parsed, dict) and "ok" in parsed and "processes" in parsed:
        if parsed.get("ok") is not True:
            return ProcessScanList([], scan_ok=False, error="cim_envelope_not_ok")
        raw_procs = parsed.get("processes")
        if raw_procs is None:
            items = []
        elif isinstance(raw_procs, dict):
            items = [raw_procs]
        elif isinstance(raw_procs, list):
            items = raw_procs
        else:
            return ProcessScanList([], scan_ok=False, error="invalid_cim_processes_shape")
    elif require_envelope:
        return ProcessScanList([], scan_ok=False, error="missing_cim_envelope")
    elif isinstance(parsed, dict):
        items = [parsed]
    elif isinstance(parsed, list):
        items = parsed
    else:
        return ProcessScanList([], scan_ok=False, error="invalid_cim_shape")
    entries: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        pid = item.get("ProcessId")
        ppid = item.get("ParentProcessId")
        exe_path = item.get("ExecutablePath")
        cmdline = item.get("CommandLine")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            continue
        if isinstance(ppid, bool) or not isinstance(ppid, int) or ppid <= 0:
            ppid = None
        norm_exe = exe_path.strip() if isinstance(exe_path, str) else ""
        argv = _split_windows_command_line(cmdline if isinstance(cmdline, str) else "")
        raw_ft = item.get("CreationFileTime")
        cim_ticks: int | None = None
        if not isinstance(raw_ft, bool) and isinstance(raw_ft, int) and raw_ft > 0:
            cim_ticks = raw_ft
        elif isinstance(raw_ft, str) and raw_ft.strip().isdigit() and int(raw_ft.strip()) > 0:
            cim_ticks = int(raw_ft.strip())
        if cim_ticks is None:
            cim_ticks = _cim_creation_date_to_filetime_ticks(item.get("CreationDate"))
        start_time = str(cim_ticks) if cim_ticks is not None else None
        entries.append({
            "pid": pid,
            "ppid": ppid,
            "start_time": start_time,
            "exe_path": norm_exe,
            "argv": argv,
            "env": None,
        })
    return ProcessScanList(entries, scan_ok=True)


def _list_windows_process_entries() -> ProcessScanList:
    """Query exact sidecar Windows process metadata AND their parent creation times via bounded PowerShell CIM."""
    ps_cmd = (
        "$ErrorActionPreference = 'Stop'; "
        "try { "
        "$all = @(Get-CimInstance -ClassName Win32_Process -ErrorAction Stop); "
        "$workers = @($all | Where-Object { $_.Name -ieq 'openreview-tracker-server.exe' }); "
        "$ppids = @($workers | ForEach-Object { $_.ParentProcessId } | Sort-Object -Unique); "
        "$needed = @($all | Where-Object { $_.Name -ieq 'openreview-tracker-server.exe' -or ($ppids -contains $_.ProcessId) }); "
        "$items = @($needed | Select-Object ProcessId,ParentProcessId,ExecutablePath,CommandLine,CreationDate,"
        "@{Name='CreationFileTime';Expression={if ($_.CreationDate) { $_.CreationDate.ToFileTimeUtc() } else { $null }}}); "
        "@{ ok = $true; processes = $items } | ConvertTo-Json -Depth 4 -Compress "
        "} catch { "
        "[Console]::Error.WriteLine($_.Exception.Message); "
        "exit 1 "
        "}"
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
            return ProcessScanList([], scan_ok=False, error=f"cim_exit_{proc.returncode}")
        if (proc.stderr or "").strip():
            return ProcessScanList([], scan_ok=False, error="cim_stderr")
        if not (proc.stdout or "").strip():
            return ProcessScanList([], scan_ok=False, error="cim_empty_stdout")
        parsed = _parse_windows_cim_processes(proc.stdout, require_envelope=True)
        if parsed.scan_ok and sys.platform.startswith("win"):
            for entry in parsed:
                if not entry.get("exe_path") and len(entry.get("argv") or ()) >= 2:
                    fallback_exe = _read_windows_process_image_path(entry["pid"])
                    if fallback_exe:
                        entry["exe_path"] = fallback_exe
        return parsed
    except subprocess.TimeoutExpired:
        return ProcessScanList([], scan_ok=False, error="cim_timeout")
    except Exception as exc:
        return ProcessScanList([], scan_ok=False, error=type(exc).__name__)


def _list_process_entries() -> ProcessScanList:
    entries: list[dict] = []
    if sys.platform.startswith("win"):
        # Query exact ExecutablePath + CommandLine + PPID + CreationDate (and parent records) via bounded Win32 CIM.
        return _list_windows_process_entries()

    if sys.platform.startswith("linux"):
        try:
            for item in Path("/proc").iterdir():
                if not item.name.isdigit():
                    continue
                entry = _read_linux_proc_entry(int(item.name))
                if entry is not None:
                    entries.append(entry)
        except OSError as exc:
            return ProcessScanList([], scan_ok=False, error=type(exc).__name__)
        return ProcessScanList(entries, scan_ok=True)

    if sys.platform == "darwin":
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,ppid="],
                capture_output=True,
                text=True,
                timeout=4,
            )
            if proc.returncode != 0:
                return ProcessScanList([], scan_ok=False, error=f"ps_exit_{proc.returncode}")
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
        except subprocess.TimeoutExpired:
            return ProcessScanList([], scan_ok=False, error="ps_timeout")
        except Exception as exc:
            return ProcessScanList([], scan_ok=False, error=type(exc).__name__)
        return ProcessScanList(entries, scan_ok=True)

    return ProcessScanList(entries, scan_ok=True)


@dataclass
class OrphanCleanupResult:
    """Structured result distinguishing reaped orphans, live survivors, proven other-DB PIDs, and incomplete scans."""

    terminated_pids: list[int] = field(default_factory=list)
    still_alive_pids: list[int] = field(default_factory=list)
    still_alive_tokens: dict[int, str | None] = field(default_factory=dict)
    proven_other_db_pids: dict[int, str | None] = field(default_factory=dict)
    scan_incomplete: bool = False
    scan_error: str | None = None

    @property
    def has_survivors(self) -> bool:
        return bool(self.still_alive_pids)

    @property
    def should_defer(self) -> bool:
        return bool(self.still_alive_pids) or bool(self.scan_incomplete)


def _reverify_posix_orphan(
    entry: dict,
    *,
    target_data_dir,
    target_state_db,
    exclude_pids=(),
    expected_exe=None,
    owner_record=None,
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
        owner_record=owner_record,
    )
    return len(matched) == 1 and matched[0]["pid"] == pid


def _wait_posix_exit(pid: int, *, expected_start_time: str | None = None, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + max(0.05, float(timeout))
    while time.monotonic() < deadline:
        if not is_process_alive(pid, expected_start_time=expected_start_time):
            return True
        time.sleep(0.05)
    return not is_process_alive(pid, expected_start_time=expected_start_time)


def _attempt_posix_orphan_termination(
    entry: dict,
    *,
    target_data_dir,
    target_state_db,
    exclude_pids,
    expected_exe,
    wait_timeout: float,
    kill_wait_timeout: float,
    owner_record=None,
) -> str:
    """Return 'terminated', 'still_alive', or 'gone_or_reused' for one verified POSIX orphan."""
    pid = entry["pid"]
    start_time = entry.get("start_time")
    if not start_time:
        # Mandatory creation token: never signal without a non-empty creation identity.
        return "still_alive" if is_process_alive(pid) else "gone_or_reused"
    if not _reverify_posix_orphan(
        entry,
        target_data_dir=target_data_dir,
        target_state_db=target_state_db,
        exclude_pids=exclude_pids,
        expected_exe=expected_exe,
        owner_record=owner_record,
    ):
        return "still_alive" if is_process_alive(pid, expected_start_time=start_time) else "gone_or_reused"
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "terminated"
    except (PermissionError, OSError):
        return "still_alive" if is_process_alive(pid, expected_start_time=start_time) else "gone_or_reused"

    if _wait_posix_exit(pid, expected_start_time=start_time, timeout=wait_timeout):
        return "terminated"

    # Timed out waiting for SIGTERM: re-verify full identity before escalating to SIGKILL.
    if _reverify_posix_orphan(
        entry,
        target_data_dir=target_data_dir,
        target_state_db=target_state_db,
        exclude_pids=exclude_pids,
        expected_exe=expected_exe,
        owner_record=owner_record,
    ):
        try:
            os.kill(pid, getattr(signal, "SIGKILL", 9))
        except ProcessLookupError:
            return "terminated"
        except (PermissionError, OSError):
            return "still_alive" if is_process_alive(pid, expected_start_time=start_time) else "gone_or_reused"
        if _wait_posix_exit(pid, expected_start_time=start_time, timeout=kill_wait_timeout):
            return "terminated"
        return "still_alive"
    return "terminated" if not is_process_alive(pid, expected_start_time=start_time) else "still_alive"


def _find_structural_windows_orphan_candidates(
    entries: list[dict],
    *,
    current_pid: int,
    exclude_pids=(),
    expected_exe: str | Path | None = None,
    pid_alive_fn=None,
    pid_start_time_fn=None,
    include_unknown_parent: bool = False,
) -> list[dict]:
    """Find Windows orphaned sidecar worker processes matching exact EXE, exact worker argv, and parent liveness.

    Excludes 'alive_original' parents. When include_unknown_parent=False (default), returns only
    proven 'dead_or_reused' orphans; when True, also includes 'unknown' parent candidates so
    cleanup_legacy_orphan_workers can defer launch fail-closed without ever calling TerminateProcess.
    """
    excluded = {int(current_pid)} | {int(p) for p in exclude_pids if p}
    pid_map: dict[int, dict] = {}
    for item in entries:
        if isinstance(item, dict):
            ipid = item.get("pid")
            if not isinstance(ipid, bool) and isinstance(ipid, int) and ipid > 0:
                pid_map[ipid] = item
    out: list[dict] = []
    seen: set[int] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        ppid = entry.get("ppid")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid in excluded or pid in seen:
            continue
        if ppid is not None and (isinstance(ppid, bool) or not isinstance(ppid, int)):
            ppid = None
        if not is_exact_sidecar_worker_argv(
            entry.get("argv"),
            exe_path=entry.get("exe_path"),
            expected_exe=expected_exe,
            platform_name="win32",
        ):
            continue
        parent_state = _classify_windows_parent_liveness(
            entry,
            pid_map,
            pid_alive_fn=pid_alive_fn,
            pid_start_time_fn=pid_start_time_fn,
        )
        if parent_state == "alive_original":
            continue
        if parent_state == "unknown" and not include_unknown_parent:
            continue
        seen.add(pid)
        out.append(entry)
    return sorted(out, key=lambda item: item["pid"])


def cleanup_legacy_orphan_workers(
    *,
    target_data_dir,
    target_state_db,
    exclude_pids=(),
    expected_exe: str | Path | None = None,
    wait_timeout: float = 2.0,
    kill_wait_timeout: float = 2.0,
    known_survivors: dict[int, str | None] | None = None,
) -> OrphanCleanupResult:
    """Conservatively terminate proven-owned orphaned legacy sidecar worker processes and track survivors."""
    terminated: list[int] = []
    still_alive: list[int] = []
    still_alive_tokens: dict[int, str | None] = {}
    proven_other_db: dict[int, str | None] = {}
    handled_pids: set[int] = set()
    scan_incomplete = False
    scan_error: str | None = None

    def _record_alive(pid: int, start_time: str | None) -> None:
        if pid not in still_alive:
            still_alive.append(pid)
        still_alive_tokens[pid] = start_time

    def _record_terminated(pid: int) -> None:
        if pid not in terminated:
            terminated.append(pid)

    def _record_other_db(pid: int, start_time: str | None) -> None:
        proven_other_db[pid] = start_time

    entries: list[dict] = []
    orphans: list[dict] = []
    owner_record: dict | None = None
    try:
        entries = _list_process_entries()
        if not getattr(entries, "scan_ok", True):
            scan_incomplete = True
            scan_error = getattr(entries, "error", None) or "scan_incomplete"
        owner_record = (
            read_worker_owner_record(target_state_db)
            if (sys.platform.startswith("win") or sys.platform == "darwin")
            else None
        )
        orphans = find_legacy_orphan_worker_entries(
            entries,
            current_pid=os.getpid(),
            exclude_pids=exclude_pids,
            target_data_dir=target_data_dir,
            target_state_db=target_state_db,
            expected_exe=expected_exe,
            owner_record=owner_record,
        )
    except Exception as exc:
        entries = []
        orphans = []
        scan_incomplete = True
        scan_error = type(exc).__name__

    if sys.platform.startswith("win"):
        pid_map: dict[int, dict] = {}
        for item in entries:
            if isinstance(item, dict):
                ipid = item.get("pid")
                if not isinstance(ipid, bool) and isinstance(ipid, int) and ipid > 0:
                    pid_map[ipid] = item
        proven_by_pid = {item["pid"]: item for item in orphans}
        structural = _find_structural_windows_orphan_candidates(
            entries,
            current_pid=os.getpid(),
            exclude_pids=exclude_pids,
            expected_exe=expected_exe,
            include_unknown_parent=True,
        )
        # Ensure all already-proven entries are covered even if mocked without standard structure.
        candidates_by_pid = {item["pid"]: item for item in structural}
        candidates_by_pid.update(proven_by_pid)

        PROCESS_TERMINATE = 0x0001
        PROCESS_VM_READ = 0x0010
        PROCESS_QUERY_INFORMATION = 0x0400
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        SYNCHRONIZE = 0x00100000
        WAIT_OBJECT_0 = 0
        norm_db = _normalize_compare_path(target_state_db, platform_name="win32")

        for pid, entry in sorted(candidates_by_pid.items()):
            start_time = entry.get("start_time")
            handled_pids.add(pid)
            already_proven = pid in proven_by_pid
            parent_state = _classify_windows_parent_liveness(entry, pid_map)
            if parent_state == "alive_original":
                # Live original parent confirmed (CIM or native handle fallback): not an orphan.
                continue

            argv_db = _normalize_compare_path(_extract_state_db_arg(entry.get("argv")), platform_name="win32")
            if argv_db and norm_db and argv_db != norm_db:
                # Explicitly proven to belong to a different database -> ignore AND unblock if previously pending!
                _record_other_db(pid, start_time)
                continue

            if parent_state == "unknown":
                # Parent liveness could not be proven (missing CIM CreationDate + native fallback unavailable):
                # FAIL-CLOSED: NEVER call TerminateProcess! If PEB explicitly proves a different DB, unblock;
                # otherwise retain in still_alive_pids to defer launch safely.
                if start_time and norm_db:
                    try:
                        kernel32, filetime_cls, _wintypes = _get_win32_kernel32()
                        ro_handle = kernel32.OpenProcess(
                            PROCESS_QUERY_INFORMATION | PROCESS_VM_READ,
                            False,
                            int(pid),
                        )
                        if ro_handle:
                            try:
                                actual = _windows_handle_creation_time(kernel32, filetime_cls, ro_handle)
                                if actual is not None and not _windows_creation_times_match(start_time, actual):
                                    continue
                                if actual is not None:
                                    proc_env = _read_windows_process_env(pid, kernel32=kernel32, handle=ro_handle)
                                    peb_db = (
                                        _normalize_compare_path(proc_env.get("STATE_DB"), platform_name="win32")
                                        if isinstance(proc_env, dict)
                                        else ""
                                    )
                                    if peb_db and peb_db != norm_db:
                                        _record_other_db(pid, start_time)
                                        continue
                            finally:
                                kernel32.CloseHandle(ro_handle)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
                if is_process_alive(pid, expected_start_time=start_time) if start_time else is_process_alive(pid):
                    _record_alive(pid, start_time)
                continue

            if not start_time:
                # Mandatory non-empty creation token: NEVER call TerminateProcess when CreationDate is missing!
                if is_process_alive(pid):
                    _record_alive(pid, None)
                continue

            try:
                kernel32, filetime_cls, _wintypes = _get_win32_kernel32()
                handle = kernel32.OpenProcess(
                    PROCESS_TERMINATE | PROCESS_QUERY_INFORMATION | PROCESS_VM_READ | SYNCHRONIZE,
                    False,
                    int(pid),
                )
                if not handle:
                    handle = kernel32.OpenProcess(
                        PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE,
                        False,
                        int(pid),
                    )
                if not handle:
                    if is_process_alive(pid, expected_start_time=start_time):
                        _record_alive(pid, start_time)
                    continue
                try:
                    actual = _windows_handle_creation_time(kernel32, filetime_cls, handle)
                    if actual is None:
                        if is_process_alive(pid, expected_start_time=start_time):
                            _record_alive(pid, start_time)
                        continue
                    if not _windows_creation_times_match(start_time, actual):
                        # PID was reused by a different process (creation time mismatch beyond 1ms).
                        continue

                    proven_same_db = already_proven
                    if not proven_same_db:
                        # Legacy Windows v0.1.3/v0.1.4 worker without --state-db / worker.owner.json:
                        # inspect PEB environment on the exact verified handle for complete STATE_DB proof.
                        # MONITOR_SETTINGS_DIR alone NEVER proves DB path on Windows!
                        proc_env = _read_windows_process_env(pid, kernel32=kernel32, handle=handle)
                        peb_db = (
                            _normalize_compare_path(proc_env.get("STATE_DB"), platform_name="win32")
                            if isinstance(proc_env, dict)
                            else ""
                        )
                        if peb_db and norm_db:
                            if peb_db == norm_db:
                                proven_same_db = True
                            else:
                                # Proven foreign database -> neither terminate nor block, and unblock prior survivor!
                                _record_other_db(pid, start_time)
                                continue
                        else:
                            # Ownership unknown (PEB unreadable, truncated, or only MONITOR_SETTINGS_DIR):
                            # fail-closed (NEVER terminate!), retain as survivor to defer launch.
                            _record_alive(pid, start_time)
                            continue

                    if kernel32.TerminateProcess(handle, 1):
                        wait_rc = kernel32.WaitForSingleObject(handle, int(max(100, wait_timeout * 1000)))
                        if wait_rc == WAIT_OBJECT_0 or not is_process_alive(pid, expected_start_time=start_time):
                            _record_terminated(pid)
                        else:
                            _record_alive(pid, start_time)
                    elif is_process_alive(pid, expected_start_time=start_time):
                        _record_alive(pid, start_time)
                finally:
                    kernel32.CloseHandle(handle)
            except (ProcessLookupError, PermissionError, OSError):
                if is_process_alive(pid, expected_start_time=start_time):
                    _record_alive(pid, start_time)
                continue
    else:
        for entry in orphans:
            pid = entry["pid"]
            start_time = entry.get("start_time")
            handled_pids.add(pid)
            try:
                outcome = _attempt_posix_orphan_termination(
                    entry,
                    target_data_dir=target_data_dir,
                    target_state_db=target_state_db,
                    exclude_pids=exclude_pids,
                    expected_exe=expected_exe,
                    wait_timeout=wait_timeout,
                    kill_wait_timeout=kill_wait_timeout,
                    owner_record=owner_record,
                )
                if outcome == "terminated":
                    _record_terminated(pid)
                elif outcome == "still_alive":
                    _record_alive(pid, start_time)
            except (ProcessLookupError, PermissionError, OSError):
                if is_process_alive(pid, expected_start_time=start_time):
                    _record_alive(pid, start_time)
                continue

        # Fail-closed retention of unreadable or unverified macOS sidecar candidates on first scan:
        # NEVER signal them, and DO defer worker startup while they remain alive.
        if sys.platform == "darwin":
            excluded_set = {os.getpid()} | {int(p) for p in exclude_pids if p}
            norm_db = _normalize_compare_path(target_state_db, platform_name="darwin")
            norm_expected = _normalize_compare_path(expected_exe, platform_name="darwin") if expected_exe else ""
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                pid = entry.get("pid")
                if (
                    isinstance(pid, bool)
                    or not isinstance(pid, int)
                    or pid <= 1
                    or pid in handled_pids
                    or pid in excluded_set
                ):
                    continue
                if entry.get("ppid") != 1:
                    continue
                start_time = entry.get("start_time")
                entry_uid = entry.get("uid")
                same_uid = (
                    not hasattr(os, "getuid")
                    or (not isinstance(entry_uid, bool) and isinstance(entry_uid, int) and entry_uid == os.getuid())
                )
                cand_exe = str(entry.get("exe_path") or "").strip()
                norm_cand = _normalize_compare_path(cand_exe, platform_name="darwin") if cand_exe else ""
                if entry.get("unreadable"):
                    # Decoupled candidate deferral (0 signals): retain any ppid==1 candidate with
                    # sidecar path (including Tauri staging / AppTranslocation even when Info.plist is
                    # unreadable), OR failed proc_pidpath (ENOENT/EACCES/EPERM) with matching same-UID
                    # kernel proc name, OR verified worker.owner.json. Ordinary unrelated OS processes
                    # fail all three checks and are ignored.
                    matches_candidate = False
                    if norm_cand:
                        matches_candidate = _is_macos_sidecar_candidate_path(norm_cand, norm_expected)
                    elif same_uid and _macos_proc_name_matches(
                        entry.get("pbi_name"), entry.get("pbi_comm"), "openreview-tracker-server"
                    ):
                        matches_candidate = True
                    if matches_candidate or _macos_owner_record_matches(
                        entry, owner_record, norm_db=norm_db, expected_exe=expected_exe
                    ):
                        handled_pids.add(pid)
                        _record_alive(pid, start_time)
                    continue

                # Readable candidate that failed strict termination proofs (e.g. unlinked ENOENT lacking
                # open-FD proof or missing DB, OR Tauri staging / AppTranslocation whose Info.plist could
                # not be verified): defer fail-closed unless explicitly proven to belong to a foreign DB!
                is_unverified_unlinked = bool(
                    entry.get("exe_unlinked")
                    and same_uid
                    and _macos_proc_name_matches(
                        entry.get("pbi_name"), entry.get("pbi_comm"), "openreview-tracker-server"
                    )
                )
                is_unverified_staged = bool(
                    not entry.get("exe_unlinked")
                    and norm_cand
                    and norm_cand != norm_expected
                    and _is_macos_sidecar_candidate_path(norm_cand, norm_expected)
                )
                if is_unverified_unlinked or is_unverified_staged:
                    env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
                    argv_db = _normalize_compare_path(_extract_state_db_arg(entry.get("argv")), platform_name="darwin")
                    env_db = _normalize_compare_path(env.get("STATE_DB"), platform_name="darwin")
                    proc_db = argv_db or env_db
                    if proc_db and norm_db and proc_db != norm_db:
                        _record_other_db(pid, start_time)
                        continue
                    norm_dir = _normalize_compare_path(target_data_dir, platform_name="darwin")
                    env_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"), platform_name="darwin")
                    if (
                        (proc_db and norm_db and proc_db == norm_db)
                        or (env_dir and norm_dir and env_dir == norm_dir)
                        or _macos_owner_record_matches(
                            entry, owner_record, norm_db=norm_db, expected_exe=expected_exe
                        )
                    ):
                        handled_pids.add(pid)
                        _record_alive(pid, start_time)

            # Trusted worker.owner.json fallback when a previously recorded owner PID is alive
            # but could not even be read into `entries` (e.g. EPERM on proc_pidpath + KERN_PROCARGS2).
            if isinstance(owner_record, dict):
                opid = owner_record.get("pid")
                ostart = owner_record.get("start_time")
                owner_db = _normalize_compare_path(owner_record.get("state_db"), platform_name="darwin")
                if (
                    isinstance(opid, int)
                    and not isinstance(opid, bool)
                    and opid > 1
                    and opid not in handled_pids
                    and opid not in excluded_set
                    and owner_db
                    and norm_db
                    and owner_db == norm_db
                    and ostart
                    and is_process_alive(opid, expected_start_time=str(ostart))
                ):
                    bsd_o = _read_macos_proc_bsdinfo_full(opid)
                    if bsd_o is None or bsd_o.get("ppid") == 1:
                        handled_pids.add(opid)
                        _record_alive(opid, str(ostart))

        elif sys.platform.startswith("linux"):
            # Fail-closed retention of Linux same-inode hard-link / literal " (deleted)" ambiguous
            # same-DB worker candidates: NEVER signal them, and DO defer startup while alive so
            # we never launch a competing worker alongside a hard-linked unlinked worker!
            excluded_set = {os.getpid()} | {int(p) for p in exclude_pids if p}
            norm_db = _normalize_compare_path(target_state_db, platform_name="linux")
            norm_dir = _normalize_compare_path(target_data_dir, platform_name="linux")
            norm_expected = _normalize_compare_path(expected_exe, platform_name="linux") if expected_exe else ""
            for entry in entries:
                if not isinstance(entry, dict) or not entry.get("ambiguous_exe"):
                    continue
                pid = entry.get("pid")
                if (
                    isinstance(pid, bool)
                    or not isinstance(pid, int)
                    or pid <= 1
                    or pid in handled_pids
                    or pid in excluded_set
                    or entry.get("ppid") != 1
                ):
                    continue
                stripped = str(entry.get("stripped_exe_path") or "").strip()
                if not stripped:
                    continue
                if not is_exact_sidecar_worker_argv(
                    entry.get("argv"),
                    exe_path=stripped,
                    expected_exe=expected_exe,
                    platform_name="linux",
                ):
                    continue
                start_time = entry.get("start_time")
                env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
                argv_db = _normalize_compare_path(_extract_state_db_arg(entry.get("argv")), platform_name="linux")
                env_db = _normalize_compare_path(env.get("STATE_DB"), platform_name="linux")
                proc_db = argv_db or env_db
                if proc_db and norm_db and proc_db != norm_db:
                    _record_other_db(pid, start_time)
                    continue
                env_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"), platform_name="linux")
                if (proc_db and norm_db and proc_db == norm_db) or (env_dir and norm_dir and env_dir == norm_dir):
                    handled_pids.add(pid)
                    _record_alive(pid, start_time)

    # Cross-round continuity: never drop previously confirmed same-DB survivors if this round's
    # scan timed out, returned empty, or transiently failed to read process metadata.
    for prev_pid, expected_start in (known_survivors or {}).items():
        if prev_pid in handled_pids or prev_pid in exclude_pids or prev_pid == os.getpid():
            continue
        if not is_process_alive(prev_pid, expected_start_time=expected_start):
            _record_terminated(prev_pid)
            continue
        if sys.platform.startswith("win"):
            _record_alive(prev_pid, expected_start)
            continue
        try:
            outcome = _attempt_posix_orphan_termination(
                {"pid": prev_pid, "start_time": expected_start},
                target_data_dir=target_data_dir,
                target_state_db=target_state_db,
                exclude_pids=exclude_pids,
                expected_exe=expected_exe,
                wait_timeout=wait_timeout,
                kill_wait_timeout=kill_wait_timeout,
                owner_record=owner_record,
            )
            if outcome == "terminated":
                _record_terminated(prev_pid)
            elif outcome == "still_alive":
                _record_alive(prev_pid, expected_start)
        except (ProcessLookupError, PermissionError, OSError):
            if is_process_alive(prev_pid, expected_start_time=expected_start):
                _record_alive(prev_pid, expected_start)
            else:
                _record_terminated(prev_pid)

    return OrphanCleanupResult(
        terminated_pids=terminated,
        still_alive_pids=still_alive,
        still_alive_tokens=still_alive_tokens,
        proven_other_db_pids=proven_other_db,
        scan_incomplete=scan_incomplete,
        scan_error=scan_error,
    )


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
