/**
 * Pure rules of the lead page, kept out of the components so they are unit tested:
 * which form the lead overview opens with (story, situation, call timeline), promise wording
 * and due dates, who may mark a promise, the persona's placement anchor, and the words for
 * codes the lead page shows.
 */
import type {
  ActivityRow,
  AdvisorFactor,
  AnalysisState,
  CrmStage,
  GapEntry,
  GapItem,
  GapSource,
  LeadCall,
  LeadCard,
  LeadDial,
  LeadDials,
  LeadItem,
  LeadPromise,
  LeadStory,
  Me,
  NotEnrolled,
  NotEnrolledAssessment,
  NotEnrolledEvidence,
  NotEnrolledReason,
  NotEnrolledSide,
  ObjectionExchange,
  OpenLead,
  Placement,
  QuoteSpeaker,
  SkillGaps,
} from "../../api/types";
import { daysBetween, fmt, istDate, pl, shortDay, shortDayOf, timeIst, timeIstSec } from "../../lib/format";
import type { Tone } from "../../lib/labels";

// ---------------------------------------------------------------------------
// The lead's calls: only calls that connected (or ran long enough) are stored, so the list never
// holds every dial; the dial totals come from the lead row ("Lead facts"). Saying both keeps the
// two numbers from reading as a contradiction.
// ---------------------------------------------------------------------------

/** api.open_lead returns at most this many of the lead's calls. */
export const CALL_LIST_LIMIT = 20;

export function callsNote(dialled: number, connected: number): string {
  return `Calls that did not connect are not listed. In all, the CRM counts ${fmt(dialled)} ${pl(dialled, "call")} dialled, ${fmt(connected)} connected.`;
}

// ---------------------------------------------------------------------------
// Every dialled call (docs/api.md "Every dialled call"): with `dials` complete the server sends the
// stored calls and the dials that have no call row, merged and newest first. The page lists them
// 20 at a time, can narrow them to the calls with talk time, explains "Not marked connected", and
// sets what is listed against the CRM's own count. Times are IST.
// ---------------------------------------------------------------------------

/** The rows shown before "Show all". */
export const DIAL_LIST_FIRST = 20;

export type DialFilter = "all" | "talk";

/** True when the server sent every dial: otherwise the page shows the stored calls as before. */
export function dialsComplete(d: LeadDials | null | undefined): d is LeadDials {
  return !!d && d.complete === true && Array.isArray(d.rows);
}

/** "8 Jun 2026" for a server date string. */
function dayYear(isoDate: string): string {
  return `${shortDay(isoDate)} ${isoDate.slice(0, 4)}`;
}

/**
 * The footnote under the list: what is listed against the CRM's counts (`dialled` and `connected`,
 * from the lead row), or null when there is nothing to say (no call dialled and none listed).
 */
export function dialsNote(dialled: number, connected: number, listed: number, keptFrom: string | null): string | null {
  if (dialled === 0 && listed === 0) return null;
  if (listed === dialled) {
    if (dialled === 1) return `The 1 call dialled is listed, ${connected > 0 ? "connected" : "not connected"}, as the CRM counts it. Times are IST.`;
    return `All ${fmt(dialled)} calls dialled are listed, ${fmt(connected)} connected, as the CRM counts them. Times are IST.`;
  }
  if (listed < dialled) {
    const kept = keptFrom ? ` Calls that did not connect are kept from ${dayYear(keptFrom)}; any others the CRM counts are not in its call log.` : "";
    return `${fmt(listed)} of the ${fmt(dialled)} calls the CRM counts as dialled are listed, ${fmt(connected)} connected.${kept} Times are IST.`;
  }
  return `${fmt(listed)} ${pl(listed, "call is", "calls are")} listed. The CRM's own count is ${fmt(dialled)} dialled, ${fmt(connected)} connected. Times are IST.`;
}

/** The line under "Not marked connected" rows. */
export const NOT_MARKED_CONNECTED_NOTE = "Not marked connected: a minute or more of talk time that the CRM does not count as connected.";

