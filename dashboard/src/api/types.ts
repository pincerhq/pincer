export interface HealthResponse {
  status: string
  version: string
  /** False when the agent runs with PINCER_AUTH_DISABLED (local dev). */
  auth_required?: boolean
}

export interface TokenPair {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
  pincer_user_id: string
}

export interface ChannelInfo {
  name: string
  type: string
  connected: boolean
  uptime_seconds?: number
  message_count?: number
}

export interface AgentStatus {
  agent_running: boolean
  channels: ChannelInfo[]
  uptime_seconds: number
  version: string
  active_sessions: number
}

export interface BudgetInfo {
  daily_limit: number
  spent_today: number
  spent_pct: number
  remaining: number
}

export interface CostsToday {
  date: string
  total_usd: number
  by_model: Record<string, number>
  by_tool: Record<string, number>
  request_count: number
  budget: BudgetInfo
}

export interface CostsHistoryEntry {
  date: string
  total_usd: number
  request_count: number
}

export interface CostsHistory {
  period_days: number
  data: CostsHistoryEntry[]
  totals: {
    total_usd: number
    total_requests: number
  }
}

export interface ToolCost {
  tool: string
  total_usd: number
  call_count: number
  avg_cost: number
}

export interface CostsByTool {
  period_days: number
  tools: ToolCost[]
}

export interface ModelCost {
  model: string
  total_usd: number
  request_count: number
  total_tokens: number
}

export interface CostsByModel {
  period_days: number
  models: ModelCost[]
}

export interface AuditEntry {
  id: string
  timestamp: string
  user_id: string
  action: string
  tool?: string
  input_summary?: string
  output_summary?: string
  approved: boolean
  cost_usd?: number
  duration_ms?: number
  metadata?: Record<string, unknown>
}

export interface AuditResponse {
  entries: AuditEntry[]
  total: number
}

export interface AuditStats {
  total_entries: number
  by_action: Record<string, number>
  by_tool: Record<string, number>
  total_cost_usd: number
  failed_actions: number
}

export interface Message {
  role: "user" | "assistant" | "system" | "tool"
  content: string
  timestamp?: string
  tool_name?: string
  tool_input?: Record<string, unknown>
  images?: string[]
}

export interface ConversationPreview {
  id: string
  user_id: string
  preview: string
  tags: string[]
  messages: Message[]
  created_at: string
}

export interface Conversation {
  id: string
  user_id: string
  category: string
  tags: string[]
  messages: Message[]
  created_at: string
}

export interface ConversationsResponse {
  conversations: ConversationPreview[]
  total: number
  limit: number
  offset: number
}

export interface SkillInfo {
  name: string
  description: string
  status: "active" | "disabled" | "error"
  source: "file"
  /** SKILL.md discovery root. */
  root: "bundled" | "user"
  /** Directory name on disk — GET /api/skills/{name} matches on this, not `name`. */
  dir: string
}

export interface BuiltinToolInfo {
  name: string
  description: string
  status: "active" | "disabled" | "error"
  source: "builtin"
  approval_required: boolean
}

export interface IntegrationCardInfo {
  name: string
  description: string
  status: "active" | "disabled" | "error"
  source: "mcp" | "integration"
  slug?: string
  version?: string
  author?: string
  tools?: string[]
}

export type IntegrationInfo = IntegrationCardInfo | BuiltinToolInfo

export interface IntegrationTool {
  name: string
  description: string
}

export interface IntegrationCategory {
  name: string
  tools: IntegrationTool[]
}

export interface IntegrationDetail {
  slug: string
  name: string
  author: string
  description: string
  status: "active" | "disabled"
  tool_count: number
  categories: IntegrationCategory[]
  usage: {
    total_calls: number
    by_tool: Record<string, number>
  }
}

export interface SkillDetail extends SkillInfo {
  /** Full markdown body of SKILL.md (frontmatter stripped). */
  body: string
  /** Relative paths of other files in the skill's directory. */
  files: string[]
}

export interface SkillsResponse {
  skills: SkillInfo[]
}

export interface IntegrationsResponse {
  integrations: IntegrationInfo[]
}

