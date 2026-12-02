/**
 * The persona statistics row (app.persona_stat.stats) is a free-form object written by the
 * nightly job. The screens read the figures they know by name (leads, enrolled, provisional) and
 * work out the enrolment rate from them; any other number is listed under its own key.
 */
import type { Json } from "../../api/types";

export interface KnownStats {
  leads: number | null;
  enrolled: number | null;
  provisional: number | null;
  /** enrolled / leads, or null when either is missing or leads is 0. */
  rate: number | null;
  /** Other numeric figures, as [key in words, value]. */
  other: [string, number][];
}

const KNOWN = new Set(["leads", "enrolled", "provisional"]);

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
    rate: leads && enrolled != null ? enrolled / leads : null,
    other,
  };
}

/** "25.0%" */
export function ratePct(rate: number | null | undefined, digits = 1): string {
  return rate == null ? "No rate" : `${(100 * rate).toFixed(digits)}%`;
}
