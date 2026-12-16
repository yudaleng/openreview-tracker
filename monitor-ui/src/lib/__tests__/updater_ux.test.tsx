// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { I18nProvider, LOCALE_STORAGE_KEY, SUPPORTED_LOCALES, registerLocaleDictionary } from '../../i18n';
import { en } from '../../i18n/locales/en';
import { zhCN } from '../../i18n/locales/zh-CN';
import { zhTW } from '../../i18n/locales/zh-TW';
import { ja } from '../../i18n/locales/ja';
import { ko } from '../../i18n/locales/ko';
import { de } from '../../i18n/locales/de';
import { AppProvider, resetStartupUpdateCheckGuardForTests } from '../../context/AppContext';
import { AppShell } from '../../components/AppShell';
import { ReleaseNotesView } from '../../components/ReleaseNotesView';
import { SettingsPage } from '../../pages/SettingsPage';
import { parseReleaseNotes } from '../releaseNotes';
import {
  STARTUP_UPDATE_CHECK_DELAY_MS,
  UPDATE_CHECK_INTERVAL_MS,
  UPDATE_POLL_TICK_MS,
  writeCachedUpdateResult,
  writeLastUpdateCheckedAt,
} from '../desktop';
import type { UpdateCheckResult, UpdateProgressEvent } from '../../types';

