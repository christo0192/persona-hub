/**
 * "Export to Excel" on the lead page: everything api.open_lead returns about one lead, plus every
 * page of its activity (up to 1,000 entries), as a workbook of fixed sheets. Driven by the API data
 * only (never by the page's layout), with the page's own words and pairing rules (tabsLogic.ts,
 * logic.ts), so each objection appears once, as on the Objections tab. The lead's chat and call
 * transcripts are not exported. Loaded only when someone exports.
 */
import type { QueryClient } from "@tanstack/react-query";
import { api } from "../api/functions";
import type { ActivityRow, DataFreshness, Json, LeadItem, Me, OpenLead } from "../api/types";
import { ENTRY_LABEL, monthBucket } from "../lib/entryDate";
import { fmt, istDate } from "../lib/format";
import { BUCKET_LABEL, TODO_REASON, TODO_STATE } from "../lib/labels";
import { cutCells, writeWorkbook, type Cell, type Column, type Sheet } from "../lib/xlsx/workbook";
import {
  ACTIVITY_KIND,
  ACTIVITY_SOURCE,
  ANALYSIS_STATE,
  CALL_LIST_LIMIT,
  CRM_STAGE,
  dialsComplete,
  GAP_SOURCE,
  madeByWords,
  notEnrolledView,
  placementAnchor,
  promiseView,
  skillGapsView,
  sortPromises,
  speakerWords,
} from "../pages/lead/logic";
import { callNumbers, evidenceIds, ON_CALL_WORD, pairObjections, questionRows, resultState, unlistedCalls } from "../pages/lead/tabsLogic";
import { saveFile } from "./download";
import { aboutHead, aboutSheet, cancelled, cutNotes, INTERNAL_NOTE, IST_NOTE, lookups, NONE_FOR_LEAD, yesNo, type ExportControl, type ExportOutcome } from "./common";
import { personaWords } from "./leadsExport";

/** The sheets after "About this export", in order. Fixed names: at most 31 characters each. */
export const LEAD_SHEETS = [
  "Lead facts",
  "Story and summary",
  "Call summaries",
  "What they said",
  "Objections",
  "Questions",
  "Skill gaps",
  "Why not enrolled",
  "Advisor by call",
  "Promises",
  "Calls",
  "Activity",
] as const;
type LeadSheet = (typeof LEAD_SHEETS)[number];

/** Server and export caps (docs/api.md): a section this long may have been cut. */
export const CAPS = { items: 500, exchanges: 200, promises: 200, dials: 400, activityRows: 1000, activityPages: 20 } as const;

export interface LeadContext {
  me: Me;
  /** the export run's IST day (month buckets) */
  today: string;
  generatedAt: string;
  /** when the lead's data was read (api.open_lead) */
  readAt?: string | null;
  labels: Map<string, string>;
  names: Map<string, string>;
  freshness?: DataFreshness | null;
}

function sheet(name: LeadSheet, columns: Column[], rows: Cell[][], autoFilter = true): Sheet {
  return { name, columns, rows: rows.length ? rows : [[NONE_FOR_LEAD]], autoFilter };
}

const FIELD_VALUE: Column[] = [
  { header: "Field", kind: "label", width: 28 },
  { header: "Value", kind: "long", width: 80 },
];

const label = (labels: Map<string, string>, code: string | null | undefined) => (code ? (labels.get(code) ?? code) : null);

