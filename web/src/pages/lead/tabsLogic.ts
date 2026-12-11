/**
 * Pure rules of the lead page's five tabs, kept out of the components so they are unit tested:
 * which tab an address opens, the count after each tab's name, the six brief tiles of Prepare,
 * one row per objection (an objection item paired with its exchange by id), the questions, the
 * Calls tab's call rows with everything said on each call, and the story split into paragraphs.
 * Every value comes from structured fields of api.open_lead; no word is picked out of free text.
 */
import type { LeadCall, LeadDial, LeadItem, NotEnrolled, ObjectionExchange, OpenLead } from "../../api/types";
import { GROUP_NAMES, personaLabel, personaSlot } from "../../components/PersonaMark";
import { fmt, pl, shortDay, shortDayOf } from "../../lib/format";
import { TODO_REASON, TODO_STATE, type Tone } from "../../lib/labels";
import {
  ANALYSIS_STATE,
  anchorCallWords,
  CRM_STAGE,
  type DialFilter,
  dialCallWords,
  dialListView,
  dialsComplete,
  dialWhen,
  type DialWords,
  GAP_SOURCE,
  GROUP_TEXT,
  isOpenPromise,
  notEnrolledView,
  OUTCOME,
  placementAnchor,
  promiseView,
  skillGapsView,
  sortPromises,
} from "./logic";

// ---------------------------------------------------------------------------
// Tabs and the address
// ---------------------------------------------------------------------------

export type LeadTab = "prepare" | "objections" | "calls" | "coaching" | "facts";

export const LEAD_TABS: { id: LeadTab; label: string }[] = [
  { id: "prepare", label: "Prepare" },
  { id: "objections", label: "Objections and questions" },
  { id: "calls", label: "Calls" },
  { id: "coaching", label: "Coaching" },
  { id: "facts", label: "Facts and activity" },
];

/** A section another tab can send the reader to, with focus on its heading. */
export type JumpTarget = "promises" | "holding";

/** Tab names of the earlier page, so old links and bookmarks still land somewhere sensible. */
const LEGACY_TABS: Record<string, LeadTab> = { activity: "facts", overview: "prepare" };

/**
 * The tab an address opens: `?tab=<id>`, Prepare when there is none. `rewrite` is true when the
 * address should be written once in its plain form (an old or unknown name, or Prepare spelled out).
 */
export function parseLeadTab(search: string | URLSearchParams): { tab: LeadTab; rewrite: boolean } {
  const raw = new URLSearchParams(search).get("tab");
  if (raw == null) return { tab: "prepare", rewrite: false };
  const known = LEAD_TABS.find((t) => t.id === raw);
  if (known) return { tab: known.id, rewrite: known.id === "prepare" };
  return { tab: LEGACY_TABS[raw] ?? "prepare", rewrite: true };
}

/** The query string for a tab, keeping every other parameter. Prepare has no parameter. */
export function tabSearch(search: string | URLSearchParams, tab: LeadTab): URLSearchParams {
  const next = new URLSearchParams(search);
  if (tab === "prepare") next.delete("tab");
  else next.set("tab", tab);
  return next;
}

// ---------------------------------------------------------------------------
// States as words: one tone per meaning, everywhere on the page
// ---------------------------------------------------------------------------

/** The tone of each state word the page shows (red: act now; amber: act soon; green: done; grey: no signal). */
export const STATE_TONE: Record<string, Tone> = {
  Overdue: "bad",
  "Pushed back": "bad",
  "Could not analyse": "bad",
  "Due today": "warn",
  "Not answered yet": "warn",
  Open: "warn",
  "Does not match": "warn",
  "Lead's side only": "warn",
  Sent: "ok",
  Kept: "ok",
  "Moved forward": "ok",
  Answered: "ok",
  Analysed: "ok",
  Matches: "ok",
  Connected: "ok",
  Enrolled: "ok",
  "No change": "neu",
  "Not needed": "neu",
  Replaced: "neu",
  "Not known": "neu",
  "Not connected": "neu",
  "Advisor only": "neu",
};

/** The two states drawn as a tinted tag rather than a dot alone. */
export const TAGGED_STATES = new Set(["Overdue", "Due today"]);

export interface StateView {
  label: string;
  tone: Tone;
  tagged: boolean;
}

export function stateOf(label: string, tone?: Tone): StateView {
  return { label, tone: tone ?? STATE_TONE[label] ?? "neu", tagged: TAGGED_STATES.has(label) };
}

