import { vi } from "vitest"
import type { SettingsFieldView, SettingsSchema, SettingsView } from "@/api/types"

export const BASE = "http://agent.test"

const server = {
  imap_host: { type: "string", title: "Imap Host", description: "IMAP server host" },
  imap_port: { type: "integer", title: "Imap Port", minimum: 1, maximum: 65535 },
  imap_allow_insecure: { type: "boolean", title: "Allow insecure connection (IMAP)" },
}

/** As `GET /api/settings/schema` answers, cut to a few fields of `tools.email`. */
export const appSchema: SettingsSchema = {
  type: "object",
  properties: {
    tools: {
      type: "object",
      properties: {
        email: {
          type: "object",
          title: "EmailSettings",
          "x-pincer-namespace": "tools.email",
          properties: {
            ...server,
            imap_host: { ...server.imap_host, "x-pincer-env": ["PINCER_EMAIL_IMAP_HOST"] },
          },
        },
      },
    },
  },
}

export const userSchema: SettingsSchema = {
  type: "object",
  properties: {
    tools: {
      type: "object",
      properties: {
        email: {
          type: "object",
          title: "EmailSettings",
          "x-pincer-namespace": "tools.email",
          properties: {
            accounts: {
              type: "object",
              "x-pincer-default-entry": "primary",
              additionalProperties: {
                type: "object",
                properties: {
                  ...server,
                  username: { type: "string", title: "Username" },
                  password: { type: "string", title: "Password", writeOnly: true },
                },
              },
            },
          },
        },
      },
    },
  },
}

export const appView: SettingsView = {
  namespace: "tools.email",
  values: {
    imap_host: at("mail.example.com", "app"),
    imap_port: at(993),
    imap_allow_insecure: at(false),
  },
  inherited: {
    imap_host: at("env.example.com", "env"),
    imap_port: at(993),
    imap_allow_insecure: at(false),
  },
  missing: [],
}

const inheritedAccount = {
  imap_host: at("mail.example.com", "app"),
  imap_port: at(993),
  imap_allow_insecure: at(false),
  username: at(""),
  password: at({ set: false }),
}

/** An identity that has no mailbox yet. */
export const emptyUserView: SettingsView = {
  namespace: "tools.email",
  values: { accounts: {} },
  inherited: { accounts: { primary: inheritedAccount } },
  missing: [],
}

export const userView: SettingsView = {
  ...emptyUserView,
  values: {
    accounts: {
      primary: {
        ...inheritedAccount,
        username: at("alice", "user"),
        password: at({ set: true }, "user"),
      },
    },
  },
}

export function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  })
}

function at(value: unknown, source: SettingsFieldView["source"] = "default") {
  return { value, source }
}

type Answer = (body: unknown) => Response

/** Stub `fetch` with the given routes (`"GET /api/…"`); any other is a 404, as on the agent. */
export function stubAgent(routes: Record<string, Answer>) {
  const calls: { route: string; body: unknown }[] = []
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = input instanceof Request ? input : new Request(input, init)
      const { pathname, search } = new URL(request.url)
      const route = `${request.method} ${pathname}${search}`
      const body = request.method === "PATCH" ? await request.clone().json() : undefined
      calls.push({ route, body })
      return routes[route]?.(body) ?? json(404, { detail: "Not Found" })
    }),
  )
  return {
    routes,
    asked: (route: string) => calls.filter((call) => call.route === route),
  }
}
