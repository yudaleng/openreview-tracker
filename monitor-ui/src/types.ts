export type PaperLifecycleStatus = 'active' | 'archived';
export type ArchiveOutcome = 'accepted' | 'rejected' | 'withdrawn' | 'completed' | null;

export interface ScoreValue {
  field: string;
  normalized_field?: string;
  label: string;
  raw: unknown;
  numeric: number | null;
  scale_min?: number | null;
  scale_max?: number | null;
  source?: 'schema' | 'heuristic' | 'override' | null;
  role?: 'primary' | 'subscore' | 'confidence' | string;
}

export interface ScoreGroup {
  field: string;
  label: string;
  scale: number | null;
  scale_min?: number | null;
  count: number;
  average: number;
}

export interface SubscoreAverage {
  field: string;
  raw_field?: string;
  label: string;
  scale: number | null;
  scale_min?: number | null;
  count: number;
  average: number;
}

export interface ReviewerSummary {
  review_id: string;
  reviewer: string;
  score: ScoreValue | null;
  confidence?: unknown;
  confidence_numeric?: number | null;
  confidence_scale_max?: number | null;
  dimensions?: ScoreValue[];
}

export interface AvailableScoreField {
  field: string;
  raw_field?: string;
  label: string;
  role: 'primary' | 'subscore' | 'confidence' | string;
  numeric_count: number;
  scale_min?: number | null;
  scale_max?: number | null;
  source?: string | null;
  hidden: boolean;
}

export interface ScoreSummary {
  average: number | null;
  scale?: number | null;
  scored_count: number;
  review_count: number;
  primary_field?: string | null;
  primary_source?: 'schema' | 'heuristic' | 'override' | null;
  groups: ScoreGroup[];
  subscore_averages?: SubscoreAverage[];
  reviewers: ReviewerSummary[];
  available_score_fields?: AvailableScoreField[];
}

export interface ProgressEvent {
  key: string;
  label: string;
  precision?: 'timestamp' | 'date';
  at?: number | null;
  date?: string | null;
  time?: string | null;
  timezone?: string | null;
  source?: 'openreview' | 'official' | 'manual' | string;
  source_url?: string | null;
  announcement?: boolean;
  automatic_value?: ProgressEvent | null;
  hidden?: boolean;
}

export interface ProgressSource {
  kind: string;
  checked_at?: number | null;
  refresh_failed?: boolean;
  stale?: boolean;
}

export interface PaperProgress {
  state: string;
  label: string;
  detail: string;
  basis?: string;
  venue_id?: string;
  next_event: ProgressEvent | null;
  next_announcement: ProgressEvent | null;
  timeline: ProgressEvent[];
  sources: ProgressSource[];
  observed: {
    review: number;
    response: number;
    meta_review: number;
    decision?: number;
  };
}

export interface CheckError {
  category?: string;
  summary: string;
  endpoint: string;
  http_status?: number | null;
  retry_after?: number | null;
  error_type?: string | null;
  occurred_at?: number | null;
  recorded_at?: number | null;
  resolved_at?: number | null;
}

export interface AccountFailoverInfo {
  from_account_id: string | null;
  to_account_id: string | null;
  from_label: string;
  to_label: string;
  switched_at: number;
  reason: string;
}

export type NotificationChannelType =
  | 'feishu'
  | 'email'
  | 'telegram'
  | 'discord'
  | 'slack'
  | 'dingtalk'
  | 'wecom'
  | 'bark'
  | 'webhook';

export interface NotificationChannel {
  id: string;
  type: NotificationChannelType;
  type_label: string;
  name: string;
  enabled: boolean;
  config: Record<string, unknown>;
  secret_configured: boolean;
  summary: string;
  created_at?: number | null;
  updated_at?: number | null;
}

export interface NotificationChannelsResponse {
  channels: NotificationChannel[];
  supported_types: Array<{ type: NotificationChannelType; label: string }>;
}

export interface DesktopEventItem {
  id: number;
  created_at: number;
  paper_id: string;
  kind: string;
  title: string;
  body: string;
  route: string;
}

export interface DesktopEventsResponse {
  events: DesktopEventItem[];
  latest_event_id: number;
}

export interface ScoreDeltaInfo {
  delta: number;
  recorded_at: number;
  review_id: string;
  reviewer: string;
  field: string;
  label: string;
  old_numeric: number;
  new_numeric: number;
  scale_max?: number | null;
}

export interface ScoreHistoryEntry {
  id: number;
  paper: string;
  recorded_at: number;
  review_id: string;
  reviewer: string;
  field: string;
  label: string;
  role: 'primary' | 'subscore' | string;
  old_numeric: number | null;
  new_numeric: number | null;
  old_raw: string | null;
  new_raw: string | null;
  scale_max: number | null;
  change_type: 'initial' | 'updated' | string;
  time_source?: 'openreview' | 'openreview_fallback' | 'sync' | string;
  delta: number | null;
}

