import { render, screen, waitFor } from "@testing-library/react"
import userEvent from "@testing-library/user-event"
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest"
import { QueryClient, QueryClientProvider } from "@tanstack/react-query"
import { SettingsSections } from "./SettingsSections"
import { resetApiClient } from "@/api/client"
import type { SettingsScope } from "@/api/types"
import { useAuthStore } from "@/stores/auth"
import {
  appSchema,
  appView,
  BASE,
  emptyUserView,
  json,
  stubAgent,
  userSchema,
  userView,
} from "@/test/settingsApi"

const APP_SCHEMA = "GET /api/settings/schema?scope=app"
const APP_VIEW = "GET /api/settings/app/tools.email"
const APP_SAVE = "PATCH /api/settings/app/tools.email"
const USER_SCHEMA = "GET /api/settings/schema?scope=user"
const USER_VIEW = "GET /api/me/settings/tools.email"
const USER_SAVE = "PATCH /api/me/settings/tools.email"

function renderScope(scope: SettingsScope) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SettingsSections scope={scope} />
    </QueryClientProvider>,
  )
  return userEvent.setup()
}

const save = () => screen.getByRole("button", { name: "Save changes" })

beforeEach(() => {
  localStorage.clear()
  useAuthStore.getState().logout()
  useAuthStore.getState().setApiUrl(BASE)
  useAuthStore.getState().setSession({
    access_token: "access-1",
    refresh_token: "refresh-1",
    token_type: "bearer",
    expires_in: 1800,
    pincer_user_id: "alice",
  })
  resetApiClient()
})
afterEach(() => {
  vi.unstubAllGlobals()
})

describe("app settings", () => {
  const routes = () => ({
    [APP_SCHEMA]: () => json(200, appSchema),
    [APP_VIEW]: () => json(200, appView),
    [APP_SAVE]: () => json(200, appView),
  })

  it("shows own values, and inherited ones as placeholders with their source", async () => {
    stubAgent(routes())
    renderScope("app")

    expect(await screen.findByLabelText("IMAP Host")).toHaveValue("mail.example.com")
    expect(screen.getByLabelText("IMAP Port")).toHaveValue("")
    expect(screen.getByLabelText("IMAP Port")).toHaveAttribute("placeholder", "993")
    expect(screen.getByText("PINCER_EMAIL_IMAP_HOST")).toBeInTheDocument()
    expect(save()).toBeDisabled()
  })

  it("saves only what changed and shows the answer", async () => {
    const agent = stubAgent({
      ...routes(),
      [APP_SAVE]: () =>
        json(200, {
          ...appView,
          values: { ...appView.values, imap_port: { value: 1993, source: "app" } },
        }),
    })
    const user = renderScope("app")

    await user.type(await screen.findByLabelText("IMAP Port"), "1993")
    await user.click(screen.getByRole("switch", { name: "Allow insecure connection (IMAP)" }))
    await user.click(save())

    await waitFor(() => expect(save()).toBeDisabled())
    expect(agent.asked(APP_SAVE)[0].body).toEqual({ imap_port: 1993, imap_allow_insecure: true })
    expect(screen.getByLabelText("IMAP Port")).toHaveValue("1993")
    // The edit is gone: the switch follows the answer again.
    expect(screen.getByRole("switch")).not.toBeChecked()
  })

  it("resets an own value to what it inherits", async () => {
    const agent = stubAgent(routes())
    const user = renderScope("app")

    await user.click(await screen.findByRole("button", { name: "Reset IMAP Host" }))
    expect(screen.getByLabelText("IMAP Host")).toHaveValue("")
    expect(screen.getByLabelText("IMAP Host")).toHaveAttribute("placeholder", "env.example.com")
    await user.click(save())

    await waitFor(() => expect(agent.asked(APP_SAVE)).toHaveLength(1))
    expect(agent.asked(APP_SAVE)[0].body).toEqual({ imap_host: null })
  })

  it("says that emptying an own value resets it", async () => {
    stubAgent(routes())
    const user = renderScope("app")

    const host = await screen.findByLabelText("IMAP Host")
    expect(host).toHaveAccessibleDescription(/Set here/)
    await user.clear(host)
    expect(host).toHaveAccessibleDescription(/Will be reset on save/)
    await user.type(host, "mail.example.com")
    expect(host).toHaveAccessibleDescription(/Set here/)
  })

  it.each([
    ["env", "Stored: Set by an environment variable", false],
    ["app", "Stored", true],
  ])("shows where a secret from %s is stored", async (source, text, clearable) => {
    stubAgent({
      [APP_SCHEMA]: () =>
        json(200, {
          "x-pincer-namespace": "tools.email",
          properties: { password: { type: "string", title: "Password", writeOnly: true } },
        }),
      [APP_VIEW]: () =>
        json(200, {
          namespace: "tools.email",
          values: { password: { value: { set: true }, source } },
          inherited: { password: { value: { set: source === "env" }, source: "env" } },
          missing: [],
        }),
    })
    renderScope("app")

    expect(await screen.findByLabelText("Password")).toHaveAccessibleDescription(text)
    expect(screen.queryAllByRole("button", { name: "Clear Password" })).toHaveLength(
      clearable ? 1 : 0,
    )
  })

  it("does not send a number out of bounds", async () => {
    stubAgent(routes())
    const user = renderScope("app")

    await user.type(await screen.findByLabelText("IMAP Port"), "70000")
    expect(screen.getByText("Enter a whole number from 1 to 65535.")).toBeInTheDocument()
    expect(save()).toBeDisabled()
  })

  it.each([401, 403])("explains a %i without offering a retry", async (status) => {
    stubAgent({ [APP_SCHEMA]: () => json(status, { detail: "No" }) })
    renderScope("app")

    expect(await screen.findByText(/need an admin who is signed in/)).toBeInTheDocument()
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument()
  })

  it("shows any other failure and loads on retry", async () => {
    const agent = stubAgent({
      ...routes(),
      [APP_SCHEMA]: () => json(404, { detail: "Not Found" }),
    })
    const user = renderScope("app")

    expect(await screen.findByRole("alert")).toHaveTextContent("Not Found")
    agent.routes[APP_SCHEMA] = () => json(200, appSchema)
    await user.click(screen.getByRole("button", { name: "Retry" }))
    expect(await screen.findByLabelText("IMAP Host")).toBeInTheDocument()
  })
})

