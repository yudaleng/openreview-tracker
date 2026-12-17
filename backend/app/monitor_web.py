"""Private web console and supervisor for the Feishu monitor worker."""
from collections import deque
from contextlib import asynccontextmanager, closing
import copy
import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse

from cryptography.fernet import Fernet, InvalidToken
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .feishu_worker import (
    activate_paper_lifecycle,
    allocate_fetch_generation,
    clear_pending_channel_sync,
    clear_pending_paper_delete,
    clear_silent_resync,
    compute_channel_hashes,
    connect as connect_state_db,
    finalize_channel_sync_in_tx,
    finalize_paper_delete,
    get_paper_lifecycle_map,
    has_pending_channel_sync,
    hydrate_snapshot_timestamps,
    load_all_snapshots,
    load_snapshot,
    mark_pending_channel_sync,
    mark_pending_paper_delete,
    paper_id,
    pending_silent_resyncs,
    prune_unrouted_outbox,
    read_channel_routing_state,
    read_pending_channel_sync,
    read_transaction,
    set_silent_resync,
    settings_routing_fingerprint,
    sync_channel_routing_state_in_tx,
    tombstone_paper_generation,
)
from .paper_probe import metadata_from_note
from .monitor_accounts import (
    atomic_write_bytes,
    has_managed_directory_artifacts,
    migrate_accounts,
    normalize_failover_entry,
    normalize_paper_failovers,
    read_settings_payload,
    save_account,
    settings_file_lock,
    settings_file_signature,
)
from .account_failover import clear_failover_cooldown
from .paper_details import build_paper_details, summarize_snapshot_scores
from .paper_lifecycle import (
    ACTIVE_LIMIT,
    TOTAL_LIMIT,
    active_papers,
    archived_papers,
    archive_suggestion_for,
    build_snapshot_summary,
    is_archived,
    normalize_paper_states,
    paper_state,
    validate_archive_note,
    validate_outcome,
)
from .paper_progress import load_progress, load_score_schemas
from .rebuttal_export import build_rebuttal_markdown
from .score_history import build_score_trajectories, load_score_history, recent_score_delta_map
from .score_parser import normalize_field_key
from .conference_schedules import manual_config, save_config, merge_events, canonical_venue, LABELS
from .paper_progress import cached
from .check_diagnostics import latest as latest_check_errors
from .milestone_reminders import cancel_paper_reminders, settings as reminder_settings
from .notifiers import (
    CHANNEL_TYPE_LABELS,
    MAX_CHANNELS,
    SUPPORTED_CHANNEL_TYPES,
    NotificationDeliveryError,
    ensure_channels_list,
    fetch_desktop_events,
    get_channels,
    get_enabled_channels,
    make_test_message,
    mask_channel,
    new_channel_id,
    send_channel,
    sync_legacy_feishu_fields,
    sync_legacy_feishu_into_channels,
    validate_and_normalize_channel_config,
)
from .openreview_sessions import POOL, RequestFailure
from .i18n import (
    SUPPORTED_LOCALES,
    get_configured_locale,
    normalize_config_language,
    normalize_locale,
    validate_locale,
)
from .platform_compat import (
    OrphanCleanupResult,
    cleanup_legacy_orphan_workers,
    is_process_alive,
    outbox_dispatch_lock,
    process_start_time,
)
from .runtime_exec import build_subcommand, resolve_static_monitor_dir
from .totp import normalize_totp_secret
from .version import APP_VERSION, check_latest_release, get_github_repo


def atomic_write(path, data):
    atomic_write_bytes(path, data)


class _StoreLock:
    """Reentrant thread lock that refreshes Store from disk on outermost entry if changed."""

    def __init__(self, store):
        self._store = store
        self._rlock = threading.RLock()
        self._local = threading.local()

    def __enter__(self):
        self._rlock.acquire()
        depth = getattr(self._local, "depth", 0)
        self._local.depth = depth + 1
        if depth == 0:
            try:
                self._store.reload_if_changed()
            except Exception:
                self._local.depth = 0
                self._rlock.release()
                raise
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        depth = getattr(self._local, "depth", 1) - 1
        self._local.depth = max(0, depth)
        self._rlock.release()
        return False


class Store:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.key_path = self.directory / "settings.key"
        self.path = self.directory / "settings.enc"
        self._key_bytes: bytes | None = None
        self._cipher: Fernet | None = None
        self._key_loaded_from_disk = False
        # Load existing settings.key if present, but NEVER eagerly create settings.key on disk
        # before the first save() so pre-v0.1.6 managed directories remain unambiguously distinct
        # from brand-new or unmanaged CLI directories.
        try:
            self._load_existing_key()
        except (OSError, ValueError):
            self._key_bytes = None
            self._cipher = None
            self._key_loaded_from_disk = False
        self.lock = _StoreLock(self)
        self._disk_sig = None
        self._loaded_paper_accounts = {}
        self._loaded_paper_failovers = {}
        self.data = {}
        try:
            if self.path.exists():
                if not self._key_loaded_from_disk:
                    self._load_existing_key()
                loaded, sig = read_settings_payload(
                    self.directory,
                    cipher=(self._cipher if self._key_loaded_from_disk else None),
                    locked=True,
                    strict=True,
                )
                if sig is not None and isinstance(loaded, dict):
                    self.data = loaded
                    self._disk_sig = sig
                    self._snapshot_worker_fields()
        except (OSError, ValueError, InvalidToken):
            # Temporarily unreadable/corrupt/non-dict settings.enc or settings.key (including stat() EIO/EACCES):
            # leave self.data={} and _disk_sig=None so startup does not crash or cache a bad signature
            # and later file restoration hot-reloads cleanly.
            self.data = {}
            self._disk_sig = None
        if isinstance(self.data.get("config"), dict):
            changed = migrate_accounts(self.data["config"])
            if normalize_paper_states(self.data["config"]):
                changed = True
            if normalize_paper_failovers(self.data["config"]):
                changed = True
            if normalize_config_language(self.data["config"]):
                changed = True
            if changed:
                self.save()

    def _load_existing_key(self) -> bool:
        """Load settings.key from disk if it already exists; returns True if loaded."""
        try:
            self.key_path.stat()
        except FileNotFoundError:
            return False
        key_bytes = self.key_path.read_bytes()
        self._cipher = Fernet(key_bytes)
        self._key_bytes = key_bytes
        self._key_loaded_from_disk = True
        return True

    @property
    def cipher(self) -> Fernet:
        if not self._key_loaded_from_disk:
            try:
                self._load_existing_key()
            except (OSError, ValueError):
                pass
        if self._cipher is None:
            self._key_bytes = Fernet.generate_key()
            self._cipher = Fernet(self._key_bytes)
        return self._cipher

    def _read_cipher_or_none(self) -> Fernet | None:
        if not self._key_loaded_from_disk:
            try:
                self._load_existing_key()
            except (OSError, ValueError):
                return None
        return self._cipher if self._key_loaded_from_disk else None

    def _snapshot_worker_fields(self):
        cfg = self.data.get("config") if isinstance(self.data, dict) else None
        if not isinstance(cfg, dict):
            self._loaded_paper_accounts = {}
            self._loaded_paper_failovers = {}
            return
        self._loaded_paper_accounts = dict(cfg.get("paper_accounts", {}))
        self._loaded_paper_failovers = {
            pid: dict(entry)
            for pid, entry in cfg.get("paper_failovers", {}).items()
            if isinstance(entry, dict)
        }

    def reload_unlocked(self):
        """Hot-reload settings.enc when caller already holds settings_file_lock."""
        live_sig = settings_file_signature(self.path)
        if live_sig is None or live_sig == self._disk_sig:
            return False
        try:
            data, sig = read_settings_payload(
                self.directory, cipher=self._read_cipher_or_none(), locked=False, strict=True
            )
        except Exception:
            return False
        if sig is None or not isinstance(data, dict):
            return False
        self.data = data
        self._disk_sig = sig
        self._snapshot_worker_fields()
        return True

    def reload_if_changed(self):
        """Hot-reload settings.enc when another process (e.g. feishu_worker) replaced it."""
        current_sig = settings_file_signature(self.path)
        if current_sig == self._disk_sig:
            return False
        if current_sig is None:
            return False
        with settings_file_lock(self.directory, exclusive=False):
            return self.reload_unlocked()

    def _merge_external_worker_updates(self, disk_data):
        """Preserve concurrent worker account-failover updates for untouched papers."""
        mem_cfg = self.data.get("config")
        disk_cfg = disk_data.get("config") if isinstance(disk_data, dict) else None
        if not isinstance(mem_cfg, dict) or not isinstance(disk_cfg, dict):
            return
        mem_accounts = mem_cfg.get("accounts") or {}
        mem_assignments = mem_cfg.setdefault("paper_accounts", {})
        disk_assignments = disk_cfg.get("paper_accounts") or {}
        mem_failovers = mem_cfg.get("paper_failovers")
        disk_failovers = disk_cfg.get("paper_failovers") or {}

        for pid in mem_cfg.get("papers", []):
            if pid in disk_assignments:
                mem_acct = mem_assignments.get(pid)
                base_acct = self._loaded_paper_accounts.get(pid)
                disk_acct = disk_assignments.get(pid)
                if (
                    mem_acct == base_acct
                    and disk_acct != base_acct
                    and (disk_acct is None or disk_acct in mem_accounts)
                ):
                    mem_assignments[pid] = disk_acct

            disk_fo = normalize_failover_entry(disk_failovers.get(pid))
            if disk_fo is None:
                continue
            mem_fo = mem_failovers.get(pid) if isinstance(mem_failovers, dict) else None
            base_fo = self._loaded_paper_failovers.get(pid)
            if (
                mem_fo == base_fo
                and disk_fo != base_fo
                and mem_assignments.get(pid) == disk_fo["to_account_id"]
            ):
                mem_cfg.setdefault("paper_failovers", {})[pid] = disk_fo

    def save_unlocked(self):
        """Atomically persist settings.enc when caller already holds settings_file_lock(exclusive=True)."""
        # Persist settings.key (0o600) lazily on first save; if settings.key already exists on disk,
        # load it instead of ever overwriting an existing encryption key!
        try:
            self.key_path.stat()
            if not self._key_loaded_from_disk:
                self._load_existing_key()
        except FileNotFoundError:
            if self._key_bytes is None:
                self._key_bytes = Fernet.generate_key()
                self._cipher = Fernet(self._key_bytes)
            atomic_write(self.key_path, self._key_bytes)
            self._key_loaded_from_disk = True
        current_sig = settings_file_signature(self.path)
        if current_sig is not None and current_sig != self._disk_sig:
            try:
                disk_data, _ = read_settings_payload(self.directory, cipher=self.cipher, locked=False)
                self._merge_external_worker_updates(disk_data)
            except Exception:
                pass
        if "config" in self.data:
            migrate_accounts(self.data["config"])
            normalize_paper_states(self.data["config"])
            normalize_paper_failovers(self.data["config"])
            normalize_config_language(self.data["config"])
        atomic_write(self.path, self.cipher.encrypt(json.dumps(self.data).encode()))
        self._disk_sig = settings_file_signature(self.path)
        self._snapshot_worker_fields()

    def save(self):
        with settings_file_lock(self.directory, exclusive=True):
            self.save_unlocked()

    def environment(self):
        cfg = self.data.get("config", {})
        env = os.environ.copy()
        env.update({
            "PAPER_IDS": ",".join(active_papers(cfg)),
            "POLL_INTERVAL_SECONDS": str(cfg.get("interval", 300)),
            "FEISHU_WEBHOOK_URL": cfg.get("webhook", "") if cfg.get("feishu_enabled", True) else "",
            "FEISHU_SECRET": cfg.get("feishu_secret", ""),
            "OPENREVIEW_USERNAME": "",
            "OPENREVIEW_PASSWORD": "",
            "OPENREVIEW_TOTP_SECRET": "",
            "MONITOR_SETTINGS_DIR": str(self.directory),
            "MONITOR_LANGUAGE": get_configured_locale(cfg),
            "STATE_DB": str(self.directory / "monitor.sqlite3"),
            "PYTHONUNBUFFERED": "1",
        })
        return env


_ORIGINAL_SUBPROCESS_RUN = subprocess.run
_ACTIVE_SUBPROCESSES_LOCK = threading.Lock()
_ACTIVE_SUBPROCESSES: set[subprocess.Popen] = set()


def _run_tracked_subprocess(cmd, *, env, timeout: float, text: bool = True) -> subprocess.CompletedProcess:
    """Run a short-lived child subprocess while tracking its Popen handle for immediate shutdown cleanup."""
    if subprocess.run is not _ORIGINAL_SUBPROCESS_RUN:
        # Preserve unit tests that patch app.monitor_web.subprocess.run directly.
        return subprocess.run(cmd, env=env, capture_output=True, text=text, timeout=timeout)
    proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
    )
    with _ACTIVE_SUBPROCESSES_LOCK:
        _ACTIVE_SUBPROCESSES.add(proc)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
    finally:
        with _ACTIVE_SUBPROCESSES_LOCK:
            _ACTIVE_SUBPROCESSES.discard(proc)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass


def terminate_active_subprocesses(*, grace: float = 1.5) -> int:
    """Terminate and reap all tracked short-lived child subprocesses (check-paper, probes, test sends)."""
    with _ACTIVE_SUBPROCESSES_LOCK:
        procs = [p for p in _ACTIVE_SUBPROCESSES if p.poll() is None]
    if not procs:
        return 0
    for proc in procs:
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + max(0.05, float(grace))
    while time.monotonic() < deadline:
        if all(proc.poll() is not None for proc in procs):
            break
        time.sleep(0.05)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
    return len(procs)


