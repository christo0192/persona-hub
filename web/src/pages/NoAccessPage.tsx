import { useAuth } from "../auth/AuthProvider";
import { EmptyState } from "../components/States";
import { usePageTitle } from "../components/PageHeader";
import { useSignOut } from "../shell/Shell";
import { SoloLayout } from "./SoloLayout";

/** A signed-in person with no role (not in HR, inactive, disabled, or not on any list). Shows no data. */
export function NoAccessPage() {
  const { session } = useAuth();
  const signOut = useSignOut();
  usePageTitle("You do not have access");
  const email = session?.user.email;
  return (
    <SoloLayout>
      <div data-testid="no-access">
        <EmptyState
          page
          icon="lock"
          title="You do not have access"
          body={
            <>
              {email ? <>You are signed in as {email}, but </> : <>You are signed in, but </>}
              Persona Hub has no role for this account. Ask your manager or an admin to set you up. If you
              joined or moved teams recently, try again after the next data refresh.
            </>
          }
          actions={
            <button type="button" className="btn" onClick={() => void signOut()}>
              Sign out
            </button>
          }
        />
      </div>
    </SoloLayout>
  );
}
