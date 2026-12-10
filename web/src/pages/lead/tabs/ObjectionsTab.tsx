/**
 * Objections and questions: each objection once, with how it was handled and its result (needing
 * an answer first, then the newest call), and the questions the lead asked (not answered first).
 * The legend buttons above each table filter its rows on this view only; the counts in them and in
 * the tab's badge are always the totals.
 */
import type { OpenLead } from "../../../api/types";
import { fmt } from "../../../lib/format";
import type { Tone } from "../../../lib/labels";
import { CallRef } from "../parts/CallRef";
import { ItemWords } from "../parts/Said";
import { Section } from "../parts/Section";
import { ItemTags, StateWord } from "../parts/StateWord";
import { Topic, useLabel } from "../parts/Topic";
import {
  answeredState,
  callNumbers,
  filterObjections,
  filterQuestions,
  objectionCounts,
  questionRows,
  resultState,
  type AnsweredFilter,
  type ObjectionRow,
  type ResultFilter,
} from "../tabsLogic";

interface LegendOption<T extends string> {
  id: T;
  label: string;
  tone: Tone | null;
  count: number;
}

function Legend<T extends string>({ label, options, value, onChange, testId }: { label: string; options: LegendOption<T>[]; value: T; onChange: (v: T) => void; testId: string }) {
  return (
    <div className="legend" role="group" aria-label={label} data-testid={testId}>
      {options.map((o) => (
        <button key={o.id} type="button" className="lg-b" aria-pressed={value === o.id} onClick={() => onChange(o.id)}>
          {o.tone ? <StateWord label={o.label} tone={o.tone} /> : <span>{o.label}</span>}
          <b className="lg-n">{fmt(o.count)}</b>
        </button>
      ))}
    </div>
  );
}

