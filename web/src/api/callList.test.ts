import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { describe, expect, it, vi } from "vitest";
import { CL_ROWS, clList, clListAll } from "../test/callListFixtures";
import {
  FOCUS_AFTER_MS,
  callListKeys,
  focusRefetch,
  useCallList,
  useCallListTeam,
  useLeadBrief,
  useMarkCalled,
  useRefreshCallLists,
  withoutLead,
} from "./callList";
import { setApiClient, type ApiClient } from "./client";
import { AppError } from "./errors";
import type { CallList } from "./types";

type Handler = (fn: string, args: Record<string, unknown>) => unknown;

function setup(handler: Handler) {
  const spy = vi.fn(async (fn: string, args: object = {}) => handler(fn, args as Record<string, unknown>));
  const client: ApiClient = { rpc: spy as ApiClient["rpc"], select: async () => [] };
  setApiClient(client);
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client: qc }, children);
  return { spy, qc, wrapper };
}

describe("query keys", () => {
  it("keep a person's capped and full lists under one prefix", () => {
    expect(callListKeys.list(null, false)).toEqual(["call_list", "me", "cap"]);
    expect(callListKeys.list(12, true)).toEqual(["call_list", 12, "all"]);
    expect(callListKeys.list(12, true).slice(0, 2)).toEqual(callListKeys.person(12));
    expect(callListKeys.team(null)).toEqual(["call_list_team", "mine"]);
    expect(callListKeys.brief("SYN-000301")).toEqual(["lead_brief", "SYN-000301"]);
  });
});

describe("no timer", () => {
  it("re-reads on window focus only when the data is older than five minutes", () => {
    const now = 10 * 60_000 + 1;
    expect(focusRefetch({ state: { dataUpdatedAt: now - FOCUS_AFTER_MS - 1 } } as never, now)).toBe(true);
    expect(focusRefetch({ state: { dataUpdatedAt: now - 60_000 } } as never, now)).toBe(false);
    expect(focusRefetch({ state: { dataUpdatedAt: 0 } } as never, now)).toBe(false);
  });

  it("has no refetch interval on the list or the team table", async () => {
    const { qc, wrapper } = setup((fn) => (fn === "call_list" ? clList() : { today: "2026-12-09", pod: null, totals: {}, rows: [] }));
    const a = renderHook(() => useCallList(null), { wrapper });
    const b = renderHook(() => useCallListTeam(null), { wrapper });
    await waitFor(() => expect(a.result.current.isSuccess && b.result.current.isSuccess).toBe(true));
    for (const q of qc.getQueryCache().getAll()) {
      const opts = q.options as { refetchInterval?: unknown };
      expect(opts.refetchInterval ?? false, JSON.stringify(q.queryKey)).toBe(false);
    }
  });

  it("'Refresh' re-reads every list on screen; a brief opening re-reads only stale ones", async () => {
    const { spy, wrapper } = setup(() => clList());
    const list = renderHook(() => useCallList(null), { wrapper });
    await waitFor(() => expect(list.result.current.isSuccess).toBe(true));
    const r = renderHook(() => useRefreshCallLists(), { wrapper });
    spy.mockClear();
    await act(async () => r.result.current(true));
    expect(spy).not.toHaveBeenCalled();
    await act(async () => r.result.current(false));
    await waitFor(() => expect(spy).toHaveBeenCalledWith("call_list", { p_pa: null, p_all: false }, expect.anything()));
  });
});

describe("withoutLead", () => {
  it("drops the row, moves the totals by one, and leaves other rows alone", () => {
    const before = clList();
    const after = withoutLead(before, "SYN-000302");
    expect(after.rows.map((r) => r.lead_id)).not.toContain("SYN-000302");
    expect(after.rows).toHaveLength(11);
    expect(after.total).toBe(14);
    expect(after.shown).toBe(11);
    expect(after.called_today).toBe(5);
    expect(before.rows).toHaveLength(12);
  });
  it("returns the same list when the lead is not on it", () => {
    const before = clList();
    expect(withoutLead(before, "nope")).toBe(before);
  });
});

