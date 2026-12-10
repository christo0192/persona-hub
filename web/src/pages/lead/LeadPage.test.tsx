import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createMemoryRouter, RouterProvider } from "react-router-dom";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { setApiClient } from "../../api/client";
import { AppError } from "../../api/errors";
import { ROUTER_FUTURE } from "../../app/router";
import { MeContext } from "../../shell/MeContext";
import { LeadPage } from "./LeadPage";
import type { ActivityRow, AdvisorFactor, GapItem, LeadCard, LeadDial, LeadDials, LeadItem, NotEnrolled, NotEnrolledAssessment, OpenLead, PersonaPage, SkillGaps } from "../../api/types";
import { writeGate } from "../../state/writeGate";
import { ME, fakeApi, renderApp } from "../../test/fakes";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});
afterEach(() => writeGate.set(false));

const call = (n: number, day: string) => ({
  call_id: `C-SYN-9-${n}`,
  call_id_kind: "other",
  call_no: n,
  started_at: `${day}T06:00:00+00:00`,
  duration_ms: 600_000,
  connected: true,
  connected_3min: true,
  pa_person_id: ME.person_id,
  pa_name: ME.name,
  analysis_state: "ready" as const,
  state_changed_at: null,
});

function lead(card: LeadCard | null, over: Partial<OpenLead> = {}): OpenLead {
  return {
    today: "2026-12-02",
    lead: {
      lead_id: "SYN-000009",
      sf_record_id: "00Q000000000000009",
      owner_person_id: ME.person_id,
      owner_name: ME.name,
      owner_name_raw: ME.name,
      manager_person_id: 1,
      manager_name: "Synthetic Manager 01",
      pod: "Pod Alpha",
      lead_status: "Follow up",
      status_bucket: "fu",
      stage: "followup",
      entry_date: "2026-10-01",
      sale_date: null,
      enrolled: false,
      prior_customer: false,
      l10x: false,
      calls: 3,
      connected_calls: 3,
      first_call_at: "2026-11-10T06:00:00+00:00",
      last_call_at: "2026-11-28T06:00:00+00:00",
      last_connected_at: "2026-11-28T06:00:00+00:00",
      followup_on: null,
      recontact_on: null,
      role_domain: "Synthetic domain: data",
      experience_band: "3-5 years",
      city: "Sample City North",
      channel: null,
      course: null,
      missing_since: null,
      synced_at: null,
    },
    state: { todo_state: "promise_open", todo_reason: null, promise_due: "2026-12-04" },
    persona: {
      persona_code: "P02",
      persona_suggested: null,
      placement: { anchor: { kind: "pain", category: "PAIN_C02", call_id: "C-SYN-9-2" }, how: "pain_anchor" },
      qualified_at: "2026-11-10T06:00:00+00:00",
      method: "synthetic",
      rules_version: null,
      changed_at: null,
    },
    insight: card
      ? {
          card,
          placement: null,
          prompt_version: null,
          taxonomy_version: null,
          rules_version: null,
          source_calls: null,
          analysed_through: "2026-08-11T20:00:00+00:00",
          analysed_at: null,
          calls_since_analysis: 0,
        }
      : null,
    items: [],
    exchanges: [],
    promises: [
      {
        promise_key: "pk-9",
        made_by: "advisor",
        what: "Send the synthetic brochure",
        quote: "Synthetic quote.",
        call_id: "C-SYN-9-3",
        call_no: 3,
        minute: 5,
        made_on: "2026-11-28",
        due: "2026-12-04",
        due_source: "stated",
        state: "open",
        resolved_by_call_id: null,
        mark: null,
        marked_at: null,
      },
    ],
    calls: [call(3, "2026-11-28"), call(2, "2026-11-20"), call(1, "2026-11-10")],
    activity: { rows: [], next_cursor: null },
    ...over,
  };
}

const PAGE: PersonaPage = {
  persona: {
    pid: "P02",
    name: "Synthetic persona 02",
    one_liner: null,
    portrait: null,
    rule: null,
    discovery_questions: ["Synthetic question"],
    how_to_sell: ["Synthetic selling note"],
    confirm_by_asking: null,
    mix_up_with: null,
    mix_up_with_name: null,
    mix_up_note: null,
    tier: null,
  },
  stats: null,
  approaches_as_of: null,
  approaches: [],
  snippets: [],
  facts: [],
  in_scope: { placed: 1, provisional: 0 },
};

const STORY = {
  text: "Synthetic story text.",
  what_changed: "Synthetic change.",
  as_of_call_id: "C-SYN-9-3",
  as_of_call_at: "2026-11-28T06:00:00+00:00",
  calls_covered: 3,
  model: "synthetic-model",
  stale: false,
};

function open(data: OpenLead, extra: Record<string, (a: object) => unknown> = {}, tab?: string) {
  const api = fakeApi({ open_lead: () => data, persona_page: () => PAGE, ...extra });
  return Object.assign(renderApp(`/leads/SYN-000009${tab ? `?tab=${tab}` : ""}`, { api }), { calls: api.calls });
}

