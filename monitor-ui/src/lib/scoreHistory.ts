import type { ScoreHistoryEntry } from '../types';

export type ScoreHistoryDotTone = 'initial' | 'up' | 'down' | 'updated';

export interface ScoreHistoryGroup {
  key: string;
  review_id: string;
  reviewer: string;
  change_type: 'initial' | 'updated' | string;
  recorded_at: number;
  max_id: number;
  items: ScoreHistoryEntry[];
  dot_tone: ScoreHistoryDotTone;
}

export const DEFAULT_HISTORY_BATCH_WINDOW_SECONDS = 5;

export function formatScoreDelta(delta: number): string {
  const absVal = Number(Math.abs(delta).toFixed(4));
  return delta > 0 ? `↑ +${absVal}` : `↓ -${absVal}`;
}

function computeDotTone(changeType: string, items: ScoreHistoryEntry[]): ScoreHistoryDotTone {
  if (changeType !== 'updated') {
    return 'initial';
  }
  const primaryDelta = items.find((it) => it.role === 'primary' && it.delta !== null && it.delta !== 0)?.delta;
  if (typeof primaryDelta === 'number' && primaryDelta !== 0) {
    return primaryDelta > 0 ? 'up' : 'down';
  }
  const nonZero = items
    .map((it) => it.delta)
    .filter((d): d is number => typeof d === 'number' && Number.isFinite(d) && d !== 0);
  if (nonZero.length === 0) {
    return 'updated';
  }
  if (nonZero.every((d) => d > 0)) {
    return 'up';
  }
  if (nonZero.every((d) => d < 0)) {
    return 'down';
  }
  return 'updated';
}

/**
 * Group per-dimension score_history rows into per-reviewer submission / update timeline nodes.
 *
 * Rows belonging to the same review_id and change_type within `batchWindowSeconds` are merged
 * into a single node (as long as the same field does not appear twice in the same node).
 * Groups are ordered strictly newest-first by real timestamp (`recorded_at DESC, max_id DESC`),
 * while dimensions inside each group place the primary score first followed by subscores in
 * their natural ascending insertion order.
 */
export function groupScoreHistory(
  entries: ScoreHistoryEntry[],
  options?: { batchWindowSeconds?: number },
): ScoreHistoryGroup[] {
  if (!entries || entries.length === 0) {
    return [];
  }

  const windowSec = Math.max(0, options?.batchWindowSeconds ?? DEFAULT_HISTORY_BATCH_WINDOW_SECONDS);
  const sorted = [...entries].sort((a, b) => {
    if (b.recorded_at !== a.recorded_at) {
      return b.recorded_at - a.recorded_at;
    }
    return b.id - a.id;
  });

  interface MutableGroup {
    review_id: string;
    reviewer: string;
    change_type: string;
    recorded_at: number;
    max_id: number;
    items: ScoreHistoryEntry[];
    fields: Set<string>;
  }

  const groups: MutableGroup[] = [];

  for (const entry of sorted) {
    let target: MutableGroup | undefined;
    for (const candidate of groups) {
      if (
        candidate.review_id === entry.review_id &&
        candidate.change_type === entry.change_type &&
        Math.abs(candidate.recorded_at - entry.recorded_at) <= windowSec &&
        !candidate.fields.has(entry.field)
      ) {
        target = candidate;
        break;
      }
    }

    if (target) {
      target.items.push(entry);
      target.fields.add(entry.field);
      if (entry.recorded_at > target.recorded_at) {
        target.recorded_at = entry.recorded_at;
      }
      if (entry.id > target.max_id) {
        target.max_id = entry.id;
      }
    } else {
      groups.push({
        review_id: entry.review_id,
        reviewer: entry.reviewer,
        change_type: entry.change_type,
        recorded_at: entry.recorded_at,
        max_id: entry.id,
        items: [entry],
        fields: new Set([entry.field]),
      });
    }
  }

  const finalized: ScoreHistoryGroup[] = groups.map((g) => {
    const orderedItems = [...g.items].sort((a, b) => {
      const aPrimary = a.role === 'primary' ? 0 : 1;
      const bPrimary = b.role === 'primary' ? 0 : 1;
      if (aPrimary !== bPrimary) {
        return aPrimary - bPrimary;
      }
      return a.id - b.id;
    });
    return {
      key: `${g.review_id}:${g.change_type}:${g.max_id}`,
      review_id: g.review_id,
      reviewer: g.reviewer,
      change_type: g.change_type,
      recorded_at: g.recorded_at,
      max_id: g.max_id,
      items: orderedItems,
      dot_tone: computeDotTone(g.change_type, orderedItems),
    };
  });

  finalized.sort((a, b) => {
    if (b.recorded_at !== a.recorded_at) {
      return b.recorded_at - a.recorded_at;
    }
    return b.max_id - a.max_id;
  });

  return finalized;
}
