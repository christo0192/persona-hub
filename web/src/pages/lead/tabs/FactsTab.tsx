/** Facts and activity: the lead's facts as a grid, then everything that happened on it, dated. */
import type { OpenLead } from "../../../api/types";
import { fmt } from "../../../lib/format";
import { LeadActivity, type ActivityPages } from "../Activity";
import { Section } from "../parts/Section";
import { LeadSummary } from "../Summary";

export function FactsTab({ data, canMark, pages }: { data: OpenLead; canMark: boolean; pages: ActivityPages }) {
  return (
    <div className="lp" data-testid="tab-facts">
      <LeadSummary data={data} canMark={canMark} />
      <Section
        title="Activity"
        count={`${fmt(pages.rows.length)}${pages.hasMore ? "+" : ""}`}
        right={<span className="lx-note">From the CRM, call analysis and Persona Hub</span>}
        flush
        testId="lead-activity-card"
      >
        <LeadActivity pages={pages} />
      </Section>
    </div>
  );
}
