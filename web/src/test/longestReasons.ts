/**
 * The longest sentence each reason code can produce, found by trying many facts through
 * lib/callReasons.ts (never hand-written), for tests: the unit tests check every maximum against
 * the limits, and the browser tests build their widest rows from these facts. Invented words only.
 */
import type { CallListGroup, CallReasonCode, CallReasonFacts, StatusBucket } from "../api/types";
import { reasonText } from "../lib/callReasons";

/** the day the fixtures call today (a Wednesday) */
export const LONG_TODAY = "2026-12-09";

/** The codes this version's database produces, with their group. */
export const CODE_GROUP: Record<Exclude<CallReasonCode, "date_passed" | "waiting_due" | "batch_near">, CallListGroup> = {
  promise_mine_overdue: "promise",
  promise_mine_today: "promise",
  promise_theirs_due: "promise",
  callback_asked: "callback",
  followup_date: "callback",
  recontact_date: "callback",
  ready_to_enrol: "signal",
  discount_asked: "signal",
  new_lead: "new",
  cold: "cold",
};

export const LATER_CODES: CallReasonCode[] = ["date_passed", "waiting_due", "batch_near"];
export const ALL_CODES: CallReasonCode[] = [...(Object.keys(CODE_GROUP) as CallReasonCode[]), ...LATER_CODES];

const POOL = ["share", "the", "corporate", "reimbursement", "policy", "and", "scholarship", "forms", "with", "their", "manager", "by", "email", "a", "PDF"];

/** promise texts of every length from one word to fifteen, starting at every word of the pool */
function whats(): (string | null)[] {
  const out: (string | null)[] = [null, "reimbursement-and-scholarship-documentation-pack"];
  for (let i = 0; i < POOL.length; i++) {
    const words = [...POOL.slice(i), ...POOL.slice(0, i)];
    for (let n = 1; n <= words.length; n++) out.push(words.slice(0, n).join(" "));
  }
  return out;
}

/** today, yesterday, a Wednesday a week ago (the longest weekday), the end of a month, none */
const DATES: (string | null)[] = [null, LONG_TODAY, "2026-12-08", "2026-12-02", "2026-11-30", "2026-09-30", "2026-12-16"];
const BUCKETS: (StatusBucket | null)[] = [null, "dcd", "fu", "int", "other"];

export interface LongestReason {
  code: CallReasonCode;
  facts: CallReasonFacts;
  bucket: StatusBucket | null;
  text: string;
}

const cache = new Map<CallReasonCode, LongestReason>();

/** The longest sentence a code can produce on LONG_TODAY, and the facts that produce it. */
export function longestReason(code: CallReasonCode): LongestReason {
  const hit = cache.get(code);
  if (hit) return hit;
  let best: LongestReason = { code, facts: {}, bucket: null, text: reasonText(code, {}, LONG_TODAY) };
  const consider = (facts: CallReasonFacts, bucket: StatusBucket | null) => {
    const text = reasonText(code, facts, LONG_TODAY, bucket);
    if (text.length > best.text.length) best = { code, facts, bucket, text };
  };
  if (code === "cold") {
    // the going-cold window is 3 to 14 days; two digits are tried to be safe
    for (const bucket of BUCKETS) for (let days = 1; days <= 99; days++) consider({ days }, bucket);
  } else {
    for (const what of whats()) for (const d of DATES) consider({ what, due: d, on: d }, null);
  }
  cache.set(code, best);
  return best;
}
