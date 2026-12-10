/**
 * A small XLSX (SpreadsheetML) writer: fixed sheets of typed columns, written as plain XML parts
 * in a zip. It only ever writes values:
 *  - text only as inline strings (never a formula, never shared strings, hyperlinks, external
 *    links or macros), with the "quote prefix" style when the text could be taken for a formula
 *    (cells.ts needsQuotePrefix) and the text itself unchanged;
 *  - numbers only from numbers, dates only from { date } / { at } values (never parsed from text);
 *  - characters XML forbids removed, a text over a cell's limit cut with a visible marker.
 * Sheet XML is made in chunks of rows with a pause between them, so the page stays responsive
 * while a large file is built (no Web Worker: the site's content policy allows none).
 */
import { CELL_LIMIT, capText, cleanText, colName, dateSerial, istSerial, needsQuotePrefix, xmlText } from "./cells";
import { joinParts, ZipWriter } from "./zip";

export const XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

/**
 * text: short text; long: wrapped text of a fixed width (quotes, summaries); label: bold text
 * (the field names of a two-column sheet); date / datetime: from { date } / { at } values;
 * int: whole numbers with a thousands separator; decimal: one decimal place (minutes).
 */
export type ColumnKind = "text" | "long" | "label" | "date" | "datetime" | "int" | "decimal";

export interface Column {
  header: string;
  kind: ColumnKind;
  /** characters; by default from the kind (text: from the longest value, 10 to 60) */
  width?: number;
}

/** A cell: text, a number, a day ("YYYY-MM-DD") or an instant (ISO timestamp), or empty. */
export type Cell = string | number | null | undefined | { date: string | null } | { at: string | null };

export interface Sheet {
  name: string;
  columns: Column[];
  rows: readonly (readonly Cell[])[];
  /** keep the header row in view (default true) */
  freezeHeader?: boolean;
  /** a filter button on each header (data sheets) */
  autoFilter?: boolean;
}

export interface WriteOptions {
  /** the sheet the file opens on (index); default 0 */
  activeSheet?: number;
  /** checked between chunks of rows */
  signal?: AbortSignal;
  /** rows per chunk of XML (default 1,000) */
  chunkRows?: number;
  /** deflate the parts (default: when the browser can) */
  compress?: boolean;
}

// Style ids of styles.xml (cellXfs), in order.
const S = {
  plain: 0,
  header: 1,
  text: 2,
  textQ: 3,
  long: 4,
  longQ: 5,
  date: 6,
  datetime: 7,
  int: 8,
  decimal: 9,
  label: 10,
} as const;

const NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main";
const NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships";
const XML_HEAD = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n';

/** Refuses a sheet name a spreadsheet program would reject. Sheet names are fixed constants. */
export function checkSheetName(name: string): void {
  if (!name || name.length > 31 || /[[\]:*?/\\]/.test(name) || /^'|'$/.test(name) || name !== name.trim()) {
    throw new Error(`invalid sheet name: ${name}`);
  }
}

/** How many cells of each sheet will be cut at the cell limit (for the About sheet's note). */
export function cutCells(sheets: readonly Sheet[]): { sheet: string; count: number }[] {
  const out: { sheet: string; count: number }[] = [];
  for (const s of sheets) {
    let n = 0;
    for (const row of s.rows) for (const c of row) if (typeof c === "string" && c.length > CELL_LIMIT && cleanText(c).length > CELL_LIMIT) n += 1;
    if (n) out.push({ sheet: s.name, count: n });
  }
  return out;
}

function isDate(c: Cell): c is { date: string | null } {
  return typeof c === "object" && c !== null && "date" in c;
}

function isAt(c: Cell): c is { at: string | null } {
  return typeof c === "object" && c !== null && "at" in c;
}

function textCell(ref: string, raw: string, kind: ColumnKind): string {
  const { text } = capText(cleanText(raw));
  if (!text) return "";
  const q = needsQuotePrefix(text);
  const s = kind === "long" ? (q ? S.longQ : S.long) : kind === "label" && !q ? S.label : q ? S.textQ : S.text;
  return `<c r="${ref}" t="inlineStr" s="${s}"><is><t xml:space="preserve">${xmlText(text)}</t></is></c>`;
}

function numCell(ref: string, n: number, style: number): string {
  return Number.isFinite(n) ? `<c r="${ref}" s="${style}"><v>${n}</v></c>` : "";
}

