# Changelog

All notable changes to **OpenReview Tracker** are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/).

---

## [0.1.6] - 2026-12-17

### Highlights / 核心更新
- **Cross-Platform Unlinked/Relocated Orphan Worker Cleanup / 三端原位升级孤儿进程彻底清理（P0）**：Fixed macOS `proc_pidpath()` returning `ENOENT` after Tauri in-place updates unlink old `.app` bundles (falling back safely to kernel `pbi_name` + `PROC_PIDLISTFDS` exact `(st_dev, st_ino)` open-DB verification + strict `KERN_PROCARGS2`, plus Tauri staging & Gatekeeper `AppTranslocation` Bundle ID checks), Linux `/proc/{pid}/exe` `" (deleted)"` / `st_nlink==0` detection, and Windows `\\?\` / 8.3 short-path normalization + `QueryFullProcessImageNameW` fallback.
- **Zero-Channel Outbox Hygiene, Atomic Channel Routing & Desktop Milestone Reminders / 无外部渠道队列防堆积、原子渠道路由与纯桌面节点提醒**：Stopped unbounded `outbox` pileup and delayed notification storms when 0 external push channels are enabled (auto-pruning unrouted `channel_id=""` and deleted-channel queues via 2-phase `channel_config_gen` + drift-resync + lock-free pre-transport verification), enabled native desktop milestone reminders in desktop-only mode (`MONITOR_DESKTOP_MODE=1`), and fixed safe desktop event pagination (`bootstrap_cursor` / `next_cursor`) + revocation on paper removal.
- **OpenReview Fetch Safety, Config Resilience & Desktop Tray Stability / 抓取截断防护、配置抗损与桌面托盘稳定性**：Rejected empty/rootless and double-checked transient root-only truncated `get_all_notes()` responses, unified nullable optional metadata hashing while preserving known `tmdate`, hardened desktop/Web `settings.enc` reads against transient `EIO`/corrupt overwrites (HTTP 503 fail-closed), and fixed desktop tray state reset on unexpected sidecar exit via lock-free main-thread serialization (`run_on_main_thread`).

---

## [0.1.5] - 2026-12-17

### Highlights / 核心更新
- **Desktop Orphan Worker & Spurious Alert Hotfix / 桌面端孤儿进程与升级误报通知根治（P0）**：Fixed macOS and Windows desktop sidecar teardown during in-app auto-update, app quit, and forced exit via Unix process-group isolation + stdin EOF watchdog, Windows `CREATE_SUSPENDED` Job Object (`KILL_ON_JOB_CLOSE`), fail-closed legacy orphan handoff with strict process-creation verification, automatic sidecar recovery on failed update install, and single-instance enforcement via `tauri-plugin-single-instance`, eliminating legacy `v0.1.x` orphan worker ping-pong alerts.
- **Byte-Compatible Timestamp Storage & Drift Suppression / 兼容旧版快照的时间戳分离与漂移去噪**：Decoupled OpenReview metadata timestamps (`cdate`/`tcdate`/`mdate`/`tmdate`) into a dedicated `note_timestamps` table while keeping `snapshots.body` byte-compatible with `v0.1.0–v0.1.3`, and updated semantic diffing to ignore volatile timestamp-only drift so real review updates still notify reliably while upgrade/sync cycles produce zero spurious alerts.
- **Singleton Worker Lock, Outbox Arbitration & Crash-Recoverable Deletes / 单例锁、外发仲裁与崩溃可恢复永久删除**：Added an OS-backed worker singleton lock (`worker.lock`), cross-process monotonic outbox delivery leases + pre-transport revocation arbitration (`outbox_dispatch.lock`), crash-recoverable 2-phase permanent paper deletion (`pending_paper_deletes`), per-paper monotonic fetch generation & lifecycle barriers (`paper_sync_meta`), and safe legacy `v0.1.3`/`v0.1.4` outbox ownership migration with immutable `msg_id` CAS.

---

## [0.1.4] - 2026-12-16

### Highlights / 核心更新
- **Real OpenReview Timestamps & Per-Reviewer Score Timeline Cards / 真实 OpenReview 时间戳与按审稿人分组评分时间线卡片** (thanks to **@Deep-Octopus** in PR #18): Preserves real OpenReview `tcdate`/`tmdate` timestamps for score history, silently backfills existing records on upgrade with zero false notifications, groups multi-axis scores into compact per-reviewer timeline cards with one-click jump to the review thread, and hardens concurrent migration, non-finite timestamp fallbacks, full-history backfill before limit slicing, decision card header diffing, and Japanese wording.
- **Rich In-App Release Notes Rendering / 核心更新富文本清晰呈现**：Replaced raw `<pre>` Markdown dumps with an XSS-safe React release-notes renderer (`ReleaseNotesView`) that extracts concise user-facing highlights, adapts bilingual titles to the active locale, formats bold emphasis and inline code badges cleanly, filters out boilerplate installer/Docker sections, and fixes the double-ellipsis downloading label across all 6 locales.
- **Cold-Start & 24-Hour Background Auto-Update Checks / 冷启动与每 24 小时自动检测更新**：Automatically checks for updates once per cold app launch (4.5s after boot) and every 24 hours during long-running Menu Bar / System Tray residence (including sleep/wake focus catch-up), displaying subtle `vX.Y.Z` badges in the topbar, Settings tab, and Tray Popover with a one-time native OS notification per release.
- **Native Real-Time Download Progress Bar / 基于 Tauri v2 原生 Channel 的实时下载进度条**：Replaced unthrottled `win.eval()` progress dispatch with a throttled, cumulative Tauri v2 `Channel` + event stream (`connecting` → `downloading` → `installing`), rendering an immediate native `<progress>` bar with `MB / MB · %` readouts, indeterminate fallback when `Content-Length` is omitted, and signature-verification status.

---

## [0.1.3] - 2026-12-16

### Highlights / 核心更新
- **Full-Stack 6-Locale Internationalization / 全端 6 语种国际化支持**：Added native localization for **Simplified Chinese (`zh-CN`)**, **Traditional Chinese (`zh-TW`)**, **English (`en`)**, **Japanese (`ja`)**, **Korean (`ko`)**, and **German (`de`)** across the web workbench, Menu Bar popover (`/tray`), backend notifications & conference reminders, Feishu cards, and Rebuttal Markdown exports (`?lang=` supported). Unsupported OS/browser locales strictly fall back to English (`en`), while legacy `"zh"` settings seamlessly migrate to `"zh-CN"`.
- **Modular Lazy Locale Chunks & Topbar Switcher / 模块化懒加载词典与顶栏 6 语切换器**：Split translations into on-demand Vite locale chunks (shrinking the initial JS bundle while adding 4 new languages), upgraded the header to a compact Globe 6-locale dropdown synced with Settings, localized score dimension labels and check diagnostics, and verified zero overflow in German (`de`) and Japanese (`ja`) layouts.
- **Localized Native Desktop Tray Menu & Loopback ACL / 桌面端原生托盘菜单 6 语化**：Added 6-locale right-click Menu Bar / System Tray menus and tooltips in the Tauri v2 desktop app (`Open`, `Sync All`, `Pause/Resume`, `Launch at Login`, `Check for Updates`, `Quit`) with real-time syncing via the loopback-ACL-protected `set_app_language` command and persistent cold-start locale detection.
- **Multi-Arch Docker Build Fix / 修复多架构 Docker 构建死锁**：Pinned the `ui-builder` stage in `Dockerfile` to `FROM --platform=$BUILDPLATFORM node:22-alpine AS ui-builder` so `linux/arm64` builds run Node natively instead of stalling under QEMU emulation.
- **macOS Documentation & Release Notes Polish / macOS 文档与发版说明统一**：Standardized Apple chip references to **Apple Silicon** and updated macOS quarantine removal commands across README and release notes to `sudo xattr -cr "/Applications/OpenReview Tracker.app"`.

---

## [v0.1.2] - 2026-12-16

### Highlights / 核心更新
- **Fixed Select dropdowns inside Modals / 修复弹窗内下拉框无法选择的问题**：Fixed a P0 issue where custom `<Select>` dropdowns inside native `<dialog>` modals (such as **Add Notification Channel → Channel Type** for Email SMTP, Telegram, Bark, etc.) were portaled to `document.body` outside the modal's inert boundary, preventing clicks. Listboxes now portal inside their enclosing `<dialog>` with full mouse, keyboard (`Arrow` / `Enter` / `Escape`), and viewport-flip support.
- **Refined Apple / Linear-style UI transitions / 细腻克制的界面动效**：Added lightweight, compositor-only CSS transitions (`150ms–220ms`, `prefers-reduced-motion` compliant) across route navigation, segmented/underline tabs, `<dialog>` modal & drawer enter/exit, popovers, collapsible timelines, toasts, and syncing cards.
- **End-to-end Multi-Platform Auto-Updater / 桌面端多平台一键自动更新闭环**：Replaced parallel-job `latest.json` uploads with a deterministic post-build merge pipeline (`scripts/build_updater_manifest.py`) producing a unified Tauri v2 `latest.json` covering `darwin-aarch64`, `darwin-x86_64`, and `windows-x86_64`, complete with changelog highlights, install-phase progress feedback, automatic re-check on retry, and inline fallback download links.
- **Automated Release Notes & Changelog / 自动发版更新说明**：Release workflows now extract per-version highlights from `CHANGELOG.md` directly into both GitHub Releases and in-app updater notes.
- **UX Polish / 体验细节打磨**：Preserved channel name and enabled state when switching channel type in the Add Channel modal; cleared stale cached update banners after upgrading; added `Escape` dismissal to the Menu Bar tray popover; refined README badges and Railway deployment guide.

---

## [v0.1.1] - 2026-12-16

### Fixed / 问题修复
- **macOS & Windows Desktop Launch Crashes / 修复桌面端启动闪退**：Fixed two v0.1.0 startup crashes — missing `plugins.updater` schema config during Tauri initialization and spawning the Python sidecar outside a Tokio runtime reactor.
- **Tauri v2 Loopback ACL & Tray Popover Interactions / 修复桌面端 ACL 与状态栏弹窗交互**：Added strict loopback remote-origin ACL permissions (`http://127.0.0.1:*`, `http://localhost:*`), enabled `acceptFirstMouse` and `macOSPrivateApi` for the transparent Menu Bar popover, and fixed tray popover quick actions (Open Main Window, Sync All, Pause/Resume, Quit).

