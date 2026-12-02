/**
 * The persona statistics row (app.persona_stat.stats) is a free-form object written by the
 * nightly job. The screens read the figures they know by name (leads, enrolled, provisional, and
 * new_method_leads: how many of the leads the per-call method placed, design 7.11) and work out
 * the enrolment rate from them; any other number is listed under its own key.
 */
import type { Json } from "../../api/types";
import { fmt, shortDay } from "../../lib/format";

export interface KnownStats {
  leads: number | null;
  enrolled: number | null;
  provisional: number | null;
  /** Of the leads, those placed by the per-call method since launch (null before the nightly job). */
  newMethod: number | null;
  /** enrolled / leads, or null when either is missing or leads is 0. */
  rate: number | null;
  /** Other numeric figures, as [key in words, value]. */
  other: [string, number][];
}

const KNOWN = new Set(["leads", "enrolled", "provisional", "new_method_leads"]);

const num = (v: Json | undefined): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);

/** "quote_pass_rate" -> "Quote pass rate" */
export function keyWords(key: string): string {
  const s = key.replace(/[_-]+/g, " ").trim();
  return s ? s.charAt(0).toUpperCase() + s.slice(1).toLowerCase() : key;
}

export function readStats(stats: Record<string, Json> | null | undefined): KnownStats {
  const s = stats ?? {};
  const leads = num(s.leads);
  const enrolled = num(s.enrolled);
  const other: [string, number][] = [];
  for (const [k, v] of Object.entries(s)) {
    const n = num(v);
    if (!KNOWN.has(k) && n != null) other.push([keyWords(k), n]);
  }
  return {
    leads,
    enrolled,
    provisional: num(s.provisional),
    newMethod: num(s.new_method_leads),
    rate: leads && enrolled != null ? enrolled / leads : null,
    other,
  };
}

/** "25.0%" */
export function ratePct(rate: number | null | undefined, digits = 1): string {
  return rate == null ? "No rate" : `${(100 * rate).toFixed(digits)}%`;
}

/** "Every lead, as of 3 Dec", plus the method split of design 7.11 once the nightly job writes it. */
export function allLeadsSub(asOf: string, newMethod: number | null): string {
  const base = `Every lead, as of ${shortDay(asOf)}`;
  return newMethod == null ? base : `${base}; of which read call by call since launch: ${fmt(newMethod)}`;
}