/** One cell's XML ("" for an empty cell). */
export function cellXml(ref: string, c: Cell, kind: ColumnKind): string {
  if (c == null) return "";
  if (typeof c === "string") return textCell(ref, c, kind);
  if (typeof c === "number") {
    const style = kind === "decimal" ? S.decimal : Number.isInteger(c) ? S.int : S.plain;
    return numCell(ref, c, style);
  }
  // a day or an instant that is not a real one is written as the text it is, never as a guessed date
  if (isDate(c)) {
    if (typeof c.date !== "string" || !c.date) return "";
    const v = dateSerial(c.date);
    return v == null ? textCell(ref, c.date, "text") : numCell(ref, v, S.date);
  }
  if (isAt(c)) {
    if (typeof c.at !== "string" || !c.at) return "";
    const v = istSerial(c.at);
    return v == null ? textCell(ref, c.at, "text") : numCell(ref, v, S.datetime);
  }
  return "";
}

function cellLength(c: Cell): number {
  if (typeof c === "string") return Math.min(c.length, 200);
  if (typeof c === "number") return String(c).length;
  return 0;
}

function widths(sheet: Sheet): number[] {
  return sheet.columns.map((col, i) => {
    if (col.width) return col.width;
    switch (col.kind) {
      case "long":
        return 60;
      case "date":
        return 12;
      case "datetime":
        return 17;
      case "int":
      case "decimal":
        return Math.max(10, Math.min(30, col.header.length + 2));
      default: {
        let longest = col.header.length;
        const n = Math.min(sheet.rows.length, 2000);
        for (let r = 0; r < n; r++) longest = Math.max(longest, cellLength(sheet.rows[r]?.[i]));
        return Math.min(60, Math.max(10, longest + 2));
      }
    }
  });
}

function sheetName(name: string): string {
  return `'${name}'`;
}

function lastRef(sheet: Sheet): string {
  return `${colName(Math.max(sheet.columns.length, 1) - 1)}${sheet.rows.length + 1}`;
}

/** "T5001" as "$T$5001". */
function absRef(ref: string): string {
  return ref.replace(/^([A-Z]+)(\d+)$/, "$$$1$$$2");
}

const yieldNow = () => new Promise<void>((resolve) => setTimeout(resolve, 0));

function abortError(): DOMException {
  return new DOMException("The export was cancelled.", "AbortError");
}

async function* sheetChunks(sheet: Sheet, selected: boolean, opts: WriteOptions): AsyncGenerator<Uint8Array> {
  const enc = new TextEncoder();
  const freeze = sheet.freezeHeader ?? true;
  const cols = widths(sheet)
    .map((w, i) => `<col min="${i + 1}" max="${i + 1}" width="${w}" customWidth="1"/>`)
    .join("");
  const pane = freeze
    ? '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/><selection pane="bottomLeft" activeCell="A2" sqref="A2"/>'
    : "";
  let head = `${XML_HEAD}<worksheet xmlns="${NS}" xmlns:r="${NS_R}"><dimension ref="A1:${lastRef(sheet)}"/>`;
  head += `<sheetViews><sheetView workbookViewId="0"${selected ? ' tabSelected="1"' : ""}>${pane}</sheetView></sheetViews>`;
  head += `<sheetFormatPr defaultRowHeight="15"/><cols>${cols}</cols><sheetData>`;
  head += `<row r="1">${sheet.columns
    .map((c, i) => `<c r="${colName(i)}1" t="inlineStr" s="${S.header}"><is><t xml:space="preserve">${xmlText(cleanText(c.header))}</t></is></c>`)
    .join("")}</row>`;
  yield enc.encode(head);

  const step = Math.max(1, opts.chunkRows ?? 1000);
  const letters = sheet.columns.map((_, i) => colName(i));
  for (let start = 0; start < sheet.rows.length; start += step) {
    await yieldNow();
    if (opts.signal?.aborted) throw abortError();
    let xml = "";
    const end = Math.min(sheet.rows.length, start + step);
    for (let r = start; r < end; r++) {
      const row = sheet.rows[r] ?? [];
      const n = r + 2;
      let cells = "";
      for (let i = 0; i < sheet.columns.length; i++) cells += cellXml(`${letters[i]}${n}`, row[i], sheet.columns[i]!.kind);
      xml += `<row r="${n}">${cells}</row>`;
    }
    yield enc.encode(xml);
  }
  let tail = "</sheetData>";
  if (sheet.autoFilter) tail += `<autoFilter ref="A1:${lastRef(sheet)}"/>`;
  tail += "</worksheet>";
  yield enc.encode(tail);
}

