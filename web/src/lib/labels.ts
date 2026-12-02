/** Display words for the codes the API returns (docs/api.md "Codes"). App terms only. */
import type { AppRole, StatusBucket, TodoReason, TodoState } from "../api/types";

export const ROLE_LABEL: Record<AppRole, string> = {
  pa: "PA",
  manager: "Manager",
  leadership: "Leadership",
  admin: "Admin",
};

export const BUCKET_LABEL: Record<StatusBucket, string> = {
  dcd: "Discovery call done",
  fu: "Follow up",
  int: "Interested",
  ni: "Not interested",
  other: "Other statuses",
};

export const BUCKET_ORDER: StatusBucket[] = ["dcd", "fu", "int", "ni", "other"];

export type Tone = "ok" | "warn" | "bad" | "neu";

export const TODO_STATE: Record<TodoState, { label: string; tone: Tone }> = {
  overdue: { label: "Overdue", tone: "bad" },
  due_today: { label: "Due today", tone: "warn" },
  ready_to_enrol: { label: "Ready to enrol", tone: "ok" },
  promise_open: { label: "Promise open", tone: "warn" },
  first_call: { label: "First call", tone: "neu" },
  followup_due: { label: "Follow-up due", tone: "warn" },
  going_quiet: { label: "Going quiet", tone: "warn" },
  on_track: { label: "On track", tone: "ok" },
  waiting: { label: "Waiting", tone: "neu" },
  not_interested: { label: "Not interested", tone: "neu" },
  enrolled: { label: "Enrolled", tone: "ok" },
  other_status: { label: "Other status", tone: "neu" },
};

export const TODO_REASON: Record<TodoReason, string> = {
  overdue_promise: "Promise overdue",
  promise_due_today: "Promise due today",
  ready_to_enrol: "Ready to enrol",
  new_no_call: "Not called yet",
  followup_due: "Follow-up date reached",
  going_quiet: "No connected call in 3 days",
};
