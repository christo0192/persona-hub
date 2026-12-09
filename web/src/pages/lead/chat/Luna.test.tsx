import { act, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeScale, rect } from "../../../test/scale";
import { lookOffset, Luna, type LunaState } from "./Luna";

function setMedia(matching: string[]) {
  window.matchMedia = ((q: string) => ({
    matches: matching.includes(q),
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
}

const original = window.matchMedia;
afterEach(() => {
  window.matchMedia = original;
});

function move(x: number, y: number, pointerType = "mouse") {
  const e = new Event("pointermove") as PointerEvent;
  Object.assign(e, { clientX: x, clientY: y, pointerType });
  window.dispatchEvent(e);
}

describe("Luna", () => {
  it.each<LunaState>(["asleep", "idle", "listening", "thinking", "done", "error"])("draws the %s state, decorative", (state) => {
    const { container } = render(<Luna state={state} size={56} />);
    const svg = container.querySelector("svg") as SVGSVGElement;
    expect(svg).toHaveClass("luna", `luna-${state}`);
    expect(svg).toHaveAttribute("aria-hidden", "true");
    expect(svg).toHaveAttribute("data-state", state);
    expect(svg.getAttribute("width")).toBe("56");
  });

  it("carries the step only while thinking, and a small class at header size", () => {
    const { container, rerender } = render(<Luna state="thinking" step="asking" size={72} />);
    const svg = () => container.querySelector("svg") as SVGSVGElement;
    expect(svg()).toHaveAttribute("data-step", "asking");
    expect(svg()).not.toHaveClass("luna-sm");
    rerender(<Luna state="idle" step="asking" size={24} />);
    expect(svg()).not.toHaveAttribute("data-step");
    expect(svg()).toHaveClass("luna-sm");
  });

  it("follows a mouse pointer with the eyes while idle, throttled to one frame", () => {
    setMedia([]);
    const raf = vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      cb(0);
      return 1;
    });
    const { container, rerender } = render(<Luna state="idle" track />);
    const svg = container.querySelector("svg") as SVGSVGElement;
    act(() => move(1000, 0));
    expect(raf).toHaveBeenCalledTimes(1);
    expect(svg.style.getPropertyValue("--lx")).toBe("3.5px");
    expect(svg.style.getPropertyValue("--ly")).toBe("0px");

    // touch does not move her eyes
    act(() => move(-1000, 0, "touch"));
    expect(svg.style.getPropertyValue("--lx")).toBe("3.5px");

    // leaving idle puts the eyes back
    rerender(<Luna state="thinking" step="reading" track />);
    expect(svg.style.getPropertyValue("--lx")).toBe("");
  });

  it("does not track without the track flag, on touch-only screens, or with reduced motion", () => {
    for (const media of [[], ["(hover: none)"], ["(prefers-reduced-motion: reduce)"]]) {
      setMedia(media);
      vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
        cb(0);
        return 1;
      });
      const { container, unmount } = render(<Luna state="idle" track={media.length > 0} />);
      act(() => move(1000, 1000));
      expect((container.querySelector("svg") as SVGSVGElement).style.getPropertyValue("--lx")).toBe("");
      unmount();
    }
  });

  it("marks the still frame when reduced motion is asked for", () => {
    setMedia(["(prefers-reduced-motion: reduce)"]);
    const { container } = render(<Luna state="thinking" step="reading" />);
    expect(container.querySelector("svg")).toHaveAttribute("data-still");
    setMedia([]);
    const again = render(<Luna state="thinking" step="reading" />);
    expect(again.container.querySelector("svg")).not.toHaveAttribute("data-still");
  });

  it("follows a change of the reduced-motion setting while shown", () => {
    let reduce = false;
    const listeners = new Set<() => void>();
    window.matchMedia = ((q: string) => ({
      get matches() {
        return q === "(prefers-reduced-motion: reduce)" && reduce;
      },
      media: q,
      addEventListener: (_: string, cb: () => void) => listeners.add(cb),
      removeEventListener: (_: string, cb: () => void) => listeners.delete(cb),
    })) as unknown as typeof window.matchMedia;
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      cb(0);
      return 1;
    });
    const { container } = render(<Luna state="idle" track />);
    const svg = container.querySelector("svg") as SVGSVGElement;
    expect(svg).not.toHaveAttribute("data-still");
    act(() => move(1000, 0));
    expect(svg.style.getPropertyValue("--lx")).toBe("3.5px");

    reduce = true;
    act(() => listeners.forEach((l) => l()));
    expect(svg).toHaveAttribute("data-still");
    expect(svg.style.getPropertyValue("--lx")).toBe("");
    act(() => move(-1000, 0));
    expect(svg.style.getPropertyValue("--lx")).toBe("");

    reduce = false;
    act(() => listeners.forEach((l) => l()));
    expect(svg).not.toHaveAttribute("data-still");
  });

  it("looks the same way on the scaled desktop UI as on an unscaled one", () => {
    setMedia([]);
    vi.spyOn(window, "requestAnimationFrame").mockImplementation((cb) => {
      cb(0);
      return 1;
    });
    // the launcher's Luna, 80 CSS px wide, centred at (1750, 1050) CSS px; the pointer 240 CSS px
    // to her left and 60 above. Unscaled that gives these offsets:
    const want = lookOffset(-240, -60);
    for (const rectsZoomed of [true, false]) {
      const undo = fakeScale(0.8, { width: 1440, height: 900 }, { rectsZoomed });
      const { container, unmount } = render(<Luna state="idle" track />);
      const svg = container.querySelector("svg") as SVGSVGElement;
      const k = rectsZoomed ? 0.8 : 1;
      vi.spyOn(svg, "getBoundingClientRect").mockReturnValue(rect(1710 * k, 1010 * k, 80 * k, 80 * k));
      // the pointer always comes in viewport px
      act(() => move((1750 - 240) * 0.8, (1050 - 60) * 0.8));
      expect(svg.style.getPropertyValue("--lx")).toBe(`${want.x}px`);
      expect(svg.style.getPropertyValue("--ly")).toBe(`${want.y}px`);
      unmount();
      undo();
    }
    expect(want.x).toBeLessThan(0);
  });

  it("moves the eyes less near the centre and never past the limits", () => {
    expect(lookOffset(0, 0)).toEqual({ x: 0, y: 0 });
    expect(lookOffset(24, 0)).toEqual({ x: 0.4, y: 0 });
    expect(lookOffset(0, 5000)).toEqual({ x: 0, y: 2.5 });
    expect(lookOffset(-5000, 0)).toEqual({ x: -3.5, y: 0 });
  });
});
