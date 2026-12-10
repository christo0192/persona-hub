/**
 * The pre-call brief (api.lead_brief): five labelled lines in a fixed order, one sentence each,
 * read in 30 seconds. Last call, Open promise, Their words, Expect, What worked; then "Open lead"
 * (the one accent on Home), "Next lead" and "Called". Longer text sits behind "more"; the lead's
 * own quotes are never cut (the API picks only short ones). From other leads the brief shows only
 * what the API returns for "What worked": an approved playbook line, one summarised advisor reply
 * (absent while that is switched off) and counts, each with its own label; any of them may be
 * missing, and with none the line says so. Escape closes it and focus returns to the row.
 */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { useLeadBrief } from "../../api/callList";
import { usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { CallListRow, LeadBrief, LeadBriefExpect, LeadBriefLastCall, LeadBriefPromise, LeadBriefWorked } from "../../api/types";
import { Icon } from "../../components/Icon";
import { personaLabel } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { cutAtWord, lowerFirst } from "../../lib/callReasons";
import { shortDay, shortDayOf } from "../../lib/format";
import { BUCKET_LABEL } from "../../lib/labels";
import { useWritesPaused } from "../../state/writeGate";
import { leadHref } from "../leads/cells";

/** Characters a line shows before "more". */
export const LIMITS = { last_call: 140, promise: 120, expect: 120, worked: 140 } as const;

export const WORKED_NOTE = {
  playbook: "Approved playbook line for this persona and objection. A guide, not a promise.",
  summary: "How an advisor answered this for a similar lead (summary)",
  counts: "Counts of leads, not a forecast.",
} as const;

const sentence = (s: string) => {
  const t = s.trim();
  return /[.!?…"”]$/.test(t) ? t : `${t}.`;
};

export function lastCallLine(lc: LeadBriefLastCall | null): string {
  if (!lc) return "No connected call yet.";
  const mins = lc.duration_ms != null && lc.duration_ms > 0 ? Math.max(1, Math.round(lc.duration_ms / 60_000)) : null;
  const head = `${shortDayOf(lc.at)}${mins ? `, ${mins} ${mins === 1 ? "minute" : "minutes"}` : ""}.`;
  if (!lc.summary?.trim()) return `${head} Not analysed yet.`;
  if (lc.summary_at && lc.summary_at !== lc.at) return `${head} Last analysed call ${shortDayOf(lc.summary_at)}: ${sentence(lc.summary)}`;
  return `${head} ${sentence(lc.summary)}`;
}

export function promiseLine(p: LeadBriefPromise | null): string {
  if (!p) return "No open promise.";
  const what = lowerFirst(p.what.trim().replace(/[.!]+$/, ""));
  const due = shortDay(p.due);
  // the promise's words after a label, so any text reads naturally (not only a verb phrase)
  let out = `${p.made_by === "advisor" ? "Your" : "Their"} promise: ${what}, due ${due}.`;
  if (p.days_overdue > 0) out += ` It is ${p.days_overdue} ${p.days_overdue === 1 ? "day" : "days"} overdue.`;
  else if (p.days_overdue === 0) out += " It is due today.";
  if (p.more > 0) out += ` +${p.more} more`;
  return out;
}

export function themeName(theme: string | null, label: string | null | undefined, labels: Map<string, string>): string {
  if (!theme) return label ?? "This objection";
  return labels.get(theme) ?? label ?? theme;
}

/** "Fees. Last time:" and the quote, or the theme alone. */
export function expectParts(e: LeadBriefExpect | null, labels: Map<string, string>): { lead: string; quote: string | null } {
  if (!e) return { lead: "No objection raised yet.", quote: null };
  const name = sentence(themeName(e.theme, e.label, labels));
  if (!e.quote) return { lead: name, quote: null };
  return { lead: `${name} ${e.basis === "pushback" || e.basis === "no_answer" ? "Last time" : "They said"}:`, quote: e.quote };
}

export function countsLine(w: LeadBriefWorked, labels: Map<string, string>): string | null {
  if (!w.counts || w.counts.enrolled <= 0) return null;
  const theme = w.theme ? lowerFirst(themeName(w.theme, null, labels)) : "this objection";
  return `${w.counts.raised} of ${w.counts.enrolled} enrolled leads like this one raised ${theme} too.`;
}

/** Text up to `limit` characters, cut at a word, with "more" to show the rest in place. */
export function Clamp({ text, limit }: { text: string; limit: number }) {
  const [open, setOpen] = useState(false);
  if (text.length <= limit) return <>{text}</>;
  return (
    <>
      {open ? text : cutAtWord(text, limit)}
      <button type="button" className="bf-more" aria-expanded={open} onClick={() => setOpen((v) => !v)}>
        {open ? "less" : "more"}
      </button>
    </>
  );
}

/**
 * "What worked": the playbook line first, then one advisor reply summary, then the counts, each
 * with its own label. Any of them may be missing; with none the line says there is not enough yet.
 */
function WorkedLine({ w, counts }: { w: LeadBriefWorked; counts: string | null }) {
  const parts: { key: string; text: ReactNode; note: string }[] = [];
  if (w.playbook) parts.push({ key: "p", text: <Clamp text={w.playbook} limit={LIMITS.worked} />, note: WORKED_NOTE.playbook });
  if (w.summary) parts.push({ key: "s", text: <Clamp text={w.summary} limit={LIMITS.worked} />, note: WORKED_NOTE.summary });
  if (counts) parts.push({ key: "c", text: counts, note: WORKED_NOTE.counts });
  if (!parts.length) return <>Not enough enrolled leads like this one yet.</>;
  return (
    <>
      {parts.map((p, i) => (
        <div key={p.key} className={i ? "bf-sum" : undefined}>
          {p.text}
          <span className="cs">{p.note}</span>
        </div>
      ))}
    </>
  );
}

function BriefBody({ b }: { b: LeadBrief }) {
  const { labels } = useTaxonomyLabels();
  const ex = expectParts(b.expect, labels);
  const w: LeadBriefWorked = b.worked ?? { theme: null, playbook: null, counts: null };
  const counts = countsLine(w, labels);
  return (
    <dl className="kv" data-testid="brief-lines">
      <div>
        <dt>Last call</dt>
        <dd>
          <Clamp text={lastCallLine(b.last_call)} limit={LIMITS.last_call} />
        </dd>
      </div>
      <div>
        <dt>Open promise</dt>
        <dd>
          <Clamp text={promiseLine(b.promise)} limit={LIMITS.promise} />
        </dd>
      </div>
      <div>
        <dt>Their words</dt>
        <dd>
          {b.words.length
            ? b.words.slice(0, 2).map((q, i) => (
                <span key={i}>
                  {i ? " " : null}
                  <span className="bf-q">&ldquo;{q}&rdquo;</span>
                </span>
              ))
            : b.analysed
              ? "Nothing in their own words yet."
              : "Not analysed yet."}
        </dd>
      </div>
      <div>
        <dt>Expect</dt>
        <dd>
          {ex.quote ? (
            <>
              {ex.lead} <span className="bf-q">&ldquo;{ex.quote}&rdquo;</span>
            </>
          ) : (
            <Clamp text={ex.lead} limit={LIMITS.expect} />
          )}
        </dd>
      </div>
      <div>
        <dt>What worked</dt>
        <dd>
          <WorkedLine w={w} counts={counts} />
        </dd>
      </div>
    </dl>
  );
}

export function BriefPanel({
  leadId,
  row,
  hasNext,
  onNext,
  onClose,
  canMark,
  onCalled,
}: {
  leadId: string;
  /** the list's row for this lead, for the subtitle while the brief loads */
  row: CallListRow | null;
  hasNext: boolean;
  onNext: () => void;
  onClose: () => void;
  canMark: boolean;
  onCalled: () => void;
}) {
  const q = useLeadBrief(leadId);
  const { names } = usePersonaNames();
  const paused = useWritesPaused();
  const heading = useRef<HTMLHeadingElement>(null);
  const panel = useRef<HTMLElement>(null);
  const closeRef = useRef(onClose);
  closeRef.current = onClose;

  // focus the heading when the panel opens (not on "Next lead", which keeps focus on its button),
  // without moving the page: beside the list the panel is sticky and already in view. Only when it
  // is wholly off screen (narrow windows, where it sits above the list) is it brought into view.
  useEffect(() => {
    heading.current?.focus({ preventScroll: true });
    const r = panel.current?.getBoundingClientRect();
    if (r && (r.bottom <= 0 || r.top >= window.innerHeight)) panel.current?.scrollIntoView?.({ block: "nearest" });
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      e.preventDefault();
      closeRef.current();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, []);

  const b = q.data;
  const code = b ? b.persona_code : (row?.persona_code ?? null);
  const suggested = b ? b.persona_suggested : (row?.persona_suggested ?? null);
  const persona = !code ? "Not analysed yet" : code === "PROV" && suggested ? `${personaLabel(suggested, names)}, provisional` : personaLabel(code, names);
  const status = b ? (b.lead_status ?? BUCKET_LABEL[b.status_bucket]) : row ? BUCKET_LABEL[row.status_bucket] : null;
  const sub = [persona, status].filter(Boolean).join(", ");

  let body;
  if (q.isPending) body = <LoadingBlock rows={5} label="Loading the brief" />;
  else if (q.isError) {
    body =
      q.error.kind === "not_found" || q.error.kind === "invalid_input" ? (
        <EmptyState icon="search" title="Lead not found" body="This lead does not exist, or it is outside what you can see." />
      ) : (
        <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
      );
  } else body = <BriefBody key={leadId} b={q.data} />;

  return (
    <section className="card bf bf-panel" id="brief-panel" aria-labelledby="bf-h" data-testid="brief-panel" ref={panel}>
      <div className="card-h">
        <div className="card-ht">
          <h2 id="bf-h" tabIndex={-1} ref={heading}>
            Before you call <span className="mono">{leadId}</span>
          </h2>
          <p className="card-s">{sub}</p>
        </div>
        <div className="card-a">
          <button type="button" className="btn btn-sm btn-ghost" aria-label="Close the brief" onClick={onClose}>
            <Icon name="x" size={16} />
          </button>
        </div>
      </div>
      <p className="vh" aria-live="polite">
        Brief for lead {leadId}
      </p>
      <div className="card-b">{body}</div>
      <div className="card-f">
        <Link className="btn btn-p btn-sm" to={leadHref(leadId)}>
          Open lead
        </Link>
        <button type="button" className="btn btn-sm" onClick={() => hasNext && onNext()} aria-disabled={!hasNext}>
          Next lead
        </button>
        {canMark ? (
          <button type="button" className="btn btn-sm" onClick={onCalled} disabled={paused} aria-label={`Mark lead ${leadId} as called today`}>
            Called
          </button>
        ) : null}
      </div>
    </section>
  );
}