describe("the lead page and its chat", () => {
  it("mounts a fresh chat for each lead, also when the page comes back from the cache", async () => {
    const A = "SYN-000009";
    const B = "SYN-000010";
    const STATUS = {
      available: true,
      reason: null,
      until: null,
      opens_at: null,
      user_left_today: 18,
      user_day_max: 20,
      typical_wait_s: null,
      pending_lead_id: null,
    };
    const api = fakeApi({
      open_lead: (a) => {
        const d = lead(null);
        return { ...d, lead: { ...d.lead, lead_id: (a as { p_lead_id: string }).p_lead_id } };
      },
      persona_page: () => PAGE,
      chat_open: () => ({ status: STATUS, keep_days: 30, turns: [], more: false, pending: null }),
    });
    // the lead page on its own (the app shell happens to remount pages per address; the chat must
    // not rely on that), with the same query cache across the moves
    setApiClient(api);
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const router = createMemoryRouter([{ path: "/leads/:leadId", element: <LeadPage /> }], {
      initialEntries: [`/leads/${A}`],
      future: ROUTER_FUTURE,
    });
    render(
      <QueryClientProvider client={qc}>
        <MeContext.Provider value={ME}>
          <RouterProvider router={router} future={{ v7_startTransition: true }} />
        </MeContext.Provider>
      </QueryClientProvider>,
    );
    await screen.findByTestId("chat-launcher");
    await act(() => router.navigate(`/leads/${B}`));
    await waitFor(() => expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(B));
    const onB = await screen.findByTestId("lead-chat");
    // A's page data is cached, so the lead page is reused as it is: the chat must not be
    await act(() => router.navigate(`/leads/${A}`));
    await waitFor(() => expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent(A));
    const onA = await screen.findByTestId("lead-chat");
    expect(onA).not.toBe(onB);
    expect(onB.isConnected).toBe(false);
  });
});

describe("Prepare: the story", () => {
  it("opens with a fresh story", async () => {
    open(lead({ story: STORY }));
    expect(await screen.findByRole("heading", { name: "Story so far" })).toBeInTheDocument();
    expect(screen.getByText("after call 3 on 28 Nov")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "What changed on that call" })).toBeInTheDocument();
    expect(screen.queryByText("Not updated after the latest call")).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { level: 1, name: "Lead SYN-000009" })).toBeInTheDocument();
  });

  it("marks a stale story", async () => {
    open(lead({ story: { ...STORY, stale: true } }));
    expect(await screen.findByText("Not updated after the latest call")).toBeInTheDocument();
  });

  it("dates what changed when the story is from an earlier call", async () => {
    open(lead({ story: { ...STORY, as_of_call_id: "C-SYN-9-2", as_of_call_at: "2026-11-20T06:00:00+00:00", calls_covered: 2 } }));
    expect(await screen.findByRole("heading", { name: "What changed on call 2, 20 Nov" })).toBeInTheDocument();
    expect(screen.queryByText("What changed on that call")).not.toBeInTheDocument();
  });

  it("shows the situation with its as-of date when there is no story", async () => {
    open(lead({ situation: "Synthetic situation." }));
    const sit = await screen.findByTestId("situation");
    expect(sit).toHaveTextContent("Synthetic situation.");
    expect(sit).toHaveTextContent("as of 12 Aug 2026");
    expect(screen.queryByTestId("story")).not.toBeInTheDocument();
  });

  it("says so when there is neither", async () => {
    open(lead({}));
    expect(await screen.findByTestId("no-story")).toHaveTextContent("No summary of the calls yet");
  });

  it("shows the same plain page for a lead that is missing or out of scope", async () => {
    renderApp("/leads/SYN-999999", { api: fakeApi({ open_lead: () => Promise.reject(new AppError("not_found")) }) });
    expect(await screen.findByTestId("lead-not-found")).toHaveTextContent("Lead not found");
  });

  it("shows the persona and its playbook", async () => {
    open(lead({}));
    const panel = await screen.findByTestId("persona-panel");
    expect(await within(panel).findByText("Synthetic selling note")).toBeInTheDocument();
    expect(within(panel).getByRole("link", { name: /Open full persona/ })).toHaveAttribute("href", "/personas/P02");
  });
});

