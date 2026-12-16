/**
 * Load this lead, data layer: when the offer shows, the polling schedule and the words of each state.
 *
 *   loadableId(text)       the id when the text is one lead id the app may offer to load, else null
 *   offerFor(q, rows)      the search page's offer: the id, when no returned row has exactly that id
 *   useLeadLoadStatus(on)  api.lead_load_status, asked only where the offer would show
 *   useLeadLoad(leadId)    one ask (api.lead_load_ask) and its polls (api.lead_load_poll)
 *
 * Polling: at once after the ask, then every 3 s while loading, every 15 s once slow, every 30 s
 * while paused; it stops at ready, not_available, failed, expired, asleep and limit, on not_found and
 * on not_authorised. Wait 30 s after rate_limited. Nothing is polled while the tab is hidden.
 *
 * The offer is hidden for status role or off, and when the status cannot be read. No UI here.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { newClientKey } from "./chat";
import { toAppError, type AppError, type AppErrorKind } from "./errors";
import { api } from "./functions";
import type { LeadLoadAnalysis, LeadLoadReason, LeadLoadState, LeadLoadStatus } from "./types";

/** The only ids the database accepts for a load: 7 to 12 digits. */
export const LOADABLE_ID = /^[0-9]{7,12}$/;

export const LOAD_POLL_MS = 3_000;
export const LOAD_POLL_SLOW_MS = 15_000;
export const LOAD_POLL_PAUSED_MS = 30_000;
export const LOAD_RATE_LIMIT_WAIT_MS = 30_000;
export const LOAD_FINAL: readonly LeadLoadState[] = ["ready", "not_available", "failed", "expired", "asleep", "limit"];

export const leadLoadKeys = { status: ["lead_load_status"] as const };

/** The id when `text`, trimmed, is one lead id the app may offer to load; else null. */
export function loadableId(text: string | null | undefined): string | null {
  const t = (text ?? "").trim();
  return LOADABLE_ID.test(t) ? t : null;
}

/** The search page offers a load only for one id-shaped token that no returned row has exactly. */
export function offerFor(query: string, rows: readonly { lead_id: string }[]): string | null {
  const id = loadableId(query);
  if (id === null || rows.some((r) => r.lead_id === id)) return null;
  return id;
}

/** The offer is shown unless loading is off for the person (role) or for everyone (off). */
export function offerShown(status: LeadLoadStatus | null | undefined): boolean {
  return !!status && status.reason !== "role" && status.reason !== "off";
}

/** The delay before the next poll; null when polling stops. */
export function loadPollDelay(input: { state: LeadLoadState | null; errorKind: AppErrorKind | null }): number | null {
  if (input.errorKind === "not_found" || input.errorKind === "not_authorised" || input.errorKind === "session_expired") return null;
  if (input.errorKind === "rate_limited") return LOAD_RATE_LIMIT_WAIT_MS;
  if (input.state !== null && LOAD_FINAL.includes(input.state)) return null;
  if (input.state === "slow") return LOAD_POLL_SLOW_MS;
  if (input.state === "paused") return LOAD_POLL_PAUSED_MS;
  return LOAD_POLL_MS;
}

/** What the panel shows. `offered` before any ask; the others follow the ask and the polls. */
export type LoadView =
  | { kind: "offered" }
  | { kind: "asking" }
  | { kind: LeadLoadState; analysis?: LeadLoadAnalysis | null }
  | { kind: "user_day_cap" | "busy" | "rate_limited" | "off" }
  | { kind: "error"; message: string };

export type LoadAction = "load" | "check" | "open" | "leads" | "retry" | null;

export interface LoadWords {
  title: string;
  body: string;
  action: LoadAction;
  /** a state that waits on the worker: the button is shown disabled while it lasts */
  busy?: boolean;
}

export const OFFER_BODY =
  "Older leads with no calls for two months are not kept in the dashboard. Persona Hub can look this lead up again. You will see it only if it is yours or your team's.";
export const NOT_AVAILABLE_TITLE = "No lead with this ID that you can open";

/** The line under "Lead loaded" for the analysis it got back. */
export function analysisLine(analysis: LeadLoadAnalysis | null | undefined): string {
  switch (analysis) {
    case "restored":
      return "Its saved analysis is back.";
    case "restoring":
      return "Its saved analysis is being put back; it appears within a few hours.";
    case "partial":
      return "Part of its saved analysis is back; some calls are no longer in the source.";
    case "none":
      return "This lead was never analysed; you see its facts and calls.";
    default:
      return "You can open it now.";
  }
}

