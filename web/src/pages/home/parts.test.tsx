import { render, screen, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, describe, expect, it } from "vitest";
import { parseLeadsSearch } from "../../lib/leadsLink";
import { HOME_BREAKDOWN_TEAMS, HOME_OWNERS, HOME_OWNERS_OLD, HOME_PODS, HOME_PODS_OLD } from "../../test/homeFixtures";
import { ME, fakeApi, renderApp } from "../../test/fakes";
import { OwnersTable, PodsTable } from "./parts";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

function inRouter(ui: ReactNode) {
  return render(<MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>{ui}</MemoryRouter>);
}

const headers = (table: HTMLElement) => within(table).getAllByRole("columnheader").map((h) => h.textContent);
/** The cell under a header, in the row whose first cell has this text. */
function cell(table: HTMLElement, rowText: string, header: string): HTMLElement {
  const i = headers(table).indexOf(header);
  const row = within(table)
    .getAllByRole("row")
    .slice(1)
    .find((r) => r.firstElementChild?.textContent === rowText);
  if (!row || i < 0) throw new Error(`no cell ${rowText} / ${header}`);
  return row.children[i] as HTMLElement;
}

describe("Pods table: DCD column", () => {
  it("sits just before Ready to enrol, named Discovery call done", () => {
    inRouter(<PodsTable rows={HOME_PODS} monthStart="2026-12-01" />);
    const table = screen.getByTestId("pods-table");
    expect(headers(table)).toEqual(["Pod", "PAs", "Leads", "Working leads", "Calls today", "Promises due", "Going quiet", "DCD", "Ready to enrol", "Enrolled in December"]);
    const th = within(table).getByRole("columnheader", { name: "Discovery call done" });
    expect(th).toHaveTextContent("DCD");
    expect(th).toHaveAttribute("title", "Discovery call done");
    expect(th).toHaveClass("num");
    // headers of two or more words may take two lines in a narrow card, so the ten columns fit
    const wrap = within(table).getAllByRole("columnheader").filter((h) => h.classList.contains("c-wrap")).map((h) => h.textContent);
    expect(wrap).toEqual(["Working leads", "Calls today", "Promises due", "Going quiet", "Ready to enrol", "Enrolled in December"]);
  });

  it("links each pod's figure to Leads with that pod and only the dcd bucket", () => {
    inRouter(<PodsTable rows={HOME_PODS} monthStart="2026-12-01" />);
    const table = screen.getByTestId("pods-table");
    const link = within(cell(table, "Pod North", "DCD")).getByRole("link", { name: "1234 leads in Discovery call done in Pod North" });
    expect(link).toHaveTextContent("1,234");
    expect(link).toHaveClass("lk", "num");
    const href = link.getAttribute("href")!;
    expect(href).toBe("/leads?buckets=dcd&pod=Pod+North");
    expect(parseLeadsSearch(href.slice("/leads".length)).filters).toEqual({ buckets: ["dcd"], pod: "Pod North" });
    // the same pattern as Working leads beside it
    expect(within(cell(table, "Pod North", "Working leads")).getByRole("link")).toHaveAttribute("aria-label", "310 working leads in Pod North");
  });

  it("shows a muted 0 without a link, and the No pod row's figure without a link, like its neighbours", () => {
    inRouter(<PodsTable rows={HOME_PODS} monthStart="2026-12-01" />);
    const table = screen.getByTestId("pods-table");
    const zero = cell(table, "Pod South", "DCD");
    expect(zero).toHaveTextContent("0");
    expect(within(zero).queryByRole("link")).toBeNull();
    expect(zero.querySelector(".zero")).not.toBeNull();
    const none = cell(table, "No pod", "DCD");
    expect(none).toHaveTextContent("4");
    expect(within(none).queryByRole("link")).toBeNull();
    expect(within(cell(table, "No pod", "Working leads")).queryByRole("link")).toBeNull();
  });

  it("says Not known, without a link, when the server does not send the count", () => {
    inRouter(<PodsTable rows={HOME_PODS_OLD} monthStart="2026-12-01" />);
    const table = screen.getByTestId("pods-table");
    for (const pod of ["Pod North", "Pod South", "No pod"]) {
      const c = cell(table, pod, "DCD");
      expect(c).toHaveTextContent(/^Not known$/);
      expect(within(c).queryByRole("link")).toBeNull();
      expect(c.querySelector(".muted")).not.toBeNull();
    }
    expect(within(cell(table, "Pod North", "Working leads")).getByRole("link")).toHaveTextContent("310");
  });
});

describe("PAs table: DCD column", () => {
  it("sits just before Ready to enrol and links each advisor's figure to their dcd leads", () => {
    inRouter(<OwnersTable rows={HOME_OWNERS} monthStart="2026-12-01" myPersonId={19} />);
    const table = screen.getByTestId("owners-table");
    expect(headers(table)).toEqual(["PA", "Leads", "Working leads", "Calls today", "Promises due", "Going quiet", "DCD", "Ready to enrol", "Enrolled in December"]);
    expect(within(table).getByRole("columnheader", { name: "Discovery call done" })).toHaveAttribute("title", "Discovery call done");
    const link = within(cell(table, "Advisor 12", "DCD")).getByRole("link", { name: "12 leads in Discovery call done for Advisor 12" });
    expect(link).toHaveAttribute("href", "/leads?buckets=dcd&pa=12");
    expect(within(cell(table, "Advisor 19 (you)", "DCD")).queryByRole("link")).toBeNull();
    // the unmatched-owner row has no advisor to filter on, so no link (as Working leads)
    const unmatched = cell(table, "Owner not matched", "DCD");
    expect(unmatched).toHaveTextContent("3");
    expect(within(unmatched).queryByRole("link")).toBeNull();
  });

  it("says Not known when the server does not send the count", () => {
    inRouter(<OwnersTable rows={HOME_OWNERS_OLD} monthStart="2026-12-01" myPersonId={null} />);
    const table = screen.getByTestId("owners-table");
    expect(cell(table, "Advisor 12", "DCD")).toHaveTextContent(/^Not known$/);
    expect(within(cell(table, "Advisor 12", "DCD")).queryByRole("link")).toBeNull();
  });
});

describe("Home: the leadership Pods table", () => {
  it("shows DCD from home_breakdown", async () => {
    const leader = { ...ME, role: "leadership" as const, scope: "all" as const, person_id: null, manager: null };
    renderApp("/", { api: fakeApi({ me: () => leader, home_breakdown: () => HOME_BREAKDOWN_TEAMS }) });
    const table = await screen.findByTestId("pods-table");
    expect(within(table).getByRole("link", { name: "1234 leads in Discovery call done in Pod North" })).toHaveAttribute("href", "/leads?buckets=dcd&pod=Pod+North");
  });
});
