import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { AppError } from "../../api/errors";
import type { CallList } from "../../api/types";
import { CL_BRIEF, CL_NONE, CL_PERSONAS, CL_ROWS, CL_TWO, clList, clListAll } from "../../test/callListFixtures";
import { fakeApi, renderApp, type Handlers } from "../../test/fakes";
import { groupRows, lastCallText, refreshWords, shownWords } from "./CallList";
import { wordCount } from "../../lib/callReasons";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

/** Home with a fake API that remembers ticks, as the database does. */
function home(over: Handlers = {}) {
  const ticked = new Set<string>();
  const rows = () => CL_ROWS.filter((r) => !ticked.has(r.lead_id)).map((r, i) => ({ ...r, rank: i + 1 }));
  const api = fakeApi({
    personas: () => CL_PERSONAS,
    call_list: (a) => {
      const extra = { called_today: 4 + ticked.size };
      return (a as { p_all?: boolean }).p_all ? clListAll(rows(), extra) : clList(rows(), extra);
    },
    lead_brief: (a) => ({ ...CL_BRIEF, lead_id: (a as { p_lead_id: string }).p_lead_id }),
    call_list_mark: (a) => {
      const { p_lead_id, p_done } = a as { p_lead_id: string; p_done: boolean };
      if (p_done) ticked.add(p_lead_id);
      else ticked.delete(p_lead_id);
      return { ok: true, lead_id: p_lead_id, done: p_done, day: "2026-12-09", called_today: 4 + ticked.size };
    },
    ...over,
  });
  return { api, ticked, ...renderApp("/", { api }) };
}

const card = () => screen.getByTestId("calls-today");
const dataRows = () => Array.from(card().querySelectorAll<HTMLTableRowElement>("tbody tr:not(.grp)"));
const rowFor = (id: string) => card().querySelector<HTMLTableRowElement>(`tr[data-lead="${id}"]`);
const openButton = (id: string) => within(card()).getByRole("button", { name: `Brief for lead ${id}` });

async function loaded() {
  await screen.findByTestId("calls-today-foot");
}

