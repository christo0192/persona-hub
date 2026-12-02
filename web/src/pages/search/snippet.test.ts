import { describe, expect, it } from "vitest";
import { cleanQuery, snippetParts } from "./snippet";

describe("snippetParts", () => {
  it("turns only the [[ ]] markers into highlights", () => {
    expect(snippetParts("we talked about [[fees]] and the [[plan]] today")).toEqual([
      { text: "we talked about ", hit: false },
      { text: "fees", hit: true },
      { text: " and the ", hit: false },
      { text: "plan", hit: true },
      { text: " today", hit: false },
    ]);
  });

  it("keeps markup and unbalanced markers as plain text", () => {
    expect(snippetParts("<b>not html</b> [[open")).toEqual([{ text: "<b>not html</b> [[open", hit: false }]);
    expect(snippetParts("a ]] b")).toEqual([{ text: "a ]] b", hit: false }]);
  });

  it("joins neighbouring highlights", () => {
    expect(snippetParts("[[one]][[two]]")).toEqual([{ text: "onetwo", hit: true }]);
  });
});

describe("cleanQuery", () => {
  it("trims and caps at 100 characters", () => {
    expect(cleanQuery("  SYN-1  ")).toBe("SYN-1");
    expect(cleanQuery(null)).toBe("");
    expect(cleanQuery("x".repeat(140))).toHaveLength(100);
  });
});
