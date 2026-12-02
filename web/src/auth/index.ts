import type { ComponentType } from "react";
import type { AppConfig } from "../config";
import type { AuthClient } from "./types";

/**
 * Picks the sign-in implementation. The dev branch is a compile-time dead branch in a production
 * build (MODE is replaced with "production"), so neither the dev module nor its page is emitted.
 */
export async function createAuth(config: AppConfig): Promise<AuthClient> {
  if (import.meta.env.MODE !== "production" && import.meta.env.VITE_DEV_SIGNIN === "1") {
    const dev = await import("./dev/devAuth");
    return dev.createDevAuth(config);
  }
  const prod = await import("./supabaseAuth");
  return prod.createSupabaseAuth(config);
}

/** The dev sign-in page (pick a seeded user); null in production builds. */
export const loadDevSignIn: null | (() => Promise<{ default: ComponentType }>) =
  import.meta.env.MODE !== "production" ? () => import("./dev/DevSignIn") : null;

export type { AuthClient, AuthSession, AuthUser } from "./types";