/** Shared shape rendered by SkillCard/SkillGrid — either a SKILL.md skill or an integration/MCP entry. */
export type ExtensionItem = SkillInfo | IntegrationInfo

/** The request succeeds in every state: `status` is about the WhatsApp account.
 *  200 connected, 202 connecting, 404 no account linked. */
export interface WhatsAppAuthorization {
  status: 200 | 202 | 404
  message: string
  /** The QR code to scan, as a PNG data URI. */
  code: string | null
  /** Seconds until the code expires and a new one follows. */
  ttl: number | null
}

/** The app-level settings (an admin's), or the signed-in identity's own. */
export type SettingsScope = "app" | "user"

/** A field's resolved value and the layer it comes from. A secret's value is `{set: boolean}`. */
export interface SettingsFieldView {
  value: unknown
  source: "default" | "env" | "app" | "user"
}

/** Fields by name; a collection nests its entries: `accounts.primary.username`. */
export type SettingsValues = Record<
  string,
  SettingsFieldView | Record<string, Record<string, SettingsFieldView>>
>

export interface SettingsView {
  namespace: string
  /** Lists only the collection entries that exist. */
  values: SettingsValues
  /** What each field falls back to when this scope's own value is reset. */
  inherited: SettingsValues
  /** Paths of the fields still needed. */
  missing: string[]
}

/** The part of JSON Schema `/api/settings/schema` uses. */
export interface SettingsSchema {
  type?: string
  title?: string
  description?: string
  minimum?: number
  maximum?: number
  writeOnly?: boolean
  anyOf?: SettingsSchema[]
  properties?: Record<string, SettingsSchema>
  additionalProperties?: SettingsSchema | boolean
  "x-pincer-namespace"?: string
  "x-pincer-env"?: string[]
  "x-pincer-default-entry"?: string
}

export interface DoctorCheck {
  id: string
  name: string
  category: string
  status: "pass" | "warn" | "fail"
  message: string
  fix_hint?: string
}

export interface DoctorReport {
  score: number
  passed: number
  warnings: number
  critical: number
  checks: DoctorCheck[]
}

export interface IdentityChannel {
  channel: string
  channel_user_id: string
  linked_at: string
}

export interface Identity {
  pincer_user_id: string
  preferred_channel: string
  display_name: string
  created_at: string
  channels: IdentityChannel[]
  email?: string | null
  timezone?: string | null
  active_channel?: string | null
  active_channel_updated_at?: string | null
}

/** The signed-in identity, plus how this request was authenticated. */
export interface Me extends Identity {
  auth_method: "jwt" | "api_key"
}

/** Never carries the full key — only `ApiKeyCreated` does, once. */
export interface ApiKeyInfo {
  exists: boolean
  masked: string | null
  created_at: string | null
}

export interface ApiKeyCreated {
  api_key: string
  masked: string
  created_at: string
}

/** Single-use, short-lived credential for the listen-in WebSocket URL. */
export interface ListenTicket {
  ticket: string
  expires_in: number
}

export interface IdentityListResponse {
  identities: Identity[]
  total: number
}

export interface ScheduledTaskAction {
  type: "briefing" | "custom" | string
  prompt?: string
  allowed_tools?: string[]
}

export interface ScheduledTask {
  id: string
  pincer_user_id: string
  name: string
  kind: "recurring" | "one_time"
  timing: "future" | "past"
  cron_expr: string
  timezone: string
  channel: string
  enabled: boolean
  action: ScheduledTaskAction
  last_run_at: string | null
  next_run_at: string | null
  created_at: string
  updated_at: string
}

export interface ScheduledTasksResponse {
  tasks: ScheduledTask[]
  total: number
  future_count: number
  past_count: number
}

// ── Voice Ops (Sprint 9) ────────────────────────────────────────────

export interface GoldenSignal {
  name: string
  value: number | null
  unit: string
  sample_size: number
  min_sample: number
  target: number | null
  window: string
  sufficient_data: boolean
  detail: Record<string, unknown>
}

export interface GoldenSignals {
  generated_at: string
  signals: Record<string, GoldenSignal>
}

export interface OpsAlert {
  rule: string
  severity: "page" | "notify"
  title: string
  detail: string
  value: number | null
  threshold: number | null
  runbook: string
}

