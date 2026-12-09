/**
 * TanStack Virtual measures with ResizeObserver sizes and scrollTop (CSS px) but takes its first
 * measurement of each row, and of the scroll box, from getBoundingClientRect() (client px). On
 * the scaled desktop UI (tokens.css) the two differ by the scale, so rows would be sized 20% short
 * until the observer corrects them, and the padding rows and scroll position would jump. These
 * replacements keep every measurement in CSS px (src/lib/uiScale.ts).
 */
import type { Rect, Virtualizer } from "@tanstack/react-virtual";
import { cssRect } from "../lib/uiScale";

/** A row's size in CSS px: the observer's border box, or the converted client rect at first. */
export function measureCss<TScroll extends Element, TItem extends Element>(
  element: TItem,
  entry: ResizeObserverEntry | undefined,
  instance: Virtualizer<TScroll, TItem>,
): number {
  const horizontal = !!instance.options.horizontal;
  const box = entry?.borderBoxSize?.[0];
  if (box) return Math.round(horizontal ? box.inlineSize : box.blockSize);
  const r = cssRect(element);
  return Math.round(horizontal ? r.width : r.height);
}

/** The scroll box's size in CSS px, now and on every resize. */
export function observeCssRect<TScroll extends Element, TItem extends Element>(instance: Virtualizer<TScroll, TItem>, cb: (rect: Rect) => void): (() => void) | undefined {
  const element = instance.scrollElement;
  const win = instance.targetWindow;
  if (!element || !win) return undefined;
  const handler = (width: number, height: number) => cb({ width: Math.round(width), height: Math.round(height) });
  const fromRect = () => {
    const r = cssRect(element);
    handler(r.width, r.height);
  };
  fromRect();
  if (!win.ResizeObserver) return () => undefined;
  const observer = new win.ResizeObserver((entries) => {
    const box = entries[0]?.borderBoxSize?.[0];
    if (box) handler(box.inlineSize, box.blockSize);
    else fromRect();
  });
  observer.observe(element, { box: "border-box" });
  return () => observer.unobserve(element);
}
