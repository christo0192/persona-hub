import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { LeadFilterOptions, ListLeadsArgs, ListLeadsResult } from "../../api/types";
import { EMPTY_LIST, ME, fakeApi, renderApp } from "../../test/fakes";

beforeAll(() => {
  // jsdom has no matchMedia or scrollTo.
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

// Invented options in the API's shape.
const OPTIONS: LeadFilterOptions = {
  today: "2026-12-02",
  total: 140,
  default_buckets: ["dcd", "fu", "int", "ni"],
  buckets: [
    { bucket: "dcd", leads: 40, statuses: [{ status: "Status A", leads: 40 }] },
    { bucket: "fu", leads: 50, statuses: [{ status: "Status B1", leads: 30 }, { status: "Status B2", leads: 20 }] },
    { bucket: "int", leads: 30, statuses: [{ status: "Status C1", leads: 30 }] },
    { bucket: "ni", leads: 11, statuses: [{ status: "Status D1", leads: 11 }] },
    { bucket: "other", leads: 9, statuses: [{ status: "Status E1", leads: 9 }] },
  ],
  stages: [
    { stage: "overdue", leads: 3 },
    { stage: "going_quiet", leads: 12 },
  ],
  todo: [
    { todo: "today", leads: 19 },
    { todo: "promise", leads: 4 },
  ],
  personas: [{ code: "P02", name: "Synthetic persona 02", kind: "persona", leads: 12 }],
  enrolled: { yes: 9, no: 131 },
  prior_customer: { yes: 2, no: 138 },
  people_filters: "none",
  pod: null,
  pods: null,
  pas: null,
};

const ROW = {
  lead_id: "SYN-000101",
  persona_code: "P02",
  persona_suggested: null,
  enrolled: false,
  prior_customer: false,
  lead_status: "Status B1",
  status_bucket: "fu" as const,
  stage: "followup" as const,
  calls: 3,
  connected_calls: 2,
  role_domain: "Invented role",
  experience_band: "3 to 5 years",
  city: "Invented city",
  owner_person_id: 13,
  owner_name: "Synthetic Advisor 001",
  entry_date: "2026-11-01",
  sale_date: null,
  first_call_at: "2026-11-02T06:00:00Z",
  last_call_at: "2026-11-28T06:00:00Z",
  last_connected_at: "2026-11-28T06:00:00Z",
  channel: null,
  course: null,
  pod: "Pod Alpha",
  objection_count: 0,
  objection_themes: [],
  open_promises: 0,
  promise_due: null,
  promise_state: null,
  followup_on: null,
  todo_state: "going_quiet" as const,
  todo_reason: "going_quiet" as const,
};

function setup(role: "pa" | "manager" = "pa", options: Partial<LeadFilterOptions> = {}) {
  const requests: ListLeadsArgs[] = [];
  const api = fakeApi({
    me: () => ({ ...ME, role }),
    lead_filter_options: () => ({ ...OPTIONS, ...options }),
    list_leads: (args) => {
      const a = args as ListLeadsArgs;
      requests.push(a);
      return (a.p_size ?? 0) === 50 ? ({ ...EMPTY_LIST, rows: [ROW], total: 1 } satisfies ListLeadsResult) : EMPTY_LIST;
    },
  });
  return { api, requests };
}

const pageRequests = (r: ListLeadsArgs[]) => r.filter((a) => a.p_size === 50);

describe("Leads screen", () => {
  it("sends the URL's filters to list_leads and the match count comes back", async () => {
    const { api, requests } = setup();
    renderApp("/leads?stages=going_quiet&todo=today", { api });
    expect(await screen.findByTestId("leads-table")).toBeInTheDocument();
    expect(pageRequests(requests).at(-1)).toEqual({
      p_filters: { stages: ["going_quiet"], todo: "today" },
      p_sort: "priority",
      p_cursor: null,
      p_size: 50,
    });
    expect(screen.getByTestId("match-line")).toHaveTextContent("1 lead matches these filters");
    expect(screen.getByRole("button", { name: "Clear filters" })).toBeInTheDocument();
  });

  it("changing a filter changes the request; a PA gets no people filters", async () => {
    const { api, requests } = setup();
    renderApp("/leads", { api });
    await screen.findByTestId("leads-table");
    expect(screen.queryByLabelText("PA")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Pod")).not.toBeInTheDocument();
    fireEvent.change(await screen.findByLabelText("Stage"), { target: { value: "overdue" } });
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ stages: ["overdue"] }));
    fireEvent.change(screen.getByLabelText("Persona"), { target: { value: "P02" } });
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ stages: ["overdue"], personas: ["P02"] }));
  });

  it("the Lead status panel sends buckets, then exact statuses", async () => {
    const { api, requests } = setup();
    renderApp("/leads", { api });
    await screen.findByTestId("leads-table");
    fireEvent.click(screen.getByRole("button", { name: /Lead status/ }));
    const panel = screen.getByRole("group", { name: "Lead status" });
    fireEvent.click(within(panel).getByLabelText(/^Other statuses/));
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["dcd", "fu", "int", "ni"] }));
    fireEvent.click(within(screen.getByRole("group", { name: "Lead status" })).getByLabelText(/^Status B2/));
    await waitFor(() =>
      expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ statuses: ["Status A", "Status B1", "Status C1", "Status D1"] }),
    );
  });

  it("Clear in the panel shows a message instead of calling the API", async () => {
    const { api, requests } = setup();
    renderApp("/leads", { api });
    await screen.findByTestId("leads-table");
    const before = pageRequests(requests).length;
    fireEvent.click(screen.getByRole("button", { name: /Lead status/ }));
    fireEvent.click(within(screen.getByRole("group", { name: "Lead status" })).getByRole("button", { name: "Clear" }));
    expect(await screen.findByRole("heading", { name: "No lead status is checked" })).toBeInTheDocument();
    expect(pageRequests(requests).length).toBe(before);
  });

  it("a manager gets one PA dropdown", async () => {
    const { api } = setup("manager", { people_filters: "pa", pas: [{ person_id: 13, name: "Synthetic Advisor 001", pod: "Pod Alpha", leads: 31 }] });
    renderApp("/leads", { api });
    await screen.findByTestId("leads-table");
    expect(await screen.findByLabelText("PA")).toBeInTheDocument();
    expect(screen.queryByLabelText("Pod")).not.toBeInTheDocument();
  });
});