export interface ScoreTrajectoryEntry {
  values: number[];
  raw_values: string[];
  label: string;
  role: string;
  scale_max: number | null;
  delta: number;
  changed: boolean;
  last_recorded_at: number;
}

export interface RebuttalExportResponse {
  filename: string;
  markdown: string;
  paper_id: string;
  lang: 'zh-CN' | 'zh-TW' | 'en' | 'ja' | 'ko' | 'de' | string;
}

export interface SnapshotSummary {
  final_average?: number | null;
  final_scale?: number | null;
  review_count?: number;
  visible_notes?: number;
  primary_field?: string | null;
  subscore_averages?: SubscoreAverage[];
}

export interface MonitorItem {
  id: string;
  title: string;
  venue: string;
  venue_id: string;
  submission_number?: number | string | null;
  account_id: string | null;
  last_success: number | null;
  failures: number;
  has_baseline: boolean;
  visible_notes: number;
  score_summary: ScoreSummary;
  progress: PaperProgress;
  last_error: CheckError | null;
  account_failover?: AccountFailoverInfo | null;
  recent_score_delta?: ScoreDeltaInfo | null;
  status: PaperLifecycleStatus;
  archived_at: number | null;
  outcome: ArchiveOutcome;
  archive_note: string;
  archived_by: string | null;
  snapshot_summary: SnapshotSummary | null;
  account_removed: boolean;
  silent_resync_pending: boolean;
  archive_suggested: boolean;
  suggested_outcome: ArchiveOutcome;
  archive_suggestion_reason: string | null;
}

export interface AccountInfo {
  id: string;
  username: string;
  paper_ids: string[];
  active_paper_ids: string[];
  archived_paper_ids: string[];
  is_default: boolean;
  auth_status?: 'authenticated' | 'mfa_required' | 'unverified' | string;
  expires_at?: number | null;
  mfa_blocked?: boolean;
  has_mfa?: boolean;
  login_retry_at?: number;
  totp_configured?: boolean;
}

export interface ReminderSettings {
  enabled: boolean;
  lead_minutes: number[];
  date_only_time: string;
}

export interface VenueScorePref {
  primary_field: string | null;
  hidden_fields: string[];
}

export interface AppState {
  server_now: number;
  timezone: string;
  app_version?: string;
  repo_slug?: string;
  desktop_mode?: boolean;
  data_dir?: string | null;
  papers: string[];
  active_papers: string[];
  archived_papers: string[];
  active_count: number;
  archived_count: number;
  active_limit: number;
  total_limit: number;
  interval: number;
  language?: string | null;
  effective_language?: string;
  supported_locales?: string[];
  username: string;
  has_password: boolean;
  accounts: AccountInfo[];
  default_account_id: string | null;
  has_webhook: boolean;
  has_feishu_secret: boolean;
  feishu_enabled: boolean;
  notification_channels?: NotificationChannel[];
  reminders: ReminderSettings;
  venue_score_prefs: Record<string, VenueScorePref>;
  enabled: boolean;
  running: boolean;
  queued: number;
  baselines: number;
  heartbeat: number | null;
  checks: Array<{ paper: string; last_success: number | null; failures: number }>;
  monitors: MonitorItem[];
  logs: string[];
}

export interface SessionInfo {
  initialized: boolean;
  authenticated: boolean;
  desktop_mode?: boolean;
  app_version?: string;
}

export interface DesktopInfo {
  version: string;
  platform: string;
  arch: string;
  autostart_enabled: boolean;
  updater_configured: boolean;
  repo_slug: string;
}

export interface UpdateCheckResult {
  status: 'update_available' | 'up_to_date' | 'error';
  current_version: string;
  latest_version: string | null;
  update_available: boolean;
  can_auto_install?: boolean;
  repo_slug: string;
  release_url: string;
  release_notes: string;
  published_at: string | null;
  error: string | null;
}

export type UpdateProgressPhase = 'connecting' | 'downloading' | 'installing';

export interface UpdateProgressEvent {
  phase: UpdateProgressPhase;
  downloaded: number;
  total: number | null;
  percent: number | null;
}

export interface PaperNoteField {
  key: string;
  label: string;
  value: unknown;
}

export interface PaperNote {
  id: string;
  parent_id: string | null;
  kind: 'review' | 'ai_review' | 'response' | 'comment' | 'decision' | 'meta_review' | 'other';
  type_label: string;
  title: string;
  signatures: string[];
  rating: unknown;
  score: ScoreValue | null;
  confidence: unknown;
  confidence_field?: string | null;
  confidence_numeric: number | null;
  confidence_scale_max?: number | null;
  dimensions: ScoreValue[];
  modified_at: number | null;
  fields: PaperNoteField[];
}