describe("today's call list", () => {
  it("shows the five groups in order, ranks in order, one sentence per row", async () => {
    home();
    await loaded();
    const heads = Array.from(card().querySelectorAll("tr.grp th")).map((th) => th.textContent);
    expect(heads).toEqual(["Promises", "Asked to be called", "Buying signals", "New leads", "Going cold"]);
    expect(dataRows().map((r) => r.cells[0]?.textContent)).toEqual(["1", "2", "3", "4", "5", "6", "7", "8", "9", "10", "11", "12"]);
    expect(rowFor("SYN-000301")).toHaveTextContent("Your promise overdue: send the fee breakup");
    expect(rowFor("SYN-000302")).toHaveTextContent("Their promise overdue: decide");
    expect(rowFor("SYN-000312")).toHaveTextContent("Tried 11:40 today");
    expect(rowFor("SYN-000307")).toHaveTextContent("Not analysed yet");
    expect(rowFor("SYN-000307")).toHaveTextContent("No call yet");
    expect(within(rowFor("SYN-000301")!).getByText("Pay-gap climber")).toBeInTheDocument();
    expect(within(card()).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["#Rank", "Lead ID", "Why call now", "Persona", "Last call", "Mark as called"]);
  });

  it("keeps each row to one line: six cells, no second lines, reasons under ten words", async () => {
    home();
    await loaded();
    for (const tr of dataRows()) {
      expect(tr.cells).toHaveLength(6);
      expect(tr.querySelector(".cs, br, p, div")).toBeNull();
      expect(wordCount(tr.querySelector(".cl-w")?.textContent ?? "")).toBeLessThan(10);
    }
  });

  it("shows the first 12 and the rest behind 'Show N more'", async () => {
    const { api } = home();
    await loaded();
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("12 of 15 shown, in order. Called today: 4.");
    fireEvent.click(within(card()).getByRole("button", { name: "Show 3 more" }));
    await waitFor(() => expect(dataRows()).toHaveLength(15));
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("All 15 shown, in order. Called today: 4.");
    expect(api.calls.filter((c) => c === "call_list").length).toBeGreaterThanOrEqual(2);
    fireEvent.click(within(card()).getByRole("button", { name: "Show the first 12" }));
    await waitFor(() => expect(dataRows()).toHaveLength(12));
  });

  it("explains the order on request", async () => {
    home();
    await loaded();
    const how = within(card()).getByRole("button", { name: "How the order works" });
    expect(how).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(how);
    expect(how).toHaveAttribute("aria-expanded", "true");
    expect(card()).toHaveTextContent("Promises due today or overdue come first");
  });

  it("'Called' removes the row at once and offers Undo", async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((r) => (release = r));
    const { api, ticked } = home();
    const mark = (api as unknown as { rpc: (fn: string, a: object) => Promise<unknown> }).rpc.bind(api);
    (api as unknown as { rpc: (fn: string, a: object) => Promise<unknown> }).rpc = async (fn, a) => {
      if (fn === "call_list_mark" && (a as { p_done: boolean }).p_done) await held;
      return mark(fn, a);
    };
    await loaded();
    fireEvent.click(within(card()).getByRole("button", { name: "Mark lead SYN-000301 as called today" }));
    // gone before the database has answered
    await waitFor(() => expect(rowFor("SYN-000301")).toBeNull());
    expect(ticked.size).toBe(0);
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("11 of 14 shown, in order. Called today: 5.");
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("Marked SYN-000301 as called.");
    await act(async () => release());
    await waitFor(() => expect(ticked.has("SYN-000301")).toBe(true));
    const undo = within(card()).getByRole("button", { name: "Undo" });
    await waitFor(() => expect(undo).toBeEnabled());
    fireEvent.click(undo);
    await waitFor(() => expect(rowFor("SYN-000301")).not.toBeNull());
    expect(ticked.size).toBe(0);
    expect(api.calls.filter((c) => c === "call_list_mark")).toHaveLength(2);
  });

  it("puts the row back and says so when the tick fails", async () => {
    home({
      call_list_mark: () => {
        throw new AppError("rate_limited");
      },
    });
    await loaded();
    fireEvent.click(within(card()).getByRole("button", { name: "Mark lead SYN-000302 as called today" }));
    expect(await within(card()).findByRole("alert")).toHaveTextContent("Not saved for SYN-000302.");
    expect(rowFor("SYN-000302")).not.toBeNull();
    expect(dataRows()).toHaveLength(12);
  });

  it("opens the brief in the side column from a row, and Escape closes it and returns focus to the row", async () => {
    home();
    await loaded();
    expect(screen.getByText("My persona mix")).toBeInTheDocument();
    fireEvent.click(rowFor("SYN-000303")!.cells[2]!);
    const panel = await screen.findByTestId("brief-panel");
    expect(within(panel).getByRole("heading", { level: 2 })).toHaveTextContent("Before you call SYN-000303");
    expect(screen.queryByText("My persona mix")).not.toBeInTheDocument();
    expect(rowFor("SYN-000303")).toHaveClass("on");
    expect(openButton("SYN-000303")).toHaveAttribute("aria-expanded", "true");
    expect(document.activeElement).toBe(within(panel).getByRole("heading", { level: 2 }));
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("brief-panel")).not.toBeInTheDocument());
    expect(document.activeElement).toBe(openButton("SYN-000303"));
    expect(screen.getByText("My persona mix")).toBeInTheDocument();
  });

  it("is usable by keyboard: each row's lead ID is a button that opens and closes the brief", async () => {
    home();
    await loaded();
    const btn = openButton("SYN-000304");
    expect(btn.tagName).toBe("BUTTON");
    btn.focus();
    fireEvent.click(btn); // Enter or Space on a native button
    expect(await screen.findByTestId("brief-panel")).toHaveTextContent("Before you call SYN-000304");
    fireEvent.click(within(screen.getByTestId("brief-panel")).getByRole("button", { name: "Close the brief" }));
    await waitFor(() => expect(screen.queryByTestId("brief-panel")).not.toBeInTheDocument());
    expect(document.activeElement).toBe(openButton("SYN-000304"));
  });

  it("'Next lead' moves down the list in rank order and stops at the end", async () => {
    const { api } = home({ call_list: () => clList(CL_ROWS.slice(0, 3)) });
    await loaded();
    fireEvent.click(openButton("SYN-000301"));
    const panel = await screen.findByTestId("brief-panel");
    const next = within(panel).getByRole("button", { name: "Next lead" });
    fireEvent.click(next);
    await waitFor(() => expect(panel).toHaveTextContent("Before you call SYN-000302"));
    expect(rowFor("SYN-000302")).toHaveClass("on");
    fireEvent.click(next);
    await waitFor(() => expect(panel).toHaveTextContent("Before you call SYN-000303"));
    expect(next).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(next);
    expect(panel).toHaveTextContent("Before you call SYN-000303");
    expect(api.calls.filter((c) => c === "lead_brief")).toHaveLength(3);
  });

  it("'Called' in the brief ticks the lead and moves to the next one", async () => {
    home();
    await loaded();
    fireEvent.click(openButton("SYN-000301"));
    const panel = await screen.findByTestId("brief-panel");
    fireEvent.click(within(panel).getByRole("button", { name: "Mark lead SYN-000301 as called today" }));
    await waitFor(() => expect(panel).toHaveTextContent("Before you call SYN-000302"));
    await waitFor(() => expect(rowFor("SYN-000301")).toBeNull());
  });

  it("stays calm when the list cannot be read (an older database), with a working retry", async () => {
    let fail = true;
    home({
      call_list: () => {
        // PostgREST's answer for a function the database does not have
        if (fail) throw new AppError("server", { code: "PGRST202", status: 404 });
        return clList();
      },
    });
    const c = await screen.findByTestId("calls-today");
    expect(await within(c).findByText("The call list is not available right now")).toBeInTheDocument();
    expect(c).not.toHaveTextContent("Something went wrong");
    // the rest of Home still works, and the tile does not pass the older count off as the list's
    expect(screen.getByText("My persona mix")).toBeInTheDocument();
    const tile = screen.getByTestId("stat-calls-today");
    await waitFor(() => expect(tile).toHaveTextContent("Leads with something due"));
    expect(tile).not.toHaveTextContent("Calls to make today");
    expect(tile).toHaveAttribute("href", expect.stringContaining("/leads"));
    fail = false;
    fireEvent.click(within(card()).getByRole("button", { name: "Try again" }));
    await loaded();
    expect(dataRows()).toHaveLength(12);
    expect(screen.getByTestId("stat-calls-today")).toHaveTextContent("Calls to make today");
  });

  it("keeps a loaded list when a re-read fails, and says so quietly", async () => {
    let fail = false;
    home({
      call_list: () => {
        if (fail) throw new AppError("server", { status: 500 });
        return clList();
      },
    });
    await loaded();
    fail = true;
    fireEvent.click(within(card()).getByRole("button", { name: "Refresh" }));
    await waitFor(() => expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("Could not refresh; showing the list as last read."));
    expect(dataRows()).toHaveLength(12);
    expect(screen.getByTestId("stat-calls-today-value")).toHaveTextContent("15");
  });

  it("reads the list once per page load, never on a timer, and again on 'Refresh'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      const { api } = home();
      await loaded();
      await waitFor(() => expect(screen.getByTestId("stat-calls-today-value")).toHaveTextContent("15"));
      const reads = () => api.calls.filter((c) => c === "call_list").length;
      expect(reads()).toBe(1);
      await act(async () => {
        vi.advanceTimersByTime(30 * 60_000);
      });
      expect(reads()).toBe(1);
      fireEvent.click(within(card()).getByRole("button", { name: "Refresh" }));
      await waitFor(() => expect(reads()).toBe(2));
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows 'Called' only on the signed-in person's own leads", async () => {
    home({ call_list: () => clList(CL_ROWS.map((r, i) => (i % 2 ? { ...r, owner_person_id: 99 } : r))) });
    await loaded();
    expect(within(rowFor("SYN-000301")!).getByRole("button", { name: /as called today/ })).toBeInTheDocument();
    expect(within(rowFor("SYN-000302")!).queryByRole("button", { name: /as called today/ })).not.toBeInTheDocument();
    expect(rowFor("SYN-000302")!.cells).toHaveLength(6);
    fireEvent.click(openButton("SYN-000302"));
    const panel = await screen.findByTestId("brief-panel");
    expect(within(panel).queryByRole("button", { name: /as called today/ })).not.toBeInTheDocument();
  });

  it("says 'Showing the first 200' when the API returns its most and the list is longer", async () => {
    const many = Array.from({ length: 250 }, (_, i) => ({ ...CL_ROWS[14]!, lead_id: `SYN-${String(400 + i).padStart(6, "0")}`, rank: i + 1 }));
    home({
      call_list: (a) => {
        const all = (a as { p_all?: boolean }).p_all;
        return { ...clList(many), rows: many.slice(0, all ? 200 : 12), shown: all ? 200 : 12, total: 250 };
      },
    });
    await loaded();
    fireEvent.click(within(card()).getByRole("button", { name: "Show 238 more" }));
    await waitFor(() => expect(dataRows()).toHaveLength(200));
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("Showing the first 200 of 250, in order.");
    expect(within(card()).queryByRole("button", { name: /more$/ })).not.toBeInTheDocument();
    expect(within(card()).getByRole("button", { name: "Show the first 12" })).toBeInTheDocument();
  });

  it("links the Home figure to the list on the page and moves focus to it", async () => {
    const { router } = home();
    await loaded();
    const tile = screen.getByTestId("stat-calls-today");
    expect(tile).toHaveAttribute("href", "/#calls-today");
    fireEvent.click(tile);
    await waitFor(() => expect(router.state.location.hash).toBe("#calls-today"));
    await waitFor(() => expect(document.activeElement).toBe(document.getElementById("calls-today")));
  });

  it("shows a placeholder while the list loads", async () => {
    home({ call_list: () => new Promise<CallList>(() => undefined) });
    const c = await screen.findByTestId("calls-today");
    expect(within(c).getByRole("status")).toHaveTextContent("Loading today's calls");
  });

  it("shows two leads as 'Both shown' with no 'Show more'", async () => {
    home({ call_list: () => CL_TWO });
    await loaded();
    expect(dataRows()).toHaveLength(2);
    expect(Array.from(card().querySelectorAll("tr.grp th")).map((th) => th.textContent)).toEqual(["Promises", "Going cold"]);
    expect(screen.getByTestId("calls-today-foot")).toHaveTextContent("Both shown. Called today: 9.");
    expect(within(card()).queryByRole("button", { name: /Show/ })).not.toBeInTheDocument();
  });

  it("shows the empty state with the called count and the next refresh", async () => {
    home({ call_list: () => CL_NONE });
    expect(await screen.findByText("No calls due today")).toBeInTheDocument();
    expect(card()).toHaveTextContent("Called today: 11. New work arrives with the next data refresh at 13:00.");
    expect(within(card()).getByRole("button", { name: "Refresh" })).toBeInTheDocument();
    expect(card().querySelector("table")).toBeNull();
  });

  it("takes the Home figure and the page line from the list", async () => {
    home();
    await loaded();
    expect(screen.getByTestId("stat-calls-today-value")).toHaveTextContent("15");
    expect(screen.getByTestId("stat-calls-today")).toHaveTextContent("4 called so far");
    expect(screen.getByTestId("home-pa")).toHaveTextContent("15 calls to make");
  });

  it("renders stored text as text, never as markup", async () => {
    home({ call_list: () => clList([{ ...CL_ROWS[0]!, facts: { what: "<b>send</b> it" } }]) });
    await loaded();
    expect(card().querySelector(".cl-w b")).toBeNull();
    expect(card()).toHaveTextContent("<b>send</b> it");
  });
});

