/**
 * Invented formatted-date options in the shape of lead_filter_options.entry_months / entry_dates
 * (server "today" 2026-12-02, IST). The one place tests take this shape from: if the API's shape
 * changes, change it here and in api/types.ts.
 */
import type { EntryMonthOption, LeadFilterOptions } from "../api/types";

export const ENTRY_MONTH_OPTIONS: EntryMonthOption[] = [
  { code: "m0", from: "2026-12-01", to: null, leads: 21 },
  { code: "m1", from: "2026-11-01", to: "2026-11-30", leads: 34 },
  { code: "m2", from: "2026-10-01", to: "2026-10-31", leads: 28 },
  { code: "m3_older", from: null, to: "2026-09-30", leads: 54 },
  { code: "none", from: null, to: null, leads: 3 },
];

export const ENTRY_DATES: NonNullable<LeadFilterOptions["entry_dates"]> = { min: "2026-05-04", max: "2026-12-09" };

/** The same buckets with no lead lacking a date ("No formatted date" then hides). */
export const ENTRY_MONTH_OPTIONS_NO_NONE: EntryMonthOption[] = ENTRY_MONTH_OPTIONS.map((o) => (o.code === "none" ? { ...o, leads: 0 } : o));