/** The ids of the items and advisor factors quoted as evidence of what holds the lead back. */
export function evidenceIds(n: NotEnrolled | null | undefined): Set<string> {
  const out = new Set<string>();
  const ev = n?.assessment?.evidence;
  for (const e of [...(Array.isArray(ev?.lead) ? ev.lead : []), ...(Array.isArray(ev?.advisor) ? ev.advisor : [])]) {
    if (e?.item_id) out.add(e.item_id);
    if (e?.factor_id) out.add(e.factor_id);
  }
  return out;
}

/** call_id to call number, from the stored calls and the dial rows. */
export function callNumbers(data: Pick<OpenLead, "calls" | "dials">): Map<string, number | null> {
  const m = new Map<string, number | null>();
  for (const r of data.dials?.rows ?? []) if (r.call_id) m.set(r.call_id, r.call_no);
  for (const c of data.calls) m.set(c.call_id, c.call_no);
  return m;
}

// ---------------------------------------------------------------------------
// Objections: one row per objection. The worker writes an exchange with exchange_id = the item_id
// of the objection it answers, so the two are paired by id; either side may be missing.
// ---------------------------------------------------------------------------

export type Outcome = NonNullable<ObjectionExchange["outcome"]>;

function isOutcome(v: unknown): v is Outcome {
  return v === "advanced" || v === "neutral" || v === "unanswered" || v === "pushback";
}

export interface ObjectionRow {
  key: string;
  itemId: string | null;
  /** the taxonomy code of the objection (the item's category, else the exchange's theme) */
  topic: string | null;
  /** the words said, verbatim (the item's quote, else the exchange's) */
  quote: string | null;
  /** the analysis' own words, shown only when nothing was quoted */
  what: string | null;
  callId: string | null;
  callNo: number | null;
  date: string | null;
  minute: number | null;
  /** an exchange was recorded for it */
  paired: boolean;
  reply: string | null;
  /** the advisor's own words in the exchange (the export lists them; the page shows the summary) */
  advisorWords: string | null;
  /** the exchange happened before the sale (null: not known, or no exchange) */
  beforeSale: boolean | null;
  approach: string | null;
  result: Outcome | null;
  main: boolean;
  provisional: boolean;
  source: LeadItem["source"];
  evidence: boolean;
}

const RESULT_ORDER: Record<Outcome | "none", number> = { unanswered: 0, pushback: 1, none: 2, neutral: 3, advanced: 4 };

/** Needing an answer first (not answered, pushed back, not known, no change, moved forward), then
 * the newest call, then the earlier minute. */
function byResultThenNewest(a: { result: Outcome | null; date: string | null; minute: number | null }, b: typeof a): number {
  const r = RESULT_ORDER[a.result ?? "none"] - RESULT_ORDER[b.result ?? "none"];
  if (r) return r;
  return byNewestThenMinute(a, b);
}

function byNewestThenMinute(a: { date: string | null; minute: number | null }, b: typeof a): number {
  if (a.date !== b.date) {
    if (a.date == null) return 1;
    if (b.date == null) return -1;
    return b.date.localeCompare(a.date);
  }
  return (a.minute ?? Number.POSITIVE_INFINITY) - (b.minute ?? Number.POSITIVE_INFINITY);
}

