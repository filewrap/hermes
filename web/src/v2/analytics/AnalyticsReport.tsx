import { useState, type ReactNode } from "react";
import type { AnalyticsResponse } from "@/lib/api";
import { timeAgo } from "@/lib/utils";
import { UsageTrend } from "./UsageTrend";
import {
  calendarComparison, count, dailyDescription, dayMap, formatDay,
  inputOutput, metric, offsetDay, peakDay, splitModels, tokenTotal, usageTotals,
  type Period,
} from "./usage";
import "./analytics.css";

type Cell = { sort: string | number | null; display: ReactNode };
type SortRow = { key: string; cells: Cell[] };

const clock = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit", timeZoneName: "short" });
const num = (value: unknown): Cell => ({ sort: metric(value), display: count(value) });
const label = (value: string): Cell => ({ sort: value, display: value });

function DataTable({ title, labels, rows, initialColumn = 0, open = false }: {
  title: string;
  labels: string[];
  rows: SortRow[];
  initialColumn?: number;
  open?: boolean;
}) {
  const [sort, setSort] = useState({ index: initialColumn, direction: -1 });
  const sorted = [...rows].sort((x, y) => {
    const a = x.cells[sort.index].sort;
    const b = y.cells[sort.index].sort;
    if (a === null || b === null) return Number(a === null) - Number(b === null);
    return (typeof a === "number" && typeof b === "number" ? a - b : String(a).localeCompare(String(b))) * sort.direction;
  });
  return (
    <details className="va-panel va-table-panel" open={open}>
      <summary><span>{title}</span><span className="va-muted">{count(rows.length)} rows</span></summary>
      {!rows.length ? <p className="va-muted">No records in this window.</p> : (
        <div className="va-table-scroll" role="region" aria-label={title} tabIndex={0}>
          <table>
            <caption className="sr-only">{title}</caption>
            <thead><tr>{labels.map((name, index) => (
              <th
                scope="col"
                key={name}
                aria-sort={sort.index === index ? (sort.direction === -1 ? "descending" : "ascending") : undefined}
              >
                <button
                  type="button"
                  onClick={() => setSort({ index, direction: sort.index === index ? -sort.direction : -1 })}
                >{name} <span aria-hidden="true">{sort.index === index ? (sort.direction === -1 ? "↓" : "↑") : "↕"}</span></button>
              </th>
            ))}</tr></thead>
            <tbody>{sorted.map(row => (
              <tr key={row.key}>{row.cells.map((cell, index) =>
                index === 0 ? <th key={index} scope="row">{cell.display}</th> : <td key={index}>{cell.display}</td>,
              )}</tr>
            ))}</tbody>
          </table>
        </div>
      )}
    </details>
  );
}

function Metric({ label, value, children }: { label: string; value: ReactNode; children?: ReactNode }) {
  return <div className="va-metric"><dt>{label}</dt><dd>{value}{children && <small>{children}</small>}</dd></div>;
}

function Comparison({ loadComparison, today, period }: {
  loadComparison: () => Promise<AnalyticsResponse["daily"]>;
  today: string;
  period: Period;
}) {
  const [state, setState] = useState<"idle" | "loading" | "error" | ReturnType<typeof calendarComparison>>("idle");
  async function compare() {
    setState("loading");
    try {
      const history = await loadComparison();
      setState(calendarComparison(history, today, period));
    } catch {
      setState("error");
    }
  }
  return (
    <section className="va-panel" aria-label="Period comparison">
      <header className="va-panel-head">
        <div><p className="va-eyebrow">03 / Context</p><h2>Compare periods</h2></div>
        <button className="va-action" type="button" disabled={state === "loading"} onClick={() => void compare()}>
          {state === "loading" ? "Loading comparison…" : typeof state === "object" ? "Refresh comparison" : "Compare prior period"}
        </button>
      </header>
      <p className="va-muted">Compare two sets of {period} calendar dates, ending before today. The selected rolling total above uses a different cutoff.</p>
      {state === "error" && <p role="alert">Couldn’t load history. Your current-window totals are still available.</p>}
      {typeof state === "object" && (
        <div aria-live="polite">
          <dl className="va-grid va-comparison">
            {([["Recent window", state.current], ["Previous window", state.previous]] as const).map(([name, entry]) => {
              return (
                <Metric key={name} label={name} value={entry.total === null ? "Unavailable" : count(entry.total) + " tokens"}>
                  {formatDay(entry.start, true)} – {formatDay(entry.end, true)} · {entry.recordedDays} of {period} dates with recorded sessions
                </Metric>
              );
            })}
          </dl>
          <p className="va-muted">{state.change ?? "Insufficient recorded counts for a fair comparison."} Dates follow the Hermes host; the most recent buckets may still change.</p>
        </div>
      )}
    </section>
  );
}

