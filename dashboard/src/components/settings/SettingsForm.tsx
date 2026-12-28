import { useState, type FormEvent } from "react"
import { Loader2, Save } from "lucide-react"
import { settingsFailure, type SettingsFailure } from "@/api/client"
import type { SettingsScope, SettingsView } from "@/api/types"
import {
  asText,
  changeOf,
  fieldState,
  hasEntry,
  isSecretSet,
  toPatch,
  type Edit,
  type FieldState,
  type SettingsCollection,
  type SettingsField,
  type SettingsNamespace,
} from "@/lib/settings"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog"
import { Input } from "@/components/ui/input"

const MUTED = "text-xs text-[var(--color-muted)]"

const SOURCES = {
  default: "Default",
  env: "Set by an environment variable",
  app: "Set by an admin",
  user: "Set by you",
}

function sourceText(field: SettingsField, state: FieldState, scope: SettingsScope, reset: boolean) {
  if (reset) return "Will be reset on save"
  const secret = field.kind === "secret"
  if (secret && !isSecretSet(state.current)) return "Not set"
  if (state.own) return secret ? "Stored" : "Set here"
  const source =
    SOURCES[state.current?.source ?? "default"] + (scope === "user" ? " (inherited)" : "")
  return secret ? `Stored: ${source}` : source
}

interface FieldRowProps {
  field: SettingsField
  id: string
  scope: SettingsScope
  state: FieldState
  edit: Edit | undefined
  /** Saving gives up this scope's own value: Reset was pressed, or the box was emptied. */
  reset: boolean
  missing: boolean
  error?: string
  onEdit: (edit: Edit) => void
}

function FieldRow({ field, id, scope, state, edit, reset, missing, error, onEdit }: FieldRowProps) {
  const typed = edit && "value" in edit ? edit.value : undefined
  const secret = field.kind === "secret"
  const canReset = state.own && !reset && (!secret || isSecretSet(state.current))
  const describedBy = error ? `${id}-hint ${id}-error` : `${id}-hint`

  let input
  if (field.kind === "unsupported") {
    input = (
      <p id={id} className="font-mono text-sm break-all">
        {asText(state.current?.value) || "—"}
      </p>
    )
  } else if (field.kind === "boolean") {
    const shown = reset ? state.inherited : state.current
    const checked = typeof typed === "boolean" ? typed : Boolean(shown?.value)
    input = (
      <button
        id={id}
        type="button"
        role="switch"
        aria-checked={checked}
        aria-describedby={describedBy}
        onClick={() => onEdit({ value: !checked })}
        className={`relative block w-9 h-5 rounded-full transition-colors ${checked ? "bg-[var(--color-accent)]" : "bg-white/10"}`}
      >
        <span
          className={`absolute top-0.5 left-0.5 h-4 w-4 rounded-full bg-white transition-transform ${checked ? "translate-x-4" : ""}`}
        />
      </button>
    )
  } else {
    const own = state.own && !reset && !secret
    const value = typeof typed === "string" ? typed : own ? asText(state.current?.value) : ""
    const stored = !reset && isSecretSet(state.current)
    // An own empty value is in effect as it is; anything else empty shows what applies instead.
    const placeholder = secret
      ? stored
        ? "••••••••"
        : ""
      : own && typed === undefined
        ? ""
        : asText(state.inherited?.value)
    input = (
      <Input
        id={id}
        // Not type="number": it reads partial text ("-", "1e") as empty, which would mean a reset.
        type={secret ? "password" : "text"}
        inputMode={
          field.kind === "integer" ? "numeric" : field.kind === "number" ? "decimal" : undefined
        }
        autoComplete={secret ? "new-password" : "off"}
        value={value}
        placeholder={placeholder}
        aria-describedby={describedBy}
        aria-invalid={error ? true : undefined}
        onChange={(e) => onEdit({ value: e.target.value })}
        className="bg-[var(--color-background)] border-[var(--color-border)]"
      />
    )
  }

  return (
    <div className="space-y-1.5">
      <div className="flex items-center gap-2">
        <label
          htmlFor={id}
          className="text-xs text-[var(--color-muted)] uppercase tracking-wider"
        >
          {field.label}
        </label>
        {missing && (
          <Badge variant="outline" className="text-[var(--color-warning)]">
            Required
          </Badge>
        )}
        {canReset && (
          <button
            type="button"
            onClick={() => onEdit({ reset: true })}
            aria-label={`${secret ? "Clear" : "Reset"} ${field.label}`}
            className={`${MUTED} ml-auto hover:underline`}
          >
            {secret ? "Clear" : "Reset"}
          </button>
        )}
      </div>
      {input}
      <div id={`${id}-hint`} className={`${MUTED} space-y-0.5`}>
        {field.description && <p>{field.description}</p>}
        <p>
          {field.kind === "unsupported"
            ? "Cannot be changed here"
            : sourceText(field, state, scope, reset)}
        </p>
        {field.env.length > 0 && (
          <p>
            Env: <code className="break-all">{field.env.join(", ")}</code>
          </p>
        )}
      </div>
      {error && (
        <p id={`${id}-error`} className="text-xs text-[var(--color-danger)]">
          {error}
        </p>
      )}
    </div>
  )
}

