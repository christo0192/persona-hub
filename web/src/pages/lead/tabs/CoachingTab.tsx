/**
 * Coaching: what is holding the lead back in full (whose side, the reasoning, and each side's
 * reason with the quotes behind it), what the advisor said or did not do on each call, and the
 * skill gaps (the lead's side set against what the advisor named). An enrolled lead keeps only
 * the skill gaps: no assessment is kept for enrolled leads.
 */
import type { NotEnrolledEvidence, OpenLead } from "../../../api/types";
import { Icon } from "../../../components/Icon";
import { shortDay } from "../../../lib/format";
import { callHref } from "../../calls/callState";
import { AI_ASSESSED_NOTE, factorsByCall, GAP_SOURCE, notEnrolledView, NOT_ENROLLED_EMPTY, OUTCOME, skillGapsView, speakerWords } from "../logic";
import { CallRef } from "../parts/CallRef";
import { AdvisorWords, AnalysisWords, LeadWords, Speaker } from "../parts/Said";
import { Section, useJumpTarget } from "../parts/Section";
import { ItemTags, StateWord } from "../parts/StateWord";
import { Topic } from "../parts/Topic";
import { stateOf, type JumpTarget } from "../tabsLogic";

export function CoachingTab({ data, evidence, jump, onJumped }: { data: OpenLead; evidence: Set<string>; jump?: JumpTarget | null; onJumped?: () => void }) {
  const v = notEnrolledView(data.not_enrolled, data.lead);
  const enrolled = data.lead.enrolled || data.lead.stage === "enrolled";
  return (
    <div className="lp" data-testid="tab-coaching">
      {enrolled ? (
        <p className="band band-ok" data-testid="coaching-enrolled">
          <Icon name="checkc" size={16} />
          <span>
            {data.lead.sale_date ? `Enrolled on ${shortDay(data.lead.sale_date)}` : "Enrolled"}: no assessment is kept for enrolled leads
          </span>
        </p>
      ) : null}
      {v ? <HoldingBackFull data={data} focus={jump === "holding"} onFocused={onJumped} /> : null}
      {v ? (
        <div className="g21">
          <div className="stack">
            <AdvisorByCall data={data} evidence={evidence} />
          </div>
          <div className="stack">
            <SkillGaps data={data} />
          </div>
        </div>
      ) : (
        <SkillGaps data={data} wide />
      )}
    </div>
  );
}

const noop = () => undefined;

function HoldingBackFull({ data, focus, onFocused = noop }: { data: OpenLead; focus: boolean; onFocused?: () => void }) {
  const heading = useJumpTarget(focus, onFocused);
  const v = notEnrolledView(data.not_enrolled, data.lead);
  if (!v) return null;
  const a = v.assessment;
  return (
    <Section title={v.heading} testId="not-enrolled" ref={heading}>
      {a ? (
        <div className="why3">
          <div className="why-r">
            <div className="side-l" data-testid="ne-side">
              <StateWord label={a.side.label} tone={a.side.tone} />
              <span className="tx2">{a.side.line}</span>
            </div>
            <p className="why-t" data-testid="ne-reasoning">
              {a.reasoning}
            </p>
            {a.stale ? (
              <p className="band band-warn" data-testid="ne-stale">
                <Icon name="info" size={16} />
                <span>Not updated after the latest call. This assessment is from an earlier read.</span>
              </p>
            ) : null}
            <p className="ailbl" data-testid="ne-ai">
              {a.note} The quotes are the evidence.
            </p>
          </div>
          <div className="sides" data-testid="ne-reasons">
            <SideBox title="On the lead's side" reason={a.leadReason} rows={a.leadEvidence} advisorSide={false} testId="ne-ev-lead" />
            <SideBox title="On the advisor's side" reason={a.advisorReason} rows={a.advisorEvidence} advisorSide testId="ne-ev-advisor" />
          </div>
        </div>
      ) : (
        <p className="muted" data-testid="ne-empty">
          {NOT_ENROLLED_EMPTY}
        </p>
      )}
    </Section>
  );
}

function SideBox({ title, reason, rows, advisorSide, testId }: { title: string; reason: string; rows: NotEnrolledEvidence[]; advisorSide: boolean; testId: string }) {
  return (
    <div className="side">
      <span className="side-k">{title}</span>
      <b className="side-v">{reason}</b>
      {rows.length ? (
        <div data-testid={testId}>
          <h3 className="h4 mt8">
            Evidence
            <span className="cnt">{rows.length}</span>
          </h3>
          <ul className="ev">
            {rows.map((e, i) => {
              const o = e.outcome ? OUTCOME[e.outcome] : null;
              const who = speakerWords(e.speaker, advisorSide);
              const text = e.quote;
              return (
                <li key={e.item_id ?? e.factor_id ?? i} data-testid="ne-quote">
                  <Speaker who={who}>
                    <CallRef callNo={e.call_no} date={e.call_started_at} minute={e.minute} to={e.call_id && e.call_no != null ? callHref(e.call_id) : null} noCall="On a call" />
                  </Speaker>
                  {text ? e.speaker === "advisor" ? <AdvisorWords text={text} who={null} /> : <LeadWords text={text} /> : e.what ? <AnalysisWords text={e.what} /> : null}
                  {o ? (
                    <span className="ev-reply">
                      Advisor&apos;s reply: <StateWord label={o.label} tone={o.tone} />
                    </span>
                  ) : null}
                </li>
              );
            })}
          </ul>
        </div>
      ) : (
        <p className="cs">No quote behind it</p>
      )}
    </div>
  );
}

