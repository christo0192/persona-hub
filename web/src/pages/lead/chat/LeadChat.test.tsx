import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { chatWhen, failWords, refusedAskWords, unavailableWords } from "../../../api/chat";
import { setApiClient } from "../../../api/client";
import { AppError } from "../../../api/errors";
import type { ChatAnswer, ChatAskResult, ChatOpen, ChatStatus, ChatTurn, OpenLead } from "../../../api/types";
import { writeGate } from "../../../state/writeGate";
import { LeadChat } from "./LeadChat";

// ---------------------------------------------------------------------------
// Invented fixtures
// ---------------------------------------------------------------------------

const LEAD_ID = "48213";

const LEAD = {
  lead: { lead_id: LEAD_ID, enrolled: false },
  state: { todo_state: "promise_open", todo_reason: null, promise_due: null },
  persona: { persona_code: "P03", persona_suggested: null },
} as unknown as OpenLead;

const STATUS: ChatStatus = {
  available: true,
  reason: null,
  until: null,
  opens_at: null,
  user_left_today: 18,
  user_day_max: 20,
  typical_wait_s: null,
  pending_lead_id: null,
};

const ANSWER: ChatAnswer = {
  text: "On call 3 you said you would send the fee plan.\n- It is still open\n- It is due today",
  not_in_record: false,
  citations: [
    { ref: "P2", kind: "promise", label: "Promise: send the fee plan", call_id: "C-SYN-3", call_no: 3, call_started_at: "2026-12-02T04:32:00+00:00", why: "the promise and its due date" },
    { ref: "F", kind: "facts", label: null, call_id: null, call_no: null, call_started_at: null, why: "the lead's status" },
  ],
  what_worked: {
    text: "Sending the plan before the next call came up often.",
    basis: { kind: "persona_experience", persona_code: "P03", experience_band: "3-5 years", role_domain: null, leads: 46 },
    refs: ["W1"],
    playbook_snippet_ids: [],
  },
  next_steps: ["Send the fee plan today."],
  coverage: "partial",
  confidence: "high",
  written_at: "2026-12-09T04:40:40+00:00",
};

function turn(id: number, over: Partial<ChatTurn> = {}): ChatTurn {
  return {
    request_id: id,
    asked_at: "2026-12-09T04:40:12+00:00",
    question: `Question number ${id}`,
    state: "done",
    progress: "finished",
    progress_at: "2026-12-09T04:40:40+00:00",
    progress_detail: {},
    answer: { ...ANSWER, text: `Answer number ${id}` },
    fail_reason: null,
    finished_at: "2026-12-09T04:40:40+00:00",
    waited_s: 28,
    ...over,
  };
}

const opened = (over: Partial<ChatOpen> = {}): ChatOpen => ({ status: STATUS, keep_days: 30, turns: [], more: false, pending: null, ...over });

// ---------------------------------------------------------------------------
// Harness
// ---------------------------------------------------------------------------

type Handler = (args: Record<string, unknown>) => unknown;
let calls: { fn: string; args: Record<string, unknown> }[] = [];

