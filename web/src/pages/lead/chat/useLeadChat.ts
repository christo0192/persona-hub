/**
 * The state of one lead's chat panel, on top of the data layer (api/chat.ts): the thread with its
 * earlier pages, the question being followed (from an ask or from chat_open.pending), the words
 * for a refused or failed ask, the arrival of an answer (for Luna and the unread dot), and what
 * the live region says. The panel and the launcher only render what this returns.
 *
 * Everything here belongs to ONE lead. When `leadId` changes (the lead page can be reused for
 * another lead whose data is cached), all of it is reset at once, the followed question is only
 * ever polled and shown for the lead it was asked about, and an ask or a clear that comes back
 * after the move is dropped. LeadPage also mounts the panel with key={lead id}.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  failWords,
  isFinal,
  newClientKey,
  refusedAskWords,
  useChatAsk,
  useChatClear,
  useChatOpen,
  useChatPoll,
} from "../../../api/chat";
import { toAppError, type AppError } from "../../../api/errors";
import type { ChatPollResult, ChatProgressDetail, ChatTurn } from "../../../api/types";
import { useWritesPaused } from "../../../state/writeGate";
import type { LunaStep } from "./Luna";
import { askErrorWords, composerBlock, mergeDetail, mergeThread, stepOf, stepWords } from "./logic";

export interface Followed {
  /** the lead the question is about: a followed turn is never polled or shown under another lead */
  leadId: string;
  requestId: number;
  askedAt: string;
  position: number | null;
  initial: ChatTurn;
}

export interface LocalFailure {
  key: number;
  question: string;
  askedAt: string;
  words: string;
}

/** Errors on the first chat_open that mean "render nothing". */
const HIDING_ERRORS = new Set(["not_authorised", "session_expired", "not_found", "invalid_input"]);

function queuedTurn(requestId: number, question: string, askedAt: string, state: ChatTurn["state"]): ChatTurn {
  return {
    request_id: requestId,
    asked_at: askedAt,
    question,
    state,
    progress: "queued",
    progress_at: askedAt,
    progress_detail: {},
    answer: null,
    fail_reason: null,
    finished_at: null,
    waited_s: 0,
  };
}

