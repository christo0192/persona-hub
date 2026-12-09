/**
 * The pieces of a chat thread: the person's question, Luna's answer (text, notice, next steps,
 * the "what worked" block, citations, Copy), a turn that got no answer, and the thinking block.
 * Answers are plain text: paragraphs and "- " bullets, never HTML and never Markdown links.
 */
import { useEffect, useId, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { chatWhen, citationLabel, transcriptUseWords } from "../../../api/chat";
import type { ChatAnswer, ChatCitation, ChatProgressDetail, ChatTurn } from "../../../api/types";
import { Icon } from "../../../components/Icon";
import { Luna, type LunaStep } from "./Luna";
import { basisWords, caveatWords, citationHref, copyText, elapsedWords, stepsSoFar, textBlocks, WITHHELD } from "./logic";

export function useNow(active: boolean, everyMs = 1000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!active) return;
    setNow(Date.now());
    const t = window.setInterval(() => setNow(Date.now()), everyMs);
    return () => window.clearInterval(t);
  }, [active, everyMs]);
  return now;
}

/** Copy inside the click handler; falls back to a hidden text area where the clipboard API is missing or refused. */
export async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the text area
  }
  const back = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.setAttribute("readonly", "");
  ta.className = "vh";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try {
    ok = typeof document.execCommand === "function" && document.execCommand("copy");
  } catch {
    ok = false;
  }
  ta.remove();
  back?.focus();
  return ok;
}

export function PlainText({ text, className }: { text: string; className?: string }) {
  const blocks = textBlocks(text);
  return (
    <div className={className ? `lc-text ${className}` : "lc-text"}>
      {blocks.map((b, i) =>
        b.kind === "p" ? (
          <p key={i}>{b.text}</p>
        ) : (
          <ul key={i} className="lc-ul">
            {b.items.map((it, j) => (
              <li key={j}>{it}</li>
            ))}
          </ul>
        ),
      )}
    </div>
  );
}

export function Question({ turn }: { turn: ChatTurn }) {
  const withheld = turn.question === WITHHELD;
  return (
    <div className="lc-q" data-testid="chat-question">
      <p className={withheld ? "lc-qb muted" : "lc-qb"}>{withheld ? "Your question was not kept." : turn.question}</p>
      <span className="lc-qm">You, {chatWhen(turn.asked_at)}</span>
    </div>
  );
}

function Citations({ citations }: { citations: ChatCitation[] }) {
  const [open, setOpen] = useState<number | null>(null);
  const id = useId();
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (open != null && typeof box.current?.scrollIntoView === "function") box.current.scrollIntoView({ block: "nearest" });
  }, [open]);
  if (!citations.length) return null;
  const shown = open != null ? citations[open] : undefined;
  const label = shown ? citationLabel(shown) : null;
  const href = shown && label ? citationHref(shown.call_id, label.href) : null;
  return (
    <div className="lc-cites">
      <div className="lc-chips">
        <span className="lc-used">Used</span>
        {citations.map((c, i) => (
          <button
            key={`${c.ref}-${i}`}
            type="button"
            className="lc-chip"
            aria-expanded={open === i}
            aria-controls={`${id}-cite`}
            onClick={() => setOpen(open === i ? null : i)}
          >
            {citationLabel(c).text}
          </button>
        ))}
      </div>
      {shown && label ? (
        <div className="lc-cite" id={`${id}-cite`} data-testid="chat-citation" ref={box}>
          <b>{label.text}</b>
          {shown.why ? <p>Used for: {shown.why}</p> : null}
          {href ? (
            <Link className="lk lk-i" to={href}>
              <span>Open this call</span>
              <Icon name="arrowR" size={16} />
            </Link>
          ) : null}
        </div>
      ) : (
        <div id={`${id}-cite`} hidden />
      )}
    </div>
  );
}

function WhatWorked({ answer }: { answer: ChatAnswer }) {
  const w = answer.what_worked;
  if (!w || !w.text?.trim()) return null;
  const basis = basisWords(w.basis);
  return (
    <section className="lc-ww" aria-label="What worked for similar enrolled leads" data-testid="chat-what-worked">
      <h4>What worked for similar enrolled leads</h4>
      {basis ? <p className="lc-basis">{basis}</p> : null}
      <PlainText text={w.text} />
      <p className="lc-fine">About other enrolled leads in aggregate, not a promise about this lead.</p>
    </section>
  );
}

