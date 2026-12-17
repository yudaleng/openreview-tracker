use std::path::{Path, PathBuf};
use std::process::Stdio;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use rand::RngCore;
use serde::{Deserialize, Serialize};
use tauri::image::Image;
use tauri::ipc::Channel;
use tauri::menu::{CheckMenuItem, Menu, MenuItem, PredefinedMenuItem};
use tauri::tray::{MouseButton, MouseButtonState, TrayIcon, TrayIconBuilder, TrayIconEvent};
use tauri::{AppHandle, Emitter, Manager, PhysicalPosition, Position, Rect, RunEvent, Size, Url, WindowEvent, Wry};
use tauri_plugin_autostart::{MacosLauncher, ManagerExt as AutostartManagerExt};
use tauri_plugin_notification::NotificationExt;
use tauri_plugin_updater::{Update, UpdaterExt};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::Child as AsyncChild;
use tokio::sync::{Mutex as AsyncMutex, Notify};

const READY_PREFIX: &str = "OPENREVIEW_MONITOR_READY ";
const TRAY_ID: &str = "openreview-tracker-tray";
const MENU_OPEN_ID: &str = "tray_open";
const MENU_SYNC_ID: &str = "tray_sync";
const MENU_TOGGLE_ID: &str = "tray_toggle";
const MENU_AUTOSTART_ID: &str = "tray_autostart";
const MENU_UPDATE_ID: &str = "tray_update";
const MENU_QUIT_ID: &str = "tray_quit";
const LANGUAGE_FILE_NAME: &str = "ui-language.txt";
const POPOVER_LABEL: &str = "tray-popover";
const MAIN_LABEL: &str = "main";
const POPOVER_LOGICAL_WIDTH: f64 = 368.0;
const POPOVER_LOGICAL_HEIGHT: f64 = 476.0;
const DEFAULT_GITHUB_REPO: &str = "yudaleng/openreview-tracker";

fn github_repo_slug() -> &'static str {
    option_env!("OPENREVIEW_TRACKER_GITHUB_REPO")
        .or(option_env!("OPENREVIEW_MONITOR_GITHUB_REPO"))
        .or(option_env!("GITHUB_REPOSITORY"))
        .filter(|s| !s.trim().is_empty())
        .unwrap_or(DEFAULT_GITHUB_REPO)
}

fn updater_pubkey() -> Option<&'static str> {
    option_env!("TAURI_UPDATER_PUBKEY")
        .map(str::trim)
        .filter(|s| !s.is_empty())
}

fn updater_endpoint_url(repo_slug: &str) -> String {
    format!(
        "https://github.com/{}/releases/latest/download/latest.json",
        repo_slug.trim()
    )
}

fn release_tag_url(repo_slug: &str, version: &str) -> String {
    let trimmed = version.trim();
    if trimmed.is_empty() {
        return format!("https://github.com/{}/releases", repo_slug.trim());
    }
    let tag = if trimmed.starts_with('v') || trimmed.starts_with('V') {
        trimmed.to_string()
    } else {
        format!("v{}", trimmed)
    };
    format!("https://github.com/{}/releases/tag/{}", repo_slug.trim(), tag)
}

#[derive(Debug, Deserialize)]
struct ReadySignal {
    url: String,
    #[allow(dead_code)]
    port: u16,
}

#[derive(Debug, Deserialize)]
struct MonitorStateItem {
    #[serde(default)]
    status: String,
    #[serde(default)]
    failures: u32,
}

#[derive(Debug, Deserialize)]
struct ApiStateResponse {
    #[serde(default)]
    active_count: usize,
    #[serde(default)]
    enabled: bool,
    #[serde(default)]
    running: bool,
    #[serde(default)]
    language: Option<String>,
    #[serde(default)]
    monitors: Vec<MonitorStateItem>,
}

#[derive(Debug, Clone, Deserialize)]
struct DesktopEventItem {
    id: i64,
    #[serde(default)]
    title: String,
    #[serde(default)]
    body: String,
}

#[derive(Debug, Clone, Deserialize)]
struct DesktopEventsResponse {
    #[serde(default)]
    events: Vec<DesktopEventItem>,
    #[serde(default)]
    latest_event_id: i64,
    #[serde(default)]
    next_cursor: Option<i64>,
    #[serde(default)]
    bootstrap_cursor: Option<i64>,
    #[allow(dead_code)]
    #[serde(default)]
    high_watermark: Option<i64>,
}

impl DesktopEventsResponse {
    fn confirmable_cursor(&self) -> i64 {
        self.next_cursor.unwrap_or(self.latest_event_id)
    }

    fn bootstrap_cursor_value(&self) -> i64 {
        // Respect the server's paused Tx1 barrier on initial startup bootstrap;
        // NEVER jump directly to raw high_watermark when bootstrap_cursor is absent.
        self.bootstrap_cursor
            .unwrap_or_else(|| self.confirmable_cursor())
    }
}

#[derive(Debug, Deserialize)]
struct GithubReleaseResponse {
    #[serde(default)]
    tag_name: String,
    #[serde(default)]
    name: String,
    #[serde(default)]
    html_url: String,
    #[serde(default)]
    body: String,
    #[serde(default)]
    published_at: Option<String>,
}

#[derive(Debug, Serialize)]
struct DesktopInfoResponse {
    version: String,
    platform: String,
    arch: String,
    autostart_enabled: bool,
    updater_configured: bool,
    repo_slug: String,
}

#[derive(Debug, Serialize)]
struct AutostartResponse {
    enabled: bool,
}

#[derive(Debug, Serialize)]
struct UpdateCheckResponse {
    status: String,
    current_version: String,
    latest_version: Option<String>,
    update_available: bool,
    can_auto_install: bool,
    repo_slug: String,
    release_url: String,
    release_notes: String,
    published_at: Option<String>,
    error: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum AppLocale {
    ZhCn,
    ZhTw,
    En,
    Ja,
    Ko,
    De,
}

impl AppLocale {
    fn as_code(self) -> &'static str {
        match self {
            AppLocale::ZhCn => "zh-CN",
            AppLocale::ZhTw => "zh-TW",
            AppLocale::En => "en",
            AppLocale::Ja => "ja",
            AppLocale::Ko => "ko",
            AppLocale::De => "de",
        }
    }
}

fn clean_locale_tag(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    let before_suffix = trimmed
        .split(['.', '@', ';'])
        .next()
        .unwrap_or(trimmed)
        .trim();
    before_suffix.replace('_', "-").to_lowercase()
}

fn match_supported_locale(raw: &str) -> Option<AppLocale> {
    let tag = clean_locale_tag(raw);
    if tag.is_empty() || matches!(tag.as_str(), "c" | "posix" | "auto" | "default") {
        return None;
    }
    let parts: Vec<&str> = tag.split('-').filter(|s| !s.is_empty()).collect();
    let primary = *parts.first()?;
    match primary {
        "zh" => {
            if parts[1..]
                .iter()
                .any(|sub| matches!(*sub, "tw" | "hk" | "mo" | "hant"))
            {
                Some(AppLocale::ZhTw)
            } else {
                Some(AppLocale::ZhCn)
            }
        }
        "en" => Some(AppLocale::En),
        "ja" => Some(AppLocale::Ja),
        "ko" => Some(AppLocale::Ko),
        "de" => Some(AppLocale::De),
        _ => None,
    }
}

fn normalize_locale(raw: &str) -> AppLocale {
    match_supported_locale(raw).unwrap_or(AppLocale::En)
}

fn detect_locale_from_candidates<I, S>(candidates: I) -> AppLocale
where
    I: IntoIterator<Item = S>,
    S: AsRef<str>,
{
    for item in candidates {
        if let Some(loc) = match_supported_locale(item.as_ref()) {
            return loc;
        }
    }
    AppLocale::En
}

#[cfg(target_os = "macos")]
fn read_macos_preferred_languages() -> Vec<String> {
    let Ok(output) = std::process::Command::new("defaults")
        .args(["read", "-g", "AppleLanguages"])
        .output()
    else {
        return Vec::new();
    };
    if !output.status.success() {
        return Vec::new();
    }
    let stdout = String::from_utf8_lossy(&output.stdout);
    stdout
        .lines()
        .filter_map(|line| {
            let cleaned = line
                .trim()
                .trim_matches(|c| c == '(' || c == ')' || c == ',' || c == '"' || c == '\'');
            if cleaned.is_empty() {
                None
            } else {
                Some(cleaned.to_string())
            }
        })
        .collect()
}

fn detect_system_locale() -> AppLocale {
    let mut env_candidates: Vec<String> = Vec::new();
    for var in ["LC_ALL", "LC_MESSAGES", "LANGUAGE", "LANG"] {
        if let Ok(val) = std::env::var(var) {
            let trimmed = val.trim();
            if trimmed.is_empty() {
                continue;
            }
            if var == "LANGUAGE" {
                for part in trimmed.split(':') {
                    if !part.trim().is_empty() {
                        env_candidates.push(part.trim().to_string());
                    }
                }
            } else {
                env_candidates.push(trimmed.to_string());
            }
        }
    }

    for candidate in &env_candidates {
        if let Some(loc) = match_supported_locale(candidate) {
            return loc;
        }
    }

    // If an explicit non-C POSIX locale env var is set to an unsupported language (e.g. fr_FR.UTF-8),
    // honor it and fall back strictly to English.
    if env_candidates.iter().any(|c| {
        let cleaned = clean_locale_tag(c);
        !cleaned.is_empty() && cleaned != "c" && cleaned != "posix"
    }) {
        return AppLocale::En;
    }

    #[cfg(target_os = "macos")]
    {
        let langs = read_macos_preferred_languages();
        if !langs.is_empty() {
            return detect_locale_from_candidates(langs);
        }
    }

    AppLocale::En
}

fn load_persisted_locale(data_dir: &Path) -> Option<AppLocale> {
    let path = data_dir.join(LANGUAGE_FILE_NAME);
    let content = std::fs::read_to_string(path).ok()?;
    match_supported_locale(&content)
}

fn save_persisted_locale(data_dir: &Path, locale: AppLocale) {
    let _ = std::fs::create_dir_all(data_dir);
    let path = data_dir.join(LANGUAGE_FILE_NAME);
    let _ = std::fs::write(path, locale.as_code());
}

#[derive(Clone, Copy)]
struct Labels {
    starting: &'static str,
    open: &'static str,
    sync_now: &'static str,
    pause_monitoring: &'static str,
    resume_monitoring: &'static str,
    launch_at_login: &'static str,
    check_updates: &'static str,
    quit: &'static str,
}

fn labels_for(locale: AppLocale) -> Labels {
    match locale {
        AppLocale::ZhCn => Labels {
            starting: "正在启动本地监控服务…",
            open: "打开 OpenReview Tracker",
            sync_now: "立即同步全部论文",
            pause_monitoring: "暂停监控",
            resume_monitoring: "恢复监控",
            launch_at_login: "开机自启动",
            check_updates: "检查更新…",
            quit: "退出",
        },
        AppLocale::ZhTw => Labels {
            starting: "正在啟動本機監控服務…",
            open: "開啟 OpenReview Tracker",
            sync_now: "立即同步全部論文",
            pause_monitoring: "暫停監控",
            resume_monitoring: "恢復監控",
            launch_at_login: "開機自動啟動",
            check_updates: "檢查更新…",
            quit: "結束",
        },
        AppLocale::En => Labels {
            starting: "Starting local monitor…",
            open: "Open OpenReview Tracker",
            sync_now: "Sync All Papers Now",
            pause_monitoring: "Pause Monitoring",
            resume_monitoring: "Resume Monitoring",
            launch_at_login: "Launch at Login",
            check_updates: "Check for Updates…",
            quit: "Quit",
        },
        AppLocale::Ja => Labels {
            starting: "ローカル監視サービスを起動中…",
            open: "OpenReview Tracker を開く",
            sync_now: "全論文を今すぐ同期",
            pause_monitoring: "監視を一時停止",
            resume_monitoring: "監視を再開",
            launch_at_login: "ログイン時に起動",
            check_updates: "アップデートを確認…",
            quit: "終了",
        },
        AppLocale::Ko => Labels {
            starting: "로컬 모니터링 서비스 시작 중…",
            open: "OpenReview Tracker 열기",
            sync_now: "모든 논문 지금 동기화",
            pause_monitoring: "모니터링 일시 중지",
            resume_monitoring: "모니터링 재개",
            launch_at_login: "로그인 시 자동 실행",
            check_updates: "업데이트 확인…",
            quit: "종료",
        },
        AppLocale::De => Labels {
            starting: "Starte lokalen Überwachungsdienst…",
            open: "OpenReview Tracker öffnen",
            sync_now: "Alle Beiträge jetzt syncen",
            pause_monitoring: "Überwachung pausieren",
            resume_monitoring: "Überwachung fortsetzen",
            launch_at_login: "Beim Anmelden starten",
            check_updates: "Nach Updates suchen…",
            quit: "Beenden",
        },
    }
}

fn plural_en(count: usize, singular: &str, plural: &str) -> String {
    if count == 1 {
        format!("1 {}", singular)
    } else {
        format!("{} {}", count, plural)
    }
}

fn plural_de(count: usize, singular: &str, plural: &str) -> String {
    if count == 1 {
        format!("1 {}", singular)
    } else {
        format!("{} {}", count, plural)
    }
}

struct DesktopState {
    base_url: Option<String>,
    sidecar_generation: u64,
    token: String,
    data_dir: Option<PathBuf>,
    unread_count: usize,
    last_event_id: Option<i64>,
    active_count: usize,
    enabled: bool,
    running: bool,
    error_count: usize,
    autostart_enabled: bool,
    locale: AppLocale,
    labels: Labels,
    last_popover_blur: Option<Instant>,
    tray_epoch: u64,
}

struct ManagedSidecar {
    pid: u32,
    child: Option<AsyncChild>,
    _stdin_pipe: Option<tokio::process::ChildStdin>,
    #[cfg(windows)]
    job: Option<WindowsJobHandle>,
}

#[derive(Clone)]
struct SidecarLaunchConfig {
    sidecar_exe: PathBuf,
    data_dir_str: String,
    token: String,
}

#[derive(Clone, Default)]
struct SidecarManager {
    inner: Arc<Mutex<Option<ManagedSidecar>>>,
    launch_config: Arc<Mutex<Option<SidecarLaunchConfig>>>,
    polling_started: Arc<AtomicBool>,
    poll_notify: Arc<Notify>,
}

impl SidecarManager {
    fn new() -> Self {
        Self {
            inner: Arc::new(Mutex::new(None)),
            launch_config: Arc::new(Mutex::new(None)),
            polling_started: Arc::new(AtomicBool::new(false)),
            poll_notify: Arc::new(Notify::new()),
        }
    }

    fn set_launch_config(&self, config: SidecarLaunchConfig) {
        if let Ok(mut guard) = self.launch_config.lock() {
            *guard = Some(config);
        }
    }

    fn launch_config(&self) -> Option<SidecarLaunchConfig> {
        self.launch_config.lock().ok().and_then(|guard| guard.clone())
    }

    fn claim_polling_loop_start(&self) -> bool {
        !self.polling_started.swap(true, Ordering::SeqCst)
    }

    fn poll_notifier(&self) -> Arc<Notify> {
        Arc::clone(&self.poll_notify)
    }

    fn notify_poll_now(&self) {
        self.poll_notify.notify_one();
    }

    fn publish(&self, sidecar: ManagedSidecar) {
        if let Ok(mut guard) = self.inner.lock() {
            *guard = Some(sidecar);
        }
    }

    fn take(&self) -> Option<ManagedSidecar> {
        self.inner.lock().ok().and_then(|mut guard| guard.take())
    }

    #[cfg(test)]
    fn current_pid(&self) -> Option<u32> {
        self.inner.lock().ok().and_then(|guard| guard.as_ref().map(|s| s.pid))
    }
}

struct PendingUpdateState(AsyncMutex<Option<Update>>);

#[cfg(windows)]
struct WindowsJobHandle(windows_sys::Win32::Foundation::HANDLE);

