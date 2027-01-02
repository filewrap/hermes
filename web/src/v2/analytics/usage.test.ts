import { describe, expect, it } from "vitest";
import type { AnalyticsDailyEntry } from "@/lib/api";
import {
  calendarComparison, chartDays, dailyDescription, dayMap, delta, metric, offsetDay,
  peakDay, showTokenAnalytics, tokenTotal, usageTotals,
} from "./usage";

const row = (day: string, input: number, output = 0): AnalyticsDailyEntry => ({
  day, input_tokens: input, output_tokens: output, cache_read_tokens: 75, reasoning_tokens: 2,
  estimated_cost: 0, actual_cost: 0, sessions: 1, api_calls: 2,
});

describe("native usage accounting", () => {
  it("respects only an explicit analytics opt-in", () => {
    expect(showTokenAnalytics({})).toBe(false);
    expect(showTokenAnalytics({ dashboard: { show_token_analytics: "true" } })).toBe(false);
    expect(showTokenAnalytics({ dashboard: { show_token_analytics: true } })).toBe(true);
  });

  it("does not add cache reads or reasoning counters to input plus output", () => {
    const source = row("2026-12-20", 25, 5);
    expect(tokenTotal(source)).toBe(30);
    expect(usageTotals({
      total_input: 25, total_output: 5, total_cache_read: 75, total_reasoning: 2,
      total_estimated_cost: 0, total_actual_cost: 0, total_api_calls: 1, total_sessions: 1,
    })).toEqual({ total: 30, input: 25, output: 5, cacheRead: 75 });
  });

  it("does not inflate a null counter, absent date, or negative response into known usage", () => {
    expect(dailyDescription(undefined)).toBe("No session starts recorded");
    expect(dailyDescription(row("2026-12-20", 0))).toBe("0 tokens");
    expect(metric(null)).toBeNull();
    expect(metric(-1)).toBeNull();
    expect(tokenTotal(row("2026-12-20", NaN, 1))).toBeNull();
  });

  it("keeps boundary dates provided by the server plus blank date controls", () => {
    const daily = dayMap([row("2026-12-21", 450), row("2026-12-19", 2), row("2026-02-30", 4)]);
    expect(chartDays(daily, "2026-12-20", 7)).toEqual([
      "2026-12-13", "2026-12-14", "2026-12-15", "2026-12-16", "2026-12-17",
      "2026-12-18", "2026-12-19", "2026-12-20", "2026-12-21",
    ]);
    expect(peakDay(daily)?.day).toBe("2026-12-21");
    expect(offsetDay("2026-03-08", -1)).toBe("2026-03-07");
    expect(offsetDay("2027-01-01", -1)).toBe("2026-12-31");
  });

  it("compares two disjoint windows using matching daily buckets, excluding today and data outside both", () => {
    const { current, previous, change } = calendarComparison([
      row("2026-12-05", 2000), row("2026-12-06", 50), row("2026-12-12", 25),
      row("2026-12-13", 70, 30), row("2026-12-19", 50), row("2026-12-20", 1000),
    ], "2026-12-20", 7);
    expect(current).toEqual({ start: "2026-12-13", end: "2026-12-19", total: 150, recordedDays: 2 });
    expect(previous).toEqual({ start: "2026-12-06", end: "2026-12-12", total: 75, recordedDays: 2 });
    expect(change).toBe("75 more tokens (100%)");
  });

  it("does not claim a trend if a window is missing, or a percentage if its baseline is zero", () => {
    const result = calendarComparison([row("2026-12-15", 12)], "2026-12-20", 7);
    expect(result.previous.total).toBeNull();
    expect(result.change).toBeNull();
    expect(delta(12, 0)).toBe("12 more tokens; change from zero, no percentage");
    expect(delta(5, 10)).toBe("5 fewer tokens (50%)");
    expect(delta(0, 0)).toBe("No change");
  });
});
