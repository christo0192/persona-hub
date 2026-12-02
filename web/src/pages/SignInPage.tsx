import { lazy, Suspense, useState } from "react";
import { Navigate, useSearchParams } from "react-router-dom";
import { loadDevSignIn } from "../auth";
import { useAuth } from "../auth/AuthProvider";
import { usePageTitle } from "../components/PageHeader";
import { LoadingBlock } from "../components/States";
import { SoloLayout } from "./SoloLayout";

const DevSignIn = loadDevSignIn ? lazy(loadDevSignIn) : null;

/** Only same-app paths are allowed as the place to return to after sign-in. */
export function safeNext(next: string | null): string {
  return next && next.startsWith("/") && !next.startsWith("//") && !next.startsWith("/signin") ? next : "/";
}

export function SignInPage() {
  const { client, status } = useAuth();
  const [params] = useSearchParams();
  const next = safeNext(params.get("next"));
  usePageTitle("Sign in");

  if (status === "signed_in") return <Navigate to={next} replace />;
  if (status === "loading") {
    return (
      <SoloLayout>
        <LoadingBlock label="Checking your session" />
      </SoloLayout>
    );
  }
  if (client.kind === "dev" && DevSignIn) {
    return (
      <SoloLayout>
        <Suspense fallback={<LoadingBlock />}>
          <DevSignIn />
        </Suspense>
      </SoloLayout>
    );
  }
  return <GoogleSignIn />;
}

function GoogleSignIn() {
  const { client } = useAuth();
  const [params] = useSearchParams();
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const refused = params.get("error_description") ?? params.get("error");

  return (
    <SoloLayout>
      <div className="card solo-card">
        <div className="card-b solo-b">
          <h1 tabIndex={-1}>Sign in</h1>
          <p className="muted">Use your company Google account.</p>
          {refused ? (
            <p className="err" role="alert">
              Sign-in was refused. Persona Hub is limited to company accounts.
            </p>
          ) : null}
          {failed ? (
            <p className="err" role="alert">
              Could not start sign-in. Check your connection and try again.
            </p>
          ) : null}
          <div className="acts mt16">
            <button
              type="button"
              className="btn btn-p"
              disabled={busy}
              onClick={async () => {
                setBusy(true);
                setFailed(false);
                try {
                  await client.signIn();
                } catch {
                  setFailed(true);
                  setBusy(false);
                }
              }}
            >
              Sign in with Google
            </button>
          </div>
        </div>
      </div>
    </SoloLayout>
  );
}
