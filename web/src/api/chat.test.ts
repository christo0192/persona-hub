import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  chatKeys,
  chatWhen,
  citationLabel,
  elapsedSince,
  FAIL_REASONS,
  failWords,
  FINAL_STATES,
  isChatHidden,
  isOwnPending,
  mergeTurns,
  refusedAskWords,
  newClientKey,
  POLL_GIVE_UP_SLOW_MS,
  pollDelayMs,
  pollPlan,
  TRANSCRIPT_MISSING_WORDS,
  TRANSCRIPT_REASON_WORDS,
  transcriptUseWords,
  unavailableWords,
  useChatAsk,
  useChatClear,
  useChatOpen,
  useChatPoll,
  type ChatUnavailable,
} from "./chat";
import { setApiClient, type ApiClient } from "./client";
import { AppError, type AppErrorKind } from "./errors";
import type {
  ChatAnswer,
  ChatAskResult,
  ChatCitation,
  ChatOpen,
  ChatPollResult,
  ChatReason,
  ChatState,
  ChatStatus,
  ChatTranscriptMissingKey,
  ChatTranscriptReason,
  ChatTranscriptUse,
  ChatTurn,
} from "./types";

// ---------------------------------------------------------------------------
// Fixtures: the JSON shapes the database returns (invented values)
// ---------------------------------------------------------------------------

const STATUS: ChatStatus = {
  available: true,
  reason: null,
  until: null,
  opens_at: null,
  user_left_today: 18,
  user_day_max: 20,
  typical_wait_s: 31,
  pending_lead_id: null,
};

const ANSWER: ChatAnswer = {
  text: "On call 3 you promised to send the fee plan by Thursday. It is open and due today.",
  not_in_record: false,
  citations: [
    {
      ref: "P2",
      kind: "promise",
      label: "Promise: send the fee plan",
      call_id: "00T0000000000AB",
      call_no: 3,
      call_started_at: "2026-12-02T04:32:00+00:00",
      why: "the promise and its due date",
    },
    {
      ref: "C3",
      kind: "call",
      label: "Call 3, 2 Dec",
      call_id: "00T0000000000AB",
      call_no: 3,
      call_started_at: "2026-12-02T04:32:00+00:00",
      why: "where it was made",
    },
  ],
  what_worked: {
    text: "Among 46 enrolled leads with this persona, the fee concern came up for about half.",
    basis: { kind: "persona_experience", persona_code: "P03", experience_band: "3-5 years", role_domain: null, leads: 46 },
    refs: ["W2", "B1"],
    playbook_snippet_ids: [12],
  },
  next_steps: ["Send the fee plan today and say so on the next call."],
  coverage: "full",
  confidence: "high",
  model: "test-model",
  prompt_version: "chat-v1",
  written_at: "2026-12-09T04:40:40+00:00",
};

function turn(over: Partial<ChatTurn> = {}): ChatTurn {
  return {
    request_id: 812,
    asked_at: "2026-12-09T04:40:12+00:00",
    question: "What did we promise?",
    state: "done",
    progress: "finished",
    progress_at: "2026-12-09T04:40:40+00:00",
    progress_detail: {},
    answer: ANSWER,
    fail_reason: null,
    finished_at: "2026-12-09T04:40:40+00:00",
    waited_s: 28,
    ...over,
  };
}

const OPEN: ChatOpen = { status: STATUS, keep_days: 90, turns: [turn()], more: false, pending: null };

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------

describe("pollDelayMs", () => {
  it("polls every 2 s to 20 s, every 3 s to 60 s, every 5 s to 180 s, then stops", () => {
    expect(pollDelayMs(0)).toBe(2000);
    expect(pollDelayMs(-50)).toBe(2000);
    expect(pollDelayMs(19_999)).toBe(2000);
    expect(pollDelayMs(20_000)).toBe(3000);
    expect(pollDelayMs(59_999)).toBe(3000);
    expect(pollDelayMs(60_000)).toBe(5000);
    expect(pollDelayMs(179_999)).toBe(5000);
    expect(pollDelayMs(180_000)).toBeNull();
    expect(pollDelayMs(10 * 60_000)).toBeNull();
  });

  it("gives up at 240 s instead of 180 s once the turn has shown the fetching step", () => {
    expect(POLL_GIVE_UP_SLOW_MS).toBe(240_000);
    expect(pollDelayMs(180_000, { slow: true })).toBe(5000);
    expect(pollDelayMs(239_999, { slow: true })).toBe(5000);
    expect(pollDelayMs(240_000, { slow: true })).toBeNull();
    expect(pollDelayMs(10_000, { slow: true })).toBe(2000);
    expect(pollDelayMs(180_000, { slow: false })).toBeNull();
  });

  it("asks about 12 to 18 times for a 30 to 45 second wait, and about 60 times before giving up", () => {
    const pollsUntil = (ms: number) => {
      let t = 0;
      let n = 0;
      for (let d = pollDelayMs(t); d !== null && t + d <= ms; d = pollDelayMs(t)) {
        t += d;
        n += 1;
      }
      return n;
    };
    expect(pollsUntil(30_000)).toBeGreaterThanOrEqual(12);
    expect(pollsUntil(45_000)).toBeLessThanOrEqual(18);
    expect(pollsUntil(10 * 60_000)).toBeLessThanOrEqual(60);
  });
});

