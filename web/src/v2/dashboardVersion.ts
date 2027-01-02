import { createContext, useContext } from "react";
import type { DashboardVersion } from "./liveChoice";

export const DashboardVersionContext = createContext<DashboardVersion>("v1");
export function useDashboardVersion() {
  return useContext(DashboardVersionContext);
}
