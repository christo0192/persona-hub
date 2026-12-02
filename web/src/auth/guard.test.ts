import { describe, expect, it } from "vitest";
import { AppError } from "../api/errors";
import { canSee, decideView } from "./guard";

describe("decideView (the auth guard)", () => {
  it("waits while the session is being read", () => {
    expect(decideView({ auth: "loading", me: { status: "pending" } })).toBe("loading");
  });
  it("sends a signed-out visitor to sign in", () => {
    expect(decideView({ auth: "signed_out", me: { status: "pending" } })).toBe("signin");
  });
  it("waits for api.me() once signed in", () => {
    expect(decideView({ auth: "signed_in", me: { status: "pending" } })).toBe("loading");
  });
  it("shows the app when api.me() answers", () => {
    expect(decideView({ auth: "signed_in", me: { status: "success" } })).toBe("app");
  });
  it("shows 'You do not have access' for a signed-in person with no role", () => {
    expect(decideView({ auth: "signed_in", me: { status: "error", error: new AppError("not_authorised") } })).toBe("no_access");
  });
  it("sends an expired session back to sign in", () => {
    expect(decideView({ auth: "signed_in", me: { status: "error", error: new AppError("session_expired") } })).toBe("signin");
  });
  it("shows an error for anything else", () => {
    expect(decideView({ auth: "signed_in", me: { status: "error", error: new AppError("network") } })).toBe("error");
  });
});

describe("canSee", () => {
  it("opens Admin to admin and leadership, Ops to admin only", () => {
    expect(canSee("admin", "admin")).toBe(true);
    expect(canSee("leadership", "admin")).toBe(true);
    expect(canSee("manager", "admin")).toBe(false);
    expect(canSee("pa", "admin")).toBe(false);
    expect(canSee("admin", "ops")).toBe(true);
    expect(canSee("leadership", "ops")).toBe(false);
    expect(canSee(null, "admin")).toBe(false);
  });
});
