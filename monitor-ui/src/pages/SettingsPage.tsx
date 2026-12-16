import React, { useCallback, useEffect, useId, useMemo, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  Activity,
  Bell,
  BellRing,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Download,
  Edit3,
  ExternalLink,
  Globe,
  KeyRound,
  Loader2,
  Monitor,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Send,
  ShieldCheck,
  Sparkles,
  Star,
  Trash2,
  UserCog,
} from 'lucide-react';
import { useApp } from '../context/AppContext';
import { LOCALE_OPTIONS, useI18n, type I18nKey, type Locale } from '../i18n';
import { apiDelete, apiGet, apiPost, apiPut } from '../lib/api';
import {
  formatByteSize,
  formatPlatformLabel,
  getDesktopInfo,
  isTauriRuntime,
  openExternalUrl,
  setDesktopAutostart,
} from '../lib/desktop';
import { accountSessionBadge } from '../lib/labels';
import {
  DISPLAY_TIMEZONE_OPTIONS,
  formatTime,
  getBrowserTimeZone,
  timeAgo,
} from '../lib/time';
import type {
  AccountInfo,
  DesktopInfo,
  MonitorItem,
  NotificationChannel,
  NotificationChannelsResponse,
  NotificationChannelType,
} from '../types';
import { MfaVerifier } from '../components/MfaVerifier';
import { Modal } from '../components/Modal';
import { ReleaseNotesView } from '../components/ReleaseNotesView';
import { Select } from '../components/Select';
import { Switch } from '../components/Switch';

type SettingsTab = 'notifications' | 'accounts' | 'runtime';

const CHANNEL_TYPE_LIST: Array<{ type: NotificationChannelType; labelKey: I18nKey }> = [
  { type: 'feishu', labelKey: 'channel.feishu' },
  { type: 'email', labelKey: 'channel.email' },
  { type: 'telegram', labelKey: 'channel.telegram' },
  { type: 'discord', labelKey: 'channel.discord' },
  { type: 'slack', labelKey: 'channel.slack' },
  { type: 'dingtalk', labelKey: 'channel.dingtalk' },
  { type: 'wecom', labelKey: 'channel.wecom' },
  { type: 'bark', labelKey: 'channel.bark' },
  { type: 'webhook', labelKey: 'channel.webhook' },
];

export function SettingsPage() {
  const { state, hasAvailableUpdate, updateResult } = useApp();
  const { t } = useI18n();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawTab = searchParams.get('tab');
  const activeTab: SettingsTab =
    rawTab === 'accounts' || rawTab === 'runtime' ? rawTab : 'notifications';

  useEffect(() => {
    document.title = t('settings.pageTitle');
  }, [t]);

  const switchTab = (tab: SettingsTab) => {
    setSearchParams({ tab });
  };

  return (
    <div className="page-stack">
      <div className="page-head">
        <div className="panel-header-left">
          <h1>{t('settings.heading')}</h1>
          {state?.desktop_mode && (
            <span className="pill pill--good" title={state.data_dir ?? undefined}>
              <Monitor size={12} aria-hidden="true" />
              <span>{t('settings.desktopModeBadge')}</span>
            </span>
          )}
        </div>
        <p className="field-hint">{t('settings.subtitle')}</p>
      </div>

      <div className="settings-tabs" role="tablist" aria-label={t('settings.tabsAria')}>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'notifications'}
          className={`settings-tab ${activeTab === 'notifications' ? 'is-active' : ''}`}
          onClick={() => switchTab('notifications')}
        >
          <Bell size={15} aria-hidden="true" />
          <span>{t('settings.tabNotifications')}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'accounts'}
          className={`settings-tab ${activeTab === 'accounts' ? 'is-active' : ''}`}
          onClick={() => switchTab('accounts')}
        >
          <UserCog size={15} aria-hidden="true" />
          <span>{t('settings.tabAccounts')}</span>
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === 'runtime'}
          className={`settings-tab ${activeTab === 'runtime' ? 'is-active' : ''}`}
          onClick={() => switchTab('runtime')}
        >
          <Activity size={15} aria-hidden="true" />
          <span>{t('settings.tabRuntime')}</span>
          {hasAvailableUpdate && updateResult?.latest_version && (
            <span
              className="settings-tab-update-badge tabular-nums"
              title={t('desktop.updateAvailableTitle', { version: updateResult.latest_version })}
            >
              <span className="nav-update-dot" aria-hidden="true" />
              <span>v{updateResult.latest_version}</span>
            </span>
          )}
        </button>
      </div>

      <div key={activeTab} className="tab-panel-transition">
        {activeTab === 'notifications' && <NotificationsTab />}
        {activeTab === 'accounts' && <AccountsTab />}
        {activeTab === 'runtime' && <RuntimeTab />}
      </div>
    </div>
  );
}

/* ---------------- Tab 1: Multi-Channel Notifications, Desktop Alerts & Reminders ---------------- */

interface ChannelDraft {
  id: string | null;
  type: NotificationChannelType;
  name: string;
  enabled: boolean;
  // Dynamic form fields
  webhook: string;
  webhookUrl: string;
  url: string;
  secret: string;
  clearSecret: boolean;
  host: string;
  port: string;
  useSsl: boolean;
  username: string;
  password: string;
  clearPassword: boolean;
  fromAddr: string;
  toAddrs: string;
  botToken: string;
  chatId: string;
  barkServer: string;
  barkKey: string;
  barkGroup: string;
  existingConfig: Record<string, unknown>;
}

function emptyDraft(type: NotificationChannelType = 'feishu'): ChannelDraft {
  return {
    id: null,
    type,
    name: '',
    enabled: true,
    webhook: '',
    webhookUrl: '',
    url: '',
    secret: '',
    clearSecret: false,
    host: '',
    port: '465',
    useSsl: true,
    username: '',
    password: '',
    clearPassword: false,
    fromAddr: '',
    toAddrs: '',
    botToken: '',
    chatId: '',
    barkServer: 'https://api.day.app',
    barkKey: '',
    barkGroup: 'OpenReview Tracker',
    existingConfig: {},
  };
}

function draftFromChannel(ch: NotificationChannel): ChannelDraft {
  const cfg = ch.config || {};
  const toList = Array.isArray(cfg.to_addrs) ? cfg.to_addrs.join(', ') : '';
  return {
    ...emptyDraft(ch.type),
    id: ch.id,
    type: ch.type,
    name: ch.name,
    enabled: ch.enabled,
    host: String(cfg.host ?? ''),
    port: String(cfg.port ?? '465'),
    useSsl: Boolean(cfg.use_ssl ?? true),
    username: String(cfg.username ?? ''),
    fromAddr: String(cfg.from_addr ?? ''),
    toAddrs: toList,
    chatId: String(cfg.chat_id ?? ''),
    barkServer: String(cfg.server_url ?? 'https://api.day.app'),
    barkGroup: String(cfg.group ?? ''),
    existingConfig: cfg,
  };
}

function buildChannelPayload(draft: ChannelDraft): {
  config: Record<string, unknown>;
  clearSecrets: string[];
} {
  const clearSecrets: string[] = [];
  switch (draft.type) {
    case 'feishu':
      if (draft.clearSecret) clearSecrets.push('secret');
      return {
        config: {
          ...(draft.webhook.trim() ? { webhook: draft.webhook.trim() } : {}),
          ...(draft.secret.trim() ? { secret: draft.secret.trim() } : {}),
        },
        clearSecrets,
      };
    case 'email':
      if (draft.clearPassword) clearSecrets.push('password');
      return {
        config: {
          host: draft.host.trim(),
          port: Number(draft.port) || (draft.useSsl ? 465 : 587),
          use_ssl: draft.useSsl,
          username: draft.username.trim(),
          ...(draft.password ? { password: draft.password } : {}),
          from_addr: draft.fromAddr.trim(),
          to_addrs: draft.toAddrs.trim(),
        },
        clearSecrets,
      };
    case 'telegram':
      return {
        config: {
          ...(draft.botToken.trim() ? { bot_token: draft.botToken.trim() } : {}),
          chat_id: draft.chatId.trim(),
        },
        clearSecrets,
      };
    case 'discord':
    case 'slack':
    case 'wecom':
      return {
        config: {
          ...(draft.webhookUrl.trim() ? { webhook_url: draft.webhookUrl.trim() } : {}),
        },
        clearSecrets,
      };
    case 'dingtalk':
      if (draft.clearSecret) clearSecrets.push('secret');
      return {
        config: {
          ...(draft.webhookUrl.trim() ? { webhook_url: draft.webhookUrl.trim() } : {}),
          ...(draft.secret.trim() ? { secret: draft.secret.trim() } : {}),
        },
        clearSecrets,
      };
    case 'bark':
      return {
        config: {
          server_url: draft.barkServer.trim() || 'https://api.day.app',
          ...(draft.barkKey.trim() ? { device_key: draft.barkKey.trim() } : {}),
          group: draft.barkGroup.trim(),
        },
        clearSecrets,
      };
    case 'webhook':
      if (draft.clearSecret) clearSecrets.push('secret');
      return {
        config: {
          ...(draft.url.trim() ? { url: draft.url.trim() } : {}),
          ...(draft.secret.trim() ? { secret: draft.secret.trim() } : {}),
        },
        clearSecrets,
      };
  }
}

