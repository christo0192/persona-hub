import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeAll, describe, expect, it } from "vitest";
import type { AccessLogAction, AccessLogRow, ChatAccessAction } from "../../api/types";
import { ME, fakeApi, renderApp } from "../../test/fakes";
import { ACTION_LABEL } from "./AccessLog";

beforeAll(() => {
  window.matchMedia ??= ((q: string) => ({
    matches: false,
    media: q,
    addEventListener: () => undefined,
    removeEventListener: () => undefined,
  })) as unknown as typeof window.matchMedia;
  window.scrollTo = () => undefined;
});

const CHAT: Record<ChatAccessAction, string> = {
  chat_ask: "Chat question",
  chat_answer: "Chat answer",
  chat_read: "Chat history read",
  chat_clear: "Chat cleared",
};

const ROW: AccessLogRow = {
  id: 9001,
  at: "2026-12-09T04:40:12+00:00",
  user_id: ME.user_id,
  email: ME.email,
  name: ME.name,
  app_role: "pa",
  action: "chat_ask" as AccessLogRow["action"],
  lead_id: "SYN-000009",
  filters: { request_id: 812 },
  rows_returned: 1,
};

describe("access log: lead-chat actions", () => {
  it("labels the four chat actions", () => {
    for (const [action, label] of Object.entries(CHAT)) expect(ACTION_LABEL[action as AccessLogAction]).toBe(label);
  });

  it("offers them in the action filter and filters by them", async () => {
    const asked: Record<string, unknown>[] = [];
    const api = fakeApi({
      me: () => ({ ...ME, role: "admin", scope: "all", person_id: null }),
      admin_access_log: (args) => {
        asked.push(args as Record<string, unknown>);
        return { rows: [ROW], next_cursor: null };
      },
    });
    renderApp("/admin?tab=log", { api });
    const select = await screen.findByLabelText("Action");
    const options = within(select as HTMLElement).getAllByRole("option").map((o) => o.textContent);
    for (const label of Object.values(CHAT)) expect(options).toContain(label);

    fireEvent.change(select, { target: { value: "chat_clear" } });
    fireEvent.click(within(screen.getByTestId("log-filters")).getByRole("button", { name: "Apply" }));
    await waitFor(() => expect(asked.some((a) => a.p_action === "chat_clear")).toBe(true));
  });
});