export interface DialWords {
  /** "Call 3", "Call" or "Not connected" */
  main: string;
  /** "Connected, 12 min", "Not marked connected, 1 min", "Lasted 20 s", or null */
  second: string | null;
  /** the row is a stored call the CRM does not mark as connected */
  notMarked: boolean;
}

/**
 * A dial's length: under a minute in whole seconds rounded down, so a dial that did not last a
 * minute never reads "1 min" (a minute or more makes a stored call); "" when under a second or
 * unknown.
 */
function dialLength(ms: number | null | undefined): string {
  if (ms == null || ms < 1000) return "";
  return ms < 60_000 ? `${Math.floor(ms / 1000)} s` : duration(ms);
}

/** The Call cell of one row. */
export function dialCallWords(r: Pick<LeadDial, "kind" | "call_no" | "connected" | "duration_ms">): DialWords {
  if (r.kind === "attempt") {
    const d = dialLength(r.duration_ms);
    return { main: "Not connected", second: d ? `Lasted ${d}` : null, notMarked: false };
  }
  const d = duration(r.duration_ms);
  const state = r.connected ? "Connected" : "Not marked connected";
  return { main: r.call_no != null ? `Call ${r.call_no}` : "Call", second: [state, d].filter(Boolean).join(", "), notMarked: !r.connected };
}

/** For each row: whether another row falls in the same IST minute (both then show seconds). */
export function sameMinute(rows: Pick<LeadDial, "started_at">[]): boolean[] {
  const minute = (iso: string) => `${istDate(iso)} ${timeIst(iso)}`;
  const counts = new Map<string, number>();
  for (const r of rows) counts.set(minute(r.started_at), (counts.get(minute(r.started_at)) ?? 0) + 1);
  return rows.map((r) => (counts.get(minute(r.started_at)) ?? 0) > 1);
}

/** "2 Dec, 10:02", or "2 Dec, 10:02:05" when another row shares the minute. */
export function dialWhen(iso: string, withSeconds: boolean): string {
  return `${shortDayOf(iso)}, ${withSeconds ? timeIstSec(iso) : timeIst(iso)}`;
}

export interface DialListView {
  /** the rows of the chosen filter that are shown now */
  rows: LeadDial[];
  /** seconds shown for these rows (same order as `rows`) */
  seconds: boolean[];
  /** the filter buttons, or null when only one kind of row is listed */
  filter: { all: string; talk: string } | null;
  /** "Show all 29 calls" / "Show the latest 400 calls" / "Show the latest 20", or null */
  more: string | null;
  /** "The latest 400 are shown." when expanded and the server holds more than it sent */
  latestNote: string | null;
  /** a "Not marked connected" row is shown */
  notMarkedShown: boolean;
}

/** What the list shows for a filter and the expanded state. */
export function dialListView(d: LeadDials, filter: DialFilter, expanded: boolean): DialListView {
  const all = d.rows;
  const calls = all.filter((r) => r.kind === "call");
  const chosen = filter === "talk" ? calls : all;
  const sentAll = d.listed <= all.length;
  const allSeconds = sameMinute(all);
  const seconds = new Map(all.map((r, i) => [r, allSeconds[i] ?? false]));
  const rows = expanded ? chosen : chosen.slice(0, DIAL_LIST_FIRST);
  const both = calls.length > 0 && calls.length < all.length;
  let more: string | null = null;
  if (chosen.length > DIAL_LIST_FIRST) {
    if (expanded) more = `Show the latest ${fmt(DIAL_LIST_FIRST)}`;
    else more = sentAll ? `Show all ${fmt(chosen.length)} calls` : `Show the latest ${fmt(chosen.length)} calls`;
  }
  return {
    rows,
    seconds: rows.map((r) => seconds.get(r) ?? false),
    filter: both
      ? {
          all: sentAll ? `All calls (${fmt(all.length)})` : `All calls (${fmt(all.length)} of ${fmt(d.listed)})`,
          talk: `With talk time (${fmt(calls.length)})`,
        }
      : null,
    more,
    latestNote: expanded && !sentAll ? `The latest ${fmt(all.length)} are shown.` : null,
    notMarkedShown: rows.some((r) => r.kind === "call" && !r.connected),
  };
}

