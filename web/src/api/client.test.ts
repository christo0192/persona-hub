import { describe, expect, it, vi } from "vitest";
import { createApiClient, type TokenSource } from "./client";
import { AppError } from "./errors";
import { retryDelay, retryPolicy } from "./queries";

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

function tokens(overrides: Partial<TokenSource> = {}): TokenSource {
  return { getAccessToken: vi.fn(async () => "tok-1"), onSessionEnded: vi.fn(), ...overrides };
}

describe("createApiClient", () => {
  it("posts an rpc to /rest/v1/rpc/<fn> with schema api and the session token", async () => {
    const fetchMock = vi.fn(async () => json(200, { role: "pa" }));
    const api = createApiClient({ url: "https://x.example/", anonKey: "anon", tokens: tokens(), fetch: fetchMock });
    await expect(api.rpc("me")).resolves.toEqual({ role: "pa" });
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://x.example/rest/v1/rpc/me");
    expect(init.method).toBe("POST");
    expect(init.body).toBe("{}");
    const h = init.headers as Record<string, string>;
    expect(h.apikey).toBe("anon");
    expect(h.Authorization).toBe("Bearer tok-1");
    expect(h["Content-Profile"]).toBe("api");
  });

  it("reads reference tables from schema app", async () => {
    const fetchMock = vi.fn(async () => json(200, [{ code: "OBJ_C01" }]));
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: tokens(), fetch: fetchMock });
    await api.select("taxonomy_label", "select=code");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("https://x.example/rest/v1/taxonomy_label?select=code");
    expect((init.headers as Record<string, string>)["Accept-Profile"]).toBe("app");
  });

  it("refreshes the token once when the session expired, then succeeds", async () => {
    const t = tokens({ getAccessToken: vi.fn(async (o?: { forceRefresh?: boolean }) => (o?.forceRefresh ? "tok-2" : "tok-1")) });
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(json(401, { code: "PGRST301", message: "JWT expired" }))
      .mockResolvedValueOnce(json(200, { ok: true }));
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: t, fetch: fetchMock });
    await expect(api.rpc("home_counts")).resolves.toEqual({ ok: true });
    expect((fetchMock.mock.calls[1]?.[1] as RequestInit).headers).toMatchObject({ Authorization: "Bearer tok-2" });
    expect(t.onSessionEnded).not.toHaveBeenCalled();
  });

  it("ends the session when the refreshed token is refused too", async () => {
    const t = tokens();
    const fetchMock = vi.fn(async () => json(401, { code: "PGRST301", message: "JWT expired" }));
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: t, fetch: fetchMock });
    await expect(api.rpc("me")).rejects.toMatchObject({ kind: "session_expired" });
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(t.onSessionEnded).toHaveBeenCalledOnce();
  });

  it("asks for sign-in when there is no session at all", async () => {
    const t = tokens({ getAccessToken: vi.fn(async () => null) });
    const fetchMock = vi.fn();
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: t, fetch: fetchMock });
    await expect(api.rpc("me")).rejects.toMatchObject({ kind: "session_expired" });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(t.onSessionEnded).toHaveBeenCalled();
  });

  it("maps a network failure", async () => {
    const fetchMock = vi.fn(async () => {
      throw new TypeError("Failed to fetch");
    });
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: tokens(), fetch: fetchMock });
    await expect(api.rpc("me")).rejects.toMatchObject({ kind: "network" });
  });

  it("maps a database error and does not retry it", async () => {
    const fetchMock = vi.fn(async () => json(403, { code: "42501", message: "not_authorised" }));
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: tokens(), fetch: fetchMock });
    await expect(api.rpc("me")).rejects.toMatchObject({ kind: "not_authorised" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("refuses write calls while writes are paused, before sending", async () => {
    const fetchMock = vi.fn();
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: tokens(), fetch: fetchMock, writesPaused: () => true });
    await expect(api.rpc("mark_promise", {}, { write: true })).rejects.toMatchObject({ kind: "maintenance" });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("refuses a malformed function name", async () => {
    const api = createApiClient({ url: "https://x.example", anonKey: "anon", tokens: tokens(), fetch: vi.fn() });
    await expect(api.rpc("me/../x")).rejects.toBeInstanceOf(AppError);
  });
});

describe("query retry policy", () => {
  it("retries network errors three times and rate limits twice, politely", () => {
    const net = new AppError("network");
    expect([0, 1, 2, 3].map((n) => retryPolicy(n, net))).toEqual([true, true, true, false]);
    const rl = new AppError("rate_limited");
    expect([0, 1, 2].map((n) => retryPolicy(n, rl))).toEqual([true, true, false]);
    expect(retryDelay(0, rl)).toBe(30_000);
    expect(retryDelay(1, rl)).toBe(90_000);
  });

  it("never retries access, input or not-found errors", () => {
    for (const k of ["not_authorised", "not_found", "invalid_input", "maintenance", "session_expired"] as const) {
      expect(retryPolicy(0, new AppError(k))).toBe(false);
    }
  });
});
