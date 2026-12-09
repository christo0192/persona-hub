import { describe, expect, it } from "vitest";
import { unavailableWords } from "../../../api/chat";
import { AppError, messageFor } from "../../../api/errors";
import type { ChatAnswer, ChatStatus, ChatTurn, OpenLead } from "../../../api/types";
import {
  askErrorWords,
  basisWords,
  caveatWords,
  citationHref,
  composerBlock,
  copyText,
  elapsedWords,
  emptyThreadWords,
  hasPersona,
  isAsleepReason,
  lunaStateFor,
  mergeDetail,
  mergeThread,
  readingWords,
  stepOf,
  stepsSoFar,
  stepWords,
  SUGGESTED,
  suggestedQuestions,
  textBlocks,
  transcriptStepWords,
} from "./logic";

const STATUS: ChatStatus = {
  available: true,
  reason: null,
  until: null,
  opens_at: null,
  user_left_today: 18,
  user_day_max: 20,
  typical_wait_s: null,
  pending_lead_id: null,
};

type LeadBits = Pick<OpenLead, "lead" | "state" | "persona">;
function bits(over: { enrolled?: boolean; reason?: OpenLead["state"]["todo_reason"]; code?: string | null; suggested?: string | null } = {}): LeadBits {
  return {
    lead: { enrolled: over.enrolled ?? false } as OpenLead["lead"],
    state: { todo_state: "open", todo_reason: over.reason ?? null, promise_due: null } as unknown as OpenLead["state"],
    persona:
      over.code === null
        ? null
        : ({ persona_code: over.code ?? "P03", persona_suggested: over.suggested ?? null } as OpenLead["persona"]),
  };
}

function turn(id: number, over: Partial<ChatTurn> = {}): ChatTurn {
  return {
    request_id: id,
    asked_at: "2026-12-09T04:40:12+00:00",
    question: `Question ${id}`,
    state: "done",
    progress: "finished",
    progress_at: "2026-12-09T04:40:40+00:00",
    progress_detail: {},
    answer: null,
    fail_reason: null,
    finished_at: "2026-12-09T04:40:40+00:00",
    waited_s: 28,
    ...over,
  };
}

describe("suggested questions", () => {
  it("lists all five for an open lead with a persona, situation first", () => {
    expect(suggestedQuestions(bits())).toEqual([
      SUGGESTED.situation,
      SUGGESTED.promises,
      SUGGESTED.holding,
      SUGGESTED.opener,
      SUGGESTED.worked,
    ]);
  });

  it("puts the promise question first when a promise is overdue or due today", () => {
    expect(suggestedQuestions(bits({ reason: "overdue_promise" }))[0]).toBe(SUGGESTED.promises);
    expect(suggestedQuestions(bits({ reason: "promise_due_today" }))[0]).toBe(SUGGESTED.promises);
  });

  it("hides the holding-back question for an enrolled lead and what worked without a persona", () => {
    const q = suggestedQuestions(bits({ enrolled: true, code: null }));
    expect(q).not.toContain(SUGGESTED.holding);
    expect(q).not.toContain(SUGGESTED.worked);
    expect(q).toHaveLength(3);
  });

  it("counts a provisional lead with a suggested persona as having one, a group code as not", () => {
    expect(hasPersona(bits({ code: "PROV", suggested: "P05" }))).toBe(true);
    expect(hasPersona(bits({ code: "PROV" }))).toBe(false);
    expect(hasPersona(bits({ code: "NCP" }))).toBe(false);
  });
});

