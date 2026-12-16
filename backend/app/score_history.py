"""Persistent score history timeline and trajectory aggregation per review & field."""
from __future__ import annotations

import json
import math
import sqlite3
import time
from typing import Any

from .paper_details import note_kind, score_scale
from .score_parser import analyze_notes_scores, normalize_field_key

_CLOCK_SKEW_TOLERANCE_SECONDS = 300.0
_BATCH_GROUP_WINDOW_SECONDS = 5.0


def _ensure_columns(db) -> None:
    cols = {row[1] for row in db.execute("PRAGMA table_info(score_history)").fetchall()}
    if "time_source" not in cols:
        try:
            db.execute("ALTER TABLE score_history ADD COLUMN time_source TEXT NOT NULL DEFAULT 'sync'")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise


def _has_time_source_column(db) -> bool:
    try:
        cols = {row[1] for row in db.execute("PRAGMA table_info(score_history)").fetchall()}
        return "time_source" in cols
    except sqlite3.OperationalError:
        return False


def _timestamp_ms_to_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value) / 1000.0


def resolve_note_event_timestamp(
    note: dict[str, Any] | None,
    *,
    change_type: str,
    note_existed_before: bool = False,
    fallback_ts: float | None = None,
) -> tuple[float, str]:
    """Resolve the real OpenReview timestamp (seconds) and provenance for a score event.

    Returns ``(timestamp_seconds, time_source)`` where ``time_source`` is:
      - ``"openreview"``: authoritative OpenReview timestamp for this event
        (``tcdate``/``cdate`` for initial review submission, ``tmdate``/``mdate`` for edits)
      - ``"openreview_fallback"``: secondary OpenReview timestamp when the preferred pair is absent
      - ``"sync"``: local sync/fallback timestamp when the note has no usable OpenReview timestamps
    """
    note_dict = note if isinstance(note, dict) else {}
    use_modification_first = (change_type == "updated") or note_existed_before
    primary_keys = ("tmdate", "mdate") if use_modification_first else ("tcdate", "cdate")
    secondary_keys = ("tcdate", "cdate") if use_modification_first else ("tmdate", "mdate")

    for key in primary_keys:
        ts = _timestamp_ms_to_seconds(note_dict.get(key))
        if ts is not None:
            return ts, "openreview"
    for key in secondary_keys:
        ts = _timestamp_ms_to_seconds(note_dict.get(key))
        if ts is not None:
            return ts, "openreview_fallback"

    return float(time.time() if fallback_ts is None else fallback_ts), "sync"


def _compute_backfill_updates(
    rows: list[dict[str, Any]],
    snapshot: dict[str, Any] | None,
) -> dict[int, tuple[float, str]]:
    """Compute safe timestamp backfills for legacy sync-timed score_history rows."""
    if not rows or not isinstance(snapshot, dict) or not snapshot:
        return {}

    by_review: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_review.setdefault(row["review_id"], []).append(row)

    updates: dict[int, tuple[float, str]] = {}
    for review_id, rev_rows in by_review.items():
        note = snapshot.get(review_id)
        if not isinstance(note, dict):
            continue

        creation_ts = None
        for key in ("tcdate", "cdate"):
            creation_ts = _timestamp_ms_to_seconds(note.get(key))
            if creation_ts is not None:
                break

        mod_ts = None
        for key in ("tmdate", "mdate"):
            mod_ts = _timestamp_ms_to_seconds(note.get(key))
            if mod_ts is not None:
                break

        if creation_ts is None and mod_ts is None:
            continue

        initial_rows = [r for r in rev_rows if r["change_type"] == "initial"]
        updated_rows = [r for r in rev_rows if r["change_type"] == "updated"]
        effective_ts = {r["id"]: float(r["recorded_at"]) for r in rev_rows}

        if initial_rows:
            min_init_ts = min(float(r["recorded_at"]) for r in initial_rows)
            first_init_batch = [
                r for r in initial_rows
                if abs(float(r["recorded_at"]) - min_init_ts) <= _BATCH_GROUP_WINDOW_SECONDS
            ]
            for r in first_init_batch:
                source = r.get("time_source") or "sync"
                if source == "openreview":
                    continue
                if creation_ts is not None:
                    updates[r["id"]] = (creation_ts, "openreview")
                    effective_ts[r["id"]] = creation_ts
                elif (
                    source == "sync"
                    and mod_ts is not None
                    and not updated_rows
                    and mod_ts <= float(r["recorded_at"]) + _CLOCK_SKEW_TOLERANCE_SECONDS
                ):
                    updates[r["id"]] = (mod_ts, "openreview_fallback")
                    effective_ts[r["id"]] = mod_ts

        if updated_rows and mod_ts is not None:
            max_upd_ts = max(float(r["recorded_at"]) for r in updated_rows)
            latest_upd_batch = [
                r for r in updated_rows
                if abs(float(r["recorded_at"]) - max_upd_ts) <= _BATCH_GROUP_WINDOW_SECONDS
            ]
            if latest_upd_batch and all((r.get("time_source") or "sync") == "sync" for r in latest_upd_batch):
                latest_ids = {r["id"] for r in latest_upd_batch}
                earlier_ts = [effective_ts[r["id"]] for r in rev_rows if r["id"] not in latest_ids]
                prev_max_ts = max(earlier_ts) if earlier_ts else None
                if (
                    mod_ts <= max_upd_ts + _CLOCK_SKEW_TOLERANCE_SECONDS
                    and (prev_max_ts is None or mod_ts >= prev_max_ts)
                ):
                    for r in latest_upd_batch:
                        updates[r["id"]] = (mod_ts, "openreview")
                        effective_ts[r["id"]] = mod_ts

    return updates


