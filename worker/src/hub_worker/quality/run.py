"""The shadow run of one arm of the gate: bounded, resumable, and stopped cleanly by a usage limit.

`run_arm` reads the arm's leads that have no result file yet, one lead at a time: it plans the
lead's calls (the calls the stored read covered that are loaded in `worker.call`), finds their
transcript keys (from the poller's records, else one `detect` through the transcript source,
kept in keys.json), fetches the text through the `TranscriptSource`, reads the lead with
`shadow.read_lead`, and writes the lead's file. Before each lead it stops when the night window
is closed, the lead limit is reached, or the lead would take the run past its call limit.

On a usage limit, lock or login problem it writes pause.json (no run of the arm starts before
its `until`), keeps nothing of the lead it was reading, and stops. A transcript source that
cannot be reached stops the run too. Every stop is clean: finished leads are kept, and the next
run continues with the first lead that has no file.

The database is only read (as the worker role, through its views). Nothing is written to it: not
the live lead tables, not the queue, not the pause flag, not the model health record. The model
runner keeps its own in-memory success time, which nothing else reads in this process.

Each run appends one line to runs.jsonl: the stop reason, leads and calls read, model runs and
tokens (input, cached input, output, reasoning).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from hub_worker.analysis.pipeline import Deps
from hub_worker.logs import get_logger
from hub_worker.quality.baseline import (
    LeadPlan,
    detect_keys,
    fetch_window,
    key_from_record,
    key_record,
    lead_plan,
    seen_keys,
)
from hub_worker.quality.folder import RunFolder, append_jsonl, read_json, write_json
from hub_worker.quality.settings import NightWindow
from hub_worker.quality.shadow import TOKEN_KEYS, RecordingMasker, read_lead
from hub_worker.sources.transcripts import TranscriptKey, TranscriptSource

log = get_logger(__name__)

STOP_DONE = "done"
STOP_WINDOW = "outside_window"
STOP_LIMIT = "lead_limit"
STOP_MAX_CALLS = "call_limit"
STOP_PAUSED = "paused"
STOP_STILL_PAUSED = "still_paused"
STOP_SOURCE = "transcript_source_unavailable"


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class RunLimits:
    limit: int | None = None  # leads this run
    max_calls: int | None = None  # calls this run (a lead is started only if it fits, unless first)
    window: NightWindow | None = None  # None: any time


@dataclass
class ArmRun:
    arm: str
    stop: str = STOP_DONE
    leads_read: int = 0
    leads_already_done: int = 0
    leads_left: int = 0
    calls_read: int = 0
    model_runs: int = 0
    tokens: Counter[str] = field(default_factory=Counter)
    outcomes: Counter[str] = field(default_factory=Counter)
    paused_until: datetime | None = None

    def line(self) -> str:
        t = self.tokens
        return (
            f"arm {self.arm}: stopped ({self.stop}); {self.leads_read} leads read this run, "
            f"{self.leads_already_done} done before, {self.leads_left} left; {self.calls_read} calls, "
            f"{self.model_runs} model runs; tokens in {t['input_tokens']}"
            f" (cached {t['cached_input_tokens']}), "
            f"out {t['output_tokens']} (reasoning {t['reasoning_output_tokens']})"
        )


class KeyBook:
    """Transcript keys of the sampled calls, kept in keys.json so later nights reuse them."""

    def __init__(self, folder: RunFolder) -> None:
        self._folder = folder
        data = read_json(folder.keys_path) if folder.keys_path.is_file() else {}
        self.keys: dict[str, dict[str, Any]] = dict(data.get("keys", {}))
        self.searched: set[str] = set(data.get("detected_missing", []))

    def save(self) -> None:
        write_json(self._folder.keys_path, {"keys": self.keys, "detected_missing": sorted(self.searched)})

    def get(self, call_id: str) -> TranscriptKey | None:
        rec = self.keys.get(call_id)
        return None if rec is None else key_from_record(call_id, rec)

    def resolve(
        self, conn: psycopg.Connection, source: TranscriptSource, plans: Mapping[str, LeadPlan]
    ) -> None:
        wanted = {c.call_id: (p.lead_id, c.started_at) for p in plans.values() for c in p.calls}
        missing = [cid for cid in wanted if cid not in self.keys]
        if not missing:
            return
        for cid, key in seen_keys(conn, missing).items():
            if key.hubspot_id == wanted[cid][0]:
                self.keys[cid] = key_record(key)
        left = {cid: wanted[cid] for cid in missing if cid not in self.keys and cid not in self.searched}
        if left:
            found = detect_keys(source, left)
            for cid, key in found.items():
                self.keys[cid] = key_record(key)
            self.searched |= set(left) - set(found)
        self.save()


def _pause_until(folder: RunFolder, arm: str) -> datetime | None:
    path = folder.pause_path(arm)
    if not path.is_file():
        return None
    until = read_json(path).get("until")
    return datetime.fromisoformat(until) if isinstance(until, str) else None


def run_arm(
    folder: RunFolder,
    arm: str,
    *,
    conn: psycopg.Connection,
    source: TranscriptSource,
    deps: Deps,
    masker: RecordingMasker,
    effort: str,
    limits: RunLimits,
    pause_s: float,
    qualify_ms: int = 300_000,
    clock: Callable[[], datetime] = utc_now,
) -> ArmRun:
    folder.check_arm(arm)
    sample = folder.sample()
    baseline = folder.baseline()["leads"]
    batch_size = int(sample["spec"]["batch_size"]) if arm == "batch" else 1
    leads = [e["lead_id"] for e in sample["arms"][arm]]
    done = folder.done(arm)
    report = ArmRun(arm, leads_already_done=sum(1 for lead in leads if lead in done))
    todo = [lead for lead in leads if lead not in done]
    started = clock()

    def finish(stop: str) -> ArmRun:
        report.stop = stop
        report.leads_left = len(todo) - report.leads_read
        append_jsonl(
            folder.runs_path(arm),
            {
                "arm": arm,
                "effort": effort,
                "started_at": started,
                "finished_at": clock(),
                "stop": stop,
                "leads_read": report.leads_read,
                "leads_left": report.leads_left,
                "calls_read": report.calls_read,
                "model_runs": report.model_runs,
                "tokens": {k: report.tokens.get(k, 0) for k in TOKEN_KEYS},
                "outcomes": dict(report.outcomes),
                "paused_until": report.paused_until,
            },
        )
        log.info("quality gate %s", report.line())
        return report

    until = _pause_until(folder, arm)
    if until is not None and until > started:
        report.paused_until = until
        return finish(STOP_STILL_PAUSED)
    if not todo:
        return finish(STOP_DONE)

    plans: dict[str, LeadPlan] = {}
    for lead_id in todo:
        calls = baseline.get(lead_id, {}).get("loaded_calls", [])
        plans[lead_id] = lead_plan(conn, lead_id, calls, qualify_ms=qualify_ms)
    book = KeyBook(folder)
    try:
        book.resolve(conn, source, plans)
    except Exception:
        log.error("quality gate: the transcript source could not be asked for keys", exc_info=True)
        return finish(STOP_SOURCE)

    for lead_id in todo:
        if limits.window is not None and not limits.window.is_open(clock()):
            return finish(STOP_WINDOW)
        if limits.limit is not None and report.leads_read >= limits.limit:
            return finish(STOP_LIMIT)
        plan = plans[lead_id]
        n_calls = len(plan.calls)
        if (
            limits.max_calls is not None
            and report.leads_read > 0
            and report.calls_read + n_calls > limits.max_calls
        ):
            return finish(STOP_MAX_CALLS)

        keys = {c.call_id: k for c in plan.calls if (k := book.get(c.call_id)) is not None}
        texts: dict[str, str | None] = {}
        if keys:
            try:
                got = source.fetch_text(
                    list(keys.values()),
                    call_window_start=fetch_window(
                        list(keys.values()), {c.call_id: c.started_at for c in plan.calls}
                    ),
                )
            except Exception:
                log.error("quality gate: the transcript source failed; stopping the run", exc_info=True)
                return finish(STOP_SOURCE)
            for cid, k in keys.items():
                found = got.get((cid, k.transcript_id))
                # a caption text the caption reader refused counts as no transcript
                texts[cid] = None if found is None or found.refused is not None else found.text
        read = read_lead(
            plan,
            texts,
            {cid: k.transcript_id for cid, k in keys.items()},
            deps,
            masker,
            batch_size=batch_size,
            meta={"arm": arm, "effort": effort, "run": folder.run},
            clock=clock,
        )
        texts.clear()
        report.model_runs += len(read.runs)
        report.tokens.update(read.tokens)
        if not read.complete:
            report.paused_until = clock() + timedelta(seconds=pause_s)
            write_json(
                folder.pause_path(arm),
                {"until": report.paused_until, "reason": read.pause, "lead_dropped": lead_id},
            )
            return finish(STOP_PAUSED)
        assert read.record is not None
        write_json(folder.lead_path(arm, lead_id), read.record)
        report.leads_read += 1
        report.calls_read += n_calls
        report.outcomes.update(c["outcome"] for c in read.record["calls"])
    folder.pause_path(arm).unlink(missing_ok=True)
    return finish(STOP_DONE)
