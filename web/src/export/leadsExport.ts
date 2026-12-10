/**
 * "Export to Excel" on Leads: every lead matching the current filters, in the table's order, as a
 * workbook with a "Leads" sheet and an "About this export" sheet. Loaded only when someone exports.
 *
 * api.export_leads_start opens a logged run (or refuses above the cap: no file then); its pages
 * (api.export_leads_page) come in the database's lead-id order, 2,000 at a time, and are sorted
 * here by sort_key with a stable sort, which gives the list's (sort_key, lead_id) order, so the
 * file has the table's order. A run can end with fewer leads than counted at the start (leads that
 * left the caller's scope or the filters meanwhile), or with more, or say that more matched than it
 * holds: the file holds what arrived and the About sheet says which.
 */
import type { QueryClient } from "@tanstack/react-query";
import { AppError, toAppError } from "../api/errors";
import { api } from "../api/functions";
import type { AppRole, DataFreshness, ExportLeadRow, ExportLeadsPage, IsoDate, LeadFilterOptions, LeadFilters, LeadSort, Me } from "../api/types";
import { PAGE_RATE_LIMITED } from "../components/ExportButton";
import { GROUP_NAMES, personaSlot } from "../components/PersonaMark";
import { ENTRY_LABEL, dayMonYear, entryFilterWords, monthBucket, rangeWords } from "../lib/entryDate";
import { fmt } from "../lib/format";
import { BUCKET_LABEL, TODO_STATE } from "../lib/labels";
import { cutCells, writeWorkbook, type Cell, type Column, type Sheet } from "../lib/xlsx/workbook";
import { sortWords } from "../pages/leads/leadsFilters";
import { saveFile } from "./download";
import {
  aboutHead,
  aboutSheet,
  cancelled,
  cutNotes,
  INTERNAL_NOTE,
  IST_NOTE,
  fileStamp,
  lookups,
  yesNo,
  type ExportControl,
  type ExportOutcome,
} from "./common";

export const LEADS_SHEET = "Leads";

// ---------------------------------------------------------------------------
// Order
// ---------------------------------------------------------------------------

/**
 * The table's order (a new array): sort_key ascending, ties kept in the order the rows came in.
 * Pages arrive in lead-id order as the database compares ids (its own collation), and the sort is
 * stable, so ties fall exactly as the list's (sort_key, lead_id) puts them; ids are never compared
 * here, where the browser's string order could differ from the database's.
 */
export function sortExportRows(rows: readonly ExportLeadRow[]): ExportLeadRow[] {
  return [...rows].sort((a, b) => a.sort_key - b.sort_key);
}

// ---------------------------------------------------------------------------
// Columns and rows
// ---------------------------------------------------------------------------

/** The Leads sheet's columns for a role: no PA or Pod for an advisor, PA for a manager, both above. */
export function leadsColumns(role: AppRole): Column[] {
  const cols: Column[] = [
    { header: "Lead ID", kind: "text" },
    { header: "Formatted date", kind: "date" },
    { header: "Month", kind: "text" },
    { header: "Role", kind: "text" },
    { header: "Experience", kind: "text" },
    { header: "City", kind: "text" },
    { header: "Persona", kind: "text" },
    { header: "Persona note", kind: "text" },
    { header: "Lead status", kind: "text" },
    { header: "Status group", kind: "text" },
    { header: "Enrolled", kind: "text" },
    { header: "Prior customer", kind: "text" },
    { header: "Stage", kind: "text" },
    { header: "Promise due", kind: "date" },
    { header: "Follow-up date", kind: "date" },
    { header: "Last call (IST)", kind: "datetime" },
    { header: "Calls dialled", kind: "int" },
    { header: "Calls connected", kind: "int" },
  ];
  if (role !== "pa") cols.push({ header: "PA", kind: "text" });
  if (role === "leadership" || role === "admin") cols.push({ header: "Pod", kind: "text" });
  return cols;
}

/** "P03 <name>" for a persona, the plain words for a group, "Not analysed yet" for none. */
export function personaWords(code: string | null, names: Map<string, string>): string {
  if (!code) return "Not analysed yet";
  if (!personaSlot(code)) return GROUP_NAMES[code] ?? code;
  const name = names.get(code);
  return name ? `${code} ${name}` : code;
}