describe("thinking steps", () => {
  it("has words for every step, with the position while queued", () => {
    expect(stepWords("queued", null, 0)).toBe("Waiting to start");
    expect(stepWords("queued", null, 1)).toBe("Waiting to start: 1 question ahead of yours");
    expect(stepWords("queued", null, 2)).toBe("Waiting to start: 2 questions ahead of yours");
    expect(stepWords("asking")).toBe("Writing the answer");
    expect(stepWords("checking")).toBe("Checking the answer against the record");
  });

  it("reads the record with the real counts when given", () => {
    expect(readingWords({})).toBe("Reading this lead's record");
    expect(readingWords({ calls: 6, items: 14, promises: 1 })).toBe("Reading this lead's record: 6 calls, 14 points, 1 promise");
    expect(readingWords({ calls: 1, group_leads: 46 })).toBe(
      "Reading this lead's record: 1 call, and figures from 46 enrolled leads like this one",
    );
    expect(readingWords({ group_leads: null })).toBe("Reading this lead's record");
  });

  it("lists the steps so far and marks the current one", () => {
    const s = stepsSoFar("asking", { calls: 3 }, 0);
    expect(s.map((x) => x.step)).toEqual(["queued", "reading", "asking"]);
    expect(s.map((x) => x.current)).toEqual([false, false, true]);
    expect(s[0]?.words).toBe("Started");
    expect(s[1]?.words).toBe("Reading this lead's record: 3 calls");
    expect(stepOf("finished")).toBe("queued");
    expect(stepOf("checking")).toBe("checking");
  });

  it("shows fetching and reading the call transcripts as Luna's reading step", () => {
    expect(stepOf("fetching")).toBe("reading");
    expect(stepOf("transcripts")).toBe("reading");
    expect(stepOf("reading")).toBe("reading");
    expect(stepOf("queued")).toBe("queued");
    expect(stepOf(null)).toBe("queued");
    // a step a newer worker sends that this app does not know
    expect(stepOf("thinking_harder" as ChatTurn["progress"])).toBe("reading");
  });

  it("has words for fetching, waiting for another fetch, and reading the transcripts", () => {
    expect(stepWords("reading", { tx_missing: 3 })).toBe(
      "Fetching the call transcripts: 3 calls. The first question on a lead takes about a minute longer",
    );
    expect(stepWords("reading", { tx_missing: 1 })).toMatch(/^Fetching the call transcripts: 1 call\./);
    expect(stepWords("reading", { tx_missing: 3, waiting: true })).toBe("Another question is fetching this lead's transcripts");
    expect(stepWords("reading", { tx_calls: 5, tx_total: 6 })).toBe("Reading the call transcripts: 5 of 6 calls");
    expect(stepWords("reading", { tx_calls: 1 })).toBe("Reading the call transcripts: 1 call");
    expect(transcriptStepWords({ tx_calls: 2, tx_total: 1 })).toBe("Reading the call transcripts: 2 calls");
    // the details of earlier polls are merged: the latest step's words win
    const merged = mergeDetail(mergeDetail({ calls: 6, items: 14 }, { tx_missing: 3, waiting: true }), { tx_calls: 5, tx_total: 6 });
    expect(stepWords("reading", merged)).toBe("Reading the call transcripts: 5 of 6 calls");
    // without transcript details the record's words stay
    expect(stepWords("reading", { calls: 6 })).toBe("Reading this lead's record: 6 calls");
    expect(transcriptStepWords({ tx_missing: -1 })).toBeNull();
    expect(transcriptStepWords(null)).toBeNull();
    const steps = stepsSoFar(stepOf("fetching"), { tx_missing: 2 }, null);
    expect(steps.map((x) => [x.step, x.current])).toEqual([["queued", false], ["reading", true]]);
    expect(steps[1]?.words).toMatch(/^Fetching the call transcripts: 2 calls/);
  });

  it("keeps counts a later step left out", () => {
    expect(mergeDetail({ calls: 6, items: 2 }, { items: 3, group_leads: null })).toEqual({ calls: 6, items: 3 });
    expect(mergeDetail({ calls: 6 }, null)).toEqual({ calls: 6 });
  });

  it("writes the timer as minutes and seconds", () => {
    expect(elapsedWords(0)).toBe("0:00");
    expect(elapsedWords(7_400)).toBe("0:07");
    expect(elapsedWords(85_000)).toBe("1:25");
    expect(elapsedWords(-5)).toBe("0:00");
  });
});

describe("answer text", () => {
  it("makes paragraphs and bullet lists from plain text", () => {
    expect(textBlocks("First line.\n\n- one\n- two\nAfter.\r\n* three")).toEqual([
      { kind: "p", text: "First line." },
      { kind: "ul", items: ["one", "two"] },
      { kind: "p", text: "After." },
      { kind: "ul", items: ["three"] },
    ]);
    expect(textBlocks(null)).toEqual([]);
  });

  it("keeps markup and links as plain words", () => {
    expect(textBlocks("<b>bold</b> [site](https://example.test)")).toEqual([
      { kind: "p", text: "<b>bold</b> [site](https://example.test)" },
    ]);
  });

  it("words the basis as other leads in aggregate", () => {
    expect(basisWords({ kind: "persona_experience", persona_code: "P03", experience_band: "3-5 years", role_domain: null, leads: 46 })).toBe(
      "46 enrolled leads: same persona and experience",
    );
    expect(basisWords({ kind: "persona", persona_code: "P03", best_fit: true, experience_band: null, role_domain: null, leads: 31 })).toBe(
      "31 enrolled leads: same persona (best-fit persona)",
    );
    expect(basisWords({ kind: "experience_role", persona_code: null, experience_band: null, role_domain: null, leads: 1 })).toBe(
      "1 enrolled lead: same experience and role",
    );
    expect(basisWords(null)).toBeNull();
    expect(basisWords({ kind: "persona", persona_code: null, experience_band: null, role_domain: null, leads: 0 })).toBeNull();
  });

  it("says when coverage is partial or confidence low", () => {
    expect(caveatWords({ coverage: "full", confidence: "high" })).toBeNull();
    expect(caveatWords({ coverage: "full", confidence: "medium" })).toBeNull();
    expect(caveatWords({ coverage: "partial", confidence: "low" })).toBe(
      "Part of this lead's record was not available for this answer. Luna is not sure about this answer.",
    );
  });

  it("copies the answer and its next steps", () => {
    const a = { text: " Send the plan. ", next_steps: ["Call on Monday", " "] } as ChatAnswer;
    expect(copyText(a)).toBe("Send the plan.\n\nNext steps:\n- Call on Monday");
    expect(copyText({ text: "Only text", next_steps: [] } as unknown as ChatAnswer)).toBe("Only text");
  });
});

