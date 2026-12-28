import { act, render, screen } from "@testing-library/react"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { SettingsPage } from "./Settings"
import { resetApiClient } from "@/api/client"
import { useAuthStore } from "@/stores/auth"

const CODE = "data:image/png;base64,QUJD"
const waiting = { status: 404, message: "Not authorized", code: CODE, ttl: 57 }
const connecting = { status: 202, message: "Connecting", code: null, ttl: null }
const linked = { status: 200, message: "ok", code: null, ttl: null }

/** A status of 0 is a dropped connection. */
type Answer = [status: number, body: unknown]

/** `/api/settings/channels/whatsapp` answers in order (the last one repeats); nothing else exists. */
function stubAgent(...answers: Answer[]) {
  const asked = { count: 0 }
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const request = input instanceof Request ? input : new Request(input, init)
      const isWhatsApp = new URL(request.url).pathname === "/api/settings/channels/whatsapp"
      const [status, body] = isWhatsApp
        ? answers[Math.min(asked.count++, answers.length - 1)]
        : [404, { detail: "Not Found" }]
      if (status === 0) throw new TypeError("Failed to fetch")
      return new Response(JSON.stringify(body), {
        status,
        headers: { "Content-Type": "application/json" },
      })
    }),
  )
  return asked
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SettingsPage />
    </QueryClientProvider>,
  )
}

const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

describe("SettingsPage: WhatsApp", () => {
  beforeEach(() => {
    vi.useFakeTimers()
    localStorage.clear()
    useAuthStore.getState().logout()
    useAuthStore.getState().setApiUrl("http://agent.test")
    resetApiClient()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it("shows the QR code and its countdown although the settings themselves cannot load", async () => {
    stubAgent([200, waiting])
    renderPage()
    await advance(100)

    expect(screen.getByAltText("WhatsApp QR code")).toHaveAttribute("src", CODE)
    expect(screen.getByText(/Unable to load settings/)).toBeInTheDocument()
    expect(screen.getByText("New code in 57s")).toBeInTheDocument()
    await advance(2000)
    expect(screen.getByText("New code in 55s")).toBeInTheDocument()
  })

  it("follows new codes, then the scan, the login and a later unlink", async () => {
    const next = "data:image/png;base64,REVG"
    stubAgent(
      [200, waiting],
      [200, { ...waiting, code: next, ttl: 20 }],
      [200, connecting],
      [200, linked],
      [200, waiting],
    )
    renderPage()
    await advance(100)
    await advance(3100)
    expect(screen.getByAltText("WhatsApp QR code")).toHaveAttribute("src", next)

    await advance(3100)
    expect(screen.getByText("Linked, connecting…")).toBeInTheDocument()

    await advance(3100)
    expect(screen.getByText("Linked")).toBeInTheDocument()
    expect(screen.queryByAltText("WhatsApp QR code")).not.toBeInTheDocument()

    await advance(15_100)
    expect(screen.getByAltText("WhatsApp QR code")).toBeInTheDocument()
  })

  it("keeps the code through a dropped poll", async () => {
    const next = "data:image/png;base64,REVG"
    stubAgent([200, waiting], [0, null], [200, { ...waiting, code: next }])
    renderPage()
    await advance(100)
    await advance(3100)
    expect(screen.getByAltText("WhatsApp QR code")).toHaveAttribute("src", CODE)
    await advance(3100)
    expect(screen.getByAltText("WhatsApp QR code")).toHaveAttribute("src", next)
  })

  it("says so when several polls in a row fail, and recovers by itself", async () => {
    stubAgent([200, waiting], [0, null], [0, null], [0, null], [200, waiting])
    renderPage()
    await advance(100)
    await advance(6100)
    expect(screen.getByAltText("WhatsApp QR code")).toBeInTheDocument()
    await advance(3000)
    expect(screen.queryByAltText("WhatsApp QR code")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument()

    await advance(3100)
    expect(screen.getByAltText("WhatsApp QR code")).toBeInTheDocument()
  })

  it("drops an expired code at the first failed poll", async () => {
    stubAgent([200, { ...waiting, ttl: 2 }], [0, null])
    renderPage()
    await advance(100)
    expect(screen.getByAltText("WhatsApp QR code")).toBeInTheDocument()
    await advance(3100)
    expect(screen.queryByAltText("WhatsApp QR code")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument()
  })

  it("does not say Linked for long while the agent is unreachable", async () => {
    stubAgent([200, linked], [0, null])
    renderPage()
    await advance(100)
    await advance(30_100)
    expect(screen.getByText("Linked")).toBeInTheDocument()
    await advance(15_100)
    expect(screen.queryByText("Linked")).not.toBeInTheDocument()
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument()
  })

  it.each<[number, string, RegExp]>([
    [401, "No authenticated identity", /needs an admin who is signed in/],
    [403, "This action requires an admin identity", /needs an admin who is signed in/],
    [409, "WhatsApp is not enabled", /WhatsApp is not enabled/],
  ])("explains a %i without offering a retry", async (status, detail, text) => {
    stubAgent([status, { detail }])
    renderPage()
    await advance(100)

    expect(screen.getByText(text)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument()
  })

  it("shows why there is no code, once, and asks again on request", async () => {
    const asked = stubAgent([503, { detail: "client_outdated: upgrade neonize" }], [200, waiting])
    renderPage()
    await advance(100)
    expect(screen.getByText("client_outdated: upgrade neonize")).toBeInTheDocument()
    await advance(30_000)
    expect(asked.count).toBe(1)

    act(() => screen.getByRole("button", { name: "Try again" }).click())
    await advance(100)
    expect(screen.getByAltText("WhatsApp QR code")).toBeInTheDocument()
  })
})