export interface SLOStatus {
  name: string
  target: number
  actual: number | null
  unit: string
  window: string
  sample_size: number
  budget_total: number | null
  budget_spent: number | null
  burn_pct: number | null
  met: boolean | null
  confidence: "measured" | "inferred"
  detail: Record<string, unknown>
}

export interface SLOReport {
  generated_at: string
  freeze_threshold_pct: number
  freeze_min_sample: number
  feature_freeze: boolean
  freeze_reason: string
  slos: SLOStatus[]
}

export interface FailureCodeEntry {
  code: string
  count: number
  description: string
}

export interface FailureBreakdown {
  window_hours: number
  total: number
  codes: FailureCodeEntry[]
}

export interface CanaryRun {
  ran_at: string
  ok: boolean
  skipped: boolean
  reason: string
  call_sid: string
  turns: number
  duration_s: number
}

export interface CanaryTriggerResult {
  ok: boolean
  skipped: boolean
  reason: string
  call_sid: string
  turns: number
  duration_s: number
}

/** GET /api/voice/active — one live call (Sprint 15 adds the listen fields). */
export interface VoiceActiveCall {
  call_sid: string
  direction: string
  caller_number: string
  target_number: string
  target_name: string
  purpose: string
  briefing_task_preview: string
  language: string
  engine: string
  started_at: string
  duration_seconds: number
  /** listen-in enabled AND the Twilio monitor fork for this call is attached */
  listen_available: boolean
  listener_count: number
  /** PINCER_LISTEN_IN_MAX_LISTENERS (0 when the feature is off) */
  listener_capacity: number
}

export interface VoiceCallSummary {
  call_sid: string
  direction: string
  status: string
  from_number: string
  to_number: string
  started_at: string
  ended_at: string | null
  duration_seconds: number
  failure_code: string
  failure_description: string
  cost_usd: number | null
}

// ── Telephony telemetry ──────────────────────────────────────────────
//
// Mirrors `pincer/voice/telemetry`. Nullable numbers are everywhere on purpose:
// a stage that did not happen, or that the engine cannot observe, is `null` —
// never 0. The UI must render `null` as "not measured" / "Unavailable".

export interface TelephonyMetricDefinition {
  key: string
  label: string
  start_event: string
  end_event: string
  source: "server_measured" | "provider_reported" | "estimated" | "unavailable"
  unit: string
  available_on: string[]
  limitations: string
  unavailable_reason: string
}

export interface TelephonyExportStats {
  queued: number
  exported: number
  dropped_queue_full: number
  dropped_not_started: number
  export_failures: number
  last_error: string
  last_export_utc: string
  queue_depth: number
  queue_capacity: number
  running: boolean
}

export interface TelephonyHealth {
  enabled: boolean
  sample_rate: number
  active_calls_traced: number
  coverage: number
  healthy: boolean
  export: TelephonyExportStats
}

export interface LatencySummary {
  count: number
  p50: number | null
  p95: number | null
  p99: number | null
  min: number | null
  max: number | null
  mean: number | null
  sufficient_samples: boolean
  min_samples: number
  /** Observations the aggregator refused as impossible (negative durations).
   *  Non-zero means a clock-ordering defect upstream skewed nothing, because
   *  these were dropped rather than clamped to a fake 0 ms. */
  invalid?: number
}

export interface HistogramBucket {
  lower_ms: number
  upper_ms: number | null
  count: number
}

export interface RateValue {
  /** null when the denominator is 0 — "no calls" is not "0%". */
  value: number | null
  numerator: number
  denominator: number
}

export interface TelephonyCall {
  id: string
  provider_call_id: string
  trace_id: string
  direction: string
  provider: string
  engine: string
  transport: string
  codec: string
  sample_rate: number
  model: string
  language: string
  tenant_id: string
  environment: string
  app_version: string
  from_number_masked: string
  to_number_masked: string
  registered_at: string | null
  dialed_at: string | null
  answered_at: string | null
  media_open_at: string | null
  ended_at: string | null
  status: string
  outcome: string
  failure_category: string
  termination_reason: string
  failure_code: string
  duration_ms: number | null
  setup_ms: number | null
  media_establish_ms: number | null
  turn_count: number
  tool_count: number
  error_count: number
  timeout_count: number
  retry_count: number
  interruption_count: number
  reconnect_count: number
  sampled: boolean
  sample_rate_used: number
  coverage: string
  config: Record<string, unknown>
}