function mount(handlers: Record<string, Handler>, lead: OpenLead = LEAD) {
  calls = [];
  setApiClient({
    async rpc<T>(fn: string, args: object = {}) {
      calls.push({ fn, args: args as Record<string, unknown> });
      const h = handlers[fn];
      if (!h) throw new AppError("server", { code: `no fake for ${fn}` });
      return h(args as Record<string, unknown>) as T;
    },
    async select<T>() {
      return [] as T[];
    },
  });
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (l: OpenLead) => (
    <QueryClientProvider client={qc}>
      <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
        <LeadChat data={l} />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const r = render(tree(lead));
  // the same mounted panel given another lead, as a reused lead page does (no key here on purpose)
  return Object.assign(r, { showLead: (l: OpenLead) => r.rerender(tree(l)) });
}

const callsTo = (fn: string) => calls.filter((c) => c.fn === fn);
const launcher = () => screen.findByRole("button", { name: /Ask Luna about this lead/ });

async function openPanel() {
  fireEvent.click(await launcher());
  return screen.findByRole("dialog", { name: "Ask Luna" });
}

function media(matching: string[]) {
  window.matchMedia = ((q: string) => ({
    matches: matching.includes(q),
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
}

const originalMedia = window.matchMedia;
beforeEach(() => media([]));
afterEach(() => {
  setApiClient(null);
  writeGate.set(false);
  vi.useRealTimers();
  window.matchMedia = originalMedia;
});

// ---------------------------------------------------------------------------

describe("Ask Luna: hidden", () => {
  it.each(["role", "off"] as const)("renders nothing when the reason is %s", async (reason) => {
    const { container } = mount({ chat_open: () => opened({ status: { ...STATUS, available: false, reason } }) });
    await waitFor(() => expect(callsTo("chat_open")).toHaveLength(1));
    await act(async () => undefined);
    expect(screen.queryByTestId("chat-launcher")).toBeNull();
    expect(container.querySelector(".lc-space")).toBeNull();
  });

  it("renders nothing while the first load runs or when it is not authorised", async () => {
    mount({ chat_open: () => new Promise(() => undefined) });
    await waitFor(() => expect(callsTo("chat_open")).toHaveLength(1));
    expect(screen.queryByTestId("chat-launcher")).toBeNull();

    mount({
      chat_open: () => {
        throw new AppError("not_authorised");
      },
    });
    await waitFor(() => expect(callsTo("chat_open")).toHaveLength(1));
    await act(async () => undefined);
    expect(screen.queryByTestId("chat-launcher")).toBeNull();
  });

  it("shows the launcher and a retry when the load failed for another reason", async () => {
    let fail = true;
    mount({
      chat_open: () => {
        if (fail) throw new AppError("server");
        return opened();
      },
    });
    const dialog = await openPanel();
    expect(within(dialog).getByRole("heading", { name: "Chat did not load" })).toBeInTheDocument();
    fail = false;
    fireEvent.click(within(dialog).getByRole("button", { name: "Try again" }));
    expect(await within(dialog).findByTestId("chat-empty")).toBeInTheDocument();
  });
});

describe("Ask Luna: the popover", () => {
  it("opens with the empty state, the suggested questions and the composer in focus", async () => {
    mount({ chat_open: () => opened() });
    const dialog = await openPanel();
    expect(within(dialog).getByText(`About Lead ${LEAD_ID} only`)).toBeInTheDocument();
    expect(within(dialog).getByText(/Luna only knows this lead/)).toBeInTheDocument();
    const sugg = within(dialog).getByRole("list", { name: "Suggested questions" });
    expect(within(sugg).getAllByRole("button")).toHaveLength(5);
    const input = within(dialog).getByRole("textbox", { name: `Your question about Lead ${LEAD_ID}` });
    await waitFor(() => expect(input).toHaveFocus());
    expect(within(dialog).getByText(/Knows this lead only\. 18 of 20 questions left today\./)).toBeInTheDocument();
    expect(await launcherAfterOpen()).toHaveAttribute("aria-expanded", "true");
    // nothing to clear yet
    expect(within(dialog).queryByRole("button", { name: "Clear conversation" })).toBeNull();
  });

  it("Escape closes it and gives focus back to the launcher; it is not modal", async () => {
    mount({ chat_open: () => opened() });
    const dialog = await openPanel();
    expect(dialog).toHaveAttribute("aria-modal", "false");
    fireEvent.keyDown(within(dialog).getByRole("textbox"), { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    const button = await launcher();
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("the close button closes it too", async () => {
    mount({ chat_open: () => opened() });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(await launcher()).toHaveFocus();
  });

  it("shows the stored thread again, oldest first, with answers, citations and what worked", async () => {
    mount({ chat_open: () => opened({ turns: [turn(12), turn(11, { answer: { ...ANSWER, not_in_record: true, text: "Not said on any call." } })] }) });
    const dialog = await openPanel();
    const turns = within(dialog).getAllByTestId("chat-turn");
    expect(turns).toHaveLength(2);
    expect(within(turns[0] as HTMLElement).getByText("Question number 11")).toBeInTheDocument();
    expect(within(turns[0] as HTMLElement).getByTestId("chat-not-in-record")).toHaveTextContent("This is not in this lead's record.");
    const second = turns[1] as HTMLElement;
    expect(within(second).getByText("Answer number 12")).toBeInTheDocument();
    expect(within(second).getByText("Next steps")).toBeInTheDocument();
    expect(within(second).getByText("Send the fee plan today.")).toBeInTheDocument();
    const ww = within(second).getByTestId("chat-what-worked");
    expect(ww).toHaveTextContent("46 enrolled leads: same persona and experience");
    expect(ww).toHaveTextContent("not a promise about this lead");
    expect(within(second).getByText(/Part of this lead's record was not available/)).toBeInTheDocument();

    const chip = within(second).getByRole("button", { name: "Promise: send the fee plan" });
    expect(chip).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(chip);
    expect(chip).toHaveAttribute("aria-expanded", "true");
    const cite = within(second).getByTestId("chat-citation");
    expect(cite).toHaveTextContent("Used for: the promise and its due date");
    expect(within(cite).getByRole("link", { name: /Open this call/ })).toHaveAttribute("href", "/calls/C-SYN-3");
    fireEvent.click(within(second).getByRole("button", { name: "Lead facts" }));
    expect(within(second).getByTestId("chat-citation")).toHaveTextContent("the lead's status");
    expect(within(within(second).getByTestId("chat-citation")).queryByRole("link")).toBeNull();
  });

  it("renders answer text as plain text, never as markup", async () => {
    mount({ chat_open: () => opened({ turns: [turn(5, { answer: { ...ANSWER, text: "<img src=x onerror=alert(1)> [link](https://example.test)" } })] }) });
    const dialog = await openPanel();
    expect(within(dialog).getByText("<img src=x onerror=alert(1)> [link](https://example.test)")).toBeInTheDocument();
    expect(dialog.querySelector("img")).toBeNull();
    expect(within(dialog).queryByRole("link", { name: "link" })).toBeNull();
  });

  it("pages through earlier turns with p_before and keeps them above", async () => {
    const page1 = Array.from({ length: 10 }, (_, i) => turn(40 - i));
    mount({
      chat_open: (a) => (a.p_before == null ? opened({ turns: page1, more: true }) : opened({ turns: [turn(30), turn(29)], more: false })),
    });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "Show earlier" }));
    await waitFor(() => expect(within(dialog).getAllByTestId("chat-turn")).toHaveLength(12));
    expect(callsTo("chat_open").find((c) => c.args.p_before != null)?.args).toEqual({ p_lead_id: LEAD_ID, p_before: 31 });
    expect(within(within(dialog).getAllByTestId("chat-turn")[0] as HTMLElement).getByText("Question number 29")).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Show earlier" })).toBeNull();
  });

  it("copies an answer with its next steps", async () => {
    const write = vi.fn(async () => undefined);
    Object.defineProperty(navigator, "clipboard", { configurable: true, value: { writeText: write } });
    mount({ chat_open: () => opened({ turns: [turn(5)] }) });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "Copy" }));
    expect(write).toHaveBeenCalledWith("Answer number 5\n\nNext steps:\n- Send the fee plan today.");
    expect(await within(dialog).findByRole("button", { name: "Copied" })).toBeInTheDocument();
  });
});

async function launcherAfterOpen() {
  return screen.findByTestId("chat-launcher");
}

describe("Ask Luna: asking", () => {
  it("Enter sends, Shift+Enter does not; the question shows while it is sent", async () => {
    let release: (v: ChatAskResult) => void = () => undefined;
    mount({
      chat_open: () => opened(),
      chat_ask: () => new Promise<ChatAskResult>((r) => (release = r)),
      chat_poll: () => new Promise(() => undefined),
    });
    const dialog = await openPanel();
    const input = within(dialog).getByRole("textbox");
    fireEvent.change(input, { target: { value: "What did we promise?" } });
    fireEvent.keyDown(input, { key: "Enter", shiftKey: true });
    expect(callsTo("chat_ask")).toHaveLength(0);
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(callsTo("chat_ask")).toHaveLength(1));
    expect(callsTo("chat_ask")[0]?.args).toMatchObject({ p_lead_id: LEAD_ID, p_question: "What did we promise?" });
    expect(input).toHaveValue("");
    expect(within(dialog).getByText("What did we promise?")).toBeInTheDocument();
    expect(within(dialog).getByText("Sending your question")).toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "Send question" })).toBeDisabled();
    await act(async () => release({ request_id: 77, state: "queued", position: 2, status: STATUS }));
    expect(await within(dialog).findByTestId("chat-thinking")).toHaveTextContent("Waiting to start: 2 questions ahead of yours");
    expect(within(dialog).getByText("Usually 20 to 60 seconds. You can keep working on the page.")).toBeInTheDocument();
  });

  it("a suggested question sends at once", async () => {
    mount({
      chat_open: () => opened(),
      chat_ask: () => ({ request_id: 3, state: "queued", position: 0, status: STATUS }),
      chat_poll: () => new Promise(() => undefined),
    });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "How should I open the next call?" }));
    await waitFor(() => expect(callsTo("chat_ask")[0]?.args.p_question).toBe("How should I open the next call?"));
  });

  it("follows the steps, shows the answer, and the closed launcher gets an unread dot", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let polls = 0;
    let done = false;
    mount({
      chat_open: () => opened({ turns: done ? [turn(90)] : [] }),
      chat_ask: () => ({ request_id: 90, state: "queued", position: 0, status: STATUS }),
      chat_poll: () => {
        polls += 1;
        if (polls === 1) return { ...turn(90, { state: "running", progress: "reading", progress_detail: { calls: 6, items: 14, promises: 2 }, answer: null, finished_at: null }), position: null, status: STATUS };
        if (polls === 2) return { ...turn(90, { state: "running", progress: "asking", progress_detail: {}, answer: null, finished_at: null }), position: null, status: STATUS };
        done = true;
        return { ...turn(90), position: null, status: STATUS };
      },
    });
    const dialog = await openPanel();
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Question number 90" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Send question" }));
    await within(dialog).findByTestId("chat-thinking");

    await act(async () => vi.advanceTimersByTimeAsync(2100));
    await waitFor(() => expect(screen.getByTestId("chat-live")).toHaveTextContent("Reading this lead's record: 6 calls, 14 points, 2 promises"));
    expect(within(dialog).getByTestId("chat-thinking").querySelector("svg.luna")).toHaveAttribute("data-step", "reading");

    // close the popover: Luna on the launcher keeps thinking
    fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
    const button = await screen.findByTestId("chat-launcher");
    expect(button.querySelector("svg.luna")).toHaveAttribute("data-state", "thinking");
    expect(button).toHaveAccessibleName(/working on your question/);

    await act(async () => vi.advanceTimersByTimeAsync(2100));
    await waitFor(() => expect(screen.getByTestId("chat-live")).toHaveTextContent("Writing the answer"));
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    await waitFor(() => expect(screen.getByTestId("chat-unread")).toBeInTheDocument());
    expect(screen.getByTestId("chat-live")).toHaveTextContent("Luna answered your question.");
    expect(screen.getByTestId("chat-launcher").querySelector("svg.luna")).toHaveAttribute("data-state", "done");
    expect(screen.getByTestId("chat-launcher")).toHaveAccessibleName(/new answer/);

    fireEvent.click(screen.getByTestId("chat-launcher"));
    const again = await screen.findByRole("dialog", { name: "Ask Luna" });
    expect(await within(again).findByText("Answer number 90")).toBeInTheDocument();
    expect(screen.queryByTestId("chat-unread")).toBeNull();
    expect(within(again).queryByTestId("chat-thinking")).toBeNull();
  });

  it("resumes a pending question from chat_open", async () => {
    mount({
      chat_open: () =>
        opened({
          status: { ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: LEAD_ID },
          turns: [turn(91, { state: "running", progress: "checking", answer: null, finished_at: null })],
          pending: turn(91, { state: "running", progress: "checking", answer: null, finished_at: null }),
        }),
      chat_poll: () => new Promise(() => undefined),
    });
    expect((await launcher()).querySelector("svg.luna")).toHaveAttribute("data-step", "checking");
    const dialog = await openPanel();
    expect(within(dialog).getByTestId("chat-thinking")).toHaveTextContent("Checking the answer against the record");
    expect(within(dialog).queryByTestId("chat-unavailable")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Send question" })).toBeDisabled();
  });

  it("a refused ask says why and offers to ask again", async () => {
    let n = 0;
    mount({
      chat_open: () => opened(),
      chat_ask: () => {
        n += 1;
        return n === 1
          ? { request_id: null, state: "refused", position: null, status: { ...STATUS, available: false, reason: "busy" } }
          : { request_id: 8, state: "queued", position: 0, status: STATUS };
      },
      chat_poll: () => new Promise(() => undefined),
    });
    const dialog = await openPanel();
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Is anything overdue?" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Send question" }));
    const failed = await within(dialog).findByTestId("chat-failed");
    const refused = { state: "refused" as const, status: { ...STATUS, available: false, reason: "busy" as const } };
    expect(failed).toHaveTextContent(`No answer this time: ${refusedAskWords(refused, LEAD_ID)}`);
    fireEvent.click(within(failed).getByRole("button", { name: "Ask again" }));
    await waitFor(() => expect(callsTo("chat_ask")).toHaveLength(2));
    const [a, b] = callsTo("chat_ask");
    expect(b?.args.p_question).toBe("Is anything overdue?");
    expect(b?.args.p_client_key).not.toBe(a?.args.p_client_key);
  });

  it("a failed turn from the thread can be asked again with a new key", async () => {
    mount({
      chat_open: () => opened({ turns: [turn(6, { state: "failed", fail_reason: "timeout", answer: null, question: "What did they say about fees?" })] }),
      chat_ask: () => ({ request_id: 7, state: "queued", position: 0, status: STATUS }),
      chat_poll: () => new Promise(() => undefined),
    });
    const dialog = await openPanel();
    const failed = within(dialog).getByTestId("chat-failed");
    expect(failed).toHaveTextContent(`No answer this time: ${failWords("timeout")}`);
    expect(failed.querySelector("svg.luna")).toHaveAttribute("data-state", "error");
    fireEvent.click(within(failed).getByRole("button", { name: "Ask again" }));
    await waitFor(() => expect(callsTo("chat_ask")[0]?.args.p_question).toBe("What did they say about fees?"));
  });

  it("a withheld question cannot be asked again", async () => {
    mount({ chat_open: () => opened({ turns: [turn(6, { state: "expired", fail_reason: "expired", answer: null, question: "[withheld]" })] }) });
    const dialog = await openPanel();
    expect(within(dialog).getByText("Your question was not kept.")).toBeInTheDocument();
    expect(within(dialog).queryByRole("button", { name: "Ask again" })).toBeNull();
  });
});