#[cfg(windows)]
unsafe impl Send for WindowsJobHandle {}

#[cfg(windows)]
impl Drop for WindowsJobHandle {
    fn drop(&mut self) {
        if self.0 != 0 {
            // SAFETY: Handle was created by CreateJobObjectW and owned exclusively here.
            unsafe {
                windows_sys::Win32::Foundation::CloseHandle(self.0);
            }
            self.0 = 0;
        }
    }
}

impl DesktopState {
    fn new(token: String, locale: AppLocale) -> Self {
        Self {
            base_url: None,
            sidecar_generation: 0,
            token,
            data_dir: None,
            unread_count: 0,
            last_event_id: None,
            active_count: 0,
            enabled: false,
            running: false,
            error_count: 0,
            autostart_enabled: false,
            locale,
            labels: labels_for(locale),
            last_popover_blur: None,
            tray_epoch: 0,
        }
    }

    fn tray_snapshot(&mut self) -> TraySnapshot {
        self.tray_epoch = self.tray_epoch.saturating_add(1);
        TraySnapshot {
            epoch: self.tray_epoch,
            open_label: self.open_menu_label(),
            sync_label: self.labels.sync_now,
            sync_enabled: self.active_count > 0,
            toggle_label: self.toggle_menu_label(),
            toggle_enabled: self.active_count > 0,
            autostart_label: self.labels.launch_at_login,
            autostart_checked: self.autostart_enabled,
            update_label: self.labels.check_updates,
            quit_label: self.labels.quit,
            tooltip: self.tooltip_text(),
            unread_count: self.unread_count,
        }
    }

    fn set_locale(&mut self, locale: AppLocale) {
        self.locale = locale;
        self.labels = labels_for(locale);
    }

    fn toggle_menu_label(&self) -> &'static str {
        if self.enabled {
            self.labels.pause_monitoring
        } else {
            self.labels.resume_monitoring
        }
    }

    fn status_summary(&self) -> String {
        if self.base_url.is_none() {
            return self.labels.starting.to_string();
        }
        match self.locale {
            AppLocale::ZhCn => {
                if self.active_count == 0 {
                    return "监控待命 · 暂无活跃论文".to_string();
                }
                if !self.enabled {
                    return format!("已暂停 · {} 篇论文", self.active_count);
                }
                if self.error_count > 0 {
                    return format!("监控中 {} 篇 · {} 篇异常", self.active_count, self.error_count);
                }
                if self.running {
                    return format!("监控中 {} 篇 · 正常", self.active_count);
                }
                format!("监控中 {} 篇 · 启动中", self.active_count)
            }
            AppLocale::ZhTw => {
                if self.active_count == 0 {
                    return "監控待命 · 尚無活躍論文".to_string();
                }
                if !self.enabled {
                    return format!("已暫停 · {} 篇論文", self.active_count);
                }
                if self.error_count > 0 {
                    return format!("監控中 {} 篇 · {} 篇異常", self.active_count, self.error_count);
                }
                if self.running {
                    return format!("監控中 {} 篇 · 正常", self.active_count);
                }
                format!("監控中 {} 篇 · 啟動中", self.active_count)
            }
            AppLocale::En => {
                if self.active_count == 0 {
                    return "Idle · No active papers".to_string();
                }
                let papers_text = plural_en(self.active_count, "paper", "papers");
                if !self.enabled {
                    return format!("Paused · {}", papers_text);
                }
                if self.error_count > 0 {
                    let err_text = plural_en(self.error_count, "error", "errors");
                    return format!("Monitoring {} · {}", papers_text, err_text);
                }
                if self.running {
                    return format!("Monitoring {} · OK", papers_text);
                }
                format!("Monitoring {} · Starting", papers_text)
            }
            AppLocale::Ja => {
                if self.active_count == 0 {
                    return "待機中 · 監視論文なし".to_string();
                }
                if !self.enabled {
                    return format!("一時停止 · {} 件", self.active_count);
                }
                if self.error_count > 0 {
                    return format!("監視中 {} 件 · {} 件エラー", self.active_count, self.error_count);
                }
                if self.running {
                    return format!("監視中 {} 件 · 正常", self.active_count);
                }
                format!("監視中 {} 件 · 起動中", self.active_count)
            }
            AppLocale::Ko => {
                if self.active_count == 0 {
                    return "대기 중 · 활성 논문 없음".to_string();
                }
                if !self.enabled {
                    return format!("일시 중지 · {}편", self.active_count);
                }
                if self.error_count > 0 {
                    return format!("모니터링 {}편 · 오류 {}건", self.active_count, self.error_count);
                }
                if self.running {
                    return format!("모니터링 {}편 · 정상", self.active_count);
                }
                format!("모니터링 {}편 · 시작 중", self.active_count)
            }
            AppLocale::De => {
                if self.active_count == 0 {
                    return "Bereit · Keine aktiven Beiträge".to_string();
                }
                let papers_text = plural_de(self.active_count, "Beitrag", "Beiträge");
                if !self.enabled {
                    return format!("Pausiert · {}", papers_text);
                }
                if self.error_count > 0 {
                    return format!("Aktiv {} · {} Fehler", papers_text, self.error_count);
                }
                if self.running {
                    return format!("Aktiv {} · OK", papers_text);
                }
                format!("Aktiv {} · Startet", papers_text)
            }
        }
    }

    fn open_menu_label(&self) -> String {
        if self.unread_count == 0 {
            return self.labels.open.to_string();
        }
        match self.locale {
            AppLocale::ZhCn => format!("{} ({} 条新动态)", self.labels.open, self.unread_count),
            AppLocale::ZhTw => format!("{} ({} 則新動態)", self.labels.open, self.unread_count),
            AppLocale::En => format!("{} ({} new)", self.labels.open, self.unread_count),
            AppLocale::Ja => format!("{}（{} 件の新着）", self.labels.open, self.unread_count),
            AppLocale::Ko => format!("{} (새 알림 {}건)", self.labels.open, self.unread_count),
            AppLocale::De => format!("{} ({} neu)", self.labels.open, self.unread_count),
        }
    }

    fn tooltip_text(&self) -> String {
        let base = format!("OpenReview Tracker — {}", self.status_summary());
        if self.unread_count > 0 {
            match self.locale {
                AppLocale::ZhCn => format!("{}（{} 条未读）", base, self.unread_count),
                AppLocale::ZhTw => format!("{}（{} 則未讀）", base, self.unread_count),
                AppLocale::En => format!("{} ({} unread)", base, self.unread_count),
                AppLocale::Ja => format!("{}（未読 {} 件）", base, self.unread_count),
                AppLocale::Ko => format!("{} (읽지 않음 {}건)", base, self.unread_count),
                AppLocale::De => format!("{} ({} ungelesen)", base, self.unread_count),
            }
        } else {
            base
        }
    }
}

#[derive(Debug, Clone)]
struct TraySnapshot {
    epoch: u64,
    open_label: String,
    sync_label: &'static str,
    sync_enabled: bool,
    toggle_label: &'static str,
    toggle_enabled: bool,
    autostart_label: &'static str,
    autostart_checked: bool,
    update_label: &'static str,
    quit_label: &'static str,
    tooltip: String,
    unread_count: usize,
}

#[derive(Clone, Default)]
struct TrayMainThreadGate {
    last_applied_epoch: Arc<AtomicU64>,
}

impl TrayMainThreadGate {
    /// Lock-free monotonic epoch guard executed strictly on the Tauri main thread.
    /// Holds ZERO mutexes across `apply_fn`, eliminating any AB-BA deadlock with main-thread UI callbacks.
    fn try_apply_on_main_thread<F: FnOnce()>(&self, epoch: u64, apply_fn: F) -> bool {
        let prev = self.last_applied_epoch.load(Ordering::Acquire);
        if epoch <= prev {
            return false;
        }
        self.last_applied_epoch.store(epoch, Ordering::Release);
        apply_fn();
        true
    }
}

#[derive(Clone)]
struct TrayHandles {
    app: AppHandle,
    open_item: MenuItem<Wry>,
    sync_item: MenuItem<Wry>,
    toggle_item: MenuItem<Wry>,
    autostart_item: CheckMenuItem<Wry>,
    update_item: MenuItem<Wry>,
    quit_item: MenuItem<Wry>,
    tray: TrayIcon<Wry>,
    apply_gate: TrayMainThreadGate,
}

impl TrayHandles {
    fn apply_snapshot(&self, snap: &TraySnapshot) {
        let handles = self.clone();
        let snap_owned = snap.clone();
        let _ = self.app.run_on_main_thread(move || {
            handles
                .apply_gate
                .try_apply_on_main_thread(snap_owned.epoch, || {
                    let _ = handles.open_item.set_text(&snap_owned.open_label);
                    let _ = handles.sync_item.set_text(snap_owned.sync_label);
                    let _ = handles.sync_item.set_enabled(snap_owned.sync_enabled);
                    let _ = handles.toggle_item.set_text(snap_owned.toggle_label);
                    let _ = handles.toggle_item.set_enabled(snap_owned.toggle_enabled);
                    let _ = handles.autostart_item.set_text(snap_owned.autostart_label);
                    let _ = handles
                        .autostart_item
                        .set_checked(snap_owned.autostart_checked);
                    let _ = handles.update_item.set_text(snap_owned.update_label);
                    let _ = handles.quit_item.set_text(snap_owned.quit_label);
                    let _ = handles.tray.set_tooltip(Some(&snap_owned.tooltip));
                    #[cfg(target_os = "macos")]
                    {
                        if snap_owned.unread_count > 0 {
                            let _ = handles
                                .tray
                                .set_title(Some(format!("{}", snap_owned.unread_count)));
                        } else {
                            let _ = handles.tray.set_title(Some(""));
                        }
                    }
                });
        });
    }
}

fn generate_desktop_token() -> String {
    let mut bytes = [0u8; 32];
    rand::thread_rng().fill_bytes(&mut bytes);
    let mut out = String::with_capacity(64);
    for b in bytes {
        use std::fmt::Write;
        let _ = write!(&mut out, "{:02x}", b);
    }
    out
}

fn parse_semver(version: &str) -> (u64, u64, u64, String) {
    let trimmed = version.trim().trim_start_matches('v').trim_start_matches('V');
    let (core, suffix) = match trimmed.split_once(|c| c == '-' || c == '+') {
        Some((a, b)) => (a, b.trim().to_string()),
        None => (trimmed, String::new()),
    };
    let mut parts = core.split('.');
    let major = parts.next().and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
    let minor = parts.next().and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
    let patch = parts.next().and_then(|s| s.parse::<u64>().ok()).unwrap_or(0);
    (major, minor, patch, suffix)
}

fn is_newer_version(candidate: &str, current: &str) -> bool {
    let (c_maj, c_min, c_pat, c_pre) = parse_semver(candidate);
    let (cur_maj, cur_min, cur_pat, cur_pre) = parse_semver(current);
    if (c_maj, c_min, c_pat) != (cur_maj, cur_min, cur_pat) {
        return (c_maj, c_min, c_pat) > (cur_maj, cur_min, cur_pat);
    }
    if !cur_pre.is_empty() && c_pre.is_empty() {
        return true;
    }
    if cur_pre.is_empty() && !c_pre.is_empty() {
        return false;
    }
    c_pre > cur_pre
}

fn compute_popover_position(
    icon_x: f64,
    icon_y: f64,
    icon_w: f64,
    icon_h: f64,
    popover_w: f64,
    popover_h: f64,
    mon_x: f64,
    mon_y: f64,
    mon_w: f64,
    mon_h: f64,
    margin: f64,
) -> (i32, i32) {
    let icon_center_x = icon_x + icon_w / 2.0;
    let raw_x = icon_center_x - popover_w / 2.0;
    let min_x = mon_x + margin;
    let max_x = (mon_x + mon_w - popover_w - margin).max(min_x);
    let clamped_x = raw_x.clamp(min_x, max_x);

    let icon_in_lower_half = (icon_y + icon_h / 2.0) > (mon_y + mon_h / 2.0);
    let gap = 6.0;
    let raw_y = if icon_in_lower_half {
        icon_y - popover_h - gap
    } else {
        icon_y + icon_h + gap
    };
    let min_y = mon_y + margin;
    let max_y = (mon_y + mon_h - popover_h - margin).max(min_y);
    let clamped_y = raw_y.clamp(min_y, max_y);

    (clamped_x.round() as i32, clamped_y.round() as i32)
}

fn rect_to_physical(rect: &Rect, scale: f64) -> (f64, f64, f64, f64) {
    let (x, y) = match rect.position {
        Position::Physical(p) => (p.x as f64, p.y as f64),
        Position::Logical(l) => (l.x * scale, l.y * scale),
    };
    let (w, h) = match rect.size {
        Size::Physical(s) => (s.width as f64, s.height as f64),
        Size::Logical(l) => (l.width * scale, l.height * scale),
    };
    (x, y, w, h)
}

fn toggle_tray_popover(app: &AppHandle, shared: &Arc<Mutex<DesktopState>>, rect: Rect) {
    let Some(popover) = app.get_webview_window(POPOVER_LABEL) else {
        return;
    };

    if popover.is_visible().unwrap_or(false) {
        let _ = popover.hide();
        return;
    }

    // If the popover was just hidden by losing focus when the user clicked the tray icon,
    // treat this click as closing the popover rather than immediately re-opening it.
    if let Ok(mut guard) = shared.lock() {
        if let Some(last_blur) = guard.last_popover_blur {
            if last_blur.elapsed() < Duration::from_millis(240) {
                guard.last_popover_blur = None;
                return;
            }
        }
    }

    let fallback_scale = popover.scale_factor().unwrap_or(1.0);
    let (raw_ix, raw_iy, _, _) = rect_to_physical(&rect, fallback_scale);

    // Find the display containing the clicked tray icon.
    let target_monitor = popover
        .available_monitors()
        .ok()
        .and_then(|monitors| {
            monitors.into_iter().find(|m| {
                let pos = m.position();
                let sz = m.size();
                let mx = pos.x as f64;
                let my = pos.y as f64;
                let mw = sz.width as f64;
                let mh = sz.height as f64;
                raw_ix >= mx && raw_ix <= mx + mw && raw_iy >= my && raw_iy <= my + mh
            })
        })
        .or_else(|| popover.current_monitor().ok().flatten())
        .or_else(|| popover.primary_monitor().ok().flatten());

    let scale = target_monitor
        .as_ref()
        .map(|m| m.scale_factor())
        .unwrap_or(fallback_scale);
    let (ix, iy, iw, ih) = rect_to_physical(&rect, scale);
    let popover_w = POPOVER_LOGICAL_WIDTH * scale;
    let popover_h = POPOVER_LOGICAL_HEIGHT * scale;

    if let Some(mon) = target_monitor {
        let mpos = mon.position();
        let msz = mon.size();
        let (x, y) = compute_popover_position(
            ix,
            iy,
            iw,
            ih,
            popover_w,
            popover_h,
            mpos.x as f64,
            mpos.y as f64,
            msz.width as f64,
            msz.height as f64,
            8.0 * scale,
        );
        let _ = popover.set_position(Position::Physical(PhysicalPosition::new(x, y)));
    }

    let _ = popover.unminimize();
    let _ = popover.show();
    let _ = popover.set_focus();
    let _ = popover.eval("window.dispatchEvent(new CustomEvent('orm-tray-open'))");
}

fn sanitize_route(route: Option<String>) -> Option<String> {
    let raw = route?;
    let trimmed = raw.trim();
    if trimmed.starts_with('/') && !trimmed.starts_with("//") && trimmed.len() <= 256 {
        Some(trimmed.to_string())
    } else {
        None
    }
}