describe("pollPlan", () => {
  const base = { state: "running" as ChatState, errorKind: null, elapsedMs: 5000, hidden: false };

  it.each(FINAL_STATES)("stops at once on the final state %s", (state) => {
    expect(pollPlan({ ...base, state })).toEqual({ action: "stop", why: "final" });
    expect(pollPlan({ ...base, state, hidden: true, elapsedMs: 999_999 })).toEqual({ action: "stop", why: "final" });
  });

  it("keeps polling while queued or running", () => {
    expect(pollPlan({ ...base, state: "queued" })).toEqual({ action: "wait", ms: 2000 });
    expect(pollPlan({ ...base, state: "running", elapsedMs: 70_000 })).toEqual({ action: "wait", ms: 5000 });
  });

  it("stops on not_found (scope lost) and on not_authorised", () => {
    expect(pollPlan({ ...base, errorKind: "not_found" })).toEqual({ action: "stop", why: "not_found" });
    expect(pollPlan({ ...base, errorKind: "not_authorised" })).toEqual({ action: "stop", why: "not_authorised" });
    expect(pollPlan({ ...base, errorKind: "session_expired" })).toEqual({ action: "stop", why: "not_authorised" });
  });

  it("waits 30 s after rate_limited and keeps the schedule after a network error", () => {
    expect(pollPlan({ ...base, errorKind: "rate_limited" })).toEqual({ action: "wait", ms: 30_000 });
    expect(pollPlan({ ...base, errorKind: "network" as AppErrorKind })).toEqual({ action: "wait", ms: 2000 });
  });

  it("pauses while the tab is hidden and gives up after 180 s", () => {
    expect(pollPlan({ ...base, hidden: true })).toEqual({ action: "pause" });
    expect(pollPlan({ ...base, elapsedMs: 180_000 })).toEqual({ action: "stop", why: "too_slow" });
  });

  it("gives up after 240 s when the turn has shown the fetching step", () => {
    expect(pollPlan({ ...base, elapsedMs: 180_000, slow: true })).toEqual({ action: "wait", ms: 5000 });
    expect(pollPlan({ ...base, elapsedMs: 240_000, slow: true })).toEqual({ action: "stop", why: "too_slow" });
    expect(pollPlan({ ...base, elapsedMs: 200_000, slow: false })).toEqual({ action: "stop", why: "too_slow" });
  });

  it("a pending turn from chat_open resumes from its asked_at", () => {
    const now = Date.parse("2026-12-09T04:41:22+00:00");
    const elapsed = elapsedSince("2026-12-09T04:40:12+00:00", now);
    expect(elapsed).toBe(70_000);
    expect(pollPlan({ ...base, elapsedMs: elapsed })).toEqual({ action: "wait", ms: 5000 });
    expect(elapsedSince("not a time", now)).toBe(0);
    expect(elapsedSince("2026-12-09T05:00:00+00:00", now)).toBe(0);
  });
});

const ALL_REASONS: ChatReason[] = [
  "role", "off", "hours", "closing", "worker_down", "floor", "paused", "unread", "day_cap", "user_day_cap",
  "one_at_a_time", "busy",
];