describe("the lead's calls: conversations listed, dial totals from the lead row", () => {
  it("lists the calls that connected and says where the dial totals come from", async () => {
    const data = lead({});
    open({ ...data, lead: { ...data.lead, calls: 14, connected_calls: 3 } }, {}, "calls");
    const calls = await screen.findByTestId("lead-calls");
    expect(within(calls).getByRole("heading", { name: "Calls that connected" })).toBeInTheDocument();
    expect(within(calls).getAllByTestId("dial-row")).toHaveLength(3);
    expect(within(calls).getByTestId("calls-note")).toHaveTextContent(
      "Calls that did not connect are not listed. In all, the CRM counts 14 calls dialled, 3 connected.",
    );
    expect(within(calls).queryByText(/The latest .* of 14 calls/)).not.toBeInTheDocument(); // never "3 of 14"
    expect(screen.getByTestId("cb-calls")).toHaveTextContent("14 dialled · 3 connected");
    fireEvent.click(screen.getByRole("tab", { name: /^Facts and activity/ }));
    const facts = await screen.findByTestId("lf-calls");
    expect(facts).toHaveTextContent("Calls dialled");
    expect(facts).toHaveTextContent("14");
    expect(facts).toHaveTextContent("3 connected, as the CRM counts them");
  });

  it("says no call has connected when the lead was only dialled", async () => {
    const data = lead({});
    open({ ...data, lead: { ...data.lead, calls: 5, connected_calls: 0 }, calls: [] }, {}, "calls");
    const calls = await screen.findByTestId("lead-calls");
    expect(calls).toHaveTextContent("No call has connected yet");
    expect(within(calls).getByTestId("calls-note")).toHaveTextContent("the CRM counts 5 calls dialled, 0 connected");
  });

  it("counts connected calls since the last analysis", async () => {
    const data = lead({ situation: "Synthetic situation." });
    open({ ...data, insight: data.insight ? { ...data.insight, calls_since_analysis: 2 } : null });
    expect(await screen.findByTestId("calls-since")).toHaveTextContent("2 connected calls since the last analysis");
  });
});

const attempt = (iso: string, over: Partial<LeadDial> = {}): LeadDial => ({
  kind: "attempt",
  call_id: null,
  call_no: null,
  started_at: iso,
  duration_ms: 20_000,
  connected: false,
  pa_person_id: 41,
  pa_name: "Synthetic Advisor 41",
  analysis_state: null,
  ...over,
});

const callRow = (n: number, iso: string, connected = true): LeadDial => ({
  kind: "call",
  call_id: `C-SYN-9-${n}`,
  call_no: n,
  started_at: iso,
  duration_ms: connected ? 720_000 : 61_000,
  connected,
  pa_person_id: ME.person_id,
  pa_name: ME.name,
  analysis_state: "ready",
});

/** 29 rows: 26 dials, one a day from 26 Nov back, and three stored calls (one not marked connected). */
function manyDials(listed = 29): LeadDials {
  const rows: LeadDial[] = [];
  for (let i = 0; i < 26; i++) rows.push(attempt(new Date(Date.UTC(2026, 10, 26, 5, 0) - i * 86_400_000).toISOString(), { duration_ms: i % 2 ? 0 : 20_000 }));
  rows.push(callRow(3, "2026-11-28T06:00:00+00:00"), callRow(2, "2026-10-30T06:00:00+00:00", false), callRow(1, "2026-10-25T06:00:00+00:00"));
  rows.sort((a, b) => b.started_at.localeCompare(a.started_at));
  return { complete: true, kept_from: "2026-06-08", listed, rows };
}

function dialled(dials: LeadDials | undefined, calls = 29, connected = 3): OpenLead {
  const data = lead({});
  return { ...data, lead: { ...data.lead, calls, connected_calls: connected }, dials };
}

