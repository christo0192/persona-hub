/**
 * Program facts and playbook snippets (leadership and admin), following the life cycle in
 * docs/api.md: a row is a draft until approved; approving makes it current (facts) or active
 * (snippets) and retires the one it replaces; an approved row is never edited in place, saving
 * it makes a new draft version; retired rows stay for the record; only drafts can be deleted.
 * Text shown here comes from the database only.
 */
import { useEffect, useState, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { PlaybookSnippet, ProgramFact } from "../../api/types";
import { Card } from "../../components/Card";
import { DataTable, type Column } from "../../components/DataTable";
import { personaLabel } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { fmt } from "../../lib/format";
import type { Tone } from "../../lib/labels";
import { Field, PausedNote, StatusArea, useConfirmedWrite, when, WriteStatus, type ConfirmedWrite } from "./common";
import { factActions, parseIds, snippetActions, validTopic, type RowAction } from "./sections";

const STATE: Record<string, { label: string; tone: Tone }> = {
  draft: { label: "Draft", tone: "warn" },
  current: { label: "Current", tone: "ok" },
  active: { label: "Active", tone: "ok" },
  scheduled: { label: "Scheduled", tone: "neu" },
  retired: { label: "Retired", tone: "neu" },
};

const ACTION_WORDS: Record<RowAction, string> = { edit: "Edit", approve: "Approve", retire: "Retire", delete: "Delete" };

function RowActions({ actions, onAction, paused, name }: { actions: RowAction[]; onAction: (a: RowAction) => void; paused: boolean; name: string }) {
  if (!actions.length) return <span className="muted sm">No actions</span>;
  return (
    <div className="acts row-acts">
      {actions.map((a) => (
        <button key={a} type="button" className="btn btn-sm" disabled={paused && a !== "edit"} onClick={() => onAction(a)} aria-label={`${ACTION_WORDS[a]} ${name}`}>
          {ACTION_WORDS[a]}
        </button>
      ))}
    </div>
  );
}

function IncludeRetired({ id, value, onChange }: { id: string; value: boolean; onChange: (v: boolean) => void }) {
  return (
    <label className="chk" htmlFor={id}>
      <input id={id} type="checkbox" checked={value} onChange={(e) => onChange(e.target.checked)} />
      <span>Show retired</span>
    </label>
  );
}

// ---------------------------------------------------------------------------
// Program facts
// ---------------------------------------------------------------------------

interface FactDraft {
  fact: ProgramFact | null;
  topic: string;
  text: string;
}

export function FactsSection() {
  const [retired, setRetired] = useState(false);
  const q = useQuery<ProgramFact[], AppError>({
    queryKey: ["admin_list_program_facts", retired],
    queryFn: ({ signal }) => api.admin_list_program_facts({ p_include_retired: retired }, { signal }),
  });
  const [editing, setEditing] = useState<FactDraft | null>(null);

  const state = useConfirmedWrite<{ fact: ProgramFact; action: "approve" | "retire" | "delete" }, { state: string }>({
    run: (v) => api.admin_set_program_fact_state({ p_fact_id: v.fact.fact_id, p_action: v.action }),
    invalidate: [["admin_list_program_facts"]],
    success: (_r, v) =>
      v.action === "delete" ? `Draft of ${v.fact.topic} deleted.` : v.action === "approve" ? `${v.fact.topic} version ${v.fact.version} is now current.` : `${v.fact.topic} version ${v.fact.version} is retired.`,
  });

  const onAction = (f: ProgramFact, a: RowAction) => {
    if (a === "edit") {
      state.reset();
      setEditing({ fact: f, topic: f.topic, text: f.text });
      return;
    }
    const q2 =
      a === "approve"
        ? `Approve ${f.topic} version ${f.version}?`
        : a === "retire"
          ? `Retire ${f.topic} version ${f.version}?`
          : `Delete the draft of ${f.topic}, version ${f.version}?`;
    const detail =
      a === "approve"
        ? "It becomes the current fact for this topic and the previous current one is retired. Playbooks show it from now."
        : a === "retire"
          ? "Playbooks stop showing it. The row stays for the record."
          : "The draft is removed. This cannot be undone.";
    state.ask({ fact: f, action: a }, q2, ACTION_WORDS[a], { detail, danger: a !== "approve" });
  };

  const cols: Column<ProgramFact>[] = [
    {
      id: "topic",
      header: "Topic",
      cell: (r) => (
        <>
          <span className="mono brk">{r.topic}</span>
          <span className="cs">Version {r.version}</span>
        </>
      ),
    },
    {
      id: "text",
      header: "Text",
      cell: (r) => (
        <>
          <span className="pre">{r.text}</span>
          {r.value != null ? <span className="cs mono brk">Value: {JSON.stringify(r.value)}</span> : null}
        </>
      ),
    },
    { id: "state", header: "State", cell: (r) => <StatusDot label={STATE[r.state]?.label ?? r.state} tone={STATE[r.state]?.tone ?? "neu"} /> },
    {
      id: "appr",
      header: "Approved",
      cell: (r) =>
        r.approved_at ? (
          <>
            {when(r.approved_at)}
            {r.approved_by ? <span className="cs brk">{r.approved_by}</span> : null}
          </>
        ) : (
          <span className="muted">Not yet</span>
        ),
    },
    {
      id: "act",
      header: "Actions",
      hideHeader: true,
      cell: (r) => <RowActions actions={factActions(r.state)} onAction={(a) => onAction(r, a)} paused={state.paused} name={`${r.topic} version ${r.version}`} />,
    },
  ];

  return (
    <div className="stack" data-testid="admin-facts">
      <Card
        title="Program facts"
        sub="Facts the playbook snippets cite, such as fee plans. Only current facts reach the app"
        actions={<IncludeRetired id="facts-ret" value={retired} onChange={setRetired} />}
        flush
      >
        <StatusArea w={state} />
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.length ? (
          <DataTable caption="Program facts" columns={cols} rows={q.data} getRowId={(r) => String(r.fact_id)} testId="facts-table" />
        ) : (
          <EmptyState title="No program facts yet" />
        )}
      </Card>
      <FactEditor draft={editing} onDone={() => setEditing(null)} />
    </div>
  );
}

