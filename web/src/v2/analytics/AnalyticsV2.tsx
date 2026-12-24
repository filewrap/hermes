import { useEffect, useState } from "react";
import { Link } from "react-router";
import { RefreshCw } from "lucide-react";
import { useProfileScope } from "@/contexts/useProfileScope";
import { api, type AnalyticsResponse } from "@/lib/api";
import { errorMessage } from "@/lib/api-error";
import { PluginSlot } from "@/plugins";
import { AnalyticsReport } from "./AnalyticsReport";
import { PERIODS, deviceDay, showTokenAnalytics, type Period } from "./usage";

type LoadState =
  | { status: "hidden" }
  | { status: "error"; message: string }
  | { status: "ready"; data: AnalyticsResponse; today: string; loadedAt: Date };

function ScopedAnalytics({ profile }: { profile: string }) {
  const [period, setPeriod] = useState<Period>(30);
  const [refresh, setRefresh] = useState(0);
  const [load, setLoad] = useState<{ key: string; result: LoadState } | null>(null);
  const key = period + ":" + refresh;
  const result = load?.key === key ? load.result : null;
  useEffect(() => {
    let stale = false;
    async function read() {
      try {
        const config = await api.getConfig(profile);
        if (stale) return;
        if (!showTokenAnalytics(config)) {
          setLoad({ key, result: { status: "hidden" } });
          return;
        }
        const data = await api.getAnalytics(period, profile);
        const loadedAt = new Date();
        if (!stale) setLoad({ key, result: { status: "ready", data, today: deviceDay(loadedAt), loadedAt } });
      } catch (error) {
        if (!stale) setLoad({ key, result: { status: "error", message: errorMessage(error) } });
      }
    }
    void read();
    return () => { stale = true; };
  }, [key, profile, period]);

  return (
    <div className="va-root">
      <PluginSlot name="analytics:top" />
      <header className="va-heading">
        <div>
          <p className="va-eyebrow">Hermes / Analytics</p>
          <h1>Token activity</h1>
          <p className="va-muted">Local session usage. Not a provider bill or quota report.</p>
        </div>
        {result?.status !== "hidden" && (
          <div className="va-tools">
            <div role="group" aria-label="Time window" className="va-segments">
              {PERIODS.map(days =>
                <button key={days} type="button" aria-pressed={period === days} onClick={() => setPeriod(days)}>{days} days</button>,
              )}
            </div>
            <button type="button" aria-label="Refresh analytics" className="va-action va-refresh" onClick={() => setRefresh(n => n + 1)}>
              <RefreshCw aria-hidden="true" size={16} />
            </button>
          </div>
        )}
      </header>
      {!result && <div className="va-panel" role="status">Loading analytics…</div>}
      {result?.status === "error" && <div className="va-panel" role="alert"><h2>Analytics unavailable</h2><p>{result.message}</p></div>}
      {result?.status === "hidden" && (
        <section className="va-panel">
          <h2>Token analytics hidden</h2>
          <p>Hermes local estimates don’t capture all usage. To see this diagnostic view, enable <code>dashboard.show_token_analytics</code> in <Link to="/config">Config</Link>. Check your provider dashboard for billing or quota.</p>
        </section>
      )}
      {result?.status === "ready" && <AnalyticsReport key={key} {...result} period={period}
        loadComparison={async () => (await api.getAnalytics(period * 2 + 3, profile)).daily} />}
      <PluginSlot name="analytics:bottom" />
    </div>
  );
}

export default function AnalyticsV2() {
  const { profile } = useProfileScope();
  return <ScopedAnalytics key={profile} profile={profile} />;
}
