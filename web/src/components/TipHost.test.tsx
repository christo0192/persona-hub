import { act, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeScale, rect } from "../test/scale";
import { tipPosition, TipHost } from "./TipHost";

let undo: (() => void) | null = null;
afterEach(() => {
  undo?.();
  undo = null;
});

/** Renders the host and one target at the given client rect; the tip box is 200 x 40 CSS px. */
function setup(target: DOMRect) {
  vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
    cb(0);
    return 1;
  });
  const { container } = render(
    <>
      <button type="button" data-tip="Leads placed|46 leads">
        bar
      </button>
      <TipHost />
    </>,
  );
  const btn = container.querySelector("button") as HTMLButtonElement;
  const tip = container.querySelector(".tip") as HTMLDivElement;
  vi.spyOn(btn, "getBoundingClientRect").mockReturnValue(target);
  Object.defineProperty(tip, "offsetWidth", { configurable: true, value: 200 });
  Object.defineProperty(tip, "offsetHeight", { configurable: true, value: 40 });
  act(() => {
    btn.dispatchEvent(new Event("pointerover", { bubbles: true }));
  });
  const m = /translate\((-?[\d.]+)px,(-?[\d.]+)px\)/.exec(tip.style.transform);
  return { tip, x: Number(m?.[1]), y: Number(m?.[2]) };
}

describe("tipPosition", () => {
  it("centres the tip above the target, below it when there is no room, inside the window", () => {
    const t = { left: 400, top: 300, right: 440, bottom: 320, width: 40, height: 20 };
    expect(tipPosition(t, { width: 200, height: 40 }, { width: 1440, height: 900 })).toEqual({ x: 320, y: 252 });
    expect(tipPosition({ ...t, top: 20, bottom: 40 }, { width: 200, height: 40 }, { width: 1440, height: 900 }).y).toBe(48);
    expect(tipPosition({ ...t, left: 1420, right: 1460 }, { width: 200, height: 40 }, { width: 1440, height: 900 }).x).toBe(1232);
    expect(tipPosition({ ...t, left: 0, right: 40 }, { width: 200, height: 40 }, { width: 1440, height: 900 }).x).toBe(8);
  });
});

describe("TipHost", () => {
  it("shows the lines and places the tip over its target without a scale", () => {
    const { tip, x, y } = setup(rect(800, 400, 40, 20));
    expect(tip.hidden).toBe(false);
    expect(tip).toHaveTextContent("Leads placed46 leads");
    expect(x).toBe(720);
    expect(y).toBe(352);
  });

  it("lands next to its target on the scaled desktop UI (positions in CSS px, not client px)", () => {
    undo = fakeScale(0.8);
    // the target as the browser reports it: client px
    const { x, y } = setup(rect(800, 400, 40, 20));
    expect(x).toBe(925);
    expect(y).toBe(452);
    // on screen (CSS px times the scale) the tip is centred on the target and 6.4px above it
    const s = 0.8;
    expect(x * s + (200 * s) / 2).toBeCloseTo(800 + 20, 0);
    expect(y * s + 40 * s).toBeCloseTo(400 - 8 * s, 0);
  });

  it("keeps the tip inside the window on the scaled desktop UI", () => {
    undo = fakeScale(0.8);
    const { x } = setup(rect(1420, 400, 16, 16));
    // right edge on screen: (x + 200) * 0.8 = 1433.6, inside 1440
    expect(x).toBe(1800 - 200 - 8);
  });
});
