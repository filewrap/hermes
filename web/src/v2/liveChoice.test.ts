import { describe, expect, it } from "vitest";
import {
  DASHBOARD_THEME_V2_KEY, DASHBOARD_VERSION_KEY, initialDashboardVersion,
  initialV2Theme, savePreference,
} from "./liveChoice";

describe("live dashboard presentation preferences", () => {
  it("defaults to V1 and ignores the Vercel fixture's preferences", () => {
    const stored = new Map([["hermes.dashboard.preview.version.v1", "v2"]]);
    expect(initialDashboardVersion({ getItem: key => stored.get(key) ?? null })).toBe("v1");
    expect(initialDashboardVersion(null)).toBe("v1");
  });
  it("stores only distinct version and V2 appearance values", () => {
    const stored = new Map([["hermes-theme", "unchanged"]]);
    const storage = { getItem: (key: string) => stored.get(key) ?? null,
      setItem: (key: string, value: string) => { stored.set(key, value); } };
    savePreference(storage, DASHBOARD_VERSION_KEY, "v2");
    savePreference(storage, DASHBOARD_THEME_V2_KEY, "light");
    expect(initialDashboardVersion(storage)).toBe("v2");
    expect(initialV2Theme(storage)).toBe("light");
    expect(stored.get("hermes-theme")).toBe("unchanged");
  });
});
