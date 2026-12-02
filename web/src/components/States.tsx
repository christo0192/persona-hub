/** Loading, empty and error blocks, used inside cards and as whole pages. */
import type { ReactNode } from "react";
import { toAppError } from "../api/errors";
import { Icon, type IconName } from "./Icon";

export function LoadingBlock({ label = "Loading", rows = 3 }: { label?: string; rows?: number }) {
  return (
    <div className="loading" role="status" aria-live="polite">
      <span className="vh">{label}</span>
      {Array.from({ length: rows }, (_, i) => (
        <span className="sk sk-row" key={i} aria-hidden="true" />
      ))}
    </div>
  );
}

export function EmptyState({
  icon = "info",
  title,
  body,
  actions,
  page,
}: {
  icon?: IconName;
  title: string;
  body?: ReactNode;
  actions?: ReactNode;
  /** A whole page: a card with an h1. Otherwise a small block inside a card with an h2. */
  page?: boolean;
}) {
  const content = (
    <div className={page ? "empty" : "empty sm"}>
      <span className="empty-i">
        <Icon name={icon} size={20} />
      </span>
      {page ? <h1 tabIndex={-1}>{title}</h1> : <h2>{title}</h2>}
      {body ? <p>{body}</p> : null}
      {actions ? <div className="acts">{actions}</div> : null}
    </div>
  );
  return page ? <div className="card">{content}</div> : content;
}

/** An error from the API, in plain words, with a retry button when retrying can help. */
export function ErrorBlock({ error, onRetry, title }: { error: unknown; onRetry?: () => void; title?: string }) {
  const e = toAppError(error);
  const heading =
    title ??
    (e.kind === "rate_limited"
      ? "Too many requests"
      : e.kind === "network"
        ? "Cannot reach Persona Hub"
        : e.kind === "not_authorised"
          ? "You do not have access"
          : "This did not load");
  return (
    <div className="empty sm" role="alert">
      <span className="empty-i">
        <Icon name="alert" size={20} />
      </span>
      <h2>{heading}</h2>
      <p>{e.message}</p>
      {onRetry && e.kind !== "not_authorised" ? (
        <div className="acts">
          <button type="button" className="btn btn-sm" onClick={onRetry}>
            <Icon name="refresh" size={16} />
            <span>Try again</span>
          </button>
        </div>
      ) : null}
    </div>
  );
}