describe("every dialled call on the Calls tab", () => {
  it("lists every dial newest first with calls and dials", async () => {
    open(dialled({ complete: true, kept_from: "2026-06-08", listed: 3, rows: [attempt("2026-12-02T04:41:05+00:00"), callRow(3, "2026-11-28T06:00:00+00:00"), attempt("2026-11-27T06:00:00+00:00", { duration_ms: 0, pa_name: null, pa_person_id: null })] }, 3, 1), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).getByRole("heading", { name: "Calls dialled" })).toBeInTheDocument();
    const rows = within(section).getAllByTestId("dial-row");
    expect(rows.map((r) => r.getAttribute("data-kind"))).toEqual(["attempt", "call", "attempt"]);
    expect(rows[0]).toHaveTextContent("2 Dec, 10:11 (20 s)");
    const groups = within(section).getAllByTestId("dial-group");
    expect(groups[0]).toHaveTextContent("Not connected1 dial");
    expect(groups[0]).toHaveTextContent("PA Synthetic Advisor 41");
    expect(groups[0]).toHaveTextContent("Nothing to analyse");
    expect(rows[1]).toHaveTextContent("Call 3");
    expect(rows[1]).toHaveTextContent("12 min · PA Synthetic Advisor 001");
    expect(rows[1]).toHaveTextContent("ConnectedAnalysed");
    expect(rows[2]).toHaveTextContent("27 Nov, 11:30");
    expect(rows[2]).not.toHaveTextContent("(");
    expect(groups[1]).toHaveTextContent("PA not known");
    expect(within(section).getByTestId("calls-note")).toHaveTextContent("All 3 calls dialled are listed, 1 connected, as the CRM counts them. Times are IST.");
    expect(within(section).queryByTestId("dials-more")).not.toBeInTheDocument();
    expect(within(section).queryByTestId("nmc-note")).not.toBeInTheDocument();
  });

  it("shows 20 then all, and back, without a request", async () => {
    const api = open(dialled(manyDials()), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(20);
    const more = within(section).getByTestId("dials-more");
    expect(more).toHaveTextContent("Show all 29 calls");
    expect(more).toHaveAttribute("aria-expanded", "false");
    expect(more).toHaveAttribute("aria-controls", "lead-dials");
    const before = api.calls.length;
    more.focus();
    fireEvent.click(more);
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(29);
    expect(more).toHaveAttribute("aria-expanded", "true");
    expect(more).toHaveTextContent("Show the latest 20");
    expect(document.activeElement).toBe(more);
    fireEvent.click(more);
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(20);
    expect(api.calls.length).toBe(before);
  });

  it("filters to the calls with talk time and back, collapsed each time", async () => {
    open(dialled(manyDials(437)), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    const group = within(section).getByRole("group", { name: "Which calls to list" });
    const all = within(group).getByRole("button", { name: "All calls (29 of 437)" });
    const talk = within(group).getByRole("button", { name: "With talk time (3)" });
    expect(all).toHaveAttribute("aria-pressed", "true");
    expect(within(section).getByTestId("dials-more")).toHaveTextContent("Show the latest 29 calls");
    fireEvent.click(within(section).getByTestId("dials-more"));
    expect(within(section).getByText("The latest 29 are shown.")).toBeInTheDocument();
    fireEvent.click(talk);
    expect(talk).toHaveAttribute("aria-pressed", "true");
    expect(within(section).getAllByTestId("dial-row").map((r) => r.getAttribute("data-kind"))).toEqual(["call", "call", "call"]);
    expect(within(section).queryByTestId("dials-more")).not.toBeInTheDocument();
    fireEvent.click(all);
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(20);
  });

  it("explains Not marked connected only when such a row is shown", async () => {
    open(dialled(manyDials()), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).queryByTestId("nmc-note")).not.toBeInTheDocument(); // call 2 is row 28
    fireEvent.click(within(section).getByTestId("dials-more"));
    expect(within(section).getByTestId("nmc-note")).toHaveTextContent(
      "Not marked connected: a minute or more of talk time that the CRM does not count as connected.",
    );
    const two = within(section).getAllByTestId("dial-row").find((r) => r.getAttribute("aria-label") === "Call 2");
    expect(two).toHaveTextContent("1 min · PA");
    expect(within(two!).getByText("Not marked connected")).toBeInTheDocument();
  });

  it("falls back to connected calls while the dials are not complete", async () => {
    open(dialled({ ...manyDials(), complete: false }, 14, 3), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).getByRole("heading", { name: "Calls that connected" })).toBeInTheDocument();
    // the three stored calls only: no dial that did not connect
    expect(within(section).getAllByTestId("dial-row").map((r) => r.getAttribute("data-kind"))).toEqual(["call", "call", "call"]);
    expect(within(section).queryByTestId("dial-group")).not.toBeInTheDocument();
    expect(within(section).getByTestId("calls-note")).toHaveTextContent("Calls that did not connect are not listed.");
  });

  it("falls back when the server sends no dials", async () => {
    open(dialled(undefined, 14, 3), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(within(section).getByRole("heading", { name: "Calls that connected" })).toBeInTheDocument();
    expect(within(section).getAllByTestId("dial-row")).toHaveLength(3);
  });

  it("footnote names the kept-from date when fewer are listed", async () => {
    open(dialled(manyDials(), 31, 3), {}, "calls");
    expect(await screen.findByTestId("calls-note")).toHaveTextContent(
      "29 of the 31 calls the CRM counts as dialled are listed, 3 connected. Calls that did not connect are kept from 8 Jun 2026; any others the CRM counts are not in its call log. Times are IST.",
    );
  });

  it("says when nothing is listed yet", async () => {
    open(dialled({ complete: true, kept_from: "2026-06-08", listed: 0, rows: [] }, 4, 0), {}, "calls");
    const section = await screen.findByTestId("lead-calls");
    expect(section).toHaveTextContent("No dialled call is listed yet");
    expect(within(section).getByTestId("calls-note")).toHaveTextContent("0 of the 4 calls");
    open(dialled({ complete: true, kept_from: "2026-06-08", listed: 0, rows: [] }, 0, 0), {}, "calls");
    expect((await screen.findAllByText("No call yet")).length).toBeGreaterThan(0);
  });
});

