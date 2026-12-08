/**
 * The Overview tab. Top: the lead story (design 7.6), or the earlier `situation` paragraph, or
 * the per-call one-line timeline; then, for a lead that has not enrolled, the AI's assessment of
 * why ("Why this lead was lost" or "What is holding this lead back") with its evidence. Below:
 * the quoted items by kind with the call they came from, what the advisor said or did not do on
 * each call (kept apart from what the lead said), the skill gaps (the lead's side set against the
 * advisor's), the objection exchanges ("Objections so far"), pay quotes when the card has them,
 * and every call dialled to the lead ("Calls dialled", or the stored calls while the dials are
 * not complete) with the analysis state of each stored call.
 */
import { useState } from "react";
import { Link } from "react-router-dom";
import { useTaxonomyLabels } from "../../api/queries";
import type { CardQuote, LeadDial, LeadDials, LeadItem, NotEnrolledEvidence, OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { StatusDot } from "../../components/StatusDot";
import { StoryBlock } from "../../components/StoryBlock";
import { fmt, pl, shortDay, shortDayOf, timeIst } from "../../lib/format";
import { callHref } from "../calls/callState";
import {
  AI_ASSESSED_NOTE,
  ANALYSIS_STATE,
  CALL_LIST_LIMIT,
  callsNote,
  dialCallWords,
  type DialFilter,
  dialListView,
  dialsComplete,
  dialsNote,
  dialWhen,
  duration,
  evidenceWhere,
  factorsByCall,
  GAP_SOURCE,
  ITEM_KINDS,
  itemWhere,
  NOT_ENROLLED_EMPTY,
  NOT_MARKED_CONNECTED_NOTE,
  notEnrolledView,
  OUTCOME,
  skillGapsView,
  speakerWords,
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

      <NotEnrolledSection data={data} />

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

      <AdvisorSideSection data={data} label={label} />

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

      {dialsComplete(data.dials) ? <DialsSection data={data} dials={data.dials} /> : <StoredCallsSection data={data} />}
    </div>
  );
}

/** The stored calls only, as before the dials: while the dials are not complete (the first load
 * has not finished, or they are switched off) or from a server older than them. */
function StoredCallsSection({ data }: { data: OpenLead }) {
  return (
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
  );
}

/**
 * Every dialled call: the stored calls and the dials without a call row, newest first, 20 at a
 * time ("Show all" expands without a request), narrowed to the calls with talk time when asked.
 * Below: the line explaining "Not marked connected" when such a row is shown, and the footnote
 * setting what is listed against the CRM's own count.
 */
function DialsSection({ data, dials }: { data: OpenLead; dials: LeadDials }) {
  const [filter, setFilter] = useState<DialFilter>("all");
  const [expanded, setExpanded] = useState(false);
  const v = dialListView(dials, filter, expanded);
  const note = dialsNote(data.lead.calls, data.lead.connected_calls, dials.listed, dials.kept_from);
  const choose = (f: DialFilter) => {
    setFilter(f);
    setExpanded(false);
  };
  return (
    <div className="sect" data-testid="lead-calls">
      <h3>Calls dialled</h3>
      {v.filter ? (
        <div className="acts dl-f" role="group" aria-label="Which calls to list" data-testid="dials-filter">
          <button type="button" className="btn btn-sm" aria-pressed={filter === "all"} onClick={() => choose("all")} data-testid="dials-filter-all">
            {v.filter.all}
          </button>
          <button type="button" className="btn btn-sm" aria-pressed={filter === "talk"} onClick={() => choose("talk")} data-testid="dials-filter-talk">
            {v.filter.talk}
          </button>
        </div>
      ) : null}
      {v.rows.length ? (
        <div className="flat tw">
          <table className="dt lc" id="lead-dials">
            <caption className="vh">Every call dialled to this lead, newest first</caption>
            <thead>
              <tr>
                <th scope="col">Call</th>
                <th scope="col">When</th>
                <th scope="col">PA</th>
                <th scope="col">Analysis</th>
              </tr>
            </thead>
            <tbody>
              {v.rows.map((r, i) => (
                <DialRow key={r.kind === "call" && r.call_id ? `c:${r.call_id}` : `a:${r.started_at}:${i}`} row={r} seconds={v.seconds[i] ?? false} />
              ))}
            </tbody>
          </table>
          {v.more ? (
            <button type="button" className="btn btn-sm mt8" aria-expanded={expanded} aria-controls="lead-dials" onClick={() => setExpanded((e) => !e)} data-testid="dials-more">
              {v.more}
            </button>
          ) : null}
          {v.latestNote ? <p className="cs">{v.latestNote}</p> : null}
        </div>
      ) : (
        <p className="muted">{data.lead.calls > 0 ? "No dialled call is listed yet" : "No call yet"}</p>
      )}
      {v.notMarkedShown ? (
        <p className="cs" data-testid="nmc-note">
          {NOT_MARKED_CONNECTED_NOTE}
        </p>
      ) : null}
      {note ? (
        <p className="cs" data-testid="calls-note">
          {note}
        </p>
      ) : null}
    </div>
  );
}