def reconcile_pending_deletes_unlocked(store: Store) -> dict[str, list[str]]:
    """Recover any crash-interrupted 2-phase permanent delete while caller holds settings_file_lock(exclusive=True).

    - If paper is STILL in settings.enc (crashed before os.replace): clear pending delete intent (0 history lost).
    - If paper is ABSENT from settings.enc (crashed after os.replace): finalize purge + active=0 + tombstone (0 zombies).
    - Also ensures every currently monitored paper has an active=1 paper_sync_meta row.
    """
    store.reload_unlocked()
    summary: dict[str, list[str]] = {"rolled_back": [], "rolled_forward": []}
    dbfile = store.directory / "monitor.sqlite3"
    if not dbfile.exists():
        return summary
    monitored = set(store.data.get("config", {}).get("papers", []))
    with closing(connect_state_db(str(dbfile))) as db:
        try:
            rows = db.execute("SELECT paper, purge_snapshot FROM pending_paper_deletes").fetchall()
        except sqlite3.OperationalError:
            rows = []
        if rows:
            try:
                disk_data, disk_sig = read_settings_payload(
                    store.directory, cipher=store._read_cipher_or_none(), locked=False, strict=True
                )
            except Exception:
                return summary
            if disk_sig is None or not isinstance(disk_data, dict):
                return summary
            if "config" in disk_data and not isinstance(disk_data["config"], dict):
                return summary
            raw_cfg = disk_data.get("config")
            store.data = disk_data
            store._disk_sig = disk_sig
            store._snapshot_worker_fields()
            monitored = set((raw_cfg if isinstance(raw_cfg, dict) else {}).get("papers", []))
        for pid, purge_flag in rows:
            if pid in monitored:
                clear_pending_paper_delete(db, pid)
                summary["rolled_back"].append(pid)
            else:
                # Level 1 (settings.lock) -> Level 2 (outbox_dispatch_lock) -> Level 3 (SQLite Tx2)
                with outbox_dispatch_lock(dbfile):
                    finalize_paper_delete(db, pid, purge_snapshot=bool(purge_flag))
                summary["rolled_forward"].append(pid)
        for pid in sorted(monitored):
            activate_paper_lifecycle(db, pid)
    return summary


def reconcile_pending_channel_sync_unlocked(store: Store) -> str:
    """Reconcile any crash/commit-interrupted 2-phase channel publish while caller holds settings.lock (Level 1).

    Strict decision:
    - Missing (sig is None), unreadable, undecryptable, or non-dict settings.enc -> 'deferred_unreadable' (KEEP pending!)
    - Verified disk config matching target_fingerprint -> 'rolled_forward' (Tx2 + clear pending)
    - Verified disk config matching previous_fingerprint (or empty legacy previous_fingerprint) -> 'rolled_back' (clear pending)
    - Verified disk config differing from both previous and target -> 'rolled_forward' (sync SQLite to live disk config)
    Returns 'none', 'rolled_forward', 'rolled_back', or 'deferred_unreadable'.
    """
    dbfile = store.directory / "monitor.sqlite3"
    if not dbfile.exists():
        store.reload_unlocked()
        return "none"
    with closing(connect_state_db(str(dbfile))) as probe_db:
        if not has_pending_channel_sync(probe_db):
            store.reload_unlocked()
            return "none"
    try:
        disk_data, disk_sig = read_settings_payload(
            store.directory, cipher=store._read_cipher_or_none(), locked=False, strict=True
        )
    except Exception:
        return "deferred_unreadable"
    if disk_sig is None or not isinstance(disk_data, dict):
        return "deferred_unreadable"
    if "config" in disk_data and not isinstance(disk_data["config"], dict):
        return "deferred_unreadable"
    raw_cfg = disk_data.get("config")
    store.data = disk_data
    store._disk_sig = disk_sig
    store._snapshot_worker_fields()
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    disk_fp = settings_routing_fingerprint(cfg)
    disk_enabled = [ch["id"] for ch in get_enabled_channels(cfg) if ch.get("id")]
    disk_hashes = compute_channel_hashes(cfg)
    with outbox_dispatch_lock(dbfile):
        with closing(connect_state_db(str(dbfile))) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                pending = read_pending_channel_sync(db)
                if pending is None:
                    db.commit()
                    return "none"
                if disk_fp == pending["target_fingerprint"]:
                    finalize_channel_sync_in_tx(
                        db,
                        enabled_channel_ids=disk_enabled,
                        channel_hashes=disk_hashes,
                        synced_fingerprint=disk_fp,
                        settings_dir_managed=True,
                        old_enabled_ids=pending["old_enabled_ids"],
                        prune_removed_ids=set(pending["removed_ids"]),
                    )
                    db.commit()
                    return "rolled_forward"
                prev_fp = pending.get("previous_fingerprint", "")
                if not prev_fp or disk_fp == prev_fp:
                    db.execute("DELETE FROM pending_channel_sync WHERE id = 1")
                    db.commit()
                    return "rolled_back"
                # Verified live settings.enc has a newer valid config differing from both previous and target:
                # safely sync SQLite routing state to live disk config so routing never deadlocks.
                finalize_channel_sync_in_tx(
                    db,
                    enabled_channel_ids=disk_enabled,
                    channel_hashes=disk_hashes,
                    synced_fingerprint=disk_fp,
                    settings_dir_managed=True,
                    old_enabled_ids=pending["old_enabled_ids"],
                    prune_removed_ids=set(pending["removed_ids"]),
                )
                db.commit()
                return "rolled_forward"
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise


def reconcile_channel_routing_state(store: Store) -> str:
    """Acquire Level 1 settings.lock and reconcile any interrupted 2-phase channel publish."""
    with settings_file_lock(store.directory, exclusive=True):
        return reconcile_pending_channel_sync_unlocked(store)


def sync_channel_routing_state_from_store(store: Store) -> str:
    """Initialize/sync SQLite channel_routing_state with current settings under strict 1 -> 2 -> 3 lock order.

    Strictly verifies settings.enc before mutating SQLite channel_routing_state:
    - Unreadable, undecryptable, unparseable, or non-dict settings.enc -> 'deferred_unreadable'
      (preserves any previously verified SQLite routing state completely intact).
    - Missing settings.enc (sig is None):
        * If SQLite ALREADY has a synced managed routing state (channel_config_gen > 0, non-empty
          synced_fingerprint, non-empty enabled_channel_ids, or pending_channel_sync) -> 'deferred_unreadable'.
        * If SQLite has NO prior synced managed state -> initializes first-run managed state with [] ('synced').
    - Verified readable settings.enc (sig is not None and valid dict, including valid 0-channel config) ->
      syncs Store memory and SQLite channel_routing_state normally ('synced').
    """
    dbfile = store.directory / "monitor.sqlite3"
    with settings_file_lock(store.directory, exclusive=True):
        if reconcile_pending_channel_sync_unlocked(store) == "deferred_unreadable":
            return "deferred_unreadable"
        try:
            disk_data, disk_sig = read_settings_payload(
                store.directory, cipher=store._read_cipher_or_none(), locked=False, strict=True
            )
        except Exception:
            # Unreadable, undecryptable, unparseable, or non-dict settings.enc: NEVER wipe verified SQLite routing!
            return "deferred_unreadable"

        if disk_sig is None:
            # Missing settings.enc: if prior managed artifacts (settings.key / openreview-sessions.enc)
            # or prior verified SQLite routing state exist, preserve directory state and defer cleanly!
            if _has_prior_managed_state(store.directory):
                return "deferred_unreadable"
            with outbox_dispatch_lock(dbfile):
                with closing(connect_state_db(str(dbfile))) as db:
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        if _has_prior_managed_state(store.directory):
                            db.commit()
                            return "deferred_unreadable"
                        # Brand-new unconfigured directory (no settings.enc yet): record an unconfigured
                        # managed placeholder with channel_config_gen=0 and synced_fingerprint='' so
                        # first-run /api/setup and desktop auto-init can distinguish it from a previously
                        # configured directory whose settings.enc is temporarily missing!
                        db.execute(
                            """INSERT OR IGNORE INTO channel_routing_state(
                                   id, channel_config_gen, enabled_channel_ids_json, settings_dir_managed,
                                   updated_at, channel_hashes_json, synced_fingerprint
                               ) VALUES (1, 0, '[]', 1, ?, '{}', '')""",
                            (time.time(),),
                        )
                        db.commit()
                        return "synced"
                    except Exception:
                        if db.in_transaction:
                            db.rollback()
                        raise

        if not isinstance(disk_data, dict):
            return "deferred_unreadable"
        if "config" in disk_data and not isinstance(disk_data["config"], dict):
            return "deferred_unreadable"
        raw_cfg = disk_data.get("config")

        store.data = disk_data
        store._disk_sig = disk_sig
        store._snapshot_worker_fields()
        cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
        enabled_ids = [ch["id"] for ch in get_enabled_channels(cfg) if ch.get("id")]
        channel_hashes = compute_channel_hashes(cfg)
        current_fp = settings_routing_fingerprint(cfg)
        # Fast steady-state path: if DB already exists, routing state + hashes + fingerprint match,
        # and no unrouted rows need startup pruning, avoid blocking lifespan on outbox_dispatch_lock.
        if dbfile.exists():
            try:
                with closing(connect_state_db(str(dbfile))) as db:
                    cur_state = read_channel_routing_state(db)
                    if (
                        cur_state is not None
                        and not has_pending_channel_sync(db)
                        and cur_state["settings_dir_managed"]
                        and cur_state["enabled_channel_ids"] == enabled_ids
                        and cur_state.get("channel_hashes", {}) == channel_hashes
                        and cur_state.get("synced_fingerprint", "") == current_fp
                    ):
                        if enabled_ids:
                            return "synced"
                        unrouted_count = db.execute(
                            "SELECT count(*) FROM outbox WHERE channel_id='' AND COALESCE(routing_source, '') != 'legacy_env_cli'"
                        ).fetchone()[0]
                        if unrouted_count == 0:
                            return "synced"
            except sqlite3.Error:
                pass
        with outbox_dispatch_lock(dbfile):
            with closing(connect_state_db(str(dbfile))) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    sync_channel_routing_state_in_tx(
                        db,
                        enabled_channel_ids=enabled_ids,
                        channel_hashes=channel_hashes,
                        synced_fingerprint=current_fp,
                        settings_dir_managed=True,
                        old_enabled_ids=None,
                    )
                    db.commit()
                    return "synced"
                except Exception:
                    if db.in_transaction:
                        db.rollback()
                    raise


def commit_channel_config_change(store: Store, mutate_fn, *, deleted_channel_ids: set[str] | None = None):
    """2-phase crash- & commit-failure-recoverable channel publish protocol.

    Enforces universal lock hierarchy:
      Level 1: settings.lock (exclusive)
      Level 2: outbox_dispatch.lock (exclusive)
      Level 3: SQLite BEGIN IMMEDIATE
    Phase 1 (Tx1): persist pending_channel_sync intent BEFORE os.replace(settings.enc).
    Commit point: store.save_unlocked() (atomic os.replace of settings.enc).
      - On os.replace failure: compensating Tx removes pending_channel_sync and restores store.data.
    Phase 2 (Tx2): bump channel_config_gen, persist enabled_channel_ids & channel_hashes,
      prune stale/removed outbox rows, and delete pending_channel_sync.
      - On Tx2 / db.commit() failure: keep pending_channel_sync (pausing deliver() until reconciled),
        reload store from disk so memory matches settings.enc (no split-brain _disk_sig), and raise!
    """
    dbfile = store.directory / "monitor.sqlite3"
    with settings_file_lock(store.directory, exclusive=True):
        if reconcile_pending_channel_sync_unlocked(store) == "deferred_unreadable":
            raise RuntimeError("Settings file unavailable while reconciling pending channel sync")
        original_data = copy.deepcopy(store.data)
        old_cfg = original_data.get("config", {})
        old_enabled_ids = [ch["id"] for ch in get_enabled_channels(old_cfg) if ch.get("id")]
        previous_fp = settings_routing_fingerprint(old_cfg)
        saved_to_disk = False
        try:
            result = mutate_fn(store.data)
            new_cfg = store.data.get("config", {})
            new_enabled_ids = [ch["id"] for ch in get_enabled_channels(new_cfg) if ch.get("id")]
            new_hashes = compute_channel_hashes(new_cfg)
            target_fp = settings_routing_fingerprint(new_cfg)
            with outbox_dispatch_lock(dbfile):
                with closing(connect_state_db(str(dbfile))) as db:
                    # Phase 1 (Tx1): durable pending_channel_sync intent BEFORE os.replace.
                    mark_pending_channel_sync(
                        db,
                        target_fingerprint=target_fp,
                        previous_fingerprint=previous_fp,
                        old_enabled_ids=old_enabled_ids,
                        new_enabled_ids=new_enabled_ids,
                        new_channel_hashes=new_hashes,
                        removed_ids=deleted_channel_ids,
                    )
                    # Atomic file replace (commit point).
                    try:
                        store.save_unlocked()
                        saved_to_disk = True
                    except Exception:
                        clear_pending_channel_sync(db)
                        raise
                    # Phase 2 (Tx2): sync routing state + hashes + prune outbox + clear pending intent.
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        finalize_channel_sync_in_tx(
                            db,
                            enabled_channel_ids=new_enabled_ids,
                            channel_hashes=new_hashes,
                            synced_fingerprint=target_fp,
                            settings_dir_managed=True,
                            old_enabled_ids=old_enabled_ids,
                            prune_removed_ids=deleted_channel_ids,
                        )
                        db.commit()
                    except Exception:
                        if db.in_transaction:
                            db.rollback()
                        raise
            return result
        except Exception:
            if saved_to_disk:
                # settings.enc is already committed on disk and pending_channel_sync remains in SQLite
                # for automatic roll-forward reconciliation: sync memory with disk instead of splitting.
                store._disk_sig = None
                try:
                    store.reload_unlocked()
                except Exception:
                    pass
            else:
                store.data = original_data
                store._disk_sig = settings_file_signature(store.path)
            raise


def reconcile_pending_deletes(store: Store) -> dict[str, list[str]]:
    """Acquire Level 1 settings.lock and reconcile any crash-interrupted delete intent."""
    with settings_file_lock(store.directory, exclusive=True):
        return reconcile_pending_deletes_unlocked(store)


