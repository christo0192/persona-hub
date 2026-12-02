// The Cloudflare Pages files of the build: public/_headers (with the Supabase origin filled in
// at build time) and public/_redirects. Used by vite.config.ts (fills in the origin) and by
// scripts/serve-dist.mjs (serves a build with those headers for the CSP end-to-end run).

export const ORIGIN_PLACEHOLDER = "__SUPABASE_ORIGIN__";

const LOOPBACK = new Set(["127.0.0.1", "localhost", "[::1]"]);

/**
 * The origin (scheme://host[:port]) of VITE_SUPABASE_URL, or "" when it is not set. https only,
 * except http for a loopback address (the local dev stack). Throws on anything else.
 */
export function supabaseOrigin(url) {
  const raw = String(url ?? "").trim();
  if (!raw) return "";
  let u;
  try {
    u = new URL(raw);
  } catch {
    throw new Error("VITE_SUPABASE_URL is not a URL");
  }
  const loopback = LOOPBACK.has(u.hostname) || LOOPBACK.has(`[${u.hostname}]`);
  if (u.protocol !== "https:" && !(u.protocol === "http:" && loopback)) {
    throw new Error("VITE_SUPABASE_URL must be an https:// address");
  }
  if (u.username || u.password) throw new Error("VITE_SUPABASE_URL must not hold a user name or password");
  return u.origin;
}

/** The _headers text with the Supabase origin filled in (or the placeholder removed). */
export function renderHeaders(template, origin) {
  if (/[\s;,']/.test(origin)) throw new Error("the Supabase origin holds characters a CSP source cannot");
  const out = origin
    ? template.split(ORIGIN_PLACEHOLDER).join(origin)
    : template.split(` ${ORIGIN_PLACEHOLDER}`).join("").split(ORIGIN_PLACEHOLDER).join("");
  return out;
}

/** Cloudflare's _headers format: [{ pattern, headers: [[name, value], ...] }]. */
export function parseHeaders(text) {
  const rules = [];
  let current = null;
  for (const raw of text.split(/\r?\n/)) {
    if (!raw.trim() || raw.trimStart().startsWith("#")) continue;
    if (/^\s/.test(raw)) {
      if (!current) throw new Error(`header line before any path: ${raw.trim()}`);
      const i = raw.indexOf(":");
      if (i < 0) throw new Error(`header line without a colon: ${raw.trim()}`);
      current.headers.push([raw.slice(0, i).trim(), raw.slice(i + 1).trim()]);
    } else {
      current = { pattern: raw.trim(), headers: [] };
      rules.push(current);
    }
  }
  return rules;
}

function patternRegex(pattern) {
  const escaped = pattern
    .split("*")
    .map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&").replace(/:[A-Za-z]\w*/g, "[^/]+"))
    .join(".*");
  return new RegExp(`^${escaped}$`);
}

/** Headers for a path: every matching rule, in file order (later values of a name are joined). */
export function headersFor(rules, pathname) {
  const out = new Map();
  for (const rule of rules) {
    if (!patternRegex(rule.pattern).test(pathname)) continue;
    for (const [name, value] of rule.headers) {
      const key = name.toLowerCase();
      out.set(key, out.has(key) ? `${out.get(key)}, ${value}` : value);
    }
  }
  return out;
}

/** Cloudflare's _redirects format: [{ from, to, status }]. */
export function parseRedirects(text) {
  return text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("#"))
    .map((l) => {
      const [from, to, status] = l.split(/\s+/);
      return { from, to, status: Number(status ?? 302) };
    });
}

/** The first rule matching a path, or null. */
export function redirectFor(rules, pathname) {
  return rules.find((r) => patternRegex(r.from).test(pathname)) ?? null;
}