describe("unavailableWords", () => {
  const status = { until: "2026-12-16T04:00:00+00:00", opens_at: "2026-12-16T02:30:00+00:00", user_day_max: 20 };

  it("has words for every reason and code except the hidden ones", () => {
    const codes: ChatUnavailable[] = [...ALL_REASONS, "maintenance", "rate_limited"];
    for (const code of codes) {
      const words = unavailableWords(code, status);
      if (code === "role" || code === "off") expect(words).toBeNull();
      else expect(words, code).toMatch(/\S.*\.$/);
    }
  });

  it("writes times as 'Tue 16 Dec, 09:30' in IST", () => {
    expect(chatWhen("2026-12-16T04:00:00+00:00")).toBe("Wed 16 Dec, 09:30");
    expect(unavailableWords("hours", status)).toBe("Chat is closed outside working hours. It opens again at Wed 16 Dec, 08:00.");
    expect(unavailableWords("floor", status)).toBe("This week's AI allowance is used up. Chat is back at Wed 16 Dec, 09:30.");
    expect(unavailableWords("user_day_cap", { user_day_max: 25 })).toBe(
      "You have used your 25 questions for today. They reset at midnight.",
    );
    expect(unavailableWords("rate_limited")).toBe(
      "You have asked a lot of questions in the last hour. Try again in a few minutes.",
    );
  });

  it("tells an open question on this lead from one on another lead", () => {
    expect(unavailableWords("one_at_a_time", { pending_lead_id: "L-1" }, "L-1")).toBe(
      "Your question is still being answered.",
    );
    expect(unavailableWords("one_at_a_time", { pending_lead_id: "L-2" }, "L-1")).toMatch(/another lead/);
    expect(isOwnPending({ ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: "L-1" }, "L-1")).toBe(true);
    expect(isOwnPending({ ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: "L-2" }, "L-1")).toBe(false);
  });

  it("hides chat for role and off only", () => {
    for (const reason of ALL_REASONS) {
      expect(isChatHidden({ ...STATUS, available: false, reason })).toBe(reason === "role" || reason === "off");
    }
    expect(isChatHidden(STATUS)).toBe(false);
    expect(isChatHidden(undefined)).toBe(false);
  });
});

describe("no fixed working hours or rate in the words", () => {
  it("takes times from the status and names no hour or hourly limit of its own", () => {
    const status = { until: "2026-12-16T04:00:00+00:00", opens_at: "2026-12-16T03:30:00+00:00", user_day_max: 20 };
    const codes: ChatUnavailable[] = [...ALL_REASONS, "maintenance", "rate_limited"];
    for (const code of codes) {
      const words = unavailableWords(code, status) ?? "";
      expect(words, code).not.toMatch(/08:00|22:00|10 questions/);
    }
    expect(unavailableWords("hours", status)).toContain("Wed 16 Dec, 09:00");
    expect(unavailableWords("closing", status)).toContain("Wed 16 Dec, 09:00");
  });
});

describe("failWords", () => {
  it("words a refused ask from its status", () => {
    const refused = { ...STATUS, available: false, reason: "busy" as ChatReason };
    expect(failWords(null, refused)).toBe("Many questions are waiting. Try again in a minute.");
    expect(failWords(undefined, { ...refused, reason: "user_day_cap", user_day_max: 20 })).toBe(
      "You have used your 20 questions for today. They reset at midnight.",
    );
    expect(failWords(null, { ...refused, reason: "role" })).toBe("Chat is not available to you.");
    expect(failWords(null, { ...refused, reason: "one_at_a_time", pending_lead_id: "L-1" }, "L-1")).toBe(
      "Your question is still being answered.",
    );
    const result: ChatAskResult = { request_id: null, state: "refused", position: null, status: refused };
    expect(refusedAskWords(result)).toBe("Many questions are waiting. Try again in a minute.");
    expect(refusedAskWords({ state: "queued", status: STATUS })).toBeNull();
    // a fail reason still wins over the status
    expect(failWords("timeout", refused)).toBe("The AI took too long.");
  });

  it("has its own words for every known fail reason", () => {
    for (const reason of FAIL_REASONS) {
      expect(failWords(reason, { until: "2026-12-16T04:00:00+00:00" }), reason).not.toBe("Something went wrong.");
    }
    expect(failWords("timeout")).toBe("The AI took too long.");
    expect(failWords("ungrounded_fact")).toBe("The answer did not pass our checks.");
    expect(failWords("masking_refused")).toMatch(/Leave out names and numbers/);
    expect(failWords("expired")).toBe("Chat restarted before answering.");
    expect(failWords("ungrounded_quote")).toBe("Luna quoted something it could not find in the calls.");
    expect(failWords("floor", { until: "2026-12-16T04:00:00+00:00" })).toMatch(/Wed 16 Dec, 09:30/);
  });

  it("falls back for anything else", () => {
    expect(failWords("model_failed")).toBe("Something went wrong.");
    expect(failWords(null)).toBe("Something went wrong.");
    expect(failWords("brand_new_code")).toBe("Something went wrong.");
  });
});

