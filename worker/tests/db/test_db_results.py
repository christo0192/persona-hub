"""Loading a lead's state and applying a write set with the job outcomes, against a real Postgres
as role hub_worker (design 7.7, 7.12; analysis/rows.py). Every call, quote and id is invented."""

from __future__ import annotations

import itertools
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from analysis_world import ORDER, WORKER, hold, lead_tables, order_free, reset, setup_lead
from extraction_fixtures import gap
from factories import call_state, job_rows
from pipeline_fixtures import (
    LEAD,
    NOW,
    STARTS,
    TRANSCRIPTS,
    MemoryStore,
    StubRunner,
    default_answer,
    make_deps,
)

from hub_worker.analysis.pipeline import analyse_batch
from hub_worker.analysis.types import CallOutcome, CallToAnalyse, Outcome, PipelineResult
from hub_worker.db import queue, results
from hub_worker.db.queue import Batch, Job
from hub_worker.db.results import LeaseLost
from hub_worker.sources import CallRow, InMemoryFactsSource, LeadRow
from hub_worker.status_map import StatusMap
from hub_worker.sync.facts import run_facts_sync

# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def analyse(wconn, batch: Batch, example_dir: Path, runner=None, now=NOW) -> PipelineResult:
    calls = results.load_batch_calls(wconn, batch)
    state = results.load_lead_state(wconn, LEAD)
    deps = make_deps(example_dir, runner or StubRunner(), now=now)
    todo = [
        CallToAnalyse(
            j.call_id,
            j.transcript_id,
            calls[j.call_id].started_at,
            TRANSCRIPTS[j.call_id],
            duration_ms=calls[j.call_id].duration_ms,
            call_no=calls[j.call_id].call_no,
            attempts=j.attempts,
            analysis_version=calls[j.call_id].analysis_version,
        )
        for j in batch.jobs
    ]
    return analyse_batch(todo, state, deps)


def run(wconn, su, example_dir: Path, names, batch_id: str, runner=None, now=NOW) -> PipelineResult:
    batch = hold(su, names, batch_id)
    res = analyse(wconn, batch, example_dir, runner, now)
    results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    return res


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------


def test_apply_writes_the_results_and_completes_the_jobs(wconn, su, example_dir):
    setup_lead(su)
    res = run(wconn, su, example_dir, ["callA"], "b1")
    assert [o.outcome for o in res.outcomes] == [Outcome.READY]
    t = lead_tables(su)
    items = {
        r[0]: r
        for r in su.execute(
            "select item_id, kind, category, quote, minute, what, source, detail from private.lead_item"
        ).fetchall()
    }
    assert len(items) == 2
    pain = next(r for r in items.values() if r[1] == "pain")
    assert pain[2] == "PAIN_E02" and pain[5] == "pay stuck" and pain[6] == "stated"
    assert float(pain[4]) == 1.0 and pain[7]["speaker"] == "lead"
    assert len(t["call_analysis"]) == 1 and t["call_analysis"][0][1] == 1  # version 1
    assert t["persona"][0][1] == "P92"
    assert len(t["insight"]) == 1 and t["insight"][0][7] == ["callA"]
    assert len(t["exchange"]) == 1
    assert job_rows(su)[("callA", "t-callA")]["state"] == "done"
    assert call_state(su, "callA") == ("ready", "t-callA")
    # the other calls' jobs were not touched
    assert job_rows(su)[("callB", "t-callB")]["state"] == "queued"


def test_the_same_write_set_applied_twice_leaves_identical_rows(wconn, su, example_dir):
    setup_lead(su)
    run(wconn, su, example_dir, ["callA", "callB"], "b1")
    batch = hold(su, ["callC", "callD"], "b2")
    res = analyse(wconn, batch, example_dir, now=NOW + timedelta(hours=1))
    results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    first = lead_tables(su)
    assert first["history"]  # the earlier card was kept once
    batch_again = hold(su, ["callC", "callD"], "b3")
    results.apply_batch(wconn, batch_again, res.write_set, res.outcomes)
    assert lead_tables(su) == first


