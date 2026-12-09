import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeScale, rect } from "../test/scale";
import { cssPoint, cssRect, cssViewport, rectScale, uiScale } from "./uiScale";

let undo: (() => void) | null = null;
afterEach(() => {
  undo?.();
  undo = null;
});

function box(r: DOMRect): HTMLElement {
  const el = document.createElement("div");
  document.body.appendChild(el);
  vi.spyOn(el, "getBoundingClientRect").mockReturnValue(r);
  return el;
}

describe("uiScale helpers", () => {
  it("are the identity without a scale (phones, tablets, jsdom)", () => {
    expect(uiScale()).toBe(1);
    expect(rectScale()).toBe(1);
    expect(cssRect(box(rect(80, 160, 80, 40)))).toEqual({ left: 80, top: 160, right: 160, bottom: 200, width: 80, height: 40 });
    expect(cssPoint(150, 210)).toEqual({ x: 150, y: 210 });
    expect(cssViewport()).toEqual({ width: window.innerWidth, height: window.innerHeight });
  });

  it("turn client px into CSS px under the desktop scale", () => {
    undo = fakeScale(0.8);
    expect(uiScale()).toBe(0.8);
    expect(rectScale()).toBeCloseTo(0.8, 10);
    // a 100 x 50 box at (100, 200) in CSS px is reported at (80, 160), 80 x 40 on screen
    const r = cssRect(box(rect(80, 160, 80, 40)));
    expect(r.left).toBeCloseTo(100);
    expect(r.top).toBeCloseTo(200);
    expect(r.width).toBeCloseTo(100);
    expect(r.bottom).toBeCloseTo(250);
    expect(cssPoint(150, 210)).toEqual({ x: 187.5, y: 262.5 });
    expect(cssViewport()).toEqual({ width: 1800, height: 1125 });
  });

  it("measure the rect factor, so an engine that reports rects in CSS px is not divided twice", () => {
    undo = fakeScale(0.8, { width: 1440, height: 900 }, { rectsZoomed: false });
    expect(uiScale()).toBe(0.8);
    expect(rectScale()).toBe(1);
    expect(cssRect(box(rect(100, 200, 100, 50))).left).toBe(100);
    // pointer and window sizes are viewport px in every engine
    expect(cssPoint(80, 160)).toEqual({ x: 100, y: 200 });
  });

  it("ignore a missing or broken zoom value", () => {
    vi.spyOn(window, "getComputedStyle").mockReturnValue({ zoom: "normal" } as unknown as CSSStyleDeclaration);
    expect(uiScale()).toBe(1);
  });
});