describe("citationLabel", () => {
  const c = (over: Partial<ChatCitation>): ChatCitation => ({
    ref: "F",
    kind: "facts",
    label: null,
    call_id: null,
    call_no: null,
    call_started_at: null,
    why: null,
    ...over,
  });

  it("uses the label the worker resolved, and links a citation that rests on a call", () => {
    expect(citationLabel(ANSWER.citations[1] as ChatCitation)).toEqual({ text: "Call 3, 2 Dec", href: "/calls/00T0000000000AB" });
    expect(citationLabel(ANSWER.citations[0] as ChatCitation).href).toBe("/calls/00T0000000000AB");
  });

  it("has words for every kind when no label came", () => {
    const at = "2026-12-02T04:32:00+00:00";
    expect(citationLabel(c({ kind: "facts" }))).toEqual({ text: "Lead facts", href: null });
    expect(citationLabel(c({ kind: "story" })).text).toBe("Story so far");
    expect(citationLabel(c({ kind: "call", call_id: "C 1/2", call_no: 3, call_started_at: at }))).toEqual({
      text: "Call 3, 2 Dec",
      href: "/calls/C%201%2F2",
    });
    expect(citationLabel(c({ kind: "earlier_call", call_id: "C-9", call_started_at: "2026-07-12T05:00:00+00:00" })).text).toBe(
      "Earlier call, 12 Jul",
    );
    expect(citationLabel(c({ kind: "item", call_no: 3 })).text).toBe("Said on call 3");
    expect(citationLabel(c({ kind: "exchange" })).text).toBe("Objection on an earlier call");
    expect(citationLabel(c({ kind: "promise" })).text).toBe("Promise");
    expect(citationLabel(c({ kind: "not_enrolled" })).text).toBe("AI assessment: what is holding them back");
    expect(citationLabel(c({ kind: "skill_gap" })).text).toBe("Skill gap"); // what the worker writes
    expect(citationLabel(c({ kind: "gap" })).text).toBe("Skill gap");
    expect(citationLabel(c({ kind: "activity" })).text).toBe("Calls dialled and activity");
    expect(citationLabel(c({ kind: "something_new" })).text).toBe("From the record");
    expect(citationLabel(c({ kind: "facts", label: "  " })).text).toBe("Lead facts");
  });

  it("words a transcript passage by its call, date and minute, and links its call", () => {
    const at = "2026-12-02T04:32:00+00:00";
    const t = (over: Partial<ChatCitation>) => c({ ref: "T3.5", kind: "transcript", ...over });
    expect(citationLabel(t({ label: "Call 3, 2 Dec, at minute 14", call_id: "C-3", call_no: 3, minute: 14 }))).toEqual({
      text: "Call 3, 2 Dec, at minute 14",
      href: "/calls/C-3",
    });
    expect(citationLabel(t({ call_id: "C-3", call_no: 3, call_started_at: at, minute: 14 }))).toEqual({
      text: "Call 3, 2 Dec, at minute 14",
      href: "/calls/C-3",
    });
    expect(citationLabel(t({ call_no: 3, call_started_at: at, minute: 0 })).text).toBe("Call 3, 2 Dec, at minute 0");
    expect(citationLabel(t({ call_no: 3, call_started_at: at })).text).toBe("Call 3, 2 Dec");
    expect(citationLabel(t({ call_no: 3, call_started_at: at, minute: -1 })).text).toBe("Call 3, 2 Dec");
    expect(citationLabel(t({ call_started_at: at, minute: 6.7 })).text).toBe("Call on 2 Dec, at minute 6");
    expect(citationLabel(t({ minute: null })).text).toBe("Call transcript");
    expect(citationLabel(t({ minute: 3 })).text).toBe("Call transcript, at minute 3");
  });
});

