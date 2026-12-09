import type { Virtualizer } from "@tanstack/react-virtual";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeScale, rect } from "../test/scale";
import { measureCss, observeCssRect } from "./virtualCss";

let undo: (() => void) | null = null;
afterEach(() => {
  undo?.();
  undo = null;
});

type V = Virtualizer<HTMLDivElement, Element>;

function instance(over: Partial<{ horizontal: boolean; scrollElement: Element | null; targetWindow: unknown }> = {}): V {
  return { options: { horizontal: !!over.horizontal }, scrollElement: over.scrollElement ?? null, targetWindow: over.targetWindow ?? null } as unknown as V;
}

function el(r: DOMRect): HTMLDivElement {
  const d = document.createElement("div");
  vi.spyOn(d, "getBoundingClientRect").mockReturnValue(r);
  return d;
}

const entry = (inlineSize: number, blockSize: number) => ({ borderBoxSize: [{ inlineSize, blockSize }] }) as unknown as ResizeObserverEntry;

describe("measureCss (virtual rows)", () => {
  it("takes the observer's border box as it is (CSS px)", () => {
    undo = fakeScale(0.8);
    expect(measureCss(el(rect(0, 0, 800, 57.6)), entry(1000, 72.4), instance())).toBe(72);
    expect(measureCss(el(rect(0, 0, 800, 57.6)), entry(1000, 72.4), instance({ horizontal: true }))).toBe(1000);
  });

  it("converts the first, client-rect measurement to CSS px under the scale", () => {
    undo = fakeScale(0.8);
    // a 72px row is reported 57.6px high on screen; TanStack's own measure would store 58
    expect(measureCss(el(rect(0, 0, 800, 57.6)), undefined, instance())).toBe(72);
  });

  it("is the plain rect without a scale", () => {
    expect(measureCss(el(rect(0, 0, 800, 64)), undefined, instance())).toBe(64);
  });
});

describe("observeCssRect (the scroll box)", () => {
  it("reports the box in CSS px at once and on every resize, and stops on cleanup", () => {
    undo = fakeScale(0.8);
    let fire: ((entries: ResizeObserverEntry[]) => void) | null = null;
    const unobserve = vi.fn();
    class RO {
      constructor(cb: (entries: ResizeObserverEntry[]) => void) {
        fire = cb;
      }
      observe() {}
      unobserve = unobserve;
    }
    const scroller = el(rect(200, 100, 960, 576));
    const cb = vi.fn();
    const stop = observeCssRect(instance({ scrollElement: scroller, targetWindow: { ResizeObserver: RO } }), cb);
    expect(cb).toHaveBeenLastCalledWith({ width: 1200, height: 720 });
    (fire as unknown as (e: ResizeObserverEntry[]) => void)([entry(1100, 640)]);
    expect(cb).toHaveBeenLastCalledWith({ width: 1100, height: 640 });
    stop?.();
    expect(unobserve).toHaveBeenCalledWith(scroller);
  });

  it("does nothing without a scroll element", () => {
    const cb = vi.fn();
    expect(observeCssRect(instance(), cb)).toBeUndefined();
    expect(cb).not.toHaveBeenCalled();
  });
});