function NotificationsTab() {
  const { state, refreshState, pushToast, browserNotifEnabled, setBrowserNotifEnabled } = useApp();
  const { t } = useI18n();

  const [channels, setChannels] = useState<NotificationChannel[]>([]);
  const [channelsLoaded, setChannelsLoaded] = useState(false);
  const [draft, setDraft] = useState<ChannelDraft | null>(null);
  const [savingChannel, setSavingChannel] = useState(false);
  const [channelError, setChannelError] = useState('');
  const [testingId, setTestingId] = useState<string | null>(null);
  const [togglingId, setTogglingId] = useState<string | null>(null);
  const [deleteTarget, setDeleteTarget] = useState<NotificationChannel | null>(null);
  const [deletingChannel, setDeletingChannel] = useState(false);

  // Browser notification permission state
  const [notifPerm, setNotifPerm] = useState<string>(() =>
    typeof window !== 'undefined' && typeof Notification !== 'undefined'
      ? Notification.permission
      : 'unsupported',
  );

  // Reminder form state with explicit dirty guard
  const [remEnabled, setRemEnabled] = useState(true);
  const [remLeads, setRemLeads] = useState('1440, 60');
  const [dateOnlyTime, setDateOnlyTime] = useState('09:00');
  const [remDirty, setRemDirty] = useState(false);
  const [savingRem, setSavingRem] = useState(false);
  const [remError, setRemError] = useState('');

  const leadsId = useId();
  const timeId = useId();

  const loadChannels = useCallback(async () => {
    try {
      const res = await apiGet<NotificationChannelsResponse>('notifications/channels');
      setChannels(res.channels);
      setChannelsLoaded(true);
    } catch {
      if (state?.notification_channels) {
        setChannels(state.notification_channels);
        setChannelsLoaded(true);
      }
    }
  }, [state?.notification_channels]);

  useEffect(() => {
    void loadChannels();
  }, [loadChannels]);

  useEffect(() => {
    if (!state || remDirty) return;
    setRemEnabled(state.reminders.enabled);
    setRemLeads(state.reminders.lead_minutes.join(', '));
    setDateOnlyTime(state.reminders.date_only_time);
  }, [state, remDirty]);

  const channelTypeLabel = (type: NotificationChannelType) => {
    const found = CHANNEL_TYPE_LIST.find((item) => item.type === type);
    return found ? t(found.labelKey) : type;
  };

  const handleSaveChannel = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!draft) return;
    setSavingChannel(true);
    setChannelError('');
    try {
      const { config, clearSecrets } = buildChannelPayload(draft);
      if (draft.id) {
        const res = await apiPut<{ message: string }>(
          `notifications/channels/${encodeURIComponent(draft.id)}`,
          {
            name: draft.name.trim(),
            enabled: draft.enabled,
            config,
            clear_secrets: clearSecrets,
          },
        );
        pushToast(res.message, 'success');
      } else {
        const res = await apiPost<{ message: string }>('notifications/channels', {
          type: draft.type,
          name: draft.name.trim(),
          enabled: draft.enabled,
          config,
        });
        pushToast(res.message, 'success');
      }
      setDraft(null);
      await loadChannels();
      await refreshState({ silent: true });
    } catch (err) {
      setChannelError(err instanceof Error ? err.message : t('common.operationFailed'));
    } finally {
      setSavingChannel(false);
    }
  };

  const handleToggleChannel = async (ch: NotificationChannel) => {
    setTogglingId(ch.id);
    try {
      const res = await apiPut<{ message: string }>(
        `notifications/channels/${encodeURIComponent(ch.id)}`,
        { enabled: !ch.enabled, config: {} },
      );
      pushToast(res.message, 'success');
      await loadChannels();
      await refreshState({ silent: true });
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setTogglingId(null);
    }
  };

  const handleTestChannel = async (ch: NotificationChannel) => {
    setTestingId(ch.id);
    try {
      const res = await apiPost<{ message: string }>(
        `notifications/channels/${encodeURIComponent(ch.id)}/test`,
        {},
      );
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setTestingId(null);
    }
  };

  const handleConfirmDeleteChannel = async () => {
    if (!deleteTarget) return;
    setDeletingChannel(true);
    try {
      await apiDelete(`notifications/channels/${encodeURIComponent(deleteTarget.id)}`);
      setDeleteTarget(null);
      pushToast(t('notif.deleted'), 'success');
      await loadChannels();
      await refreshState({ silent: true });
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setDeletingChannel(false);
    }
  };

  const handleToggleBrowserNotif = async (checked: boolean) => {
    if (!checked) {
      setBrowserNotifEnabled(false);
      return;
    }
    if (typeof window === 'undefined' || typeof Notification === 'undefined') {
      setNotifPerm('unsupported');
      return;
    }
    if (Notification.permission === 'granted') {
      setNotifPerm('granted');
      setBrowserNotifEnabled(true);
      return;
    }
    if (Notification.permission === 'denied') {
      setNotifPerm('denied');
      pushToast(t('notif.desktopDeniedHint'), 'error');
      return;
    }
    try {
      const perm = await Notification.requestPermission();
      setNotifPerm(perm);
      if (perm === 'granted') {
        setBrowserNotifEnabled(true);
      } else {
        setBrowserNotifEnabled(false);
      }
    } catch {
      setBrowserNotifEnabled(false);
    }
  };

  const handleTestBrowserNotif = () => {
    if (typeof Notification === 'undefined' || Notification.permission !== 'granted') return;
    new Notification(t('notif.desktopTestTitle'), {
      body: t('notif.desktopTestBody'),
    });
  };

  const handleSaveReminders = async (e: React.FormEvent) => {
    e.preventDefault();
    const parts = remLeads
      .trim()
      .split(/[,，\s]+/)
      .filter(Boolean);
    if (
      !parts.length ||
      parts.length > 8 ||
      parts.some((v) => !/^\d+$/.test(v) || Number(v) < 1 || Number(v) > 43200)
    ) {
      setRemError(t('rem.invalidLeads'));
      return;
    }
    setSavingRem(true);
    setRemError('');
    try {
      const res = await apiPost<{ message: string }>('reminders', {
        enabled: remEnabled,
        lead_minutes: parts.map(Number),
        date_only_time: dateOnlyTime,
      });
      setRemDirty(false);
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      setRemError(err instanceof Error ? err.message : t('common.operationFailed'));
    } finally {
      setSavingRem(false);
    }
  };

  const enabledChannelsCount = channels.filter((ch) => ch.enabled).length;
  const reminderStatus = !state
    ? ''
    : !state.reminders.enabled
      ? t('rem.statusOff')
      : !state.enabled
        ? t('rem.statusPaused')
        : enabledChannelsCount === 0 && !state.feishu_enabled
          ? t('rem.statusNoChannels')
          : t('rem.statusRunning');

  return (
    <div className="page-stack">
      {/* Multi-Channel Notification Center */}
      <section className="surface form-card">
        <div className="panel-header">
          <div className="panel-header-left">
            <h2>{t('notif.centerTitle')}</h2>
            <span className={`pill ${enabledChannelsCount > 0 ? 'pill--good' : 'pill--muted'}`}>
              {enabledChannelsCount > 0
                ? t('nav.channelsActive', { count: enabledChannelsCount })
                : t('common.notConfigured')}
            </span>
          </div>
          <button
            type="button"
            className="btn btn-primary btn-sm"
            onClick={() => {
              setChannelError('');
              setDraft(emptyDraft('feishu'));
            }}
          >
            <Plus size={14} aria-hidden="true" />
            <span>{t('notif.addChannel')}</span>
          </button>
        </div>

        <p className="field-hint">{t('notif.centerSubtitle')}</p>

        {channelsLoaded && channels.length === 0 ? (
          <div className="empty-card empty-card--compact">
            <h3>{t('notif.emptyTitle')}</h3>
            <p className="field-hint">{t('notif.emptyDesc')}</p>
          </div>
        ) : (
          <div className="channel-list">
            {channels.map((ch) => (
              <article key={ch.id} className={`channel-card ${ch.enabled ? '' : 'is-disabled'}`}>
                <div className="channel-card-main">
                  <div className="channel-card-head">
                    <strong>{ch.name}</strong>
                    <span className="pill pill--xs pill--info">{channelTypeLabel(ch.type)}</span>
                    <span className={`pill pill--xs ${ch.enabled ? 'pill--good' : 'pill--muted'}`}>
                      {ch.enabled ? t('common.enabled') : t('common.disabled')}
                    </span>
                  </div>
                  {ch.summary && <div className="channel-card-summary mono-meta">{ch.summary}</div>}
                </div>

                <div className="channel-card-actions">
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs"
                    disabled={togglingId === ch.id}
                    onClick={() => void handleToggleChannel(ch)}
                  >
                    {ch.enabled ? <Pause size={12} aria-hidden="true" /> : <Play size={12} aria-hidden="true" />}
                    <span>{ch.enabled ? t('common.disabled') : t('common.enabled')}</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-secondary btn-xs"
                    disabled={testingId === ch.id}
                    onClick={() => void handleTestChannel(ch)}
                  >
                    <Send size={12} aria-hidden="true" />
                    <span>{testingId === ch.id ? t('notif.testingBtn') : t('notif.testBtn')}</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost btn-xs"
                    onClick={() => {
                      setChannelError('');
                      setDraft(draftFromChannel(ch));
                    }}
                  >
                    <Edit3 size={12} aria-hidden="true" />
                    <span>{t('common.edit')}</span>
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost btn-ghost--danger btn-xs"
                    onClick={() => setDeleteTarget(ch)}
                  >
                    <Trash2 size={12} aria-hidden="true" />
                    <span>{t('common.delete')}</span>
                  </button>
                </div>
              </article>
            ))}
          </div>
        )}
      </section>

      {/* Bottom 2-column: Browser/Desktop Native Notifications + Milestone Reminders */}
      <div className="settings-two-col">
        <section className="surface form-card">
          <div className="panel-header">
            <div className="panel-header-left">
              <BellRing size={16} aria-hidden="true" />
              <h2>{t('notif.desktopTitle')}</h2>
            </div>
            {state?.desktop_mode ? (
              <span className="pill pill--good">{t('notif.desktopNativeManaged')}</span>
            ) : (
              <span
                className={`pill ${
                  notifPerm === 'granted' && browserNotifEnabled
                    ? 'pill--good'
                    : notifPerm === 'denied'
                      ? 'pill--warn'
                      : 'pill--muted'
                }`}
              >
                {notifPerm === 'granted'
                  ? t('notif.desktopPermGranted')
                  : notifPerm === 'denied'
                    ? t('notif.desktopPermDenied')
                    : notifPerm === 'unsupported'
                      ? t('notif.desktopPermUnsupported')
                      : t('notif.desktopPermDefault')}
              </span>
            )}
          </div>

          {state?.desktop_mode ? (
            <p className="field-hint">{t('notif.desktopNativeManagedDesc')}</p>
          ) : (
            <>
              <p className="field-hint">{t('notif.desktopDesc')}</p>

              <Switch
                checked={browserNotifEnabled && notifPerm === 'granted'}
                disabled={notifPerm === 'unsupported'}
                onChange={(checked) => void handleToggleBrowserNotif(checked)}
                label={t('notif.desktopToggle')}
              />

              {notifPerm === 'denied' && <p className="inline-error">{t('notif.desktopDeniedHint')}</p>}

              <div className="form-actions">
                <button
                  type="button"
                  className="btn btn-secondary btn-sm"
                  disabled={notifPerm !== 'granted'}
                  onClick={handleTestBrowserNotif}
                >
                  <BellRing size={13} aria-hidden="true" />
                  <span>{t('notif.desktopTestBtn')}</span>
                </button>
              </div>
            </>
          )}
        </section>

        <section className="surface form-card">
          <div className="panel-header">
            <h2>{t('rem.title')}</h2>
            <span className={`pill ${state?.reminders.enabled ? 'pill--good' : 'pill--muted'}`}>
              {state?.reminders.enabled ? t('rem.on') : t('rem.off')}
            </span>
          </div>

          <p className="field-hint">{reminderStatus}</p>

          <form className="stack-form" onSubmit={handleSaveReminders}>
            <Switch
              checked={remEnabled}
              onChange={(checked) => {
                setRemEnabled(checked);
                setRemDirty(true);
              }}
              label={t('rem.enableCheck')}
            />

            <div className="field">
              <label htmlFor={leadsId}>{t('rem.leadsLabel')}</label>
              <input
                id={leadsId}
                type="text"
                value={remLeads}
                onChange={(e) => {
                  setRemLeads(e.target.value);
                  setRemDirty(true);
                }}
                placeholder="1440, 60"
              />
              <div className="preset-chips">
                {[
                  { label: t('rem.preset1'), val: '1440, 60' },
                  { label: t('rem.preset2'), val: '4320, 1440, 120' },
                  { label: t('rem.preset3'), val: '1440' },
                ].map((p) => (
                  <button
                    key={p.val}
                    type="button"
                    className="chip-btn"
                    onClick={() => {
                      setRemLeads(p.val);
                      setRemDirty(true);
                    }}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
            </div>

            <div className="field">
              <label htmlFor={timeId}>{t('rem.dateOnlyLabel')}</label>
              <input
                id={timeId}
                type="time"
                value={dateOnlyTime}
                onChange={(e) => {
                  setDateOnlyTime(e.target.value);
                  setRemDirty(true);
                }}
                required
              />
              <p className="field-hint">{t('rem.dateOnlyHint')}</p>
            </div>

            {remError && (
              <p className="inline-error" role="alert">
                {remError}
              </p>
            )}

            <div className="form-actions">
              <button type="submit" className="btn btn-primary" disabled={savingRem}>
                {savingRem ? t('common.saving') : t('rem.saveBtn')}
              </button>
            </div>
          </form>
        </section>
      </div>

      {/* Add / Edit Channel Modal */}
      <Modal
        open={!!draft}
        title={draft?.id ? t('notif.modalEditTitle') : t('notif.modalAddTitle')}
        onClose={() => setDraft(null)}
        size="md"
        footer={
          <>
            <button type="button" className="btn btn-ghost" onClick={() => setDraft(null)} disabled={savingChannel}>
              {t('common.cancel')}
            </button>
            <button type="submit" form="channel-editor-form" className="btn btn-primary" disabled={savingChannel}>
              {savingChannel ? t('common.saving') : t('common.save')}
            </button>
          </>
        }
      >
        {draft && (
          <form id="channel-editor-form" className="modal-form" onSubmit={handleSaveChannel}>
            <div className="subform-grid">
              <div className="field">
                <label htmlFor="ch-type">{t('notif.channelType')}</label>
                <Select
                  id="ch-type"
                  value={draft.type}
                  disabled={Boolean(draft.id)}
                  onChange={(val) =>
                    setDraft((prev) => {
                      const next = emptyDraft(val as NotificationChannelType);
                      return prev ? { ...next, name: prev.name, enabled: prev.enabled } : next;
                    })
                  }
                  options={CHANNEL_TYPE_LIST.map((item) => ({
                    value: item.type,
                    label: t(item.labelKey),
                  }))}
                />
              </div>
              <div className="field">
                <label htmlFor="ch-name">{t('notif.channelName')}</label>
                <input
                  id="ch-name"
                  type="text"
                  maxLength={80}
                  placeholder={t('notif.channelNamePlaceholder')}
                  value={draft.name}
                  onChange={(e) => setDraft({ ...draft, name: e.target.value })}
                />
              </div>
            </div>

            <div className="switch-card">
              <Switch
                checked={draft.enabled}
                onChange={(checked) => setDraft({ ...draft, enabled: checked })}
                label={t('notif.channelEnabled')}
              />
            </div>

            {draft.type === 'feishu' && (
              <>
                <div className="field">
                  <label htmlFor="ch-feishu-hook">{t('notif.fieldWebhook')}</label>
                  <input
                    id="ch-feishu-hook"
                    type="url"
                    placeholder={
                      draft.existingConfig.webhook_configured
                        ? t('notif.secretKeepHint')
                        : 'https://open.feishu.cn/open-apis/bot/v2/hook/...'
                    }
                    value={draft.webhook}
                    onChange={(e) => setDraft({ ...draft, webhook: e.target.value })}
                    required={!draft.existingConfig.webhook_configured}
                  />
                </div>
                <div className="field">
                  <label htmlFor="ch-feishu-sec">{t('notif.fieldSecret')}</label>
                  <input
                    id="ch-feishu-sec"
                    type="password"
                    autoComplete="new-password"
                    placeholder={draft.existingConfig.secret_configured ? t('notif.secretKeepHint') : ''}
                    value={draft.secret}
                    disabled={draft.clearSecret}
                    onChange={(e) => setDraft({ ...draft, secret: e.target.value })}
                  />
                </div>
                {Boolean(draft.existingConfig.secret_configured) && (
                  <label className="checkbox-inline">
                    <input
                      type="checkbox"
                      checked={draft.clearSecret}
                      onChange={(e) => setDraft({ ...draft, clearSecret: e.target.checked, secret: '' })}
                    />
                    <span>{t('notif.clearOptionalSecret')}</span>
                  </label>
                )}
              </>
            )}

            {draft.type === 'email' && (
              <>
                <div className="subform-grid">
                  <div className="field">
                    <label htmlFor="ch-smtp-host">{t('notif.fieldSmtpHost')}</label>
                    <input
                      id="ch-smtp-host"
                      type="text"
                      placeholder="smtp.gmail.com"
                      value={draft.host}
                      onChange={(e) => setDraft({ ...draft, host: e.target.value })}
                      required
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="ch-smtp-port">{t('notif.fieldSmtpPort')}</label>
                    <input
                      id="ch-smtp-port"
                      type="number"
                      min={1}
                      max={65535}
                      value={draft.port}
                      onChange={(e) => setDraft({ ...draft, port: e.target.value })}
                      required
                    />
                  </div>
                </div>
                <Switch
                  checked={draft.useSsl}
                  onChange={(checked) =>
                    setDraft({
                      ...draft,
                      useSsl: checked,
                      port: checked ? '465' : '587',
                    })
                  }
                  label={t('notif.fieldSmtpSsl')}
                />
                <div className="subform-grid">
                  <div className="field">
                    <label htmlFor="ch-smtp-user">{t('notif.fieldSmtpUser')}</label>
                    <input
                      id="ch-smtp-user"
                      type="text"
                      value={draft.username}
                      onChange={(e) => setDraft({ ...draft, username: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="ch-smtp-pass">{t('notif.fieldSmtpPass')}</label>
                    <input
                      id="ch-smtp-pass"
                      type="password"
                      autoComplete="new-password"
                      placeholder={draft.existingConfig.password_configured ? t('notif.secretKeepHint') : ''}
                      value={draft.password}
                      disabled={draft.clearPassword}
                      onChange={(e) => setDraft({ ...draft, password: e.target.value })}
                    />
                  </div>
                </div>
                <div className="field">
                  <label htmlFor="ch-smtp-from">{t('notif.fieldFromAddr')}</label>
                  <input
                    id="ch-smtp-from"
                    type="email"
                    placeholder="alerts@example.com"
                    value={draft.fromAddr}
                    onChange={(e) => setDraft({ ...draft, fromAddr: e.target.value })}
                    required
                  />
                </div>
                <div className="field">
                  <label htmlFor="ch-smtp-to">{t('notif.fieldToAddrs')}</label>
                  <input
                    id="ch-smtp-to"
                    type="text"
                    placeholder="you@university.edu, coauthor@lab.org"
                    value={draft.toAddrs}
                    onChange={(e) => setDraft({ ...draft, toAddrs: e.target.value })}
                    required
                  />
                </div>
              </>
            )}

            {draft.type === 'telegram' && (
              <div className="subform-grid">
                <div className="field">
                  <label htmlFor="ch-tg-token">{t('notif.fieldBotToken')}</label>
                  <input
                    id="ch-tg-token"
                    type="password"
                    autoComplete="new-password"
                    placeholder={
                      draft.existingConfig.bot_token_configured
                        ? t('notif.secretKeepHint')
                        : '123456:ABC-DEF...'
                    }
                    value={draft.botToken}
                    onChange={(e) => setDraft({ ...draft, botToken: e.target.value })}
                    required={!draft.existingConfig.bot_token_configured}
                  />
                </div>
                <div className="field">
                  <label htmlFor="ch-tg-chat">{t('notif.fieldChatId')}</label>
                  <input
                    id="ch-tg-chat"
                    type="text"
                    placeholder="-1001234567890"
                    value={draft.chatId}
                    onChange={(e) => setDraft({ ...draft, chatId: e.target.value })}
                    required
                  />
                </div>
              </div>
            )}

            {(draft.type === 'discord' || draft.type === 'slack' || draft.type === 'dingtalk' || draft.type === 'wecom') && (
              <>
                <div className="field">
                  <label htmlFor="ch-wh-url">{t('notif.fieldWebhook')}</label>
                  <input
                    id="ch-wh-url"
                    type="url"
                    placeholder={
                      draft.existingConfig.webhook_url_configured
                        ? t('notif.secretKeepHint')
                        : draft.type === 'discord'
                          ? 'https://discord.com/api/webhooks/...'
                          : draft.type === 'slack'
                            ? 'https://hooks.slack.com/services/...'
                            : draft.type === 'dingtalk'
                              ? 'https://oapi.dingtalk.com/robot/send?access_token=...'
                              : 'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...'
                    }
                    value={draft.webhookUrl}
                    onChange={(e) => setDraft({ ...draft, webhookUrl: e.target.value })}
                    required={!draft.existingConfig.webhook_url_configured}
                  />
                </div>
                {draft.type === 'dingtalk' && (
                  <>
                    <div className="field">
                      <label htmlFor="ch-dt-sec">{t('notif.fieldSecret')}</label>
                      <input
                        id="ch-dt-sec"
                        type="password"
                        autoComplete="new-password"
                        placeholder={draft.existingConfig.secret_configured ? t('notif.secretKeepHint') : 'SEC...'}
                        value={draft.secret}
                        disabled={draft.clearSecret}
                        onChange={(e) => setDraft({ ...draft, secret: e.target.value })}
                      />
                    </div>
                    {Boolean(draft.existingConfig.secret_configured) && (
                      <label className="checkbox-inline">
                        <input
                          type="checkbox"
                          checked={draft.clearSecret}
                          onChange={(e) => setDraft({ ...draft, clearSecret: e.target.checked, secret: '' })}
                        />
                        <span>{t('notif.clearOptionalSecret')}</span>
                      </label>
                    )}
                  </>
                )}
              </>
            )}

            {draft.type === 'bark' && (
              <>
                <div className="field">
                  <label htmlFor="ch-bark-server">{t('notif.fieldBarkServer')}</label>
                  <input
                    id="ch-bark-server"
                    type="url"
                    placeholder="https://api.day.app"
                    value={draft.barkServer}
                    onChange={(e) => setDraft({ ...draft, barkServer: e.target.value })}
                  />
                </div>
                <div className="subform-grid">
                  <div className="field">
                    <label htmlFor="ch-bark-key">{t('notif.fieldBarkKey')}</label>
                    <input
                      id="ch-bark-key"
                      type="password"
                      autoComplete="new-password"
                      placeholder={draft.existingConfig.device_key_configured ? t('notif.secretKeepHint') : ''}
                      value={draft.barkKey}
                      onChange={(e) => setDraft({ ...draft, barkKey: e.target.value })}
                      required={!draft.existingConfig.device_key_configured}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor="ch-bark-group">{t('notif.fieldBarkGroup')}</label>
                    <input
                      id="ch-bark-group"
                      type="text"
                      value={draft.barkGroup}
                      onChange={(e) => setDraft({ ...draft, barkGroup: e.target.value })}
                    />
                  </div>
                </div>
              </>
            )}

            {draft.type === 'webhook' && (
              <>
                <div className="field">
                  <label htmlFor="ch-gen-url">{t('notif.fieldGenericUrl')}</label>
                  <input
                    id="ch-gen-url"
                    type="url"
                    placeholder={
                      draft.existingConfig.url_configured
                        ? t('notif.secretKeepHint')
                        : 'https://hooks.example.com/openreview'
                    }
                    value={draft.url}
                    onChange={(e) => setDraft({ ...draft, url: e.target.value })}
                    required={!draft.existingConfig.url_configured}
                  />
                </div>
                <div className="field">
                  <label htmlFor="ch-gen-sec">{t('notif.fieldGenericSecret')}</label>
                  <input
                    id="ch-gen-sec"
                    type="password"
                    autoComplete="new-password"
                    placeholder={draft.existingConfig.secret_configured ? t('notif.secretKeepHint') : ''}
                    value={draft.secret}
                    disabled={draft.clearSecret}
                    onChange={(e) => setDraft({ ...draft, secret: e.target.value })}
                  />
                </div>
                {Boolean(draft.existingConfig.secret_configured) && (
                  <label className="checkbox-inline">
                    <input
                      type="checkbox"
                      checked={draft.clearSecret}
                      onChange={(e) => setDraft({ ...draft, clearSecret: e.target.checked, secret: '' })}
                    />
                    <span>{t('notif.clearOptionalSecret')}</span>
                  </label>
                )}
              </>
            )}

            {channelError && (
              <p className="inline-error" role="alert">
                {channelError}
              </p>
            )}
          </form>
        )}
      </Modal>

      {/* Delete Channel Confirm Modal */}
      <Modal
        open={!!deleteTarget}
        title={t('common.delete')}
        subtitle={deleteTarget?.name}
        onClose={() => setDeleteTarget(null)}
        size="sm"
        footer={
          <>
            <button
              type="button"
              className="btn btn-ghost"
              onClick={() => setDeleteTarget(null)}
              disabled={deletingChannel}
            >
              {t('common.cancel')}
            </button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={() => void handleConfirmDeleteChannel()}
              disabled={deletingChannel}
            >
              {deletingChannel ? t('modal.removing') : t('common.delete')}
            </button>
          </>
        }
      >
        <p className="field-hint">
          {deleteTarget ? t('notif.deleteConfirm', { name: deleteTarget.name }) : ''}
        </p>
      </Modal>
    </div>
  );
}

/* ---------------- Tab 2: Accounts & Inline Non-Destructive MFA ---------------- */

function AccountsTab() {
  const { state, now, refreshState, pushToast } = useApp();
  const { t, locale } = useI18n();
  const accounts = state?.accounts ?? [];
  const monitors = state?.monitors ?? [];

  const [editingId, setEditingId] = useState<string | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [totpSecret, setTotpSecret] = useState('');
  const [clearTotp, setClearTotp] = useState(false);
  const [savingAccount, setSavingAccount] = useState(false);
  const [formError, setFormError] = useState('');

  const [openMfaIds, setOpenMfaIds] = useState<Record<string, boolean>>({});
  const [deleteTarget, setDeleteTarget] = useState<AccountInfo | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [settingDefaultId, setSettingDefaultId] = useState<string | null>(null);

  const userInputId = useId();
  const passInputId = useId();
  const totpInputId = useId();

  const editingAccount = useMemo(
    () => accounts.find((a) => a.id === editingId) ?? null,
    [accounts, editingId],
  );

  const resetForm = () => {
    setEditingId(null);
    setUsername('');
    setPassword('');
    setTotpSecret('');
    setClearTotp(false);
    setFormError('');
  };

  const startEdit = (acc: AccountInfo) => {
    setEditingId(acc.id);
    setUsername(acc.username);
    setPassword('');
    setTotpSecret('');
    setClearTotp(false);
    setFormError('');
  };

  const handleSaveAccount = async (e: React.FormEvent) => {
    e.preventDefault();
    setSavingAccount(true);
    setFormError('');
    try {
      const path = editingId ? `accounts/${encodeURIComponent(editingId)}` : 'accounts';
      const body: Record<string, unknown> = {
        username: username.trim(),
        password,
      };
      if (editingId) {
        if (clearTotp) {
          body.clear_totp = true;
        } else if (totpSecret.trim()) {
          body.totp_secret = totpSecret.trim();
        }
      } else if (totpSecret.trim()) {
        body.totp_secret = totpSecret.trim();
      }
      const res = await apiPost<{ message: string }>(path, body);
      resetForm();
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      setFormError(err instanceof Error ? err.message : t('add.saveAccountFailed'));
    } finally {
      setSavingAccount(false);
    }
  };

  const handleSetDefault = async (acc: AccountInfo) => {
    setSettingDefaultId(acc.id);
    try {
      const res = await apiPost<{ message: string }>(
        `accounts/${encodeURIComponent(acc.id)}/default`,
        {},
      );
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setSettingDefaultId(null);
    }
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget) return;
    setDeleting(true);
    try {
      const res = await apiPost<{ message: string }>(
        `accounts/${encodeURIComponent(deleteTarget.id)}/delete`,
        {},
      );
      if (editingId === deleteTarget.id) resetForm();
      setOpenMfaIds((prev) => {
        const next = { ...prev };
        delete next[deleteTarget.id];
        return next;
      });
      setDeleteTarget(null);
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setDeleting(false);
    }
  };

  const publicMonitors = monitors.filter((m) => !m.account_id);

  return (
    <div className="accounts-layout">
      <div className="accounts-list-col">
        {accounts.length === 0 ? (
          <section className="empty-card empty-card--compact">
            <h3>{t('acc.title')}</h3>
            <p className="field-hint">{t('acc.empty')}</p>
          </section>
        ) : (
          accounts.map((acc) => {
            const activeLinked = monitors.filter(
              (m) => m.account_id === acc.id && m.status !== 'archived',
            );
            const archivedLinked = monitors.filter(
              (m) => m.account_id === acc.id && m.status === 'archived',
            );
            const canDelete = acc.active_paper_ids.length === 0;
            const mfaOpen = Boolean(openMfaIds[acc.id]);
            const sessionBadge = accountSessionBadge(acc, now, locale);
            const loginCooldown = acc.login_retry_at
              ? Math.max(0, Math.ceil(acc.login_retry_at - now))
              : 0;

            return (
              <article key={acc.id} className="surface account-card">
                <div className="account-card-head">
                  <div>
                    <div className="account-title-row">
                      <h3>{acc.username}</h3>
                      {acc.is_default && <span className="pill pill--good">{t('common.defaultTag')}</span>}
                    </div>
                    <div className="account-badges-row">
                      <span className={`pill pill--xs pill--${sessionBadge.tone}`}>
                        {sessionBadge.label}
                      </span>
                      {acc.totp_configured && (
                        <span className="pill pill--xs pill--info">
                          <ShieldCheck size={11} aria-hidden="true" />
                          {t('acc.totpEnabled')}
                        </span>
                      )}
                      {loginCooldown > 0 && (
                        <span className="pill pill--xs pill--warn tabular-nums">
                          <Clock size={11} aria-hidden="true" />
                          {loginCooldown}s
                        </span>
                      )}
                    </div>
                    <p className="field-hint tabular-nums">
                      {t('acc.linkedPapers', {
                        active: acc.active_paper_ids.length,
                        archivedPart:
                          acc.archived_paper_ids.length > 0
                            ? t('acc.linkedArchived', { count: acc.archived_paper_ids.length })
                            : '',
                      })}
                    </p>
                  </div>

                  <div className="account-card-actions">
                    <button
                      type="button"
                      className="btn btn-secondary btn-xs"
                      onClick={() =>
                        setOpenMfaIds((prev) => ({ ...prev, [acc.id]: !prev[acc.id] }))
                      }
                    >
                      <KeyRound size={13} aria-hidden="true" />
                      <span>{mfaOpen ? t('mfa.collapse') : t('acc.verifyBtn')}</span>
                    </button>
                    {!acc.is_default && (
                      <button
                        type="button"
                        className="btn btn-ghost btn-xs"
                        disabled={settingDefaultId === acc.id}
                        onClick={() => void handleSetDefault(acc)}
                      >
                        <Star size={13} aria-hidden="true" />
                        <span>{t('acc.setDefaultBtn')}</span>
                      </button>
                    )}
                    <button
                      type="button"
                      className="btn btn-ghost btn-xs"
                      onClick={() => startEdit(acc)}
                    >
                      <Edit3 size={13} aria-hidden="true" />
                      <span>{t('acc.editBtn')}</span>
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost btn-ghost--danger btn-xs"
                      disabled={!canDelete}
                      title={
                        canDelete
                          ? t('acc.deleteBtn')
                          : t('acc.deleteActiveBlock', { count: acc.active_paper_ids.length })
                      }
                      onClick={() => setDeleteTarget(acc)}
                    >
                      <Trash2 size={13} aria-hidden="true" />
                      <span>{t('acc.deleteBtn')}</span>
                    </button>
                  </div>
                </div>

                {mfaOpen && (
                  <MfaVerifier
                    accountId={acc.id}
                    accountLabel={acc.username}
                    onAuthenticated={() => {
                      void refreshState({ silent: true });
                    }}
                    onClose={() =>
                      setOpenMfaIds((prev) => ({ ...prev, [acc.id]: false }))
                    }
                  />
                )}

                {activeLinked.length > 0 && (
                  <div className="account-linked-block">
                    <div className="account-linked-heading">{t('acc.transferTitle')}</div>
                    {activeLinked.map((m) => (
                      <AccountTransferRow key={m.id} monitor={m} accounts={accounts} />
                    ))}
                  </div>
                )}

                {archivedLinked.length > 0 && (
                  <div className="account-linked-block account-linked-block--muted">
                    <div className="account-linked-heading">
                      {t('dash.tabArchived')} ({archivedLinked.length})
                    </div>
                    <div className="archived-linked-links">
                      {archivedLinked.map((m) => (
                        <Link
                          key={m.id}
                          to={`/papers/${encodeURIComponent(m.id)}`}
                          className="btn-link btn-link--muted"
                        >
                          {m.title || m.id}
                        </Link>
                      ))}
                    </div>
                  </div>
                )}
              </article>
            );
          })
        )}

        {publicMonitors.length > 0 && (
          <article className="surface account-card">
            <div className="account-card-head">
              <div>
                <h3>{t('common.publicAccess')}</h3>
                <p className="field-hint tabular-nums">
                  {t('dash.paperCount', { count: publicMonitors.length })}
                </p>
              </div>
            </div>
            <div className="account-linked-block">
              {publicMonitors.map((m) => (
                <AccountTransferRow key={m.id} monitor={m} accounts={accounts} />
              ))}
            </div>
          </article>
        )}
      </div>

      {/* Right sticky Add/Edit Account Form */}
      <aside className="surface form-card accounts-form-col">
        <div className="panel-header">
          <h2>{editingId ? t('acc.modalEditTitle') : t('acc.modalAddTitle')}</h2>
          {editingId && (
            <button type="button" className="btn-link" onClick={resetForm}>
              {t('common.cancel')}
            </button>
          )}
        </div>

        <form className="stack-form" onSubmit={handleSaveAccount}>
          <div className="field">
            <label htmlFor={userInputId}>{t('add.emailLabel')}</label>
            <input
              id={userInputId}
              type="text"
              autoComplete="username"
              placeholder="author@university.edu"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
            />
          </div>

          <div className="field">
            <label htmlFor={passInputId}>{t('add.passwordLabel')}</label>
            <input
              id={passInputId}
              type="password"
              autoComplete="new-password"
              placeholder={editingId ? t('acc.keepPasswordPlaceholder') : t('add.passwordPlaceholder')}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required={!editingId}
            />
          </div>

          <div className="field">
            <label htmlFor={totpInputId}>{t('add.totpSummary')}</label>
            <input
              id={totpInputId}
              type="password"
              autoComplete="off"
              disabled={editingAccount?.totp_configured && clearTotp}
              placeholder={
                editingAccount?.totp_configured
                  ? t('notif.secretKeepHint')
                  : t('add.totpPlaceholder')
              }
              value={totpSecret}
              onChange={(e) => setTotpSecret(e.target.value)}
            />
            <p className="field-hint">{t('add.totpHint')}</p>
          </div>

          {editingAccount?.totp_configured && (
            <label className="checkbox-inline">
              <input
                type="checkbox"
                checked={clearTotp}
                onChange={(e) => {
                  setClearTotp(e.target.checked);
                  if (e.target.checked) setTotpSecret('');
                }}
              />
              <span>{t('acc.clearTotp')}</span>
            </label>
          )}

          {formError && (
            <p className="inline-error" role="alert">
              {formError}
            </p>
          )}

          <button type="submit" className="btn btn-primary btn-block" disabled={savingAccount}>
            <Plus size={14} aria-hidden="true" />
            <span>{savingAccount ? t('common.saving') : t('acc.saveAccountBtn')}</span>
          </button>
        </form>
      </aside>

      <Modal
        open={!!deleteTarget}
        title={t('acc.deleteConfirmTitle')}
        subtitle={deleteTarget?.username}
        onClose={() => setDeleteTarget(null)}
        size="sm"
        footer={
          <>
            <button
              type="button"
              className="btn btn-ghost"
              autoFocus
              onClick={() => setDeleteTarget(null)}
              disabled={deleting}
            >
              {t('common.cancel')}
            </button>
            <button
              type="button"
              className="btn btn-danger"
              onClick={handleConfirmDelete}
              disabled={deleting}
            >
              {deleting ? t('modal.removing') : t('common.delete')}
            </button>
          </>
        }
      >
        <p className="field-hint">
          {deleteTarget ? t('acc.deleteConfirmBody', { username: deleteTarget.username }) : ''}
        </p>
      </Modal>
    </div>
  );
}

function AccountTransferRow({
  monitor,
  accounts,
}: {
  monitor: MonitorItem;
  accounts: AccountInfo[];
}) {
  const { refreshState, pushToast } = useApp();
  const { t } = useI18n();
  const current = monitor.account_id || 'public';
  const [selected, setSelected] = useState(current);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    setSelected(current);
  }, [current]);

  const handleTransfer = async () => {
    if (selected === current) return;
    setBusy(true);
    setError('');
    try {
      const res = await apiPost<{ message: string }>(
        `monitors/${encodeURIComponent(monitor.id)}/account`,
        { account_id: selected },
      );
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      setError(err instanceof Error ? err.message : t('detail.switchAccountFailed'));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="transfer-row">
      <div className="transfer-row-info">
        <Link to={`/papers/${encodeURIComponent(monitor.id)}`} className="transfer-paper-link">
          {monitor.title || monitor.id}
        </Link>
        <span className="muted-meta">
          {monitor.venue} · {monitor.id}
        </span>
      </div>
      <div className="transfer-row-controls">
        <Select
          size="compact"
          className="transfer-row-select"
          aria-label={monitor.title || monitor.id}
          value={selected}
          disabled={busy}
          onChange={setSelected}
          options={[
            { value: 'public', label: t('common.publicAccess') },
            ...accounts.map((a) => ({ value: a.id, label: a.username })),
          ]}
        />
        <button
          type="button"
          className="btn btn-secondary btn-xs"
          disabled={busy || selected === current}
          onClick={() => void handleTransfer()}
        >
          {busy ? t('modal.transferChecking') : t('modal.transferConfirm')}
        </button>
      </div>
      {error && (
        <p className="inline-error transfer-row-error" role="alert">
          {error}
        </p>
      )}
    </div>
  );
}

/* ---------------- Tab 3: Display Preferences, Runtime Policy & Logs ---------------- */

function RuntimeTab() {
  const {
    state,
    now,
    refreshState,
    pushToast,
    autoCheckUpdates,
    setAutoCheckUpdates,
    updateResult,
    lastUpdateCheckedAt,
    checkingUpdate,
    installingUpdate,
    downloadProgress,
    installError,
    runUpdateCheck,
    startInstallUpdate,
  } = useApp();
  const { t, locale, setLocale, timezonePref, setTimezonePref, resolvedTimezone } = useI18n();
  const timeOpts = { timeZone: resolvedTimezone, locale };
  const browserTz = getBrowserTimeZone();

  const [intervalValue, setIntervalValue] = useState('300');
  const [intervalDirty, setIntervalDirty] = useState(false);
  const [savingInterval, setSavingInterval] = useState(false);
  const [controlling, setControlling] = useState<string | null>(null);
  const [logFilter, setLogFilter] = useState('');
  const [copied, setCopied] = useState(false);

  // Desktop App hardware/autostart state
  const [desktopInfo, setDesktopInfo] = useState<DesktopInfo | null>(null);
  const [autostartEnabled, setAutostartEnabled] = useState(false);
  const [autostartBusy, setAutostartBusy] = useState(false);

  const langSelectId = useId();
  const tzSelectId = useId();
  const intervalId = useId();
  const filterId = useId();

  const isDesktopApp = Boolean(state?.desktop_mode || isTauriRuntime());

  useEffect(() => {
    let active = true;
    void getDesktopInfo().then((info) => {
      if (!active || !info) return;
      setDesktopInfo(info);
      setAutostartEnabled(info.autostart_enabled);
    });
    return () => {
      active = false;
    };
  }, []);

  const handleToggleAutostart = async (next: boolean) => {
    if (!isTauriRuntime()) return;
    setAutostartBusy(true);
    try {
      const actual = await setDesktopAutostart(next);
      setAutostartEnabled(actual);
      pushToast(
        actual ? t('desktop.autostartEnabledToast') : t('desktop.autostartDisabledToast'),
        'success',
      );
    } catch (err) {
      pushToast(
        t('desktop.autostartFailed', { error: err instanceof Error ? err.message : String(err) }),
        'error',
      );
    } finally {
      setAutostartBusy(false);
    }
  };

  const handleToggleAutoCheck = (next: boolean) => {
    setAutoCheckUpdates(next);
  };

  const handleCheckUpdates = async () => {
    await runUpdateCheck({ silent: false });
  };

  const handleInstallUpdate = async () => {
    await startInstallUpdate();
  };

  const progressPhase = downloadProgress?.phase ?? (installingUpdate ? 'connecting' : null);
  const hasDeterminateProgress =
    progressPhase === 'installing' ||
    (progressPhase === 'downloading' &&
      downloadProgress !== null &&
      downloadProgress.percent !== null &&
      downloadProgress.total !== null &&
      downloadProgress.total > 0);
  const effectivePercent =
    progressPhase === 'installing'
      ? 100
      : downloadProgress?.percent !== null && downloadProgress?.percent !== undefined
        ? downloadProgress.percent
        : undefined;

  const installButtonLabel = (() => {
    if (!installingUpdate) {
      return installError ? t('desktop.retryInstallBtn') : t('desktop.downloadInstallBtn');
    }
    if (progressPhase === 'installing') {
      return t('desktop.installingPhaseShort');
    }
    if (progressPhase === 'connecting') {
      return t('desktop.connectingUpdate');
    }
    if (hasDeterminateProgress && effectivePercent !== undefined) {
      return t('desktop.installingUpdate', { progress: `${effectivePercent}%` });
    }
    return t('desktop.downloadingUpdate');
  })();

  const progressPhaseLabel = (() => {
    if (progressPhase === 'installing') return t('desktop.installingPhase');
    if (progressPhase === 'connecting') return t('desktop.connectingPhase');
    return t('desktop.downloadingPhase');
  })();

  const progressStatsText = (() => {
    if (!downloadProgress || progressPhase === 'connecting') {
      return t('desktop.connectingStats');
    }
    if (progressPhase === 'installing') {
      if (downloadProgress.total && downloadProgress.total > 0) {
        return `${formatByteSize(downloadProgress.total)} / ${formatByteSize(downloadProgress.total)} · 100%`;
      }
      return '100%';
    }
    if (downloadProgress.total && downloadProgress.total > 0 && effectivePercent !== undefined) {
      return `${formatByteSize(downloadProgress.downloaded)} / ${formatByteSize(downloadProgress.total)} · ${effectivePercent}%`;
    }
    if (downloadProgress.downloaded > 0) {
      return t('desktop.downloadedBytesOnly', { downloaded: formatByteSize(downloadProgress.downloaded) });
    }
    return t('desktop.connectingStats');
  })();

  useEffect(() => {
    if (state && !intervalDirty) {
      setIntervalValue(String(state.interval));
    }
  }, [state, intervalDirty]);

  const handleSaveInterval = async (e: React.FormEvent) => {
    e.preventDefault();
    const num = Number(intervalValue);
    if (!Number.isInteger(num) || num < 60 || num > 86400) {
      pushToast(t('runtime.intervalInvalid'), 'error');
      return;
    }
    setSavingInterval(true);
    try {
      const res = await apiPost<{ message: string }>('runtime', { interval: num });
      setIntervalDirty(false);
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setSavingInterval(false);
    }
  };

  const handleControl = async (action: 'pause' | 'resume' | 'check-now') => {
    setControlling(action);
    try {
      const res = await apiPost<{ message: string }>(action, {});
      await refreshState({ silent: true });
      pushToast(res.message, 'success');
    } catch (err) {
      pushToast(err instanceof Error ? err.message : t('common.operationFailed'), 'error');
    } finally {
      setControlling(null);
    }
  };

  const logs = state?.logs ?? [];
  const filteredLogs = useMemo(() => {
    const q = logFilter.trim().toLowerCase();
    if (!q) return logs;
    return logs.filter((line) => line.toLowerCase().includes(q));
  }, [logs, logFilter]);

  const handleCopyLogs = async () => {
    try {
      await navigator.clipboard.writeText(filteredLogs.join('\n'));
      setCopied(true);
      pushToast(t('runtime.copiedLogs'), 'success');
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      pushToast(t('common.copyFailed'), 'error');
    }
  };

  const activeCount = state?.active_count ?? 0;

  return (
    <div className="page-stack">
      {/* Language & Display Timezone Card */}
      <section className="surface form-card">
        <div className="panel-header">
          <div className="panel-header-left">
            <Globe size={16} aria-hidden="true" />
            <h2>{t('runtime.prefsTitle')}</h2>
          </div>
          <span className="pill pill--xs pill--muted tabular-nums">{resolvedTimezone}</span>
        </div>

        <div className="subform-grid">
          <div className="field">
            <label htmlFor={langSelectId}>{t('runtime.languageLabel')}</label>
            <Select
              id={langSelectId}
              value={locale}
              onChange={(val) => setLocale(val as Locale)}
              options={LOCALE_OPTIONS.map((opt) => ({
                value: opt.code,
                label: opt.label,
              }))}
            />
          </div>

          <div className="field">
            <label htmlFor={tzSelectId}>{t('runtime.timezoneLabel')}</label>
            <Select
              id={tzSelectId}
              value={timezonePref}
              onChange={setTimezonePref}
              options={DISPLAY_TIMEZONE_OPTIONS.map((opt) => ({
                value: opt.value,
                label:
                  opt.value === 'auto'
                    ? t('runtime.tzAuto', { tz: browserTz })
                    : t(opt.labelKey),
              }))}
            />
          </div>
        </div>

        <p className="field-hint tabular-nums">
          {t('runtime.tzPreview', { time: formatTime(now, timeOpts) })}
        </p>
        <p className="field-hint">{t('runtime.tzHint')}</p>
        {state?.desktop_mode && (
          <p className="field-hint mono-meta">
            {t('runtime.desktopDataDir', { dir: state.data_dir ?? '—' })}
          </p>
        )}
      </section>

      {/* Desktop App, Launch at Login & Updates */}
      <section className="surface form-card desktop-update-card">
        <div className="panel-header">
          <div className="panel-header-left">
            <Sparkles size={16} aria-hidden="true" />
            <h2>{t('desktop.sectionTitle')}</h2>
          </div>
          <div className="desktop-version-pills">
            <span className="pill pill--good tabular-nums">
              v{desktopInfo?.version || state?.app_version || '0.1.4'}
            </span>
            <span className="pill pill--muted">
              {desktopInfo
                ? t('desktop.envDesktop', {
                    platform: formatPlatformLabel(desktopInfo.platform),
                    arch: desktopInfo.arch,
                  })
                : isDesktopApp
                  ? t('desktop.envDesktop', { platform: 'Desktop', arch: 'local' })
                  : t('desktop.envDocker')}
            </span>
          </div>
        </div>

        <div className="desktop-settings-list">
          {isDesktopApp && (
            <div className="desktop-setting-row">
              <Switch
                checked={autostartEnabled}
                disabled={autostartBusy || !isTauriRuntime()}
                onChange={(checked) => void handleToggleAutostart(checked)}
                label={t('desktop.autostartLabel')}
                description={t('desktop.autostartDesc')}
              />
            </div>
          )}

          <div className="desktop-setting-row">
            <Switch
              checked={autoCheckUpdates}
              onChange={handleToggleAutoCheck}
              label={t('desktop.autoCheckLabel')}
              description={t('desktop.autoCheckDesc')}
            />
          </div>
        </div>

        <div className="desktop-update-actions">
          <button
            type="button"
            className="btn btn-secondary btn-sm"
            disabled={checkingUpdate || installingUpdate}
            onClick={() => void handleCheckUpdates()}
          >
            {checkingUpdate ? (
              <Loader2 size={14} className="spin" aria-hidden="true" />
            ) : (
              <RefreshCw size={14} aria-hidden="true" />
            )}
            <span>{checkingUpdate ? t('desktop.checkingUpdates') : t('desktop.checkUpdatesBtn')}</span>
          </button>

          {updateResult?.status === 'up_to_date' && (
            <span className="update-status-inline update-status-inline--good">
              <CheckCircle2 size={14} aria-hidden="true" />
              <span>{t('desktop.upToDate', { version: updateResult.current_version })}</span>
            </span>
          )}

          {lastUpdateCheckedAt && (
            <span
              className="muted-meta tabular-nums"
              title={formatTime(lastUpdateCheckedAt / 1000, timeOpts)}
            >
              {t('desktop.lastCheckedAt', {
                time: timeAgo(lastUpdateCheckedAt / 1000, now, timeOpts),
              })}
            </span>
          )}
        </div>

        {updateResult?.status === 'error' && updateResult.error && (
          <p className="inline-error" role="alert">
            {t('desktop.checkFailed', { error: updateResult.error })}
          </p>
        )}

        {updateResult?.status === 'update_available' && updateResult.latest_version && (
          <div className="update-available-box">
            <div className="update-available-head">
              <div>
                <strong className="tabular-nums">
                  {t('desktop.updateAvailableTitle', { version: updateResult.latest_version })}
                </strong>
                <p className="field-hint tabular-nums">
                  {t('desktop.updateAvailableSubtitle', { current: updateResult.current_version })}
                </p>
              </div>
              <div className="update-available-cta">
                {updateResult.can_auto_install && isTauriRuntime() ? (
                  <>
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      disabled={installingUpdate}
                      onClick={() => void handleInstallUpdate()}
                    >
                      {installingUpdate ? (
                        <Loader2 size={14} className="spin" aria-hidden="true" />
                      ) : (
                        <Download size={14} aria-hidden="true" />
                      )}
                      <span>{installButtonLabel}</span>
                    </button>
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      disabled={installingUpdate}
                      onClick={() => void openExternalUrl(updateResult.release_url)}
                    >
                      <ExternalLink size={14} aria-hidden="true" />
                      <span>{t('desktop.manualDownloadFallback')}</span>
                    </button>
                  </>
                ) : (
                  <button
                    type="button"
                    className="btn btn-primary btn-sm"
                    onClick={() => void openExternalUrl(updateResult.release_url)}
                  >
                    <ExternalLink size={14} aria-hidden="true" />
                    <span>{t('desktop.openReleaseBtn')}</span>
                  </button>
                )}
              </div>
            </div>

            {installingUpdate && (
              <div className="update-progress-panel">
                <div className="update-progress-meta" role="status" aria-live="polite">
                  <span className="update-progress-phase">{progressPhaseLabel}</span>
                  <span className="update-progress-stats tabular-nums">{progressStatsText}</span>
                </div>
                <progress
                  className="update-progress-native"
                  max={100}
                  value={hasDeterminateProgress ? effectivePercent : undefined}
                  aria-label={progressPhaseLabel}
                />
              </div>
            )}

            {installError && (
              <p className="inline-error" role="alert">
                {t('desktop.installFailed', { error: installError })}
              </p>
            )}

            {updateResult.release_notes && (
              <ReleaseNotesView notes={updateResult.release_notes} />
            )}
          </div>
        )}
      </section>

      <div className="settings-two-col">
        <section className="surface form-card">
          <div className="panel-header">
            <h2>{t('runtime.daemonTitle')}</h2>
            <span
              className={`pill ${
                activeCount === 0
                  ? 'pill--muted'
                  : state?.running
                    ? 'pill--good'
                    : state?.enabled
                      ? 'pill--warn'
                      : 'pill--muted'
              }`}
            >
              {activeCount === 0
                ? t('runtime.sleeping')
                : state?.running
                  ? t('runtime.running')
                  : state?.enabled
                    ? t('runtime.recovering')
                    : t('runtime.paused')}
            </span>
          </div>

          <dl className="runtime-stats-grid tabular-nums">
            <div>
              <dt>{t('runtime.activePapers')}</dt>
              <dd>{activeCount}</dd>
            </div>
            <div>
              <dt>{t('runtime.archivedPapers')}</dt>
              <dd>{state?.archived_count ?? 0}</dd>
            </div>
            <div>
              <dt>{t('nav.lastHeartbeat')}</dt>
              <dd title={state?.heartbeat ? formatTime(state.heartbeat, timeOpts) : ''}>
                {timeAgo(state?.heartbeat, now, timeOpts)}
              </dd>
            </div>
            <div>
              <dt>{t('runtime.queuedOutbox')}</dt>
              <dd>{state?.queued ?? 0}</dd>
            </div>
          </dl>

          <div className="form-actions">
            <button
              type="button"
              className="btn btn-secondary"
              disabled={controlling !== null || activeCount === 0}
              onClick={() => void handleControl(state?.enabled ? 'pause' : 'resume')}
            >
              {state?.enabled ? <Pause size={14} aria-hidden="true" /> : <Play size={14} aria-hidden="true" />}
              <span>
                {controlling === 'pause'
                  ? t('nav.pausing')
                  : controlling === 'resume'
                    ? t('nav.resuming')
                    : state?.enabled
                      ? t('runtime.pauseGlobal')
                      : t('runtime.resumeGlobal')}
              </span>
            </button>

            <button
              type="button"
              className="btn btn-ghost"
              disabled={controlling !== null || activeCount === 0}
              onClick={() => void handleControl('check-now')}
              title={t('runtime.restartTooltip')}
            >
              <RefreshCw
                size={14}
                className={controlling === 'check-now' ? 'spin' : ''}
                aria-hidden="true"
              />
              <span>{controlling === 'check-now' ? t('runtime.restarting') : t('runtime.restartWorker')}</span>
            </button>
          </div>
        </section>

        <section className="surface form-card">
          <div className="panel-header">
            <h2>{t('runtime.intervalTitle')}</h2>
          </div>

          <form className="stack-form" onSubmit={handleSaveInterval}>
            <div className="field">
              <label htmlFor={intervalId}>{t('runtime.intervalLabel')}</label>
              <input
                id={intervalId}
                type="number"
                min={60}
                max={86400}
                step={1}
                value={intervalValue}
                onChange={(e) => {
                  setIntervalValue(e.target.value);
                  setIntervalDirty(true);
                }}
                required
              />
              <div className="preset-chips">
                {[
                  { label: '3m (180s)', val: '180' },
                  { label: '5m (300s)', val: '300' },
                  { label: '10m (600s)', val: '600' },
                  { label: '30m (1800s)', val: '1800' },
                ].map((p) => (
                  <button
                    key={p.val}
                    type="button"
                    className="chip-btn"
                    onClick={() => {
                      setIntervalValue(p.val);
                      setIntervalDirty(true);
                    }}
                  >
                    {p.label}
                  </button>
                ))}
              </div>
              <p className="field-hint">{t('runtime.intervalHint')}</p>
            </div>

            <div className="form-actions">
              <button type="submit" className="btn btn-primary" disabled={savingInterval}>
                {savingInterval ? t('common.saving') : t('runtime.saveInterval')}
              </button>
            </div>
          </form>
        </section>
      </div>

      {/* Filterable & Copyable Runtime Log Viewer */}
      <section className="surface log-card">
        <div className="panel-header log-card-header">
          <div className="panel-header-left">
            <h2>{t('runtime.logsTitle')}</h2>
            <span className="muted-meta tabular-nums">
              {t('runtime.logsCount', { shown: filteredLogs.length, total: logs.length })}
            </span>
          </div>

          <div className="log-toolbar">
            <label htmlFor={filterId} className="sr-only">
              {t('runtime.logsFilterAria')}
            </label>
            <input
              id={filterId}
              type="search"
              placeholder={t('runtime.logsFilterPlaceholder')}
              value={logFilter}
              onChange={(e) => setLogFilter(e.target.value)}
            />
            <button
              type="button"
              className="btn btn-secondary btn-sm"
              disabled={filteredLogs.length === 0}
              onClick={() => void handleCopyLogs()}
            >
              {copied ? <Check size={14} aria-hidden="true" /> : <Copy size={14} aria-hidden="true" />}
              <span>{copied ? t('common.copied') : t('runtime.copyLogs')}</span>
            </button>
          </div>
        </div>

        <pre className="log-viewer" tabIndex={0}>
          {filteredLogs.length > 0
            ? filteredLogs.join('\n')
            : logs.length > 0
              ? t('runtime.logsNoMatch')
              : t('runtime.logsEmpty')}
        </pre>
      </section>
    </div>
  );
}
