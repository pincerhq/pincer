import ky, { HTTPError } from "ky"
import { useAuthStore } from "@/stores/auth"
import type {
  HealthResponse,
  AgentStatus,
  CostsToday,
  CostsHistory,
  CostsByTool,
  CostsByModel,
  AuditResponse,
  AuditStats,
  ConversationsResponse,
  Conversation,
  SkillsResponse,
  SkillDetail,
  IntegrationsResponse,
  SettingsSchema,
  SettingsScope,
  SettingsView,
  DoctorReport,
  IntegrationDetail,
  Identity,
  IdentityListResponse,
  ScheduledTasksResponse,
  GoldenSignals,
  OpsAlert,
  SLOReport,
  FailureBreakdown,
  CanaryRun,
  CanaryTriggerResult,
  VoiceCallSummary,
  VoiceActiveCall,
  TelephonyOverview,
  TelephonyCallList,
  TelephonyCallDetail,
  TelephonyEvent,
  TelephonySpan,
  TelephonyTurn,
  TelephonyAlert,
  TelephonyHealth,
  TelephonyMetricDefinition,
  TokenPair,
  Me,
  ApiKeyInfo,
  ApiKeyCreated,
  ListenTicket,
  WhatsAppAuthorization,
} from "./types"

const LOGIN_PATH = "/login"
const REQUEST_TIMEOUT_MS = 30000
const AUTH_PATHS = ["/api/auth/login", "/api/auth/refresh", "/api/auth/logout"]

function trimUrl(url: string): string {
  return url.trim().replace(/\/$/, "")
}

export function getBaseUrl(): string {
  const url = trimUrl(useAuthStore.getState().apiUrl ?? "")
  return url || window.location.origin
}

/** The current access token (null when signed out or auth is disabled). */
export function getToken(): string | null {
  return useAuthStore.getState().accessToken
}

/** Indirection so the hard redirect can be observed in tests. */
export const authRedirect = {
  go: (path: string) => window.location.assign(path),
}

function endSession(): void {
  useAuthStore.getState().logout()
  const path = window.location.pathname
  if (path !== LOGIN_PATH && path !== `${LOGIN_PATH}/`) authRedirect.go(LOGIN_PATH)
}

type RefreshResult = "ok" | "rejected" | "unavailable"

async function requestRefresh(): Promise<RefreshResult> {
  const refreshToken = useAuthStore.getState().refreshToken
  if (!refreshToken) return "rejected"
  try {
    const pair = await ky
      .post(`${getBaseUrl()}/api/auth/refresh`, {
        json: { refresh_token: refreshToken },
        timeout: 10000,
        retry: 0,
      })
      .json<TokenPair>()
    useAuthStore.getState().setSession(pair)
    return "ok"
  } catch (err) {
    // Only an answer about the token itself ends the session. A lockout (429),
    // a 5xx or a dropped connection says nothing about whether it is valid.
    if (err instanceof HTTPError && err.response.status >= 400 && err.response.status < 500) {
      return err.response.status === 429 ? "unavailable" : "rejected"
    }
    return "unavailable"
  }
}

let refreshInFlight: Promise<RefreshResult> | null = null

/** The one refresh in the air, started if there is none. */
function sharedRefresh(): Promise<RefreshResult> {
  if (!refreshInFlight) {
    refreshInFlight = requestRefresh().finally(() => {
      refreshInFlight = null
    })
  }
  return refreshInFlight
}

/**
 * Get an access token to retry with after a 401 on `staleToken`.
 *
 * Single-flight: every caller that arrives while a refresh is running shares
 * that one request — the server issues a new refresh token each time, so two
 * parallel refreshes would race each other. Returns null when there is nothing
 * to retry with; if the refresh token was rejected the session is ended and
 * the browser sent to /login.
 */
export async function refreshAccessToken(staleToken: string | null): Promise<string | null> {
  // Someone else already refreshed (or the password form stored a new pair)
  // while this request was in the air: just use what is there.
  const current = getToken()
  if (current && current !== staleToken) return current
  // An agent without sign-in has no session to refresh or to end; its 401
  // (e.g. "no current identity" on the account routes) is just an answer.
  if (!useAuthStore.getState().authRequired) return null

  const result = await sharedRefresh()
  if (result === "ok") return getToken()
  if (result === "rejected") {
    // A newer pair may have been stored while the refresh was in the air —
    // the password form's, whose change is what made the old token stale.
    // That session is alive; only end the one that was actually rejected.
    const latest = getToken()
    if (latest && latest !== staleToken) return latest
    endSession()
  }
  return null
}

