/**
 * Teams and pods (admin): where teams come from (HR reporting lines or the pod mapping), the
 * mapping's health, every pod in use with its leader decision and the suggestion, the preview of
 * a switch, the switch itself, and the people and names the mapping does not place.
 *   admin_teams, admin_decide_pod, admin_set_team_source, admin_apply_teams, admin_list_people,
 *   admin_add_owner_alias (AliasForm)
 * A switch, or a decision while teams come from the pod mapping, moves leads in batches: the page
 * calls admin_apply_teams until nothing remains, with a progress line; after a reload it continues
 * an apply the database says is under way. A decision in HR mode never moves a lead; leads out of
 * step with their team move only when an admin presses "Apply now", which says how many. The flip
 * asks the admin to type the number of leads that change. The database checks the role, the gates
 * and the previewed number again.
 */
import { useEffect, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { toAppError, type AppError } from "../../api/errors";
import { api } from "../../api/functions";
import type { AdminTeams, PersonRow, PodDecision, PodTeamRow, TeamsApplied } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { fmt, pl } from "../../lib/format";
import { useWritesPaused } from "../../state/writeGate";
import { AliasForm } from "./AccessSections";
import { PausedNote, useConfirmedWrite, when, WriteStatus } from "./common";
import {
  applyingLine,
  flipBlocked,
  leaderNote,
  MAP_STATE_WHY,
  mappingLine,
  previewHeading,
  previewLine,
  sourceLine,
  suggestion,
  teamError,
} from "./teams";

const TEAM_QUERIES = [["admin_teams"], ["me"], ["admin_list_people"]];
export const APPLY_BATCH = 5000;

/**
 * Moves the remaining leads, one admin_apply_teams call at a time, until none remain. Starts by
 * itself when the database says an apply is under way (a reload, or another tab that stopped).
 */
export function useApplyLoop(teams: AdminTeams | undefined) {
  const qc = useQueryClient();
  const paused = useWritesPaused();
  const [remaining, setRemaining] = useState<number | null>(null);
  const [error, setError] = useState<AppError | null>(null);
  const running = useRef(false);

  const run = async (left: number) => {
    if (running.current) return;
    running.current = true;
    setError(null);
    setRemaining(left);
    try {
      let rest = left;
      for (let i = 0; rest > 0 && i < 1000; i += 1) {
        const out: TeamsApplied = await api.admin_apply_teams({ p_batch: APPLY_BATCH });
        rest = out.remaining;
        setRemaining(rest);
        if (out.applied === 0 && rest > 0) break; // nothing moved: let the page show the state
      }
    } catch (e) {
      setError(toAppError(e));
    } finally {
      running.current = false;
      TEAM_QUERIES.forEach((k) => void qc.invalidateQueries({ queryKey: k }));
    }
  };

  const pending = teams?.apply.pending ? teams.apply.remaining : 0;
  useEffect(() => {
    if (pending > 0 && !paused && !running.current && !error) void run(pending);
    // run is stable enough: it only reads refs and setters
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pending, paused]);

  return {
    /** after a write that moved the first batch */
    continueFrom: (r: TeamsApplied) => {
      if (r.remaining > 0) void run(r.remaining);
      else setRemaining(0);
    },
    remaining,
    busy: remaining != null && remaining > 0 && error == null,
    error,
    retry: () => {
      setError(null);
      if (remaining) void run(remaining);
    },
  };
}

type ApplyLoop = ReturnType<typeof useApplyLoop>;

export function TeamsSection() {
  const q = useQuery<AdminTeams, AppError>({
    queryKey: ["admin_teams"],
    queryFn: ({ signal }) => api.admin_teams({ signal }),
  });
  const loop = useApplyLoop(q.data);
  if (q.isPending) {
    return (
      <div className="card">
        <LoadingBlock rows={4} label="Loading teams and pods" />
      </div>
    );
  }
  if (q.isError) {
    return (
      <div className="card">
        <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
      </div>
    );
  }
  const t = q.data;
  return (
    <div className="stack" data-testid="admin-teams">
      <SourceCard t={t} loop={loop} />
      <PodsCard t={t} loop={loop} />
      <UnmappedCard t={t} />
      <UnmatchedCard t={t} />
    </div>
  );
}

function ApplyStatus({ loop }: { loop: ApplyLoop }) {
  if (loop.error) {
    return (
      <div className="wres bad" role="alert" data-testid="teams-applying">
        <span>
          {teamError(loop.error)} {loop.remaining ? applyingLine(loop.remaining) : null}
        </span>
        <button type="button" className="btn btn-sm" onClick={loop.retry}>
          Try again
        </button>
      </div>
    );
  }
  if (loop.remaining == null) return null;
  return (
    <p className="wres ok" role="status" data-testid="teams-applying">
      <span>{loop.remaining > 0 ? applyingLine(loop.remaining) : "Every lead now has its team's manager."}</span>
    </p>
  );
}

function SourceCard({ t, loop }: { t: AdminTeams; loop: ApplyLoop }) {
  const p = t.preview;
  const toPod = p.to === "pod";
  const blocked = flipBlocked(t);
  const w = useConfirmedWrite<{ n: number }, TeamsApplied & { leads_changing: number }>({
    run: (v) => api.admin_set_team_source({ p_source: p.to, p_expect_leads: v.n, p_batch: APPLY_BATCH }),
    invalidate: TEAM_QUERIES,
    success: (r) =>
      `${r.team_source === "pod" ? "Teams now come from the pod mapping." : "Teams come from HR reporting lines again."} ${fmt(r.leads_changing)} ${pl(r.leads_changing, "lead")} ${r.leads_changing === 1 ? "changes" : "change"} manager.`,
    onDone: (r) => loop.continueFrom(r),
    failure: teamError,
  });
  const cols: Column<AdminTeams["preview"]["managers"][number]>[] = [
    { id: "name", header: "Manager", cell: (r) => r.name ?? <span className="muted">No name</span> },
    { id: "now", header: "Leads now", num: true, cell: (r) => <span className="num">{fmt(r.leads_now)}</span> },
    { id: "after", header: "Leads after", num: true, cell: (r) => <span className="num">{fmt(r.leads_after)}</span> },
    {
      id: "si",
      header: "Signed in",
      cell: (r) => <StatusDot label={!r.is_active ? "Not active in HR" : r.signed_in ? "Yes" : "Not yet"} tone={!r.is_active ? "bad" : r.signed_in ? "ok" : "neu"} />,
    },
  ];
  return (
    <Card title="Who manages which leads" sub="A lead is seen by its owner, the owner's manager, leadership and admins" testId="teams-source">
      <p data-testid="teams-source-line">
        <b>{sourceLine(t)}</b>
      </p>
      <p className="sm muted mt4" data-testid="teams-mapping">
        {mappingLine(t, when)}
      </p>
      <ApplyStatus loop={loop} />
      <h3 className="mt16 mb8">{previewHeading(p)}</h3>
      <p data-testid="teams-preview">{previewLine(p)}</p>
      {p.managers.length ? (
        <div className="mt8">
          <DataTable caption="Managers whose leads would change" columns={cols} rows={p.managers} getRowId={(r) => String(r.person_id)} testId="teams-preview-table" />
        </div>
      ) : null}
      <PausedNote />
      {blocked ? (
        <p className="wres bad mt8" role="status" data-testid="flip-blocked">
          <span>{blocked}</span>
        </p>
      ) : null}
      <div className="acts mt8">
        <button
          type="button"
          className="btn btn-p"
          disabled={!!blocked || w.paused || loop.busy || !!w.asking}
          onClick={() =>
            w.ask(
              { n: p.leads_changing },
              toPod ? "Use the pod mapping for teams?" : "Go back to HR reporting lines?",
              toPod ? "Use the pod mapping" : "Go back to HR",
              {
                detail: `${fmt(p.leads_changing)} ${pl(p.leads_changing, "lead")} ${p.leads_changing === 1 ? "changes" : "change"} manager at once. Pods on the leads list and the lead page follow at the next data refresh.`,
                expect: String(p.leads_changing),
                expectLabel: `Type the number of leads that change manager (${p.leads_changing}) to confirm`,
              },
            )
          }
        >
          {toPod ? "Use the pod mapping for teams" : "Go back to HR reporting lines"}
        </button>
      </div>
      <WriteStatus w={w} testId="flip-confirm" />
      <ApplyNow t={t} loop={loop} />
    </Card>
  );
}

/** Leads out of step with their team and no apply under way: moved only when an admin asks. */
function ApplyNow({ t, loop }: { t: AdminTeams; loop: ApplyLoop }) {
  const n = t.warnings.out_of_step;
  const w = useConfirmedWrite<null, TeamsApplied>({
    run: () => api.admin_apply_teams({ p_batch: APPLY_BATCH }),
    invalidate: TEAM_QUERIES,
    success: (r) => `${fmt(r.applied)} ${pl(r.applied, "lead")} moved to their team's manager.`,
    onDone: (r) => loop.continueFrom(r),
    failure: teamError,
  });
  if (!n || t.apply.pending || loop.busy) return w.result ? <WriteStatus w={w} testId="apply-now-confirm" /> : null;
  return (
    <div className="mt16" data-testid="apply-now">
      <p className="wres bad" role="status">
        <span>
          {fmt(n)} {pl(n, "lead does", "leads do")} not have {n === 1 ? "its" : "their"} team&rsquo;s manager. This should be 0 unless an
          apply was stopped: report it if you did not expect it.
        </span>
      </p>
      <div className="acts mt8">
        <button
          type="button"
          className="btn"
          disabled={w.paused || !!w.asking}
          onClick={() =>
            w.ask(null, `Move ${fmt(n)} ${pl(n, "lead")} to their team's manager now?`, "Apply now", {
              detail: `${fmt(n)} ${pl(n, "lead")} change manager, in batches of ${fmt(APPLY_BATCH)}.`,
            })
          }
        >
          Apply now
        </button>
      </div>
      <WriteStatus w={w} testId="apply-now-confirm" />
    </div>
  );
}

function LeaderCell({ p }: { p: PodTeamRow }) {
  if (p.decision === "leader" && p.leader) {
    const note = leaderNote(p);
    return (
      <>
        {p.leader.name ?? <span className="muted">No name</span>}
        {note ? <span className="cs err">{note}</span> : null}
      </>
    );
  }
  if (p.decision === "no_leader") return <>No leader: leadership and admin only</>;
  return <span className="muted">Not decided</span>;
}

function PodsCard({ t, loop }: { t: AdminTeams; loop: ApplyLoop }) {
  const [open, setOpen] = useState<PodTeamRow | null>(null);
  const cols: Column<PodTeamRow>[] = [
    {
      id: "pod",
      header: "Pod",
      cell: (p) => (
        <>
          {p.pod}
          {!p.in_use ? <span className="cs">Nobody in it now</span> : null}
        </>
      ),
    },
    { id: "people", header: "People", num: true, cell: (p) => <span className="num">{fmt(p.active_members)}</span> },
    { id: "leads", header: "Leads", num: true, cell: (p) => <span className="num">{fmt(p.owned_leads)}</span> },
    { id: "leader", header: "Leader", cell: (p) => <LeaderCell p={p} /> },
    {
      id: "sugg",
      header: "Suggestion",
      cell: (p) => {
        const s = suggestion(p);
        return s.muted ? <span className="muted">{s.text}</span> : <>{s.text}</>;
      },
    },
    {
      id: "act",
      header: "Action",
      hideHeader: true,
      cell: (p) => (
        <button type="button" className="btn btn-sm" onClick={() => setOpen(p)} aria-label={`Decide the leader of ${p.pod}`}>
          Decide
        </button>
      ),
    },
  ];
  return (
    <Card title="Pods and their leaders" sub="A pod's leader sees the leads of everyone in the pod once teams come from the pod mapping" flush testId="teams-pods">
      {t.pods.length ? (
        <DataTable caption="Pods and their leaders" columns={cols} rows={t.pods} getRowId={(p) => p.pod_key} testId="pods-table" />
      ) : (
        <EmptyState title="No pod yet" body="Pods appear once the pod mapping has been read." />
      )}
      {open ? <PodForm key={open.pod_key} pod={open} t={t} loop={loop} onClose={() => setOpen(null)} /> : null}
    </Card>
  );
}

function PodForm({ pod, t, loop, onClose }: { pod: PodTeamRow; t: AdminTeams; loop: ApplyLoop; onClose: () => void }) {
  const start: PodDecision =
    pod.decision !== "undecided" ? pod.decision : pod.proposal.kind === "leader" ? "leader" : pod.proposal.kind === "no_leader" ? "no_leader" : "undecided";
  const startPerson =
    pod.decision === "leader" && pod.leader
      ? { person_id: pod.leader.person_id, name: pod.leader.name }
      : pod.proposal.kind === "leader" && pod.proposal.person_id != null
        ? { person_id: pod.proposal.person_id, name: pod.proposal.name }
        : null;
  const [decision, setDecision] = useState<PodDecision>(start);
  const [person, setPerson] = useState<{ person_id: number; name: string | null } | null>(startPerson);
  const [text, setText] = useState("");
  const [query, setQuery] = useState<string | null>(null);
  const found = useQuery({
    queryKey: ["admin_list_people", query, "pod-leader"],
    queryFn: ({ signal }) => api.admin_list_people({ p_q: query }, { signal }),
    enabled: query != null,
  });
  const w = useConfirmedWrite<{ decision: PodDecision; person: { person_id: number; name: string | null } | null }, TeamsApplied>({
    run: (v) => api.admin_decide_pod({ p_pod: pod.pod, p_decision: v.decision, p_person_id: v.person?.person_id ?? null }),
    invalidate: TEAM_QUERIES,
    success: (_r, v) =>
      v.decision === "leader"
        ? `${v.person?.name ?? "The person"} now leads ${pod.pod}.`
        : v.decision === "no_leader"
          ? `${pod.pod} now has no leader.`
          : `${pod.pod} is not decided any more.`,
    // only a decision in pod mode moves leads; in HR mode the page never starts an apply from it
    onDone: (r) => {
      if (r.team_source === "pod") loop.continueFrom(r);
    },
    failure: teamError,
  });
  const rows: PersonRow[] = (found.data?.rows ?? []).filter((r) => r.is_active).slice(0, 10);
  const podMode = t.team_source === "pod";
  const people = `${fmt(pod.active_members)} ${pl(pod.active_members, "person", "people")}`;
  const ask = () => {
    if (decision === "leader" && !person) return;
    const who = person?.name ?? "this person";
    const question =
      decision === "leader" ? `Make ${who} the leader of ${pod.pod}?` : decision === "no_leader" ? `Give ${pod.pod} no leader?` : `Mark ${pod.pod} as not decided?`;
    const detail = !podMode
      ? "Teams come from HR now, so nothing changes until teams come from the pod mapping."
      : decision === "leader"
        ? `${who} sees the leads of the pod's ${people} at once.`
        : "The pod's leads are then seen only by their owners, leadership and admin, at once.";
    w.ask({ decision, person: decision === "leader" ? person : null }, question, "Save", { detail, danger: podMode && decision !== "leader" });
  };
  return (
    <div className="card-b alias" data-testid="pod-form">
      <h3>Decide the leader of {pod.pod}</h3>
      <fieldset className="pick mt8">
        <legend className="flabel">Who sees this pod&rsquo;s leads</legend>
        {(
          [
            ["leader", "A person leads it"],
            ["no_leader", "No leader: leadership and admin only"],
            ["undecided", "Not decided yet"],
          ] as const
        ).map(([value, label]) => (
          <label key={value} className="lsr">
            <input type="radio" name="pod-decision" checked={decision === value} onChange={() => setDecision(value)} />
            <span className="lsr-t">{label}</span>
          </label>
        ))}
      </fieldset>
      {decision === "leader" ? (
        <>
          <p className="sm mt8" data-testid="pod-leader-pick">
            {person ? <>Leader: <b>{person.name ?? `Person ${person.person_id}`}</b></> : <span className="muted">Find the person below</span>}
          </p>
          <form
            className="asearch mt8"
            role="search"
            aria-label="Find the leader"
            onSubmit={(e) => {
              e.preventDefault();
              setQuery(text.trim() || null);
            }}
          >
            <label htmlFor="pod-q" className="vh">
              Find the leader
            </label>
            <input id="pod-q" className="inp" type="search" value={text} onChange={(e) => setText(e.target.value)} placeholder="Name or email" />
            <button type="submit" className="btn btn-sm">
              Find
            </button>
          </form>
          {query != null ? (
            found.isPending ? (
              <LoadingBlock rows={2} />
            ) : found.isError ? (
              <ErrorBlock error={found.error} onRetry={() => void found.refetch()} />
            ) : rows.length ? (
              <fieldset className="pick mt8">
                <legend className="vh">Active people found</legend>
                {rows.map((r) => (
                  <label key={r.person_id} className="lsr">
                    <input type="radio" name="pod-person" checked={person?.person_id === r.person_id} onChange={() => setPerson({ person_id: r.person_id, name: r.name })} />
                    <span className="lsr-t">
                      {r.name ?? r.email}
                      <span className="cs">{[r.role && r.role !== "none" ? r.role : "No role", r.pod].filter(Boolean).join(", ")}</span>
                    </span>
                  </label>
                ))}
              </fieldset>
            ) : (
              <p className="muted mt8">Nobody active matches</p>
            )
          ) : null}
        </>
      ) : null}
      <div className="acts mt8">
        <button type="button" className="btn btn-p btn-sm" disabled={(decision === "leader" && !person) || w.paused || loop.busy} onClick={ask}>
          Save
        </button>
        <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>
          Close
        </button>
      </div>
      <WriteStatus w={w} testId="pod-confirm" />
    </div>
  );
}

function UnmappedCard({ t }: { t: AdminTeams }) {
  if (!t.mapping.configured) return null;
  const cols: Column<AdminTeams["unmapped_people"][number]>[] = [
    { id: "name", header: "Name", cell: (r) => r.name ?? <span className="muted">No name</span> },
    { id: "why", header: "Why", cell: (r) => MAP_STATE_WHY[r.map_state] ?? r.map_state },
    { id: "pod", header: "HR pod", cell: (r) => r.hr_pod ?? <span className="muted">None</span> },
  ];
  return (
    <Card title="People the mapping does not place" sub="Active people the pod mapping does not place. Their HR pod is used instead" flush testId="unmapped-people">
      {t.unmapped_people.length ? (
        <DataTable caption="People the mapping does not place" columns={cols} rows={t.unmapped_people} getRowId={(r) => String(r.person_id)} />
      ) : (
        <EmptyState icon="checkc" title="The mapping places every active person" />
      )}
    </Card>
  );
}

function UnmatchedCard({ t }: { t: AdminTeams }) {
  const [alias, setAlias] = useState<string | null>(null);
  if (!t.mapping.configured) return null;
  const cols: Column<AdminTeams["unmatched_spellings"][number]>[] = [
    {
      id: "name",
      header: "Name in the mapping",
      cell: (r) => (
        <>
          {r.pa_name}
          {r.match_state === "ambiguous" ? <span className="cs">Matches more than one person</span> : null}
        </>
      ),
    },
    { id: "pod", header: "Pod", cell: (r) => r.pod ?? <span className="muted">None</span> },
    {
      id: "act",
      header: "Action",
      hideHeader: true,
      cell: (r) => (
        <button type="button" className="btn btn-sm" onClick={() => setAlias(r.pa_name)} aria-label={`Match ${r.pa_name} to a person`}>
          Match
        </button>
      ),
    },
  ];
  return (
    <Card
      title="Names in the mapping that match nobody"
      sub="Each name is matched to HR by PA name, then by known names. Matching a name to a person places them at the next data refresh, and also gives them the leads the CRM shows under that name"
      flush
      testId="unmatched-spellings"
    >
      {t.unmatched_spellings.length ? (
        <DataTable caption="Names in the mapping that match nobody" columns={cols} rows={t.unmatched_spellings} getRowId={(r) => r.pa_name} />
      ) : (
        <EmptyState icon="checkc" title="Every name in the mapping matches one person" />
      )}
      {alias ? <AliasForm alias={alias} onClose={() => setAlias(null)} invalidate={[["admin_teams"]]} /> : null}
    </Card>
  );
}
