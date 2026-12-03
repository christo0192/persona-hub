import { describe, expect, it } from "vitest";
import { callStateText, FAILED_DETAIL, isSettled, minutes, type CallStateInput } from "./callState";

// 07:10 UTC is 12:40 IST.
const base: CallStateInput = { analysis_state: "logged", delayed: false, started_at: "2026-12-02T07:10:00Z", duration_ms: 15 * 60_000 };

describe("call state wording (design 11.5)", () => {
  it("logged and waiting for the transcript", () => {
    for (const s of ["logged", "waiting_transcript"] as const) {
      expect(callStateText({ ...base, analysis_state: s })).toEqual({
        label: "Waiting for the transcript",
        tone: "neu",
        detail: "Call logged at 12:40, 15 min.",
      });
    }
  });

  it("analysing", () => {
    expect(callStateText({ ...base, analysis_state: "analysing" })).toEqual({ label: "Analysing", tone: "neu", detail: null });
  });

  it("ready", () => {
    expect(callStateText({ ...base, analysis_state: "ready" }).label).toBe("Analysed");
  });

  it("delayed, with and without the queue time", () => {
    expect(callStateText({ ...base, analysis_state: "analysing", delayed: true, queued_at: "2026-12-02T07:28:00Z" })).toEqual({
      label: "Analysis delayed",
      tone: "warn",
      detail: "AI capacity is paused. Queued at 12:58; it will run as soon as capacity returns.",
    });
    expect(callStateText({ ...base, delayed: true }).detail).toBe("AI capacity is paused. It will run as soon as capacity returns.");
    // a call that is ready is not shown as delayed
    expect(callStateText({ ...base, analysis_state: "ready", delayed: true }).label).toBe("Analysed");
  });

  it("no transcript, failed and not eligible", () => {
    expect(callStateText({ ...base, analysis_state: "no_transcript" })).toEqual({ label: "No transcript for this call", tone: "neu", detail: null });
    expect(callStateText({ ...base, analysis_state: "failed" })).toEqual({
      label: "Could not analyse this call",
      tone: "bad",
      detail: "It will not be retried automatically. A new transcript of this call would be analysed.",
    });
    // no promise of a retry at the next refresh: nothing retries a failed call, whatever the schedule
    expect(FAILED_DETAIL).not.toMatch(/hour|sync|refresh|retrying/i);
    expect(callStateText({ ...base, analysis_state: "not_eligible" }).label).toBe("Not analysed");
  });

  it("leaves out the length when it is unknown", () => {
    expect(callStateText({ ...base, duration_ms: null }).detail).toBe("Call logged at 12:40.");
  });
});

describe("re-reading", () => {
  it("stops once every state is settled", () => {
    expect(isSettled({ analysis_state: "ready" })).toBe(true);
    expect(isSettled({ analysis_state: "no_transcript" })).toBe(true);
    expect(isSettled({ analysis_state: "not_eligible" })).toBe(true);
    expect(isSettled({ analysis_state: "failed" })).toBe(true);
    expect(isSettled({ analysis_state: "logged" })).toBe(false);
    expect(isSettled({ analysis_state: "waiting_transcript" })).toBe(false);
    expect(isSettled({ analysis_state: "analysing" })).toBe(false);
  });
});

describe("minutes", () => {
  it("rounds to whole minutes", () => {
    expect(minutes(null)).toBe("");
    expect(minutes(20_000)).toBe("Under 1 min");
    expect(minutes(90_000)).toBe("2 min");
  });
});
