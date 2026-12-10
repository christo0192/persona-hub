import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import { AppError } from "../../api/errors";
import type { AdminTeams, PodTeamRow } from "../../api/types";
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

const admin = { me: () => ({ ...ME, role: "admin", scope: "all", person_id: null, team_source: "hr", leads_pods: [] }) };

const pod = (over: Partial<PodTeamRow>): PodTeamRow => ({
  pod: "Pod Alpha",
  pod_key: "pod alpha",
  in_use: true,
  active_members: 9,
  owned_leads: 610,
  decision: "undecided",
  leader: null,
  decided_by: null,
  decided_at: null,
  proposal: { kind: "leader", person_id: 41, name: "Synthetic Manager 01", note: "name_in_managers_pod" },
  warnings: ["undecided"],
  ...over,
});

const TEAMS: AdminTeams = {
  team_source: "hr",
  mapping: {
    configured: true,
    status: "ok",
    reason: null,
    read_at: "2026-12-09T08:32:00Z",
    last_good_at: "2026-12-09T08:32:00Z",
    spellings: 70,
    with_pod: 69,
    empty: 1,
    conflicts: 0,
    labels: 9,
  },
  people: { active: 70, placed_by_pa_name: 64, placed_by_alias: 1, no_row: 3, empty_pod: 1, conflict: 0, ambiguous: 0, not_loaded: 0, pod_differs_from_hr: 50 },
  pods: [
    pod({}),
    pod({
      pod: "Pod Beta",
      pod_key: "pod beta",
      decision: "leader",
      leader: { person_id: 42, name: "Synthetic Manager 02", is_active: false, role: "none" },
      decided_by: "synthetic.admin001@example.test",
      decided_at: "2026-12-08T10:00:00Z",
      proposal: { kind: "none", person_id: null, name: null, note: "several_candidates" },
      warnings: ["leader_inactive"],
    }),
    pod({ pod: "Others", pod_key: "others", decision: "no_leader", proposal: { kind: "no_leader", person_id: null, name: null, note: "configured_no_leader" }, warnings: [] }),
  ],
  unmapped_people: [{ person_id: 77, name: "Synthetic Advisor 051", map_state: "no_row", hr_pod: "Pod Charlie" }],
  unmatched_spellings: [{ pa_name: "Synthetic Advisor 999", pod: "Pod Beta", match_state: "none" }],
  warnings: { pods_undecided: 1, leaders_inactive: 1, leaders_not_manager: 0, people_unplaced: 4, spellings_ambiguous: 0, out_of_step: 0, mapping_held: false },
  apply: { pending: false, since: null, remaining: 0 },
  preview: {
    to: "pod",
    leads_checked: 4000,
    leads_changing: 312,
    leads_gain_manager: 40,
    leads_lose_manager: 25,
    leads_move: 247,
    leads_pod_changing: 1800,
    people_changing: 11,
    managers: [{ person_id: 41, name: "Synthetic Manager 01", is_active: true, signed_in: true, leads_now: 2100, leads_after: 2290, leads_in: 210, leads_out: 20 }],
  },
};

const decided: AdminTeams = { ...TEAMS, pods: TEAMS.pods.slice(1), warnings: { ...TEAMS.warnings, pods_undecided: 0 } };

