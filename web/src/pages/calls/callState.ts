/**
 * What a call's analysis state says on screen (design 11.5, "What the PA sees"). The inputs are
 * what api.recent_calls and api.call_card return: analysis_state, delayed, the call's start and
 * length, and (on the call card) the job's queue time.
 *
 * The design's "(usually about N minutes)" after "Waiting for the transcript" needs the measured
 * median transcript lag, which no function available to every role returns, so it is left out.
 */
import type { AnalysisState } from "../../api/types";
import type { Tone } from "../../lib/labels";
import { shortDayOf, timeIst } from "../../lib/format";

/** The list and the panel re-read this often while a call can still change. */
export const POLL_MS = 30_000;

export const callHref = (callId: string) => `/calls/${encodeURIComponent(callId)}`;

/** "2 Dec, 14:05" in IST. */
export const when = (ts: string) => `${shortDayOf(ts)}, ${timeIst(ts)}`;

export interface CallStateInput {
  analysis_state: AnalysisState;
  delayed: boolean;
  started_at: string;
  duration_ms: number | null;
  /** api.call_card job.created_at: when the call was queued for analysis. */
  queued_at?: string | null;
}

export interface CallStateText {
  /** Short label for the status dot. */
  label: string;
  tone: Tone;
  /** The sentence from the design, when there is one. */
  detail: string | null;
}

/** "15 min", "Under 1 min", or "" when the length is unknown. */
export function minutes(ms: number | null): string {
  if (ms == null) return "";
  const m = Math.round(ms / 60000);
  return m < 1 ? "Under 1 min" : `${m} min`;
}

/** What happens to a failed call (worker job_runner and db/queue): any retries happen within
 * minutes, before the call is marked failed; after that nothing retries it, not the data refresh
 * either. Only a new transcript of the call starts a new analysis. */
export const FAILED_DETAIL = "It will not be retried automatically. A new transcript of this call would be analysed.";

/** The states that do not change again by themselves, so the list stops re-reading. A failed call
 * stays failed unless a new transcript arrives, so it counts as settled here. */
export function isSettled(c: Pick<CallStateInput, "analysis_state">): boolean {
  return ["ready", "no_transcript", "not_eligible", "failed"].includes(c.analysis_state);
}

export function callStateText(c: CallStateInput): CallStateText {
  if (c.delayed && c.analysis_state !== "ready") {
    const queued = c.queued_at ? ` Queued at ${timeIst(c.queued_at)};` : "";
    return {
      label: "Analysis delayed",
      tone: "warn",
      detail: `AI capacity is paused.${queued}${queued ? " it" : " It"} will run as soon as capacity returns.`,
    };
  }
  switch (c.analysis_state) {
    case "logged":
    case "waiting_transcript": {
      const len = minutes(c.duration_ms);
      return {
        label: "Waiting for the transcript",
        tone: "neu",
        detail: `Call logged at ${timeIst(c.started_at)}${len ? `, ${len.toLowerCase()}` : ""}.`,
      };
    }
    case "analysing":
      return { label: "Analysing", tone: "neu", detail: null };
    case "ready":
      return { label: "Analysed", tone: "ok", detail: null };
    case "no_transcript":
      return { label: "No transcript for this call", tone: "neu", detail: null };
    case "failed":
      return { label: "Could not analyse this call", tone: "bad", detail: FAILED_DETAIL };
    case "not_eligible":
      return { label: "Not analysed", tone: "neu", detail: "This call does not qualify for analysis." };
  }
}
