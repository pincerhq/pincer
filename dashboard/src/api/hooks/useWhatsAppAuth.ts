import { useQuery } from "@tanstack/react-query"
import { HTTPError } from "ky"
import { pincer } from "@/api/client"
import type { WhatsAppAuthorization } from "@/api/types"
import { REFETCH_INTERVALS } from "@/lib/constants"

/** This many polls in a row without an answer, and the last answer no longer counts. */
const MISSED_POLLS = 3

/** No answer from the agent itself: a dropped connection, a proxy error, a rate limit. */
export function isTransient(error: unknown): boolean {
  if (!(error instanceof HTTPError)) return true
  return [429, 500, 502, 504].includes(error.response.status)
}

function pollInterval(data?: WhatsAppAuthorization): number {
  return data?.status === 200
    ? REFETCH_INTERVALS.WHATSAPP_CONNECTED
    : REFETCH_INTERVALS.WHATSAPP_PAIRING
}

/** Whether `data` is too old to show while the polls fail: several failed, or its QR code expired. */
export function isOutdated(
  data: WhatsAppAuthorization,
  dataUpdatedAt: number,
  errorUpdatedAt: number,
): boolean {
  const lifetime = data.ttl === null ? Infinity : data.ttl * 1000
  return errorUpdatedAt - dataUpdatedAt >= Math.min(lifetime, MISSED_POLLS * pollInterval(data))
}

/** Whether WhatsApp is linked. Polled quickly while a scan or the login is awaited, slowly once
 *  connected (the phone may unlink it), and not at all after the agent refused. */
export function useWhatsAppAuth() {
  return useQuery({
    queryKey: ["whatsapp-authorization"],
    queryFn: pincer.whatsappAuthorization,
    retry: false,
    // The code is only good for seconds: never show one from an earlier visit.
    gcTime: 0,
    refetchInterval: ({ state }) => {
      if (state.status === "error" && !isTransient(state.error)) return false
      return pollInterval(state.data)
    },
  })
}
