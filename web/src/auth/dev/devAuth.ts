/**
 * DEV ONLY. Sign in as a seeded synthetic user through the local dev stack's token endpoint
 * (tools/devstack/gateway.py). Production builds never contain this module: it is imported only
 * behind `import.meta.env.MODE !== "production"`, vite.config.ts fails a production build that
 * loads it, and a unit test checks the built files for any trace of it.
 */
import type { AppConfig } from "../../config";
import type { AuthClient, AuthListener, AuthSession } from "../types";

if (import.meta.env.MODE === "production") {
  throw new Error("The dev sign-in is not available in a production build.");
}

const STORE_KEY = "persona-hub:dev-session";
const REFRESH_MARGIN_S = 60;

export interface DevUser {
  email: string;
  name: string | null;
  pod: string | null;
  role: "pa" | "manager" | "leadership" | "admin" | "none";
}

interface Stored {
  email: string;
  token: string;
  expiresAt: number;
  userId: string;
}

interface TokenResponse {
  access_token: string;
  expires_at: number;
  user: { id: string; email: string };
}

function load(): Stored | null {
  try {
    const raw = window.localStorage.getItem(STORE_KEY);
    return raw ? (JSON.parse(raw) as Stored) : null;
  } catch {
    return null;
  }
}

function save(s: Stored | null): void {
  try {
    if (s) window.localStorage.setItem(STORE_KEY, JSON.stringify(s));
    else window.localStorage.removeItem(STORE_KEY);
  } catch {
    /* storage blocked: the session lasts for this page only */
  }
}

export function devAuthBase(config: AppConfig): string {
  return `${config.supabaseUrl}/dev-auth`;
}

export async function listDevUsers(config: AppConfig): Promise<DevUser[]> {
  const response = await fetch(`${devAuthBase(config)}/users`);
  if (!response.ok) throw new Error(`The dev stack answered ${response.status}`);
  const body = (await response.json()) as { users: DevUser[] };
  return body.users;
}

export function createDevAuth(config: AppConfig): AuthClient {
  const listeners = new Set<AuthListener>();
  let current: Stored | null = load();

  const toSession = (s: Stored | null): AuthSession | null =>
    s ? { user: { id: s.userId, email: s.email }, accessToken: s.token, expiresAt: s.expiresAt } : null;
  const emit = () => listeners.forEach((l) => l(toSession(current)));

  async function issue(email: string): Promise<Stored> {
    const response = await fetch(`${devAuthBase(config)}/token`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email }),
    });
    if (!response.ok) throw new Error(`Dev sign-in refused (${response.status})`);
    const t = (await response.json()) as TokenResponse;
    return { email: t.user.email, token: t.access_token, expiresAt: t.expires_at, userId: t.user.id };
  }

  return {
    kind: "dev",
    async getSession() {
      return toSession(current);
    },
    async getAccessToken(opts) {
      if (!current) return null;
      const now = Date.now() / 1000;
      if (opts?.forceRefresh || current.expiresAt - now < REFRESH_MARGIN_S) {
        try {
          current = await issue(current.email);
          save(current);
        } catch {
          current = null;
          save(null);
          emit();
          return null;
        }
      }
      return current.token;
    },
    async signIn(opts) {
      if (!opts?.email) throw new Error("Pick a seeded account to sign in.");
      current = await issue(opts.email);
      save(current);
      emit();
    },
    async signOut() {
      current = null;
      save(null);
      emit();
    },
    onChange(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}
