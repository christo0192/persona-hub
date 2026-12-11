/**
 * "Export to Excel": a button that runs an export job and, while it runs, a status line, a
 * progress bar and Cancel in its place. The job's code is loaded only on click (the job function
 * imports it), so the pages do not carry the workbook writer. Focus moves to Cancel at the start
 * and back to the button at the end; the status line is announced politely and changes at most
 * every tenth of the way, so a screen reader is not flooded.
 */
import { useEffect, useId, useRef, useState } from "react";
import { messageFor, toAppError } from "../api/errors";
import type { ExportOutcome, ExportProgress } from "../export/common";
import { fmt } from "../lib/format";
import "./exportButton.css";

export type ExportJob = (ctl: { signal: AbortSignal; onProgress: (p: ExportProgress) => void }) => Promise<ExportOutcome>;

type State =
  | { phase: "idle"; message: string | null; retry: boolean }
  | { phase: "running"; message: string; value: number | null; max: number | null };

/** The status words for a step; `noun` is what is counted ("leads"). */
export function progressText(p: ExportProgress, noun: string): string {
  switch (p.phase) {
    case "starting":
      return "Starting the export";
    case "loading":
      return `Exporting ${fmt(p.sent)} of ${fmt(p.total)} ${noun}`;
    case "preparing":
      return "Preparing the file";
    case "building":
      return "Building the file";
  }
}

/** The code the leads export gives a rate-limit answer to one of its pages (kept here so the
 * export code stays out of the page until someone exports). */
export const PAGE_RATE_LIMITED = "rate_limited_page";

/** What to say when an export fails, and whether trying again can help. */
export function exportErrorText(error: unknown): { text: string; retry: boolean } {
  if (error instanceof RangeError) return { text: "The file was too large for this browser. Narrow the filters and export again.", retry: false };
  const e = toAppError(error);
  // a page answered "too many requests": the hourly limit on lists, not on exports
  if (e.kind === "rate_limited" && e.code === PAGE_RATE_LIMITED) return { text: "Too many requests in the last hour. Try again later.", retry: false };
  if (e.kind === "rate_limited") return { text: "You have exported a lot in the last hour. Try again later.", retry: false };
  if (e.kind === "invalid_state" && (e.detail === "export_expired" || e.code === "export_expired")) {
    return { text: "The export took too long and stopped. Export again.", retry: true };
  }
  if (e.kind === "not_authorised") return { text: "Export to Excel is not available for your account.", retry: false };
  if (e.kind === "session_expired") return { text: messageFor("session_expired"), retry: false };
  return { text: `This did not load. ${e.message}`, retry: true };
}

export const CANCELLED_TEXT = "Export cancelled. Nothing was downloaded.";

export function ExportButton({
  job,
  noun,
  testId,
  disabledReason,
}: {
  job: ExportJob;
  noun: string;
  testId?: string;
  /** when set, the button cannot start an export and this short reason is shown beside it */
  disabledReason?: string | null;
}) {
  const hintId = useId();
  const [state, setState] = useState<State>({ phase: "idle", message: null, retry: false });
  const ctl = useRef<AbortController | null>(null);
  const button = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const announced = useRef(-1);
  const wasRunning = useRef(false);

  // stop a running export when the component goes away (another page, another lead)
  useEffect(() => () => ctl.current?.abort(), []);

  useEffect(() => {
    if (state.phase === "running" && !wasRunning.current) cancel.current?.focus();
    if (state.phase === "idle" && wasRunning.current) button.current?.focus();
    wasRunning.current = state.phase === "running";
  }, [state.phase]);

  const onProgress = (p: ExportProgress) => {
    if (p.phase === "loading") {
      const tenth = p.total > 0 ? Math.floor((10 * p.sent) / p.total) : 0;
      setState((s) => {
        const message = tenth !== announced.current || s.phase !== "running" ? progressText(p, noun) : s.message;
        announced.current = tenth;
        return { phase: "running", message, value: p.sent, max: p.total };
      });
      return;
    }
    announced.current = -1;
    setState({ phase: "running", message: progressText(p, noun), value: null, max: null });
  };

  const start = async () => {
    if (ctl.current) return;
    const c = new AbortController();
    ctl.current = c;
    announced.current = -1;
    setState({ phase: "running", message: "Starting the export", value: null, max: null });
    try {
      const out = await job({ signal: c.signal, onProgress: (p) => !c.signal.aborted && onProgress(p) });
      setState({ phase: "idle", message: c.signal.aborted ? CANCELLED_TEXT : out.text, retry: false });
    } catch (e) {
      if (c.signal.aborted) setState({ phase: "idle", message: CANCELLED_TEXT, retry: false });
      else {
        const { text, retry } = exportErrorText(e);
        setState({ phase: "idle", message: text, retry });
      }
    } finally {
      ctl.current = null;
    }
  };

  const running = state.phase === "running";
  // unavailable: still shown and focusable, with the reason beside it and read with it
  const off = !running && !!disabledReason;
  return (
    <div className="xp" data-testid={testId}>
      <span className="xp-msg" role="status" aria-live="polite" data-testid={testId ? `${testId}-status` : undefined}>
        {state.message ?? ""}
      </span>
      {off ? (
        <span className="xp-msg" id={hintId} data-testid={testId ? `${testId}-hint` : undefined}>
          {disabledReason}
        </span>
      ) : null}
      {running ? (
        <>
          <progress
            className="xp-bar"
            aria-label="Export progress"
            {...(state.max ? { max: Math.max(state.max, state.value ?? 0), value: Math.min(state.value ?? 0, Math.max(state.max, state.value ?? 0)) } : {})}
          />
          <button type="button" className="btn btn-sm" ref={cancel} onClick={() => ctl.current?.abort()}>
            Cancel
          </button>
        </>
      ) : (
        <button
          type="button"
          className="btn btn-sm"
          ref={button}
          aria-disabled={off || undefined}
          aria-describedby={off ? hintId : undefined}
          onClick={() => {
            if (!off) void start();
          }}
        >
          {state.retry && !off ? "Try again" : "Export to Excel"}
        </button>
      )}
    </div>
  );
}
