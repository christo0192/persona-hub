/**
 * jsdom has no layout and no CSS zoom. fakeScale() makes it answer like a browser running the
 * desktop UI scale (tokens.css): <html> reports `zoom: <scale>`, a CSS width of viewport/scale
 * and a client rect the size of the viewport, and the window has the given size. Rects of other
 * elements are whatever a test mocks (client px, as getBoundingClientRect() reports them).
 * With `rectsZoomed: false` it plays an engine that reports rects in CSS px instead.
 * Returns the undo; vitest's restoreMocks undoes the spies as well.
 */
import { vi } from "vitest";

export function rect(left: number, top: number, width: number, height: number): DOMRect {
  return { x: left, y: top, left, top, width, height, right: left + width, bottom: top + height, toJSON: () => ({}) } as DOMRect;
}

export function fakeScale(scale: number, viewport = { width: 1440, height: 900 }, opts: { rectsZoomed?: boolean } = {}): () => void {
  const zoomed = opts.rectsZoomed ?? true;
  const html = document.documentElement;
  const real = window.getComputedStyle.bind(window);
  vi.spyOn(window, "getComputedStyle").mockImplementation((el: Element, pseudo?: string | null) => {
    const s = real(el, pseudo);
    if (el !== html) return s;
    return new Proxy(s, {
      get(target, key) {
        if (key === "zoom") return String(scale);
        const v = Reflect.get(target, key, target) as unknown;
        return typeof v === "function" ? (v as (...a: unknown[]) => unknown).bind(target) : v;
      },
    });
  });
  const cssWidth = viewport.width / scale;
  Object.defineProperty(html, "offsetWidth", { configurable: true, get: () => cssWidth });
  vi.spyOn(html, "getBoundingClientRect").mockReturnValue(zoomed ? rect(0, 0, viewport.width, viewport.height) : rect(0, 0, cssWidth, viewport.height / scale));
  const iw = Object.getOwnPropertyDescriptor(window, "innerWidth");
  const ih = Object.getOwnPropertyDescriptor(window, "innerHeight");
  Object.defineProperty(window, "innerWidth", { configurable: true, value: viewport.width });
  Object.defineProperty(window, "innerHeight", { configurable: true, value: viewport.height });
  return () => {
    delete (html as unknown as Record<string, unknown>).offsetWidth;
    if (iw) Object.defineProperty(window, "innerWidth", iw);
    if (ih) Object.defineProperty(window, "innerHeight", ih);
  };
}