/**
 * True when a 401 is the agent refusing an unauthenticated caller, as opposed
 * to a route's own answer. Only the auth layer sends an `error` code.
 */
export async function demandsSignIn(response: Response): Promise<boolean> {
  if (response.status !== 401) return false
  try {
    const body = (await response.clone().json()) as { error?: unknown }
    return typeof body.error === "string"
  } catch {
    return false
  }
}

/**
 * The agent was entered without signing in, and now asks for credentials:
 * sign-in was switched on since. Send the user to the login form instead of
 * letting every poll collect another 401 against this IP's lockout budget.
 */
export async function endSessionIfSignInNowRequired(response: Response): Promise<boolean> {
  if (useAuthStore.getState().authRequired) return false
  if (!(await demandsSignIn(response))) return false
  endSession()
  return true
}

function bearerOf(request: Request): string | null {
  const header = request.headers.get("Authorization") ?? ""
  return header.startsWith("Bearer ") ? header.slice(7) : null
}

export function createApiClient() {
  return ky.create({
    prefix: getBaseUrl(),
    hooks: {
      beforeRequest: [
        ({ request }) => {
          const token = getToken()
          if (token) {
            request.headers.set("Authorization", `Bearer ${token}`)
          }
        },
      ],
      afterResponse: [
        async ({ request, response }) => {
          if (response.status !== 401) return
          if (AUTH_PATHS.some((path) => new URL(request.url).pathname.endsWith(path))) return
          if (await endSessionIfSignInNowRequired(response)) return
          const token = await refreshAccessToken(bearerOf(request))
          if (!token) return
          // Retried exactly once, outside this client: the bare `ky` has no
          // hooks, so a second 401 is returned as-is instead of looping.
          const retry = new Request(request)
          retry.headers.set("Authorization", `Bearer ${token}`)
          return ky(retry, {
            retry: 0,
            throwHttpErrors: false,
            timeout: REQUEST_TIMEOUT_MS,
          })
        },
      ],
    },
    timeout: REQUEST_TIMEOUT_MS,
    // No 429 here: it means this IP is locked out, and ky would otherwise sit
    // out the whole Retry-After before answering.
    retry: { limit: 2, methods: ["get"], statusCodes: [408, 413, 500, 502, 503, 504] },
  })
}

let _api: ReturnType<typeof ky.create> | null = null
let _apiBaseUrl: string | null = null

function api() {
  const baseUrl = getBaseUrl()
  if (!_api || _apiBaseUrl !== baseUrl) {
    _api = createApiClient()
    _apiBaseUrl = baseUrl
  }
  return _api
}

export function resetApiClient() {
  _api = null
}

/**
 * Human-readable reason from an error response. Auth errors and route errors
 * carry `detail` as a sentence; FastAPI's validation errors carry an array.
 */
export async function errorDetail(err: unknown, fallback: string): Promise<string> {
  if (!(err instanceof HTTPError)) return fallback
  // ky 2 consumes the error body itself and exposes the parsed JSON as `data`.
  if (typeof err.data !== "object" || err.data === null) return fallback
  const { detail } = err.data as { detail?: unknown }
  if (typeof detail === "string" && detail) return detail
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => (item && typeof item === "object" ? (item as { msg?: unknown }).msg : null))
      .filter((msg): msg is string => typeof msg === "string")
    if (messages.length) return messages.join("; ")
  }
  return fallback
}

/** "Try again in …" wait from a 429's Retry-After (seconds), or null. */
export function retryAfterText(response: Response): string | null {
  const seconds = Number(response.headers.get("Retry-After"))
  if (!Number.isFinite(seconds) || seconds <= 0) return null
  if (seconds < 60) {
    const n = Math.ceil(seconds)
    return `${n} ${n === 1 ? "second" : "seconds"}`
  }
  const n = Math.ceil(seconds / 60)
  return `${n} ${n === 1 ? "minute" : "minutes"}`
}

export interface SettingsFailure {
  message: string
  /** The reason for each refused field, by its path in the namespace. */
  fields: Record<string, string>
}

