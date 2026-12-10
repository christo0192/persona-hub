/**
 * Admin sections about who can use Persona Hub:
 *   Leadership access (leadership and admin): admin_list_leadership, admin_add_leadership,
 *     admin_remove_leadership
 *   People and access (admin): admin_list_users, admin_set_user_disabled, admin_list_people
 *   Owners without a match (admin): admin_unmatched_owners, admin_add_owner_alias (AliasForm is
 *     also used by Teams and pods to match a name in the pod mapping)
 *   Working days (admin): admin_list_work_days, admin_set_work_day
 */
import { useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { useKeysetList } from "../../api/keyset";
import type { AppUserRow, LeadershipEntry, PersonRow, UnmatchedOwners, WorkDays } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { fmt, longDay } from "../../lib/format";
import { useCurrentUser } from "../../shell/MeContext";
import { Field, PausedNote, StatusArea, unknown, useConfirmedWrite, when, WriteStatus } from "./common";

// ---------------------------------------------------------------------------
// Leadership access
// ---------------------------------------------------------------------------

export function LeadershipSection() {
  const q = useQuery<LeadershipEntry[], AppError>({
    queryKey: ["admin_list_leadership"],
    queryFn: ({ signal }) => api.admin_list_leadership({ signal }),
  });
  const [email, setEmail] = useState("");
  const [note, setNote] = useState("");
  const [formErr, setFormErr] = useState<string | null>(null);

  const add = useConfirmedWrite<{ email: string; note: string | null }, { email: string }>({
    run: (v) => api.admin_add_leadership({ p_email: v.email, p_note: v.note }),
    invalidate: [["admin_list_leadership"]],
    success: (r) => `${r.email} now has leadership access.`,
    onDone: () => {
      setEmail("");
      setNote("");
    },
  });
  const remove = useConfirmedWrite<{ email: string }, { email: string }>({
    run: (v) => api.admin_remove_leadership({ p_email: v.email }),
    invalidate: [["admin_list_leadership"]],
    success: (r) => `${r.email} no longer has leadership access.`,
  });

  const onAdd = (e: FormEvent) => {
    e.preventDefault();
    const v = email.trim().toLowerCase();
    if (!/^[^@\s]+@[^@\s]+$/.test(v)) {
      setFormErr("Enter a work email, like name@company.com.");
      return;
    }
    setFormErr(null);
    remove.reset();
    add.ask({ email: v, note: note.trim() || null }, `Give ${v} leadership access?`, "Give access", {
      detail: "Leadership sees every lead and can use Admin. Only company emails are accepted.",
    });
  };

  const columns: Column<LeadershipEntry>[] = [
    { id: "email", header: "Email", cell: (r) => <span className="brk">{r.email}</span> },
    { id: "by", header: "Added by", cell: (r) => (r.added_by ? <span className="brk">{r.added_by}</span> : unknown) },
    { id: "at", header: "Added", cell: (r) => when(r.added_at) },
    { id: "note", header: "Note", cell: (r) => r.note ?? <span className="muted">None</span> },
    {
      id: "act",
      header: "Action",
      hideHeader: true,
      cell: (r) => (
        <button
          type="button"
          className="btn btn-sm btn-ghost"
          disabled={remove.paused}
          onClick={() => {
            add.reset();
            remove.ask({ email: r.email }, `Remove ${r.email} from leadership access?`, "Remove access", {
              detail: "They will no longer see every lead, from their next request.",
              danger: true,
            });
          }}
          aria-label={`Remove ${r.email}`}
        >
          Remove
        </button>
      ),
    },
  ];

  return (
    <div className="stack" data-testid="admin-leadership">
      <Card title="Leadership access" sub="People on this list see every lead and can use Admin" flush>
        <StatusArea w={remove} />
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.length ? (
          <DataTable caption="Leadership access" columns={columns} rows={q.data} getRowId={(r) => r.email} testId="leadership-table" />
        ) : (
          <EmptyState title="Nobody has leadership access yet" />
        )}
      </Card>
      <Card title="Give leadership access">
        <form onSubmit={onAdd} noValidate className="aform" data-testid="leadership-add">
          <Field id="ld-email" label="Work email">
            <input
              id="ld-email"
              className="inp"
              type="email"
              autoComplete="off"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              aria-describedby={formErr ? "ld-err" : undefined}
              aria-invalid={formErr ? true : undefined}
            />
          </Field>
          <Field id="ld-note" label="Note (optional)">
            <input id="ld-note" className="inp" type="text" maxLength={500} value={note} onChange={(e) => setNote(e.target.value)} />
          </Field>
          {formErr ? (
            <p className="err sm" id="ld-err" role="alert">
              {formErr}
            </p>
          ) : null}
          <div className="acts">
            <button className="btn btn-p" type="submit" disabled={add.paused}>
              Add
            </button>
          </div>
        </form>
        <WriteStatus w={add} />
      </Card>
    </div>
  );
}

