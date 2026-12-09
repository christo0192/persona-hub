/**
 * Lead chat, data layer only: the hooks a chat panel uses and the pure helpers behind them.
 *
 *   useChatOpen(leadId)   the caller's thread on the lead (api.chat_open) and chat's status
 *   useChatAsk(leadId)    put a question in the queue (api.chat_ask), with its own client key
 *   useChatPoll(...)      follow one question until it is final (api.chat_poll)
 *   useChatClear(leadId)  delete the caller's finished turns on the lead (api.chat_clear)
 *
 * The polling schedule (pollDelayMs, pollPlan): first poll 2 s after the ask, then every 2 s
 * until 20 s have passed, every 3 s until 60 s, every 5 s until 180 s (240 s once the turn has
 * shown the "fetching" step: the first question on a lead fetches its call transcripts), then stop
 * ("too slow"; one poll per "Check again"). Stop at once on a final state, on not_found (the lead left the
 * caller's scope) and on not_authorised. Wait 30 s after rate_limited. Nothing is polled while the
 * tab is hidden; it polls at once when the tab is visible again. A pending turn from chat_open
 * resumes the schedule from its asked_at.
 *
 * Chat is hidden (nothing renders) when status.reason is "role" or "off". No UI here.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useInfiniteQuery, useMutation, useQuery, useQueryClient, type InfiniteData } from "@tanstack/react-query";
import { toAppError, type AppError, type AppErrorKind, messageFor } from "./errors";
import { api } from "./functions";
import type {
  ChatAskResult,
  ChatCitation,
  ChatClearResult,
  ChatOpen,
  ChatPollResult,
  ChatReason,
  ChatState,
  ChatStatus,
  ChatTranscriptMissingKey,
  ChatTranscriptReason,
  ChatTranscriptUse,
  ChatTurn,
} from "./types";
import { fmt, pl, shortDayOf, TZ } from "../lib/format";

export const chatKeys = {
  open: (leadId: string) => ["chat_open", leadId] as const,
  poll: (requestId: number) => ["chat_poll", requestId] as const,
};

export const FINAL_STATES: readonly ChatState[] = ["done", "failed", "expired", "refused"];
/** Polling stops this long after the ask ("too slow"). */
export const POLL_GIVE_UP_MS = 180_000;
/** ...or this long once the turn has shown the "fetching" step (its transcripts are being fetched). */
export const POLL_GIVE_UP_SLOW_MS = 240_000;
/** Wait after a rate-limited poll. */
export const RATE_LIMIT_WAIT_MS = 30_000;
/** Typed questions are 2 to 500 characters (the server counts after trimming). */
export const QUESTION_MAX = 500;

export function isFinal(state: ChatState | null | undefined): boolean {
  return state != null && FINAL_STATES.includes(state);
}

/** Chat shows nothing at all for these reasons. */
export function isChatHidden(status: ChatStatus | null | undefined): boolean {
  return status?.reason === "role" || status?.reason === "off";
}

/**
 * The delay before the next poll, by the time since the ask; null when polling should stop.
 * `slow`: the turn has shown the "fetching" step, so polling gives up at 240 s instead of 180 s.
 */
export function pollDelayMs(elapsedMs: number, opts?: { slow?: boolean }): number | null {
  const t = Math.max(0, elapsedMs);
  if (t >= (opts?.slow ? POLL_GIVE_UP_SLOW_MS : POLL_GIVE_UP_MS)) return null;
  if (t < 20_000) return 2_000;
  if (t < 60_000) return 3_000;
  return 5_000;
}

/** Milliseconds since the ask (never negative). */
export function elapsedSince(askedAt: string, now: number = Date.now()): number {
  const at = Date.parse(askedAt);
  return Number.isNaN(at) ? 0 : Math.max(0, now - at);
}

export type PollPlan =
  | { action: "wait"; ms: number }
  | { action: "pause" }
  | { action: "stop"; why: "final" | "not_found" | "not_authorised" | "too_slow" };

