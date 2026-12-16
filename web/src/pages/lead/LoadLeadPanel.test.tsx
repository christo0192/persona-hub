import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import { AppError } from "../../api/errors";
import { NOT_AVAILABLE_TITLE, OFFER_BODY } from "../../api/leadLoad";
import type { LeadLoadPollResult, LeadLoadStatus, OpenLead } from "../../api/types";
import { fakeApi, renderApp } from "../../test/fakes";
import { emptyLead } from "../../test/leadFixtures";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

const ID = "81000000011";
const OPEN: LeadLoadStatus = { available: true, reason: null, opens_at: null };
const notFound = () => Promise.reject(new AppError("not_found"));

function loaded(): OpenLead {
  const data = emptyLead();
  return { ...data, lead: { ...data.lead, lead_id: ID } };
}

describe("the lead-not-found page", () => {
  it("keeps its plain words when loading is off for the person or the status cannot be read", async () => {
    for (const status of [() => ({ available: false, reason: "role", opens_at: null }), () => ({ available: false, reason: "off", opens_at: null }), undefined]) {
      const api = fakeApi({ open_lead: notFound, ...(status ? { lead_load_status: status } : {}) });
      const { unmount } = renderApp(`/leads/${ID}`, { api });
      const page = await screen.findByTestId("lead-not-found");
      await waitFor(() => expect(api.calls).toContain("lead_load_status"));
      expect(page).toHaveTextContent("it returns after its next call, form or sale");
      expect(screen.queryByTestId("load-lead")).not.toBeInTheDocument();
      unmount();
    }
  });

  it("never asks for an id that is not of the loadable shape", async () => {
    const api = fakeApi({ open_lead: notFound, lead_load_status: () => OPEN });
    renderApp("/leads/SYN-999999", { api });
    expect(await screen.findByTestId("lead-not-found")).toHaveTextContent("Lead not found");
    expect(api.calls).not.toContain("lead_load_status");
  });

  it("offers the load, then says the same thing for every lead that is not there", async () => {
    const asked: object[] = [];
    const api = fakeApi({
      open_lead: notFound,
      lead_load_status: () => OPEN,
      lead_load_ask: (a) => {
        asked.push(a);
        return { request_id: 5, state: "queued", status: OPEN };
      },
      lead_load_poll: (): LeadLoadPollResult => ({ state: "not_available" }),
    });
    renderApp(`/leads/${ID}`, { api });
    const panel = await screen.findByTestId("load-lead-panel");
    expect(panel).toHaveTextContent(OFFER_BODY);
    expect(panel).not.toHaveTextContent("it returns after its next call");
    const button = within(panel).getByRole("button", { name: "Load this lead" });
    button.focus();
    fireEvent.click(button);
    expect(await screen.findByText(NOT_AVAILABLE_TITLE)).toBeInTheDocument();
    // the final answer takes focus to its heading
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole("heading", { name: NOT_AVAILABLE_TITLE })));
    expect(screen.getByTestId("load-lead-panel")).toHaveTextContent("it was never in this dashboard");
    expect(asked).toHaveLength(1);
    expect(asked[0]).toMatchObject({ p_lead_id: ID });
  });

  it("keeps focus on the same button while the request loads", async () => {
    const api = fakeApi({
      open_lead: notFound,
      lead_load_status: () => OPEN,
      lead_load_ask: () => ({ request_id: 7, state: "queued", status: OPEN }),
      lead_load_poll: (): LeadLoadPollResult => ({ state: "loading" }),
    });
    renderApp(`/leads/${ID}`, { api });
    const button = await screen.findByRole("button", { name: "Load this lead" });
    button.focus();
    fireEvent.click(button);
    expect(await screen.findByText(`Loading lead ${ID}`)).toBeInTheDocument();
    await waitFor(() => expect(button).toHaveAttribute("aria-disabled", "true"));
    expect(button).toHaveTextContent("Loading");
    expect(document.activeElement).toBe(button);
  });

  it("opens the loaded lead in place with its line above it", async () => {
    let stored = false;
    const api = fakeApi({
      open_lead: () => (stored ? loaded() : notFound()),
      lead_load_status: () => OPEN,
      lead_load_ask: () => ({ request_id: 6, state: "queued", status: OPEN }),
      lead_load_poll: (): LeadLoadPollResult => {
        stored = true;
        return { state: "ready", analysis: "none" };
      },
    });
    renderApp(`/leads/${ID}`, { api });
    fireEvent.click(await screen.findByRole("button", { name: "Load this lead" }));
    expect(await screen.findByText("Lead loaded")).toBeInTheDocument();
    expect(screen.getByText("This lead was never analysed; you see its facts and calls.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Open lead" }));
    expect(await screen.findByTestId("lead-loaded-note")).toHaveTextContent("This lead was never analysed");
  });

  it("answers a refused ask with the reason's words", async () => {
    const api = fakeApi({
      open_lead: notFound,
      lead_load_status: () => OPEN,
      lead_load_ask: () => ({ request_id: null, state: "refused", status: { available: false, reason: "user_day_cap", opens_at: null } }),
    });
    renderApp(`/leads/${ID}`, { api });
    fireEvent.click(await screen.findByRole("button", { name: "Load this lead" }));
    expect(await screen.findByText("Today's limit is reached")).toBeInTheDocument();
    expect(api.calls).not.toContain("lead_load_poll");
  });
});

describe("the search page", () => {
  it("offers the load for one id with no row of exactly that id", async () => {
    const api = fakeApi({ search_leads: () => ({ rows: [], next_cursor: null }), lead_load_status: () => OPEN });
    renderApp(`/search?q=${ID}`, { api });
    const panel = await screen.findByTestId("load-lead-panel");
    expect(panel).toHaveTextContent(`No leads match "${ID}"`);
    expect(within(panel).getByRole("button", { name: "Load this lead" })).toBeInTheDocument();
  });

  it("never offers it for words", async () => {
    const api = fakeApi({ search_leads: () => ({ rows: [], next_cursor: null }), lead_load_status: () => OPEN });
    renderApp("/search?q=brochure", { api });
    expect(await screen.findByText('No leads match "brochure"')).toBeInTheDocument();
    expect(screen.queryByTestId("load-lead-panel")).not.toBeInTheDocument();
    expect(api.calls).not.toContain("lead_load_status");
  });
});
