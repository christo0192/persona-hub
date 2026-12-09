// @vitest-environment node
/**
 * The desktop UI scale (tokens.css) and the build step that moves the breakpoints with it
 * (scripts/ui-scale.mjs, run by vite.config.ts). Also guards the stylesheets: small text stays at
 * 10px or more on screen, viewport units are corrected for the zoom, the Luna launcher keeps its
 * on-screen size, and phones and narrow tablets are left exactly as they were.
 * Reads the stylesheets from disk (the test runner does not load CSS), so it runs under Node.
 */
import { readdirSync, readFileSync, statSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vitest";
import { readUiScale, scaledMax, scaledMin, scaleMediaQuery, uiScaleMedia } from "../../scripts/ui-scale.mjs";
import { PHONE } from "../pages/lead/chat/media";

const SRC = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const walk = (dir: string): string[] =>
  readdirSync(dir).flatMap((n) => {
    const p = path.join(dir, n);
    return statSync(p).isDirectory() ? walk(p) : [p];
  });
const sheets: Record<string, string> = Object.fromEntries(
  walk(SRC)
    .filter((f) => f.endsWith(".css"))
    .map((f) => [path.relative(SRC, f).replace(/\\/g, "/"), readFileSync(f, "utf-8").replace(/\r\n/g, "\n")]),
);
const tokens = sheets["styles/tokens.css"] ?? "";
const chat = sheets["pages/lead/chat/chat.css"] ?? "";
const s = readUiScale(tokens);

function mediaQueries(css: string): string[] {
  return [...css.matchAll(/@media\s*([^{]+)\{/g)].map((m) => (m[1] ?? "").trim());
}

/** The body of the first `@media <query>{...}` block (balanced braces). */
function block(css: string, query: string): string {
  const at = css.indexOf(`@media ${query}{`);
  if (at < 0) throw new Error(`no @media ${query}`);
  let depth = 0;
  for (let i = css.indexOf("{", at); i < css.length; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}" && --depth === 0) return css.slice(css.indexOf("{", at) + 1, i);
  }
  throw new Error("unbalanced");
}

describe("the scale token", () => {
  it("is 0.8 from 1024px wide and 1 below, set in one place", () => {
    expect(s).toEqual({ scale: 0.8, from: 1024 });
    expect(tokens).toMatch(/:root\{\s*--ui-scale:1;/);
    expect(tokens).toMatch(/html\{zoom:var\(--ui-scale\)\}/);
    expect(tokens.match(/--ui-scale:\s*\.?\d/g)).toHaveLength(3); // 1, .8, and 1 without CSS zoom
  });

  it("refuses a tokens file without the rule, or a scale above 1", () => {
    expect(() => readUiScale(":root{--ui-scale:.8}")).toThrow(/no `@media/);
    expect(() => readUiScale("@media (min-width:1024px){:root{--ui-scale:1.2}}")).toThrow(/at most 1/);
  });
});

describe("breakpoints under the scale", () => {
  it("fire at the real width where browser zoom 80% would fire them", () => {
    // min-width: the layout width times the scale, never below where the scale starts
    expect([768, 900, 1024, 1100, 1200, 1280, 1360, 1440, 1600].map((b) => scaledMin(b, s))).toEqual([768, 900, 1024, 1024, 1024, 1024, 1088, 1152, 1280]);
    // max-width: the same, and "never" on the scaled side when the layout is always wider
    expect([359, 639, 767, 899, 1023, 1100, 1279, 1280, 1359, 1399].map((b) => scaledMax(b, s))).toEqual([359, 639, 767, 899, 1023, 1023.98, 1023.98, 1024, 1087.2, 1119.2]);
  });

  it("rewrites whole queries and leaves the rest alone", () => {
    expect(scaleMediaQuery("(min-width:1440px)", s)).toBe("(min-width:1152px)");
    expect(scaleMediaQuery("(min-width:900px) and (max-width:1359px)", s)).toBe("(min-width:900px) and (max-width:1087.2px)");
    expect(scaleMediaQuery("(min-width: 1600px)", s)).toBe("(min-width:1280px)");
    expect(scaleMediaQuery("(prefers-reduced-motion:reduce)", s)).toBe("(prefers-reduced-motion:reduce)");
    expect(scaleMediaQuery("(forced-colors:active)", s)).toBe("(forced-colors:active)");
  });

  it("refuses width syntax it cannot move, rather than miss it", () => {
    expect(() => scaleMediaQuery("(width >= 1200px)", s)).toThrow(/cannot rewrite/);
    expect(() => scaleMediaQuery("(min-width:60em)", s)).toThrow(/cannot rewrite/);
  });

  it("keeps every phone and narrow-tablet query exactly as written", () => {
    const all = Object.values(sheets).flatMap(mediaQueries);
    expect(all.length).toBeGreaterThan(30);
    for (const q of all) {
      const nums = [...q.matchAll(/(min|max)-width:\s*([\d.]+)px/g)].map((m) => ({ kind: m[1], px: Number(m[2]) }));
      const below = nums.every((n) => (n.kind === "min" ? n.px <= s.from : n.px < s.from));
      if (below) expect(scaleMediaQuery(q, s), q).toBe(q);
    }
    // the queries script reads are fixed points too
    expect(scaleMediaQuery(PHONE, s)).toBe(PHONE);
    expect(scaleMediaQuery("(min-width:1024px)", s)).toBe("(min-width:1024px)");
  });

  it("moves each rule once, even when PostCSS visits it again", () => {
    const rules = [{ params: "(min-width:1440px)" }, { params: "(max-width:639px)" }];
    const root = { walkAtRules: (name: string, cb: (r: { params: string }) => void) => name === "media" && rules.forEach(cb) };
    const plugin = uiScaleMedia(s);
    expect(plugin.postcssPlugin).toBe("persona-hub-ui-scale");
    plugin.Once(root);
    expect(rules.map((r) => r.params)).toEqual(["(min-width:1152px)", "(max-width:639px)"]);
  });
});

describe("the stylesheets under the scale", () => {
  const app = Object.entries(sheets).filter(([file]) => !file.endsWith("tokens.css"));

  it("keep text at 10px or more on screen", () => {
    for (const [file, css] of app) {
      for (const m of css.matchAll(/font(?:-size)?:[^;}]*?(\d+(?:\.\d+)?)px/g)) {
        // 13px * 0.8 = 10.4: anything smaller goes through --fs-xs (12px, 12.5px when scaled)
        expect(Number(m[1]) * s.scale, `${file}: ${m[0]}`).toBeGreaterThanOrEqual(10);
      }
      for (const m of css.matchAll(/font-size:([^;}]*em[^;}]*)/g)) expect(m[1], `${file}: ${m[0]}`).toContain("var(--fs-min)");
    }
    const fsMin = 10 / s.scale;
    expect(Math.max(12, fsMin) * s.scale).toBeGreaterThanOrEqual(10);
    expect(tokens).toContain("--fs-xs:max(12px, var(--fs-min))");
  });

  it("keep focus outlines 2px on screen", () => {
    for (const [file, css] of app) expect(css, file).not.toMatch(/outline:\s*\d+px solid/);
    expect(tokens).toContain("--ring:calc(2px / var(--ui-scale))");
  });

  it("correct every viewport unit for the zoom", () => {
    for (const [file, css] of app) {
      for (const decl of css.match(/[\w-]+:[^;{}]*\d(?:vh|vw|dvh|svh|lvh|vmin|vmax)\b[^;{}]*/g) ?? []) {
        expect(decl, file).toContain("/ var(--ui-scale)");
      }
    }
  });
});

describe("the Luna launcher", () => {
  const desk = block(chat, "(min-width:1024px)");
  /** A declaration's value in the first rule for `selector` inside the desktop block. */
  const value = (selector: string, prop: string) => {
    const body = new RegExp(`${selector.replace(/[.>]/g, "\\$&")}\\{([^}]*)\\}`).exec(desk)?.[1] ?? "";
    return new RegExp(`(?:^|;)${prop}:([^;]*)`).exec(body)?.[1] ?? "";
  };
  /** n * var(--os) is n / scale CSS px, so n px on screen under the scale. */
  const onScreen = (v: string) => {
    const m = /^calc\((\d+) \* var\(--os\)\)$/.exec(v);
    return m ? ((Number(m[1]) / s.scale) * s.scale) : NaN;
  };

  it("is 64 to 68px on screen on desktop, Luna filling it, the unread dot with it", () => {
    const w = onScreen(value(".lc-launch", "width"));
    expect(w).toBeGreaterThanOrEqual(64);
    expect(w).toBeLessThanOrEqual(68);
    expect(onScreen(value(".lc-launch", "height"))).toBe(w);
    expect(value(".lc-launch", "box-shadow")).toContain("var(--ac)"); // the ring: a token in both finishes
    expect(onScreen(value(".lc-launch>.luna", "width")) / w).toBeGreaterThan(0.9);
    expect(onScreen(value(".lc-dot", "width"))).toBeGreaterThan(14);
    expect(onScreen(value(".lc-launch", "right").replace(/ \+ env\([^)]*\)\)$/, ")"))).toBe(24);
    expect(value(".lc-launch:focus-visible", "outline-offset")).not.toBe("");
  });

  it("keeps the popover 420px wide on screen above it", () => {
    expect(desk).toContain("width:calc(min(420px,100vw - 32px) / var(--ui-scale))");
    expect(desk).toContain("bottom:calc(102 * var(--os)");
  });

  it("is unchanged on phones and narrow tablets", () => {
    // below 1024px --ui-scale is 1, so these compute to today's 56px launcher and 420 x 640 popover
    expect(chat).toContain("width:56px;height:56px;");
    expect(chat).toContain(
      "bottom:calc(92px + env(safe-area-inset-bottom,0px));z-index:41;width:min(420px,calc(100vw / var(--ui-scale) - 32px));height:min(640px,calc(100vh / var(--ui-scale) - 128px))",
    );
    expect(block(chat, "(max-width:639px)")).toBe(
      [
        "",
        "  .lc-launch{right:calc(16px + env(safe-area-inset-right,0px));bottom:calc(16px + env(safe-area-inset-bottom,0px))}",
        "  .lc-launch.on{display:none}",
        "  .lc-pop{inset:0;width:100%;height:100%;max-height:none;border:0;border-radius:0;box-shadow:none;animation-name:lc-sheet}",
        "  .lc-hd{padding-top:max(12px,env(safe-area-inset-top,0px));padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(12px,env(safe-area-inset-right,0px))}",
        "  .lc-foot,.lc-confirm{padding-bottom:max(16px,env(safe-area-inset-bottom,0px))}",
        "  .lc-x{width:40px;height:40px}",
        "  .lc-sq,.lc-chip{min-height:44px}",
        "  .lc-send{width:40px;height:40px}",
        "",
      ].join("\n"),
    );
  });
});