describe("Ask Luna: unavailable", () => {
  it("outside working hours: Luna sleeps, the composer is off, the history stays readable", async () => {
    const hours: ChatStatus = { ...STATUS, available: false, reason: "hours", opens_at: "2026-12-10T02:30:00+00:00" };
    mount({ chat_open: () => opened({ status: hours, turns: [turn(4)] }) });
    expect((await launcher()).querySelector("svg.luna")).toHaveAttribute("data-state", "asleep");
    const dialog = await openPanel();
    const words = unavailableWords("hours", hours, LEAD_ID) as string;
    expect(words).toContain(chatWhen("2026-12-10T02:30:00+00:00"));
    expect(within(dialog).getByTestId("chat-unavailable")).toHaveTextContent(words);
    expect(within(dialog).getByRole("textbox")).toBeDisabled();
    expect(within(dialog).getByText("Answer number 4")).toBeInTheDocument();
    expect(dialog).toHaveFocus();
  });

  it("links to the other lead only when a question there is still open", async () => {
    mount({ chat_open: () => opened({ status: { ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: "51177" } }) });
    const dialog = await openPanel();
    const line = within(dialog).getByTestId("chat-unavailable");
    expect(line).toHaveTextContent(
      unavailableWords("one_at_a_time", { pending_lead_id: "51177" }, LEAD_ID) as string,
    );
    expect(within(line).getByRole("link", { name: "Go to Lead 51177" })).toHaveAttribute("href", "/leads/51177");
    expect(within(dialog).getAllByText(/51177/)).toHaveLength(1);
  });

  it("is off while writes are paused", async () => {
    writeGate.set(true);
    mount({ chat_open: () => opened() });
    const dialog = await openPanel();
    expect(within(dialog).getByTestId("chat-unavailable")).toHaveTextContent(unavailableWords("maintenance") as string);
    expect(within(dialog).getByRole("textbox")).toBeDisabled();
  });
});

