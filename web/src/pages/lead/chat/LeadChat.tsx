/**
 * Ask Luna on the lead page: a floating launcher bottom right that opens a chat popover (a
 * full-screen sheet on phones) where the signed-in person asks about this one lead. Their stored
 * turns come back when they return. Nothing renders while the first chat_open loads, when it is
 * refused, or when chat is off for the person (status reason "role" or "off").
 *
 * On desktop the popover is a non-modal dialog; on phones it is a full-screen sheet and a modal
 * dialog (the page behind it is inert). Escape and the close button close it and return focus to
 * the launcher once it is rendered again; opening it puts focus in the composer. Mounted through
 * a portal on <body> so no page animation moves the fixed launcher. Everything is tied to the
 * lead on screen (see useLeadChat); LeadPage also mounts it with key={lead id}.
 */
import { useEffect, useId, useLayoutEffect, useRef, useState, type KeyboardEvent } from "react";
import { createPortal } from "react-dom";
import { Link } from "react-router-dom";
import { failWords, isFinal, QUESTION_MAX } from "../../../api/chat";
import type { ChatTurn, OpenLead } from "../../../api/types";
import { Icon } from "../../../components/Icon";
import { ErrorBlock } from "../../../components/States";
import { fmt } from "../../../lib/format";
import { Luna } from "./Luna";
import { PHONE, useMedia } from "./media";
import { isAsleepReason, lunaStateFor, suggestedQuestions, WITHHELD } from "./logic";
import { Answer, NoAnswer, Question, Thinking } from "./Turns";
import { useLeadChat, type LeadChatModel } from "./useLeadChat";
import "./chat.css";

export function LeadChat({ data }: { data: OpenLead }) {
  const leadId = data.lead.lead_id;
  // open for one lead only: moving to another lead closes the popover
  const [openFor, setOpenFor] = useState<string | null>(null);
  const isOpen = openFor === leadId;
  const chat = useLeadChat(leadId, isOpen);
  const launcher = useRef<HTMLButtonElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const refocus = useRef(false);
  const popId = useId();
  // full screen on phones: then a modal dialog, with the page behind it inert
  const sheet = useMedia(PHONE);
  const modal = isOpen && sheet && !chat.hidden;

  // back to the launcher once it is rendered again (on phones it is hidden under the sheet)
  useEffect(() => {
    if (isOpen || !refocus.current) return;
    refocus.current = false;
    launcher.current?.focus();
  }, [isOpen]);

  useEffect(() => {
    if (!modal) return;
    const mine = root.current;
    const made: Element[] = [];
    for (const el of Array.from(document.body.children)) {
      if (el === mine || el.hasAttribute("inert")) continue;
      el.setAttribute("inert", "");
      made.push(el);
    }
    return () => {
      for (const el of made) el.removeAttribute("inert");
    };
  }, [modal]);

  if (chat.hidden) return null;

  const close = () => {
    refocus.current = true;
    setOpenFor(null);
  };
  const launcherState = lunaStateFor({ status: chat.status, thinking: chat.thinking, arrived: chat.arrived, typing: false });
  const name = [
    isOpen ? "Close Ask Luna" : "Ask Luna about this lead",
    !isOpen && chat.unread ? "new answer" : null,
    !isOpen && chat.thinking ? "working on your question" : null,
  ]
    .filter(Boolean)
    .join(", ");

  return (
    <>
      <div className="lc-space" aria-hidden="true" />
      {createPortal(
        <div className="lc-root" data-testid="lead-chat" ref={root}>
          <p className="vh" role="status" aria-live="polite" data-testid="chat-live">
            {chat.announce}
          </p>
          {isOpen ? <Panel key={leadId} id={popId} chat={chat} lead={data} modal={modal} onClose={close} /> : null}
          <button
            ref={launcher}
            type="button"
            className={isOpen ? "lc-launch on" : "lc-launch"}
            aria-expanded={isOpen}
            aria-controls={isOpen ? popId : undefined}
            aria-label={name}
            data-testid="chat-launcher"
            onClick={() => (isOpen ? close() : setOpenFor(leadId))}
          >
            {isOpen ? (
              <Icon name="x" size={22} />
            ) : (
              <Luna state={launcherState} step={chat.thinking ?? "reading"} size={50} track />
            )}
            {chat.unread && !isOpen ? <span className="lc-dot" data-testid="chat-unread" aria-hidden="true" /> : null}
          </button>
        </div>,
        document.body,
      )}
    </>
  );
}