describe("making room: nothing is cut off, the whole table steps down", () => {
  /**
   * jsdom does no layout, so the room each column gives is stubbed: a reason needs NEED px and its
   * column gives ROOM[density] px (read from the table's data-density). A persona name always fits.
   */
  const NEED = 400;
  function stubRoom(room: Record<string, number>) {
    const table = (el: Element) => el.closest("table")?.getAttribute("data-density") ?? "full";
    Object.defineProperty(HTMLElement.prototype, "scrollWidth", {
      configurable: true,
      get(this: HTMLElement) {
        return this.matches("td.cl-w") ? NEED : this.matches("td.cl-pe") ? 100 : 0;
      },
    });
    Object.defineProperty(HTMLElement.prototype, "clientWidth", {
      configurable: true,
      get(this: HTMLElement) {
        return this.matches("td.cl-w") ? (room[table(this)] ?? 0) : this.matches("td.cl-pe") ? 100 : 0;
      },
    });
  }
  afterEach(() => {
    delete (HTMLElement.prototype as unknown as Record<string, unknown>).scrollWidth;
    delete (HTMLElement.prototype as unknown as Record<string, unknown>).clientWidth;
  });

  it("shows persona names and the last call when every reason fits", async () => {
    stubRoom({ full: 500, marks: 600, compact: 700 });
    home();
    await loaded();
    const t = card().querySelector("table")!;
    expect(t).toHaveAttribute("data-density", "full");
    expect(within(rowFor("SYN-000301")!).getByText("Pay-gap climber")).toBeInTheDocument();
    expect(within(card()).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["#Rank", "Lead ID", "Why call now", "Persona", "Last call", "Mark as called"]);
  });

  it("shows the persona as its mark only, named for screen readers and in its tooltip, when a reason needs the room", async () => {
    stubRoom({ full: 300, marks: 450, compact: 700 });
    home();
    await loaded();
    await waitFor(() => expect(card().querySelector("table")).toHaveAttribute("data-density", "marks"));
    const mark = within(rowFor("SYN-000301")!).getByRole("img", { name: "Pay-gap climber" });
    expect(mark).toHaveAttribute("title", "Pay-gap climber");
    expect(within(rowFor("SYN-000310")!).getByRole("img", { name: "Pay-gap climber, provisional" })).toHaveClass("low");
    expect(within(rowFor("SYN-000307")!).getByRole("img", { name: "Not analysed yet" })).toBeInTheDocument();
    expect(within(rowFor("SYN-000301")!).queryByText("Pay-gap climber")).not.toBeInTheDocument();
    // the column keeps its name for screen readers; "Last call" stays
    expect(within(card()).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["#Rank", "Lead ID", "Why call now", "Persona", "Last call", "Mark as called"]);
    expect(rowFor("SYN-000301")).toHaveTextContent("3 Dec");
    // the whole table steps together: every row has the same cells
    for (const tr of dataRows()) expect(tr.cells).toHaveLength(6);
  });

  it("drops the 'Last call' column when marks alone are not enough; rank, lead ID, reason and 'Called' stay", async () => {
    stubRoom({ full: 300, marks: 350, compact: 450 });
    home();
    await loaded();
    await waitFor(() => expect(card().querySelector("table")).toHaveAttribute("data-density", "compact"));
    expect(within(card()).getAllByRole("columnheader").map((h) => h.textContent)).toEqual(["#Rank", "Lead ID", "Why call now", "Persona", "Mark as called"]);
    for (const tr of dataRows()) expect(tr.cells).toHaveLength(5);
    const r = rowFor("SYN-000301")!;
    expect(r).toHaveTextContent("1");
    expect(within(r).getByRole("button", { name: "Brief for lead SYN-000301" })).toBeInTheDocument();
    expect(r).toHaveTextContent("Your promise overdue: send the fee breakup");
    expect(within(r).getByRole("button", { name: "Mark lead SYN-000301 as called today" })).toBeInTheDocument();
    expect(within(r).getByRole("img", { name: "Pay-gap climber" })).toBeInTheDocument();
    expect(card().querySelector("tr.grp th")).toHaveAttribute("colspan", "5");
  });
});