describe("Ask Luna: clear conversation", () => {
  it("asks first in the panel, Keep goes back, Delete clears and shows the empty state", async () => {
    let cleared = false;
    const confirmSpy = vi.spyOn(window, "confirm");
    mount({
      chat_open: () => opened({ turns: cleared ? [] : [turn(3), turn(2)] }),
      chat_clear: () => {
        cleared = true;
        return { ok: true, deleted: 2 };
      },
    });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "Clear conversation" }));
    const confirm = within(dialog).getByTestId("chat-confirm");
    expect(confirm).toHaveTextContent(
      "Delete this conversation? Your questions and Luna's answers for this lead are removed from the database. This cannot be undone.",
    );
    await waitFor(() => expect(within(confirm).getByRole("button", { name: "Keep" })).toHaveFocus());
    fireEvent.click(within(confirm).getByRole("button", { name: "Keep" }));
    expect(within(dialog).queryByTestId("chat-confirm")).toBeNull();
    expect(callsTo("chat_clear")).toHaveLength(0);

    fireEvent.click(within(dialog).getByRole("button", { name: "Clear conversation" }));
    fireEvent.click(within(within(dialog).getByTestId("chat-confirm")).getByRole("button", { name: "Delete" }));
    expect(await within(dialog).findByTestId("chat-empty")).toBeInTheDocument();
    expect(callsTo("chat_clear")[0]?.args).toEqual({ p_lead_id: LEAD_ID });
    expect(within(dialog).queryAllByTestId("chat-turn")).toHaveLength(0);
    expect(confirmSpy).not.toHaveBeenCalled();
  });
});