describe("transcriptUseWords", () => {
  const use = (over: Partial<ChatTranscriptUse> = {}): ChatTranscriptUse => ({
    used: true,
    calls: 6,
    calls_stored: 5,
    calls_used: 3,
    passages: 7,
    missing: {},
    reason: null,
    ...over,
  });
  const REASONS: ChatTranscriptReason[] = ["off", "budget", "source", "db_full", "user_cap", "busy", "none_stored"];
  const MISSING: ChatTranscriptMissingKey[] = ["not_loaded", "not_found", "masking", "over_cap", "no_transcript"];

  it("says how many calls an answer used", () => {
    expect(transcriptUseWords(use())).toEqual({ line: "Used the call transcripts (3 of 6 calls).", missing: null });
    expect(transcriptUseWords(use({ calls: 1, calls_used: 1 }))?.line).toBe("Used the call transcripts (1 of 1 call).");
    expect(transcriptUseWords(use({ calls: 0, calls_used: 0 }))?.line).toBe("Used the call transcripts.");
  });

  it("has words for every reason an answer did not use them", () => {
    for (const reason of REASONS) {
      const words = transcriptUseWords(use({ used: false, reason }))?.line;
      expect(words, reason).toBe(`Answered from the call notes only: ${TRANSCRIPT_REASON_WORDS[reason]}.`);
      expect(TRANSCRIPT_REASON_WORDS[reason].length, reason).toBeGreaterThan(10);
    }
    expect(transcriptUseWords(use({ used: false, reason: "budget" }))?.line).toBe(
      "Answered from the call notes only: today's allowance for fetching transcripts is used up; they are fetched again tomorrow.",
    );
    expect(transcriptUseWords(use({ used: false, reason: "brand_new" }))?.line).toBe(
      "Answered from the call notes only: the call transcripts could not be used.",
    );
    expect(transcriptUseWords(use({ used: false, reason: null }))?.line).toBe(
      "Answered from the call notes only: the call transcripts were not used.",
    );
  });

  it("has words for every kind of call left out, one and many", () => {
    for (const key of MISSING) {
      expect(TRANSCRIPT_MISSING_WORDS[key](1), key).toMatch(/^1 call/);
      expect(TRANSCRIPT_MISSING_WORDS[key](2), key).toMatch(/^2 calls/);
      expect(transcriptUseWords(use({ missing: { [key]: 1 } }))?.missing, key).toBe(TRANSCRIPT_MISSING_WORDS[key](1));
    }
    expect(transcriptUseWords(use({ missing: { not_loaded: 1 } }))?.missing).toBe("1 call is not loaded yet.");
    expect(transcriptUseWords(use({ missing: { masking: 1 } }))?.missing).toBe(
      "1 call could not be cleaned of personal details and was left out.",
    );
    expect(transcriptUseWords(use({ missing: { no_transcript: 2, not_loaded: 1, masking: 0 } }))?.missing).toBe(
      "1 call is not loaded yet. 2 calls have no transcript.",
    );
    expect(transcriptUseWords(use({ missing: { something_new: 2 } }))?.missing).toBe("2 other calls were left out.");
  });

  it("says nothing for an answer written before transcripts existed", () => {
    expect(transcriptUseWords(undefined)).toBeNull();
    expect(transcriptUseWords(null)).toBeNull();
    expect(transcriptUseWords(ANSWER.transcripts)).toBeNull();
  });
});

describe("newClientKey", () => {
  const V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

  it("makes a new version 4 uuid every time", () => {
    const keys = new Set(Array.from({ length: 50 }, () => newClientKey()));
    expect(keys.size).toBe(50);
    for (const k of keys) expect(k).toMatch(V4);
  });

  it("works without crypto.randomUUID", () => {
    const original = globalThis.crypto.randomUUID;
    Object.defineProperty(globalThis.crypto, "randomUUID", { value: undefined, configurable: true });
    try {
      expect(newClientKey()).toMatch(V4);
    } finally {
      Object.defineProperty(globalThis.crypto, "randomUUID", { value: original, configurable: true });
    }
  });
});

