/**
 * The call panel on Recent calls (/calls/:callId): one call and its latest analysis from
 * api.call_card. Phase 1 shows the call's facts, its analysis state in the design's words, the
 * call's summary and any quoted items the analysis stored, and a persona change. No coaching card
 * yet (design 11, Phase 2). Re-reads every 30 seconds while the call can still change.
 */
import { useEffect, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { CallCard, Json } from "../../api/types";
import { Icon } from "../../components/Icon";
import { PersonaMark, personaLabel } from "../../components/PersonaMark";
import { EmptyState, ErrorBlock, LoadingBlock } from "../../components/States";
import { StatusDot } from "../../components/StatusDot";
import { leadHref } from "../leads/cells";
import { POLL_MS, callStateText, isSettled, minutes, when } from "./callState";

const KINDS: { key: string; label: string }[] = [
  { key: "pains", label: "Pain" },
  { key: "motivations", label: "Motivation" },
  { key: "gaps", label: "Skill gap" },
  { key: "outcomes", label: "Outcome wanted" },
  { key: "objections", label: "Objection" },
  { key: "questions", label: "Question" },
];

interface Said {
  kind: string;
  category: string | null;
  quote: string;
}

/** Quoted items in a call's analysis card, in a fixed order; anything else in the card is ignored. */
export function quotedItems(card: Record<string, Json> | null | undefined): Said[] {
  const out: Said[] = [];
  for (const k of KINDS) {
    const list = card?.[k.key];
    if (!Array.isArray(list)) continue;
    for (const x of list) {
      if (!x || typeof x !== "object" || Array.isArray(x)) continue;
      const quote = typeof x.quote === "string" ? x.quote : null;
      if (!quote) continue;
      out.push({ kind: k.label, category: typeof x.category === "string" ? x.category : null, quote });
    }
  }
  return out;
}

export function CallPanel({ callId }: { callId: string }) {
  const heading = useRef<HTMLHeadingElement>(null);
  const q = useQuery<CallCard, AppError>({
    queryKey: ["call_card", callId],
    queryFn: ({ signal }) => api.call_card({ p_call_id: callId }, { signal }),
    refetchInterval: (query) => (query.state.data && !isSettled(query.state.data.call) ? POLL_MS : false),
    refetchIntervalInBackground: false,
  });

  useEffect(() => {
    heading.current?.focus({ preventScroll: true });
  }, [callId]);

  const close = (
    <Link className="btn btn-sm" to="/calls" aria-label="Close the call panel">
      <Icon name="x" size={16} />
      <span>Close</span>
    </Link>
  );

  let body;
  if (q.isPending) body = <LoadingBlock rows={5} label="Loading the call" />;
  else if (q.isError) {
    body =
      q.error.kind === "not_found" || q.error.kind === "invalid_input" ? (
        <EmptyState icon="search" title="Call not found" body="This call does not exist, or it is on a lead outside what you can see." />
      ) : (
        <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />
      );
  } else body = <CallBody card={q.data} />;

  return (
    <section className="card call-panel" aria-labelledby="call-panel-h" data-testid="call-panel">
      <div className="card-h">
        <div className="card-ht">
          <h2 id="call-panel-h" tabIndex={-1} ref={heading}>
            {q.data ? `Call ${q.data.call.call_no ?? ""} on ${q.data.call.lead_id}`.replace("  ", " ") : "Call"}
          </h2>
          {q.data ? <p className="card-s">{when(q.data.call.started_at)}</p> : null}
        </div>
        <div className="card-a">{close}</div>
      </div>
      <div className="card-b">{body}</div>
    </section>
  );
}

function CallBody({ card }: { card: CallCard }) {
  const { names } = usePersonaNames();
  const { labels } = useTaxonomyLabels();
  const c = card.call;
  const delayed = card.job?.state === "delayed";
  const s = callStateText({ ...c, delayed, queued_at: card.job?.created_at ?? null });
  const a = card.analysis;
  const summary = a && typeof a.card.summary === "string" ? a.card.summary : null;
  const said = quotedItems(a?.card);
  const before = a?.persona_before ?? null;
  const after = a?.persona_after ?? null;

  return (
    <div className="stack">
      <div className="cp-state" data-testid="call-state">
        <StatusDot label={s.label} tone={s.tone} />
        {s.detail ? <p className="sm">{s.detail}</p> : null}
        {c.analysis_state === "failed" && card.job?.next_attempt_at ? (
          <p className="sm muted">Next try planned for {when(card.job.next_attempt_at)}</p>
        ) : null}
      </div>

      <dl className="kv">
        <div>
          <dt>Lead</dt>
          <dd>
            <Link className="lk mono" to={leadHref(c.lead_id)}>
              {c.lead_id}
            </Link>
          </dd>
        </div>
        <div>
          <dt>Length</dt>
          <dd>{minutes(c.duration_ms) || "Not recorded"}</dd>
        </div>
        <div>
          <dt>Connected</dt>
          <dd>{c.connected ? (c.connected_3min ? "Yes, over 3 minutes" : "Yes") : "No"}</dd>
        </div>
        <div>
          <dt>PA</dt>
          <dd>{c.pa_name ?? "Not matched"}</dd>
        </div>
        <div>
          <dt>Call ID</dt>
          <dd className="mono">{c.call_id}</dd>
        </div>
      </dl>

      {a ? (
        <>
          <div className="sect">
            <h3>Summary</h3>
            <p>{summary ?? <span className="muted">The analysis has no summary for this call.</span>}</p>
            <p className="sm muted">AI summary of this call, analysed {when(a.created_at)}.</p>
          </div>
          {after && after !== before ? (
            <div className="sect">
              <h3>Persona after this call</h3>
              <p className="pchg">
                <PersonaMark code={after} />
                <span>{personaLabel(after, names)}</span>
                {before ? <span className="muted">changed from {personaLabel(before, names)}</span> : null}
              </p>
            </div>
          ) : null}
          {said.length ? (
            <div className="sect">
              <h3>What the lead said</h3>
              <ul className="cp-items">
                {said.map((x, i) => (
                  <li key={i}>
                    <span className="cp-k">
                      {x.kind}
                      {x.category ? `: ${labels.get(x.category) ?? x.category}` : ""}
                    </span>
                    <q>{x.quote}</q>
                  </li>
                ))}
              </ul>
            </div>
          ) : null}
        </>
      ) : c.analysis_state === "ready" ? (
        <p className="muted">The analysis for this call is not available.</p>
      ) : null}

      <div>
        <Link className="lk lk-i" to={leadHref(c.lead_id)}>
          Open the lead
          <Icon name="arrowR" size={16} />
        </Link>
      </div>
    </div>
  );
}
