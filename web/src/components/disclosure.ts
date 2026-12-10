/**
 * Open / close state of a toolbar disclosure ("Lead status", "Formatted date"): a button that
 * opens a panel below it. A pointer press outside the wrapper closes it; Escape closes it and puts
 * focus back on the button.
 *
 *   const d = useDisclosure<HTMLDivElement, HTMLButtonElement>();
 *   <div ref={d.wrap}><button ref={d.button} aria-expanded={d.open} onClick={d.toggle}>...</button>...</div>
 */
import { useCallback, useEffect, useRef, useState } from "react";

export function useDisclosure<W extends HTMLElement = HTMLDivElement, B extends HTMLElement = HTMLButtonElement>() {
  const [open, setOpen] = useState(false);
  const wrap = useRef<W>(null);
  const button = useRef<B>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: PointerEvent) => {
      if (wrap.current && !wrap.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setOpen(false);
        button.current?.focus();
      }
    };
    document.addEventListener("pointerdown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const toggle = useCallback(() => setOpen((o) => !o), []);
  const close = useCallback(() => setOpen(false), []);
  return { open, setOpen, toggle, close, wrap, button };
}