// ---------------------------------------------------------------------------
// The Activity tab's day entries (kind attempts_day, computed by the server from the dials)
// ---------------------------------------------------------------------------

/** "1 call dialled, connected", "3 calls dialled, none connected", "4 calls dialled, 1 connected". */
export function dayTitle(dialled: number, connected: number): string {
  if (dialled === 1) return `1 call dialled, ${connected > 0 ? "connected" : "not connected"}`;
  return `${fmt(dialled)} calls dialled, ${connected > 0 ? `${fmt(connected)} connected` : "none connected"}`;
}

/** "2 Dec, 09:41 to 17:45", or "2 Dec, 09:41" when both fall in the same minute. */
export function dayTimes(first: string, last: string): string {
  const a = timeIst(first);
  const b = timeIst(last);
  return istDate(first) === istDate(last) && a === b ? `${shortDayOf(first)}, ${a}` : `${shortDayOf(first)}, ${a} to ${b}`;
}

function joinNames(names: string[]): string {
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** "By Asha R and Vikram S", "By A, B, C and 2 more", "PA not known"; ", plus a PA not known" when
 * some dials that day had no known PA. `count` is the number of known PAs, `names` up to 3. */
export function paWords(names: string[], count: number, unknown: boolean): string {
  const known = names.slice(0, 3);
  if (count <= 0 || !known.length) return "PA not known";
  const extra = count - known.length;
  const words = extra > 0 ? `By ${known.join(", ")} and ${fmt(extra)} more` : `By ${joinNames(known)}`;
  return unknown ? `${words}, plus a PA not known` : words;
}

export interface DayEntryView {
  title: string;
  meta: string;
  pa: string;
}

function num(v: unknown): number | null {
  return typeof v === "number" && Number.isFinite(v) && v >= 0 ? v : null;
}

/** The words of a day entry, or null when its detail is missing or odd (the page then shows the
 * generic entry). */
export function dayEntryView(detail: Record<string, unknown> | null | undefined): DayEntryView | null {
  if (!detail || typeof detail !== "object") return null;
  const dialled = num(detail.dialled);
  const connected = num(detail.connected);
  const first = typeof detail.first_at === "string" ? detail.first_at : null;
  const last = typeof detail.last_at === "string" ? detail.last_at : null;
  if (dialled == null || dialled < 1 || connected == null || !first || !last) return null;
  if (Number.isNaN(Date.parse(first)) || Number.isNaN(Date.parse(last))) return null;
  const names = Array.isArray(detail.pa_names) ? detail.pa_names.filter((n): n is string => typeof n === "string" && n.trim() !== "") : [];
  return {
    title: dayTitle(dialled, connected),
    meta: dayTimes(first, last),
    pa: paWords(names, num(detail.pa_count) ?? 0, detail.pa_unknown === true),
  };
}

// ---------------------------------------------------------------------------
// The top of the overview (design 7.6 "On screen", docs/api.md "The lead card")
// ---------------------------------------------------------------------------

export type StoryView =
  | { kind: "story"; story: LeadStory; latestCallId: string | null }
  | { kind: "situation"; text: string; asOf: string | null }
  | { kind: "timeline"; rows: { call_id: string; started_at: string; summary: string }[] }
  | { kind: "none" };

function isStory(x: unknown): x is LeadStory {
  if (!x || typeof x !== "object") return false;
  const s = x as Record<string, unknown>;
  return typeof s.text === "string" && s.text.trim() !== "" && typeof s.as_of_call_at === "string" && typeof s.calls_covered === "number";
}

/**
 * The story when there is one; else the `situation` paragraph with its "as of" date (the IST
 * date the lead was analysed through); else the per-call one-line timeline; else nothing.
 */
export function storyView(card: LeadCard | null | undefined, calls: LeadCall[], analysedThrough: string | null | undefined): StoryView {
  if (card && isStory(card.story)) {
    return { kind: "story", story: card.story, latestCallId: calls[0]?.call_id ?? null };
  }
  const situation = typeof card?.situation === "string" ? card.situation.trim() : "";
  if (situation) {
    return { kind: "situation", text: situation, asOf: analysedThrough ? istDate(analysedThrough) : null };
  }
  const rows = Array.isArray(card?.call_summaries)
    ? card.call_summaries
        .filter((r) => r && typeof r.summary === "string" && r.summary.trim() && typeof r.started_at === "string")
        .slice()
        .sort((a, b) => a.started_at.localeCompare(b.started_at))
    : [];
  if (rows.length) return { kind: "timeline", rows };
  return { kind: "none" };
}

// ---------------------------------------------------------------------------
// Promises
// ---------------------------------------------------------------------------

/** Open means still on someone's list: the promise is open and nobody marked it. */
export function isOpenPromise(p: LeadPromise): boolean {
  return p.state === "open" && p.mark == null;
}

export interface PromiseView {
  /** Short status as a dot and text. */
  label: string;
  tone: Tone;
  /** One line about the due date or how it closed. */
  line: string;
  open: boolean;
}

function dueWords(due: string, today: string): string {
  const d = daysBetween(today, due);
  if (d === 0) return "Due today";
  if (d === 1) return `Due tomorrow, ${shortDay(due)}`;
  if (d > 1) return `Due ${shortDay(due)}, in ${d} days`;
  const late = -d;
  return `Was due ${shortDay(due)}, ${late} ${late === 1 ? "day" : "days"} ago`;
}

export function promiseView(p: LeadPromise, today: string): PromiseView {
  if (p.mark === "sent") {
    return { label: "Sent", tone: "ok", line: p.marked_at ? `Marked as sent on ${shortDayOf(p.marked_at)}` : "Marked as sent", open: false };
  }
  if (p.mark === "not_needed") {
    return {
      label: "Not needed",
      tone: "neu",
      line: p.marked_at ? `Marked as not needed on ${shortDayOf(p.marked_at)}` : "Marked as not needed",
      open: false,
    };
  }
  if (p.state === "kept_in_call") return { label: "Kept", tone: "ok", line: "Kept on a later call", open: false };
  if (p.state === "superseded") return { label: "Replaced", tone: "neu", line: "Replaced by a later promise", open: false };
  const undated = p.due_source === "default_2_working_days" ? ". No date was given, so it is due 2 working days after the call" : "";
  if (!p.due) return { label: "Open", tone: "warn", line: "No due date", open: true };
  const d = daysBetween(today, p.due);
  if (d < 0) return { label: "Overdue", tone: "bad", line: `${dueWords(p.due, today)}${undated}`, open: true };
  if (d === 0) return { label: "Due today", tone: "warn", line: `${dueWords(p.due, today)}${undated}`, open: true };
  return { label: "Open", tone: "warn", line: `${dueWords(p.due, today)}${undated}`, open: true };
}

/** "Promised by the advisor" or "Promised by the lead". */
export function madeByWords(p: LeadPromise): string {
  return p.made_by === "lead" ? "The lead promised" : "The advisor promised";
}

/** Where the promise was made: "Call 3, 22 Nov, minute 24". */
export function promiseSource(p: LeadPromise): string {
  const parts = [p.call_no != null ? `Call ${p.call_no}` : "On a call", shortDay(p.made_on)];
  if (p.minute != null) parts.push(`minute ${p.minute}`);
  return parts.join(", ");
}

/** Open promises first, most urgent due date first; then the closed ones, newest first. */
export function sortPromises(rows: LeadPromise[]): LeadPromise[] {
  const open = rows.filter(isOpenPromise).sort((a, b) => (a.due ?? "9999").localeCompare(b.due ?? "9999") || a.promise_key.localeCompare(b.promise_key));
  const done = rows.filter((p) => !isOpenPromise(p)).sort((a, b) => b.made_on.localeCompare(a.made_on) || a.promise_key.localeCompare(b.promise_key));
  return [...open, ...done];
}

/** The API lets the lead's owner and the owner's manager mark promises; nobody else. */
export function canMarkPromises(me: Pick<Me, "person_id">, lead: Pick<OpenLead["lead"], "owner_person_id" | "manager_person_id">): boolean {
  if (me.person_id == null) return false;
  return lead.owner_person_id === me.person_id || lead.manager_person_id === me.person_id;
}

// ---------------------------------------------------------------------------
// Words for codes
// ---------------------------------------------------------------------------

export const CRM_STAGE: Record<CrmStage, string> = {
  new: "New",
  followup: "Follow-up",
  rte: "Ready to enrol",
  later: "Later",
  lost: "Lost",
  archived: "Archived",
  enrolled: "Enrolled",
};

/** The "What they said" grid. Skill gaps have their own section ("Skill gaps", below). */
export const ITEM_KINDS: { kind: LeadItem["kind"]; title: string; empty: string }[] = [
  { kind: "pain", title: "Pains", empty: "No pain said yet" },
  { kind: "motivation", title: "Why now", empty: "No reason said yet" },
  { kind: "outcome", title: "Outcomes they want", empty: "No outcome said yet" },
  { kind: "objection", title: "Objections", empty: "No objection raised yet" },
  { kind: "question", title: "Questions they asked", empty: "No question asked yet" },
];

export const OUTCOME: Record<NonNullable<ObjectionExchange["outcome"]>, { label: string; tone: Tone }> = {
  advanced: { label: "Moved forward", tone: "ok" },
  neutral: { label: "No change", tone: "neu" },
  unanswered: { label: "Not answered yet", tone: "warn" },
  pushback: { label: "Pushed back", tone: "bad" },
};

export const ANALYSIS_STATE: Record<AnalysisState, { label: string; tone: Tone }> = {
  logged: { label: "Logged, no transcript yet", tone: "neu" },
  waiting_transcript: { label: "Waiting for the transcript", tone: "neu" },
  analysing: { label: "Analysing", tone: "neu" },
  ready: { label: "Analysed", tone: "ok" },
  no_transcript: { label: "No transcript", tone: "neu" },
  not_eligible: { label: "Not analysed", tone: "neu" },
  failed: { label: "Could not analyse", tone: "bad" },
};

/** Where an activity entry came from, per the owner's note (call analysis or the CRM). */
export const ACTIVITY_SOURCE: Record<ActivityRow["source"], string> = {
  transcript: "From call analysis",
  salesforce: "From the CRM",
  persona_hub: "From Persona Hub",
};

export const ACTIVITY_KIND: Record<string, string> = {
  call_logged: "Call logged",
  task: "Task",
  email: "Email",
  status_change: "Status changed",
  owner_change: "Owner changed",
  attempts_day: "Calls dialled",
  persona_change: "Persona changed",
};

/** "12 min", "45 s" or "" when unknown. */
export function duration(ms: number | null | undefined): string {
  if (ms == null || ms < 0) return "";
  const s = Math.round(ms / 1000);
  if (s < 60) return `${s} s`;
  return `${Math.round(s / 60)} min`;
}

/** Item where: "Call 2, 16 Nov, minute 27". Call numbers come from the lead's calls when known. */
export function itemWhere(item: Pick<LeadItem, "call_id" | "call_started_at" | "minute">, callNo: Map<string, number | null>): string {
  const parts: string[] = [];
  const n = item.call_id ? callNo.get(item.call_id) : null;
  parts.push(n != null ? `Call ${n}` : "On a call");
  if (item.call_started_at) parts.push(shortDayOf(item.call_started_at));
  if (item.minute != null) parts.push(`minute ${item.minute}`);
  return parts.join(", ");
}

// ---------------------------------------------------------------------------
// The persona's placement anchor (worker persona.py, analysis_import/mapping.py)
// ---------------------------------------------------------------------------

export interface Anchor {
  /** a taxonomy code; the page shows its label */
  category: string;
  kind: string | null;
  callId: string | null;
}

function trimmed(v: unknown): string | null {
  return typeof v === "string" && v.trim() ? v.trim() : null;
}

/** The placement's anchor: the object `{kind, category, call_id}` the worker and the importer
 * write, or a category code as plain text (older rows). Null when there is none. */
export function placementAnchor(placement: Placement | null | undefined): Anchor | null {
  const a: unknown = placement?.anchor;
  if (typeof a === "string") return trimmed(a) ? { category: a.trim(), kind: null, callId: null } : null;
  if (!a || typeof a !== "object" || Array.isArray(a)) return null;
  const o = a as Record<string, unknown>;
  const category = trimmed(o.category);
  return category ? { category, kind: trimmed(o.kind), callId: trimmed(o.call_id) } : null;
}

// ---------------------------------------------------------------------------
// Skill gaps: the lead's side set against the advisor's. The database decides the agreement
// (private.gap_agreement, docs/api.md "Skill gaps"); the page only puts it into words.
// ---------------------------------------------------------------------------

/** Who a skill gap comes from, as a label on every gap. */
export const GAP_SOURCE: Record<GapSource, string> = {
  self_stated: "Lead said",
  ai_assessed: "AI assessed",
  advisor_diagnosed: "Advisor named",
};

/** A line under an AI-assessed gap, so it is never read as the lead's own words. */
export const AI_ASSESSED_NOTE = "The lead did not say this outright. The AI worked it out from the lead's words quoted here.";

/** The state of the whole section: a label (shown with a dot, never colour alone) and a sentence. */
export const GAP_AGREEMENT: Record<SkillGaps["agreement"], { label: string; tone: Tone; line: string }> = {
  match: {
    label: "Matches",
    tone: "ok",
    line: "The advisor named at least one of the skill gaps found on the lead's side.",
  },
  does_not_match: {
    label: "Does not match",
    tone: "warn",
    line: "The advisor named different skill gaps from the ones on the lead's side. Both are shown.",
  },
  ai_only: {
    label: "Advisor named none",
    tone: "neu",
    line: "The advisor has not named a skill gap. These come from the lead's side only.",
  },
  advisor_only: {
    label: "Advisor only",
    tone: "neu",
    line: "Only the advisor named a skill gap. Nothing on the lead's side points to one.",
  },
  none: { label: "None found", tone: "neu", line: "No skill gap found on the calls yet." },
};

/** Per gap: whether this one matches, or which side has it alone. */
export const GAP_STATUS: Record<GapEntry["status"], string> = {
  match: "Matches",
  ai_only: "Lead's side only",
  advisor_only: "Advisor only",
};

export interface GapRow {
  key: string;
  category: string | null;
  status: string | null;
  /** The gap shown first (the advisor's on a match), then the lead side's beside it. */
  sides: GapItem[];
}

export interface SkillGapsView {
  /** null when the server gave no comparison (a server older than the comparison). */
  state: { label: string; tone: Tone; line: string } | null;
  rows: GapRow[];
}

function isGapSource(v: unknown): v is GapSource {
  return v === "self_stated" || v === "ai_assessed" || v === "advisor_diagnosed";
}

/**
 * The section's words and rows. With `skill_gaps` from the server it shows the server's agreement
 * and entries in the server's order. Without it (an older server) it lists the stored gap items
 * by their source, with no agreement, and leaves out any it cannot place.
 */
export function skillGapsView(gaps: SkillGaps | null | undefined, items: LeadItem[]): SkillGapsView {
  if (gaps && GAP_AGREEMENT[gaps.agreement] && Array.isArray(gaps.gaps)) {
    const rows = gaps.gaps
      .filter((g) => g && g.item && isGapSource(g.item.source))
      .map((g) => ({
        key: `${g.status}:${g.item.item_id}`,
        category: g.category,
        status: GAP_STATUS[g.status] ?? null,
        sides: g.lead_item && isGapSource(g.lead_item.source) ? [g.item, g.lead_item] : [g.item],
      }));
    return { state: GAP_AGREEMENT[gaps.agreement], rows };
  }
  const rows: GapRow[] = [];
  for (const i of items) {
    if (i.kind !== "gap") continue;
    const raw = i.detail?.gap_source;
    // the same sides as the server's rule: a self-stated gap quoted from the advisor is neither
    const source: GapSource | null =
      i.source === "ai_assessed"
        ? "ai_assessed"
        : raw === "advisor_diagnosed"
          ? "advisor_diagnosed"
          : i.source === "stated" && (raw == null || raw === "self_stated")
            ? "self_stated"
            : null;
    if (!source) continue;
    const g: GapItem = {
      item_id: i.item_id,
      source,
      call_id: i.call_id,
      call_started_at: i.call_started_at,
      minute: i.minute,
      category: i.category,
      what: i.what,
      quote: i.quote,
      is_primary: i.is_primary,
    };
    rows.push({ key: `item:${i.item_id}`, category: i.category, status: null, sides: [g] });
  }
  return { state: null, rows };
}

/** What the group codes mean, in plain words. App terms, not persona content. */
export const GROUP_TEXT: Record<string, string> = {
  PROV: "The calls so far point to a persona but the evidence is not strong enough to count it. It is shown as the best fit.",
  NCP: "The calls do not point to one persona.",
  LOG: "The calls were only about logistics, such as timings and payment steps.",
  NMP: "What the lead said does not match any persona.",
  INSUF: "Not enough has been said on the calls yet to place the lead.",
};

/** Which call the anchor came from: "From call 3, 28 Nov" for a call on the page, "From an
 * earlier call" for one older than the calls listed, null when the anchor names no call. */
export function anchorCallWords(callId: string | null, calls: LeadCall[]): string | null {
  if (!callId) return null;
  const c = calls.find((x) => x.call_id === callId);
  if (!c) return "From an earlier call";
  return `${c.call_no != null ? `From call ${c.call_no}` : "From a call"}, ${shortDayOf(c.started_at)}`;
}

// ---------------------------------------------------------------------------
// Why the lead has not enrolled (docs/api.md "Why not enrolled"): the AI's assessment, with the
// evidence the database assembled. The server decides who sees it (the lead's own scope) and
// sends nothing for an enrolled lead; the page only puts it into words.
// ---------------------------------------------------------------------------

export const NOT_ENROLLED_HEADING: Record<NotEnrolled["state"], string> = {
  lost: "Why this lead was lost",
  open: "What is holding this lead back",
};

export const NOT_ENROLLED_EMPTY = "No assessment yet. It is written when the next call is analysed.";

/** Whose side, as a label (shown with a dot, never colour alone) and a sentence. */
export const NOT_ENROLLED_SIDE: Record<NotEnrolledSide, { label: string; tone: Tone; line: string }> = {
  lead: { label: "From the lead's side", tone: "neu", line: "What holds the lead back comes from the lead, not from how the calls went." },
  advisor: { label: "From the advisor's side", tone: "warn", line: "What holds the lead back comes from something the advisor said or did not do." },
  both: { label: "Both sides", tone: "warn", line: "Something on the lead's side and something the advisor said or did not do." },
  unclear: { label: "Not clear from the calls", tone: "neu", line: "The calls do not show clearly what holds the lead back." },
};

const CONFIDENCE_WORDS: Record<NotEnrolledAssessment["confidence"], string> = {
  high: "high confidence",
  medium: "medium confidence",
  low: "low confidence",
};

/** The words for a reason: its label, its code when it has no label, a plain phrase for "none". */
export function reasonWords(r: NotEnrolledReason | null): string {
  if (!r) return "Nothing named";
  if (r.code === "none") return "A reason that fits no category";
  return r.label ?? r.code;
}

/** Whose words a quote is. A lead line on the advisor's side is a concern that got no answer. */
export function speakerWords(speaker: QuoteSpeaker, advisorSide: boolean): string {
  if (speaker === "advisor") return "The advisor said";
  return advisorSide ? "The lead said, and got no answer" : "The lead said";
}

/** "Call 2, 20 Nov, minute 12"; "On a call" when the call is not one of the stored ones. */
export function evidenceWhere(e: Pick<NotEnrolledEvidence, "call_no" | "call_started_at" | "minute">): string {
  const parts = [e.call_no != null ? `Call ${e.call_no}` : "On a call"];
  if (e.call_started_at) parts.push(shortDayOf(e.call_started_at));
  if (e.minute != null) parts.push(`minute ${e.minute}`);
  return parts.join(", ");
}

export interface NotEnrolledView {
  heading: string;
  /** null: no assessment yet (the empty state) */
  assessment: {
    side: { label: string; tone: Tone; line: string };
    leadReason: string;
    advisorReason: string;
    reasoning: string;
    /** "AI assessment, medium confidence. Written on 28 Nov, after call 3." */
    note: string;
    stale: boolean;
    leadEvidence: NotEnrolledEvidence[];
    advisorEvidence: NotEnrolledEvidence[];
  } | null;
}

/**
 * The section's words, or null when nothing is to be shown: an enrolled lead (the server sends
 * null, and the page checks the lead row too), or a server older than the note (no key).
 */
export function notEnrolledView(n: NotEnrolled | null | undefined, lead: Pick<OpenLead["lead"], "enrolled" | "stage">): NotEnrolledView | null {
  if (!n || lead.enrolled || lead.stage === "enrolled") return null;
  const heading = NOT_ENROLLED_HEADING[n.state] ?? NOT_ENROLLED_HEADING.open;
  const a = n.assessment;
  if (!a || !NOT_ENROLLED_SIDE[a.side]) return { heading, assessment: null };
  const day = a.written_at ? shortDayOf(a.written_at) : null;
  const call = a.call_no != null ? `after call ${a.call_no}` : null;
  const written = day && call ? `Written on ${day}, ${call}.` : day ? `Written on ${day}.` : call ? `Written ${call}.` : null;
  return {
    heading,
    assessment: {
      side: NOT_ENROLLED_SIDE[a.side],
      leadReason: reasonWords(a.lead_reason),
      advisorReason: reasonWords(a.advisor_reason),
      reasoning: a.reasoning,
      note: [`AI assessment, ${CONFIDENCE_WORDS[a.confidence] ?? "confidence not known"}.`, written].filter(Boolean).join(" "),
      stale: a.stale === true,
      leadEvidence: Array.isArray(a.evidence?.lead) ? a.evidence.lead : [],
      advisorEvidence: Array.isArray(a.evidence?.advisor) ? a.evidence.advisor : [],
    },
  };
}

export interface FactorCall {
  call_id: string;
  title: string;
  rows: AdvisorFactor[];
}

/** The lead's advisor factors grouped by call, newest call first (the server's order), each
 * call titled "Call 2, 20 Nov". */
export function factorsByCall(factors: AdvisorFactor[] | null | undefined): FactorCall[] {
  const out: FactorCall[] = [];
  const byCall = new Map<string, FactorCall>();
  for (const f of factors ?? []) {
    let group = byCall.get(f.call_id);
    if (!group) {
      const title = [f.call_no != null ? `Call ${f.call_no}` : "A call", f.call_started_at ? shortDayOf(f.call_started_at) : null].filter(Boolean).join(", ");
      group = { call_id: f.call_id, title, rows: [] };
      byCall.set(f.call_id, group);
      out.push(group);
    }
    group.rows.push(f);
  }
  return out;
}
