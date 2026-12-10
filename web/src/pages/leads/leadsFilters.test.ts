import { describe, expect, it } from "vitest";
import type { LeadFilterOptions } from "../../api/types";
import { leadsHref, parseLeadsSearch } from "../../lib/leadsLink";
import {
  buildStatusTree,
  bucketLeaf,
  filtersForRole,
  filtersFromSelection,
  hasActiveFilters,
  listHref,
  provisionalPas,
  readListState,
  reconcilePa,
  selectionFromFilters,
  statusLeaf,
  bucketLeaves,
  statusWords,
  withEntryFilter,
  withStatusSelection,
} from "./leadsFilters";

// Invented options in the API's shape (no real statuses, names or figures).
const BUCKETS: LeadFilterOptions["buckets"] = [
  { bucket: "dcd", leads: 40, statuses: [{ status: "Status A", leads: 40 }] },
  { bucket: "fu", leads: 50, statuses: [{ status: "Status B1", leads: 30 }, { status: "Status B2", leads: 20 }] },
  { bucket: "int", leads: 30, statuses: [{ status: "Status C1", leads: 10 }, { status: "Status C2", leads: 20 }] },
  { bucket: "ni", leads: 12, statuses: [] },
  { bucket: "other", leads: 9, statuses: [{ status: "Status E1", leads: 5 }, { status: "Status E2", leads: 4 }] },
];

describe("filters in the URL", () => {
  it("round-trips every filter key and the sort through the URL", () => {
    const filters = {
      buckets: ["fu", "int"] as const,
      statuses: ["Status, with a comma"],
      stages: ["going_quiet"] as const,
      personas: ["P03"],
      todo: "today" as const,
      enrolled: false,
      prior_customer: true,
      pa: 7,
      pod: "Pod North",
      entry_month: "m1" as const,
    };
    const href = listHref({ ...filters, buckets: [...filters.buckets], stages: [...filters.stages] }, "last_call");
    expect(href.startsWith("/leads?")).toBe(true);
    const back = parseLeadsSearch(href.slice("/leads".length));
    expect(back.sort).toBe("last_call");
    expect(back.filters).toEqual({ ...filters, buckets: ["fu", "int"], stages: ["going_quiet"] });
  });

  it("leaves the default sort out", () => {
    expect(listHref({}, "priority")).toBe("/leads");
    expect(listHref({ buckets: ["fu"] }, "priority")).toBe("/leads?buckets=fu");
  });

  it("replaces the formatted-date part and keeps the rest; a month never travels with dates", () => {
    expect(withEntryFilter({ pa: 7, entry_from: "2026-11-01" }, { entry_month: "m0" })).toEqual({ pa: 7, entry_month: "m0" });
    expect(withEntryFilter({ entry_month: "m1", todo: "today" }, { entry_from: "2026-11-01", entry_to: "2026-11-15" })).toEqual({
      todo: "today",
      entry_from: "2026-11-01",
      entry_to: "2026-11-15",
    });
    expect(withEntryFilter({ entry_month: "m2", pod: "Pod North" }, {})).toEqual({ pod: "Pod North" });
    expect(withEntryFilter({}, { entry_month: "m1", entry_from: "2026-11-01" })).toEqual({ entry_month: "m1" });
    expect(hasActiveFilters({ entry_to: "2026-11-15" })).toBe(true);
  });

  it("keeps Home's links working", () => {
    expect(readListState(leadsHref({ todo: "today" }).slice(6), "pa").filters).toEqual({ todo: "today" });
    expect(readListState("?pa=7&todo=promise", "manager").filters).toEqual({ pa: 7, todo: "promise" });
    expect(readListState("?pod=Pod%20North", "leadership").filters).toEqual({ pod: "Pod North" });
    expect(readListState("?buckets=dcd&buckets=fu", "admin").filters).toEqual({ buckets: ["dcd", "fu"] });
  });

  it("drops the people filters a role has no control for", () => {
    const f = { pa: 7, pod: "Pod North", todo: "today" as const };
    expect(filtersForRole(f, "pa")).toEqual({ todo: "today" });
    expect(filtersForRole(f, "manager")).toEqual({ pa: 7, todo: "today" });
    expect(filtersForRole(f, "leadership")).toEqual(f);
    expect(filtersForRole(f, "admin")).toEqual(f);
  });

  it("knows when anything is filtered", () => {
    expect(hasActiveFilters({})).toBe(false);
    expect(hasActiveFilters({ buckets: [] })).toBe(false);
    expect(hasActiveFilters({ enrolled: false })).toBe(true);
  });
});