function minuteOf(v: number | null | undefined): number | null {
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

/** Whose words an item's quote is, in the page's words. */
function sourceWords(source: LeadItem["source"]): string | null {
  switch (source) {
    case "stated":
      return "The lead said";
    case "confirmed_summary":
      return "Advisor's summary, confirmed by the lead";
    case "advisor_turn":
      return "Said by the advisor";
    case "ai_assessed":
      return GAP_SOURCE.ai_assessed;
    default:
      return null;
  }
}

function text(v: unknown): string | null {
  return typeof v === "string" && v.trim() ? v : null;
}

// ---------------------------------------------------------------------------
// The sheets
// ---------------------------------------------------------------------------

export function factsSheet(data: OpenLead, c: LeadContext): Sheet {
  const { lead, state } = data;
  const p = data.persona;
  const code = p?.persona_code ?? null;
  const anchor = placementAnchor(p?.placement);
  const rows: Cell[][] = [
    ["Lead ID", lead.lead_id],
    ["CRM record", lead.sf_record_id],
    ["Lead status", lead.lead_status ?? BUCKET_LABEL[lead.status_bucket]],
    ["Status group", BUCKET_LABEL[lead.status_bucket]],
    ["Stage", TODO_STATE[state.todo_state]?.label ?? state.todo_state],
    ["Why this stage", state.todo_reason ? (TODO_REASON[state.todo_reason] ?? state.todo_reason) : null],
    ["Promise due", { date: state.promise_due }],
    ["Stage in the CRM", lead.stage ? (CRM_STAGE[lead.stage] ?? lead.stage) : null],
    ["PA", lead.owner_name ?? (lead.owner_name_raw ? `${lead.owner_name_raw} (not matched to anyone in HR)` : "Not known")],
    ["Manager", lead.manager_name],
    ["Pod", lead.pod],
    ["Formatted date", { date: lead.entry_date }],
    ["Month", ENTRY_LABEL[monthBucket(lead.entry_date, c.today)]],
    ["Enrolled", yesNo(lead.enrolled || lead.stage === "enrolled")],
    ["Sale date", { date: lead.sale_date }],
    ["Prior customer", yesNo(lead.prior_customer)],
    ["Calls dialled", lead.calls],
    ["Calls connected", lead.connected_calls],
    ["First call (IST)", { at: lead.first_call_at }],
    ["Last call (IST)", { at: lead.last_call_at }],
    ["Last connected (IST)", { at: lead.last_connected_at }],
    ["Follow-up on", { date: lead.followup_on }],
    ["Call again on", { date: lead.recontact_on }],
    ["Role", lead.role_domain],
    ["Experience", lead.experience_band],
    ["City", lead.city],
    ["Came from", lead.channel],
    ["Course", lead.course],
    ["Not in the CRM data since (IST)", { at: lead.missing_since }],
    ["Persona", personaWords(code === "PROV" && p?.persona_suggested ? p.persona_suggested : code, c.names)],
    ["Persona note", code === "PROV" ? "Provisional: best fit" : null],
    ["Placed on", anchor ? label(c.labels, anchor.category) : null],
    ["Placed on (code)", anchor?.category ?? null],
    ["How it was placed", text(p?.placement?.how)],
    ["Why it was placed", text(p?.placement?.reason)],
    ["Persona placed at (IST)", { at: p?.qualified_at ?? null }],
  ];
  return { name: "Lead facts", columns: FIELD_VALUE, rows, autoFilter: false };
}

export function storySheet(data: OpenLead): Sheet {
  const i = data.insight;
  const card = i?.card;
  const story = card?.story && typeof card.story === "object" && text(card.story.text) ? card.story : null;
  const nums = callNumbers(data);
  const rows: Cell[][] = [];
  if (story) {
    rows.push(["Story", story.text], ["What changed", story.what_changed]);
    rows.push(["Story as of call", nums.get(story.as_of_call_id) ?? null], ["Story as of (IST)", { at: story.as_of_call_at }]);
    rows.push(["Calls the story covers", story.calls_covered], ["Story out of date", yesNo(story.stale)]);
  }
  if (text(card?.summary)) rows.push(["Summary", card!.summary as string]);
  if (text(card?.situation)) rows.push(["Situation", card!.situation as string]);
  if (i) rows.push(["Analysed through (IST)", { at: i.analysed_through }], ["Calls since the analysis", i.calls_since_analysis]);
  return { name: "Story and summary", columns: FIELD_VALUE, rows: rows.length ? rows : [[NONE_FOR_LEAD]], autoFilter: false };
}

export function summariesSheet(data: OpenLead): Sheet {
  const nums = callNumbers(data);
  const list = Array.isArray(data.insight?.card?.call_summaries) ? data.insight!.card.call_summaries! : [];
  const rows = list
    .filter((r) => r && text(r.summary))
    .slice()
    .sort((a, b) => String(a.started_at).localeCompare(String(b.started_at)))
    .map((r): Cell[] => [{ at: r.started_at }, nums.get(r.call_id) ?? null, r.summary]);
  return sheet("Call summaries", [{ header: "Call date (IST)", kind: "datetime" }, { header: "Call no.", kind: "int" }, { header: "Summary", kind: "long" }], rows);
}

export function saidSheet(data: OpenLead, c: LeadContext): Sheet {
  const nums = callNumbers(data);
  const rows: Cell[][] = [];
  for (const i of data.items) {
    if (i.kind !== "pain" && i.kind !== "motivation" && i.kind !== "outcome") continue;
    rows.push([
      ON_CALL_WORD[i.kind],
      label(c.labels, i.category),
      i.category,
      i.quote,
      i.what,
      i.call_id ? (nums.get(i.call_id) ?? null) : null,
      { at: i.call_started_at },
      minuteOf(i.minute),
      yesNo(i.is_primary),
      sourceWords(i.source),
      yesNo(i.provisional),
    ]);
  }
  const pay = Array.isArray(data.insight?.card?.pay_quotes) ? data.insight!.card.pay_quotes! : [];
  for (const q of pay) {
    if (!q || (!text(q.quote) && !text(q.category))) continue;
    rows.push(["Pay", text(q.category), null, text(q.quote), null, null, null, null, null, "The lead said", null]);
  }
  return sheet("What they said", [
    { header: "Kind", kind: "text" },
    { header: "Category", kind: "text" },
    { header: "Category code", kind: "text" },
    { header: "Quote", kind: "long" },
    { header: "In short", kind: "long" },
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
    { header: "Minute", kind: "decimal" },
    { header: "Main", kind: "text" },
    { header: "Whose words", kind: "text" },
    { header: "Provisional", kind: "text" },
  ], rows);
}

export function objectionsSheet(data: OpenLead, c: LeadContext): Sheet {
  const objections = pairObjections(data.items, data.exchanges, callNumbers(data), evidenceIds(data.not_enrolled));
  const rows = objections.map((r): Cell[] => [
    resultState(r.result).label,
    label(c.labels, r.topic),
    r.topic,
    r.quote,
    r.quote ? sourceWords(r.source) : null,
    r.what,
    r.reply,
    r.advisorWords,
    label(c.labels, r.approach),
    r.callNo,
    { at: r.date },
    minuteOf(r.minute),
    r.beforeSale == null ? null : yesNo(r.beforeSale),
    yesNo(r.main),
    yesNo(r.provisional),
  ]);
  return sheet("Objections", [
    { header: "Result", kind: "text" },
    { header: "Objection", kind: "text" },
    { header: "Objection code", kind: "text" },
    { header: "What was said", kind: "long" },
    { header: "Whose words", kind: "text" },
    { header: "In short", kind: "long" },
    { header: "Advisor's reply (summary)", kind: "long" },
    { header: "Advisor's words", kind: "long" },
    { header: "Approach", kind: "text" },
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
    { header: "Minute", kind: "decimal" },
    { header: "Before the sale", kind: "text" },
    { header: "Main", kind: "text" },
    { header: "Provisional", kind: "text" },
  ], rows);
}

export function questionsSheet(data: OpenLead, c: LeadContext): Sheet {
  const rows = questionRows(data.items, callNumbers(data)).map((q): Cell[] => [
    q.quote,
    q.what,
    label(c.labels, q.topic),
    q.topic,
    q.answered === true ? "Yes" : q.answered === false ? "No" : "Not known",
    q.callNo,
    { at: q.date },
    minuteOf(q.minute),
  ]);
  return sheet("Questions", [
    { header: "Question", kind: "long" },
    { header: "In short", kind: "long" },
    { header: "Topic", kind: "text" },
    { header: "Topic code", kind: "text" },
    { header: "Answered", kind: "text" },
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
    { header: "Minute", kind: "decimal" },
  ], rows);
}

export function gapsSheet(data: OpenLead, c: LeadContext): Sheet {
  const nums = callNumbers(data);
  const v = skillGapsView(data.skill_gaps, data.items);
  const rows: Cell[][] = [];
  if (v.state && (v.rows.length || data.skill_gaps?.agreement !== "none")) rows.push(["All skill gaps", null, `${v.state.label}. ${v.state.line}`]);
  for (const g of v.rows) {
    const lead = g.sides.find((s) => s.source !== "advisor_diagnosed") ?? null;
    const adv = g.sides.find((s) => s.source === "advisor_diagnosed") ?? null;
    const first = g.sides[0] ?? null;
    rows.push([
      label(c.labels, g.category),
      g.category,
      g.status,
      lead ? GAP_SOURCE[lead.source] : null,
      lead?.what ?? null,
      lead?.quote ?? null,
      adv?.what ?? null,
      adv?.quote ?? null,
      first?.call_id ? (nums.get(first.call_id) ?? null) : null,
      { at: first?.call_started_at ?? null },
    ]);
  }
  return sheet("Skill gaps", [
    { header: "Category", kind: "text" },
    { header: "Category code", kind: "text" },
    { header: "Agreement", kind: "long" },
    { header: "Lead side: from", kind: "text" },
    { header: "Lead side: what", kind: "long" },
    { header: "Lead side: quote", kind: "long" },
    { header: "Advisor side: what", kind: "long" },
    { header: "Advisor side: quote", kind: "long" },
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
  ], rows);
}

const OUTCOME_WORDS = (o: string | null | undefined) => (o === "advanced" || o === "neutral" || o === "unanswered" || o === "pushback" ? resultState(o).label : null);

export function notEnrolledSheet(data: OpenLead): Sheet {
  const v = notEnrolledView(data.not_enrolled, data.lead);
  const a = data.not_enrolled?.assessment ?? null;
  const rows: Cell[][] = [];
  if (v) {
    rows.push(["Section", v.heading]);
    if (!v.assessment || !a) rows.push(["Assessment", "No assessment yet"]);
    else {
      rows.push(
        ["Whose side", v.assessment.side.label],
        ["In words", v.assessment.side.line],
        ["Lead's reason", v.assessment.leadReason],
        ["Lead's reason (code)", a.lead_reason?.code ?? null],
        ["Advisor's reason", v.assessment.advisorReason],
        ["Advisor's reason (code)", a.advisor_reason?.code ?? null],
        ["Reasoning", v.assessment.reasoning],
        ["Confidence", a.confidence],
        ["Out of date", yesNo(v.assessment.stale)],
        ["Written at (IST)", { at: a.written_at }],
        ["After call", a.call_no],
      );
      const ev = (side: "lead" | "advisor") => (side === "lead" ? v.assessment!.leadEvidence : v.assessment!.advisorEvidence);
      for (const side of ["lead", "advisor"] as const) {
        for (const e of ev(side)) {
          rows.push([`Evidence: ${speakerWords(e.speaker, side === "advisor")}`, e.what, e.call_no, { at: e.call_started_at }, minuteOf(e.minute), e.quote, OUTCOME_WORDS(e.outcome)]);
        }
      }
    }
  }
  return sheet("Why not enrolled", [
    { header: "Field", kind: "label", width: 36 },
    { header: "Value", kind: "long" },
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
    { header: "Minute", kind: "decimal" },
    { header: "Quote", kind: "long" },
    { header: "Outcome", kind: "text" },
  ], rows);
}

export function advisorSheet(data: OpenLead, c: LeadContext): Sheet {
  const rows = (data.not_enrolled?.advisor_factors ?? []).map((f): Cell[] => [
    f.call_no,
    { at: f.call_started_at },
    minuteOf(f.minute),
    label(c.labels, f.category),
    f.category,
    f.label,
    f.what,
    f.quote,
    speakerWords(f.quote_speaker, true),
    yesNo(f.is_primary),
  ]);
  return sheet("Advisor by call", [
    { header: "Call no.", kind: "int" },
    { header: "Call date (IST)", kind: "datetime" },
    { header: "Minute", kind: "decimal" },
    { header: "Category", kind: "text" },
    { header: "Category code", kind: "text" },
    { header: "Label", kind: "text" },
    { header: "What", kind: "long" },
    { header: "Quote", kind: "long" },
    { header: "Whose words", kind: "text" },
    { header: "Main", kind: "text" },
  ], rows);
}

export function promisesSheet(data: OpenLead): Sheet {
  const rows = sortPromises(data.promises).map((p): Cell[] => [
    madeByWords(p),
    p.what,
    p.quote,
    p.call_no,
    minuteOf(p.minute),
    { date: p.made_on },
    { date: p.due },
    p.due_source === "stated" ? "Said on the call" : "2 working days after the call",
    promiseView(p, data.today).label,
    p.mark === "sent" ? "Sent" : p.mark === "not_needed" ? "Not needed" : null,
    { at: p.marked_at },
  ]);
  return sheet("Promises", [
    { header: "Made by", kind: "text" },
    { header: "What", kind: "long" },
    { header: "Quote", kind: "long" },
    { header: "Call no.", kind: "int" },
    { header: "Minute", kind: "decimal" },
    { header: "Made on", kind: "date" },
    { header: "Due", kind: "date" },
    { header: "Due date from", kind: "text" },
    { header: "State", kind: "text" },
    { header: "Marked", kind: "text" },
    { header: "Marked at (IST)", kind: "datetime" },
  ], rows);
}

function minutes(ms: number | null | undefined): number | null {
  return typeof ms === "number" && ms >= 0 ? Math.round(ms / 6000) / 10 : null;
}

export function callsSheet(data: OpenLead): Sheet {
  const rows: Cell[][] = [];
  const analysis = (s: string | null | undefined) => (s ? (ANALYSIS_STATE[s as keyof typeof ANALYSIS_STATE]?.label ?? s) : null);
  if (dialsComplete(data.dials)) {
    for (const r of data.dials.rows) {
      rows.push([{ at: r.started_at }, r.kind === "call" ? "Call" : "Dial", r.call_no, minutes(r.duration_ms), yesNo(r.connected), r.pa_name, analysis(r.analysis_state)]);
    }
    for (const c of unlistedCalls(data)) {
      rows.push([{ at: c.started_at }, "Call", c.call_no, minutes(c.duration_ms), yesNo(c.connected), c.pa_name, analysis(c.analysis_state)]);
    }
  } else {
    for (const c of data.calls) {
      rows.push([{ at: c.started_at }, "Call", c.call_no, minutes(c.duration_ms), yesNo(c.connected), c.pa_name, analysis(c.analysis_state)]);
    }
  }
  return sheet("Calls", [
    { header: "Date and time (IST)", kind: "datetime" },
    { header: "Kind", kind: "text" },
    { header: "Call no.", kind: "int" },
    { header: "Minutes", kind: "decimal" },
    { header: "Connected", kind: "text" },
    { header: "PA", kind: "text" },
    { header: "Analysis", kind: "text" },
  ], rows);
}

/** An activity entry's detail as "key: value; key: value". */
export function flattenDetail(d: Record<string, Json> | null | undefined): string | null {
  if (!d || typeof d !== "object") return null;
  const parts = Object.entries(d).map(([k, v]) => `${k}: ${typeof v === "string" ? v : JSON.stringify(v)}`);
  return parts.length ? parts.join("; ") : null;
}

export function activitySheet(rows: ActivityRow[]): Sheet {
  const out = rows.map((r): Cell[] => [
    { at: r.occurred_at },
    ACTIVITY_SOURCE[r.source] ?? r.source,
    ACTIVITY_KIND[r.kind] ?? r.kind,
    r.actor_name,
    r.title,
    flattenDetail(r.detail),
  ]);
  return sheet("Activity", [
    { header: "Date and time (IST)", kind: "datetime" },
    { header: "Source", kind: "text" },
    { header: "Kind", kind: "text" },
    { header: "Who", kind: "text" },
    { header: "Title", kind: "long" },
    { header: "Details", kind: "long" },
  ], out);
}

/** Notes for the sections that reached a cap and may hold less than everything. */
export function capNotes(data: OpenLead, activity: { rows: number; more: boolean }): string[] {
  const out: string[] = [];
  if (data.items.length >= CAPS.items) out.push(`What they said, Objections, Questions: the first ${fmt(CAPS.items)} items only; there may be more.`);
  if (data.exchanges.length >= CAPS.exchanges) out.push(`Objections: the first ${fmt(CAPS.exchanges)} exchanges only; there may be more.`);
  if (data.promises.length >= CAPS.promises) out.push(`Promises: the first ${fmt(CAPS.promises)} only; there may be more.`);
  if (dialsComplete(data.dials)) {
    if (data.dials.listed > data.dials.rows.length) out.push(`Calls: the newest ${fmt(data.dials.rows.length)} of ${fmt(data.dials.listed)} dials.`);
  } else if (data.calls.length >= CALL_LIST_LIMIT) out.push(`Calls: the newest ${fmt(data.calls.length)} stored calls only; there may be more.`);
  if (activity.more) out.push(`Activity: the newest ${fmt(activity.rows)} entries only (an export holds at most ${fmt(CAPS.activityRows)}).`);
  return out;
}

/** Every sheet of the lead workbook, About first. */
export function leadSheets(data: OpenLead, activity: ActivityRow[], activityMore: boolean, c: LeadContext): Sheet[] {
  const body: Sheet[] = [
    factsSheet(data, c),
    storySheet(data),
    summariesSheet(data),
    saidSheet(data, c),
    objectionsSheet(data, c),
    questionsSheet(data, c),
    gapsSheet(data, c),
    notEnrolledSheet(data),
    advisorSheet(data, c),
    promisesSheet(data),
    callsSheet(data),
    activitySheet(activity),
  ];
  const about: Cell[][] = [...aboutHead("One lead", c.me, c.generatedAt, c.freshness), ["Lead ID", data.lead.lead_id]];
  if (c.readAt) about.push(["Lead data read at (IST)", { at: c.readAt }]);
  if (data.insight?.analysed_through) about.push(["Calls analysed through (IST)", { at: data.insight.analysed_through }]);
  about.push(
    ["Note", IST_NOTE],
    ["Note", "Text is exactly as stored; quotes are the lead's own words as the analysis stored them, with personal details masked."],
    ["Note", "Not included: the chat about this lead and call transcripts."],
    ...capNotes(data, { rows: activity.length, more: activityMore }).map((t): Cell[] => ["Note", t]),
    ...cutNotes(cutCells(body)),
    ["Note", INTERNAL_NOTE],
  );
  return [aboutSheet(about), ...body];
}

// ---------------------------------------------------------------------------
// The run
// ---------------------------------------------------------------------------

/** The lead as api.open_lead returned it, and when that read happened (ISO timestamp). */
export interface LeadRead {
  data: OpenLead;
  readAt: string;
}

export interface LeadExportArgs extends ExportControl {
  me: Me;
  leadId: string;
  /** reads the lead (after the export's start); by default a fresh api.open_lead */
  load?: (signal?: AbortSignal) => Promise<LeadRead>;
  labels: Map<string, string>;
  names: Map<string, string>;
  freshness?: DataFreshness | null;
}

/** How old the page's copy of the lead may be and still be exported without reading it again. */
export const LEAD_FRESH_MS = 60_000;

/** Every activity entry, page by page, up to the export's cap. */
async function allActivity(data: OpenLead, c: ExportControl): Promise<{ rows: ActivityRow[]; more: boolean }> {
  const rows = [...(data.activity?.rows ?? [])];
  let cursor = data.activity?.next_cursor ?? null;
  let pages = 1;
  while (cursor && pages < CAPS.activityPages && rows.length < CAPS.activityRows) {
    if (c.signal?.aborted) throw cancelled();
    const page = await api.lead_activity({ p_lead_id: data.lead.lead_id, p_cursor: cursor }, { signal: c.signal });
    rows.push(...(page.rows ?? []));
    cursor = page.next_cursor ?? null;
    pages += 1;
  }
  const more = cursor != null || rows.length > CAPS.activityRows;
  return { rows: rows.slice(0, CAPS.activityRows), more };
}

export async function buildLeadExport(a: LeadExportArgs): Promise<{ blob: Blob; fileName: string }> {
  a.onProgress?.({ phase: "preparing" });
  const start = await api.export_lead_start({ p_lead_id: a.leadId }, { signal: a.signal });
  const load =
    a.load ??
    (async (signal?: AbortSignal): Promise<LeadRead> => {
      const data = await api.open_lead({ p_lead_id: a.leadId }, { signal });
      return { data, readAt: new Date().toISOString() };
    });
  if (a.signal?.aborted) throw cancelled();
  const { data, readAt } = await load(a.signal);
  const activity = await allActivity(data, a);
  if (a.signal?.aborted) throw cancelled();
  a.onProgress?.({ phase: "building" });
  const sheets = leadSheets(data, activity.rows, activity.more, {
    me: a.me,
    today: start.today,
    generatedAt: start.generated_at,
    readAt,
    labels: a.labels,
    names: a.names,
    freshness: a.freshness,
  });
  const blob = await writeWorkbook(sheets, { activeSheet: 1, signal: a.signal });
  return { blob, fileName: `Persona Hub lead ${data.lead.lead_id} ${istDate(start.generated_at)}.xlsx` };
}

/**
 * The lead for the export, apart from the page's query: the page's copy when it is under a minute
 * old, not marked out of date and nothing is being saved (an export right after opening reads once), else its own
 * api.open_lead, stopped only by the export's Cancel. That read is never written into the page's
 * cache, so the page does not re-render from it, and nothing the page does (a promise mark
 * refreshing its query) can stop it. The time is the one the data was read at.
 */
export async function readLeadForExport(qc: QueryClient, leadId: string, signal?: AbortSignal, now: number = Date.now()): Promise<LeadRead> {
  const key = ["open_lead", leadId] as const;
  const cached = qc.getQueryData<OpenLead>(key);
  const state = qc.getQueryState(key);
  // while a change is still being saved (a promise mark), the page's copy shows it before the
  // server has confirmed it: the file must hold only what the server holds, so read again
  const saving = qc.isMutating() > 0;
  if (cached && state && !saving && !state.isInvalidated && state.dataUpdatedAt > 0 && now - state.dataUpdatedAt < LEAD_FRESH_MS) {
    return { data: cached, readAt: new Date(state.dataUpdatedAt).toISOString() };
  }
  const data = await api.open_lead({ p_lead_id: leadId }, { signal });
  return { data, readAt: new Date().toISOString() };
}

/** The button's entry point: names and labels, then exportLead with the lead read for the export. */
export async function exportLeadFromPage(a: { qc: QueryClient; me: Me; leadId: string } & ExportControl): Promise<ExportOutcome> {
  const { names, labels, freshness } = await lookups(a.qc, { labels: true });
  if (a.signal?.aborted) throw cancelled();
  return exportLead({
    me: a.me,
    leadId: a.leadId,
    load: (signal) => readLeadForExport(a.qc, a.leadId, signal),
    names,
    labels,
    freshness,
    signal: a.signal,
    onProgress: a.onProgress,
  });
}

export async function exportLead(a: LeadExportArgs): Promise<ExportOutcome> {
  const r = await buildLeadExport(a);
  if (a.signal?.aborted) throw cancelled();
  saveFile(r.blob, r.fileName);
  return { kind: "saved", text: `Downloaded ${r.fileName}` };
}
