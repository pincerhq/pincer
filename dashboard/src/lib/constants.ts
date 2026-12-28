export const ROUTES = {
  DASHBOARD: "/",
  COSTS: "/costs",
  CONVERSATIONS: "/conversations",
  AUDIT: "/audit",
  SCHEDULES: "/schedules",
  VOICE_OPS: "/voice-ops",
  TELEPHONY: "/telephony",
  TELEPHONY_LATENCY: "/telephony/latency",
  TELEPHONY_RELIABILITY: "/telephony/reliability",
  TELEPHONY_ALERTS: "/telephony/alerts",
  TELEPHONY_CALLS: "/telephony/calls",
  TELEPHONY_CALL: "/telephony/calls/:callRef",
  SKILLS: "/skills",
  SKILL: "/skills/:name",
  INTEGRATIONS: "/integrations",
  INTEGRATION: "/integrations/:slug",
  DOCTOR: "/doctor",
  SETTINGS: "/settings",
  ACCOUNT: "/account",
  LOGIN: "/login",
} as const

export const CHART_COLORS = {
  primary: "#10b981",
  secondary: "#6366f1",
  tertiary: "#f59e0b",
  quaternary: "#ec4899",
  quinary: "#8b5cf6",
} as const

export const CHART_PALETTE = [
  CHART_COLORS.primary,
  CHART_COLORS.secondary,
  CHART_COLORS.tertiary,
  CHART_COLORS.quaternary,
  CHART_COLORS.quinary,
]

export const CHART_THEME = {
  grid: { stroke: "rgba(255,255,255,0.04)" },
  axis: { stroke: "rgba(255,255,255,0.1)", fontSize: 11, fill: "#888" },
  tooltip: {
    backgroundColor: "#1a1a1a",
    border: "1px solid rgba(255,255,255,0.1)",
    borderRadius: 8,
  },
} as const

export const REFETCH_INTERVALS = {
  STATUS: 10_000,
  COSTS: 15_000,
  AUDIT: 15_000,
  CONVERSATIONS: 15_000,
  SKILLS: 15_000,
  SCHEDULES: 15_000,
  // Voice Ops: golden signals drive an on-call decision, so they refresh fast.
  VOICE_OPS: 15_000,
  // Telephony: a latency regression is watched live during a deploy.
  TELEPHONY: 15_000,
  // While a WhatsApp QR code is shown: a scan should show up right away.
  WHATSAPP_PAIRING: 3_000,
  WHATSAPP_CONNECTED: 15_000,
} as const

export const CHANNEL_COLORS: Record<string, string> = {
  telegram: "#2AABEE",
  whatsapp: "#25D366",
  discord: "#5865F2",
  signal: "#3A76F0",
  teams: "#6264A7",
  web: "#888888",
  cli: "#888888",
}
