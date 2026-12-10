import { describe, expect, it } from "vitest";
import { readXlsx } from "../../test/xlsxRead";
import { capText, CELL_LIMIT, cleanText, CUT_MARKER, dateSerial, istSerial, needsQuotePrefix, xmlText } from "./cells";
import { checkSheetName, cutCells, workbookBytes, type Cell, type Sheet } from "./workbook";

/** Text a person or a CRM field could hold that must stay inert and unchanged in a spreadsheet. */
const NASTY: { text: string; prefix: boolean }[] = [
  { text: '=HYPERLINK("http://example.test","x")', prefix: true },
  { text: "+1+1", prefix: true },
  { text: "-2+3", prefix: true },
  { text: "@SUM(A1)", prefix: true },
  { text: "\t=1", prefix: true },
  { text: "\r=1", prefix: true },
  { text: "  =1", prefix: true },
  { text: "=cmd|' /C calc'!A0", prefix: true },
  { text: "＝1+1", prefix: true },
  { text: "＋1", prefix: true },
  { text: "－1", prefix: true },
  { text: "＠x", prefix: true },
  { text: "<script>alert(1)</script>", prefix: false },
  { text: 'a & b "c" \'d\'', prefix: false },
  { text: "_x000D_", prefix: false },
  { text: "before _x0041_ and _x005F_x000D_ after", prefix: false },
  { text: "ok \u0000\u0008\u000B\u000C\u001F end", prefix: false },
  { text: "lone \uD800 half", prefix: false },
  { text: "emoji 😀 and 👍", prefix: false },
  { text: "नमस्ते Devanagari", prefix: false },
  { text: "مرحبا Arabic", prefix: false },
  { text: "line one\nline two\r\nline three", prefix: false },
  { text: "5 years", prefix: false },
  { text: "-5 years", prefix: true },
  { text: "0012345", prefix: false },
  { text: "2026-12-10", prefix: false },
];

const LONG = "x".repeat(40_000);

function sheetOf(cells: Cell[]): Sheet {
  return { name: "Data", columns: [{ header: "Text", kind: "text" }, { header: "Long", kind: "long" }], rows: cells.map((c) => [c, c]), autoFilter: true };
}

describe("cells", () => {
  it("removes only what XML forbids and escapes the rest", () => {
    expect(cleanText("a\u0000b\u0008c\u000Bd\u000Ce\u001Ff￾g￿h")).toBe("abcdefgh");
    expect(cleanText("\t\n\r kept")).toBe("\t\n\r kept");
    expect(cleanText("x\uD800y\uDC00z")).toBe("xyz");
    expect(cleanText("😀")).toBe("😀");
    expect(xmlText('<a href="x">&</a>')).toBe("&lt;a href=&quot;x&quot;&gt;&amp;&lt;/a&gt;");
    expect(xmlText("_x000D_")).toBe("_x005F_x000D_");
    expect(xmlText("a\rb")).toBe("a&#13;b");
  });

  it("marks exactly the texts that could become formulas", () => {
    for (const n of NASTY) expect([n.text, needsQuotePrefix(cleanText(n.text))]).toEqual([n.text, n.prefix]);
    expect(needsQuotePrefix("a=b")).toBe(false);
    expect(needsQuotePrefix("")).toBe(false);
  });

  it("cuts a text over the cell limit with a visible marker", () => {
    expect(capText("short")).toEqual({ text: "short", cut: false });
    const c = capText(LONG);
    expect(c.cut).toBe(true);
    expect(c.text.endsWith(CUT_MARKER)).toBe(true);
    expect(c.text.length).toBeLessThanOrEqual(CELL_LIMIT);
    // a surrogate pair is never split
    const pairs = capText("😀".repeat(20_000)).text.replace(CUT_MARKER, "");
    expect(pairs.length % 2).toBe(0);
  });

  it("turns days and instants into serials, the instants in India time", () => {
    expect(dateSerial("2025-01-01")).toBe(45658);
    expect(dateSerial("2026-12-10")).toBe(46366);
    expect(dateSerial("1900-03-01")).toBe(61);
    expect(dateSerial("2026-02-30")).toBeNull();
    expect(dateSerial("10 Dec 2026")).toBeNull();
    // 18:30 UTC on 9 Dec is midnight IST on 10 Dec; a second earlier is still 9 Dec
    expect(istSerial("2026-12-09T18:30:00Z")).toBe(46366);
    const before = istSerial("2026-12-09T18:29:59Z")!;
    expect(Math.floor(before)).toBe(46365);
    expect(Math.round((before - 46365) * 86400)).toBe(23 * 3600 + 59 * 60 + 59);
    expect(istSerial("2026-12-10T14:32:00+05:30")).toBeCloseTo(46366 + (14 * 60 + 32) / 1440, 9);
    expect(istSerial("not a time")).toBeNull();
    // only real ISO timestamps: nothing Date.parse would guess at
    for (const bad of ["2", "2026", "2026-12-09", "Dec 9 2026 18:30", "2026-12-09T18:30:00", "2026-13-01T00:00:00Z", "2026-02-30T00:00:00Z", "2026-12-09T24:00:00Z"]) {
      expect([bad, istSerial(bad)]).toEqual([bad, null]);
    }
    expect(istSerial("2026-12-09T18:30:00.123456+00:00")).toBeCloseTo(46366, 5);
    expect(istSerial("2026-12-09 18:30:00+00")).toBe(46366);
    expect(istSerial("2026-12-10T00:00:00+05:30")).toBe(46366);
    // before 1 Mar 1900 a serial would be a day off: not a date then
    expect(dateSerial("1900-02-28")).toBeNull();
  });
});

