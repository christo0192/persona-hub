/** Formatting helpers. Dates and times are shown in IST (Asia/Kolkata), as the server computes "today". */

export const TZ = "Asia/Kolkata";

const intFmt = new Intl.NumberFormat("en-US");

/** 12,480 */
export function fmt(n: number | null | undefined): string {
  return n == null || Number.isNaN(n) ? "0" : intFmt.format(n);
}

/** "6.0%" or "No rate" when the denominator is zero. */
export function pct(part: number, whole: number, digits = 1): string {
  return whole ? `${((100 * part) / whole).toFixed(digits)}%` : "No rate";
}

/** pl(1, "lead") = "lead", pl(2, "lead") = "leads" */
export function pl(n: number, one: string, many?: string): string {
  return n === 1 ? one : (many ?? `${one}s`);
}

function parts(date: Date, options: Intl.DateTimeFormatOptions): Record<string, string> {
  const out: Record<string, string> = {};
  for (const p of new Intl.DateTimeFormat("en-GB", { timeZone: TZ, ...options }).formatToParts(date)) {
    out[p.type] = p.value;
  }
  return out;
}

/** A plain date string from the server ("2026-12-02") as a Date at noon UTC, so no zone shifts the day. */
export function dateOnly(iso: string): Date {
  return new Date(`${iso.slice(0, 10)}T12:00:00Z`);
}

/** "Wednesday 2 December" for a server date string. */
export function longDay(isoDate: string): string {
  const p = parts(dateOnly(isoDate), { weekday: "long", day: "numeric", month: "long", timeZone: "UTC" });
  return `${p.weekday} ${p.day} ${p.month}`;
}

/** "2 December" for a server date string. */
export function dayMonth(isoDate: string): string {
  const p = parts(dateOnly(isoDate), { day: "numeric", month: "long", timeZone: "UTC" });
  return `${p.day} ${p.month}`;
}

/** "6 October 2026" for a server date string. */
export function dayMonthYear(isoDate: string): string {
  const p = parts(dateOnly(isoDate), { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
  return `${p.day} ${p.month} ${p.year}`;
}

/** "2 Dec" for a server date string. */
export function shortDay(isoDate: string): string {
  const p = parts(dateOnly(isoDate), { day: "numeric", month: "short", timeZone: "UTC" });
  return `${p.day} ${p.month}`;
}

/** "December" for a server date string. */
export function monthName(isoDate: string): string {
  return parts(dateOnly(isoDate), { month: "long", timeZone: "UTC" }).month ?? "";
}

/** "14:05" in IST for a timestamp. */
export function timeIst(ts: string | Date): string {
  const p = parts(typeof ts === "string" ? new Date(ts) : ts, { hour: "2-digit", minute: "2-digit", hourCycle: "h23" });
  return `${p.hour}:${p.minute}`;
}

/** "14:05:09" in IST for a timestamp (two calls in the same minute). */
export function timeIstSec(ts: string | Date): string {
  const p = parts(typeof ts === "string" ? new Date(ts) : ts, { hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23" });
  return `${p.hour}:${p.minute}:${p.second}`;
}

/** The IST calendar date of a timestamp, as "2026-12-02". */
export function istDate(ts: string | Date): string {
  const p = parts(typeof ts === "string" ? new Date(ts) : ts, { year: "numeric", month: "2-digit", day: "2-digit" });
  return `${p.year}-${p.month}-${p.day}`;
}

/** "2 Dec" for a timestamp, in IST. */
export function shortDayOf(ts: string): string {
  return shortDay(istDate(ts));
}

/** Days from a to b (server date strings). */
export function daysBetween(a: string, b: string): number {
  return Math.round((dateOnly(b).getTime() - dateOnly(a).getTime()) / 86400000);
}
