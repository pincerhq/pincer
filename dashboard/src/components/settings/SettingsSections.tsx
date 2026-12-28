import { useEffect, useState, type ReactNode } from "react"
import { HTTPError } from "ky"
import { RefreshCw } from "lucide-react"
import { toast } from "sonner"
import { errorDetail } from "@/api/client"
import { useSettingsSchema, useSettingsView, useUpdateSettings } from "@/api/hooks/useSettings"
import type { SettingsScope } from "@/api/types"
import { SettingsForm } from "@/components/settings/SettingsForm"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"
import { namespacesOf, type SettingsNamespace } from "@/lib/settings"
import { useAuthStore } from "@/stores/auth"

const MUTED = "text-sm text-[var(--color-muted)]"

/** Names for the namespaces known today; a new one shows its key until it is added here. */
const TITLES: Record<SettingsScope, Record<string, { title: string; description: string }>> = {
  app: {
    "system.mail": {
      title: "System mail",
      description: "The account Pincer sends its own mail from.",
    },
    "tools.email": {
      title: "Email server",
      description: "The mail server every identity's mailbox uses unless it sets its own.",
    },
  },
  user: {
    "tools.email": {
      title: "Mailbox",
      description: "The mailbox Pincer reads and sends your email with.",
    },
  },
}

interface LoadFailureProps {
  scope: SettingsScope
  error: unknown
  retrying: boolean
  onRetry: () => void
}

function LoadFailure({ scope, error, retrying, onRetry }: LoadFailureProps) {
  const fallback = "Could not load the settings."
  const [detail, setDetail] = useState(fallback)
  useEffect(() => {
    let current = true
    void errorDetail(error, fallback).then((text) => {
      if (current) setDetail(text)
    })
    return () => {
      current = false
    }
  }, [error])

  const status = error instanceof HTTPError ? error.response.status : 0
  if (status === 401 || status === 403) {
    if (scope === "user") return <p className={MUTED}>Sign in to see your settings.</p>
    return (
      <p className={MUTED}>
        App settings need an admin who is signed in with a password. To make an identity an admin,
        run <code>pincer identity set &lt;name&gt; --admin</code> on the server.
      </p>
    )
  }
  return (
    <div className="space-y-3">
      <p role="alert" className="text-sm text-[var(--color-danger)]">
        {detail}
      </p>
      <Button type="button" variant="outline" size="sm" disabled={retrying} onClick={onRetry}>
        <RefreshCw className="h-4 w-4" />
        Retry
      </Button>
    </div>
  )
}

function Section({ scope, layout }: { scope: SettingsScope; layout: SettingsNamespace }) {
  const { namespace } = layout
  const view = useSettingsView(scope, namespace)
  const update = useUpdateSettings(scope, namespace)
  const { title, description } = TITLES[scope][namespace] ?? { title: namespace, description: "" }

  let content: ReactNode
  if (view.data) {
    content = (
      <SettingsForm
        scope={scope}
        layout={layout}
        view={view.data}
        onSave={async (patch) => {
          await update.mutateAsync(patch)
          toast.success(`${title} saved`)
        }}
      />
    )
  } else if (view.isError) {
    content = (
      <LoadFailure
        scope={scope}
        error={view.error}
        retrying={view.isFetching}
        onRetry={() => void view.refetch()}
      />
    )
  } else {
    content = <Skeleton className="h-32 w-full bg-white/[0.06]" />
  }

  return (
    <section
      aria-label={title}
      className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-6"
    >
      <h3 className="text-sm font-medium">{title}</h3>
      {description && <p className="text-xs text-[var(--color-muted)] mt-1">{description}</p>}
      <div className="mt-4">{content}</div>
    </section>
  )
}

/** Every settings namespace of a scope, as the backend's schema lists them. */
export function SettingsSections({ scope }: { scope: SettingsScope }) {
  const user = useAuthStore((s) => s.user)
  const schema = useSettingsSchema(scope)

  if (schema.data) {
    const namespaces = namespacesOf(schema.data)
    if (namespaces.length === 0) return <p className={MUTED}>There is nothing to set here.</p>
    return (
      <div className="space-y-6">
        {namespaces.map((layout) => (
          // Keyed by identity too: what one typed must not be left for the next.
          <Section key={`${user}:${layout.namespace}`} scope={scope} layout={layout} />
        ))}
      </div>
    )
  }
  if (schema.isError) {
    return (
      <LoadFailure
        scope={scope}
        error={schema.error}
        retrying={schema.isFetching}
        onRetry={() => void schema.refetch()}
      />
    )
  }
  return <Skeleton className="h-32 w-full bg-white/[0.06]" />
}