describe("sheet names", () => {
  it("refuses names a spreadsheet would reject", () => {
    for (const bad of ["", "x".repeat(32), "a/b", "a\\b", "a?", "a*", "a:b", "[a]", "'a", "a'", " a"]) expect(() => checkSheetName(bad)).toThrow();
    expect(() => checkSheetName("x".repeat(31))).not.toThrow();
  });
});

describe("workbook", () => {
  it("writes every text as an inline string, unchanged but for forbidden characters, never as a formula", async () => {
    const cells: Cell[] = [...NASTY.map((n) => n.text), LONG, "", null];
    const book = await readXlsx(await workbookBytes([sheetOf(cells)]));
    const s = book.sheets[0]!;
    NASTY.forEach((n, i) => {
      for (const col of ["A", "B"]) {
        const c = s.rows.get(i + 2)!.get(col)!;
        expect(c.type).toBe("inlineStr");
        expect(c.text).toBe(cleanText(n.text));
        expect([n.text, book.styles[c.style]!.quotePrefix]).toEqual([n.text, n.prefix]);
      }
    });
    // the long column wraps, the short one does not
    expect(book.styles[s.rows.get(2)!.get("B")!.style]!.wrap).toBe(true);
    expect(book.styles[s.rows.get(2)!.get("A")!.style]!.wrap).toBe(false);
    // the 40,000-character text is cut with the marker
    const long = s.rows.get(NASTY.length + 2)!.get("A")!;
    expect(long.text!.length).toBeLessThanOrEqual(CELL_LIMIT);
    expect(long.text!.endsWith(CUT_MARKER)).toBe(true);
    // an empty text and null are empty cells
    expect(s.rows.get(NASTY.length + 3)!.size).toBe(0);
    expect(s.rows.get(NASTY.length + 4)!.size).toBe(0);
    // nothing that evaluates, links or shares strings anywhere in the file
    const all = [...book.files.values()].join("\n");
    for (const bad of ["<f>", "<f ", 't="str"', 't="e"', "sharedStrings", "hyperlink", "externalLink", "vbaProject", "ddeLink"]) {
      expect(all.includes(bad), bad).toBe(false);
    }
    expect([...book.files.keys()]).toEqual([
      "[Content_Types].xml",
      "_rels/.rels",
      "xl/workbook.xml",
      "xl/_rels/workbook.xml.rels",
      "xl/styles.xml",
      "xl/worksheets/sheet1.xml",
    ]);
  });

  it("counts the cells it will cut", () => {
    expect(cutCells([sheetOf(["a", LONG, "\u0000".repeat(40_000)])])).toEqual([{ sheet: "Data", count: 2 }]);
  });

  it("writes days, instants and numbers as typed cells, and the header frozen with a filter", async () => {
    const sheets: Sheet[] = [
      { name: "About this export", columns: [{ header: "Field", kind: "label" }, { header: "Value", kind: "long" }], rows: [["Rows", 12345]], autoFilter: false },
      {
        name: "Leads",
        columns: [
          { header: "Day", kind: "date" },
          { header: "When (IST)", kind: "datetime" },
          { header: "Count", kind: "int" },
          { header: "Minutes", kind: "decimal" },
          { header: "Name", kind: "text" },
        ],
        rows: [
          [{ date: "2026-12-10" }, { at: "2026-12-09T18:30:00Z" }, 1234, 12.5, "Advisor 12"],
          [{ date: null }, { at: null }, null, null, "-2 days"],
          [{ date: "10 Dec 2026" }, { at: "2" }, null, null, null],
        ],
        autoFilter: true,
      },
    ];
    const book = await readXlsx(await workbookBytes(sheets, { activeSheet: 1 }));
    expect(book.sheets.map((s) => s.name)).toEqual(["About this export", "Leads"]);
    expect(book.activeTab).toBe(1);
    const leads = book.sheets[1]!;
    const r2 = leads.rows.get(2)!;
    expect(r2.get("A")).toMatchObject({ type: "n", num: 46366 });
    expect(book.styles[r2.get("A")!.style]!.numFmtId).toBe(164);
    expect(r2.get("B")!.num).toBe(46366);
    expect(book.styles[r2.get("B")!.style]!.numFmtId).toBe(165);
    expect(book.styles[r2.get("C")!.style]!.numFmtId).toBe(3);
    expect(r2.get("D")!.num).toBe(12.5);
    expect(book.styles[r2.get("D")!.style]!.numFmtId).toBe(166);
    // a missing day is an empty cell, never text; a text like "-2 days" stays text
    expect(leads.rows.get(3)!.has("A")).toBe(false);
    expect(leads.rows.get(3)!.get("E")).toMatchObject({ type: "inlineStr", text: "-2 days" });
    // a day or an instant that is not a real one stays the text it was, never a guessed date
    expect(leads.rows.get(4)!.get("A")).toMatchObject({ type: "inlineStr", text: "10 Dec 2026" });
    expect(leads.rows.get(4)!.get("B")).toMatchObject({ type: "inlineStr", text: "2" });
    // the header row: bold, frozen, with a filter over the table and its defined name
    const header = leads.rows.get(1)!;
    expect([...header.values()].map((c) => c.text)).toEqual(["Day", "When (IST)", "Count", "Minutes", "Name"]);
    expect(book.styles[header.get("A")!.style]!.bold).toBe(true);
    expect(leads.xml).toContain('<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>');
    expect(leads.xml).toContain('<autoFilter ref="A1:E4"/>');
    expect(leads.xml).toMatch(/<cols>(<col [^>]+\/>){5}<\/cols>/);
    expect(leads.xml).toContain('tabSelected="1"');
    expect(book.files.get("xl/workbook.xml")).toContain(`<definedName name="_xlnm._FilterDatabase" localSheetId="1" hidden="1">'Leads'!$A$1:$E$4</definedName>`);
    // no filter on the About sheet, its labels bold, its number a number
    const about = book.sheets[0]!;
    expect(about.xml).not.toContain("autoFilter");
    expect(book.styles[about.rows.get(2)!.get("A")!.style]!.bold).toBe(true);
    expect(about.rows.get(2)!.get("B")).toMatchObject({ type: "n", num: 12345 });
  });

  it("stops between chunks when cancelled", async () => {
    const c = new AbortController();
    c.abort();
    await expect(workbookBytes([sheetOf(["a"])], { signal: c.signal })).rejects.toMatchObject({ name: "AbortError" });
  });

  it("writes a valid file without compression too", async () => {
    const book = await readXlsx(await workbookBytes([sheetOf(["=1"])], { compress: false }));
    expect(book.sheets[0]!.rows.get(2)!.get("A")!.text).toBe("=1");
  });
});