describe("Ask Luna: reduced motion", () => {
  it("shows Luna as a still frame", async () => {
    media(["(prefers-reduced-motion: reduce)"]);
    mount({ chat_open: () => opened() });
    expect((await launcher()).querySelector("svg.luna")).toHaveAttribute("data-still");
  });
});

// ---------------------------------------------------------------------------
// One lead only: the same mounted panel moved to another lead (a cached lead page)
// ---------------------------------------------------------------------------

const LEAD_B_ID = "51177";
const LEAD_B = { ...LEAD, lead: { ...LEAD.lead, lead_id: LEAD_B_ID } } as OpenLead;
// asked just now, so the poller resumes it (a turn asked over 180 s ago is "too slow" and not polled)
const A_PENDING = turn(501, {
  state: "running",
  progress: "reading",
  answer: null,
  finished_at: null,
  question: "Question about lead A",
  asked_at: new Date().toISOString(),
});
const B_TURNS = [turn(402, { question: "Second question on B" }), turn(401, { question: "First question on B" })];

/** chat_open by lead: A has an open question, B two finished turns. */
const byLead = (a: Record<string, unknown>) =>
  a.p_lead_id === LEAD_ID
    ? opened({ status: { ...STATUS, available: false, reason: "one_at_a_time", pending_lead_id: LEAD_ID }, turns: [A_PENDING], pending: A_PENDING })
    : opened({ turns: B_TURNS });

