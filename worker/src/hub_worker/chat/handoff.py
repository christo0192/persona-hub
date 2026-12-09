"""The analysis hands the masked text of its calls to the chat's transcript store.

The job runner masks every new transcript once for the analysis. After a batch is settled it calls
`TxHandoff` with the masked text of each call that passed the masking gate. The hand-off asks the
database which of those calls it wants (`worker.chat_tx_handoff_want`: the flag's `handoff` is on,
the call is recent or its lead already has stored calls, and it is not stored yet under this
masking version); only those are compacted (`StoredCall.from_masked`) and stored
(`worker.chat_tx_handoff_put`, which takes the lead from the call itself). No BigQuery read, no
second masking. Cost per batch: one round trip when nothing is wanted, two when something is.

It must never change a job's outcome, its lease or the queue: it runs after the settle, and the
job runner catches anything it raises. On a database without the transcript functions it switches
itself off until the next start (one log line). Log lines carry counts only.
"""

from __future__ import annotations

import threading
from typing import Any

from psycopg import errors as pg_errors

from hub_worker.analysis.types import PipelineResult
from hub_worker.chat.transcripts import MASK_VERSION, MaskingRefused, StoredCall
from hub_worker.chat.tx_store import PUT_MAX_CALLS, TxStore
from hub_worker.logs import get_logger

log = get_logger(__name__)


class TxHandoff:
    def __init__(self, store: TxStore, *, require_ner: bool, passage_chars: int) -> None:
        self._store = store
        self._require_ner = require_ner
        self._passage_chars = passage_chars
        self._off = threading.Event()  # the database has no transcript functions

    @property
    def off(self) -> bool:
        return self._off.is_set()

    def __call__(self, conn: Any, result: PipelineResult) -> None:
        if self._off.is_set() or not result.masked:
            return
        tids = {o.call_id: o.transcript_id for o in result.outcomes}
        offered = [cid for cid in result.masked if cid in tids][:PUT_MAX_CALLS]
        if not offered:
            return
        keys = [{"call_id": cid, "transcript_id": tids[cid], "masker": MASK_VERSION} for cid in offered]
        try:
            wanted = set(self._store.handoff_want(conn, keys))
            calls: list[StoredCall] = []
            refused = 0
            for cid in offered:
                if cid not in wanted:
                    continue
                try:
                    call = StoredCall.from_masked(
                        result.masked[cid],
                        call_id=cid,
                        transcript_id=tids[cid],
                        require_ner=self._require_ner,
                        passage_chars=self._passage_chars,
                    )
                    calls.append(call)
                except MaskingRefused:
                    refused += 1
            got = self._store.handoff_put(conn, calls) if calls else {}
        except (pg_errors.UndefinedFunction, pg_errors.InsufficientPrivilege):
            self._off.set()
            log.info("chat hand-off: the transcript store's functions are not installed; off until restart")
            return
        stored = int(got.get("stored") or 0) if isinstance(got, dict) else 0
        if not stored and not refused:
            return  # nothing wanted or kept: no line for every batch
        log.info("chat hand-off: %d offered, %d wanted, %d stored, %d left out by the masking checks",
                 len(offered), len(wanted), stored, refused)  # fmt: skip