function FactEditor({ draft, onDone }: { draft: FactDraft | null; onDone: () => void }) {
  const editing = draft?.fact ?? null;
  const [topic, setTopic] = useState(draft?.topic ?? "");
  const [text, setText] = useState(draft?.text ?? "");
  const [formErr, setFormErr] = useState<string | null>(null);
  const editId = editing?.fact_id ?? null;
  useEffect(() => {
    setTopic(draft?.topic ?? "");
    setText(draft?.text ?? "");
    setFormErr(null);
    if (editId != null) document.getElementById("pf-text")?.focus();
    // Reset the form when another fact is picked for editing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editId]);
  const w = useConfirmedWrite<{ topic: string; text: string }, { fact_id: number; topic: string; version: number }>({
    run: (v) => api.admin_save_program_fact({ p_topic: v.topic, p_text: v.text, p_value: editing?.value ?? null, p_fact_id: editing?.fact_id ?? null }),
    invalidate: [["admin_list_program_facts"]],
    success: (r) => `Saved ${r.topic} version ${r.version} as a draft. Approve it to make it current.`,
    onDone: () => {
      setTopic("");
      setText("");
      onDone();
    },
  });

  const onSave = (e: FormEvent) => {
    e.preventDefault();
    const t = topic.trim();
    const body = text.trim();
    if (!validTopic(t)) return setFormErr("Use lower case letters, digits and underscores for the topic, starting with a letter.");
    if (!body || body.length > 4000) return setFormErr("Write the fact, up to 4,000 characters.");
    setFormErr(null);
    const q =
      editing && editing.state !== "draft"
        ? `Save a new draft of ${t}?`
        : editing
          ? `Save the changes to the draft of ${t}?`
          : `Save a new draft fact for ${t}?`;
    w.ask({ topic: t, text: body }, q, "Save draft", {
      detail: editing && editing.state !== "draft" ? `Version ${editing.version} stays as it is until the new draft is approved.` : "Drafts reach nobody until approved.",
    });
  };

  const title = editing ? (editing.state === "draft" ? `Edit the draft of ${editing.topic}` : `New draft of ${editing.topic}`) : "New program fact";
  return (
    <Card title={title} sub={editing && editing.state !== "draft" ? "An approved fact is never changed in place: saving makes the next version as a draft" : undefined} testId="fact-editor">
      <PausedNote />
      <form onSubmit={onSave} noValidate className="aform">
        <Field id="pf-topic" label="Topic" hint="Lower case, like fee_plan">
          <input id="pf-topic" className="inp mono" type="text" value={topic} disabled={!!editing} onChange={(e) => setTopic(e.target.value)} maxLength={63} autoComplete="off" />
        </Field>
        <Field id="pf-text" label="Text">
          <textarea id="pf-text" className="inp ta" rows={4} value={text} onChange={(e) => setText(e.target.value)} maxLength={4000} />
        </Field>
        {formErr ? (
          <p className="err sm" role="alert">
            {formErr}
          </p>
        ) : null}
        <div className="acts">
          <button className="btn btn-p" type="submit" disabled={w.paused}>
            Save as draft
          </button>
          {editing ? (
            <button className="btn" type="button" onClick={onDone}>
              Cancel
            </button>
          ) : null}
        </div>
      </form>
      <WriteStatus w={w} />
    </Card>
  );
}

// ---------------------------------------------------------------------------
// Playbook snippets
// ---------------------------------------------------------------------------

type Kind = "pain" | "objection" | "motivation";

interface SnippetDraft {
  snippet: PlaybookSnippet | null;
}

export function SnippetsSection() {
  const [retired, setRetired] = useState(false);
  const { names } = usePersonaNames();
  const { labels } = useTaxonomyLabels();
  const q = useQuery<PlaybookSnippet[], AppError>({
    queryKey: ["admin_list_playbook_snippets", retired],
    queryFn: ({ signal }) => api.admin_list_playbook_snippets({ p_include_retired: retired }, { signal }),
  });
  const [editing, setEditing] = useState<SnippetDraft | null>(null);
  const state = useConfirmedWrite<{ s: PlaybookSnippet; action: "approve" | "retire" | "delete" }, { state: string }>({
    run: (v) => api.admin_set_playbook_snippet_state({ p_snippet_id: v.s.snippet_id, p_action: v.action }),
    invalidate: [["admin_list_playbook_snippets"]],
    success: (_r, v) => (v.action === "delete" ? "Draft snippet deleted." : v.action === "approve" ? "Snippet approved and active." : "Snippet retired."),
  });

  const onAction = (s: PlaybookSnippet, a: RowAction) => {
    if (a === "edit") {
      state.reset();
      setEditing({ snippet: s });
      return;
    }
    const detail =
      a === "approve"
        ? "It becomes active and replaces the active snippet with the same persona and trigger. Every fact it cites must be current."
        : a === "retire"
          ? "Playbooks stop showing it. The row stays for the record."
          : "The draft is removed. This cannot be undone.";
    state.ask({ s, action: a }, `${ACTION_WORDS[a]} snippet ${s.snippet_id}, version ${s.version}?`, ACTION_WORDS[a], { detail, danger: a !== "approve" });
  };

  const cols: Column<PlaybookSnippet>[] = [
    {
      id: "who",
      header: "Persona",
      cell: (r) => (
        <>
          {r.pid ? personaLabel(r.pid, names) : "Any persona"}
          <span className="cs">
            Snippet {r.snippet_id}, version {r.version}
          </span>
        </>
      ),
    },
    {
      id: "trig",
      header: "When",
      cell: (r) => (
        <>
          {labels.get(r.trigger_code) ?? r.trigger_code}
          <span className="cs">{r.trigger_kind === "objection" ? "Objection" : r.trigger_kind === "pain" ? "Pain" : "Motivation"}</span>
        </>
      ),
    },
    {
      id: "text",
      header: "Text",
      cell: (r) => (
        <>
          <span className="pre">{r.text}</span>
          <span className="cs">
            {r.fact_ids.length ? `Cites facts ${r.fact_ids.join(", ")}. ` : ""}
            Evidence: {fmt(r.evidence_n)} {r.evidence_n === 1 ? "exchange" : "exchanges"}, {fmt(r.evidence_enrolled)} enrolled
          </span>
        </>
      ),
    },
    { id: "state", header: "State", cell: (r) => <StatusDot label={STATE[r.state]?.label ?? r.state} tone={STATE[r.state]?.tone ?? "neu"} /> },
    {
      id: "act",
      header: "Actions",
      hideHeader: true,
      cell: (r) => <RowActions actions={snippetActions(r.state)} onAction={(a) => onAction(r, a)} paused={state.paused} name={`snippet ${r.snippet_id}`} />,
    },
  ];

  return (
    <div className="stack" data-testid="admin-snippets">
      <Card
        title="Playbook snippets"
        sub="Short replies shown in persona playbooks, for a pain, an objection or a motivation"
        actions={<IncludeRetired id="snip-ret" value={retired} onChange={setRetired} />}
        flush
      >
        <StatusArea w={state} />
        {q.isPending ? (
          <LoadingBlock />
        ) : q.isError ? (
          <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
        ) : q.data.length ? (
          <DataTable caption="Playbook snippets" columns={cols} rows={q.data} getRowId={(r) => String(r.snippet_id)} testId="snippets-table" />
        ) : (
          <EmptyState title="No playbook snippets yet" />
        )}
      </Card>
      <SnippetEditor snippet={editing?.snippet ?? null} onDone={() => setEditing(null)} />
    </div>
  );
}

function SnippetEditor({ snippet, onDone }: { snippet: PlaybookSnippet | null; onDone: () => void }) {
  const personas = usePersonaNames();
  const { data: tax } = useTaxonomyLabels();
  const [pid, setPid] = useState(snippet?.pid ?? "");
  const [kind, setKind] = useState<Kind>(snippet?.trigger_kind ?? "objection");
  const [code, setCode] = useState(snippet?.trigger_code ?? "");
  const [text, setText] = useState(snippet?.text ?? "");
  const [facts, setFacts] = useState(snippet?.fact_ids.join(", ") ?? "");
  const [evidence, setEvidence] = useState(snippet?.evidence_exchange_ids.join(", ") ?? "");
  const [formErr, setFormErr] = useState<string | null>(null);
  const codes = (tax ?? []).filter((t) => t.kind === kind);
  const editId = snippet?.snippet_id ?? null;
  useEffect(() => {
    setPid(snippet?.pid ?? "");
    setKind(snippet?.trigger_kind ?? "objection");
    setCode(snippet?.trigger_code ?? "");
    setText(snippet?.text ?? "");
    setFacts(snippet?.fact_ids.join(", ") ?? "");
    setEvidence(snippet?.evidence_exchange_ids.join(", ") ?? "");
    setFormErr(null);
    if (editId != null) document.getElementById("ps-text")?.focus();
    // Reset the form when another snippet is picked for editing.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editId]);

  const w: ConfirmedWrite<{ text: string; factIds: number[]; evidence: string[]; code: string }> = useConfirmedWrite({
    run: (v: { text: string; factIds: number[]; evidence: string[]; code: string }) =>
      api.admin_save_playbook_snippet({
        p_pid: pid || null,
        p_trigger_kind: kind,
        p_trigger_code: v.code,
        p_text: v.text,
        p_fact_ids: v.factIds,
        p_evidence_exchange_ids: v.evidence,
        p_snippet_id: snippet?.snippet_id ?? null,
      }),
    invalidate: [["admin_list_playbook_snippets"]],
    success: (r: { snippet_id: number; version: number }) => `Saved snippet ${r.snippet_id}, version ${r.version}, as a draft. Approve it to make it active.`,
    onDone: () => {
      setText("");
      setFacts("");
      setEvidence("");
      onDone();
    },
  });

  const onSave = (e: FormEvent) => {
    e.preventDefault();
    const factIds = parseIds(facts);
    const ev = evidence.split(/[\s,]+/).filter(Boolean);
    if (!code.trim()) return setFormErr("Pick what the snippet answers.");
    if (!text.trim()) return setFormErr("Write the snippet.");
    if (factIds == null || factIds.length > 20) return setFormErr("List up to 20 fact numbers, separated by commas.");
    if (ev.length > 50) return setFormErr("List up to 50 evidence exchanges.");
    setFormErr(null);
    w.ask({ text: text.trim(), factIds, evidence: ev, code: code.trim() }, snippet ? `Save snippet ${snippet.snippet_id} as a draft?` : "Save a new draft snippet?", "Save draft", {
      detail: "Drafts reach nobody until approved.",
    });
  };

  return (
    <Card title={snippet ? `Edit snippet ${snippet.snippet_id}` : "New playbook snippet"} sub={snippet && snippet.state !== "draft" ? "Saving makes the next version as a draft" : undefined} testId="snippet-editor">
      <PausedNote />
      <form onSubmit={onSave} noValidate className="aform">
        <div className="aform-r">
          <Field id="ps-pid" label="Persona">
            <select id="ps-pid" value={pid} onChange={(e) => setPid(e.target.value)}>
              <option value="">Any persona</option>
              {(personas.data?.personas ?? []).map((p) => (
                <option key={p.pid} value={p.pid}>
                  {p.pid} {p.name}
                </option>
              ))}
            </select>
          </Field>
          <Field id="ps-kind" label="Answers a">
            <select
              id="ps-kind"
              value={kind}
              onChange={(e) => {
                setKind(e.target.value as Kind);
                setCode("");
              }}
            >
              <option value="objection">Objection</option>
              <option value="pain">Pain</option>
              <option value="motivation">Motivation</option>
            </select>
          </Field>
          <Field id="ps-code" label="Which one">
            <select id="ps-code" value={code} onChange={(e) => setCode(e.target.value)}>
              <option value="">Pick one</option>
              {codes.map((t) => (
                <option key={t.code} value={t.code}>
                  {t.label}
                </option>
              ))}
              {code && !codes.some((t) => t.code === code) ? <option value={code}>{code}</option> : null}
            </select>
          </Field>
        </div>
        <Field id="ps-text" label="Text">
          <textarea id="ps-text" className="inp ta" rows={3} value={text} onChange={(e) => setText(e.target.value)} />
        </Field>
        <div className="aform-r">
          <Field id="ps-facts" label="Facts it cites (optional)" hint="Fact numbers, separated by commas">
            <input id="ps-facts" className="inp" type="text" value={facts} onChange={(e) => setFacts(e.target.value)} autoComplete="off" />
          </Field>
          <Field id="ps-ev" label="Evidence exchanges (optional)" hint="Exchange ids, separated by commas">
            <input id="ps-ev" className="inp" type="text" value={evidence} onChange={(e) => setEvidence(e.target.value)} autoComplete="off" />
          </Field>
        </div>
        {formErr ? (
          <p className="err sm" role="alert">
            {formErr}
          </p>
        ) : null}
        <div className="acts">
          <button className="btn btn-p" type="submit" disabled={w.paused}>
            Save as draft
          </button>
          {snippet ? (
            <button className="btn" type="button" onClick={onDone}>
              Cancel
            </button>
          ) : null}
        </div>
      </form>
      <WriteStatus w={w} />
    </Card>
  );
}

