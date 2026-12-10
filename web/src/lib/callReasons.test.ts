import { describe, expect, it } from "vitest";
import type { CallReasonCode, CallReasonFacts, StatusBucket } from "../api/types";
import { ALL_CODES, longestReason } from "../test/longestReasons";
import { GROUP_LABEL, GROUP_ORDER, MAX_REASON_CHARS, MAX_REASON_WORDS, WHAT_CHARS, cutAtWord, reasonText, wordCount } from "./callReasons";

const TODAY = "2026-12-09";

const CASES: [CallReasonCode, CallReasonFacts, string, StatusBucket?][] = [
  ["promise_mine_overdue", { what: "Send the fee breakup", due: "2026-12-07", made_by: "advisor", days: 2 }, "Your promise overdue: send the fee breakup"],
  ["promise_mine_overdue", {}, "Your promise is overdue"],
  ["promise_mine_today", { what: "share batch dates", due: TODAY, made_by: "advisor" }, "Your promise due today: share batch dates"],
  ["promise_mine_today", { what: null }, "Your promise is due today"],
  ["promise_theirs_due", { what: "decide", due: "2026-12-07", made_by: "lead" }, "Their promise overdue: decide"],
  ["promise_theirs_due", { what: "Synthetic: decide after the appraisal", due: TODAY, made_by: "lead" }, "Their promise due today: synthetic: decide after…"],
  ["promise_theirs_due", { what: "talk to family", due: TODAY, made_by: "lead" }, "Their promise due today: talk to family"],
  ["promise_theirs_due", { what: "send the documents", due: "2026-12-11" }, "Their promise due 11 Dec: send the documents"],
  ["promise_theirs_due", { what: "decide" }, "Their promise due: decide"],
  ["promise_theirs_due", { due: "2026-12-04" }, "Their promise is overdue"],
  ["promise_theirs_due", { due: TODAY }, "Their promise is due today"],
  ["callback_asked", { on: TODAY }, "Asked to be called back today"],
  ["callback_asked", { on: "2026-12-08" }, "Asked to be called back yesterday"],
  ["callback_asked", { on: "2026-12-05" }, "Asked to be called back on 5 Dec"],
  ["callback_asked", {}, "Asked to be called back"],
  ["followup_date", { on: "2026-12-08" }, "Follow-up date in the CRM was 8 Dec"],
  ["followup_date", { on: TODAY }, "Follow-up date in the CRM is today"],
  ["followup_date", {}, "Follow-up date in the CRM reached"],
  ["recontact_date", { on: TODAY }, "Re-contact date reached today"],
  ["recontact_date", { on: "2026-12-08" }, "Re-contact date reached: 8 Dec"],
  ["recontact_date", {}, "Re-contact date reached"],
  ["ready_to_enrol", { on: "2026-12-04" }, "Ready to enrol in the CRM since 4 Dec"],
  ["ready_to_enrol", {}, "Ready to enrol in the CRM"],
  ["discount_asked", {}, "Asked for a discount on the last call"],
  ["new_lead", { on: "2026-12-08" }, "New lead since yesterday, not called yet"],
  ["new_lead", { on: "2026-12-07" }, "New lead since 7 Dec, not called yet"],
  ["new_lead", { on: TODAY }, "New lead today, not called yet"],
  ["new_lead", {}, "New lead, not called yet"],
  ["cold", { days: 4 }, "Interested, no connected call in 4 days", "int"],
  ["cold", { days: 6 }, "Follow up, no connected call in 6 days", "fu"],
  ["cold", { days: 3 }, "Discovery call done, no connected call in 3 days", "dcd"],
  ["cold", { days: 1 }, "No connected call in 1 day", "other"],
  ["cold", {}, "No connected call recently"],
  ["date_passed", { what: "appraisal", on: "2026-12-05" }, "The appraisal date they gave, 5 Dec, has passed"],
  ["date_passed", { on: "2026-12-05" }, "A date they mentioned, 5 Dec, has passed"],
  ["date_passed", {}, "A date they mentioned has passed"],
  ["waiting_due", { what: "offer letter", on: "2026-12-04" }, "Offer letter was due on 4 Dec"],
  ["waiting_due", { on: "2026-12-04" }, "What they waited for was due 4 Dec"],
  ["waiting_due", {}, "What they waited for is due"],
  ["batch_near", { what: "weekend batch", on: "2026-12-15" }, "Weekend batch they asked about starts 15 Dec"],
  ["batch_near", { on: "2026-12-15" }, "The batch they asked about starts 15 Dec"],
  ["batch_near", {}, "The batch they asked about starts soon"],
];

