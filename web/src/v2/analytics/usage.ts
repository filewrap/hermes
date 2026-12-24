import type { AnalyticsDailyEntry, AnalyticsModelEntry, AnalyticsResponse } from "@/lib/api";

export const PERIODS = [7, 30, 90] as const;
export type Period = (typeof PERIODS)[number];
const DAY_MS = 86_400_000;
const DATE_KEY = /^\d{4}-\d{2}-\d{2}$/;
const exact = new Intl.NumberFormat();
const compact = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
const dayLabel = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const dayShort = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", timeZone: "UTC" });

export function metric(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

export function inputOutput(input: unknown, output: unknown): number | null {
  const a = metric(input);
  const b = metric(output);
  return a === null || b === null ? null : a + b;
}

export function tokenTotal(row: AnalyticsDailyEntry): number | null {
  return inputOutput(row.input_tokens, row.output_tokens);
}

export function count(value: unknown): string {
  const n = metric(value);
  return n === null ? "Unavailable" : exact.format(n);
}

export function shortCount(value: number): string {
  return compact.format(value);
}

export function deviceDay(date: Date): string {
  return [
    date.getFullYear(),
    String(date.getMonth() + 1).padStart(2, "0"),
    String(date.getDate()).padStart(2, "0"),
  ].join("-");
}

function dayTime(day: string): number {
  return DATE_KEY.test(day) ? Date.parse(day + "T00:00:00Z") : NaN;
}

function validDay(day: string): boolean {
  const ms = dayTime(day);
  return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === day;
}

export function offsetDay(day: string, offset: number): string {
  return new Date(dayTime(day) + offset * DAY_MS).toISOString().slice(0, 10);
}

export function formatDay(day: string, short = false): string {
  return validDay(day) ? (short ? dayShort : dayLabel).format(dayTime(day)) : day;
}

export function dayMap(daily: readonly AnalyticsDailyEntry[]): Map<string, AnalyticsDailyEntry> {
  return new Map(daily.filter(row => validDay(row.day)).map(row => [row.day, row]));
}

/** Native totals cover the exact rolling cutoff; the chart shows host calendar
 * labels, plus any boundary keys present in the response. Gaps are not rows. */
export function chartDays(data: ReadonlyMap<string, AnalyticsDailyEntry>, today: string, period: Period): string[] {
  const range = Array.from({ length: period + 1 }, (_, index) => offsetDay(today, index - period));
  return [...new Set([...range, ...data.keys()])].sort();
}

export function peakDay(daily: ReadonlyMap<string, AnalyticsDailyEntry>): AnalyticsDailyEntry | undefined {
  return [...daily.values()]
    .filter(row => (tokenTotal(row) ?? 0) > 0)
    .sort((a, b) => (tokenTotal(b) ?? 0) - (tokenTotal(a) ?? 0) || b.day.localeCompare(a.day))[0];
}

export function splitModels(models: readonly AnalyticsModelEntry[]) {
  return [...models].sort((a, b) =>
    (inputOutput(b.input_tokens, b.output_tokens) ?? -1) -
      (inputOutput(a.input_tokens, a.output_tokens) ?? -1) || a.model.localeCompare(b.model),
  );
}

export function dailyDescription(row: AnalyticsDailyEntry | undefined): string {
  if (!row) return "No session starts recorded";
  const n = tokenTotal(row);
  return n === null ? "Token count unavailable" : count(n) + " tokens";
}

export function delta(current: number | null, previous: number | null): string | null {
  if (current === null || previous === null) return null;
  const difference = current - previous;
  if (!difference) return "No change";
  const direction = difference > 0 ? "more" : "fewer";
  const absolute = count(Math.abs(difference));
  if (!previous) return absolute + " more tokens; change from zero, no percentage";
  const percent = Math.abs((difference / previous) * 100);
  return absolute + " " + direction + " tokens (" + exact.format(Math.round(percent * 10) / 10) + "%)";
}

function windowUsage(data: ReadonlyMap<string, AnalyticsDailyEntry>, start: string, end: string) {
  const rows = [...data.values()].filter(row => row.day >= start && row.day <= end);
  const counts = rows.map(tokenTotal);
  const total = rows.length && counts.every(n => n !== null) ?
    counts.reduce<number>((sum, n) => sum + (n ?? 0), 0) : null;
  return { start, end, total, recordedDays: rows.length };
}

/** Both windows come from ONE response (never subtract independently sampled
 * rolling totals). Margins keep its server-side cutoff away from both windows.
 * Exclude the device's date today from comparisons; host dates may differ. */
export function calendarComparison(daily: readonly AnalyticsDailyEntry[], today: string, period: Period) {
  const data = dayMap(daily);
  const current = windowUsage(data, offsetDay(today, -period), offsetDay(today, -1));
  const previous = windowUsage(data, offsetDay(today, -2 * period), offsetDay(today, -period - 1));
  return { current, previous, change: delta(current.total, previous.total) };
}

export function showTokenAnalytics(config: Record<string, unknown>): boolean {
  const dashboard = config.dashboard;
  return typeof dashboard === "object" && dashboard !== null &&
    "show_token_analytics" in dashboard && dashboard.show_token_analytics === true;
}

export function usageTotals(totals: AnalyticsResponse["totals"]) {
  const total = totals.total_sessions === 0 ? 0 : inputOutput(totals.total_input, totals.total_output);
  return { total, input: metric(totals.total_input), output: metric(totals.total_output), cacheRead: metric(totals.total_cache_read) };
}