const STYLES = `${XML_HEAD}<styleSheet xmlns="${NS}">
<numFmts count="3"><numFmt numFmtId="164" formatCode="d mmm yyyy"/><numFmt numFmtId="165" formatCode="d mmm yyyy hh:mm"/><numFmt numFmtId="166" formatCode="0.0"/></numFmts>
<fonts count="2"><font><sz val="11"/><name val="Calibri"/><family val="2"/></font><font><b/><sz val="11"/><name val="Calibri"/><family val="2"/></font></fonts>
<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill><fill><patternFill patternType="solid"><fgColor rgb="FFEEF0F3"/><bgColor indexed="64"/></patternFill></fill></fills>
<borders count="2"><border><left/><right/><top/><bottom/><diagonal/></border><border><left/><right/><top/><bottom style="thin"><color rgb="FF8A9099"/></bottom><diagonal/></border></borders>
<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
<cellXfs count="11">
<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1" quotePrefix="1"><alignment vertical="top"/></xf>
<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="49" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1" quotePrefix="1"><alignment vertical="top" wrapText="1"/></xf>
<xf numFmtId="164" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf numFmtId="165" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf numFmtId="3" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf numFmtId="166" fontId="0" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyAlignment="1"><alignment vertical="top"/></xf>
<xf numFmtId="49" fontId="1" fillId="0" borderId="0" xfId="0" applyNumberFormat="1" applyFont="1" applyAlignment="1"><alignment vertical="top"/></xf>
</cellXfs>
<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
<dxfs count="0"/><tableStyles count="0" defaultTableStyle="TableStyleMedium2" defaultPivotStyle="PivotStyleLight16"/>
</styleSheet>`.replace(/>\n</g, "><");

function contentTypes(n: number): string {
  let s = `${XML_HEAD}<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">`;
  s += '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>';
  s += '<Default Extension="xml" ContentType="application/xml"/>';
  s += '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>';
  s += '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>';
  for (let i = 1; i <= n; i++) {
    s += `<Override PartName="/xl/worksheets/sheet${i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>`;
  }
  return `${s}</Types>`;
}

const ROOT_RELS = `${XML_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>`;

function workbookRels(n: number): string {
  let s = `${XML_HEAD}<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">`;
  for (let i = 1; i <= n; i++) {
    s += `<Relationship Id="rId${i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet${i}.xml"/>`;
  }
  s += `<Relationship Id="rId${n + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>`;
  return `${s}</Relationships>`;
}

function workbookXml(sheets: readonly Sheet[], active: number): string {
  let s = `${XML_HEAD}<workbook xmlns="${NS}" xmlns:r="${NS_R}">`;
  s += `<bookViews><workbookView activeTab="${active}"/></bookViews><sheets>`;
  sheets.forEach((sh, i) => {
    s += `<sheet name="${xmlText(sh.name)}" sheetId="${i + 1}" r:id="rId${i + 1}"/>`;
  });
  s += "</sheets>";
  const names = sheets
    .map((sh, i) =>
      sh.autoFilter
        ? `<definedName name="_xlnm._FilterDatabase" localSheetId="${i}" hidden="1">${xmlText(sheetName(sh.name))}!$A$1:${absRef(lastRef(sh))}</definedName>`
        : "",
    )
    .join("");
  if (names) s += `<definedNames>${names}</definedNames>`;
  return `${s}</workbook>`;
}

function one(text: string): Uint8Array[] {
  return [new TextEncoder().encode(text)];
}

/** The workbook file as byte parts. */
export async function workbookParts(sheets: readonly Sheet[], opts: WriteOptions = {}): Promise<Uint8Array[]> {
  if (!sheets.length) throw new Error("a workbook needs a sheet");
  const seen = new Set<string>();
  for (const s of sheets) {
    checkSheetName(s.name);
    const k = s.name.toLowerCase();
    if (seen.has(k)) throw new Error(`duplicate sheet name: ${s.name}`);
    seen.add(k);
    if (!s.columns.length) throw new Error(`sheet without columns: ${s.name}`);
  }
  const active = Math.min(Math.max(opts.activeSheet ?? 0, 0), sheets.length - 1);
  const zip = new ZipWriter(opts.compress == null ? {} : { compress: opts.compress });
  await zip.add("[Content_Types].xml", one(contentTypes(sheets.length)));
  await zip.add("_rels/.rels", one(ROOT_RELS));
  await zip.add("xl/workbook.xml", one(workbookXml(sheets, active)));
  await zip.add("xl/_rels/workbook.xml.rels", one(workbookRels(sheets.length)));
  await zip.add("xl/styles.xml", one(STYLES));
  for (let i = 0; i < sheets.length; i++) {
    if (opts.signal?.aborted) throw abortError();
    await zip.add(`xl/worksheets/sheet${i + 1}.xml`, sheetChunks(sheets[i]!, i === active, opts));
  }
  return zip.finish();
}

/** The workbook file, ready to download. */
export async function writeWorkbook(sheets: readonly Sheet[], opts: WriteOptions = {}): Promise<Blob> {
  return new Blob(await workbookParts(sheets, opts), { type: XLSX_TYPE });
}

/** The workbook file in one byte array (tests). */
export async function workbookBytes(sheets: readonly Sheet[], opts: WriteOptions = {}): Promise<Uint8Array> {
  return joinParts(await workbookParts(sheets, opts));
}