describe("the Lead status tree", () => {
  const tree = buildStatusTree(BUCKETS);
  const all = [...tree.leaves.keys()];

  it("shows a bucket's statuses as children only when it has two or more", () => {
    expect(tree.groups.map((g) => [g.id, g.children?.length ?? 0])).toEqual([
      ["b:dcd", 0],
      ["b:fu", 2],
      ["b:int", 2],
      ["b:ni", 0],
      ["b:other", 2],
    ]);
    expect(tree.groups[0]?.label).toBe("Discovery call done");
  });

  it("the Working statuses shortcut covers every box of the four working buckets, and only those", () => {
    const ids = bucketLeaves(tree, ["dcd", "fu", "int", "ni"]);
    expect(ids).toEqual([
      bucketLeaf("dcd"),
      statusLeaf("fu", "Status B1"),
      statusLeaf("fu", "Status B2"),
      statusLeaf("int", "Status C1"),
      statusLeaf("int", "Status C2"),
      bucketLeaf("ni"),
    ]);
    expect(filtersFromSelection(tree, new Set(ids))).toEqual({ buckets: ["dcd", "fu", "int", "ni"] });
  });

  it("checks every box when the URL has no status filter", () => {
    expect([...selectionFromFilters(tree, {})]).toEqual(all);
  });

  it("checks whole buckets from `buckets` and single statuses from `statuses`", () => {
    expect([...selectionFromFilters(tree, { buckets: ["dcd", "int"] })]).toEqual([
      bucketLeaf("dcd"),
      statusLeaf("int", "Status C1"),
      statusLeaf("int", "Status C2"),
    ]);
    expect([...selectionFromFilters(tree, { statuses: ["Status A", "Status B2"] })]).toEqual([
      bucketLeaf("dcd"),
      statusLeaf("fu", "Status B2"),
    ]);
  });

  it("turns checked boxes into the smallest filter", () => {
    expect(filtersFromSelection(tree, new Set(all))).toEqual({});
    expect(filtersFromSelection(tree, new Set())).toBe("none");
    expect(
      filtersFromSelection(tree, new Set([bucketLeaf("dcd"), statusLeaf("fu", "Status B1"), statusLeaf("fu", "Status B2")])),
    ).toEqual({ buckets: ["dcd", "fu"] });
    // a partly checked bucket needs exact statuses; whole buckets then contribute theirs
    expect(filtersFromSelection(tree, new Set([bucketLeaf("dcd"), statusLeaf("int", "Status C2")]))).toEqual({
      statuses: ["Status A", "Status C2"],
    });
  });

  it("round-trips a selection through the filters", () => {
    const sel = new Set([statusLeaf("fu", "Status B1"), statusLeaf("other", "Status E2")]);
    const f = filtersFromSelection(tree, sel);
    expect(f).not.toBe("none");
    if (f !== "none") expect(selectionFromFilters(tree, f)).toEqual(sel);
  });

  it("names the chosen status in plain words for the empty state", () => {
    expect(statusWords({})).toBeNull();
    expect(statusWords({ buckets: ["ni"] })).toBe("Not interested");
    expect(statusWords({ buckets: ["fu", "int"] })).toBe("Follow up or Interested");
    expect(statusWords({ buckets: ["dcd", "fu", "int"] })).toBe("Discovery call done, Follow up or Interested");
    expect(statusWords({ statuses: ["Status C1"], buckets: ["int"] })).toBe("Status C1");
    expect(statusWords({ statuses: ["S1", "S2", "S3", "S4", "S5"] })).toBe("S1, S2 or 3 other statuses");
  });

  it("replaces the status part of the filters and keeps the rest", () => {
    expect(withStatusSelection({ buckets: ["dcd"], pa: 7 }, { statuses: ["Status A"] })).toEqual({ statuses: ["Status A"], pa: 7 });
    expect(withStatusSelection({ statuses: ["Status A"], todo: "today" }, {})).toEqual({ todo: "today" });
  });
});

describe("pod and PA", () => {
  const pas = [
    { person_id: 7, name: "Person Seven", pod: "Pod North", leads: 12 },
    { person_id: 8, name: "Person Eight", pod: "Pod South", leads: 9 },
  ];

  it("drops a PA the narrowed list for the chosen pod does not offer", () => {
    const narrowed = { pod: "Pod South", pas: [pas[1]!] };
    expect(reconcilePa({ pod: "Pod South", pa: 7 }, narrowed)).toEqual({ pod: "Pod South" });
  });

  it("keeps the PA when the narrowed list offers them", () => {
    const f = { pod: "Pod North", pa: 7 };
    expect(reconcilePa(f, { pod: "Pod North", pas: [pas[0]!] })).toBe(f);
  });

  it("waits while the options are still for another pod", () => {
    const f = { pod: "Pod South", pa: 7 };
    expect(reconcilePa(f, { pod: null, pas })).toBe(f);
    expect(reconcilePa(f, undefined)).toBe(f);
  });

  it("narrows the shown PAs to the chosen pod until the server's list arrives", () => {
    expect(provisionalPas(pas, null, "Pod South").map((p) => p.person_id)).toEqual([8]);
    expect(provisionalPas(pas, "Pod South", "Pod South")).toEqual(pas);
    expect(provisionalPas(pas, null, undefined)).toEqual(pas);
    expect(provisionalPas(null, null, undefined)).toEqual([]);
  });
});
