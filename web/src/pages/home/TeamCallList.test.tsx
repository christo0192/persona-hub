import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it, vi } from "vitest";
import type { HomeBreakdown } from "../../api/types";
import { CL_BRIEF, CL_PERSONAS, CL_TEAM, clList } from "../../test/callListFixtures";
import { BREAKDOWN, ME, fakeApi, renderApp } from "../../test/fakes";
import { teamLine } from "./TeamCallList";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

const MANAGER = { ...ME, role: "manager" as const, scope: "team" as const, person_id: 12, reports: 6 };
const LEADER = { ...ME, role: "leadership" as const, scope: "all" as const, person_id: null, manager: null };

function setup(me: typeof ME, extra: Record<string, (a: object) => unknown> = {}) {
  const spy = vi.fn();
  const api = fakeApi({
    me: () => me,
    personas: () => CL_PERSONAS,
    call_list_team: (a) => {
      spy("call_list_team", a);
      return CL_TEAM;
    },
    call_list: (a) => {
      spy("call_list", a);
      return clList();
    },
    lead_brief: () => CL_BRIEF,
    ...extra,
  });
  return { spy, ...renderApp("/", { api }) };
}

describe("today's calls by advisor (manager)", () => {
  it("shows one row per advisor with the counts and the reason at the top of their list", async () => {
    setup(MANAGER);
    const table = await screen.findByTestId("calls-team-table");
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(7);
    expect(rows[0]).toHaveTextContent("Advisor 12 (you)");
    expect(rows[0]).toHaveTextContent("Your promise is overdue: send the fee breakup");
    expect(rows[6]).toHaveTextContent("Nothing due today");
    expect(within(table).getAllByRole("columnheader").map((h) => h.textContent)).toEqual([
      "Advisor",
      "To call",
      "Overdue promises",
      "Buying signals",
      "Called today",
      "First on their list",
    ]);
    expect(screen.getByTestId("calls-team")).toHaveTextContent("Team: 67 to call today, 4 overdue promises, 37 called so far.");
    expect(screen.getByTestId("stat-calls-today-value")).toHaveTextContent("67");
    // the team table sits where the old card was; "PAs on the team" stays under it
    expect(screen.getByTestId("owners")).toBeInTheDocument();
  });

  it("opens an advisor's list read only, opens a brief from it, and goes back", async () => {
    const { spy, router } = setup(MANAGER);
    const table = await screen.findByTestId("calls-team-table");
    fireEvent.click(within(table).getByRole("link", { name: "Advisor 19" }));
    const card = await screen.findByTestId("calls-today");
    expect(router.state.location.search).toBe("?pa=19");
    await within(card).findByTestId("calls-today-foot");
    expect(spy).toHaveBeenCalledWith("call_list", { p_pa: 19, p_all: false });
    expect(within(card).getByRole("heading", { level: 2 })).toHaveTextContent("Advisor 19's calls to make today");
    expect(card).toHaveTextContent("Only they can mark a lead as called.");
    expect(within(card).queryByRole("button", { name: /as called today/ })).not.toBeInTheDocument();

    fireEvent.click(within(card).getByRole("button", { name: "Brief for lead 104208317764" }));
    const panel = await screen.findByTestId("brief-panel");
    expect(within(panel).queryByRole("button", { name: /as called today/ })).not.toBeInTheDocument();
    expect(within(panel).getByRole("button", { name: "Next lead" })).toBeInTheDocument();

    fireEvent.click(within(card).getByRole("link", { name: "All advisors" }));
    expect(await screen.findByTestId("calls-team-table")).toBeInTheDocument();
    expect(screen.queryByTestId("brief-panel")).not.toBeInTheDocument();
  });

  it("lets a manager tick leads on their own list", async () => {
    setup(MANAGER);
    const table = await screen.findByTestId("calls-team-table");
    fireEvent.click(within(table).getByRole("link", { name: "Advisor 12 (you)" }));
    const card = await screen.findByTestId("calls-today");
    await within(card).findByTestId("calls-today-foot");
    expect(within(card).getByRole("heading", { level: 2 })).toHaveTextContent("Your calls to make today");
    expect(within(card).getAllByRole("button", { name: /as called today/ })).toHaveLength(12);
  });
});

describe("today's calls by advisor (leadership)", () => {
  const breakdown: HomeBreakdown = {
    ...BREAKDOWN,
    by_pod: [
      { pod: "Pod A", owners: 7, leads: 10, my_leads: 8, calls_today: 3, promises_due: 1, going_quiet: 1, ready_to_enrol: 0, enrolled: 0, enrolled_this_month: 0, calls: 5 },
      { pod: "Pod B", owners: 5, leads: 10, my_leads: 8, calls_today: 3, promises_due: 1, going_quiet: 1, ready_to_enrol: 0, enrolled: 0, enrolled_this_month: 0, calls: 5 },
    ],
  };

  it("asks for a pod first and reads nothing until one is chosen", async () => {
    const { spy, router } = setup(LEADER, { home_breakdown: () => breakdown });
    const card = await screen.findByTestId("calls-team");
    expect(within(card).getByRole("heading", { name: "Choose a pod" })).toBeInTheDocument();
    expect(spy).not.toHaveBeenCalledWith("call_list_team", expect.anything());
    const select = within(card).getByRole("combobox", { name: "Pod" });
    await waitFor(() => expect(within(select).getAllByRole("option").map((o) => o.textContent)).toEqual(["Choose a pod", "Pod A", "Pod B"]));
    fireEvent.change(select, { target: { value: "Pod B" } });
    await screen.findByTestId("calls-team-table");
    expect(spy).toHaveBeenCalledWith("call_list_team", { p_pod: "Pod B" });
    expect(router.state.location.search).toBe("?pod=Pod+B");
  });
});

describe("teamLine", () => {
  it("words the team's totals", () => {
    expect(teamLine({ to_call: 1, overdue_promises: 1, buying_signals: 0, connected_today: 0, called_today: 0 })).toBe(
      "Team: 1 to call today, 1 overdue promise, 0 called so far.",
    );
  });
});
