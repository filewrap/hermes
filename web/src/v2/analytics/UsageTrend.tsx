import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import type { AnalyticsDailyEntry } from "@/lib/api";
import { chartDays, count, dailyDescription, delta, formatDay, metric, offsetDay, shortCount, tokenTotal, type Period } from "./usage";

const SERIES = [
  { key: "both", label: "Input + output" },
  { key: "input", label: "Input" },
  { key: "output", label: "Output" },
] as const;
type Series = (typeof SERIES)[number]["key"];

function seriesData(row: AnalyticsDailyEntry | undefined, mode: Series) {
  return {
    input: mode === "output" ? 0 : metric(row?.input_tokens) ?? 0,
    output: mode === "input" ? 0 : metric(row?.output_tokens) ?? 0,
  };
}

export function UsageTrend({ daily, today, period, picked, choose }: {
  daily: ReadonlyMap<string, AnalyticsDailyEntry>;
  today: string;
  period: Period;
  picked: string;
  choose: (day: string) => void;
}) {
  const [series, setSeries] = useState<Series>("both");
  const helpId = useId();
  const plot = useRef<HTMLDivElement>(null);
  const dates = chartDays(daily, today, period);
  const active = dates.includes(picked) ? picked : dates.includes(today) ? today : dates.at(-1)!;
  const row = daily.get(active);
  const prior = daily.get(offsetDay(active, -1));
  const change = delta(row ? tokenTotal(row) : null, prior ? tokenTotal(prior) : null);
  const peak = Math.max(1, ...dates.map(day => {
    const values = seriesData(daily.get(day), series);
    return values.input + values.output;
  }));

  useEffect(() => {
    // Scroll only the chart itself, never the outer page or surrounding area.
    const scroller = plot.current;
    const button = scroller?.querySelector<HTMLElement>(`[data-day="${active}"]`);
    if (!scroller || !button) return;
    const chartRect = scroller.getBoundingClientRect();
    const buttonRect = button.getBoundingClientRect();
    if (buttonRect.left < chartRect.left) scroller.scrollLeft -= chartRect.left - buttonRect.left;
    if (buttonRect.right > chartRect.right) scroller.scrollLeft += buttonRect.right - chartRect.right;
  }, [active, period]);

  function move(e: KeyboardEvent<HTMLButtonElement>, index: number) {
    const step = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: dates.length - 1 };
    const next = step[e.key as keyof typeof step];
    if (next === undefined) return;
    e.preventDefault();
    const day = dates[Math.max(0, Math.min(dates.length - 1, next))];
    choose(day);
    plot.current?.querySelector<HTMLButtonElement>(`[data-day="${day}"]`)?.focus({ preventScroll: true });
  }

  return (
    <section className="va-panel va-trend" aria-label="Usage trend">
      <header className="va-panel-head">
        <div>
          <p className="va-eyebrow">02 / Trend</p>
          <h2>Usage trend</h2>
        </div>
        <div className="va-segments" role="group" aria-label="Token series">
          {SERIES.map(({ key, label }) => (
            <button key={key} type="button" aria-pressed={series === key} onClick={() => setSeries(key)}>{label}</button>
          ))}
        </div>
      </header>
      <p className="va-muted" id={helpId}>Tap a date bar to inspect it. Use ← →, Home or End when a bar is focused. Blank dates have no recorded session starts.</p>
      <div className="va-graph">
        <div className="va-scale" aria-hidden="true">
          <span>{shortCount(peak)}</span>
          <span>{shortCount(Math.round(peak / 2))}</span>
          <span>0</span>
        </div>
        <div className="va-plot" ref={plot} role="group" aria-label="Daily token use" aria-describedby={helpId}>
          <div className="va-bars">
            {dates.map((day, index) => {
              const values = seriesData(daily.get(day), series);
              const hasData = daily.has(day);
              return (
                <button
                  type="button"
                  key={day}
                  data-day={day}
                  className="va-bar"
                  aria-label={`${formatDay(day)}: ${dailyDescription(daily.get(day))}`}
                  aria-pressed={active === day}
                  tabIndex={active === day ? 0 : -1}
                  onClick={() => choose(day)}
                  onKeyDown={e => move(e, index)}
                >
                  <span className="va-bar-track" aria-hidden="true">
                    {values.output > 0 && <span className="va-output" style={{ height: `${(values.output / peak) * 100}%` }} />}
                    {values.input > 0 && <span className="va-input" style={{ height: `${(values.input / peak) * 100}%` }} />}
                    {values.input + values.output === 0 && <span className="va-baseline" data-recorded={hasData || undefined} />}
                  </span>
                  <span className="va-bar-label" aria-hidden="true">{formatDay(day, true)}</span>
                </button>
              );
            })}
          </div>
        </div>
      </div>
      <div className="va-inspector">
        <label>
          <span>Inspect day</span>
          <select value={active} onChange={e => choose(e.target.value)}>
            {[...dates].reverse().map(day => <option key={day} value={day}>{formatDay(day)}</option>)}
          </select>
        </label>
        <div aria-label="Selected day" aria-live="polite" aria-atomic="true" className="va-readout">
          <p><strong>{formatDay(active)}</strong> · {dailyDescription(row)}{active >= today ? " · may be partial" : null}</p>
          {row && (
            <dl>
              <div><dt>Input</dt><dd>{count(row.input_tokens)}</dd></div>
              <div><dt>Output</dt><dd>{count(row.output_tokens)}</dd></div>
              <div><dt>Cache reads</dt><dd>{count(row.cache_read_tokens)}</dd></div>
              <div><dt>Sessions started</dt><dd>{count(row.sessions)}</dd></div>
            </dl>
          )}
          <p className="va-muted">{change ? `${change} vs. ${formatDay(offsetDay(active, -1), true)}` : "Previous-day comparison unavailable for this date."}</p>
        </div>
      </div>
    </section>
  );
}
