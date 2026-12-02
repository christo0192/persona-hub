/**
 * The persona column: the lead's persona with its mark, how it was placed (anchor and reason
 * from `placement`: the anchor's category label from the taxonomy labels, and the call it came
 * from when known), the provisional group with its suggested persona, and that persona's
 * playbook from api.persona_page, with a link to the full persona page. Persona names and
 * playbook text come only from the database.
 */
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import type { AppError } from "../../api/errors";
import { api } from "../../api/functions";
import { usePersonaNames, useTaxonomyLabels } from "../../api/queries";
import type { Json, LeadCall, OpenLead, PersonaPage } from "../../api/types";
import { Icon } from "../../components/Icon";
import { GROUP_NAMES, PersonaMark, personaClass, personaLabel, personaSlot } from "../../components/PersonaMark";
import { ErrorBlock, LoadingBlock } from "../../components/States";
import { shortDayOf } from "../../lib/format";
import { anchorCallWords, placementAnchor } from "./logic";

/** What the group codes mean, in plain words. App terms, not persona content. */
const GROUP_TEXT: Record<string, string> = {
  PROV: "The calls so far point to a persona but the evidence is not strong enough to count it. It is shown as the best fit.",
  NCP: "The calls do not point to one persona.",
  LOG: "The calls were only about logistics, such as timings and payment steps.",
  NMP: "What the lead said does not match any persona.",
  INSUF: "Not enough has been said on the calls yet to place the lead.",
};

/** What the anchor's kind means, in plain words. */
const ANCHOR_KIND: Record<string, string> = { pain: "a pain", motivation: "a motivation" };

function text(v: Json | undefined): string | null {
  return typeof v === "string" && v.trim() ? v.trim() : null;
}

export function PersonaPanel({ persona, calls = [] }: { persona: OpenLead["persona"]; calls?: LeadCall[] }) {
  const { names } = usePersonaNames();
  const { labels } = useTaxonomyLabels();
  const code = persona?.persona_code ?? null;
  const provisional = code === "PROV";
  const pid = provisional ? (persona?.persona_suggested ?? null) : code;
  const hasPlaybook = !!pid && !!personaSlot(pid);

  const placement = persona?.placement ?? null;
  const anchor = placementAnchor(placement);
  const reason = text(placement?.reason) ?? text(placement?.why);
  const fromCall = anchor ? anchorCallWords(anchor.callId, calls) : null;

  return (
    <section className={["card r-play play", hasPlaybook ? personaClass(pid) : ""].filter(Boolean).join(" ")} aria-labelledby="lead-play-h" data-testid="persona-panel">
      <div className="card-h">
        <div className="card-ht">
          <h2 id="lead-play-h">{hasPlaybook ? "Persona playbook" : "Persona"}</h2>
        </div>
      </div>
      <div className="card-b">
        <div className="sect pl-h">
          <span className={provisional ? "low pl-m" : "pl-m"}>
            <PersonaMark code={hasPlaybook ? pid : code} size="lg" />
          </span>
          <div className="pl-n">
            {hasPlaybook ? (
              <b data-testid="persona-name">{personaLabel(pid, names)}</b>
            ) : (
              <b data-testid="persona-name">{code ? (GROUP_NAMES[code] ?? code) : "Not analysed yet"}</b>
            )}
            {provisional ? <span className="conf">Provisional, best fit</span> : null}
          </div>
        </div>
        {!code ? <p className="sm muted">No call on this lead has been analysed yet, so it has no persona.</p> : null}
        {code && !personaSlot(code) && GROUP_TEXT[code] ? (
          <div className="sect">
            <p className="sm" data-testid="group-text">
              {GROUP_TEXT[code]}
            </p>
          </div>
        ) : null}
        {persona && (anchor || reason || persona.qualified_at) ? (
          <div className="sect" data-testid="placement">
            <h3>How it was placed</h3>
            {anchor ? (
              <p data-testid="placement-anchor">
                Anchor: {labels.get(anchor.category) ?? anchor.category}
                {anchor.kind && ANCHOR_KIND[anchor.kind] ? <span className="muted"> ({ANCHOR_KIND[anchor.kind]})</span> : null}
              </p>
            ) : null}
            {fromCall ? (
              <p className="sm muted" data-testid="placement-call">
                {fromCall}
              </p>
            ) : null}
            {reason ? <p className="sm">{reason}</p> : null}
            {persona.qualified_at ? <p className="sm muted mt4">Placed on {shortDayOf(persona.qualified_at)}</p> : null}
          </div>
        ) : null}
        {hasPlaybook && pid ? <Playbook pid={pid} /> : null}
      </div>
      {hasPlaybook && pid ? (
        <div className="card-f">
          <Link className="lk lk-i" to={`/personas/${pid}`}>
            Open full persona
            <Icon name="arrowR" size={16} />
          </Link>
        </div>
      ) : null}
    </section>
  );
}

function Playbook({ pid }: { pid: string }) {
  const q = useQuery<PersonaPage, AppError>({
    queryKey: ["persona_page", pid],
    queryFn: ({ signal }) => api.persona_page({ p_pid: pid }, { signal }),
    staleTime: 30 * 60_000,
  });
  if (q.isPending) return <LoadingBlock rows={4} label="Loading the playbook" />;
  if (q.isError) return <ErrorBlock error={q.error} onRetry={() => void q.refetch()} />;
  const p = q.data.persona;
  const sell = (p.how_to_sell ?? []).filter((s) => typeof s === "string" && s.trim());
  const ask = (p.discovery_questions ?? []).filter((s) => typeof s === "string" && s.trim());
  return (
    <div data-testid="playbook">
      {p.one_liner ? (
        <div className="sect">
          <p className="sm muted">{p.one_liner}</p>
        </div>
      ) : null}
      {sell.length ? (
        <div className="sect">
          <h3>How to sell</h3>
          <ul className="pl-l">
            {sell.slice(0, 3).map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
        </div>
      ) : null}
      {p.confirm_by_asking ? (
        <div className="sect">
          <h3>Confirm by asking</h3>
          <p>{p.confirm_by_asking}</p>
        </div>
      ) : null}
      {ask.length ? (
        <div className="sect">
          <h3>Questions to ask</h3>
          <ul className="pl-l">
            {ask.slice(0, 4).map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
        </div>
      ) : null}
      {p.mix_up_with ? (
        <div className="sect">
          <h3>Easy to mix up with</h3>
          <p>
            <Link to={`/personas/${p.mix_up_with}`} className="lk pl-mx">
              <PersonaMark code={p.mix_up_with} />
              <span>{p.mix_up_with_name ?? p.mix_up_with}</span>
            </Link>
          </p>
          {p.mix_up_note ? <p className="sm muted mt4">{p.mix_up_note}</p> : null}
        </div>
      ) : null}
      {!sell.length && !p.confirm_by_asking && !ask.length && !p.mix_up_with ? <p className="sm muted">No playbook for this persona yet</p> : null}
    </div>
  );
}