function DialRow({ row, seconds }: { row: LeadDial; seconds: boolean }) {
  const w = dialCallWords(row);
  const s = row.kind === "call" && row.analysis_state ? (ANALYSIS_STATE[row.analysis_state] ?? { label: row.analysis_state, tone: "neu" as const }) : null;
  return (
    <tr data-testid="dial-row" data-kind={row.kind}>
      <th scope="row" data-l="Call">
        <div className="cv">
          {w.main}
          {w.second ? <span className="cs">{w.second}</span> : null}
        </div>
      </th>
      <td data-l="When">
        <div className="cv">{dialWhen(row.started_at, seconds)}</div>
      </td>
      <td data-l="PA">
        <div className="cv">{row.pa_name ?? <span className="muted">Not known</span>}</div>
      </td>
      <td data-l="Analysis">
        <div className="cv">{s ? <StatusDot label={s.label} tone={s.tone} /> : <span className="muted">Nothing to analyse</span>}</div>
      </td>
    </tr>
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

/**
 * Why the lead has not enrolled: the AI's assessment (whose side in words beside a dot, the
 * reasons, the reasoning, the confidence and when it was written) and the quotes behind it, each
 * with whose words they are and a link to the call. Nothing at all for an enrolled lead.
 */
function NotEnrolledSection({ data }: { data: OpenLead }) {
  const v = notEnrolledView(data.not_enrolled, data.lead);
  if (!v) return null;
  const a = v.assessment;
  return (
    <section className="sect" aria-labelledby="ne-h" data-testid="not-enrolled">
      <h3 id="ne-h">{v.heading}</h3>
      {a ? (
        <>
          <div className="gp-state" data-testid="ne-side">
            <StatusDot label={a.side.label} tone={a.side.tone} />
            <p className="sm">{a.side.line}</p>
          </div>
          <dl className="ne-r" data-testid="ne-reasons">
            <div>
              <dt>On the lead&apos;s side</dt>
              <dd>{a.leadReason}</dd>
            </div>
            <div>
              <dt>On the advisor&apos;s side</dt>
              <dd>{a.advisorReason}</dd>
            </div>
          </dl>
          <p className="story-t" data-testid="ne-reasoning">
            {a.reasoning}
          </p>
          {a.stale ? (
            <p className="story-stale" data-testid="ne-stale">
              <Icon name="info" size={16} />
              <span>Not updated after the latest call. This assessment is from an earlier read.</span>
            </p>
          ) : null}
          <p className="story-l" data-testid="ne-ai">
            {a.note} The quotes below are the evidence.
          </p>
          <EvidenceList title="Evidence on the lead's side" rows={a.leadEvidence} advisorSide={false} testId="ne-ev-lead" />
          <EvidenceList title="Evidence on the advisor's side" rows={a.advisorEvidence} advisorSide testId="ne-ev-advisor" />
        </>
      ) : (
        <p className="muted" data-testid="ne-empty">
          {NOT_ENROLLED_EMPTY}
        </p>
      )}
    </section>
  );
}

function EvidenceList({ title, rows, advisorSide, testId }: { title: string; rows: NotEnrolledEvidence[]; advisorSide: boolean; testId: string }) {
  if (!rows.length) return null;
  return (
    <div className="ne-ev" data-testid={testId}>
      <h4>{title}</h4>
      <ul className="lq">
        {rows.map((e, i) => {
          const o = e.outcome ? OUTCOME[e.outcome] : null;
          return (
            <li key={e.item_id ?? e.factor_id ?? i} data-testid="ne-quote">
              <span className="gp-t">{speakerWords(e.speaker, advisorSide)}</span>
              {e.quote ? <span className="lq-q">&ldquo;{e.quote}&rdquo;</span> : e.what ? <span className="lq-q">{e.what}</span> : null}
              <span className="cs">
                <CallLink callId={e.call_id} callNo={e.call_no} text={evidenceWhere(e)} />
                {o ? `. Advisor's reply: ${o.label}` : null}
              </span>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** The call's place as a link to the call when it is one of the lead's stored calls. */
function CallLink({ callId, callNo, text }: { callId: string | null; callNo: number | null; text: string }) {
  if (!callId || callNo == null) return <>{text}</>;
  return (
    <Link className="lk" to={callHref(callId)}>
      {text}
    </Link>
  );
}

/**
 * What the advisor said or did not do on each call that made enrolling less likely, call by call,
 * under its own heading: never part of what the lead said. Shown wherever the assessment is (a
 * lead that has not enrolled).
 */
function AdvisorSideSection({ data, label }: { data: OpenLead; label: (code: string | null | undefined) => string }) {
  if (!notEnrolledView(data.not_enrolled, data.lead)) return null;
  const calls = factorsByCall(data.not_enrolled?.advisor_factors);
  return (
    <section className="sect" aria-labelledby="adv-h" data-testid="advisor-side">
      <h3 id="adv-h">What the advisor said or did not do, by call</h3>
      {calls.length ? (
        <>
          {calls.map((c) => (
            <div key={c.call_id} className="lq-k ne-call" data-testid="advisor-call">
              <h4>{c.title}</h4>
              <ul className="lq">
                {c.rows.map((f) => (
                  <li key={f.factor_id} data-testid="advisor-factor">
                    <span className="lq-c">{f.label ?? label(f.category)}</span>
                    <span className="lq-q">{f.what}</span>
                    <span className="gp-t">{speakerWords(f.quote_speaker, true)}</span>
                    <span className="lq-q">&ldquo;{f.quote}&rdquo;</span>
                    <span className="cs">
                      {[f.minute != null ? `Minute ${f.minute}` : null, f.is_primary ? "Main one" : null].filter(Boolean).join(". ")}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          ))}
          <p className="story-l">AI assessment of each call, not something the lead said.</p>
        </>
      ) : (
        <p className="muted" data-testid="advisor-side-empty">
          {data.insight ? "Nothing found on the advisor's side on the calls so far" : "No call has been analysed yet"}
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