def backfill_score_history_timestamps(
    db,
    pid: str,
    snapshot: dict[str, Any] | None,
) -> int:
    """Backfill legacy sync-timed score_history rows for a paper from its OpenReview snapshot.

    Caller owns transaction boundaries (does not call db.commit() itself).
    """
    if db is None or not snapshot:
        return 0
    if not _has_time_source_column(db):
        return 0
    try:
        pending = db.execute(
            "SELECT 1 FROM score_history WHERE paper = ? AND time_source != 'openreview' LIMIT 1",
            (pid,),
        ).fetchone()
        if not pending:
            return 0
        raw_rows = db.execute(
            """SELECT id, recorded_at, review_id, change_type, time_source
               FROM score_history
               WHERE paper = ?
               ORDER BY recorded_at ASC, id ASC""",
            (pid,),
        ).fetchall()
    except sqlite3.OperationalError:
        return 0

    rows = [
        {
            "id": int(r[0]),
            "recorded_at": float(r[1]),
            "review_id": r[2],
            "change_type": r[3],
            "time_source": r[4] or "sync",
        }
        for r in raw_rows
    ]
    updates = _compute_backfill_updates(rows, snapshot)
    for row_id, (new_ts, new_source) in updates.items():
        db.execute(
            "UPDATE score_history SET recorded_at = ?, time_source = ? WHERE id = ?",
            (new_ts, new_source, row_id),
        )
    return len(updates)


def backfill_all_score_history_timestamps(db) -> int:
    """Backfill legacy score_history rows for all papers that have saved snapshots."""
    if db is None:
        return 0
    try:
        papers = [
            row[0]
            for row in db.execute(
                "SELECT DISTINCT paper FROM score_history WHERE time_source != 'openreview'"
            ).fetchall()
        ]
    except sqlite3.OperationalError:
        return 0
    if not papers:
        return 0

    total = 0
    for pid in papers:
        try:
            snap_row = db.execute("SELECT body FROM snapshots WHERE paper = ?", (pid,)).fetchone()
        except sqlite3.OperationalError:
            return total
        if not snap_row:
            continue
        try:
            snapshot = json.loads(snap_row[0])
        except (TypeError, ValueError):
            continue
        from .feishu_worker import hydrate_snapshot_timestamps
        snapshot = hydrate_snapshot_timestamps(db, pid, snapshot)
        total += backfill_score_history_timestamps(db, pid, snapshot)
    return total