describe("types match the documented JSON", () => {
  it("parses the examples of the contract", () => {
    const open = JSON.parse(JSON.stringify(OPEN)) as ChatOpen;
    expect(Object.keys(open).sort()).toEqual(["keep_days", "more", "pending", "status", "turns"]);
    expect(Object.keys(open.status).sort()).toEqual(
      ["available", "opens_at", "pending_lead_id", "reason", "typical_wait_s", "until", "user_day_max", "user_left_today"],
    );
    expect(Object.keys(open.turns[0] as ChatTurn).sort()).toEqual(
      ["answer", "asked_at", "fail_reason", "finished_at", "progress", "progress_at", "progress_detail", "question",
       "request_id", "state", "waited_s"],
    );
    const asked: ChatAskResult = { request_id: 812, state: "queued", position: 0, status: STATUS };
    const refused: ChatAskResult = { request_id: null, state: "refused", position: null, status: { ...STATUS, available: false, reason: "busy" } };
    const poll: ChatPollResult = { ...turn({ state: "running", progress: "asking", answer: null, finished_at: null }), position: null, status: STATUS };
    expect([asked.state, refused.state, poll.state]).toEqual(["queued", "refused", "running"]);
    expect(ANSWER.what_worked?.basis?.leads).toBe(46);
  });

  it("parses the transcript additions: status, progress steps and details, the citation kind, the answer's use", () => {
    const status: ChatStatus = JSON.parse(JSON.stringify({ ...STATUS, transcripts: true }));
    expect(status.transcripts).toBe(true);
    const fetching: ChatTurn = JSON.parse(
      JSON.stringify(turn({ state: "running", progress: "fetching", progress_detail: { tx_missing: 3, waiting: true }, answer: null })),
    );
    const reading: ChatTurn = JSON.parse(
      JSON.stringify(turn({ state: "running", progress: "transcripts", progress_detail: { tx_calls: 5, tx_total: 6 }, answer: null })),
    );
    expect([fetching.progress, reading.progress]).toEqual(["fetching", "transcripts"]);
    expect(fetching.progress_detail.tx_missing).toBe(3);
    expect(reading.progress_detail.tx_total).toBe(6);
    const answer: ChatAnswer = JSON.parse(
      JSON.stringify({
        ...ANSWER,
        citations: [
          { ref: "T3.5", kind: "transcript", label: "Call 3, 2 Dec, at minute 14", call_id: "00T0000000000AB", call_no: 3,
            call_started_at: "2026-12-02T04:32:00+00:00", why: "what the lead said about the fee", minute: 14 },
        ],
        transcripts: { used: true, calls: 6, calls_stored: 5, calls_used: 3, passages: 7, missing: { not_loaded: 1 },
                       reason: null },
      }),
    );
    expect(answer.citations[0]?.minute).toBe(14);
    expect(Object.keys(answer.transcripts ?? {}).sort()).toEqual(
      ["calls", "calls_stored", "calls_used", "missing", "passages", "reason", "used"],
    );
    expect(transcriptUseWords(answer.transcripts)).toEqual({
      line: "Used the call transcripts (3 of 6 calls).",
      missing: "1 call is not loaded yet.",
    });
  });
});

// ---------------------------------------------------------------------------
// Hooks
// ---------------------------------------------------------------------------

type Rpc = (fn: string, args: Record<string, unknown>) => unknown;

function setup(rpc: Rpc) {
  const spy = vi.fn(async (fn: string, args: object = {}) => rpc(fn, args as Record<string, unknown>));
  const client: ApiClient = { rpc: spy as ApiClient["rpc"], select: async () => [] };
  setApiClient(client);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const invalidate = vi.spyOn(qc, "invalidateQueries");
  const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: qc }, children);
  return { spy, qc, invalidate, wrapper };
}

const callsTo = (spy: ReturnType<typeof vi.fn>, fn: string) => spy.mock.calls.filter((c) => c[0] === fn);

afterEach(() => {
  setApiClient(null);
  vi.useRealTimers();
});

describe("useChatOpen", () => {
  it("loads the thread and says when chat is hidden", async () => {
    const { wrapper } = setup((fn) => (fn === "chat_open" ? { ...OPEN, status: { ...STATUS, available: false, reason: "role" } } : null));
    const { result } = renderHook(() => useChatOpen("L-1"), { wrapper });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.hidden).toBe(true);
    expect(result.current.data?.turns[0]?.request_id).toBe(812);
  });
});

describe("useChatOpen paging", () => {
  const page = (from: number, to: number, more: boolean): ChatOpen => ({
    ...OPEN,
    turns: Array.from({ length: from - to + 1 }, (_, i) => turn({ request_id: from - i })),
    more,
  });

  it("loads earlier turns 10 a page, newest first, without repeats", async () => {
    const { spy, wrapper } = setup((fn, args) => {
      if (fn !== "chat_open") return null;
      const before = args.p_before as number | null | undefined;
      if (before == null) return page(30, 21, true);
      if (before === 21) return page(20, 11, true);
      return page(10, 1, false);
    });
    const { result } = renderHook(() => useChatOpen("L-1"), { wrapper });
    await waitFor(() => expect(result.current.data).toBeDefined());
    expect(result.current.allTurns.map((t) => t.request_id)).toEqual(Array.from({ length: 10 }, (_, i) => 30 - i));
    expect(result.current.hasEarlier).toBe(true);
    act(() => result.current.loadEarlier());
    await waitFor(() => expect(result.current.allTurns).toHaveLength(20));
    expect(result.current.hasEarlier).toBe(true);
    act(() => result.current.loadEarlier());
    await waitFor(() => expect(result.current.allTurns).toHaveLength(30));
    expect(result.current.hasEarlier).toBe(false);
    expect(result.current.allTurns.map((t) => t.request_id)).toEqual(Array.from({ length: 30 }, (_, i) => 30 - i));
    const befores = callsTo(spy, "chat_open").map((c) => (c[1] as Record<string, unknown>).p_before ?? null);
    expect(befores).toEqual([null, 21, 11]);
    // the existing fields are unchanged
    expect(result.current.data?.turns).toHaveLength(10);
    expect(result.current.hidden).toBe(false);
  });

  it("merges overlapping pages", () => {
    expect(mergeTurns([turn({ request_id: 5 }), turn({ request_id: 4 })], [turn({ request_id: 4 }), turn({ request_id: 3 })])
      .map((t) => t.request_id)).toEqual([5, 4, 3]);
  });
});

