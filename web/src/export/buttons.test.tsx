// The two "Export to Excel" buttons on their real pages: the code loads on click, the run uses the
// page's filters (Leads) or the page's lead (lead page), and the file is handed to the browser.
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { ExportLeadRow, LeadFilterOptions } from "../api/types";
import { ENTRY_DATES, ENTRY_MONTH_OPTIONS } from "../test/entryFixtures";
import { EMPTY_LIST, fakeApi, renderApp } from "../test/fakes";
import { BUSY_ID, BUSY_PLAYBOOK, LABEL_ROWS, busyLead } from "../test/leadFixtures";
import { saveFile } from "./download";

vi.mock("./download", () => ({ saveFile: vi.fn() }));

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

beforeEach(() => vi.mocked(saveFile).mockClear());

const OPTIONS: LeadFilterOptions = {
  today: "2026-12-10",
  total: 3,
  default_buckets: ["dcd", "fu", "int", "ni"],
  buckets: [
    { bucket: "fu", leads: 2, statuses: [{ status: "Status B1", leads: 2 }] },
    { bucket: "int", leads: 1, statuses: [{ status: "Status C1", leads: 1 }] },
  ],
  stages: [],
  todo: [],
  personas: [],
  enrolled: { yes: 0, no: 3 },
  prior_customer: { yes: 0, no: 3 },
  people_filters: "none",
  pod: null,
  pods: null,
  pas: null,
  entry_months: ENTRY_MONTH_OPTIONS,
  entry_dates: ENTRY_DATES,
};

const exportRow = (id: string, sort_key: number): ExportLeadRow => ({
  lead_id: id,
  entry_date: "2026-11-01",
  role_domain: null,
  experience_band: null,
  city: null,
  persona_code: null,
  persona_suggested: null,
  lead_status: "Status B1",
  status_bucket: "fu",
  enrolled: false,
  prior_customer: false,
  todo_state: "on_track",
  promise_due: null,
  followup_on: null,
  last_call_at: null,
  calls: 0,
  connected_calls: 0,
  owner_name: null,
  pod: null,
  sort_key,
});

describe("Export to Excel on Leads", () => {
  it("exports the filters and sort on screen and downloads the file", async () => {
    const starts: object[] = [];
    const api = fakeApi({
      lead_filter_options: () => OPTIONS,
      list_leads: () => ({ ...EMPTY_LIST, total: 2 }),
      export_leads_start: (a) => {
        starts.push(a);
        return { ok: true, export_id: "e1", total: 2, cap: 100000, today: "2026-12-10", generated_at: "2026-12-10T09:02:00Z", page_size: 2000 };
      },
      export_leads_page: () => ({ rows: [exportRow("SYN-000102", 2), exportRow("SYN-000101", 1)], next_after: null, sent: 2, planned: 2, repeated: false }),
    });
    renderApp("/leads?buckets=fu&entry_month=m1&sort=last_call", { api });
    const card = await screen.findByTestId("leads-card");
    const button = await waitFor(() => {
      const b = card.querySelector<HTMLButtonElement>("[data-testid=export-leads] button");
      if (!b) throw new Error("no button yet");
      return b;
    });
    expect(button).toHaveTextContent("Export to Excel");
    await act(async () => fireEvent.click(button));
    await waitFor(() => expect(screen.getByTestId("export-leads-status")).toHaveTextContent("Downloaded Persona Hub leads 2026-12-10 14-32 IST.xlsx (2 leads)"));
    expect(starts).toEqual([{ p_filters: { buckets: ["fu"], entry_month: "m1" }, p_sort: "last_call" }]);
    expect(saveFile).toHaveBeenCalledTimes(1);
  });
});

describe("Export to Excel on the lead page", () => {
  it("sits in the header and exports the lead the page already has", async () => {
    const api = fakeApi({
      open_lead: () => busyLead(),
      persona_page: () => BUSY_PLAYBOOK,
      lead_activity: () => ({ rows: [], next_cursor: null }),
      export_lead_start: () => ({ export_id: "e2", today: "2026-12-10", generated_at: "2026-12-10T09:02:00Z" }),
    });
    api.select = (async () => LABEL_ROWS) as typeof api.select;
    renderApp(`/leads/${BUSY_ID}`, { api });
    await screen.findByTestId("lead-page");
    const header = document.querySelector(".ph-a")!;
    const button = header.querySelector("button")!;
    expect(button).toHaveTextContent("Export to Excel");
    await act(async () => fireEvent.click(button));
    await waitFor(() => expect(screen.getByTestId("export-lead-status")).toHaveTextContent(`Downloaded Persona Hub lead ${BUSY_ID} 2026-12-10.xlsx`));
    expect(api.calls.filter((c) => c === "open_lead")).toHaveLength(1);
    expect(api.calls).toContain("export_lead_start");
    expect(saveFile).toHaveBeenCalledTimes(1);
  });
});