### Changed / 视觉与体验优化
- **Swiss Minimal Brand & Desktop Icons / 瑞士极简风品牌与桌面图标**：Redesigned the application icon, macOS monochrome Menu Bar template icon, Windows tray icon, and web brand mark for crisp rendering at all DPIs.

---

## [v0.1.0] - 2026-12-16

### Added / 首次公开发布
- **OpenReview Paper Monitoring Workbench / 论文监控工作台**：Real-time tracking of OpenReview reviews, scores, score deltas, rebuttals, decisions, and full score history trajectories.
- **Multi-Channel Notification Center / 多渠道通知中心**：Out-of-the-box delivery to Feishu / Lark, Email (SMTP), Telegram, Discord, Slack, DingTalk, WeCom, Bark (iOS), Generic JSON Webhook, and native OS desktop alerts.
- **Account Management & 2FA / 账号与二次验证**：Encrypted multi-account session management with TOTP/Email 2FA verification and automatic account failover.
- **Conference Schedules & Milestone Reminders / 会议日程与倒计时提醒**：Built-in venue timelines with customizable advance reminders and rebuttal Markdown export.
- **Native Desktop App & Docker Image / 桌面端与 Docker 部署**：Cross-platform Tauri v2 desktop installers (macOS Apple Silicon, macOS Intel, Windows x64) with zero-extraction Python sidecar, plus multi-arch GHCR Docker images (`linux/amd64`, `linux/arm64`).
