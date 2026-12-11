/**
 * A small reader for the workbooks the app writes, for tests only: the zip's central directory,
 * then the XML parts read with regular expressions (the writer's own fixed shapes). Inflating is
 * left to the caller (Node's zlib in the browser tests, DecompressionStream in unit tests).
 */

export interface ZipEntry {
  name: string;
  method: number;
  crc: number;
  size: number;
  data: Uint8Array;
  /** the local header's general-purpose flags */
  flags: number;
}

/** The entries of a zip, from its central directory. */
export function zipEntries(bytes: Uint8Array): ZipEntry[] {
  const v = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  let end = -1;
  for (let i = bytes.length - 22; i >= 0; i--) {
    if (v.getUint32(i, true) === 0x06054b50) {
      end = i;
      break;
    }
  }
  if (end < 0) throw new Error("no end of central directory");
  const count = v.getUint16(end + 10, true);
  let at = v.getUint32(end + 16, true);
  const out: ZipEntry[] = [];
  const dec = new TextDecoder();
  for (let n = 0; n < count; n++) {
    if (v.getUint32(at, true) !== 0x02014b50) throw new Error("bad central directory entry");
    const method = v.getUint16(at + 10, true);
    const crc = v.getUint32(at + 16, true);
    const csize = v.getUint32(at + 20, true);
    const size = v.getUint32(at + 24, true);
    const nameLen = v.getUint16(at + 28, true);
    const extraLen = v.getUint16(at + 30, true);
    const commentLen = v.getUint16(at + 32, true);
    const offset = v.getUint32(at + 42, true);
    const name = dec.decode(bytes.subarray(at + 46, at + 46 + nameLen));
    if (v.getUint32(offset, true) !== 0x04034b50) throw new Error(`bad local header for ${name}`);
    const flags = v.getUint16(offset + 6, true);
    const lName = v.getUint16(offset + 26, true);
    const lExtra = v.getUint16(offset + 28, true);
    const start = offset + 30 + lName + lExtra;
    out.push({ name, method, crc, size, data: bytes.subarray(start, start + csize), flags });
    at += 46 + nameLen + extraLen + commentLen;
  }
  return out;
}

/** Inflates every entry with DecompressionStream (unit tests). */
export async function unzip(bytes: Uint8Array): Promise<Map<string, string>> {
  const out = new Map<string, string>();
  const dec = new TextDecoder();
  for (const e of zipEntries(bytes)) {
    if (e.method === 0) {
      out.set(e.name, dec.decode(e.data));
      continue;
    }
    const ds = new DecompressionStream("deflate-raw");
    const w = ds.writable.getWriter();
    void w.write(e.data);
    void w.close();
    const buf = await new Response(ds.readable).arrayBuffer();
    out.set(e.name, dec.decode(buf));
  }
  return out;
}

/** XML character data back to text, then the spreadsheet "_xHHHH_" escapes. */
export function decodeText(xml: string): string {
  const plain = xml.replace(/&(#x[0-9A-Fa-f]+|#\d+|amp|lt|gt|quot|apos);/g, (_, e: string) => {
    if (e === "amp") return "&";
    if (e === "lt") return "<";
    if (e === "gt") return ">";
    if (e === "quot") return '"';
    if (e === "apos") return "'";
    const code = e.startsWith("#x") ? parseInt(e.slice(2), 16) : parseInt(e.slice(1), 10);
    return String.fromCodePoint(code);
  });
  return plain.replace(/_x([0-9A-Fa-f]{4})_/g, (_, h: string) => String.fromCharCode(parseInt(h, 16)));
}

export interface ReadCell {
  ref: string;
  /** "inlineStr" for text, "n" for a number */
  type: string;
  style: number;
  text: string | null;
  num: number | null;
  /** the raw XML of the cell */
  xml: string;
}

export interface ReadSheet {
  name: string;
  xml: string;
  /** rows by row number (1 = header), cells by column letter */
  rows: Map<number, Map<string, ReadCell>>;
}

export interface ReadStyle {
  numFmtId: number;
  quotePrefix: boolean;
  wrap: boolean;
  bold: boolean;
}

export interface ReadBook {
  files: Map<string, string>;
  sheets: ReadSheet[];
  styles: ReadStyle[];
  activeTab: number;
}

function attr(xml: string, name: string): string | null {
  return new RegExp(`\\b${name}="([^"]*)"`).exec(xml)?.[1] ?? null;
}

