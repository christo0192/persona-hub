import { describe, expect, it } from "vitest";
import { WORKING_BUCKETS, leadsHref, myLeadsTarget, parseLeadsSearch, workingLeadsHref } from "./leadsLink";

const FOUR = "buckets=dcd&buckets=fu&buckets=int&buckets=ni";

describe("old /my-leads links go to Leads with the working statuses", () => {
  it("a bare link gives the four working statuses", () => {
    expect(myLeadsTarget("")).toBe(`/leads?${FOUR}`);
  });

  it("keeps the chosen working status and the other filters", () => {
    expect(myLeadsTarget("?buckets=ni&pa=7")).toBe("/leads?buckets=ni&pa=7");
  });

  it("a status outside the working ones gives the four, as My leads did", () => {
    expect(myLeadsTarget("?buckets=other")).toBe(`/leads?${FOUR}`);
    expect(myLeadsTarget("?buckets=other&buckets=fu")).toBe("/leads?buckets=fu");
  });

  it("keeps the sort", () => {
    expect(myLeadsTarget("?sort=last_call")).toBe(`/leads?${FOUR}&sort=last_call`);
  });

  it("keeps exact statuses with the four buckets", () => {
    expect(myLeadsTarget("?statuses=Status%20X")).toBe(`/leads?${FOUR}&statuses=Status+X`);
  });

  it("Home's working-leads link is the same list", () => {
    expect(WORKING_BUCKETS).toEqual(["dcd", "fu", "int", "ni"]);
    expect(workingLeadsHref()).toBe(`/leads?${FOUR}`);
    expect(workingLeadsHref({ pod: "Pod North" })).toBe(`/leads?${FOUR}&pod=Pod+North`);
    expect(workingLeadsHref({ pa: 7 })).toBe(`/leads?${FOUR}&pa=7`);
  });
});

describe("the formatted date in the URL", () => {
  it("round-trips a month and a range", () => {
    expect(leadsHref({ entry_month: "m1" })).toBe("/leads?entry_month=m1");
    expect(parseLeadsSearch("?entry_month=m1").filters).toEqual({ entry_month: "m1" });
    const range = leadsHref({ entry_from: "2026-11-01", entry_to: "2026-11-15" });
    expect(range).toBe("/leads?entry_from=2026-11-01&entry_to=2026-11-15");
    expect(parseLeadsSearch(range.slice("/leads".length)).filters).toEqual({ entry_from: "2026-11-01", entry_to: "2026-11-15" });
    expect(parseLeadsSearch("?entry_from=2026-11-01").filters).toEqual({ entry_from: "2026-11-01" });
    expect(parseLeadsSearch("?entry_month=none").filters).toEqual({ entry_month: "none" });
  });

  it("drops bad values", () => {
    for (const bad of ["?entry_month=m4", "?entry_month=M1", "?entry_month=", "?entry_from=2026-13-01", "?entry_to=2026-02-30", "?entry_from=1999-12-31", "?entry_from=20261101"]) {
      expect(parseLeadsSearch(bad).filters).toEqual({});
    }
    expect(parseLeadsSearch("?entry_from=2026-11-15&entry_to=2026-11-01").filters).toEqual({});
  });

  it("a month wins over dates", () => {
    expect(parseLeadsSearch("?entry_month=m2&entry_from=2026-11-01&entry_to=2026-11-15").filters).toEqual({ entry_month: "m2" });
    expect(leadsHref({ entry_month: "m0", entry_from: "2026-11-01" })).toBe("/leads?entry_month=m0");
  });
});
