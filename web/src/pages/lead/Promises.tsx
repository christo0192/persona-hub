/**
 * Promises on the lead, as a table: open ones first (overdue, due today, later), each with who
 * promised, what, their words, where it was said and when it is due; the closed ones fold into one
 * row with a Show button. The lead's owner and the owner's manager can mark an open promise "sent"
 * or "not needed" (api.mark_promise); the change shows at once and is rolled back if the call fails.
 * Writes are disabled while Persona Hub is updating. The actions sit in the promise's own cell.
 */
import { useId, useState, type Ref } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toAppError, type AppError } from "../../api/errors";
import { api } from "../../api/functions";
import type { LeadPromise, MarkPromiseResult, OpenLead } from "../../api/types";
import { Icon } from "../../components/Icon";
import { useWritesPaused } from "../../state/writeGate";
import { fmt } from "../../lib/format";
import { isOpenPromise, madeByWords, promiseView, sortPromises } from "./logic";
import { CallRef } from "./parts/CallRef";
import { AdvisorWords, LeadWords } from "./parts/Said";
import { Section } from "./parts/Section";
import { StateWord } from "./parts/StateWord";
import { TAGGED_STATES } from "./tabsLogic";

type Mark = "sent" | "not_needed";

interface MarkVars {
  key: string;
  mark: Mark;
}

/** "Was due 9 Dec, 1 day ago" (bold) and the rest of the line after its first sentence. */
export function dueParts(line: string): { head: string; rest: string | null } {
  const i = line.indexOf(". ");
  return i < 0 ? { head: line, rest: null } : { head: line.slice(0, i), rest: line.slice(i + 2) };
}

export function PromisesCard({
  data,
  canMark,
  showClosed,
  onShowClosed,
  headingRef,
}: {
  data: OpenLead;
  canMark: boolean;
  showClosed: boolean;
  onShowClosed: (shown: boolean) => void;
  headingRef?: Ref<HTMLHeadingElement>;
}) {
  const qc = useQueryClient();
  const paused = useWritesPaused();
  const leadId = data.lead.lead_id;
  const key = ["open_lead", leadId] as const;
  const [failed, setFailed] = useState<{ key: string; error: AppError } | null>(null);
  const closedId = useId();

  const m = useMutation<MarkPromiseResult, AppError, MarkVars, { before: OpenLead | undefined }>({
    mutationFn: (v) => api.mark_promise({ p_lead_id: leadId, p_promise_key: v.key, p_mark: v.mark }),
    onMutate: async (v) => {
      setFailed(null);
      await qc.cancelQueries({ queryKey: key });
      const before = qc.getQueryData<OpenLead>(key);
      if (before) {
        qc.setQueryData<OpenLead>(key, {
          ...before,
          promises: before.promises.map((p) => (p.promise_key === v.key ? { ...p, mark: v.mark, marked_at: new Date().toISOString() } : p)),
        });
      }
      return { before };
    },
    onError: (error, v, ctx) => {
      if (ctx?.before) qc.setQueryData(key, ctx.before);
      setFailed({ key: v.key, error: toAppError(error) });
    },
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: key });
      void qc.invalidateQueries({ queryKey: ["home_counts"] });
      void qc.invalidateQueries({ queryKey: ["list_leads"] });
    },
  });

  const rows = sortPromises(data.promises);
  const open = rows.filter(isOpenPromise);
  const closed = rows.filter((p) => !isOpenPromise(p));
  const right = rows.length ? (
    <span className="lx-note">
      {fmt(open.length)} open, {fmt(closed.length)} closed. Open ones by due date
    </span>
  ) : null;
  const row = (p: LeadPromise) => (
    <PromiseRow
      key={p.promise_key}
      p={p}
      today={data.today}
      canMark={canMark}
      paused={paused}
      busy={m.isPending && m.variables?.key === p.promise_key}
      error={failed?.key === p.promise_key ? failed.error : null}
      onMark={(mark) => m.mutate({ key: p.promise_key, mark })}
    />
  );

  return (
    <Section title="Promises" count={rows.length} right={right} flush testId="lead-promises" ref={headingRef}>
      {rows.length ? (
        <div className="lt-w">
          <table className="dt lt lt-prom">
            <caption className="vh">Promises made on the calls, open ones first by due date</caption>
            <thead>
              <tr>
                <th scope="col">State and who</th>
                <th scope="col">Promise, their words and actions</th>
                <th scope="col">Call · date · min</th>
                <th scope="col">Due</th>
              </tr>
            </thead>
            <tbody>
              {open.map(row)}
              {closed.length ? (
                <tr className="pr-closed" data-testid="promises-closed">
                  <td colSpan={4} data-l="">
                    <div className="cl-sum">
                      <b>{fmt(closed.length)} closed</b>
                      {closed.map((p) => {
                        const v = promiseView(p, data.today);
                        return (
                          <span key={p.promise_key} className="cl-i">
                            <StateWord label={v.label} tone={v.tone} />
                            <span className="cl-w">{p.what}</span>
                            {p.call_no != null ? <span className="muted">call {p.call_no}</span> : null}
                          </span>
                        );
                      })}
                      <button
                        type="button"
                        className="btn btn-sm"
                        aria-expanded={showClosed}
                        aria-controls={closedId}
                        onClick={() => onShowClosed(!showClosed)}
                        data-testid="promises-show-closed"
                      >
                        <Icon name={showClosed ? "chevDown" : "chevRight"} size={16} />
                        {showClosed ? "Hide" : "Show"}
                        <span className="vh"> the closed promises</span>
                      </button>
                    </div>
                  </td>
                </tr>
              ) : null}
            </tbody>
            <tbody id={closedId} hidden={!showClosed}>
              {showClosed ? closed.map(row) : null}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="muted lx-pad">No promise made on the calls yet</p>
      )}
      {!canMark && rows.length ? (
        <p className="ro-note lx-pad" data-testid="promises-read-only">
          <Icon name="lock" size={16} />
          <span>Read only: only the owner and their manager can mark promises.</span>
        </p>
      ) : null}
    </Section>
  );
}