def test_lead_state_round_trips_through_the_database(wconn, su, example_dir):
    setup_lead(su, laid_off=True, sale_date=date(2026, 12, 31))
    store = MemoryStore()
    for i, name in enumerate(("callA", "callC")):
        res = run(wconn, su, example_dir, [name], f"b{i}")
        store.apply(res.write_set)
    loaded = results.load_lead_state(wconn, LEAD)
    expected = store.lead_state()
    assert sorted(loaded.items, key=lambda r: r.item_id) == sorted(expected.items, key=lambda r: r.item_id)
    assert loaded.persona_code == expected.persona_code and loaded.anchor_category == expected.anchor_category
    assert loaded.persona_changed_at == expected.persona_changed_at
    assert sorted(loaded.prior_calls, key=lambda c: c.call_id) == sorted(
        expected.prior_calls, key=lambda c: c.call_id
    )
    assert loaded.open_promises == expected.open_promises
    assert loaded.previous_card == expected.previous_card
    assert loaded.laid_off is True and loaded.sale_date == date(2026, 12, 31)
    assert loaded.qualified_at == STARTS["callA"]  # the first call over 5 minutes
    with pytest.raises(LookupError):
        results.load_lead_state(wconn, "NO-SUCH-LEAD")


def test_laid_off_from_the_database_reaches_the_persona_rule(wconn, su, example_dir):
    setup_lead(su, laid_off=True)

    def nothing(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None:
            for key in ("pain_points", "motivations", "objections", "promises", "promise_updates"):
                s[key] = []
        return s

    run(wconn, su, example_dir, ["callB"], "b1", runner=StubRunner(nothing))
    code, placement = su.execute("select persona_code, placement from private.lead_persona").fetchone()
    assert code == "P91" and placement["how"] == "form"


@pytest.mark.parametrize(
    "batches",
    [
        [["callA"], ["callB"], ["callC"], ["callD"]],
        [["callD"], ["callC"], ["callB"], ["callA"]],
        [["callA", "callB", "callC"], ["callD"]],
        [["callD", "callA"], ["callC"], ["callB"]],  # a late call between earlier ones
        [["callB", "callD", "callA"], ["callC"]],
        [["callC", "callA"], ["callD", "callB"]],
    ],
)
def test_order_and_grouping_give_the_same_rows(wconn, su, example_dir, batches):
    setup_lead(su)
    for i, names in enumerate([["callA"], ["callB"], ["callC"], ["callD"]]):
        run(wconn, su, example_dir, names, f"ref{i}")
    reference = order_free(su)
    assert reference["persona"][0][0] == "P93"
    reset(su)
    setup_lead(su)
    for i, names in enumerate(batches):
        run(wconn, su, example_dir, names, f"b{i}")
    assert order_free(su) == reference


def test_every_order_of_single_calls_gives_the_same_rows(wconn, su, example_dir):
    reference = None
    for order in itertools.permutations(ORDER):
        reset(su)
        setup_lead(su)
        for i, name in enumerate(order):
            run(wconn, su, example_dir, [name], f"b{i}")
        got = order_free(su)
        reference = reference or got
        assert got == reference, order
    assert reference is not None and reference["persona"][0][0] == "P93"


def test_gaps_the_model_assessed_are_stored_apart_and_change_nothing_else(wconn, su, example_dir):
    """Prompt v6.1 through the worker's own role and views: an `ai_assessed` gap is written with its
    own source, comes back in the lead state, and the persona and objections stay as without it."""

    def with_gap(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None and "reference bravo" in block:
            s["skill_gaps"] = [gap("there is no ladder above me", "ai_assessed")]
        return s

    setup_lead(su)
    for i, name in enumerate(ORDER):
        run(wconn, su, example_dir, [name], f"ref{i}")
    reference = order_free(su)
    reset(su)
    setup_lead(su)
    for i, name in enumerate(ORDER):
        run(wconn, su, example_dir, [name], f"b{i}", runner=StubRunner(with_gap))
    got = order_free(su)
    assert got["persona"] == reference["persona"] and got["persona"][0][0] == "P93"
    assert got["exchange"] == reference["exchange"] and got["insight"] == reference["insight"]
    rows = su.execute(
        "select call_id, kind, category, source, detail from private.lead_item where source = 'ai_assessed'"
    ).fetchall()
    detail = {"speaker": "lead", "gap_source": "ai_assessed", "confidence": "high"}
    assert rows == [("callB", "gap", "GAP_E01", "ai_assessed", detail)]
    loaded = results.load_lead_state(wconn, LEAD)
    assert [it.source for it in loaded.items if it.kind == "gap"] == ["ai_assessed"]
    agreement = su.execute("select private.gap_agreement(%s)", [LEAD]).fetchone()[0]
    assert agreement["agreement"] == "ai_only" and agreement["gaps"][0]["item"]["source"] == "ai_assessed"


def test_a_persona_change_and_a_promise_closed_in_a_later_call(wconn, su, example_dir):
    setup_lead(su)
    for i, name in enumerate(("callA", "callB", "callC")):
        run(wconn, su, example_dir, [name], f"b{i}", now=NOW + timedelta(minutes=i))
    (key,) = [r[0] for r in su.execute("select promise_key from private.promise").fetchall()]
    res = run(wconn, su, example_dir, ["callD"], "b9", now=NOW + timedelta(hours=1))
    assert res.persona_changed
    kind, title = su.execute(
        "select kind, title from private.activity_event where source = 'persona_hub'"
    ).fetchone()
    assert kind == "persona_change" and title == "Persona changed from P92 to P93 after call 4"
    state, by = su.execute("select state, resolved_by_call_id from private.promise").fetchone()
    assert (state, by) == ("kept_in_call", "callD")
    assert su.execute("select count(*) from private.lead_insight_history").fetchone()[0] == 3
    assert key.startswith("callC:pr:")


def test_a_promise_mark_survives_a_reanalysis_that_re_emits_the_promise(wconn, su, example_dir):
    setup_lead(su)
    run(wconn, su, example_dir, ["callC"], "b1")
    (key,) = [r[0] for r in su.execute("select promise_key from private.promise").fetchall()]
    marker = uuid.uuid4()
    su.execute(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, mark)"
        " values (%s, %s, %s, 'sent')",
        [LEAD, key, marker],
    )
    # the transcript is re-processed upstream: a new job for the same call reads it again
    su.execute("update private.call set transcript_id = 't-callC-2' where call_id = 'callC'")
    su.execute(
        "insert into private.analysis_job (call_id, transcript_id, lead_id, state)"
        " values ('callC', 't-callC-2', %s, 'queued')",
        [LEAD],
    )
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
        " values ('callC', 't-callC-2', %s, 'job_created', %s)",
        [LEAD, STARTS["callC"]],
    )
    su.execute(
        "update private.analysis_job set state = 'running', worker_id = %s, batch_id = 'b2',"
        " lease_until = now() + interval '5 minutes' where call_id = 'callC' and transcript_id = 't-callC-2'",
        [WORKER],
    )
    batch = Batch("b2", WORKER, (Job("callC", "t-callC-2", LEAD, 2, 0, STARTS["callC"]),))
    res = analyse(wconn, batch, example_dir)
    assert res.write_set.call_analysis[0].version == 2
    results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    assert su.execute("select promise_key, state from private.promise").fetchall() == [(key, "open")]
    assert su.execute("select marked_by, mark from private.promise_mark").fetchall() == [(marker, "sent")]
    assert [r[0] for r in su.execute("select version from private.call_analysis order by version")] == [1, 2]
    assert call_state(su, "callC") == ("ready", "t-callC-2")


