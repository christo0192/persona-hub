/** Everything behind sign-in: decide the view from the session and api.me(), then the shell. */
import { Navigate, Outlet, useLocation } from "react-router-dom";
import { useMe } from "../api/queries";
import { useAuth } from "../auth/AuthProvider";
import { decideView } from "../auth/guard";
import { ErrorBlock, LoadingBlock } from "../components/States";
import { Shell } from "../shell/Shell";
import { NoAccessPage } from "./NoAccessPage";
import { SoloLayout } from "./SoloLayout";

export function RootRoute() {
  const { status } = useAuth();
  const location = useLocation();
  const me = useMe(status === "signed_in");
  const view = decideView({ auth: status, me: { status: me.status, error: me.error } });

  switch (view) {
    case "signin": {
      const next = location.pathname + location.search;
      return <Navigate to={next === "/" ? "/signin" : `/signin?next=${encodeURIComponent(next)}`} replace />;
    }
    case "loading":
      return (
        <SoloLayout>
          <LoadingBlock label="Loading Persona Hub" />
        </SoloLayout>
      );
    case "no_access":
      return <NoAccessPage />;
    case "error":
      return (
        <SoloLayout>
          <div className="card">
            <ErrorBlock error={me.error} onRetry={() => void me.refetch()} title="Persona Hub did not load" />
          </div>
        </SoloLayout>
      );
    case "app":
      return me.data ? (
        <Shell me={me.data}>
          <Outlet />
        </Shell>
      ) : null;
  }
}