export function pairObjections(
  items: LeadItem[],
  exchanges: ObjectionExchange[],
  callNo: Map<string, number | null>,
  evidence: Set<string> = new Set(),
): ObjectionRow[] {
  // Each exchange pairs with at most one objection item. A second exchange with the same id, or an
  // exchange whose id names no objection item (a question, an item past the item limit), keeps a row
  // of its own: nothing is dropped, at the cost of one more row in the count.
  const byId = new Map<string, ObjectionExchange>();
  for (const x of exchanges) if (!byId.has(x.exchange_id)) byId.set(x.exchange_id, x);
  const used = new Set<ObjectionExchange>();
  const rows: ObjectionRow[] = [];
  items.forEach((i, n) => {
    if (i.kind !== "objection") return;
    const found = byId.get(i.item_id);
    const x = found && !used.has(found) ? found : undefined;
    if (x) used.add(x);
    const fromItem = isOutcome(i.detail?.outcome) ? i.detail.outcome : null;
    rows.push({
      key: `i:${i.item_id}:${n}`,
      itemId: i.item_id,
      topic: i.category ?? x?.objection_theme ?? null,
      quote: i.quote ?? x?.lead_quote ?? null,
      what: i.what,
      callId: i.call_id ?? x?.call_id ?? null,
      callNo: i.call_id ? (callNo.get(i.call_id) ?? x?.call_no ?? null) : (x?.call_no ?? null),
      date: i.call_started_at ?? x?.call_started_at ?? null,
      minute: i.minute,
      paired: !!x,
      reply: x?.advisor_reply_summary ?? null,
      advisorWords: x?.advisor_turn ?? null,
      beforeSale: x?.before_sale ?? null,
      approach: x?.approach_code ?? null,
      result: x?.outcome ?? fromItem,
      main: i.is_primary,
      provisional: i.provisional,
      // the source says who spoke the item's own words; the exchange's quote is always the lead's
      source: i.quote ? i.source : x?.lead_quote ? "stated" : i.source,
      evidence: evidence.has(i.item_id),
    });
  });
  exchanges.forEach((x, n) => {
    if (used.has(x)) return;
    rows.push({
      key: `x:${x.exchange_id}:${n}`,
      itemId: null,
      topic: x.objection_theme,
      quote: x.lead_quote,
      what: null,
      callId: x.call_id,
      callNo: x.call_id ? (callNo.get(x.call_id) ?? x.call_no) : x.call_no,
      date: x.call_started_at,
      minute: null,
      paired: true,
      reply: x.advisor_reply_summary,
      advisorWords: x.advisor_turn,
      beforeSale: x.before_sale,
      approach: x.approach_code,
      result: x.outcome,
      main: false,
      provisional: false,
      source: null,
      evidence: false,
    });
  });
  return rows.sort(byResultThenNewest);
}

/** The words and tone of an objection's result; "Not known" when none was recorded. */
export function resultState(result: Outcome | null): StateView {
  return result ? stateOf(OUTCOME[result].label, OUTCOME[result].tone) : stateOf("Not known", "neu");
}

export type ResultFilter = "all" | Outcome | "unknown";

export interface ObjectionCounts {
  all: number;
  unanswered: number;
  pushback: number;
  neutral: number;
  advanced: number;
  unknown: number;
}

export function objectionCounts(rows: ObjectionRow[]): ObjectionCounts {
  const c: ObjectionCounts = { all: rows.length, unanswered: 0, pushback: 0, neutral: 0, advanced: 0, unknown: 0 };
  for (const r of rows) c[r.result ?? "unknown"] += 1;
  return c;
}

export function filterObjections(rows: ObjectionRow[], f: ResultFilter): ObjectionRow[] {
  if (f === "all") return rows;
  return rows.filter((r) => (r.result ?? "unknown") === f);
}

// ---------------------------------------------------------------------------
// Questions the lead asked
// ---------------------------------------------------------------------------

export interface QuestionRow {
  key: string;
  itemId: string;
  topic: string | null;
  quote: string | null;
  what: string | null;
  callId: string | null;
  callNo: number | null;
  date: string | null;
  minute: number | null;
  answered: boolean | null;
  main: boolean;
  provisional: boolean;
  source: LeadItem["source"];
  evidence: boolean;
}

export function answeredState(answered: boolean | null): StateView {
  return answered === true ? stateOf("Answered") : answered === false ? stateOf("Not answered yet") : stateOf("Not known");
}

/** The questions, not answered first, then the newest call, then the earlier minute. */
export function questionRows(items: LeadItem[], callNo: Map<string, number | null>, evidence: Set<string> = new Set()): QuestionRow[] {
  const rows = items
    .filter((i) => i.kind === "question")
    .map((i, n) => ({
      key: `q:${i.item_id}:${n}`,
      itemId: i.item_id,
      topic: i.category,
      quote: i.quote,
      what: i.what,
      callId: i.call_id,
      callNo: i.call_id ? (callNo.get(i.call_id) ?? null) : null,
      date: i.call_started_at,
      minute: i.minute,
      answered: typeof i.detail?.answered === "boolean" ? i.detail.answered : null,
      main: i.is_primary,
      provisional: i.provisional,
      source: i.source,
      evidence: evidence.has(i.item_id),
    }));
  return rows.sort((a, b) => Number(a.answered !== false) - Number(b.answered !== false) || byNewestThenMinute(a, b));
}

export type AnsweredFilter = "all" | "no" | "yes" | "unknown";

