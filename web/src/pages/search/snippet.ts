/**
 * api.search_leads wraps the matched words of a snippet in [[ and ]]. The snippet is shown as
 * plain text; only those markers become highlighting. Unbalanced markers are kept as text.
 */
export interface SnippetPart {
  text: string;
  hit: boolean;
}

export function snippetParts(snippet: string): SnippetPart[] {
  const out: SnippetPart[] = [];
  const push = (text: string, hit: boolean) => {
    if (!text) return;
    const last = out[out.length - 1];
    if (last && last.hit === hit) last.text += text;
    else out.push({ text, hit });
  };
  let rest = snippet;
  while (rest) {
    const open = rest.indexOf("[[");
    if (open < 0) break;
    const close = rest.indexOf("]]", open + 2);
    if (close < 0) break;
    push(rest.slice(0, open), false);
    push(rest.slice(open + 2, close), true);
    rest = rest.slice(close + 2);
  }
  push(rest, false);
  return out;
}

/** The query as the screen uses it: trimmed and at most 100 characters (the API's limit). */
export function cleanQuery(raw: string | null): string {
  return (raw ?? "").trim().slice(0, 100);
}

export const SEARCH_MIN_CHARS = 2;
