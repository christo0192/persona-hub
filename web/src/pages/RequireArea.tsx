import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { canSee, type Area } from "../auth/guard";
import { EmptyState } from "../components/States";
import { usePageTitle } from "../components/PageHeader";
import { ROLE_LABEL } from "../lib/labels";
import { useCurrentUser } from "../shell/MeContext";

const AREA_TEXT: Record<Area, string> = {
  admin: "Admin is open to leadership and admins only.",
  ops: "Ops is open to admins only.",
};

/** Wrap a page that only some roles may open. The database checks again on every call. */
export function RequireArea({ area, children }: { area: Area; children: ReactNode }) {
  const me = useCurrentUser();
  if (canSee(me.role, area)) return <>{children}</>;
  return <Denied text={`${AREA_TEXT[area]} You are signed in as ${ROLE_LABEL[me.role]}.`} />;
}

function Denied({ text }: { text: string }) {
  usePageTitle("You do not have access");
  return (
    <div data-testid="area-denied">
      <EmptyState
        page
        icon="lock"
        title="You do not have access"
        body={text}
        actions={
          <Link className="btn btn-p" to="/">
            Go to home
          </Link>
        }
      />
    </div>
  );
}