class Supervisor:
    def __init__(self, store, *, defer_start_seconds: float = 0.0):
        self.store = store
        self.process = None
        self._capture_thread: threading.Thread | None = None
        self.logs = deque(maxlen=150)
        self.log_lock = threading.Lock()
        self.halt = threading.Event()
        self._defer_start_seconds = max(0.0, float(defer_start_seconds))
        self._deferred_for_legacy_orphan = False
        self._pending_orphan_survivors: dict[int, str | None] = {}
        self.thread = threading.Thread(target=self.watch, daemon=True)

    def record(self, message):
        with self.log_lock:
            self.logs.append(message)

    def capture(self, process):
        stdout = process.stdout
        if stdout is None:
            return
        try:
            for line in stdout:
                self.record(line.rstrip()[:1000])
        except (OSError, ValueError):
            pass
        finally:
            close_fn = getattr(stdout, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except OSError:
                    pass

    def start(self):
        state_db_path = (self.store.directory / "monitor.sqlite3").resolve()
        if is_desktop_mode() and getattr(sys, "frozen", False):
            cleanup = cleanup_legacy_orphan_workers(
                target_data_dir=self.store.directory,
                target_state_db=state_db_path,
                exclude_pids=(self.process.pid,) if self.process and self.process.pid else (),
                expected_exe=sys.executable,
                known_survivors=dict(self._pending_orphan_survivors),
            )
            if isinstance(cleanup, OrphanCleanupResult):
                reaped = list(cleanup.terminated_pids)
                survivors = list(cleanup.still_alive_pids)
                survivor_tokens = dict(cleanup.still_alive_tokens)
                proven_other_db = dict(cleanup.proven_other_db_pids)
                scan_incomplete = bool(cleanup.scan_incomplete)
                scan_error = cleanup.scan_error
            else:
                reaped = list(cleanup or ())
                survivors = []
                survivor_tokens = {}
                proven_other_db = {}
                scan_incomplete = False
                scan_error = None

            for pid in reaped:
                self._pending_orphan_survivors.pop(pid, None)
            for pid in proven_other_db:
                # Explicitly proven to belong to another SQLite DB -> immediately unblock!
                self._pending_orphan_survivors.pop(pid, None)
            for pid in survivors:
                token = survivor_tokens.get(pid)
                if token is None:
                    token = self._pending_orphan_survivors.get(pid)
                self._pending_orphan_survivors[pid] = token

            # Cross-round safety net: even if a scan returned empty/timed out, keep blocking for
            # any previously confirmed same-DB survivor that is still alive with the same identity.
            for prev_pid, prev_token in list(self._pending_orphan_survivors.items()):
                if prev_pid in survivors:
                    continue
                if is_process_alive(prev_pid, expected_start_time=prev_token):
                    survivors.append(prev_pid)
                else:
                    self._pending_orphan_survivors.pop(prev_pid, None)

            if reaped:
                self.record(f"已清理 {len(reaped)} 个历史遗留后台监控进程。")
            if survivors or scan_incomplete:
                self._deferred_for_legacy_orphan = True
                if survivors:
                    pids_text = ", ".join(str(p) for p in sorted(set(survivors)))
                    self.record(
                        f"检测到 {len(set(survivors))} 个同库历史监控进程尚未退出（PID: {pids_text}），"
                        "已推迟启动新监控进程，将在下一轮检查中继续确认退出。"
                    )
                if scan_incomplete:
                    detail = f"（{scan_error}）" if scan_error else ""
                    self.record(
                        f"历史监控进程扫描未完成{detail}，已推迟启动新监控进程，将在下一轮检查中重试。"
                    )
                return False
        self._deferred_for_legacy_orphan = False
        reconcile_pending_deletes(self.store)
        env = self.store.environment()
        active_pids = active_papers(self.store.data.get("config", {}))
        if active_pids:
            try:
                with closing(connect_state_db(str(state_db_path))) as db:
                    lifecycle_map = get_paper_lifecycle_map(db, active_pids)
                env["PAPER_LIFECYCLE_MAP"] = json.dumps(lifecycle_map, separators=(",", ":"))
            except Exception:
                pass
        env["MONITOR_PARENT_PID"] = str(os.getpid())
        parent_start = process_start_time(os.getpid())
        if parent_start:
            env["MONITOR_PARENT_START_TIME"] = parent_start
        self.process = subprocess.Popen(
            build_subcommand("worker", "app.feishu_worker", "--state-db", str(state_db_path)), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self._capture_thread = threading.Thread(target=self.capture, args=(self.process,), daemon=True)
        self._capture_thread.start()
        self.record("监控进程已启动；正在读取 OpenReview。")
        return True

    def stop_process(self, *, grace: float = 5.0):
        proc = self.process
        cap = self._capture_thread
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=max(0.1, float(grace)))
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
            except OSError:
                pass
        if cap is not None and cap.is_alive():
            cap.join(timeout=1.0)
        if proc is not None and proc.stdout is not None:
            close_fn = getattr(proc.stdout, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except OSError:
                    pass
        self.process = None
        self._capture_thread = None

    def restart(self):
        # Caller holds store.lock, serializing save/restart/watch operations.
        self.stop_process()
        if self.store.data.get("enabled") and active_papers(self.store.data.get("config", {})):
            self.start()

    def watch(self):
        if self._defer_start_seconds > 0:
            if self.halt.wait(self._defer_start_seconds):
                return
            with self.store.lock:
                if (
                    self.store.data.get("enabled")
                    and active_papers(self.store.data.get("config", {}))
                    and (self.process is None or self.process.poll() is not None)
                ):
                    self.start()
        while not self.halt.wait(5):
            with self.store.lock:
                if (self.store.data.get("enabled") and active_papers(self.store.data.get("config", {}))
                        and (self.process is None or self.process.poll() is not None)):
                    if self._deferred_for_legacy_orphan:
                        self.record("正在复查历史遗留监控进程是否已退出…")
                    else:
                        self.record("监控进程退出，正在自动恢复。")
                    self.start()

    def close(self):
        self.halt.set()
        terminate_active_subprocesses(grace=1.5)
        self.thread.join(timeout=6)
        with self.store.lock:
            self.stop_process()
        terminate_active_subprocesses(grace=0.5)


class PasswordInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=8, max_length=200)


class DesktopBootstrapInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(default="", max_length=256)


class MonitorSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    papers: list[str] = Field(max_length=50)
    interval: int = Field(default=300, ge=60, le=86400)
    webhook: str = Field(default="", max_length=500)
    feishu_secret: str = Field(default="", max_length=500)
    username: str = Field(default="", max_length=255)
    password: str = Field(default="", max_length=500)
    clear_credentials: bool = False
    clear_feishu_secret: bool = False
    language: str | None = Field(default=None, max_length=32)

    @field_validator("language")
    @classmethod
    def check_language(cls, value):
        if value is None or not str(value).strip():
            return None
        return validate_locale(value)


class ProbeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=1, max_length=1000)
    use_saved_account: bool = True
    account_id: str | None = Field(default=None, max_length=100)
    username: str = Field(default="", max_length=255)
    password: str = Field(default="", max_length=500)
    totp_secret: str = Field(default="", max_length=500)


class AddMonitorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    preview_token: str = Field(min_length=1, max_length=100)


class NotificationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    webhook: str = Field(default="", max_length=500)
    feishu_secret: str = Field(default="", max_length=500)
    clear_feishu_secret: bool = False


class NotificationChannelCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: str = Field(min_length=1, max_length=32)
    name: str = Field(default="", max_length=80)
    enabled: bool = True
    config: dict = Field(default_factory=dict)


class NotificationChannelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, max_length=80)
    enabled: bool | None = None
    config: dict = Field(default_factory=dict)
    clear_secrets: list[str] = Field(default_factory=list, max_length=10)


class ReminderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = True
    lead_minutes: list[int] = Field(default_factory=lambda: [1440, 60], min_length=1, max_length=8)
    date_only_time: str = Field(default="09:00", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")

    @field_validator("lead_minutes", mode="before")
    @classmethod
    def valid_leads(cls, value):
        if not isinstance(value, list) or any(type(v) is not int or not 1 <= v <= 43200 for v in value):
            raise ValueError("提醒提前时间须为 1～43200 分钟的整数")
        return sorted(set(value), reverse=True)


class RuntimeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval: int | None = Field(default=None, ge=60, le=86400)
    language: str | None = Field(default=None, max_length=32)

    @field_validator("language")
    @classmethod
    def check_language(cls, value):
        if value is None or not str(value).strip():
            return None
        return validate_locale(value)


class SettingsPatchInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: str | None = Field(default=None, max_length=32)
    interval: int | None = Field(default=None, ge=60, le=86400)

    @field_validator("language")
    @classmethod
    def check_language(cls, value):
        if value is None or not str(value).strip():
            return None
        return validate_locale(value)


class AccountInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=255)
    password: str = Field(default="", max_length=500)
    totp_secret: str | None = Field(default=None, max_length=500)
    clear_totp: bool = False


class AccountAuthInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    action: str = Field(pattern='^(start|status|email|verify|cancel)$')
    challenge_id: str = Field(default='', max_length=100)
    method: str = Field(default='', max_length=20)
    code: str = Field(default='', max_length=20)


class AccountAssignmentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(min_length=1, max_length=100)


class ScheduleVenueInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    venue_id: str = Field(min_length=1, max_length=500)


class ScheduleEventInput(BaseModel):
    key: str = Field(min_length=1, max_length=100)
    label: str = Field(default='', max_length=100)
    date: str = Field(min_length=10, max_length=10)
    time: str = Field(default='', max_length=5)
    timezone: str | None = Field(default=None, max_length=60)
    source_url: str = Field(default='', max_length=1500)
    announcement: bool = False


class ScheduleSaveInput(ScheduleVenueInput):
    revision: int = Field(ge=0)
    source_url: str = Field(default='', max_length=1500)
    events: list[ScheduleEventInput] = Field(default_factory=list, max_length=50)
    hidden_keys: list[str] = Field(default_factory=list, max_length=100)


class VenueScorePrefsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    primary_field: str | None = Field(default=None, max_length=120)
    hidden_fields: list[str] = Field(default_factory=list, max_length=50)


class VenueScorePrefsInput(VenueScorePrefsBody):
    venue_id: str = Field(min_length=1, max_length=500)


class ArchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: str | None = Field(default=None, max_length=32)
    note: str = Field(default="", max_length=500)

    @field_validator("outcome")
    @classmethod
    def check_outcome(cls, value):
        return validate_outcome(value)

    @field_validator("note")
    @classmethod
    def check_note(cls, value):
        return validate_archive_note(value)


class ArchiveMetaInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: str | None = Field(default=None, max_length=32)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("outcome")
    @classmethod
    def check_outcome(cls, value):
        return validate_outcome(value)

    @field_validator("note")
    @classmethod
    def check_note(cls, value):
        return None if value is None else validate_archive_note(value)


class UnarchiveInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str | None = Field(default=None, max_length=100)
    silent_resync: bool = True
    verify_access: bool = False


class RemoveMonitorInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    purge_snapshot: bool = False


class SingleCheckInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    silent: bool = False


def sync_default_account(config):
    accounts = config.get("accounts", {})
    if config.get("default_account_id") not in accounts:
        config["default_account_id"] = next(iter(accounts), None)
    default = accounts.get(config["default_account_id"], {})
    config["username"] = default.get("username", "")
    config["password"] = default.get("password", "")


LOGIN_ATTEMPT_WINDOW = 300
LOGIN_ATTEMPT_LIMIT = 5
LOGIN_ATTEMPT_MAX_BUCKETS = 10_000
_HASHED_ASSET_RE = re.compile(r".+-[A-Za-z0-9_-]{8,}\.(?:js|css|woff2?|ttf|svg|png|webp|ico)$")


def is_desktop_mode() -> bool:
    mode = os.getenv("MONITOR_DESKTOP_MODE", "").strip().lower()
    token = os.getenv("MONITOR_DESKTOP_TOKEN", "").strip()
    return mode in {"1", "true", "yes"} and bool(token)


def _valid_desktop_token(candidate: str | None) -> bool:
    expected = os.getenv("MONITOR_DESKTOP_TOKEN", "").strip()
    if not is_desktop_mode() or not expected or not candidate:
        return False
    return hmac.compare_digest(candidate.strip(), expected)


def _has_prior_managed_state(directory: Path) -> bool:
    """Return True if `directory` already has prior managed Web/Desktop artifacts or SQLite routing state.

    Returns True (fail-closed) when ANY of:
    - Managed encryption/session artifacts exist on disk (`settings.key` or `openreview-sessions.enc`,
      or stat'ing them raises a non-ENOENT OSError such as EIO/EACCES) — catches pre-v0.1.6 managed
      Web/Desktop installations that lack a v0.1.6 channel_routing_state table!
    - SQLite has prior managed routing/sync records (pending_channel_sync, channel_routing_state with
      synced_fingerprint != '' / channel_config_gen > 0 / non-empty enabled_channel_ids, or named
      managed channel outbox rows).
    Returns False for brand-new empty directories AND unmanaged CLI directories (which have snapshots,
    paper_sync_meta, and legacy_env_cli outbox rows, but NEVER settings.key / openreview-sessions.enc).
    """
    root = Path(directory)
    if has_managed_directory_artifacts(root):
        return True
    dbfile = root / "monitor.sqlite3"
    try:
        db_exists = dbfile.exists()
    except OSError:
        return True
    if not db_exists:
        return False
    try:
        with closing(connect_state_db(str(dbfile))) as db:
            if has_pending_channel_sync(db):
                return True
            cur_state = read_channel_routing_state(db)
            if cur_state is not None and (
                cur_state["channel_config_gen"] > 0
                or bool(cur_state.get("synced_fingerprint", ""))
                or bool(cur_state["enabled_channel_ids"])
            ):
                return True
            try:
                if db.execute("SELECT 1 FROM outbox WHERE channel_id != '' LIMIT 1").fetchone() is not None:
                    return True
            except sqlite3.OperationalError:
                pass
    except sqlite3.Error:
        return True
    return False


def _sqlite_routing_needs_sync(directory: Path) -> bool:
    """Return True if SQLite channel_routing_state is absent or lacks a synced_fingerprint (with no pending sync)."""
    dbfile = Path(directory) / "monitor.sqlite3"
    if not dbfile.exists():
        return True
    try:
        with closing(connect_state_db(str(dbfile))) as db:
            if has_pending_channel_sync(db):
                return False
            cur_state = read_channel_routing_state(db)
            return (
                cur_state is None
                or not cur_state["settings_dir_managed"]
                or not cur_state.get("synced_fingerprint", "")
            )
    except sqlite3.Error:
        return False


