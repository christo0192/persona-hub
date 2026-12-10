/**
 * Today's call list: the reason code and its facts (api.call_list) as the one short sentence a
 * row shows, as TODO_REASON does for the older queue. Every sentence stays under ten words and
 * at most MAX_REASON_CHARS characters, so it fits the list's reason column with the brief open:
 * the fixed words are short ("Overdue promise: ...") and a promise's own words fill what is left,
 * cut at a word with an ellipsis (the brief shows the promise in full). Sentences are plain text;
 * React escapes them.
 */
import type { CallListGroup, CallReasonCode, CallReasonFacts, StatusBucket } from "../api/types";
import { BUCKET_LABEL } from "./labels";
import { daysBetween, shortDay } from "./format";

/** The longest a reason may be, in words (under ten). */
export const MAX_REASON_WORDS = 9;
/** A promise's words in a reason are cut to at most this many characters, at a word. */
export const WHAT_CHARS = 40;
/** The longest a reason may be, in characters, ellipsis included. */
export const MAX_REASON_CHARS = 50;

export const GROUP_LABEL: Record<CallListGroup, string> = {
  promise: "Promises",
  callback: "Asked to be called",
  signal: "Buying signals",
  new: "New leads",
  cold: "Going cold",
};

export const GROUP_ORDER: CallListGroup[] = ["promise", "callback", "signal", "new", "cold"];

export function wordCount(text: string): number {
  const t = text.trim();
  return t ? t.split(/\s+/).length : 0;
}

/**
 * Text cut to at most `maxChars` characters and `maxWords` words, at a word, with an ellipsis
 * when anything was cut. A single word longer than the limit is cut inside the word.
 */
export function cutAtWord(text: string, maxChars: number, maxWords = Infinity): string {
  const clean = text.trim().replace(/\s+/g, " ");
  const words = clean ? clean.split(" ") : [];
  let out = "";
  let n = 0;
  for (const w of words) {
    const next = out ? `${out} ${w}` : w;
    if (n >= maxWords || next.length > maxChars) break;
    out = next;
    n++;
  }
  if (out.length === clean.length) return clean;
  if (!out) out = clean.slice(0, Math.max(1, maxChars - 1));
  return `${out.replace(/[\s,;:.!?-]+$/, "")}…`;
}

const cap1 = (s: string) => (s ? s[0]!.toUpperCase() + s.slice(1) : s);
/** "Send the fee plan" reads "send the fee plan" mid-sentence; "I", "EMI" and the like keep their capital. */
export const lowerFirst = (s: string): string => (s && !/^(I\b|[A-Z]{2})/.test(s) ? s[0]!.toLowerCase() + s.slice(1) : s);

/**
 * A promise's (or a mentioned date's) words, fitted to the words and characters the sentence has
 * left after `fixed` (and the space that joins them; one character is kept for an ellipsis).
 */
function fit(what: string | null | undefined, fixed: string): string | null {
  const w = (what ?? "").trim().replace(/[.!]+$/, "");
  if (!w) return null;
  const left = MAX_REASON_WORDS - wordCount(fixed);
  const chars = Math.min(WHAT_CHARS, MAX_REASON_CHARS - fixed.length - 2);
  if (left < 1 || chars < 3) return null;
  return cutAtWord(w, chars, left);
}

/** "today", "yesterday", or "7 Dec", relative to the server's today. */
function dayWord(on: string, today: string): string {
  const d = daysBetween(on, today);
  if (d === 0) return "today";
  if (d === 1) return "yesterday";
  if (d === -1) return "tomorrow";
  return shortDay(on);
}

const WEEKDAY = new Intl.DateTimeFormat("en-GB", { weekday: "long", timeZone: "UTC" });
function weekday(on: string): string {
  return WEEKDAY.format(new Date(`${on.slice(0, 10)}T12:00:00Z`));
}

function promiseTheirs(f: CallReasonFacts, today: string): string {
  const due = f.due ?? null;
  // "They said they would decide by Monday, 7 Dec" while it fits; then without the weekday; then
  // the shorter "They promised to ... by 7 Dec", cutting their words only when even that is full
  const datePart = (withDay: boolean) => {
    if (!due) return "";
    const rel = dayWord(due, today);
    if (rel === "today" || rel === "yesterday" || rel === "tomorrow") return ` by ${rel}`;
    return withDay ? ` by ${weekday(due)}, ${shortDay(due)}` : ` by ${shortDay(due)}`;
  };
  const raw = lowerFirst((f.what ?? "").trim().replace(/[.!]+$/, ""));
  if (!raw) return due ? theirDue(due, today) : "Their promise is due";
  const shapes: [string, boolean][] = [
    ["They said they would", true],
    ["They said they would", false],
    ["They promised to", false],
  ];
  for (const [lead, withDay] of shapes) {
    const tail = datePart(withDay);
    const whole = `${lead} ${raw}${tail}`;
    if (wordCount(whole) <= MAX_REASON_WORDS && whole.length <= MAX_REASON_CHARS) return whole;
  }
  const tail = datePart(false);
  const what = fit(raw, `They promised to${tail}`);
  return what ? `They promised to ${what}${tail}` : due ? theirDue(due, today) : "Their promise is due";
}