def test_a_lost_lease_writes_nothing(wconn, su, example_dir):
    setup_lead(su)
    batch = hold(su, ["callA", "callB"], "b1")
    res = analyse(wconn, batch, example_dir)
    before = lead_tables(su)
    # the reclaimer took one job back meanwhile
    su.execute(
        "update private.analysis_job set state = 'queued', worker_id = null, batch_id = null,"
        " lease_until = null where call_id = 'callB'"
    )
    with pytest.raises(LeaseLost):
        results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    assert lead_tables(su) == before
    assert job_rows(su)[("callA", "t-callA")]["state"] == "running"


def test_a_write_set_of_another_lead_is_refused(wconn, su, example_dir):
    setup_lead(su)
    batch = hold(su, ["callA"], "b1")
    res = analyse(wconn, batch, example_dir)
    from dataclasses import replace

    bad = replace(res.write_set, lead_items=(replace(res.write_set.lead_items[0], lead_id="OTHER"),))
    with pytest.raises(ValueError, match="another lead"):
        results.apply_batch(wconn, batch, bad, res.outcomes)
    with pytest.raises(ValueError, match="exactly one outcome"):
        results.apply_batch(wconn, batch, res.write_set, [])
    assert su.execute("select count(*) from private.lead_item").fetchone()[0] == 0