describe("user settings", () => {
  const routes = (view = userView) => ({
    [USER_SCHEMA]: () => json(200, userSchema),
    [USER_VIEW]: () => json(200, view),
    [USER_SAVE]: () => json(200, userView),
  })

  it("sets up a first account, nested under its default entry", async () => {
    const agent = stubAgent(routes(emptyUserView))
    const user = renderScope("user")

    expect(await screen.findByText("Not set up yet.")).toBeInTheDocument()
    expect(screen.getByLabelText("IMAP Host")).toHaveAttribute("placeholder", "mail.example.com")
    await user.type(screen.getByLabelText("Username"), "alice")
    await user.type(screen.getByLabelText("Password"), "pw")
    await user.click(save())

    await waitFor(() => expect(screen.queryByText("Not set up yet.")).not.toBeInTheDocument())
    expect(agent.asked(USER_SAVE)[0].body).toEqual({
      accounts: { primary: { username: "alice", password: "pw" } },
    })
    expect(screen.getByLabelText("Password")).toHaveValue("")
  })

  it("keeps a stored password it never shows, and clears it on request", async () => {
    const agent = stubAgent(routes())
    const user = renderScope("user")

    expect(await screen.findByText("Stored")).toBeInTheDocument()
    expect(screen.getByLabelText("Password")).toHaveValue("")
    await user.type(screen.getByLabelText("Username"), "2")
    await user.click(save())
    await waitFor(() => expect(agent.asked(USER_SAVE)).toHaveLength(1))
    expect(agent.asked(USER_SAVE)[0].body).toEqual({ accounts: { primary: { username: "alice2" } } })

    await user.click(await screen.findByRole("button", { name: "Clear Password" }))
    await user.click(save())
    await waitFor(() => expect(agent.asked(USER_SAVE)).toHaveLength(2))
    expect(agent.asked(USER_SAVE)[1].body).toEqual({ accounts: { primary: { password: null } } })
  })

  it("shows a refusal by its field and keeps what was typed", async () => {
    stubAgent({
      ...routes(),
      [USER_SAVE]: () =>
        json(422, {
          detail: {
            message: "Secret settings cannot be saved",
            // The full stored key, as the encryption layer names it.
            errors: { "tools.email.accounts.primary.password": "no encryption key" },
          },
        }),
    })
    const user = renderScope("user")

    await user.type(await screen.findByLabelText("Password"), "pw")
    await user.click(save())

    expect(await screen.findByRole("alert")).toHaveTextContent("Secret settings cannot be saved")
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(/no encryption key/)
    expect(screen.getByLabelText("Password")).toHaveValue("pw")
  })

  it("removes an entry only after a confirmation", async () => {
    const agent = stubAgent(routes())
    const user = renderScope("user")

    await user.click(await screen.findByRole("button", { name: "Remove these settings" }))
    expect(agent.asked(USER_SAVE)).toHaveLength(0)
    await user.click(screen.getByRole("button", { name: "Remove" }))
    await waitFor(() => expect(agent.asked(USER_SAVE)).toHaveLength(1))
    expect(agent.asked(USER_SAVE)[0].body).toEqual({ accounts: { primary: null } })
  })
})
