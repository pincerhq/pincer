import { describe, expect, it } from "vitest"
import { changeOf, fieldState, namespacesOf, toPatch, type SettingsField } from "./settings"
import { appSchema, appView, userSchema } from "@/test/settingsApi"

const field = (path: string, kind: SettingsField["kind"]): SettingsField => ({
  path,
  kind,
  label: path,
  env: [],
})

describe("namespacesOf", () => {
  it("finds nested namespaces and splits off collections", () => {
    const [app] = namespacesOf(appSchema)
    expect(app.namespace).toBe("tools.email")
    expect(app.fields.map((f) => f.path)).toContain("imap_port")

    const [user] = namespacesOf(userSchema)
    expect(user.fields).toEqual([])
    expect(user.collections[0].fields.map((f) => f.path)).toContain("accounts.primary.username")
  })

  it("reads a nullable field as its type, and does not guess at a list", () => {
    const [ns] = namespacesOf({
      "x-pincer-namespace": "x",
      properties: {
        limit: { anyOf: [{ type: "integer", minimum: 1 }, { type: "null" }] },
        names: { type: "array" },
      },
    })
    expect(ns.fields).toMatchObject([
      { path: "limit", kind: "integer", minimum: 1 },
      { path: "names", kind: "unsupported" },
    ])
  })
})

describe("changeOf", () => {
  const change = (f: SettingsField, edit: Parameters<typeof changeOf>[2]) =>
    changeOf(f, fieldState(f, appView, "app"), edit)

  it("resets an own value when its box is emptied, and only then", () => {
    expect(change(field("imap_host", "string"), { value: "" })).toEqual({ kind: "set", value: null })
    expect(change(field("imap_port", "integer"), { value: "" })).toEqual({ kind: "none" })
    expect(change(field("imap_port", "integer"), { reset: true })).toEqual({ kind: "none" })
  })

  it("sees no change in a value typed or toggled back", () => {
    expect(change(field("imap_host", "string"), { value: "mail.example.com" }).kind).toBe("none")
    expect(change(field("imap_allow_insecure", "boolean"), { value: false }).kind).toBe("none")
  })

  it("refuses what is not a whole number", () => {
    expect(change(field("imap_port", "integer"), { value: "1.5" }).kind).toBe("invalid")
    expect(change(field("imap_port", "integer"), { value: "-" }).kind).toBe("invalid")
  })
})

it("toPatch nests paths", () => {
  expect(toPatch({ a: 1, "b.c.d": null, "b.c.e": "x" })).toEqual({
    a: 1,
    b: { c: { d: null, e: "x" } },
  })
})