/** The words of each view. `title` of the offer is the page's own (search or lead page). */
export function loadWords(view: LoadView, leadId: string, offerTitle: string, hours = false): LoadWords {
  switch (view.kind) {
    case "offered":
      return {
        title: offerTitle,
        body: hours ? `${OFFER_BODY} Leads are loaded between 08:00 and 22:00 IST; asked now, it loads after 08:00.` : OFFER_BODY,
        action: "load",
      };
    case "asking":
    case "loading":
      return { title: `Loading lead ${leadId}`, body: "Looking it up. This usually takes a minute or two.", action: null, busy: true };
    case "slow":
      return {
        title: "Still loading",
        body: "The dashboard is updating its data, which can take up to 10 minutes. You can leave this page; open the lead again later.",
        action: "check",
      };
    case "asleep":
      return {
        title: "Loading starts at 08:00",
        body: "Leads are loaded between 08:00 and 22:00 IST. Your request is saved; open the lead again after 08:00.",
        action: "leads",
      };
    case "paused":
      return { title: "Loading is paused", body: "Your request is saved and will run when loading is back today.", action: "check" };
    case "ready":
      return { title: "Lead loaded", body: analysisLine("analysis" in view ? view.analysis : null), action: "open" };
    case "not_available":
      return {
        title: NOT_AVAILABLE_TITLE,
        body: "It may not exist, it may belong to someone outside your team, or it was never in this dashboard.",
        action: "leads",
      };
    case "limit":
      return {
        title: "Today's limit is reached",
        body: "Persona Hub loads a limited number of older leads a day. Try again after 08:00 tomorrow.",
        action: "leads",
      };
    case "user_day_cap":
      return {
        title: "Today's limit is reached",
        body: "You have asked for as many leads as one person may load in a day. Try again after 08:00 tomorrow.",
        action: "leads",
      };
    case "busy":
      return { title: "Many leads are loading", body: "Try again in a few minutes.", action: "retry" };
    case "off":
      return { title: "Loading is off", body: "Loading older leads is switched off at the moment.", action: "leads" };
    case "failed":
      return { title: "The lead could not be loaded", body: "Try again in a few minutes.", action: "retry" };
    case "expired":
      return { title: "This request ran out", body: "Ask again to load the lead.", action: "load" };
    case "rate_limited":
      return {
        title: "Too many requests in the last hour",
        body: "Persona Hub limits how often one person can ask. Try again later.",
        action: null,
      };
    case "error":
      return { title: "The lead could not be loaded", body: view.message, action: "retry" };
  }
}

/** The view a refused ask leads to, by its status reason. */
export function refusedView(reason: LeadLoadReason | null): LoadView {
  if (reason === "user_day_cap") return { kind: "user_day_cap" };
  if (reason === "busy") return { kind: "busy" };
  if (reason === "limit") return { kind: "limit" };
  // role or off: switched off since the status was read
  return { kind: "off" };
}

/** api.lead_load_status, asked only where the offer would show (`enabled`). */
export function useLeadLoadStatus(enabled: boolean) {
  return useQuery<LeadLoadStatus, AppError>({
    queryKey: leadLoadKeys.status,
    queryFn: ({ signal }) => api.lead_load_status({ signal }),
    enabled,
    staleTime: 60_000,
    retry: false,
  });
}

/** One ask and its polls. `ask()` starts (or starts again after a final state); `check()` polls once now. */
export function useLeadLoad(leadId: string) {
  const [view, setView] = useState<LoadView>({ kind: "offered" });
  const [requestId, setRequestId] = useState<number | null>(null);
  const [nudge, setNudge] = useState(0);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true;
    return () => {
      alive.current = false;
    };
  }, []);

  const ask = useCallback(async () => {
    setView({ kind: "asking" });
    setRequestId(null);
    try {
      const r = await api.lead_load_ask({ p_lead_id: leadId, p_client_key: newClientKey() });
      if (!alive.current) return;
      if (r.state === "ready") setView({ kind: "ready", analysis: null });
      else if (r.state === "refused" || r.request_id === null) setView(refusedView(r.status.reason));
      else {
        setView({ kind: "loading" });
        setRequestId(r.request_id);
      }
    } catch (e) {
      if (!alive.current) return;
      const err = toAppError(e);
      setView(err.kind === "rate_limited" ? { kind: "rate_limited" } : { kind: "error", message: err.message });
    }
  }, [leadId]);

  const check = useCallback(() => setNudge((n) => n + 1), []);

  useEffect(() => {
    if (requestId === null) return;
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const run = async () => {
      if (stopped) return;
      if (typeof document !== "undefined" && document.hidden) {
        timer = setTimeout(run, LOAD_POLL_MS);
        return;
      }
      let state: LeadLoadState | null = null;
      let errorKind: AppErrorKind | null = null;
      try {
        const r = await api.lead_load_poll({ p_request_id: requestId });
        if (stopped) return;
        state = r.state;
        setView({ kind: r.state, analysis: r.analysis ?? null });
      } catch (e) {
        if (stopped) return;
        errorKind = toAppError(e).kind;
        if (errorKind === "not_found") setView({ kind: "not_available" });
        else if (errorKind === "rate_limited") setView({ kind: "rate_limited" });
      }
      const delay = loadPollDelay({ state, errorKind });
      if (delay !== null && !stopped) timer = setTimeout(run, delay);
    };
    void run();
    return () => {
      stopped = true;
      if (timer !== undefined) clearTimeout(timer);
    };
  }, [requestId, nudge]);

  return { view, ask, check };
}
