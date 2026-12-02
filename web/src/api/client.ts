/**
 * HTTP transport to PostgREST (Supabase's /rest/v1). Every api function is a POST to
 * /rpc/<name> with Content-Profile: api; reference tables are GETs with Accept-Profile: app.
 * Errors go through errors.ts only.
 */
import { AppError, fromResponse, toAppError } from "./errors";

export interface TokenSource {
  /** The current access token, refreshed when it is about to expire; null when signed out. */
  getAccessToken(opts?: { forceRefresh?: boolean }): Promise<string | null>;
  /** Called once a request found the session unusable even after a refresh. */
  onSessionEnded(): void;
}

export interface ApiClientOptions {
  url: string;
  anonKey: string;
  tokens: TokenSource;
  fetch?: typeof fetch;
  /** True while writes are paused (maintenance); write calls are then refused before sending. */
  writesPaused?: () => boolean;
}

export interface CallOptions {
  signal?: AbortSignal;
  /** Marks a function that changes data (refused while writes are paused). */
  write?: boolean;
}

export interface ApiClient {
  rpc<T>(fn: string, args?: object, opts?: CallOptions): Promise<T>;
  /** Plain select on a reference table in schema app, e.g. select("taxonomy_label", "select=*"). */
  select<T>(table: string, query?: string, opts?: CallOptions): Promise<T[]>;
}

export function createApiClient(options: ApiClientOptions): ApiClient {
  const doFetch = options.fetch ?? ((input: RequestInfo | URL, init?: RequestInit) => fetch(input, init));
  const base = `${options.url.replace(/\/+$/, "")}/rest/v1`;

  async function send<T>(path: string, init: RequestInit, profile: Record<string, string>, opts: CallOptions): Promise<T> {
    if (opts.write && options.writesPaused?.()) throw new AppError("maintenance", { code: "maintenance" });

    for (let attempt = 0; attempt < 2; attempt++) {
      const token = await options.tokens.getAccessToken({ forceRefresh: attempt > 0 });
      if (!token) {
        options.tokens.onSessionEnded();
        throw new AppError("session_expired", { code: "no_session" });
      }
      let response: Response;
      try {
        response = await doFetch(`${base}${path}`, {
          ...init,
          signal: opts.signal,
          headers: {
            apikey: options.anonKey,
            Authorization: `Bearer ${token}`,
            Accept: "application/json",
            ...profile,
            ...(init.body ? { "Content-Type": "application/json" } : {}),
          },
        });
      } catch (error) {
        throw toAppError(error);
      }
      const text = await response.text().catch(() => "");
      let body: unknown = null;
      if (text) {
        try {
          body = JSON.parse(text);
        } catch {
          body = null;
        }
      }
      if (response.ok) return body as T;

      const error = fromResponse(response.status, body);
      if (error.kind === "session_expired" && attempt === 0) continue; // refresh the token once
      if (error.kind === "session_expired") options.tokens.onSessionEnded();
      throw error;
    }
    throw new AppError("session_expired");
  }

  return {
    rpc<T>(fn: string, args: object = {}, opts: CallOptions = {}) {
      if (!/^[a-z_][a-z0-9_]*$/.test(fn)) return Promise.reject(new AppError("invalid_input", { code: "bad_function_name" }));
      return send<T>(`/rpc/${fn}`, { method: "POST", body: JSON.stringify(args) }, { "Content-Profile": "api" }, opts);
    },
    select<T>(table: string, query = "select=*", opts: CallOptions = {}) {
      if (!/^[a-z_][a-z0-9_]*$/.test(table)) return Promise.reject(new AppError("invalid_input", { code: "bad_table_name" }));
      return send<T[]>(`/${table}?${query}`, { method: "GET" }, { "Accept-Profile": "app" }, opts);
    },
  };
}

let current: ApiClient | null = null;

/** Set once at start-up (and by tests). */
export function setApiClient(client: ApiClient | null): void {
  current = client;
}

export function apiClient(): ApiClient {
  if (!current) throw new Error("The API client is not set up yet.");
  return current;
}
