import { apiGet } from './api';
import type { DesktopInfo, UpdateCheckResult, UpdateProgressEvent, UpdateProgressPhase } from '../types';

const AUTO_CHECK_UPDATES_KEY = 'orm.auto_check_updates';
const CACHED_UPDATE_KEY = 'orm.cached_update_check';
const LAST_UPDATE_CHECKED_AT_KEY = 'orm.last_update_checked_at';
const NOTIFIED_UPDATE_VERSION_KEY = 'orm.notified_update_version';

export const UPDATE_CACHE_EVENT = 'orm-update-cache-changed';
export const UPDATE_CHECK_INTERVAL_MS = 24 * 60 * 60 * 1000;
export const UPDATE_POLL_TICK_MS = 60 * 60 * 1000;
export const STARTUP_UPDATE_CHECK_DELAY_MS = 4500;

interface TauriChannelLike<T> {
  onmessage: ((message: T) => void) | null;
}

interface TauriGlobal {
  core?: {
    invoke?: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
    Channel?: new <T = unknown>(onmessage?: (message: T) => void) => TauriChannelLike<T>;
  };
  event?: {
    listen?: <T = unknown>(
      event: string,
      handler: (event: { payload: T }) => void,
    ) => Promise<() => void>;
  };
}

interface TauriInternals {
  invoke?: <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>;
  transformCallback?: (callback: (payload: unknown) => void, once?: boolean) => number;
  unregisterCallback?: (id: number) => void;
}

declare global {
  interface Window {
    __TAURI__?: TauriGlobal;
    __TAURI_INTERNALS__?: TauriInternals;
  }
}

function getTauriInvoke(): (<T>(cmd: string, args?: Record<string, unknown>) => Promise<T>) | null {
  if (typeof window === 'undefined') return null;
  if (typeof window.__TAURI__?.core?.invoke === 'function') {
    return window.__TAURI__.core.invoke;
  }
  if (typeof window.__TAURI_INTERNALS__?.invoke === 'function') {
    return window.__TAURI_INTERNALS__.invoke;
  }
  return null;
}

export function isTauriRuntime(): boolean {
  return getTauriInvoke() !== null;
}

export async function invokeDesktop<T>(cmd: string, args?: Record<string, unknown>): Promise<T> {
  const fn = getTauriInvoke();
  if (!fn) {
    throw new Error(`Tauri runtime unavailable for command: ${cmd}`);
  }
  return fn<T>(cmd, args);
}

export async function openMainWindow(route?: string): Promise<void> {
  if (isTauriRuntime()) {
    await invokeDesktop<void>('open_main_window', { route: route ?? null });
    return;
  }
  if (typeof window !== 'undefined' && route) {
    window.location.assign(route);
  }
}

export async function hideTrayPopover(): Promise<void> {
  if (isTauriRuntime()) {
    await invokeDesktop<void>('hide_tray_popover');
  }
}

export async function quitDesktopApp(): Promise<void> {
  if (isTauriRuntime()) {
    await invokeDesktop<void>('quit_app');
  }
}

export async function getDesktopInfo(): Promise<DesktopInfo | null> {
  if (!isTauriRuntime()) return null;
  try {
    return await invokeDesktop<DesktopInfo>('get_desktop_info');
  } catch {
    return null;
  }
}

export async function setDesktopAutostart(enabled: boolean): Promise<boolean> {
  const res = await invokeDesktop<{ enabled: boolean }>('set_autostart', { enabled });
  return Boolean(res?.enabled);
}

export async function setDesktopLanguage(lang: string): Promise<void> {
  if (!isTauriRuntime()) return;
  try {
    await invokeDesktop<void>('set_app_language', { lang });
  } catch {
    // Ignore when older desktop host lacks set_app_language
  }
}

export async function sendDesktopNotification(title: string, body: string): Promise<boolean> {
  if (!isTauriRuntime()) return false;
  try {
    await invokeDesktop<void>('send_desktop_notification', { title, body });
    return true;
  } catch {
    return false;
  }
}

export async function openExternalUrl(url: string): Promise<void> {
  if (isTauriRuntime()) {
    await invokeDesktop<void>('open_external_url', { url });
    return;
  }
  if (typeof window !== 'undefined') {
    window.open(url, '_blank', 'noopener,noreferrer');
  }
}