describe("Teams and pods", () => {
  it("shows pods with leader, suggestion and not decided", async () => {
    renderApp("/admin?tab=teams", { api: fakeApi({ ...admin, admin_teams: () => TEAMS }) });
    const table = await screen.findByTestId("pods-table");
    const rows = within(table).getAllByRole("row");
    expect(rows[1]).toHaveTextContent("Pod Alpha");
    expect(rows[1]).toHaveTextContent("Not decided");
    expect(rows[1]).toHaveTextContent("Synthetic Manager 01 (name found in the managers' pod)");
    expect(rows[2]).toHaveTextContent("No longer active in HR: nobody manages this pod");
    expect(rows[2]).toHaveTextContent("None: several names match");
    expect(rows[3]).toHaveTextContent("No leader: leadership and admin only");
    expect(rows[3]).toHaveTextContent("No leader (set in the source file)");
    expect(screen.getByTestId("teams-source-line")).toHaveTextContent("Teams come from HR reporting lines.");
    expect(screen.getByTestId("teams-mapping")).toHaveTextContent("70 names in 9 pods.");
    expect(screen.getByTestId("unmapped-people")).toHaveTextContent("No row in the mapping");
    expect(screen.getByTestId("unmatched-spellings")).toHaveTextContent("Synthetic Advisor 999");
  });

  it("decide form starts from the suggestion and confirms with the pod and person", async () => {
    const sent: object[] = [];
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => TEAMS,
        admin_decide_pod: (a) => {
          sent.push(a);
          return { ok: true, pod: "Pod Alpha", decision: "leader", person_id: 41, team_source: "hr", people_changed: 0, leads_changed: 0, applied: 0, remaining: 0 };
        },
      }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Decide the leader of Pod Alpha" }));
    const form = screen.getByTestId("pod-form");
    expect(within(form).getByRole("radio", { name: "A person leads it" })).toBeChecked();
    expect(within(form).getByTestId("pod-leader-pick")).toHaveTextContent("Synthetic Manager 01");
    fireEvent.click(within(form).getByRole("button", { name: "Save" }));
    const confirm = screen.getByTestId("pod-confirm");
    expect(confirm).toHaveTextContent("Make Synthetic Manager 01 the leader of Pod Alpha?");
    expect(confirm).toHaveTextContent("Teams come from HR now, so nothing changes until teams come from the pod mapping.");
    expect(sent).toEqual([]);
    fireEvent.click(within(confirm).getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Synthetic Manager 01 now leads Pod Alpha.")).toBeInTheDocument();
    expect(sent).toEqual([{ p_pod: "Pod Alpha", p_decision: "leader", p_person_id: 41 }]);
  });

  it("switch is blocked with the reason while pods are undecided", async () => {
    renderApp("/admin?tab=teams", { api: fakeApi({ ...admin, admin_teams: () => TEAMS }) });
    expect(await screen.findByTestId("flip-blocked")).toHaveTextContent("Decide every pod in use first: 1 is not decided.");
    expect(screen.getByRole("button", { name: "Use the pod mapping for teams" })).toBeDisabled();
  });

  it("switch is blocked while the mapping has not been read", async () => {
    const none: AdminTeams = { ...decided, mapping: { ...TEAMS.mapping, configured: false, status: "off", last_good_at: null, read_at: null } };
    renderApp("/admin?tab=teams", { api: fakeApi({ ...admin, admin_teams: () => none }) });
    expect(await screen.findByTestId("flip-blocked")).toHaveTextContent("The pod mapping has not been read yet.");
    expect(screen.queryByTestId("unmapped-people")).toBeNull();
  });

  it("switch confirm shows the preview numbers, sends p_expect_leads and applies the rest in batches", async () => {
    const sent: object[] = [];
    let left = 2;
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => decided,
        admin_set_team_source: (a) => {
          sent.push(a);
          return { ok: true, changed: true, from: "hr", source: "pod", team_source: "pod", people_changed: 11, leads_changing: 312, applied: 100, remaining: 212 };
        },
        admin_apply_teams: (a) => {
          sent.push(a);
          left -= 1;
          return { ok: true, team_source: "pod", people_changed: 0, applied: 106, remaining: left ? 106 : 0 };
        },
      }),
    });
    expect(await screen.findByTestId("teams-preview")).toHaveTextContent(
      "312 leads would change manager: 40 gain one, 25 lose theirs and are then seen only by their owner, leadership and admin, 247 move to another manager. 11 active people would have a different manager.",
    );
    expect(screen.getByTestId("teams-preview-table")).toHaveTextContent("Synthetic Manager 01");
    fireEvent.click(screen.getByRole("button", { name: "Use the pod mapping for teams" }));
    const confirm = screen.getByTestId("flip-confirm");
    expect(confirm).toHaveTextContent("Use the pod mapping for teams?");
    expect(confirm).toHaveTextContent("312 leads change manager at once. Pods on the leads list and the lead page follow at the next data refresh.");
    const go = within(confirm).getByRole("button", { name: "Use the pod mapping" });
    const typed = within(confirm).getByLabelText("Type the number of leads that change manager (312) to confirm");
    expect(go).toBeDisabled();
    fireEvent.change(typed, { target: { value: "311" } });
    expect(go).toBeDisabled();
    expect(sent).toEqual([]);
    fireEvent.change(typed, { target: { value: "312" } });
    expect(go).toBeEnabled();
    fireEvent.click(go);
    expect(await screen.findByText("Teams now come from the pod mapping. 312 leads change manager.")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("teams-applying")).toHaveTextContent("Every lead now has its team's manager."));
    expect(sent).toEqual([
      { p_source: "pod", p_expect_leads: 312, p_batch: 5000 },
      { p_batch: 5000 },
      { p_batch: 5000 },
    ]);
  });

  it("continues an apply under way after a reload", async () => {
    let calls = 0;
    const pending: AdminTeams = { ...decided, team_source: "pod", apply: { pending: true, since: "2026-12-09T08:00:00Z", remaining: 900 }, warnings: { ...decided.warnings, out_of_step: 900 } };
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => (calls ? { ...pending, apply: { pending: false, since: null, remaining: 0 } } : pending),
        admin_apply_teams: () => {
          calls += 1;
          return { ok: true, team_source: "pod", people_changed: 0, applied: 900, remaining: 0 };
        },
      }),
    });
    await waitFor(() => expect(calls).toBe(1));
    expect(await screen.findByTestId("teams-applying")).toHaveTextContent("Every lead now has its team's manager.");
  });

  it.each([
    ["preview_stale", "The numbers changed since this page loaded. Check them again and confirm."],
    ["sync_running", "A data refresh is writing now (it holds teams while it writes, usually a few minutes). Try again when it ends."],
    ["admin_busy", "Another admin is changing teams right now. Try again in a moment."],
  ])("%s shows its message", async (detail, text) => {
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => decided,
        admin_set_team_source: () => {
          throw new AppError("invalid_state", { code: "invalid_state", detail });
        },
      }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Use the pod mapping for teams" }));
    const confirm = screen.getByTestId("flip-confirm");
    fireEvent.change(within(confirm).getByRole("textbox"), { target: { value: "312" } });
    fireEvent.click(within(confirm).getByRole("button", { name: "Use the pod mapping" }));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("an active PA as leader is refused with the reason", async () => {
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => TEAMS,
        admin_decide_pod: () => {
          throw new AppError("invalid_input", { code: "invalid_argument", detail: "leader_not_manager" });
        },
      }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Decide the leader of Pod Alpha" }));
    fireEvent.click(within(screen.getByTestId("pod-form")).getByRole("button", { name: "Save" }));
    fireEvent.click(within(screen.getByTestId("pod-confirm")).getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Only an active manager in HR can lead a pod.")).toBeInTheDocument();
  });

  it("a decision in HR mode never starts the apply, even when leads are out of step", async () => {
    const calls: string[] = [];
    const api = fakeApi({
      ...admin,
      admin_teams: () => ({ ...TEAMS, warnings: { ...TEAMS.warnings, out_of_step: 3 } }),
      admin_decide_pod: () => ({ ok: true, pod: "Pod Alpha", decision: "leader", person_id: 41, team_source: "hr", people_changed: 0, leads_changed: 0, applied: 0, remaining: 3 }),
      admin_apply_teams: () => {
        calls.push("apply");
        return { ok: true, team_source: "hr", people_changed: 0, applied: 3, remaining: 0 };
      },
    });
    renderApp("/admin?tab=teams", { api });
    fireEvent.click(await screen.findByRole("button", { name: "Decide the leader of Pod Alpha" }));
    fireEvent.click(within(screen.getByTestId("pod-form")).getByRole("button", { name: "Save" }));
    fireEvent.click(within(screen.getByTestId("pod-confirm")).getByRole("button", { name: "Save" }));
    expect(await screen.findByText("Synthetic Manager 01 now leads Pod Alpha.")).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(calls).toEqual([]);
    expect(screen.getByTestId("apply-now")).toHaveTextContent("3 leads do not have their team’s manager.");
  });

  it("Apply now says how many leads change and moves them only after confirming", async () => {
    let applied = 0;
    renderApp("/admin?tab=teams", {
      api: fakeApi({
        ...admin,
        admin_teams: () => (applied ? decided : { ...decided, warnings: { ...decided.warnings, out_of_step: 7 } }),
        admin_apply_teams: () => {
          applied += 1;
          return { ok: true, team_source: "hr", people_changed: 0, applied: 7, remaining: 0 };
        },
      }),
    });
    fireEvent.click(within(await screen.findByTestId("apply-now")).getByRole("button", { name: "Apply now" }));
    const confirm = screen.getByTestId("apply-now-confirm");
    expect(confirm).toHaveTextContent("Move 7 leads to their team's manager now?");
    expect(applied).toBe(0);
    fireEvent.click(within(confirm).getByRole("button", { name: "Apply now" }));
    await waitFor(() => expect(applied).toBe(1));
    expect(await screen.findByText("7 leads moved to their team's manager.")).toBeInTheDocument();
    expect(applied).toBe(1);
  });
});
