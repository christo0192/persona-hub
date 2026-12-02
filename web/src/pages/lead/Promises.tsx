/**
 * Promises on the lead: open ones first (overdue, due today, later), then the closed ones.
 * The lead's owner and the owner's manager can mark an open promise "sent" or "not needed"
 * (api.mark_promise); the change shows at once and is rolled back if the call fails. Writes
 * are disabled while Persona Hub is updating.
 */
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { toAppError, type AppError } from "../../api/errors";
import { api } from "../../api/functions";
import type { LeadPromise, MarkPromiseResult, OpenLead } from "../../api/types";
import { Card } from "../../components/Card";
import { Icon } from "../../components/Icon";
import { StatusDot } from "../../components/StatusDot";
import { useWritesPaused } from "../../state/writeGate";
import { isOpenPromise, madeByWords, promiseSource, promiseView, sortPromises } from "./logic";

type Mark = "sent" | "not_needed";

interface MarkVars {
  key: string;
  mark: Mark;
}

export function PromisesCard({ data, canMark }: { data: OpenLead; canMark: boolean }) {
  const qc = useQueryClient();
  const paused = useWritesPaused();
  const leadId = data.lead.lead_id;
  const key = ["open_lead", leadId] as const;
  const [failed, setFailed] = useState<{ key: string; error: AppError } | null>(null);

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
  const open = rows.filter(isOpenPromise).length;
  const sub = rows.length ? (open ? `${open} open` : "None open") : undefined;

  return (
    <Card title="Promises" sub={sub} testId="lead-promises">
      {rows.length ? (
        <ul className="prom-list">
          {rows.map((p) => (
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
          ))}
        </ul>
      ) : (
        <p className="muted">No promise made on the calls yet</p>
      )}
    </Card>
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
  const cls = ["callout", "prom", v.open ? (v.tone === "bad" ? "co-bad" : "") : "co-ok"].filter(Boolean).join(" ");
  return (
    <li className={cls} data-testid="promise" data-key={p.promise_key}>
      <Icon name={v.open ? "flag" : "checkc"} size={16} />
      <div className="co-b">
        <p className="prom-h">
          <b>{madeByWords(p)}</b>
          <StatusDot label={v.label} tone={v.tone} />
        </p>
        <p>{p.what}</p>
        {p.quote ? <p className="prom-q">&ldquo;{p.quote}&rdquo;</p> : null}
        <p className="cmeta">
          {promiseSource(p)}. <span data-testid="promise-line">{v.line}</span>
        </p>
        {error ? (
          <p className="err sm" role="alert">
            Not saved. {error.message}
          </p>
        ) : null}
      </div>
      {v.open && canMark ? (
        <div className="acts prom-a">
          <button type="button" className="btn btn-p btn-sm" disabled={paused || busy} onClick={() => onMark("sent")}>
            <Icon name="check" size={16} />
            Mark as sent
          </button>
          <button type="button" className="btn btn-sm" disabled={paused || busy} onClick={() => onMark("not_needed")}>
            Not needed
          </button>
        </div>
      ) : null}
      {v.open && canMark && paused ? <p className="cmeta prom-p">Changes are paused while Persona Hub updates.</p> : null}
    </li>
  );
}
