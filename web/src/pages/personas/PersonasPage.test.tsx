import { screen } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { Json, PersonaPage, PersonasResult } from "../../api/types";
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
const importRow = (loaded: number, provisionalLoaded = 40): { as_of: string; stats: Record<string, Json> } => ({
  as_of: "2026-11-30",
  stats: { leads: 1200, enrolled: 60, provisional: 40, loaded, provisional_loaded: provisionalLoaded, source: "earlier_run", method: "example" },
});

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
