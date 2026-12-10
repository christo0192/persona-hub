/**
 * Reads a downloaded workbook in the browser tests: the zip through Node's zlib, the XML parts
 * through the test reader (src/test/xlsxRead.ts). No spreadsheet library.
 */
import { readFileSync } from "node:fs";
import { inflateRawSync } from "node:zlib";
import { readBook, zipEntries, type ReadBook } from "../src/test/xlsxRead";

/** Every entry of a zip, inflated with Node's zlib, as text. */
export function unzipSync(bytes: Uint8Array): Map<string, string> {
  const out = new Map<string, string>();
  for (const e of zipEntries(bytes)) {
    const raw = e.method === 8 ? inflateRawSync(e.data) : Buffer.from(e.data);
    out.set(e.name, raw.toString("utf-8"));
  }
  return out;
}

export function readXlsxFile(file: string): ReadBook {
  return readBook(unzipSync(new Uint8Array(readFileSync(file))));
}

export { sheetValues } from "../src/test/xlsxRead";
