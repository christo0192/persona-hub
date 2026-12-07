import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { Me, OpsStatus, ProgramFact } from "../../api/types";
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

const as = (role: Me["role"]): Record<string, () => unknown> => ({ me: () => ({ ...ME, role, scope: "all", person_id: null }) });

const FACT: ProgramFact = {
  fact_id: 41,
  topic: "fee_plan",
  text: "Synthetic fact draft.",
  value: null,
  valid_from: "2026-12-01T00:00:00Z",
  valid_to: null,
  approved_by: null,
  approved_at: null,
  version: 2,
  state: "draft",
};

const adminFakes = {
  admin_list_leadership: () => [{ email: "synthetic.leader001@example.test", added_by: "seed", added_at: "2026-12-01T06:00:00Z", note: null }],
  admin_list_program_facts: () => [FACT],
  admin_list_playbook_snippets: () => [],
  admin_access_log: () => ({ rows: [], next_cursor: null }),
};

describe("Admin by role", () => {
  it("shows leadership only the sections leadership may use", async () => {
    renderApp("/admin", { api: fakeApi({ ...as("leadership"), ...adminFakes }) });
    const tabs = await screen.findByRole("tablist", { name: "Admin sections" });
    expect(within(tabs).getAllByRole("tab").map((t) => t.textContent)).toEqual(["Leadership access", "Program facts", "Playbook snippets", "Access log"]);
    expect(await screen.findByText("synthetic.leader001@example.test")).toBeInTheDocument();
  });

  it("ignores an admin-only ?tab= for leadership", async () => {
    const api = fakeApi({ ...as("leadership"), ...adminFakes });
    renderApp("/admin?tab=people", { api });
    expect(await screen.findByTestId("admin-leadership")).toBeInTheDocument();
    expect(api.calls).not.toContain("admin_list_users");
    expect(api.calls).not.toContain("admin_list_people");
  });

  it("shows admins every section", async () => {
    renderApp("/admin", { api: fakeApi({ ...as("admin"), ...adminFakes }) });
    const tabs = await screen.findByRole("tablist", { name: "Admin sections" });
    expect(within(tabs).getAllByRole("tab")).toHaveLength(7);
  });

  it("refuses PAs and managers with a clear page", async () => {
    renderApp("/admin", { api: fakeApi({ ...as("pa") }) });
    expect(await screen.findByTestId("area-denied")).toHaveTextContent("Admin is open to leadership and admins only.");
    renderApp("/ops", { api: fakeApi({ ...as("manager") }) });
    expect(await screen.findAllByTestId("area-denied")).not.toHaveLength(0);
  });

  it("asks inside the page before approving a draft fact, and says what happened", async () => {
    let approved = 0;
    renderApp("/admin?tab=facts", {
      api: fakeApi({
        ...as("leadership"),
        ...adminFakes,
        admin_set_program_fact_state: (a) => {
          approved += 1;
          expect(a).toEqual({ p_fact_id: 41, p_action: "approve" });
          return { ok: true, fact_id: 41, state: "current", retired_previous: 1 };
        },
      }),
    });
    fireEvent.click(await screen.findByRole("button", { name: "Approve fee_plan version 2" }));
    const confirm = screen.getByTestId("confirm");
    expect(confirm).toHaveTextContent("Approve fee_plan version 2?");
    expect(approved).toBe(0);
    fireEvent.click(within(confirm).getByRole("button", { name: "Approve" }));
    expect(await screen.findByTestId("write-result")).toHaveTextContent("fee_plan version 2 is now current.");
    expect(approved).toBe(1);
  });

  it("disables writes in maintenance", async () => {
    renderApp("/admin?tab=facts", { api: fakeApi({ me: () => ({ ...ME, role: "admin", scope: "all", maintenance: true }), ...adminFakes }) });
    await waitFor(() => expect(screen.getByRole("button", { name: "Approve fee_plan version 2" })).toBeDisabled());
    expect(screen.getByRole("button", { name: "Save as draft" })).toBeDisabled();
  });
});