(globalThis as unknown as { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

const SAMPLE_V013_NOTES = `Highlights / 核心更新
- **Full-Stack 6-Locale Internationalization / 全端 6 语种国际化支持**：Added native localization for **Simplified Chinese (\`zh-CN\`)**, **Traditional Chinese (\`zh-TW\`)**, **English (\`en\`)**, **Japanese (\`ja\`)**, **Korean (\`ko\`)**, and **German (\`de\`)** across the web workbench and Menu Bar popover (\`/tray\`). Unsupported locales fall back cleanly.
- **Modular Lazy Locale Chunks & Topbar Switcher / 模块化懒加载词典与顶栏 6 语切换器**：Split translations into on-demand Vite locale chunks and verified zero overflow.

### Fixed / 问题修复
- **Download Progress Bar / 修复更新下载进度条**：Streams real-time \`Channel\` progress with [release notes](https://github.com/yudaleng/openreview-tracker/releases) and ignores [bad](javascript:alert(1)) links.

---

## Desktop Installers (Menu Bar / System Tray)
Download \`*_aarch64.dmg\` below.
\`\`\`bash
sudo xattr -cr "/Applications/OpenReview Tracker.app"
\`\`\`

## Docker Multi-Arch Image
\`\`\`bash
docker pull ghcr.io/yudaleng/openreview-tracker:latest
\`\`\`

**Full Changelog**: https://github.com/yudaleng/openreview-tracker/compare/v0.1.2...v0.1.3
`;

function buildMockStateJson() {
  return {
    server_now: Math.floor(Date.now() / 1000),
    timezone: 'Asia/Shanghai',
    app_version: '0.1.3',
    repo_slug: 'yudaleng/openreview-tracker',
    desktop_mode: true,
    data_dir: '/tmp/orm-test',
    papers: [],
    active_papers: [],
    archived_papers: [],
    active_count: 0,
    archived_count: 0,
    active_limit: 20,
    total_limit: 100,
    interval: 300,
    language: 'en',
    username: '',
    has_password: false,
    accounts: [],
    default_account_id: null,
    has_webhook: false,
    has_feishu_secret: false,
    feishu_enabled: false,
    notification_channels: [],
    reminders: { enabled: false, lead_minutes: [1440, 60], date_only_time: '09:00' },
    venue_score_prefs: {},
    enabled: true,
    running: true,
    queued: 0,
    baselines: 0,
    heartbeat: Math.floor(Date.now() / 1000),
    checks: [],
    monitors: [],
    logs: [],
  };
}

function registerAllLocales() {
  registerLocaleDictionary('en', en);
  registerLocaleDictionary('zh-CN', zhCN);
  registerLocaleDictionary('zh-TW', zhTW);
  registerLocaleDictionary('ja', ja);
  registerLocaleDictionary('ko', ko);
  registerLocaleDictionary('de', de);
  expect(SUPPORTED_LOCALES).toHaveLength(6);
}

function stubBackendFetch() {
  const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === 'string' ? input : input.toString();
    if (url.includes('/api/session')) {
      return new Response(
        JSON.stringify({
          initialized: true,
          authenticated: true,
          desktop_mode: true,
          app_version: '0.1.3',
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } },
      );
    }
    if (url.includes('/api/state')) {
      return new Response(JSON.stringify(buildMockStateJson()), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    if (url.includes('/api/notifications/channels')) {
      return new Response(JSON.stringify({ channels: [], supported_types: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return new Response(JSON.stringify({}), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  });
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

describe('ReleaseNotesView rich Markdown rendering & bilingual highlight extraction', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    registerAllLocales();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    vi.restoreAllMocks();
  });

  it('filters boilerplate sections, picks bilingual titles per locale, and never leaks raw ** or ` tokens', () => {
    const zhSections = parseReleaseNotes(SAMPLE_V013_NOTES, 'zh-CN');
    expect(zhSections).toHaveLength(2);
    expect(zhSections[0].heading).toBeNull();
    expect(zhSections[0].items[0].title).toBe('全端 6 语种国际化支持');
    expect(zhSections[1].heading).toBe('问题修复');
    expect(zhSections[1].items[0].title).toBe('修复更新下载进度条');

    const enSections = parseReleaseNotes(SAMPLE_V013_NOTES, 'en');
    expect(enSections[0].items[0].title).toBe('Full-Stack 6-Locale Internationalization');
    expect(enSections[1].heading).toBe('Fixed');

    window.localStorage.setItem(LOCALE_STORAGE_KEY, 'zh-CN');
    act(() => {
      root.render(
        <I18nProvider>
          <ReleaseNotesView notes={SAMPLE_V013_NOTES} />
        </I18nProvider>,
      );
    });

    const text = container.textContent ?? '';
    expect(text).toContain('全端 6 语种国际化支持');
    expect(text).toContain('问题修复');
    expect(text).not.toContain('Highlights / 核心更新');
    expect(text).not.toContain('Desktop Installers');
    expect(text).not.toContain('docker pull');
    expect(text).not.toContain('Full Changelog');
    expect(text).not.toContain('xattr');
    expect(text).not.toContain('**');
    expect(text).not.toContain('`');

    // Inline code badges & bold emphasis are properly structured React nodes
    const codeNodes = Array.from(container.querySelectorAll('code.rn-code')).map((n) => n.textContent);
    expect(codeNodes).toContain('zh-CN');
    expect(codeNodes).toContain('Channel');
    expect(container.querySelectorAll('strong.rn-strong').length).toBeGreaterThan(0);

    // Safe https link rendered, javascript: URL stripped to plain text (XSS-proof)
    const anchors = Array.from(container.querySelectorAll('a'));
    expect(anchors).toHaveLength(1);
    expect(anchors[0].getAttribute('href')).toBe(
      'https://github.com/yudaleng/openreview-tracker/releases',
    );
    expect(container.innerHTML).not.toContain('javascript:');
  });

  it('escapes raw HTML/script payloads safely without dangerouslySetInnerHTML', () => {
    window.localStorage.setItem(LOCALE_STORAGE_KEY, 'en');
    act(() => {
      root.render(
        <I18nProvider>
          <ReleaseNotesView notes={'- **Security Fix**: Escaped `<img src=x onerror=alert(1)>` and <script>alert(1)</script>.'} />
        </I18nProvider>,
      );
    });
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('img')).toBeNull();
    expect(container.textContent).toContain('<script>alert(1)</script>');
  });
});

describe('Startup + 24h auto-update scheduler & one-time desktop notification', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-12-17T10:00:00Z'));
    window.localStorage.clear();
    resetStartupUpdateCheckGuardForTests();
    registerAllLocales();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    delete window.__TAURI__;
    delete window.__TAURI_INTERNALS__;
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it('runs cold-start check regardless of recent cache, enforces 24h periodic & focus checks, notifies once per version, and shows badges', async () => {
    stubBackendFetch();
    window.localStorage.setItem(LOCALE_STORAGE_KEY, 'en');
    // Even if checked 5 minutes ago before relaunch, cold startup must still check once.
    writeLastUpdateCheckedAt(Date.now() - 5 * 60 * 1000);

    let remoteVersion = '0.1.4';
    const invokeMock = vi.fn(async (cmd: string) => {
      if (cmd === 'get_desktop_info') {
        return {
          version: '0.1.3',
          platform: 'macos',
          arch: 'aarch64',
          autostart_enabled: false,
          updater_configured: true,
          repo_slug: 'yudaleng/openreview-tracker',
        };
      }
      if (cmd === 'check_for_updates') {
        return {
          status: 'update_available',
          current_version: '0.1.3',
          latest_version: remoteVersion,
          update_available: true,
          can_auto_install: true,
          repo_slug: 'yudaleng/openreview-tracker',
          release_url: `https://github.com/yudaleng/openreview-tracker/releases/tag/v${remoteVersion}`,
          release_notes: SAMPLE_V013_NOTES,
          published_at: '2026-12-17T08:00:00Z',
          error: null,
        } satisfies UpdateCheckResult;
      }
      if (cmd === 'send_desktop_notification') {
        return undefined;
      }
      return null;
    });

    window.__TAURI__ = {
      core: {
        invoke: invokeMock as unknown as <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>,
      },
    };

    await act(async () => {
      root.render(
        <I18nProvider>
          <MemoryRouter initialEntries={['/settings?tab=runtime']}>
            <AppProvider>
              <AppShell>
                <Routes>
                  <Route path="/settings" element={<SettingsPage />} />
                </Routes>
              </AppShell>
            </AppProvider>
          </MemoryRouter>
        </I18nProvider>,
      );
      await Promise.resolve();
      await Promise.resolve();
    });

    // Not fired immediately on mount (delayed to keep cold start fast)
    expect(invokeMock.mock.calls.filter(([c]) => c === 'check_for_updates')).toHaveLength(0);

    // Advance past startup delay (~4.5s)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(STARTUP_UPDATE_CHECK_DELAY_MS + 100);
    });

    expect(invokeMock.mock.calls.filter(([c]) => c === 'check_for_updates')).toHaveLength(1);
    expect(invokeMock.mock.calls.filter(([c]) => c === 'send_desktop_notification')).toHaveLength(1);

    // Topbar & Settings tab show restrained v0.1.4 badge
    expect(container.querySelector('.nav-update-badge')?.textContent).toContain('v0.1.4');
    expect(container.querySelector('.settings-tab-update-badge')?.textContent).toContain('v0.1.4');

    // Focusing window after only 2 hours does NOT trigger another check
    await act(async () => {
      vi.setSystemTime(Date.now() + 2 * 60 * 60 * 1000);
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
    });
    expect(invokeMock.mock.calls.filter(([c]) => c === 'check_for_updates')).toHaveLength(1);

    // Simulating system sleep / wake past 24 hours triggers overdue check on focus,
    // but same version (0.1.4) does NOT re-send desktop notification!
    await act(async () => {
      vi.setSystemTime(Date.now() + UPDATE_CHECK_INTERVAL_MS + 60_000);
      window.dispatchEvent(new Event('focus'));
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(invokeMock.mock.calls.filter(([c]) => c === 'check_for_updates')).toHaveLength(2);
    expect(invokeMock.mock.calls.filter(([c]) => c === 'send_desktop_notification')).toHaveLength(1);

    // Next 24h periodic tick discovers v0.1.5 -> checks AND notifies once for v0.1.5
    // Jump system clock by 23h first so advancing 1h fires the 1h periodic timer without looping 90k 1s ticks.
    remoteVersion = '0.1.5';
    await act(async () => {
      vi.setSystemTime(Date.now() + UPDATE_CHECK_INTERVAL_MS + 10_000);
      await vi.advanceTimersByTimeAsync(UPDATE_POLL_TICK_MS);
    });
    expect(invokeMock.mock.calls.filter(([c]) => c === 'check_for_updates')).toHaveLength(3);
    expect(invokeMock.mock.calls.filter(([c]) => c === 'send_desktop_notification')).toHaveLength(2);
  });
});

describe('Download progress bar UI across connecting, determinate, indeterminate, installing, and error phases', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    window.localStorage.clear();
    resetStartupUpdateCheckGuardForTests();
    window.sessionStorage.setItem('orm.startup_update_checked', '1');
    registerAllLocales();
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(() => {
    act(() => {
      root.unmount();
    });
    container.remove();
    delete window.__TAURI__;
    delete window.__TAURI_INTERNALS__;
    vi.restoreAllMocks();
  });

  it('renders native progress bar immediately on click, updates across all phases without double ellipsis, and recovers on error', async () => {
    stubBackendFetch();
    window.localStorage.setItem(LOCALE_STORAGE_KEY, 'en');

    writeCachedUpdateResult({
      status: 'update_available',
      current_version: '0.1.3',
      latest_version: '0.1.4',
      update_available: true,
      can_auto_install: true,
      repo_slug: 'yudaleng/openreview-tracker',
      release_url: 'https://github.com/yudaleng/openreview-tracker/releases/tag/v0.1.4',
      release_notes: SAMPLE_V013_NOTES,
      published_at: '2026-12-17T08:00:00Z',
      error: null,
    });

    let activeChannel: { onmessage: ((msg: UpdateProgressEvent) => void) | null } | null = null;
    let rejectInstall!: (err: Error) => void;

    class MockChannel<T> {
      onmessage: ((msg: T) => void) | null = null;
      constructor(cb?: (msg: T) => void) {
        this.onmessage = cb ?? null;
      }
    }

    const invokeMock = vi.fn(async (cmd: string, args?: Record<string, unknown>) => {
      if (cmd === 'get_desktop_info') {
        return {
          version: '0.1.3',
          platform: 'macos',
          arch: 'aarch64',
          autostart_enabled: false,
          updater_configured: true,
          repo_slug: 'yudaleng/openreview-tracker',
        };
      }
      if (cmd === 'install_update') {
        activeChannel = (args?.onEvent as { onmessage: ((msg: UpdateProgressEvent) => void) | null }) ?? null;
        return new Promise<void>((_resolve, reject) => {
          rejectInstall = reject;
        });
      }
      return null;
    });

    window.__TAURI__ = {
      core: {
        invoke: invokeMock as unknown as <T>(cmd: string, args?: Record<string, unknown>) => Promise<T>,
        Channel: MockChannel as never,
      },
    };

    await act(async () => {
      root.render(
        <I18nProvider>
          <MemoryRouter initialEntries={['/settings?tab=runtime']}>
            <AppProvider>
              <SettingsPage />
            </AppProvider>
          </MemoryRouter>
        </I18nProvider>,
      );
    });
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

    const installBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Download & Restart'),
    );
    expect(installBtn).toBeDefined();

    // 1. Click Download & Restart -> immediately renders indeterminate connecting progress bar!
    await act(async () => {
      installBtn!.click();
      await Promise.resolve();
    });

    const progressEl = container.querySelector<HTMLProgressElement>('progress.update-progress-native');
    expect(progressEl).not.toBeNull();
    expect(progressEl!.hasAttribute('value')).toBe(false);
    expect(installBtn!.textContent).toBe('Connecting…');
    expect(installBtn!.textContent).not.toContain('… …');
    expect(installBtn!.textContent).not.toContain('... ...');

    // 2. Indeterminate download chunk (Content-Length absent -> total = null):
    // progress bar stays visible and displays downloaded MB!
    await act(async () => {
      activeChannel?.onmessage?.({
        phase: 'downloading',
        downloaded: Math.round(14.2 * 1024 * 1024),
        total: null,
        percent: null,
      });
    });
    expect(progressEl!.hasAttribute('value')).toBe(false);
    expect(container.querySelector('.update-progress-stats')?.textContent).toContain('14.2 MB');
    expect(installBtn!.textContent).toBe('Downloading…');

    // 3. Determinate download chunk (18.6 MB / 29.1 MB · 64%)
    const totalBytes = Math.round(29.1 * 1024 * 1024);
    const dlBytes = Math.round(18.6 * 1024 * 1024);
    await act(async () => {
      activeChannel?.onmessage?.({
        phase: 'downloading',
        downloaded: dlBytes,
        total: totalBytes,
        percent: 64,
      });
    });
    expect(progressEl!.getAttribute('value')).toBe('64');
    expect(installBtn!.textContent).toBe('Downloading 64%');
    expect(container.querySelector('.update-progress-stats')?.textContent).toBe('18.6 MB / 29.1 MB · 64%');

    // 4. Installing & signature verification phase (100%)
    await act(async () => {
      activeChannel?.onmessage?.({
        phase: 'installing',
        downloaded: totalBytes,
        total: totalBytes,
        percent: 100,
      });
    });
    expect(progressEl!.getAttribute('value')).toBe('100');
    expect(container.querySelector('.update-progress-phase')?.textContent).toContain('Verifying signature');
    expect(container.querySelector('.update-progress-stats')?.textContent).toContain('100%');
    expect(installBtn!.textContent).toBe('Installing…');

    // 5. Error recovery: displays inline error and switches button to Retry Update
    await act(async () => {
      rejectInstall(new Error('Network reset by peer'));
      await Promise.resolve();
    });
    expect(container.querySelector('progress.update-progress-native')).toBeNull();
    expect(container.querySelector('[role="alert"]')?.textContent).toContain('Network reset by peer');
    expect(installBtn!.textContent).toBe('Retry Update');
  });
});
