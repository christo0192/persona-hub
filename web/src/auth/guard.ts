/** Which top-level view to show, from the sign-in state and the answer of api.me(). Pure, so it is unit tested. */
import type { AppError } from "../api/errors";
import type { AppRole } from "../api/types";

export type AuthStatus = "loading" | "signed_out" | "signed_in";
export type GuardView = "loading" | "signin" | "no_access" | "app" | "error";

export interface GuardInput {
  auth: AuthStatus;
  me: { status: "pending" | "success" | "error"; error?: AppError | null };
}

export function decideView({ auth, me }: GuardInput): GuardView {
  if (auth === "loading") return "loading";
  if (auth === "signed_out") return "signin";
  if (me.status === "pending") return "loading";
  if (me.status === "error") {
    const kind = me.error?.kind;
    if (kind === "not_authorised") return "no_access";
    if (kind === "session_expired") return "signin";
    return "error";
  }
  return "app";
}

/** Areas of the app that are limited by role. Everything else is open to every role. */
export type Area = "admin" | "ops";

const AREA_ROLES: Record<Area, AppRole[]> = {
  admin: ["admin", "leadership"],
  ops: ["admin"],
};

export function canSee(role: AppRole | null | undefined, area: Area): boolean {
  return !!role && AREA_ROLES[area].includes(role);
}