fn show_main_window(
    app: &AppHandle,
    shared: &Arc<Mutex<DesktopState>>,
    handles: &TrayHandles,
    route: Option<String>,
) {
    if let Some(popover) = app.get_webview_window(POPOVER_LABEL) {
        let _ = popover.hide();
    }
    let tray_snap = shared.lock().ok().map(|mut guard| {
        guard.unread_count = 0;
        guard.tray_snapshot()
    });
    if let Some(snap) = tray_snap {
        handles.apply_snapshot(&snap);
    }
    #[cfg(target_os = "macos")]
    {
        let _ = app.set_activation_policy(tauri::ActivationPolicy::Regular);
    }
    if let Some(window) = app.get_webview_window(MAIN_LABEL) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
        if let Some(clean_route) = sanitize_route(route) {
            if let Ok(route_json) = serde_json::to_string(&clean_route) {
                let script = format!(
                    "window.dispatchEvent(new CustomEvent('orm-navigate', {{ detail: {{ route: {} }} }}));",
                    route_json
                );
                let _ = window.eval(&script);
            }
        }
    }
}

fn hide_to_tray(app: &AppHandle) {
    if let Some(window) = app.get_webview_window(MAIN_LABEL) {
        let _ = window.hide();
    }
    #[cfg(target_os = "macos")]
    {
        let _ = app.set_activation_policy(tauri::ActivationPolicy::Accessory);
    }
}

const SIDECAR_SHUTDOWN_GRACE: Duration = Duration::from_millis(2500);

#[cfg(unix)]
fn signal_unix_process_group(pgid: u32, sig: libc::c_int) -> bool {
    // Defensively reject pgid <= 1 so kill(-1, ...) can never signal unrelated processes.
    if pgid <= 1 || pgid > i32::MAX as u32 {
        return false;
    }
    // SAFETY: libc::kill with negative pid signals every process in process group `pgid`.
    unsafe { libc::kill(-(pgid as libc::pid_t), sig) == 0 }
}

#[cfg(unix)]
fn unix_process_group_alive(pgid: u32) -> bool {
    if pgid <= 1 || pgid > i32::MAX as u32 {
        return false;
    }
    // SAFETY: Signal 0 probes whether any process remains in process group `pgid`.
    let rc = unsafe { libc::kill(-(pgid as libc::pid_t), 0) };
    if rc == 0 {
        return true;
    }
    std::io::Error::last_os_error().raw_os_error() == Some(libc::EPERM)
}

#[cfg(unix)]
fn terminate_unix_process_group_sync(pgid: u32, grace: Duration) {
    if !signal_unix_process_group(pgid, libc::SIGTERM) && !unix_process_group_alive(pgid) {
        return;
    }
    let deadline = Instant::now() + grace;
    while Instant::now() < deadline {
        if !unix_process_group_alive(pgid) {
            return;
        }
        std::thread::sleep(Duration::from_millis(40));
    }
    let _ = signal_unix_process_group(pgid, libc::SIGKILL);
}

#[cfg(unix)]
async fn terminate_unix_process_group_async(child: &mut AsyncChild, pgid: u32, grace: Duration) {
    let deadline = Instant::now() + grace;
    let _ = signal_unix_process_group(pgid, libc::SIGTERM);
    let waited = tokio::time::timeout(grace, child.wait()).await;
    // Give any surviving children in the process group the remainder of the SIGTERM grace window
    // before escalating to SIGKILL so worker shutdown can flush SQLite and release worker.lock.
    while Instant::now() < deadline && unix_process_group_alive(pgid) {
        tokio::time::sleep(Duration::from_millis(40)).await;
    }
    if waited.is_err() || unix_process_group_alive(pgid) {
        let _ = signal_unix_process_group(pgid, libc::SIGKILL);
    }
    if waited.is_err() {
        let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
    }
}

#[cfg(windows)]
fn attach_child_to_kill_on_close_job(child: &AsyncChild) -> Result<WindowsJobHandle, String> {
    use std::ffi::c_void;
    use std::mem::{size_of, zeroed};
    use std::ptr::null;
    use windows_sys::Win32::Foundation::{CloseHandle, HANDLE};
    use windows_sys::Win32::System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    };

    let raw_proc = child
        .raw_handle()
        .ok_or_else(|| "missing Win32 process handle for sidecar".to_string())?;
    let proc_handle: HANDLE = raw_proc as HANDLE;
    if proc_handle == 0 {
        return Err("null Win32 process handle for sidecar".into());
    }
    // SAFETY: Win32 Job Object creation, configuration, and assignment for the owned suspended child handle.
    unsafe {
        let job = CreateJobObjectW(null(), null());
        if job == 0 {
            return Err("CreateJobObjectW failed".into());
        }
        let mut info: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = zeroed();
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE;
        let ok_set = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            (&info as *const JOBOBJECT_EXTENDED_LIMIT_INFORMATION).cast::<c_void>(),
            size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
        );
        if ok_set == 0 {
            CloseHandle(job);
            return Err("SetInformationJobObject(KILL_ON_JOB_CLOSE) failed".into());
        }
        let ok_assign = AssignProcessToJobObject(job, proc_handle);
        if ok_assign == 0 {
            CloseHandle(job);
            return Err("AssignProcessToJobObject failed".into());
        }
        Ok(WindowsJobHandle(job))
    }
}

#[cfg(windows)]
fn resume_windows_process_threads(pid: u32) -> Result<(), String> {
    use std::mem::{size_of, zeroed};
    use windows_sys::Win32::Foundation::{CloseHandle, INVALID_HANDLE_VALUE};
    use windows_sys::Win32::System::Diagnostics::ToolHelp::{
        CreateToolhelp32Snapshot, Thread32First, Thread32Next, TH32CS_SNAPTHREAD, THREADENTRY32,
    };
    use windows_sys::Win32::System::Threading::{OpenThread, ResumeThread, THREAD_SUSPEND_RESUME};

    // SAFETY: Enumerates threads of the newly spawned suspended child and resumes its primary thread.
    unsafe {
        let snap = CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0);
        if snap == INVALID_HANDLE_VALUE || snap == 0 {
            return Err("CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD) failed".into());
        }
        let mut entry: THREADENTRY32 = zeroed();
        entry.dwSize = size_of::<THREADENTRY32>() as u32;
        let mut resumed = 0usize;
        if Thread32First(snap, &mut entry) != 0 {
            loop {
                if entry.th32OwnerProcessID == pid {
                    let thread = OpenThread(THREAD_SUSPEND_RESUME, 0, entry.th32ThreadID);
                    if thread != 0 {
                        const MAX_RESUME_ATTEMPTS: usize = 16;
                        let mut thread_running = false;
                        for _ in 0..MAX_RESUME_ATTEMPTS {
                            let prev_suspend_count = ResumeThread(thread);
                            if prev_suspend_count == u32::MAX {
                                break;
                            }
                            // ResumeThread returns the previous suspend count: <= 1 means the thread's
                            // new suspend count reached 0 and it is now runnable.
                            if prev_suspend_count <= 1 {
                                thread_running = true;
                                break;
                            }
                        }
                        if thread_running {
                            resumed += 1;
                        }
                        CloseHandle(thread);
                    }
                }
                entry.dwSize = size_of::<THREADENTRY32>() as u32;
                if Thread32Next(snap, &mut entry) == 0 {
                    break;
                }
            }
        }
        CloseHandle(snap);
        if resumed == 0 {
            return Err(format!("no suspended threads resumed for sidecar PID {}", pid));
        }
        Ok(())
    }
}

#[cfg(windows)]
fn terminate_windows_child_handle_sync(child: &AsyncChild, wait_ms: u32) {
    use windows_sys::Win32::Foundation::HANDLE;
    use windows_sys::Win32::System::Threading::{TerminateProcess, WaitForSingleObject};

    if let Some(raw_proc) = child.raw_handle() {
        let proc_handle: HANDLE = raw_proc as HANDLE;
        if proc_handle != 0 {
            // SAFETY: Owned process handle from AsyncChild; bounded wait prevents blocking forever.
            unsafe {
                TerminateProcess(proc_handle, 1);
                WaitForSingleObject(proc_handle, wait_ms);
            }
        }
    }
}

fn terminate_sidecar_sync(manager: &SidecarManager) {
    let Some(mut sidecar) = manager.take() else {
        return;
    };
    // Close inherited stdin pipe first to signal immediate EOF to the sidecar parent watchdog.
    drop(sidecar._stdin_pipe.take());

    #[cfg(unix)]
    {
        terminate_unix_process_group_sync(sidecar.pid, SIDECAR_SHUTDOWN_GRACE);
        if let Some(ref mut child) = sidecar.child {
            let _ = child.try_wait();
        }
    }
    #[cfg(windows)]
    {
        // Dropping the Job Object closes its handle and atomically terminates the entire process tree.
        drop(sidecar.job.take());
        if let Some(ref child) = sidecar.child {
            terminate_windows_child_handle_sync(child, 2000);
        }
    }
}

async fn kill_sidecar_async(manager: &SidecarManager) {
    let Some(mut sidecar) = manager.take() else {
        return;
    };
    // Close inherited stdin pipe first so the sidecar's parent-pipe watchdog starts graceful shutdown immediately.
    drop(sidecar._stdin_pipe.take());

    #[cfg(unix)]
    {
        if let Some(mut child) = sidecar.child.take() {
            let pgid = child.id().unwrap_or(sidecar.pid);
            if pgid > 1 {
                terminate_unix_process_group_async(&mut child, pgid, SIDECAR_SHUTDOWN_GRACE).await;
            } else {
                let _ = child.kill().await;
                let _ = child.wait().await;
            }
        } else {
            terminate_unix_process_group_sync(sidecar.pid, SIDECAR_SHUTDOWN_GRACE);
        }
    }

    #[cfg(windows)]
    {
        // Closing the Job Object (JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE) terminates the whole sidecar + worker tree.
        drop(sidecar.job.take());
        if let Some(mut child) = sidecar.child.take() {
            if tokio::time::timeout(SIDECAR_SHUTDOWN_GRACE, child.wait())
                .await
                .is_err()
            {
                let _ = child.kill().await;
                let _ = tokio::time::timeout(Duration::from_secs(2), child.wait()).await;
            }
        }
    }
}

fn build_sidecar_command(
    sidecar_exe: &PathBuf,
    data_dir_str: &str,
    token: &str,
) -> tokio::process::Command {
    let mut cmd = tokio::process::Command::new(sidecar_exe);
    if let Some(parent_dir) = sidecar_exe.parent() {
        cmd.current_dir(parent_dir);
    }
    cmd.args([
        "--desktop-mode",
        "--host",
        "127.0.0.1",
        "--port",
        "0",
        "--data-dir",
        data_dir_str,
    ])
    .env("MONITOR_DESKTOP_MODE", "1")
    .env("MONITOR_DESKTOP_TOKEN", token)
    .env("MONITOR_DESKTOP_PARENT_PIPE", "1")
    .env("MONITOR_PORT", "0")
    .env("MONITOR_DATA_DIR", data_dir_str)
    .stdin(Stdio::piped())
    .stdout(Stdio::piped())
    .stderr(Stdio::piped());

    #[cfg(unix)]
    {
        // Isolate sidecar + child worker processes in their own process group (PGID == sidecar PID)
        // so shutdown always cleans up the whole tree instead of SIGKILLing only the parent.
        cmd.process_group(0);
    }

    #[cfg(windows)]
    {
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        const CREATE_SUSPENDED: u32 = 0x0000_0004;
        // Start suspended so we attach the KILL_ON_JOB_CLOSE Job Object BEFORE any sidecar code executes.
        cmd.creation_flags(CREATE_NO_WINDOW | CREATE_SUSPENDED);
    }

    cmd
}

fn mark_sidecar_exited_if_current(
    shared: &Arc<Mutex<DesktopState>>,
    generation: u64,
) -> Option<TraySnapshot> {
    shared.lock().ok().and_then(|mut guard| {
        if guard.sidecar_generation == generation {
            guard.base_url = None;
            guard.running = false;
            // Advance sidecar_generation immediately so any in-flight /api/state or /api/events
            // response from the exited sidecar is strictly rejected and cannot flip running back to true.
            guard.sidecar_generation = guard.sidecar_generation.saturating_add(1);
            Some(guard.tray_snapshot())
        } else {
            None
        }
    })
}

async fn run_sidecar_lifecycle(
    sidecar_exe: PathBuf,
    data_dir_str: String,
    ready_app: AppHandle,
    ready_shared: Arc<Mutex<DesktopState>>,
    ready_sidecar: SidecarManager,
    ready_handles: TrayHandles,
    ready_client: reqwest::Client,
    ready_token: String,
    mut ready_notify: Option<tokio::sync::oneshot::Sender<Result<String, String>>>,
) {
    let mut cmd = build_sidecar_command(&sidecar_exe, &data_dir_str, &ready_token);
    let mut child = match cmd.spawn() {
        Ok(child) => child,
        Err(err) => {
            let msg = format!(
                "failed to spawn sidecar '{}': {}",
                sidecar_exe.display(),
                err
            );
            eprintln!("[openreview-tracker] {}", msg);
            if let Some(tx) = ready_notify.take() {
                let _ = tx.send(Err(msg));
            }
            return;
        }
    };

    let pid = match child.id() {
        Some(pid) if pid > 1 => pid,
        _ => {
            let _ = child.kill().await;
            let _ = child.wait().await;
            let msg = "spawned sidecar returned invalid PID; aborted".to_string();
            eprintln!("[openreview-tracker] {}", msg);
            if let Some(tx) = ready_notify.take() {
                let _ = tx.send(Err(msg));
            }
            return;
        }
    };

    #[cfg(windows)]
    let job_handle = match attach_child_to_kill_on_close_job(&child) {
        Ok(job) => match resume_windows_process_threads(pid) {
            Ok(()) => Some(job),
            Err(err) => {
                drop(job);
                let _ = child.kill().await;
                let _ = child.wait().await;
                let msg = format!("failed to resume sidecar after Job attach ({}); terminated", err);
                eprintln!("[openreview-tracker] {}", msg);
                if let Some(tx) = ready_notify.take() {
                    let _ = tx.send(Err(msg));
                }
                return;
            }
        },
        Err(err) => {
            let _ = child.kill().await;
            let _ = child.wait().await;
            let msg = format!("failed to bind sidecar to Windows Job Object ({}); terminated", err);
            eprintln!("[openreview-tracker] {}", msg);
            if let Some(tx) = ready_notify.take() {
                let _ = tx.send(Err(msg));
            }
            return;
        }
    };

    let stdin_pipe = child.stdin.take();
    let stdout = child.stdout.take();
    let stderr = child.stderr.take();

    if let Some(stderr) = stderr {
        tauri::async_runtime::spawn(async move {
            let mut err_reader = BufReader::new(stderr).lines();
            while let Ok(Some(line)) = err_reader.next_line().await {
                if !line.trim().is_empty() {
                    eprintln!("[openreview-tracker-sidecar] {}", line);
                }
            }
        });
    }

    ready_sidecar.publish(ManagedSidecar {
        pid,
        child: Some(child),
        _stdin_pipe: stdin_pipe,
        #[cfg(windows)]
        job: job_handle,
    });

    let Some(stdout) = stdout else {
        if let Some(tx) = ready_notify.take() {
            let _ = tx.send(Err("sidecar stdout pipe unavailable".into()));
        }
        return;
    };
    let mut reader = BufReader::new(stdout).lines();
    let mut published_generation: Option<u64> = None;

    while let Ok(Some(line)) = reader.next_line().await {
        let trimmed = line.trim();
        if let Some(json_str) = trimmed.strip_prefix(READY_PREFIX) {
            if let Ok(signal) = serde_json::from_str::<ReadySignal>(json_str) {
                let tray_snap = ready_shared.lock().ok().map(|mut guard| {
                    guard.base_url = Some(signal.url.clone());
                    guard.sidecar_generation = guard.sidecar_generation.saturating_add(1);
                    published_generation = Some(guard.sidecar_generation);
                    guard.tray_snapshot()
                });
                if let Some(snap) = tray_snap {
                    ready_handles.apply_snapshot(&snap);
                }
                let base = signal.url.trim_end_matches('/');
                let main_url_str = format!("{}/?desktop_token={}", base, ready_token);
                if let (Some(window), Ok(url)) = (
                    ready_app.get_webview_window(MAIN_LABEL),
                    Url::parse(&main_url_str),
                ) {
                    let _ = window.navigate(url);
                }

                // Preload the hidden tray popover so the very first click opens instantaneously.
                let tray_url_str = format!("{}/tray?desktop_token={}", base, ready_token);
                if let (Some(popover), Ok(url)) = (
                    ready_app.get_webview_window(POPOVER_LABEL),
                    Url::parse(&tray_url_str),
                ) {
                    let _ = popover.navigate(url);
                }

                if ready_sidecar.claim_polling_loop_start() {
                    spawn_polling_loop(
                        ready_app.clone(),
                        ready_client.clone(),
                        Arc::clone(&ready_shared),
                        ready_handles.clone(),
                        ready_sidecar.poll_notifier(),
                    );
                } else {
                    // Wake the single background polling loop immediately instead of spawning
                    // a concurrent poll task that could race on /api/events cursors.
                    ready_sidecar.notify_poll_now();
                }

                if let Some(tx) = ready_notify.take() {
                    let _ = tx.send(Ok(signal.url.clone()));
                }
            }
        }
    }

    // If the sidecar exited unexpectedly while still the active generation, reflect the stopped
    // state in the tray immediately instead of leaving stale "running" status behind.
    if let Some(generation) = published_generation {
        if let Some(snap) = mark_sidecar_exited_if_current(&ready_shared, generation) {
            ready_handles.apply_snapshot(&snap);
        }
    }

    if let Some(tx) = ready_notify.take() {
        let _ = tx.send(Err("sidecar exited before reporting readiness".into()));
    }
}

