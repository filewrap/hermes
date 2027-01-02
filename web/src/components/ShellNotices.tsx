import type { StatusResponse } from "@/lib/api";
import { DashboardDeprecatedBanner } from "@/components/DashboardDeprecatedBanner";
import { DashboardMovingModal } from "@/components/DashboardMovingModal";
import { MemoryPressureBanner } from "@/components/MemoryPressureBanner";
import { MultiplexStandaloneBanner } from "@/components/MultiplexStandaloneBanner";
import { ProfileScopeBanner } from "@/components/ProfileScopeBanner";
import { SharedMetricsConsentBanner } from "@/components/SharedMetricsConsentBanner";

/** The app shell's notices: the banner stack above the content, and the Hermes Cloud modal. */
export function ShellNotices({ status, compactRoutine = false }: { status: StatusResponse | null; compactRoutine?: boolean }) {
  return (
    <>
      {compactRoutine ? (
        <details className="hv2-native-notice-disclosure">
          <summary>Dashboard notices</summary>
          <div className="hv2-native-notice-content">
            <DashboardDeprecatedBanner />
            <SharedMetricsConsentBanner />
          </div>
        </details>
      ) : <DashboardDeprecatedBanner />}
      <ProfileScopeBanner />
      <MemoryPressureBanner status={status} />
      <MultiplexStandaloneBanner status={status} />
      {!compactRoutine && <SharedMetricsConsentBanner />}
      <DashboardMovingModal status={status} />
    </>
  );
}