def _strict_verify_settings_unlocked(store: Store) -> tuple[dict | None, tuple | None]:
    """Strictly read and verify settings.enc while caller holds settings_file_lock.

    - Valid readable settings.enc -> updates store.data / store._disk_sig and returns (data, sig).
    - Genuinely absent settings.enc (ENOENT) with NO prior managed artifacts/SQLite state -> returns (None, None).
    - ANY read/decrypt/JSON/non-dict error (incl. EIO/EACCES and explicit config: null) OR temporarily
      missing settings.enc when prior managed state exists -> raises HTTPException(503) fail-closed!
    """
    try:
        disk_data, disk_sig = read_settings_payload(
            store.directory, cipher=store._read_cipher_or_none(), locked=False, strict=True
        )
    except Exception as exc:
        raise HTTPException(
            503,
            "Settings file is temporarily unreadable; please retry shortly.",
        ) from exc

    if disk_sig is not None:
        if not isinstance(disk_data, dict):
            raise HTTPException(503, "Settings file is temporarily unreadable; please retry shortly.")
        if "config" in disk_data and not isinstance(disk_data["config"], dict):
            raise HTTPException(503, "Settings file is temporarily unreadable; please retry shortly.")
        if store._disk_sig != disk_sig:
            store.data = disk_data
            store._disk_sig = disk_sig
            store._snapshot_worker_fields()
        return store.data, disk_sig

    # Verify ENOENT directly so stat errors (EIO/EACCES) or race conditions never masquerade as absent.
    try:
        store.path.stat()
        raise HTTPException(503, "Settings file is temporarily unreadable; please retry shortly.")
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise HTTPException(
            503,
            "Settings file is temporarily unreadable; please retry shortly.",
        ) from exc

    if _has_prior_managed_state(store.directory):
        raise HTTPException(
            503,
            "Settings file is temporarily missing while existing data is present; please retry shortly.",
        )
    return None, None


def _sync_initial_routing_state_unlocked(store: Store) -> None:
    """Sync SQLite channel_routing_state under Level 2 -> Level 3 after writing initial settings.enc."""
    dbfile = store.directory / "monitor.sqlite3"
    cfg = store.data.get("config", {})
    if not isinstance(cfg, dict):
        cfg = {}
    enabled_ids = [ch["id"] for ch in get_enabled_channels(cfg) if ch.get("id")]
    channel_hashes = compute_channel_hashes(cfg)
    current_fp = settings_routing_fingerprint(cfg)
    with outbox_dispatch_lock(dbfile):
        with closing(connect_state_db(str(dbfile))) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                sync_channel_routing_state_in_tx(
                    db,
                    enabled_channel_ids=enabled_ids,
                    channel_hashes=channel_hashes,
                    synced_fingerprint=current_fp,
                    settings_dir_managed=True,
                    old_enabled_ids=None,
                )
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise


def ensure_desktop_initialized(store: Store) -> bool:
    """Ensure minimal store state exists in passwordless local desktop mode.

    Fail-closed: strictly verifies settings.enc under exclusive settings.lock BEFORE
    writing initial defaults so transient EIO/unreadable/temporarily-missing settings.enc
    NEVER overwrites an existing user's settings.enc with a blank desktop configuration!
    """
    with settings_file_lock(store.directory, exclusive=True):
        _disk_data, disk_sig = _strict_verify_settings_unlocked(store)
        changed = False
        if disk_sig is None:
            store.data = {
                "admin": {"mode": "desktop", "initialized_at": time.time()},
                "config": {},
                "enabled": False,
            }
            changed = True
        else:
            if "admin" not in store.data:
                store.data["admin"] = {"mode": "desktop", "initialized_at": time.time()}
                changed = True
            if "config" not in store.data or not isinstance(store.data.get("config"), dict):
                store.data["config"] = {}
                changed = True
            if "enabled" not in store.data:
                store.data["enabled"] = False
                changed = True
        if changed:
            store.save_unlocked()
            _sync_initial_routing_state_unlocked(store)
        elif disk_sig is not None and _sqlite_routing_needs_sync(store.directory):
            _sync_initial_routing_state_unlocked(store)
        return changed


def should_set_secure_cookie(request: Request) -> bool:
    mode = os.getenv("COOKIE_SECURE", "auto").strip().lower()
    if mode in {"true", "1", "yes"}:
        return True
    if mode in {"false", "0", "no"}:
        return False
    if request.url.scheme == "https":
        return True
    forwarded_proto = request.headers.get("x-forwarded-proto", "")
    first_proto = forwarded_proto.split(",")[0].strip().lower() if forwarded_proto else ""
    return first_proto == "https"


def _record_login_attempt(
    attempts_map: dict[str, list[float]],
    ip: str,
    now: float,
    *,
    window: int = LOGIN_ATTEMPT_WINDOW,
    limit: int = LOGIN_ATTEMPT_LIMIT,
    max_buckets: int = LOGIN_ATTEMPT_MAX_BUCKETS,
) -> bool:
    """Record a login attempt for `ip` with bounded bucket count. Returns True if allowed."""
    recent = [t for t in attempts_map.get(ip, []) if now - t < window]
    if len(recent) >= limit:
        attempts_map[ip] = recent
        return False

    if ip not in attempts_map and len(attempts_map) >= max_buckets:
        expired_keys = [
            key for key, times in attempts_map.items()
            if not any(now - t < window for t in times)
        ]
        for key in expired_keys:
            attempts_map.pop(key, None)
        while len(attempts_map) >= max_buckets:
            oldest_key = min(attempts_map, key=lambda k: attempts_map[k][-1] if attempts_map[k] else 0.0)
            attempts_map.pop(oldest_key, None)

    recent.append(now)
    attempts_map[ip] = recent
    return True


def valid_webhook(webhook):
    try:
        parsed = urlparse(webhook)
        return (parsed.scheme == "https" and parsed.hostname in {"open.feishu.cn", "open.larksuite.com"}
                and parsed.path.startswith("/open-apis/bot/v2/hook/") and not parsed.username and not parsed.password)
    except ValueError:
        return False


class StructuredHTTPException(HTTPException):
    def __init__(self, status_code, detail, *, headers=None, extra=None):
        super().__init__(status_code=status_code, detail=detail, headers=headers)
        self.extra = extra or {}


def _build_rate_limit_error(endpoint, retry_after, error_type=None, message=None):
    now = time.time()
    wait = max(1, math.ceil(retry_after or 60))
    retry_at = now + wait
    is_local = error_type in {"LoginCooldown", "LocalCooldown"}
    source = "local_cooldown" if is_local else "upstream"
    source_label = "本地冷却保护" if is_local else "OpenReview 服务端限流"
    ep = endpoint or "/api"
    detail = message or f"OpenReview 暂时限流（{ep}，{source_label}），请在 {wait} 秒后重试"
    return StructuredHTTPException(
        429,
        detail,
        headers={"Retry-After": str(wait)},
        extra={
            "code": "rate_limit",
            "endpoint": ep,
            "retry_after": wait,
            "retry_at": retry_at,
            "source": source,
        },
    )


def _raise_subprocess_error(body, fallback_message):
    status_code = body.get("status", 502)
    message = body.get("message", fallback_message)
    err = body.get("error") if isinstance(body.get("error"), dict) else None
    if status_code == 429:
        raise _build_rate_limit_error(
            (err or {}).get("endpoint") or "/api",
            (err or {}).get("retry_after"),
            (err or {}).get("error_type"),
            message=message,
        )
    if err and err.get("category"):
        raise StructuredHTTPException(
            status_code,
            message,
            extra={"code": err["category"], "endpoint": err.get("endpoint")},
        )
    raise HTTPException(status_code, message)


def detect_paper(pid, env):
    try:
        result = _run_tracked_subprocess(
            build_subcommand("probe-paper", "app.paper_probe", pid),
            env=env,
            timeout=90,
            text=True,
        )
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "检测超时，请稍后重试。") from None
    try:
        body = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise HTTPException(502, "检测服务暂时不可用，请重试。") from None
    if result.returncode or not body.get("ok"):
        _raise_subprocess_error(body, "无法读取论文。")
    return body["paper"]


def sync_single_paper(pid, env, *, silent=False):
    args = ["--check-paper", pid]
    if silent:
        args.append("--silent")
    raw_gen = str((env or {}).get("MONITOR_FETCH_GEN", "")).strip()
    if raw_gen.isdigit() and int(raw_gen) > 0:
        args.extend(["--fetch-gen", raw_gen])
    raw_lc = str((env or {}).get("MONITOR_LIFECYCLE_ID", "")).strip()
    if raw_lc.isdigit() and int(raw_lc) > 0:
        args.extend(["--lifecycle-id", raw_lc])
    cmd = build_subcommand("check-paper", "app.feishu_worker", *args)
    try:
        result = _run_tracked_subprocess(cmd, env=env, timeout=90, text=True)
    except subprocess.TimeoutExpired:
        raise HTTPException(504, "单篇同步超时，请稍后重试。") from None
    try:
        body = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise HTTPException(502, "单篇同步服务暂时不可用，请重试。") from None
    if result.returncode or not body.get("ok"):
        _raise_subprocess_error(body, "单篇同步失败。")
    return body


