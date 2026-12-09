/**
 * Lead chat, pure logic for the panel: which questions to suggest, the words for each thinking
 * step, how an answer's plain text becomes paragraphs and bullets, the basis line of the
 * "what worked" block, and which look Luna has. No React here; the data layer is api/chat.ts.
 */
import { isFinal, unavailableWords } from "../../../api/chat";
import type { AppError } from "../../../api/errors";
import type { ChatAnswer, ChatGroupBasis, ChatProgress, ChatProgressDetail, ChatStatus, ChatTurn, OpenLead } from "../../../api/types";
import { fmt, pl } from "../../../lib/format";
import type { LunaState, LunaStep } from "./Luna";

// ---------------------------------------------------------------------------
// Suggested questions
// ---------------------------------------------------------------------------

export const SUGGESTED = {
  situation: "What has this lead told us about their situation and goals?",
  promises: "What did we promise this lead, and is anything overdue?",
  holding: "What is holding this lead back from enrolling?",
  opener: "How should I open the next call?",
  worked: "What worked with enrolled leads like this one?",
} as const;

/** True when the lead has a persona (or a suggested one) that a "what worked" group can rest on. */
export function hasPersona(data: Pick<OpenLead, "persona">): boolean {
  const p = data.persona;
  if (!p) return false;
  const code = p.persona_code === "PROV" ? p.persona_suggested : p.persona_code;
  return !!code && /^P\d\d$/.test(code);
}

/** The suggested questions for an empty thread, in order. */
export function suggestedQuestions(data: Pick<OpenLead, "lead" | "state" | "persona">): string[] {
  const promiseFirst = data.state.todo_reason === "overdue_promise" || data.state.todo_reason === "promise_due_today";
  const out: string[] = promiseFirst ? [SUGGESTED.promises, SUGGESTED.situation] : [SUGGESTED.situation, SUGGESTED.promises];
  if (!data.lead.enrolled) out.push(SUGGESTED.holding);
  out.push(SUGGESTED.opener);
  if (hasPersona(data)) out.push(SUGGESTED.worked);
  return out;
}

// ---------------------------------------------------------------------------
// Thinking steps
// ---------------------------------------------------------------------------

export const STEP_ORDER: readonly LunaStep[] = ["queued", "reading", "asking", "checking"];

/**
 * The step a turn is on (a finished turn has none). Fetching and reading the call transcripts are
 * part of Luna's reading step (no look of their own); a step this app does not know reads as reading.
 */
export function stepOf(progress: ChatProgress | null | undefined): LunaStep {
  if (!progress || progress === "finished") return "queued";
  return (STEP_ORDER as readonly string[]).includes(progress) ? (progress as LunaStep) : "reading";
}

function count(n: unknown, one: string, many?: string): string | null {
  return typeof n === "number" && Number.isFinite(n) && n >= 0 ? `${fmt(n)} ${pl(n, one, many)}` : null;
}

/** "Reading this lead's record: 6 calls, 14 points, 2 promises, and figures from 46 enrolled leads like this one" */
export function readingWords(detail: ChatProgressDetail | null | undefined): string {
  const d = detail ?? {};
  const parts = [count(d.calls, "call"), count(d.items, "point"), count(d.promises, "promise")].filter(Boolean);
  let out = "Reading this lead's record";
  if (parts.length) out += `: ${parts.join(", ")}`;
  if (typeof d.group_leads === "number" && d.group_leads > 0) {
    out += `${parts.length ? "," : ""} and figures from ${fmt(d.group_leads)} enrolled ${pl(d.group_leads, "lead")} like this one`;
  }
  return out;
}

/**
 * The reading step's words while the call transcripts are fetched or read, from the detail the
 * worker sent (tx_missing and waiting while fetching, tx_calls and tx_total once reading them); null
 * when there is neither (the record's words apply).
 */
