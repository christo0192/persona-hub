import { afterEach, describe, expect, it, vi } from "vitest";
import { ENTRY_MONTH_OPTIONS } from "../test/entryFixtures";
import { cleanEntryFilters, dayMonYear, entryFilterWords, entryOptionLabel, isIsoDate, monthBucket, rangeWords } from "./entryDate";

describe("monthBucket: calendar months from the server's today", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("no date is none; a future date is M0", () => {
    expect(monthBucket(null, "2026-12-02")).toBe("none");
    expect(monthBucket(undefined, "2026-12-02")).toBe("none");
    expect(monthBucket("2027-02-14", "2026-12-02")).toBe("m0");
  });

  it("counts months, not days", () => {
    expect(monthBucket("2026-12-01", "2026-12-31")).toBe("m0");
    expect(monthBucket("2026-11-30", "2026-12-01")).toBe("m1");
    expect(monthBucket("2026-11-01", "2026-12-31")).toBe("m1");
    expect(monthBucket("2026-10-31", "2026-12-01")).toBe("m2");
    expect(monthBucket("2026-09-30", "2026-12-31")).toBe("m3_older");
    expect(monthBucket("2019-01-01", "2026-12-31")).toBe("m3_older");
  });

  it("crosses the year: in January, M-1 is last December", () => {
    expect(monthBucket("2026-12-31", "2027-01-01")).toBe("m1");
    expect(monthBucket("2026-11-15", "2027-01-20")).toBe("m2");
    expect(monthBucket("2026-10-31", "2027-01-01")).toBe("m3_older");
  });

  it("on 31 March, M-1 is all of February", () => {
    expect(monthBucket("2027-02-01", "2027-03-31")).toBe("m1");
    expect(monthBucket("2027-02-28", "2027-03-31")).toBe("m1");
    expect(monthBucket("2027-01-31", "2027-03-31")).toBe("m2");
  });

  it("does not read the browser clock", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2030-07-15T12:00:00Z"));
    expect(monthBucket("2026-11-01", "2026-12-02")).toBe("m1");
  });
});

describe("words", () => {
  it("labels each bucket with the month the server sent", () => {
    const words = ENTRY_MONTH_OPTIONS.map((o) => entryOptionLabel(o));
    expect(words).toEqual(["M0, December 2026", "M-1, November 2026", "M-2, October 2026", "M-3 and older", "No formatted date"]);
  });

  it("writes dates and ranges plainly", () => {
    expect(dayMonYear("2026-11-01")).toBe("1 Nov 2026");
    expect(rangeWords("2026-11-15", "2026-11-15")).toBe("15 Nov 2026");
    expect(rangeWords("2026-11-01", "2026-11-15")).toBe("1 to 15 Nov 2026");
    expect(rangeWords("2026-10-12", "2026-11-15")).toBe("12 Oct to 15 Nov 2026");
    expect(rangeWords("2026-12-01", "2027-01-05")).toBe("1 Dec 2026 to 5 Jan 2027");
  });

  it("entryFilterWords for every shape", () => {
    expect(entryFilterWords({}, ENTRY_MONTH_OPTIONS)).toBe("All");
    expect(entryFilterWords({ entry_month: "m1" }, ENTRY_MONTH_OPTIONS)).toBe("M-1, November 2026");
    expect(entryFilterWords({ entry_month: "m0" }, ENTRY_MONTH_OPTIONS)).toBe("M0, December 2026");
    expect(entryFilterWords({ entry_month: "m3_older" }, ENTRY_MONTH_OPTIONS)).toBe("M-3 and older");
    expect(entryFilterWords({ entry_month: "none" }, ENTRY_MONTH_OPTIONS)).toBe("No formatted date");
    expect(entryFilterWords({ entry_month: "m2" }, undefined)).toBe("M-2");
    expect(entryFilterWords({ entry_from: "2026-11-01", entry_to: "2026-11-15" }, ENTRY_MONTH_OPTIONS)).toBe("1 to 15 Nov 2026");
    expect(entryFilterWords({ entry_from: "2026-12-01", entry_to: "2027-01-05" }, ENTRY_MONTH_OPTIONS)).toBe("1 Dec 2026 to 5 Jan 2027");
    expect(entryFilterWords({ entry_from: "2026-11-01" }, ENTRY_MONTH_OPTIONS)).toBe("From 1 Nov 2026");
    expect(entryFilterWords({ entry_to: "2026-11-15" }, ENTRY_MONTH_OPTIONS)).toBe("Up to 15 Nov 2026");
  });
});

describe("checking dates and codes", () => {
  it("accepts only real dates from 2000 to 2100", () => {
    for (const ok of ["2026-11-01", "2024-02-29", "2000-01-01", "2100-12-31"]) expect(isIsoDate(ok)).toBe(true);
    for (const bad of ["2026-13-01", "2026-02-30", "2025-02-29", "1999-12-31", "2101-01-01", "20261101", "2026-1-01", "", 20261101, null]) {
      expect(isIsoDate(bad)).toBe(false);
    }
  });

  it("a month wins over dates; bad values and a reversed range are dropped", () => {
    expect(cleanEntryFilters({ entry_month: "m1", entry_from: "2026-11-01" })).toEqual({ entry_month: "m1" });
    expect(cleanEntryFilters({ entry_month: "M1", entry_from: "2026-11-01" })).toEqual({ entry_from: "2026-11-01" });
    expect(cleanEntryFilters({ entry_month: "m4", entry_to: "2026-02-30" })).toEqual({});
    expect(cleanEntryFilters({ entry_from: "2026-11-15", entry_to: "2026-11-01" })).toEqual({});
  });
});