describe("useChatAsk", () => {
  it("a network retry of the same ask sends the same client key; a new ask a new one", async () => {
    let failOnce = true;
    const { spy, invalidate, wrapper } = setup((fn) => {
      if (fn !== "chat_ask") return null;
      if (failOnce) {
        failOnce = false;
        throw new AppError("network", { code: "fetch_failed" });
      }
      return { request_id: 812, state: "queued", position: 0, status: STATUS } satisfies ChatAskResult;
    });
    const { result } = renderHook(() => useChatAsk("L-1"), { wrapper });
    act(() => result.current.ask("What did we promise?"));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    const asks = callsTo(spy, "chat_ask").map((c) => c[1] as Record<string, string>);
    expect(asks).toHaveLength(2);
    expect(asks[0]?.p_client_key).toBe(asks[1]?.p_client_key);
    expect(asks[0]).toMatchObject({ p_lead_id: "L-1", p_question: "What did we promise?" });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: chatKeys.open("L-1") });

    // "Ask again": the same words with a new key
    act(() => result.current.ask("What did we promise?"));
    await waitFor(() => expect(callsTo(spy, "chat_ask")).toHaveLength(3));
    const third = callsTo(spy, "chat_ask")[2]?.[1] as Record<string, string>;
    expect(third.p_client_key).not.toBe(asks[0]?.p_client_key);
  });

  it("does not retry other errors", async () => {
    const { spy, wrapper } = setup(() => {
      throw new AppError("invalid_input", { code: "invalid_argument" });
    });
    const { result } = renderHook(() => useChatAsk("L-1"), { wrapper });
    act(() => result.current.ask("x"));
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(callsTo(spy, "chat_ask")).toHaveLength(1);
  });
});

describe("useChatClear", () => {
  it("clears the lead's thread and reloads it", async () => {
    const { spy, invalidate, wrapper } = setup((fn) => (fn === "chat_clear" ? { ok: true, deleted: 3 } : null));
    const { result } = renderHook(() => useChatClear("L-1"), { wrapper });
    act(() => result.current.mutate());
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ ok: true, deleted: 3 });
    expect(callsTo(spy, "chat_clear")[0]?.[1]).toEqual({ p_lead_id: "L-1" });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: chatKeys.open("L-1") });
  });
});

