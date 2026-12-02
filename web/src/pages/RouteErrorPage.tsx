/** Shown when a route fails to load or a page throws while rendering. */
import { isRouteErrorResponse, Link, useRouteError } from "react-router-dom";
import { AppError, toAppError } from "../api/errors";
import { usePageTitle } from "../components/PageHeader";
import { EmptyState } from "../components/States";
import { NotFoundPage } from "./NotFoundPage";

export function RouteErrorPage() {
  const error = useRouteError();
  usePageTitle("Something went wrong");
  if (isRouteErrorResponse(error) && error.status === 404) return <NotFoundPage />;
  const appError = error instanceof AppError ? error : null;
  if (appError?.kind === "not_found") return <NotFoundPage />;
  // A new deploy can remove the chunk an open tab still points to: reloading fixes it.
  const chunk = error instanceof Error && /dynamically imported module|Importing a module script failed/i.test(error.message);
  return (
    <div className="route-error" data-testid="route-error">
      <EmptyState
        page
        icon="alert"
        title={chunk ? "Persona Hub was updated" : "Something went wrong"}
        body={chunk ? "Reload the page to get the new version." : toAppError(appError ?? null).message}
        actions={
          <>
            <button type="button" className="btn btn-p" onClick={() => window.location.reload()}>
              Reload
            </button>
            <Link className="btn" to="/">
              Go to home
            </Link>
          </>
        }
      />
    </div>
  );
}