function theirDue(due: string, today: string): string {
  const d = daysBetween(due, today);
  if (d === 0) return "Their promise is due today";
  return d > 0 ? `Their promise was due ${shortDay(due)}` : `Their promise is due ${shortDay(due)}`;
}

function coldReason(bucket: StatusBucket | null | undefined, days: number | null | undefined): string {
  const lead = bucket === "int" || bucket === "fu" || bucket === "dcd" ? `${BUCKET_LABEL[bucket]}, no` : "No";
  if (days == null || days < 1) return `${lead} connected call recently`;
  return `${lead} connected call in ${days} ${days === 1 ? "day" : "days"}`;
}

/**
 * The sentence for a reason. `today` is the server's date (api.call_list.today); `bucket` is the
 * lead's status bucket, used by "going cold". Unknown codes (added by a later database) fall back
 * to their group's plain words, so the list never shows a code.
 */
export function reasonText(
  reason: CallReasonCode | string,
  facts: CallReasonFacts | null | undefined,
  today: string,
  bucket?: StatusBucket | null,
  group?: CallListGroup | null,
): string {
  const f = facts ?? {};
  switch (reason) {
    // the promise's own words are what tells two rows apart, so the fixed words stay short
    case "promise_mine_overdue": {
      const what = fit(lowerFirst(f.what ?? ""), "Overdue promise:");
      return what ? `Overdue promise: ${what}` : "Your promise is overdue";
    }
    case "promise_mine_today": {
      const what = fit(lowerFirst(f.what ?? ""), "Promise due today:");
      return what ? `Promise due today: ${what}` : "Your promise is due today";
    }
    case "promise_theirs_due":
      return promiseTheirs(f, today);
    case "callback_asked":
      if (!f.on) return "Asked to be called back";
      if (f.on === today) return "Asked to be called back today";
      return daysBetween(f.on, today) === 1 ? "Asked to be called back yesterday" : `Asked to be called back on ${shortDay(f.on)}`;
    case "followup_date":
      if (!f.on) return "Follow-up date in the CRM reached";
      return f.on === today ? "Follow-up date in the CRM is today" : `Follow-up date in the CRM was ${shortDay(f.on)}`;
    case "recontact_date":
      if (!f.on) return "Re-contact date reached";
      return f.on === today ? "Re-contact date reached today" : `Re-contact date reached: ${shortDay(f.on)}`;
    case "ready_to_enrol":
      return f.on ? `Ready to enrol in the CRM since ${shortDay(f.on)}` : "Ready to enrol in the CRM";
    case "discount_asked":
      return "Asked for a discount on the last call";
    case "new_lead": {
      if (!f.on) return "New lead, not called yet";
      const rel = dayWord(f.on, today);
      if (rel === "today") return "New lead today, not called yet";
      return rel === "yesterday" ? "New lead since yesterday, not called yet" : `New lead since ${shortDay(f.on)}, not called yet`;
    }
    case "cold":
      return coldReason(bucket, f.days);
    case "date_passed": {
      if (!f.on) return "A date they mentioned has passed";
      const fixed = `The date they gave, ${shortDay(f.on)}, has passed`;
      const what = fit(lowerFirst(f.what ?? ""), fixed);
      return what ? `The ${what} date they gave, ${shortDay(f.on)}, has passed` : `A date they mentioned, ${shortDay(f.on)}, has passed`;
    }
    case "waiting_due": {
      if (!f.on) return "What they waited for is due";
      const fixed = `was due on ${shortDay(f.on)}`;
      const what = fit(f.what, fixed);
      return what ? `${cap1(what)} ${fixed}` : `What they waited for was due ${shortDay(f.on)}`;
    }
    case "batch_near": {
      if (!f.on) return "The batch they asked about starts soon";
      const fixed = `they asked about starts ${shortDay(f.on)}`;
      const what = fit(f.what, fixed);
      return what ? `${cap1(what)} ${fixed}` : `The batch they asked about starts ${shortDay(f.on)}`;
    }
    default:
      return group ? GROUP_FALLBACK[group] : "On today's list";
  }
}

const GROUP_FALLBACK: Record<CallListGroup, string> = {
  promise: "A promise is due",
  callback: "Asked to be called",
  signal: "A buying signal on the last call",
  new: "New lead, not called yet",
  cold: "No connected call recently",
};