function PromiseRow({
  p,
  today,
  canMark,
  paused,
  busy,
  error,
  onMark,
}: {
  p: LeadPromise;
  today: string;
  canMark: boolean;
  paused: boolean;
  busy: boolean;
  error: AppError | null;
  onMark: (mark: Mark) => void;
}) {
  const v = promiseView(p, today);
  const due = dueParts(v.line);
  const cls = [`s-${v.tone}`, v.label === "Overdue" ? "t-bad" : v.label === "Due today" ? "t-warn" : "", v.open ? "" : "done"].filter(Boolean).join(" ");
  return (
    <tr className={cls} data-testid="promise" data-key={p.promise_key}>
      <td className="w1 pr-st" data-l="State and who">
        <StateWord label={v.label} tone={v.tone} tagged={TAGGED_STATES.has(v.label)} />
        <span className="pr-who">{madeByWords(p)}</span>
      </td>
      <td className="pr-main" data-l="Promise">
        <span className="pr-what">{p.what}</span>
        {p.quote ? p.made_by === "lead" ? <LeadWords text={p.quote} /> : <AdvisorWords text={p.quote} who={null} /> : null}
        {v.open && canMark ? (
          <div className="acts pr-a">
            <button type="button" className="btn btn-p btn-sm" disabled={paused || busy} onClick={() => onMark("sent")}>
              <Icon name="check" size={16} />
              Mark as sent
            </button>
            <button type="button" className="btn btn-sm" disabled={paused || busy} onClick={() => onMark("not_needed")}>
              Not needed
            </button>
          </div>
        ) : null}
        {v.open && canMark && paused ? <p className="cs">Changes are paused while Persona Hub updates.</p> : null}
        {error ? (
          <p className="err sm" role="alert">
            Not saved. {error.message}
          </p>
        ) : null}
      </td>
      <td className="w1" data-l="Call · date · min">
        <CallRef callNo={p.call_no} date={p.made_on} minute={p.minute} noCall="On a call" />
      </td>
      <td className="pr-due" data-l="Due" data-testid="promise-line">
        <span className="pr-dueh">{due.head}</span>
        {due.rest ? <span className="cs">{due.rest}</span> : null}
      </td>
    </tr>
  );
}