def create_app(directory=None, static_dir=None):
    @asynccontextmanager
    async def lifespan(app):
        store = Store(directory or os.getenv("MONITOR_DATA_DIR", "/data"))
        with store.lock:
            reconcile_pending_deletes(store)
            sync_channel_routing_state_from_store(store)
        app.state.store = store
        defer = 0.3 if is_desktop_mode() else 0.0
        app.state.supervisor = Supervisor(store, defer_start_seconds=defer)
        app.state.attempts = {}
        app.state.attempt_lock = threading.Lock()
        app.state.previews = {}
        app.state.schedule_jobs = {}
        app.state.schedule_job_lock = threading.Lock()
        app.state.paper_checks = set()
        app.state.paper_check_lock = threading.Lock()
        if defer <= 0.0:
            with store.lock:
                app.state.supervisor.restart()
        app.state.supervisor.thread.start()
        yield
        app.state.supervisor.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(StructuredHTTPException)
    async def structured_http_exception_handler(request: Request, exc: StructuredHTTPException):
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail, **exc.extra},
            headers=exc.headers,
        )

    @app.middleware("http")
    async def private_responses(request, call_next):
        if request.method in {"POST", "PUT", "DELETE"} and request.headers.get("x-monitor-request") != "1":
            return Response(status_code=403)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "object-src 'none'; base-uri 'self'; frame-ancestors 'none'"
        )
        return response

    def require_admin(request: Request):
        store = request.app.state.store
        desktop_header = request.headers.get("x-monitor-desktop-token")
        if desktop_header is not None:
            if _valid_desktop_token(desktop_header):
                with store.lock:
                    ensure_desktop_initialized(store)
                return
            raise HTTPException(401, "桌面令牌无效")
        with store.lock:
            with settings_file_lock(store.directory, exclusive=False):
                _disk_data, disk_sig = _strict_verify_settings_unlocked(store)
            if disk_sig is not None and _sqlite_routing_needs_sync(store.directory):
                sync_channel_routing_state_from_store(store)
            has_admin = "admin" in store.data
        cookie = request.cookies.get("monitor_session", "")
        try:
            if store.cipher.decrypt(cookie.encode(), ttl=86400) != b"admin" or not has_admin:
                raise InvalidToken
        except (InvalidToken, ValueError):
            raise HTTPException(401, "请先登录管理后台") from None

    def issue_cookie(request, response):
        token = request.app.state.store.cipher.encrypt(b"admin").decode()
        response.set_cookie(
            "monitor_session",
            token,
            max_age=86400,
            httponly=True,
            samesite="strict",
            secure=should_set_secure_cookie(request),
        )

    static_monitor_dir = resolve_static_monitor_dir(static_dir, base_file=__file__)
    static_assets_dir = static_monitor_dir / "assets"

    @app.get("/", response_class=HTMLResponse)
    @app.get("/tray", response_class=HTMLResponse)
    @app.get("/add", response_class=HTMLResponse)
    @app.get("/notifications", response_class=HTMLResponse)
    @app.get("/accounts", response_class=HTMLResponse)
    @app.get("/schedules", response_class=HTMLResponse)
    @app.get("/settings", response_class=HTMLResponse)
    @app.get("/papers/{pid}", response_class=HTMLResponse)
    def index():
        built_index = static_monitor_dir / "index.html"
        if built_index.is_file():
            return built_index.read_text(encoding="utf-8")
        return HTMLResponse(
            status_code=503,
            content=(
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Frontend Not Built — OpenReview Tracker</title></head>"
                "<body><h1>Frontend assets not built</h1>"
                "<p>Run <code>cd monitor-ui &amp;&amp; npm ci &amp;&amp; npm run build</code> "
                "and refresh this page.</p></body></html>"
            ),
        )

    @app.get("/assets/{name}")
    def asset(name: str):
        if Path(name).name != name or name in {"", ".", ".."}:
            raise HTTPException(404)
        if static_assets_dir.is_dir():
            candidate = (static_assets_dir / name).resolve()
            if candidate.parent == static_assets_dir.resolve() and candidate.is_file():
                media_type = "image/svg+xml" if candidate.suffix.lower() == ".svg" else None
                cache_control = (
                    "public, max-age=31536000, immutable"
                    if _HASHED_ASSET_RE.match(name)
                    else "public, max-age=3600"
                )
                return FileResponse(candidate, media_type=media_type, headers={"Cache-Control": cache_control})
        raise HTTPException(404)

    @app.get("/health")
    def health():
        supervisor = app.state.supervisor
        if not supervisor.thread.is_alive():
            raise HTTPException(503, "Supervisor unavailable")
        return {"status": "healthy"}

    @app.get("/api/session")
    def session(request: Request):
        try:
            require_admin(request)
            authenticated = True
        except HTTPException as exc:
            if exc.status_code == 503:
                raise
            authenticated = False
        return {
            "initialized": "admin" in app.state.store.data,
            "authenticated": authenticated,
            "desktop_mode": is_desktop_mode(),
            "app_version": APP_VERSION,
        }

    @app.post("/api/desktop/bootstrap")
    def desktop_bootstrap(request: Request, response: Response, data: DesktopBootstrapInput | None = None):
        if not is_desktop_mode():
            raise HTTPException(404, "Not Found")
        candidate = request.headers.get("x-monitor-desktop-token") or (data.token if data else "")
        if not _valid_desktop_token(candidate):
            raise HTTPException(401, "桌面会话校验失败")
        store = app.state.store
        with store.lock:
            ensure_desktop_initialized(store)
        issue_cookie(request, response)
        return {"authenticated": True, "desktop_mode": True, "message": "桌面模式已就绪"}

    @app.post("/api/setup")
    def setup(data: PasswordInput, request: Request, response: Response):
        store = app.state.store
        with store.lock:
            with settings_file_lock(store.directory, exclusive=True):
                _strict_verify_settings_unlocked(store)
                if "admin" in store.data:
                    raise HTTPException(409, "管理员密码已设置，请登录")
                salt = secrets.token_hex(16)
                store.data["admin"] = {"salt": salt, "hash": hashlib.pbkdf2_hmac(
                    "sha256", data.password.encode(), salt.encode(), 600000).hex()}
                store.save_unlocked()
                _sync_initial_routing_state_unlocked(store)
        issue_cookie(request, response)
        return {"message": "管理员已创建"}

    @app.post("/api/login")
    def login(data: PasswordInput, request: Request, response: Response):
        ip = request.client.host if request.client else "unknown"
        now = time.monotonic()
        with app.state.attempt_lock:
            if not _record_login_attempt(app.state.attempts, ip, now):
                raise HTTPException(429, "登录尝试过多，请 5 分钟后重试")
        with app.state.store.lock:
            with settings_file_lock(app.state.store.directory, exclusive=False):
                _disk_data, disk_sig = _strict_verify_settings_unlocked(app.state.store)
            if disk_sig is not None and _sqlite_routing_needs_sync(app.state.store.directory):
                sync_channel_routing_state_from_store(app.state.store)
            admin = app.state.store.data.get("admin")
        if (
            not isinstance(admin, dict)
            or not admin.get("hash")
            or not admin.get("salt")
            or not hmac.compare_digest(
                admin["hash"],
                hashlib.pbkdf2_hmac("sha256", data.password.encode(), admin["salt"].encode(), 600000).hex(),
            )
        ):
            raise HTTPException(401, "管理密码不正确")
        with app.state.attempt_lock:
            app.state.attempts.pop(ip, None)
        issue_cookie(request, response)
        return {"message": "已登录"}

    @app.post("/api/logout", dependencies=[Depends(require_admin)])
    def logout(request: Request, response: Response):
        response.delete_cookie(
            "monitor_session",
            httponly=True,
            samesite="strict",
            secure=should_set_secure_cookie(request),
        )
        return {"message": "已退出"}

    @app.get("/api/state", dependencies=[Depends(require_admin)])
    def state():
        store, supervisor = app.state.store, app.state.supervisor
        with store.lock:
            cfg = store.data.get("config", {})
            all_papers = list(cfg.get("papers", []))
            act_papers = active_papers(cfg)
            arch_papers = archived_papers(cfg)
            act_set = set(act_papers)
            arch_set = set(arch_papers)
            desktop_active = is_desktop_mode()
            result = {"server_now": time.time(), "timezone": "Asia/Shanghai",
                      "app_version": APP_VERSION,
                      "repo_slug": get_github_repo(),
                      "desktop_mode": desktop_active,
                      "data_dir": str(store.directory) if desktop_active else None,
                      "papers": all_papers,
                      "active_papers": act_papers,
                      "archived_papers": arch_papers,
                      "active_count": len(act_papers),
                      "archived_count": len(arch_papers),
                      "active_limit": ACTIVE_LIMIT,
                      "total_limit": TOTAL_LIMIT,
                      "interval": cfg.get("interval", 300),
                      "language": cfg.get("language"),
                      "effective_language": get_configured_locale(cfg),
                      "supported_locales": list(SUPPORTED_LOCALES),
                      "username": cfg.get("username", ""), "has_password": bool(cfg.get("password")),
                      "accounts": [{"id": key, "username": account["username"],
                                    "paper_ids": [pid for pid in act_papers
                                                  if cfg.get("paper_accounts", {}).get(pid) == key],
                                    "active_paper_ids": [pid for pid in act_papers
                                                         if cfg.get("paper_accounts", {}).get(pid) == key],
                                    "archived_paper_ids": [pid for pid in arch_papers
                                                           if cfg.get("paper_accounts", {}).get(pid) == key],
                                    "is_default": key == cfg.get("default_account_id")}
                                   for key, account in cfg.get("accounts", {}).items()],
                      "default_account_id": cfg.get("default_account_id"),
                      "has_webhook": bool(cfg.get("webhook")), "has_feishu_secret": bool(cfg.get("feishu_secret")),
                      "feishu_enabled": bool(cfg.get("webhook")) and cfg.get("feishu_enabled", True),
                      "notification_channels": [mask_channel(ch) for ch in get_channels(cfg)],
                      "reminders": reminder_settings(cfg),
                      "venue_score_prefs": dict(cfg.get("venue_score_prefs", {})),
                      "enabled": bool(store.data.get("enabled")),
                      "running": supervisor.process is not None and supervisor.process.poll() is None,
                      "queued": 0, "baselines": 0, "heartbeat": None, "checks": [], "monitors": []}
            saved_metadata = dict(cfg.get("paper_metadata", {}))
            assignments = dict(cfg.get("paper_accounts", {}))
            failovers = {
                pid: normalize_failover_entry(entry)
                for pid, entry in cfg.get("paper_failovers", {}).items()
            }
            all_score_prefs = dict(cfg.get("venue_score_prefs", {}))
            states_by_pid = {pid: paper_state(cfg, pid) for pid in all_papers}
            accounts_snapshot = {key: dict(account) for key, account in cfg.get("accounts", {}).items()}
        account_sessions = POOL.accounts_summary(accounts_snapshot, str(store.directory))
        for item in result["accounts"]:
            item.update(account_sessions.get(item["id"], {}))
        snapshots, progress, check_errors, score_schemas, silent_resyncs, score_deltas = {}, {}, {}, {}, set(), {}
        dbfile = store.directory / "monitor.sqlite3"
        if dbfile.exists():
            try:
                with closing(sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True, timeout=2)) as db:
                    with read_transaction(db):
                        result["queued"] = db.execute("SELECT count(*) FROM outbox").fetchone()[0]
                        check_errors = latest_check_errors(db)
                        silent_resyncs = pending_silent_resyncs(db)
                        score_deltas = recent_score_delta_map(db, result["papers"])
                        snapshots = load_all_snapshots(db)
                        progress = {pid: load_progress(db, pid, snapshots.get(pid, {}), saved_metadata.get(pid, {})) for pid in result["papers"]}
                        for pid in result["papers"]:
                            v_id = canonical_venue(progress[pid].get("venue_id") or saved_metadata.get(pid, {}).get("venue_id"))
                            score_schemas[pid] = load_score_schemas(db, pid, v_id)
                        result["baselines"] = sum(pid in snapshots for pid in result["papers"])
                        row = db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
                        result["heartbeat"] = row[0] if row else None
                        result["checks"] = [dict(zip(("paper", "last_success", "failures"), row)) for row in
                            db.execute("SELECT paper, last_success, failures FROM checks").fetchall()]
            except sqlite3.OperationalError:
                pass  # First startup can observe the schema being created.
        for pid in result["papers"]:
            info = {"id": pid, "title": pid, "venue": "未识别会议", "venue_id": ""}
            info.update(saved_metadata.get(pid, {}))
            root = snapshots.get(pid, {}).get(pid)
            if root:
                current = metadata_from_note(root)
                for key, value in current.items():
                    if value and value != "未识别会议":
                        info[key] = value
            check = next((c for c in result["checks"] if c["paper"] == pid), {})
            paper_progress_info = progress.get(pid) or load_progress(None, pid, snapshots.get(pid, {}), info)
            v_id = canonical_venue(paper_progress_info.get("venue_id") or info.get("venue_id"))
            pstate = states_by_pid[pid]
            suggestion = archive_suggestion_for(paper_progress_info, pstate["status"])
            info.update(account_id=assignments.get(pid), last_success=check.get("last_success"), failures=check.get("failures", 0),
                        has_baseline=pid in snapshots, visible_notes=len(snapshots.get(pid, {})),
                        score_summary=summarize_snapshot_scores(
                            snapshots.get(pid, {}),
                            schemas=score_schemas.get(pid),
                            venue_prefs=all_score_prefs.get(v_id),
                            pid=pid,
                        ),
                        silent_resync_pending=pid in silent_resyncs,
                        **pstate,
                        **suggestion)
            info['progress'] = paper_progress_info
            info['last_error'] = check_errors.get(pid)
            info['account_failover'] = failovers.get(pid)
            info['recent_score_delta'] = score_deltas.get(pid)
            result["monitors"].append(info)
        with supervisor.log_lock:
            result["logs"] = list(supervisor.logs)
        return result

    @app.get("/api/monitors/{pid}/details", dependencies=[Depends(require_admin)])
    def paper_details(pid: str):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []):
                raise HTTPException(404, "这篇论文未在监控列表中，或已经移除。")
            metadata = dict(cfg.get("paper_metadata", {}).get(pid, {}))
            pstate = paper_state(cfg, pid)
            account_id = cfg.get("paper_accounts", {}).get(pid)
            if account_id is None and pstate["account_removed"]:
                account_label = "原账号已移除"
            else:
                account_label = cfg.get("accounts", {}).get(account_id, {}).get("username", "公开访问" if account_id is None else "账号不可用")
            failover_info = normalize_failover_entry(cfg.get("paper_failovers", {}).get(pid))
            all_score_prefs = dict(cfg.get("venue_score_prefs", {}))
        snapshot, check, progress, last_error, schemas, silent_pending, history = {}, {}, None, None, {}, False, []
        dbfile = store.directory / "monitor.sqlite3"
        if dbfile.exists():
            try:
                with closing(sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True, timeout=2)) as db:
                    with read_transaction(db):
                        snapshot = load_snapshot(db, pid)
                        progress = load_progress(db, pid, snapshot, metadata)
                        v_id = canonical_venue(progress.get("venue_id") or metadata.get("venue_id"))
                        schemas = load_score_schemas(db, pid, v_id)
                        last_error = latest_check_errors(db).get(pid)
                        silent_pending = pid in pending_silent_resyncs(db)
                        history = load_score_history(db, pid, snapshot=snapshot)
                        row = db.execute("SELECT last_success,failures FROM checks WHERE paper=?", (pid,)).fetchone()
                        check = {"last_success": row[0], "failures": row[1]} if row else {}
            except sqlite3.OperationalError:
                pass
        effective_progress = progress or load_progress(None, pid, snapshot, metadata)
        venue_key = canonical_venue(effective_progress.get("venue_id") or metadata.get("venue_id"))
        venue_prefs = all_score_prefs.get(venue_key)
        result = build_paper_details(
            pid, snapshot, metadata, check, account_label,
            schemas=schemas, venue_prefs=venue_prefs,
        )
        result['progress'] = effective_progress
        result['last_error'] = last_error
        result['score_prefs'] = venue_prefs or {"primary_field": None, "hidden_fields": []}
        result['score_history'] = history
        result['score_trajectories'] = build_score_trajectories(history)
        result['account_id'] = account_id
        result['account_failover'] = failover_info
        result['silent_resync_pending'] = silent_pending
        result.update(pstate)
        result.update(archive_suggestion_for(effective_progress, pstate["status"]))
        return result

    @app.get("/api/monitors/{pid}/export", dependencies=[Depends(require_admin)])
    def export_monitor_rebuttal(pid: str, format: str = "markdown", lang: str | None = None, download: bool = False):
        if format.strip().lower() != "markdown":
            raise HTTPException(400, "目前仅支持 markdown 导出格式。")
        details = paper_details(pid)
        if lang is not None and lang.strip():
            eff_lang = normalize_locale(lang)
        else:
            with app.state.store.lock:
                eff_lang = get_configured_locale(app.state.store.data.get("config", {}))
        exported = build_rebuttal_markdown(details, lang=eff_lang)
        if download:
            return Response(
                content=exported["markdown"],
                media_type="text/markdown; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{exported["filename"]}"'},
            )
        return exported

    def schedule_inventory():
        from .feishu_worker import connect
        monitors = state()['monitors']
        with closing(connect(str(app.state.store.directory / 'monitor.sqlite3'))) as db:
            venues = {}
            for monitor in monitors:
                venue = canonical_venue(monitor['progress'].get('venue_id') or monitor.get('venue_id'))
                if not venue: continue
                item = venues.setdefault(venue, {
                    'venue_id': venue, 'title': monitor['venue'],
                    'papers': [], 'active_papers': [], 'archived_papers': [],
                    'active_count': 0, 'archived_count': 0,
                })
                entry = {'id': monitor['id'], 'title': monitor['title'], 'status': monitor['status'], 'outcome': monitor['outcome']}
                item['papers'].append(entry)
                if monitor['status'] == 'archived':
                    item['archived_papers'].append(entry)
                    item['archived_count'] += 1
                else:
                    item['active_papers'].append(entry)
                    item['active_count'] += 1
            for venue, in db.execute('SELECT venue FROM conference_schedules'):
                venues.setdefault(venue, {
                    'venue_id': venue, 'title': venue,
                    'papers': [], 'active_papers': [], 'archived_papers': [],
                    'active_count': 0, 'archived_count': 0,
                })
            for venue,item in venues.items():
                config = manual_config(db,venue); automatic = cached(db,'venue',venue)
                item.update(config=config, automatic=(automatic or {}).get('data',{}),
                            checked_at=(automatic or {}).get('checked_at') or None,
                            refresh_failed=bool((automatic or {}).get('failed')))
                item['events'] = merge_events(item['automatic'].get('events',[]),config)
                with app.state.schedule_job_lock: item['job'] = dict(app.state.schedule_jobs.get(venue,{}))
        return sorted(venues.values(),key=lambda item:item['title'])

    @app.get('/api/schedules', dependencies=[Depends(require_admin)])
    def schedules():
        return {'venues':schedule_inventory(),'event_types':LABELS}

    @app.post('/api/schedules/save', dependencies=[Depends(require_admin)])
    def save_schedule(data: ScheduleSaveInput):
        venue = canonical_venue(data.venue_id)
        if venue not in {item['venue_id'] for item in schedule_inventory()}:
            raise HTTPException(404,'请先添加该会议的监控论文。')
        from .feishu_worker import connect
        try:
            with closing(connect(str(app.state.store.directory / 'monitor.sqlite3'))) as db, db:
                config=save_config(db,venue,data.model_dump(),data.revision)
        except ValueError as exc:
            raise HTTPException(409 if str(exc).startswith('日程已在') else 400,str(exc)) from None
        return {'message':'会议日程已保存，同一会议的论文会共享更新。','revision':config['revision']}

    def run_schedule_job(venue,pid):
        store=app.state.store
        with store.lock: env=store.environment()
        env.pop('FEISHU_WEBHOOK_URL',None);env.pop('FEISHU_SECRET',None)
        success=False
        try:
            result = _run_tracked_subprocess(
                build_subcommand('probe-schedule', 'app.schedule_probe', venue, pid),
                env=env,
                timeout=60,
                text=True,
            )
            success=result.returncode==0 and json.loads(result.stdout).get('ok',False)
        except Exception: pass
        if not success:
            from .feishu_worker import connect
            from .paper_progress import _failed
            with closing(connect(str(store.directory/'monitor.sqlite3'))) as db, db: _failed(db,'venue',venue,time.time())
        with app.state.schedule_job_lock:
            app.state.schedule_jobs[venue]={'status':'done' if success else 'failed','finished_at':time.time(),
                'message':'自动同步完成。未识别的节点可手动补充。' if success else '暂时无法自动获取日程，可检查来源链接或手动补充。'}

    @app.post('/api/schedules/refresh', dependencies=[Depends(require_admin)])
    def refresh_schedule(data: ScheduleVenueInput):
        venue=canonical_venue(data.venue_id)
        item=next((item for item in schedule_inventory() if item['venue_id']==venue),None)
        if not item: raise HTTPException(404,'未找到该会议。')
        with app.state.schedule_job_lock:
            if app.state.schedule_jobs.get(venue,{}).get('status')=='running':
                return {'message':'该会议正在同步，请稍候。'}
            if sum(j.get('status')=='running' for j in app.state.schedule_jobs.values())>=2:
                raise HTTPException(409,'已有两个日程正在同步，请稍候再试。')
            app.state.schedule_jobs[venue]={'status':'running','started_at':time.time()}
        source_pid = (item['active_papers'][0]['id'] if item.get('active_papers')
                      else (item['papers'][0]['id'] if item['papers'] else ''))
        thread=threading.Thread(target=run_schedule_job,args=(venue,source_pid),daemon=True)
        thread.start()
        return {'message':'正在自动获取会议日程，完成后页面会更新。'}

    @app.post("/api/accounts", dependencies=[Depends(require_admin)])
    def create_account(data: AccountInput):
        username = data.username.strip()
        if not username or not data.password:
            raise HTTPException(400, "请填写 OpenReview 账号和密码。")
        totp_secret = None
        if data.totp_secret and data.totp_secret.strip():
            try:
                totp_secret = normalize_totp_secret(data.totp_secret)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
        store = app.state.store
        with store.lock:
            cfg = store.data.setdefault("config", {})
            migrate_accounts(cfg)
            if any(a["username"] == username for a in cfg["accounts"].values()):
                raise HTTPException(409, "此账号已保存，请直接修改现有账号。")
            if len(cfg["accounts"]) >= 100:
                raise HTTPException(400, "最多保存 100 个账号。")
            account_id = save_account(cfg, username, data.password, totp_secret=totp_secret or "")
            sync_default_account(cfg)
            store.save()
        return {
            "message": "账号已保存，添加监控时可选择。",
            "id": account_id,
            "totp_configured": bool(totp_secret),
        }

    @app.post("/api/accounts/{account_id}", dependencies=[Depends(require_admin)])
    def update_account(account_id: str, data: AccountInput):
        store = app.state.store
        username = data.username.strip()
        if not username:
            raise HTTPException(400, "账号不能为空。")
        raw_totp = data.totp_secret
        normalized_totp = None
        totp_updated = False
        if data.clear_totp or ("totp_secret" in data.model_fields_set and raw_totp == ""):
            normalized_totp = ""
            totp_updated = True
        elif isinstance(raw_totp, str) and raw_totp.strip():
            try:
                normalized_totp = normalize_totp_secret(raw_totp)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from None
            totp_updated = True
        with store.lock:
            cfg = store.data.get("config", {})
            accounts = cfg.get("accounts", {})
            old = accounts.get(account_id)
            if not old:
                raise HTTPException(404, "该账号不存在。")
            if any(key != account_id and a["username"] == username for key, a in accounts.items()):
                raise HTTPException(409, "此账号已保存，请使用对应账号。")
            if username != old["username"] and not data.password:
                raise HTTPException(400, "更换账号时需要同时填写密码。")
            new_password = data.password or old["password"]
            credentials_changed = (username != old["username"]) or (new_password != old["password"])
            if credentials_changed:
                POOL.forget(
                    old["username"],
                    old["password"],
                    str(store.directory),
                    preserve_mfa_to=(username, new_password),
                )
            updated_account = {**old, "username": username, "password": new_password}
            if totp_updated:
                if normalized_totp:
                    updated_account["totp_secret"] = normalized_totp
                else:
                    updated_account.pop("totp_secret", None)
                POOL.clear_totp_cooldown(username, new_password, str(store.directory))
            accounts[account_id] = updated_account
            sync_default_account(cfg)
            store.save()
            app.state.supervisor.restart()
        return {
            "message": "账号已更新，关联论文后续将使用更新后的凭据。",
            "totp_configured": bool(updated_account.get("totp_secret")),
        }

    @app.post('/api/accounts/{account_id}/auth', dependencies=[Depends(require_admin)])
    def account_auth(account_id: str, data: AccountAuthInput):
        store = app.state.store
        with store.lock:
            account = store.data.get('config', {}).get('accounts', {}).get(account_id)
            if not account:
                raise HTTPException(404, '该账号不存在。')
            username, password = account['username'], account['password']
            totp_secret = account.get('totp_secret')
            totp_configured = bool(totp_secret)
            directory = str(store.directory)
        try:
            if data.action == 'status':
                return POOL.auth_status(username, password, directory, totp_configured=totp_configured)
            if data.action == 'start':
                return POOL.begin_auth(
                    username, password, directory,
                    totp_configured=totp_configured, totp_secret=totp_secret,
                )
            code = data.code.strip()
            if data.action == 'verify' and not code.isdigit():
                raise HTTPException(400, '请填写数字验证码。')
            return POOL.mfa_action(
                username, password, directory, data.challenge_id, data.action, data.method, code,
                totp_configured=totp_configured,
            )
        except HTTPException:
            raise
        except RequestFailure as exc:
            if exc.category == 'rate_limit':
                raise _build_rate_limit_error(exc.endpoint, exc.retry_after, exc.error_type) from None
            message = exc.as_dict()['summary']
            raise StructuredHTTPException(
                400,
                message,
                extra={'code': exc.category, 'endpoint': exc.endpoint},
            ) from None
        except ValueError:
            raise HTTPException(400, '验证信息不正确，请重新选择验证方式。') from None
        except Exception:
            raise HTTPException(502, '验证服务暂时异常，请稍后重试。') from None

    @app.post("/api/accounts/{account_id}/default", dependencies=[Depends(require_admin)])
    def set_default_account(account_id: str):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if account_id not in cfg.get("accounts", {}):
                raise HTTPException(404, "该账号不存在。")
            cfg["default_account_id"] = account_id
            sync_default_account(cfg)
            store.save()
        return {"message": "已设为默认访问账号。", "default_account_id": account_id}

    @app.post("/api/accounts/{account_id}/delete", dependencies=[Depends(require_admin)])
    def delete_account(account_id: str):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if account_id not in cfg.get("accounts", {}):
                raise HTTPException(404, "该账号不存在。")
            active_linked = [pid for pid in active_papers(cfg) if cfg.get("paper_accounts", {}).get(pid) == account_id]
            if active_linked:
                raise HTTPException(409, f"该账号仍关联 {len(active_linked)} 篇监控中论文，请先转移关联后再删除。")
            archived_linked = [pid for pid in archived_papers(cfg) if cfg.get("paper_accounts", {}).get(pid) == account_id]
            for pid in archived_linked:
                cfg.setdefault("paper_accounts", {})[pid] = None
                entry = cfg.setdefault("paper_states", {}).setdefault(pid, paper_state(cfg, pid))
                entry["account_removed"] = True
            removed=cfg["accounts"].pop(account_id)
            POOL.forget(removed["username"],removed["password"],str(store.directory))
            sync_default_account(cfg)
            store.save()
        msg = "已删除保存的账号，监控论文和历史记录保留。"
        if archived_linked:
            msg = f"已删除保存的账号，并解绑 {len(archived_linked)} 篇已归档论文的访问账号（历史记录保留）。"
        return {"message": msg, "unbound_archived_papers": archived_linked}

    @app.post("/api/monitors/{pid}/account", dependencies=[Depends(require_admin)])
    def transfer_monitor_account(pid: str, data: AccountAssignmentInput):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []):
                raise HTTPException(404, "该论文未在监控列表中。")
            source_id = cfg.get("paper_accounts", {}).get(pid)
            target_id = None if data.account_id == "public" else data.account_id
            if source_id == target_id:
                return {"message": "该论文已使用所选访问方式。"}
            target = cfg.get("accounts", {}).get(target_id) if target_id else None
            if target_id and not target:
                raise HTTPException(400, "目标账号不存在。")
            target_snapshot = dict(target) if target else None
            env = store.environment()
            env.update(OPENREVIEW_USERNAME=target["username"] if target else "",
                       OPENREVIEW_PASSWORD=target["password"] if target else "")
        info = detect_paper(pid, env)
        if info.get("id") != pid:
            raise HTTPException(400, "检测结果与监控论文不一致，未更改账号。")
        with store.lock:
            cfg = store.data.get("config", {})
            if (pid not in cfg.get("papers", []) or cfg.get("paper_accounts", {}).get(pid) != source_id
                    or (target_id and cfg.get("accounts", {}).get(target_id) != target_snapshot)):
                raise HTTPException(409, "检测期间账号或论文配置发生变化，请重试。")
            cfg["paper_accounts"][pid] = target_id
            cfg.setdefault("paper_metadata", {})[pid] = info
            cfg.get("paper_failovers", {}).pop(pid, None)
            store.save()
            app.state.supervisor.restart()
        return {"message": "读取权限检测通过，已转移论文的访问账号。"}

    @app.post("/api/monitors/preview", dependencies=[Depends(require_admin)])
    def preview_monitor(data: ProbeInput):
        try:
            pid = paper_id(data.url)
        except ValueError:
            raise HTTPException(400, "请填写正确的 OpenReview 链接或 Forum ID。") from None
        store = app.state.store
        with store.lock:
            env = store.environment()
            cfg = store.data.get("config", {})
            account = None
            selected_id = None
            version = None
            selected = data.account_id
            if selected is None and data.use_saved_account:
                selected = cfg.get("default_account_id") or "public"
            if selected not in {None, "public", "new"}:
                saved = cfg.get("accounts", {}).get(selected)
                if not saved:
                    raise HTTPException(400, "所选账号不存在，请刷新账号列表后重试。")
                env.update(OPENREVIEW_USERNAME=saved["username"], OPENREVIEW_PASSWORD=saved["password"])
                selected_id = selected
                version = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
            elif selected != "public":
                if bool(data.username.strip()) != bool(data.password):
                    raise HTTPException(400, "账号和密码需要同时填写，公开论文可同时留空。")
                if selected == "new" and not data.username.strip():
                    raise HTTPException(400, "请填写新账号和密码，或选择公开访问。")
                normalized_totp = ""
                if data.totp_secret and data.totp_secret.strip():
                    try:
                        normalized_totp = normalize_totp_secret(data.totp_secret)
                    except ValueError as exc:
                        raise HTTPException(400, str(exc)) from None
                env.update(
                    OPENREVIEW_USERNAME=data.username.strip(),
                    OPENREVIEW_PASSWORD=data.password,
                    OPENREVIEW_TOTP_SECRET=normalized_totp,
                )
                if data.username.strip():
                    account = {"username": data.username.strip(), "password": data.password}
                    if normalized_totp:
                        account["totp_secret"] = normalized_totp
        info = detect_paper(pid, env)
        token = secrets.token_urlsafe(24)
        with store.lock:
            now = time.time()
            app.state.previews = {k: v for k, v in app.state.previews.items() if now - v["created"] < 600}
            if len(app.state.previews) >= 32:
                app.state.previews.pop(next(iter(app.state.previews)))
            app.state.previews[token] = {"paper": info, "created": now, "account": account,
                                         "account_id": selected_id, "account_version": version}
            cfg = store.data.get("config", {})
            in_list = info["id"] in cfg.get("papers", [])
            if not in_list:
                monitor_status, archive_state = "none", None
            elif is_archived(cfg, info["id"]):
                monitor_status, archive_state = "archived", paper_state(cfg, info["id"])
            else:
                monitor_status, archive_state = "active", None
        return {
            "paper": info,
            "preview_token": token,
            "already_monitored": in_list,
            "monitor_status": monitor_status,
            "archive_state": archive_state,
        }

    @app.post("/api/monitors", dependencies=[Depends(require_admin)])
    def add_monitor(data: AddMonitorInput):
        store = app.state.store
        with store.lock:
            preview = app.state.previews.get(data.preview_token)
            if not preview or time.time() - preview["created"] >= 600:
                raise HTTPException(400, "检测结果已过期，请重新检测论文。")
            info = preview["paper"]
            with settings_file_lock(store.directory, exclusive=True):
                reconcile_pending_deletes_unlocked(store)
                cfg = store.data.setdefault("config", {})
                papers = list(cfg.get("papers", []))
                if info["id"] in papers:
                    if is_archived(cfg, info["id"]):
                        raise HTTPException(409, "这篇论文已在已归档列表中，可直接恢复监控。")
                    raise HTTPException(409, "这篇论文已经在监控列表中。")
                if len(active_papers(cfg)) >= ACTIVE_LIMIT:
                    raise HTTPException(400, f"最多可同时监控 {ACTIVE_LIMIT} 篇活跃论文，请先归档已结束的论文。")
                if len(papers) >= TOTAL_LIMIT:
                    raise HTTPException(400, f"论文总数已达上限（{TOTAL_LIMIT} 篇），请清理不需要的归档记录。")
                backup_data = copy.deepcopy(store.data)
                try:
                    migrate_accounts(cfg)
                    selected_id = preview.get("account_id")
                    if selected_id:
                        saved = cfg["accounts"].get(selected_id)
                        version = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest() if saved else None
                        if version != preview.get("account_version"):
                            raise HTTPException(400, "账号信息已改变，请重新检测论文。")
                    if preview["account"]:
                        selected_id = save_account(cfg, **preview["account"])
                        if not cfg.get("default_account_id"):
                            cfg["default_account_id"] = selected_id
                            sync_default_account(cfg)
                    cfg["papers"] = papers + [info["id"]]
                    cfg.setdefault("paper_metadata", {})[info["id"]] = info
                    cfg.setdefault("paper_accounts", {})[info["id"]] = selected_id
                    store.data["enabled"] = True
                    store.save_unlocked()
                except Exception:
                    store.data = backup_data
                    store._snapshot_worker_fields()
                    raise
                with closing(connect_state_db(str(store.directory / "monitor.sqlite3"))) as db:
                    activate_paper_lifecycle(db, info["id"])
            app.state.previews.pop(data.preview_token, None)
            app.state.supervisor.restart()
        return {"message": "已添加监控，正在建立首次基线。"}

    @app.post("/api/monitors/{pid}/archive", dependencies=[Depends(require_admin)])
    def archive_monitor(pid: str, data: ArchiveInput | None = None):
        payload = data or ArchiveInput()
        store = app.state.store
        now = time.time()
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []):
                raise HTTPException(404, "未找到这篇论文。")
            if is_archived(cfg, pid):
                raise HTTPException(409, "这篇论文已经归档。")
            metadata = dict(cfg.get("paper_metadata", {}).get(pid, {}))
            venue_prefs_map = dict(cfg.get("venue_score_prefs", {}))
            dbfile = store.directory / "monitor.sqlite3"
            snapshot_summary = None
            cancelled_reminders = 0
            if dbfile.exists():
                db = connect_state_db(str(dbfile))
                try:
                    with read_transaction(db):
                        snap = load_snapshot(db, pid)
                        if snap:
                            prog = load_progress(db, pid, snap, metadata)
                            v_id = canonical_venue(prog.get("venue_id") or metadata.get("venue_id"))
                            schemas = load_score_schemas(db, pid, v_id)
                            summary = summarize_snapshot_scores(
                                snap, schemas=schemas, venue_prefs=venue_prefs_map.get(v_id), pid=pid,
                            )
                            snapshot_summary = build_snapshot_summary(summary, len(snap))
                    with outbox_dispatch_lock(dbfile):
                        cancelled_reminders = cancel_paper_reminders(db, pid, now=now)
                    clear_silent_resync(db, pid)
                finally:
                    db.close()
            entry = {
                "status": "archived",
                "archived_at": now,
                "outcome": payload.outcome,
                "archive_note": payload.note,
                "archived_by": "manual",
                "snapshot_summary": snapshot_summary,
                "account_removed": False,
            }
            cfg.setdefault("paper_states", {})[pid] = entry
            store.save()
            # Keep store.data["enabled"] intact when the last active paper is archived;
            # Supervisor gracefully stops the worker until a paper is added or unarchived.
            app.state.supervisor.restart()
            act_count = len(active_papers(cfg))
            arch_count = len(archived_papers(cfg))
        return {
            "message": "论文已归档，已停止后台轮询并保留全部历史记录。",
            "paper_id": pid,
            "state": entry,
            "cancelled_reminders": cancelled_reminders,
            "active_count": act_count,
            "archived_count": arch_count,
        }

    @app.post("/api/monitors/{pid}/archive-meta", dependencies=[Depends(require_admin)])
    def update_archive_meta(pid: str, data: ArchiveMetaInput):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []):
                raise HTTPException(404, "未找到这篇论文。")
            if not is_archived(cfg, pid):
                raise HTTPException(409, "仅已归档论文支持编辑归档信息。")
            entry = dict(paper_state(cfg, pid))
            if "outcome" in data.model_fields_set:
                entry["outcome"] = data.outcome
            if "note" in data.model_fields_set and data.note is not None:
                entry["archive_note"] = data.note
            cfg.setdefault("paper_states", {})[pid] = entry
            store.save()
        return {"message": "归档信息已更新。", "paper_id": pid, "state": entry}

    @app.post("/api/monitors/{pid}/unarchive", dependencies=[Depends(require_admin)])
    def unarchive_monitor(pid: str, data: UnarchiveInput | None = None):
        payload = data or UnarchiveInput()
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []):
                raise HTTPException(404, "未找到这篇论文。")
            if not is_archived(cfg, pid):
                raise HTTPException(409, "这篇论文已经在监控中。")
            if len(active_papers(cfg)) >= ACTIVE_LIMIT:
                raise HTTPException(400, f"最多可同时监控 {ACTIVE_LIMIT} 篇活跃论文，请先归档其他论文。")
            accounts = cfg.get("accounts", {})
            if "account_id" in payload.model_fields_set:
                target_id = None if payload.account_id in {None, "", "public"} else payload.account_id
                if target_id and target_id not in accounts:
                    raise HTTPException(400, "所选访问账号不存在。")
            else:
                existing_id = cfg.get("paper_accounts", {}).get(pid)
                target_id = existing_id if (existing_id is None or existing_id in accounts) else None
            target = accounts.get(target_id) if target_id else None
            target_snapshot = dict(target) if target else None
            verify_env = None
            if payload.verify_access:
                verify_env = store.environment()
                verify_env.update(
                    OPENREVIEW_USERNAME=target["username"] if target else "",
                    OPENREVIEW_PASSWORD=target["password"] if target else "",
                )
        detected_info = None
        if verify_env is not None:
            detected_info = detect_paper(pid, verify_env)
            if detected_info.get("id") != pid:
                raise HTTPException(400, "检测结果与论文 ID 不一致，未恢复监控。")
        with store.lock:
            cfg = store.data.get("config", {})
            if pid not in cfg.get("papers", []) or not is_archived(cfg, pid):
                raise HTTPException(409, "论文状态在操作期间发生变化，请重试。")
            if target_id and cfg.get("accounts", {}).get(target_id) != target_snapshot:
                raise HTTPException(409, "访问账号在操作期间发生变化，请重试。")
            if len(active_papers(cfg)) >= ACTIVE_LIMIT:
                raise HTTPException(400, f"最多可同时监控 {ACTIVE_LIMIT} 篇活跃论文，请先归档其他论文。")
            with settings_file_lock(store.directory, exclusive=True):
                reconcile_pending_deletes_unlocked(store)
                cfg = store.data.get("config", {})
                if pid not in cfg.get("papers", []) or not is_archived(cfg, pid):
                    raise HTTPException(409, "论文状态在操作期间发生变化，请重试。")
                cfg.setdefault("paper_accounts", {})[pid] = target_id
                if detected_info:
                    cfg.setdefault("paper_metadata", {})[pid] = detected_info
                cfg.get("paper_states", {}).pop(pid, None)
                cfg.get("paper_failovers", {}).pop(pid, None)
                store.save_unlocked()
                with closing(connect_state_db(str(store.directory / "monitor.sqlite3"))) as db:
                    activate_paper_lifecycle(db, pid)
                    if payload.silent_resync:
                        set_silent_resync(db, pid)
                    else:
                        clear_silent_resync(db, pid)
            app.state.supervisor.restart()
            new_state = paper_state(cfg, pid)
            act_count = len(active_papers(cfg))
            arch_count = len(archived_papers(cfg))
        msg = "已恢复监控，首次拉取将静默刷新基线。" if payload.silent_resync else "已恢复监控，将对比并推送归档期间的变动。"
        return {
            "message": msg,
            "paper_id": pid,
            "account_id": target_id,
            "silent_resync": payload.silent_resync,
            "state": new_state,
            "active_count": act_count,
            "archived_count": arch_count,
        }

    @app.post("/api/monitors/{pid}/check", dependencies=[Depends(require_admin)])
    def check_single_monitor(pid: str, data: SingleCheckInput | None = None):
        payload = data or SingleCheckInput()
        store = app.state.store
        # Claim per-paper check slot FIRST so a duplicate concurrent /check returns HTTP 409
        # immediately WITHOUT allocating a newer fetch_gen that would invalidate an active failover!
        with app.state.paper_check_lock:
            if pid in app.state.paper_checks:
                raise HTTPException(409, "该论文正在同步中，请稍候。")
            app.state.paper_checks.add(pid)
        try:
            with store.lock:
                reconcile_pending_deletes(store)
                cfg = store.data.get("config", {})
                if pid not in cfg.get("papers", []):
                    raise HTTPException(404, "未找到这篇监控论文。")
                if is_archived(cfg, pid):
                    raise HTTPException(400, "已归档论文已停止监控，如需同步请先恢复监控。")
                env = store.environment()
                with closing(connect_state_db(str(store.directory / "monitor.sqlite3"))) as db:
                    lifecycle_id = activate_paper_lifecycle(db, pid)
                    fetch_gen = allocate_fetch_generation(db, pid, expected_lifecycle_id=lifecycle_id)
                if fetch_gen is None:
                    raise HTTPException(404, "未找到这篇监控论文。")
                env["MONITOR_FETCH_GEN"] = str(fetch_gen)
                env["MONITOR_LIFECYCLE_ID"] = str(lifecycle_id)
            sync_result = sync_single_paper(pid, env, silent=payload.silent)
        finally:
            with app.state.paper_check_lock:
                app.state.paper_checks.discard(pid)
        updated_details = paper_details(pid)
        updated_monitor = next((m for m in state()["monitors"] if m["id"] == pid), None)
        fo = sync_result.get("account_failover") if isinstance(sync_result, dict) else None
        message = (
            f"原账号不可用，已自动切换至 {fo.get('to_label') or '备用账号'} 并完成同步。"
            if isinstance(fo, dict)
            else "已同步论文最新状态。"
        )
        return {
            "message": message,
            "paper_id": pid,
            "sync": sync_result,
            "monitor": updated_monitor,
            "details": updated_details,
        }

    @app.post("/api/monitors/{pid}/remove", dependencies=[Depends(require_admin)])
    def remove_monitor(pid: str, data: RemoveMonitorInput | None = None):
        payload = data or RemoveMonitorInput()
        store = app.state.store
        with store.lock:
            with settings_file_lock(store.directory, exclusive=True):
                reconcile_pending_deletes_unlocked(store)
                cfg = store.data.get("config", {})
                if pid not in cfg.get("papers", []):
                    raise HTTPException(404, "未找到这篇监控论文。")
                backup_data = copy.deepcopy(store.data)
                dbfile = store.directory / "monitor.sqlite3"
                # Phase 1 (Tx1): persist delete intent ONLY to freeze concurrent/in-flight writes
                # while keeping 100% of snapshots, timestamps, and score history intact.
                with closing(connect_state_db(str(dbfile))) as db:
                    mark_pending_paper_delete(db, pid, purge_snapshot=payload.purge_snapshot)
                try:
                    cfg["papers"] = [p for p in cfg["papers"] if p != pid]
                    cfg.get("paper_metadata", {}).pop(pid, None)
                    cfg.get("paper_accounts", {}).pop(pid, None)
                    cfg.get("paper_states", {}).pop(pid, None)
                    cfg.get("paper_failovers", {}).pop(pid, None)
                    if not cfg["papers"]:
                        store.data["enabled"] = False
                    # Atomic settings.enc replace while holding settings.lock (Level 1).
                    store.save_unlocked()
                except Exception:
                    # Roll back in-memory state and clear Tx1 delete intent: 0 history lost!
                    store.data = backup_data
                    store._snapshot_worker_fields()
                    try:
                        with closing(connect_state_db(str(dbfile))) as db:
                            clear_pending_paper_delete(db, pid)
                    except Exception:
                        pass
                    raise
                # Phase 2 (Tx2): settings.enc is durably updated; acquire Level 2
                # outbox_dispatch_lock BEFORE Tx2 so any worker past pre-transport verification
                # finishes its in-flight transport call before Tx2 commits and HTTP 200 returns.
                with outbox_dispatch_lock(dbfile):
                    with closing(connect_state_db(str(dbfile))) as db:
                        finalize_paper_delete(db, pid, purge_snapshot=payload.purge_snapshot)
            app.state.supervisor.restart()
        msg = "已永久移除论文及本地快照。" if payload.purge_snapshot else "已移除监控，本地历史记录仍保留。"
        return {"message": msg}

    @app.get("/api/events", dependencies=[Depends(require_admin)])
    def desktop_events(since_id: int = 0, limit: int = 50):
        dbfile = app.state.store.directory / "monitor.sqlite3"
        safe_since = max(0, int(since_id))
        if not dbfile.exists():
            return {
                "events": [],
                "latest_event_id": safe_since,
                "next_cursor": safe_since,
                "bootstrap_cursor": 0,
                "high_watermark": 0,
            }
        try:
            with closing(sqlite3.connect(f"file:{dbfile}?mode=ro", uri=True, timeout=2)) as db:
                return fetch_desktop_events(db, since_id=since_id, limit=limit)
        except sqlite3.Error:
            raise HTTPException(503, "Desktop events temporarily unavailable.")

    @app.get("/api/version/check", dependencies=[Depends(require_admin)])
    def version_check():
        return check_latest_release()

    @app.get("/api/notifications/channels", dependencies=[Depends(require_admin)])
    def list_notification_channels():
        with app.state.store.lock:
            cfg = app.state.store.data.get("config", {})
            channels = [mask_channel(ch) for ch in get_channels(cfg)]
        return {
            "channels": channels,
            "supported_types": [
                {"type": ctype, "label": CHANNEL_TYPE_LABELS[ctype]}
                for ctype in SUPPORTED_CHANNEL_TYPES
            ],
        }

    @app.post("/api/notifications/channels", dependencies=[Depends(require_admin)])
    def create_notification_channel(data: NotificationChannelCreate):
        ctype = data.type.strip().lower()
        try:
            normalized_cfg = validate_and_normalize_channel_config(ctype, data.config)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        now = time.time()
        name = data.name.strip() or CHANNEL_TYPE_LABELS.get(ctype, ctype)
        store = app.state.store
        with store.lock:
            def _mutate(store_data):
                cfg = store_data.setdefault("config", {})
                channels = ensure_channels_list(cfg)
                if len(channels) >= MAX_CHANNELS:
                    raise HTTPException(400, f"最多配置 {MAX_CHANNELS} 个通知渠道。")
                entry = {
                    "id": new_channel_id(ctype),
                    "type": ctype,
                    "name": name,
                    "enabled": bool(data.enabled),
                    "config": normalized_cfg,
                    "created_at": now,
                    "updated_at": now,
                }
                channels.append(entry)
                sync_legacy_feishu_fields(cfg)
                return mask_channel(entry)

            masked = commit_channel_config_change(store, _mutate)
            app.state.supervisor.restart()
        return {"message": "通知渠道已添加。", "channel": masked}

    @app.put("/api/notifications/channels/{channel_id}", dependencies=[Depends(require_admin)])
    def update_notification_channel(channel_id: str, data: NotificationChannelUpdate):
        store = app.state.store
        with store.lock:
            def _mutate(store_data):
                cfg = store_data.setdefault("config", {})
                channels = ensure_channels_list(cfg)
                target = next((ch for ch in channels if ch.get("id") == channel_id), None)
                if target is None:
                    raise HTTPException(404, "通知渠道不存在。")
                ctype = target["type"]
                try:
                    normalized_cfg = validate_and_normalize_channel_config(
                        ctype,
                        data.config,
                        existing=target.get("config") or {},
                        clear_secrets=data.clear_secrets,
                    )
                except ValueError as exc:
                    raise HTTPException(400, str(exc)) from None
                if data.name is not None:
                    target["name"] = data.name.strip() or CHANNEL_TYPE_LABELS.get(ctype, ctype)
                if data.enabled is not None:
                    target["enabled"] = bool(data.enabled)
                target["config"] = normalized_cfg
                target["updated_at"] = time.time()
                sync_legacy_feishu_fields(cfg)
                return mask_channel(target)

            masked = commit_channel_config_change(store, _mutate)
            app.state.supervisor.restart()
        return {"message": "通知渠道已更新。", "channel": masked}

    @app.delete("/api/notifications/channels/{channel_id}", dependencies=[Depends(require_admin)])
    def delete_notification_channel(channel_id: str):
        store = app.state.store
        with store.lock:
            def _mutate(store_data):
                cfg = store_data.setdefault("config", {})
                channels = ensure_channels_list(cfg)
                remaining = [ch for ch in channels if ch.get("id") != channel_id]
                if len(remaining) == len(channels):
                    raise HTTPException(404, "通知渠道不存在。")
                cfg["notification_channels"] = remaining
                sync_legacy_feishu_fields(cfg)
                return channel_id

            commit_channel_config_change(store, _mutate, deleted_channel_ids={channel_id})
            app.state.supervisor.restart()
        return {"message": "通知渠道已删除。", "id": channel_id}

    @app.post("/api/notifications/channels/{channel_id}/test", dependencies=[Depends(require_admin)])
    def test_notification_channel(channel_id: str):
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            target = next((ch for ch in get_channels(cfg) if ch.get("id") == channel_id), None)
            if target is None:
                raise HTTPException(404, "通知渠道不存在。")
            channel_copy = {**target, "config": dict(target.get("config") or {})}
            eff_lang = get_configured_locale(cfg)
        try:
            send_channel(
                channel_copy,
                make_test_message(channel_copy.get("name", ""), lang=eff_lang),
                verify_dns=channel_copy["type"] in {"webhook", "bark", "email"},
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        except NotificationDeliveryError as exc:
            status = 504 if exc.category == "timeout" else (400 if exc.category in {"config_error", "ssrf_blocked"} else 502)
            raise StructuredHTTPException(
                status,
                f"测试发送失败：{exc}",
                extra={"code": exc.category, "channel_type": exc.channel_type},
            ) from None
        return {"message": f"测试通知已通过「{channel_copy.get('name') or channel_copy['type']}」发送。"}

    @app.post("/api/notifications", dependencies=[Depends(require_admin)])
    def notifications(data: NotificationInput):
        store = app.state.store
        with store.lock:
            def _mutate(store_data):
                cfg = store_data.setdefault("config", {})
                webhook = data.webhook.strip() or cfg.get("webhook", "")
                if (webhook and not valid_webhook(webhook)) or (data.enabled and not webhook):
                    raise HTTPException(400, "请填写有效的飞书自定义机器人 Webhook。")
                feishu_secret = "" if data.clear_feishu_secret else (data.feishu_secret or cfg.get("feishu_secret", ""))
                cfg.update(webhook=webhook, feishu_enabled=data.enabled, feishu_secret=feishu_secret)
                sync_legacy_feishu_into_channels(cfg, webhook, feishu_secret, data.enabled)

            commit_channel_config_change(store, _mutate)
            app.state.supervisor.restart()
        return {"message": "通知设置已保存。"}

    @app.post("/api/notifications/test", dependencies=[Depends(require_admin)])
    def test_notifications_legacy():
        return test_feishu()

    def _save_venue_score_prefs(venue_id: str, data: VenueScorePrefsBody):
        venue = canonical_venue(venue_id)
        if not venue:
            raise HTTPException(400, "请提供有效的会议标识。")
        primary = normalize_field_key(data.primary_field) if data.primary_field and data.primary_field.strip() else None
        hidden = list(dict.fromkeys(
            normalize_field_key(f) for f in data.hidden_fields if isinstance(f, str) and f.strip()
        ))
        if primary and primary in hidden:
            hidden = [f for f in hidden if f != primary]
        store = app.state.store
        with store.lock:
            cfg = store.data.setdefault("config", {})
            prefs = cfg.setdefault("venue_score_prefs", {})
            if primary is None and not hidden:
                prefs.pop(venue, None)
                saved = {"primary_field": None, "hidden_fields": []}
            else:
                saved = {"primary_field": primary, "hidden_fields": hidden}
                prefs[venue] = saved
            store.save()
        return {"message": "会议评分字段设置已保存。", "venue_id": venue, "prefs": saved}

    @app.get("/api/venues/score-prefs", dependencies=[Depends(require_admin)])
    def get_venue_score_prefs():
        with app.state.store.lock:
            prefs = dict(app.state.store.data.get("config", {}).get("venue_score_prefs", {}))
        return {"venue_score_prefs": prefs}

    @app.post("/api/venues/score-prefs", dependencies=[Depends(require_admin)])
    def save_venue_score_prefs_post(data: VenueScorePrefsInput):
        return _save_venue_score_prefs(data.venue_id, data)

    @app.put("/api/venues/{venue_id:path}/score-prefs", dependencies=[Depends(require_admin)])
    def save_venue_score_prefs_put(venue_id: str, data: VenueScorePrefsBody):
        return _save_venue_score_prefs(venue_id, data)

    @app.post("/api/reminders", dependencies=[Depends(require_admin)])
    def reminders(data: ReminderInput):
        store = app.state.store
        with store.lock:
            store.data.setdefault("config", {})["reminders"] = data.model_dump()
            store.save()
        # The worker reads these local settings every tick; avoid another OpenReview check.
        return {"message": "节点提醒已保存，将在下一次提醒检查时生效。"}

    @app.post("/api/runtime", dependencies=[Depends(require_admin)])
    def runtime(data: RuntimeInput):
        store = app.state.store
        restart_needed = False
        with store.lock:
            cfg = store.data.setdefault("config", {})
            if data.interval is not None:
                if cfg.get("interval") != data.interval:
                    cfg["interval"] = data.interval
                    restart_needed = True
            if data.language is not None:
                cfg["language"] = data.language
            if data.interval is None and data.language is None:
                raise HTTPException(400, "No runtime settings provided.")
            store.save()
            if restart_needed:
                app.state.supervisor.restart()
            eff_lang = get_configured_locale(cfg)
        return {
            "message": "检查间隔已更新。" if data.interval is not None else "语言设置已保存。",
            "interval": cfg.get("interval", 300),
            "language": cfg.get("language"),
            "effective_language": eff_lang,
        }

    @app.get("/api/settings", dependencies=[Depends(require_admin)])
    def get_settings():
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            return {
                "language": cfg.get("language"),
                "effective_language": get_configured_locale(cfg),
                "supported_locales": list(SUPPORTED_LOCALES),
                "interval": cfg.get("interval", 300),
                "reminders": reminder_settings(cfg),
            }

    @app.patch("/api/settings", dependencies=[Depends(require_admin)])
    @app.put("/api/settings", dependencies=[Depends(require_admin)])
    def patch_settings(data: SettingsPatchInput):
        store = app.state.store
        restart_needed = False
        with store.lock:
            cfg = store.data.setdefault("config", {})
            if data.language is not None:
                cfg["language"] = data.language
            if data.interval is not None and cfg.get("interval") != data.interval:
                cfg["interval"] = data.interval
                restart_needed = True
            store.save()
            if restart_needed:
                app.state.supervisor.restart()
            eff_lang = get_configured_locale(cfg)
            saved_lang = cfg.get("language")
            saved_interval = cfg.get("interval", 300)
        return {
            "message": "设置已更新。",
            "language": saved_lang,
            "effective_language": eff_lang,
            "interval": saved_interval,
        }

    @app.post("/api/settings", dependencies=[Depends(require_admin)], deprecated=True)
    def save_settings(data: MonitorSettings, response: Response):
        """Legacy bulk settings endpoint kept for compatibility; prefer granular /api/monitors, /api/accounts, /api/notifications, and /api/runtime."""
        response.headers["Deprecation"] = "true"
        store = app.state.store
        with store.lock:
            old = store.data.get("config", {})
            try:
                papers = list(dict.fromkeys(paper_id(p) for p in data.papers if p.strip()))
            except ValueError:
                raise HTTPException(400, "论文链接或 ID 格式不正确") from None
            if not papers:
                raise HTTPException(400, "至少添加一篇论文")
            if len(papers) > TOTAL_LIMIT:
                raise HTTPException(400, f"论文总数超过上限（{TOTAL_LIMIT} 篇）")
            webhook = data.webhook.strip() or old.get("webhook", "")
            if not valid_webhook(webhook):
                raise HTTPException(400, "请填写有效的飞书自定义机器人 Webhook")
            username = "" if data.clear_credentials else data.username.strip()
            password = "" if data.clear_credentials else (data.password or old.get("password", ""))
            if bool(username) != bool(password):
                raise HTTPException(400, "OpenReview 账号和密码必须同时填写，或同时清除")
            def _mutate_legacy_settings(store_data):
                cur_old = store_data.get("config", {})
                feishu_secret = "" if data.clear_feishu_secret else (data.feishu_secret or cur_old.get("feishu_secret", ""))
                cfg = {**cur_old, "papers": papers, "interval": data.interval, "webhook": webhook,
                       "feishu_secret": feishu_secret,
                       "username": username, "password": password}
                if data.language is not None:
                    cfg["language"] = data.language
                sync_legacy_feishu_into_channels(cfg, webhook, feishu_secret, bool(cfg.get("feishu_enabled", True)))
                store_data.update(config=cfg, enabled=True)

            commit_channel_config_change(store, _mutate_legacy_settings)
            app.state.supervisor.restart()
        return {"message": "设置已保存，监控已启动"}

    @app.post("/api/test-feishu", dependencies=[Depends(require_admin)])
    def test_feishu():
        with app.state.store.lock:
            if not app.state.store.data.get("config", {}).get("webhook"):
                raise HTTPException(400, "请先保存飞书机器人设置")
            env = app.state.store.environment()
            # An explicit test uses the saved source even while automatic notifications are paused.
            env["FEISHU_WEBHOOK_URL"] = app.state.store.data["config"]["webhook"]
        try:
            result = _run_tracked_subprocess(
                build_subcommand("worker", "app.feishu_worker", "--test-notification"),
                env=env,
                timeout=30,
                text=False,
            )
        except subprocess.TimeoutExpired:
            raise HTTPException(502, "飞书请求超时，请检查服务器网络") from None
        if result.returncode:
            raise HTTPException(502, "飞书发送失败，请检查 Webhook、签名密钥、关键词和 IP 白名单")
        return {"message": "测试通知已发送，请到飞书群查看"}

    @app.post("/api/{action}", dependencies=[Depends(require_admin)])
    def control(action: str):
        if action not in {"pause", "resume", "check-now", "toggle"}:
            raise HTTPException(404)
        store = app.state.store
        with store.lock:
            cfg = store.data.get("config", {})
            if action == "toggle":
                if store.data.get("enabled"):
                    target_enabled = False
                else:
                    if not cfg.get("papers"):
                        raise HTTPException(400, "请先添加监控论文。")
                    if not active_papers(cfg):
                        raise HTTPException(400, "当前没有监控中的论文，请先添加或恢复论文。")
                    target_enabled = True
                store.data["enabled"] = target_enabled
                store.save()
                app.state.supervisor.restart()
                return {
                    "enabled": target_enabled,
                    "message": "监控已启动，正在检查" if target_enabled else "监控已暂停",
                }
            if not cfg.get("papers"):
                raise HTTPException(400, "请先添加监控论文。")
            if action in {"resume", "check-now"} and not active_papers(cfg):
                raise HTTPException(400, "当前没有监控中的论文，请先添加或恢复论文。")
            store.data["enabled"] = action != "pause"
            store.save()
            app.state.supervisor.restart()
            enabled_now = bool(store.data["enabled"])
        return {"enabled": enabled_now, "message": "监控已暂停" if action == "pause" else "监控已启动，正在检查"}

    return app


app = create_app()
