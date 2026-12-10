/**
 * "Export to Excel" on Leads: every lead matching the current filters, in the table's order, as a
 * workbook with a "Leads" sheet and an "About this export" sheet. Loaded only when someone exports.
 *
 * api.export_leads_start opens a logged run (or refuses above the cap: no file then); its pages
 * (api.export_leads_page) come in lead-id order, 2,000 at a time, and are sorted here by
 * (sort_key, lead_id), the key the leads list orders by, so the file has the table's order. A
 * run can end with fewer leads than counted at the start (leads that left the caller's scope or
 * the filters meanwhile): the file then holds what arrived and the About sheet gives both numbers.
 */
import type { QueryClient } from "@tanstack/react-query";
import { AppError, toAppError } from "../api/errors";
import { api } from "../api/functions";
import type { AppRole, DataFreshness, ExportLeadRow, IsoDate, LeadFilterOptions, LeadFilters, LeadSort, Me } from "../api/types";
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

/** Plain string order, as the server compares lead ids. */
function byString(a: string, b: string): number {
  return a < b ? -1 : a > b ? 1 : 0;
}

/** The table's order: sort_key, then lead id, both ascending (a new array). */
export function sortExportRows(rows: readonly ExportLeadRow[]): ExportLeadRow[] {
  return [...rows].sort((a, b) => a.sort_key - b.sort_key || byString(a.lead_id, b.lead_id));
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

/** Pages of a run, in order; stops at the end of the run. A lost answer is asked for once more. */
async function fetchRows(exportId: string, total: number, pageSize: number, c: ExportControl): Promise<{ rows: ExportLeadRow[]; sent: number; planned: number }> {
  const byId = new Map<string, ExportLeadRow>();
  let after: string | null = null;
  let sent = 0;
  let planned = total;
  const maxPages = Math.ceil(Math.max(total, 1) / Math.max(pageSize, 1)) + 3;
  for (let page = 0; page < maxPages; page++) {
    if (c.signal?.aborted) throw cancelled();
    let res;
    try {
      res = await api.export_leads_page({ p_export_id: exportId, p_after: after }, { signal: c.signal });
    } catch (e) {
      if (c.signal?.aborted) throw cancelled();
      const err = toAppError(e);
      if (err.kind !== "network") throw err;
      // the answer was lost: the server serves the same page again for the same p_after
      res = await api.export_leads_page({ p_export_id: exportId, p_after: after }, { signal: c.signal });
    }
    for (const r of res.rows ?? []) byId.set(r.lead_id, r);
    sent = res.sent ?? byId.size;
    planned = res.planned ?? planned;
    c.onProgress?.({ phase: "loading", sent: byId.size, total: planned });
    if (!res.next_after || !res.rows?.length) break;
    after = res.next_after;
  }
  return { rows: [...byId.values()], sent, planned };
}

/** Builds the workbook (no download). */
export async function buildLeadsExport(a: LeadsExportArgs): Promise<LeadsExportResult> {
  a.onProgress?.({ phase: "starting" });
  const start = await api.export_leads_start({ p_filters: a.filters, p_sort: a.sort }, { signal: a.signal });
  if (!start.ok) return { kind: "too_many", total: start.total, cap: start.cap, message: capMessage(start.total, start.cap) };
  if (!start.export_id) throw new AppError("server", { code: "no_export_id" });
  a.onProgress?.({ phase: "loading", sent: 0, total: start.total });
  const got = await fetchRows(start.export_id, start.total, start.page_size || 2000, a);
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
  if (rows.length < got.planned) {
    about.push(["Note", "Fewer leads than counted at the start: some leads left your scope or the filters while the export ran."]);
  }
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
