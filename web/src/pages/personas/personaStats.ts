/**
 * The persona statistics row (app.persona_stat.stats) is a free-form object written by the
 * nightly job, or for the earlier analysis's as-of day by its importer. The screens read the
 * figures they know by name (leads, enrolled, provisional, and new_method_leads: how many of the
 * leads the per-call method placed, design 7.11) and work out the enrolment rate from them; any
 * other number is listed under its own key. The importer's row carries the approved figures and,
 * beside them, `loaded` and `provisional_loaded`: how many of those leads are in the lead list now.
 *
 * Which row is live and which is the approved analysis is decided by the API (`kind` and
 * `approved` of PersonaFigures), never guessed here from `source` or `method`. Owner decision:
 * once live figures exist they are the main number, labelled with their date, and one quiet line
 * under each gives the approved figure with its date; before that the approved figure is the main
 * number and nothing is shown under it.
 */
import type { Json, PersonaFigures, PersonaStatRow } from "../../api/types";
import { dayMonth, dayMonthYear, fmt, pl, shortDay } from "../../lib/format";

/** True when the main figure is the nightly job's live figure. */
export const isLive = (f: PersonaFigures | null | undefined): boolean => f?.kind === "live";

/** The approved row shown under a live figure (null while the main figure is itself the approved one). */
export function underRow(f: PersonaFigures | null | undefined): PersonaStatRow | null {
  return f?.kind === "live" ? f.approved : null;
}

/** The approved analysis's row, wherever it is: under a live figure, or the main figure itself. */
export function approvedRow(f: PersonaFigures | null | undefined): PersonaStatRow | null {
  if (!f) return null;
  return f.kind === "live" ? f.approved : { as_of: f.as_of, stats: f.stats };
}

export interface KnownStats {
  leads: number | null;
  enrolled: number | null;
  provisional: number | null;
  /** Of the leads, those placed by the per-call method since launch (null before the nightly job). */
  newMethod: number | null;
  /** The importer's row: of the approved leads, how many are in the lead list now (null on a nightly row). */
  loaded: number | null;
  /** The importer's row: of the approved provisional leads, how many are in the lead list now. */
  provisionalLoaded: number | null;
  /** enrolled / leads, or null when either is missing or leads is 0. */
  rate: number | null;
  /** Other numeric figures, as [key in words, value]. */
  other: [string, number][];
}

const KNOWN = new Set(["leads", "enrolled", "provisional", "new_method_leads", "loaded", "provisional_loaded"]);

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
    loaded: num(s.loaded),
    provisionalLoaded: num(s.provisional_loaded),
    rate: leads && enrolled != null ? enrolled / leads : null,
    other,
  };
}

/** "25.0%" */
export function ratePct(rate: number | null | undefined, digits = 1): string {
  return rate == null ? "No rate" : `${(100 * rate).toFixed(digits)}%`;
}

/**
 * "Every lead, as of 3 Dec" for the approved figure (as before live figures existed), "Live count of
 * every lead, as of 2 December" for a live one, plus the method split of design 7.11 once the
 * nightly job writes it.
 */
export function allLeadsSub(asOf: string, newMethod: number | null, live = false): string {
  const base = live ? `Live count of every lead, as of ${dayMonth(asOf)}` : `Every lead, as of ${shortDay(asOf)}`;
  return newMethod == null ? base : `${base}; of which read call by call since launch: ${fmt(newMethod)}`;
}

/** "Approved analysis, 6 October 2026: 1,200 leads", or null when the row has no lead count. */
export function approvedLeadsLine(row: PersonaStatRow): string | null {
  const s = readStats(row.stats);
  return s.leads == null ? null : `Approved analysis, ${dayMonthYear(row.as_of)}: ${fmt(s.leads)} ${pl(s.leads, "lead")}`;
}

