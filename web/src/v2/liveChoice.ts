export type DashboardVersion = "v1" | "v2";
export type V2Theme = "charcoal" | "light";
export type V2Motion = "system" | "reduced";

export const DASHBOARD_VERSION_KEY = "hermes.dashboard.version.v1";
export const DASHBOARD_THEME_V2_KEY = "hermes.dashboard.v2.theme.v1";
export const DASHBOARD_MOTION_V2_KEY = "hermes.dashboard.v2.motion.v1";
type ReadStorage = Pick<Storage, "getItem"> | null;
type WriteStorage = Pick<Storage, "setItem"> | null;

export function dashboardStorage(): Storage | null {
  try { return window.localStorage; } catch { return null; }
}

function read(storage: ReadStorage, key: string): string | null {
  try { return storage?.getItem(key) ?? null; } catch { return null; }
}

export function initialDashboardVersion(storage: ReadStorage): DashboardVersion {
  return read(storage, DASHBOARD_VERSION_KEY) === "v2" ? "v2" : "v1";
}

export function initialV2Theme(storage: ReadStorage): V2Theme {
  return read(storage, DASHBOARD_THEME_V2_KEY) === "light" ? "light" : "charcoal";
}

export function initialV2Motion(storage: ReadStorage): V2Motion {
  return read(storage, DASHBOARD_MOTION_V2_KEY) === "reduced" ? "reduced" : "system";
}

export function savePreference(storage: WriteStorage, key: string, value: DashboardVersion | V2Theme | V2Motion) {
  try { storage?.setItem(key, value); } catch { /* Session-local UI still works. */ }
}
