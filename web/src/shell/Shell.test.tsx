import { screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it } from "vitest";
import { AppError } from "../api/errors";
import { apiClient } from "../api/client";
import { writeGate } from "../state/writeGate";
import { FRESH, ME, fakeApi, fakeAuth, renderApp } from "../test/fakes";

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
afterEach(() => writeGate.set(false));

describe("the shell", () => {
  it("shows a PA the navigation, the profile block and the data age", async () => {
    renderApp("/my-leads");
    const profile = await screen.findByTestId("profile");
    expect(within(profile).getByText("Synthetic Advisor 001")).toBeInTheDocument();
    expect(within(profile).getByText("PA, Pod Alpha, reports to Synthetic Manager 01")).toBeInTheDocument();
    expect(within(profile).getByText("Sees own leads: 31")).toBeInTheDocument();
    expect(within(profile).getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect(within(nav).getAllByRole("link").map((a) => a.textContent)).toEqual(["Home", "My leads", "Leads", "Personas", "Recent calls"]);
    expect(within(nav).getByRole("link", { name: "My leads" })).toHaveAttribute("aria-current", "page");
    expect(await screen.findByText("Status and calls as of 14:00")).toBeInTheDocument();
    expect(screen.getByText("Calls analysed up to 14:35, 2 waiting")).toBeInTheDocument();
    expect(screen.queryByTestId("maintenance-banner")).not.toBeInTheDocument();
  });

  it("adds Admin for leadership and Admin and Ops for admins", async () => {
    renderApp("/my-leads", { api: fakeApi({ me: () => ({ ...ME, role: "leadership", name: null, scope: "all" }) }) });
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByText("Leadership")).toBeInTheDocument();
    expect(within(nav).getByRole("link", { name: "Admin" })).toBeInTheDocument();
    expect(within(nav).queryByRole("link", { name: "Ops" })).not.toBeInTheDocument();
  });

  it("gives admins Ops, and refuses Ops to leadership with a clear page", async () => {
    renderApp("/ops", { api: fakeApi({ me: () => ({ ...ME, role: "admin", scope: "all" }) }) });
    expect(await screen.findByRole("link", { name: "Ops" })).toBeInTheDocument();
    expect(screen.queryByTestId("area-denied")).not.toBeInTheDocument();
  });

  it("refuses Ops to leadership", async () => {
    renderApp("/ops", { api: fakeApi({ me: () => ({ ...ME, role: "leadership", scope: "all" }) }) });
    expect(await screen.findByTestId("area-denied")).toHaveTextContent("Ops is open to admins only.");
  });

  it("shows the maintenance banner and pauses writes", async () => {
    renderApp("/my-leads", { api: fakeApi({ data_freshness: () => ({ ...FRESH, maintenance: true }) }) });
    expect(await screen.findByTestId("maintenance-banner")).toHaveTextContent("Updating, back in a few minutes.");
    await waitFor(() => expect(writeGate.isPaused()).toBe(true));
    expect(document.documentElement).toHaveClass("has-banner");
  });

  it("shows red data age with a warning", async () => {
    renderApp("/my-leads", { api: fakeApi({ data_freshness: () => ({ ...FRESH, facts_level: "red" }) }) });
    expect(await screen.findByText("Data may be out of date")).toBeInTheDocument();
    expect(screen.getByTestId("freshness")).toHaveClass("lvl-red");
  });

  it("shows 'You do not have access' to a signed-in person with no role, and no data", async () => {
    const api = fakeApi({
      me: () => {
        throw new AppError("not_authorised", { code: "not_authorised" });
      },
    });
    renderApp("/", { api });
    expect(await screen.findByRole("heading", { name: "You do not have access" })).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
    expect((apiClient() as ReturnType<typeof fakeApi>).calls).toEqual(["me"]);
  });

  it("sends a signed-out visitor to sign in", async () => {
    renderApp("/leads", { auth: fakeAuth(null) });
    expect(await screen.findByRole("button", { name: "Sign in with Google" })).toBeInTheDocument();
  });

  it("shows a not-found page inside the shell", async () => {
    renderApp("/no-such-page");
    expect(await screen.findByTestId("not-found")).toHaveTextContent("Page not found");
    expect(screen.getByTestId("profile")).toBeInTheDocument();
  });
});

describe("Home", () => {
  it("shows a PA's stat band and lists from the API", async () => {
    renderApp("/");
    const band = await screen.findByTestId("stat-my-leads");
    expect(band).toHaveTextContent("My leads27");
    expect(screen.getByTestId("stat-calls-today")).toHaveTextContent("14");
    expect(screen.getByTestId("stat-promises")).toHaveTextContent("5 overdue");
    expect(await screen.findByText("Synthetic persona 02")).toBeInTheDocument();
    expect(screen.getByText("Not analysed yet")).toBeInTheDocument();
    expect(await screen.findByText("Synthetic objection 03")).toBeInTheDocument();
    expect(await screen.findByText("No calls due today")).toBeInTheDocument();
  });

  it("shows an error with a retry when a figure fails to load", async () => {
    renderApp("/", {
      api: fakeApi({
        home_counts: () => {
          throw new AppError("rate_limited");
        },
      }),
    });
    expect(await screen.findByText("Too many requests")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});
