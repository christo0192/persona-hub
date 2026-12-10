import { describe, expect, it } from "vitest";
import { adminSections, factActions, parseIds, pickSection, snippetActions, validTopic } from "./sections";

describe("Admin sections by role (docs/api.md)", () => {
  it("leadership sees leadership access, program facts, playbook snippets and the access log only", () => {
    expect(adminSections("leadership").map((s) => s.id)).toEqual(["leadership", "facts", "snippets", "log"]);
  });

  it("admins see every section", () => {
    expect(adminSections("admin").map((s) => s.id)).toEqual(["leadership", "people", "teams", "owners", "days", "facts", "snippets", "log"]);
  });

  it("PAs and managers see none", () => {
    expect(adminSections("pa")).toEqual([]);
    expect(adminSections("manager")).toEqual([]);
    expect(adminSections(null)).toEqual([]);
  });

  it("a ?tab= the role may not open falls back to the first section", () => {
    expect(pickSection("leadership", "people")).toBe("leadership");
    expect(pickSection("leadership", "log")).toBe("log");
    expect(pickSection("admin", "days")).toBe("days");
    expect(pickSection("admin", "teams")).toBe("teams");
    expect(pickSection("leadership", "teams")).toBe("leadership");
    expect(pickSection("admin", null)).toBe("leadership");
    expect(pickSection("pa", "log")).toBeNull();
  });
});

describe("row actions follow the life cycle", () => {
  it("program facts", () => {
    expect(factActions("draft")).toEqual(["edit", "approve", "delete"]);
    expect(factActions("current")).toEqual(["edit", "retire"]);
    expect(factActions("retired")).toEqual([]);
    expect(factActions("scheduled")).toEqual([]);
  });

  it("playbook snippets", () => {
    expect(snippetActions("draft")).toEqual(["edit", "approve", "delete"]);
    expect(snippetActions("active")).toEqual(["edit", "retire"]);
    expect(snippetActions("retired")).toEqual([]);
  });
});

describe("form checks", () => {
  it("topics are lower snake case", () => {
    expect(validTopic("fee_plan")).toBe(true);
    expect(validTopic("Fee plan")).toBe(false);
    expect(validTopic("1fee")).toBe(false);
    expect(validTopic("a".repeat(64))).toBe(false);
  });

  it("fact ids", () => {
    expect(parseIds("1, 2,3")).toEqual([1, 2, 3]);
    expect(parseIds("")).toEqual([]);
    expect(parseIds("1, x")).toBeNull();
  });
});