describe("reason sentences", () => {
  it.each(CASES)("%s %j", (code, facts, text, bucket) => {
    const out = reasonText(code, facts, TODAY, bucket);
    expect(out).toBe(text);
    expect(wordCount(out)).toBeLessThan(10);
  });

  it("covers every reason code", () => {
    const codes = new Set(CASES.map((c) => c[0]));
    const all: CallReasonCode[] = [
      "promise_mine_overdue",
      "promise_mine_today",
      "promise_theirs_due",
      "callback_asked",
      "followup_date",
      "recontact_date",
      "ready_to_enrol",
      "discount_asked",
      "new_lead",
      "cold",
      "date_passed",
      "waiting_due",
      "batch_near",
    ];
    expect([...codes].sort()).toEqual([...all].sort());
  });

  it("never shows a code it does not know", () => {
    expect(reasonText("something_new", {}, TODAY, null, "signal")).toBe("A buying signal on the last call");
    expect(reasonText("something_new", null, TODAY)).toBe("On today's list");
  });

  it("cuts a long promise at a word, under ten words and 50 characters in all, with an ellipsis", () => {
    const long = "Send the complete fee breakup with the monthly plan and the scholarship terms by email";
    for (const code of ["promise_mine_overdue", "promise_mine_today", "promise_theirs_due"] as const) {
      const out = reasonText(code, { what: long, due: "2026-12-07" }, TODAY);
      expect(wordCount(out), out).toBeLessThanOrEqual(MAX_REASON_WORDS);
      expect(out, out).toContain("…");
      expect(out).not.toMatch(/\s…/);
    }
    expect(reasonText("promise_mine_overdue", { what: long }, TODAY)).toBe("Your promise overdue: send the complete fee…");
  });

  it("cuts a promise of long words at 40 characters", () => {
    const what = "Reconfirmation-of-installment-eligibility documentation";
    const out = reasonText("promise_mine_overdue", { what }, TODAY);
    expect(out.length).toBeLessThanOrEqual(MAX_REASON_CHARS);
    const cut = out.slice("Your promise overdue: ".length);
    expect(cut.length).toBeLessThanOrEqual(WHAT_CHARS + 1);
    expect(cut.endsWith("…")).toBe(true);
  });

  it("keeps a leading acronym or 'I' as written", () => {
    expect(reasonText("promise_mine_today", { what: "EMI options" }, TODAY)).toBe("Your promise due today: EMI options");
  });

  it("names the groups in the list's order", () => {
    expect(GROUP_ORDER.map((g) => GROUP_LABEL[g])).toEqual(["Promises", "Asked to be called", "Buying signals", "New leads", "Going cold"]);
  });
});

describe("the longest reason of every code", () => {
  it("stays within the limits", () => {
    const table = Object.fromEntries(ALL_CODES.map((c) => [c, longestReason(c).text.length]));
    // the true maximum length per code (characters, ellipsis included)
    expect(table).toEqual({
      promise_mine_overdue: 50,
      promise_mine_today: 50,
      promise_theirs_due: 50,
      callback_asked: 34,
      followup_date: 37,
      recontact_date: 32,
      ready_to_enrol: 39,
      discount_asked: 37,
      new_lead: 40,
      cold: 49,
      date_passed: 50,
      waiting_due: 50,
      batch_near: 50,
    });
    for (const code of ALL_CODES) {
      const { text } = longestReason(code);
      expect(text.length, `${code}: ${text}`).toBeLessThanOrEqual(MAX_REASON_CHARS);
      expect(wordCount(text), `${code}: ${text}`).toBeLessThanOrEqual(MAX_REASON_WORDS);
    }
  });
});

describe("cutAtWord", () => {
  it("leaves short text alone and trims spaces", () => {
    expect(cutAtWord("  share   batch dates ", 40)).toBe("share batch dates");
  });
  it("cuts at a word and drops trailing punctuation before the ellipsis", () => {
    expect(cutAtWord("one two, three four", 9)).toBe("one two…");
  });
  it("respects a word budget", () => {
    expect(cutAtWord("one two three four", 40, 2)).toBe("one two…");
  });
  it("cuts inside a single word that is too long", () => {
    expect(cutAtWord("abcdefghijkl", 5)).toBe("abcd…");
  });
});
