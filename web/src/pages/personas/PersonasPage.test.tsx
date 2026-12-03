import { screen, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { Json, PersonaFigures, PersonaPage, PersonasResult } from "../../api/types";
import { PERSONAS, fakeApi, renderApp } from "../../test/fakes";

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

// Invented figures in the shape of the importer's row for the as-of day.
const importStats = (loaded: number, provisionalLoaded = 40): Record<string, Json> => ({
  leads: 1200,
  enrolled: 60,
  provisional: 40,
  loaded,
  provisional_loaded: provisionalLoaded,
  source: "earlier_run",
  method: "example",
});
// ...and of the nightly job's row.
const NIGHTLY: Record<string, Json> = { leads: 40, enrolled: 4, provisional: 2, source: "nightly", new_method: "x", new_method_leads: 12 };

/** Only the approved analysis (no nightly row yet): the API's kind "approved". */
const importRow = (loaded: number, provisionalLoaded = 40): PersonaFigures => ({
  kind: "approved",
  as_of: "2026-11-30",
  stats: importStats(loaded, provisionalLoaded),
  approved: null,
});
/** Both: the live row is the main figure and the approved row sits under it. */
const bothRows = (loaded = 1200): PersonaFigures => ({
  kind: "live",
  as_of: "2026-12-02",
  stats: NIGHTLY,
  approved: { as_of: "2026-11-30", stats: importStats(loaded) },
});
/** Only live: a database that never had the import. */
const liveOnly: PersonaFigures = { kind: "live", as_of: "2026-12-02", stats: NIGHTLY, approved: null };

const personas = (stats: PersonasResult["personas"][number]["stats"]): PersonasResult => ({
  ...PERSONAS,
  personas: PERSONAS.personas.map((p) => ({ ...p, stats })),
});

const page = (stats: PersonaPage["stats"]): PersonaPage => ({
  persona: {
    pid: "P02",
    name: "Synthetic persona 02",
    one_liner: null,
    portrait: null,
    rule: null,
    discovery_questions: null,
    how_to_sell: null,
    confirm_by_asking: null,
    mix_up_with: null,
    mix_up_with_name: null,
    mix_up_note: null,
    tier: null,
  },
  stats,
  approaches_as_of: null,
  approaches: [],
  snippets: [],
  facts: [],
  in_scope: { placed: 4, provisional: 0 },
});

const LINE = "1,200 leads as approved on 30 Nov; 1,150 of them are in the current lead list.";

describe("the approved figures and the lead list", () => {
  it("the personas list says how many approved leads are in the lead list when fewer are", async () => {
    renderApp("/personas", { api: fakeApi({ personas: () => personas(importRow(1150)) }) });
    expect(await screen.findByTestId("approved-note")).toHaveTextContent(LINE);
  });

  it("the personas list says nothing when the numbers are equal", async () => {
    renderApp("/personas", { api: fakeApi({ personas: () => personas(importRow(1200)) }) });
    await screen.findByTestId("personas-table");
    expect(screen.queryByTestId("approved-note")).not.toBeInTheDocument();
  });

  it("a persona page says it above the lead list when fewer are loaded", async () => {
    renderApp("/personas/P02?tab=leads", { api: fakeApi({ persona_page: () => page(importRow(1150)) }) });
    expect(await screen.findByTestId("approved-note")).toHaveTextContent(LINE);
    expect(screen.getByTestId("stat-all")).toHaveTextContent("1,200");
  });

  it("a persona page says nothing when the numbers are equal", async () => {
    renderApp("/personas/P02?tab=leads", { api: fakeApi({ persona_page: () => page(importRow(1200)) }) });
    await screen.findByTestId("stat-all");
    expect(screen.queryByTestId("approved-note")).not.toBeInTheDocument();
  });
});

describe("a persona page: live and approved figures", () => {
  it("only the approved analysis: it is the main number with its date and nothing under it, as before", async () => {
    renderApp("/personas/P02", { api: fakeApi({ persona_page: () => page(importRow(1200)) }) });
    expect(await screen.findByTestId("stat-all-value")).toHaveTextContent("1,200");
    expect(screen.getByTestId("stat-all")).toHaveTextContent("Every lead, as of 30 Nov");
    expect(screen.getByTestId("stat-all")).not.toHaveTextContent(/Live|Approved/);
    expect(screen.getByTestId("stat-rate")).toHaveTextContent("60 of 1,200 enrolled");
    expect(screen.getByTestId("stat-rate")).not.toHaveTextContent(/Live|Approved/);
    expect(screen.queryByTestId("stat-all-approved")).not.toBeInTheDocument();
    expect(screen.queryByTestId("stat-rate-approved")).not.toBeInTheDocument();
  });

  it("both: the live figure is the main number labelled with its date, the approved one is a labelled line under it", async () => {
    renderApp("/personas/P02", { api: fakeApi({ persona_page: () => page(bothRows()) }) });
    expect(await screen.findByTestId("stat-all-value")).toHaveTextContent("40");
    expect(screen.getByTestId("stat-all")).toHaveTextContent("Live count of every lead, as of 2 December; of which read call by call since launch: 12");
    expect(screen.getByTestId("stat-all-approved")).toHaveTextContent("Approved analysis, 30 November 2026: 1,200 leads");
    expect(screen.getByTestId("stat-rate-value")).toHaveTextContent("10.0%");
    expect(screen.getByTestId("stat-rate")).toHaveTextContent("Live: 4 of 40 enrolled");
    expect(screen.getByTestId("stat-rate-approved")).toHaveTextContent("Approved analysis, 30 November 2026: 60 of 1,200 enrolled (5.0%)");
  });

  it("both: the line about leads not in the lead list stays with the approved figure", async () => {
    renderApp("/personas/P02?tab=leads", { api: fakeApi({ persona_page: () => page(bothRows(1150)) }) });
    expect(await screen.findByTestId("approved-note")).toHaveTextContent(LINE);
    expect(screen.getByTestId("approved-note")).not.toHaveTextContent("40 leads");
  });

  it("only live: the live figure with its date and no approved line", async () => {
    renderApp("/personas/P02?tab=leads", { api: fakeApi({ persona_page: () => page(liveOnly) }) });
    expect(await screen.findByTestId("stat-all")).toHaveTextContent("Live count of every lead, as of 2 December");
    expect(screen.queryByTestId("stat-all-approved")).not.toBeInTheDocument();
    expect(screen.queryByTestId("stat-rate-approved")).not.toBeInTheDocument();
    expect(screen.queryByTestId("approved-note")).not.toBeInTheDocument();
  });

  it("no figures at all: as before", async () => {
    renderApp("/personas/P02", { api: fakeApi({ persona_page: () => page(null) }) });
    expect(await screen.findByTestId("stat-all")).toHaveTextContent("After the nightly statistics run");
  });
});

describe("the personas list: live and approved figures", () => {
  it("only the approved analysis: the figures alone, dated as before", async () => {
    renderApp("/personas", { api: fakeApi({ personas: () => personas(importRow(1200)) }) });
    const card = await screen.findByTestId("personas-card");
    expect(card).toHaveTextContent("All leads, enrolled and rate are for every lead, as of 30 Nov.");
    expect(within(card).getByTestId("personas-table")).toHaveTextContent("1,200");
    expect(screen.queryByTestId("leads-P02-approved")).not.toBeInTheDocument();
    expect(within(card).getByTestId("personas-table")).not.toHaveTextContent("Approved");
  });

  it("both: live figures with their date, the approved figure labelled under each", async () => {
    renderApp("/personas", { api: fakeApi({ personas: () => personas(bothRows(1150)) }) });
    const card = await screen.findByTestId("personas-card");
    expect(card).toHaveTextContent(
      "All leads, enrolled and rate are live figures for every lead, as of 2 December. The line marked Approved under each is the approved analysis of 30 November 2026.",
    );
    expect(screen.getByTestId("leads-P02-approved")).toHaveTextContent("Approved: 1,200");
    const row = within(screen.getByTestId("personas-table")).getAllByRole("row")[1] as HTMLElement;
    expect(row).toHaveTextContent("Approved: 60");
    expect(row).toHaveTextContent("Approved: 5.0%");
    expect(row).toHaveTextContent("10.0%");
    // the line about leads not in the lead list comes from the approved rows
    expect(screen.getByTestId("approved-note")).toHaveTextContent(LINE);
  });

  it("a persona still on the approved figure beside live ones says so in words", async () => {
    const [first] = PERSONAS.personas;
    const two: PersonasResult = {
      ...PERSONAS,
      personas: [
        { ...first!, stats: bothRows() },
        { ...first!, pid: "P03", name: "Synthetic persona 03", stats: importRow(1200) },
      ],
    };
    renderApp("/personas", { api: fakeApi({ personas: () => two }) });
    expect(await screen.findByTestId("leads-P03-approved")).toHaveTextContent("Approved analysis, no live figure yet");
    expect(screen.getByTestId("leads-P02-approved")).toHaveTextContent("Approved: 1,200");
  });

  it("only live: live figures with their date and no approved line", async () => {
    renderApp("/personas", { api: fakeApi({ personas: () => personas(liveOnly) }) });
    const card = await screen.findByTestId("personas-card");
    expect(card).toHaveTextContent("All leads, enrolled and rate are live figures for every lead, as of 2 December.");
    expect(card).not.toHaveTextContent("Approved");
    expect(screen.queryByTestId("approved-note")).not.toBeInTheDocument();
  });
});
