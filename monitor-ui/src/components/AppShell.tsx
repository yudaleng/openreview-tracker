import React, { useEffect, useRef, useState } from 'react';
import { Link, NavLink, useLocation, useNavigate } from 'react-router-dom';
import {
  Activity,
  CalendarClock,
  LayoutGrid,
  LogOut,
  Pause,
  Play,
  Plus,
  Settings,
  ChevronDown,
  ExternalLink,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { useI18n } from '../i18n';
import { apiPost } from '../lib/api';
import { formatTime, timeAgo } from '../lib/time';
import { LanguageSwitcher } from './LanguageSwitcher';

export function AppShell({ children }: { children: React.ReactNode }) {
  const { state, now, refreshState, pushToast, logout, hasAvailableUpdate, updateResult } = useApp();
  const { locale, t, resolvedTimezone } = useI18n();
  const location = useLocation();
  const navigate = useNavigate();
  const [popoverOpen, setPopoverOpen] = useState(false);
  const [toggling, setToggling] = useState(false);
  const capsuleRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setPopoverOpen(false);
  }, [location.pathname, location.search]);

  useEffect(() => {
    if (!popoverOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (capsuleRef.current && !capsuleRef.current.contains(e.target as Node)) {
        setPopoverOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') setPopoverOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKeyDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKeyDown);
    };
  }, [popoverOpen]);

  const activeCount = state?.active_count ?? 0;
  const archivedCount = state?.archived_count ?? 0;
  const errorCount = (state?.monitors ?? []).filter((m) => m.status !== 'archived' && m.failures > 0).length;
  const enabledChannelsCount = (state?.notification_channels ?? []).filter((ch) => ch.enabled).length;

  const statusMeta = (() => {
    if (!state) return { dot: 'muted', text: t('status.loading'), desc: t('status.loadingDesc') };
    if (activeCount === 0) {
      return {
        dot: 'muted',
        text: archivedCount > 0 ? t('status.sleeping', { archived: archivedCount }) : t('status.waitingAdd'),
        desc: archivedCount > 0 ? t('status.sleepingDesc') : t('status.waitingAddDesc'),
      };
    }
    if (!state.enabled) {
      return { dot: 'muted', text: t('status.pausedCount', { active: activeCount }), desc: t('status.pausedDesc') };
    }
    if (!state.running) {
      return { dot: 'warn', text: t('status.recovering', { active: activeCount }), desc: t('status.recoveringDesc') };
    }
    if (errorCount > 0) {
      return {
        dot: 'warn',
        text: t('status.withErrors', { active: activeCount, errors: errorCount }),
        desc: t('status.withErrorsDesc', { active: activeCount, errors: errorCount }),
      };
    }
    return {
      dot: 'good',
      text: t('status.running', { active: activeCount }),
      desc: t('status.runningDesc'),
    };
  })();

  const handleToggleMonitor = async () => {
    if (!state) return;
    setToggling(true);
    try {
      const action = state.enabled ? 'pause' : 'resume';
      const res = await apiPost<{ message: string }>(action, {});
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setToggling(false);
    }
  };

  const isWorkspaceActive =
    location.pathname === '/' ||
    location.pathname === '/add' ||
    location.pathname.startsWith('/papers/');

  const pollText = state
    ? state.interval % 60 === 0
      ? t('nav.everyMinutes', { count: state.interval / 60 })
      : t('nav.everySeconds', { count: state.interval })
    : '—';

  const channelsSummary =
    enabledChannelsCount > 0
      ? t('nav.channelsActive', { count: enabledChannelsCount })
      : state?.has_webhook
        ? t('common.paused')
        : t('common.notConfigured');

  return (
    <div className="app-shell">
      <header className="topbar">
        <div className="topbar-inner">
          <div className="topbar-left">
            <Link to="/" className="brand-link">
              <img src="/assets/monitor.svg" alt="" width={26} height={26} className="brand-mark" />
              <span className="brand-name">OpenReview Tracker</span>
            </Link>

            <nav className="topnav" aria-label={t('nav.mainAria')}>
              <Link
                to="/"
                className={`topnav-link ${isWorkspaceActive ? 'is-active' : ''}`}
                aria-current={isWorkspaceActive ? 'page' : undefined}
              >
                <LayoutGrid size={15} aria-hidden="true" />
                <span>{t('nav.workspace')}</span>
              </Link>
              <NavLink
                to="/schedules"
                className={({ isActive }) => `topnav-link ${isActive ? 'is-active' : ''}`}
              >
                <CalendarClock size={15} aria-hidden="true" />
                <span>{t('nav.schedules')}</span>
              </NavLink>
              <NavLink
                to="/settings"
                className={({ isActive }) => `topnav-link ${isActive ? 'is-active' : ''}`}
              >
                <Settings size={15} aria-hidden="true" />
                <span>{t('nav.settings')}</span>
                {hasAvailableUpdate && updateResult?.latest_version && (
                  <span
                    className="nav-update-badge tabular-nums"
                    title={t('desktop.updateAvailableTitle', { version: updateResult.latest_version })}
                    onClick={(ev) => {
                      ev.preventDefault();
                      ev.stopPropagation();
                      navigate('/settings?tab=runtime');
                    }}
                  >
                    <span className="nav-update-dot" aria-hidden="true" />
                    <span>v{updateResult.latest_version}</span>
                  </span>
                )}
              </NavLink>
            </nav>
          </div>

          <div className="topbar-right">
            <LanguageSwitcher />

            <div className="status-capsule-wrap" ref={capsuleRef}>
              <button
                type="button"
                className="status-capsule"
                aria-expanded={popoverOpen}
                aria-haspopup="true"
                onClick={() => setPopoverOpen((v) => !v)}
              >
                <span className={`status-dot status-dot--${statusMeta.dot}`} aria-hidden="true" />
                <span className="status-capsule-text tabular-nums">{statusMeta.text}</span>
                <ChevronDown size={14} className="status-capsule-caret" aria-hidden="true" />
              </button>

              {popoverOpen && state && (
                <div className="status-popover" role="region" aria-label={t('nav.statusRegionAria')}>
                  <div className="status-popover-head">
                    <div>
                      <div className="status-popover-title">
                        <span className={`status-dot status-dot--${statusMeta.dot}`} aria-hidden="true" />
                        <strong>{statusMeta.text}</strong>
                      </div>
                      <p className="field-hint">{statusMeta.desc}</p>
                    </div>
                  </div>

                  <dl className="status-popover-stats tabular-nums">
                    <div>
                      <dt>{t('nav.lastHeartbeat')}</dt>
                      <dd
                        title={
                          state.heartbeat
                            ? formatTime(state.heartbeat, { timeZone: resolvedTimezone, locale })
                            : ''
                        }
                      >
                        {timeAgo(state.heartbeat, now, { timeZone: resolvedTimezone, locale })}
                      </dd>
                    </div>
                    <div>
                      <dt>{t('nav.pollInterval')}</dt>
                      <dd>{pollText}</dd>
                    </div>
                    <div>
                      <dt>{t('nav.queuedNotifs')}</dt>
                      <dd>{t('nav.queuedUnit', { count: state.queued })}</dd>
                    </div>
                    <div>
                      <dt>{t('nav.notifChannels')}</dt>
                      <dd>{channelsSummary}</dd>
                    </div>
                  </dl>

                  <div className="status-popover-actions">
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      disabled={toggling || activeCount === 0}
                      onClick={handleToggleMonitor}
                    >
                      {state.enabled ? (
                        <>
                          <Pause size={13} aria-hidden="true" />
                          <span>{toggling ? t('nav.pausing') : t('nav.pausePolling')}</span>
                        </>
                      ) : (
                        <>
                          <Play size={13} aria-hidden="true" />
                          <span>{toggling ? t('nav.resuming') : t('nav.resumePolling')}</span>
                        </>
                      )}
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      onClick={() => {
                        setPopoverOpen(false);
                        navigate('/settings?tab=runtime');
                      }}
                    >
                      <Activity size={13} aria-hidden="true" />
                      <span>{t('nav.runtimeLogs')}</span>
                      <ExternalLink size={12} aria-hidden="true" />
                    </button>
                  </div>

                  {!state.desktop_mode && (
                    <div className="status-popover-footer">
                      <button type="button" className="btn-link btn-link--muted" onClick={() => void logout()}>
                        <LogOut size={13} aria-hidden="true" />
                        <span>{t('nav.logout')}</span>
                      </button>
                    </div>
                  )}
                </div>
              )}
            </div>

            <Link to="/add" className="btn btn-primary btn-sm topbar-add">
              <Plus size={15} aria-hidden="true" />
              <span>{t('nav.addPaper')}</span>
            </Link>
          </div>
        </div>
      </header>

      <main className="main-container" id="main" tabIndex={-1}>
        {children}
      </main>
    </div>
  );
}
