"""One lead read call by call through the production pipeline, with nothing written anywhere.

For each call, in start order (or in groups of up to 3 calls for the batch run), this calls
`analysis.pipeline.analyse_batch` with the lead's state as production would load it: the same
preparation, masking and masking gate, prompt with the lead digest, model runner, schema and
quote checks and per-call persona rule. The returned `WriteSet` is applied to an in-memory
`LeadReplay` instead of the database, so the next call sees what the earlier ones would have
stored. The lead starts with nothing stored: the gate measures what reading the lead call by
call gives, so the earlier read's items, card and paragraph are never shown to the model.

A rejected answer is retried at once (production retries later, after 1, 4 and 15 minutes), up
to the pipeline's attempts, so the calls keep their order. A usage limit, lock or login problem
stops the lead at once: nothing of it is kept, and the caller stops the run.

What is kept per call: the outcome; the masked text (only text the masking gate would release:
none of the original) and the masking counts per tag; the call's analysis card and checks; its
items, advisor factors, promises and promise resolutions; the persona after the call; the story
and the note on why the lead has not enrolled when that call wrote them. Per model run: status,
seconds and tokens.
"""

from __future__ import annotations

import hashlib
from collections import Counter, deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from hub_worker.analysis.pipeline import Deps, PipelineError, analyse_batch
from hub_worker.analysis.rows import WriteSet
from hub_worker.analysis.types import CallOutcome, CallToAnalyse, Outcome
from hub_worker.masking import MaskedTranscript, MaskResult
from hub_worker.quality.baseline import LeadPlan, PlannedCall
from hub_worker.quality.folder import LEAD_FORMAT
from hub_worker.quality.replay import LeadReplay

TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")
# what a record keeps of the note on why the lead has not enrolled
NOTE_KEYS = ("side", "lead_reason", "advisor_reason", "reasoning", "confidence", "as_of_call_id", "stale")


