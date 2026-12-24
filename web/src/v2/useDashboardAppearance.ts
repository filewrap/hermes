import { useEffect, useState, type ComponentType } from "react";
import { api } from "@/lib/api";
import type { LiveChromeProps } from "./LiveChrome";
import {
  DASHBOARD_MOTION_V2_KEY, DASHBOARD_THEME_V2_KEY, DASHBOARD_VERSION_KEY, dashboardStorage,
  initialDashboardVersion, initialV2Motion, initialV2Theme, savePreference,
  type DashboardVersion, type V2Motion, type V2Theme,
} from "./liveChoice";

export function useDashboardAppearance(profile: string) {
  const [version, setVersion] = useState(() => initialDashboardVersion(dashboardStorage()));
  const [V2Chrome, setV2Chrome] = useState<ComponentType<LiveChromeProps> | null>(null);
  const [v2Theme, setV2Theme] = useState(() => initialV2Theme(dashboardStorage()));
  const [v2Motion, setV2Motion] = useState(() => initialV2Motion(dashboardStorage()));
  const [v2LoadFailed, setV2LoadFailed] = useState(false);
  const [hasChosenVersion, setHasChosenVersion] = useState(false);
  const [v2RailCollapsed, setV2RailCollapsed] = useState(false);
  const requestedV2 = version === "v2";
  const isV2 = requestedV2 && V2Chrome !== null;
  const v2Loading = requestedV2 && V2Chrome === null && !v2LoadFailed;
  const switchNotice = v2LoadFailed ? "V2 could not load. V1 is still available. Use Reload to try V2 again when your terminal is idle." : null;

  useEffect(() => {
    if (!v2Loading) return;
    let current = true;
    import("@/v2/LiveChrome")
      .then(module => { if (current) setV2Chrome(() => module.default); })
      .catch(() => {
        if (!current) return;
        // Keep the native shell mounted and let the user choose whether to retry.
        // Stale-build refresh detection still belongs to the existing Vite recovery.
        setV2LoadFailed(true);
      });
    return () => { current = false; };
  }, [v2Loading]);

  const setV2Palette = (next: V2Theme) => {
    savePreference(dashboardStorage(), DASHBOARD_THEME_V2_KEY, next);
    setV2Theme(next);
  };
  const setMotionPreference = (next: V2Motion) => {
    savePreference(dashboardStorage(), DASHBOARD_MOTION_V2_KEY, next);
    setV2Motion(next);
  };
  // V2 navigation follows the active management target, not the profile
  // that happened to be loaded when the dashboard first opened. Hide the
  // V2 link until that exact target has opted in; V1 stays unchanged.
  const [v2AnalyticsGate, setV2AnalyticsGate] = useState({ profile, allowed: false });
  if (v2AnalyticsGate.profile !== profile) {
    setV2AnalyticsGate({ profile, allowed: false });
  }
  useEffect(() => {
    if (!isV2) return;
    let current = true;
    api.getConfig(profile)
      .then(cfg => {
        const dashboard = cfg?.dashboard as { show_token_analytics?: unknown } | undefined;
        if (current) setV2AnalyticsGate({ profile, allowed: dashboard?.show_token_analytics === true });
      })
      .catch(() => {
        if (current) setV2AnalyticsGate({ profile, allowed: false });
      });
    return () => { current = false; };
  }, [isV2, profile]);

  function chooseVersion(next: DashboardVersion) {
    if (next === "v2" && v2LoadFailed) {
      // A failed ES module can remain cached in this document. Only the user's
      // explicit, confirmed reload retries the module in a fresh document.
      if (window.confirm("Reload to try V2? An open terminal connection may be interrupted.")) window.location.reload();
      return;
    }
    if (next === version) return;
    setHasChosenVersion(true);
    setV2AnalyticsGate({ profile, allowed: false });
    savePreference(dashboardStorage(), DASHBOARD_VERSION_KEY, next);
    setVersion(next);
  }

  return {
    V2Chrome, isV2, v2Loading, v2ColdLoading: v2Loading && !hasChosenVersion, v2LoadFailed, v2Motion, setMotionPreference,
    displayVersion: (isV2 ? "v2" : "v1") as DashboardVersion,
    v2Theme, switchNotice, chooseVersion, setV2Palette, v2RailCollapsed,
    themeAttribute: isV2 ? v2Theme : undefined,
    motionAttribute: isV2 ? v2Motion : undefined,
    collapsedAttribute: isV2 && v2RailCollapsed ? "true" : undefined,
    toggleRail: () => setV2RailCollapsed(prev => !prev),
    analyticsAllowed: v2AnalyticsGate.profile === profile && v2AnalyticsGate.allowed,
  };
}
