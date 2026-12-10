/**
 * Words for Teams and pods (docs/api.md, admin_teams): the source line, the mapping line, the
 * preview, why the switch is blocked, suggestions, decisions and errors. Pure functions, so the
 * Admin section and the Ops card say the same thing.
 */
import type { AppError } from "../../api/errors";
import type { AdminTeams, MapState, PodTeamRow, TeamPreview } from "../../api/types";
import { fmt, pl } from "../../lib/format";

type When = (ts: string | null | undefined) => string;

export function sourceLine(t: AdminTeams): string {
  return t.team_source === "pod"
    ? "Teams come from the pod mapping. A pod's leader sees the leads of everyone in the pod."
    : "Teams come from HR reporting lines. A manager sees the leads of the people who report to them in HR.";
}

const HELD_WHY: Record<string, string> = { empty: "it was empty", shrank: "it shrank", too_many_pods: "it had too many pods" };

export function mappingLine(t: AdminTeams, when: When): string {
  const m = t.mapping;
  if (!m.configured || !m.last_good_at) {
    return m.status === "error" && m.read_at
      ? `The pod mapping could not be read at ${when(m.read_at)}, and no earlier mapping was read.`
      : "The pod mapping has not been read yet.";
  }
  if (m.status === "held") {
    const why = (m.reason && HELD_WHY[m.reason]) || "it did not pass the checks";
    return `The pod mapping read at ${when(m.read_at)} looked wrong (${why}), so the mapping of ${when(m.last_good_at)} is still used.`;
  }
  if (m.status === "error") {
    return `The pod mapping could not be read${m.read_at ? ` at ${when(m.read_at)}` : ""}, so the mapping of ${when(m.last_good_at)} is still used.`;
  }
  const names = m.spellings != null ? `${fmt(m.spellings)} ${pl(m.spellings, "name")}` : "names";
  const pods = m.labels != null ? ` in ${fmt(m.labels)} ${pl(m.labels, "pod")}` : "";
  return `Pod mapping read ${when(m.last_good_at)}: ${names}${pods}.`;
}

export function previewHeading(p: TeamPreview): string {
  return p.to === "pod" ? "If teams came from the pod mapping" : "If teams went back to HR";
}

export function previewLine(p: TeamPreview): string {
  if (!p.leads_changing) {
    return p.people_changing
      ? `No lead would change manager. ${fmt(p.people_changing)} active ${pl(p.people_changing, "person", "people")} would have a different manager.`
      : "No lead would change manager.";
  }
  const parts = [
    p.leads_gain_manager ? `${fmt(p.leads_gain_manager)} gain one` : null,
    p.leads_lose_manager ? `${fmt(p.leads_lose_manager)} lose theirs and are then seen only by their owner, leadership and admin` : null,
    p.leads_move ? `${fmt(p.leads_move)} move to another manager` : null,
  ].filter(Boolean);
  const people = p.people_changing
    ? ` ${fmt(p.people_changing)} active ${pl(p.people_changing, "person", "people")} would have a different manager.`
    : "";
  return `${fmt(p.leads_changing)} ${pl(p.leads_changing, "lead")} would change manager: ${parts.join(", ")}.${people}`;
}

/** Why the switch to the pod mapping is not offered; null when it is. Going back to HR is never blocked here. */
export function flipBlocked(t: AdminTeams): string | null {
  if (t.team_source === "pod") return null;
  if (!t.mapping.last_good_at) return "The pod mapping has not been read yet.";
  const n = t.warnings.pods_undecided;
  if (n) return `Decide every pod in use first: ${fmt(n)} ${n === 1 ? "is" : "are"} not decided.`;
  return null;
}

export function applyingLine(remaining: number): string {
  return `Teams are being applied: ${fmt(remaining)} ${pl(remaining, "lead")} left.`;
}

export function suggestion(p: PodTeamRow): { text: string; muted: boolean } {
  const s = p.proposal;
  if (s.kind === "leader") return { text: `${s.name ?? "Someone"} (name found in the managers' pod)`, muted: false };
  if (s.kind === "no_leader") return { text: "No leader (set in the source file)", muted: false };
  if (s.note === "several_candidates") return { text: "None: several names match", muted: true };
  return { text: "None: no name matches", muted: true };
}

export function leaderNote(p: PodTeamRow): string | null {
  if (p.warnings.includes("leader_inactive")) return "No longer active in HR: nobody manages this pod";
  if (p.warnings.includes("leader_not_manager")) return "Not a manager in HR: nobody manages this pod";
  return null;
}

export const MAP_STATE_WHY: Record<MapState, string> = {
  not_loaded: "Mapping not read yet",
  pa_name: "Placed by PA name",
  alias: "Placed by a known name",
  no_row: "No row in the mapping",
  empty_pod: "Their row has no pod",
  conflict: "Their names give different pods",
  ambiguous: "Their name is shared with someone else",
};

/** The message for a refused team change, by the database's detail. */
export function teamError(e: AppError): string {
  switch (e.detail) {
    case "preview_stale":
      return "The numbers changed since this page loaded. Check them again and confirm.";
    case "sync_running":
      return "A data refresh is writing now (it holds teams while it writes, usually a few minutes). Try again when it ends.";
    case "admin_busy":
      return "Another admin is changing teams right now. Try again in a moment.";
    case "leader_not_manager":
      return "Only an active manager in HR can lead a pod.";
    case "pods_undecided":
      return "Decide every pod in use first.";
    case "mapping_not_loaded":
      return "The pod mapping has not been read yet.";
    default:
      return e.message;
  }
}

/** The Ops card's warnings: only those above 0, in this order. */
export function opsWarnings(t: AdminTeams): { text: string; danger: boolean }[] {
  const w = t.warnings;
  const out: { text: string; danger: boolean }[] = [];
  if (w.pods_undecided) {
    out.push({
      text:
        t.team_source === "pod"
          ? `${fmt(w.pods_undecided)} ${pl(w.pods_undecided, "pod")} in use ${w.pods_undecided === 1 ? "has" : "have"} no leader decided: their leads are seen only by their owners, leadership and admin.`
          : `${fmt(w.pods_undecided)} ${pl(w.pods_undecided, "pod")} in use ${w.pods_undecided === 1 ? "is" : "are"} not decided yet.`,
      danger: false,
    });
  }
  if (w.leaders_inactive) out.push({ text: `${fmt(w.leaders_inactive)} pod ${pl(w.leaders_inactive, "leader")} ${w.leaders_inactive === 1 ? "is" : "are"} no longer active in HR.`, danger: false });
  if (w.leaders_not_manager) out.push({ text: `${fmt(w.leaders_not_manager)} pod ${pl(w.leaders_not_manager, "leader")} ${w.leaders_not_manager === 1 ? "is" : "are"} not a manager in HR.`, danger: false });
  if (w.people_unplaced) out.push({ text: `${fmt(w.people_unplaced)} active ${pl(w.people_unplaced, "person is", "people are")} not placed by the mapping (their HR pod is used).`, danger: false });
  if (w.spellings_ambiguous) out.push({ text: `${fmt(w.spellings_ambiguous)} ${pl(w.spellings_ambiguous, "name")} in the mapping ${w.spellings_ambiguous === 1 ? "matches" : "match"} two people.`, danger: false });
  if (w.out_of_step) {
    out.push(
      t.apply.pending
        ? { text: applyingLine(w.out_of_step), danger: false }
        : { text: `${fmt(w.out_of_step)} ${pl(w.out_of_step, "lead is", "leads are")} out of step with their team. This should be 0: report it.`, danger: true },
    );
  }
  return out;
}
