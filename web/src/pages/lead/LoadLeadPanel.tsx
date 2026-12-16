/**
 * "Load this lead": the offer for an exact lead id that shows nothing, then the request's states
 * (api/leadLoad.ts). Used on the search page and on the lead-not-found page. Shows `fallback` (the
 * page's own words) while the status loads, and instead of the offer when loading is off for the
 * person or for everyone, or the status cannot be read. Every answer that the lead is not there
 * reads the same, whatever the reason.
 */
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { loadWords, offerShown, useLeadLoad, useLeadLoadStatus, type LoadAction } from "../../api/leadLoad";
import { EmptyState } from "../../components/States";
import { leadHref } from "../leads/cells";

export function LoadLeadPanel({
  leadId,
  title,
  fallback,
  page,
  onOpen,
}: {
  leadId: string;
  /** the page's own title for the offer ("Lead not found", "No leads match ...") */
  title: string;
  fallback: ReactNode;
  /** a whole page (the lead-not-found page) rather than a block inside a card */
  page?: boolean;
  /** on the lead page: open the loaded lead in place (with the line shown above it); else a link */
  onOpen?: (note: string) => void;
}) {
  const status = useLeadLoadStatus(true);
  const load = useLeadLoad(leadId);
  if (!status.isSuccess || !offerShown(status.data)) return <>{fallback}</>;
  const words = loadWords(load.view, leadId, title, status.data.reason === "hours");

  const action = (kind: LoadAction) => {
    switch (kind) {
      case "load":
      case "retry":
        return (
          <button type="button" className="btn btn-p" onClick={() => void load.ask()} data-testid="load-lead">
            {kind === "retry" ? "Try again" : "Load this lead"}
          </button>
        );
      case "check":
        return (
          <button type="button" className="btn" onClick={load.check}>
            Check again
          </button>
        );
      case "open":
        return onOpen ? (
          <button type="button" className="btn btn-p" onClick={() => onOpen(words.body)}>
            Open lead
          </button>
        ) : (
          <Link className="btn btn-p" to={leadHref(leadId)}>
            Open lead
          </Link>
        );
      case "leads":
        return (
          <Link className="btn" to="/leads">
            Go to leads
          </Link>
        );
      default:
        return words.busy ? (
          <button type="button" className="btn btn-p" disabled>
            Loading
          </button>
        ) : null;
    }
  };

  return (
    <div data-testid="load-lead-panel" data-state={load.view.kind} aria-live="polite">
      <EmptyState page={page} icon="search" title={words.title} body={words.body} actions={action(words.action)} />
    </div>
  );
}
