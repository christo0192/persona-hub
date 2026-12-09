// The desktop UI scale and the media-query rewrite that goes with it.
//
// tokens.css holds the one knob: from a viewport width `from` up (laptops and desktops) the root
// gets `zoom: var(--ui-scale)`, so the whole app renders at that fraction of its authored px sizes,
// the way browser zoom at that percentage looks. CSS zoom is not browser zoom, though: media
// queries still see the real viewport width while the layout has 1/scale times the room. So every
// stylesheet keeps its breakpoints in layout px (as designed) and vite.config.ts runs this rewrite
// over them, so each fires at the real width where browser zoom would fire it. Below `from`
// (phones and narrow tablets) nothing changes: the scale is 1 there and so are the breakpoints.
//
//   min-width B (layout)  ->  B                when B <= from
//                             max(from, B*s)   otherwise
//   max-width M (layout)  ->  M                when M <  from
//                             M*s, or just under `from` when M*s < from
//
// Any other width feature (range syntax, em units) is refused at build time rather than missed.

const TOKEN_RE = /@media\s*\(\s*min-width\s*:\s*(\d+(?:\.\d+)?)px\s*\)\s*\{\s*:root\s*\{\s*--ui-scale\s*:\s*(\d*\.?\d+)\s*;?\s*\}\s*\}/;

/** { scale, from } from tokens.css: its `@media (min-width:<from>px){:root{--ui-scale:<scale>}}` rule. */
export function readUiScale(css) {
  const m = TOKEN_RE.exec(css);
  if (!m) throw new Error("ui-scale: tokens.css has no `@media (min-width:<n>px){:root{--ui-scale:<s>}}` rule");
  const from = Number(m[1]);
  const scale = Number(m[2]);
  if (!(scale > 0 && scale <= 1)) throw new Error(`ui-scale: --ui-scale must be above 0 and at most 1, not ${m[2]}`);
  if (!(from > 0)) throw new Error(`ui-scale: the scale must start at a positive width, not ${m[1]}`);
  return { scale, from };
}

const round = (n) => Math.round(n * 100) / 100;

/** The real viewport width where a layout `min-width: px` starts to match. */
export function scaledMin(px, { scale, from }) {
  if (px <= from) return px;
  return Math.max(from, round(px * scale));
}

/** The real viewport width up to which a layout `max-width: px` matches. */
export function scaledMax(px, { scale, from }) {
  if (px < from) return px;
  const r = round(px * scale);
  return r < from ? round(from - 0.02) : r;
}

const WIDTH_RE = /\(\s*(min|max)-width\s*:\s*(\d*\.?\d+)px\s*\)/g;

/** A media query's params with every min-width and max-width moved to the real viewport width. */
export function scaleMediaQuery(params, s) {
  const out = params.replace(WIDTH_RE, (all, kind, value) => {
    const px = Number(value);
    const v = kind === "min" ? scaledMin(px, s) : scaledMax(px, s);
    return v === px ? all : `(${kind}-width:${v}px)`;
  });
  const rest = out.replace(WIDTH_RE, "");
  if (/width/i.test(rest)) throw new Error(`ui-scale: cannot rewrite the media query "${params}" (use (min-width:Npx) or (max-width:Npx))`);
  return out;
}

/** The PostCSS plugin for vite.config.ts. Runs once per stylesheet, so no query is moved twice. */
export function uiScaleMedia(s) {
  return {
    postcssPlugin: "persona-hub-ui-scale",
    Once(root) {
      root.walkAtRules("media", (rule) => {
        rule.params = scaleMediaQuery(rule.params, s);
      });
    },
  };
}