// ---------------------------------------------------------------------------
// People and access
// ---------------------------------------------------------------------------

function SearchForm({ id, label, onSearch }: { id: string; label: string; onSearch: (q: string) => void }) {
  const [text, setText] = useState("");
  return (
    <form
      className="asearch"
      role="search"
      aria-label={label}
      onSubmit={(e) => {
        e.preventDefault();
        onSearch(text.trim());
      }}
    >
      <label htmlFor={id} className="vh">
        {label}
      </label>
      <input id={id} className="inp" type="search" value={text} onChange={(e) => setText(e.target.value)} placeholder="Name or email" />
      <button type="submit" className="btn btn-sm">
        Search
      </button>
    </form>
  );
}

export function PeopleSection() {
  const me = useCurrentUser();
  const podMode = me.team_source === "pod";
  const [uq, setUq] = useState("");
  const [pq, setPq] = useState("");
  const users = useKeysetList<AppUserRow>(["admin_list_users", uq], (cursor, signal) =>
    api.admin_list_users({ p_q: uq || null, p_cursor: cursor }, { signal }),
  );
  const people = useKeysetList<PersonRow>(["admin_list_people", pq], (cursor, signal) =>
    api.admin_list_people({ p_q: pq || null, p_cursor: cursor }, { signal }),
  );
  const setDisabled = useConfirmedWrite<{ email: string; disabled: boolean }, { email: string; disabled: boolean }>({
    run: (v) => api.admin_set_user_disabled({ p_email: v.email, p_disabled: v.disabled }),
    invalidate: [["admin_list_users"], ["admin_list_people"]],
    success: (r) => (r.disabled ? `${r.email} can no longer use Persona Hub.` : `${r.email} can use Persona Hub again.`),
  });

  const userCols: Column<AppUserRow>[] = [
    {
      id: "acct",
      header: "Account",
      cell: (r) => (
        <>
          <span className="brk">{r.email}</span>
          {r.name ? <span className="cs">{r.name}</span> : null}
        </>
      ),
    },
    {
      id: "role",
      header: "Role now",
      cell: (r) => (
        <>
          {r.role_now ?? <span className="muted">No role</span>}
          {r.role_at_signin && r.role_at_signin !== r.role_now ? <span className="cs">At sign-in: {r.role_at_signin}</span> : null}
        </>
      ),
    },
    { id: "last", header: "Last active", cell: (r) => (r.last_active_at ? when(r.last_active_at) : <span className="muted">Never</span>) },
    {
      id: "state",
      header: "Access",
      cell: (r) => <StatusDot label={r.disabled ? "Disabled" : "Active"} tone={r.disabled ? "bad" : "ok"} sub={r.disabled && r.disabled_at ? `Since ${when(r.disabled_at)}` : null} />,
    },
    {
      id: "act",
      header: "Action",
      hideHeader: true,
      cell: (r) =>
        r.email === me.email ? (
          <span className="muted sm">This is you</span>
        ) : (
          <button
            type="button"
            className="btn btn-sm"
            disabled={setDisabled.paused}
            onClick={() =>
              setDisabled.ask(
                { email: r.email, disabled: !r.disabled },
                r.disabled ? `Let ${r.email} use Persona Hub again?` : `Stop ${r.email} from using Persona Hub?`,
                r.disabled ? "Enable" : "Disable",
                { detail: "This takes effect on their next request.", danger: !r.disabled },
              )
            }
            aria-label={`${r.disabled ? "Enable" : "Disable"} ${r.email}`}
          >
            {r.disabled ? "Enable" : "Disable"}
          </button>
        ),
    },
  ];

  const peopleCols: Column<PersonRow>[] = [
    {
      id: "name",
      header: "Person",
      cell: (r) => (
        <>
          {r.name ?? <span className="muted">No name</span>}
          <span className="cs brk">{r.email}</span>
        </>
      ),
    },
    {
      id: "role",
      header: "Role",
      cell: (r) => (
        <>
          {r.role && r.role !== "none" ? r.role : <span className="muted">None</span>}
          <span className="cs">{[r.level, r.role_hr].filter(Boolean).join(", ")}</span>
        </>
      ),
    },
    // pod mode: the team pod and the pod's leader; HR mode: the HR pod and manager, as before
    { id: "pod", header: "Pod", cell: (r) => (podMode ? (r.team_pod ?? r.pod) : r.pod) ?? <span className="muted">None</span> },
    {
      id: "mgr",
      header: "Manager",
      cell: (r) => (podMode ? r.team_manager_name : (r.manager_name ?? r.manager_email)) ?? <span className="muted">None</span>,
    },
    { id: "leads", header: "Leads", num: true, cell: (r) => <span className="num">{fmt(r.leads)}</span> },
    {
      id: "state",
      header: "Status",
      cell: (r) => (
        <StatusDot
          label={!r.is_active ? "Not active in HR" : r.disabled ? "Disabled" : r.signed_in ? "Signed in before" : "Not signed in yet"}
          tone={!r.is_active || r.disabled ? "bad" : r.signed_in ? "ok" : "neu"}
        />
      ),
    },
  ];

  return (
    <div className="stack" data-testid="admin-people">
      <Card title="Accounts" sub="Everyone who has signed in, by email" flush>
        <div className="card-b">
          <SearchForm id="users-q" label="Search accounts" onSearch={setUq} />
          <PausedNote />
          <WriteStatus w={setDisabled} />
        </div>
        <KeysetTable list={users} caption="Accounts" columns={userCols} getRowId={(r) => r.user_id} noun="accounts" empty="No account matches" testId="users-table" />
      </Card>
      <Card title="People in HR" sub="Their role as resolved now" flush>
        <div className="card-b">
          <SearchForm id="people-q" label="Search people" onSearch={setPq} />
        </div>
        <KeysetTable list={people} caption="People in HR" columns={peopleCols} getRowId={(r) => String(r.person_id)} noun="people" empty="No person matches" testId="people-table" virtual />
      </Card>
    </div>
  );
}

