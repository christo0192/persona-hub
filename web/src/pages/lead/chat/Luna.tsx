/**
 * Luna: the small moon with eyes who stands for the lead chat. One self-contained component so
 * another renderer (for example a Rive file) can replace it without touching the panel: it takes
 * a named `state`, a `step` while thinking and a `size`, and draws itself in inline SVG animated
 * by chat.css. Decorative: every state is also said in words by the panel.
 *
 *   asleep     chat closed for the day or not answering: eyes shut, slow breathing, a small "z"
 *   idle       blinks now and then; with `track`, her eyes follow a mouse pointer
 *   listening  the person is typing: leans in, eyes toward the composer
 *   thinking   reading (eyes side to side), asking (looks up, three dots), checking (nods)
 *   done       smiling eyes and one small hop
 *   error      a calm "sorry" look, no shaking
 *
 * With reduced motion each state is one still frame (the global rule in hub.css stops every
 * animation) and the eyes do not follow the pointer.
 */
import { useEffect, useRef } from "react";
import { cssPoint, cssRect } from "../../../lib/uiScale";
import { NO_HOVER, REDUCED_MOTION, useMedia } from "./media";

export type LunaState = "asleep" | "idle" | "listening" | "thinking" | "done" | "error";
export type LunaStep = "queued" | "reading" | "asking" | "checking";

/** How far the eyes move toward a point, in the drawing's units (at most 3.5 across, 2.5 down). */
export function lookOffset(dx: number, dy: number): { x: number; y: number } {
  const d = Math.hypot(dx, dy);
  if (!d) return { x: 0, y: 0 };
  const k = Math.min(1, d / 240);
  return { x: Math.round((dx / d) * 3.5 * k * 10) / 10, y: Math.round((dy / d) * 2.5 * k * 10) / 10 };
}

export function Luna({
  state,
  step = "reading",
  size = 56,
  track = false,
  className,
}: {
  state: LunaState;
  step?: LunaStep;
  size?: number;
  /** Follow the mouse pointer with the eyes while idle (never on touch, never with reduced motion). */
  track?: boolean;
  className?: string;
}) {
  const ref = useRef<SVGSVGElement>(null);
  // read live: turning reduced motion on (or a touch-only screen) stops the tracking at once
  const still = useMedia(REDUCED_MOTION);
  const noHover = useMedia(NO_HOVER);

  useEffect(() => {
    const svg = ref.current;
    if (!svg || !track || state !== "idle" || still || noHover) return;
    let frame = 0;
    let last: { x: number; y: number } | null = null;
    const apply = () => {
      frame = 0;
      if (!last) return;
      // both in the app's CSS px, so the scaled desktop UI gives the same look as an unscaled one
      const r = cssRect(svg);
      const p = cssPoint(last.x, last.y);
      const o = lookOffset(p.x - (r.left + r.width / 2), p.y - (r.top + r.height / 2));
      svg.style.setProperty("--lx", `${o.x}px`);
      svg.style.setProperty("--ly", `${o.y}px`);
    };
    const onMove = (e: PointerEvent) => {
      if (e.pointerType && e.pointerType !== "mouse") return;
      last = { x: e.clientX, y: e.clientY };
      if (!frame) frame = requestAnimationFrame(apply);
    };
    window.addEventListener("pointermove", onMove, { passive: true });
    return () => {
      window.removeEventListener("pointermove", onMove);
      if (frame) cancelAnimationFrame(frame);
      svg.style.removeProperty("--lx");
      svg.style.removeProperty("--ly");
    };
  }, [track, state, still, noHover]);

  const cls = ["luna", `luna-${state}`, size <= 32 ? "luna-sm" : null, className].filter(Boolean).join(" ");
  return (
    <svg
      ref={ref}
      className={cls}
      width={size}
      height={size}
      viewBox="0 0 64 64"
      aria-hidden="true"
      focusable="false"
      data-state={state}
      data-step={state === "thinking" ? step : undefined}
      data-still={still ? "" : undefined}
    >
      <g className="lu-body">
        <circle className="lu-face" cx="32" cy="34" r="22" />
        <circle className="lu-crater" cx="17.5" cy="26.5" r="3" />
        <circle className="lu-crater" cx="47" cy="44.5" r="4" />
        <circle className="lu-crater lu-c3" cx="44.5" cy="20" r="1.8" />
        <g className="lu-look">
          <g className="lu-eyes">
            <rect className="lu-eye" x="22.5" y="28" width="6" height="10" rx="3" />
            <rect className="lu-eye" x="35.5" y="28" width="6" height="10" rx="3" />
          </g>
          <path className="lu-line lu-shut" d="M22 34q3.5 3.5 7 0M35 34q3.5 3.5 7 0" />
          <path className="lu-line lu-joy" d="M22 35q3.5-5.5 7 0M35 35q3.5-5.5 7 0" />
          <path className="lu-line lu-brow" d="M22.5 26.8l5.5-1.6M41.5 26.8l-5.5-1.6" />
        </g>
        <path className="lu-line lu-mouth" d="M28 45q4 3 8 0" />
        <path className="lu-line lu-mouth-joy" d="M27 44q5 5 10 0" />
        <path className="lu-line lu-mouth-sorry" d="M29 46.6q3-1.8 6 0" />
      </g>
      <g className="lu-dots">
        <circle cx="24" cy="6.5" r="2.2" />
        <circle cx="32" cy="4.5" r="2.2" />
        <circle cx="40" cy="6.5" r="2.2" />
      </g>
      <g className="lu-z">
        <path d="M44.5 13.5h4l-4 4.5h4" />
        <path className="lu-z2" d="M50.5 9.5h3l-3 3.5h3" />
      </g>
    </svg>
  );
}