@pytest.mark.parametrize(
    ("outcome", "job_state", "call", "error"),
    [
        (Outcome.NO_TRANSCRIPT, "skipped", "no_transcript", "empty_transcript"),
        (Outcome.NOT_ELIGIBLE, "skipped", "not_eligible", "under_min_chars"),
        (Outcome.MASKING_REFUSED, "failed", "failed", "masking refused: personal_data_left"),
        (Outcome.FAILED, "failed", "failed", "prompt_error"),
        (Outcome.SKIPPED, "skipped", "analysing", "superseded_by_newer_transcript"),
    ],
)
def test_outcomes_become_queue_actions(wconn, su, outcome, job_state, call, error):
    setup_lead(su, ["callA"])
    batch = hold(su, ["callA"], "b1")
    reason = error.removeprefix("masking refused: ")
    report = results.apply_batch(
        wconn, batch, results.WriteSet(LEAD), [CallOutcome("callA", "t-callA", outcome, reason)]
    )
    job = job_rows(su)[("callA", "t-callA")]
    assert (job["state"], job["last_error"]) == (job_state, error)
    assert call_state(su, "callA") == (call, "t-callA")
    assert sum(report.actions.values()) == 1


def test_a_retry_goes_back_with_the_backoff_and_can_be_alone(wconn, su):
    setup_lead(su, ["callA", "callB"])
    batch = hold(su, ["callA", "callB"], "b1")
    results.apply_batch(
        wconn,
        batch,
        results.WriteSet(LEAD),
        [
            CallOutcome("callA", "t-callA", Outcome.RETRY, "answer_rejected", retry_alone=True),
            CallOutcome("callB", "t-callB", Outcome.RETRY, "model_timeout"),
        ],
    )
    jobs = job_rows(su)
    for key in (("callA", "t-callA"), ("callB", "t-callB")):
        assert jobs[key]["state"] == "queued" and jobs[key]["attempts"] == 1
    alone = dict(su.execute("select call_id, retry_alone from private.analysis_job").fetchall())
    assert alone == {"callA": True, "callB": False}
    wait = su.execute(
        "select extract(epoch from next_attempt_at - now()) from private.analysis_job where call_id = 'callA'"
    ).fetchone()[0]
    assert 50 < float(wait) <= 60  # design 7.9: the first retry after 1 minute
    assert call_state(su, "callA") == ("analysing", "t-callA")