export interface CriticalPathSegment {
  stage: string
  start_offset_ms: number
  duration_ms: number
  span_id: string
  label: string
  status: string
}

export interface CriticalPath {
  total_ms: number
  segments: CriticalPathSegment[]
  bottleneck_stage: string
  bottleneck_ms: number
  unattributed_ms: number
}

export interface TelephonyTurn {
  id: string
  call_id: string
  turn_no: number
  trigger: string
  started_at: string | null
  first_audio_at: string | null
  engine: string
  model: string
  language: string
  streamed: number
  response_latency_ms: number | null
  response_latency_source: string
  endpointing_ms: number | null
  stt_first_partial_ms: number | null
  stt_final_ms: number | null
  agent_queue_ms: number | null
  agent_prep_ms: number | null
  llm_ttft_ms: number | null
  llm_total_ms: number | null
  tool_total_ms: number | null
  tts_first_audio_ms: number | null
  tts_total_ms: number | null
  audio_queue_ms: number | null
  total_ms: number | null
  tool_calls: number
  tool_retries: number
  tool_timeouts: number
  interrupted: boolean
  cancelled: boolean
  error: string
  bottleneck_stage: string
  bottleneck_ms: number | null
  critical_path: CriticalPath | Record<string, never>
  complete: boolean
  created_at: string
  provider_call_id?: string
}

export interface TelephonyEvent {
  reference_event_id: string
  call_id: string
  provider_call_id: string
  trace_id: string
  span_id: string
  turn_id: string
  name: string
  ts_utc: string
  seq: number
  attributes: Record<string, unknown>
}

export interface TelephonySpan {
  reference_span_id: string
  parent_span_id: string
  call_id: string
  trace_id: string
  turn_id: string
  name: string
  start_utc: string
  end_utc: string | null
  duration_ms: number | null
  status: string
  attempt: number
  attributes: Record<string, unknown>
  start_offset_ms: number
  end_offset_ms: number | null
  open: boolean
}

export interface TelephonyOverview {
  calls: {
    total: number
    attempted: number
    declined_by_policy: number
    connected: number
    completed: number
    technical_failures: number
    active: number
    duration_distribution: HistogramBucket[]
    duration_summary: LatencySummary
    turn_count_distribution: HistogramBucket[]
    turn_count_summary: LatencySummary
  }
  rates: Record<string, RateValue>
  stages: Record<string, LatencySummary>
  distributions: Record<string, HistogramBucket[]>
  comparisons: Record<string, Array<{ key: string } & LatencySummary>>
  reliability: Record<string, number>
  coverage: {
    calls: number
    calls_with_telemetry: number
    calls_partial: number
    turns: number
    turns_incomplete: number
    turns_without_response_latency: number
    sample_rates_seen: number[]
    note: string
    telemetry_tables?: boolean
  }
  trend: Array<{ bucket_start: string; turns: number } & LatencySummary>
  unavailable: Array<TelephonyMetricDefinition & { engines: string[] }>
  denominators: Record<string, string>
  window_hours: number
  telemetry: TelephonyHealth
}

export interface TelephonyCallList {
  total: number
  limit: number
  offset: number
  calls: TelephonyCall[]
}

export interface TelephonyCallDetail {
  call: TelephonyCall
  turns: TelephonyTurn[]
  metrics: TelephonyMetricDefinition[]
  unavailable: TelephonyMetricDefinition[]
  telemetry_gaps: string[]
}

export interface TelephonyAlert {
  rule: string
  title: string
  severity: "page" | "notify" | "info"
  firing: boolean
  value: number | null
  threshold: number
  window_min: number
  samples: number
  min_samples: number
  insufficient_data: boolean
  reason: string
  dashboard_filter: string
  evidence: string[]
  detail: string
}

export interface TelephonyFilters {
  hours: number
  environment?: string
  app_version?: string
  direction?: string
  provider?: string
  engine?: string
  model?: string
  language?: string
  status?: string
  failure_category?: string
  failure_code?: string
  search?: string
}
