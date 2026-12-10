/**
 * "Export to Excel" on the Leads card: every lead matching the filters on screen, in the table's
 * order. The export code (and the workbook writer) is loaded on click.
 */
import { useQueryClient } from "@tanstack/react-query";
import type { LeadFilterOptions, LeadFilters, LeadSort, Me } from "../../api/types";
import { ExportButton } from "../../components/ExportButton";

export function ExportLeadsButton({
  me,
  filters,
  sort,
  options,
  disabledReason,
}: {
  me: Me;
  filters: LeadFilters;
  sort: LeadSort;
  options: LeadFilterOptions | undefined;
  /** shown beside the button instead of starting an export (no lead status checked) */
  disabledReason?: string | null;
}) {
  const qc = useQueryClient();
  return (
    <ExportButton
      noun="leads"
      testId="export-leads"
      disabledReason={disabledReason}
      job={async ({ signal, onProgress }) => {
        const { exportLeadsFromPage } = await import("../../export/leadsExport");
        return exportLeadsFromPage({ qc, me, filters, sort, options, signal, onProgress });
      }}
    />
  );
}
