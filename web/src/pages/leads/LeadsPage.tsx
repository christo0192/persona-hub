/** Leads (/leads): every lead in the caller's scope, filtered on the server. */
import { useLocation } from "react-router-dom";
import { PageHeader } from "../../components/PageHeader";
import { useCurrentUser } from "../../shell/MeContext";
import { readListState } from "./leadsFilters";
import { LeadsList, sortWords } from "./LeadsList";
import "../../styles/lists.css";

export function LeadsPage() {
  const me = useCurrentUser();
  const { sort } = readListState(useLocation().search, me.role);
  const whose = me.role === "pa" ? "Your leads" : me.role === "manager" ? "Your team's leads" : "Every lead";
  return (
    <div data-testid="leads-page">
      <PageHeader title="Leads" sub={`${whose}, ${sortWords(sort)}`} />
      <LeadsList me={me} mode="all" />
    </div>
  );
}

export { LeadsPage as Component };