def test_a_job_flagged_retry_alone_is_claimed_on_its_own(wconn, su):
    setup_lead(su)
    su.execute("update private.analysis_job set retry_alone = true where call_id = 'callB'")
    # another job of the lead comes first: the flagged one does not join its batch
    first = queue.claim_batch(wconn, "w1", max_calls=3)
    assert first is not None and [j.call_id for j in first.jobs] == ["callA", "callC", "callD"]
    su.execute("update private.analysis_job set state = 'done', lease_until = null where call_id <> 'callB'")
    second = queue.claim_batch(wconn, "w1", max_calls=3)
    assert second is not None and [j.call_id for j in second.jobs] == ["callB"]
    su.execute("update private.analysis_job set state = 'queued', lease_until = null, priority = 1"
               " where call_id = 'callB'")  # fmt: skip
    su.execute("update private.analysis_job set state = 'queued' where call_id <> 'callB'")
    # the flagged job comes first: it runs alone
    third = queue.claim_batch(wconn, "w1", max_calls=3)
    assert third is not None and [j.call_id for j in third.jobs] == ["callB"]


def test_a_pause_delays_the_job_and_stops_claiming(wconn, su):
    setup_lead(su)
    batch = hold(su, ["callA"], "b1")
    until = NOW + timedelta(days=400)  # far ahead of the database clock
    results.apply_batch(
        wconn,
        batch,
        results.WriteSet(LEAD),
        [CallOutcome("callA", "t-callA", Outcome.PAUSE, "model_limited")],
        pause_until=until,
    )
    jobs = job_rows(su)
    assert jobs[("callA", "t-callA")]["state"] == "delayed"
    assert (
        jobs[("callA", "t-callA")]["attempts"] == 0 and jobs[("callA", "t-callA")]["next_attempt_at"] == until
    )
    assert {jobs[(n, f"t-{n}")]["state"] for n in ("callB", "callC", "callD")} == {"delayed"}
    assert queue.paused_until(wconn) == (True, until)
    assert queue.claim_batch(wconn, "w1") is None
    with pytest.raises(ValueError, match="pause_until"):
        results.apply_batch(
            wconn, hold(su, ["callB"], "b2"), results.WriteSet(LEAD),
            [CallOutcome("callB", "t-callB", Outcome.PAUSE, "model_limited")],
        )  # fmt: skip


def test_the_facts_sync_never_overwrites_analysis_data(wconn, su, example_dir):
    setup_lead(su)
    for i, name in enumerate(ORDER):
        run(wconn, su, example_dir, [name], f"b{i}")
    analysis = {k: v for k, v in lead_tables(su).items() if k != "events"}
    source = InMemoryFactsSource(
        lead_rows=[LeadRow(LEAD, lead_status="keen - call back", n_attempts=9, laid_off=True)],
        call_rows=[CallRow(n, LEAD, STARTS[n] + timedelta(minutes=1), 900_000, True, True) for n in ORDER],
    )
    report = run_facts_sync(wconn, source, StatusMap.load(example_dir))
    assert report.ok
    after = {k: v for k, v in lead_tables(su).items() if k != "events"}
    # the facts moved (call times, status, the laid-off flag) ...
    assert su.execute("select lead_status, laid_off from private.lead").fetchone() == (
        "keen - call back",
        True,
    )
    assert su.execute("select duration_ms from private.call where call_id = 'callA'").fetchone()[0] == 900_000
    # ... and nothing the analysis wrote changed, including the call's analysis state and transcript
    assert after == analysis


def test_writes_go_through_the_worker_views_only(wconn, su, example_dir):
    """The apply step needs nothing beyond the worker's grants: a write to a column it may not
    touch is refused by the database."""
    setup_lead(su)
    with pytest.raises(psycopg.errors.InsufficientPrivilege), wconn.transaction():
        wconn.execute("update worker.lead set lead_id = 'X' where lead_id = %s", [LEAD])
    with pytest.raises(psycopg.errors.UndefinedTable), wconn.transaction():
        wconn.execute("insert into worker.promise_mark (lead_id) values ('x')")