export function filterQuestions(rows: QuestionRow[], f: AnsweredFilter): QuestionRow[] {
  if (f === "all") return rows;
  return rows.filter((r) => (f === "no" ? r.answered === false : f === "yes" ? r.answered === true : r.answered == null));
}

// ---------------------------------------------------------------------------
// Prepare: the six brief tiles
// ---------------------------------------------------------------------------

export interface TileLine {
  /** plain words before the bold part */
  text: string;
  /** a value the pinned bar does not show: bold */
  strong?: string;
  /** plain words after the bold part */
  after?: string;
  /** repeats something already on screen: muted, never bold */
  muted?: boolean;
  /** drawn as a state (dot and words) in this tone */
  tone?: Tone;
}

export interface BriefTile {
  key: "promises" | "stage" | "holding" | "objections" | "calls" | "persona";
  label: string;
  big?: string;
  small?: string;
  state?: StateView;
  persona?: { code: string | null; name: string; provisional: boolean; group: boolean };
  lines: TileLine[];
}

function promiseTile(data: OpenLead): BriefTile {
  const all = data.promises;
  const open = sortPromises(all).filter(isOpenPromise);
  if (!all.length) return { key: "promises", label: "Promises open", big: "0", lines: [{ text: "No promise made on the calls yet", muted: true }] };
  const views = open.map((p) => ({ p, v: promiseView(p, data.today) }));
  const overdue = views.filter((x) => x.v.label === "Overdue").length;
  const today = views.filter((x) => x.v.label === "Due today").length;
  const later = views.filter((x) => x.v.label === "Open" && x.p.due);
  const undated = views.filter((x) => x.v.label === "Open" && !x.p.due).length;
  const lines: TileLine[] = [];
  if (overdue) lines.push({ text: `${fmt(overdue)} overdue`, tone: "bad" });
  if (today) lines.push({ text: `${fmt(today)} due today`, tone: "warn" });
  const first = later[0]?.p.due;
  if (later.length === 1 && first) lines.push({ text: `1 due ${shortDay(first)}`, tone: "warn" });
  else if (later.length > 1 && first) lines.push({ text: `${fmt(later.length)} due later, first ${shortDay(first)}`, tone: "warn" });
  if (undated) lines.push({ text: `${fmt(undated)} with no due date`, tone: "warn" });
  if (!open.length) lines.push({ text: `${fmt(all.length)} closed, none open`, muted: true });
  return { key: "promises", label: "Promises open", big: fmt(open.length), small: `of ${fmt(all.length)}`, lines };
}

function stageTile(data: OpenLead): BriefTile {
  const { lead, state } = data;
  const todo = TODO_STATE[state.todo_state] ?? { label: state.todo_state, tone: "neu" as Tone };
  const lines: TileLine[] = [];
  if (state.promise_due) lines.push({ text: "Promise due ", strong: shortDay(state.promise_due) });
  else if (state.todo_reason && TODO_REASON[state.todo_reason]) lines.push({ text: TODO_REASON[state.todo_reason] });
  if (lead.followup_on) lines.push({ text: `Follow-up on ${shortDay(lead.followup_on)}`, muted: true });
  else if (lead.recontact_on) lines.push({ text: `Call again on ${shortDay(lead.recontact_on)}`, muted: true });
  if (lead.stage) lines.push({ text: "In the CRM: ", strong: CRM_STAGE[lead.stage] ?? lead.stage });
  return { key: "stage", label: "Stage", state: stateOf(todo.label, todo.tone), lines };
}

function holdingTile(data: OpenLead): BriefTile {
  const { lead } = data;
  if (lead.enrolled || lead.stage === "enrolled") {
    return {
      key: "holding",
      label: "Holding back",
      state: stateOf("Enrolled", "ok"),
      lines: lead.sale_date ? [{ text: `on ${shortDay(lead.sale_date)}` }] : [],
    };
  }
  const v = notEnrolledView(data.not_enrolled, lead);
  const a = v?.assessment;
  if (!a || !data.not_enrolled?.assessment) return { key: "holding", label: "Holding back", state: stateOf("No assessment yet", "neu"), lines: [] };
  return {
    key: "holding",
    label: "Holding back",
    state: stateOf(a.side.label, a.side.tone),
    lines: [
      { text: "Lead: ", strong: a.leadReason },
      { text: "Advisor: ", strong: a.advisorReason },
    ],
  };
}