/** A keyset list as a table with "Load more", and its loading, empty and error states. */
export function KeysetTable<T>({
  list,
  caption,
  columns,
  getRowId,
  noun,
  empty,
  testId,
  virtual,
}: {
  list: ReturnType<typeof useKeysetList<T>>;
  caption: string;
  columns: Column<T>[];
  getRowId: (r: T) => string;
  noun: string;
  empty: string;
  testId?: string;
  /** Long lists scroll inside the card with virtual rows. */
  virtual?: boolean;
}) {
  if (list.isPending) return <LoadingBlock />;
  if (list.isError && !list.rows.length) return <ErrorBlock error={list.error} onRetry={() => void list.refetch()} />;
  if (!list.rows.length) return <EmptyState title={empty} />;
  return (
    <DataTable
      caption={caption}
      columns={columns}
      rows={list.rows}
      getRowId={getRowId}
      testId={testId}
      virtual={virtual ? { maxHeight: 640, estimateRowHeight: 64 } : undefined}
      footer={{
        shown: list.rows.length,
        hasMore: !!list.hasNextPage,
        loadingMore: list.isFetchingNextPage,
        onLoadMore: () => void list.fetchNextPage(),
        noun,
      }}
    />
  );
}

// ---------------------------------------------------------------------------
// Owners without a match
// ---------------------------------------------------------------------------