describe("My leads screen", () => {
  it("always asks for the default buckets", async () => {
    const { api, requests } = setup();
    renderApp("/my-leads", { api });
    await screen.findByTestId("leads-table");
    expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["dcd", "fu", "int", "ni"] });
    // the tree offers only those buckets
    fireEvent.click(screen.getByRole("button", { name: /Lead status/ }));
    expect(within(screen.getByRole("group", { name: "Lead status" })).queryByLabelText(/^Other statuses/)).not.toBeInTheDocument();
  });
});

// My leads stays one list (owner decision): a status filter that starts on "All", Not interested included.
describe("My leads: the status filter", () => {
  /** list_leads in the API's shape: `n` invented rows for the bucket asked for alone, paged by 50. */
  function listFor(counts: Partial<Record<string, number>>, requests: ListLeadsArgs[]) {
    return (args: object) => {
      const a = args as ListLeadsArgs;
      requests.push(a);
      const b = a.p_filters?.buckets;
      const n = b?.length === 1 ? (counts[b[0] as string] ?? 0) : (counts.all ?? 1);
      const from = a.p_cursor ? Number(a.p_cursor) : 0;
      const rows = Array.from({ length: Math.max(0, Math.min(50, n - from)) }, (_, i) => ({ ...ROW, lead_id: `SYN-${String(from + i).padStart(6, "0")}` }));
      return { rows, next_cursor: from + 50 < n ? String(from + 50) : null, total: n, today: "2026-12-02" } satisfies ListLeadsResult;
    };
  }

  function open(path: string, counts: Partial<Record<string, number>> = { all: 1, ni: 11 }) {
    const requests: ListLeadsArgs[] = [];
    const api = fakeApi({ lead_filter_options: () => OPTIONS, list_leads: listFor(counts, requests) });
    const { router } = renderApp(path, { api });
    return { requests, router };
  }

  const statusButton = () => screen.getByRole("button", { name: /^Lead status:/ });

  async function chooseOnly(label: RegExp) {
    fireEvent.click(statusButton());
    const panel = screen.getByRole("group", { name: "Lead status" });
    fireEvent.click(within(panel).getByRole("button", { name: "Clear" }));
    fireEvent.click(within(screen.getByRole("group", { name: "Lead status" })).getByLabelText(label));
  }

  it("is labelled, starts on All, and All covers the four statuses, Not interested included", async () => {
    const { requests } = open("/my-leads");
    await screen.findByTestId("leads-table");
    expect(statusButton()).toHaveAccessibleName("Lead status: All");
    expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["dcd", "fu", "int", "ni"] });
    expect(screen.getByTestId("match-line")).toHaveTextContent("No filters: all 1 lead");
  });

  it("shows each status in plain words with its count, and no Other on My leads", async () => {
    open("/my-leads");
    await screen.findByTestId("leads-table");
    fireEvent.click(statusButton());
    const panel = screen.getByRole("group", { name: "Lead status" });
    for (const name of ["Discovery call done 40", "Follow up 50", "Interested 30", "Not interested 11"]) {
      expect(within(panel).getByRole("checkbox", { name })).toBeChecked();
    }
    expect(within(panel).queryByLabelText(/^Other/)).not.toBeInTheDocument();
  });

  it("keeps the chosen status in the address and names it on the button", async () => {
    const { requests, router } = open("/my-leads");
    await screen.findByTestId("leads-table");
    await chooseOnly(/^Not interested/);
    await waitFor(() => expect(router.state.location.search).toBe("?buckets=ni"));
    expect(router.state.location.pathname).toBe("/my-leads");
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["ni"] }));
    expect(statusButton()).toHaveAccessibleName("Lead status: Not interested");
  });

  it("a reload or a shared link shows the same list, and the count matches the rows listed", async () => {
    const { requests } = open("/my-leads?buckets=ni");
    await screen.findByTestId("leads-table");
    expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["ni"] });
    expect(statusButton()).toHaveAccessibleName("Lead status: Not interested");
    expect(screen.getByTestId("match-line")).toHaveTextContent("11 leads match these filters");
    expect(screen.getByText("Showing 11 of 11 leads")).toBeInTheDocument();
    fireEvent.click(statusButton());
    expect(within(screen.getByRole("group", { name: "Lead status" })).getByRole("checkbox", { name: "Not interested 11" })).toBeChecked();
  });

  it("starts again from the first page when the status changes", async () => {
    const { requests } = open("/my-leads", { all: 70, ni: 11 });
    await screen.findByTestId("leads-table");
    fireEvent.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_cursor).toBe("50"));
    await chooseOnly(/^Not interested/);
    await waitFor(() => expect(pageRequests(requests).at(-1)).toMatchObject({ p_filters: { buckets: ["ni"] }, p_cursor: null }));
    expect(await screen.findByText("Showing 11 of 11 leads")).toBeInTheDocument();
  });

  it("the empty state names the chosen status and offers every status again", async () => {
    const { router, requests } = open("/my-leads?buckets=ni", { all: 1, ni: 0 });
    expect(await screen.findByRole("heading", { name: "No leads with the status Not interested" })).toBeInTheDocument();
    expect(screen.getByText("Choose another status, or show every status, to see more leads.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Show every status" }));
    await waitFor(() => expect(router.state.location.search).toBe(""));
    await waitFor(() => expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["dcd", "fu", "int", "ni"] }));
  });

  it("the empty state says when other filters narrow it too", async () => {
    open("/my-leads?buckets=fu&buckets=int&todo=today", { all: 0 });
    expect(await screen.findByRole("heading", { name: "No leads with the status Follow up or Interested" })).toBeInTheDocument();
    expect(screen.getByText(/Other filters are on too/)).toBeInTheDocument();
  });

  it("works by keyboard: a real button that Escape closes, giving focus back", async () => {
    open("/my-leads");
    await screen.findByTestId("leads-table");
    const button = statusButton();
    expect(button.tagName).toBe("BUTTON");
    button.focus();
    fireEvent.click(button); // Enter or Space on a native button
    expect(button).toHaveAttribute("aria-expanded", "true");
    const boxes = within(screen.getByRole("group", { name: "Lead status" })).getAllByRole("checkbox");
    expect(boxes.every((b) => b.tagName === "INPUT" && !b.hasAttribute("tabindex"))).toBe(true);
    fireEvent.keyDown(document, { key: "Escape" });
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(document.activeElement).toBe(button);
  });

  it("never widens an advisor's scope: people filters in the address are dropped", async () => {
    const { requests } = open("/my-leads?pa=7&pod=Pod%20Alpha&buckets=ni");
    await screen.findByTestId("leads-table");
    expect(pageRequests(requests).at(-1)?.p_filters).toEqual({ buckets: ["ni"] });
  });
});
