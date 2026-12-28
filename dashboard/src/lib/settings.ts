import type {
  SettingsFieldView,
  SettingsSchema,
  SettingsScope,
  SettingsValues,
  SettingsView,
} from "@/api/types"

export type FieldKind = "boolean" | "integer" | "number" | "string" | "secret" | "unsupported"

export interface SettingsField {
  /** Path in the namespace, as values, `missing` and errors name it: `accounts.primary.username`. */
  path: string
  kind: FieldKind
  label: string
  description?: string
  minimum?: number
  maximum?: number
  /** Env vars that set it (app scope only). */
  env: string[]
}

export interface SettingsCollection {
  name: string
  /** The one entry the dashboard edits: the collection's default. */
  entryId: string
  fields: SettingsField[]
}

export interface SettingsNamespace {
  namespace: string
  fields: SettingsField[]
  collections: SettingsCollection[]
}

/** What the person did to a field since it was last saved. */
export type Edit = { value: string | boolean } | { reset: true }

export type Change =
  | { kind: "none" }
  | { kind: "set"; value: unknown }
  | { kind: "invalid"; reason: string }

const NONE: Change = { kind: "none" }

// ── schema ──

function kindOf(schema: SettingsSchema): FieldKind {
  if (schema.writeOnly) return "secret"
  switch (schema.type) {
    case "boolean":
    case "integer":
    case "number":
    case "string":
      return schema.type
    default:
      return "unsupported"
  }
}

function fieldOf(name: string, path: string, raw: SettingsSchema): SettingsField {
  // A nullable field (`int | None`) is its one non-null branch.
  const branches = raw.anyOf?.filter((branch) => branch.type !== "null") ?? []
  const schema = branches.length === 1 ? { ...branches[0], ...raw } : raw
  return {
    path,
    kind: kindOf(schema),
    label: (schema.title ?? name).replace(/\b(imap|smtp|api|url)\b/gi, (s) => s.toUpperCase()),
    description: schema.description,
    minimum: schema.minimum,
    maximum: schema.maximum,
    env: schema["x-pincer-env"] ?? [],
  }
}

function namespaceOf(namespace: string, schema: SettingsSchema): SettingsNamespace {
  const out: SettingsNamespace = { namespace, fields: [], collections: [] }
  for (const [name, child] of Object.entries(schema.properties ?? {})) {
    const entryId = child["x-pincer-default-entry"]
    const entry = child.additionalProperties
    if (entryId && typeof entry === "object") {
      out.collections.push({
        name,
        entryId,
        fields: Object.entries(entry.properties ?? {}).map(([field, node]) =>
          fieldOf(field, `${name}.${entryId}.${field}`, node),
        ),
      })
    } else {
      out.fields.push(fieldOf(name, name, child))
    }
  }
  return out
}

/** The namespaces in a schema tree (`tools` → `email`), in the backend's order. */
export function namespacesOf(schema: SettingsSchema): SettingsNamespace[] {
  const namespace = schema["x-pincer-namespace"]
  if (namespace) return [namespaceOf(namespace, schema)]
  return Object.values(schema.properties ?? {}).flatMap(namespacesOf)
}

// ── values ──

function fieldAt(values: SettingsValues, path: string): SettingsFieldView | undefined {
  let node: unknown = values
  for (const part of path.split(".")) node = (node as Record<string, unknown> | undefined)?.[part]
  return node as SettingsFieldView | undefined
}

export function hasEntry(view: SettingsView, collection: SettingsCollection): boolean {
  return collection.entryId in (view.values[collection.name] ?? {})
}

export interface FieldState {
  /** The value in effect and its source. */
  current: SettingsFieldView | undefined
  /** What it falls back to without this scope's own value. */
  inherited: SettingsFieldView | undefined
  /** Whether this scope sets it itself. */
  own: boolean
}

export function fieldState(
  field: SettingsField,
  view: SettingsView,
  scope: SettingsScope,
): FieldState {
  const inherited = fieldAt(view.inherited, field.path)
  // An entry that does not exist yet is only listed under `inherited`.
  const current = fieldAt(view.values, field.path) ?? inherited
  return { current, inherited, own: current?.source === scope }
}

export function asText(value: unknown): string {
  if (value === null || value === undefined) return ""
  return typeof value === "object" ? JSON.stringify(value) : String(value)
}

export function isSecretSet(view: SettingsFieldView | undefined): boolean {
  return (view?.value as { set?: boolean } | undefined)?.set === true
}

// ── changes ──

function numberProblem(field: SettingsField, text: string): string | null {
  const value = Number(text)
  const { minimum: min, maximum: max } = field
  const valid =
    Number.isFinite(value) &&
    (field.kind !== "integer" || Number.isInteger(value)) &&
    (min === undefined || value >= min) &&
    (max === undefined || value <= max)
  if (valid) return null
  const noun = field.kind === "integer" ? "a whole number" : "a number"
  if (min !== undefined && max !== undefined) return `Enter ${noun} from ${min} to ${max}.`
  if (min !== undefined) return `Enter ${noun} of at least ${min}.`
  if (max !== undefined) return `Enter ${noun} of at most ${max}.`
  return `Enter ${noun}.`
}

/** What saving `edit` sends for a field. */
export function changeOf(field: SettingsField, state: FieldState, edit: Edit | undefined): Change {
  if (!edit) return NONE
  const reset: Change = state.own ? { kind: "set", value: null } : NONE
  if ("reset" in edit) return reset
  const { value } = edit
  if (typeof value === "boolean") {
    return value === Boolean(state.current?.value) ? NONE : { kind: "set", value }
  }
  // An empty password box keeps the stored one; Clear removes it.
  if (field.kind === "secret") return value === "" ? NONE : { kind: "set", value }
  if (state.own && value === asText(state.current?.value)) return NONE
  // Emptying a box brings back what the field inherits.
  if (value.trim() === "") return reset
  if (field.kind === "integer" || field.kind === "number") {
    const reason = numberProblem(field, value)
    if (reason) return { kind: "invalid", reason }
    const number = Number(value)
    return state.own && number === state.current?.value ? NONE : { kind: "set", value: number }
  }
  return { kind: "set", value }
}

/** `{"accounts.primary.username": "a"}` → `{accounts: {primary: {username: "a"}}}`. */
export function toPatch(changes: Record<string, unknown>): Record<string, unknown> {
  const patch: Record<string, unknown> = {}
  for (const [path, value] of Object.entries(changes)) {
    const parts = path.split(".")
    const leaf = parts.pop()!
    let node = patch
    for (const part of parts) node = (node[part] ??= {}) as Record<string, unknown>
    node[leaf] = value
  }
  return patch
}
