"""Automatic, rate-limit-safe account failover for monitored OpenReview papers.

Never log credentials, tokens, TOTP secrets, response bodies or review text.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from .monitor_accounts import persist_paper_failover, read_settings_payload
from .openreview_sessions import POOL, _normalize_account_meta
from .paper_details import note_kind
from .paper_lifecycle import is_archived

log = logging.getLogger("monitor")

NEGATIVE_COOLDOWN_SECONDS = 1800  # 30 minutes
FAILOVER_ERROR_CATEGORIES = frozenset({"mfa_required", "authentication", "permission"})
EXCLUDED_ERROR_CATEGORIES = frozenset({
    "network",
    "timeout",
    "upstream",
    "rate_limit",
    "client_version",
    "not_found",
    "invalid_response",
    "invalid_data",
    "internal",
})
PROTECTED_NOTE_KINDS = ("review", "meta_review", "decision")


def initialize(db):
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS failover_cooldowns (
            paper TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            cooldown_until REAL NOT NULL,
            updated_at REAL NOT NULL
        );
        """
    )


def clear_failover_cooldown(db, pid):
    if db is None:
        return
    try:
        db.execute("DELETE FROM failover_cooldowns WHERE paper=?", (pid,))
    except sqlite3.OperationalError:
        pass


def is_failover_eligible_error(error):
    """Only trigger failover on auth/session/permission failures, never transient errors."""
    if not isinstance(error, dict):
        return False
    category = error.get("category")
    if category in EXCLUDED_ERROR_CATEGORIES:
        return False
    if category in FAILOVER_ERROR_CATEGORIES:
        return True
    return error.get("http_status") in {401, 403}


def _protected_note_ids(pid, snapshot):
    by_kind = {kind: set() for kind in PROTECTED_NOTE_KINDS}
    if not isinstance(snapshot, dict):
        return by_kind
    for nid, note in snapshot.items():
        if nid == pid or not isinstance(note, dict):
            continue
        kind = note_kind(note)
        if kind in by_kind:
            by_kind[kind].add(nid)
    return by_kind


def validate_failover_snapshot(pid, candidate_snapshot, previous_snapshot=None):
    """Ensure candidate snapshot is valid and never downgrades existing review visibility."""
    if (
        not isinstance(candidate_snapshot, dict)
        or pid not in candidate_snapshot
        or not all(
            isinstance(note, dict) and note.get("id") == nid
            for nid, note in candidate_snapshot.items()
        )
    ):
        return False, "invalid_snapshot"

    if not isinstance(previous_snapshot, dict) or not previous_snapshot:
        return True, "ok"

    prev_by_kind = _protected_note_ids(pid, previous_snapshot)
    prev_all = set().union(*prev_by_kind.values())
    if not prev_all:
        return True, "ok"

    cand_by_kind = _protected_note_ids(pid, candidate_snapshot)
    cand_all = set().union(*cand_by_kind.values())

    if len(cand_all) < len(prev_all):
        return False, "review_count_drop"
    if not prev_all.issubset(cand_all):
        return False, "missing_known_reviews"
    for kind in PROTECTED_NOTE_KINDS:
        if len(cand_by_kind[kind]) < len(prev_by_kind[kind]) or not prev_by_kind[kind].issubset(cand_by_kind[kind]):
            return False, f"missing_{kind}"
    return True, "ok"


