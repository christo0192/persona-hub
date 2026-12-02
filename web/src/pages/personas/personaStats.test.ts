import { describe, expect, it } from "vitest";
import type { PersonaSummary } from "../../api/types";
import { allLeadsSub, keyWords, ratePct, readStats } from "./personaStats";
import { scopeWords, sortPersonas } from "./PersonasPage";

describe("readStats", () => {
  it("reads the known figures and works out the rate", () => {
    expect(readStats({ leads: 400, enrolled: 25, provisional: 31, source: "x", quote_pass_rate: 0.9 })).toEqual({
      leads: 400,
      enrolled: 25,
      provisional: 31,
      newMethod: null,
      rate: 0.0625,
      other: [["Quote pass rate", 0.9]],
    });
  });

  it("reads the method split of the nightly row", () => {
    const s = readStats({ leads: 40, enrolled: 4, provisional: 2, new_method_leads: 12, new_method: "x" });
    expect(s.newMethod).toBe(12);
    expect(s.other).toEqual([]);
    expect(allLeadsSub("2026-12-03", s.newMethod)).toMatch(/^Every lead, as of .+; of which read call by call since launch: 12$/);
    expect(allLeadsSub("2026-12-03", null)).not.toContain("call by call");
  });

  it("has no rate without leads", () => {
    expect(readStats({ leads: 0, enrolled: 0 }).rate).toBeNull();
    expect(readStats(null)).toEqual({ leads: null, enrolled: null, provisional: null, newMethod: null, rate: null, other: [] });
  });

  it("formats keys and rates", () => {
    expect(keyWords("median_minutes")).toBe("Median minutes");
    expect(ratePct(0.0625)).toBe("6.3%");
    expect(ratePct(null)).toBe("No rate");
  });
});

describe("personas list", () => {
  const p = (pid: string, placed: number, leads?: number): PersonaSummary => ({
    pid,
    name: `Invented ${pid}`,
    one_liner: null,
    portrait: null,
    tier: null,
    stats: leads == null ? null : { as_of: "2026-12-01", stats: { leads, enrolled: 1 } },
    in_scope: { placed, provisional: 0 },
  });

  it("sorts by placed leads, most first, and by code", () => {
    const list = [p("P01", 3), p("P02", 9, 100), p("P03", 3, 50)];
    expect(sortPersonas(list, "placed").map((x) => x.pid)).toEqual(["P02", "P01", "P03"]);
    expect(sortPersonas(list, "code").map((x) => x.pid)).toEqual(["P01", "P02", "P03"]);
    expect(sortPersonas(list, "leads").map((x) => x.pid)).toEqual(["P02", "P03", "P01"]);
  });

  it("names the caller's leads by role", () => {
    expect(scopeWords("pa").cap).toBe("Your leads");
    expect(scopeWords("manager").low).toBe("your team's leads");
    expect(scopeWords("admin").cap).toBe("Leads");
  });
});