function AdvisorByCall({ data, evidence }: { data: OpenLead; evidence: Set<string> }) {
  const calls = factorsByCall(data.not_enrolled?.advisor_factors);
  const total = calls.reduce((n, c) => n + c.rows.length, 0);
  return (
    <Section title="What the advisor said or did not do, by call" count={total} testId="advisor-side">
      {calls.length ? (
        <>
          <div className="cols2">
            {calls.map((c) => (
              <div key={c.call_id} className="adv-c" data-testid="advisor-call">
                <h3 className="h4" aria-label={c.title}>
                  <CallRef callNo={c.rows[0]?.call_no ?? null} date={c.rows[0]?.call_started_at ?? null} noCall="A call" />
                  <span className="cnt">{c.rows.length}</span>
                </h3>
                <ul>
                  {c.rows.map((f) => (
                    <li key={f.factor_id} className="adv-r" data-testid="advisor-factor">
                      <div className="adv-top">
                        <span className="adv-t">
                          <Topic code={f.category} text={f.label} />
                          <ItemTags main={f.is_primary} evidence={evidence.has(f.factor_id)} />
                        </span>
                        <span className="ci-m">{f.minute != null ? `min ${f.minute}` : ""}</span>
                      </div>
                      <p className="adv-w">{f.what}</p>
                      {f.quote_speaker === "advisor" ? <AdvisorWords text={f.quote} /> : <LeadWords text={f.quote} who={speakerWords(f.quote_speaker, true)} />}
                    </li>
                  ))}
                </ul>
              </div>
            ))}
          </div>
          <p className="ailbl">AI assessment of each call, not something the lead said.</p>
        </>
      ) : (
        <p className="muted" data-testid="advisor-side-empty">
          {data.insight ? "Nothing found on the advisor's side on the calls so far" : "No call has been analysed yet"}
        </p>
      )}
    </Section>
  );
}

function SkillGaps({ data, wide }: { data: OpenLead; wide?: boolean }) {
  const v = skillGapsView(data.skill_gaps, data.items);
  const callNo = new Map<string, number | null>();
  for (const r of data.dials?.rows ?? []) if (r.call_id) callNo.set(r.call_id, r.call_no);
  for (const c of data.calls) callNo.set(c.call_id, c.call_no);
  return (
    <Section title="Skill gaps" count={v.rows.length} testId="lead-gaps" className={wide ? "gaps-wide" : undefined}>
      {v.state && v.rows.length ? (
        <div className="side-l" data-testid="gaps-state">
          <StateWord label={v.state.label} tone={v.state.tone} />
          <span className="sm tx2">{v.state.line}</span>
        </div>
      ) : null}
      {v.rows.length ? (
        <ul className="gp" data-testid="gaps-list">
          {v.rows.map((r) => {
            const s = r.status ? stateOf(r.status) : null;
            return (
              <li key={r.key} className="gp-row" data-testid="gap">
                <div className="gp-h">
                  <Topic code={r.category} />
                  {s ? <StateWord label={s.label} tone={s.tone} testId="gap-status" /> : null}
                </div>
                {r.sides.map((g) => {
                  const text = g.quote;
                  return (
                    <div key={g.item_id} className="gp-s" data-testid="gap-side">
                      <div className="spk">
                        <span className="who gp-t">{GAP_SOURCE[g.source]}</span>
                        <CallRef callNo={g.call_id ? (callNo.get(g.call_id) ?? null) : null} date={g.call_started_at} minute={g.minute} noCall="On a call" />
                      </div>
                      {text ? g.source === "advisor_diagnosed" ? <AdvisorWords text={text} who={null} /> : <LeadWords text={text} /> : g.what ? <AnalysisWords text={g.what} /> : null}
                      {g.source === "ai_assessed" ? <p className="ailbl">{AI_ASSESSED_NOTE}</p> : null}
                    </div>
                  );
                })}
              </li>
            );
          })}
        </ul>
      ) : (
        <p className="muted" data-testid="gaps-empty">
          {data.insight ? "No skill gap found on the calls yet" : "No call has been analysed yet"}
        </p>
      )}
    </Section>
  );
}