function objectionTile(rows: ObjectionRow[]): BriefTile {
  if (!rows.length) return { key: "objections", label: "Objections", big: "0", lines: [{ text: "No objection raised yet", muted: true }] };
  const c = objectionCounts(rows);
  const lines: TileLine[] = [];
  if (c.unanswered) lines.push({ text: `${fmt(c.unanswered)} not answered yet`, tone: "warn" });
  if (c.pushback) lines.push({ text: `${fmt(c.pushback)} pushed back`, tone: "bad" });
  if (c.advanced) lines.push({ text: `${fmt(c.advanced)} moved forward`, tone: "ok" });
  return { key: "objections", label: "Objections", big: fmt(rows.length), lines };
}

function callsTile(data: OpenLead): BriefTile {
  const { lead } = data;
  const since = data.insight?.calls_since_analysis ?? 0;
  const lines: TileLine[] = [
    { text: `${fmt(lead.connected_calls)} connected, as the CRM counts them`, muted: true },
    { text: lead.last_connected_at ? `Last connected ${shortDayOf(lead.last_connected_at)}` : "No call connected yet", muted: true },
  ];
  if (since > 0) lines.push({ text: "", strong: `${fmt(since)} ${pl(since, "call")}`, after: " since the last analysis" });
  return { key: "calls", label: "Calls", big: fmt(lead.calls), small: "dialled", lines };
}

function personaTile(data: OpenLead, labels: Map<string, string>, names: Map<string, string>): BriefTile {
  const p = data.persona;
  const code = p?.persona_code ?? null;
  if (!code) return { key: "persona", label: "Persona", persona: { code: null, name: "Not analysed yet", provisional: false, group: true }, lines: [] };
  const provisional = code === "PROV";
  const shown = provisional ? (p?.persona_suggested ?? null) : code;
  const lines: TileLine[] = [];
  if (shown && personaSlot(shown)) {
    const anchor = placementAnchor(p?.placement);
    if (anchor) {
      lines.push({ text: "Anchor: ", strong: labels.get(anchor.category) ?? anchor.category });
      const from = anchorCallWords(anchor.callId, data.calls);
      if (from) lines.push({ text: from });
    }
    if (provisional) lines.push({ text: "Provisional, best fit", muted: true });
    return { key: "persona", label: "Persona", persona: { code: shown, name: personaLabel(shown, names), provisional, group: false }, lines };
  }
  const sentence = GROUP_TEXT[code];
  if (sentence) lines.push({ text: firstSentence(sentence) });
  return { key: "persona", label: "Persona", persona: { code, name: GROUP_NAMES[code] ?? code, provisional, group: true }, lines };
}

function firstSentence(s: string): string {
  const i = s.indexOf(". ");
  return i < 0 ? s : s.slice(0, i + 1);
}

/** The six tiles at the top of Prepare: what the pinned bar does not say (counts by state, the
 * reasons, the anchor, calls since the analysis); a value the bar already shows is muted. */
export function briefTiles(data: OpenLead, labels: Map<string, string>, names: Map<string, string>, objections?: ObjectionRow[]): BriefTile[] {
  const rows = objections ?? pairObjections(data.items, data.exchanges, callNumbers(data), evidenceIds(data.not_enrolled));
  return [promiseTile(data), stageTile(data), holdingTile(data), objectionTile(rows), callsTile(data), personaTile(data, labels, names)];
}

// ---------------------------------------------------------------------------
// Calls: each call with everything said on it; dials that did not connect between them
// ---------------------------------------------------------------------------

export type OnCallKind = "pain" | "motivation" | "outcome" | "objection" | "question" | "promise" | "advisor" | "gap";

export const ON_CALL_WORD: Record<OnCallKind, string> = {
  pain: "Pain",
  motivation: "Why now",
  outcome: "Outcome",
  objection: "Objection",
  question: "Question",
  promise: "Promise",
  advisor: "Advisor",
  gap: "Skill gap",
};

export interface OnCallLine {
  key: string;
  kind: OnCallKind;
  callId: string | null;
  /** a taxonomy code, shown as its label */
  topic: string | null;
  /** words shown instead of a label (a promise, an advisor factor's own label) */
  text: string | null;
  /** a short note after the topic (who a skill gap comes from) */
  note: string | null;
  minute: number | null;
  state: StateView | null;
  main: boolean;
  provisional: boolean;
  evidence: boolean;
}

