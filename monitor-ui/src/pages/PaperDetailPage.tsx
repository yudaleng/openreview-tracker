import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  AlertTriangle,
  Archive,
  ArrowLeft,
  CalendarClock,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Copy,
  Download,
  Edit3,
  ExternalLink,
  FileDown,
  FileText,
  HelpCircle,
  History,
  Loader2,
  RefreshCw,
  RotateCcw,
  SlidersHorizontal,
  Sparkles,
  UserCog,
  X,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { useI18n, type Locale } from '../i18n';
import { apiGet, apiPost } from '../lib/api';
import { Select } from '../components/Select';
import {
  accountFailoverText,
  checkFailureText,
  isRecentAccountFailover,
  outcomeMeta,
  progressBasisLabel,
  scoreDimensionLabel,
} from '../lib/labels';
import { formatScoreDelta, groupScoreHistory } from '../lib/scoreHistory';
import {
  countdown,
  dateLabel,
  displayValue,
  eventState,
  formatAverage,
  formatShortDate,
  formatTime,
  timeAgo,
} from '../lib/time';
import type {
  MonitorItem,
  PaperDetailsResponse,
  PaperNote,
  RebuttalExportResponse,
  ScoreTrajectoryEntry,
  ScoreValue,
} from '../types';
import { RichText } from '../components/RichText';
import { Modal } from '../components/Modal';
import { ScorePrefsModal } from '../components/ScorePrefsModal';
import {
  ArchiveModal,
  EditArchiveMetaModal,
  UnarchiveModal,
  type ArchiveTarget,
} from '../components/ArchiveModals';

type DetailTab = 'reviews' | 'decisions' | 'discussion' | 'overview' | 'other';

function shortOptionDescription(raw: unknown, numeric: number | null | undefined, locale: Locale): string {
  const str = displayValue(raw, locale).trim();
  if (!str) return '';
  if (numeric === null || numeric === undefined) return str;
  if (str === String(numeric)) return '';
  const stripped = str
    .replace(/^[+-]?(?:\d+(?:\.\d+)?|\.\d+)\s*(?:[=＝:：–—-]|\s*\/\s*\d+\s*[:：]?|\s+out\s+of\s+\d+\s*[:：]?)\s*/i, '')
    .trim();
  return stripped || str;
}

function formatTrajectoryValues(values: number[]): string {
  if (values.length <= 3) return values.join(' → ');
  return `${values[0]} → … → ${values[values.length - 1]}`;
}

function ScoreCell({
  raw,
  numeric,
  scaleMax,
  tooltip,
  trajectory,
  locale,
  notProvidedText,
  trajectoryTitle,
}: {
  raw: unknown;
  numeric: number | null | undefined;
  scaleMax?: number | null;
  tooltip?: string;
  trajectory?: ScoreTrajectoryEntry;
  locale: Locale;
  notProvidedText: string;
  trajectoryTitle?: string;
}) {
  const rawStr = displayValue(raw, locale).trim();
  const hasNum = numeric !== null && numeric !== undefined && Number.isFinite(Number(numeric));
  const caption = hasNum ? shortOptionDescription(raw, numeric, locale) : '';
  const showTrajectory = Boolean(trajectory?.changed && (trajectory.values?.length ?? 0) >= 2);
  const trajTone =
    trajectory && trajectory.delta > 0
      ? 'up'
      : trajectory && trajectory.delta < 0
        ? 'down'
        : 'flat';

  return (
    <td className="score-td" title={tooltip || rawStr || notProvidedText}>
      {hasNum ? (
        <div className="score-cell-stack">
          <div className="score-cell-num tabular-nums">
            <strong>{numeric}</strong>
            {scaleMax != null && <span className="score-cell-scale">/{scaleMax}</span>}
          </div>
          {showTrajectory && trajectory && (
            <span
              className={`score-traj-chip score-traj-chip--${trajTone} tabular-nums`}
              title={trajectoryTitle}
            >
              {formatTrajectoryValues(trajectory.values)}
            </span>
          )}
          {caption && <span className="score-cell-caption">{caption}</span>}
        </div>
      ) : rawStr ? (
        <span className="score-cell-text">{rawStr}</span>
      ) : (
        <span className="muted-meta">—</span>
      )}
    </td>
  );
}