export function readAutoCheckUpdatesPref(): boolean {
  try {
    const raw = window.localStorage.getItem(AUTO_CHECK_UPDATES_KEY);
    // Default ON so users are informed of new releases unless they opt out.
    return raw === null ? true : raw === '1';
  } catch {
    return true;
  }
}

export function writeAutoCheckUpdatesPref(enabled: boolean): void {
  try {
    window.localStorage.setItem(AUTO_CHECK_UPDATES_KEY, enabled ? '1' : '0');
  } catch {
    // Ignore storage errors
  }
}

export function normalizeSemver(v: string | null | undefined): string {
  return (v ?? '').trim().replace(/^v/i, '');
}

export function readLastUpdateCheckedAt(): number | null {
  try {
    const raw = window.localStorage.getItem(LAST_UPDATE_CHECKED_AT_KEY);
    if (!raw) return null;
    const num = Number(raw);
    return Number.isFinite(num) && num > 0 ? num : null;
  } catch {
    return null;
  }
}

export function writeLastUpdateCheckedAt(timestampMs: number): void {
  if (!Number.isFinite(timestampMs) || timestampMs <= 0) return;
  try {
    window.localStorage.setItem(LAST_UPDATE_CHECKED_AT_KEY, String(Math.floor(timestampMs)));
  } catch {
    // Ignore storage errors
  }
}

export function isUpdateCheckDue(
  lastCheckedAt: number | null,
  nowMs: number = Date.now(),
  intervalMs: number = UPDATE_CHECK_INTERVAL_MS,
): boolean {
  if (lastCheckedAt === null || !Number.isFinite(lastCheckedAt) || lastCheckedAt <= 0) {
    return true;
  }
  // Guard against clock jumping backwards: if lastCheckedAt is in the future by >5m, treat as not due.
  const elapsed = nowMs - lastCheckedAt;
  return elapsed >= intervalMs;
}

export function readNotifiedUpdateVersion(): string | null {
  try {
    const raw = window.localStorage.getItem(NOTIFIED_UPDATE_VERSION_KEY);
    const clean = normalizeSemver(raw);
    return clean || null;
  } catch {
    return null;
  }
}

export function writeNotifiedUpdateVersion(version: string): void {
  const clean = normalizeSemver(version);
  if (!clean) return;
  try {
    window.localStorage.setItem(NOTIFIED_UPDATE_VERSION_KEY, clean);
  } catch {
    // Ignore storage errors
  }
}

export function hasActionableUpdate(
  result: UpdateCheckResult | null | undefined,
  currentVersion?: string | null,
): boolean {
  if (!result || result.status !== 'update_available' || !result.update_available) {
    return false;
  }
  const latest = normalizeSemver(result.latest_version);
  if (!latest) return false;
  const current = normalizeSemver(currentVersion ?? result.current_version);
  if (current && latest === current) return false;
  return true;
}

export function shouldNotifyForUpdate(
  result: UpdateCheckResult | null | undefined,
  currentVersion?: string | null,
): boolean {
  if (!hasActionableUpdate(result, currentVersion)) return false;
  const latest = normalizeSemver(result?.latest_version);
  if (!latest) return false;
  return readNotifiedUpdateVersion() !== latest;
}