export interface CallRow {
  kind: "call";
  key: string;
  callId: string | null;
  callNo: number | null;
  startedAt: string;
  durationMs: number | null;
  paName: string | null;
  words: DialWords;
  connected: boolean;
  analysis: { label: string; tone: Tone } | null;
  summary: string | null;
  lines: OnCallLine[];
}

export interface AttemptRow {
  key: string;
  dial: LeadDial;
  /** "2 Dec, 10:30", with seconds when another row shares the minute */
  when: string;
  /** "20 s", or null when under a second or unknown */
  length: string | null;
}

export interface AttemptGroup {
  kind: "attempts";
  key: string;
  rows: AttemptRow[];
  paNames: string[];
  paUnknown: boolean;
}

export interface CallsView {
  /** every dial is listed (else the stored calls, as before the dials) */
  complete: boolean;
  groups: (CallRow | AttemptGroup)[];
  /** rows shown now (each dial counts as one) */
  shown: number;
  /** rows listed by the server (dials) or stored calls */
  listed: number;
  filter: { all: string; talk: string } | null;
  more: string | null;
  latestNote: string | null;
  notMarkedShown: boolean;
  /** what was said on calls that are not listed (older than the calls kept, or with no call) */
  orphan: OnCallLine[];
  /** stored calls the dial rows leave out (the server caps them), each with what was said on it */
  unlisted: CallRow[];
}

function sortLines(lines: OnCallLine[]): OnCallLine[] {
  return lines
    .map((l, i) => ({ l, i }))
    .sort((a, b) => (a.l.minute ?? Number.POSITIVE_INFINITY) - (b.l.minute ?? Number.POSITIVE_INFINITY) || a.i - b.i)
    .map((x) => x.l);
}

/** Everything said on the calls, as lines keyed by call. */
export function onCallLines(data: OpenLead, objections: ObjectionRow[], evidence: Set<string>): OnCallLine[] {
  const out: OnCallLine[] = [];
  const base = { text: null, note: null, main: false, provisional: false, evidence: false, state: null } as const;
  for (const i of data.items) {
    if (i.kind === "gap" || i.kind === "objection") continue;
    const answered = i.kind === "question" ? (typeof i.detail?.answered === "boolean" ? i.detail.answered : null) : undefined;
    out.push({
      ...base,
      key: `i:${i.item_id}`,
      kind: i.kind,
      callId: i.call_id,
      topic: i.category,
      minute: i.minute,
      state: answered === undefined ? null : answeredState(answered),
      main: i.is_primary,
      provisional: i.provisional,
      evidence: evidence.has(i.item_id),
    });
  }
  for (const r of objections) {
    out.push({ ...base, key: `o:${r.key}`, kind: "objection", callId: r.callId, topic: r.topic, minute: r.minute, state: resultState(r.result), main: r.main, provisional: r.provisional, evidence: r.evidence });
  }
  for (const p of data.promises) {
    const v = promiseView(p, data.today);
    out.push({ ...base, key: `p:${p.promise_key}`, kind: "promise", callId: p.call_id, topic: null, text: p.what, minute: p.minute, state: stateOf(v.label, v.tone) });
  }
  for (const f of data.not_enrolled?.advisor_factors ?? []) {
    out.push({ ...base, key: `f:${f.factor_id}`, kind: "advisor", callId: f.call_id, topic: f.category, text: f.label, minute: f.minute, main: f.is_primary, evidence: evidence.has(f.factor_id) });
  }
  for (const g of skillGapsView(data.skill_gaps, data.items).rows) {
    for (const s of g.sides) {
      out.push({
        ...base,
        key: `g:${g.key}:${s.item_id}`,
        kind: "gap",
        callId: s.call_id,
        topic: s.category,
        note: GAP_SOURCE[s.source],
        minute: s.minute,
        state: g.status ? stateOf(g.status) : null,
        main: s.is_primary,
        evidence: evidence.has(s.item_id),
      });
    }
  }
  return out;
}

function summaries(data: OpenLead): Map<string, string> {
  const m = new Map<string, string>();
  const rows = data.insight?.card?.call_summaries;
  if (Array.isArray(rows)) for (const r of rows) if (r && typeof r.call_id === "string" && typeof r.summary === "string" && r.summary.trim()) m.set(r.call_id, r.summary);
  return m;
}

