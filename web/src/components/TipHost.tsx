/**
 * The tooltip from the prototype: any element with data-tip="Title|line|line" shows it on hover
 * and on keyboard focus. Mount once in the shell.
 */
import { useEffect, useRef } from "react";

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
      const r = target.getBoundingClientRect();
      const w = el.offsetWidth;
      const h = el.offsetHeight;
      const x = Math.min(window.innerWidth - w - 8, Math.max(8, r.left + r.width / 2 - w / 2));
      let y = r.top - h - 8;
      if (y < 8) y = r.bottom + 8;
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
