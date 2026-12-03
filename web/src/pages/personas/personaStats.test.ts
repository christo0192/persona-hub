import { describe, expect, it } from "vitest";
import type { PersonaFigures, PersonaSummary } from "../../api/types";
import {
  allLeadsSub,
  approvedEnrolledLine,
  approvedLeadsLine,
  approvedLine,
  approvedLineAll,
  approvedRow,
  figuresNote,
  isLive,
  keyWords,
  ratePct,
  readStats,
  underRow,
} from "./personaStats";
import { scopeWords, sortPersonas } from "./PersonasPage";

// Invented rows in the API's shape (private.persona_figures).
const APPROVED = { as_of: "2026-10-06", stats: { leads: 1200, enrolled: 60, provisional: 40, loaded: 1150, provisional_loaded: 40 } };
const LIVE = { as_of: "2026-12-02", stats: { leads: 40, enrolled: 4, provisional: 2, new_method_leads: 12 } };
const onlyApproved: PersonaFigures = { kind: "approved", ...APPROVED, approved: null };
const both: PersonaFigures = { kind: "live", ...LIVE, approved: APPROVED };
const onlyLive: PersonaFigures = { kind: "live", ...LIVE, approved: null };

describe("which row is which (from the API's kind, never from source strings)", () => {
  it("names the main row, the row under it and the approved row in each case", () => {
    expect([isLive(onlyApproved), underRow(onlyApproved), approvedRow(onlyApproved)]).toEqual([false, null, APPROVED]);
    expect([isLive(both), underRow(both), approvedRow(both)]).toEqual([true, APPROVED, APPROVED]);
    expect([isLive(onlyLive), underRow(onlyLive), approvedRow(onlyLive)]).toEqual([true, null, null]);
    expect([isLive(null), underRow(null), approvedRow(undefined)]).toEqual([false, null, null]);
  });

  it("does not read the source key: an approved kind stays approved whatever its stats say", () => {
    const odd: PersonaFigures = { kind: "approved", as_of: "2026-12-02", stats: { leads: 1, source: "nightly" }, approved: null };
    expect(isLive(odd)).toBe(false);
    expect(underRow(odd)).toBeNull();
  });

  it("labels each figure in words with its date", () => {
    expect(allLeadsSub(LIVE.as_of, null, true)).toBe("Live count of every lead, as of 2 December");
    expect(allLeadsSub(APPROVED.as_of, null)).toBe("Every lead, as of 6 Oct");
    expect(approvedLeadsLine(APPROVED)).toBe("Approved analysis, 6 October 2026: 1,200 leads");
    expect(approvedLeadsLine({ as_of: "2026-10-06", stats: { leads: 1 } })).toBe("Approved analysis, 6 October 2026: 1 lead");
    expect(approvedEnrolledLine(APPROVED)).toBe("Approved analysis, 6 October 2026: 60 of 1,200 enrolled (5.0%)");
    expect(approvedLeadsLine({ as_of: "2026-10-06", stats: {} })).toBeNull();
    expect(approvedEnrolledLine({ as_of: "2026-10-06", stats: { leads: 3 } })).toBeNull();
  });

  it("writes the personas list's note for each case", () => {
    expect(figuresNote([onlyApproved, null])).toBe("All leads, enrolled and rate are for every lead, as of 6 Oct.");
    expect(figuresNote([both, onlyLive])).toBe(
      "All leads, enrolled and rate are live figures for every lead, as of 2 December. The line marked Approved under each is the approved analysis of 6 October 2026.",
    );
    expect(figuresNote([onlyLive])).toBe("All leads, enrolled and rate are live figures for every lead, as of 2 December.");
    expect(figuresNote([null, undefined])).toBeNull();
  });
});

describe("readStats", () => {
  it("reads the known figures and works out the rate", () => {
    expect(readStats({ leads: 400, enrolled: 25, provisional: 31, source: "x", quote_pass_rate: 0.9 })).toEqual({
      leads: 400,
      enrolled: 25,
      provisional: 31,
      newMethod: null,
      loaded: null,
      provisionalLoaded: null,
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
    expect(readStats(null)).toEqual({
      leads: null,
      enrolled: null,
      provisional: null,
      newMethod: null,
      loaded: null,
      provisionalLoaded: null,
      rate: null,
      other: [],
    });
  });

  it("reads the importer's loaded counts as known figures, not as other numbers", () => {
    const s = readStats({ leads: 1200, enrolled: 60, provisional: 40, loaded: 1150, provisional_loaded: 38, source: "earlier_run" });
    expect([s.loaded, s.provisionalLoaded]).toEqual([1150, 38]);
    expect(s.other).toEqual([]);
  });

  it("formats keys and rates", () => {
    expect(keyWords("median_minutes")).toBe("Median minutes");
    expect(ratePct(0.0625)).toBe("6.3%");
    expect(ratePct(null)).toBe("No rate");
  });
});

describe("approvedLine", () => {
  const base = { leads: 1200, loaded: 1200, provisional: 40, provisionalLoaded: 40 };

  it("says nothing when every approved lead is in the lead list, or on a nightly row", () => {
    expect(approvedLine("2026-11-30", base)).toBeNull();
    expect(approvedLine("2026-11-30", { leads: 400, loaded: null, provisional: 30, provisionalLoaded: null })).toBeNull();
  });

  it("names the approved figure and how many are in the lead list when fewer are", () => {
    expect(approvedLine("2026-11-30", { ...base, loaded: 1150 })).toBe(
      "1,200 leads as approved on 30 Nov; 1,150 of them are in the current lead list.",
    );
    expect(approvedLine("2026-11-30", { ...base, loaded: 1150, provisionalLoaded: 39 })).toBe(
      "1,200 leads as approved on 30 Nov; 1,150 of them are in the current lead list. Provisional: 40; 39 of them are in the current lead list.",
    );
    expect(approvedLine("2026-11-30", { ...base, provisionalLoaded: 1 })).toBe(
      "Provisional leads as approved on 30 Nov: 40; 1 of them is in the current lead list.",
    );
  });

  it("adds up the importer's rows for the personas list and ignores nightly rows", () => {
    const row = (leads: number, loaded: number) => ({ as_of: "2026-11-30", stats: { leads, loaded, provisional: 0, provisional_loaded: 0 } });
    expect(approvedLineAll([row(10, 9), row(5, 5), null, { as_of: "2026-12-01", stats: { leads: 7 } }])).toBe(
      "15 leads as approved on 30 Nov; 14 of them are in the current lead list.",
    );
    expect(approvedLineAll([row(10, 10), null])).toBeNull();
    expect(approvedLineAll([])).toBeNull();
  });
});

describe("personas list", () => {
  const p = (pid: string, placed: number, leads?: number): PersonaSummary => ({
    pid,
    name: `Invented ${pid}`,
    one_liner: null,
    portrait: null,
    tier: null,
    stats: leads == null ? null : { kind: "approved", as_of: "2026-12-01", stats: { leads, enrolled: 1 }, approved: null },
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