def initialize(db) -> None:
    db.execute(
        """CREATE TABLE IF NOT EXISTS score_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paper TEXT NOT NULL,
            recorded_at REAL NOT NULL,
            review_id TEXT NOT NULL,
            reviewer TEXT NOT NULL,
            field TEXT NOT NULL,
            label TEXT NOT NULL,
            role TEXT NOT NULL,
            old_numeric REAL,
            new_numeric REAL,
            old_raw TEXT,
            new_raw TEXT,
            scale_max REAL,
            change_type TEXT NOT NULL,
            time_source TEXT NOT NULL DEFAULT 'sync'
        )"""
    )
    _ensure_columns(db)
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_score_history_paper_time "
        "ON score_history(paper, recorded_at DESC, id DESC)"
    )
    backfill_all_score_history_timestamps(db)
    db.commit()


def _reviewer_label(note: dict[str, Any], fallback: str) -> str:
    signatures = note.get("signatures") or []
    return " · ".join(str(s).split("/")[-1].replace("_", " ") for s in signatures) or fallback


def _parse_review_pair(
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    schemas=None,
    venue_prefs=None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    schema_map = schemas or {}
    before_snap = before or {}
    old_parsed: dict[str, Any] = {}
    new_parsed: dict[str, Any] = {}
    for target_kind in ("review", "ai_review"):
        combined = []
        for prefix, snap in (("old:", before_snap), ("new:", after)):
            for nid, note in snap.items():
                if note_kind(note) == target_kind:
                    combined.append({**note, "id": prefix + nid})
        if not combined:
            continue
        analysis = analyze_notes_scores(
            combined,
            schema_fields=schema_map.get(target_kind),
            venue_prefs=venue_prefs,
            log_diagnostics=False,
        )
        for key, value in analysis["per_note"].items():
            if key.startswith("old:"):
                old_parsed[key[4:]] = value
            elif key.startswith("new:"):
                new_parsed[key[4:]] = value
    return old_parsed, new_parsed


def _extract_tracked_items(info: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Return map of normalized field -> {field, label, role, numeric, raw, scale_max}."""
    if not info:
        return {}
    items: dict[str, dict[str, Any]] = {}
    primary = info.get("score")
    if primary and primary.get("numeric") is not None:
        norm = primary.get("normalized_field") or normalize_field_key(primary.get("field", ""))
        items[norm] = {
            "field": norm,
            "label": str(primary.get("label") or norm),
            "role": "primary",
            "numeric": float(primary["numeric"]),
            "raw": str(primary.get("raw") if primary.get("raw") is not None else primary["numeric"]),
            "scale_max": score_scale(primary),
        }
    for dim in info.get("dimensions") or []:
        if dim.get("numeric") is None:
            continue
        norm = dim.get("normalized_field") or normalize_field_key(dim.get("field", ""))
        if norm in items:
            continue
        items[norm] = {
            "field": norm,
            "label": str(dim.get("label") or norm),
            "role": "subscore",
            "numeric": float(dim["numeric"]),
            "raw": str(dim.get("raw") if dim.get("raw") is not None else dim["numeric"]),
            "scale_max": score_scale(dim),
        }
    return items


def record_snapshot_score_changes(
    db,
    pid: str,
    before: dict[str, Any] | None,
    after: dict[str, Any],
    *,
    schemas=None,
    venue_prefs=None,
    recorded_at: float | None = None,
) -> list[dict[str, Any]]:
    """Compare before/after snapshots and insert initial/updated rows into score_history.

    Caller owns transaction boundaries (does not call db.commit() itself).
    """
    fallback_ts = float(time.time() if recorded_at is None else recorded_at)
    has_time_source = _has_time_source_column(db)
    old_parsed, new_parsed = _parse_review_pair(before, after, schemas=schemas, venue_prefs=venue_prefs)
    inserted: list[dict[str, Any]] = []

    for nid in sorted(after):
        note = after[nid]
        if note_kind(note) not in {"review", "ai_review"}:
            continue
        reviewer = _reviewer_label(note, nid)
        note_existed_before = bool(before and nid in before)
        old_items = _extract_tracked_items(old_parsed.get(nid))
        new_items = _extract_tracked_items(new_parsed.get(nid))
        for field_key, new_item in new_items.items():
            old_item = old_items.get(field_key)
            if old_item is None:
                change_type = "initial"
                old_numeric = None
                old_raw = None
            elif old_item["numeric"] != new_item["numeric"]:
                change_type = "updated"
                old_numeric = old_item["numeric"]
                old_raw = old_item["raw"]
            else:
                continue

            event_ts, time_source = resolve_note_event_timestamp(
                note,
                change_type=change_type,
                note_existed_before=note_existed_before,
                fallback_ts=fallback_ts,
            )

            row = {
                "paper": pid,
                "recorded_at": event_ts,
                "review_id": nid,
                "reviewer": reviewer,
                "field": field_key,
                "label": new_item["label"],
                "role": new_item["role"],
                "old_numeric": old_numeric,
                "new_numeric": new_item["numeric"],
                "old_raw": old_raw,
                "new_raw": new_item["raw"],
                "scale_max": new_item["scale_max"],
                "change_type": change_type,
                "time_source": time_source,
            }
            if has_time_source:
                db.execute(
                    """INSERT INTO score_history (
                        paper, recorded_at, review_id, reviewer, field, label, role,
                        old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type,
                        time_source
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row["paper"],
                        row["recorded_at"],
                        row["review_id"],
                        row["reviewer"],
                        row["field"],
                        row["label"],
                        row["role"],
                        row["old_numeric"],
                        row["new_numeric"],
                        row["old_raw"],
                        row["new_raw"],
                        row["scale_max"],
                        row["change_type"],
                        row["time_source"],
                    ),
                )
            else:
                db.execute(
                    """INSERT INTO score_history (
                        paper, recorded_at, review_id, reviewer, field, label, role,
                        old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        row["paper"],
                        row["recorded_at"],
                        row["review_id"],
                        row["reviewer"],
                        row["field"],
                        row["label"],
                        row["role"],
                        row["old_numeric"],
                        row["new_numeric"],
                        row["old_raw"],
                        row["new_raw"],
                        row["scale_max"],
                        row["change_type"],
                    ),
                )
            inserted.append(row)

    return inserted


def load_score_history(
    db,
    pid: str,
    *,
    limit: int = 200,
    snapshot: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    if db is None:
        return []
    clamped_limit = max(1, min(int(limit), 1000))
    has_time_source = _has_time_source_column(db)
    try:
        needs_full_backfill = False
        if snapshot:
            if has_time_source:
                needs_full_backfill = (
                    db.execute(
                        "SELECT 1 FROM score_history WHERE paper = ? AND time_source != 'openreview' LIMIT 1",
                        (pid,),
                    ).fetchone()
                    is not None
                )
            else:
                needs_full_backfill = True

        if has_time_source:
            if needs_full_backfill:
                rows = db.execute(
                    """SELECT id, paper, recorded_at, review_id, reviewer, field, label, role,
                              old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type,
                              time_source
                       FROM score_history
                       WHERE paper = ?
                       ORDER BY recorded_at DESC, id DESC""",
                    (pid,),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT id, paper, recorded_at, review_id, reviewer, field, label, role,
                              old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type,
                              time_source
                       FROM score_history
                       WHERE paper = ?
                       ORDER BY recorded_at DESC, id DESC
                       LIMIT ?""",
                    (pid, clamped_limit),
                ).fetchall()
        else:
            if needs_full_backfill:
                rows = db.execute(
                    """SELECT id, paper, recorded_at, review_id, reviewer, field, label, role,
                              old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type
                       FROM score_history
                       WHERE paper = ?
                       ORDER BY recorded_at DESC, id DESC""",
                    (pid,),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT id, paper, recorded_at, review_id, reviewer, field, label, role,
                              old_numeric, new_numeric, old_raw, new_raw, scale_max, change_type
                       FROM score_history
                       WHERE paper = ?
                       ORDER BY recorded_at DESC, id DESC
                       LIMIT ?""",
                    (pid, clamped_limit),
                ).fetchall()
    except sqlite3.OperationalError:
        return []

    result = []
    for r in rows:
        old_num, new_num = r[8], r[9]
        delta = round(new_num - old_num, 6) if (old_num is not None and new_num is not None) else None
        time_source = (r[14] or "sync") if has_time_source else "sync"
        result.append({
            "id": int(r[0]),
            "paper": r[1],
            "recorded_at": float(r[2]),
            "review_id": r[3],
            "reviewer": r[4],
            "field": r[5],
            "label": r[6],
            "role": r[7],
            "old_numeric": float(old_num) if old_num is not None else None,
            "new_numeric": float(new_num) if new_num is not None else None,
            "old_raw": r[10],
            "new_raw": r[11],
            "scale_max": float(r[12]) if r[12] is not None else None,
            "change_type": r[13],
            "time_source": time_source,
            "delta": delta,
        })

    if snapshot and any(item["time_source"] != "openreview" for item in result):
        from .feishu_worker import hydrate_snapshot_timestamps
        hydrated_snapshot = hydrate_snapshot_timestamps(db, pid, snapshot)
        updates = _compute_backfill_updates(result, hydrated_snapshot)
        if updates:
            for item in result:
                patched = updates.get(item["id"])
                if patched is not None:
                    item["recorded_at"], item["time_source"] = patched
            result.sort(key=lambda item: (item["recorded_at"], item["id"]), reverse=True)

    return result[:clamped_limit]


def build_score_trajectories(history_desc: list[dict[str, Any]]) -> dict[str, dict[str, dict[str, Any]]]:
    """Aggregate chronological score trajectories grouped by review_id -> field.

    Returns:
      {
        review_id: {
          field: {
            "values": [3.5, 4.0, 4.5],
            "raw_values": ["3.5", "4.0", "4.5"],
            "label": "...",
            "role": "primary" | "subscore",
            "scale_max": 5.0 | None,
            "delta": 1.0,
            "changed": True,
            "last_recorded_at": ...,
          }
        }
      }
    """
    chronological = list(reversed(history_desc))
    trajectories: dict[str, dict[str, dict[str, Any]]] = {}

    for item in chronological:
        rid = item["review_id"]
        field = item["field"]
        by_field = trajectories.setdefault(rid, {})
        entry = by_field.get(field)
        if entry is None:
            values: list[float] = []
            raw_values: list[str] = []
            if item["old_numeric"] is not None:
                values.append(float(item["old_numeric"]))
                raw_values.append(str(item["old_raw"] or item["old_numeric"]))
            entry = {
                "values": values,
                "raw_values": raw_values,
                "label": item["label"],
                "role": item["role"],
                "scale_max": item["scale_max"],
                "delta": 0.0,
                "changed": False,
                "last_recorded_at": item["recorded_at"],
            }
            by_field[field] = entry

        if item["new_numeric"] is not None:
            new_val = float(item["new_numeric"])
            if not entry["values"] or entry["values"][-1] != new_val:
                entry["values"].append(new_val)
                entry["raw_values"].append(str(item["new_raw"] or new_val))
        entry["label"] = item["label"]
        entry["role"] = item["role"]
        if item["scale_max"] is not None:
            entry["scale_max"] = item["scale_max"]
        entry["last_recorded_at"] = item["recorded_at"]
        if len(entry["values"]) >= 2:
            entry["delta"] = round(entry["values"][-1] - entry["values"][0], 6)
            entry["changed"] = True
        else:
            entry["delta"] = 0.0
            entry["changed"] = False

    return trajectories


def recent_score_delta_map(db, paper_ids: list[str]) -> dict[str, dict[str, Any] | None]:
    """Return latest primary score delta per paper (or None if no primary score changed)."""
    deltas: dict[str, dict[str, Any] | None] = {pid: None for pid in paper_ids}
    if db is None or not paper_ids:
        return deltas
    try:
        placeholders = ",".join("?" for _ in paper_ids)
        rows = db.execute(
            f"""SELECT paper, recorded_at, review_id, reviewer, field, label, old_numeric, new_numeric, scale_max
                FROM score_history
                WHERE paper IN ({placeholders})
                  AND role = 'primary'
                  AND change_type = 'updated'
                  AND old_numeric IS NOT NULL
                  AND new_numeric IS NOT NULL
                  AND old_numeric != new_numeric
                ORDER BY recorded_at DESC, id DESC""",
            tuple(paper_ids),
        ).fetchall()
    except sqlite3.OperationalError:
        return deltas

    for r in rows:
        pid = r[0]
        if deltas.get(pid) is not None:
            continue
        old_num = float(r[6])
        new_num = float(r[7])
        deltas[pid] = {
            "delta": round(new_num - old_num, 6),
            "recorded_at": float(r[1]),
            "review_id": r[2],
            "reviewer": r[3],
            "field": r[4],
            "label": r[5],
            "old_numeric": old_num,
            "new_numeric": new_num,
            "scale_max": float(r[8]) if r[8] is not None else None,
        }
    return deltas
