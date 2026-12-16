import { describe, expect, it } from 'vitest';
import { formatScoreDelta, groupScoreHistory } from '../scoreHistory';
import type { ScoreHistoryEntry } from '../../types';

function makeEntry(overrides: Partial<ScoreHistoryEntry> & { id: number }): ScoreHistoryEntry {
  return {
    paper: 'P1',
    recorded_at: 1700000100,
    review_id: 'R1',
    reviewer: 'Reviewer C8NB',
    field: 'overall_assessment',
    label: '综合评估',
    role: 'primary',
    old_numeric: null,
    new_numeric: 2.5,
    old_raw: null,
    new_raw: '2.5',
    scale_max: 5,
    change_type: 'initial',
    time_source: 'openreview',
    delta: null,
    ...overrides,
  };
}

describe('groupScoreHistory', () => {
  it('merges multi-dimensional scores from the same reviewer submission into one group with primary first', () => {
    // Mimics DB order (recorded_at DESC, id DESC) where primary (id=1) arrives last
    const entries: ScoreHistoryEntry[] = [
      makeEntry({ id: 6, field: 'software', label: 'software', role: 'subscore', new_numeric: 3, scale_max: null }),
      makeEntry({ id: 5, field: 'datasets', label: 'datasets', role: 'subscore', new_numeric: 2, scale_max: null }),
      makeEntry({ id: 4, field: 'reproducibility', label: '可复现性', role: 'subscore', new_numeric: 4, scale_max: 5 }),
      makeEntry({ id: 3, field: 'excitement', label: '趣味性', role: 'subscore', new_numeric: 2.5, scale_max: 5 }),
      makeEntry({ id: 2, field: 'soundness', label: '可靠性', role: 'subscore', new_numeric: 2.5, scale_max: 5 }),
      makeEntry({ id: 1, field: 'overall_assessment', label: '综合评估', role: 'primary', new_numeric: 2.5, scale_max: 5 }),
    ];

    const groups = groupScoreHistory(entries);
    expect(groups).toHaveLength(1);
    expect(groups[0].review_id).toBe('R1');
    expect(groups[0].change_type).toBe('initial');
    expect(groups[0].dot_tone).toBe('initial');
    expect(groups[0].items.map((it) => it.field)).toEqual([
      'overall_assessment',
      'soundness',
      'excitement',
      'reproducibility',
      'datasets',
      'software',
    ]);
  });

  it('groups interleaved reviewers at the same timestamp separately and sorts groups strictly newest-first', () => {
    const entries: ScoreHistoryEntry[] = [
      makeEntry({ id: 10, review_id: 'R1', reviewer: 'Reviewer A1', recorded_at: 1700001000, field: 'soundness', label: '可靠性', role: 'subscore', new_numeric: 3 }),
      makeEntry({ id: 11, review_id: 'R2', reviewer: 'Reviewer B2', recorded_at: 1700001000, field: 'soundness', label: '可靠性', role: 'subscore', new_numeric: 4 }),
      makeEntry({ id: 9, review_id: 'R1', reviewer: 'Reviewer A1', recorded_at: 1700001000, field: 'overall_assessment', label: '综合评估', role: 'primary', new_numeric: 3.5 }),
      makeEntry({ id: 12, review_id: 'R2', reviewer: 'Reviewer B2', recorded_at: 1700001000, field: 'overall_assessment', label: '综合评估', role: 'primary', new_numeric: 4 }),
      makeEntry({ id: 15, review_id: 'R3', reviewer: 'Reviewer C3', recorded_at: 1700005000, field: 'overall_assessment', label: '综合评估', role: 'primary', new_numeric: 4.5 }),
    ];

    const groups = groupScoreHistory(entries);
    expect(groups).toHaveLength(3);
    expect(groups.map((g) => g.review_id)).toEqual(['R3', 'R2', 'R1']);
    expect(groups[1].items).toHaveLength(2);
    expect(groups[2].items).toHaveLength(2);
    expect(groups[1].items[0].role).toBe('primary');
    expect(groups[2].items[0].role).toBe('primary');
  });

  it('never merges initial and updated events or duplicate fields in the same batch', () => {
    const entries: ScoreHistoryEntry[] = [
      makeEntry({ id: 1, recorded_at: 1700000100, change_type: 'initial', field: 'overall_assessment', new_numeric: 3.5 }),
      makeEntry({ id: 2, recorded_at: 1700000100, change_type: 'updated', field: 'overall_assessment', old_numeric: 3.5, new_numeric: 4.0, delta: 0.5 }),
      makeEntry({ id: 3, recorded_at: 1700000100, change_type: 'updated', field: 'overall_assessment', old_numeric: 4.0, new_numeric: 4.5, delta: 0.5 }),
    ];

    const groups = groupScoreHistory(entries);
    expect(groups).toHaveLength(3);
    expect(groups.map((g) => ({ type: g.change_type, newVal: g.items[0].new_numeric }))).toEqual([
      { type: 'updated', newVal: 4.5 },
      { type: 'updated', newVal: 4.0 },
      { type: 'initial', newVal: 3.5 },
    ]);
  });

  it('computes dot_tone for upward, downward, mixed, and primary-dominated updates', () => {
    const entries: ScoreHistoryEntry[] = [
      // Batch 1: primary up (+1), subscore down (-0.5) -> dot_tone follows primary ('up')
      makeEntry({ id: 20, review_id: 'R1', recorded_at: 1700020000, change_type: 'updated', field: 'overall_assessment', role: 'primary', old_numeric: 3, new_numeric: 4, delta: 1 }),
      makeEntry({ id: 21, review_id: 'R1', recorded_at: 1700020000, change_type: 'updated', field: 'soundness', role: 'subscore', old_numeric: 4, new_numeric: 3.5, delta: -0.5 }),
      // Batch 2: subscores only, mixed directions -> 'updated'
      makeEntry({ id: 10, review_id: 'R2', recorded_at: 1700010000, change_type: 'updated', field: 'soundness', role: 'subscore', old_numeric: 3, new_numeric: 4, delta: 1 }),
      makeEntry({ id: 11, review_id: 'R2', recorded_at: 1700010000, change_type: 'updated', field: 'reproducibility', role: 'subscore', old_numeric: 4, new_numeric: 3, delta: -1 }),
      // Batch 3: subscore only downward -> 'down'
      makeEntry({ id: 5, review_id: 'R3', recorded_at: 1700005000, change_type: 'updated', field: 'soundness', role: 'subscore', old_numeric: 4, new_numeric: 3, delta: -1 }),
    ];

    const groups = groupScoreHistory(entries);
    expect(groups.map((g) => [g.review_id, g.dot_tone])).toEqual([
      ['R1', 'up'],
      ['R2', 'updated'],
      ['R3', 'down'],
    ]);
  });

  it('formats positive and negative score deltas without floating point noise', () => {
    expect(formatScoreDelta(0.5)).toBe('↑ +0.5');
    expect(formatScoreDelta(-1)).toBe('↓ -1');
    expect(formatScoreDelta(0.30000000000000004)).toBe('↑ +0.3');
  });
});