describe("Ask Luna: one lead only", () => {
  it("stops following lead A's question and shows only B's turns after moving to lead B", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const view = mount({ chat_open: byLead, chat_poll: () => ({ ...A_PENDING, position: null, status: STATUS }) });
    expect((await launcher()).querySelector("svg.luna")).toHaveAttribute("data-state", "thinking");
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    await waitFor(() => expect(callsTo("chat_poll")).toHaveLength(1));

    view.showLead(LEAD_B);
    await waitFor(() => expect(callsTo("chat_open").some((c) => c.args.p_lead_id === LEAD_B_ID)).toBe(true));
    const button = await launcher();
    await waitFor(() => expect(button.querySelector("svg.luna")).not.toHaveAttribute("data-state", "thinking"));
    const polled = callsTo("chat_poll").length;
    await act(async () => vi.advanceTimersByTimeAsync(10_000));
    expect(callsTo("chat_poll")).toHaveLength(polled);

    const dialog = await openPanel();
    expect(within(dialog).getByText(`About Lead ${LEAD_B_ID} only`)).toBeInTheDocument();
    await waitFor(() => expect(within(dialog).getAllByTestId("chat-turn")).toHaveLength(2));
    expect(within(dialog).getByText("First question on B")).toBeInTheDocument();
    expect(within(dialog).getByText("Second question on B")).toBeInTheDocument();
    expect(within(dialog).queryByText("Question about lead A")).toBeNull();
    expect(within(dialog).queryByTestId("chat-thinking")).toBeNull();
    expect(within(dialog).getByRole("button", { name: "Send question" })).toBeDisabled(); // empty draft
  });

  it("drops lead A's unread answer and its announcement", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const view = mount({
      chat_open: byLead,
      chat_poll: () => ({ ...turn(501, { question: "Question about lead A" }), position: null, status: STATUS }),
    });
    await launcher();
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    await waitFor(() => expect(screen.getByTestId("chat-unread")).toBeInTheDocument());
    expect(screen.getByTestId("chat-live")).toHaveTextContent("Luna answered your question.");

    view.showLead(LEAD_B);
    const button = await launcher();
    await waitFor(() => expect(screen.queryByTestId("chat-unread")).toBeNull());
    expect(button).not.toHaveAccessibleName(/new answer/);
    expect(button.querySelector("svg.luna")).toHaveAttribute("data-state", "idle");
    expect(screen.getByTestId("chat-live")).toBeEmptyDOMElement();
  });

  it("closes the popover and drops the draft typed for lead A", async () => {
    const view = mount({ chat_open: byLead });
    const dialog = await openPanel();
    fireEvent.change(within(dialog).getByRole("textbox"), { target: { value: "Draft written for lead A" } });
    view.showLead(LEAD_B);
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    const again = await openPanel();
    expect(within(again).getByText(`About Lead ${LEAD_B_ID} only`)).toBeInTheDocument();
    expect(within(again).getByRole("textbox")).toHaveValue("");
  });
});