function analysisOf(state: LeadCall["analysis_state"] | null | undefined): { label: string; tone: Tone } | null {
  if (!state) return null;
  return ANALYSIS_STATE[state] ?? { label: state, tone: "neu" };
}

/**
 * The Calls tab: with every dial listed, the rows of `dialListView` (20 first, Show all, the talk
 * filter); each stored call carries its summary and what was said on it, and dials in a row that
 * did not connect collapse into one thin group. Without the dials, the stored calls.
 */
export function callGroups(
  data: OpenLead,
  filter: DialFilter,
  expanded: boolean,
  objections: ObjectionRow[],
  evidence: Set<string> = new Set(),
): CallsView {
  const lines = onCallLines(data, objections, evidence);
  const sum = summaries(data);
  const byCall = new Map<string, OnCallLine[]>();
  for (const l of lines) {
    if (!l.callId) continue;
    const list = byCall.get(l.callId) ?? [];
    list.push(l);
    byCall.set(l.callId, list);
  }
  const stored = new Map(data.calls.map((c) => [c.call_id, c]));
  const linesOf = (id: string | null) => (id ? sortLines(byCall.get(id) ?? []) : []);
  const storedRow = (c: LeadCall): CallRow => ({
    kind: "call",
    key: `c:${c.call_id}`,
    callId: c.call_id,
    callNo: c.call_no,
    startedAt: c.started_at,
    durationMs: c.duration_ms,
    paName: c.pa_name,
    words: dialCallWords({ kind: "call", call_no: c.call_no, connected: c.connected, duration_ms: c.duration_ms }),
    connected: c.connected,
    analysis: analysisOf(c.analysis_state),
    summary: sum.get(c.call_id) ?? null,
    lines: linesOf(c.call_id),
  });

  if (dialsComplete(data.dials)) {
    const d = data.dials;
    // the calls the dial rows list; a stored call they leave out keeps its own block below them
    const listed = new Set<string>();
    for (const r of d.rows) if (r.call_id) listed.add(r.call_id);
    const unlisted = data.calls.filter((c) => !listed.has(c.call_id));
    const known = new Set<string>([...listed, ...unlisted.map((c) => c.call_id)]);
    const v = dialListView(d, filter, expanded);
    const groups: (CallRow | AttemptGroup)[] = [];
    let pending: AttemptGroup | null = null;
    v.rows.forEach((r, i) => {
      if (r.kind === "attempt") {
        if (!pending) {
          pending = { kind: "attempts", key: `a:${r.started_at}:${i}`, rows: [], paNames: [], paUnknown: false };
          groups.push(pending);
        }
        const length = dialCallWords(r).second?.replace(/^Lasted /, "") ?? null;
        pending.rows.push({ key: `a:${r.started_at}:${i}`, dial: r, when: dialWhen(r.started_at, v.seconds[i] ?? false), length });
        if (r.pa_name) {
          if (!pending.paNames.includes(r.pa_name)) pending.paNames.push(r.pa_name);
        } else pending.paUnknown = true;
        return;
      }
      pending = null;
      const c = r.call_id ? stored.get(r.call_id) : undefined;
      groups.push({
        kind: "call",
        key: r.call_id ? `c:${r.call_id}` : `c:${r.started_at}:${i}`,
        callId: r.call_id,
        callNo: r.call_no,
        startedAt: r.started_at,
        durationMs: r.duration_ms,
        paName: r.pa_name ?? c?.pa_name ?? null,
        words: dialCallWords(r),
        connected: r.connected,
        analysis: analysisOf(r.analysis_state ?? c?.analysis_state),
        summary: r.call_id ? (sum.get(r.call_id) ?? null) : null,
        lines: linesOf(r.call_id),
      });
    });
    return {
      complete: true,
      groups,
      shown: v.rows.length,
      listed: d.listed,
      filter: v.filter,
      more: v.more,
      latestNote: v.latestNote,
      notMarkedShown: v.notMarkedShown,
      orphan: sortLines(lines.filter((l) => !l.callId || !known.has(l.callId))),
      unlisted: unlisted.map(storedRow),
    };
  }

  const known = new Set<string>(data.calls.map((c) => c.call_id));
  const groups: CallRow[] = data.calls.map(storedRow);
  return {
    complete: false,
    groups,
    shown: groups.length,
    listed: groups.length,
    filter: null,
    more: null,
    latestNote: null,
    notMarkedShown: false,
    orphan: sortLines(lines.filter((l) => !l.callId || !known.has(l.callId))),
    unlisted: [],
  };
}

