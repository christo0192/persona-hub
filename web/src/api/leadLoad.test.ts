import { describe, expect, it } from "vitest";
import {
  LOAD_POLL_MS,
  LOAD_POLL_PAUSED_MS,
  LOAD_POLL_SLOW_MS,
  LOAD_RATE_LIMIT_WAIT_MS,
  NOT_AVAILABLE_TITLE,
  OFFER_BODY,
  analysisLine,
  loadPollDelay,
  loadWords,
  loadableId,
  offerFor,
  offerShown,
  refusedView,
  type LoadView,
} from "./leadLoad";
import type { LeadLoadState } from "./types";

describe("which text gets the offer", () => {
  it("is one id of 7 to 12 digits, trimmed", () => {
    expect(loadableId(" 81000000011 ")).toBe("81000000011");
    for (const text of ["1234567", "123456789012"]) expect(loadableId(text)).toBe(text);
    for (const text of ["123456", "1234567890123", "98765 43210", "SYN-000009", "fee doubts", "", null, undefined]) {
      expect(loadableId(text)).toBeNull();
    }
  });

  it("is offered on search only when no returned row has exactly that id", () => {
    expect(offerFor("81000000011", [])).toBe("81000000011");
    expect(offerFor("81000000011", [{ lead_id: "810000000112" }])).toBe("81000000011");
    expect(offerFor("81000000011", [{ lead_id: "81000000011" }])).toBeNull();
    expect(offerFor("brochure", [])).toBeNull();
  });

  it("is hidden for role and off, and before the status is known", () => {
    expect(offerShown({ available: false, reason: "role", opens_at: null })).toBe(false);
    expect(offerShown({ available: false, reason: "off", opens_at: null })).toBe(false);
    expect(offerShown(undefined)).toBe(false);
    expect(offerShown({ available: true, reason: null, opens_at: null })).toBe(true);
    expect(offerShown({ available: false, reason: "limit", opens_at: null })).toBe(true);
  });
});

describe("the polling schedule", () => {
  it("stops at every final state", () => {
    for (const state of ["ready", "not_available", "failed", "expired", "asleep", "limit"] as LeadLoadState[]) {
      expect(loadPollDelay({ state, errorKind: null })).toBeNull();
    }
  });

  it("polls often while loading, slower once slow or paused, and waits after rate_limited", () => {
    expect(loadPollDelay({ state: null, errorKind: null })).toBe(LOAD_POLL_MS);
    expect(loadPollDelay({ state: "loading", errorKind: null })).toBe(LOAD_POLL_MS);
    expect(loadPollDelay({ state: "slow", errorKind: null })).toBe(LOAD_POLL_SLOW_MS);
    expect(loadPollDelay({ state: "paused", errorKind: null })).toBe(LOAD_POLL_PAUSED_MS);
    expect(loadPollDelay({ state: null, errorKind: "rate_limited" })).toBe(LOAD_RATE_LIMIT_WAIT_MS);
  });

  it("stops on not_found and not_authorised", () => {
    expect(loadPollDelay({ state: null, errorKind: "not_found" })).toBeNull();
    expect(loadPollDelay({ state: null, errorKind: "not_authorised" })).toBeNull();
  });
});

describe("the words of every state", () => {
  const words = (view: LoadView) => loadWords(view, "81000000011", "Lead not found");

  it("offers with the page's own title", () => {
    expect(words({ kind: "offered" })).toEqual({ title: "Lead not found", body: OFFER_BODY, action: "load" });
    expect(loadWords({ kind: "offered" }, "81000000011", "x", true).body).toContain("between 08:00 and 22:00 IST");
  });

  it("says one thing for every lead that is not there, whatever the reason", () => {
    expect(words({ kind: "not_available" })).toEqual({
      title: NOT_AVAILABLE_TITLE,
      body: "It may not exist, it may belong to someone outside your team, or it was never in this dashboard.",
      action: "leads",
    });
    expect(refusedView("role")).toEqual({ kind: "off" });
    expect(refusedView("off")).toEqual({ kind: "off" });
    expect(words({ kind: "off" }).title).toBe("Loading is off");
  });

  it("has a title, a body and an action for each state", () => {
    const expected: [LoadView, string, string | null][] = [
      [{ kind: "asking" }, "Loading lead 81000000011", null],
      [{ kind: "loading" }, "Loading lead 81000000011", null],
      [{ kind: "slow" }, "Still loading", "check"],
      [{ kind: "asleep" }, "Loading starts at 08:00", "leads"],
      [{ kind: "paused" }, "Loading is paused", "check"],
      [{ kind: "ready", analysis: "restored" }, "Lead loaded", "open"],
      [{ kind: "limit" }, "Today's limit is reached", "leads"],
      [{ kind: "user_day_cap" }, "Today's limit is reached", "leads"],
      [{ kind: "busy" }, "Many leads are loading", "retry"],
      [{ kind: "failed" }, "The lead could not be loaded", "retry"],
      [{ kind: "expired" }, "This request ran out", "load"],
      [{ kind: "rate_limited" }, "Too many requests in the last hour", null],
      [{ kind: "error", message: "Cannot reach Persona Hub." }, "The lead could not be loaded", "retry"],
    ];
    for (const [view, title, action] of expected) {
      const w = words(view);
      expect(w.title).toBe(title);
      expect(w.body.length).toBeGreaterThan(10);
      expect(w.action).toBe(action);
    }
    expect(refusedView("user_day_cap")).toEqual({ kind: "user_day_cap" });
    expect(refusedView("busy")).toEqual({ kind: "busy" });
    expect(refusedView("limit")).toEqual({ kind: "limit" });
  });

  it("says what the analysis is", () => {
    expect(analysisLine("restored")).toBe("Its saved analysis is back.");
    expect(analysisLine("restoring")).toBe("Its saved analysis is being put back; it appears within a few hours.");
    expect(analysisLine("partial")).toBe("Part of its saved analysis is back; some calls are no longer in the source.");
    expect(analysisLine("none")).toBe("This lead was never analysed; you see its facts and calls.");
    expect(analysisLine(null)).toBe("You can open it now.");
  });
});
