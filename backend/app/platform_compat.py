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


def is_process_alive(pid: int) -> bool:
    """Return True if a process with the given PID is still running."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform.startswith("win"):
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def is_parent_alive(expected_ppid: int | None) -> bool:
    """Return False when the expected parent process has exited (POSIX reparenting or Windows exit)."""
    if expected_ppid is None or isinstance(expected_ppid, bool) or not isinstance(expected_ppid, int) or expected_ppid <= 0:
        return True
    if os.name == "posix":
        if os.getppid() != expected_ppid:
            return False
    return is_process_alive(expected_ppid)


def is_legacy_orphan_worker_command(command: str) -> bool:
    """Strictly match frozen `openreview-tracker-server --subcommand worker` commands only."""
    text = str(command or "").strip()
    if not text:
        return False
    match = re.search(r"(?:^|\s)--subcommand(?:=|\s+)(\S+)", text)
    if not match or match.group(1) != "worker":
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


def _normalize_compare_path(raw: str | Path | None) -> str:
    if not raw:
        return ""
    text = str(raw).strip()
    if not text:
        return ""
    try:
        norm = str(Path(text).expanduser().resolve())
    except OSError:
        norm = os.path.normpath(text)
    return norm.lower() if sys.platform.startswith("win") else norm


def find_legacy_orphan_worker_pids(
    entries: list[dict],
    *,
    current_pid: int,
    exclude_pids=(),
    target_data_dir=None,
    target_state_db=None,
    platform_name: str | None = None,
    pid_alive_fn=None,
) -> list[int]:
    """Identify orphaned legacy desktop worker PIDs safely without touching active or unrelated processes."""
    plat = (platform_name or sys.platform).lower()
    excluded = {int(current_pid)} | {int(p) for p in exclude_pids if p}
    norm_dir = _normalize_compare_path(target_data_dir)
    norm_db = _normalize_compare_path(target_state_db)
    alive_checker = pid_alive_fn or is_process_alive

    matched: list[int] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pid = entry.get("pid")
        ppid = entry.get("ppid")
        cmd = entry.get("command", "")
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1 or pid in excluded:
            continue
        if isinstance(ppid, bool) or not isinstance(ppid, int):
            continue
        if not is_legacy_orphan_worker_command(cmd):
            continue
        if plat.startswith("win"):
            if ppid > 0 and alive_checker(ppid):
                continue
        else:
            if ppid != 1:
                continue

        env = entry.get("env")
        if isinstance(env, dict):
            proc_dir = _normalize_compare_path(env.get("MONITOR_SETTINGS_DIR"))
            proc_db = _normalize_compare_path(env.get("STATE_DB"))
            if proc_db and norm_db and proc_db != norm_db:
                continue
            if proc_dir and norm_dir and proc_dir != norm_dir:
                continue

        matched.append(pid)
    return sorted(set(matched))


def _read_linux_proc_environ(pid: int) -> dict[str, str] | None:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return None
    env: dict[str, str] = {}
    for item in raw.split(b"\x00"):
        if b"=" in item:
            k, v = item.split(b"=", 1)
            key = k.decode("utf-8", errors="ignore")
            if key in {"MONITOR_SETTINGS_DIR", "STATE_DB"}:
                env[key] = v.decode("utf-8", errors="ignore")
    return env


def _list_process_entries() -> list[dict]:
    entries: list[dict] = []
    if sys.platform.startswith("win"):
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress",
                ],
                capture_output=True,
                text=True,
                timeout=4,
                creationflags=creationflags,
            )
            if proc.returncode != 0 or not proc.stdout.strip():
                return []
            import json as _json
            parsed = _json.loads(proc.stdout)
            if isinstance(parsed, dict):
                parsed = [parsed]
            if isinstance(parsed, list):
                for row in parsed:
                    if not isinstance(row, dict):
                        continue
                    pid = row.get("ProcessId")
                    ppid = row.get("ParentProcessId")
                    cmd = row.get("CommandLine") or ""
                    if isinstance(pid, int) and isinstance(ppid, int):
                        entries.append({"pid": pid, "ppid": ppid, "command": str(cmd), "env": None})
        except Exception:
            return []
        return entries

    try:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            timeout=4,
        )
        if proc.returncode != 0:
            return []
        is_linux = sys.platform.startswith("linux")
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
            cmd = parts[2]
            env = _read_linux_proc_environ(pid) if (is_linux and ppid == 1 and is_legacy_orphan_worker_command(cmd)) else None
            entries.append({"pid": pid, "ppid": ppid, "command": cmd, "env": env})
    except Exception:
        return []
    return entries


def cleanup_legacy_orphan_workers(
    *,
    target_data_dir,
    target_state_db,
    exclude_pids=(),
) -> list[int]:
    """Conservatively terminate orphaned legacy `openreview-tracker-server --subcommand worker` processes."""
    try:
        entries = _list_process_entries()
        orphan_pids = find_legacy_orphan_worker_pids(
            entries,
            current_pid=os.getpid(),
            exclude_pids=exclude_pids,
            target_data_dir=target_data_dir,
            target_state_db=target_state_db,
        )
    except Exception:
        return []

    terminated: list[int] = []
    for pid in orphan_pids:
        try:
            if sys.platform.startswith("win"):
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                res = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/F"],
                    capture_output=True,
                    timeout=4,
                    creationflags=creationflags,
                )
                if res.returncode == 0:
                    terminated.append(pid)
            else:
                os.kill(pid, signal.SIGTERM)
                terminated.append(pid)
        except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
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