export function AnalyticsReport({ data, today, loadedAt, period, loadComparison, sample = false }: {
  data: AnalyticsResponse;
  today: string;
  loadedAt: Date;
  period: Period;
  loadComparison: () => Promise<AnalyticsResponse["daily"]>;
  sample?: boolean;
}) {
  const [picked, choose] = useState(today);
  const daily = dayMap(data.daily);
  const totals = usageTotals(data.totals);
  const peak = peakDay(daily);
  const models = splitModels(data.by_model);
  const topModel = models.find(row => (inputOutput(row.input_tokens, row.output_tokens) ?? 0) > 0);
  const priorDay = offsetDay(today, -1);
  return (
    <>
      <section className="va-panel va-summary" aria-label="Token summary">
        <header className="va-panel-head">
          <div><p className="va-eyebrow">01 / Summary</p><h2>Recorded tokens</h2></div>
          <span className="va-status">Past {period} days · as of {clock.format(loadedAt)}</span>
        </header>
        <dl className="va-grid va-metrics">
          <Metric label="Total tokens" value={count(totals.total)}>Input + output</Metric>
          <Metric label="Input" value={count(totals.input)} />
          <Metric label="Output" value={count(totals.output)} />
          <Metric label="Cache reads" value={count(totals.cacheRead)}>Separate counter, not added</Metric>
        </dl>
        <div className="va-facts">
          <p><strong>Today · {formatDay(today, true)}</strong><span>{dailyDescription(daily.get(today))} · partial</span></p>
          <p><strong>Yesterday · {formatDay(priorDay, true)}</strong><span>{dailyDescription(daily.get(priorDay))}</span></p>
          <p><strong>Peak recorded day</strong><span>{peak ? `${formatDay(peak.day, true)} · ${dailyDescription(peak)}` : "None recorded"}</span></p>
          <p><strong>Top reported model</strong><span>{topModel ? `${topModel.model} · ${count(inputOutput(topModel.input_tokens, topModel.output_tokens))} tokens` : "None recorded"}</span></p>
        </div>
        <p className="va-muted">
          {count(data.totals.total_sessions)} sessions started · {count(data.totals.total_api_calls)} recorded API calls.
          {sample ? " Today and yesterday use the fixed sample clock." : " Today and yesterday use your device date to look up Hermes host dates."} Edge dates can be partial.
        </p>
        <details className="va-note">
          <summary>What these numbers count</summary>
          <p>Hermes groups local usage by session start date, not by request timestamp. Input and output totals count recorded main-agent usage and can miss auxiliary calls, provider retries or failed calls. The model table can include auxiliary calls and does not reconcile to the summary. Provider billing and remaining quota are not reported here.</p>
        </details>
      </section>
      <UsageTrend daily={daily} today={today} period={period} picked={picked} choose={choose} />
      <Comparison loadComparison={loadComparison} today={today} period={period} />
      <div className="va-tables">
        <DataTable
          title="Daily breakdown"
          labels={["Date", "Total tokens", "Input", "Output", "Cache reads", "Sessions"]}
          rows={[...daily.values()].map(row => ({
            key: row.day, cells: [{ sort: row.day, display: formatDay(row.day) }, num(tokenTotal(row)),
              num(row.input_tokens), num(row.output_tokens), num(row.cache_read_tokens), num(row.sessions)],
          }))}
        />
        <DataTable
          title="Model breakdown"
          labels={["Model", "Total tokens", "Input", "Output", "Sessions"]}
          initialColumn={1}
          rows={models.map(row => ({
            key: row.model,
            cells: [label(row.model), num(inputOutput(row.input_tokens, row.output_tokens)),
              num(row.input_tokens), num(row.output_tokens), num(row.sessions)],
          }))}
        />
        <DataTable
          title="Top skills"
          labels={["Skill", "Loads", "Edits", "Total", "Last used"]}
          initialColumn={3}
          rows={data.skills.top_skills.map(row => ({
            key: row.skill, cells: [label(row.skill), num(row.view_count), num(row.manage_count), num(row.total_count),
              { sort: row.last_used_at, display: row.last_used_at ? timeAgo(row.last_used_at) : "Unavailable" }],
          }))}
        />
      </div>
    </>
  );
}
