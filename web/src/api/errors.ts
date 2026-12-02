/**
 * The one place that turns what the API or the network returned into an app error.
 * Screens never look at SQLSTATEs or HTTP codes; they look at AppError.kind.
 */

export type AppErrorKind =
  /** 42501 not_authorised: no role, disabled, inactive, or the role may not use this function */
  | "not_authorised"
  /** no usable session (anon permission denied, expired or invalid token): sign in again */
  | "session_expired"
  /** PT429 rate_limited: over the hourly limit; retry later */
  | "rate_limited"
  /** P0002 not_found: missing or outside the caller's scope */
  | "not_found"
  /** 22023 invalid_argument, invalid_filter, invalid_sort, invalid_cursor */
  | "invalid_input"
  /** 55000 maintenance: writes are paused */
  | "maintenance"
  /** 55000 invalid_state: the action does not fit the row's current state */
  | "invalid_state"
  /** the request never reached the server, or the answer was lost */
  | "network"
  /** anything else */
  | "server";

export class AppError extends Error {
  readonly kind: AppErrorKind;
  /** The database message, for example "invalid_cursor"; never shown as is. */
  readonly code: string | null;
  readonly detail: string | null;
  readonly status: number | null;

  constructor(kind: AppErrorKind, opts: { code?: string | null; detail?: string | null; status?: number | null } = {}) {
    super(messageFor(kind));
    this.name = "AppError";
    this.kind = kind;
    this.code = opts.code ?? null;
    this.detail = opts.detail ?? null;
    this.status = opts.status ?? null;
  }

  /** Worth trying again by itself (the query layer uses this). */
  get retryable(): boolean {
    return this.kind === "network" || this.kind === "rate_limited";
  }
}

/** Plain, short copy for each kind, in sentence case. */
export function messageFor(kind: AppErrorKind): string {
  switch (kind) {
    case "not_authorised":
      return "You do not have access to this.";
    case "session_expired":
      return "Your session has ended. Sign in again to continue.";
    case "rate_limited":
      return "Too many requests in the last hour. We will try again in a minute.";
    case "not_found":
      return "This is not here, or it is outside what you can see.";
    case "invalid_input":
      return "Something in this request was not valid. Reload the page and try again.";
    case "maintenance":
      return "Updating, back in a few minutes. Changes are paused until then.";
    case "invalid_state":
      return "This changed since you opened it. Reload to see the current state.";
    case "network":
      return "Cannot reach Persona Hub. Check your connection and try again.";
    case "server":
      return "Something went wrong on our side. Try again in a moment.";
  }
}

interface PostgrestErrorBody {
  code?: string;
  message?: string;
  details?: string | null;
  hint?: string | null;
}

/** Map a PostgREST error response (status and parsed JSON body, if any) to an AppError. */
export function fromResponse(status: number, body: unknown): AppError {
  const b: PostgrestErrorBody = body && typeof body === "object" ? (body as PostgrestErrorBody) : {};
  const code = typeof b.code === "string" ? b.code : "";
  const message = typeof b.message === "string" ? b.message : "";
  const detail = typeof b.details === "string" ? b.details : null;
  const opts = { code: message || code || null, detail, status };

  // PostgREST's own JWT errors (PGRST301 expired or invalid, PGRST302 anonymous, PGRST303 claims).
  if (/^PGRST30\d$/.test(code)) return new AppError("session_expired", opts);
  if (code === "42501") {
    // anon reaches no function at all: "permission denied for function ..." means no session.
    return new AppError(message === "not_authorised" ? "not_authorised" : "session_expired", opts);
  }
  if (code === "PT429" || status === 429) return new AppError("rate_limited", opts);
  if (code === "P0002") return new AppError("not_found", opts);
  if (code === "22023") return new AppError("invalid_input", opts);
  if (code === "55000") return new AppError(message === "maintenance" ? "maintenance" : "invalid_state", opts);
  if (status === 401) return new AppError("session_expired", opts);
  if (status === 0 || status === 502 || status === 503 || status === 504) return new AppError("network", opts);
  return new AppError("server", opts);
}

/** Map anything thrown while calling the API to an AppError. */
export function toAppError(error: unknown): AppError {
  if (error instanceof AppError) return error;
  if (error instanceof DOMException && error.name === "AbortError") return new AppError("network", { code: "aborted" });
  if (error instanceof TypeError) return new AppError("network", { code: "fetch_failed" });
  return new AppError("server");
}