def utc_now() -> datetime:
    return datetime.now(UTC)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class RecordingMasker:
    """The production masker, unchanged, with each result kept so the masked text the pipeline
    produced can be stored. The original text itself is never kept."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._results: dict[str, MaskResult] = {}

    def mask(self, text: str) -> MaskResult:
        result = self._inner.mask(text)
        self._results[_digest(text)] = result
        return result

    def masked_for(self, raw: str) -> MaskedTranscript | None:
        r = self._results.get(_digest(raw))
        return None if r is None else r.masked

    def clear(self) -> None:
        self._results.clear()


@dataclass
class LeadRead:
    complete: bool
    pause: str | None = None
    record: dict[str, Any] | None = None
    runs: list[dict[str, Any]] = field(default_factory=list)

    @property
    def tokens(self) -> Counter[str]:
        total: Counter[str] = Counter()
        for r in self.runs:
            total.update({k: int(r["usage"].get(k, 0) or 0) for k in TOKEN_KEYS})
        return total


def _base(c: PlannedCall) -> dict[str, Any]:
    return {
        "call_id": c.call_id,
        "call_no": c.call_no,
        "started_at": c.started_at.isoformat(),
        "duration_ms": c.duration_ms,
    }


def _masked(masker: RecordingMasker, raw: str | None) -> dict[str, Any]:
    m = masker.masked_for(raw) if raw else None
    if m is None:
        return {"masked_text": None, "mask_counts": {}, "masked_chars": None}
    # text with structured personal data left is never released by the gate, so never kept
    text = None if m.leaks else m.text
    return {
        "masked_text": text,
        "mask_counts": dict(sorted(m.counts.items())),
        "masked_chars": len(m.text),
        "mask_leaks": sorted(m.leaks),
    }


def _ready_record(c: PlannedCall, ws: WriteSet) -> dict[str, Any]:
    ca = next(r for r in ws.call_analysis if r.call_id == c.call_id)
    story = note = None
    if ws.lead_insight is not None:
        s = ws.lead_insight.card.get("story")
        if isinstance(s, Mapping) and s.get("as_of_call_id") == c.call_id:
            story = {"text": s.get("text"), "what_changed": s.get("what_changed")}
        n = ws.lead_insight.not_enrolled
        if isinstance(n, Mapping) and n.get("as_of_call_id") == c.call_id and not n.get("stale"):
            note = {k: n.get(k) for k in NOTE_KEYS}
    return {
        "persona_before": ca.persona_before,
        "persona_after": ca.persona_after,
        "card": ca.card,
        "checks": ca.checks,
        "items": [it.columns() for it in ws.lead_items if it.call_id == c.call_id],
        "advisor_factors": [f.columns() for f in ws.advisor_factors if f.call_id == c.call_id],
        "promises": [p.columns() for p in ws.promises if p.call_id == c.call_id],
        "resolutions": [r.columns() for r in ws.promise_resolutions if r.resolved_by_call_id == c.call_id],
        "story": story,
        "not_enrolled": note,
    }


def _run_record(result_run: Any, calls: Sequence[str]) -> dict[str, Any]:
    return {
        "calls": list(calls),
        "status": result_run.status,
        "reason": result_run.reason,
        "attempts": result_run.attempts,
        "seconds": result_run.seconds,
        "usage": {k: int(result_run.usage.get(k, 0) or 0) for k in TOKEN_KEYS},
    }


def read_lead(
    plan: LeadPlan,
    texts: Mapping[str, str | None],
    transcript_ids: Mapping[str, str],
    deps: Deps,
    masker: RecordingMasker,
    *,
    batch_size: int = 1,
    meta: Mapping[str, Any] | None = None,
    clock: Any = utc_now,
) -> LeadRead:
    """Read every call of `plan` in start order. `texts` holds the raw text of each call that has
    one (None or missing: the transcript was not found). `deps.masker` must be `masker`."""
    if deps.masker is not masker:
        raise ValueError("the pipeline must mask through the recording masker")
    if not 1 <= batch_size <= deps.prompts.batch_max:
        raise ValueError(f"batch_size must be 1 to {deps.prompts.batch_max}")
    started = clock()
    replay = LeadReplay(
        plan.lead_id,
        call_starts={c.call_id: c.started_at for c in plan.calls},
        laid_off=plan.laid_off,
        qualified_at=plan.qualified_at,
        sale_date=plan.sale_date,
    )
    records: dict[str, dict[str, Any]] = {}
    runs: list[dict[str, Any]] = []
    readable: list[PlannedCall] = []
    for c in plan.calls:
        if texts.get(c.call_id) is None:
            records[c.call_id] = {
                **_base(c),
                "outcome": "no_transcript",
                "reason": "transcript_not_found",
                "attempts": 0,
            }
        else:
            readable.append(c)
    queue: deque[list[tuple[PlannedCall, int]]] = deque(
        [(c, 0) for c in readable[i : i + batch_size]] for i in range(0, len(readable), batch_size)
    )
    try:
        while queue:
            group = queue.popleft()
            ids = [c.call_id for c, _ in group]
            calls = [
                CallToAnalyse(
                    call_id=c.call_id,
                    transcript_id=transcript_ids.get(c.call_id) or "unknown",
                    started_at=c.started_at,
                    transcript_text=texts[c.call_id],
                    duration_ms=c.duration_ms,
                    call_no=c.call_no,
                    attempts=n,
                )
                for c, n in group
            ]
            try:
                result = analyse_batch(calls, replay.state(), deps)
            except PipelineError:
                retry = []
                for c, n in group:
                    if n + 1 >= deps.max_attempts:
                        records[c.call_id] = {
                            **_base(c),
                            "outcome": "failed",
                            "reason": "pipeline_error",
                            "attempts": n + 1,
                            "batch": ids,
                        }
                    else:
                        retry.append([(c, n + 1)])
                queue.extendleft(reversed(retry))
                continue
            if result.model_run is not None:
                runs.append(_run_record(result.model_run, ids))
            if result.pause is not None:
                return LeadRead(complete=False, pause=result.pause, runs=runs)
            replay.apply(result.write_set)
            retry = []
            for (c, n), o in zip(group, result.outcomes, strict=True):
                if o.outcome is Outcome.RETRY:
                    retry.append([(c, n + 1)])
                    continue
                records[c.call_id] = _record(c, o, n, result.write_set, masker, texts[c.call_id], ids)
            queue.extendleft(reversed(retry))
    finally:
        masker.clear()

    persona = replay.persona
    final = None
    if persona is not None:
        anchor = persona.placement.get("anchor")
        final = {
            "persona_code": persona.persona_code,
            "persona_suggested": persona.persona_suggested,
            "how": persona.placement.get("how"),
            "anchor": anchor.get("category") if isinstance(anchor, Mapping) else None,
            "reason": persona.placement.get("reason"),
        }
    story = None
    if replay.card is not None and isinstance(replay.card.get("story"), Mapping):
        s = replay.card["story"]
        story = {
            "text": s.get("text"),
            "what_changed": s.get("what_changed"),
            "as_of_call_id": s.get("as_of_call_id"),
            "stale": s.get("stale"),
        }
    note = None
    if isinstance(replay.not_enrolled, Mapping):
        note = {k: replay.not_enrolled.get(k) for k in NOTE_KEYS}
    read = LeadRead(complete=True, runs=runs)
    tokens = read.tokens
    read.record = {
        "format": LEAD_FORMAT,
        "lead_id": plan.lead_id,
        **dict(meta or {}),
        "model": deps.model,
        "batch_size": batch_size,
        "started_at": started.isoformat(),
        "finished_at": clock().isoformat(),
        "calls": [records[c.call_id] for c in plan.calls],
        "runs": runs,
        "final": final,
        "story": story,
        "not_enrolled": note,
        "ready_calls": sum(1 for r in records.values() if r["outcome"] == "ready"),
        "tokens": {k: tokens.get(k, 0) for k in TOKEN_KEYS},
    }
    return read


def _record(
    c: PlannedCall,
    o: CallOutcome,
    attempts: int,
    ws: WriteSet,
    masker: RecordingMasker,
    raw: str | None,
    batch: Sequence[str],
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        **_base(c),
        "outcome": o.outcome.value,
        "reason": o.reason,
        "attempts": attempts + 1,
        "batch": list(batch),
        **_masked(masker, raw),
    }
    if o.outcome is Outcome.READY:
        rec.update(_ready_record(c, ws))
    return rec