export function PaperDetailPage() {
  const { pid } = useParams<{ pid: string }>();
  const navigate = useNavigate();
  const { state, now, patchMonitor, refreshState, pushToast } = useApp();
  const { t, locale, resolvedTimezone } = useI18n();
  const timeOpts = useMemo(() => ({ timeZone: resolvedTimezone, locale }), [resolvedTimezone, locale]);

  const [details, setDetails] = useState<PaperDetailsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [activeTab, setActiveTab] = useState<DetailTab>('reviews');
  const tabInitializedForRef = useRef<string | null>(null);

  const [expandedNotes, setExpandedNotes] = useState<Record<string, boolean>>({});
  const [syncing, setSyncing] = useState(false);
  const [switchingAccount, setSwitchingAccount] = useState(false);
  const [accountSwitchError, setAccountSwitchError] = useState('');
  const [timelineOpen, setTimelineOpen] = useState(false);
  const [scoreHistoryOpen, setScoreHistoryOpen] = useState(false);
  const [scorePrefsOpen, setScorePrefsOpen] = useState(false);
  const [diagOpen, setDiagOpen] = useState(false);
  const [suggestionDismissed, setSuggestionDismissed] = useState(false);

  // Rebuttal export menu state
  const [exportMenuOpen, setExportMenuOpen] = useState(false);
  const [exportBusy, setExportBusy] = useState<'copy' | 'download' | null>(null);
  const [exportCopied, setExportCopied] = useState(false);
  const exportMenuRef = useRef<HTMLDivElement | null>(null);

  const [archiveTarget, setArchiveTarget] = useState<ArchiveTarget | null>(null);
  const [editMetaTarget, setEditMetaTarget] = useState<ArchiveTarget | null>(null);
  const [unarchiveTarget, setUnarchiveTarget] = useState<ArchiveTarget | null>(null);

  useEffect(() => {
    if (!exportMenuOpen) return;
    const onDown = (e: MouseEvent) => {
      if (exportMenuRef.current && !exportMenuRef.current.contains(e.target as Node)) {
        setExportMenuOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setExportMenuOpen(false);
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('keydown', onKey);
    };
  }, [exportMenuOpen]);

  const loadDetails = useCallback(
    async (opts?: { silent?: boolean }) => {
      if (!pid) return;
      if (!opts?.silent) setLoading(true);
      try {
        const data = await apiGet<PaperDetailsResponse>(
          `monitors/${encodeURIComponent(pid)}/details`,
        );
        setDetails(data);
        setError('');
        document.title = t('detail.pageTitle', { title: data.paper.title || data.paper.id });

        if (tabInitializedForRef.current !== pid) {
          tabInitializedForRef.current = pid;
          const reviewCount = (data.counts.review ?? 0) + (data.counts.ai_review ?? 0);
          const decisionCount = (data.counts.decision ?? 0) + (data.counts.meta_review ?? 0);
          if (reviewCount > 0) {
            setActiveTab('reviews');
          } else if (decisionCount > 0) {
            setActiveTab('decisions');
          } else {
            setActiveTab('overview');
          }
          setExpandedNotes({});
          setSuggestionDismissed(false);
          setScoreHistoryOpen(false);
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : t('detail.loadFailed');
        setError(msg);
      } finally {
        setLoading(false);
      }
    },
    [pid, t],
  );

  useEffect(() => {
    setDetails(null);
    setError('');
    setAccountSwitchError('');
    void loadDetails();
  }, [pid, loadDetails]);

  const monitorInState = useMemo(
    () => state?.monitors.find((m) => m.id === pid),
    [state?.monitors, pid],
  );
  const syncSignature = useMemo(
    () =>
      monitorInState
        ? JSON.stringify([
            monitorInState.last_success,
            monitorInState.failures,
            monitorInState.status,
            monitorInState.account_id,
            monitorInState.account_failover?.switched_at ?? null,
            monitorInState.outcome,
            monitorInState.archive_note,
            monitorInState.recent_score_delta?.recorded_at ?? null,
          ])
        : '',
    [monitorInState],
  );

  const prevSignatureRef = useRef<string>('');
  useEffect(() => {
    if (!syncSignature) return;
    if (prevSignatureRef.current && prevSignatureRef.current !== syncSignature) {
      void loadDetails({ silent: true });
    }
    prevSignatureRef.current = syncSignature;
  }, [syncSignature, loadDetails]);

  const handleSingleSync = async () => {
    if (!pid || !details || details.status === 'archived') return;
    setSyncing(true);
    try {
      const res = await apiPost<{
        message: string;
        monitor?: MonitorItem;
        details?: PaperDetailsResponse;
      }>(`monitors/${encodeURIComponent(pid)}/check`, { silent: false });
      if (res.details) setDetails(res.details);
      else await loadDetails({ silent: true });
      if (res.monitor) patchMonitor(res.monitor);
      else await refreshState({ silent: true });
      pushToast(res.message || t('dash.syncDone'), 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('dash.syncFailed'), 'error');
    } finally {
      setSyncing(false);
    }
  };

  const handleAccountChange = async (nextAccountId: string) => {
    if (!pid || !details) return;
    const current = details.account_id || 'public';
    if (nextAccountId === current) return;
    setSwitchingAccount(true);
    setAccountSwitchError('');
    try {
      const res = await apiPost<{ message: string }>(
        `monitors/${encodeURIComponent(pid)}/account`,
        { account_id: nextAccountId },
      );
      pushToast(res.message, 'success');
      await refreshState({ silent: true });
      await loadDetails({ silent: true });
    } catch (err) {
      const msg = err instanceof Error ? err.message : t('detail.switchAccountFailed');
      setAccountSwitchError(msg);
      pushToast(msg, 'error');
    } finally {
      setSwitchingAccount(false);
    }
  };

  const handleExportRebuttal = async (mode: 'copy' | 'download') => {
    if (!pid) return;
    setExportBusy(mode);
    const langParam = encodeURIComponent(locale);
    try {
      const data = await apiGet<RebuttalExportResponse>(
        `monitors/${encodeURIComponent(pid)}/export?format=markdown&lang=${langParam}`,
      );
      if (mode === 'copy') {
        await navigator.clipboard.writeText(data.markdown);
        setExportCopied(true);
        pushToast(t('detail.copyMarkdownSuccess'), 'success');
        window.setTimeout(() => setExportCopied(false), 2400);
      } else {
        const blob = new Blob([data.markdown], { type: 'text/markdown;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = data.filename || `rebuttal-${pid}.md`;
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        URL.revokeObjectURL(url);
        pushToast(t('detail.downloadMarkdownSuccess'), 'success');
      }
      setExportMenuOpen(false);
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('detail.exportFailed'), 'error');
    } finally {
      setExportBusy(null);
    }
  };

  const subscoreColumns = useMemo(() => {
    if (!details) return [];
    const colMap = new Map<string, { field: string; label: string; scale?: number | null }>();
    (details.score_summary?.subscore_averages ?? []).forEach((s) => {
      colMap.set(s.field, { field: s.field, label: scoreDimensionLabel(s.field, s.label, locale), scale: s.scale });
    });
    details.scores.forEach((row) => {
      (row.dimensions ?? []).forEach((dim) => {
        const key = dim.normalized_field || dim.field;
        if (dim.role === 'subscore' && !colMap.has(key)) {
          colMap.set(key, { field: key, label: scoreDimensionLabel(key, dim.label, locale), scale: dim.scale_max });
        }
      });
    });
    return [...colMap.values()];
  }, [details, locale]);

  const hasPrimaryScoreCol = useMemo(
    () => Boolean(details?.scores.some((r) => r.score !== null)),
    [details],
  );
  const hasConfidenceCol = useMemo(
    () => Boolean(details?.scores.some((r) => r.confidence !== null && r.confidence !== undefined && r.confidence !== '')),
    [details],
  );

  const primaryColLabel = useMemo(() => {
    const first = details?.scores.find((r) => r.score)?.score;
    return first
      ? scoreDimensionLabel(first.normalized_field || first.field, first.label, locale)
      : t('detail.colPrimary');
  }, [details, locale, t]);

  const notesById = useMemo(() => {
    const map = new Map<string, PaperNote>();
    details?.notes.forEach((n) => map.set(n.id, n));
    return map;
  }, [details]);

  const scoreHistory = details?.score_history ?? [];
  const scoreTrajectories = details?.score_trajectories ?? {};
  const scoreHistoryGroups = useMemo(() => groupScoreHistory(scoreHistory), [scoreHistory]);
  const scoreUpdatesCount = useMemo(
    () => scoreHistoryGroups.filter((group) => group.change_type === 'updated').length,
    [scoreHistoryGroups],
  );
  const threadReviewIds = useMemo(
    () => new Set((details?.threads ?? []).map((th) => th.review_id)),
    [details],
  );

  const jumpToThread = (reviewId: string) => {
    setActiveTab('reviews');
    setExpandedNotes((prev) => ({ ...prev, [reviewId]: true }));
    window.requestAnimationFrame(() => {
      const target = document.getElementById(`thread-${reviewId}`);
      target?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  };

  const toggleNoteOpen = (noteId: string, defaultOpen: boolean) => {
    setExpandedNotes((prev) => ({
      ...prev,
      [noteId]: !(prev[noteId] ?? defaultOpen),
    }));
  };

  const tabItems = useMemo(() => {
    if (!details) return [];
    const items: Array<{ key: DetailTab; label: string; count?: number }> = [
      {
        key: 'reviews',
        label: t('detail.tabReviews'),
        count: (details.counts.review ?? 0) + (details.counts.ai_review ?? 0),
      },
      {
        key: 'decisions',
        label: t('detail.tabDecisions'),
        count: (details.counts.decision ?? 0) + (details.counts.meta_review ?? 0),
      },
      {
        key: 'discussion',
        label: t('detail.tabDiscussion'),
        count:
          (details.general_discussion_ids?.length ?? 0) +
          (details.unlinked_discussion_ids?.length ?? 0),
      },
      { key: 'overview', label: t('detail.tabOverview') },
    ];
    if ((details.counts.other ?? 0) > 0) {
      items.push({ key: 'other', label: t('detail.tabOther'), count: details.counts.other });
    }
    return items;
  }, [details, t]);

  const handleTabKeyDown = (e: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(e.key)) return;
    e.preventDefault();
    const len = tabItems.length;
    const nextIdx =
      e.key === 'Home'
        ? 0
        : e.key === 'End'
          ? len - 1
          : (idx + (e.key === 'ArrowRight' ? 1 : -1) + len) % len;
    setActiveTab(tabItems[nextIdx].key);
    const btn = document.getElementById(`detail-tab-${tabItems[nextIdx].key}`);
    btn?.focus();
    btn?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  };

  const renderNoteCard = (note: PaperNote, defaultOpen: boolean) => {
    const isOpen = expandedNotes[note.id] ?? defaultOpen;
    const parent =
      note.parent_id && details && note.parent_id !== details.paper.id
        ? notesById.get(note.parent_id)
        : null;

    const subDims = (note.dimensions ?? []).filter((d) => d.role === 'subscore');
    const subDimKeys = new Set(
      subDims.flatMap((d) => [d.field, d.normalized_field].filter(Boolean) as string[]),
    );
    const bodyFields = note.fields.filter((f) => !subDimKeys.has(f.key));

    return (
      <article
        key={note.id}
        className={`note-card note-card--${note.kind} ${isOpen ? 'is-open' : ''}`}
      >
        <button
          type="button"
          className="note-card-summary"
          aria-expanded={isOpen}
          onClick={() => toggleNoteOpen(note.id, defaultOpen)}
        >
          <div className="note-card-head">
            <span className="note-chevron" aria-hidden="true">
              {isOpen ? <ChevronDown size={15} /> : <ChevronRight size={15} />}
            </span>
            <div className="note-card-titles">
              <div className="note-card-kicker">
                <span className={`pill pill--xs ${note.kind === 'response' ? 'pill--info' : note.kind === 'decision' ? 'pill--good' : ''}`}>
                  {note.type_label}
                </span>
                {note.signatures.length > 0 && (
                  <span className="note-signatures">{note.signatures.join(' · ')}</span>
                )}
                {note.modified_at && (
                  <span className="muted-meta tabular-nums" title={formatTime(note.modified_at, timeOpts)}>
                    · {formatTime(note.modified_at, timeOpts)}
                  </span>
                )}
              </div>
              <div className="note-card-title">{displayValue(note.title, locale)}</div>
            </div>
          </div>

          <div className="note-card-badges tabular-nums">
            {note.score && (
              <span
                className="pill pill--good"
                title={`${note.score.label} (${note.score.field}): ${displayValue(note.score.raw, locale)}`}
              >
                {note.score.label}{' '}
                <strong>
                  {note.score.numeric !== null && note.score.numeric !== undefined
                    ? note.score.numeric
                    : displayValue(note.score.raw, locale).slice(0, 16)}
                </strong>
                {note.score.scale_max != null && `/${note.score.scale_max}`}
              </span>
            )}
            {note.confidence_numeric != null && (
              <span className="pill" title={t('detail.confidenceTitle', { value: displayValue(note.confidence, locale) })}>
                {t('detail.colConfidence')} <strong>{note.confidence_numeric}</strong>
                {note.confidence_scale_max != null && `/${note.confidence_scale_max}`}
              </span>
            )}
            {subDims.slice(0, 3).map((d) => (
              <span
                key={d.field}
                className="pill pill--muted"
                title={`${d.label}: ${displayValue(d.raw, locale)}`}
              >
                {d.label} <strong>{d.numeric ?? displayValue(d.raw, locale).slice(0, 8)}</strong>
                {d.scale_max != null && `/${d.scale_max}`}
              </span>
            ))}
          </div>
        </button>

        {isOpen && (
          <div className="note-card-body">
            {parent && (
              <p className="note-reply-context">
                {t('detail.replyTo', {
                  who: parent.signatures.join(' · ') || parent.title,
                  type: parent.type_label,
                })}
              </p>
            )}

            {subDims.length > 0 && (
              <div className="note-subdims-strip">
                {subDims.map((d) => (
                  <div key={d.field} className="note-subdim-item">
                    <span className="muted-meta">{d.label}</span>
                    <span className="tabular-nums">{displayValue(d.raw, locale)}</span>
                  </div>
                ))}
              </div>
            )}

            {bodyFields.length === 0 ? (
              <p className="field-hint">{t('detail.noOtherContent')}</p>
            ) : (
              bodyFields.map((f) => (
                <section key={f.key} className="note-field">
                  <h4 className="note-field-title">{f.label}</h4>
                  <RichText value={f.value} />
                </section>
              ))
            )}

            {details && (
              <div className="note-card-footer">
                <a
                  href={`${details.paper.openreview_url}&noteId=${encodeURIComponent(note.id)}`}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="btn-link"
                >
                  <span>{t('detail.viewOnOpenReview')}</span>
                  <ExternalLink size={12} aria-hidden="true" />
                </a>
              </div>
            )}
          </div>
        )}
      </article>
    );
  };

  if (loading && !details) {
    return (
      <div className="page-loading">
        <Loader2 size={20} className="spin" aria-hidden="true" />
        <span>{t('detail.loading')}</span>
      </div>
    );
  }

  if (error && !details) {
    return (
      <section className="empty-card">
        <h2>{t('detail.loadFailed')}</h2>
        <p className="inline-error" role="alert">
          {error}
        </p>
        <button type="button" className="btn btn-secondary" onClick={() => navigate('/')}>
          {t('detail.backToWorkspace')}
        </button>
      </section>
    );
  }

  if (!details) return null;

  const isArchived = details.status === 'archived';
  const outMeta = outcomeMeta(details.outcome, locale);
  const nextEvent = details.progress?.next_event;
  const cd = nextEvent ? countdown(nextEvent, now, timeOpts) : null;
  const venueKey = (details.progress?.venue_id || details.paper.venue_id || '').replace(
    /\/(Submission|Blind_Submission)$/,
    '',
  );

  const standaloneIds = new Set([
    ...(details.general_discussion_ids ?? []),
    ...(details.unlinked_discussion_ids ?? []),
  ]);
  const discussionNotes = details.notes
    .filter((n) => (n.kind === 'response' || n.kind === 'comment') && standaloneIds.has(n.id))
    .sort(
      (a, b) =>
        Number(details.unlinked_discussion_ids.includes(a.id)) -
        Number(details.unlinked_discussion_ids.includes(b.id)),
    );
  const decisionNotes = details.notes.filter(
    (n) => n.kind === 'decision' || n.kind === 'meta_review',
  );
  const otherNotes = details.notes.filter((n) => n.kind === 'other');

  return (
    <div className="page-stack detail-page">
      {/* Top Archived Banner OR Gentle Archive Suggestion Banner */}
      {isArchived ? (
        <section className="banner-card banner-card--archived" aria-label={t('detail.archivedBannerAria')}>
          <div className="banner-card-main">
            <div className="banner-card-title">
              <Archive size={16} aria-hidden="true" />
              <strong>{t('detail.archivedReadonly')}</strong>
              <span className={`pill pill--${outMeta.tone}`}>{outMeta.label}</span>
              <span className="muted-meta tabular-nums">
                {t('dash.archivedAt', { date: formatShortDate(details.archived_at, resolvedTimezone) })}
              </span>
            </div>
            {details.archive_note && <p className="banner-card-note">{details.archive_note}</p>}
            {details.account_removed && (
              <p className="field-hint">{t('detail.archivedAccountRemovedHint')}</p>
            )}
          </div>
          <div className="banner-card-actions">
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              onClick={() =>
                setEditMetaTarget({
                  id: details.paper.id,
                  title: details.paper.title,
                  currentOutcome: details.outcome,
                  currentNote: details.archive_note,
                })
              }
            >
              <Edit3 size={13} aria-hidden="true" />
              <span>{t('dash.editNote')}</span>
            </button>
            <button
              type="button"
              className="btn btn-primary btn-sm"
              onClick={() =>
                setUnarchiveTarget({
                  id: details.paper.id,
                  title: details.paper.title,
                  accountId: details.account_id,
                  accountRemoved: details.account_removed,
                })
              }
            >
              <RotateCcw size={13} aria-hidden="true" />
              <span>{t('dash.unarchive')}</span>
            </button>
          </div>
        </section>
      ) : (
        details.archive_suggested &&
        !suggestionDismissed && (
          <div className="archive-suggest-bar" role="region" aria-label={t('card.archiveSuggestionAria')}>
            <div className="archive-suggest-copy">
              <Sparkles size={15} aria-hidden="true" />
              <span>
                {details.archive_suggestion_reason || t('card.archiveSuggestionDefault')}
              </span>
            </div>
            <div className="archive-suggest-actions">
              <button
                type="button"
                className="btn btn-primary btn-xs"
                onClick={() =>
                  setArchiveTarget({
                    id: details.paper.id,
                    title: details.paper.title,
                    suggestedOutcome: details.suggested_outcome,
                  })
                }
              >
                {t('card.completeAndArchive')}
              </button>
              <button
                type="button"
                className="icon-btn icon-btn--xs"
                aria-label={t('card.dismissSuggestionAria')}
                onClick={() => setSuggestionDismissed(true)}
              >
                <X size={14} aria-hidden="true" />
              </button>
            </div>
          </div>
        )
      )}

      {/* Compact Paper Header */}
      <header className="detail-header surface">
        <div className="detail-header-top">
          <Link to={isArchived ? '/?tab=archived' : '/'} className="back-link">
            <ArrowLeft size={14} aria-hidden="true" />
            <span>{isArchived ? t('detail.backToArchived') : t('detail.backToWorkspace')}</span>
          </Link>

          <div className="detail-header-actions">
            {!isArchived && (
              <div className="inline-account-switcher" title={t('detail.switchAccountTitle')}>
                <UserCog size={14} className="muted-icon" aria-hidden="true" />
                <Select
                  size="compact"
                  className="inline-account-select"
                  aria-label={t('detail.switchAccountAria')}
                  value={details.account_id || 'public'}
                  disabled={switchingAccount}
                  onChange={(val) => void handleAccountChange(val)}
                  options={[
                    { value: 'public', label: t('common.publicAccess') },
                    ...(state?.accounts ?? []).map((acc) => ({
                      value: acc.id,
                      label: acc.username,
                    })),
                  ]}
                />
                {switchingAccount && <Loader2 size={13} className="spin" aria-hidden="true" />}
              </div>
            )}

            {/* Rebuttal Markdown Export Dropdown */}
            <div className="menu-wrap" ref={exportMenuRef}>
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={exportBusy !== null}
                aria-expanded={exportMenuOpen}
                aria-haspopup="menu"
                onClick={() => setExportMenuOpen((v) => !v)}
              >
                {exportBusy ? (
                  <Loader2 size={13} className="spin" aria-hidden="true" />
                ) : exportCopied ? (
                  <Check size={13} aria-hidden="true" />
                ) : (
                  <FileDown size={13} aria-hidden="true" />
                )}
                <span>
                  {exportBusy
                    ? t('detail.exporting')
                    : exportCopied
                      ? t('detail.copiedMarkdown')
                      : t('detail.exportRebuttal')}
                </span>
                <ChevronDown size={12} aria-hidden="true" />
              </button>

              {exportMenuOpen && (
                <div className="dropdown-menu dropdown-menu--wide" role="menu">
                  <button
                    type="button"
                    role="menuitem"
                    className="dropdown-item"
                    disabled={exportBusy !== null}
                    onClick={() => void handleExportRebuttal('copy')}
                  >
                    {exportCopied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
                    <span>{t('detail.copyMarkdown')}</span>
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="dropdown-item"
                    disabled={exportBusy !== null}
                    onClick={() => void handleExportRebuttal('download')}
                  >
                    <Download size={14} aria-hidden="true" />
                    <span>{t('detail.downloadMarkdown')}</span>
                  </button>
                </div>
              )}
            </div>

            {!isArchived && (
              <button
                type="button"
                className="btn btn-secondary btn-sm"
                disabled={syncing}
                onClick={handleSingleSync}
              >
                <RefreshCw size={13} className={syncing ? 'spin' : ''} aria-hidden="true" />
                <span>{syncing ? t('card.syncing') : t('card.syncNow')}</span>
              </button>
            )}

            {!isArchived && (
              <button
                type="button"
                className="btn btn-ghost btn-sm"
                onClick={() =>
                  setArchiveTarget({
                    id: details.paper.id,
                    title: details.paper.title,
                    suggestedOutcome: details.suggested_outcome,
                  })
                }
              >
                <Archive size={13} aria-hidden="true" />
                <span>{t('card.archive')}</span>
              </button>
            )}
          </div>
        </div>

        <div className="detail-title-row">
          <div className="paper-card-kicker">
            <span className="venue-chip">{details.paper.venue}</span>
            {details.paper.submission_number && (
              <span className="mono-meta tabular-nums">#{details.paper.submission_number}</span>
            )}
            <code className="mono-id">{details.paper.id}</code>
            {!isArchived && (
              <span className="muted-meta" title={details.last_success ? formatTime(details.last_success, timeOpts) : ''}>
                ·{' '}
                {details.has_snapshot
                  ? t('detail.lastSync', { ago: timeAgo(details.last_success, now, timeOpts) })
                  : t('detail.noSnapshot')}
              </span>
            )}
            {isArchived && details.last_success && (
              <span className="muted-meta">
                · {t('detail.snapshotAt', { time: formatTime(details.last_success, timeOpts) })}
              </span>
            )}
          </div>
          <h1 className="detail-title">{details.paper.title}</h1>
          {details.paper.authors.length > 0 && (
            <p className="detail-authors">{details.paper.authors.join(' · ')}</p>
          )}
        </div>

        <div className="detail-links-row">
          <div className="detail-external-links">
            <a
              href={details.paper.openreview_url}
              target="_blank"
              rel="noopener noreferrer"
              className="btn-link"
            >
              <span>{t('detail.openreviewSite')}</span>
              <ExternalLink size={12} aria-hidden="true" />
            </a>
            {details.paper.pdf_url && (
              <a
                href={details.paper.pdf_url}
                target="_blank"
                rel="noopener noreferrer"
                className="btn-link"
              >
                <FileText size={12} aria-hidden="true" />
                <span>{t('detail.paperPdf')}</span>
                <ExternalLink size={12} aria-hidden="true" />
              </a>
            )}
            {details.paper.keywords.slice(0, 5).map((kw) => (
              <span key={kw} className="keyword-chip">
                {kw}
              </span>
            ))}
          </div>

          <div className="detail-counts-mini tabular-nums">
            <span>{t('detail.officialReviews', { count: details.counts.review ?? 0 })}</span>
            <span>·</span>
            <span>{t('detail.visibleNotes', { count: details.visible_note_count })}</span>
          </div>
        </div>

        {accountSwitchError && (
          <p className="inline-error" role="alert">
            {accountSwitchError}
          </p>
        )}

        {!isArchived && details.failures > 0 && details.last_error && (
          <div className="card-error-strip" role="status">
            <AlertTriangle size={14} aria-hidden="true" />
            <span>{checkFailureText(details.last_error, locale)}</span>
            {details.last_error.category === 'mfa_required' && (
              <Link to="/settings?tab=accounts" className="btn-link">
                {t('card.goToMfa')}
              </Link>
            )}
          </div>
        )}

        {!isArchived && details.failures === 0 && isRecentAccountFailover(details.account_failover, now) && (
          <div
            className="card-info-strip"
            role="status"
            title={t('card.failoverTime', { time: formatTime(details.account_failover.switched_at, timeOpts) })}
          >
            <UserCog size={14} aria-hidden="true" />
            <span>
              {accountFailoverText(details.account_failover, locale)} ·{' '}
              {timeAgo(details.account_failover.switched_at, now, timeOpts)}
            </span>
            {details.account_failover.reason === 'mfa_required' && (
              <Link to="/settings?tab=accounts" className="btn-link">
                {t('detail.manageAccounts')}
              </Link>
            )}
          </div>
        )}
      </header>

      {/* Compact Two-Column Summary Band: Scores (left) + Next Milestone Compact Card (right) */}
      <div className="detail-summary-grid">
        {/* Left: Dynamic Multi-Dimensional Score Table + Score History Timeline */}
        <section className="surface score-panel">
          <div className="panel-header">
            <div className="panel-header-left">
              <h2>{t('detail.scoresTitle')}</h2>
              {details.score_summary.groups.length === 1 && (
                <span className="score-summary-inline tabular-nums">
                  {details.score_summary.groups[0].label}{' '}
                  <strong>{formatAverage(details.score_summary.groups[0].average)}</strong>
                  {details.score_summary.groups[0].scale != null &&
                    ` / ${details.score_summary.groups[0].scale}`}
                </span>
              )}
              {details.score_summary.primary_source && (
                <span className="pill pill--xs pill--muted">
                  {details.score_summary.primary_source === 'override'
                    ? t('detail.sourceOverride')
                    : details.score_summary.primary_source === 'schema'
                      ? t('detail.sourceSchema')
                      : t('detail.sourceHeuristic')}
                </span>
              )}
            </div>
            {venueKey && (
              <button
                type="button"
                className="btn btn-ghost btn-xs"
                onClick={() => setScorePrefsOpen(true)}
              >
                <SlidersHorizontal size={13} aria-hidden="true" />
                <span>{t('detail.scorePrefsBtn')}</span>
              </button>
            )}
          </div>

          {details.score_diagnostics?.unrecognized_numeric_scores && (
            <div className="diag-notice" role="status">
              <div className="diag-notice-head">
                <HelpCircle size={15} aria-hidden="true" />
                <span>
                  {t('detail.unrecognizedNotice', { count: details.score_diagnostics.review_count })}
                </span>
                <button
                  type="button"
                  className="btn-link"
                  onClick={() => setScorePrefsOpen(true)}
                >
                  {t('detail.specifyScoreField')}
                </button>
                <button
                  type="button"
                  className="btn-link btn-link--muted"
                  onClick={() => setDiagOpen((v) => !v)}
                >
                  {diagOpen ? t('detail.hideDetectedFields') : t('detail.showDetectedFields')}
                </button>
              </div>
              {diagOpen && (
                <div className="diag-fields">
                  {details.score_diagnostics.fields.map((f) => (
                    <code key={f.key} className="code-chip">
                      {f.key} ({f.types.join('/')})
                    </code>
                  ))}
                </div>
              )}
            </div>
          )}

          {details.scores.length === 0 ? (
            <div className="score-table-empty">
              {details.paper_score ? (
                <p>
                  {t('detail.paperRecordScore', { label: details.paper_score.label })}
                  <strong className="tabular-nums">{displayValue(details.paper_score.raw, locale)}</strong>
                </p>
              ) : (
                <p className="field-hint">
                  {isArchived ? t('detail.noArchivedScores') : t('detail.noActiveScores')}
                </p>
              )}
            </div>
          ) : (
            <>
              <div
                className="table-wrapper"
                tabIndex={0}
                role="region"
                aria-label={t('detail.scoreTableAria')}
              >
                <table className="score-table">
                  <thead>
                    <tr>
                      <th scope="col">{t('detail.colReviewer')}</th>
                      {hasPrimaryScoreCol && <th scope="col">{primaryColLabel}</th>}
                      {hasConfidenceCol && <th scope="col">{t('detail.colConfidence')}</th>}
                      {subscoreColumns.map((col) => (
                        <th key={col.field} scope="col">
                          {col.label}
                        </th>
                      ))}
                      <th scope="col">{t('detail.colReplies')}</th>
                    </tr>
                  </thead>
                  <tbody>
                    {details.scores.map((row) => {
                      const dimByField = new Map<string, ScoreValue>();
                      (row.dimensions ?? []).forEach((d) => {
                        dimByField.set(d.normalized_field || d.field, d);
                      });
                      const rowTraj = scoreTrajectories[row.review_id] ?? {};
                      const primaryFieldKey = row.score?.normalized_field || row.score?.field || '';
                      const primaryTraj = primaryFieldKey ? rowTraj[primaryFieldKey] : undefined;
                      return (
                        <tr key={row.review_id}>
                          <th scope="row">
                            <button
                              type="button"
                              className="reviewer-jump-btn"
                              onClick={() => jumpToThread(row.review_id)}
                            >
                              {row.reviewer}
                            </button>
                          </th>
                          {hasPrimaryScoreCol && (
                            <ScoreCell
                              raw={row.score?.raw}
                              numeric={row.score?.numeric}
                              scaleMax={row.score?.scale_max}
                              trajectory={primaryTraj}
                              locale={locale}
                              notProvidedText={t('common.notProvided')}
                              trajectoryTitle={
                                primaryTraj
                                  ? t('detail.trajectoryTooltip', { traj: primaryTraj.values.join(' → ') })
                                  : undefined
                              }
                              tooltip={
                                row.score
                                  ? `${row.score.label} (${row.score.field}): ${displayValue(row.score.raw, locale)}`
                                  : t('common.notProvided')
                              }
                            />
                          )}
                          {hasConfidenceCol && (
                            <ScoreCell
                              raw={row.confidence}
                              numeric={row.confidence_numeric}
                              scaleMax={row.confidence_scale_max}
                              locale={locale}
                              notProvidedText={t('common.notProvided')}
                              tooltip={
                                row.confidence != null
                                  ? t('detail.confidenceTitle', { value: displayValue(row.confidence, locale) })
                                  : t('common.notProvided')
                              }
                            />
                          )}
                          {subscoreColumns.map((col) => {
                            const dim = dimByField.get(col.field);
                            const dimTraj = rowTraj[col.field];
                            return (
                              <ScoreCell
                                key={col.field}
                                raw={dim?.raw}
                                numeric={dim?.numeric}
                                scaleMax={dim?.scale_max ?? col.scale}
                                trajectory={dimTraj}
                                locale={locale}
                                notProvidedText={t('common.notProvided')}
                                trajectoryTitle={
                                  dimTraj
                                    ? t('detail.trajectoryTooltip', { traj: dimTraj.values.join(' → ') })
                                    : undefined
                                }
                                tooltip={
                                  dim
                                    ? `${dim.label} (${dim.field}): ${displayValue(dim.raw, locale)}`
                                    : t('common.notProvided')
                                }
                              />
                            );
                          })}
                          <td className="tabular-nums score-replies-td">
                            {t('detail.replyCountUnit', { count: row.author_reply_count })}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              {(details.score_summary.subscore_averages?.length ?? 0) > 0 && (
                <div className="score-avg-footer">
                  <span className="muted-meta">{t('detail.dimensionAverages')}</span>
                  {details.score_summary.groups.map((g) => (
                    <span key={`p-${g.field}`} className="subscore-pill subscore-pill--prominent tabular-nums">
                      <span>{scoreDimensionLabel(g.field, g.label, locale)}</span>
                      <strong>{formatAverage(g.average)}</strong>
                      {g.scale != null && <span className="subscore-scale">/{g.scale}</span>}
                    </span>
                  ))}
                  {details.score_summary.subscore_averages?.map((sub) => (
                    <span key={`s-${sub.field}`} className="subscore-pill tabular-nums">
                      <span className="subscore-label">{scoreDimensionLabel(sub.field, sub.label, locale)}</span>
                      <strong>{formatAverage(sub.average)}</strong>
                      {sub.scale != null && <span className="subscore-scale">/{sub.scale}</span>}
                    </span>
                  ))}
                </div>
              )}
            </>
          )}

          {/* Collapsible Score History Timeline */}
          {scoreHistoryGroups.length > 0 && (
            <div className="score-history-box">
              <button
                type="button"
                className="score-history-toggle"
                aria-expanded={scoreHistoryOpen}
                onClick={() => setScoreHistoryOpen((v) => !v)}
              >
                <span className="score-history-toggle-left">
                  <ChevronRight
                    size={14}
                    className={`collapse-chevron ${scoreHistoryOpen ? 'is-open' : ''}`}
                    aria-hidden="true"
                  />
                  <History size={14} aria-hidden="true" />
                  <strong>{t('detail.scoreHistoryTitle')}</strong>
                  <span className="muted-meta tabular-nums">
                    {scoreUpdatesCount > 0
                      ? t('detail.scoreHistoryCount', {
                          updates: scoreUpdatesCount,
                          total: scoreHistoryGroups.length,
                        })
                      : t('detail.scoreHistoryInitialOnly', { total: scoreHistoryGroups.length })}
                  </span>
                </span>
              </button>

              {scoreHistoryOpen && (
                <ol className="score-history-timeline collapse-panel-enter">
                  {scoreHistoryGroups.map((group) => {
                    const isUpdated = group.change_type === 'updated';
                    const dotClass =
                      group.dot_tone === 'up'
                        ? 'is-up'
                        : group.dot_tone === 'down'
                          ? 'is-down'
                          : group.dot_tone === 'updated'
                            ? 'is-updated'
                            : '';
                    const badgeClass = isUpdated
                      ? group.dot_tone === 'up'
                        ? 'pill pill--xs pill--good'
                        : group.dot_tone === 'down'
                          ? 'pill pill--xs pill--danger'
                          : 'pill pill--xs pill--info'
                      : 'pill pill--xs';
                    const canJump = threadReviewIds.has(group.review_id);

                    return (
                      <li key={group.key} className="score-history-item">
                        <span className={`score-history-dot ${dotClass}`} aria-hidden="true" />
                        <div className="score-history-card">
                          <div className="score-history-header">
                            <div className="score-history-meta">
                              {canJump ? (
                                <button
                                  type="button"
                                  className="score-history-reviewer"
                                  onClick={() => jumpToThread(group.review_id)}
                                >
                                  {group.reviewer}
                                </button>
                              ) : (
                                <strong className="score-history-reviewer-name">{group.reviewer}</strong>
                              )}
                              <span className={badgeClass}>
                                {isUpdated
                                  ? t('detail.scoreHistoryUpdatedBadge')
                                  : t('detail.scoreHistoryInitialBadge')}
                              </span>
                            </div>
                            <time
                              className="score-history-time muted-meta tabular-nums"
                              dateTime={
                                Number.isFinite(group.recorded_at)
                                  ? (() => {
                                      const dt = new Date(group.recorded_at * 1000);
                                      return Number.isFinite(dt.getTime()) ? dt.toISOString() : undefined;
                                    })()
                                  : undefined
                              }
                            >
                              {formatTime(group.recorded_at, timeOpts)}
                            </time>
                          </div>

                          <div className="score-history-chips">
                            {group.items.map((item) => {
                              const itemIsUpdated = item.change_type === 'updated';
                              const finiteDelta =
                                typeof item.delta === 'number' && Number.isFinite(item.delta)
                                  ? item.delta
                                  : null;
                              const isUp = (finiteDelta ?? 0) > 0;
                              const isDown = (finiteDelta ?? 0) < 0;
                              const isPrimary = item.role === 'primary';
                              const chipToneClass = itemIsUpdated
                                ? isUp
                                  ? 'score-history-chip--up'
                                  : isDown
                                    ? 'score-history-chip--down'
                                    : 'score-history-chip--updated'
                                : isPrimary
                                  ? 'score-history-chip--primary'
                                  : '';
                              const dimLabel = scoreDimensionLabel(item.field, item.label, locale);
                              const tooltip = itemIsUpdated
                                ? `${dimLabel}: ${item.old_raw ?? item.old_numeric ?? ''} → ${item.new_raw ?? item.new_numeric ?? ''}`
                                : `${dimLabel}: ${item.new_raw ?? item.new_numeric ?? ''}`;

                              return (
                                <span
                                  key={item.id}
                                  className={`score-history-chip tabular-nums ${chipToneClass}`}
                                  title={tooltip}
                                >
                                  <span className="score-history-chip-label">{dimLabel}</span>
                                  {itemIsUpdated ? (
                                    <span className="score-history-chip-change">
                                      <span className="score-history-chip-old">
                                        {item.old_numeric ?? item.old_raw}
                                      </span>
                                      <span className="score-history-chip-arrow" aria-hidden="true">
                                        →
                                      </span>
                                      <strong>{item.new_numeric ?? item.new_raw}</strong>
                                      {item.scale_max != null && (
                                        <span className="subscore-scale">/{item.scale_max}</span>
                                      )}
                                      {finiteDelta !== null && finiteDelta !== 0 && (
                                        <span
                                          className={`score-history-chip-delta ${
                                            isUp ? 'is-up' : 'is-down'
                                          }`}
                                        >
                                          {formatScoreDelta(finiteDelta)}
                                        </span>
                                      )}
                                    </span>
                                  ) : (
                                    <span className="score-history-chip-val">
                                      <strong>{item.new_numeric ?? item.new_raw}</strong>
                                      {item.scale_max != null && (
                                        <span className="subscore-scale">/{item.scale_max}</span>
                                      )}
                                    </span>
                                  )}
                                </span>
                              );
                            })}
                          </div>
                        </div>
                      </li>
                    );
                  })}
                </ol>
              )}
            </div>
          )}

          {/* Meta-review independent score strip */}
          {details.meta_scores && details.meta_scores.length > 0 && (
            <div className="meta-scores-box">
              <div className="meta-scores-label">{t('detail.metaScoresLabel')}</div>
              <div className="meta-scores-rows">
                {details.meta_scores.map((meta) => (
                  <div key={meta.note_id} className="meta-score-row">
                    <strong>{meta.reviewer}</strong>
                    {meta.score && (
                      <span
                        className="pill pill--info tabular-nums"
                        title={displayValue(meta.score.raw, locale)}
                      >
                        {meta.score.label}{' '}
                        <strong>
                          {meta.score.numeric ?? displayValue(meta.score.raw, locale).slice(0, 20)}
                        </strong>
                        {meta.score.scale_max != null && `/${meta.score.scale_max}`}
                      </span>
                    )}
                    {(meta.dimensions ?? [])
                      .filter((d) => d.role === 'subscore')
                      .map((d) => (
                        <span key={d.field} className="pill tabular-nums" title={displayValue(d.raw, locale)}>
                          {d.label} <strong>{d.numeric ?? displayValue(d.raw, locale)}</strong>
                          {d.scale_max != null && `/${d.scale_max}`}
                        </span>
                      ))}
                  </div>
                ))}
              </div>
            </div>
          )}
        </section>

        {/* Right: Compact Next Milestone Countdown Card + Expandable Full Timeline Drawer */}
        <aside className="surface milestone-panel">
          <div className="panel-header">
            <div className="panel-header-left">
              <h2>{t('detail.progressTitle')}</h2>
              <span className="pill pill--xs">{progressBasisLabel(details.progress?.basis, locale)}</span>
            </div>
          </div>

          <div className="milestone-panel-stage">
            <strong>{details.progress?.label || t('detail.stagePending')}</strong>
            {details.progress?.detail && (
              <p className="field-hint">{details.progress.detail}</p>
            )}
          </div>

          {nextEvent && cd ? (
            <div className={`countdown-card countdown-card--${cd.state}`}>
              <div className="countdown-card-kicker">
                <Clock size={13} aria-hidden="true" />
                <span>{t('detail.nextMilestoneNamed', { label: nextEvent.label })}</span>
              </div>
              <div className="countdown-card-value tabular-nums">{cd.text}</div>
              <div className="countdown-card-date">{dateLabel(nextEvent, timeOpts)}</div>
              <div className="countdown-card-hint">{cd.hint}</div>
            </div>
          ) : (
            <div className="countdown-card countdown-card--unknown">
              <div className="countdown-card-kicker">
                <Clock size={13} aria-hidden="true" />
                <span>{t('detail.nextMilestone')}</span>
              </div>
              <div className="countdown-card-hint">
                {details.progress?.next_announcement
                  ? `${t('card.expectedAnnouncement', { label: details.progress.next_announcement.label })} (${dateLabel(details.progress.next_announcement, timeOpts)})`
                  : isArchived
                    ? t('detail.archivedNoSchedule')
                    : t('detail.noUpcomingSchedule')}
              </div>
            </div>
          )}

          {details.progress?.next_announcement &&
            (!nextEvent || details.progress.next_announcement.key !== nextEvent.key) && (
              <p className="milestone-announcement">
                {t('card.expectedAnnouncement', { label: details.progress.next_announcement.label })} ·{' '}
                {dateLabel(details.progress.next_announcement, timeOpts)}
              </p>
            )}

          <div className="milestone-panel-footer">
            <button
              type="button"
              className="btn btn-secondary btn-sm btn-block"
              onClick={() => setTimelineOpen(true)}
            >
              <CalendarClock size={14} aria-hidden="true" />
              <span>
                {details.progress?.timeline?.length
                  ? t('detail.expandAllMilestones', { count: details.progress.timeline.length })
                  : t('detail.viewScheduleSources')}
              </span>
            </button>
          </div>
        </aside>
      </div>

      {/* Main Content Tabs */}
      <section className="detail-tabs-section">
        <div className="detail-tablist" role="tablist" aria-label={t('detail.tabViewsAria')}>
          {tabItems.map((tab, idx) => (
            <button
              key={tab.key}
              id={`detail-tab-${tab.key}`}
              type="button"
              role="tab"
              aria-selected={activeTab === tab.key}
              tabIndex={activeTab === tab.key ? 0 : -1}
              className="detail-tab"
              onClick={() => setActiveTab(tab.key)}
              onKeyDown={(e) => handleTabKeyDown(e, idx)}
            >
              <span>{tab.label}</span>
              {tab.count !== undefined && (
                <span className="tab-count tabular-nums">{tab.count}</span>
              )}
            </button>
          ))}
        </div>

        <div
          key={activeTab}
          role="tabpanel"
          aria-labelledby={`detail-tab-${activeTab}`}
          className="detail-tabpanel tab-panel-transition"
        >
          {activeTab === 'reviews' && (
            <div className="threads-stack">
              {details.threads.length === 0 ? (
                <div className="empty-card empty-card--compact">
                  <h3>{t('detail.noReviewsTitle')}</h3>
                  <p className="field-hint">{t('detail.noReviewsDesc')}</p>
                </div>
              ) : (
                details.threads.map((thread, index) => {
                  const root = notesById.get(thread.review_id);
                  const replies = thread.nodes.filter((n) => n.depth > 0);
                  return (
                    <section
                      key={thread.review_id}
                      id={`thread-${thread.review_id}`}
                      className="thread-block"
                    >
                      <header className="thread-header">
                        <div className="thread-header-left">
                          <h3>{thread.reviewer}</h3>
                          {thread.kind === 'ai_review' && (
                            <span className="pill pill--xs">AI Review</span>
                          )}
                        </div>
                        <div className="thread-header-meta tabular-nums">
                          <span>{t('detail.authorRepliesMeta', { count: thread.author_reply_count })}</span>
                          <span>·</span>
                          <span>{t('detail.followupRepliesMeta', { count: thread.reply_count })}</span>
                        </div>
                      </header>

                      {root && renderNoteCard(root, index === 0)}

                      {replies.length > 0 && (
                        <div className="thread-replies">
                          {replies.map((node) => {
                            const replyNote = notesById.get(node.note_id);
                            if (!replyNote) return null;
                            return (
                              <div
                                key={node.note_id}
                                className={`thread-reply-item thread-depth-${Math.min(node.depth, 3)}`}
                              >
                                {renderNoteCard(replyNote, index === 0 && replyNote.kind === 'response')}
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </section>
                  );
                })
              )}
            </div>
          )}

          {activeTab === 'decisions' && (
            <div className="notes-stack">
              {decisionNotes.length === 0 ? (
                <div className="empty-card empty-card--compact">
                  <h3>{t('detail.noDecisionsTitle')}</h3>
                  <p className="field-hint">{t('detail.noDecisionsDesc')}</p>
                </div>
              ) : (
                decisionNotes.map((n, idx) => renderNoteCard(n, idx === 0))
              )}
            </div>
          )}

          {activeTab === 'discussion' && (
            <div className="notes-stack">
              {discussionNotes.length === 0 ? (
                <div className="empty-card empty-card--compact">
                  <h3>{t('detail.noDiscussionTitle')}</h3>
                  <p className="field-hint">{t('detail.noDiscussionDesc')}</p>
                </div>
              ) : (
                discussionNotes.map((n, idx) => renderNoteCard(n, idx === 0))
              )}
            </div>
          )}

          {activeTab === 'overview' && (
            <div className="overview-stack">
              {details.paper.tldr && (
                <section className="surface overview-card overview-card--tldr">
                  <h3>TL;DR</h3>
                  <RichText value={details.paper.tldr} />
                </section>
              )}
              <section className="surface overview-card">
                <h3>{t('detail.abstractTitle')}</h3>
                <RichText
                  value={
                    details.paper.abstract ||
                    (details.has_snapshot ? t('detail.noAbstract') : t('card.awaitingFirstRead'))
                  }
                />
              </section>
              <section className="surface overview-card">
                <h3>{t('detail.attachmentsTitle')}</h3>
                <div className="resource-list">
                  {details.paper.pdf_url && (
                    <div className="resource-row">
                      <span>{t('detail.paperPdf')}</span>
                      <a
                        href={details.paper.pdf_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn-link"
                      >
                        {t('detail.viewPdf')} <ExternalLink size={12} aria-hidden="true" />
                      </a>
                    </div>
                  )}
                  {details.paper.supplements.map((sup) => (
                    <div key={sup} className="resource-row">
                      <span>{sup}</span>
                      <a
                        href={details.paper.openreview_url}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn-link"
                      >
                        {t('detail.viewInOpenReview')} <ExternalLink size={12} aria-hidden="true" />
                      </a>
                    </div>
                  ))}
                  {!details.paper.pdf_url && details.paper.supplements.length === 0 && (
                    <p className="field-hint">{t('detail.noAttachments')}</p>
                  )}
                </div>
              </section>
            </div>
          )}

          {activeTab === 'other' && (
            <div className="notes-stack">
              {otherNotes.map((n, idx) => renderNoteCard(n, idx === 0))}
            </div>
          )}
        </div>
      </section>

      {/* Full Timeline Drawer */}
      <Modal
        open={timelineOpen}
        title={t('detail.fullTimelineTitle')}
        subtitle={details.paper.venue}
        onClose={() => setTimelineOpen(false)}
        variant="drawer"
        size="md"
        footer={
          venueKey ? (
            <Link
              to={`/schedules?venue=${encodeURIComponent(venueKey)}`}
              className="btn btn-secondary btn-sm"
              onClick={() => setTimelineOpen(false)}
            >
              <CalendarClock size={14} aria-hidden="true" />
              <span>{t('detail.editVenueSchedule')}</span>
            </Link>
          ) : undefined
        }
      >
        <div className="timeline-drawer-content">
          {details.progress?.sources?.some((s) => s.refresh_failed || s.stale) && (
            <p className="banner-inline banner-inline--warn">{t('detail.scheduleStaleWarn')}</p>
          )}

          {details.progress?.timeline?.length ? (
            <ol className="vertical-timeline" aria-label={t('detail.timelineAria')}>
              {details.progress.timeline.map((ev) => {
                const st = eventState(ev, details.progress.next_event, now, timeOpts);
                const srcLabel =
                  ev.source === 'openreview'
                    ? t('detail.srcOpenReview')
                    : ev.source === 'manual'
                      ? t('detail.srcManual')
                      : t('detail.srcOfficial');
                return (
                  <li
                    key={`${ev.key}-${ev.date || ev.at || ''}`}
                    className={`vtimeline-item vtimeline-item--${st}`}
                    aria-current={st === 'next' ? 'step' : undefined}
                  >
                    <span className="vtimeline-dot" aria-hidden="true" />
                    <div className="vtimeline-body">
                      <div className="vtimeline-head">
                        <strong>{ev.label}</strong>
                        <span className={`pill pill--xs ${st === 'next' ? 'pill--good' : 'pill--muted'}`}>
                          {st === 'past'
                            ? t('detail.statePast')
                            : st === 'next'
                              ? t('detail.stateNext')
                              : t('detail.stateFuture')}
                        </span>
                      </div>
                      <div className="vtimeline-date tabular-nums">{dateLabel(ev, timeOpts)}</div>
                      <div className="vtimeline-meta">
                        <span>{t('detail.sourceLabel', { src: srcLabel })}</span>
                        {ev.source_url && (
                          <a
                            href={ev.source_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="btn-link"
                          >
                            {t('detail.viewSource')} <ExternalLink size={11} aria-hidden="true" />
                          </a>
                        )}
                      </div>
                    </div>
                  </li>
                );
              })}
            </ol>
          ) : (
            <p className="field-hint">{t('detail.noTimelineNodes')}</p>
          )}

          <div className="timeline-meta-footer">
            <p className="field-hint">
              {t('detail.observedCounts', {
                review: details.progress?.observed?.review ?? 0,
                response: details.progress?.observed?.response ?? 0,
                meta: details.progress?.observed?.meta_review ?? 0,
              })}
            </p>
            <p className="field-hint">{t('detail.timelineDisclaimer')}</p>
          </div>
        </div>
      </Modal>

      {/* Score Prefs Modal */}
      {venueKey && (
        <ScorePrefsModal
          open={scorePrefsOpen}
          venueId={venueKey}
          venueTitle={details.paper.venue}
          fields={details.available_score_fields ?? []}
          currentPrefs={details.score_prefs ?? { primary_field: null, hidden_fields: [] }}
          onClose={() => setScorePrefsOpen(false)}
          onSaved={() => void loadDetails({ silent: true })}
        />
      )}

      {/* Archive / Edit / Unarchive Modals */}
      <ArchiveModal
        target={archiveTarget}
        onClose={() => setArchiveTarget(null)}
        onDone={() => void loadDetails({ silent: true })}
      />
      <EditArchiveMetaModal
        target={editMetaTarget}
        onClose={() => setEditMetaTarget(null)}
        onDone={() => void loadDetails({ silent: true })}
      />
      <UnarchiveModal
        target={unarchiveTarget}
        accounts={state?.accounts ?? []}
        onClose={() => setUnarchiveTarget(null)}
        onDone={() => void loadDetails({ silent: true })}
      />
    </div>
  );
}
