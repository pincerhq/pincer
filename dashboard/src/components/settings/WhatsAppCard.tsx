import { useEffect, useState } from "react"
import { HTTPError } from "ky"
import { CheckCircle2, Loader2, RefreshCw } from "lucide-react"
import { errorDetail } from "@/api/client"
import { isOutdated, isTransient, useWhatsAppAuth } from "@/api/hooks/useWhatsAppAuth"
import { Button } from "@/components/ui/button"
import { Skeleton } from "@/components/ui/skeleton"

const MUTED = "text-sm text-[var(--color-muted)]"

/** Counts down from `seconds`; give it a new `key` to start over. */
function Countdown({ seconds }: { seconds: number }) {
  const [left, setLeft] = useState(seconds)
  useEffect(() => {
    const timer = setInterval(() => setLeft((n) => Math.max(0, n - 1)), 1000)
    return () => clearInterval(timer)
  }, [])
  return (
    <p className="text-xs text-[var(--color-muted)]">
      {left > 0 ? `New code in ${left}s` : "Getting a new code…"}
    </p>
  )
}

function Problem({ error, onRetry }: { error: unknown; onRetry: () => void }) {
  const [detail, setDetail] = useState("")
  useEffect(() => {
    let current = true
    void errorDetail(error, "Could not reach the agent.").then((text) => {
      if (current) setDetail(text)
    })
    return () => {
      current = false
    }
  }, [error])

  const status = error instanceof HTTPError ? error.response.status : 0
  if (status === 401 || status === 403) {
    return (
      <p className={MUTED}>
        Linking WhatsApp needs an admin who is signed in. You can also run{" "}
        <code>pincer whatsapp setup</code> on the server.
      </p>
    )
  }
  if (status === 409) return <p className={MUTED}>{detail}</p>
  return (
    <div className="space-y-3">
      <p className="text-sm text-[var(--color-danger)]">{detail}</p>
      <Button type="button" variant="outline" size="sm" onClick={onRetry}>
        <RefreshCw className="h-4 w-4 mr-2" />
        Try again
      </Button>
    </div>
  )
}

export function WhatsAppCard() {
  const { data, error, isFetching, dataUpdatedAt, errorUpdatedAt, refetch } = useWhatsAppAuth()

  // A failed poll says nothing new: keep what was shown while it may still hold, the next one is on its way.
  const keepShown =
    data && isTransient(error) && !isOutdated(data, dataUpdatedAt, errorUpdatedAt)
  const problem = error && !keepShown ? error : null

  let content
  if (problem && (!isFetching || isTransient(problem))) {
    content = <Problem error={problem} onRetry={() => void refetch()} />
  } else if (problem || !data) {
    content = <Skeleton className="h-52 w-52 bg-white/[0.06]" />
  } else if (data.status === 200) {
    content = (
      <p className="text-sm flex items-center gap-2">
        <CheckCircle2 className="h-4 w-4 text-[var(--color-success)]" />
        Linked
      </p>
    )
  } else if (data.status === 202) {
    content = (
      <p className="text-sm flex items-center gap-2">
        <Loader2 className="h-4 w-4 animate-spin" />
        Linked, connecting…
      </p>
    )
  } else {
    content = (
      <div className="flex flex-wrap items-start gap-6">
        <div className="space-y-2">
          {data.code && (
            <img
              src={data.code}
              alt="WhatsApp QR code"
              className="h-52 w-52 rounded-md bg-white [image-rendering:pixelated]"
            />
          )}
          <Countdown key={dataUpdatedAt} seconds={data.ttl ?? 0} />
        </div>
        <ol className="list-decimal pl-4 space-y-1 text-sm text-[var(--color-muted)]">
          <li>Open WhatsApp on the phone Pincer should use</li>
          <li>Go to Settings → Linked Devices → Link a Device</li>
          <li>Scan this code</li>
        </ol>
      </div>
    )
  }

  return (
    <section className="rounded-xl border border-[var(--color-border)] bg-[var(--color-card)] p-6">
      <h3 className="text-sm font-medium mb-4">WhatsApp</h3>
      {content}
    </section>
  )
}