interface SettingsFormProps {
  scope: SettingsScope
  layout: SettingsNamespace
  view: SettingsView
  /** Sends the PATCH; rejects when it is refused. */
  onSave: (patch: Record<string, unknown>) => Promise<unknown>
}

/** One settings namespace, drawn from its schema. Only what was edited is kept here:
 *  every other field follows `view`. */
export function SettingsForm({ scope, layout, view, onSave }: SettingsFormProps) {
  const [edits, setEdits] = useState<Record<string, Edit>>({})
  const [failure, setFailure] = useState<SettingsFailure | null>(null)
  const [saving, setSaving] = useState(false)
  const [removing, setRemoving] = useState<SettingsCollection | null>(null)

  const allFields = [...layout.fields, ...layout.collections.flatMap((c) => c.fields)]
  const changes: Record<string, unknown> = {}
  const invalid: Record<string, string> = {}
  for (const field of allFields) {
    const change = changeOf(field, fieldState(field, view, scope), edits[field.path])
    if (change.kind === "set") changes[field.path] = change.value
    if (change.kind === "invalid") invalid[field.path] = change.reason
  }
  const canSave =
    !saving && Object.keys(changes).length > 0 && Object.keys(invalid).length === 0

  /** Save `patch`, then forget the edits it covers, except what was edited again meanwhile. */
  const send = async (patch: Record<string, unknown>, covers: (path: string) => boolean) => {
    const sent = edits
    setSaving(true)
    setFailure(null)
    try {
      await onSave(patch)
      setEdits((now) =>
        Object.fromEntries(
          Object.entries(now).filter(([path, edit]) => !covers(path) || sent[path] !== edit),
        ),
      )
    } catch (err) {
      setFailure(await settingsFailure(err, layout.namespace, "Could not save the settings."))
    } finally {
      setSaving(false)
    }
  }

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (canSave) void send(toPatch(changes), () => true)
  }

  const row = (field: SettingsField) => (
    <FieldRow
      key={field.path}
      field={field}
      id={`settings-${scope}-${layout.namespace}-${field.path}`.replaceAll(".", "-")}
      scope={scope}
      state={fieldState(field, view, scope)}
      edit={edits[field.path]}
      reset={changes[field.path] === null}
      missing={view.missing.includes(field.path)}
      error={invalid[field.path] ?? failure?.fields[field.path]}
      onEdit={(edit) => setEdits((now) => ({ ...now, [field.path]: edit }))}
    />
  )

  const shown = new Set(allFields.map((field) => field.path))
  const otherReasons = Object.entries(failure?.fields ?? {}).filter(([path]) => !shown.has(path))

  return (
    <form onSubmit={submit} noValidate className="space-y-5">
      {layout.fields.map(row)}
      {layout.collections.map((collection) => {
        const exists = hasEntry(view, collection)
        return (
          <div key={collection.name} className="space-y-5">
            {!exists && <p className="text-sm text-[var(--color-muted)]">Not set up yet.</p>}
            {collection.fields.map(row)}
            {exists && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={saving}
                onClick={() => setRemoving(collection)}
                className="border-red-500/20 text-[var(--color-danger)] hover:bg-red-500/10"
              >
                Remove these settings
              </Button>
            )}
          </div>
        )
      })}

      {failure && (
        <div role="alert" className="text-xs text-[var(--color-danger)]">
          <p>{failure.message}</p>
          {otherReasons.map(([path, why]) => (
            <p key={path}>
              {path}: {why}
            </p>
          ))}
        </div>
      )}

      <div className="flex justify-end">
        <Button
          type="submit"
          disabled={!canSave}
          className="bg-[var(--color-accent)] text-[var(--color-accent-foreground)] hover:opacity-90"
        >
          {saving ? <Loader2 className="h-4 w-4 animate-spin" /> : <Save className="h-4 w-4" />}
          Save changes
        </Button>
      </div>

      <Dialog open={removing !== null} onOpenChange={(open) => !open && setRemoving(null)}>
        <DialogContent className="bg-[var(--color-card)] border-[var(--color-border)] text-[var(--color-foreground)]">
          <DialogHeader>
            <DialogTitle>Remove these settings</DialogTitle>
            <DialogDescription className="text-[var(--color-muted)]">
              This deletes everything you set here, a stored password included. Inherited values stay.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button type="button" variant="ghost" onClick={() => setRemoving(null)}>
              Cancel
            </Button>
            <Button
              type="button"
              onClick={() => {
                if (!removing) return
                const entry = `${removing.name}.${removing.entryId}`
                setRemoving(null)
                void send(toPatch({ [entry]: null }), (path) => path.startsWith(`${entry}.`))
              }}
              className="bg-[var(--color-danger)] text-white hover:opacity-90"
            >
              Remove
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </form>
  )
}
