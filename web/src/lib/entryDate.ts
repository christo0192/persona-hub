/**
 * The formatted date of a lead (`entry_date`): the date the lead entered the funnel, or last came
 * back into it. Buckets are calendar months relative to the SERVER's IST "today":
 *   M0 this month (future dates included), M-1 last month, M-2 the month before, M-3 and older.
 * Nothing here reads the browser's clock or time zone: month names come from the dates the server
 * sends (lead_filter_options.entry_months[].from / to, list_leads.today), and the arithmetic is on
 * the "YYYY-MM-DD" strings themselves.
 */
import type { EntryMonth, EntryMonthOption, IsoDate, LeadFilters } from "../api/types";

export const ENTRY_MONTHS: readonly EntryMonth[] = ["m0", "m1", "m2", "m3_older", "none"];

/** The one help line, used by the filter panel, the column header and the lead page. */
export const ENTRY_HELP = "The date the lead entered the funnel, or last came back into it.";

/** Short bucket names (the owner's words). */
export const ENTRY_LABEL: Record<EntryMonth, string> = {
  m0: "M0",
  m1: "M-1",
  m2: "M-2",
  m3_older: "M-3 and older",
  none: "No formatted date",
};

const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];

export function isEntryMonth(v: unknown): v is EntryMonth {
  return typeof v === "string" && (ENTRY_MONTHS as readonly string[]).includes(v);
}

/** A real calendar date written "YYYY-MM-DD", from 2000-01-01 to 2100-12-31 (the API's range). */
export function isIsoDate(v: unknown): v is IsoDate {
  if (typeof v !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(v)) return false;
  const [y, m, d] = ymd(v);
  if (y < 2000 || y > 2100 || m < 1 || m > 12 || d < 1) return false;
  return d <= daysInMonth(y, m);
}

function ymd(iso: string): [number, number, number] {
  return [Number(iso.slice(0, 4)), Number(iso.slice(5, 7)), Number(iso.slice(8, 10))];
}

function daysInMonth(y: number, m: number): number {
  if (m === 2) return (y % 4 === 0 && y % 100 !== 0) || y % 400 === 0 ? 29 : 28;
  return [4, 6, 9, 11].includes(m) ? 30 : 31;
}

/** "November 2026" for a server date string. */
export function monthYear(iso: IsoDate): string {
  const [y, m] = ymd(iso);
  return `${MONTHS[m - 1] ?? ""} ${y}`;
}

/** "12 Nov 2026" for a server date string. */
export function dayMonYear(iso: IsoDate): string {
  const [y, m, d] = ymd(iso);
  return `${d} ${(MONTHS[m - 1] ?? "").slice(0, 3)} ${y}`;
}

/**
 * The bucket of a formatted date, relative to `today` (the server's IST date): the calendar-month
 * distance; a future date is M0; no date is "none".
 */
export function monthBucket(entryDate: IsoDate | null | undefined, today: IsoDate): EntryMonth {
  if (!entryDate) return "none";
  const [ty, tm] = ymd(today);
  const [y, m] = ymd(entryDate);
  const gap = (ty - y) * 12 + (tm - m);
  if (gap <= 0) return "m0";
  if (gap === 1) return "m1";
  if (gap === 2) return "m2";
  return "m3_older";
}

/** "M-1, November 2026" from the server's option; "M-3 and older" and "No formatted date" as they are. */
export function entryOptionLabel(o: Pick<EntryMonthOption, "code" | "from">): string {
  const name = ENTRY_LABEL[o.code];
  if ((o.code === "m0" || o.code === "m1" || o.code === "m2") && o.from && isIsoDate(o.from)) return `${name}, ${monthYear(o.from)}`;
  return name;
}

/** "15 Nov 2026", "1 to 15 Nov 2026", "1 Nov to 5 Dec 2026", "1 Dec 2026 to 5 Jan 2027". */
export function rangeWords(from: IsoDate, to: IsoDate): string {
  if (from === to) return dayMonYear(from);
  const [fy, fm, fd] = ymd(from);
  const [ty, tm] = ymd(to);
  if (fy === ty && fm === tm) return `${fd} to ${dayMonYear(to)}`;
  if (fy === ty) return `${fd} ${(MONTHS[fm - 1] ?? "").slice(0, 3)} to ${dayMonYear(to)}`;
  return `${dayMonYear(from)} to ${dayMonYear(to)}`;
}

/**
 * What the "Formatted date" button says is chosen: "All", "M-1, November 2026", "No formatted
 * date", "1 to 15 Nov 2026", "From 1 Nov 2026", "Up to 15 Nov 2026". Month names come from the
 * server's options; before they load, the short bucket name.
 */
export function entryFilterWords(
  filters: Pick<LeadFilters, "entry_month" | "entry_from" | "entry_to">,
  options: readonly EntryMonthOption[] | null | undefined,
): string {
  if (filters.entry_month) {
    const o = options?.find((x) => x.code === filters.entry_month);
    return o ? entryOptionLabel(o) : ENTRY_LABEL[filters.entry_month];
  }
  const { entry_from: from, entry_to: to } = filters;
  if (from && to) return rangeWords(from, to);
  if (from) return `From ${dayMonYear(from)}`;
  if (to) return `Up to ${dayMonYear(to)}`;
  return "All";
}

/**
 * The date part of the filters, cleaned: a month wins over dates; bad values are dropped, and so
 * is a range whose From is after its To (the API would refuse it).
 */
export function cleanEntryFilters(f: { entry_month?: unknown; entry_from?: unknown; entry_to?: unknown }): Pick<
  LeadFilters,
  "entry_month" | "entry_from" | "entry_to"
> {
  if (isEntryMonth(f.entry_month)) return { entry_month: f.entry_month };
  const out: Pick<LeadFilters, "entry_from" | "entry_to"> = {};
  if (isIsoDate(f.entry_from)) out.entry_from = f.entry_from;
  if (isIsoDate(f.entry_to)) out.entry_to = f.entry_to;
  if (out.entry_from && out.entry_to && out.entry_from > out.entry_to) return {};
  return out;
}
