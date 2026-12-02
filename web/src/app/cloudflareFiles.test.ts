/**
 * public/_headers and public/_redirects, the Cloudflare Pages files of the build, and the
 * helpers that fill in the Supabase origin (scripts/headers.mjs).
 */
import headersFile from "../../public/_headers?raw";
import redirectsFile from "../../public/_redirects?raw";
import {
  ORIGIN_PLACEHOLDER,
  headersFor,
  parseHeaders,
  parseRedirects,
  redirectFor,
  renderHeaders,
  supabaseOrigin,
} from "../../scripts/headers.mjs";

function directives(csp: string): Map<string, string[]> {
  return new Map(
    csp
      .split(";")
      .map((d) => d.trim().split(/\s+/))
      .filter((p) => p[0])
      .map((p) => [p[0] as string, p.slice(1)]),
  );
}

describe("supabaseOrigin", () => {
  it("keeps the origin of an https project URL", () => {
    expect(supabaseOrigin("https://abcdefghij0123456789.supabase.co/")).toBe("https://abcdefghij0123456789.supabase.co");
    expect(supabaseOrigin("https://abcdefghij0123456789.supabase.co/rest/v1")).toBe("https://abcdefghij0123456789.supabase.co");
  });
  it("allows http only on a loopback address", () => {
    expect(supabaseOrigin("http://127.0.0.1:54330")).toBe("http://127.0.0.1:54330");
    expect(supabaseOrigin("http://localhost:54330")).toBe("http://localhost:54330");
    expect(() => supabaseOrigin("http://example.test")).toThrow(/https/);
  });
  it("is empty when unset and refuses junk", () => {
    expect(supabaseOrigin("")).toBe("");
    expect(supabaseOrigin(undefined)).toBe("");
    expect(() => supabaseOrigin("not a url")).toThrow();
    expect(() => supabaseOrigin("https://user:pw@example.test")).toThrow(/user name/);
    expect(() => supabaseOrigin("javascript:alert(1)")).toThrow();
  });
});

describe("public/_headers", () => {
  const rules = parseHeaders(headersFile);
  const all = headersFor(rules, "/leads/SYN-1");
  const csp = directives(all.get("content-security-policy") ?? "");

  it("has a strict Content-Security-Policy on every path", () => {
    expect(csp.get("default-src")).toEqual(["'none'"]);
    expect(csp.get("script-src")).toEqual(["'self'"]);
    expect(csp.get("style-src")).toEqual(["'self'"]);
    expect(csp.get("font-src")).toEqual(["'self'"]);
    expect(csp.get("img-src")).toEqual(["'self'", "data:"]);
    expect(csp.get("connect-src")).toEqual(["'self'", ORIGIN_PLACEHOLDER]);
    expect(csp.get("frame-ancestors")).toEqual(["'none'"]);
    expect(csp.get("base-uri")).toEqual(["'none'"]);
    expect(csp.get("object-src")).toEqual(["'none'"]);
    expect(headersFile).not.toMatch(/unsafe-|\*\.|https:\s|wss:/);
  });

  it("sets the other security headers", () => {
    expect(all.get("x-content-type-options")).toBe("nosniff");
    expect(all.get("referrer-policy")).toBe("no-referrer");
    expect(all.get("strict-transport-security")).toMatch(/^max-age=\d{8}; includeSubDomains$/);
    expect(all.get("permissions-policy")).toContain("camera=()");
    expect(all.get("x-frame-options")).toBe("DENY");
  });

  it("caches only the hashed assets for long", () => {
    expect(headersFor(rules, "/assets/index-abc123.js").get("cache-control")).toContain("immutable");
    expect(headersFor(rules, "/index.html").get("cache-control")).toBeUndefined();
  });

  it("gets the Supabase origin at build time, or connect-src 'self' alone", () => {
    const filled = directives(
      headersFor(parseHeaders(renderHeaders(headersFile, "https://abcdefghij0123456789.supabase.co")), "/").get(
        "content-security-policy",
      ) ?? "",
    );
    expect(filled.get("connect-src")).toEqual(["'self'", "https://abcdefghij0123456789.supabase.co"]);
    const bare = renderHeaders(headersFile, "");
    expect(bare).not.toContain(ORIGIN_PLACEHOLDER);
    expect(directives(headersFor(parseHeaders(bare), "/").get("content-security-policy") ?? "").get("connect-src")).toEqual([
      "'self'",
    ]);
    expect(() => renderHeaders(headersFile, "https://x.test; script-src *")).toThrow();
  });
});

describe("public/_redirects", () => {
  const rules = parseRedirects(redirectsFile);

  it("sends every app route to index.html with status 200 and has no catch-all", () => {
    expect(rules.length).toBeGreaterThan(5);
    for (const r of rules) {
      expect(r.to).toBe("/index.html");
      expect(r.status).toBe(200);
      expect(r.from).not.toBe("/*");
    }
    for (const path of ["/leads", "/leads/SYN-1", "/personas/P01", "/calls/c1", "/admin", "/ops", "/signin", "/my-leads"]) {
      expect(redirectFor(rules, path), path).not.toBeNull();
    }
    expect(redirectFor(rules, "/index.html")).toBeNull();
    expect(redirectFor(rules, "/assets/index.js")).toBeNull();
  });
});