export function transcriptStepWords(detail: ChatProgressDetail | null | undefined): string | null {
  const d = detail ?? {};
  const isCount = (n: unknown): n is number => typeof n === "number" && Number.isFinite(n) && n >= 0;
  if (isCount(d.tx_calls)) {
    return isCount(d.tx_total) && d.tx_total >= d.tx_calls && d.tx_total > 0
      ? `Reading the call transcripts: ${fmt(d.tx_calls)} of ${fmt(d.tx_total)} ${pl(d.tx_total, "call")}`
      : `Reading the call transcripts: ${fmt(d.tx_calls)} ${pl(d.tx_calls, "call")}`;
  }
  if (d.waiting === true) return "Another question is fetching this lead's transcripts";
  if (isCount(d.tx_missing)) {
    return `Fetching the call transcripts: ${fmt(d.tx_missing)} ${pl(d.tx_missing, "call")}. The first question on a lead takes about a minute longer`;
  }
  return null;
}

/** The words for one step. `position` is the number of questions ahead while queued. */
export function stepWords(step: LunaStep, detail?: ChatProgressDetail | null, position?: number | null): string {
  switch (step) {
    case "queued":
      return position && position > 0
        ? `Waiting to start: ${fmt(position)} ${pl(position, "question")} ahead of yours`
        : "Waiting to start";
    case "reading":
      return transcriptStepWords(detail) ?? readingWords(detail);
    case "asking":
      return "Writing the answer";
    case "checking":
      return "Checking the answer against the record";
  }
}

/** The steps that have happened, oldest first, each with its words and whether it is the current one. */
export function stepsSoFar(
  step: LunaStep,
  detail?: ChatProgressDetail | null,
  position?: number | null,
): { step: LunaStep; words: string; current: boolean }[] {
  const upTo = STEP_ORDER.indexOf(step);
  return STEP_ORDER.slice(0, upTo + 1).map((s, i) => ({
    step: s,
    words: s === "queued" && i < upTo ? "Started" : stepWords(s, detail, position),
    current: i === upTo,
  }));
}

/** Merge the detail of a later poll into what is known (the worker may send a smaller detail at a later step). */
export function mergeDetail(known: ChatProgressDetail, next: ChatProgressDetail | null | undefined): ChatProgressDetail {
  if (!next) return known;
  const out: ChatProgressDetail = { ...known };
  for (const [k, v] of Object.entries(next)) if (v !== undefined && v !== null) out[k] = v;
  return out;
}