export function readSheetXml(name: string, xml: string): ReadSheet {
  const rows = new Map<number, Map<string, ReadCell>>();
  for (const rm of xml.matchAll(/<row\b([^>]*)>([\s\S]*?)<\/row>/g)) {
    const r = Number(attr(rm[1] ?? "", "r"));
    const cells = new Map<string, ReadCell>();
    for (const cm of (rm[2] ?? "").matchAll(/<c\b([^>]*?)(?:\/>|>([\s\S]*?)<\/c>)/g)) {
      const a = cm[1] ?? "";
      const inner = cm[2] ?? "";
      const ref = attr(a, "r") ?? "";
      const type = attr(a, "t") ?? "n";
      const t = /<t(?:\s[^>]*)?>([\s\S]*?)<\/t>/.exec(inner)?.[1];
      const v = /<v>([\s\S]*?)<\/v>/.exec(inner)?.[1];
      cells.set(ref.replace(/\d+$/, ""), {
        ref,
        type,
        style: Number(attr(a, "s") ?? 0),
        text: t != null ? decodeText(t) : null,
        num: v != null ? Number(v) : null,
        xml: cm[0],
      });
    }
    rows.set(r, cells);
  }
  return { name, xml, rows };
}

export function readBook(files: Map<string, string>): ReadBook {
  const wb = files.get("xl/workbook.xml") ?? "";
  const rels = files.get("xl/_rels/workbook.xml.rels") ?? "";
  const target = new Map<string, string>();
  for (const m of rels.matchAll(/<Relationship\b([^>]*)\/>/g)) target.set(attr(m[1] ?? "", "Id") ?? "", attr(m[1] ?? "", "Target") ?? "");
  const sheets: ReadSheet[] = [];
  for (const m of wb.matchAll(/<sheet\b([^>]*)\/>/g)) {
    const a = m[1] ?? "";
    const name = decodeText(attr(a, "name") ?? "");
    const part = `xl/${target.get(attr(a, "r:id") ?? "") ?? ""}`;
    sheets.push(readSheetXml(name, files.get(part) ?? ""));
  }
  const stylesXml = files.get("xl/styles.xml") ?? "";
  const fonts = [...(/<fonts\b[^>]*>([\s\S]*?)<\/fonts>/.exec(stylesXml)?.[1] ?? "").matchAll(/<font>([\s\S]*?)<\/font>/g)].map((f) => /<b\/>/.test(f[1] ?? ""));
  const xfs = /<cellXfs\b[^>]*>([\s\S]*?)<\/cellXfs>/.exec(stylesXml)?.[1] ?? "";
  const styles = [...xfs.matchAll(/<xf\b([^>]*?)(?:\/>|>([\s\S]*?)<\/xf>)/g)].map((x) => ({
    numFmtId: Number(attr(x[1] ?? "", "numFmtId") ?? 0),
    quotePrefix: attr(x[1] ?? "", "quotePrefix") === "1",
    wrap: /wrapText="1"/.test(x[2] ?? ""),
    bold: fonts[Number(attr(x[1] ?? "", "fontId") ?? 0)] ?? false,
  }));
  return { files, sheets, styles, activeTab: Number(attr(wb, "activeTab") ?? 0) };
}

export async function readXlsx(bytes: Uint8Array): Promise<ReadBook> {
  return readBook(await unzip(bytes));
}

/** A sheet's rows as plain values (text, number or null), header row first, in row order. */
export function sheetValues(s: ReadSheet, columns: number): (string | number | null)[][] {
  const letters = Array.from({ length: columns }, (_, i) => colLetters(i));
  return [...s.rows.keys()]
    .sort((a, b) => a - b)
    .map((r) => letters.map((l) => {
      const c = s.rows.get(r)?.get(l);
      return c ? (c.text ?? c.num) : null;
    }));
}

export function colLetters(i: number): string {
  let n = i + 1;
  let s = "";
  while (n > 0) {
    const r = (n - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

/** Blob to bytes in a test (jsdom's Blob may lack arrayBuffer()). */
export async function blobBytes(b: Blob): Promise<Uint8Array> {
  if (typeof b.arrayBuffer === "function") return new Uint8Array(await b.arrayBuffer());
  return new Uint8Array(
    await new Promise<ArrayBuffer>((resolve, reject) => {
      const r = new FileReader();
      r.onload = () => resolve(r.result as ArrayBuffer);
      r.onerror = () => reject(r.error);
      r.readAsArrayBuffer(b);
    }),
  );
}
