import { Link } from "react-router-dom";
import { usePageTitle } from "../components/PageHeader";
import { EmptyState } from "../components/States";

export function NotFoundPage() {
  usePageTitle("Page not found");
  return (
    <div data-testid="not-found">
      <EmptyState
        page
        icon="help"
        title="Page not found"
        body="This page does not exist, or the link is out of date."
        actions={
          <Link className="btn btn-p" to="/">
            Go to home
          </Link>
        }
      />
    </div>
  );
}

export { NotFoundPage as Component };