/** Stored calls the dial rows leave out (the server caps the dial rows); none without every dial. */
export function unlistedCalls(data: Pick<OpenLead, "calls" | "dials">): LeadCall[] {
  if (!dialsComplete(data.dials)) return [];
  const listed = new Set(data.dials.rows.flatMap((r) => (r.call_id ? [r.call_id] : [])));
  return data.calls.filter((c) => !listed.has(c.call_id));
}

/** The footnote's extra sentence for those calls, or null. */
export function unlistedNote(n: number): string | null {
  return n > 0 ? `Also listed: ${fmt(n)} stored ${pl(n, "call")} the dial list leaves out.` : null;
}

// ---------------------------------------------------------------------------
// The count after each tab's name
// ---------------------------------------------------------------------------

export interface TabCount {
  /** shown in the badge */
  text: string;
  /** read after it by screen readers only */
  words: string;
}

export function tabCounts(
  data: OpenLead,
  objections: ObjectionRow[],
  activity: { loaded: number; more: boolean },
): Record<LeadTab, TabCount | null> {
  const open = data.promises.filter(isOpenPromise).length;
  const questions = data.items.filter((i) => i.kind === "question").length;
  const factors = data.not_enrolled?.advisor_factors?.length ?? 0;
  const gaps = skillGapsView(data.skill_gaps, data.items).rows.length;
  const calls = data.calls.length;
  return {
    prepare: open > 0 ? { text: `${fmt(open)} open`, words: pl(open, "promise") } : null,
    objections: { text: fmt(objections.length + questions), words: "items" },
    // the rows the tab lists: every dial when the dials are complete, else the stored calls
    calls: dialsComplete(data.dials) ? { text: fmt(data.dials.listed + unlistedCalls(data).length), words: "dialled" } : { text: fmt(calls), words: "connected" },
    coaching: { text: fmt(factors + gaps), words: "items" },
    facts: { text: `${fmt(activity.loaded)}${activity.more ? "+" : ""}`, words: "entries" },
  };
}

// ---------------------------------------------------------------------------
// The story in paragraphs
// ---------------------------------------------------------------------------

/** Words whose period does not end a sentence. */
const ABBREVIATIONS = new Set(["dr", "mr", "mrs", "ms", "st", "vs", "etc", "e.g", "i.e", "approx", "u.s", "u.k", "u.a.e", "jr", "sr", "inc", "ltd"]);

const PARA_SENTENCES = 2;
const PARA_CHARS = 320;
const PARA_MIN = 40;

/**
 * The story split into short paragraphs: at a sentence end (".", "!" or "?" then a space and an
 * upper-case letter or a quote mark), at most two sentences and about 320 characters each. The
 * words are never changed; when a split would leave a paragraph under 40 characters, or no
 * sentence end is found, the text stays one paragraph.
 */
export function storyParagraphs(text: string): string[] {
  const t = text.trim();
  if (!t) return [];
  const ends: number[] = [];
  const re = /[.!?]["'”’)]?(\s+)(?=[A-Z"'“‘])/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(t))) {
    const stop = m.index;
    const before = t.slice(0, stop + 1);
    const word = /([A-Za-z.]+)\.$/.exec(before)?.[1]?.toLowerCase() ?? "";
    if (t[stop] === "." && ABBREVIATIONS.has(word)) continue;
    // the sentence ends after the mark and any closing quote; the next one starts after the space
    ends.push(m.index + m[0].length - (m[1]?.length ?? 0));
  }
  if (!ends.length) return [t];
  // each sentence as [start, end) in the original text, so slicing never changes a character
  const spans: [number, number][] = [];
  let from = 0;
  for (const e of ends) {
    spans.push([from, e]);
    from = e;
    while (from < t.length && /\s/.test(t.charAt(from))) from += 1;
  }
  if (from < t.length) spans.push([from, t.length]);
  const paras: string[] = [];
  let first = 0;
  for (let i = 1; i <= spans.length; i++) {
    const startAt = spans[first]![0];
    const next = spans[i];
    const full = i - first >= PARA_SENTENCES || (next != null && next[1] - startAt > PARA_CHARS);
    if (next == null || full) {
      paras.push(t.slice(startAt, spans[i - 1]![1]));
      first = i;
    }
  }
  if (paras.length < 2 || paras.some((p) => p.length < PARA_MIN)) return [t];
  return paras;
}
