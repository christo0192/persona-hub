/** Hands a built file to the browser as a download: a temporary link to an object URL, clicked once. */

/** A file name with only safe characters (letters, digits, spaces, dots, dashes, underscores). */
export function safeFileName(name: string): string {
  const cleaned = name.replace(/[^A-Za-z0-9 ._-]/g, "_").replace(/\s+/g, " ").trim();
  return cleaned || "Persona Hub export.xlsx";
}

/** How long the file stays readable after the click, so a slow "save as" dialog cannot lose it. */
export const KEEP_URL_MS = 60_000;

export function saveFile(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = safeFileName(name);
  a.rel = "noopener";
  a.style.display = "none";
  document.body.appendChild(a);
  try {
    a.click();
  } finally {
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), KEEP_URL_MS);
  }
}