const PROMISE_STAGES = new Set(["overdue", "due_today", "promise_open"]);

/** One Leads row, in the column order of leadsColumns(role). */
export function leadsRow(r: ExportLeadRow, role: AppRole, today: IsoDate, names: Map<string, string>): Cell[] {
  const provisional = r.persona_code === "PROV" && !!r.persona_suggested;
  const row: Cell[] = [
    r.lead_id,
    { date: r.entry_date },
    ENTRY_LABEL[monthBucket(r.entry_date, today)],
    r.role_domain,
    r.experience_band,
    r.city,
    personaWords(provisional ? r.persona_suggested : r.persona_code, names),
    provisional ? "Provisional: best fit" : null,
    r.lead_status ?? BUCKET_LABEL[r.status_bucket],
    BUCKET_LABEL[r.status_bucket],
    yesNo(r.enrolled),
    yesNo(r.prior_customer),
    TODO_STATE[r.todo_state]?.label ?? r.todo_state,
    { date: PROMISE_STAGES.has(r.todo_state) ? r.promise_due : null },
    { date: r.todo_state === "followup_due" ? r.followup_on : null },
    { at: r.last_call_at },
    r.calls,
    r.connected_calls,
  ];
  if (role !== "pa") row.push(r.owner_name ?? "Not matched");
  if (role === "leadership" || role === "admin") row.push(r.pod ?? "No pod");
  return row;
}

// ---------------------------------------------------------------------------
// The About sheet: the filters in words
// ---------------------------------------------------------------------------

function iso(d: Date): IsoDate {
  return d.toISOString().slice(0, 10);
}

/** The first and last day of the calendar month `back` months before `today`'s (string arithmetic in UTC). */
function monthSpan(today: IsoDate, back: number): { from: IsoDate; to: IsoDate } {
  const y = Number(today.slice(0, 4));
  const m = Number(today.slice(5, 7)) - 1;
  return { from: iso(new Date(Date.UTC(y, m - back, 1))), to: iso(new Date(Date.UTC(y, m - back + 1, 0))) };
}

/** The formatted-date filter with its days, from the run's day: "M-1, 1 to 30 Nov 2026". */
export function entryWords(f: Pick<LeadFilters, "entry_month" | "entry_from" | "entry_to">, today: IsoDate): string {
  switch (f.entry_month) {
    case "m0":
      return `${ENTRY_LABEL.m0}, from ${dayMonYear(monthSpan(today, 0).from)}`;
    case "m1":
    case "m2": {
      const s = monthSpan(today, f.entry_month === "m1" ? 1 : 2);
      return `${ENTRY_LABEL[f.entry_month]}, ${rangeWords(s.from, s.to)}`;
    }
    case "m3_older":
      return `${ENTRY_LABEL.m3_older}, up to ${dayMonYear(monthSpan(today, 3).to)}`;
    case "none":
      return ENTRY_LABEL.none;
    default:
      return entryFilterWords(f, null);
  }
}

/** One line per active filter, in words ("Lead status: Follow up, Interested"); none when no filter. */
export function filterLines(filters: LeadFilters, today: IsoDate, options: LeadFilterOptions | null | undefined, names: Map<string, string>): string[] {
  const out: string[] = [];
  if (filters.statuses?.length) out.push(`Lead status: ${filters.statuses.join(", ")}`);
  else if (filters.buckets?.length) out.push(`Lead status: ${filters.buckets.map((b) => BUCKET_LABEL[b] ?? b).join(", ")}`);
  if (filters.entry_month || filters.entry_from || filters.entry_to) out.push(`Formatted date: ${entryWords(filters, today)}`);
  if (filters.stages?.length) out.push(`Stage: ${filters.stages.map((s) => TODO_STATE[s]?.label ?? s).join(", ")}`);
  if (filters.personas?.length) out.push(`Persona: ${filters.personas.map((p) => personaWords(p, names)).join(", ")}`);
  if (filters.todo) out.push(`Show: ${filters.todo === "today" ? "Calls to make today" : "Promises due"}`);
  if (filters.enrolled != null) out.push(`Enrolled: ${filters.enrolled ? "Enrolled" : "Not enrolled"}`);
  if (filters.prior_customer != null) out.push(`Prior customer: ${filters.prior_customer ? "Prior customer" : "Not a prior customer"}`);
  if (filters.pod) out.push(`Pod: ${filters.pod}`);
  if (filters.pa != null) {
    const p = options?.pas?.find((x) => x.person_id === filters.pa);
    out.push(`PA: ${p?.name ?? `Person ${filters.pa}`}`);
  }
  return out;
}

