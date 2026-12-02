import { describe, expect, it } from "vitest";
import type { DataFreshness } from "../api/types";
import { freshnessLine } from "./freshness";

const base: DataFreshness = {
  server_time: "2026-12-02T09:00:00+00:00",
  today: "2026-12-02",
  facts_as_of: "2026-12-02T08:30:00+00:00", // 14:00 IST
  facts_age_minutes: 30,
  facts_level: "fresh",
  facts_last_run_status: "ok",
  analysed_through: "2026-12-02T09:05:00+00:00", // 14:35 IST
  analysis_waiting: 2,
  analysis_delayed: 0,
  maintenance: false,
};

describe("freshnessLine (design 4.8)", () => {
  it("shows both times in IST", () => {
    expect(freshnessLine(base)).toEqual({
      level: "fresh",
      facts: "Status and calls as of 14:00",
      analysis: "Calls analysed up to 14:35, 2 waiting",
      warning: null,
    });
  });

  it("adds the date when a time is not today", () => {
    const f = freshnessLine({ ...base, analysed_through: "2026-11-28T10:00:00+00:00", analysis_waiting: 0 });
    expect(f.analysis).toBe("Calls analysed up to 28 Nov, 15:30");
  });

  it("names delayed analysis", () => {
    expect(freshnessLine({ ...base, analysis_waiting: 0, analysis_delayed: 3 }).analysis).toBe("Calls analysed up to 14:35, 3 delayed");
  });

  it("turns amber over 2 hours", () => {
    const f = freshnessLine({ ...base, facts_level: "amber", facts_age_minutes: 150 });
    expect(f.level).toBe("amber");
    expect(f.warning).toBeNull();
  });

  it("turns red over 6 hours and says the data may be out of date", () => {
    const f = freshnessLine({ ...base, facts_level: "red", facts_age_minutes: 400 });
    expect(f.level).toBe("red");
    expect(f.warning).toBe("Data may be out of date");
  });

  it("is red when the facts were never loaded", () => {
    const f = freshnessLine({ ...base, facts_as_of: null, facts_age_minutes: null, facts_level: "red", analysed_through: null, analysis_waiting: 0 });
    expect(f).toEqual({
      level: "red",
      facts: "Status and calls not loaded yet",
      analysis: "No calls analysed yet",
      warning: "Data may be out of date",
    });
  });

  it("says so when the data age cannot be read", () => {
    expect(freshnessLine(undefined, true)).toMatchObject({ level: "unknown", facts: "Data age unknown" });
    expect(freshnessLine(undefined, false)).toMatchObject({ level: "unknown", facts: "Checking data age" });
  });
});