async fn restart_sidecar_and_wait(
    app: AppHandle,
    shared: Arc<Mutex<DesktopState>>,
    sidecar: SidecarManager,
    handles: TrayHandles,
    client: reqwest::Client,
) -> Result<(), String> {
    let config = match sidecar.launch_config() {
        Some(cfg) => cfg,
        None => {
            let sidecar_exe = resolve_sidecar_executable(&app)?;
            let (data_dir_str, token) = shared
                .lock()
                .map_err(|_| "desktop state lock poisoned".to_string())
                .map(|guard| {
                    let dir = guard
                        .data_dir
                        .as_ref()
                        .map(|p| p.to_string_lossy().to_string())
                        .unwrap_or_else(|| {
                            app.path()
                                .app_data_dir()
                                .unwrap_or_else(|_| std::env::temp_dir().join("OpenReviewTracker"))
                                .to_string_lossy()
                                .to_string()
                        });
                    (dir, guard.token.clone())
                })?;
            SidecarLaunchConfig {
                sidecar_exe,
                data_dir_str,
                token,
            }
        }
    };

    let tray_snap = shared.lock().ok().map(|mut guard| {
        guard.base_url = None;
        guard.running = false;
        guard.sidecar_generation = guard.sidecar_generation.saturating_add(1);
        guard.tray_snapshot()
    });
    if let Some(snap) = tray_snap {
        handles.apply_snapshot(&snap);
    }

    let (ready_tx, ready_rx) = tokio::sync::oneshot::channel();
    tauri::async_runtime::spawn(run_sidecar_lifecycle(
        config.sidecar_exe,
        config.data_dir_str,
        app,
        shared,
        sidecar,
        handles,
        client,
        config.token,
        Some(ready_tx),
    ));

    match tokio::time::timeout(Duration::from_secs(15), ready_rx).await {
        Ok(Ok(Ok(_url))) => Ok(()),
        Ok(Ok(Err(err))) => Err(err),
        Ok(Err(_)) => Err("sidecar recovery task terminated unexpectedly".into()),
        Err(_) => Err("timed out waiting for recovered sidecar to become ready".into()),
    }
}

async fn install_with_sidecar_recovery<InstallFn, RecoverFn, RecoverFut>(
    sidecar: &SidecarManager,
    install_fn: InstallFn,
    recover_fn: RecoverFn,
) -> Result<(), String>
where
    InstallFn: FnOnce() -> Result<(), String>,
    RecoverFn: FnOnce() -> RecoverFut,
    RecoverFut: std::future::Future<Output = Result<(), String>>,
{
    kill_sidecar_async(sidecar).await;
    match install_fn() {
        Ok(()) => Ok(()),
        Err(install_err) => match recover_fn().await {
            Ok(()) => Err(install_err),
            Err(recover_err) => Err(format!(
                "{} (failed to restore local monitoring backend: {})",
                install_err, recover_err
            )),
        },
    }
}

fn resolve_sidecar_executable(app: &AppHandle) -> Result<PathBuf, String> {
    let exe_name = if cfg!(windows) {
        "openreview-tracker-server.exe"
    } else {
        "openreview-tracker-server"
    };

    let mut candidates: Vec<PathBuf> = Vec::new();
    if let Ok(res_dir) = app.path().resource_dir() {
        candidates.push(res_dir.join("sidecar").join(exe_name));
        candidates.push(res_dir.join("resources").join("sidecar").join(exe_name));
    }
    if let Ok(exe_path) = std::env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            candidates.push(exe_dir.join("sidecar").join(exe_name));
            candidates.push(exe_dir.join("../Resources/sidecar").join(exe_name));
        }
    }
    candidates.push(
        PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("resources")
            .join("sidecar")
            .join(exe_name),
    );

    for path in &candidates {
        if path.is_file() {
            return Ok(path.clone());
        }
    }
    Err(format!(
        "Sidecar executable '{}' not found in {:?}",
        exe_name, candidates
    ))
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    let mut chars = text.chars();
    let snippet: String = chars.by_ref().take(max_chars).collect();
    if chars.next().is_some() {
        format!("{}…", snippet)
    } else {
        snippet
    }
}

async fn post_sidecar_action(
    client: &reqwest::Client,
    shared: &Arc<Mutex<DesktopState>>,
    path: &str,
) {
    let (base_url, token) = {
        let Ok(guard) = shared.lock() else { return };
        (guard.base_url.clone(), guard.token.clone())
    };
    let Some(base_url) = base_url else { return };
    let url = format!("{}{}", base_url.trim_end_matches('/'), path);
    let _ = client
        .post(&url)
        .header("X-Monitor-Request", "1")
        .header("X-Monitor-Desktop-Token", token)
        .json(&serde_json::json!({}))
        .send()
        .await;
}

fn apply_api_state_response(
    shared: &Arc<Mutex<DesktopState>>,
    request_generation: u64,
    payload: &ApiStateResponse,
) -> (Option<(PathBuf, AppLocale)>, Option<TraySnapshot>) {
    let error_count = payload
        .monitors
        .iter()
        .filter(|m| m.status != "archived" && m.failures > 0)
        .count();
    let Ok(mut guard) = shared.lock() else {
        return (None, None);
    };
    if guard.sidecar_generation != request_generation || guard.base_url.is_none() {
        return (None, None);
    }
    guard.active_count = payload.active_count;
    guard.enabled = payload.enabled;
    guard.running = payload.running;
    guard.error_count = error_count;
    let mut persist = None;
    if let Some(raw_lang) = payload.language.as_deref() {
        if let Some(loc) = match_supported_locale(raw_lang) {
            if guard.locale != loc {
                guard.set_locale(loc);
                if let Some(dir) = guard.data_dir.clone() {
                    persist = Some((dir, loc));
                }
            }
        }
    }
    (persist, Some(guard.tray_snapshot()))
}

/// Atomically claim strictly-new desktop events under `shared` lock, verifying `sidecar_generation`
/// and active `base_url`, advancing `last_event_id` monotonically BEFORE OS notifications are shown.
fn claim_desktop_events_from_payload(
    shared: &Arc<Mutex<DesktopState>>,
    request_generation: u64,
    was_initial_sync: bool,
    payload: DesktopEventsResponse,
    main_focused: bool,
) -> (Vec<DesktopEventItem>, Option<TraySnapshot>) {
    let Ok(mut guard) = shared.lock() else {
        return (Vec::new(), None);
    };
    if guard.sidecar_generation != request_generation || guard.base_url.is_none() {
        return (Vec::new(), None);
    }
    if was_initial_sync || guard.last_event_id.is_none() {
        let current = guard.last_event_id.unwrap_or(0);
        guard.last_event_id = Some(current.max(payload.bootstrap_cursor_value()));
        return (Vec::new(), None);
    }

    let current_cursor = guard.last_event_id.unwrap_or(0);
    let confirmable = payload.confirmable_cursor();
    let mut claimed: Vec<DesktopEventItem> = payload
        .events
        .into_iter()
        .filter(|ev| ev.id > current_cursor)
        .collect();
    claimed.sort_by_key(|ev| ev.id);
    claimed.dedup_by_key(|ev| ev.id);

    let max_claimed_id = claimed.last().map(|ev| ev.id).unwrap_or(current_cursor);
    let next_cursor = current_cursor.max(confirmable).max(max_claimed_id);
    guard.last_event_id = Some(next_cursor);

    let tray_snap = if !claimed.is_empty() && !main_focused {
        guard.unread_count = guard.unread_count.saturating_add(claimed.len());
        Some(guard.tray_snapshot())
    } else {
        None
    };
    (claimed, tray_snap)
}

async fn poll_sidecar_once(
    app: &AppHandle,
    client: &reqwest::Client,
    shared: &Arc<Mutex<DesktopState>>,
    handles: &TrayHandles,
) {
    let (base_url, token, last_event_id, request_generation) = {
        let Ok(guard) = shared.lock() else { return };
        (
            guard.base_url.clone(),
            guard.token.clone(),
            guard.last_event_id,
            guard.sidecar_generation,
        )
    };
    let Some(base_url) = base_url else { return };
    let base = base_url.trim_end_matches('/');

    // 1. Refresh summary status for Menu Bar / System Tray.
    if let Ok(resp) = client
        .get(format!("{}/api/state", base))
        .header("X-Monitor-Desktop-Token", &token)
        .send()
        .await
    {
        if resp.status().is_success() {
            if let Ok(payload) = resp.json::<ApiStateResponse>().await {
                let (locale_to_save, tray_snap) =
                    apply_api_state_response(shared, request_generation, &payload);
                if let Some((dir, loc)) = locale_to_save {
                    save_persisted_locale(&dir, loc);
                }
                if let Some(snap) = tray_snap {
                    handles.apply_snapshot(&snap);
                }
            }
        }
    }

    // 2. Poll local desktop events queue for native OS notifications.
    let events_url = match last_event_id {
        None => format!("{}/api/events?since_id=0&limit=1", base),
        Some(since) => format!("{}/api/events?since_id={}&limit=20", base, since),
    };
    if let Ok(resp) = client
        .get(&events_url)
        .header("X-Monitor-Desktop-Token", &token)
        .send()
        .await
    {
        if resp.status().is_success() {
            if let Ok(payload) = resp.json::<DesktopEventsResponse>().await {
                let main_focused = app
                    .get_webview_window(MAIN_LABEL)
                    .and_then(|w| w.is_focused().ok())
                    .unwrap_or(false);

                let (claimed_events, tray_snap) = claim_desktop_events_from_payload(
                    shared,
                    request_generation,
                    last_event_id.is_none(),
                    payload,
                    main_focused,
                );
                if let Some(snap) = tray_snap {
                    handles.apply_snapshot(&snap);
                }
                for ev in &claimed_events {
                    let title = if ev.title.trim().is_empty() {
                        "OpenReview Tracker".to_string()
                    } else {
                        ev.title.clone()
                    };
                    let body = truncate_chars(ev.body.trim(), 220);
                    let _ = app
                        .notification()
                        .builder()
                        .title(title)
                        .body(body)
                        .show();
                }
            }
        }
    }
}

fn spawn_polling_loop(
    app: AppHandle,
    client: reqwest::Client,
    shared: Arc<Mutex<DesktopState>>,
    handles: TrayHandles,
    poll_notify: Arc<Notify>,
) {
    tauri::async_runtime::spawn(async move {
        loop {
            poll_sidecar_once(&app, &client, &shared, &handles).await;
            let _ = tokio::time::timeout(Duration::from_secs(10), poll_notify.notified()).await;
        }
    });
}

fn load_tray_icon() -> tauri::Result<Image<'static>> {
    #[cfg(target_os = "macos")]
    {
        Image::from_bytes(include_bytes!("../icons/tray-template.png"))
    }
    #[cfg(not(target_os = "macos"))]
    {
        Image::from_bytes(include_bytes!("../icons/tray-color.png"))
    }
}

async fn check_github_release_fallback(
    client: &reqwest::Client,
    current_version: &str,
    repo_slug: &str,
) -> UpdateCheckResponse {
    let releases_page = format!("https://github.com/{}/releases", repo_slug);
    let api_url = format!("https://api.github.com/repos/{}/releases/latest", repo_slug);

    let resp = match client
        .get(&api_url)
        .header("Accept", "application/vnd.github+json")
        .header(
            "User-Agent",
            format!("OpenReview-Tracker/{}", current_version),
        )
        .send()
        .await
    {
        Ok(r) => r,
        Err(err) => {
            return UpdateCheckResponse {
                status: "error".into(),
                current_version: current_version.into(),
                latest_version: None,
                update_available: false,
                can_auto_install: false,
                repo_slug: repo_slug.into(),
                release_url: releases_page,
                release_notes: String::new(),
                published_at: None,
                error: Some(format!("Unable to reach GitHub Releases: {}", err)),
            };
        }
    };

    if resp.status().as_u16() == 404 {
        return UpdateCheckResponse {
            status: "up_to_date".into(),
            current_version: current_version.into(),
            latest_version: Some(current_version.into()),
            update_available: false,
            can_auto_install: false,
            repo_slug: repo_slug.into(),
            release_url: releases_page,
            release_notes: String::new(),
            published_at: None,
            error: None,
        };
    }

    if !resp.status().is_success() {
        return UpdateCheckResponse {
            status: "error".into(),
            current_version: current_version.into(),
            latest_version: None,
            update_available: false,
            can_auto_install: false,
            repo_slug: repo_slug.into(),
            release_url: releases_page,
            release_notes: String::new(),
            published_at: None,
            error: Some(format!("GitHub Releases returned HTTP {}", resp.status().as_u16())),
        };
    }

    match resp.json::<GithubReleaseResponse>().await {
        Ok(rel) => {
            let raw_tag = if !rel.tag_name.trim().is_empty() {
                rel.tag_name.trim()
            } else {
                rel.name.trim()
            };
            let latest = raw_tag.trim_start_matches('v').trim_start_matches('V');
            let latest_clean = if latest.is_empty() { current_version } else { latest };
            let newer = !raw_tag.is_empty() && is_newer_version(latest_clean, current_version);
            let url = if rel.html_url.trim().is_empty() {
                releases_page
            } else {
                rel.html_url.trim().to_string()
            };
            UpdateCheckResponse {
                status: if newer { "update_available" } else { "up_to_date" }.into(),
                current_version: current_version.into(),
                latest_version: Some(latest_clean.into()),
                update_available: newer,
                can_auto_install: false,
                repo_slug: repo_slug.into(),
                release_url: url,
                release_notes: truncate_chars(rel.body.trim(), 4000),
                published_at: rel.published_at,
                error: None,
            }
        }
        Err(err) => UpdateCheckResponse {
            status: "error".into(),
            current_version: current_version.into(),
            latest_version: None,
            update_available: false,
            can_auto_install: false,
            repo_slug: repo_slug.into(),
            release_url: releases_page,
            release_notes: String::new(),
            published_at: None,
            error: Some(format!("Failed to parse GitHub Releases payload: {}", err)),
        },
    }
}

#[tauri::command]
fn open_main_window(
    app: AppHandle,
    shared: tauri::State<'_, Arc<Mutex<DesktopState>>>,
    handles: tauri::State<'_, TrayHandles>,
    route: Option<String>,
) {
    show_main_window(&app, shared.inner(), handles.inner(), route);
}

#[tauri::command]
fn hide_tray_popover(app: AppHandle) {
    if let Some(popover) = app.get_webview_window(POPOVER_LABEL) {
        let _ = popover.hide();
    }
}