export function Answer({ turn, answer }: { turn: ChatTurn; answer: ChatAnswer }) {
  const [copied, setCopied] = useState<"yes" | "no" | null>(null);
  const timer = useRef(0);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const steps = (answer.next_steps ?? []).filter((s) => s && s.trim()).slice(0, 3);
  const caveat = caveatWords(answer);
  const tx = transcriptUseWords(answer.transcripts);
  const written = answer.written_at ?? turn.finished_at;

  const onCopy = () => {
    void copyToClipboard(copyText(answer)).then((ok) => {
      setCopied(ok ? "yes" : "no");
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(null), 2500);
    });
  };

  return (
    <div className="lc-a" data-testid="chat-answer">
      <p className="lc-who">
        <Luna state="idle" size={20} className="lu-quiet" />
        <span>Luna</span>
      </p>
      <PlainText text={answer.text} />
      {answer.not_in_record ? (
        <p className="lc-nir" data-testid="chat-not-in-record">
          <Icon name="info" size={16} />
          <span>This is not in this lead's record.</span>
        </p>
      ) : null}
      {steps.length ? (
        <div className="lc-next">
          <h4>Next steps</h4>
          <ul className="lc-ul">
            {steps.map((s, i) => (
              <li key={i}>{s}</li>
            ))}
          </ul>
        </div>
      ) : null}
      <WhatWorked answer={answer} />
      <Citations citations={answer.citations ?? []} />
      <div className="lc-af">
        <button type="button" className="btn btn-sm btn-ghost lc-copy" onClick={onCopy}>
          <Icon name={copied === "yes" ? "check" : "clip"} size={16} />
          <span>{copied === "yes" ? "Copied" : copied === "no" ? "Copy did not work" : "Copy"}</span>
        </button>
        <span className="vh" aria-live="polite">
          {copied === "yes" ? "Answer copied" : ""}
        </span>
      </div>
      {tx ? (
        <p className="lc-fine" data-testid="chat-transcripts">
          {tx.line}
          {tx.missing ? ` ${tx.missing}` : ""}
        </p>
      ) : null}
      <p className="lc-fine">
        AI answer{written ? `, written ${chatWhen(written)}` : ""}. Check it against the calls.
        {caveat ? ` ${caveat}` : ""}
      </p>
    </div>
  );
}

export function NoAnswer({ words, onAgain, againDisabled }: { words: string; onAgain?: () => void; againDisabled?: boolean }) {
  return (
    <div className="lc-fail" data-testid="chat-failed">
      <Luna state="error" size={24} className="lc-fail-l" />
      <div className="lc-fail-b">
        <p>No answer this time: {words}</p>
        {onAgain ? (
          <button type="button" className="btn btn-sm" onClick={onAgain} disabled={againDisabled}>
            <Icon name="refresh" size={16} />
            <span>Ask again</span>
          </button>
        ) : null}
      </div>
    </div>
  );
}

export function Thinking({
  askedAt,
  step,
  detail,
  position,
  tooSlow,
  stopped,
  onCheckAgain,
  checking,
}: {
  askedAt: string;
  step: LunaStep;
  detail: ChatProgressDetail;
  position: number | null;
  tooSlow: boolean;
  /** words when polling stopped for good (scope lost, not authorised) */
  stopped: string | null;
  onCheckAgain: () => void;
  checking: boolean;
}) {
  const now = useNow(!stopped);
  const at = Date.parse(askedAt);
  const elapsed = Number.isNaN(at) ? 0 : now - at;
  const steps = stepsSoFar(step, detail, position);
  return (
    <div className="lc-think" data-testid="chat-thinking">
      <div className="lc-th">
        <Luna state={stopped ? "error" : "thinking"} step={step} size={72} />
        <div className="lc-tt">
          <p className="lc-tt-h">
            <b>Working on it</b>
            <span className="mono lc-timer" aria-hidden="true">
              {elapsedWords(elapsed)}
            </span>
          </p>
          <p className="lc-tt-s">Usually 20 to 60 seconds. You can keep working on the page.</p>
        </div>
      </div>
      <ol className="lc-steps">
        {steps.map((s) => (
          <li key={s.step} className={s.current ? "cur" : "done"} data-step={s.step}>
            <span className="lc-sd" aria-hidden="true">
              {s.current ? null : <Icon name="check" size={12} strokeWidth={2} />}
            </span>
            <span>{s.words}</span>
          </li>
        ))}
      </ol>
      {stopped ? (
        <p className="lc-slow" role="status">
          {stopped}
        </p>
      ) : tooSlow ? (
        <div className="lc-slow">
          <p>This is taking longer than usual.</p>
          <button type="button" className="btn btn-sm" onClick={onCheckAgain} disabled={checking} aria-busy={checking}>
            <Icon name="refresh" size={16} />
            <span>Check again</span>
          </button>
        </div>
      ) : null}
    </div>
  );
}