function capitalise(s: string): string {
  return s.charAt(0).toUpperCase() + s.slice(1);
}

/** The cap refusal, in words. */
export function capMessage(total: number, cap: number): string {
  return `This list has ${fmt(total)} leads. An export holds at most ${fmt(cap)}. Narrow the filters, for example one pod or one formatted-date month, and export again.`;
}

// ---------------------------------------------------------------------------
// The run
// ---------------------------------------------------------------------------

export interface LeadsExportArgs extends ExportControl {
  me: Me;
  filters: LeadFilters;
  sort: LeadSort;
  /** lead_filter_options as the page has them (PA names for the About sheet) */
  options?: LeadFilterOptions | null;
  /** persona names by code */
  names: Map<string, string>;
  freshness?: DataFreshness | null;
}

export type LeadsExportResult =
  | { kind: "file"; blob: Blob; fileName: string; written: number; planned: number }
  | { kind: "too_many"; total: number; cap: number; message: string };

/**
 * What the last page says about leads that matched after the start and are not in the file. Read
 * defensively, as a count or a flag under any of the names a server may use: null when it says
 * nothing, else the count when it gives one (0 when only a flag).
 */
export function leftOut(page: ExportLeadsPage, inFile: number): { count: number | null } | null {
  const p = page as unknown as Record<string, unknown>;
  for (const k of ["more_matched", "left_out", "not_in_file", "more"]) {
    const v = p[k];
    if (typeof v === "number" && Number.isFinite(v) && v > 0) return { count: v };
  }
  for (const k of ["matched", "matched_now", "total_now"]) {
    const v = p[k];
    if (typeof v === "number" && Number.isFinite(v) && v > inFile) return { count: v - inFile };
  }
  for (const k of ["more_exist", "more_than_planned", "more_matched", "more"]) if (p[k] === true) return { count: null };
  return null;
}

/** One page; a lost answer is asked for once more (the server serves the same page again). */
async function readPage(exportId: string, after: string | null, c: ExportControl): Promise<ExportLeadsPage> {
  const once = () => api.export_leads_page({ p_export_id: exportId, p_after: after }, { signal: c.signal });
  try {
    try {
      return await once();
    } catch (e) {
      if (c.signal?.aborted) throw cancelled();
      if (toAppError(e).kind !== "network") throw e;
      return await once();
    }
  } catch (e) {
    if (c.signal?.aborted) throw cancelled();
    const err = toAppError(e);
    // pages count against the hourly limit for lists, not for exports: say so apart
    if (err.kind === "rate_limited") throw new AppError("rate_limited", { code: PAGE_RATE_LIMITED, status: err.status });
    throw err;
  }
}

/** Pages of a run, in the order they arrive (the database's lead-id order); stops at the run's end. */
async function fetchRows(
  exportId: string,
  start: { total: number; cap: number },
  pageSize: number,
  c: ExportControl,
): Promise<{ rows: ExportLeadRow[]; planned: number; leftOut: { count: number | null } | null }> {
  const byId = new Map<string, ExportLeadRow>();
  let after: string | null = null;
  let planned = start.total;
  let last: ExportLeadsPage | null = null;
  // a run may hold more than counted at the start (up to the cap); never loop for ever
  const maxPages = Math.ceil(Math.max(start.total, start.cap || 0, 1) / Math.max(pageSize, 1)) + 3;
  for (let page = 0; page < maxPages; page++) {
    if (c.signal?.aborted) throw cancelled();
    const res = await readPage(exportId, after, c);
    last = res;
    for (const r of res.rows ?? []) if (!byId.has(r.lead_id)) byId.set(r.lead_id, r);
    if (typeof res.planned === "number") planned = res.planned;
    c.onProgress?.({ phase: "loading", sent: byId.size, total: Math.max(planned, byId.size) });
    if (!res.next_after || !res.rows?.length) break;
    after = res.next_after;
  }
  return { rows: [...byId.values()], planned, leftOut: last ? leftOut(last, byId.size) : null };
}

