/**
 * My leads (/my-leads): the owner's rule (PRODUCTION-NOTES "My leads"): leads whose status is in
 * Discovery call done, Follow up, Interested or Not interested, the API's default_buckets.
 * "Owned by the caller" is the caller's scope, the same set Home counts as My leads / Team leads
 * (home_counts.my_leads): a PA's own leads, a manager's team (their own leads and their reports';
 * the PA filter narrows to one person, the manager included), leadership and admin every lead.
 */
import { useLocation } from "react-router-dom";
import { PageHeader } from "../../components/PageHeader";
import { useCurrentUser } from "../../shell/MeContext";
import { readListState } from "./leadsFilters";
import { LeadsList, sortWords } from "./LeadsList";
import "../../styles/lists.css";

export function MyLeadsPage() {
  const me = useCurrentUser();
  const { sort } = readListState(useLocation().search, me.role);
  const whose = me.role === "pa" ? "Leads you own" : me.role === "manager" ? "Your team's leads" : "Every lead";
  return (
    <div data-testid="my-leads-page">
      <PageHeader
        title="My leads"
        sub={`${whose} in Discovery call done, Follow up, Interested and Not interested, ${sortWords(sort)}`}
      />
      <LeadsList me={me} mode="mine" />
    </div>
  );
}

export { MyLeadsPage as Component };