function Panel({
  id,
  chat,
  lead,
  modal,
  onClose,
}: {
  id: string;
  chat: LeadChatModel;
  lead: OpenLead;
  modal: boolean;
  onClose: () => void;
}) {
  const leadId = lead.lead.lead_id;
  const titleId = useId();
  const dialog = useRef<HTMLDivElement>(null);
  const body = useRef<HTMLDivElement>(null);
  const input = useRef<HTMLTextAreaElement>(null);
  const clearBtn = useRef<HTMLButtonElement>(null);
  const keepBtn = useRef<HTMLButtonElement>(null);
  const [draft, setDraft] = useState("");
  const [focused, setFocused] = useState(false);
  const [confirm, setConfirm] = useState(false);

  const disabled = !!chat.block || chat.busy;
  const status = chat.status;
  const headerState = lunaStateFor({
    status,
    thinking: chat.thinking,
    arrived: chat.arrived,
    typing: focused && draft.trim().length > 0,
  });

  // focus the composer on open (or the dialog when the composer cannot be used)
  useEffect(() => {
    if (input.current && !input.current.disabled) input.current.focus();
    else dialog.current?.focus();
  }, []);

  useEffect(() => {
    if (confirm) keepBtn.current?.focus();
  }, [confirm]);

  // keep the newest in view; keep the place when earlier turns are added above
  const last = chat.thread[chat.thread.length - 1];
  const first = chat.thread[0]?.request_id ?? 0;
  const bottomKey = `${last?.request_id ?? 0}:${last?.state ?? ""}:${chat.thinking ?? ""}:${chat.local?.key ?? 0}:${chat.sending ? 1 : 0}`;
  const keep = useRef<{ first: number; height: number; top: number } | null>(null);
  useLayoutEffect(() => {
    const el = body.current;
    if (!el) return;
    const k = keep.current;
    if (k && first !== k.first) {
      el.scrollTop = el.scrollHeight - k.height + k.top;
      keep.current = null;
      return;
    }
    el.scrollTop = el.scrollHeight;
  }, [bottomKey, first]);

  const onShowEarlier = () => {
    const el = body.current;
    if (el) keep.current = { first, height: el.scrollHeight, top: el.scrollTop };
    chat.showEarlier();
  };

  const send = (text: string) => {
    if (chat.send(text)) {
      setDraft("");
      input.current?.focus();
    }
  };

  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      send(draft);
    }
  };

  const onDialogKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      onClose();
    }
  };

  const empty = !chat.thread.length && !chat.sending && !chat.local && !!chat.data;
  const left = status ? Math.max(0, status.user_left_today) : null;
  const near = draft.length >= QUESTION_MAX - 100;

  return (
    <div
      ref={dialog}
      id={id}
      className="lc-pop"
      role="dialog"
      aria-modal={modal ? "true" : "false"}
      aria-labelledby={titleId}
      tabIndex={-1}
      onKeyDown={onDialogKey}
      data-testid="chat-panel"
    >
      <header className="lc-hd">
        <Luna state={headerState} step={chat.thinking ?? "reading"} size={24} className="lc-hd-l" />
        <div className="lc-hd-t">
          <h2 id={titleId}>Ask Luna</h2>
          <p>About Lead {leadId} only</p>
        </div>
        {chat.canClear && !confirm ? (
          <button
            ref={clearBtn}
            type="button"
            className="btn btn-sm btn-ghost lc-clear"
            onClick={() => {
              chat.resetClear();
              setConfirm(true);
            }}
            disabled={chat.writesPaused}
            aria-label="Clear conversation"
          >
            Clear
          </button>
        ) : null}
        <button type="button" className="lc-x" onClick={onClose} aria-label="Close">
          <Icon name="x" size={18} />
        </button>
      </header>

      <div className="lc-body" ref={body} data-testid="chat-body">
        {!chat.data && chat.open.isError ? (
          <ErrorBlock error={chat.open.error} onRetry={() => void chat.open.refetch()} title="Chat did not load" />
        ) : null}

        {chat.moreEarlier && chat.thread.length ? (
          <div className="lc-earlier">
            <button type="button" className="btn btn-sm" onClick={onShowEarlier} disabled={chat.loadingEarlier} aria-busy={chat.loadingEarlier}>
              {chat.loadingEarlier ? "Loading" : "Show earlier"}
            </button>
          </div>
        ) : null}
        {chat.earlierError ? <p className="lc-fine lc-center">Earlier questions did not load. Try again in a moment.</p> : null}

        {empty ? (
          <div className="lc-empty" data-testid="chat-empty">
            <p>Luna only knows this lead. Answers use only this lead's calls and record.</p>
            <p className="lc-fine">Do not type names, phone numbers or emails.</p>
            <ul className="lc-sugg" aria-label="Suggested questions">
              {suggestedQuestions(lead).map((q) => (
                <li key={q}>
                  <button type="button" className="lc-sq" onClick={() => send(q)} disabled={disabled}>
                    {q}
                  </button>
                </li>
              ))}
            </ul>
          </div>
        ) : null}

        {chat.thread.length || chat.sending || chat.local ? (
          <ol className="lc-thread" aria-label="Conversation">
            {chat.thread.map((t) => (
              <li key={t.request_id} data-testid="chat-turn" data-state={t.state}>
                <Question turn={t} />
                <TurnReply turn={t} chat={chat} disabled={disabled} onAgain={send} />
              </li>
            ))}
            {chat.sending ? (
              <li data-testid="chat-turn" data-state="sending">
                <Question turn={{ request_id: 0, question: chat.sending.question, asked_at: chat.sending.askedAt } as ChatTurn} />
                <p className="lc-fine">Sending your question</p>
              </li>
            ) : null}
            {chat.local ? (
              <li key={`local-${chat.local.key}`} data-testid="chat-turn" data-state="refused">
                <Question turn={{ request_id: 0, question: chat.local.question, asked_at: chat.local.askedAt } as ChatTurn} />
                <NoAnswer words={chat.local.words} onAgain={() => send(chat.local?.question ?? "")} againDisabled={disabled} />
              </li>
            ) : null}
          </ol>
        ) : null}
      </div>

      {confirm ? (
        <div className="lc-confirm" role="group" aria-labelledby={`${titleId}-cf`} data-testid="chat-confirm">
          <p id={`${titleId}-cf`}>
            <b>Delete this conversation?</b> Your questions and Luna's answers for this lead are removed from the database. This cannot be undone.
          </p>
          {chat.clearError ? <p className="lc-err">{chat.clearError.message}</p> : null}
          <div className="acts">
            <button
              type="button"
              className="btn btn-sm lc-del"
              disabled={chat.clearing}
              aria-busy={chat.clearing}
              onClick={() =>
                chat.clear(() => {
                  setConfirm(false);
                  window.setTimeout(() => input.current?.focus(), 0);
                })
              }
            >
              {chat.clearing ? "Deleting" : "Delete"}
            </button>
            <button
              ref={keepBtn}
              type="button"
              className="btn btn-sm"
              onClick={() => {
                setConfirm(false);
                window.setTimeout(() => (clearBtn.current ?? input.current)?.focus(), 0);
              }}
            >
              Keep
            </button>
          </div>
        </div>
      ) : (
        <div className="lc-foot">
          {chat.block ? (
            <div className={isAsleepReason(status?.reason) ? "lc-off asleep" : "lc-off"} data-testid="chat-unavailable">
              <Icon name="info" size={16} />
              <p>
                {chat.block}
                {status?.reason === "one_at_a_time" && status.pending_lead_id && status.pending_lead_id !== leadId ? (
                  <>
                    {" "}
                    <Link className="lk" to={`/leads/${encodeURIComponent(status.pending_lead_id)}`}>
                      Go to Lead {status.pending_lead_id}
                    </Link>
                  </>
                ) : null}
              </p>
            </div>
          ) : null}
          <div className={disabled ? "lc-comp off" : "lc-comp"}>
            <textarea
              ref={input}
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={onKey}
              onFocus={() => setFocused(true)}
              onBlur={() => setFocused(false)}
              maxLength={QUESTION_MAX}
              rows={2}
              placeholder={`Ask about Lead ${leadId}`}
              aria-label={`Your question about Lead ${leadId}`}
              aria-describedby={`${titleId}-q`}
              disabled={!!chat.block}
              data-testid="chat-input"
            />
            <div className="lc-cb">
              <p id={`${titleId}-q`} className="lc-quiet">
                Knows this lead only.
                {left != null && status ? ` ${fmt(left)} of ${fmt(status.user_day_max)} questions left today.` : ""}
                {near ? <span className="lc-count"> {fmt(draft.length)} of {fmt(QUESTION_MAX)} characters</span> : null}
              </p>
              <button
                type="button"
                className="lc-send"
                onClick={() => send(draft)}
                disabled={disabled || draft.trim().length < 2}
                aria-label="Send question"
              >
                <Icon name="up" size={18} />
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function TurnReply({
  turn,
  chat,
  disabled,
  onAgain,
}: {
  turn: ChatTurn;
  chat: LeadChatModel;
  disabled: boolean;
  onAgain: (q: string) => void;
}) {
  if (turn.state === "done" && turn.answer) return <Answer turn={turn} answer={turn.answer} />;
  if (isFinal(turn.state)) {
    const again = turn.question && turn.question !== WITHHELD ? () => onAgain(turn.question) : undefined;
    return <NoAnswer words={failWords(turn.fail_reason, chat.status ?? undefined)} onAgain={again} againDisabled={disabled} />;
  }
  const followed = chat.followed?.requestId === turn.request_id;
  return (
    <Thinking
      // the timer runs on this browser's clock from the ask it saw (a resumed turn: the server's time)
      askedAt={followed && chat.followed ? chat.followed.askedAt : turn.asked_at}
      step={turn.progress && turn.progress !== "finished" ? turn.progress : "queued"}
      detail={followed ? chat.detail : turn.progress_detail}
      position={followed ? chat.position : null}
      tooSlow={followed && chat.tooSlow}
      stopped={followed ? chat.stopped : null}
      onCheckAgain={chat.checkAgain}
      checking={chat.checking}
    />
  );
}