def compute_candidates_fingerprint(accounts_map, current_account_id, session_cache, now, *, pool=None):
    """Compute a secret-free fingerprint over all other configured accounts and their session states."""
    pool = pool or POOL
    cache = session_cache if isinstance(session_cache, dict) else {}
    global_nb = float(cache.get("global_login_not_before", 0) or 0)
    sessions = cache.get("sessions") or {}
    acct_metas = cache.get("accounts") or {}
    pending_map = cache.get("pending") or {}

    items = []
    for aid in sorted(accounts_map or {}):
        if aid == current_account_id:
            continue
        account = accounts_map[aid] or {}
        username = account.get("username") or ""
        password = account.get("password") or ""
        if not username or not password:
            continue
        cred_key = pool.credential_key(username, password)
        totp_secret = account.get("totp_secret") or ""
        totp_digest = hashlib.sha256(totp_secret.encode()).hexdigest()[:12] if totp_secret else ""
        saved = sessions.get(cred_key)
        has_valid_session = bool(
            isinstance(saved, dict) and float(saved.get("expires", 0) or 0) > now + 60
        )
        token_digest = (
            hashlib.sha256(saved["token"].encode()).hexdigest()[:12]
            if has_valid_session and isinstance(saved.get("token"), str)
            else ""
        )
        meta = _normalize_account_meta(acct_metas.get(cred_key))
        pending = pending_map.get(cred_key)
        has_pending = bool(isinstance(pending, dict) and float(pending.get("expires", 0) or 0) > now)
        login_nb = max(global_nb, meta["login_not_before"])
        items.append({
            "aid": aid,
            "cred": cred_key[:16],
            "totp": totp_digest,
            "valid_session": has_valid_session,
            "tok": token_digest,
            "mfa_required": meta["mfa_required"],
            "has_mfa": meta["has_mfa"],
            "pending": has_pending,
            "login_cooled": login_nb > now,
            "totp_cooled": meta["totp_cooldown_until"] > now,
        })

    canonical_payload = json.dumps(
        {
            "current": current_account_id,
            "global_cooled": global_nb > now,
            "candidates": items,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_payload.encode()).hexdigest()


def plan_failover_candidates(config, current_account_id, session_cache, now, *, pool=None):
    """Order candidate identities into Tier 1 (cached session), Tier 2 (safe login), Tier 3 (public)."""
    pool = pool or POOL
    cfg = config if isinstance(config, dict) else {}
    accounts = cfg.get("accounts") or {}
    default_id = cfg.get("default_account_id")
    cache = session_cache if isinstance(session_cache, dict) else {}
    sessions = cache.get("sessions") or {}
    acct_metas = cache.get("accounts") or {}
    pending_map = cache.get("pending") or {}
    global_nb = float(cache.get("global_login_not_before", 0) or 0)

    tier1 = []
    tier2 = []

    for aid, account in accounts.items():
        if aid == current_account_id or not isinstance(account, dict):
            continue
        username = account.get("username") or ""
        password = account.get("password") or ""
        if not username or not password:
            continue
        cred_key = pool.credential_key(username, password)
        saved = sessions.get(cred_key)
        is_default = aid == default_id

        # Tier 1: already has a valid unexpired session in openreview-sessions.enc (0 /login calls).
        if isinstance(saved, dict) and float(saved.get("expires", 0) or 0) > now + 60:
            tier1.append({
                "tier": 1,
                "account_id": aid,
                "username": username,
                "password": password,
                "allow_login": False,
                "expires_at": float(saved["expires"]),
                "is_default": is_default,
            })
            continue

        # Tier 2: safe non-circuit-broken, non-cooled-down accounts only (never send /login for manual 2FA).
        meta = _normalize_account_meta(acct_metas.get(cred_key))
        pending = pending_map.get(cred_key)
        has_pending = bool(isinstance(pending, dict) and float(pending.get("expires", 0) or 0) > now)
        if meta["mfa_required"] or has_pending:
            continue
        if max(global_nb, meta["login_not_before"]) > now:
            continue
        if meta["totp_cooldown_until"] > now:
            continue
        totp_secret = account.get("totp_secret") or None
        if meta["has_mfa"]:
            if not totp_secret:
                continue
            if pool._eligible_totp_code(meta, totp_secret, now) is None:
                continue
        tier2.append({
            "tier": 2,
            "account_id": aid,
            "username": username,
            "password": password,
            "allow_login": True,
            "is_default": is_default,
            "has_mfa": meta["has_mfa"],
        })

    tier1.sort(key=lambda c: (-c["expires_at"], not c["is_default"], c["account_id"]))
    tier2.sort(key=lambda c: (not c["is_default"], c["has_mfa"], c["account_id"]))

    tier3 = []
    if current_account_id is not None:
        tier3.append({
            "tier": 3,
            "account_id": None,
            "username": None,
            "password": None,
            "allow_login": False,
            "is_default": False,
        })

    return tier1 + tier2 + tier3


def _in_negative_cooldown(db, pid, current_account_id, fingerprint, now):
    if db is None:
        return False
    acct_str = "" if current_account_id is None else str(current_account_id)
    try:
        row = db.execute(
            "SELECT account_id, fingerprint, cooldown_until FROM failover_cooldowns WHERE paper=?",
            (pid,),
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    if not row:
        return False
    saved_acct, saved_fp, until = row
    return saved_acct == acct_str and saved_fp == fingerprint and float(until) > now


def _record_negative_cooldown(
    db,
    pid,
    current_account_id,
    fingerprint,
    now,
    cooldown_seconds,
    *,
    fetch_gen=None,
    lifecycle_id=None,
):
    if db is None:
        return
    acct_str = "" if current_account_id is None else str(current_account_id)
    try:
        from .feishu_worker import is_fetch_generation_current
        started_tx = False
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
            started_tx = True
        try:
            if not is_fetch_generation_current(
                db,
                pid,
                fetch_gen,
                expected_lifecycle_id=lifecycle_id,
            ):
                if started_tx:
                    db.commit()
                return
            db.execute(
                "INSERT OR REPLACE INTO failover_cooldowns"
                "(paper, account_id, fingerprint, cooldown_until, updated_at) VALUES (?, ?, ?, ?, ?)",
                (pid, acct_str, fingerprint, float(now) + float(cooldown_seconds), float(now)),
            )
            if started_tx:
                db.commit()
        except Exception:
            if started_tx and db.in_transaction:
                db.rollback()
            raise
    except sqlite3.OperationalError:
        pass


def _load_previous_snapshot(db, pid):
    if db is None:
        return None
    try:
        row = db.execute("SELECT body FROM snapshots WHERE paper=?", (pid,)).fetchone()
        if row and row[0]:
            parsed = json.loads(row[0])
            return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None
    return None


def attempt_account_failover(
    db,
    pid,
    error,
    *,
    fetcher,
    directory=None,
    pool=None,
    now=None,
    cooldown_seconds=NEGATIVE_COOLDOWN_SECONDS,
    max_probe_seconds=60.0,
    fetch_gen=None,
    lifecycle_id=None,
):
    """Probe alternative accounts in strict tier order and atomically switch on success.

    Returns a dict with snapshot/client/root/account_id/tier/failover when switched,
    or None if ineligible, in cooldown, superseded by a newer fetch_gen/tombstone, or no
    candidate passes the visibility guard.
    """
    from .feishu_worker import hold_paper_commit_lock, is_fetch_generation_current

    if not is_failover_eligible_error(error):
        return None
    if not is_fetch_generation_current(
        db,
        pid,
        fetch_gen,
        expected_lifecycle_id=lifecycle_id,
        require_latest_gen=True,
    ):
        return None

    target_dir = directory if directory is not None else os.getenv("MONITOR_SETTINGS_DIR")
    if not target_dir:
        return None
    root = Path(target_dir)
    if not (root / "settings.key").exists() or not (root / "settings.enc").exists():
        return None

    pool = pool or POOL
    fixed_now = now is not None
    check_now = float(now) if fixed_now else pool.clock()

    try:
        data, _ = read_settings_payload(root, locked=True)
    except Exception:
        return None
    cfg = data.get("config")
    if not isinstance(cfg, dict):
        return None
    if pid not in cfg.get("papers", []) or is_archived(cfg, pid):
        return None

    assignments = cfg.get("paper_accounts") or {}
    if pid not in assignments:
        return None
    current_account_id = assignments.get(pid)
    accounts = cfg.get("accounts") or {}

    session_cache = pool._read_cache(str(root))
    pre_fp = compute_candidates_fingerprint(
        accounts, current_account_id, session_cache, check_now, pool=pool
    )
    if _in_negative_cooldown(db, pid, current_account_id, pre_fp, check_now):
        log.info("Skipping account failover probe for %s; negative probe cooldown active", pid)
        return None

    previous_snapshot = _load_previous_snapshot(db, pid)
    candidates = plan_failover_candidates(
        cfg, current_account_id, session_cache, check_now, pool=pool
    )

    deadline = time.monotonic() + max_probe_seconds if max_probe_seconds else None
    global_tier2_blocked = False

    for cand in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            log.warning("Stopping failover probe for %s; probe time budget reached", pid)
            break
        if cand["tier"] == 2:
            if global_tier2_blocked:
                continue
            live_cache = pool._read_cache(str(root))
            probe_now = check_now if fixed_now else pool.clock()
            if float(live_cache.get("global_login_not_before", 0) or 0) > probe_now:
                global_tier2_blocked = True
                continue
        try:
            snapshot, client, root_note = fetcher(
                pid,
                (cand["username"], cand["password"]),
                cand["allow_login"],
            )
        except Exception as exc:
            log.info(
                "Failover tier-%s candidate unavailable for %s (%s)",
                cand["tier"],
                pid,
                getattr(exc, "category", type(exc).__name__),
            )
            continue

        valid, guard_reason = validate_failover_snapshot(pid, snapshot, previous_snapshot)
        if not valid:
            log.info(
                "Failover tier-%s candidate rejected by visibility guard for %s (%s)",
                cand["tier"],
                pid,
                guard_reason,
            )
            continue

        if not is_fetch_generation_current(
            db,
            pid,
            fetch_gen,
            expected_lifecycle_id=lifecycle_id,
            require_latest_gen=True,
        ):
            log.info("Failover aborted for %s; fetch generation %s superseded/tombstoned", pid, fetch_gen)
            return None

        switched_ts = check_now if fixed_now else pool.clock()
        failover_meta = persist_paper_failover(
            root,
            pid,
            expected_from_account_id=current_account_id,
            to_account_id=cand["account_id"],
            reason=error.get("category") or "authentication",
            switched_at=switched_ts,
            commit_lock=(
                (lambda: hold_paper_commit_lock(db, pid, fetch_gen, expected_lifecycle_id=lifecycle_id))
                if db is not None
                else None
            ),
        )
        if failover_meta is None:
            log.info("Failover not persisted for %s; paper, lifecycle, or account assignment changed concurrently", pid)
            return None

        if db is not None:
            started_tx = False
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
                started_tx = True
            try:
                if is_fetch_generation_current(db, pid, fetch_gen, expected_lifecycle_id=lifecycle_id):
                    clear_failover_cooldown(db, pid)
                if started_tx:
                    db.commit()
            except Exception:
                if started_tx and db.in_transaction:
                    db.rollback()
                raise
        return {
            "snapshot": snapshot,
            "client": client,
            "root": root_note,
            "account_id": cand["account_id"],
            "tier": cand["tier"],
            "failover": failover_meta,
        }

    # No candidate succeeded: record negative cooldown using post-probe session state fingerprint.
    end_now = check_now if fixed_now else pool.clock()
    post_cache = pool._read_cache(str(root))
    post_fp = compute_candidates_fingerprint(
        accounts, current_account_id, post_cache, end_now, pool=pool
    )
    _record_negative_cooldown(
        db,
        pid,
        current_account_id,
        post_fp,
        end_now,
        cooldown_seconds,
        fetch_gen=fetch_gen,
        lifecycle_id=lifecycle_id,
    )
    return None