/** What the poller does next, from the last answer (or error), the time since the ask and the tab. */
export function pollPlan(input: {
  state: ChatState | null;
  errorKind: AppErrorKind | null;
  elapsedMs: number;
  hidden: boolean;
  /** the turn has shown the "fetching" step (gives up at 240 s) */
  slow?: boolean;
}): PollPlan {
  if (isFinal(input.state)) return { action: "stop", why: "final" };
  if (input.errorKind === "not_found") return { action: "stop", why: "not_found" };
  if (input.errorKind === "not_authorised" || input.errorKind === "session_expired") {
    return { action: "stop", why: "not_authorised" };
  }
  const delay = pollDelayMs(input.elapsedMs, { slow: input.slow });
  if (delay === null) return { action: "stop", why: "too_slow" };
  if (input.hidden) return { action: "pause" };
  if (input.errorKind === "rate_limited") return { action: "wait", ms: RATE_LIMIT_WAIT_MS };
  return { action: "wait", ms: delay };
}

/** "Tue 16 Dec, 09:30" in IST. */
export function chatWhen(ts: string): string {
  const out: Record<string, string> = {};
  const fmt = new Intl.DateTimeFormat("en-GB", {
    timeZone: TZ,
    weekday: "short",
    day: "numeric",
    month: "short",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  for (const p of fmt.formatToParts(new Date(ts))) out[p.type] = p.value;
  return `${out.weekday} ${out.day} ${out.month}, ${out.hour}:${out.minute}`;
}

/** Every reason the box can be unavailable for, besides the status reasons. */
export type ChatUnavailable = ChatReason | "maintenance" | "rate_limited";

/**
 * The one line shown when the box is unavailable, or null when chat is hidden (role, off).
 * `leadId` is the lead on screen: one_at_a_time on this same lead means its own question is open.
 */
export function unavailableWords(
  reason: ChatUnavailable,
  status?: Partial<Pick<ChatStatus, "until" | "opens_at" | "user_day_max" | "pending_lead_id">>,
  leadId?: string,
): string | null {
  const opens = status?.opens_at ? chatWhen(status.opens_at) : "the next working day";
  const until = status?.until ? chatWhen(status.until) : "a later time";
  switch (reason) {
    case "role":
    case "off":
      return null;
    case "hours":
      return `Chat is closed outside working hours. It opens again at ${opens}.`;
    case "closing":
      return `Chat has closed for the day. It opens again at ${opens}.`;
    case "worker_down":
      return "Chat is not answering right now. Try again in a few minutes.";
    case "floor":
      return `This week's AI allowance is used up. Chat is back at ${until}.`;
    case "paused":
      return `The AI service asked us to slow down. Chat is back at ${until}.`;
    case "unread":
      return "Chat cannot check the AI allowance right now. Try again in a few minutes.";
    case "day_cap":
      return `The team has used today's questions. Chat opens again at ${opens}.`;
    case "user_day_cap":
      return `You have used your ${status?.user_day_max ?? 20} questions for today. They reset at midnight.`;
    case "busy":
      return "Many questions are waiting. Try again in a minute.";
    case "one_at_a_time":
      return leadId && status?.pending_lead_id === leadId
        ? "Your question is still being answered."
        : "Your question on another lead is still being answered. Ask here when it is done.";
    case "maintenance":
      return messageFor("maintenance");
    case "rate_limited":
      return "You have asked a lot of questions in the last hour. Try again in a few minutes.";
  }
}

/** The fail reasons with their own words; anything else is "Something went wrong." */
export const FAIL_REASONS = [
  "timeout",
  "invalid_output",
  "ungrounded",
  "ungrounded_fact",
  "ungrounded_quote",
  "unsafe_output",
  "floor",
  "paused",
  "unread",
  "model_unavailable",
  "masking_refused",
  "scope_lost",
  "role",
  "worker_lost",
  "expired",
] as const;

/**
 * "No answer this time: <words>" for a failed, expired or refused turn. A refused ask
 * (api.chat_ask returned state "refused", no fail reason) is worded from its status.reason:
 * `failWords(null, result.status, leadId)`. Chat hidden for the person (role, off): "Chat is not
 * available to you."
 */
export function failWords(
  failReason: string | null | undefined,
  status?: Partial<Pick<ChatStatus, "until" | "opens_at" | "user_day_max" | "reason" | "pending_lead_id">>,
  leadId?: string,
): string {
  if (failReason == null && status?.reason) {
    return unavailableWords(status.reason, status, leadId) ?? "Chat is not available to you.";
  }
  switch (failReason) {
    case "timeout":
      return "The AI took too long.";
    case "invalid_output":
    case "ungrounded":
    case "ungrounded_fact":
    case "unsafe_output":
      return "The answer did not pass our checks.";
    case "ungrounded_quote":
      return "Luna quoted something it could not find in the calls.";
    case "floor":
    case "paused":
    case "unread":
      return unavailableWords(failReason, status) ?? "Something went wrong.";
    case "model_unavailable":
      return "The AI service is not available.";
    case "masking_refused":
      return "Your question could not be cleaned of personal details. Leave out names and numbers.";
    case "scope_lost":
      return "You can no longer open this lead.";
    case "role":
      return "Chat is not available to you.";
    case "worker_lost":
    case "expired":
      return "Chat restarted before answering.";
    default:
      return "Something went wrong.";
  }
}

const KIND_LABELS: Record<string, string> = {
  facts: "Lead facts",
  story: "Story so far",
  not_enrolled: "AI assessment: what is holding them back",
  skill_gap: "Skill gap",
  gap: "Skill gap",
  activity: "Calls dialled and activity",
  promise: "Promise",
  transcript: "Call transcript",
};

/** The chip for one citation: its words and, when it rests on a call, the link to that call. */
export function citationLabel(c: ChatCitation): { text: string; href: string | null } {
  const href = c.call_id ? `/calls/${encodeURIComponent(c.call_id)}` : null;
  if (c.label && c.label.trim()) return { text: c.label.trim(), href };
  const day = c.call_started_at ? shortDayOf(c.call_started_at) : null;
  const onCall = c.call_no != null ? `call ${c.call_no}` : "an earlier call";
  let text: string;
  switch (c.kind) {
    case "call":
      text = c.call_no != null ? `Call ${c.call_no}${day ? `, ${day}` : ""}` : `Earlier call${day ? `, ${day}` : ""}`;
      break;
    case "earlier_call":
      text = `Earlier call${day ? `, ${day}` : ""}`;
      break;
    case "item":
      text = `Said on ${onCall}`;
      break;
    case "exchange":
      text = `Objection on ${onCall}`;
      break;
    case "transcript": {
      // "Call 3, 2 Dec, at minute 14"; a call without a number by its date only
      const minute =
        typeof c.minute === "number" && Number.isFinite(c.minute) && c.minute >= 0 ? `, at minute ${fmt(Math.floor(c.minute))}` : "";
      const head = c.call_no != null ? `Call ${c.call_no}${day ? `, ${day}` : ""}` : day ? `Call on ${day}` : (KIND_LABELS.transcript as string);
      text = `${head}${minute}`;
      break;
    }
    default:
      text = KIND_LABELS[c.kind] ?? "From the record";
  }
  return { text, href };
}

/** Why an answer did not read the call transcripts, in words (after "Answered from the call notes only: "). */
export const TRANSCRIPT_REASON_WORDS: Record<ChatTranscriptReason, string> = {
  off: "transcripts are switched off",
  budget: "today's allowance for fetching transcripts is used up; they are fetched again tomorrow",
  source: "the transcripts could not be fetched just now",
  db_full: "there is no room to keep more transcripts",
  user_cap: "you have fetched transcripts for as many leads as you can today",
  busy: "another question was still fetching them",
  none_stored: "this lead has no call transcripts",
};

/** The calls an answer left out, in words, by why. */
export const TRANSCRIPT_MISSING_WORDS: Record<ChatTranscriptMissingKey, (n: number) => string> = {
  not_loaded: (n) => (n === 1 ? "1 call is not loaded yet." : `${fmt(n)} calls are not loaded yet.`),
  not_found: (n) => (n === 1 ? "1 call's transcript was not found." : `${fmt(n)} calls' transcripts were not found.`),
  masking: (n) =>
    n === 1
      ? "1 call could not be cleaned of personal details and was left out."
      : `${fmt(n)} calls could not be cleaned of personal details and were left out.`,
  over_cap: (n) => (n === 1 ? "1 call was not loaded (over a size limit)." : `${fmt(n)} calls were not loaded (over a size limit).`),
  no_transcript: (n) => (n === 1 ? "1 call has no transcript." : `${fmt(n)} calls have no transcript.`),
};
const MISSING_ORDER: readonly ChatTranscriptMissingKey[] = ["not_loaded", "not_found", "masking", "over_cap", "no_transcript"];

function countOf(n: unknown): number | null {
  return typeof n === "number" && Number.isFinite(n) && n >= 0 ? Math.floor(n) : null;
}

/**
 * The line under an answer about the call transcripts, or null for an answer written before they
 * existed. `line`: "Used the call transcripts (3 of 6 calls)." or "Answered from the call notes
 * only: <reason>."; `missing`: the calls left out, in one line, or null.
 */
export function transcriptUseWords(t: ChatTranscriptUse | null | undefined): { line: string; missing: string | null } | null {
  if (!t || typeof t !== "object") return null;
  let line: string;
  if (t.used) {
    const calls = countOf(t.calls);
    const used = countOf(t.calls_used);
    line =
      calls != null && used != null && calls > 0
        ? `Used the call transcripts (${fmt(Math.min(used, calls))} of ${fmt(calls)} ${pl(calls, "call")}).`
        : "Used the call transcripts.";
  } else {
    const reason = typeof t.reason === "string" ? t.reason : null;
    const words =
      reason && reason in TRANSCRIPT_REASON_WORDS
        ? TRANSCRIPT_REASON_WORDS[reason as ChatTranscriptReason]
        : reason
          ? "the call transcripts could not be used"
          : "the call transcripts were not used";
    line = `Answered from the call notes only: ${words}.`;
  }
  const parts: string[] = [];
  let other = 0;
  const missing = t.missing && typeof t.missing === "object" ? t.missing : {};
  for (const key of MISSING_ORDER) {
    const n = countOf(missing[key]);
    if (n) parts.push(TRANSCRIPT_MISSING_WORDS[key](n));
  }
  for (const [key, value] of Object.entries(missing)) {
    if (!(MISSING_ORDER as readonly string[]).includes(key)) other += countOf(value) ?? 0;
  }
  if (other) parts.push(other === 1 ? "1 other call was left out." : `${fmt(other)} other calls were left out.`);
  return { line, missing: parts.length ? parts.join(" ") : null };
}

/** A fresh client key for one ask (a retry of the same ask must reuse it). */
export function newClientKey(): string {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  const b = new Uint8Array(16);
  if (c && typeof c.getRandomValues === "function") c.getRandomValues(b);
  else for (let i = 0; i < 16; i++) b[i] = Math.floor(Math.random() * 256);
  b[6] = ((b[6] ?? 0) & 0x0f) | 0x40;
  b[8] = ((b[8] ?? 0) & 0x3f) | 0x80;
  const h = Array.from(b, (x) => x.toString(16).padStart(2, "0")).join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}

/** The words for an ask the server refused (state "refused"), from its status. */
export function refusedAskWords(result: Pick<ChatAskResult, "state" | "status">, leadId?: string): string | null {
  if (result.state !== "refused") return null;
  return failWords(null, result.status, leadId);
}

/** True when this turn is the caller's open question on the lead on screen. */
export function isOwnPending(status: ChatStatus | null | undefined, leadId: string): boolean {
  return status?.reason === "one_at_a_time" && status.pending_lead_id === leadId;
}

// ---------------------------------------------------------------------------
// Hooks
// ---------------------------------------------------------------------------

/** Newest first, without repeats (an earlier page can overlap a newer first page). */
export function mergeTurns(...lists: readonly (readonly ChatTurn[])[]): ChatTurn[] {
  const seen = new Set<number>();
  const out: ChatTurn[] = [];
  for (const list of lists) {
    for (const t of list) {
      if (seen.has(t.request_id)) continue;
      seen.add(t.request_id);
      out.push(t);
    }
  }
  return out.sort((a, b) => b.request_id - a.request_id);
}

/**
 * The caller's thread on a lead and chat's status. `hidden`: render nothing of chat.
 *
 * Earlier turns (10 a page, api.chat_open with p_before): `loadEarlier()` fetches the next older
 * page; `allTurns` is the first page and every loaded earlier page, newest first, without repeats;
 * `hasEarlier` says whether an older page exists; `loadingEarlier` and `earlierError` follow the
 * call. Earlier pages live under the same query key prefix, so a reload of the thread (after an
 * ask, an answer or a clear) reloads them too. `data` and every field the hook had stay as they were.
 */
export function useChatOpen(leadId: string, enabled = true) {
  const q = useQuery<ChatOpen, AppError>({
    queryKey: chatKeys.open(leadId),
    queryFn: ({ signal }) => api.chat_open({ p_lead_id: leadId }, { signal }),
    enabled: enabled && !!leadId,
    staleTime: 30_000,
  });
  const [wantEarlier, setWantEarlier] = useState(false);
  const firstTurns = q.data?.turns ?? [];
  const oldest = firstTurns.length ? (firstTurns[firstTurns.length - 1] as ChatTurn).request_id : null;
  const earlier = useInfiniteQuery<ChatOpen, AppError, InfiniteData<ChatOpen, number>, readonly unknown[], number>({
    queryKey: [...chatKeys.open(leadId), "earlier"],
    queryFn: ({ pageParam, signal }) => api.chat_open({ p_lead_id: leadId, p_before: pageParam }, { signal }),
    initialPageParam: oldest ?? 1,
    getNextPageParam: (last) => {
      const t = last.turns;
      return last.more && t.length ? (t[t.length - 1] as ChatTurn).request_id : undefined;
    },
    enabled: enabled && !!leadId && wantEarlier && oldest != null,
    staleTime: 30_000,
  });
  const pages = earlier.data?.pages ?? [];
  const lastPage = pages.length ? pages[pages.length - 1] : null;
  const hasEarlier = lastPage ? lastPage.more : !!q.data?.more;
  const { fetchNextPage } = earlier;
  const loadEarlier = useCallback(() => {
    if (!wantEarlier) setWantEarlier(true);
    else if (hasEarlier) void fetchNextPage();
  }, [wantEarlier, hasEarlier, fetchNextPage]);
  return {
    ...q,
    hidden: isChatHidden(q.data?.status),
    allTurns: mergeTurns(firstTurns, ...pages.map((p) => p.turns)),
    hasEarlier,
    loadEarlier,
    loadingEarlier: earlier.isFetching,
    earlierError: earlier.error ?? null,
  };
}

export interface AskVars {
  question: string;
  clientKey: string;
}

/**
 * Ask a question. `ask(text)` makes a new client key for each new ask; a network retry of the
 * same ask (TanStack's retry, same variables) sends the same key, so the server never asks twice.
 * A refused ask is a normal result (state "refused" with its status), not an error.
 */
export function useChatAsk(leadId: string) {
  const qc = useQueryClient();
  const m = useMutation<ChatAskResult, AppError, AskVars>({
    mutationFn: (v) => api.chat_ask({ p_lead_id: leadId, p_question: v.question, p_client_key: v.clientKey }),
    retry: (failureCount, error) => toAppError(error).kind === "network" && failureCount < 2,
    retryDelay: (failureCount) => Math.min(1000 * 2 ** failureCount, 4000),
    onSettled: () => void qc.invalidateQueries({ queryKey: chatKeys.open(leadId) }),
  });
  const { mutate, mutateAsync } = m;
  const ask = useCallback((question: string) => mutate({ question, clientKey: newClientKey() }), [mutate]);
  const askAsync = useCallback(
    (question: string) => mutateAsync({ question, clientKey: newClientKey() }),
    [mutateAsync],
  );
  return { ...m, ask, askAsync };
}

/** Delete the caller's finished turns on the lead; the thread is reloaded afterwards. */
export function useChatClear(leadId: string) {
  const qc = useQueryClient();
  return useMutation<ChatClearResult, AppError, void>({
    mutationFn: () => api.chat_clear({ p_lead_id: leadId }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: chatKeys.open(leadId) }),
  });
}

function documentHidden(): boolean {
  return typeof document !== "undefined" && document.visibilityState === "hidden";
}

/**
 * Follow one question until it is final. `askedAt` sets where the schedule stands (a resumed
 * pending turn continues from its ask). `initial` is what the caller already has (the ask's
 * result or chat_open.pending). Returns the latest turn, the plan, `tooSlow` and `checkAgain()`.
 * On a final state the thread (chat_open) is reloaded once.
 */
export function useChatPoll(opts: {
  leadId: string;
  requestId: number | null;
  askedAt: string | null;
  initial?: ChatTurn | null;
  now?: () => number;
}) {
  const { leadId, requestId, askedAt } = opts;
  const now = opts.now ?? Date.now;
  const qc = useQueryClient();
  const [hidden, setHidden] = useState(documentHidden);
  const invalidated = useRef<number | null>(null);
  // whether this request has shown the "fetching" step (polling then gives up at 240 s)
  const fetching = useRef<{ id: number | null; seen: boolean }>({ id: null, seen: false });
  const sawFetching = (progress: string | null | undefined): boolean => {
    if (fetching.current.id !== requestId) fetching.current = { id: requestId, seen: false };
    if (progress === "fetching") fetching.current.seen = true;
    return fetching.current.seen;
  };

  const q = useQuery<ChatPollResult, AppError>({
    queryKey: chatKeys.poll(requestId ?? 0),
    queryFn: ({ signal }) => api.chat_poll({ p_request_id: requestId as number }, { signal }),
    enabled: requestId != null && !isFinal(opts.initial?.state),
    initialData: opts.initial ? ({ position: null, status: undefined, ...opts.initial } as unknown as ChatPollResult) : undefined,
    initialDataUpdatedAt: opts.initial ? now() : undefined,
    staleTime: 1_500,
    retry: (failureCount, error) => toAppError(error).kind === "network" && failureCount < 3,
    // a final turn never changes again: no refetch when the tab comes back
    refetchOnWindowFocus: (query) => !isFinal(query.state.data?.state),
    refetchIntervalInBackground: false,
    refetchInterval: (query) => {
      const plan = pollPlan({
        state: query.state.data?.state ?? null,
        errorKind: query.state.error ? toAppError(query.state.error).kind : null,
        elapsedMs: askedAt ? elapsedSince(askedAt, now()) : 0,
        hidden: documentHidden(),
        slow: sawFetching(query.state.data?.progress),
      });
      return plan.action === "wait" ? plan.ms : false;
    },
  });

  const latest = useRef(q);
  latest.current = q;
  useEffect(() => {
    if (typeof document === "undefined") return;
    const onChange = () => {
      const h = documentHidden();
      setHidden(h);
      const cur = latest.current;
      if (!h && requestId != null && !isFinal(cur.data?.state) && !cur.isFetching) void cur.refetch();
    };
    document.addEventListener("visibilitychange", onChange);
    return () => document.removeEventListener("visibilitychange", onChange);
  }, [requestId]);

  const state = q.data?.state ?? null;
  useEffect(() => {
    if (requestId != null && isFinal(state) && invalidated.current !== requestId) {
      invalidated.current = requestId;
      void qc.invalidateQueries({ queryKey: chatKeys.open(leadId) });
    }
  }, [state, requestId, leadId, qc]);

  const plan = pollPlan({
    state,
    errorKind: q.error ? toAppError(q.error).kind : null,
    elapsedMs: askedAt ? elapsedSince(askedAt, now()) : 0,
    hidden,
    slow: sawFetching(q.data?.progress),
  });
  const tooSlow = plan.action === "stop" && plan.why === "too_slow";
  const checkAgain = useCallback(() => void latest.current.refetch(), []);

  return { turn: q.data ?? null, error: q.error ?? null, plan, tooSlow, checkAgain, isFetching: q.isFetching };
}