export function ObjectionsTab({
  data,
  objections,
  evidence,
  objFilter,
  onObjFilter,
  qFilter,
  onQFilter,
}: {
  data: OpenLead;
  objections: ObjectionRow[];
  evidence: Set<string>;
  objFilter: ResultFilter;
  onObjFilter: (f: ResultFilter) => void;
  qFilter: AnsweredFilter;
  onQFilter: (f: AnsweredFilter) => void;
}) {
  const label = useLabel();
  const c = objectionCounts(objections);
  const objOptions: LegendOption<ResultFilter>[] = [
    { id: "all" as const, label: "All", tone: null, count: c.all },
    { id: "unanswered" as const, label: "Not answered yet", tone: "warn" as const, count: c.unanswered },
    { id: "pushback" as const, label: "Pushed back", tone: "bad" as const, count: c.pushback },
    { id: "neutral" as const, label: "No change", tone: "neu" as const, count: c.neutral },
    { id: "advanced" as const, label: "Moved forward", tone: "ok" as const, count: c.advanced },
    { id: "unknown" as const, label: "Not known", tone: "neu" as const, count: c.unknown },
  ].filter((o) => o.id !== "unknown" || o.count > 0);
  const shown = filterObjections(objections, objFilter);

  const questions = questionRows(data.items, callNumbers(data), evidence);
  const qNo = questions.filter((q) => q.answered === false).length;
  const qYes = questions.filter((q) => q.answered === true).length;
  const qOptions: LegendOption<AnsweredFilter>[] = [
    { id: "all" as const, label: "All", tone: null, count: questions.length },
    { id: "no" as const, label: "Not answered yet", tone: "warn" as const, count: qNo },
    { id: "yes" as const, label: "Answered", tone: "ok" as const, count: qYes },
    { id: "unknown" as const, label: "Not known", tone: "neu" as const, count: questions.length - qNo - qYes },
  ].filter((o) => o.id !== "unknown" || o.count > 0);
  const qShown = filterQuestions(questions, qFilter);
  const empty = data.insight ? null : "No call has been analysed yet";

  return (
    <div className="lp" data-testid="tab-objections">
      <Section
        title="Objections"
        count={objections.length}
        right={objections.length ? <Legend label="Show objections by result" options={objOptions} value={objFilter} onChange={onObjFilter} testId="objections-legend" /> : null}
        sub={objections.length ? "Each objection once, with how it was handled. Needing an answer first, then newest call." : null}
        flush
        testId="lead-objections"
      >
        {shown.length ? (
          <div className="lt-w">
            <table className="dt lt lt-obj">
              <caption className="vh">Each objection the lead raised, how it was handled and the result</caption>
              <thead>
                <tr>
                  <th scope="col">Result</th>
                  <th scope="col">Objection</th>
                  <th scope="col">What was said</th>
                  <th scope="col">How it was handled</th>
                  <th scope="col">Call · date · min</th>
                </tr>
              </thead>
              <tbody>
                {shown.map((r) => {
                  const s = resultState(r.result);
                  return (
                    <tr key={r.key} className={`s-${s.tone}`} data-testid="objection-row">
                      <td className="w1" data-l="Result">
                        <StateWord label={s.label} tone={s.tone} />
                      </td>
                      <th scope="row" data-l="Objection">
                        <Topic code={r.topic} />
                        <ItemTags main={r.main} provisional={r.provisional} evidence={r.evidence} />
                      </th>
                      <td className="lt-words" data-l="What was said">
                        {r.quote || r.what ? <ItemWords quote={r.quote} what={r.what} source={r.source} /> : <span className="muted">No words recorded</span>}
                      </td>
                      <td data-l="How it was handled">
                        {r.reply ? (
                          <>
                            <span>{r.reply}</span>
                            {r.approach ? <span className="cs">Approach: {label(r.approach)}</span> : null}
                          </>
                        ) : r.paired || r.result === "unanswered" ? (
                          <span className="norep">No reply recorded</span>
                        ) : (
                          <span className="muted">Handling not recorded</span>
                        )}
                      </td>
                      <td className="w1" data-l="Call · date · min">
                        <CallRef callNo={r.callNo} date={r.date} minute={r.minute} noCall="On a call" />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted lx-pad" data-testid="objections-empty">
            {objections.length ? "No objection with this result" : (empty ?? "No objection raised yet")}
          </p>
        )}
      </Section>

      <Section
        title="Questions they asked"
        count={questions.length}
        right={questions.length ? <Legend label="Show questions by answer" options={qOptions} value={qFilter} onChange={onQFilter} testId="questions-legend" /> : null}
        sub={questions.length ? "Not answered first, then newest call." : null}
        flush
        testId="lead-questions"
      >
        {qShown.length ? (
          <div className="lt-w">
            <table className="dt lt lt-q">
              <caption className="vh">The questions the lead asked, and whether they were answered</caption>
              <thead>
                <tr>
                  <th scope="col">Answered</th>
                  <th scope="col">Topic</th>
                  <th scope="col">What was asked</th>
                  <th scope="col">Call · date · min</th>
                </tr>
              </thead>
              <tbody>
                {qShown.map((q) => {
                  const s = answeredState(q.answered);
                  return (
                    <tr key={q.key} className={`s-${s.tone}`} data-testid="question-row">
                      <td className="w1" data-l="Answered">
                        <StateWord label={s.label} tone={s.tone} />
                      </td>
                      <th scope="row" data-l="Topic">
                        <Topic code={q.topic} />
                        <ItemTags main={q.main} provisional={q.provisional} evidence={q.evidence} />
                      </th>
                      <td className="lt-words" data-l="What was asked">
                        {q.quote || q.what ? <ItemWords quote={q.quote} what={q.what} source={q.source} /> : <span className="muted">No words recorded</span>}
                      </td>
                      <td className="w1" data-l="Call · date · min">
                        <CallRef callNo={q.callNo} date={q.date} minute={q.minute} noCall="On a call" />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : (
          <p className="muted lx-pad" data-testid="questions-empty">
            {questions.length ? "No question with this answer" : (empty ?? "No question asked yet")}
          </p>
        )}
      </Section>
    </div>
  );
}
