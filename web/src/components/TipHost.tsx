/**
 * The tooltip from the prototype: any element with data-tip="Title|line|line" shows it on hover
 * and on keyboard focus. Mount once in the shell.
 *
 * It is a fixed box moved with a transform, so its position is worked out in the app's CSS px:
 * the target's client rect and the window size are converted first (src/lib/uiScale.ts), or on
 * a scaled desktop the tip would land off its target by the scale.
 */
import { useEffect, useRef } from "react";
import { cssRect, cssViewport, type CssRect } from "../lib/uiScale";

/** Where the tip goes (CSS px): centred above the target, below it when there is no room, kept 8px inside the window. */
export function tipPosition(target: CssRect, tip: { width: number; height: number }, viewport: { width: number; height: number }): { x: number; y: number } {
  const x = Math.min(viewport.width - tip.width - 8, Math.max(8, target.left + target.width / 2 - tip.width / 2));
  let y = target.top - tip.height - 8;
  if (y < 8) y = target.bottom + 8;
  return { x, y };
}

export function TipHost() {
  const tip = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const el = tip.current;
    if (!el) return;
    let current: Element | null = null;

    const show = (target: Element) => {
      const lines = (target.getAttribute("data-tip") ?? "").split("|");
      if (!lines[0]) return;
      const was = !!current && el.classList.contains("on");
      el.classList.toggle("instant", was);
      current = target;
      el.replaceChildren();
      const b = document.createElement("b");
      b.textContent = lines[0];
      el.appendChild(b);
      for (const line of lines.slice(1)) {
        const s = document.createElement("span");
        s.textContent = line;
        el.appendChild(s);
      }
      el.hidden = false;
      const { x, y } = tipPosition(cssRect(target), { width: el.offsetWidth, height: el.offsetHeight }, cssViewport());
      el.style.transform = `translate(${Math.round(x)}px,${Math.round(y)}px)`;
      requestAnimationFrame(() => el.classList.add("on"));
    };
    const hide = () => {
      current = null;
      el.classList.remove("on");
      el.hidden = true;
    };
    const find = (t: EventTarget | null) => (t instanceof Element ? t.closest("[data-tip]") : null);
    const onOver = (e: PointerEvent) => {
      const t = find(e.target);
      if (t && t !== current) show(t);
      else if (!t && current) hide();
    };
    const onFocus = (e: FocusEvent) => {
      const t = find(e.target);
      if (t) show(t);
      else if (current) hide();
    };
    const onScroll = () => {
      if (current) hide();
    };
    document.addEventListener("pointerover", onOver);
    document.addEventListener("focusin", onFocus);
    window.addEventListener("scroll", onScroll, { passive: true });
    return () => {
      document.removeEventListener("pointerover", onOver);
      document.removeEventListener("focusin", onFocus);
      window.removeEventListener("scroll", onScroll);
    };
  }, []);

  return <div className="tip" ref={tip} role="tooltip" hidden />;
}