const OPS: OpsStatus = {
  server_time: "2026-12-02T08:00:00Z",
  today: "2026-12-02",
  lanes: [{ lane: "facts", last_ok_at: "2026-12-02T07:30:00Z", age_minutes: 30, last_status: "ok", last_started_at: null, last_finished_at: null, running: false }],
  runs: [],
  sync_state: [],
  model: { paused: true, paused_until: "2026-12-02T10:00:00Z", health: null },
  queue: {
    by_state: { queued: 4, running: 0, delayed: 2, done: 30, failed: 1, skipped: 0 },
    by_priority_waiting: { "1": 3, "2": 2, "3": 1 },
    oldest_waiting_at: null,
    waiting_over_2h: 1,
    done_last_24h: 30,
    failed_last_24h: 1,
  },
  failed_jobs: [],
  transcripts: { by_state: {}, seen_last_24h: 0, closed_last_24h: [] },
  calls: { logged: 0, waiting_transcript: 0, analysing: 0, ready: 0, no_transcript: 0, not_eligible: 0, failed: 0 },
  daily: [],
};

describe("Ops", () => {
  it("shows the queue and the pause, and resumes only after confirming", async () => {
    let resumed = 0;
    renderApp("/ops", {
      api: fakeApi({
        ...as("admin"),
        admin_ops_status: () => OPS,
        admin_resume_queue: () => {
          resumed += 1;
          return { ok: true, was_paused_until: OPS.model.paused_until, released: 2 };
        },
      }),
    });
    expect(await screen.findByTestId("ops-waiting-value")).toHaveTextContent("6");
    expect(screen.getByTestId("ops-model-state")).toHaveTextContent("Paused until 2 Dec, 15:30");
    fireEvent.click(screen.getByRole("button", { name: "Resume queue" }));
    expect(resumed).toBe(0);
    fireEvent.click(within(screen.getByTestId("confirm")).getByRole("button", { name: "Resume queue" }));
    expect(await screen.findByTestId("write-result")).toHaveTextContent("Queue resumed. 2 delayed jobs are back in the queue.");
    expect(resumed).toBe(1);
  });

  it("shows the weekly limit floor near the model and keeps kept-state rows out of the watermarks", async () => {
    const row = (lane: string, source: string, detail: OpsStatus["sync_state"][number]["detail"], watermark: string | null = null) => ({
      lane,
      source,
      watermark,
      updated_at: "2026-12-02T07:59:00Z",
      age_minutes: 1,
      detail,
    });
    const ops: OpsStatus = {
      ...OPS,
      model: { paused: false, paused_until: null, health: null },
      sync_state: [
        row("analysis", "model_limit", {
          floor_pct: 33,
          left_pct: 31.5,
          used_pct: 68.5,
          resets_at: "2026-12-09T04:00:00Z",
          read_at: "2026-12-02T07:58:00Z",
          stopped: true,
          stopped_until: "2026-12-09T04:01:00Z",
        }),
        row("facts", "bq_day", { day: "2026-12-02" }),
        row("facts", "calls", {}, "2026-12-02T07:30:00Z"),
        row("facts", "schedule", { times: ["08:00"] }),
      ],
    };
    renderApp("/ops", { api: fakeApi({ ...as("admin"), admin_ops_status: () => ops }) });
    const line = await screen.findByTestId("ops-model-limit");
    expect(line).toHaveTextContent("Model weekly limit: 31.5% left, floor 33%, resets 9 Dec, 09:30; stopped until 9 Dec, 09:31");
    expect(line).toHaveTextContent("HUB_MODEL_WEEKLY_MIN_LEFT_PCT");
    const rows = within(screen.getByTestId("ops-sync")).getAllByRole("row");
    expect(rows).toHaveLength(2); // the header and facts, calls
    expect(screen.getByTestId("ops-sync")).not.toHaveTextContent(/model_limit|bq_day|schedule/);
  });
});