export function OwnersSection() {
  const q = useQuery<UnmatchedOwners, AppError>({
    queryKey: ["admin_unmatched_owners"],
    queryFn: ({ signal }) => api.admin_unmatched_owners({ signal }),
  });
  const [alias, setAlias] = useState<string | null>(null);

  const unmatchedCols: Column<UnmatchedOwners["unmatched"][number]>[] = [
    { id: "owner", header: "Owner in the CRM", cell: (r) => r.owner_name_raw ?? <span className="muted">No owner name</span> },
    { id: "leads", header: "Leads", num: true, cell: (r) => <span className="num">{fmt(r.leads)}</span> },
    {
      id: "act",
      header: "Action",
      hideHeader: true,
      cell: (r) =>
        r.owner_name_raw ? (
          <button type="button" className="btn btn-sm" onClick={() => setAlias(r.owner_name_raw)} aria-label={`Match ${r.owner_name_raw} to a person`}>
            Match to a person
          </button>
        ) : null,
    },
  ];
  const noMgrCols: Column<UnmatchedOwners["no_manager"][number]>[] = [
    {
      id: "name",
      header: "Person",
      cell: (r) => (
        <>
          {r.name ?? <span className="muted">No name</span>}
          <span className="cs brk">{r.email}</span>
        </>
      ),
    },
    { id: "leads", header: "Leads", num: true, cell: (r) => <span className="num">{fmt(r.leads)}</span> },
  ];

  return (
    <div className="stack" data-testid="admin-owners">
      <Card title="Owners without a match" sub="CRM owners that match nobody in HR. Their leads are seen by leadership and admins only" flush>
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.unmatched.length ? (
          <DataTable caption="Owners without a match" columns={unmatchedCols} rows={q.data.unmatched} getRowId={(r) => r.owner_name_raw ?? "none"} testId="unmatched-table" />
        ) : (
          <EmptyState icon="checkc" title="Every owner matches someone in HR" />
        )}
        {alias ? <AliasForm alias={alias} onClose={() => setAlias(null)} /> : null}
      </Card>
      <Card title="Owners with no manager" sub="People in HR who own leads but report to nobody" flush>
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.no_manager.length ? (
          <DataTable caption="Owners with no manager" columns={noMgrCols} rows={q.data.no_manager} getRowId={(r) => String(r.person_id)} testId="no-manager-table" />
        ) : (
          <EmptyState icon="checkc" title="Every owner has a manager" />
        )}
      </Card>
    </div>
  );
}

export function AliasForm({ alias, onClose, invalidate = [["admin_unmatched_owners"]] }: { alias: string; onClose: () => void; invalidate?: string[][] }) {
  const [text, setText] = useState("");
  const [query, setQuery] = useState<string | null>(null);
  const [pick, setPick] = useState<PersonRow | null>(null);
  const found = useQuery({
    queryKey: ["admin_list_people", query, "picker"],
    queryFn: ({ signal }) => api.admin_list_people({ p_q: query }, { signal }),
    enabled: query != null,
  });
  const w = useConfirmedWrite<{ alias: string; person: PersonRow }, { alias: string }>({
    run: (v) => api.admin_add_owner_alias({ p_alias: v.alias, p_person_id: v.person.person_id }),
    invalidate,
    success: (r, v) => `"${r.alias}" now means ${v.person.name ?? v.person.email}. Their leads move at the next data refresh.`,
  });
  const rows = found.data?.rows.slice(0, 10) ?? [];
  return (
    <div className="card-b alias" data-testid="alias-form">
      <h3>Match &ldquo;{alias}&rdquo; to a person</h3>
      <form
        className="asearch mt8"
        role="search"
        aria-label="Find the person"
        onSubmit={(e) => {
          e.preventDefault();
          setPick(null);
          setQuery(text.trim() || null);
        }}
      >
        <label htmlFor="alias-q" className="vh">
          Find the person
        </label>
        <input id="alias-q" className="inp" type="search" value={text} onChange={(e) => setText(e.target.value)} placeholder="Name or email" />
        <button type="submit" className="btn btn-sm">
          Find
        </button>
        <button type="button" className="btn btn-sm btn-ghost" onClick={onClose}>
          Close
        </button>
      </form>
      {query != null ? (
        found.isPending ? (
          <LoadingBlock rows={2} />
        ) : found.isError ? (
          <ErrorBlock error={found.error} onRetry={() => void found.refetch()} />
        ) : rows.length ? (
          <fieldset className="pick mt8">
            <legend className="vh">People found</legend>
            {rows.map((p) => (
              <label key={p.person_id} className="lsr">
                <input type="radio" name="alias-person" checked={pick?.person_id === p.person_id} onChange={() => setPick(p)} />
                <span className="lsr-t">
                  {p.name ?? p.email}
                  <span className="cs">{[p.email, p.pod].filter(Boolean).join(", ")}</span>
                </span>
              </label>
            ))}
          </fieldset>
        ) : (
          <p className="muted mt8">Nobody matches</p>
        )
      ) : null}
      <div className="acts mt8">
        <button
          type="button"
          className="btn btn-p btn-sm"
          disabled={!pick || w.paused}
          onClick={() =>
            pick && w.ask({ alias, person: pick }, `Match "${alias}" to ${pick.name ?? pick.email}?`, "Match", { detail: "Leads with this owner name move to this person at the next data refresh." })
          }
        >
          Match
        </button>
      </div>
      <WriteStatus w={w} />
    </div>
  );
}