describe("activity day entries", () => {
  it("activity shows day entries with title, times and PA words", async () => {
    const day: ActivityRow = {
      source: "salesforce",
      source_id: "dials:2026-12-02",
      occurred_at: "2026-12-02T18:29:59.999999+00:00",
      kind: "attempts_day",
      actor_person_id: null,
      actor_name: null,
      title: null,
      detail: { dialled: 4, connected: 1, first_at: "2026-12-02T04:11:00+00:00", last_at: "2026-12-02T12:15:00+00:00", pa_count: 2, pa_unknown: true, pa_names: ["Synthetic Advisor A", "Synthetic Advisor B"] },
    };
    const odd: ActivityRow = { ...day, source_id: "dials:2026-12-01", occurred_at: "2026-12-01T18:29:59.999999+00:00", detail: { dialled: "x" } };
    open(lead({}, { activity: { rows: [day, odd], next_cursor: null } }));
    fireEvent.click(await screen.findByRole("tab", { name: /^Facts and activity/ }));
    const rows = await screen.findAllByTestId("activity-row");
    expect(rows[0]).toHaveTextContent("4 calls dialled, 1 connected");
    expect(rows[0]).toHaveTextContent("2 Dec09:41 to 17:45");
    expect(rows[0]).not.toHaveTextContent("23:59");
    expect(within(rows[0]!).getByTestId("day-pa")).toHaveTextContent("By Synthetic Advisor A and Synthetic Advisor B, plus a PA not known");
    expect(rows[0]).toHaveTextContent("The CRM");
    expect(rows[1]).toHaveTextContent("Calls dialled"); // an odd detail: the generic entry
  });
});

describe("how the persona was placed", () => {
  it("shows the anchor object: the category's label, its kind and the call it came from", async () => {
    open(lead({}));
    const anchor = await screen.findByTestId("placement-anchor");
    await waitFor(() => expect(anchor).toHaveTextContent("Anchor: Synthetic pain 02 (a pain)"));
    expect(screen.getByTestId("placement-call")).toHaveTextContent("From call 2, 20 Nov");
  });

  it("still shows an anchor given as plain text, without a call", async () => {
    const data = lead({});
    data.persona = { ...data.persona!, placement: { anchor: "OBJ_C03" } };
    open(data);
    const anchor = await screen.findByTestId("placement-anchor");
    await waitFor(() => expect(anchor).toHaveTextContent("Anchor: Synthetic objection 03"));
    expect(anchor).not.toHaveTextContent("(a ");
    expect(screen.queryByTestId("placement-call")).not.toBeInTheDocument();
  });

  it("shows no anchor when the placement has none", async () => {
    const data = lead({});
    data.persona = { ...data.persona!, placement: { anchor: null, reason: "Synthetic reason" } };
    open(data);
    expect(await screen.findByTestId("placement")).toHaveTextContent("Synthetic reason");
    expect(screen.queryByTestId("placement-anchor")).not.toBeInTheDocument();
  });
});

const gapItem = (item_id: string, source: GapItem["source"], category: string | null, call = 2): GapItem => ({
  item_id,
  source,
  call_id: `C-SYN-9-${call}`,
  call_started_at: call === 2 ? "2026-11-20T06:00:00+00:00" : "2026-11-28T06:00:00+00:00",
  minute: 12,
  category,
  what: `Synthetic gap ${item_id}`,
  quote: `Synthetic quote ${item_id}`,
  is_primary: false,
});

function withGaps(skill_gaps: SkillGaps | undefined, items: LeadItem[] = []): OpenLead {
  return lead({ situation: "Synthetic situation." }, { skill_gaps, items });
}

const openGaps = (data: OpenLead) => open(data, {}, "coaching");

