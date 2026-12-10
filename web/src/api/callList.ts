/**
 * Today's call list and the pre-call brief: query keys, the read hooks, and the "Called" tick.
 *
 *   ["call_list", pa | "me", "cap" | "all"]   api.call_list (the first 12, or the rest with p_all)
 *   ["call_list_team", pod | "mine"]          api.call_list_team
 *   ["lead_brief", lead_id]                   api.lead_brief
 *
 * The tick (api.call_list_mark) removes the row from every cached copy of the caller's list at
 * once, counts it in "Called today", and puts everything back if the call fails. Afterwards the
 * lists and the team table are read again, so the next lead past the cap moves up.
 *
 * Nothing polls on a timer: every read writes an access-log row on the server. The lists are read
 * when Home opens (reusing what is on screen for half a minute), after a tick, when a brief opens
 * or closes and the list is older than that, when "Refresh" is pressed, and when the person comes
 * back to the tab after five minutes or more.
 */
import { useCallback } from "react";
import { useMutation, useQuery, useQueryClient, type Query, type QueryKey } from "@tanstack/react-query";
import type { AppError } from "./errors";
import { api } from "./functions";
import type { CallList, CallListMarkResult, CallListTeam, LeadBrief } from "./types";

export const callListKeys = {
  root: ["call_list"] as const,
  /** every cached copy (capped and full) of one person's list */
  person: (pa: number | null) => ["call_list", pa ?? "me"] as const,
  list: (pa: number | null, all: boolean) => ["call_list", pa ?? "me", all ? "all" : "cap"] as const,
  teamRoot: ["call_list_team"] as const,
  team: (pod: string | null) => ["call_list_team", pod ?? "mine"] as const,
  brief: (leadId: string) => ["lead_brief", leadId] as const,
};

/** Opening Home again within this reuses the list on screen. */
export const LIST_FRESH_MS = 30_000;
/** Coming back to the tab re-reads only a list older than this. */
export const FOCUS_AFTER_MS = 5 * 60_000;

/** Re-read on window focus only when the data is older than FOCUS_AFTER_MS. */
export function focusRefetch(query: Pick<Query, "state">, now = Date.now()): boolean {
  return query.state.dataUpdatedAt > 0 && now - query.state.dataUpdatedAt > FOCUS_AFTER_MS;
}

/** One person's list: null is the caller's own. `all` asks for the rows past the cap. */
export function useCallList(pa: number | null, all = false, enabled = true) {
  return useQuery<CallList, AppError>({
    queryKey: callListKeys.list(pa, all),
    queryFn: ({ signal }) => api.call_list({ p_pa: pa, p_all: all }, { signal }),
    enabled,
    staleTime: LIST_FRESH_MS,
    refetchOnWindowFocus: focusRefetch,
  });
}

/** One row per advisor in scope; leadership must name a pod (pass enabled=false until chosen). */
export function useCallListTeam(pod: string | null, enabled = true) {
  return useQuery<CallListTeam, AppError>({
    queryKey: callListKeys.team(pod),
    queryFn: ({ signal }) => api.call_list_team({ p_pod: pod }, { signal }),
    enabled,
    staleTime: LIST_FRESH_MS,
    refetchOnWindowFocus: focusRefetch,
  });
}

/**
 * Re-read the lists and the team table on screen: all of them ("Refresh"), or only those older
 * than LIST_FRESH_MS (a brief opening or closing).
 */
export function useRefreshCallLists() {
  const qc = useQueryClient();
  return useCallback(
    (onlyStale: boolean) => {
      // a read already under way is reused, never cancelled and sent again
      const opts = { cancelRefetch: false };
      void qc.refetchQueries({ queryKey: callListKeys.root, type: "active", stale: onlyStale ? true : undefined }, opts);
      void qc.refetchQueries({ queryKey: callListKeys.teamRoot, type: "active", stale: onlyStale ? true : undefined }, opts);
    },
    [qc],
  );
}

/** The five lines for one lead; nothing is read while no lead is open. */
export function useLeadBrief(leadId: string | null) {
  return useQuery<LeadBrief, AppError>({
    queryKey: callListKeys.brief(leadId ?? ""),
    queryFn: ({ signal }) => api.lead_brief({ p_lead_id: leadId as string }, { signal }),
    enabled: !!leadId,
    staleTime: 60_000,
  });
}

/** The list without one lead: the row gone, the totals moved by one. Unchanged when it is not there. */
export function withoutLead(list: CallList, leadId: string): CallList {
  const rows = list.rows.filter((r) => r.lead_id !== leadId);
  if (rows.length === list.rows.length) return list;
  return {
    ...list,
    rows,
    shown: Math.max(0, list.shown - 1),
    total: Math.max(0, list.total - 1),
    called_today: list.called_today + 1,
  };
}

export interface MarkVars {
  leadId: string;
  /** true ticks "Called"; false takes the tick back (the lead returns with the next read) */
  done: boolean;
}

type Snapshot = [QueryKey, CallList | undefined][];

/** The "Called" tick on the caller's own list (pa is the list's key: null for a PA's own list). */
export function useMarkCalled(pa: number | null) {
  const qc = useQueryClient();
  return useMutation<CallListMarkResult, AppError, MarkVars, { before: Snapshot }>({
    mutationFn: (v) => api.call_list_mark({ p_lead_id: v.leadId, p_done: v.done }),
    onMutate: async (v) => {
      const key = callListKeys.person(pa);
      await qc.cancelQueries({ queryKey: key });
      const before = qc.getQueriesData<CallList>({ queryKey: key });
      if (v.done) qc.setQueriesData<CallList>({ queryKey: key }, (old) => (old ? withoutLead(old, v.leadId) : old));
      return { before };
    },
    onError: (_e, _v, ctx) => {
      for (const [key, data] of ctx?.before ?? []) qc.setQueryData(key, data);
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: callListKeys.root });
      void qc.invalidateQueries({ queryKey: callListKeys.teamRoot });
    },
  });
}
