/**
 * Which Admin sections a role sees, exactly as docs/api.md allows each function:
 * leadership and admin manage leadership access, program facts, playbook snippets and read the
 * access log; only admins see people and access, teams and pods, owners without a match and working
 * days.
 * The database checks the role again on every call.
 */
import type { AppRole } from "../../api/types";

export type AdminSectionId = "leadership" | "people" | "teams" | "owners" | "days" | "facts" | "snippets" | "log";

export interface AdminSection {
  id: AdminSectionId;
  label: string;
  adminOnly: boolean;
}

export const ADMIN_SECTIONS: AdminSection[] = [
  { id: "leadership", label: "Leadership access", adminOnly: false },
  { id: "people", label: "People and access", adminOnly: true },
  { id: "teams", label: "Teams and pods", adminOnly: true },
  { id: "owners", label: "Owners without a match", adminOnly: true },
  { id: "days", label: "Working days", adminOnly: true },
  { id: "facts", label: "Program facts", adminOnly: false },
  { id: "snippets", label: "Playbook snippets", adminOnly: false },
  { id: "log", label: "Access log", adminOnly: false },
];

export function adminSections(role: AppRole | null | undefined): AdminSection[] {
  if (role === "admin") return ADMIN_SECTIONS;
  if (role === "leadership") return ADMIN_SECTIONS.filter((s) => !s.adminOnly);
  return [];
}

/** The section to show for a ?tab= value: the first allowed one when the value is not allowed. */
export function pickSection(role: AppRole | null | undefined, wanted: string | null): AdminSectionId | null {
  const allowed = adminSections(role);
  return allowed.find((s) => s.id === wanted)?.id ?? allowed[0]?.id ?? null;
}

/** Program fact and playbook snippet actions by state (docs/api.md life cycle). */
export type RowAction = "edit" | "approve" | "retire" | "delete";

export function factActions(state: "draft" | "current" | "scheduled" | "retired"): RowAction[] {
  if (state === "draft") return ["edit", "approve", "delete"];
  if (state === "current") return ["edit", "retire"];
  return [];
}

export function snippetActions(state: "draft" | "active" | "retired"): RowAction[] {
  if (state === "draft") return ["edit", "approve", "delete"];
  if (state === "active") return ["edit", "retire"];
  return [];
}

/** Lower snake case, as admin_save_program_fact requires for a topic. */
export function validTopic(topic: string): boolean {
  return /^[a-z][a-z0-9_]*$/.test(topic) && topic.length <= 63;
}

/** "1, 2,3" -> [1, 2, 3]; null when any part is not a whole number. */
export function parseIds(text: string): number[] | null {
  const parts = text.split(/[\s,]+/).filter(Boolean);
  const out: number[] = [];
  for (const p of parts) {
    if (!/^\d+$/.test(p)) return null;
    out.push(Number(p));
  }
  return out;
}