describe("read hooks", () => {
  it("useCallList sends p_pa and p_all", async () => {
    const { spy, wrapper } = setup(() => clList());
    const { result } = renderHook(() => useCallList(12, true), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(spy).toHaveBeenCalledWith("call_list", { p_pa: 12, p_all: true }, expect.anything());
  });

  it("useCallListTeam waits until it is enabled (leadership picks a pod first)", async () => {
    const { spy, wrapper } = setup(() => ({ today: "2026-12-09", pod: "Pod A", totals: {}, rows: [] }));
    const { result, rerender } = renderHook(({ on }) => useCallListTeam("Pod A", on), { wrapper, initialProps: { on: false } });
    expect(spy).not.toHaveBeenCalled();
    rerender({ on: true });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(spy).toHaveBeenCalledWith("call_list_team", { p_pod: "Pod A" }, expect.anything());
  });

  it("useLeadBrief reads nothing while no lead is open", async () => {
    const { spy, wrapper } = setup(() => ({}));
    const { rerender, result } = renderHook(({ id }) => useLeadBrief(id), { wrapper, initialProps: { id: null as string | null } });
    expect(spy).not.toHaveBeenCalled();
    rerender({ id: "SYN-000301" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(spy).toHaveBeenCalledWith("lead_brief", { p_lead_id: "SYN-000301" }, expect.anything());
  });
});

describe("the Called tick", () => {
  const LEAD = CL_ROWS[0]!.lead_id;

  it("removes the row from every cached copy at once, then reads the lists again", async () => {
    let resolve: (v: unknown) => void = () => undefined;
    const { spy, qc, wrapper } = setup((fn) => {
      if (fn === "call_list_mark") return new Promise((r) => (resolve = r));
      return clList();
    });
    qc.setQueryData(callListKeys.list(null, false), clList());
    qc.setQueryData(callListKeys.list(null, true), clListAll());
    qc.setQueryData(callListKeys.list(19, false), clList());
    const invalidate = vi.spyOn(qc, "invalidateQueries");

    const { result } = renderHook(() => useMarkCalled(null), { wrapper });
    act(() => result.current.mutate({ leadId: LEAD, done: true }));

    await waitFor(() => expect(qc.getQueryData<CallList>(callListKeys.list(null, false))?.rows).toHaveLength(11));
    expect(qc.getQueryData<CallList>(callListKeys.list(null, true))?.rows).toHaveLength(14);
    expect(qc.getQueryData<CallList>(callListKeys.list(null, false))?.called_today).toBe(5);
    // another person's list is not touched
    expect(qc.getQueryData<CallList>(callListKeys.list(19, false))?.rows).toHaveLength(12);
    expect(spy).toHaveBeenCalledWith("call_list_mark", { p_lead_id: LEAD, p_done: true }, expect.anything());

    await act(async () => resolve({ ok: true, lead_id: LEAD, done: true, day: "2026-12-09", called_today: 5 }));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["call_list"] });
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ["call_list_team"] });
  });

  it("puts the row back when the call fails", async () => {
    const { qc, wrapper } = setup((fn) => {
      if (fn === "call_list_mark") throw new AppError("rate_limited");
      return clList();
    });
    qc.setQueryData(callListKeys.list(null, false), clList());
    const { result } = renderHook(() => useMarkCalled(null), { wrapper });
    act(() => result.current.mutate({ leadId: LEAD, done: true }));
    await waitFor(() => expect(result.current.isError).toBe(true));
    const list = qc.getQueryData<CallList>(callListKeys.list(null, false));
    expect(list?.rows[0]?.lead_id).toBe(LEAD);
    expect(list?.rows).toHaveLength(12);
    expect(list?.called_today).toBe(4);
  });

  it("taking a tick back changes nothing at once and reads the list again", async () => {
    const { spy, qc, wrapper } = setup((fn) => (fn === "call_list_mark" ? { ok: true, lead_id: LEAD, done: false, day: "2026-12-09", called_today: 3 } : clList()));
    qc.setQueryData(callListKeys.list(null, false), clList(CL_ROWS.slice(1)));
    const { result } = renderHook(() => useMarkCalled(null), { wrapper });
    act(() => result.current.mutate({ leadId: LEAD, done: false }));
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(spy).toHaveBeenCalledWith("call_list_mark", { p_lead_id: LEAD, p_done: false }, expect.anything());
  });
});