/** "0:07", "1:25" */
export function elapsedWords(ms: number): string {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

// ---------------------------------------------------------------------------
// Answers
// ---------------------------------------------------------------------------

export type TextBlock = { kind: "p"; text: string } | { kind: "ul"; items: string[] };

const BULLET = /^\s*(?:-|•|\*)\s+/;

/** Plain answer text as paragraphs and "- " bullet lists. Never HTML, never Markdown links. */
export function textBlocks(text: string | null | undefined): TextBlock[] {
  const out: TextBlock[] = [];
  for (const raw of String(text ?? "").replace(/\r\n?/g, "\n").split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    if (BULLET.test(line)) {
      const item = line.replace(BULLET, "").trim();
      if (!item) continue;
      const last = out[out.length - 1];
      if (last?.kind === "ul") last.items.push(item);
      else out.push({ kind: "ul", items: [item] });
    } else {
      out.push({ kind: "p", text: line });
    }
  }
  return out;
}

const BASIS_WORDS: Record<ChatGroupBasis["kind"], string> = {
  persona_experience_role: "same persona, experience and role",
  persona_experience: "same persona and experience",
  persona_role: "same persona and role",
  persona: "same persona",
  experience_role: "same experience and role",
};

/** "46 enrolled leads: same persona and experience" (never anything about this lead itself). */
export function basisWords(basis: ChatGroupBasis | null | undefined): string | null {
  if (!basis || typeof basis.leads !== "number" || basis.leads <= 0) return null;
  const what = BASIS_WORDS[basis.kind] ?? "a similar group";
  const fit = basis.best_fit && basis.kind.startsWith("persona") ? " (best-fit persona)" : "";
  return `${fmt(basis.leads)} enrolled ${pl(basis.leads, "lead")}: ${what}${fit}`;
}

/** The small muted line under an answer: partial coverage and low confidence, in words; null when neither. */
export function caveatWords(answer: Pick<ChatAnswer, "coverage" | "confidence">): string | null {
  const out: string[] = [];
  if (answer.coverage === "partial") out.push("Part of this lead's record was not available for this answer.");
  if (answer.coverage === "none") out.push("Little of this lead's record could be used for this answer.");
  if (answer.confidence === "low") out.push("Luna is not sure about this answer.");
  return out.length ? out.join(" ") : null;
}

/** The first line of an empty thread: what Luna's answers rest on. */
export function emptyThreadWords(status: Pick<ChatStatus, "transcripts"> | null | undefined): string {
  return status?.transcripts
    ? "Luna only knows this lead. Answers use this lead's calls, call notes and record."
    : "Luna only knows this lead. Answers use only this lead's calls and record.";
}

/** The text the Copy button puts on the clipboard: the answer and its next steps, plain. */
export function copyText(answer: ChatAnswer): string {
  const lines = [answer.text.trim()];
  const steps = (answer.next_steps ?? []).filter((s) => s && s.trim());
  if (steps.length) lines.push("", "Next steps:", ...steps.map((s) => `- ${s.trim()}`));
  return lines.join("\n");
}

/** A call id the app links to: letters, digits, underscore and hyphen only (never "..", "/" or "?"). */
export const CALL_ID = /^[A-Za-z0-9_-]{1,64}$/;

/** The citation's call link, or null when it has no call or the call id is not a plain id. */
export function citationHref(callId: string | null | undefined, href: string | null): string | null {
  return href && callId && CALL_ID.test(callId) ? href : null;
}

// ---------------------------------------------------------------------------
// The thread
// ---------------------------------------------------------------------------

/**
 * One list, oldest first, from the first page (newest first), the earlier pages (each newest
 * first) and the turn being followed. A request id appears once; the newest copy wins.
 */
export function mergeThread(firstPage: ChatTurn[], earlierPages: ChatTurn[][], active: ChatTurn | null): ChatTurn[] {
  const byId = new Map<number, ChatTurn>();
  for (const page of earlierPages) for (const t of page) byId.set(t.request_id, t);
  for (const t of firstPage) byId.set(t.request_id, t);
  if (active) {
    const have = byId.get(active.request_id);
    // a finished copy from the server beats a stale open one from the poller
    if (!have || !isFinal(have.state) || isFinal(active.state)) byId.set(active.request_id, active);
  }
  return [...byId.values()].sort((a, b) => a.request_id - b.request_id);
}


/** Shown for a question that never got through the full masker. */
export const WITHHELD = "[withheld]";

// ---------------------------------------------------------------------------
// Availability and Luna's look
// ---------------------------------------------------------------------------

const ASLEEP_REASONS = new Set(["hours", "closing", "worker_down"]);

/** True when the unavailable reason is one Luna sleeps through (working hours, closing time, worker down). */
export function isAsleepReason(reason: string | null | undefined): boolean {
  return !!reason && ASLEEP_REASONS.has(reason);
}

/** The words for an ask that failed before it reached the queue, or a refused ask. */
export function askErrorWords(error: AppError): string {
  switch (error.kind) {
    case "rate_limited":
      return unavailableWords("rate_limited") ?? error.message;
    case "maintenance":
      return unavailableWords("maintenance") ?? error.message;
    case "invalid_input":
      return "Questions are 2 to 500 characters. Change the question and ask again.";
    case "not_found":
      return "You can no longer open this lead.";
    case "not_authorised":
    case "session_expired":
      return error.message;
    default:
      return error.message;
  }
}

/** The unavailable line for the composer, or null when chat is open or the hold is the caller's own question here. */
export function composerBlock(status: ChatStatus | null | undefined, leadId: string, writesPaused: boolean): string | null {
  if (writesPaused) return unavailableWords("maintenance");
  if (!status || status.available) return null;
  if (status.reason === "one_at_a_time" && status.pending_lead_id === leadId) return null;
  if (!status.reason) return "Chat is not available right now. Try again in a few minutes.";
  return unavailableWords(status.reason, status, leadId);
}

/** What Luna on the launcher (and in the panel header) shows. */
export function lunaStateFor(input: {
  status: ChatStatus | null | undefined;
  thinking: LunaStep | null;
  arrived: "done" | "error" | null;
  typing: boolean;
}): LunaState {
  if (input.thinking) return "thinking";
  if (input.arrived) return input.arrived;
  if (input.status && !input.status.available && isAsleepReason(input.status.reason)) return "asleep";
  if (input.typing) return "listening";
  return "idle";
}
