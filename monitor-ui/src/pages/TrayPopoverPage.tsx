import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  Archive,
  ArrowUpCircle,
  CalendarClock,
  ExternalLink,
  Loader2,
  Pause,
  Play,
  Plus,
  Power,
  RefreshCw,
  Settings,
  ShieldAlert,
  TrendingDown,
  TrendingUp,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { useI18n } from '../i18n';
import { apiPost } from '../lib/api';
import {
  UPDATE_CACHE_EVENT,
  hasActionableUpdate,
  hideTrayPopover,
  isTauriRuntime,
  openMainWindow,
  quitDesktopApp,
  readCachedUpdateResult,
} from '../lib/desktop';
import { primaryScoreAverage, primaryScoreScale } from '../lib/labels';
import { countdown } from '../lib/time';
import type { MonitorItem, UpdateCheckResult } from '../types';

function shortVenueTag(monitor: MonitorItem): string {
  const raw = (monitor.venue || monitor.venue_id || '').trim();
  if (!raw) return 'OpenReview';
  return raw.length > 22 ? `${raw.slice(0, 21)}…` : raw;
}

function formatScoreDelta(delta: number): string {
  const rounded = Math.round(delta * 100) / 100;
  return rounded > 0 ? `+${rounded}` : `${rounded}`;
}

