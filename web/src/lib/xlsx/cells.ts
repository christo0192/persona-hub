/**
 * Cell values for the workbook writer: text made safe for XML and for spreadsheet programs, and
 * dates as spreadsheet serial numbers. Pure functions, no DOM.
 */

/** Excel's limit on the characters in one cell. */
export const CELL_LIMIT = 32767;
/** Where a longer text is cut, before the marker. */
export const CUT_AT = 32700;
export const CUT_MARKER = " [cut]";

/** Characters XML 1.0 does not allow, and UTF-16 halves without their other half. */
// eslint-disable-next-line no-control-regex -- matching control characters is the point
const FORBIDDEN = /[\u0000-\u0008\u000B\u000C\u000E-\u001F￾￿]|[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/g;

/** Removes the characters a workbook cannot hold. Everything else is kept as it is. */
export function cleanText(s: string): string {
  return s.replace(FORBIDDEN, "");
}

/**
 * Text as XML character data for a spreadsheet cell: the escapes of XML, a carriage return as a
 * character reference (a literal one would be read back as a line feed), and a literal "_xHHHH_"
 * written as "_x005F_xHHHH_" so a spreadsheet program does not decode it as a character.
 * Call cleanText first.
 */
export function xmlText(s: string): string {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/\r/g, "&#13;")
    .replace(/_(?=x[0-9A-Fa-f]{4}_)/g, "_x005F_");
}

/**
 * True when a spreadsheet program could take the text for a formula once someone edits the cell:
 * it starts (after any spaces) with = + - @ or their full-width forms, or with a tab or a
 * carriage return. Such cells get the "quote prefix" style; the text itself is never changed.
 */
export function needsQuotePrefix(s: string): boolean {
  return /^[\t\r]/.test(s) || /^\s*[=+\-@＝＋－＠]/.test(s);
}

/** Cuts a text longer than a cell holds, with a visible marker; `cut` says whether it did. */
export function capText(s: string): { text: string; cut: boolean } {
  if (s.length <= CELL_LIMIT) return { text: s, cut: false };
  let end = CUT_AT;
  // never split a surrogate pair
  const last = s.charCodeAt(end - 1);
  if (last >= 0xd800 && last <= 0xdbff) end -= 1;
  return { text: s.slice(0, end) + CUT_MARKER, cut: true };
}

const DAY_MS = 86_400_000;
const EPOCH_1899 = Date.UTC(1899, 11, 30);
const IST_OFFSET_MS = (5 * 60 + 30) * 60_000;

/** Spreadsheet serials are right from 1 Mar 1900 (earlier ones carry the 1900 leap-year quirk). */
const FIRST_SAFE_DAY = Date.UTC(1900, 2, 1);

/**
 * "YYYY-MM-DD" as a spreadsheet date serial (days since 30 Dec 1899); null when not a real date
 * (or before 1 Mar 1900).
 */
export function dateSerial(iso: string): number | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso);
  if (!m) return null;
  const y = Number(m[1]);
  const mo = Number(m[2]);
  const d = Number(m[3]);
  const t = Date.UTC(y, mo - 1, d);
  const back = new Date(t);
  if (back.getUTCFullYear() !== y || back.getUTCMonth() !== mo - 1 || back.getUTCDate() !== d) return null;
  if (t < FIRST_SAFE_DAY) return null;
  return Math.round((t - EPOCH_1899) / DAY_MS);
}

/** An ISO 8601 timestamp with a time and an offset, as the API sends them (seconds and fraction optional). */
const ISO_TIMESTAMP = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}(?::?\d{2})?)$/;

/**
 * A timestamp (ISO with offset) as a spreadsheet date-time serial in India time: the instant plus
 * 5 h 30 min, to the second. Spreadsheets have no time zones; the column header says "(IST)".
 * Only a real ISO timestamp is read; anything else is null (never a guessed date).
 */
export function istSerial(iso: string): number | null {
  const m = ISO_TIMESTAMP.exec(iso);
  if (!m || dateSerial(`${m[1]}-${m[2]}-${m[3]}`) == null) return null;
  if (Number(m[4]) > 23 || Number(m[5]) > 59 || Number(m[6] ?? 0) > 59) return null;
  // the form every JavaScript engine reads: "T" between day and time, the offset as +hh:mm
  const t = Date.parse(iso.replace(" ", "T").replace(/([+-]\d{2})(\d{2})?$/, (_, h: string, mm?: string) => `${h}:${mm ?? "00"}`));
  if (Number.isNaN(t)) return null;
  const secs = Math.round((t + IST_OFFSET_MS - EPOCH_1899) / 1000);
  return secs / 86_400;
}

/** Column letters: 0 = A, 25 = Z, 26 = AA. */
export function colName(i: number): string {
  let n = i + 1;
  let s = "";
  while (n > 0) {
    const r = (n - 1) % 26;
    s = String.fromCharCode(65 + r) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}