describe("citation links", () => {
  it("keeps a link only for a plain call id", () => {
    expect(citationHref("C-SYN_12", "/calls/C-SYN_12")).toBe("/calls/C-SYN_12");
    expect(citationHref("00T0000000000AB", "/calls/00T0000000000AB")).toBe("/calls/00T0000000000AB");
    for (const bad of ["..", ".", "a/b", "a b", "a?b=1", "%2e%2e", "", "x".repeat(65)]) {
      expect(citationHref(bad, `/calls/${encodeURIComponent(bad)}`), bad).toBeNull();
    }
    expect(citationHref(null, "/calls/x")).toBeNull();
    expect(citationHref("C-1", null)).toBeNull();
  });
});

describe("the thread", () => {
  it("merges pages oldest first, once per request, with the followed turn", () => {
    const first = [turn(30), turn(29)];
    const earlier = [[turn(28), turn(27)], [turn(26)]];
    const live = turn(31, { state: "running", progress: "asking" });
    expect(mergeThread(first, earlier, live).map((t) => t.request_id)).toEqual([26, 27, 28, 29, 30, 31]);
    expect(mergeThread([turn(5), turn(5)], [[turn(5)]], null)).toHaveLength(1);
  });

  it("prefers the server's finished copy over a stale open one", () => {
    const server = [turn(9, { state: "done" })];
    expect(mergeThread(server, [], turn(9, { state: "running" }))[0]?.state).toBe("done");
    expect(mergeThread([turn(9, { state: "running" })], [], turn(9, { state: "failed" }))[0]?.state).toBe("failed");
  });
});

describe("the empty thread", () => {
  it("says the answers use the calls too when transcripts are on", () => {
    expect(emptyThreadWords({ transcripts: true })).toBe(
      "Luna only knows this lead. Answers use this lead's calls, call notes and record.",
    );
    expect(emptyThreadWords({ transcripts: false })).toBe("Luna only knows this lead. Answers use only this lead's calls and record.");
    expect(emptyThreadWords(STATUS)).toBe("Luna only knows this lead. Answers use only this lead's calls and record.");
    expect(emptyThreadWords(null)).toBe("Luna only knows this lead. Answers use only this lead's calls and record.");
  });
});

describe("availability and Luna", () => {
  it("blocks the composer with the reason's words, not for the caller's own question here", () => {
    expect(composerBlock(STATUS, "L-1", false)).toBeNull();
    const busy = { ...STATUS, available: false, reason: "busy" as const };
    expect(composerBlock(busy, "L-1", false)).toBe(unavailableWords("busy", busy, "L-1"));
    expect(composerBlock({ ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: "L-1" }, "L-1", false)).toBeNull();
    const other = { ...STATUS, available: false, reason: "one_at_a_time" as const, pending_lead_id: "L-2" };
    expect(composerBlock(other, "L-1", false)).toBe(unavailableWords("one_at_a_time", other, "L-1"));
    expect(composerBlock(STATUS, "L-1", true)).toBe(unavailableWords("maintenance"));
    expect(composerBlock({ ...STATUS, available: false }, "L-1", false)).toMatch(/not available/);
  });

  it("sleeps for hours, closing and a worker that is down only", () => {
    expect(["hours", "closing", "worker_down"].every(isAsleepReason)).toBe(true);
    expect(isAsleepReason("busy")).toBe(false);
    expect(isAsleepReason(null)).toBe(false);
  });

  it("picks Luna's state: thinking, then an arrival, then asleep, then listening", () => {
    const off = { ...STATUS, available: false, reason: "hours" as const };
    expect(lunaStateFor({ status: off, thinking: "reading", arrived: null, typing: false })).toBe("thinking");
    expect(lunaStateFor({ status: STATUS, thinking: null, arrived: "done", typing: true })).toBe("done");
    expect(lunaStateFor({ status: STATUS, thinking: null, arrived: "error", typing: false })).toBe("error");
    expect(lunaStateFor({ status: off, thinking: null, arrived: null, typing: true })).toBe("asleep");
    expect(lunaStateFor({ status: { ...STATUS, available: false, reason: "busy" }, thinking: null, arrived: null, typing: false })).toBe("idle");
    expect(lunaStateFor({ status: STATUS, thinking: null, arrived: null, typing: true })).toBe("listening");
  });

  it("words an ask that failed before the queue", () => {
    expect(askErrorWords(new AppError("rate_limited"))).toBe(unavailableWords("rate_limited"));
    expect(askErrorWords(new AppError("invalid_input"))).toMatch(/2 to 500 characters/);
    expect(askErrorWords(new AppError("maintenance"))).toBe(unavailableWords("maintenance"));
    expect(askErrorWords(new AppError("network"))).toBe(messageFor("network"));
  });
});
