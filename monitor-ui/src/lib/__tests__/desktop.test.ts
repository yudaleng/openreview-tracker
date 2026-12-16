// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest';
import {
  UPDATE_CHECK_INTERVAL_MS,
  checkForUpdates,
  formatByteSize,
  formatPlatformLabel,
  getDesktopInfo,
  installDesktopUpdate,
  isTauriRuntime,
  isUpdateCheckDue,
  readAutoCheckUpdatesPref,
  readCachedUpdateResult,
  readLastUpdateCheckedAt,
  sendDesktopNotification,
  setDesktopAutostart,
  shouldNotifyForUpdate,
  writeAutoCheckUpdatesPref,
  writeNotifiedUpdateVersion,
} from '../desktop';
import type { UpdateProgressEvent } from '../../types';

describe('Desktop bridge & update helpers', () => {
  afterEach(() => {
    delete window.__TAURI__;
    delete window.__TAURI_INTERNALS__;
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it('detects Tauri runtime and invokes desktop info & autostart commands', async () => {
    expect(isTauriRuntime()).toBe(false);
    expect(await getDesktopInfo()).toBeNull();

    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'get_desktop_info') {
        return {
          version: '0.1.0',
          platform: 'macos',
          arch: 'aarch64',
          autostart_enabled: false,
          updater_configured: false,
          repo_slug: 'yudaleng/openreview-tracker',
        };
      }
      if (cmd === 'set_autostart') {
        return { enabled: Boolean(args?.enabled) };
      }
      if (cmd === 'check_for_updates') {
        return {
          status: 'update_available',
          current_version: '0.1.0',
          latest_version: '0.2.0',
          update_available: true,
          can_auto_install: false,
          repo_slug: 'yudaleng/openreview-tracker',
          release_url: 'https://github.com/yudaleng/openreview-tracker/releases/tag/v0.2.0',
          release_notes: 'Release notes',
          published_at: null,
          error: null,
        };
      }
      return null;
    });

    window.__TAURI__ = {
      core: {
        invoke: invoke as unknown as <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>,
      },
    };
    expect(isTauriRuntime()).toBe(true);

    const info = await getDesktopInfo();
    expect(info?.version).toBe('0.1.0');
    expect(info?.platform).toBe('macos');

    const enabled = await setDesktopAutostart(true);
    expect(enabled).toBe(true);
    expect(invoke).toHaveBeenCalledWith('set_autostart', { enabled: true });

    const update = await checkForUpdates();
    expect(update.update_available).toBe(true);
    expect(update.latest_version).toBe('0.2.0');
    expect(readCachedUpdateResult()?.latest_version).toBe('0.2.0');
    expect(readCachedUpdateResult('0.1.0')?.latest_version).toBe('0.2.0');
    // Stale cached result is discarded after upgrading to a newer version
    expect(readCachedUpdateResult('0.2.0')).toBeNull();
  });

  it('persists auto-check updates preference and formats OS labels', () => {
    expect(readAutoCheckUpdatesPref()).toBe(true);
    writeAutoCheckUpdatesPref(false);
    expect(readAutoCheckUpdatesPref()).toBe(false);
    writeAutoCheckUpdatesPref(true);
    expect(readAutoCheckUpdatesPref()).toBe(true);

    expect(formatPlatformLabel('macos')).toBe('macOS');
    expect(formatPlatformLabel('windows')).toBe('Windows');
    expect(formatPlatformLabel('linux')).toBe('Linux');
    expect(formatByteSize(0)).toBe('0 B');
    expect(formatByteSize(512)).toBe('512 B');
    expect(formatByteSize(1536)).toBe('1.5 KB');
    expect(formatByteSize(Math.round(18.6 * 1024 * 1024))).toBe('18.6 MB');
  });

  it('tracks last checked timestamp, 24h schedule due logic, notification deduplication, and Channel progress', async () => {
    const base = 1_750_000_000_000;
    expect(isUpdateCheckDue(null, base)).toBe(true);
    expect(isUpdateCheckDue(base - 1000, base)).toBe(false);
    expect(isUpdateCheckDue(base - UPDATE_CHECK_INTERVAL_MS + 1, base)).toBe(false);
    expect(isUpdateCheckDue(base - UPDATE_CHECK_INTERVAL_MS, base)).toBe(true);

    const sampleUpdate = {
      status: 'update_available' as const,
      current_version: '0.1.3',
      latest_version: '0.1.4',
      update_available: true,
      can_auto_install: true,
      repo_slug: 'yudaleng/openreview-tracker',
      release_url: 'https://github.com/yudaleng/openreview-tracker/releases/tag/v0.1.4',
      release_notes: '- Highlight',
      published_at: null,
      error: null,
    };
    expect(shouldNotifyForUpdate(sampleUpdate, '0.1.3')).toBe(true);
    writeNotifiedUpdateVersion('0.1.4');
    expect(shouldNotifyForUpdate(sampleUpdate, '0.1.3')).toBe(false);
    expect(shouldNotifyForUpdate({ ...sampleUpdate, latest_version: '0.1.5' }, '0.1.3')).toBe(true);

    const received: UpdateProgressEvent[] = [];
    class FakeChannel<T> {
      onmessage: ((msg: T) => void) | null = null;
      constructor(cb?: (msg: T) => void) {
        this.onmessage = cb ?? null;
      }
    }
    const invoke = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'check_for_updates') return sampleUpdate;
      if (cmd === 'send_desktop_notification') return undefined;
      if (cmd === 'install_update') {
        const ch = args?.onEvent as FakeChannel<UpdateProgressEvent>;
        ch.onmessage?.({ phase: 'connecting', downloaded: 0, total: null, percent: null });
        ch.onmessage?.({ phase: 'downloading', downloaded: 500, total: 1000, percent: 50 });
        ch.onmessage?.({ phase: 'installing', downloaded: 1000, total: 1000, percent: 100 });
        return undefined;
      }
      return null;
    });

    window.__TAURI__ = {
      core: {
        invoke: invoke as unknown as <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>,
        Channel: FakeChannel as never,
      },
    };

    await checkForUpdates();
    expect(readLastUpdateCheckedAt()).not.toBeNull();
    expect(await sendDesktopNotification('Update', 'v0.1.4 ready')).toBe(true);

    await installDesktopUpdate((ev) => received.push(ev));
    expect(received.map((e) => e.phase)).toEqual(['connecting', 'downloading', 'installing']);
    expect(received[1].percent).toBe(50);
    expect(received[2].percent).toBe(100);
  });
});