export function useLeadChat(leadId: string, isOpen: boolean) {
  const open = useChatOpen(leadId);
  const writesPaused = useWritesPaused();
  const data = open.data ?? null;
  const status = data?.status ?? null;
  const leadNow = useRef(leadId);
  leadNow.current = leadId;

  const hidden =
    open.hidden || (!data && (open.isPending || (open.isError && HIDING_ERRORS.has((open.error as AppError).kind))));

  // ---- per-lead state (reset together when the lead changes, below) ----
  const [forLead, setForLead] = useState(leadId);
  const [stored, setFollowed] = useState<Followed | null>(null);
  const [detail, setDetail] = useState<{ id: number; d: ChatProgressDetail }>({ id: 0, d: {} });
  const [arrived, setArrived] = useState<"done" | "error" | null>(null);
  const [unread, setUnread] = useState(false);
  const [announce, setAnnounce] = useState("");
  const [sending, setSending] = useState<{ question: string; askedAt: string } | null>(null);
  const [local, setLocal] = useState<LocalFailure | null>(null);
  const [clearedUpTo, setClearedUpTo] = useState(0);
  const seen = useRef(new Set<number>());
  const localKey = useRef(0);
  if (forLead !== leadId) {
    // React re-renders at once with these values; nothing of the earlier lead is committed
    setForLead(leadId);
    setFollowed(null);
    setDetail({ id: 0, d: {} });
    setArrived(null);
    setUnread(false);
    setAnnounce("");
    setSending(null);
    setLocal(null);
    setClearedUpTo(0);
    seen.current = new Set();
  }
  const fresh = forLead === leadId;

  // earlier pages ("Show earlier") come from the data layer: open.allTurns, hasEarlier, loadEarlier()

  // ---- the question being followed: only this lead's, even before the reset has landed ----
  const followed = stored && stored.leadId === leadId ? stored : null;
  const pending = data?.pending ?? null;
  useEffect(() => {
    if (!pending || isFinal(pending.state)) return;
    setFollowed((f) =>
      f && f.leadId === leadId && f.requestId >= pending.request_id
        ? f
        : { leadId, requestId: pending.request_id, askedAt: pending.asked_at, position: null, initial: pending },
    );
  }, [pending, leadId]);

  const poll = useChatPoll({
    leadId,
    requestId: followed?.requestId ?? null,
    askedAt: followed?.askedAt ?? null,
    initial: followed?.initial ?? null,
  });
  const live: ChatTurn | null = followed ? (poll.turn ?? followed.initial) : null;
  const liveState = live?.state ?? null;
  const position = (poll.turn as ChatPollResult | null)?.position ?? followed?.position ?? null;
  const stopWhy = poll.plan.action === "stop" ? poll.plan.why : null;
  const stopped =
    live && !isFinal(liveState) && stopWhy === "not_found"
      ? "You can no longer open this lead."
      : live && !isFinal(liveState) && stopWhy === "not_authorised"
        ? "Chat is not available to you."
        : null;
  const thinking: LunaStep | null = live && !isFinal(liveState) && !stopped ? stepOf(live.progress) : null;

  // the progress detail seen so far (the worker may send less at a later step)
  const liveDetail = live?.progress_detail;
  const liveId = live?.request_id ?? 0;
  useEffect(() => {
    if (!liveId) return;
    setDetail((cur) => ({ id: liveId, d: mergeDetail(cur.id === liveId ? cur.d : {}, liveDetail) }));
  }, [liveId, liveDetail]);
  const knownDetail = detail.id === liveId ? detail.d : (liveDetail ?? {});

  // the followed turn is done with once the thread holds its final copy
  const serverTurns = data?.turns;
  useEffect(() => {
    if (!followed || !serverTurns) return;
    const t = serverTurns.find((x) => x.request_id === followed.requestId);
    if (t && isFinal(t.state)) setFollowed(null);
  }, [serverTurns, followed]);

  // ---- arrival: Luna's look, the unread dot, the live region ----
  const openRef = useRef(isOpen);
  openRef.current = isOpen;
  useEffect(() => {
    if (!live || !isFinal(live.state) || seen.current.has(live.request_id)) return;
    seen.current.add(live.request_id);
    const ok = live.state === "done" && !!live.answer;
    setArrived(ok ? "done" : "error");
    if (!openRef.current) setUnread(true);
    setAnnounce(ok ? "Luna answered your question." : `No answer this time: ${failWords(live.fail_reason, status ?? undefined)}`);
  }, [live, status]);
  useEffect(() => {
    if (isOpen) setUnread(false);
  }, [isOpen]);
  useEffect(() => {
    if (!arrived || unread) return;
    const t = window.setTimeout(() => setArrived(null), 4000);
    return () => window.clearTimeout(t);
  }, [arrived, unread]);
  const stepLine = thinking ? stepWords(thinking, knownDetail, position) : null;
  useEffect(() => {
    if (stepLine) setAnnounce(stepLine);
  }, [stepLine]);

  // ---- asking ----
  const askM = useChatAsk(leadId);
  const ownHold = status?.reason === "one_at_a_time" && status.pending_lead_id === leadId;
  const block = composerBlock(status, leadId, writesPaused);
  const busy = !!sending || !!thinking || (ownHold && !stopped);

  const send = useCallback(
    (text: string) => {
      const question = text.trim();
      if (question.length < 2 || busy || block) return false;
      const askedAt = new Date().toISOString();
      const askedFor = leadId;
      // an ask that comes back after the person moved to another lead is dropped
      const same = () => leadNow.current === askedFor;
      setLocal(null);
      setArrived(null);
      setSending({ question, askedAt });
      const fail = (words: string) => {
        localKey.current += 1;
        setLocal({ key: localKey.current, question, askedAt, words });
      };
      askM.mutate(
        { question, clientKey: newClientKey() },
        {
          onSuccess: (r) => {
            if (!same()) return;
            if (r.request_id == null || r.state === "refused") {
              fail(refusedAskWords({ state: "refused", status: r.status }, leadId) ?? failWords(null, r.status, leadId));
              return;
            }
            setFollowed({
              leadId: askedFor,
              requestId: r.request_id,
              askedAt,
              position: r.position,
              initial: queuedTurn(r.request_id, question, askedAt, r.state),
            });
          },
          onError: (e) => {
            if (same()) fail(askErrorWords(toAppError(e)));
          },
          onSettled: () => {
            if (same()) setSending(null);
          },
        },
      );
      return true;
    },
    [askM, block, busy, leadId],
  );

  // ---- clearing ----
  const clearM = useChatClear(leadId);
  const thread = useMemo(() => {
    const all = mergeThread(open.allTurns, [], live);
    return clearedUpTo ? all.filter((t) => !(t.request_id <= clearedUpTo && isFinal(t.state))) : all;
  }, [open.allTurns, live, clearedUpTo]);
  const canClear = thread.some((t) => isFinal(t.state)) || !!local;
  const clear = useCallback(
    (onDone: () => void) => {
      const clearedFor = leadId;
      clearM.mutate(undefined, {
        onSuccess: () => {
          if (leadNow.current !== clearedFor) return;
          let max = 0;
          for (const t of thread) if (isFinal(t.state)) max = Math.max(max, t.request_id);
          setClearedUpTo(max);
          setLocal(null);
          setFollowed((f) => (f && live && isFinal(live.state) ? null : f));
          onDone();
        },
      });
    },
    [clearM, thread, live, leadId],
  );

  return {
    hidden,
    open,
    data,
    status,
    writesPaused,
    thread: fresh ? thread : [],
    moreEarlier: open.hasEarlier,
    showEarlier: open.loadEarlier,
    loadingEarlier: open.loadingEarlier,
    earlierError: open.earlierError,
    followed,
    live,
    position,
    detail: knownDetail,
    thinking,
    stopped,
    tooSlow: poll.tooSlow,
    checkAgain: poll.checkAgain,
    checking: poll.isFetching,
    arrived: fresh ? arrived : null,
    unread: fresh && unread,
    announce: fresh ? announce : "",
    sending: fresh ? sending : null,
    local: fresh ? local : null,
    block,
    busy,
    send,
    clear,
    clearing: clearM.isPending,
    clearError: clearM.error,
    resetClear: clearM.reset,
    canClear,
  };
}

export type LeadChatModel = ReturnType<typeof useLeadChat>;
