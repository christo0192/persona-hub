/** Talks to the local dev stack directly, so tests compare the screen with what the API says. */
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";

const HERE = path.dirname(fileURLToPath(import.meta.url));

export function stackEnv(): { url: string; anonKey: string } {
  const file = path.join(HERE, "..", ".env.development.local");
  let text = "";
  try {
    text = readFileSync(file, "utf-8");
  } catch {
    throw new Error("web/.env.development.local is missing: start the dev stack first (python tools/devstack/devstack.py start).");
  }
  const get = (k: string) => new RegExp(`^${k}=(.*)$`, "m").exec(text)?.[1]?.trim() ?? "";
  return { url: get("VITE_SUPABASE_URL"), anonKey: get("VITE_SUPABASE_ANON_KEY") };
}

export const USERS = {
  pa: "synthetic.advisor001@example.test",
  manager: "synthetic.manager001@example.test",
  leadership: "synthetic.leader001@example.test",
  admin: "synthetic.admin001@example.test",
  none: "synthetic.norole@example.test",
} as const;

const tokens = new Map<string, string>();

export async function tokenFor(email: string): Promise<string> {
  const cached = tokens.get(email);
  if (cached) return cached;
  const { url } = stackEnv();
  const r = await fetch(`${url}/dev-auth/token`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ email }),
  });
  if (!r.ok) throw new Error(`dev token for ${email}: ${r.status}`);
  const t = (await r.json()) as { access_token: string };
  tokens.set(email, t.access_token);
  return t.access_token;
}

export async function rpcAs<T>(email: string, fn: string, args: object = {}): Promise<T> {
  const { url, anonKey } = stackEnv();
  const r = await fetch(`${url}/rest/v1/rpc/${fn}`, {
    method: "POST",
    headers: {
      apikey: anonKey,
      Authorization: `Bearer ${await tokenFor(email)}`,
      "Content-Type": "application/json",
      "Content-Profile": "api",
    },
    body: JSON.stringify(args),
  });
  const body = await r.json();
  if (!r.ok) throw new Error(`${fn} as ${email}: ${r.status} ${JSON.stringify(body)}`);
  return body as T;
}

/** 12480 -> "12,480", as the app shows it. */
export const fmt = (n: number) => new Intl.NumberFormat("en-US").format(n);
