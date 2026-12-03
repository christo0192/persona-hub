/**
 * The Overview tab. Top: the lead story (design 7.6), or the earlier `situation` paragraph, or
 * the per-call one-line timeline. Below: the quoted items by kind with the call they came
 * from, the skill gaps (the lead's side set against the advisor's), the objection exchanges
 * ("Objections so far"), pay quotes when the card has them, and the lead's latest calls with
 * their analysis state.
 */
import { useTaxonomyLabels } from "../../api/queries";
import type { CardQuote, LeadItem, OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { StatusDot } from "../../components/StatusDot";
import { StoryBlock } from "../../components/StoryBlock";
import { fmt, pl, shortDay, shortDayOf, timeIst } from "../../lib/format";
import {
  AI_ASSESSED_NOTE,
  ANALYSIS_STATE,
  CALL_LIST_LIMIT,
  callsNote,
  duration,
  GAP_SOURCE,
  ITEM_KINDS,
  itemWhere,
  OUTCOME,
  skillGapsView,
  storyView,
} from "./logic";

export function LeadOverview({ data }: { data: OpenLead }) {
  const { labels } = useTaxonomyLabels();
  const label = (code: string | null | undefined) => (code ? (labels.get(code) ?? code) : "Not tagged");
  const callNo = new Map(data.calls.map((c) => [c.call_id, c.call_no]));
  const card = data.insight?.card ?? null;
  const since = data.insight?.calls_since_analysis ?? 0;
  const pay = Array.isArray(card?.pay_quotes) ? card.pay_quotes.filter((q): q is CardQuote => !!q && typeof q.quote === "string") : [];
  // skill gaps have their own section, where the AI's assessments stay apart from what was said
  const said = data.items.filter((i) => i.kind !== "gap");

  return (
    <div className="lov" data-testid="lead-overview">
      <div className="sect">
        <StoryTop data={data} />
        {since > 0 ? (
          <p className="lov-since sm" data-testid="calls-since">
            <Icon name="info" size={16} />
            <span>
              {fmt(since)} connected {pl(since, "call")} since the last analysis
            </span>
          </p>
        ) : null}
      </div>

      <div className="sect" data-testid="lead-items">
        <h3>What they said</h3>
        {said.length ? (
          <div className="lq-grid">
            {ITEM_KINDS.map((k) => {
              const rows = said.filter((i) => i.kind === k.kind);
              return (
                <div key={k.kind} className="lq-k" data-testid={`items-${k.kind}`}>
                  <h4>{k.title}</h4>
                  {rows.length ? (
                    <ul className="lq">
                      {rows.map((i) => (
                        <ItemRow key={i.item_id} item={i} label={label(i.category)} where={itemWhere(i, callNo)} />
                      ))}
                    </ul>
                  ) : (
                    <p className="muted sm">{k.empty}</p>
                  )}
                </div>
              );
            })}
          </div>
        ) : (
          <p className="muted">{data.insight ? "No quoted items yet" : "No call has been analysed yet"}</p>
        )}
      </div>

      <SkillGapsSection data={data} label={label} callNo={callNo} />

      <div className="sect" data-testid="lead-exchanges">
        <h3>Objections so far</h3>
        {data.exchanges.length ? (
          <div className="flat tw">
            <table className="dt lx">
              <caption className="vh">Objections on this lead and how they were handled</caption>
              <thead>
                <tr>
                  <th scope="col">Objection</th>
                  <th scope="col">How it was handled</th>
                  <th scope="col">Result</th>
                </tr>
              </thead>
              <tbody>
                {data.exchanges.map((x) => {
                  const o = x.outcome ? OUTCOME[x.outcome] : null;
                  return (
                    <tr key={x.exchange_id}>
                      <th scope="row" data-l="Objection">
                        <div className="cv">
                          {label(x.objection_theme)}
                          {x.lead_quote ? <span className="lq-q">&ldquo;{x.lead_quote}&rdquo;</span> : null}
                          <span className="cs">
                            {[x.call_no != null ? `Call ${x.call_no}` : null, x.call_started_at ? shortDayOf(x.call_started_at) : null]
                              .filter(Boolean)
                              .join(", ")}
                          </span>
                        </div>
                      </th>
                      <td data-l="How it was handled">
                        <div className="cv">
                          {x.advisor_reply_summary ?? <span className="muted">No reply recorded</span>}
                          {x.approach_code ? <span className="cs">{label(x.approach_code)}</span> : null}
                        </div>
                      </td>
                      <td data-l="Result">
                        <div className="cv">{o ? <StatusDot label={o.label} tone={o.tone} /> : <span className="muted">Not known</span>}</div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted">No objection raised yet</p>
        )}
      </div>

      {pay.length ? (
        <div className="sect" data-testid="lead-pay">
          <h3>Pay, in their words</h3>
          <ul className="lq">
            {pay.map((q, i) => (
              <li key={i}>
                <span className="lq-q">&ldquo;{q.quote}&rdquo;</span>
                {q.category ? <span className="cs">{label(q.category)}</span> : null}
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      <div className="sect" data-testid="lead-calls">
        <h3>Calls that connected</h3>
        {data.calls.length ? (
          <div className="flat tw">
            <table className="dt lc">
              <caption className="vh">The lead&apos;s latest calls that connected</caption>
              <thead>
                <tr>
                  <th scope="col">Call</th>
                  <th scope="col">When</th>
                  <th scope="col">PA</th>
                  <th scope="col">Analysis</th>
                </tr>
              </thead>
              <tbody>
                {data.calls.map((c) => {
                  const s = ANALYSIS_STATE[c.analysis_state] ?? { label: c.analysis_state, tone: "neu" as const };
                  return (
                    <tr key={c.call_id}>
                      <th scope="row" data-l="Call">
                        <div className="cv">
                          {c.call_no != null ? `Call ${c.call_no}` : "Call"}
                          <span className="cs">{[c.connected ? "Connected" : "Not connected", duration(c.duration_ms)].filter(Boolean).join(", ")}</span>
                        </div>
                      </th>
                      <td data-l="When">
                        <div className="cv">
                          {shortDayOf(c.started_at)}, {timeIst(c.started_at)}
                        </div>
                      </td>
                      <td data-l="PA">
                        <div className="cv">{c.pa_name ?? <span className="muted">Not known</span>}</div>
                      </td>
                      <td data-l="Analysis">
                        <div className="cv">
                          <StatusDot label={s.label} tone={s.tone} />
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {data.calls.length >= CALL_LIST_LIMIT ? <p className="cs">The latest {fmt(CALL_LIST_LIMIT)} are shown.</p> : null}
          </div>
        ) : (
          <p className="muted">{data.lead.calls > 0 ? "No call has connected yet" : "No call yet"}</p>
        )}
        {data.lead.calls > 0 ? <p className="cs" data-testid="calls-note">{callsNote(data.lead.calls, data.lead.connected_calls)}</p> : null}
      </div>
    </div>
  );
}

function StoryTop({ data }: { data: OpenLead }) {
  const v = storyView(data.insight?.card, data.calls, data.insight?.analysed_through);
  if (v.kind === "story") return <StoryBlock story={v.story} latestCallId={v.latestCallId} />;
  if (v.kind === "situation") {
    return (
      <section className="story" aria-labelledby="sit-h" data-testid="situation">
        <div className="story-hd">
          <h3 id="sit-h">Where the lead stands</h3>
          {v.asOf ? <p className="story-m">as of {longDate(v.asOf)}</p> : null}
        </div>
        <p className="story-t">{v.text}</p>
        <p className="story-l">AI summary from an earlier reading of the calls. The quotes below are the evidence.</p>
      </section>
    );
  }
  if (v.kind === "timeline") {
    return (
      <section aria-labelledby="tl-h" data-testid="call-timeline">
        <h3 id="tl-h" className="mb8">
          Call by call
        </h3>
        <ol className="tl">
          {v.rows.map((r, i) => (
            <li key={r.call_id}>
              <span className="tl-i">
                <Icon name="phone" size={16} />
              </span>
              <div>
                <div className="tl-h">
                  <b>Call {i + 1}</b>
                  <span className="tl-m">{shortDayOf(r.started_at)}</span>
                </div>
                <p>{r.summary}</p>
              </div>
            </li>
          ))}
        </ol>
        <p className="story-l mt8">AI summary of each call. The quotes below are the evidence.</p>
      </section>
    );
  }
  return (
    <p className="muted" data-testid="no-story">
      {data.insight ? "No summary of the calls yet" : "No call has been analysed yet"}
    </p>
  );
}

/** "12 Aug 2026" */
function longDate(iso: string): string {
  return `${shortDay(iso)} ${iso.slice(0, 4)}`;
}

/**
 * Skill gaps: the lead's side (what the lead said, and what the AI assessed from the lead's words)
 * set against what the advisor named. The agreement comes from the server; every gap carries its
 * label, its quote and its call, and the state is in words beside its dot.
 */
function SkillGapsSection({
  data,
  label,
  callNo,
}: {
  data: OpenLead;
  label: (code: string | null | undefined) => string;
  callNo: Map<string, number | null>;
}) {
  const v = skillGapsView(data.skill_gaps, data.items);
  return (
    <section className="sect" aria-labelledby="gaps-h" data-testid="lead-gaps">
      <h3 id="gaps-h">Skill gaps</h3>
      {v.state && v.rows.length ? (
        <div className="gp-state" data-testid="gaps-state">
          <StatusDot label={v.state.label} tone={v.state.tone} />
          <p className="sm">{v.state.line}</p>
        </div>
      ) : null}
      {v.rows.length ? (
        <ul className="lq gp" data-testid="gaps-list">
          {v.rows.map((r) => (
            <li key={r.key} data-testid="gap">
              <div className="gp-h">
                <span className="lq-c">{label(r.category)}</span>
                {r.status ? <span className="cs" data-testid="gap-status">{r.status}</span> : null}
              </div>
              {r.sides.map((g) => (
                <div key={g.item_id} className="gp-s" data-testid="gap-side">
                  <span className="gp-t">{GAP_SOURCE[g.source]}</span>
                  {g.quote ? <span className="lq-q">&ldquo;{g.quote}&rdquo;</span> : g.what ? <span className="lq-q">{g.what}</span> : null}
                  <span className="cs">{itemWhere(g, callNo)}</span>
                  {g.source === "ai_assessed" ? <span className="cs">{AI_ASSESSED_NOTE}</span> : null}
                </div>
              ))}
            </li>
          ))}
        </ul>
      ) : (
        <p className="muted" data-testid="gaps-empty">
          {data.insight ? "No skill gap found on the calls yet" : "No call has been analysed yet"}
        </p>
      )}
    </section>
  );
}

function ItemRow({ item, label, where }: { item: LeadItem; label: string; where: string }) {
  const answered = item.kind === "question" && item.detail && typeof item.detail.answered === "boolean" ? item.detail.answered : null;
  const tags = [
    item.is_primary ? "Main one" : null,
    item.provisional ? "Provisional" : null,
    item.source === "confirmed_summary" ? "Advisor's summary, confirmed by the lead" : null,
    item.source === "advisor_turn" ? "Said by the advisor" : null,
    answered === true ? "Answered" : answered === false ? "Not answered yet" : null,
  ].filter(Boolean);
  return (
    <li>
      <span className="lq-c">{label}</span>
      {item.quote ? <span className="lq-q">&ldquo;{item.quote}&rdquo;</span> : item.what ? <span className="lq-q">{item.what}</span> : null}
      <span className="cs">{[where, ...tags].join(". ")}</span>
    </li>
  );
}
