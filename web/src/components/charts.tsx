/** Hand-built charts from the prototype: ranked bars and a 100% stacked bar with a legend. */
import { useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { fmt, pct } from "../lib/format";
import { personaClass } from "./PersonaMark";

/** Round axis ticks for 0..max. */
export function ticks(max: number, n = 4): { top: number; step: number; t: number[] } {
  const raw = max / n;
  const mag = Math.pow(10, Math.floor(Math.log10(raw || 1)));
  const step = [1, 2, 2.5, 5, 10].map((x) => x * mag).find((x) => raw <= x + 1e-9) ?? 10 * mag;
  const top = Math.max(step, Math.ceil(max / step - 1e-9) * step);
  const t: number[] = [];
  for (let v = 0; v <= top + step / 1000; v += step) t.push(+v.toFixed(6));
  return { top, step, t };
}

/**
 * Ticks for an axis `width` pixels wide whose labels never overlap: the most ticks (4 at most)
 * whose spacing leaves room for the widest label. The first label is left-aligned, the last
 * right-aligned and the others centred, so neighbours at the ends need 1.5 label widths. With no
 * width yet (first paint, or no axis) it is ticks(max).
 */
export function axisTicks(max: number, width: number | null, charPx = 7.5, gapPx = 8): ReturnType<typeof ticks> {
  if (width == null || width <= 0) return ticks(max);
  for (let n = 4; n > 1; n--) {
    const T = ticks(max, n);
    const label = Math.max(...T.t.map((v) => fmt(v).length)) * charPx;
    if ((width * T.step) / T.top >= 1.5 * label + gapPx) return T;
  }
  return ticks(max, 1);
}

/** data-tip lines for the tooltip host (first line bold). */
export const tipAttr = (...lines: (string | null | undefined | false)[]) => ({
  "data-tip": lines.filter(Boolean).join("|"),
});

export interface BarItem {
  key: string;
  label: ReactNode;
  value: number;
  sub?: string;
  href?: string;
  tip?: string[];
  /** Persona code: the bar takes the persona colour (only with `personaColour`). */
  code?: string | null;
  muted?: boolean;
}

export function RankBars({
  items,
  label,
  large,
  personaColour,
  axis,
}: {
  items: BarItem[];
  label: string;
  large?: boolean;
  personaColour?: boolean;
  axis?: boolean;
}) {
  // The axis is measured so its labels never run together on a narrow card (bars and axis share one scale).
  const axisEl = useRef<HTMLSpanElement>(null);
  const [axisWidth, setAxisWidth] = useState<number | null>(null);
  useLayoutEffect(() => {
    const el = axisEl.current;
    if (!axis || !el) return;
    const measure = () => setAxisWidth(el.clientWidth || null);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [axis]);
  const T = axisTicks(Math.max(1, ...items.map((i) => i.value)), axis ? axisWidth : null);
  const gs = `${((100 * T.step) / T.top).toFixed(3)}%`;
  return (
    <div className={["rbw", large ? "lg" : ""].filter(Boolean).join(" ")}>
      <ul className={personaColour ? "rb pcol" : "rb"} aria-label={label}>
        {items.map((x, i) => {
          const w = x.value ? Math.max(0.6, (100 * x.value) / T.top).toFixed(2) : "0";
          return (
            <li
              key={x.key}
              className={["rb-r", personaClass(x.code), x.muted ? "mut" : ""].filter(Boolean).join(" ")}
              tabIndex={x.href ? undefined : 0}
              style={{ "--i": i } as CSSProperties}
              {...(x.tip ? tipAttr(...x.tip) : {})}
            >
              <span className="rb-l">{x.href ? <Link to={x.href}>{x.label}</Link> : x.label}</span>
              <span className="rb-t" style={{ "--gs": gs } as CSSProperties}>
                <i className="gb" style={{ width: `${w}%` }} />
              </span>
              <span className="rb-v num">
                {fmt(x.value)}
                {x.sub ? <small>{x.sub}</small> : null}
              </span>
            </li>
          );
        })}
      </ul>
      {axis ? (
        <div className="rb-ax" aria-hidden="true">
          <span />
          <span className="ax" ref={axisEl}>
            {T.t.map((v, i) => (
              <span
                key={v}
                className={i === 0 ? "a0" : i === T.t.length - 1 ? "a1" : undefined}
                style={{ left: `${((100 * v) / T.top).toFixed(2)}%` }}
              >
                {fmt(v)}
              </span>
            ))}
          </span>
          <span />
        </div>
      ) : null}
    </div>
  );
}

/** One 100% bar by group plus a legend with the numbers. */
export function StackBar({ items, label }: { items: { key: string; label: string; value: number; to?: string }[]; label: string }) {
  const total = items.reduce((a, b) => a + b.value, 0);
  const opacity = [100, 78, 58, 42, 28, 20];
  return (
    <>
      <div className="sbar" role="group" aria-label={label}>
        {items.map((x, i) =>
          x.value ? (
            <span
              key={x.key}
              tabIndex={0}
              role="img"
              aria-label={`${x.label}: ${fmt(x.value)} leads`}
              style={{ flexBasis: `${((100 * x.value) / (total || 1)).toFixed(2)}%`, "--o": `${opacity[i] ?? 20}%`, "--i": i } as CSSProperties}
              {...tipAttr(x.label, `${fmt(x.value)} leads`, `${pct(x.value, total)} of these leads`)}
            />
          ) : null,
        )}
      </div>
      <ul className="sbl">
        {items.map((x, i) => (
          <li key={x.key} style={{ "--o": `${opacity[i] ?? 20}%` } as CSSProperties}>
            <i className="sw" aria-hidden="true" />
            <span className="k">{x.to ? <Link to={x.to}>{x.label}</Link> : x.label}</span>
            <span className="v num">
              {fmt(x.value)}
              <small>{pct(x.value, total, 0)}</small>
            </span>
          </li>
        ))}
      </ul>
    </>
  );
}