describe("skill gaps on the lead page", () => {
  it("shows a match with the advisor's gap and the lead side's beside it, each labelled with quote and call", async () => {
    openGaps(
      withGaps({
        agreement: "match",
        lead_gaps: 1,
        advisor_gaps: 1,
        gaps: [{ category: "GAP_C01", status: "match", item: gapItem("a1", "advisor_diagnosed", "GAP_C01", 3), lead_item: gapItem("g1", "ai_assessed", "GAP_C01") }],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByRole("heading", { name: "Skill gaps" })).toBeInTheDocument();
    expect(within(section).getByTestId("gaps-state")).toHaveTextContent("Matches");
    const sides = within(section).getAllByTestId("gap-side");
    expect(sides.map((s) => s.textContent)).toEqual([
      expect.stringMatching(/^Advisor namedCall 328 Novmin 12“Synthetic quote a1”$/),
      expect.stringMatching(/^AI assessedCall 220 Novmin 12“Synthetic quote g1”The lead did not say this outright/),
    ]);
    expect(within(section).getByTestId("gap-status")).toHaveTextContent("Matches");
    expect(within(section).getByText("GAP_C01")).toBeInTheDocument(); // a code without a label shows as is
  });

  it("marks a mismatch in words and shows both sides in full", async () => {
    openGaps(
      withGaps({
        agreement: "does_not_match",
        lead_gaps: 2,
        advisor_gaps: 1,
        gaps: [
          { category: "GAP_C01", status: "ai_only", item: gapItem("g1", "ai_assessed", "GAP_C01"), lead_item: null },
          { category: null, status: "ai_only", item: gapItem("g2", "self_stated", null), lead_item: null },
          { category: "GAP_C02", status: "advisor_only", item: gapItem("a1", "advisor_diagnosed", "GAP_C02"), lead_item: null },
        ],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    const state = within(section).getByTestId("gaps-state");
    expect(state).toHaveTextContent("Does not match");
    expect(state).toHaveTextContent("Both are shown.");
    expect(within(section).getAllByTestId("gap-status").map((s) => s.textContent)).toEqual([
      "Lead's side only",
      "Lead's side only",
      "Advisor only",
    ]);
    expect(within(section).getAllByTestId("gap-side").map((s) => s.querySelector(".gp-t")?.textContent)).toEqual([
      "AI assessed",
      "Lead said",
      "Advisor named",
    ]);
    expect(within(section).getByText("Untagged")).toBeInTheDocument(); // the uncoded gap
  });

  it("says when the advisor named none, and when only the advisor named one", async () => {
    openGaps(
      withGaps({
        agreement: "ai_only",
        lead_gaps: 1,
        advisor_gaps: 0,
        gaps: [{ category: "GAP_C01", status: "ai_only", item: gapItem("g1", "self_stated", "GAP_C01"), lead_item: null }],
      }),
    );
    expect(await screen.findByTestId("gaps-state")).toHaveTextContent("Advisor named none");
  });

  it("labels a gap only the advisor named", async () => {
    openGaps(
      withGaps({
        agreement: "advisor_only",
        lead_gaps: 0,
        advisor_gaps: 1,
        gaps: [{ category: "GAP_C02", status: "advisor_only", item: gapItem("a1", "advisor_diagnosed", "GAP_C02"), lead_item: null }],
      }),
    );
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gaps-state")).toHaveTextContent("Advisor only");
    expect(within(section).getByTestId("gap-side")).toHaveTextContent("Advisor named");
  });

  it("has a plain empty state", async () => {
    openGaps(withGaps({ agreement: "none", lead_gaps: 0, advisor_gaps: 0, gaps: [] }));
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gaps-empty")).toHaveTextContent("No skill gap found on the calls yet");
    expect(within(section).queryByTestId("gaps-state")).not.toBeInTheDocument();
  });

  it("keeps gaps out of what the lead said, and lists stored gaps when the server has no comparison", async () => {
    const items: LeadItem[] = [
      {
        item_id: "x1",
        call_id: "C-SYN-9-2",
        call_started_at: "2026-11-20T06:00:00+00:00",
        kind: "gap",
        category: "GAP_C01",
        quote: "Synthetic assessed line",
        minute: 3,
        is_primary: false,
        method: "synthetic",
        provisional: false,
        what: null,
        source: "ai_assessed",
        detail: { gap_source: "ai_assessed", confidence: "high" },
      },
    ];
    openGaps(withGaps(undefined, items));
    const section = await screen.findByTestId("lead-gaps");
    expect(within(section).getByTestId("gap-side")).toHaveTextContent("AI assessed");
    expect(within(section).queryByTestId("gaps-state")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /^Prepare/ }));
    const said = await screen.findByTestId("lead-items");
    expect(said).not.toHaveTextContent("Synthetic assessed line");
    expect(said).toHaveTextContent("Nothing said on pains, reasons, outcomes or pay yet");
  });
});

describe("promises on the lead page", () => {
  it("marks a promise as sent at once", async () => {
    let calls = 0;
    const data = lead({});
    open(data, {
      mark_promise: (a) => {
        calls += 1;
        // The server keeps the mark, so the reload after the write shows it too.
        data.promises = data.promises.map((p) => ({ ...p, mark: "sent", marked_at: "2026-12-02T06:00:00Z" }));
        expect(a).toEqual({ p_lead_id: "SYN-000009", p_promise_key: "pk-9", p_mark: "sent" });
        return { ok: true, lead_id: "SYN-000009", promise_key: "pk-9", mark: "sent" };
      },
    });
    const card = await screen.findByTestId("lead-promises");
    fireEvent.click(within(card).getByRole("button", { name: "Mark as sent" }));
    expect(await within(card).findByText("Sent")).toBeInTheDocument();
    expect(calls).toBe(1);
  });

  it("puts the promise back when the call fails", async () => {
    open(lead({}), { mark_promise: () => Promise.reject(new AppError("rate_limited")) });
    const card = await screen.findByTestId("lead-promises");
    fireEvent.click(within(card).getByRole("button", { name: "Not needed" }));
    expect(await within(card).findByRole("alert")).toHaveTextContent("Not saved.");
    expect(within(card).getByRole("button", { name: "Mark as sent" })).toBeEnabled();
    expect(within(card).getByTestId("promise-line")).toHaveTextContent("Due 4 Dec, in 2 days");
  });

  it("is read only for someone who is neither owner nor manager", async () => {
    open(lead({}), { me: () => ({ ...ME, person_id: 99, role: "leadership", scope: "all" }) });
    const card = await screen.findByTestId("lead-promises");
    expect(await within(card).findByTestId("promises-read-only")).toHaveTextContent("Read only");
    expect(within(card).queryByRole("button", { name: "Mark as sent" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /^Facts and activity/ }));
    expect(await screen.findByTestId("lead-read-only")).toHaveTextContent("Read only");
  });

  it("disables marking while writes are paused", async () => {
    open(lead({}), { me: () => ({ ...ME, maintenance: true }) });
    const card = await screen.findByTestId("lead-promises");
    await waitFor(() => expect(within(card).getByRole("button", { name: "Mark as sent" })).toBeDisabled());
  });
});

// ---------------------------------------------------------------------------
// Why the lead has not enrolled (docs/api.md "Why not enrolled"): every state, and the advisor's
// side call by call, apart from what the lead said
// ---------------------------------------------------------------------------

const factor = (id: string, n: number, day: string, over: Partial<AdvisorFactor> = {}): AdvisorFactor => ({
  factor_id: id,
  call_id: `C-SYN-9-${n}`,
  call_no: n,
  call_started_at: `${day}T06:00:00+00:00`,
  minute: 7,
  category: "ADV_C01",
  label: "Synthetic advisor factor",
  what: `Synthetic factor ${id}`,
  quote: `Synthetic advisor quote ${id}`,
  quote_speaker: "advisor",
  is_primary: false,
  ...over,
});

const ASSESSMENT: NotEnrolledAssessment = {
  side: "both",
  lead_reason: { code: "OBJ_C01", label: "Synthetic fee objection" },
  advisor_reason: { code: "ADV_C01", label: "Synthetic advisor factor" },
  reasoning: "Synthetic reasoning: the fee weighs on the lead and a question went unanswered.",
  confidence: "medium",
  stale: false,
  call_id: "C-SYN-9-3",
  call_no: 3,
  call_started_at: "2026-11-28T06:00:00+00:00",
  written_at: "2026-11-28T09:00:00+00:00",
  model: "synthetic-model",
  evidence: {
    lead: [
      {
        item_id: "o1",
        call_id: "C-SYN-9-2",
        call_no: 2,
        call_started_at: "2026-11-20T06:00:00+00:00",
        minute: 4,
        speaker: "lead",
        what: "fee too high",
        quote: "Synthetic lead fee quote",
        outcome: "pushback",
      },
    ],
    advisor: [
      {
        factor_id: "f1",
        call_id: "C-SYN-9-3",
        call_no: 3,
        call_started_at: "2026-11-28T06:00:00+00:00",
        minute: 7,
        speaker: "lead",
        what: "question left open",
        quote: "Synthetic unanswered lead question",
      },
    ],
  },
};

const openNote = (data: OpenLead) => open(data, {}, "coaching");

function withNote(not_enrolled: NotEnrolled | null | undefined, over: Partial<OpenLead["lead"]> = {}): OpenLead {
  const base = lead({ situation: "Synthetic situation." }, { not_enrolled });
  return { ...base, lead: { ...base.lead, ...over } };
}

describe("why the lead has not enrolled", () => {
  it("shows a lost lead's assessment: side in words, reasons, reasoning, AI marking, evidence with links", async () => {
    openNote(
      withNote(
        { state: "lost", assessment: ASSESSMENT, advisor_factors: [factor("f1", 3, "2026-11-28", { quote_speaker: "lead", is_primary: true })] },
        { status_bucket: "ni", stage: "lost" },
      ),
    );
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByRole("heading", { name: "Why this lead was lost" })).toBeInTheDocument();
    expect(within(section).getByTestId("ne-side")).toHaveTextContent("Both");
    const reasons = within(section).getByTestId("ne-reasons");
    expect(reasons).toHaveTextContent("On the lead's sideSynthetic fee objection");
    expect(reasons).toHaveTextContent("On the advisor's sideSynthetic advisor factor");
    expect(within(section).getByTestId("ne-reasoning")).toHaveTextContent("Synthetic reasoning: the fee weighs");
    expect(within(section).getByTestId("ne-ai")).toHaveTextContent("AI assessment, medium confidence. Written on 28 Nov, after call 3.");
    expect(within(section).queryByTestId("ne-stale")).not.toBeInTheDocument();
    const leadEv = within(section).getByTestId("ne-ev-lead");
    expect(leadEv).toHaveTextContent("The lead saidCall 220 Novmin 4“Synthetic lead fee quote”Advisor's reply: Pushed back");
    expect(within(leadEv).getByRole("link", { name: "Call 2, 20 Nov, minute 4" })).toHaveAttribute("href", "/calls/C-SYN-9-2");
    const adv = within(section).getByTestId("ne-ev-advisor");
    expect(adv).toHaveTextContent("The lead said, and got no answerCall 328 Novmin 7“Synthetic unanswered lead question”");
    expect(within(adv).getByRole("link", { name: "Call 3, 28 Nov, minute 7" })).toHaveAttribute("href", "/calls/C-SYN-9-3");
  });

  it("heads an open lead differently and has a plain empty state before the first assessment", async () => {
    openNote(withNote({ state: "open", assessment: null, advisor_factors: [] }));
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByRole("heading", { name: "What is holding this lead back" })).toBeInTheDocument();
    expect(within(section).getByTestId("ne-empty")).toHaveTextContent("No assessment yet. It is written when the next call is analysed.");
    expect(screen.getByTestId("advisor-side-empty")).toHaveTextContent("Nothing found on the advisor's side on the calls so far");
  });

  it("says when the calls do not make it clear (the model named no reason) and marks a stale assessment", async () => {
    const unclear = { ...ASSESSMENT, side: "unclear" as const, lead_reason: null, advisor_reason: null, stale: true, evidence: { lead: [], advisor: [] } };
    openNote(withNote({ state: "open", assessment: unclear, advisor_factors: [] }));
    const section = await screen.findByTestId("not-enrolled");
    expect(within(section).getByTestId("ne-side")).toHaveTextContent("Not clear from the calls");
    expect(within(section).getByTestId("ne-reasons")).toHaveTextContent("On the lead's sideNothing named");
    expect(within(section).getByTestId("ne-reasons")).toHaveTextContent("On the advisor's sideNothing named");
    expect(within(section).getByTestId("ne-stale")).toHaveTextContent("Not updated after the latest call");
    expect(within(section).queryByTestId("ne-ev-lead")).not.toBeInTheDocument();
    expect(within(section).queryByTestId("ne-ev-advisor")).not.toBeInTheDocument();
  });

  it("shows nothing about not enrolling for an enrolled lead", async () => {
    openNote(withNote(null, { enrolled: true, stage: "enrolled" }));
    await screen.findByTestId("tab-coaching");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
    expect(screen.queryByText(/holding this lead back|was lost/)).not.toBeInTheDocument();
  });

  it("shows nothing for an enrolled lead even if a note arrives", async () => {
    openNote(withNote({ state: "open", assessment: ASSESSMENT, advisor_factors: [factor("f1", 3, "2026-11-28")] }, { enrolled: true }));
    await screen.findByTestId("tab-coaching");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
  });

  it("shows nothing when the server is older than the note", async () => {
    openNote(lead({ situation: "Synthetic situation." }));
    await screen.findByTestId("tab-coaching");
    expect(screen.queryByTestId("not-enrolled")).not.toBeInTheDocument();
    expect(screen.queryByTestId("advisor-side")).not.toBeInTheDocument();
  });

  it("lists the advisor's side call by call under its own heading, never under what the lead said", async () => {
    const factors = [
      factor("f3", 3, "2026-11-28", { is_primary: true }),
      factor("f4", 3, "2026-11-28", { quote_speaker: "lead", category: null, label: null, minute: null }),
      factor("f2", 2, "2026-11-20"),
    ];
    openNote(withNote({ state: "open", assessment: null, advisor_factors: factors }));
    const section = await screen.findByTestId("advisor-side");
    expect(within(section).getByRole("heading", { name: "What the advisor said or did not do, by call" })).toBeInTheDocument();
    const calls = within(section).getAllByTestId("advisor-call");
    expect(calls.map((c) => within(c).getByRole("heading").getAttribute("aria-label"))).toEqual(["Call 3, 28 Nov", "Call 2, 20 Nov"]);
    const rows = within(calls[0] as HTMLElement).getAllByTestId("advisor-factor");
    expect(rows[0]).toHaveTextContent("Synthetic advisor factorMain onemin 7Synthetic factor f3The advisor said“Synthetic advisor quote f3”");
    expect(rows[1]).toHaveTextContent("UntaggedSynthetic factor f4The lead said, and got no answer“Synthetic advisor quote f4”");
    expect(within(section).getByText("AI assessment of each call, not something the lead said.")).toBeInTheDocument();
    // what the lead said holds none of them
    fireEvent.click(screen.getByRole("tab", { name: /^Prepare/ }));
    expect(within(await screen.findByTestId("lead-items")).queryByText(/Synthetic advisor quote/)).not.toBeInTheDocument();
  });
});

describe("the manager line when a lead has no manager", () => {
  const noManager = (data: OpenLead, owner: number | null = 13): OpenLead => ({ ...data, lead: { ...data.lead, manager_name: null, owner_person_id: owner } });
  it("says who sees an owned lead, in either team mode", async () => {
    const data = noManager(lead(null));
    renderApp("/leads/SYN-000009?tab=facts", { api: fakeApi({ open_lead: () => data, persona_page: () => PAGE, me: () => ({ ...ME, team_source: "pod", leads_pods: [] }) }) });
    const row = await screen.findByTestId("lf-manager");
    expect(row).toHaveTextContent("NoneSeen by the owner, leadership and admin");
    expect(row).not.toHaveTextContent("has no leader");
  });
  it("an unmatched owner: leadership and admin only", async () => {
    open(noManager(lead(null), null), {}, "facts");
    expect(await screen.findByTestId("lf-manager")).toHaveTextContent("Seen by leadership and admin");
  });
});
