/**
 * Pure rules of the lead page, kept out of the components so they are unit tested:
 * which form the lead overview opens with (story, situation, call timeline), promise wording
 * and due dates, who may mark a promise, the persona's placement anchor, and the words for
 * codes the lead page shows.
 */
import type {
  ActivityRow,
  AnalysisState,
  CrmStage,
  GapEntry,
  GapItem,
  GapSource,
  LeadCall,
  LeadCard,
  LeadItem,
  LeadPromise,
  LeadStory,
  Me,
  ObjectionExchange,
  OpenLead,
  Placement,
  SkillGaps,
} from "../../api/types";
import { daysBetween, fmt, istDate, pl, shortDay, shortDayOf } from "../../lib/format";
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
  attempts_day: "Call attempts",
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

/** Which call the anchor came from: "From call 3, 28 Nov" for a call on the page, "From an
 * earlier call" for one older than the calls listed, null when the anchor names no call. */
export function anchorCallWords(callId: string | null, calls: LeadCall[]): string | null {
  if (!callId) return null;
  const c = calls.find((x) => x.call_id === callId);
  if (!c) return "From an earlier call";
  return `${c.call_no != null ? `From call ${c.call_no}` : "From a call"}, ${shortDayOf(c.started_at)}`;
}