#[tauri::command]
async fn quit_app(
    app: AppHandle,
    sidecar: tauri::State<'_, SidecarManager>,
) -> Result<(), String> {
    kill_sidecar_async(sidecar.inner()).await;
    app.exit(0);
    Ok(())
}

#[tauri::command]
fn get_desktop_info(app: AppHandle) -> DesktopInfoResponse {
    let autostart_enabled = app.autolaunch().is_enabled().unwrap_or(false);
    DesktopInfoResponse {
        version: env!("CARGO_PKG_VERSION").to_string(),
        platform: std::env::consts::OS.to_string(),
        arch: std::env::consts::ARCH.to_string(),
        autostart_enabled,
        updater_configured: updater_pubkey().is_some(),
        repo_slug: github_repo_slug().to_string(),
    }
}

#[tauri::command]
fn set_autostart(
    app: AppHandle,
    shared: tauri::State<'_, Arc<Mutex<DesktopState>>>,
    handles: tauri::State<'_, TrayHandles>,
    enabled: bool,
) -> Result<AutostartResponse, String> {
    if enabled {
        app.autolaunch()
            .enable()
            .map_err(|e| format!("Failed to enable launch at login: {}", e))?;
    } else {
        app.autolaunch()
            .disable()
            .map_err(|e| format!("Failed to disable launch at login: {}", e))?;
    }
    let actual = app.autolaunch().is_enabled().unwrap_or(enabled);
    let tray_snap = shared.lock().ok().map(|mut guard| {
        guard.autostart_enabled = actual;
        guard.tray_snapshot()
    });
    if let Some(snap) = tray_snap {
        handles.apply_snapshot(&snap);
    }
    Ok(AutostartResponse { enabled: actual })
}

#[tauri::command]
fn set_app_language(
    shared: tauri::State<'_, Arc<Mutex<DesktopState>>>,
    handles: tauri::State<'_, TrayHandles>,
    lang: String,
) -> Result<String, String> {
    let locale = normalize_locale(&lang);
    let (data_dir, tray_snap) = {
        if let Ok(mut guard) = shared.lock() {
            guard.set_locale(locale);
            (guard.data_dir.clone(), Some(guard.tray_snapshot()))
        } else {
            (None, None)
        }
    };
    if let Some(dir) = data_dir {
        save_persisted_locale(&dir, locale);
    }
    if let Some(snap) = tray_snap {
        handles.apply_snapshot(&snap);
    }
    Ok(locale.as_code().to_string())
}

