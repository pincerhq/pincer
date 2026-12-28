import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query"
import { pincer } from "@/api/client"
import type { SettingsScope } from "@/api/types"
import { useAuthStore } from "@/stores/auth"

/** Keyed by identity: the cache outlives a sign-out. */
function useSettingsKey(...parts: string[]) {
  const user = useAuthStore((s) => s.user)
  return ["settings", user, ...parts]
}

export function useSettingsSchema(scope: SettingsScope) {
  return useQuery({
    queryKey: useSettingsKey("schema", scope),
    queryFn: () => pincer.settingsSchema(scope),
    retry: false,
  })
}

export function useSettingsView(scope: SettingsScope, namespace: string) {
  return useQuery({
    queryKey: useSettingsKey("view", scope, namespace),
    queryFn: () => pincer.settingsView(scope, namespace),
    retry: false,
  })
}

export function useUpdateSettings(scope: SettingsScope, namespace: string) {
  const queryClient = useQueryClient()
  const viewKey = useSettingsKey("view", scope, namespace)
  const userViewsKey = useSettingsKey("view", "user")
  return useMutation({
    mutationFn: (patch: Record<string, unknown>) =>
      pincer.updateSettings(scope, namespace, patch),
    onSuccess: (view) => {
      queryClient.setQueryData(viewKey, view)
      // Identities inherit what an admin sets.
      if (scope === "app") void queryClient.invalidateQueries({ queryKey: userViewsKey })
    },
  })
}

export function useDoctor() {
  return useQuery({
    queryKey: ["doctor"],
    queryFn: pincer.doctor,
    enabled: false,
  })
}
