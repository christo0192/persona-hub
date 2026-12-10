/**
 * "Export to Excel" for one lead, in the page header's actions: every section of the lead and its
 * activity as a workbook, built from the API data (never from the page's layout), so it can be
 * placed anywhere on the page. The export code is loaded on click.
 */
import { useQueryClient } from "@tanstack/react-query";
import { ExportButton } from "../../components/ExportButton";
import { useCurrentUser } from "../../shell/MeContext";

export function ExportLeadButton({ leadId }: { leadId: string }) {
  const qc = useQueryClient();
  const me = useCurrentUser();
  return (
    <ExportButton
      noun="entries"
      testId="export-lead"
      job={async ({ signal, onProgress }) => {
        const { exportLeadFromPage } = await import("../../export/leadExport");
        return exportLeadFromPage({ qc, me, leadId, signal, onProgress });
      }}
    />
  );
}