// ---------------------------------------------------------------------------
// Working days
// ---------------------------------------------------------------------------

export function WorkDaysSection() {
  const q = useQuery<WorkDays, AppError>({
    queryKey: ["admin_list_work_days"],
    queryFn: ({ signal }) => api.admin_list_work_days({}, { signal }),
  });
  const [day, setDay] = useState("");
  const [working, setWorking] = useState("no");
  const [note, setNote] = useState("");
  const [formErr, setFormErr] = useState<string | null>(null);
  const w = useConfirmedWrite<{ day: string; working: boolean; note: string | null }, { day: string; is_working: boolean }>({
    run: (v) => api.admin_set_work_day({ p_day: v.day, p_is_working: v.working, p_note: v.note }),
    invalidate: [["admin_list_work_days"]],
    success: (r) => `${longDay(r.day)} ${r.day.slice(0, 4)} is now ${r.is_working ? "a working day" : "a day off"}.`,
  });

  const cols: Column<WorkDays["days"][number]>[] = [
    { id: "day", header: "Day", cell: (r) => `${longDay(r.day)} ${r.day.slice(0, 4)}` },
    { id: "w", header: "Working day", cell: (r) => <StatusDot label={r.is_working_day ? "Working" : "Day off"} tone={r.is_working_day ? "ok" : "neu"} /> },
    { id: "usual", header: "Usually", cell: (r) => (r.weekday_default ? "Working" : "Day off") },
    { id: "note", header: "Note", cell: (r) => r.note ?? <span className="muted">None</span> },
  ];

  const onSave = (e: FormEvent) => {
    e.preventDefault();
    if (!/^\d{4}-\d{2}-\d{2}$/.test(day)) {
      setFormErr("Pick a date.");
      return;
    }
    setFormErr(null);
    const isWorking = working === "yes";
    w.ask(
      { day, working: isWorking, note: note.trim() || null },
      `Make ${longDay(day)} ${day.slice(0, 4)} ${isWorking ? "a working day" : "a day off"}?`,
      "Save",
      { detail: "Promise due dates and to-do states use this calendar from the next request." },
    );
  };

  return (
    <div className="stack" data-testid="admin-days">
      <Card title="Working days" sub={q.data ? `Days that differ from Monday to Friday, or carry a note, ${q.data.from} to ${q.data.to}` : "Days that differ from Monday to Friday, or carry a note"} flush>
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.days.length ? (
          <DataTable caption="Working days" columns={cols} rows={q.data.days} getRowId={(r) => r.day} testId="days-table" />
        ) : (
          <EmptyState title="Every day is as usual" body="Monday to Friday are working days, Saturday and Sunday are off." />
        )}
      </Card>
      <Card title="Change a day">
        <PausedNote />
        <form onSubmit={onSave} noValidate className="aform" data-testid="day-form">
          <Field id="wd-day" label="Date">
            <input id="wd-day" className="inp" type="date" value={day} onChange={(e) => setDay(e.target.value)} />
          </Field>
          <Field id="wd-w" label="This day is">
            <select id="wd-w" value={working} onChange={(e) => setWorking(e.target.value)}>
              <option value="no">A day off</option>
              <option value="yes">A working day</option>
            </select>
          </Field>
          <Field id="wd-note" label="Note (optional)">
            <input id="wd-note" className="inp" type="text" maxLength={200} value={note} onChange={(e) => setNote(e.target.value)} />
          </Field>
          {formErr ? (
            <p className="err sm" role="alert">
              {formErr}
            </p>
          ) : null}
          <div className="acts">
            <button className="btn btn-p" type="submit" disabled={w.paused}>
              Save
            </button>
          </div>
        </form>
        <WriteStatus w={w} />
      </Card>
    </div>
  );
}
