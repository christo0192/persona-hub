import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AppError } from "../api/errors";
import type { ExportProgress } from "../export/common";
import { CANCELLED_TEXT, ExportButton, type ExportJob } from "./ExportButton";

/** A job the test drives step by step. */
function controlled() {
  let report: (p: ExportProgress) => void = () => undefined;
  let finish: (text: string) => void = () => undefined;
  let fail: (e: unknown) => void = () => undefined;
  let signal: AbortSignal | null = null;
  const job: ExportJob = (ctl) =>
    new Promise((resolve, reject) => {
      signal = ctl.signal;
      report = ctl.onProgress;
      finish = (text) => resolve({ kind: "saved", text });
      fail = reject;
      ctl.signal.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    });
  return { job, report: (p: ExportProgress) => report(p), finish: (t: string) => finish(t), fail: (e: unknown) => fail(e), signal: () => signal };
}

describe("ExportButton", () => {
  it("shows progress and Cancel while running, with focus on Cancel, then the result with focus back", async () => {
    const j = controlled();
    render(<ExportButton job={j.job} noun="leads" testId="x" />);
    const button = screen.getByRole("button", { name: "Export to Excel" });
    await act(async () => fireEvent.click(button));
    const cancel = screen.getByRole("button", { name: "Cancel" });
    expect(document.activeElement).toBe(cancel);
    expect(screen.getByRole("status")).toHaveTextContent("Starting the export");
    act(() => j.report({ phase: "loading", sent: 0, total: 12345 }));
    expect(screen.getByRole("status")).toHaveTextContent("Exporting 0 of 12,345 leads");
    // within the same tenth the words do not change (no flood of announcements); the bar does
    act(() => j.report({ phase: "loading", sent: 1000, total: 12345 }));
    expect(screen.getByRole("status")).toHaveTextContent("Exporting 0 of 12,345 leads");
    expect(screen.getByLabelText("Export progress")).toHaveAttribute("value", "1000");
    act(() => j.report({ phase: "loading", sent: 4000, total: 12345 }));
    expect(screen.getByRole("status")).toHaveTextContent("Exporting 4,000 of 12,345 leads");
    act(() => j.report({ phase: "building" }));
    expect(screen.getByRole("status")).toHaveTextContent("Building the file");
    await act(async () => j.finish("Downloaded Persona Hub leads 2026-12-10 14-32 IST.xlsx (12,345 leads)"));
    expect(screen.getByRole("status")).toHaveTextContent("Downloaded Persona Hub leads 2026-12-10 14-32 IST.xlsx (12,345 leads)");
    expect(screen.queryByRole("button", { name: "Cancel" })).toBeNull();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Export to Excel" }));
  });

  it("cancels: aborts the job and says nothing was downloaded", async () => {
    const j = controlled();
    render(<ExportButton job={j.job} noun="leads" />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Cancel" })));
    expect(j.signal()?.aborted).toBe(true);
    expect(screen.getByRole("status")).toHaveTextContent(CANCELLED_TEXT);
    expect(screen.getByRole("button", { name: "Export to Excel" })).toBeInTheDocument();
  });

  it("shows the cap refusal as it is, and errors in plain words", async () => {
    render(<ExportButton job={async () => ({ kind: "refused", text: "This list has 112,340 leads. An export holds at most 100,000." })} noun="leads" />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    expect(screen.getByRole("status")).toHaveTextContent("This list has 112,340 leads. An export holds at most 100,000.");
  });

  it("offers Try again after an error that a new run can fix, not after not_authorised", async () => {
    const { unmount } = render(
      <ExportButton
        job={async () => {
          throw new AppError("server");
        }}
        noun="leads"
      />,
    );
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    expect(screen.getByRole("status")).toHaveTextContent("This did not load.");
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
    unmount();
    render(
      <ExportButton
        job={async () => {
          throw new AppError("not_authorised", { code: "not_authorised" });
        }}
        noun="leads"
      />,
    );
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    expect(screen.getByRole("status")).toHaveTextContent("Export to Excel is not available for your account.");
    expect(screen.getByRole("button", { name: "Export to Excel" })).toBeInTheDocument();
  });

  it("stops a running export when it goes away", async () => {
    const j = controlled();
    const { unmount } = render(<ExportButton job={j.job} noun="leads" />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    unmount();
    expect(j.signal()?.aborted).toBe(true);
  });

  it("stays in place but unavailable, with its reason beside it and read with it", async () => {
    let ran = 0;
    const job: ExportJob = async () => {
      ran += 1;
      return { kind: "saved", text: "done" };
    };
    const { rerender } = render(<ExportButton job={job} noun="leads" testId="x" disabledReason="Check a lead status first" />);
    const button = screen.getByRole("button", { name: "Export to Excel" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Check a lead status first");
    expect(screen.getByTestId("x-hint")).toHaveTextContent("Check a lead status first");
    button.focus();
    expect(document.activeElement).toBe(button);
    await act(async () => fireEvent.click(button));
    expect(ran).toBe(0);
    rerender(<ExportButton job={job} noun="leads" testId="x" disabledReason={null} />);
    expect(screen.getByRole("button", { name: "Export to Excel" })).not.toHaveAttribute("aria-disabled");
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    expect(ran).toBe(1);
  });

  it("keeps a running export going when it becomes unavailable (a status cleared mid-run)", async () => {
    const j = controlled();
    const { rerender } = render(<ExportButton job={j.job} noun="leads" testId="x" />);
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Export to Excel" })));
    rerender(<ExportButton job={j.job} noun="leads" testId="x" disabledReason="Check a lead status first" />);
    expect(j.signal()?.aborted).toBe(false);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
    await act(async () => j.finish("Downloaded file.xlsx (3 leads)"));
    expect(j.signal()?.aborted).toBe(false);
  });
});