/** Why a settings change was refused: a 422 carries `{detail: {message, errors}}`. */
export async function settingsFailure(
  err: unknown,
  namespace: string,
  fallback: string,
): Promise<SettingsFailure> {
  if (err instanceof HTTPError && typeof err.data === "object" && err.data !== null) {
    const { detail } = err.data as { detail?: unknown }
    if (detail && typeof detail === "object" && !Array.isArray(detail)) {
      const { message, errors } = detail as { message?: unknown; errors?: Record<string, unknown> }
      const prefix = `${namespace}.`
      return {
        message: typeof message === "string" && message ? message : fallback,
        fields: Object.fromEntries(
          // Some reasons name the full stored key, others the path in the namespace.
          Object.entries(errors ?? {}).map(([key, why]) => [
            key.startsWith(prefix) ? key.slice(prefix.length) : key,
            String(why),
          ]),
        ),
      }
    }
  }
  return { message: await errorDetail(err, fallback), fields: {} }
}

function settingsPath(scope: SettingsScope, namespace: string): string {
  const base = scope === "app" ? "api/settings/app" : "api/me/settings"
  return `${base}/${encodeURIComponent(namespace)}`
}

export const pincer = {
  health: () => api().get("api/health").json<HealthResponse>(),
  status: () => api().get("api/status").json<AgentStatus>(),

  /** Health of an agent that is not (yet) the configured one. Public route. */
  healthAt: (baseUrl: string) =>
    ky.get(`${trimUrl(baseUrl)}/api/health`, { timeout: 10000, retry: 0 }).json<HealthResponse>(),

  // ── Auth & own account ──
  /** Sign in with an identity's name or email. Never goes through the
   *  refreshing client: a 401 here means wrong credentials, nothing else. */
  login: (baseUrl: string, identifier: string, password: string) =>
    ky
      .post(`${trimUrl(baseUrl)}/api/auth/login`, {
        json: { identifier, password },
        timeout: 10000,
        retry: 0,
      })
      .json<TokenPair>(),
  /** End the session on the server so its tokens are dead, not just
   *  forgotten here. Best effort: signing out locally must never fail. */
  logout: async () => {
    const token = getToken()
    if (!token) return
    const post = (accessToken: string) =>
      ky.post(`${getBaseUrl()}/api/auth/logout`, {
        headers: { Authorization: `Bearer ${accessToken}` },
        timeout: 5000,
        retry: 0,
        throwHttpErrors: false,
      })
    try {
      const response = await post(token)
      if (response.status !== 401) return
      // The access token ran out while the tab sat idle, but the refresh
      // token is still good for days: without a fresh access token the
      // session would outlive this sign-out. Not `refreshAccessToken` — a
      // rejected refresh means the session is already dead, which is the goal.
      if ((await sharedRefresh()) !== "ok") return
      const fresh = getToken()
      if (fresh) await post(fresh)
    } catch {
      /* offline or unreachable: the local sign-out still happens */
    }
  },
  me: () => api().get("api/identity/me").json<Me>(),
  /** Invalidates every token issued so far — store the returned pair. */
  changePassword: (currentPassword: string, newPassword: string) =>
    api()
      .put("api/identity/me/password", {
        json: { current_password: currentPassword, new_password: newPassword },
      })
      .json<TokenPair>(),
  apiKey: () => api().get("api/identity/me/api-key").json<ApiKeyInfo>(),
  /** The full key is in this response only. `force` replaces an existing key. */
  createApiKey: (force = false) =>
    api()
      .post(`api/identity/me/api-key${force ? "?force=true" : ""}`)
      .json<ApiKeyCreated>(),
  listenTicket: (callSid: string) =>
    api()
      .post(`api/voice/listen/${encodeURIComponent(callSid)}/ticket`)
      .json<ListenTicket>(),

  costsToday: () => api().get("api/costs/today").json<CostsToday>(),
  costsHistory: (days = 30) =>
    api().get(`api/costs/history?days=${days}`).json<CostsHistory>(),
  costsByTool: (days = 7) =>
    api().get(`api/costs/by-tool?days=${days}`).json<CostsByTool>(),
  costsByModel: (days = 7) =>
    api().get(`api/costs/by-model?days=${days}`).json<CostsByModel>(),

  audit: (params?: Record<string, string>) => {
    const query = params ? `?${new URLSearchParams(params).toString()}` : ""
    return api().get(`api/audit${query}`).json<AuditResponse>()
  },
  auditStats: () => api().get("api/audit/stats").json<AuditStats>(),

  conversations: (params?: Record<string, string>) => {
    const query = params ? `?${new URLSearchParams(params).toString()}` : ""
    return api().get(`api/conversations${query}`).json<ConversationsResponse>()
  },
  conversation: (id: string) =>
    api().get(`api/conversations/${id}`).json<Conversation>(),

  identities: (params?: Record<string, string>) => {
    const query = params ? `?${new URLSearchParams(params).toString()}` : ""
    return api().get(`api/identity${query}`).json<IdentityListResponse>()
  },
  identity: (id: string) => api().get(`api/identity/${id}`).json<Identity>(),

  schedules: (params?: Record<string, string>) => {
    const query = params ? `?${new URLSearchParams(params).toString()}` : ""
    return api().get(`api/schedules${query}`).json<ScheduledTasksResponse>()
  },

  skills: () => api().get("api/skills").json<SkillsResponse>(),
  skill: (name: string) => api().get(`api/skills/${encodeURIComponent(name)}`).json<SkillDetail>(),

  /** Every settings namespace of a scope, with the fields that scope may set. */
  settingsSchema: (scope: SettingsScope) =>
    api().get(`api/settings/schema?scope=${scope}`).json<SettingsSchema>(),
  settingsView: (scope: SettingsScope, namespace: string) =>
    api().get(settingsPath(scope, namespace)).json<SettingsView>(),
  /** Only the changed fields; `null` resets one. */
  updateSettings: (scope: SettingsScope, namespace: string, patch: Record<string, unknown>) =>
    api().patch(settingsPath(scope, namespace), { json: patch }).json<SettingsView>(),

  /** Also starts a pairing when no account is linked. No retry: each attempt may wait 15 s for a code. */
  whatsappAuthorization: () =>
    api().get("api/settings/channels/whatsapp", { retry: 0 }).json<WhatsAppAuthorization>(),

  doctor: () => api().get("api/doctor").json<DoctorReport>(),

  integrations: () => api().get("api/integrations").json<IntegrationsResponse>(),
  integration: (slug: string) =>
    api().get(`api/integrations/${slug}`).json<IntegrationDetail>(),

  // ── Voice Ops (Sprint 9) ──
  opsSignals: () => api().get("api/ops/signals").json<GoldenSignals>(),
  opsAlerts: () => api().get("api/ops/alerts").json<OpsAlert[]>(),
  opsSlo: () => api().get("api/ops/slo").json<SLOReport>(),
  opsFailures: (hours = 168) =>
    api().get(`api/ops/failures?hours=${hours}`).json<FailureBreakdown>(),
  opsCanary: (limit = 20) =>
    api().get(`api/ops/canary?limit=${limit}`).json<CanaryRun[]>(),
  voiceCalls: (limit = 50) =>
    api().get(`api/voice/calls?limit=${limit}`).json<VoiceCallSummary[]>(),
  voiceActive: () => api().get("api/voice/active").json<VoiceActiveCall[]>(),
  /** Places a REAL phone call to PINCER_VOICE_CANARY_NUMBER. */
  triggerCanary: () => api().post("api/ops/canary").json<CanaryTriggerResult>(),

  // ── Telephony telemetry ──
  telephonyOverview: (params: Record<string, string>) =>
    api().get(`api/telephony/overview?${new URLSearchParams(params)}`).json<TelephonyOverview>(),
  telephonyCalls: (params: Record<string, string>) =>
    api().get(`api/telephony/calls?${new URLSearchParams(params)}`).json<TelephonyCallList>(),
  telephonyCall: (ref: string) =>
    api().get(`api/telephony/calls/${encodeURIComponent(ref)}`).json<TelephonyCallDetail>(),
  telephonyCallEvents: (ref: string) =>
    api().get(`api/telephony/calls/${encodeURIComponent(ref)}/events`).json<TelephonyEvent[]>(),
  telephonyCallSpans: (ref: string) =>
    api().get(`api/telephony/calls/${encodeURIComponent(ref)}/spans`).json<TelephonySpan[]>(),
  telephonySlowestTurns: (params: Record<string, string>) =>
    api().get(`api/telephony/turns/slowest?${new URLSearchParams(params)}`).json<TelephonyTurn[]>(),
  telephonyAlerts: () => api().get("api/telephony/alerts").json<TelephonyAlert[]>(),
  telephonyHealth: () => api().get("api/telephony/health").json<TelephonyHealth>(),
  telephonyMetricDefinitions: () =>
    api().get("api/telephony/metrics").json<TelephonyMetricDefinition[]>(),
}