export function TrayPopoverPage() {
  const { state, now, refreshState } = useApp();
  const { t, locale, resolvedTimezone } = useI18n();
  const [syncing, setSyncing] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [cachedUpdate, setCachedUpdate] = useState<UpdateCheckResult | null>(() => readCachedUpdateResult());

  useEffect(() => {
    document.title = t('tray.pageTitle');
  }, [t]);

  // Make document background transparent so macOS transparent popover window shows rounded card cleanly.
  useEffect(() => {
    document.documentElement.classList.add('tray-popover-root');
    document.body.classList.add('tray-popover-root');
    return () => {
      document.documentElement.classList.remove('tray-popover-root');
      document.body.classList.remove('tray-popover-root');
    };
  }, []);

  // Immediately refresh live state whenever Tauri reveals the popover, and close on Escape.
  useEffect(() => {
    const onOpen = () => {
      void refreshState({ silent: true });
      setCachedUpdate(readCachedUpdateResult(state?.app_version));
    };
    const onStorage = () => {
      setCachedUpdate(readCachedUpdateResult(state?.app_version));
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === 'Escape') {
        void hideTrayPopover();
      }
    };
    window.addEventListener('orm-tray-open', onOpen);
    window.addEventListener('storage', onStorage);
    window.addEventListener(UPDATE_CACHE_EVENT, onStorage);
    window.addEventListener('keydown', onKeyDown);
    return () => {
      window.removeEventListener('orm-tray-open', onOpen);
      window.removeEventListener('storage', onStorage);
      window.removeEventListener(UPDATE_CACHE_EVENT, onStorage);
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [refreshState, state?.app_version]);

  const activeMonitors = useMemo(
    () => (state?.monitors ?? []).filter((m) => m.status !== 'archived'),
    [state?.monitors],
  );

  const errorCount = useMemo(
    () => activeMonitors.filter((m) => m.failures > 0 || Boolean(m.last_error)).length,
    [activeMonitors],
  );

  const accountMfaMap = useMemo(() => {
    const map = new Map<string, boolean>();
    for (const acc of state?.accounts ?? []) {
      if (acc.auth_status === 'mfa_required' || acc.mfa_blocked) {
        map.set(acc.id, true);
      }
    }
    return map;
  }, [state?.accounts]);

  const handleSyncAll = useCallback(async () => {
    if (syncing) return;
    setSyncing(true);
    try {
      await apiPost('check-now', {});
      await refreshState({ silent: true });
    } catch {
      // Keep tray popover quiet and non-blocking
    } finally {
      window.setTimeout(() => setSyncing(false), 450);
    }
  }, [syncing, refreshState]);

  const handleToggleMonitoring = useCallback(async () => {
    if (toggling) return;
    setToggling(true);
    try {
      await apiPost('toggle', {});
      await refreshState({ silent: true });
    } catch {
      // Ignore toggle error when no active papers exist
    } finally {
      setToggling(false);
    }
  }, [toggling, refreshState]);

  const handleOpenMain = useCallback((route?: string) => {
    void openMainWindow(route).catch((err) => {
      console.error('[TrayPopover] failed to open main window:', err);
    });
  }, []);

  const handleQuit = useCallback(() => {
    void quitDesktopApp().catch((err) => {
      console.error('[TrayPopover] failed to quit desktop app:', err);
    });
  }, []);

  const activeCount = activeMonitors.length;
  const enabled = Boolean(state?.enabled);
  const running = Boolean(state?.running);
  const appVersion = state?.app_version || '0.1.6';
  const hasUpdate = hasActionableUpdate(cachedUpdate, appVersion);

  const statusTone: 'good' | 'warn' | 'muted' =
    activeCount === 0
      ? 'muted'
      : !enabled
        ? 'muted'
        : errorCount > 0
          ? 'warn'
          : running
            ? 'good'
            : 'muted';

  const statusText = useMemo(() => {
    if (activeCount === 0) return t('tray.statusIdle');
    if (!enabled) return t('tray.statusPaused');
    if (errorCount > 0) {
      return errorCount === 1
        ? t('tray.statusErrorsOne')
        : t('tray.statusErrorsMany', { count: errorCount });
    }
    return activeCount === 1
      ? t('tray.statusMonitoringOne')
      : t('tray.statusMonitoringMany', { count: activeCount });
  }, [activeCount, enabled, errorCount, t]);

  const timeOpts = useMemo(
    () => ({ timeZone: resolvedTimezone, locale }),
    [resolvedTimezone, locale],
  );

  return (
    <div className="tray-frame">
      <section className="tray-card" aria-label="OpenReview Tracker">
        {/* Top Status Header */}
        <header className="tray-header">
          <div className="tray-header-left">
            <span className="tray-brand-icon" aria-hidden="true">
              <img src="/assets/monitor.svg" alt="" width={26} height={26} className="brand-mark" />
            </span>
            <span className={`tray-status-pill tray-status-pill--${statusTone}`}>
              <span className={`status-dot status-dot--${statusTone}`} aria-hidden="true" />
              <span className="tabular-nums">{statusText}</span>
            </span>
          </div>

          <div className="tray-header-actions">
            <button
              type="button"
              className="tray-icon-btn"
              title={t('tray.syncAllTitle')}
              aria-label={t('tray.syncAllTitle')}
              disabled={syncing || activeCount === 0}
              onClick={() => void handleSyncAll()}
            >
              <RefreshCw size={14} className={syncing ? 'spin' : ''} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="tray-icon-btn"
              title={t('tray.openMainTitle')}
              aria-label={t('tray.openMainTitle')}
              onClick={() => handleOpenMain('/')}
            >
              <ExternalLink size={14} aria-hidden="true" />
            </button>
          </div>
        </header>

        {/* Active Papers Overview List */}
        <div className="tray-body">
          {!state ? (
            <div className="tray-loading">
              <Loader2 size={16} className="spin" aria-hidden="true" />
              <span>{t('common.connecting')}</span>
            </div>
          ) : activeMonitors.length === 0 ? (
            <div className="tray-empty">
              <p className="tray-empty-title">{t('tray.emptyTitle')}</p>
              <p className="tray-empty-desc">{t('tray.emptyDesc')}</p>
              <button
                type="button"
                className="btn btn-primary btn-sm"
                onClick={() => handleOpenMain('/add')}
              >
                <Plus size={14} aria-hidden="true" />
                <span>{t('tray.addFirstBtn')}</span>
              </button>
            </div>
          ) : (
            <ul className="tray-paper-list" role="list">
              {activeMonitors.map((paper) => {
                const avg = primaryScoreAverage(paper);
                const scale = primaryScoreScale(paper);
                const delta = paper.recent_score_delta?.delta ?? 0;
                const needsMfa =
                  (paper.account_id ? accountMfaMap.get(paper.account_id) : false) ||
                  paper.last_error?.category === 'mfa_required';
                const hasError = paper.failures > 0 || Boolean(paper.last_error);
                const nextEv = paper.progress?.next_event || paper.progress?.next_announcement || null;
                const countdownInfo = nextEv ? countdown(nextEv, now, timeOpts) : null;
                const countdownText =
                  countdownInfo && countdownInfo.state !== 'unknown' ? countdownInfo.text : null;
                const reviewCount = paper.score_summary?.review_count ?? 0;

                return (
                  <li key={paper.id}>
                    <button
                      type="button"
                      className="tray-paper-row"
                      onClick={() => handleOpenMain(`/papers/${encodeURIComponent(paper.id)}`)}
                    >
                      <div className="tray-paper-main">
                        <div className="tray-paper-top">
                          <span className="tray-venue-chip">{shortVenueTag(paper)}</span>
                          {nextEv && countdownText ? (
                            <span className="tray-milestone tabular-nums">
                              <CalendarClock size={11} aria-hidden="true" />
                              <span>
                                {nextEv.label} · {countdownText}
                              </span>
                            </span>
                          ) : (
                            <span className="tray-milestone tabular-nums">
                              {reviewCount > 0
                                ? t('tray.reviewsCount', { count: reviewCount })
                                : t('tray.noReviewsYet')}
                            </span>
                          )}
                        </div>
                        <span className="tray-paper-title">{paper.title || paper.id}</span>
                      </div>

                      <div className="tray-paper-right">
                        {needsMfa ? (
                          <span className="tray-badge tray-badge--warn">
                            <ShieldAlert size={11} aria-hidden="true" />
                            <span>{t('tray.badgeMfa')}</span>
                          </span>
                        ) : paper.archive_suggested ? (
                          <span className="tray-badge tray-badge--info">
                            <Archive size={11} aria-hidden="true" />
                            <span>{t('tray.badgeArchive')}</span>
                          </span>
                        ) : hasError && avg === null ? (
                          <span className="tray-badge tray-badge--danger">
                            <AlertTriangle size={11} aria-hidden="true" />
                            <span>{t('tray.badgeError')}</span>
                          </span>
                        ) : avg !== null ? (
                          <div className="tray-score-box tabular-nums">
                            <span className="tray-score-num">
                              {avg.toFixed(2)}
                              {scale ? <span className="tray-score-scale">/{scale}</span> : null}
                            </span>
                            {delta !== 0 && (
                              <span
                                className={`tray-score-delta ${
                                  delta > 0 ? 'tray-score-delta--up' : 'tray-score-delta--down'
                                }`}
                              >
                                {delta > 0 ? (
                                  <TrendingUp size={10} aria-hidden="true" />
                                ) : (
                                  <TrendingDown size={10} aria-hidden="true" />
                                )}
                                <span>{formatScoreDelta(delta)}</span>
                              </span>
                            )}
                          </div>
                        ) : (
                          <span className="tray-badge tray-badge--muted">{t('tray.badgePending')}</span>
                        )}
                      </div>
                    </button>
                  </li>
                );
              })}
            </ul>
          )}
        </div>

        {/* Bottom Quick Actions Footer */}
        <footer className="tray-footer">
          <button
            type="button"
            className={`tray-toggle-btn ${enabled ? 'is-running' : ''}`}
            disabled={toggling || activeCount === 0}
            onClick={() => void handleToggleMonitoring()}
          >
            {enabled ? <Pause size={12} aria-hidden="true" /> : <Play size={12} aria-hidden="true" />}
            <span>{enabled ? t('tray.pauseBtn') : t('tray.resumeBtn')}</span>
          </button>

          <div className="tray-footer-right">
            <button
              type="button"
              className={`tray-version-btn tabular-nums ${hasUpdate ? 'tray-version-btn--update' : ''}`}
              title={
                hasUpdate && cachedUpdate?.latest_version
                  ? t('tray.updateDotTitle', { version: cachedUpdate.latest_version })
                  : `v${appVersion}`
              }
              onClick={() => handleOpenMain('/settings?tab=runtime')}
            >
              {hasUpdate && cachedUpdate?.latest_version ? (
                <>
                  <ArrowUpCircle size={12} aria-hidden="true" />
                  <span>v{cachedUpdate.latest_version}</span>
                </>
              ) : (
                <span>v{appVersion}</span>
              )}
            </button>

            <button
              type="button"
              className="tray-icon-btn"
              title={t('tray.settingsTitle')}
              aria-label={t('tray.settingsTitle')}
              onClick={() => handleOpenMain('/settings?tab=runtime')}
            >
              <Settings size={14} aria-hidden="true" />
            </button>

            {isTauriRuntime() && (
              <button
                type="button"
                className="tray-icon-btn tray-icon-btn--danger"
                title={t('tray.quitTitle')}
                aria-label={t('tray.quitTitle')}
                onClick={() => handleQuit()}
              >
                <Power size={14} aria-hidden="true" />
              </button>
            )}
          </div>
        </footer>
      </section>
    </div>
  );
}
