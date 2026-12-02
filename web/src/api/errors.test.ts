import { describe, expect, it } from "vitest";
import { AppError, fromResponse, messageFor, toAppError, type AppErrorKind } from "./errors";

const cases: [string, number, object | null, AppErrorKind][] = [
  ["not_authorised from an api function", 403, { code: "42501", message: "not_authorised" }, "not_authorised"],
  ["anon permission denied", 401, { code: "42501", message: "permission denied for function me" }, "session_expired"],
  ["expired JWT", 401, { code: "PGRST301", message: "JWT expired" }, "session_expired"],
  ["JWT claims check failed", 401, { code: "PGRST303", message: "JWT claims validation or parsing failed" }, "session_expired"],
  ["rate limited", 429, { code: "PT429", message: "rate_limited" }, "rate_limited"],
  ["429 without a body", 429, null, "rate_limited"],
  ["not found", 404, { code: "P0002", message: "not_found" }, "not_found"],
  ["invalid filter", 400, { code: "22023", message: "invalid_filter", details: "unknown key: x" }, "invalid_input"],
  ["invalid cursor", 400, { code: "22023", message: "invalid_cursor" }, "invalid_input"],
  ["maintenance", 500, { code: "55000", message: "maintenance" }, "maintenance"],
  ["invalid state", 500, { code: "55000", message: "invalid_state" }, "invalid_state"],
  ["gateway down", 503, { message: "PostgREST is not reachable" }, "network"],
  ["bare 401", 401, {}, "session_expired"],
  ["anything else", 500, { code: "XX000", message: "boom" }, "server"],
];

describe("fromResponse maps database and HTTP errors to app errors", () => {
  it.each(cases)("%s", (_name, status, body, kind) => {
    const e = fromResponse(status, body);
    expect(e).toBeInstanceOf(AppError);
    expect(e.kind).toBe(kind);
    expect(e.status).toBe(status);
  });

  it("keeps the database message and detail for the caller", () => {
    const e = fromResponse(400, { code: "22023", message: "invalid_cursor", details: "kind" });
    expect(e.code).toBe("invalid_cursor");
    expect(e.detail).toBe("kind");
  });

  it("only network and rate limits are worth retrying", () => {
    expect(new AppError("network").retryable).toBe(true);
    expect(new AppError("rate_limited").retryable).toBe(true);
    expect(new AppError("not_found").retryable).toBe(false);
    expect(new AppError("not_authorised").retryable).toBe(false);
  });
});

describe("toAppError", () => {
  it("treats a failed fetch as a network error", () => {
    expect(toAppError(new TypeError("Failed to fetch")).kind).toBe("network");
  });
  it("passes app errors through", () => {
    const e = new AppError("maintenance");
    expect(toAppError(e)).toBe(e);
  });
  it("turns anything else into a server error", () => {
    expect(toAppError("weird").kind).toBe("server");
  });
});

describe("messages", () => {
  it("are plain sentences without em dashes", () => {
    const kinds: AppErrorKind[] = [
      "not_authorised", "session_expired", "rate_limited", "not_found", "invalid_input",
      "maintenance", "invalid_state", "network", "server",
    ];
    for (const k of kinds) {
      const m = messageFor(k);
      expect(m).toMatch(/^[A-Z].*\.$/);
      expect(m).not.toMatch(/[–—]/);
    }
  });
});