export interface ReviewThread {
  review_id: string;
  kind: 'review' | 'ai_review';
  reviewer: string;
  reply_count: number;
  author_reply_count: number;
  nodes: Array<{ note_id: string; parent_id: string | null; depth: number }>;
}

export interface ScoreRow {
  review_id: string;
  reviewer: string;
  score: ScoreValue | null;
  confidence: unknown;
  confidence_numeric: number | null;
  confidence_scale_max?: number | null;
  dimensions: ScoreValue[];
  reply_count: number;
  author_reply_count: number;
}

export interface MetaScoreRow {
  note_id: string;
  reviewer: string;
  score: ScoreValue | null;
  confidence: unknown;
  confidence_numeric: number | null;
  dimensions: ScoreValue[];
}

export interface ScoreDiagnostics {
  unrecognized_numeric_scores: boolean;
  review_count: number;
  fields: Array<{ key: string; normalized_key: string; types: string[] }>;
}

export interface PaperDetailsResponse {
  paper: {
    id: string;
    title: string;
    venue: string;
    venue_id?: string;
    submission_number?: number | string | null;
    abstract?: string | null;
    tldr?: string | null;
    authors: string[];
    keywords: string[];
    openreview_url: string;
    pdf_url: string | null;
    supplements: string[];
  };
  paper_score: ScoreValue | null;
  score_summary: ScoreSummary;
  meta_scores: MetaScoreRow[];
  available_score_fields: AvailableScoreField[];
  score_diagnostics: ScoreDiagnostics;
  score_prefs: VenueScorePref;
  score_history?: ScoreHistoryEntry[];
  score_trajectories?: Record<string, Record<string, ScoreTrajectoryEntry>>;
  notes: PaperNote[];
  counts: Record<string, number>;
  threads: ReviewThread[];
  scores: ScoreRow[];
  general_discussion_ids: string[];
  unlinked_discussion_ids: string[];
  has_snapshot: boolean;
  visible_note_count: number;
  last_success: number | null;
  failures: number;
  account_id: string | null;
  account_label: string;
  source: string;
  progress: PaperProgress;
  last_error: CheckError | null;
  account_failover?: AccountFailoverInfo | null;
  recent_score_delta?: ScoreDeltaInfo | null;
  status: PaperLifecycleStatus;
  archived_at: number | null;
  outcome: ArchiveOutcome;
  archive_note: string;
  archived_by: string | null;
  snapshot_summary: SnapshotSummary | null;
  account_removed: boolean;
  silent_resync_pending: boolean;
  archive_suggested: boolean;
  suggested_outcome: ArchiveOutcome;
  archive_suggestion_reason: string | null;
}

export interface PreviewResponse {
  paper: {
    id: string;
    title: string;
    venue: string;
    venue_id?: string;
    submission_number?: number | string | null;
    visible_notes: number;
    access?: string;
  };
  preview_token: string;
  already_monitored: boolean;
  monitor_status: 'none' | 'active' | 'archived';
  archive_state: {
    status: PaperLifecycleStatus;
    archived_at: number | null;
    outcome: ArchiveOutcome;
    archive_note: string;
    account_removed?: boolean;
  } | null;
}

export interface MfaAuthResponse {
  status: 'authenticated' | 'mfa_required' | 'unverified' | 'unauthenticated' | string;
  expires_at?: number | null;
  challenge_id?: string;
  methods?: string[];
  preferred_method?: string;
  login_retry_at?: number;
  verify_retry_at?: number;
  email_retry_at?: number;
  mfa_blocked?: boolean;
  has_mfa?: boolean;
  totp_configured?: boolean;
  message?: string;
}

export interface SchedulePaperRef {
  id: string;
  title: string;
  status: PaperLifecycleStatus;
  outcome: ArchiveOutcome;
}

export interface ScheduleConflict {
  key: string;
  label: string;
  candidates: ProgressEvent[];
}

export interface ScheduleVenueItem {
  venue_id: string;
  title: string;
  papers: SchedulePaperRef[];
  active_papers: SchedulePaperRef[];
  archived_papers: SchedulePaperRef[];
  active_count: number;
  archived_count: number;
  config: {
    source_url: string;
    events: Array<{
      key: string;
      label: string;
      date: string;
      time: string;
      timezone: string | null;
      source_url: string;
      announcement: boolean;
    }>;
    hidden_keys: string[];
    revision: number;
    updated_at: number | null;
  };
  automatic: {
    events?: ProgressEvent[];
    discovered_url?: string;
    notices?: string[];
    conflicts?: ScheduleConflict[];
  };
  checked_at: number | null;
  refresh_failed: boolean;
  events: ProgressEvent[];
  job: {
    status?: 'running' | 'done' | 'failed';
    started_at?: number;
    finished_at?: number;
    message?: string;
  };
}

export interface SchedulesResponse {
  venues: ScheduleVenueItem[];
  event_types: Record<string, string>;
}
