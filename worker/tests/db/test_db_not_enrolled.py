"""Advisor factors and the note on why a lead has not enrolled through the worker's own role and
views (prompt v6.2, migration 20261207001300): written, read back, replaced on re-analysis (a note
whose evidence went with it is removed), applied twice without change, the lead's other rows
untouched, and the in-memory replay equal to what the database gives back. Every id and text is invented."""

from __future__ import annotations

import copy
from datetime import timedelta
from pathlib import Path
from typing import Any

from analysis_world import ORDER, hold, lead_tables, order_free, reset, setup_lead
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
from hub_worker.analysis.types import CallToAnalyse, PipelineResult
from hub_worker.db import results, transaction
from hub_worker.quality.replay import LeadReplay

ADVISOR = {
    "alpha": [
        {
            "what": "glossed over the worry",
            "category": "ADV_E03",
            "quote": "many people come to us with that",
            "minute": 1.5,
            "quote_speaker": "advisor",
            "is_primary": True,
        }
    ],
    "bravo": [
        {
            "what": "left the ladder point unanswered",
            "category": "ADV_E01",
            "quote": "there is no ladder above me",
            "minute": 1.0,
            "quote_speaker": "lead",
            "is_primary": False,
        }
    ],
}
NOTE = {
    "side": "both",
    "lead_reason": "OBJ_E01",
    "advisor_reason": "ADV_E03",
    "reasoning": "The fee weighs on the lead and the advisor passed over the worry it raised.",
    "confidence": "medium",
}


def answers(factors: bool = True, note: bool = True):
    def answer_for(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is None:
            return None
        for marker, rows in ADVISOR.items():
            if factors and f"reference {marker}" in block:
                s["advisor_factors"] = copy.deepcopy(rows)
        if note and "WHY NOT ENROLLED: answer" in block:
            s["not_enrolled"] = dict(NOTE)
        return s

    return answer_for


def run(wconn, su, example_dir: Path, names, batch_id: str, runner, now=NOW) -> PipelineResult:
    batch = hold(su, names, batch_id)
    calls = results.load_batch_calls(wconn, batch)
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
    res = analyse_batch(todo, results.load_lead_state(wconn, LEAD), make_deps(example_dir, runner, now=now))
    results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    return res


def requeue(su, names) -> None:
    su.execute(
        "update private.analysis_job set state = 'queued', worker_id = null, batch_id = null,"
        " lease_until = null where call_id = any(%s)",
        [list(names)],
    )


def test_factors_and_the_note_are_written_and_read_back(wconn, su, example_dir):
    setup_lead(su)
    store = MemoryStore()
    for i, name in enumerate(("callA", "callB")):
        res = run(
            wconn, su, example_dir, [name], f"b{i}", StubRunner(answers()), now=NOW + timedelta(minutes=i)
        )
        store.apply(res.write_set)
    rows = su.execute(
        "select call_id, category, quote_speaker, is_primary, minute from private.advisor_factor"
        " order by call_id"
    ).fetchall()
    assert [(r[0], r[1], r[2], r[3], float(r[4])) for r in rows] == [
        ("callA", "ADV_E03", "advisor", True, 1.5),
        ("callB", "ADV_E01", "lead", False, 1.0),
    ]
    note = su.execute("select not_enrolled from private.lead_insight where lead_id = %s", [LEAD]).fetchone()[
        0
    ]
    assert (note["side"], note["lead_reason"], note["advisor_reason"], note["as_of_call_id"]) == (
        "both", "OBJ_E01", "ADV_E03", "callB"
    )  # fmt: skip
    loaded = results.load_lead_state(wconn, LEAD)
    expected = store.lead_state()
    assert loaded.advisor_factors == expected.advisor_factors
    assert loaded.previous_not_enrolled == expected.previous_not_enrolled
    # never an item of the lead
    assert su.execute("select count(*) from private.lead_item where quote like '%%ladder above me%%'"
                      " and source <> 'stated'").fetchone()[0] == 0  # fmt: skip


def test_a_reanalysed_call_replaces_its_factors_and_a_second_apply_changes_nothing(wconn, su, example_dir):
    setup_lead(su)
    run(wconn, su, example_dir, ["callA", "callB"], "b1", StubRunner(answers()))
    assert su.execute("select count(*) from private.advisor_factor").fetchone()[0] == 2
    requeue(su, ["callA"])
    batch = hold(su, ["callA"], "b2")
    calls = results.load_batch_calls(wconn, batch)
    todo = [CallToAnalyse("callA", "t-callA", STARTS["callA"], TRANSCRIPTS["callA"], 600_000, 1,
                          analysis_version=calls["callA"].analysis_version)]  # fmt: skip
    res = analyse_batch(todo, results.load_lead_state(wconn, LEAD),
                        make_deps(example_dir, StubRunner(answers(factors=False, note=False)),
                                  now=NOW + timedelta(hours=1)))  # fmt: skip
    results.apply_batch(wconn, batch, res.write_set, res.outcomes)
    first = lead_tables(su)
    assert [r[2] for r in first["advisor_factor"]] == ["callB"]
    # the note was grounded again: its advisor reason lost its factor, so the note (written to
    # explain that reason) is removed, not kept with the reason nulled
    assert first["insight"][0][10] is None
    checks = su.execute(
        "select checks from private.call_analysis where call_id = 'callA' order by version desc limit 1"
    ).fetchone()[0]
    assert checks["not_enrolled_carried_dropped_ungrounded"] == 1
    again = hold(su, ["callA"], "b3")
    results.apply_batch(wconn, again, res.write_set, res.outcomes)
    assert lead_tables(su) == first


def test_factors_change_nothing_else_the_lead_has(wconn, su, example_dir):
    setup_lead(su)
    for i, name in enumerate(ORDER):
        run(wconn, su, example_dir, [name], f"ref{i}", StubRunner(answers(factors=False, note=False)))
    reference = order_free(su)
    reset(su)
    setup_lead(su)
    for i, name in enumerate(ORDER):
        run(wconn, su, example_dir, [name], f"b{i}", StubRunner(answers()))
    got = order_free(su)
    assert got == reference  # items, persona, card, promises, exchanges, calls and jobs
    assert got["persona"][0][0] == "P93"
    assert su.execute("select count(*) from private.advisor_factor").fetchone()[0] == 2


def test_replay_state_equals_what_the_database_gives_back_with_factors_and_notes(su, wconn, example_dir):
    calls = setup_lead(su, lead_id="R2", prefix="R2-", jobs=False)
    facts = results.load_lead_state(wconn, "R2")
    replay = LeadReplay(
        "R2",
        call_starts={c: STARTS[n] for c, n in zip(calls, ORDER, strict=True)},
        laid_off=facts.laid_off,
        qualified_at=facts.qualified_at,
        sale_date=facts.sale_date,
    )
    runner = StubRunner(answers())
    for cid, name in zip(calls, ORDER, strict=True):
        call = CallToAnalyse(cid, f"t-{cid}", STARTS[name], TRANSCRIPTS[name], 600_000, ORDER.index(name) + 1)
        ws = analyse_batch([call], replay.state(), make_deps(example_dir, runner)).write_set
        with transaction(wconn):
            results._write(wconn, ws, {})
        replay.apply(ws)
        assert replay.state() == results.load_lead_state(wconn, "R2"), cid
    state = replay.state()
    assert len(state.advisor_factors) == 2 and state.previous_not_enrolled is not None
