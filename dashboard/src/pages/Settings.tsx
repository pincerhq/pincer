import { PageContainer } from "@/components/layout/PageContainer"
import { SettingsSections } from "@/components/settings/SettingsSections"
import { WhatsAppCard } from "@/components/settings/WhatsAppCard"

export function SettingsPage() {
  return (
    <PageContainer title="Settings">
      <div className="max-w-3xl space-y-6">
        <WhatsAppCard />
        <SettingsSections scope="app" />
      </div>
    </PageContainer>
  )
}
