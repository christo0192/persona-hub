/**
 * The virtual rows' maths on the scaled desktop UI (tokens.css zooms <html> by 0.8): the
 * virtualiser reads scrollTop in CSS px, so its row and box sizes must be CSS px too. In jsdom
 * the browser is played by fakeScale() and mocked client rects: each row is 72 CSS px (57.6 on
 * screen), the scroll box 720 CSS px (576 on screen). The estimate is the true row height, so
 * rows not yet measured agree with measured ones. Taking the client rects as they come (the
 * library's own measure) sizes rows at 58 and the box at 576, and these spacer heights and
 * first rows come out wrong.
 */
import { render, screen, act } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeScale, rect } from "../test/scale";
import { DataTable, type Column } from "./DataTable";

interface Row {
  id: string;
}
const ROWS: Row[] = Array.from({ length: 200 }, (_, i) => ({ id: `SYN-${String(i).padStart(6, "0")}` }));
const COLUMNS: Column<Row>[] = [{ id: "lead", header: "Lead ID", cell: (r) => r.id }];
const ROW = 72;
const BOX = 720;
const OVERSCAN = 8;

let undo: (() => void) | null = null;
afterEach(() => {
  undo?.();
  undo = null;
});

/** Renders the virtual table with every client rect reported at `scale`, scrolled to `top` CSS px. */
function table(scale: number, top: number) {
  if (scale !== 1) undo = fakeScale(scale);
  const real = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
    if (this.matches(".tw.virt")) return rect(0, 0, 1000 * scale, BOX * scale);
    if (this.matches("tbody tr:not(.vpad)")) return rect(0, 0, 1000 * scale, ROW * scale);
    return real.call(this);
  });
  render(
    <MemoryRouter>
      <DataTable caption="Leads" columns={COLUMNS} rows={ROWS} getRowId={(r) => r.id} virtual={{ maxHeight: BOX, estimateRowHeight: ROW }} testId="t" />
    </MemoryRouter>,
  );
  const scroller = screen.getByTestId("t");
  Object.defineProperty(scroller, "scrollTop", { configurable: true, value: top });
  act(() => {
    scroller.dispatchEvent(new Event("scroll"));
  });
  // the spacer rows sit before and after the rendered rows (each only when it has height)
  const body = Array.from(scroller.querySelectorAll<HTMLElement>("tbody > tr"));
  const spacer = (tr: HTMLElement | undefined) => (tr?.classList.contains("vpad") ? parseFloat((tr.firstElementChild as HTMLElement).style.height) : 0);
  const rows = body.filter((tr) => !tr.classList.contains("vpad"));
  return {
    first: Number(rows[0]?.getAttribute("data-index")),
    last: Number(rows[rows.length - 1]?.getAttribute("data-index")),
    padTop: spacer(body[0]),
    padBottom: spacer(body[body.length - 1]),
  };
}

/** What the rows and spacers must be for 72px rows in a 720px box scrolled to `top` (all CSS px). */
function expected(top: number) {
  const first = Math.max(0, Math.floor(top / ROW) - OVERSCAN);
  const lastVisible = Math.min(ROWS.length - 1, Math.ceil((top + BOX) / ROW) - 1);
  const last = Math.min(ROWS.length - 1, lastVisible + OVERSCAN);
  return { first, last, padTop: first * ROW, padBottom: (ROWS.length - 1 - last) * ROW };
}

describe("DataTable virtual rows", () => {
  for (const scale of [0.8, 1]) {
    for (const top of [600, 1800, 3000, ROWS.length * ROW - BOX]) {
      it(`at scale ${scale}, scrolled to ${top}: rows, first row and spacers in CSS px`, () => {
        const got = table(scale, top);
        const want = expected(top);
        expect(got.first).toBe(want.first);
        expect(got.last).toBe(want.last);
        expect(got.padTop).toBe(want.padTop);
        expect(got.padBottom).toBe(want.padBottom);
        // spacers plus rendered rows add up to the whole list: nothing shifted, no band
        expect(got.padTop + (got.last - got.first + 1) * ROW + got.padBottom).toBe(ROWS.length * ROW);
      });
    }
  }
});