/** "Approved analysis, 6 October 2026: 60 of 1,200 enrolled (5.0%)", or null without both counts. */
export function approvedEnrolledLine(row: PersonaStatRow): string | null {
  const s = readStats(row.stats);
  if (s.leads == null || s.enrolled == null) return null;
  const rate = s.rate == null ? "" : ` (${ratePct(s.rate)})`;
  return `Approved analysis, ${dayMonthYear(row.as_of)}: ${fmt(s.enrolled)} of ${fmt(s.leads)} enrolled${rate}`;
}

/**
 * The personas list's note on its figure columns: which figures they are and as of when. Null
 * when no persona has figures. Without a live figure it reads as before ("... as of 30 Nov.").
 */
export function figuresNote(list: (PersonaFigures | null | undefined)[]): string | null {
  const rows = list.filter((f): f is PersonaFigures => !!f);
  if (!rows.length) return null;
  const latest = (days: string[]) => days.sort().pop();
  const liveAsOf = latest(rows.filter((f) => f.kind === "live").map((f) => f.as_of));
  if (!liveAsOf) return `All leads, enrolled and rate are for every lead, as of ${shortDay(latest(rows.map((f) => f.as_of)) as string)}.`;
  const approvedAsOf = latest(rows.map(underRow).filter((r): r is PersonaStatRow => !!r).map((r) => r.as_of));
  const under = approvedAsOf ? ` The line marked Approved under each is the approved analysis of ${dayMonthYear(approvedAsOf)}.` : "";
  return `All leads, enrolled and rate are live figures for every lead, as of ${dayMonth(liveAsOf)}.${under}`;
}

type LoadedFigures = Pick<KnownStats, "leads" | "loaded" | "provisional" | "provisionalLoaded">;

const isAre = (n: number) => (n === 1 ? "is" : "are");

/**
 * One plain line when the importer's row counts more approved leads than the lead list holds now:
 * "1,200 leads as approved on 30 Sep; 1,150 of them are in the current lead list." The provisional
 * leads are added only when they differ too. Null when the numbers are equal, or on a row without
 * the loaded counts (a nightly row).
 */
export function approvedLine(asOf: string, s: LoadedFigures): string | null {
  const day = shortDay(asOf);
  const leadsShort = s.leads != null && s.loaded != null && s.loaded < s.leads;
  const provShort = s.provisional != null && s.provisionalLoaded != null && s.provisionalLoaded < s.provisional;
  const parts: string[] = [];
  if (leadsShort && s.leads != null && s.loaded != null) {
    parts.push(`${fmt(s.leads)} ${pl(s.leads, "lead")} as approved on ${day}; ${fmt(s.loaded)} of them ${isAre(s.loaded)} in the current lead list.`);
  }
  if (provShort && s.provisional != null && s.provisionalLoaded != null) {
    const head = leadsShort ? "Provisional" : `Provisional leads as approved on ${day}`;
    parts.push(`${head}: ${fmt(s.provisional)}; ${fmt(s.provisionalLoaded)} of them ${isAre(s.provisionalLoaded)} in the current lead list.`);
  }
  return parts.length ? parts.join(" ") : null;
}

/** The same line for the personas list: the importer's rows of every persona, added up. */
export function approvedLineAll(rows: ({ as_of: string; stats: Record<string, Json> } | null | undefined)[]): string | null {
  const own = rows
    .filter((r): r is { as_of: string; stats: Record<string, Json> } => !!r)
    .map((r) => ({ asOf: r.as_of, s: readStats(r.stats) }))
    .filter((r) => r.s.loaded != null);
  const asOf = own.map((r) => r.asOf).sort().pop();
  if (!asOf) return null;
  const sum = (pick: (s: KnownStats) => number | null) => own.reduce((a, r) => a + (pick(r.s) ?? 0), 0);
  return approvedLine(asOf, {
    leads: sum((s) => s.leads),
    loaded: sum((s) => s.loaded),
    provisional: sum((s) => s.provisional),
    provisionalLoaded: sum((s) => s.provisionalLoaded),
  });
}