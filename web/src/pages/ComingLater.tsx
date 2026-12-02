/**
 * Placeholder for the screens the next builders add (My leads, Leads, a lead, Personas, a
 * persona, Recent calls, a call, Search, Admin, Ops). Replace the route's `lazy` import in
 * app/router.tsx with the real page; delete this file when no route uses it.
 */
import { useLocation, useParams } from "react-router-dom";
import { PageHeader } from "../components/PageHeader";
import { EmptyState } from "../components/States";

export function ComingLater({ title }: { title: string }) {
  const params = useParams();
  const location = useLocation();
  const detail = Object.values(params).filter(Boolean).join(", ");
  const q = new URLSearchParams(location.search).get("q");
  return (
    <div data-testid="coming-later">
      <PageHeader title={detail ? `${title}: ${detail}` : title} sub={q ? `Search for "${q}"` : undefined} />
      <div className="card">
        <EmptyState icon="info" title="This screen is not built yet" body="It is part of the next build of Persona Hub." />
      </div>
    </div>
  );
}