describe("list helpers", () => {
  it("groups rows in the fixed order, rank order inside each", () => {
    const shuffled = [...CL_ROWS].reverse();
    const g = groupRows(shuffled);
    expect(g.map((x) => x.group)).toEqual(["promise", "callback", "signal", "new", "cold"]);
    expect(g[0]!.rows.map((r) => r.rank)).toEqual([1, 2, 3]);
  });
  it("words the footer", () => {
    expect(shownWords(12, 15)).toBe("12 of 15 shown, in order.");
    expect(shownWords(2, 2)).toBe("Both shown.");
    expect(shownWords(1, 1)).toBe("The one lead shown.");
    expect(shownWords(15, 15)).toBe("All 15 shown, in order.");
    expect(shownWords(200, 250, true)).toBe("Showing the first 200 of 250, in order.");
  });
  it("words the next refresh: today, tomorrow, a later day, unknown", () => {
    expect(refreshWords("2026-12-09T13:00:00+05:30", "2026-12-09")).toBe("New work arrives with the next data refresh at 13:00.");
    expect(refreshWords("2026-12-10T09:00:00+05:30", "2026-12-09")).toBe("New work arrives with the next data refresh, tomorrow at 09:00.");
    expect(refreshWords("2026-12-14T09:00:00+05:30", "2026-12-11")).toBe("New work arrives with the next data refresh, on 14 Dec at 09:00.");
    expect(refreshWords(null, "2026-12-09")).toBe("New work arrives with the next data refresh.");
  });
  it("words the last call", () => {
    expect(lastCallText(CL_ROWS[11]!, "2026-12-09")).toBe("Tried 11:40 today");
    expect(lastCallText(CL_ROWS[11]!, "2026-12-10")).toBe("4 Dec");
    expect(lastCallText(CL_ROWS[6]!, "2026-12-09")).toBe("No call yet");
  });
});