#[tauri::command]
async fn check_for_updates(
    app: AppHandle,
    client: tauri::State<'_, reqwest::Client>,
    sidecar: tauri::State<'_, SidecarManager>,
    pending: tauri::State<'_, PendingUpdateState>,
) -> Result<UpdateCheckResponse, String> {
    let current = env!("CARGO_PKG_VERSION");
    let repo_slug = github_repo_slug();
    let releases_page = format!("https://github.com/{}/releases", repo_slug);

    if let Some(pubkey) = updater_pubkey() {
        let endpoint_str = updater_endpoint_url(repo_slug);
        if let Ok(endpoint_url) = Url::parse(&endpoint_str) {
            let before_exit_sidecar = sidecar.inner().clone();
            if let Ok(builder) = app
                .updater_builder()
                .pubkey(pubkey)
                .on_before_exit(move || {
                    terminate_sidecar_sync(&before_exit_sidecar);
                })
                .endpoints(vec![endpoint_url])
            {
                if let Ok(updater) = builder.build() {
                    match updater.check().await {
                        Ok(Some(update)) => {
                            let latest = update.version.clone();
                            let notes = update.body.clone().unwrap_or_default();
                            let published = update.date.map(|d| d.to_string());
                            let tag_url = release_tag_url(repo_slug, &latest);
                            let mut guard = pending.0.lock().await;
                            *guard = Some(update);
                            return Ok(UpdateCheckResponse {
                                status: "update_available".into(),
                                current_version: current.into(),
                                latest_version: Some(latest),
                                update_available: true,
                                can_auto_install: true,
                                repo_slug: repo_slug.into(),
                                release_url: tag_url,
                                release_notes: truncate_chars(notes.trim(), 4000),
                                published_at: published,
                                error: None,
                            });
                        }
                        Ok(None) => {
                            let mut guard = pending.0.lock().await;
                            *guard = None;
                            return Ok(UpdateCheckResponse {
                                status: "up_to_date".into(),
                                current_version: current.into(),
                                latest_version: Some(current.into()),
                                update_available: false,
                                can_auto_install: false,
                                repo_slug: repo_slug.into(),
                                release_url: releases_page,
                                release_notes: String::new(),
                                published_at: None,
                                error: None,
                            });
                        }
                        Err(err) => {
                            eprintln!(
                                "[openreview-tracker] signed updater check failed, falling back to GitHub Releases API: {}",
                                err
                            );
                        }
                    }
                }
            }
        }
    }

    Ok(check_github_release_fallback(client.inner(), current, repo_slug).await)
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[serde(rename_all = "camelCase")]
struct UpdateProgressEvent {
    phase: String,
    downloaded: u64,
    total: Option<u64>,
    percent: Option<u8>,
}

fn compute_download_percent(downloaded: u64, total: Option<u64>) -> Option<u8> {
    let total = total.filter(|&t| t > 0)?;
    let pct = ((downloaded as u128).saturating_mul(100)) / (total as u128);
    Some(pct.min(100) as u8)
}

struct UpdateProgressTracker {
    downloaded: u64,
    total: Option<u64>,
    last_percent: Option<u8>,
    last_emit_at: Option<Instant>,
    emitted_any_chunk: bool,
    min_emit_interval: Duration,
}

impl UpdateProgressTracker {
    fn new(min_emit_interval: Duration) -> Self {
        Self {
            downloaded: 0,
            total: None,
            last_percent: None,
            last_emit_at: None,
            emitted_any_chunk: false,
            min_emit_interval,
        }
    }

    fn connecting_event() -> UpdateProgressEvent {
        UpdateProgressEvent {
            phase: "connecting".into(),
            downloaded: 0,
            total: None,
            percent: None,
        }
    }

    fn record_chunk(
        &mut self,
        chunk_len: usize,
        content_len: Option<u64>,
        now: Instant,
    ) -> Option<UpdateProgressEvent> {
        self.downloaded = self.downloaded.saturating_add(chunk_len as u64);
        if let Some(len) = content_len.filter(|&v| v > 0) {
            self.total = Some(len);
        }
        let percent = compute_download_percent(self.downloaded, self.total);
        let reached_end = self.total.is_some_and(|t| self.downloaded >= t);
        let percent_changed = percent != self.last_percent;
        let interval_elapsed = self
            .last_emit_at
            .map_or(true, |prev| now.duration_since(prev) >= self.min_emit_interval);

        if !self.emitted_any_chunk || percent_changed || interval_elapsed || reached_end {
            self.emitted_any_chunk = true;
            self.last_percent = percent;
            self.last_emit_at = Some(now);
            Some(UpdateProgressEvent {
                phase: "downloading".into(),
                downloaded: self.downloaded,
                total: self.total,
                percent,
            })
        } else {
            None
        }
    }

    fn finish_event(&self) -> UpdateProgressEvent {
        let total = self
            .total
            .or_else(|| (self.downloaded > 0).then_some(self.downloaded));
        UpdateProgressEvent {
            phase: "installing".into(),
            downloaded: self.downloaded,
            total,
            percent: Some(100),
        }
    }
}

fn dispatch_update_progress(
    app: &AppHandle,
    channel: &Channel<UpdateProgressEvent>,
    event: &UpdateProgressEvent,
) {
    let _ = channel.send(event.clone());
    let _ = app.emit("updater-progress", event);
}

#[tauri::command]
async fn install_update(
    app: AppHandle,
    shared: tauri::State<'_, Arc<Mutex<DesktopState>>>,
    handles: tauri::State<'_, TrayHandles>,
    http_client: tauri::State<'_, reqwest::Client>,
    sidecar: tauri::State<'_, SidecarManager>,
    pending: tauri::State<'_, PendingUpdateState>,
    on_event: Channel<UpdateProgressEvent>,
) -> Result<(), String> {
    // Emit connecting immediately so the UI shows feedback during manifest refresh & 302 redirects.
    dispatch_update_progress(&app, &on_event, &UpdateProgressTracker::connecting_event());

    let mut update_opt = {
        let mut guard = pending.0.lock().await;
        guard.take()
    };

    // If the UI triggered install from a cached update result (e.g. after reload or retry),
    // automatically refresh the signed Update handle instead of failing immediately.
    if update_opt.is_none() {
        if let Some(pubkey) = updater_pubkey() {
            let endpoint_str = updater_endpoint_url(github_repo_slug());
            let endpoint_url = Url::parse(&endpoint_str)
                .map_err(|e| format!("Invalid updater endpoint URL: {}", e))?;
            let before_exit_sidecar = sidecar.inner().clone();
            let updater = app
                .updater_builder()
                .pubkey(pubkey)
                .on_before_exit(move || {
                    terminate_sidecar_sync(&before_exit_sidecar);
                })
                .endpoints(vec![endpoint_url])
                .map_err(|e| format!("Failed to configure updater: {}", e))?
                .build()
                .map_err(|e| format!("Failed to initialize updater: {}", e))?;
            update_opt = updater
                .check()
                .await
                .map_err(|e| format!("Failed to fetch signed update manifest: {}", e))?;
        }
    }

    let Some(update) = update_opt else {
        return Err("No pending signed update available to install.".into());
    };

    let progress_app = app.clone();
    let finish_app = app.clone();
    let progress_channel = on_event.clone();
    let finish_channel = on_event;
    let tracker = Arc::new(Mutex::new(UpdateProgressTracker::new(
        Duration::from_millis(80),
    )));
    let tracker_cb = Arc::clone(&tracker);
    let tracker_fin = Arc::clone(&tracker);

    // Two-step update: download & verify signature first while the app is healthy, then terminate
    // the entire sidecar process tree BEFORE invoking update.install() (which calls process::exit(0)
    // immediately on Windows after launching the installer).
    let bytes = update
        .download(
            move |chunk_len, content_len| {
                let maybe_ev = tracker_cb
                    .lock()
                    .ok()
                    .and_then(|mut t| t.record_chunk(chunk_len, content_len, Instant::now()));
                if let Some(ev) = maybe_ev {
                    dispatch_update_progress(&progress_app, &progress_channel, &ev);
                }
            },
            move || {
                let ev = tracker_fin
                    .lock()
                    .map(|t| t.finish_event())
                    .unwrap_or(UpdateProgressEvent {
                        phase: "installing".into(),
                        downloaded: 0,
                        total: None,
                        percent: Some(100),
                    });
                dispatch_update_progress(&finish_app, &finish_channel, &ev);
            },
        )
        .await
        .map_err(|e| format!("Failed to download update: {}", e))?;

    let recover_app = app.clone();
    let recover_shared = Arc::clone(shared.inner());
    let recover_sidecar = sidecar.inner().clone();
    let recover_handles = handles.inner().clone();
    let recover_client = http_client.inner().clone();

    install_with_sidecar_recovery(
        sidecar.inner(),
        move || {
            update
                .install(bytes)
                .map_err(|e| format!("Failed to install update: {}", e))
        },
        move || {
            restart_sidecar_and_wait(
                recover_app,
                recover_shared,
                recover_sidecar,
                recover_handles,
                recover_client,
            )
        },
    )
    .await?;

    app.restart();
}

#[tauri::command]
fn send_desktop_notification(app: AppHandle, title: String, body: String) -> Result<(), String> {
    let clean_title = title.trim();
    let clean_body = body.trim();
    if clean_title.is_empty() && clean_body.is_empty() {
        return Err("Notification title and body cannot both be empty.".into());
    }
    let final_title = if clean_title.is_empty() {
        "OpenReview Tracker".to_string()
    } else {
        truncate_chars(clean_title, 120)
    };
    let final_body = truncate_chars(clean_body, 240);
    app.notification()
        .builder()
        .title(final_title)
        .body(final_body)
        .show()
        .map_err(|e| format!("Failed to display desktop notification: {}", e))?;
    Ok(())
}

#[tauri::command]
fn open_external_url(url: String) -> Result<(), String> {
    let trimmed = url.trim();
    if !(trimmed.starts_with("https://") || trimmed.starts_with("http://")) {
        return Err("Only http/https URLs are supported.".into());
    }
    #[cfg(target_os = "macos")]
    {
        std::process::Command::new("open")
            .arg(trimmed)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(target_os = "windows")]
    {
        use std::os::windows::process::CommandExt;
        const CREATE_NO_WINDOW: u32 = 0x0800_0000;
        std::process::Command::new("cmd")
            .args(["/C", "start", "", trimmed])
            .creation_flags(CREATE_NO_WINDOW)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    #[cfg(all(unix, not(target_os = "macos")))]
    {
        std::process::Command::new("xdg-open")
            .arg(trimmed)
            .spawn()
            .map_err(|e| e.to_string())?;
    }
    Ok(())
}

fn app_context() -> tauri::Context<Wry> {
    tauri::generate_context!()
}

#[cfg_attr(mobile, tauri::mobile_entry_point)]
pub fn run() {
    let initial_locale = detect_system_locale();
    let token = generate_desktop_token();
    let shared = Arc::new(Mutex::new(DesktopState::new(token.clone(), initial_locale)));
    let http_client = reqwest::Client::builder()
        .timeout(Duration::from_secs(8))
        .build()
        .expect("failed to build HTTP client");

    let shared_setup = Arc::clone(&shared);
    let sidecar_manager = SidecarManager::new();
    let sidecar_setup = sidecar_manager.clone();
    let sidecar_exit = sidecar_manager.clone();
    let client_setup = http_client.clone();

    #[cfg(desktop)]
    let mut builder = tauri::Builder::default().plugin(tauri_plugin_single_instance::init(
        |app, _args, _cwd| {
            // Dispatch window & tray actions onto the UI main thread to prevent cross-thread deadlocks.
            let app_handle = app.clone();
            let _ = app.run_on_main_thread(move || {
                if let (Some(handles), Some(state)) = (
                    app_handle.try_state::<TrayHandles>(),
                    app_handle.try_state::<Arc<Mutex<DesktopState>>>(),
                ) {
                    show_main_window(&app_handle, &state, &handles, None);
                } else if let Some(window) = app_handle.get_webview_window(MAIN_LABEL) {
                    let _ = window.unminimize();
                    let _ = window.show();
                    let _ = window.set_focus();
                }
            });
        },
    ));
    #[cfg(not(desktop))]
    let mut builder = tauri::Builder::default();

    builder = builder
        .plugin(tauri_plugin_notification::init())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            None,
        ));

    // Only register tauri-plugin-updater when a signing public key is compiled in;
    // unsigned open-source builds fall back cleanly to GitHub Releases API checks.
    if let Some(pubkey) = updater_pubkey() {
        builder = builder.plugin(
            tauri_plugin_updater::Builder::new()
                .pubkey(pubkey)
                .build(),
        );
    }

    let app = builder
        .manage(http_client)
        .manage(sidecar_manager)
        .manage(PendingUpdateState(AsyncMutex::new(None)))
        .invoke_handler(tauri::generate_handler![
            open_main_window,
            hide_tray_popover,
            quit_app,
            get_desktop_info,
            set_autostart,
            check_for_updates,
            install_update,
            open_external_url,
            set_app_language,
            send_desktop_notification,
        ])
        .setup(move |app| {
            let app_handle = app.handle().clone();

            // Resolve OS app data directory early so persisted UI language initializes the native tray menu immediately.
            let data_dir = app
                .path()
                .app_data_dir()
                .unwrap_or_else(|_| std::env::temp_dir().join("OpenReviewTracker"));
            let _ = std::fs::create_dir_all(&data_dir);
            let data_dir_str = data_dir.to_string_lossy().to_string();

            let resolved_locale = load_persisted_locale(&data_dir).unwrap_or(initial_locale);
            let autostart_now = app.autolaunch().is_enabled().unwrap_or(false);
            let labels = labels_for(resolved_locale);
            if let Ok(mut guard) = shared_setup.lock() {
                guard.data_dir = Some(data_dir.clone());
                guard.autostart_enabled = autostart_now;
                guard.set_locale(resolved_locale);
            }

            // Compact native right-click context menu (left click opens our custom React Popover!).
            let open_item = MenuItem::with_id(app, MENU_OPEN_ID, labels.open, true, None::<&str>)?;
            let sync_item = MenuItem::with_id(app, MENU_SYNC_ID, labels.sync_now, false, None::<&str>)?;
            let toggle_item =
                MenuItem::with_id(app, MENU_TOGGLE_ID, labels.resume_monitoring, false, None::<&str>)?;
            let autostart_item = CheckMenuItem::with_id(
                app,
                MENU_AUTOSTART_ID,
                labels.launch_at_login,
                true,
                autostart_now,
                None::<&str>,
            )?;
            let update_item =
                MenuItem::with_id(app, MENU_UPDATE_ID, labels.check_updates, true, None::<&str>)?;
            let sep1 = PredefinedMenuItem::separator(app)?;
            let sep2 = PredefinedMenuItem::separator(app)?;
            let quit_item = MenuItem::with_id(app, MENU_QUIT_ID, labels.quit, true, None::<&str>)?;

            let menu = Menu::with_items(
                app,
                &[
                    &open_item,
                    &sync_item,
                    &toggle_item,
                    &sep1,
                    &autostart_item,
                    &update_item,
                    &sep2,
                    &quit_item,
                ],
            )?;

            let tray_icon = load_tray_icon()?;
            #[cfg(target_os = "macos")]
            let tray_builder = TrayIconBuilder::with_id(TRAY_ID)
                .icon_templated(tray_icon)
                .tooltip("OpenReview Tracker")
                .menu(&menu)
                .show_menu_on_left_click(false);

            #[cfg(not(target_os = "macos"))]
            let tray_builder = TrayIconBuilder::with_id(TRAY_ID)
                .icon(tray_icon)
                .tooltip("OpenReview Tracker")
                .menu(&menu)
                .show_menu_on_left_click(false);

            let tray = tray_builder.build(app)?;
            let handles = TrayHandles {
                app: app.handle().clone(),
                open_item,
                sync_item,
                toggle_item,
                autostart_item,
                update_item,
                quit_item,
                tray: tray.clone(),
                apply_gate: TrayMainThreadGate::default(),
            };
            let init_snap = shared_setup.lock().ok().map(|mut guard| guard.tray_snapshot());
            if let Some(snap) = init_snap {
                handles.apply_snapshot(&snap);
            }

            app.manage(handles.clone());
            app.manage(Arc::clone(&shared_setup));

            // Wire right-click menu actions.
            let menu_shared = Arc::clone(&shared_setup);
            let menu_sidecar = sidecar_setup.clone();
            let menu_handles = handles.clone();
            let menu_client = client_setup.clone();
            app.on_menu_event(move |app, event| match event.id().as_ref() {
                MENU_OPEN_ID => {
                    show_main_window(app, &menu_shared, &menu_handles, None);
                }
                MENU_SYNC_ID => {
                    let c = menu_client.clone();
                    let s = Arc::clone(&menu_shared);
                    let sc = menu_sidecar.clone();
                    tauri::async_runtime::spawn(async move {
                        post_sidecar_action(&c, &s, "/api/check-now").await;
                        sc.notify_poll_now();
                    });
                }
                MENU_TOGGLE_ID => {
                    let c = menu_client.clone();
                    let s = Arc::clone(&menu_shared);
                    let sc = menu_sidecar.clone();
                    tauri::async_runtime::spawn(async move {
                        post_sidecar_action(&c, &s, "/api/toggle").await;
                        sc.notify_poll_now();
                    });
                }
                MENU_AUTOSTART_ID => {
                    let currently = app.autolaunch().is_enabled().unwrap_or(false);
                    let target = !currently;
                    let _ = if target {
                        app.autolaunch().enable()
                    } else {
                        app.autolaunch().disable()
                    };
                    let actual = app.autolaunch().is_enabled().unwrap_or(target);
                    let tray_snap = menu_shared.lock().ok().map(|mut guard| {
                        guard.autostart_enabled = actual;
                        guard.tray_snapshot()
                    });
                    if let Some(snap) = tray_snap {
                        menu_handles.apply_snapshot(&snap);
                    }
                }
                MENU_UPDATE_ID => {
                    show_main_window(
                        app,
                        &menu_shared,
                        &menu_handles,
                        Some("/settings?tab=runtime".to_string()),
                    );
                }
                MENU_QUIT_ID => {
                    let app_clone = app.clone();
                    let sidecar_clone = menu_sidecar.clone();
                    tauri::async_runtime::spawn(async move {
                        kill_sidecar_async(&sidecar_clone).await;
                        app_clone.exit(0);
                    });
                }
                _ => {}
            });

            // Left-click tray icon toggles the rich status Popover positioned below/above the icon.
            let click_shared = Arc::clone(&shared_setup);
            tray.on_tray_icon_event(move |tray_icon, event| {
                if let TrayIconEvent::Click {
                    button: MouseButton::Left,
                    button_state: MouseButtonState::Up,
                    rect,
                    ..
                } = event
                {
                    toggle_tray_popover(tray_icon.app_handle(), &click_shared, rect);
                }
            });

            // Auto-hide tray popover whenever it loses focus (native macOS Menu Bar behavior).
            if let Some(popover) = app.get_webview_window(POPOVER_LABEL) {
                let pop_app = app_handle.clone();
                let pop_shared = Arc::clone(&shared_setup);
                popover.on_window_event(move |event| match event {
                    WindowEvent::Focused(false) => {
                        if let Ok(mut guard) = pop_shared.lock() {
                            guard.last_popover_blur = Some(Instant::now());
                        }
                        if let Some(win) = pop_app.get_webview_window(POPOVER_LABEL) {
                            let _ = win.hide();
                        }
                    }
                    WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        if let Some(win) = pop_app.get_webview_window(POPOVER_LABEL) {
                            let _ = win.hide();
                        }
                    }
                    _ => {}
                });
            }

            // Intercept main window close button: hide to Menu Bar / System Tray instead of quitting.
            if let Some(main_window) = app.get_webview_window(MAIN_LABEL) {
                let win_app = app_handle.clone();
                let focus_shared = Arc::clone(&shared_setup);
                let focus_handles = handles.clone();
                main_window.on_window_event(move |event| match event {
                    WindowEvent::CloseRequested { api, .. } => {
                        api.prevent_close();
                        hide_to_tray(&win_app);
                    }
                    WindowEvent::Focused(true) => {
                        let tray_snap = focus_shared.lock().ok().and_then(|mut guard| {
                            if guard.unread_count > 0 {
                                guard.unread_count = 0;
                                Some(guard.tray_snapshot())
                            } else {
                                None
                            }
                        });
                        if let Some(snap) = tray_snap {
                            focus_handles.apply_snapshot(&snap);
                        }
                    }
                    _ => {}
                });
            }

            // Resolve and launch the zero-extraction --onedir Python sidecar executable
            // inside Tauri's Tokio async runtime (AppKit's setup callback has no Tokio reactor).
            let sidecar_exe = resolve_sidecar_executable(&app_handle)
                .map_err(|e| std::io::Error::new(std::io::ErrorKind::NotFound, e))?;

            sidecar_setup.set_launch_config(SidecarLaunchConfig {
                sidecar_exe: sidecar_exe.clone(),
                data_dir_str: data_dir_str.clone(),
                token: token.clone(),
            });

            let ready_app = app_handle.clone();
            let ready_shared = Arc::clone(&shared_setup);
            let ready_sidecar = sidecar_setup;
            let ready_handles = handles.clone();
            let ready_client = client_setup.clone();
            let ready_token = token.clone();

            tauri::async_runtime::spawn(run_sidecar_lifecycle(
                sidecar_exe,
                data_dir_str,
                ready_app,
                ready_shared,
                ready_sidecar,
                ready_handles,
                ready_client,
                ready_token,
                None,
            ));

            Ok(())
        })
        .build(app_context())
        .expect("error while building OpenReview Tracker desktop app");

    app.run(move |app_handle, event| match event {
        RunEvent::Exit => {
            terminate_sidecar_sync(&sidecar_exit);
        }
        #[cfg(target_os = "macos")]
        RunEvent::Reopen {
            has_visible_windows,
            ..
        } => {
            if !has_visible_windows {
                if let (Some(handles), Some(state)) = (
                    app_handle.try_state::<TrayHandles>(),
                    app_handle.try_state::<Arc<Mutex<DesktopState>>>(),
                ) {
                    show_main_window(app_handle, &state, &handles, None);
                }
            }
        }
        _ => {
            let _ = app_handle;
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generates_64_char_hex_token() {
        let t1 = generate_desktop_token();
        let t2 = generate_desktop_token();
        assert_eq!(t1.len(), 64);
        assert!(t1.chars().all(|c| c.is_ascii_hexdigit()));
        assert_ne!(t1, t2);
    }

    #[test]
    fn normalizes_six_locales_and_strictly_falls_back_to_english() {
        let supported = [
            ("zh-CN", AppLocale::ZhCn),
            ("zh_CN.UTF-8", AppLocale::ZhCn),
            ("zh-SG", AppLocale::ZhCn),
            ("zh-Hans-CN", AppLocale::ZhCn),
            ("zh", AppLocale::ZhCn),
            ("zh-TW", AppLocale::ZhTw),
            ("zh_TW.UTF-8", AppLocale::ZhTw),
            ("zh-HK", AppLocale::ZhTw),
            ("zh-MO", AppLocale::ZhTw),
            ("zh-Hant", AppLocale::ZhTw),
            ("en", AppLocale::En),
            ("en-US", AppLocale::En),
            ("en_GB.UTF-8", AppLocale::En),
            ("ja", AppLocale::Ja),
            ("ja-JP", AppLocale::Ja),
            ("ja_JP.UTF-8", AppLocale::Ja),
            ("ko", AppLocale::Ko),
            ("ko-KR", AppLocale::Ko),
            ("de", AppLocale::De),
            ("de-DE", AppLocale::De),
            ("de_DE.UTF-8@euro", AppLocale::De),
        ];
        for (raw, expected) in supported {
            assert_eq!(normalize_locale(raw), expected, "input={}", raw);
            assert_eq!(match_supported_locale(raw), Some(expected), "input={}", raw);
        }

        for unsupported in [
            "fr",
            "fr-FR",
            "es",
            "es-MX",
            "pt-BR",
            "ru_RU.UTF-8",
            "it-IT",
            "ar-SA",
            "C",
            "POSIX",
            "",
            "unknown-XX",
        ] {
            assert_eq!(match_supported_locale(unsupported), None, "input={}", unsupported);
            assert_eq!(normalize_locale(unsupported), AppLocale::En, "input={}", unsupported);
        }

        assert_eq!(detect_locale_from_candidates(["fr-FR", "es-ES"]), AppLocale::En);
        assert_eq!(detect_locale_from_candidates(["zh-HK", "en-US"]), AppLocale::ZhTw);
        assert_eq!(detect_locale_from_candidates(["fr-FR", "de-AT"]), AppLocale::De);
    }

    #[test]
    fn persists_and_migrates_desktop_locale_file() {
        let dir = std::env::temp_dir().join(format!(
            "openreview-tracker-lang-test-{}",
            generate_desktop_token()
        ));
        save_persisted_locale(&dir, AppLocale::Ja);
        assert_eq!(load_persisted_locale(&dir), Some(AppLocale::Ja));

        // Legacy "zh" maps transparently to ZhCn
        std::fs::write(dir.join(LANGUAGE_FILE_NAME), "zh").unwrap();
        assert_eq!(load_persisted_locale(&dir), Some(AppLocale::ZhCn));

        // Unsupported file content returns None so startup falls back safely
        std::fs::write(dir.join(LANGUAGE_FILE_NAME), "fr-FR").unwrap();
        assert_eq!(load_persisted_locale(&dir), None);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn formats_singular_and_plural_status_labels() {
        let mut st = DesktopState::new("tok".into(), AppLocale::En);
        assert_eq!(st.status_summary(), "Starting local monitor…");
        st.base_url = Some("http://127.0.0.1:8766".into());
        assert_eq!(st.status_summary(), "Idle · No active papers");

        st.active_count = 1;
        st.enabled = false;
        assert_eq!(st.status_summary(), "Paused · 1 paper");
        assert_eq!(st.toggle_menu_label(), "Resume Monitoring");

        st.enabled = true;
        st.running = true;
        assert_eq!(st.status_summary(), "Monitoring 1 paper · OK");
        assert_eq!(st.toggle_menu_label(), "Pause Monitoring");

        st.error_count = 1;
        assert_eq!(st.status_summary(), "Monitoring 1 paper · 1 error");

        st.active_count = 3;
        st.error_count = 2;
        assert_eq!(st.status_summary(), "Monitoring 3 papers · 2 errors");

        st.unread_count = 2;
        assert_eq!(st.open_menu_label(), "Open OpenReview Tracker (2 new)");
        assert!(st.tooltip_text().contains("(2 unread)"));
    }

    #[test]
    fn renders_tray_menu_and_status_across_all_six_locales() {
        let expectations = [
            (AppLocale::ZhCn, "打开 OpenReview Tracker", "暂停监控", "监控中 2 篇 · 正常", "条未读"),
            (AppLocale::ZhTw, "開啟 OpenReview Tracker", "暫停監控", "監控中 2 篇 · 正常", "則未讀"),
            (AppLocale::En, "Open OpenReview Tracker", "Pause Monitoring", "Monitoring 2 papers · OK", "unread"),
            (AppLocale::Ja, "OpenReview Tracker を開く", "監視を一時停止", "監視中 2 件 · 正常", "未読"),
            (AppLocale::Ko, "OpenReview Tracker 열기", "모니터링 일시 중지", "모니터링 2편 · 정상", "읽지 않음"),
            (AppLocale::De, "OpenReview Tracker öffnen", "Überwachung pausieren", "Aktiv 2 Beiträge · OK", "ungelesen"),
        ];
        for (locale, open_prefix, pause_label, summary, unread_marker) in expectations {
            let mut st = DesktopState::new("tok".into(), locale);
            st.base_url = Some("http://127.0.0.1:8766".into());
            st.active_count = 2;
            st.enabled = true;
            st.running = true;
            st.unread_count = 3;

            assert!(st.open_menu_label().starts_with(open_prefix), "{:?}", locale);
            assert_eq!(st.toggle_menu_label(), pause_label, "{:?}", locale);
            assert_eq!(st.status_summary(), summary, "{:?}", locale);
            assert!(st.tooltip_text().contains(unread_marker), "{:?}", locale);
            assert!(!st.labels.sync_now.is_empty());
            assert!(!st.labels.launch_at_login.is_empty());
            assert!(!st.labels.check_updates.is_empty());
            assert!(!st.labels.quit.is_empty());
        }
    }

    #[test]
    fn resolves_default_github_repo_and_updater_endpoint() {
        assert_eq!(DEFAULT_GITHUB_REPO, "yudaleng/openreview-tracker");
        assert_eq!(
            updater_endpoint_url(DEFAULT_GITHUB_REPO),
            "https://github.com/yudaleng/openreview-tracker/releases/latest/download/latest.json"
        );
        assert_eq!(
            release_tag_url(DEFAULT_GITHUB_REPO, "0.1.2"),
            "https://github.com/yudaleng/openreview-tracker/releases/tag/v0.1.2"
        );
        assert_eq!(
            release_tag_url(DEFAULT_GITHUB_REPO, "v0.1.2"),
            "https://github.com/yudaleng/openreview-tracker/releases/tag/v0.1.2"
        );
    }

    #[test]
    fn computes_clamped_popover_position_for_macos_and_windows() {
        // macOS top bar near right edge -> clamped inside monitor right margin.
        let (x, y) = compute_popover_position(
            1420.0, 0.0, 28.0, 24.0, 368.0, 476.0, 0.0, 0.0, 1440.0, 900.0, 8.0,
        );
        assert_eq!(x, 1064); // 1440 - 368 - 8
        assert_eq!(y, 30); // 0 + 24 + 6

        // macOS top bar centered -> centered directly under tray icon.
        let (cx, cy) = compute_popover_position(
            700.0, 0.0, 28.0, 24.0, 368.0, 476.0, 0.0, 0.0, 1440.0, 900.0, 8.0,
        );
        assert_eq!(cx, 530); // 714 - 184
        assert_eq!(cy, 30);

        // Windows bottom taskbar -> opens upward above tray icon.
        let (wx, wy) = compute_popover_position(
            1800.0, 1040.0, 32.0, 40.0, 368.0, 476.0, 0.0, 0.0, 1920.0, 1080.0, 8.0,
        );
        assert_eq!(wx, 1544);
        assert_eq!(wy, 558); // 1040 - 476 - 6
    }

    #[test]
    fn compares_semver_versions_correctly() {
        assert!(is_newer_version("v0.2.0", "0.1.0"));
        assert!(is_newer_version("0.1.1", "0.1.0"));
        assert!(!is_newer_version("0.1.0", "0.1.0"));
        assert!(!is_newer_version("0.0.9", "0.1.0"));
        assert!(is_newer_version("0.1.0", "0.1.0-beta.1"));
        assert!(!is_newer_version("0.1.0-beta.1", "0.1.0"));
    }

    #[test]
    fn sanitizes_navigation_routes() {
        assert_eq!(sanitize_route(Some("/papers/abc".into())), Some("/papers/abc".into()));
        assert_eq!(sanitize_route(Some("/settings?tab=runtime".into())), Some("/settings?tab=runtime".into()));
        assert_eq!(sanitize_route(Some("//evil.example".into())), None);
        assert_eq!(sanitize_route(Some("https://evil.example".into())), None);
    }

    #[test]
    fn truncates_unicode_safely() {
        assert_eq!(truncate_chars("审稿人更新了评分", 4), "审稿人更…");
        assert_eq!(truncate_chars("short", 10), "short");
    }

    #[test]
    fn tauri_conf_has_valid_updater_plugin_config_and_macos_window_settings() {
        let raw = include_str!("../tauri.conf.json");
        let parsed: serde_json::Value =
            serde_json::from_str(raw).expect("tauri.conf.json must be valid JSON");

        // Regression test for v0.1.0 macOS/Windows launch panic:
        // tauri-plugin-updater requires `plugins.updater` to deserialize into `Config`.
        let updater_val = parsed
            .get("plugins")
            .and_then(|p| p.get("updater"))
            .expect("tauri.conf.json must define plugins.updater");
        let updater_cfg: tauri_plugin_updater::Config = serde_json::from_value(updater_val.clone())
            .expect("plugins.updater must deserialize into tauri_plugin_updater::Config");
        assert!(
            !updater_cfg.endpoints.is_empty(),
            "plugins.updater.endpoints should contain release manifest URL"
        );
        assert!(
            updater_cfg
                .endpoints
                .iter()
                .all(|url| url.scheme() == "https"),
            "all updater endpoints must use https"
        );

        // Transparent tray popover on macOS requires macOSPrivateApi=true.
        let app_cfg = parsed.get("app").expect("tauri.conf.json must define app");
        let has_transparent = app_cfg
            .get("windows")
            .and_then(|w| w.as_array())
            .map(|arr| {
                arr.iter()
                    .any(|win| win.get("transparent").and_then(|v| v.as_bool()) == Some(true))
            })
            .unwrap_or(false);
        if has_transparent {
            assert_eq!(
                app_cfg.get("macOSPrivateApi").and_then(|v| v.as_bool()),
                Some(true),
                "transparent windows require app.macOSPrivateApi = true"
            );
        }
    }

    #[test]
    fn embedded_tray_icon_decodes_cleanly() {
        let img = load_tray_icon().expect("embedded tray icon PNG must decode");
        assert!(img.width() > 0);
        assert!(img.height() > 0);
    }

    #[test]
    fn build_sidecar_command_is_safe_outside_tokio_runtime() {
        // Regression test for v0.1.0 launch crash #2:
        // Constructing the Command outside a Tokio runtime must succeed, while spawning
        // happens inside `async fn run_sidecar_lifecycle` on Tauri's Tokio runtime.
        let exe = PathBuf::from("/tmp/openreview-tracker-server");
        let cmd = build_sidecar_command(&exe, "/tmp/orm-data", "secret-token");
        let std_cmd = cmd.as_std();
        assert_eq!(std_cmd.get_program(), exe.as_os_str());
        let args: Vec<_> = std_cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        assert!(args.contains(&"--desktop-mode".to_string()));
        assert!(args.contains(&"--data-dir".to_string()));
        assert!(args.contains(&"/tmp/orm-data".to_string()));
    }

    #[test]
    fn acl_allows_all_desktop_commands_on_loopback_and_denies_external_origins() {
        use tauri::ipc::Origin;

        let mut context = app_context();
        let authority = context.runtime_authority_mut();

        let app_commands = [
            "open_main_window",
            "hide_tray_popover",
            "quit_app",
            "get_desktop_info",
            "set_autostart",
            "check_for_updates",
            "install_update",
            "open_external_url",
            "set_app_language",
            "send_desktop_notification",
        ];
        let plugin_commands = [
            "plugin:event|listen",
            "plugin:event|unlisten",
            "plugin:event|emit",
            "plugin:event|emit_to",
            "plugin:window|show",
            "plugin:window|hide",
            "plugin:window|unminimize",
            "plugin:window|set_focus",
            "plugin:autostart|enable",
            "plugin:autostart|disable",
            "plugin:autostart|is_enabled",
            "plugin:notification|notify",
            "plugin:updater|check",
        ];

        let allowed_origins = [
            Origin::Local,
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/?desktop_token=abc").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/tray").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/tray?desktop_token=abc").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/papers/abc123").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1:18432/settings?tab=runtime").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://localhost:18432/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://localhost:18432/tray").unwrap(),
            },
        ];

        for window_label in [MAIN_LABEL, POPOVER_LABEL] {
            for origin in &allowed_origins {
                for cmd in app_commands.iter().chain(plugin_commands.iter()) {
                    assert!(
                        authority
                            .resolve_access(cmd, window_label, window_label, origin)
                            .is_some(),
                        "expected ACL to allow '{}' on window '{}' from origin '{}'",
                        cmd,
                        window_label,
                        origin
                    );
                }
            }
        }

        // Security boundary: external origins and untrusted windows must NEVER be allowed.
        let denied_origins = [
            Origin::Remote {
                url: Url::parse("https://evil.example.com/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("https://127.0.0.1:18432/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1.evil.example.com/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://evil.example.com/127.0.0.1:18432/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://127.0.0.1@evil.example.com/").unwrap(),
            },
            Origin::Remote {
                url: Url::parse("http://192.168.1.10:18432/").unwrap(),
            },
        ];

        for window_label in [MAIN_LABEL, POPOVER_LABEL] {
            for origin in &denied_origins {
                for cmd in app_commands.iter().chain(plugin_commands.iter()) {
                    assert!(
                        authority
                            .resolve_access(cmd, window_label, window_label, origin)
                            .is_none(),
                        "expected ACL to DENY '{}' on window '{}' from untrusted origin '{}'",
                        cmd,
                        window_label,
                        origin
                    );
                }
            }
        }

        let loopback = Origin::Remote {
            url: Url::parse("http://127.0.0.1:18432/").unwrap(),
        };
        for cmd in &app_commands {
            assert!(
                authority
                    .resolve_access(cmd, "untrusted-window", "untrusted-window", &loopback)
                    .is_none(),
                "expected ACL to DENY '{}' on unknown window label",
                cmd
            );
        }
    }

    #[test]
    fn computes_download_percent_and_clamps_boundaries() {
        assert_eq!(compute_download_percent(0, None), None);
        assert_eq!(compute_download_percent(1024, None), None);
        assert_eq!(compute_download_percent(1024, Some(0)), None);
        assert_eq!(compute_download_percent(0, Some(1000)), Some(0));
        assert_eq!(compute_download_percent(500, Some(1000)), Some(50));
        assert_eq!(compute_download_percent(1000, Some(1000)), Some(100));
        assert_eq!(compute_download_percent(1500, Some(1000)), Some(100));
        // Multi-gigabyte overflow safety
        let two_gb = 2_000_000_000u64;
        let four_gb = 4_000_000_000u64;
        assert_eq!(compute_download_percent(two_gb, Some(four_gb)), Some(50));
    }

    #[test]
    fn tracks_cumulative_progress_with_known_and_unknown_content_length() {
        let t0 = Instant::now();
        let connecting = UpdateProgressTracker::connecting_event();
        assert_eq!(connecting.phase, "connecting");
        assert_eq!(connecting.downloaded, 0);
        assert_eq!(connecting.total, None);
        assert_eq!(connecting.percent, None);

        // 1. Known Content-Length: accumulates chunks, throttles sub-1% bursts, emits on percent change & completion
        let mut known = UpdateProgressTracker::new(Duration::from_millis(80));
        let e1 = known
            .record_chunk(100, Some(10_000), t0)
            .expect("first chunk must emit immediately");
        assert_eq!(e1.phase, "downloading");
        assert_eq!(e1.downloaded, 100);
        assert_eq!(e1.total, Some(10_000));
        assert_eq!(e1.percent, Some(1));

        // Tiny burst within 80ms keeping percent at 1% is throttled
        let throttled = known.record_chunk(10, Some(10_000), t0 + Duration::from_millis(10));
        assert!(throttled.is_none());

        // Advancing to 2% emits immediately even within 80ms
        let e2 = known
            .record_chunk(100, Some(10_000), t0 + Duration::from_millis(20))
            .expect("percent change must emit");
        assert_eq!(e2.downloaded, 210);
        assert_eq!(e2.percent, Some(2));

        // If a later chunk omits content_len, previously known total is preserved
        let e3 = known
            .record_chunk(9_790, None, t0 + Duration::from_millis(30))
            .expect("reaching 100% must emit");
        assert_eq!(e3.downloaded, 10_000);
        assert_eq!(e3.total, Some(10_000));
        assert_eq!(e3.percent, Some(100));

        let fin = known.finish_event();
        assert_eq!(fin.phase, "installing");
        assert_eq!(fin.downloaded, 10_000);
        assert_eq!(fin.total, Some(10_000));
        assert_eq!(fin.percent, Some(100));

        // 2. Unknown Content-Length (None): emits cumulative bytes with indeterminate percent=None
        let mut unknown = UpdateProgressTracker::new(Duration::from_millis(80));
        let u1 = unknown
            .record_chunk(512_000, None, t0)
            .expect("first indeterminate chunk must emit");
        assert_eq!(u1.downloaded, 512_000);
        assert_eq!(u1.total, None);
        assert_eq!(u1.percent, None);

        // Within 80ms: throttled
        assert!(unknown.record_chunk(512_000, None, t0 + Duration::from_millis(20)).is_none());

        // After 80ms: emits updated cumulative total (1,536,000 bytes)
        let u2 = unknown
            .record_chunk(512_000, None, t0 + Duration::from_millis(100))
            .expect("elapsed interval must emit updated bytes");
        assert_eq!(u2.downloaded, 1_536_000);
        assert_eq!(u2.total, None);
        assert_eq!(u2.percent, None);

        let ufin = unknown.finish_event();
        assert_eq!(ufin.phase, "installing");
        assert_eq!(ufin.downloaded, 1_536_000);
        assert_eq!(ufin.total, Some(1_536_000));
        assert_eq!(ufin.percent, Some(100));
    }

    #[cfg(unix)]
    #[test]
    fn unix_process_group_termination_cleans_up_child_worker_without_orphans() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");

        rt.block_on(async {
            // 1) Async termination: parent ignores SIGTERM so group escalation to SIGKILL is also exercised,
            //    and child worker sleeps in the same process group.
            let mut cmd = tokio::process::Command::new("/bin/sh");
            cmd.args(["-c", "trap '' TERM; sleep 30 & echo $!; wait"])
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .process_group(0);
            let mut child = cmd.spawn().expect("spawn parent shell in process group");
            let pgid = child.id().expect("parent pid");
            let stdout = child.stdout.take().expect("stdout pipe");
            let mut lines = BufReader::new(stdout).lines();
            let child_pid: libc::pid_t = lines
                .next_line()
                .await
                .expect("read child pid")
                .expect("child pid line")
                .trim()
                .parse()
                .expect("valid child pid");

            // Confirm child worker is alive before termination.
            assert_eq!(unsafe { libc::kill(child_pid, 0) }, 0);

            terminate_unix_process_group_async(&mut child, pgid, Duration::from_millis(200)).await;

            // Give OS a brief beat to finish reaping the SIGKILLed child worker.
            let mut child_dead = false;
            for _ in 0..30 {
                if unsafe { libc::kill(child_pid, 0) } != 0
                    && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
                {
                    child_dead = true;
                    break;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            assert!(
                child_dead,
                "child worker PID {} must not survive process-group termination as an orphan",
                child_pid
            );
            assert!(
                !unix_process_group_alive(pgid),
                "process group {} must be completely gone",
                pgid
            );

            // 2) Sync termination path: parent + child respond cleanly to SIGTERM.
            let mut cmd2 = tokio::process::Command::new("/bin/sh");
            cmd2.args(["-c", "sleep 30 & echo $!; wait"])
                .stdout(Stdio::piped())
                .stderr(Stdio::null())
                .process_group(0);
            let mut child2 = cmd2.spawn().expect("spawn second parent shell");
            let pgid2 = child2.id().expect("second parent pid");
            let stdout2 = child2.stdout.take().expect("stdout2 pipe");
            let mut lines2 = BufReader::new(stdout2).lines();
            let child_pid2: libc::pid_t = lines2
                .next_line()
                .await
                .expect("read child2 pid")
                .expect("child2 pid line")
                .trim()
                .parse()
                .expect("valid child2 pid");

            terminate_unix_process_group_sync(pgid2, Duration::from_millis(800));
            let _ = tokio::time::timeout(Duration::from_secs(2), child2.wait()).await;

            let mut child2_dead = false;
            for _ in 0..30 {
                if unsafe { libc::kill(child_pid2, 0) } != 0
                    && std::io::Error::last_os_error().raw_os_error() == Some(libc::ESRCH)
                {
                    child2_dead = true;
                    break;
                }
                tokio::time::sleep(Duration::from_millis(50)).await;
            }
            assert!(
                child2_dead,
                "child worker PID {} must not survive sync process-group termination",
                child_pid2
            );

            // 3) Defensive PGID <= 1 rejection so kill(-1, ...) can never be issued.
            assert!(!signal_unix_process_group(0, 0));
            assert!(!signal_unix_process_group(1, 0));
            assert!(!unix_process_group_alive(0));
            assert!(!unix_process_group_alive(1));
        });
    }

    #[test]
    fn sidecar_manager_take_is_single_owner_and_idempotent() {
        let mgr = SidecarManager::new();
        assert!(mgr.take().is_none());
        assert!(mgr.claim_polling_loop_start());
        assert!(
            !mgr.claim_polling_loop_start(),
            "polling loop must only be spawned once even after sidecar recovery restarts"
        );
        mgr.publish(ManagedSidecar {
            pid: 4242,
            child: None,
            _stdin_pipe: None,
            #[cfg(windows)]
            job: None,
        });
        assert_eq!(mgr.current_pid(), Some(4242));
        let first = mgr.take();
        assert_eq!(first.as_ref().map(|s| s.pid), Some(4242));
        assert!(mgr.take().is_none());
    }

    #[cfg(unix)]
    #[test]
    fn install_failure_triggers_sidecar_recovery_and_restores_live_process() {
        let rt = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("tokio runtime");

        rt.block_on(async {
            let mgr = SidecarManager::new();

            let mut old_cmd = tokio::process::Command::new("/bin/sh");
            old_cmd
                .args(["-c", "sleep 30"])
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .process_group(0);
            let mut old_child = old_cmd.spawn().expect("spawn initial sidecar");
            let old_pid = old_child.id().expect("initial sidecar pid");
            let old_stdin = old_child.stdin.take();
            mgr.publish(ManagedSidecar {
                pid: old_pid,
                child: Some(old_child),
                _stdin_pipe: old_stdin,
            });
            assert_eq!(unsafe { libc::kill(old_pid as libc::pid_t, 0) }, 0);

            let install_saw_stopped_sidecar = Arc::new(AtomicBool::new(false));
            let install_check = Arc::clone(&install_saw_stopped_sidecar);
            let mgr_for_install = mgr.clone();
            let mgr_for_recover = mgr.clone();

            let res = install_with_sidecar_recovery(
                &mgr,
                move || {
                    // Verify old sidecar was stopped & removed BEFORE update.install() ran.
                    let old_gone = mgr_for_install.current_pid().is_none()
                        && !unix_process_group_alive(old_pid);
                    install_check.store(old_gone, Ordering::SeqCst);
                    Err("Failed to install update: simulated installer error".into())
                },
                move || async move {
                    // Recovery spawns a fresh replacement sidecar and publishes it into SidecarManager.
                    let mut new_cmd = tokio::process::Command::new("/bin/sh");
                    new_cmd
                        .args(["-c", "sleep 30"])
                        .stdin(Stdio::piped())
                        .stdout(Stdio::null())
                        .stderr(Stdio::null())
                        .process_group(0);
                    let mut new_child = new_cmd
                        .spawn()
                        .map_err(|e| format!("failed to respawn sidecar: {}", e))?;
                    let new_pid = new_child
                        .id()
                        .ok_or_else(|| "missing replacement pid".to_string())?;
                    let new_stdin = new_child.stdin.take();
                    mgr_for_recover.publish(ManagedSidecar {
                        pid: new_pid,
                        child: Some(new_child),
                        _stdin_pipe: new_stdin,
                    });
                    Ok(())
                },
            )
            .await;

            assert!(
                install_saw_stopped_sidecar.load(Ordering::SeqCst),
                "old sidecar must be terminated before update.install() executes"
            );
            assert_eq!(
                res,
                Err("Failed to install update: simulated installer error".to_string())
            );
            let recovered_pid = mgr
                .current_pid()
                .expect("failed install must recover and publish a live replacement sidecar");
            assert_ne!(recovered_pid, old_pid);
            assert_eq!(
                unsafe { libc::kill(recovered_pid as libc::pid_t, 0) },
                0,
                "recovered sidecar must be alive and running"
            );

            // Clean up replacement sidecar and verify no orphan survives.
            kill_sidecar_async(&mgr).await;
            assert!(!unix_process_group_alive(recovered_pid));

            // Also verify the success path: terminates sidecar before install and NEVER runs recovery.
            let mut ok_cmd = tokio::process::Command::new("/bin/sh");
            ok_cmd
                .args(["-c", "sleep 30"])
                .stdin(Stdio::piped())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .process_group(0);
            let mut ok_child = ok_cmd.spawn().expect("spawn sidecar for success path");
            let ok_pid = ok_child.id().expect("ok sidecar pid");
            let ok_stdin = ok_child.stdin.take();
            mgr.publish(ManagedSidecar {
                pid: ok_pid,
                child: Some(ok_child),
                _stdin_pipe: ok_stdin,
            });
            let recovery_called = Arc::new(AtomicBool::new(false));
            let recovery_flag = Arc::clone(&recovery_called);
            let ok_res = install_with_sidecar_recovery(
                &mgr,
                || Ok(()),
                move || async move {
                    recovery_flag.store(true, Ordering::SeqCst);
                    Ok(())
                },
            )
            .await;
            assert_eq!(ok_res, Ok(()));
            assert!(!recovery_called.load(Ordering::SeqCst));
            assert!(!unix_process_group_alive(ok_pid));
        });
    }

    #[test]
    fn concurrent_event_poll_responses_claim_each_event_once_without_cursor_regression() {
        let rt = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .expect("tokio runtime");

        rt.block_on(async {
            let shared = Arc::new(Mutex::new(DesktopState::new("tok".into(), AppLocale::En)));
            {
                let mut guard = shared.lock().unwrap();
                guard.sidecar_generation = 2;
                guard.base_url = Some("http://127.0.0.1:18765".into());
                guard.last_event_id = Some(41);
            }

            let payload = DesktopEventsResponse {
                events: vec![DesktopEventItem {
                    id: 42,
                    title: "Score Updated".into(),
                    body: "Reviewer A updated 8 -> 9".into(),
                }],
                latest_event_id: 42,
                next_cursor: Some(42),
                bootstrap_cursor: Some(42),
                high_watermark: Some(42),
            };

            let barrier = Arc::new(tokio::sync::Barrier::new(2));
            let s1 = Arc::clone(&shared);
            let b1 = Arc::clone(&barrier);
            let p1 = payload.clone();
            let t1 = tokio::spawn(async move {
                b1.wait().await;
                claim_desktop_events_from_payload(&s1, 2, false, p1, false)
            });

            let s2 = Arc::clone(&shared);
            let b2 = Arc::clone(&barrier);
            let p2 = payload;
            let t2 = tokio::spawn(async move {
                b2.wait().await;
                claim_desktop_events_from_payload(&s2, 2, false, p2, false)
            });

            let (ev1, snap1) = t1.await.expect("task 1");
            let (ev2, snap2) = t2.await.expect("task 2");

            let all_claimed_ids: Vec<i64> = ev1
                .iter()
                .chain(ev2.iter())
                .map(|e| e.id)
                .collect();
            assert_eq!(
                all_claimed_ids,
                vec![42],
                "event 42 must be claimed strictly once across overlapping responses"
            );
            assert_eq!(
                usize::from(snap1.is_some()) + usize::from(snap2.is_some()),
                1,
                "tray unread snapshot must be emitted strictly once"
            );
            {
                let guard = shared.lock().unwrap();
                assert_eq!(guard.last_event_id, Some(42));
                assert_eq!(guard.unread_count, 1);
            }

            // Late out-of-order response with older latest_event_id=40 must NOT regress cursor or re-emit.
            let stale_cursor_payload = DesktopEventsResponse {
                events: vec![DesktopEventItem {
                    id: 40,
                    title: "Old Event".into(),
                    body: "Already seen".into(),
                }],
                latest_event_id: 40,
                next_cursor: Some(40),
                bootstrap_cursor: Some(40),
                high_watermark: Some(40),
            };
            let (ev_old, snap_old) =
                claim_desktop_events_from_payload(&shared, 2, false, stale_cursor_payload, false);
            assert!(ev_old.is_empty());
            assert!(snap_old.is_none());
            {
                let guard = shared.lock().unwrap();
                assert_eq!(guard.last_event_id, Some(42));
                assert_eq!(guard.unread_count, 1);
            }

            // Response from a previous sidecar_generation (gen=1 != current gen=2) must be ignored completely.
            let stale_gen_payload = DesktopEventsResponse {
                events: vec![DesktopEventItem {
                    id: 43,
                    title: "Wrong Gen".into(),
                    body: "Should be ignored".into(),
                }],
                latest_event_id: 43,
                next_cursor: Some(43),
                bootstrap_cursor: Some(43),
                high_watermark: Some(43),
            };
            let (ev_gen, snap_gen) =
                claim_desktop_events_from_payload(&shared, 1, false, stale_gen_payload, false);
            assert!(ev_gen.is_empty());
            assert!(snap_gen.is_none());
            {
                let guard = shared.lock().unwrap();
                assert_eq!(guard.last_event_id, Some(42));
                assert_eq!(guard.unread_count, 1);
            }

            // Verify SidecarManager::notify_poll_now wakes the single polling loop notifier cleanly.
            let mgr = SidecarManager::new();
            let notifier = mgr.poll_notifier();
            mgr.notify_poll_now();
            tokio::time::timeout(Duration::from_secs(1), notifier.notified())
                .await
                .expect("stored notify permit must wake polling loop immediately");
        });
    }

    #[test]
    fn mark_sidecar_exited_invalidates_generation_rejects_late_polls_and_orders_tray_epochs() {
        let shared = Arc::new(Mutex::new(DesktopState::new("tok".into(), AppLocale::En)));
        let earlier_running_snap = {
            let mut guard = shared.lock().unwrap();
            guard.sidecar_generation = 3;
            guard.base_url = Some("http://127.0.0.1:18888".into());
            guard.running = true;
            guard.last_event_id = Some(10);
            guard.tray_snapshot()
        };

        // Stale generation 2 exiting late must NOT clobber active generation 3.
        assert!(mark_sidecar_exited_if_current(&shared, 2).is_none());
        {
            let guard = shared.lock().unwrap();
            assert_eq!(guard.sidecar_generation, 3);
            assert!(guard.running);
            assert_eq!(guard.base_url.as_deref(), Some("http://127.0.0.1:18888"));
        }

        // Matching generation 3 exiting clears running & base_url AND advances sidecar_generation (3 -> 4).
        let stopped_snap = mark_sidecar_exited_if_current(&shared, 3).expect("must emit stopped snapshot");
        assert!(stopped_snap.epoch > earlier_running_snap.epoch);
        {
            let guard = shared.lock().unwrap();
            assert_eq!(guard.sidecar_generation, 4);
            assert!(!guard.running);
            assert!(guard.base_url.is_none());
        }

        // Late in-flight /api/state response captured with generation=3 MUST be rejected (running stays false!).
        let late_state = ApiStateResponse {
            active_count: 2,
            enabled: true,
            running: true,
            language: Some("en".into()),
            monitors: Vec::new(),
        };
        let (persist_late, snap_late) = apply_api_state_response(&shared, 3, &late_state);
        assert!(persist_late.is_none());
        assert!(snap_late.is_none());
        {
            let guard = shared.lock().unwrap();
            assert!(!guard.running);
            assert!(guard.base_url.is_none());
        }

        // Late in-flight /api/events response captured with generation=3 MUST also be rejected.
        let late_events = DesktopEventsResponse {
            events: vec![DesktopEventItem {
                id: 11,
                title: "Late".into(),
                body: "After exit".into(),
            }],
            latest_event_id: 11,
            next_cursor: Some(11),
            bootstrap_cursor: Some(11),
            high_watermark: Some(11),
        };
        let (claimed_late, ev_snap_late) =
            claim_desktop_events_from_payload(&shared, 3, false, late_events, false);
        assert!(claimed_late.is_empty());
        assert!(ev_snap_late.is_none());

        // Lock-free main-thread gate drops out-of-order and duplicate epochs without holding any mutex.
        let gate = TrayMainThreadGate::default();
        let mut applied_epochs = Vec::new();
        assert!(gate.try_apply_on_main_thread(stopped_snap.epoch, || {
            applied_epochs.push(stopped_snap.epoch)
        }));
        assert!(!gate.try_apply_on_main_thread(earlier_running_snap.epoch, || {
            applied_epochs.push(earlier_running_snap.epoch)
        }));
        assert!(!gate.try_apply_on_main_thread(stopped_snap.epoch, || {
            applied_epochs.push(stopped_snap.epoch)
        }));
        assert_eq!(applied_epochs, vec![stopped_snap.epoch]);
    }

    #[test]
    fn desktop_events_pagination_advances_to_next_cursor_and_bootstrap_respects_paused_barrier() {
        let shared = Arc::new(Mutex::new(DesktopState::new("tok".into(), AppLocale::En)));
        {
            let mut guard = shared.lock().unwrap();
            guard.sidecar_generation = 1;
            guard.base_url = Some("http://127.0.0.1:18889".into());
            guard.last_event_id = None;
        }
        // 1) Startup bootstrap WITH a paused Tx1 event at id=1 (high_watermark=2, bootstrap_cursor=0):
        //    MUST stop at 0 (NOT jump to 2!) so rollback later delivers both events 1 and 2.
        let paused_boot = DesktopEventsResponse {
            events: Vec::new(),
            latest_event_id: 0,
            next_cursor: Some(0),
            bootstrap_cursor: Some(0),
            high_watermark: Some(2),
        };
        let (pb_ev, _) = claim_desktop_events_from_payload(&shared, 1, true, paused_boot, false);
        assert!(pb_ev.is_empty());
        assert_eq!(shared.lock().unwrap().last_event_id, Some(0));

        // 2) Startup bootstrap WITHOUT any paused Tx1 (bootstrap_cursor=25, high_watermark=25):
        //    initializes cursor cleanly to 25 (skips historical backlog cleanly).
        {
            shared.lock().unwrap().last_event_id = None;
        }
        let boot_payload = DesktopEventsResponse {
            events: vec![DesktopEventItem {
                id: 1,
                title: "Old".into(),
                body: "Hist".into(),
            }],
            latest_event_id: 1,
            next_cursor: Some(1),
            bootstrap_cursor: Some(25),
            high_watermark: Some(25),
        };
        let (boot_ev, _) = claim_desktop_events_from_payload(&shared, 1, true, boot_payload, false);
        assert!(boot_ev.is_empty());
        assert_eq!(shared.lock().unwrap().last_event_id, Some(25));

        // 3) Paginated poll (25 new events 26..=50, limit=20 -> next_cursor=45, high_watermark=50):
        //    MUST advance ONLY to 45, never skipping 46..=50!
        let page1_events: Vec<DesktopEventItem> = (26..=45)
            .map(|id| DesktopEventItem {
                id,
                title: format!("Ev {}", id),
                body: "b".into(),
            })
            .collect();
        let page1 = DesktopEventsResponse {
            events: page1_events,
            latest_event_id: 45,
            next_cursor: Some(45),
            bootstrap_cursor: Some(50),
            high_watermark: Some(50),
        };
        let (c1, _) = claim_desktop_events_from_payload(&shared, 1, false, page1, true);
        assert_eq!(c1.len(), 20);
        assert_eq!(shared.lock().unwrap().last_event_id, Some(45));

        let page2_events: Vec<DesktopEventItem> = (46..=50)
            .map(|id| DesktopEventItem {
                id,
                title: format!("Ev {}", id),
                body: "b".into(),
            })
            .collect();
        let page2 = DesktopEventsResponse {
            events: page2_events,
            latest_event_id: 50,
            next_cursor: Some(50),
            bootstrap_cursor: Some(50),
            high_watermark: Some(50),
        };
        let (c2, _) = claim_desktop_events_from_payload(&shared, 1, false, page2, true);
        assert_eq!(c2.len(), 5);
        assert_eq!(shared.lock().unwrap().last_event_id, Some(50));
    }

    #[test]
    fn tray_main_thread_dispatch_never_deadlocks_between_background_enqueue_and_main_callback() {
        // Model Tauri's main-thread queue: background thread posts a tray update while a main-thread
        // UI callback (e.g. Focused / menu click) runs concurrently and applies a newer epoch.
        // Because TrayMainThreadGate holds ZERO mutexes, neither thread can ever AB-BA deadlock.
        let gate = TrayMainThreadGate::default();
        let (tx, rx) = std::sync::mpsc::channel::<Box<dyn FnOnce() + Send>>();
        let applied = Arc::new(Mutex::new(Vec::<u64>::new()));

        let gate_bg = gate.clone();
        let applied_bg = Arc::clone(&applied);
        let bg_handle = std::thread::spawn(move || {
            // Background thread enqueues epoch 3 asynchronously (zero locks held).
            let g = gate_bg.clone();
            let a = Arc::clone(&applied_bg);
            tx.send(Box::new(move || {
                g.try_apply_on_main_thread(3, || {
                    a.lock().unwrap().push(3);
                });
            }))
            .unwrap();
        });
        bg_handle.join().unwrap();

        // Main thread handles a concurrent Focused/menu callback with newer epoch 5 FIRST,
        // then drains the queued background closure (epoch 3) -> epoch 3 dropped cleanly, 0 deadlock!
        gate.try_apply_on_main_thread(5, || {
            applied.lock().unwrap().push(5);
        });
        while let Ok(task) = rx.try_recv() {
            task();
        }
        assert_eq!(*applied.lock().unwrap(), vec![5]);
    }
}
