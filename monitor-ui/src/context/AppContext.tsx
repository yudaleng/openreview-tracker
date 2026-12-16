import React, { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import type {
  AppState,
  DesktopEventsResponse,
  MonitorItem,
  SessionInfo,
  UpdateCheckResult,
  UpdateProgressEvent,
} from '../types';
import { ApiError, apiGet, apiPost, bootstrapDesktopSession, setDesktopToken, setUnauthorizedHandler } from '../lib/api';
import {
  STARTUP_UPDATE_CHECK_DELAY_MS,
  UPDATE_CACHE_EVENT,
  UPDATE_POLL_TICK_MS,
  checkForUpdates,
  hasActionableUpdate,
  installDesktopUpdate,
  isTauriRuntime,
  isUpdateCheckDue,
  normalizeSemver,
  readAutoCheckUpdatesPref,
  readCachedUpdateResult,
  readLastUpdateCheckedAt,
  sendDesktopNotification,
  shouldNotifyForUpdate,
  writeAutoCheckUpdatesPref,
  writeNotifiedUpdateVersion,
} from '../lib/desktop';
import { useI18n } from '../i18n';

export interface ToastItem {
  id: number;
  message: string;
  tone: 'default' | 'success' | 'error';
  leaving?: boolean;
}

interface ClockAnchor {
  seconds: number;
  tick: number;
}

const BROWSER_NOTIF_KEY = 'orm.browser_notifications';
const STARTUP_CHECKED_SESSION_KEY = 'orm.startup_update_checked';

let startupUpdateCheckDone = false;

export function resetStartupUpdateCheckGuardForTests(): void {
  startupUpdateCheckDone = false;
  try {
    window.sessionStorage.removeItem(STARTUP_CHECKED_SESSION_KEY);
  } catch {
    // Ignore storage errors in non-DOM environments
  }
}

interface AppContextValue {
  session: SessionInfo | null;
  bootLoading: boolean;
  state: AppState | null;
  stateLoading: boolean;
  stateError: string | null;
  now: number;
  toasts: ToastItem[];
  browserNotifEnabled: boolean;
  setBrowserNotifEnabled: (enabled: boolean) => void;
  pushToast: (message: string, tone?: ToastItem['tone']) => void;
  dismissToast: (id: number) => void;
  refreshSession: () => Promise<SessionInfo>;
  refreshState: (opts?: { silent?: boolean }) => Promise<AppState | null>;
  patchMonitor: (monitor: MonitorItem) => void;
  logout: () => Promise<void>;
  // Updater state & actions
  autoCheckUpdates: boolean;
  setAutoCheckUpdates: (enabled: boolean) => void;
  updateResult: UpdateCheckResult | null;
  hasAvailableUpdate: boolean;
  lastUpdateCheckedAt: number | null;
  checkingUpdate: boolean;
  installingUpdate: boolean;
  downloadProgress: UpdateProgressEvent | null;
  installError: string | null;
  runUpdateCheck: (opts?: { silent?: boolean }) => Promise<UpdateCheckResult | null>;
  startInstallUpdate: () => Promise<void>;
}

const AppContext = createContext<AppContextValue | null>(null);

export function AppProvider({ children }: { children: React.ReactNode }) {
  const { t, syncLocaleFromBackend } = useI18n();
  const navigate = useNavigate();
  const location = useLocation();
  const isTrayRoute = location.pathname === '/tray';

  const [session, setSession] = useState<SessionInfo | null>(null);
  const [bootLoading, setBootLoading] = useState(true);
  const [state, setState] = useState<AppState | null>(null);
  const [stateLoading, setStateLoading] = useState(false);
  const [stateError, setStateError] = useState<string | null>(null);
  const [toasts, setToasts] = useState<ToastItem[]>([]);
  const [now, setNow] = useState(() => Date.now() / 1000);
  const [browserNotifEnabled, setBrowserNotifEnabledState] = useState<boolean>(() => {
    try {
      return window.localStorage.getItem(BROWSER_NOTIF_KEY) === '1';
    } catch {
      return false;
    }
  });

  // Auto-update state shared across topbar, settings, and active downloads
  const [autoCheckUpdates, setAutoCheckUpdatesState] = useState<boolean>(() => readAutoCheckUpdatesPref());
  const [updateResult, setUpdateResult] = useState<UpdateCheckResult | null>(() => readCachedUpdateResult());
  const [lastUpdateCheckedAt, setLastUpdateCheckedAt] = useState<number | null>(() => readLastUpdateCheckedAt());
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [downloadProgress, setDownloadProgress] = useState<UpdateProgressEvent | null>(null);
  const [installError, setInstallError] = useState<string | null>(null);

  const anchorRef = useRef<ClockAnchor | null>(null);
  const toastSeqRef = useRef(1);
  const inFlightRef = useRef<Promise<AppState | null> | null>(null);
  const lastEventIdRef = useRef<number | null>(null);
  const updateCheckInFlightRef = useRef<Promise<UpdateCheckResult | null> | null>(null);
  const tRef = useRef(t);
  tRef.current = t;
  const autoCheckUpdatesRef = useRef(autoCheckUpdates);
  autoCheckUpdatesRef.current = autoCheckUpdates;
  const runningVersion = state?.app_version ?? session?.app_version ?? null;
  const runningVersionRef = useRef<string | null>(runningVersion);
  runningVersionRef.current = runningVersion;

  const setBrowserNotifEnabled = useCallback((enabled: boolean) => {
    setBrowserNotifEnabledState(enabled);
    try {
      window.localStorage.setItem(BROWSER_NOTIF_KEY, enabled ? '1' : '0');
    } catch {
      // Ignore storage errors
    }
  }, []);

  const computeNow = useCallback(() => {
    const anchor = anchorRef.current;
    if (!anchor) return Date.now() / 1000;
    return anchor.seconds + (performance.now() - anchor.tick) / 1000;
  }, []);

  const dismissToast = useCallback((id: number) => {
    const reduced =
      typeof window !== 'undefined' &&
      typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (reduced) {
      setToasts((prev) => prev.filter((item) => item.id !== id));
      return;
    }
    setToasts((prev) =>
      prev.map((item) => (item.id === id ? { ...item, leaving: true } : item)),
    );
    window.setTimeout(() => {
      setToasts((prev) => prev.filter((item) => item.id !== id));
    }, 160);
  }, []);

  const pushToast = useCallback(
    (message: string, tone: ToastItem['tone'] = 'default') => {
      const id = toastSeqRef.current++;
      setToasts((prev) => [...prev.slice(-3), { id, message, tone }]);
      window.setTimeout(() => {
        dismissToast(id);
      }, 5200);
    },
    [dismissToast],
  );

  const refreshState = useCallback(async (opts?: { silent?: boolean }): Promise<AppState | null> => {
    if (inFlightRef.current) return inFlightRef.current;
    if (!opts?.silent) setStateLoading(true);
    const promise = (async () => {
      try {
        const next = await apiGet<AppState>('state');
        if (Number.isFinite(next.server_now)) {
          anchorRef.current = { seconds: next.server_now, tick: performance.now() };
          setNow(next.server_now);
        }
        setState(next);
        setStateError(null);
        syncLocaleFromBackend(next.language);
        return next;
      } catch (err) {
        if (err instanceof ApiError && err.status === 401) {
          return null;
        }
        const msg = err instanceof Error ? err.message : t('common.operationFailed');
        setStateError(msg);
        if (!opts?.silent) pushToast(msg, 'error');
        return null;
      } finally {
        setStateLoading(false);
        inFlightRef.current = null;
      }
    })();
    inFlightRef.current = promise;
    return promise;
  }, [pushToast, syncLocaleFromBackend, t]);

  const refreshSession = useCallback(async (): Promise<SessionInfo> => {
    try {
      const info = await apiGet<SessionInfo>('session');
      setSession(info);
      if (info.authenticated) {
        await refreshState({ silent: true });
      } else {
        setState(null);
      }
      return info;
    } finally {
      setBootLoading(false);
    }
  }, [refreshState]);

  const patchMonitor = useCallback((updated: MonitorItem) => {
    setState((prev) => {
      if (!prev) return prev;
      const exists = prev.monitors.some((m) => m.id === updated.id);
      if (!exists) return prev;
      return {
        ...prev,
        monitors: prev.monitors.map((m) => (m.id === updated.id ? updated : m)),
      };
    });
  }, []);

  const logout = useCallback(async () => {
    try {
      await apiPost('logout', {});
    } catch {
      // Ignore logout failure and re-check session.
    }
    setState(null);
    lastEventIdRef.current = null;
    await refreshSession();
    pushToast(t('nav.loggedOut'));
  }, [refreshSession, pushToast, t]);

  useEffect(() => {
    setUnauthorizedHandler(() => {
      setState(null);
      lastEventIdRef.current = null;
      setSession((prev) => (prev ? { ...prev, authenticated: false } : { initialized: true, authenticated: false }));
    });
    return () => setUnauthorizedHandler(null);
  }, []);

  useEffect(() => {
    let active = true;
    const boot = async () => {
      try {
        const params = new URLSearchParams(window.location.search);
        const desktopToken = params.get('desktop_token');
        if (desktopToken) {
          setDesktopToken(desktopToken);
          params.delete('desktop_token');
          const nextSearch = params.toString();
          const cleanUrl = `${window.location.pathname}${nextSearch ? `?${nextSearch}` : ''}${window.location.hash}`;
          window.history.replaceState(null, '', cleanUrl);
          await bootstrapDesktopSession(desktopToken);
        }
      } catch (err) {
        if (active) {
          pushToast(`${t('common.operationFailed')}: ${err instanceof Error ? err.message : String(err)}`, 'error');
        }
      }
      if (!active) return;
      try {
        await refreshSession();
      } catch (err) {
        if (active) {
          setBootLoading(false);
          pushToast(`${t('common.operationFailed')}: ${err instanceof Error ? err.message : String(err)}`, 'error');
        }
      }
    };
    void boot();
    return () => {
      active = false;
    };
  }, [refreshSession, pushToast, t]);

  // Background 5-second state polling when authenticated and tab is visible.
  useEffect(() => {
    if (!session?.authenticated) return;
    const id = window.setInterval(() => {
      if (!document.hidden) {
        refreshState({ silent: true });
      }
    }, 5000);
    return () => window.clearInterval(id);
  }, [session?.authenticated, refreshState]);

  const isDesktopMode = Boolean(state?.desktop_mode || session?.desktop_mode);

  // Poll /api/events for browser native notifications when enabled & granted.
  // Disabled in Desktop App mode because Tauri delivers native OS notifications directly.
  useEffect(() => {
    if (!session?.authenticated || !browserNotifEnabled || isDesktopMode) return;
    if (typeof window === 'undefined' || typeof Notification === 'undefined' || Notification.permission !== 'granted') {
      return;
    }

    let cancelled = false;
    const pollEvents = async () => {
      try {
        if (lastEventIdRef.current === null) {
          const initial = await apiGet<DesktopEventsResponse>('events?since_id=0&limit=1');
          if (!cancelled) {
            lastEventIdRef.current = initial.latest_event_id;
          }
          return;
        }
        const res = await apiGet<DesktopEventsResponse>(
          `events?since_id=${lastEventIdRef.current}&limit=20`,
        );
        if (cancelled) return;
        if (res.latest_event_id > lastEventIdRef.current) {
          lastEventIdRef.current = res.latest_event_id;
        }
        for (const ev of res.events) {
          try {
            const notif = new Notification(ev.title, {
              body: ev.body.slice(0, 240),
              tag: `orm-${ev.id}`,
            });
            notif.onclick = () => {
              window.focus();
              if (ev.route) navigate(ev.route);
              notif.close();
            };
          } catch {
            // Ignore notification construction failure
          }
        }
      } catch {
        // Silent background poll
      }
    };

    void pollEvents();
    const id = window.setInterval(() => void pollEvents(), 15000);
    return () => {
      cancelled = true;
      window.clearInterval(id);
    };
  }, [session?.authenticated, browserNotifEnabled, isDesktopMode, navigate]);

  const setAutoCheckUpdates = useCallback((enabled: boolean) => {
    setAutoCheckUpdatesState(enabled);
    writeAutoCheckUpdatesPref(enabled);
  }, []);

  const runUpdateCheck = useCallback(
    async (opts?: { silent?: boolean }): Promise<UpdateCheckResult | null> => {
      if (updateCheckInFlightRef.current) {
        return updateCheckInFlightRef.current;
      }
      const silent = Boolean(opts?.silent);
      if (!silent) {
        setCheckingUpdate(true);
        setInstallError(null);
      }

      const task = (async (): Promise<UpdateCheckResult | null> => {
        try {
          const res = await checkForUpdates();
          setUpdateResult(res);
          if (res.status !== 'error') {
            setLastUpdateCheckedAt(readLastUpdateCheckedAt() ?? Date.now());
          }

          if (shouldNotifyForUpdate(res, runningVersionRef.current) && res.latest_version) {
            writeNotifiedUpdateVersion(res.latest_version);
            if (isTauriRuntime()) {
              const title = tRef.current('desktop.updateNotifTitle', {
                version: res.latest_version,
              });
              const body = tRef.current('desktop.updateNotifBody', {
                version: res.latest_version,
              });
              void sendDesktopNotification(title, body);
            }
          }

          if (!silent) {
            if (res.status === 'up_to_date') {
              pushToast(
                tRef.current('desktop.upToDate', { version: res.current_version }),
                'success',
              );
            } else if (res.status === 'update_available' && res.latest_version) {
              pushToast(
                tRef.current('desktop.updateAvailableTitle', { version: res.latest_version }),
                'default',
              );
            } else if (res.error) {
              pushToast(tRef.current('desktop.checkFailed', { error: res.error }), 'error');
            }
          }
          return res;
        } catch (err) {
          if (!silent) {
            const message = err instanceof Error ? err.message : String(err);
            pushToast(tRef.current('desktop.checkFailed', { error: message }), 'error');
          }
          return null;
        } finally {
          if (!silent) {
            setCheckingUpdate(false);
          }
          updateCheckInFlightRef.current = null;
        }
      })();

      updateCheckInFlightRef.current = task;
      return task;
    },
    [pushToast],
  );

  const startInstallUpdate = useCallback(async () => {
    setInstallingUpdate(true);
    setInstallError(null);
    setDownloadProgress({
      phase: 'connecting',
      downloaded: 0,
      total: null,
      percent: null,
    });
    try {
      await installDesktopUpdate((ev) => {
        setDownloadProgress(ev);
      });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      setInstallError(message);
      pushToast(tRef.current('desktop.installFailed', { error: message }), 'error');
      setInstallingUpdate(false);
      setDownloadProgress(null);
    }
  }, [pushToast]);

  // Discard stale cached update banner once the running version has caught up.
  useEffect(() => {
    if (!runningVersion || !updateResult) return;
    const cleanRunning = normalizeSemver(runningVersion);
    const cleanCachedCurrent = normalizeSemver(updateResult.current_version);
    const cleanCachedLatest = normalizeSemver(updateResult.latest_version);
    if (
      cleanRunning !== cleanCachedCurrent ||
      (updateResult.update_available && cleanCachedLatest === cleanRunning)
    ) {
      setUpdateResult(null);
    }
  }, [runningVersion, updateResult]);

  // Keep cached update result synchronized across windows (main <-> tray-popover).
  useEffect(() => {
    const syncFromStorage = () => {
      setUpdateResult(readCachedUpdateResult(runningVersionRef.current));
      setLastUpdateCheckedAt(readLastUpdateCheckedAt());
    };
    window.addEventListener('storage', syncFromStorage);
    window.addEventListener(UPDATE_CACHE_EVENT, syncFromStorage);
    return () => {
      window.removeEventListener('storage', syncFromStorage);
      window.removeEventListener(UPDATE_CACHE_EVENT, syncFromStorage);
    };
  }, []);

  // Automatic update scheduler (main window only):
  // 1) Guaranteed silent check once per cold app launch (~4.5s after auth ready, regardless of cache age)
  // 2) Every 24h during long-running tray residence (1h tick + window focus / sleep-wake visibility check)
  useEffect(() => {
    if (isTrayRoute || !session?.authenticated || !autoCheckUpdates) return;

    let startupTimer: number | null = null;
    const alreadyCheckedThisSession =
      startupUpdateCheckDone ||
      (() => {
        try {
          return window.sessionStorage.getItem(STARTUP_CHECKED_SESSION_KEY) === '1';
        } catch {
          return false;
        }
      })();

    if (!alreadyCheckedThisSession) {
      startupUpdateCheckDone = true;
      try {
        window.sessionStorage.setItem(STARTUP_CHECKED_SESSION_KEY, '1');
      } catch {
        // Ignore storage errors
      }
      startupTimer = window.setTimeout(() => {
        if (autoCheckUpdatesRef.current) {
          void runUpdateCheck({ silent: true });
        }
      }, STARTUP_UPDATE_CHECK_DELAY_MS);
    }

    const checkIfOverdue = () => {
      if (!autoCheckUpdatesRef.current) return;
      if (isUpdateCheckDue(readLastUpdateCheckedAt(), Date.now())) {
        void runUpdateCheck({ silent: true });
      }
    };

    const periodicId = window.setInterval(checkIfOverdue, UPDATE_POLL_TICK_MS);
    const onVisibility = () => {
      if (!document.hidden) {
        checkIfOverdue();
      }
    };
    const onFocus = () => {
      checkIfOverdue();
    };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('focus', onFocus);

    return () => {
      if (startupTimer !== null) {
        window.clearTimeout(startupTimer);
      }
      window.clearInterval(periodicId);
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('focus', onFocus);
    };
  }, [isTrayRoute, session?.authenticated, autoCheckUpdates, runUpdateCheck]);

  const hasAvailableUpdate = useMemo(
    () => hasActionableUpdate(updateResult, runningVersion),
    [updateResult, runningVersion],
  );

  // 1-second clock tick for live countdowns without triggering network requests.
  useEffect(() => {
    if (!session?.authenticated) return;
    const tick = () => {
      if (!document.hidden) {
        setNow(computeNow());
      }
    };
    const id = window.setInterval(tick, 1000);
    const onVisibility = () => {
      if (!document.hidden) {
        setNow(computeNow());
        refreshState({ silent: true });
      }
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', onVisibility);
    };
  }, [session?.authenticated, computeNow, refreshState]);

  const value = useMemo<AppContextValue>(
    () => ({
      session,
      bootLoading,
      state,
      stateLoading,
      stateError,
      now,
      toasts,
      browserNotifEnabled,
      setBrowserNotifEnabled,
      pushToast,
      dismissToast,
      refreshSession,
      refreshState,
      patchMonitor,
      logout,
      autoCheckUpdates,
      setAutoCheckUpdates,
      updateResult,
      hasAvailableUpdate,
      lastUpdateCheckedAt,
      checkingUpdate,
      installingUpdate,
      downloadProgress,
      installError,
      runUpdateCheck,
      startInstallUpdate,
    }),
    [
      session,
      bootLoading,
      state,
      stateLoading,
      stateError,
      now,
      toasts,
      browserNotifEnabled,
      setBrowserNotifEnabled,
      pushToast,
      dismissToast,
      refreshSession,
      refreshState,
      patchMonitor,
      logout,
      autoCheckUpdates,
      setAutoCheckUpdates,
      updateResult,
      hasAvailableUpdate,
      lastUpdateCheckedAt,
      checkingUpdate,
      installingUpdate,
      downloadProgress,
      installError,
      runUpdateCheck,
      startInstallUpdate,
    ],
  );

  return <AppContext.Provider value={value}>{children}</AppContext.Provider>;
}

export function useApp(): AppContextValue {
  const ctx = useContext(AppContext);
  if (!ctx) throw new Error('useApp must be used inside AppProvider');
  return ctx;
}