// ---------------------------------------------------------------------------
// Phones: a modal sheet; desktop: not modal
// ---------------------------------------------------------------------------

describe("Ask Luna: phone sheet", () => {
  it("is a modal dialog with the page behind it inert, and gives focus back to the launcher after closing", async () => {
    media(["(max-width: 639px)"]);
    const page = document.createElement("div");
    page.id = "page-behind";
    document.body.appendChild(page);
    try {
      mount({ chat_open: () => opened() });
      const dialog = await openPanel();
      expect(dialog).toHaveAttribute("aria-modal", "true");
      await waitFor(() => expect(page).toHaveAttribute("inert"));
      expect(screen.getByTestId("lead-chat")).not.toHaveAttribute("inert");

      fireEvent.click(within(dialog).getByRole("button", { name: "Close" }));
      expect(screen.queryByRole("dialog")).toBeNull();
      const button = await launcher();
      await waitFor(() => expect(button).toHaveFocus());
      expect(page).not.toHaveAttribute("inert");
    } finally {
      page.remove();
    }
  });

  it("Escape on the sheet also returns focus to the launcher", async () => {
    media(["(max-width: 639px)"]);
    mount({ chat_open: () => opened() });
    const dialog = await openPanel();
    fireEvent.keyDown(within(dialog).getByRole("textbox"), { key: "Escape" });
    await waitFor(() => expect(screen.getByTestId("chat-launcher")).toHaveFocus());
  });

  it("stays non-modal on desktop and leaves the page alone", async () => {
    const page = document.createElement("div");
    document.body.appendChild(page);
    try {
      mount({ chat_open: () => opened() });
      const dialog = await openPanel();
      expect(dialog).toHaveAttribute("aria-modal", "false");
      expect(page).not.toHaveAttribute("inert");
    } finally {
      page.remove();
    }
  });
});

describe("Ask Luna: citation links", () => {
  it("links a citation only when its call id is a plain id", async () => {
    const answer = {
      ...ANSWER,
      citations: [
        { ref: "C1", kind: "call", label: "Call 1, 1 Dec", call_id: "C-SYN_1", call_no: 1, call_started_at: null, why: "w" },
        { ref: "C2", kind: "call", label: "Call 2, 2 Dec", call_id: "..", call_no: 2, call_started_at: null, why: "w" },
        { ref: "C3", kind: "call", label: "Call 3, 3 Dec", call_id: "a/b?c", call_no: 3, call_started_at: null, why: "w" },
      ],
    };
    mount({ chat_open: () => opened({ turns: [turn(5, { answer })] }) });
    const dialog = await openPanel();
    fireEvent.click(within(dialog).getByRole("button", { name: "Call 1, 1 Dec" }));
    expect(within(within(dialog).getByTestId("chat-citation")).getByRole("link")).toHaveAttribute("href", "/calls/C-SYN_1");
    for (const name of ["Call 2, 2 Dec", "Call 3, 3 Dec"]) {
      fireEvent.click(within(dialog).getByRole("button", { name }));
      expect(within(within(dialog).getByTestId("chat-citation")).queryByRole("link")).toBeNull();
    }
  });
});
