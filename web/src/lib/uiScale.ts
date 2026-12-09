/**
 * Geometry under the desktop UI scale (tokens.css zooms <html> by --ui-scale from 1024px wide).
 *
 * With the root zoomed, numbers from the browser come in two spaces:
 *   - client px (the real viewport): getBoundingClientRect(), MouseEvent clientX/clientY,
 *     window.innerWidth/innerHeight;
 *   - CSS px (the app's own lengths): offsetWidth/offsetHeight, scrollTop, ResizeObserver sizes,
 *     and every length written back into a style.
 * Anything that measures in one space and writes in the other goes through these helpers, which
 * turn client px into CSS px. The rect factor is measured on <html> (its client rect against its
 * CSS width), so it is right whether an engine reports rects zoomed or not; pointer coordinates
 * and the window size are viewport px by definition and are divided by the root's zoom.
 * Without a scale (phones, tablets, jsdom, a browser without CSS zoom) every factor is 1.
 */

export interface CssRect {
  left: number;
  top: number;
  right: number;
  bottom: number;
  width: number;
  height: number;
}

const finite = (n: number) => Number.isFinite(n) && n > 0;

/** The zoom on <html>: the UI scale in force (1 when there is none). */
export function uiScale(doc: Document = document): number {
  const view = doc.defaultView;
  if (!view) return 1;
  const z = parseFloat(view.getComputedStyle(doc.documentElement).zoom);
  return finite(z) ? z : 1;
}

/** Client px per CSS px for getBoundingClientRect() of anything inside the scaled root. */
export function rectScale(doc: Document = document): number {
  const root = doc.documentElement;
  const css = root.offsetWidth;
  const client = root.getBoundingClientRect().width;
  if (finite(css) && finite(client)) return client / css;
  return uiScale(doc);
}

/** An element's bounding rect in the app's CSS px (the space style lengths are written in). */
export function cssRect(el: Element): CssRect {
  const r = el.getBoundingClientRect();
  const k = rectScale(el.ownerDocument);
  return { left: r.left / k, top: r.top / k, right: r.right / k, bottom: r.bottom / k, width: r.width / k, height: r.height / k };
}

/** A pointer position (clientX, clientY) in the app's CSS px. */
export function cssPoint(clientX: number, clientY: number, doc: Document = document): { x: number; y: number } {
  const s = uiScale(doc);
  return { x: clientX / s, y: clientY / s };
}

/** The window's size in the app's CSS px. */
export function cssViewport(doc: Document = document): { width: number; height: number } {
  const view = doc.defaultView;
  const s = uiScale(doc);
  return { width: (view?.innerWidth ?? 0) / s, height: (view?.innerHeight ?? 0) / s };
}
