import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EntryMonthOption } from "../api/types";
import { ENTRY_DATES, ENTRY_MONTH_OPTIONS, ENTRY_MONTH_OPTIONS_NO_NONE } from "../test/entryFixtures";
import { ARROW_APPLY_MS, DateRangeFilter, type EntryFilter } from "./DateRangeFilter";

function setup(start: EntryFilter = {}, options: EntryMonthOption[] = ENTRY_MONTH_OPTIONS) {
  const sent: EntryFilter[] = [];
  function Harness() {
    const [value, setValue] = useState<EntryFilter>(start);
    return (
      <DateRangeFilter
        options={options}
        dates={ENTRY_DATES}
        value={value}
        onChange={(next) => {
          sent.push(next);
          setValue(next);
        }}
      />
    );
  }
  render(<Harness />);
  const button = () => screen.getByRole("button", { name: /^Formatted date:/ });
  const openPanel = () => {
    fireEvent.click(button());
    return screen.getByRole("group", { name: "Formatted date" });
  };
  return { sent, button, openPanel };
}

describe("DateRangeFilter", () => {
  const savedTz = process.env.TZ;
  afterEach(() => {
    vi.useRealTimers();
    process.env.TZ = savedTz;
  });

  it("a disclosure button with one radio group; a month applies at once", () => {
    const { sent, button, openPanel } = setup();
    expect(button()).toHaveAccessibleName("Formatted date: All");
    expect(button()).toHaveAttribute("aria-expanded", "false");
    const group = openPanel();
    expect(button()).toHaveAttribute("aria-expanded", "true");
    expect(group.tagName).toBe("FIELDSET");
    expect(within(group).getByText("The date the lead entered the funnel, or last came back into it.")).toBeInTheDocument();
    const radios = within(group).getAllByRole("radio");
    expect(radios.map((r) => r.getAttribute("aria-label") ?? r.closest("label")?.textContent)).toEqual([
      "All dates",
      "M0, December 2026, 21 leads",
      "M-1, November 2026, 34 leads",
      "M-2, October 2026, 28 leads",
      "M-3 and older, 54 leads",
      "No formatted date, 3 leads",
      "Custom range",
    ]);
    expect(within(group).getByRole("radio", { name: "All dates" })).toBeChecked();
    fireEvent.click(within(group).getByRole("radio", { name: "M-1, November 2026, 34 leads" }));
    expect(sent).toEqual([{ entry_month: "m1" }]);
    expect(button()).toHaveAccessibleName("Formatted date: M-1, November 2026");
    fireEvent.click(within(group).getByRole("radio", { name: "All dates" }));
    expect(sent.at(-1)).toEqual({});
  });

  it("the help text describes the radio group", () => {
    const { openPanel } = setup();
    expect(openPanel()).toHaveAccessibleDescription("The date the lead entered the funnel, or last came back into it.");
  });

  it("a month reached with the arrow keys applies after a short pause, only the last one passed", () => {
    vi.useFakeTimers();
    const { sent, button, openPanel } = setup();
    const group = openPanel();
    const radio = (name: RegExp | string) => within(group).getByRole("radio", { name });
    // ArrowDown from All dates to M0, then on to M-1, within the pause
    fireEvent.keyDown(radio("All dates"), { key: "ArrowDown" });
    fireEvent.click(radio(/^M0,/));
    expect(radio(/^M0,/)).toBeChecked();
    act(() => vi.advanceTimersByTime(ARROW_APPLY_MS - 50));
    expect(sent).toEqual([]);
    fireEvent.keyDown(radio(/^M0,/), { key: "ArrowDown" });
    fireEvent.click(radio(/^M-1,/));
    expect(radio(/^M-1,/)).toBeChecked();
    act(() => vi.advanceTimersByTime(ARROW_APPLY_MS - 50));
    expect(sent).toEqual([]);
    act(() => vi.advanceTimersByTime(60));
    expect(sent).toEqual([{ entry_month: "m1" }]);
    expect(button()).toHaveAccessibleName("Formatted date: M-1, November 2026");
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toHaveLength(1);
  });

  it("a click, Space or Enter after an arrow key applies at once and cancels the waiting month", () => {
    vi.useFakeTimers();
    const { sent, openPanel } = setup();
    const group = openPanel();
    const radio = (name: RegExp | string) => within(group).getByRole("radio", { name });
    fireEvent.keyDown(radio("All dates"), { key: "ArrowDown" });
    fireEvent.click(radio(/^M0,/));
    fireEvent.keyDown(radio(/^M0,/), { key: " " });
    fireEvent.click(radio(/^M-2,/));
    expect(sent).toEqual([{ entry_month: "m2" }]);
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toEqual([{ entry_month: "m2" }]);
  });

  it("arrowing onto Custom range cancels the waiting month and still waits for Apply", () => {
    vi.useFakeTimers();
    const { sent, openPanel } = setup();
    const group = openPanel();
    const radio = (name: RegExp | string) => within(group).getByRole("radio", { name });
    fireEvent.keyDown(radio("All dates"), { key: "ArrowUp" });
    fireEvent.click(radio(/^No formatted date,/));
    fireEvent.keyDown(radio(/^No formatted date,/), { key: "ArrowDown" });
    fireEvent.click(radio("Custom range"));
    expect(radio("Custom range")).toBeChecked();
    expect(within(group).getByLabelText("From")).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toEqual([]);
  });

  it("a month waiting to apply is dropped when the filter goes away", () => {
    vi.useFakeTimers();
    const onChange = vi.fn();
    const { unmount } = render(
      <DateRangeFilter options={ENTRY_MONTH_OPTIONS} dates={ENTRY_DATES} value={{}} onChange={onChange} />,
    );
    fireEvent.click(screen.getByRole("button", { name: /^Formatted date:/ }));
    const group = screen.getByRole("group", { name: "Formatted date" });
    fireEvent.keyDown(within(group).getByRole("radio", { name: "All dates" }), { key: "ArrowDown" });
    fireEvent.click(within(group).getByRole("radio", { name: /^M0,/ }));
    unmount();
    vi.advanceTimersByTime(1000);
    expect(onChange).not.toHaveBeenCalled();
  });

  /** A filter whose address lags behind: the parent applies a change only when told to. */
  function lagging(start: EntryFilter = {}) {
    const sent: EntryFilter[] = [];
    let land: (v: EntryFilter) => void = () => undefined;
    function Harness() {
      const [value, setValue] = useState<EntryFilter>(start);
      land = setValue;
      return <DateRangeFilter options={ENTRY_MONTH_OPTIONS} dates={ENTRY_DATES} value={value} onChange={(next) => sent.push(next)} />;
    }
    render(<Harness />);
    fireEvent.click(screen.getByRole("button", { name: /^Formatted date:/ }));
    const group = screen.getByRole("group", { name: "Formatted date" });
    const radio = (name: RegExp | string) => within(group).getByRole("radio", { name });
    return { sent, radio, land: (v: EntryFilter) => act(() => land(v)) };
  }

  it("shows the option chosen as checked at once, before the address names it; then the address decides", () => {
    const { sent, radio, land } = lagging();
    fireEvent.click(radio(/^M-1,/));
    expect(sent).toEqual([{ entry_month: "m1" }]);
    expect(radio(/^M-1,/)).toBeChecked();
    expect(radio("All dates")).not.toBeChecked();
    land({ entry_month: "m1" });
    expect(radio(/^M-1,/)).toBeChecked();
    // the address ends up somewhere else (Back, a link): it wins
    land({ entry_month: "m2" });
    expect(radio(/^M-2,/)).toBeChecked();
  });

  it("the month the arrow keys are on shows as checked at once; only the list read waits", () => {
    vi.useFakeTimers();
    const { sent, radio } = lagging();
    fireEvent.keyDown(radio("All dates"), { key: "ArrowDown" });
    fireEvent.click(radio(/^M0,/));
    expect(radio(/^M0,/)).toBeChecked();
    expect(sent).toEqual([]);
    act(() => vi.advanceTimersByTime(ARROW_APPLY_MS));
    expect(sent).toEqual([{ entry_month: "m0" }]);
    expect(radio(/^M0,/)).toBeChecked();
  });

  it("Enter applies a month still waiting at once", () => {
    vi.useFakeTimers();
    const { sent, radio } = lagging();
    fireEvent.keyDown(radio("All dates"), { key: "ArrowDown" });
    fireEvent.click(radio(/^M0,/));
    fireEvent.keyDown(radio(/^M0,/), { key: "Enter" });
    expect(sent).toEqual([{ entry_month: "m0" }]);
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toHaveLength(1);
  });

  it("drops a month still waiting when the panel closes or the filter changes from outside", () => {
    vi.useFakeTimers();
    const { sent, radio, land } = lagging({ entry_month: "m2" });
    fireEvent.keyDown(radio(/^M-2,/), { key: "ArrowUp" });
    fireEvent.click(radio(/^M-1,/));
    fireEvent.keyDown(document, { key: "Escape" });
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toEqual([]);
    // reopen: the applied month is checked again
    fireEvent.click(screen.getByRole("button", { name: /^Formatted date:/ }));
    expect(radio(/^M-2,/)).toBeChecked();
    fireEvent.keyDown(radio(/^M-2,/), { key: "ArrowUp" });
    fireEvent.click(radio(/^M-1,/));
    land({}); // Clear filters
    act(() => vi.advanceTimersByTime(1000));
    expect(sent).toEqual([]);
    expect(radio("All dates")).toBeChecked();
  });

  it("Custom range shows From and To and applies only on Apply or Enter", () => {
    const { sent, button, openPanel } = setup({ entry_month: "m0" });
    const group = openPanel();
    expect(within(group).queryByLabelText("From")).not.toBeInTheDocument();
    fireEvent.click(within(group).getByRole("radio", { name: "Custom range" }));
    const from = within(group).getByLabelText("From");
    const to = within(group).getByLabelText("To");
    expect(from).toHaveAttribute("type", "date");
    expect(from).toHaveAttribute("min", "2026-05-04");
    expect(to).toHaveAttribute("max", "2026-12-09");
    const apply = within(group).getByRole("button", { name: "Apply" });
    expect(apply).toBeDisabled();
    fireEvent.change(from, { target: { value: "2026-11-01" } });
    fireEvent.change(to, { target: { value: "2026-11-15" } });
    expect(sent).toEqual([]);
    fireEvent.click(apply);
    expect(sent).toEqual([{ entry_from: "2026-11-01", entry_to: "2026-11-15" }]);
    expect(button()).toHaveAccessibleName("Formatted date: 1 to 15 Nov 2026");
    // Enter in a date field applies too; one open end is allowed
    fireEvent.change(within(group).getByLabelText("To"), { target: { value: "" } });
    fireEvent.keyDown(within(group).getByLabelText("To"), { key: "Enter" });
    expect(sent.at(-1)).toEqual({ entry_from: "2026-11-01" });
    expect(button()).toHaveAccessibleName("Formatted date: From 1 Nov 2026");
  });

  it("From after To shows an announced message and sends nothing", () => {
    const { sent, openPanel } = setup();
    const group = openPanel();
    fireEvent.click(within(group).getByRole("radio", { name: "Custom range" }));
    fireEvent.change(within(group).getByLabelText("From"), { target: { value: "2026-11-20" } });
    fireEvent.change(within(group).getByLabelText("To"), { target: { value: "2026-11-05" } });
    const alert = within(group).getByRole("alert");
    expect(alert).toHaveTextContent("From must be on or before To");
    expect(within(group).getByLabelText("From")).toHaveAttribute("aria-describedby", alert.id);
    expect(within(group).getByLabelText("To")).toHaveAttribute("aria-describedby", alert.id);
    fireEvent.click(within(group).getByRole("button", { name: "Apply" }));
    fireEvent.keyDown(within(group).getByLabelText("To"), { key: "Enter" });
    expect(sent).toEqual([]);
  });

  it("Escape closes the panel and gives focus back to the button", () => {
    const { button, openPanel } = setup();
    const group = openPanel();
    within(group).getByRole("radio", { name: "All dates" }).focus();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(button()).toHaveAttribute("aria-expanded", "false");
    expect(document.activeElement).toBe(button());
  });

  it("hides No formatted date when no lead lacks one", () => {
    const { openPanel } = setup({}, ENTRY_MONTH_OPTIONS_NO_NONE);
    const group = openPanel();
    expect(within(group).queryByRole("radio", { name: /No formatted date/ })).not.toBeInTheDocument();
    expect(within(group).getAllByRole("radio")).toHaveLength(6);
  });

  it("takes month names from the server's options, not the browser's clock or zone", () => {
    process.env.TZ = "America/Los_Angeles";
    vi.useFakeTimers({ toFake: ["Date"] });
    // the browser thinks it is March 2027, early on the 1st in its own zone
    vi.setSystemTime(new Date("2027-03-01T03:00:00Z"));
    const { button, openPanel } = setup({ entry_month: "m1" });
    expect(button()).toHaveAccessibleName("Formatted date: M-1, November 2026");
    const group = openPanel();
    expect(within(group).getByRole("radio", { name: "M0, December 2026, 21 leads" })).toBeInTheDocument();
    expect(within(group).getByRole("radio", { name: "M-2, October 2026, 28 leads" })).toBeInTheDocument();
  });
});
