/** Test doubles: an in-memory API and auth client, and a renderer for the real routes. */
import { render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { setApiClient, type ApiClient } from "../api/client";
import { AppError } from "../api/errors";
import type { CallList, CallListTeam, DataFreshness, HomeBreakdown, HomeCounts, ListLeadsResult, Me, PersonasResult } from "../api/types";
import { ROUTER_FUTURE, routes } from "../app/router";
import { AuthProvider } from "../auth/AuthProvider";
import type { AuthClient, AuthSession } from "../auth/types";

export const ME: Me = {
  user_id: "00000000-0000-4000-8000-000000000001",
  email: "synthetic.advisor001@example.test",
  person_id: 13,
  name: "Synthetic Advisor 001",
  role: "pa",
  pod: "Pod Alpha",
  manager: { person_id: 1, name: "Synthetic Manager 01" },
  reports: 0,
  scope: "own",
  leads_in_scope: 31,
  maintenance: false,
  today: "2026-12-02",
};

export const FRESH: DataFreshness = {
  server_time: "2026-12-02T09:00:00+00:00",
  today: "2026-12-02",
  facts_as_of: "2026-12-02T08:30:00+00:00",
  facts_age_minutes: 30,
  facts_level: "fresh",
  facts_last_run_status: "ok",
  analysed_through: "2026-12-02T09:05:00+00:00",
  analysis_waiting: 2,
  analysis_delayed: 0,
  maintenance: false,
};

export const COUNTS: HomeCounts = {
  today: "2026-12-02",
  in_scope: 31,
  my_leads: 27,
  by_bucket: { dcd: 7, fu: 10, int: 4, ni: 6, other: 4 },
  open: 21,
  calls_today: 14,
  promises_due: 6,
  promises_overdue: 5,
  ready_to_enrol: 1,
  going_quiet: 6,
  enrolled: 0,
  prior_customers: 0,
  calls: 125,
  connected_calls: 82,
};

export const BREAKDOWN: HomeBreakdown = {
  today: "2026-12-02",
  month_start: "2026-12-01",
  persona_mix: [
    { code: "P02", leads: 4 },
    { code: null, leads: 3 },
  ],
  top_objections: [{ theme: "OBJ_C03", leads: 8 }],
  by_status: [],
  by_owner: null,
  by_pod: null,
};

export const PERSONAS: PersonasResult = {
  today: "2026-12-02",
  personas: [{ pid: "P02", name: "Synthetic persona 02", one_liner: null, portrait: null, tier: null, stats: null, in_scope: { placed: 4, provisional: 0 } }],
  groups: [],
};

export const EMPTY_LIST: ListLeadsResult = { rows: [], next_cursor: null, total: 0, today: "2026-12-02" };

/** Today's call list with nothing on it (api.call_list), and an empty team (api.call_list_team). */
export const EMPTY_CALL_LIST: CallList = { today: "2026-12-02", cap: 12, total: 0, shown: 0, called_today: 3, next_refresh_at: null, rows: [] };
export const EMPTY_TEAM_CALLS: CallListTeam = {
  today: "2026-12-02",
  pod: null,
  totals: { to_call: 0, overdue_promises: 0, buying_signals: 0, connected_today: 0, called_today: 0 },
  rows: [],
};

export type Handlers = Record<string, (args: object) => unknown>;

export function fakeApi(overrides: Handlers = {}): ApiClient & { calls: string[] } {
  const handlers: Handlers = {
    me: () => ME,
    data_freshness: () => FRESH,
    home_counts: () => COUNTS,
    home_breakdown: () => BREAKDOWN,
    personas: () => PERSONAS,
    list_leads: () => EMPTY_LIST,
    call_list: () => EMPTY_CALL_LIST,
    call_list_team: () => EMPTY_TEAM_CALLS,
    ...overrides,
  };
  const calls: string[] = [];
  return {
    calls,
    async rpc<T>(fn: string, args: object = {}) {
      calls.push(fn);
      const h = handlers[fn];
      if (!h) throw new AppError("server", { code: `no fake for ${fn}` });
      return h(args) as T;
    },
    async select<T>() {
      return [
        { code: "OBJ_C03", kind: "objection", label: "Synthetic objection 03", description: null, taxonomy_version: null },
        { code: "PAIN_C02", kind: "pain", label: "Synthetic pain 02", description: null, taxonomy_version: null },
      ] as T[];
    },
  };
}

export function fakeAuth(session: AuthSession | null, kind: AuthClient["kind"] = "supabase"): AuthClient {
  return {
    kind,
    getSession: async () => session,
    getAccessToken: async () => session?.accessToken ?? null,
    signIn: async () => undefined,
    signOut: async () => undefined,
    onChange: () => () => undefined,
  };
}

export const SESSION: AuthSession = { user: { id: ME.user_id, email: ME.email }, accessToken: "tok", expiresAt: null };

export function renderApp(path: string, opts: { api?: ApiClient; auth?: AuthClient } = {}) {
  setApiClient(opts.api ?? fakeApi());
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const router = createMemoryRouter(routes, { initialEntries: [path], future: ROUTER_FUTURE });
  // `router` lets a test read the address the screen wrote (router.state.location)
  return Object.assign(
    render(
      <QueryClientProvider client={queryClient}>
        <AuthProvider client={opts.auth ?? fakeAuth(SESSION)}>
          <RouterProvider router={router} future={{ v7_startTransition: true }} />
        </AuthProvider>
      </QueryClientProvider>,
    ),
    { router },
  );
}
