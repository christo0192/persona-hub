/**
 * The data-age line in the page header (design 4.8):
 *   "Status and calls as of 14:00"   "Calls analysed up to 14:35, 2 waiting"
 * Amber when the facts lane is over 2 hours old, red over 6 hours with "Data may be out of date".
 * The level comes from the server (data_freshness().facts_level); times are shown in IST, with the
 * date when it is not today.
 */
import type { DataFreshness } from "../api/types";
import { fmt, istDate, shortDayOf, timeIst } from "../lib/format";

export type FreshnessLevel = "fresh" | "amber" | "red" | "unknown";

export interface FreshnessLine {
  level: FreshnessLevel;
  facts: string;
  analysis: string | null;
  warning: string | null;
}

function when(ts: string, today: string): string {
  return istDate(ts) === today ? timeIst(ts) : `${shortDayOf(ts)}, ${timeIst(ts)}`;
}

export function freshnessLine(f: DataFreshness | undefined | null, failed = false): FreshnessLine {
  if (!f) {
    return failed
      ? { level: "unknown", facts: "Data age unknown", analysis: null, warning: null }
      : { level: "unknown", facts: "Checking data age", analysis: null, warning: null };
  }
  const facts = f.facts_as_of ? `Status and calls as of ${when(f.facts_as_of, f.today)}` : "Status and calls not loaded yet";

  let analysis = f.analysed_through ? `Calls analysed up to ${when(f.analysed_through, f.today)}` : "No calls analysed yet";
  const extra: string[] = [];
  if (f.analysis_waiting > 0) extra.push(`${fmt(f.analysis_waiting)} waiting`);
  if (f.analysis_delayed > 0) extra.push(`${fmt(f.analysis_delayed)} delayed`);
  if (extra.length) analysis += `, ${extra.join(", ")}`;

  const level: FreshnessLevel = f.facts_as_of ? f.facts_level : "red";
  return { level, facts, analysis, warning: level === "red" ? "Data may be out of date" : null };
}
