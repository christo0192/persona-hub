import { fireEvent, render, screen, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { EntryMonthOption } from "../api/types";
import { ENTRY_DATES, ENTRY_MONTH_OPTIONS, ENTRY_MONTH_OPTIONS_NO_NONE } from "../test/entryFixtures";
import { DateRangeFilter, type EntryFilter } from "./DateRangeFilter";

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
