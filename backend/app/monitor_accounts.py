"""Saved OpenReview accounts, locked encrypted settings I/O, and per-paper credential selection."""
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import tempfile
import time

from cryptography.fernet import Fernet

from .platform_compat import advisory_file_lock


SETTINGS_LOCK_NAME = "settings.lock"
FAILOVER_KEYS = (
    "from_account_id",
    "to_account_id",
    "from_label",
    "to_label",
    "switched_at",
    "reason",
)


def atomic_write_bytes(path, data):
    """Atomically write sensitive bytes with 0600 permissions and fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def settings_file_signature(path):
    """Lightweight stat signature to detect cross-process replacements of settings.enc."""
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def inspect_managed_directory_artifacts(directory) -> tuple[bool, bool, bool]:
    """Inspect managed encryption/session files in `directory`.

    Returns (has_settings_key, has_session_cache, stat_error):
    - has_settings_key: True if `settings.key` exists on disk.
    - has_session_cache: True if `openreview-sessions.enc` exists on disk.
    - stat_error: True if stat'ing either file raised a non-ENOENT OSError (e.g. EIO/EACCES).
    """
    if not directory:
        return False, False, False
    root = Path(directory)
    found = []
    stat_error = False
    for artifact in ("settings.key", "openreview-sessions.enc"):
        try:
            (root / artifact).stat()
            found.append(True)
        except FileNotFoundError:
            found.append(False)
        except OSError:
            found.append(False)
            stat_error = True
    return found[0], found[1], stat_error


def has_managed_directory_artifacts(directory) -> bool:
    """Return True if managed encryption/session artifacts exist or fail to stat."""
    has_key, has_sessions, stat_error = inspect_managed_directory_artifacts(directory)
    return has_key or has_sessions or stat_error


@contextmanager
def settings_file_lock(directory, *, exclusive=True):
    """Cross-process advisory lock coordinating settings.enc reads and atomic writes."""
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    with advisory_file_lock(root / SETTINGS_LOCK_NAME, exclusive=exclusive):
        yield


def read_settings_payload(directory, *, cipher=None, locked=True, strict=False, return_digest=False):
    """Read and decrypt settings.enc, returning (data_dict, stat_signature) — or
    (data_dict, stat_signature, raw_sha256_hex) when return_digest=True.

    When strict=True:
    - Missing settings.enc returns (None, None) (or (None, None, None)) instead of folding to ({}, None).
    - Non-dict decrypted JSON payloads (or non-dict config fields) raise ValueError
      instead of silently folding to {}.
    """
    root = Path(directory)
    enc_path = root / "settings.enc"
    key_path = root / "settings.key"

    def _read():
        try:
            st = enc_path.stat()
        except FileNotFoundError:
            if return_digest:
                return (None, None, None) if strict else ({}, None, None)
            return (None, None) if strict else ({}, None)
        active_cipher = cipher or Fernet(key_path.read_bytes())
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        raw = enc_path.read_bytes()
        raw_digest = hashlib.sha256(raw).hexdigest() if return_digest else None
        data = json.loads(active_cipher.decrypt(raw))
        if not isinstance(data, dict):
            if strict:
                raise ValueError("settings.enc payload must be a JSON object")
            return ({}, sig, raw_digest) if return_digest else ({}, sig)
        if strict:
            if "config" in data and not isinstance(data["config"], dict):
                raise ValueError("settings.enc config must be a JSON object")
        return (data, sig, raw_digest) if return_digest else (data, sig)

    if not locked:
        return _read()
    with settings_file_lock(root, exclusive=False):
        return _read()


def normalize_failover_entry(raw):
    """Keep only non-sensitive failover metadata; never retain passwords or tokens."""
    if not isinstance(raw, dict):
        return None
    switched_at = raw.get("switched_at")
    if isinstance(switched_at, bool) or not isinstance(switched_at, (int, float)) or not math.isfinite(switched_at):
        return None
    from_id = raw.get("from_account_id")
    to_id = raw.get("to_account_id")
    if from_id is not None and not isinstance(from_id, str):
        from_id = None
    if to_id is not None and not isinstance(to_id, str):
        to_id = None
    from_label = str(raw.get("from_label") or ("公开访问" if from_id is None else "原账号"))[:255]
    to_label = str(raw.get("to_label") or ("公开访问" if to_id is None else "备用账号"))[:255]
    reason = str(raw.get("reason") or "authentication")[:64]
    return {
        "from_account_id": from_id,
        "to_account_id": to_id,
        "from_label": from_label,
        "to_label": to_label,
        "switched_at": float(switched_at),
        "reason": reason,
    }


def normalize_paper_failovers(config):
    """Clean stale or malformed paper_failovers entries without touching legacy configs."""
    if "paper_failovers" not in config:
        return False
    raw_map = config.get("paper_failovers")
    if not isinstance(raw_map, dict):
        config["paper_failovers"] = {}
        return True
    known = set(config.get("papers", []))
    cleaned = {}
    changed = False
    for pid, entry in raw_map.items():
        if pid not in known:
            changed = True
            continue
        norm = normalize_failover_entry(entry)
        if norm is None:
            changed = True
            continue
        if norm != entry:
            changed = True
        cleaned[pid] = norm
    if changed:
        config["paper_failovers"] = cleaned
    return changed


def account_label(config, account_id):
    if account_id is None:
        return "公开访问"
    account = (config or {}).get("accounts", {}).get(account_id)
    if isinstance(account, dict) and account.get("username"):
        return str(account["username"])
    return "原账号"


def persist_paper_failover(
    directory,
    pid,
    *,
    expected_from_account_id,
    to_account_id,
    reason,
    switched_at=None,
    before_commit_check=None,
    commit_lock=None,
):
    """Atomically switch config.paper_accounts[pid] and record non-sensitive failover metadata.

    Obeys the universal lock order (Level 1: settings.lock -> Level 2: optional SQLite
    BEGIN IMMEDIATE commit_lock) so no concurrent higher fetch_gen or permanent delete can
    commit between validation and os.replace(tmp, settings.enc).
    """
    from .paper_lifecycle import is_archived

    root = Path(directory)
    key_path = root / "settings.key"
    enc_path = root / "settings.enc"
    if not key_path.exists() or not enc_path.exists():
        return None
    ts = time.time() if switched_at is None else float(switched_at)

    def _apply_unlocked():
        if before_commit_check is not None and not before_commit_check():
            return None
        if not enc_path.exists():
            return None
        cipher = Fernet(key_path.read_bytes())
        data = json.loads(cipher.decrypt(enc_path.read_bytes()))
        if not isinstance(data, dict):
            return None
        cfg = data.get("config")
        if not isinstance(cfg, dict):
            return None
        if pid not in cfg.get("papers", []) or is_archived(cfg, pid):
            return None
        assignments = cfg.setdefault("paper_accounts", {})
        if assignments.get(pid) != expected_from_account_id:
            return None
        accounts = cfg.get("accounts", {})
        if to_account_id is not None and to_account_id not in accounts:
            return None
        if expected_from_account_id == to_account_id:
            return None
        entry = normalize_failover_entry({
            "from_account_id": expected_from_account_id,
            "to_account_id": to_account_id,
            "from_label": account_label(cfg, expected_from_account_id),
            "to_label": account_label(cfg, to_account_id),
            "switched_at": ts,
            "reason": str(reason or "authentication"),
        })
        assignments[pid] = to_account_id
        cfg.setdefault("paper_failovers", {})[pid] = entry
        normalize_paper_failovers(cfg)
        atomic_write_bytes(enc_path, cipher.encrypt(json.dumps(data).encode()))
        return entry

    with settings_file_lock(root, exclusive=True):
        if commit_lock is not None:
            with commit_lock() as allowed:
                if not allowed:
                    return None
                return _apply_unlocked()
        return _apply_unlocked()


def save_account(config, username, password, totp_secret=None):
    accounts = config.setdefault("accounts", {})
    account_id = next((key for key, account in accounts.items()
                       if account["username"] == username), None)
    existing = accounts.get(account_id, {}) if account_id is not None else {}
    if account_id is None:
        account_id = secrets.token_urlsafe(12)
    entry = {"username": username, "password": password}
    if totp_secret is None:
        if existing.get("totp_secret"):
            entry["totp_secret"] = existing["totp_secret"]
    elif totp_secret:
        entry["totp_secret"] = totp_secret
    accounts[account_id] = entry
    return account_id


def totp_secret_for_credentials(username, password, directory=None):
    """Look up the optional encrypted TOTP secret for saved credentials without logging it."""
    if not username or not password:
        return None
    target_dir = directory if directory is not None else os.getenv("MONITOR_SETTINGS_DIR")
    if not target_dir:
        return os.getenv("OPENREVIEW_TOTP_SECRET") or None
    try:
        root = Path(target_dir)
        key_path = root / "settings.key"
        enc_path = root / "settings.enc"
        if not key_path.exists() or not enc_path.exists():
            return None
        data, _ = read_settings_payload(root, locked=False)
        config = data.get("config", {})
        for account in config.get("accounts", {}).values():
            if account.get("username") == username and account.get("password") == password:
                return account.get("totp_secret") or None
    except Exception:
        return None
    return None


def migrate_accounts(config):
    """Freeze the old shared account onto existing papers without switching them."""
    before = json.dumps(config, sort_keys=True)
    if "accounts" not in config:
        config["accounts"] = {}
        default_id = None
        if config.get("username") and config.get("password"):
            default_id = save_account(config, config["username"], config["password"])
        config["default_account_id"] = default_id
    assignments = config.setdefault("paper_accounts", {})
    for pid in config.get("papers", []):
        assignments.setdefault(pid, config.get("default_account_id"))
    return before != json.dumps(config, sort_keys=True)


def account_key_for_paper(pid):
    """Return a stable non-secret grouping key for the paper's bound account, or None for public."""
    directory = os.getenv("MONITOR_SETTINGS_DIR")
    if not directory:
        user = os.getenv("OPENREVIEW_USERNAME") or ""
        return f"env:{user}" if user else None
    try:
        data, _ = read_settings_payload(directory, locked=False)
        config = data.get("config", {})
        account_id = config.get("paper_accounts", {}).get(pid)
        return f"account:{account_id}" if account_id else None
    except Exception:
        return None


def credentials_for_paper(pid):
    directory = os.getenv("MONITOR_SETTINGS_DIR")
    if not directory:
        return os.getenv("OPENREVIEW_USERNAME") or None, os.getenv("OPENREVIEW_PASSWORD") or None
    data, _ = read_settings_payload(directory, locked=False)
    config = data.get("config", {})
    assignments = config.get("paper_accounts", {})
    if pid not in assignments:
        raise ValueError("Paper account assignment is missing")
    account_id = assignments[pid]
    if account_id is None:
        return None, None
    account = config.get("accounts", {}).get(account_id)
    if not account or not account.get("username") or not account.get("password"):
        raise ValueError("Saved paper account is unavailable")
    return account["username"], account["password"]