export function readCachedUpdateResult(currentVersion?: string | null): UpdateCheckResult | null {
  try {
    const raw = window.localStorage.getItem(CACHED_UPDATE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as UpdateCheckResult;
    if (!parsed || typeof parsed.current_version !== 'string') {
      return null;
    }
    const cleanCurrent = normalizeSemver(currentVersion);
    if (cleanCurrent) {
      if (normalizeSemver(parsed.current_version) !== cleanCurrent) {
        return null;
      }
      if (parsed.update_available && normalizeSemver(parsed.latest_version) === cleanCurrent) {
        return null;
      }
    }
    return parsed;
  } catch {
    return null;
  }
}

export function writeCachedUpdateResult(result: UpdateCheckResult): void {
  try {
    window.localStorage.setItem(CACHED_UPDATE_KEY, JSON.stringify(result));
  } catch {
    // Ignore storage errors
  }
  if (typeof window !== 'undefined') {
    window.dispatchEvent(new CustomEvent(UPDATE_CACHE_EVENT, { detail: result }));
  }
}

export async function checkForUpdates(): Promise<UpdateCheckResult> {
  let result: UpdateCheckResult;
  if (isTauriRuntime()) {
    result = await invokeDesktop<UpdateCheckResult>('check_for_updates');
  } else {
    result = await apiGet<UpdateCheckResult>('version/check');
  }
  if (result.status !== 'error') {
    writeCachedUpdateResult(result);
    writeLastUpdateCheckedAt(Date.now());
  }
  return result;
}

export function normalizeUpdateProgressEvent(raw: unknown): UpdateProgressEvent | null {
  if (!raw || typeof raw !== 'object') return null;
  const rec = raw as Record<string, unknown>;
  const rawPhase = rec.phase;
  const phase: UpdateProgressPhase =
    rawPhase === 'connecting' || rawPhase === 'downloading' || rawPhase === 'installing'
      ? rawPhase
      : 'downloading';
  const downloaded =
    typeof rec.downloaded === 'number' && Number.isFinite(rec.downloaded) && rec.downloaded >= 0
      ? rec.downloaded
      : 0;
  const total =
    typeof rec.total === 'number' && Number.isFinite(rec.total) && rec.total > 0
      ? rec.total
      : null;
  let percent: number | null = null;
  if (typeof rec.percent === 'number' && Number.isFinite(rec.percent)) {
    percent = Math.max(0, Math.min(100, Math.round(rec.percent)));
  } else if (phase === 'installing') {
    percent = 100;
  } else if (total !== null && total > 0) {
    percent = Math.max(0, Math.min(100, Math.round((downloaded / total) * 100)));
  }
  return { phase, downloaded, total, percent };
}

export async function installDesktopUpdate(
  onProgress?: (event: UpdateProgressEvent) => void,
): Promise<void> {
  const emitNormalized = (raw: unknown) => {
    const normalized = normalizeUpdateProgressEvent(raw);
    if (normalized) {
      onProgress?.(normalized);
    }
  };

  let fallbackCallbackId: number | null = null;
  let unlistenEvent: (() => void) | null = null;
  let channelArg: unknown;

  const ChannelCtor = typeof window !== 'undefined' ? window.__TAURI__?.core?.Channel : undefined;
  if (typeof ChannelCtor === 'function') {
    const ch = new ChannelCtor<UpdateProgressEvent>((msg) => emitNormalized(msg));
    ch.onmessage = (msg) => emitNormalized(msg);
    channelArg = ch;
  } else if (
    typeof window !== 'undefined' &&
    typeof window.__TAURI_INTERNALS__?.transformCallback === 'function'
  ) {
    fallbackCallbackId = window.__TAURI_INTERNALS__.transformCallback((envelope: unknown) => {
      if (envelope && typeof envelope === 'object' && 'end' in envelope) {
        return;
      }
      const payload =
        envelope && typeof envelope === 'object' && 'message' in envelope
          ? (envelope as { message: unknown }).message
          : envelope;
      emitNormalized(payload);
    });
    channelArg = `__CHANNEL__:${fallbackCallbackId}`;
  } else {
    // Also support Tauri event listener fallback if a test or runtime lacks Channel
    const listenFn = typeof window !== 'undefined' ? window.__TAURI__?.event?.listen : undefined;
    if (typeof listenFn === 'function') {
      try {
        unlistenEvent = await listenFn<UpdateProgressEvent>('updater-progress', (ev) => {
          emitNormalized(ev?.payload);
        });
      } catch {
        // Ignore listener setup failure when Channel is unavailable
      }
    }
  }

  try {
    const args = channelArg !== undefined ? { onEvent: channelArg } : undefined;
    await invokeDesktop<void>('install_update', args);
  } finally {
    if (fallbackCallbackId !== null) {
      try {
        window.__TAURI_INTERNALS__?.unregisterCallback?.(fallbackCallbackId);
      } catch {
        // Ignore cleanup failure
      }
    }
    if (unlistenEvent) {
      try {
        unlistenEvent();
      } catch {
        // Ignore cleanup failure
      }
    }
  }
}

export function formatByteSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B';
  const kb = 1024;
  const mb = kb * 1024;
  const gb = mb * 1024;
  if (bytes >= gb) return `${(bytes / gb).toFixed(2)} GB`;
  if (bytes >= mb) return `${(bytes / mb).toFixed(1)} MB`;
  if (bytes >= kb) return `${(bytes / kb).toFixed(1)} KB`;
  return `${Math.round(bytes)} B`;
}

export function formatPlatformLabel(platform: string): string {
  switch (platform.toLowerCase()) {
    case 'macos':
      return 'macOS';
    case 'windows':
      return 'Windows';
    case 'linux':
      return 'Linux';
    default:
      return platform;
  }
}