describe("useChatPoll", () => {
  let visibility: DocumentVisibilityState = "visible";

  beforeEach(() => {
    visibility = "visible";
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => visibility });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date("2026-12-09T04:40:12.000Z"));
  });

  const queued = () => turn({ state: "queued", progress: "queued", answer: null, finished_at: null, waited_s: 0 });

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("polls on the schedule, stops at a final state and reloads the thread once", async () => {
    let n = 0;
    const { spy, invalidate, wrapper } = setup((fn) => {
      if (fn !== "chat_poll") return null;
      n += 1;
      const state: ChatState = n < 3 ? "running" : "done";
      return { ...turn({ state, answer: state === "done" ? ANSWER : null }), position: null, status: STATUS };
    });
    const { result } = renderHook(
      () => useChatPoll({ leadId: "L-1", requestId: 812, askedAt: "2026-12-09T04:40:12.000Z", initial: queued() }),
      { wrapper },
    );
    expect(callsTo(spy, "chat_poll")).toHaveLength(0); // the first poll waits 2 s
    await advance(2000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(1);
    await advance(2000);
    await advance(2000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(3);
    await advance(10); // the third answer lands
    expect(result.current.turn?.state).toBe("done");
    expect(result.current.plan).toEqual({ action: "stop", why: "final" });
    await advance(20_000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(3);
    expect(invalidate.mock.calls.filter((c) => JSON.stringify(c[0]) === JSON.stringify({ queryKey: chatKeys.open("L-1") }))).toHaveLength(1);
  });

  it("does not poll a final turn again when the tab comes back", async () => {
    let n = 0;
    const { spy, wrapper } = setup((fn) => {
      if (fn !== "chat_poll") return null;
      n += 1;
      return { ...turn(n < 2 ? { state: "running", answer: null, finished_at: null } : {}), position: null, status: STATUS };
    });
    renderHook(
      () => useChatPoll({ leadId: "L-1", requestId: 812, askedAt: "2026-12-09T04:40:12.000Z", initial: queued() }),
      { wrapper },
    );
    await advance(2000);
    await advance(2000);
    await advance(10);
    expect(callsTo(spy, "chat_poll")).toHaveLength(2);
    await advance(10_000);
    visibility = "hidden";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("visibilitychange"));
    });
    visibility = "visible";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
      window.dispatchEvent(new Event("visibilitychange")); // what the query library listens to
    });
    await advance(10);
    expect(callsTo(spy, "chat_poll")).toHaveLength(2);
  });

  it("pauses while the tab is hidden and polls at once when it is visible again", async () => {
    const { spy, wrapper } = setup((fn) =>
      fn === "chat_poll" ? { ...turn({ state: "running", answer: null, finished_at: null }), position: null, status: STATUS } : null,
    );
    renderHook(
      () => useChatPoll({ leadId: "L-1", requestId: 812, askedAt: "2026-12-09T04:40:12.000Z", initial: queued() }),
      { wrapper },
    );
    await advance(2000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(1);
    visibility = "hidden";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await advance(20_000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(1);
    visibility = "visible";
    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await advance(10);
    expect(callsTo(spy, "chat_poll")).toHaveLength(2);
  });

  it("stops on not_found, and says too slow after 180 s with one poll per check again", async () => {
    const { spy, wrapper } = setup((fn) => {
      if (fn !== "chat_poll") return null;
      throw new AppError("not_found", { code: "not_found" });
    });
    const { result } = renderHook(
      () => useChatPoll({ leadId: "L-1", requestId: 812, askedAt: "2026-12-09T04:40:12.000Z", initial: queued() }),
      { wrapper },
    );
    await advance(2000);
    await advance(30_000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(1);
    expect(result.current.plan).toEqual({ action: "stop", why: "not_found" });

    const slow = setup((fn) =>
      fn === "chat_poll" ? { ...turn({ state: "running", answer: null, finished_at: null }), position: null, status: STATUS } : null,
    );
    const late = renderHook(
      () => useChatPoll({ leadId: "L-2", requestId: 900, askedAt: "2026-12-09T04:37:00.000Z", initial: null }),
      { wrapper: slow.wrapper },
    );
    await advance(10);
    await advance(30_000);
    expect(late.result.current.tooSlow).toBe(true);
    const before = callsTo(slow.spy, "chat_poll").length;
    await advance(30_000);
    expect(callsTo(slow.spy, "chat_poll")).toHaveLength(before);
    act(() => late.result.current.checkAgain());
    await advance(10);
    expect(callsTo(slow.spy, "chat_poll")).toHaveLength(before + 1);
  });
});

describe("useChatPoll after the fetching step", () => {
  beforeEach(() => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => "visible" });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "Date"] });
    vi.setSystemTime(new Date("2026-12-09T04:40:12.000Z"));
  });

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("keeps polling past 180 s and says too slow only at 240 s", async () => {
    const { spy, wrapper } = setup((fn) =>
      fn === "chat_poll"
        ? {
            ...turn({ state: "running", progress: "fetching", progress_detail: { tx_missing: 3 }, answer: null, finished_at: null }),
            position: null,
            status: STATUS,
          }
        : null,
    );
    // asked 192 s ago: past the usual 180 s
    const { result } = renderHook(
      () => useChatPoll({ leadId: "L-3", requestId: 901, askedAt: "2026-12-09T04:37:00.000Z", initial: null }),
      { wrapper },
    );
    await advance(10);
    await advance(5_000);
    expect(result.current.tooSlow).toBe(false);
    expect(callsTo(spy, "chat_poll").length).toBeGreaterThanOrEqual(2);
    await advance(45_000);
    expect(result.current.tooSlow).toBe(true);
    const before = callsTo(spy, "chat_poll").length;
    await advance(30_000);
    expect(callsTo(spy, "chat_poll")).toHaveLength(before);
  });
});