/** What the About sheet says when the file holds a different number of leads than counted at the start. */
export function countNotes(inFile: number, planned: number, out: { count: number | null } | null): string[] {
  const notes: string[] = [];
  if (inFile > planned) notes.push(`More leads matched while the export ran: this file holds ${fmt(inFile)}, ${fmt(planned)} were counted at the start.`);
  if (out?.count) {
    notes.push(`${fmt(out.count)} more ${out.count === 1 ? "lead" : "leads"} matched after the export started and ${out.count === 1 ? "is" : "are"} not in this file. Export again for a complete file.`);
  } else if (out) {
    notes.push("More leads matched after the export started and are not in this file. Export again for a complete file.");
  } else if (inFile < planned) {
    notes.push("Fewer leads than counted at the start: some leads left your scope or the filters while the export ran.");
  }
  return notes;
}

/** Builds the workbook (no download). */
export async function buildLeadsExport(a: LeadsExportArgs): Promise<LeadsExportResult> {
  a.onProgress?.({ phase: "starting" });
  const start = await api.export_leads_start({ p_filters: a.filters, p_sort: a.sort }, { signal: a.signal });
  if (!start.ok) return { kind: "too_many", total: start.total, cap: start.cap, message: capMessage(start.total, start.cap) };
  if (!start.export_id) throw new AppError("server", { code: "no_export_id" });
  a.onProgress?.({ phase: "loading", sent: 0, total: start.total });
  const got = await fetchRows(start.export_id, start, start.page_size || 2000, a);
  if (a.signal?.aborted) throw cancelled();
  a.onProgress?.({ phase: "building" });

  const rows = sortExportRows(got.rows);
  const leads: Sheet = {
    name: LEADS_SHEET,
    columns: leadsColumns(a.me.role),
    rows: rows.map((r) => leadsRow(r, a.me.role, start.today, a.names)),
    autoFilter: true,
  };
  const lines = filterLines(a.filters, start.today, a.options, a.names);
  const about: Cell[][] = [
    ...aboutHead("Leads", a.me, start.generated_at, a.freshness),
    ...(lines.length ? lines.map((l): Cell[] => ["Filter", l]) : [["Filters", "None"]]),
    ["Sort", capitalise(sortWords(a.sort))],
    ["Leads counted at the start", got.planned],
    ["Leads in this file", rows.length],
  ];
  about.push(...countNotes(rows.length, got.planned, got.leftOut).map((t): Cell[] => ["Note", t]));
  about.push(["Note", IST_NOTE], ["Note", "Text is exactly as stored."], ...cutNotes(cutCells([leads])), ["Note", INTERNAL_NOTE]);

  const blob = await writeWorkbook([aboutSheet(about), leads], { activeSheet: 1, signal: a.signal });
  return { kind: "file", blob, fileName: `Persona Hub leads ${fileStamp(start.generated_at)} IST.xlsx`, written: rows.length, planned: got.planned };
}

/** The button's entry point: names and the data age from the page's cache, then exportLeads. */
export async function exportLeadsFromPage(a: Omit<LeadsExportArgs, "names" | "freshness"> & { qc: QueryClient }): Promise<ExportOutcome> {
  const { qc, ...rest } = a;
  const { names, freshness } = await lookups(qc);
  if (a.signal?.aborted) throw cancelled();
  return exportLeads({ ...rest, names, freshness });
}

/** Builds the workbook and hands it to the browser as a download. */
export async function exportLeads(a: LeadsExportArgs): Promise<ExportOutcome> {
  const r = await buildLeadsExport(a);
  if (r.kind === "too_many") return { kind: "refused", text: r.message };
  if (a.signal?.aborted) throw cancelled();
  saveFile(r.blob, r.fileName);
  return { kind: "saved", text: `Downloaded ${r.fileName} (${fmt(r.written)} ${r.written === 1 ? "lead" : "leads"})` };
}
