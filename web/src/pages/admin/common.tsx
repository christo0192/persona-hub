/**
 * Parts shared by the Admin and Ops sections: every write is asked for inside the page (no
 * browser dialogs), then runs, then says what happened. Writes are disabled while Persona Hub
 * is updating (maintenance).
 */
import { useEffect, useRef, useState, type ReactNode } from "react";
import { useMutation, useQueryClient, type QueryKey } from "@tanstack/react-query";
import { toAppError, type AppError } from "../../api/errors";
import { Icon } from "../../components/Icon";
import { shortDayOf, timeIst } from "../../lib/format";
import { useWritesPaused } from "../../state/writeGate";

interface Asking<V> {
  vars: V;
  question: string;
  detail?: string;
  confirm: string;
  danger?: boolean;
  /** The confirm button stays off until exactly this text is typed (a number to read back). */
  expect?: string;
  expectLabel?: string;
}

export interface ConfirmedWrite<V> {
  ask: (vars: V, question: string, confirm: string, opts?: { detail?: string; danger?: boolean; expect?: string; expectLabel?: string }) => void;
  asking: Asking<V> | null;
  cancel: () => void;
  /** Forget the question and the last result (another write in the same section started). */
  reset: () => void;
  confirm: () => void;
  busy: boolean;
  paused: boolean;
  result: { ok: boolean; text: string } | null;
}

/**
 * A write that asks first. `success` words the result; the listed queries reload afterwards
 * (also after `invalid_state`, so the current state shows).
 */
export function useConfirmedWrite<V, R>(opts: {
  run: (vars: V) => Promise<R>;
  invalidate: QueryKey[];
  success: (result: R, vars: V) => string;
  onDone?: (result: R, vars: V) => void;
  /** Words a refusal (default: "Not saved." and the error's own message). */
  failure?: (error: AppError) => string;
}): ConfirmedWrite<V> {
  const qc = useQueryClient();
  const paused = useWritesPaused();
  const [asking, setAsking] = useState<Asking<V> | null>(null);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  const reload = () => opts.invalidate.forEach((k) => void qc.invalidateQueries({ queryKey: k }));
  const m = useMutation<R, AppError, V>({
    mutationFn: (v) => opts.run(v),
    onSuccess: (r, v) => {
      setAsking(null);
      setResult({ ok: true, text: opts.success(r, v) });
      opts.onDone?.(r, v);
      reload();
    },
    onError: (e) => {
      const err = toAppError(e);
      setAsking(null);
      setResult({ ok: false, text: opts.failure ? opts.failure(err) : `Not saved. ${err.message}` });
      if (err.kind === "invalid_state") reload();
    },
  });
  return {
    ask: (vars, question, confirm, o = {}) => {
      setResult(null);
      setAsking({ vars, question, confirm, detail: o.detail, danger: o.danger, expect: o.expect, expectLabel: o.expectLabel });
    },
    asking,
    cancel: () => setAsking(null),
    reset: () => {
      setAsking(null);
      setResult(null);
    },
    confirm: () => {
      if (asking) m.mutate(asking.vars);
    },
    busy: m.isPending,
    paused,
    result,
  };
}

/** The in-page question for a write, and the result line after it ran. */
export function WriteStatus<V>({ w, testId }: { w: ConfirmedWrite<V>; testId?: string }) {
  const btn = useRef<HTMLButtonElement>(null);
  const typed = useRef<HTMLInputElement>(null);
  const [text, setText] = useState("");
  const open = !!w.asking;
  const expect = w.asking?.expect;
  useEffect(() => {
    setText("");
    if (open) (expect != null ? typed.current : btn.current)?.focus();
  }, [open, expect]);
  if (w.asking) {
    const matches = expect == null || text.trim() === expect;
    return (
      <div className="confirm" role="group" aria-label="Confirm the change" data-testid={testId ?? "confirm"}>
        <div className="confirm-t">
          <p>
            <b>{w.asking.question}</b>
          </p>
          {w.asking.detail ? <p className="sm muted">{w.asking.detail}</p> : null}
          {w.paused ? <p className="sm err">Changes are paused while Persona Hub updates.</p> : null}
          {expect != null ? (
            <div className="fld mt8">
              <label htmlFor="confirm-typed" className="flabel">
                {w.asking.expectLabel ?? `Type ${expect} to confirm`}
              </label>
              <input
                id="confirm-typed"
                ref={typed}
                className="inp"
                type="text"
                inputMode="numeric"
                autoComplete="off"
                value={text}
                onChange={(e) => setText(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && matches && !w.busy && !w.paused) w.confirm();
                }}
              />
            </div>
          ) : null}
        </div>
        <div className="acts">
          <button
            ref={btn}
            type="button"
            className={w.asking.danger ? "btn btn-sm btn-bad" : "btn btn-p btn-sm"}
            onClick={w.confirm}
            disabled={w.busy || w.paused || !matches}
            aria-busy={w.busy}
          >
            {w.busy ? "Saving" : w.asking.confirm}
          </button>
          <button type="button" className="btn btn-sm" onClick={w.cancel} disabled={w.busy}>
            Cancel
          </button>
        </div>
      </div>
    );
  }
  if (w.result) {
    return (
      <p className={w.result.ok ? "wres ok" : "wres bad"} role={w.result.ok ? "status" : "alert"} data-testid="write-result">
        <Icon name={w.result.ok ? "checkc" : "alert"} size={16} />
        <span>{w.result.text}</span>
      </p>
    );
  }
  return null;
}

/** A note shown above write controls while writes are paused. */
export function PausedNote() {
  const paused = useWritesPaused();
  if (!paused) return null;
  return (
    <p className="wres bad" role="status">
      <Icon name="info" size={16} />
      <span>Changes are paused while Persona Hub updates. You can still read everything.</span>
    </p>
  );
}

/** A labelled form field. */
export function Field({ id, label, hint, children }: { id: string; label: string; hint?: string; children: ReactNode }) {
  return (
    <div className="fld">
      <label htmlFor={id} className="flabel">
        {label}
      </label>
      {children}
      {hint ? <p className="sm muted mt4">{hint}</p> : null}
    </div>
  );
}

/** "Not known" in the muted colour. */
export const unknown = <span className="muted">Not known</span>;

/** "2 Dec, 14:05" in IST. */
export function when(ts: string | null | undefined): string {
  return ts ? `${shortDayOf(ts)}, ${timeIst(ts)}` : "";
}

/** The paused note and a write's question or result at the top of a flush card; nothing when idle. */
export function StatusArea<V>({ w }: { w: ConfirmedWrite<V> }) {
  if (!w.paused && !w.asking && !w.result) return null;
  return (
    <div className="card-b">
      <PausedNote />
      <WriteStatus w={w} />
    </div>
  );
}
