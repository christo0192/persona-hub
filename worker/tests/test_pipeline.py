"""The per-call analysis pipeline. Every transcript, quote and name here is invented."""

from __future__ import annotations

import itertools
import json
import logging
from dataclasses import asdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from extraction_fixtures import CALL_1, CALL_1_START, answer, gap, section_1
from pipeline_fixtures import (
    LEAD,
    NOW,
    STARTS,
    TRANSCRIPTS,
    MemoryStore,
    StubRunner,
    call,
    default_answer,
    make_deps,
)

from hub_worker.analysis.pipeline import PipelineError, analyse_batch
from hub_worker.analysis.rows import WriteSet
from hub_worker.analysis.types import (
    CallToAnalyse,
    LeadState,
    Outcome,
    PipelineResult,
    StoredPromise,
)
from hub_worker.model_runner import CodexRunner, RunStatus

ORDER = ("callA", "callB", "callC", "callD")


def one(example_dir: Path, name: str = "callA", lead: LeadState | None = None, **kw: Any) -> PipelineResult:
    runner = kw.pop("runner", None) or StubRunner()
    deps = make_deps(example_dir, runner, **kw.pop("deps", {}))
    return analyse_batch([call(name, **kw)], lead or LeadState(LEAD), deps)


def everything(ws: WriteSet) -> str:
    """Every value in a write set as one string, to search for text that must not be there."""
    return json.dumps(asdict(ws), default=str)


# ------------------------------------------------------------------ a single call
class TestReadyCall:
    @pytest.fixture
    def result(self, example_dir: Path) -> tuple[PipelineResult, StubRunner]:
        runner = StubRunner(lambda block: section_1())
        deps = make_deps(example_dir, runner)
        c = CallToAnalyse("call-1", "tx-1", CALL_1_START, CALL_1, duration_ms=450_000, call_no=3)
        return analyse_batch([c], LeadState(LEAD), deps), runner

    def test_outcome_state_and_success_recorded(self, result: tuple[PipelineResult, StubRunner]) -> None:
        res, runner = result
        o = res.outcome_of("call-1")
        assert (o.outcome, o.reason, o.analysis_state, o.job_state) == (Outcome.READY, "ok", "ready", "done")
        assert runner.successes == 1
        assert res.pause is None and res.model_run is not None and res.model_run.status == "ok"
        assert [s.columns() for s in res.write_set.call_states] == [
            {"call_id": "call-1", "analysis_state": "ready", "state_changed_at": NOW}
        ]

    def test_items_carry_method_and_stable_ids(self, result: tuple[PipelineResult, StubRunner]) -> None:
        ws = result[0].write_set
        assert ws.replace_call_ids == ("call-1",)
        kinds = sorted((it.kind, it.source) for it in ws.lead_items)
        assert kinds == [
            ("gap", "stated"),
            ("motivation", "confirmed_summary"),
            ("objection", "stated"),
            ("pain", "stated"),
            ("question", "stated"),
        ]
        for it in ws.lead_items:
            assert it.method == "v6_call_low_test" and it.lead_id == LEAD and it.call_id == "call-1"
            assert it.item_id.startswith(f"call-1:{it.kind}:") and len(it.item_id.split(":")[2]) == 12
            assert it.call_started_at == CALL_1_START
        q = next(it for it in ws.lead_items if it.kind == "question")
        assert q.category is None and q.detail["answered"] is True
        conf = next(it for it in ws.lead_items if it.source == "confirmed_summary")
        assert conf.detail["speaker"] == "advisor" and conf.is_primary is False

    def test_stated_due_date_is_stored(self, result: tuple[PipelineResult, StubRunner]) -> None:
        (p,) = result[0].write_set.promises
        assert p.due_on == date(2026, 12, 7) and p.due_source == "stated"
        assert p.made_on == date(2026, 11, 30) and p.call_no == 3 and p.state == "open"
        assert p.promise_key.startswith("call-1:pr:") and len(p.promise_key) <= 80

    def test_objection_exchange_uses_the_cut_reply(self, result: tuple[PipelineResult, StubRunner]) -> None:
        ws = result[0].write_set
        (ex,) = ws.objection_exchanges
        obj = next(it for it in ws.lead_items if it.kind == "objection")
        assert ex.exchange_id == obj.item_id and ex.objection_theme == "OBJ_E01"
        assert ex.advisor_turn == (
            "We have an EMI option of 12,000 per month. Many people in your place joined and found roles."
        )
        assert ex.persona_code == "P91" and ex.advisor_reply_summary is None and ex.before_sale is True

    def test_persona_insight_and_call_rows(self, result: tuple[PipelineResult, StubRunner]) -> None:
        res = result[0]
        ws = res.write_set
        assert ws.lead_persona is not None and ws.lead_insight is not None
        assert ws.lead_persona.persona_code == "P91" and ws.lead_persona.changed_at == NOW
        assert ws.lead_persona.placement["method"] == "r_call"
        assert ws.lead_persona.placement["anchor"]["category"] == "PAIN_E01"
        assert ws.activity_events == () and res.persona_changed is False  # first placement, not a change
        card = ws.lead_insight.card
        assert [p["category"] for p in card["pains"]] == ["PAIN_E01"]
        assert card["motivations"] == []  # the confirmed summary is the advisor's words: kept off the card
        assert {q["field"] for q in card["pay_quotes"]} == {
            "ctc_current",
            "ctc_expected",
            "price_quoted",
            "monthly_emi",
            "discount",
            "discount_ask",
        }
        assert ws.lead_insight.source_calls == ("call-1",)
        assert ws.lead_insight.analysed_through == CALL_1_START and ws.lead_insight.analysed_at == NOW
        assert ws.lead_insight.placement["reason"].startswith("pain: pain PAIN_E01")
        (ca,) = ws.call_analysis
        assert (ca.version, ca.persona_before, ca.persona_after) == (1, None, "P91")
        assert ca.prompt_version.startswith("v6.2@") and ca.transcript_source == "bq_transcript"
        assert ca.checks["quote_pass_rate"] == 1.0 and ca.timings["batch_size"] == 1
        assert set(ca.card["item_ids"]) == {it.item_id for it in ws.lead_items}
        assert ca.card["next_step"]["callback_on"] == "2026-12-05"
        json.dumps([ca.card, ca.checks, ca.timings, ws.lead_insight.card, ws.lead_persona.placement])

    def test_columns_use_design_names(self, result: tuple[PipelineResult, StubRunner]) -> None:
        ws = result[0].write_set
        assert set(ws.promises[0].columns()) == {
            "lead_id", "promise_key", "made_by", "what", "quote", "call_id", "call_no", "minute",
            "made_on", "due_on", "due_source", "resolved_by_call_id", "state",
        }  # fmt: skip
        assert set(ws.objection_exchanges[0].columns()) == {
            "exchange_id", "lead_id", "call_id", "persona_code", "objection_theme", "lead_quote",
            "advisor_reply_summary", "advisor_turn", "outcome", "approach_code", "before_sale",
            "lead_enrolled",
        }  # fmt: skip
        assert ws.lead_insight is not None
        assert set(ws.lead_insight.columns()) == {
            "lead_id", "card", "placement", "model", "prompt_version", "taxonomy_version",
            "rules_version", "source_calls", "analysed_through", "analysed_at",
            # migration 20261207001300: why the lead has not enrolled
            "not_enrolled",
        }  # fmt: skip


def test_undated_promise_stores_no_due_date(example_dir: Path) -> None:
    res = one(example_dir, "callC")
    (p,) = res.write_set.promises
    assert p.due_on is None and p.due_source == "default_2_working_days"
    assert p.made_on == date(2026, 11, 25)


# ------------------------------------------------------------------ raw text never leaves
def test_raw_text_never_reaches_result_or_logs(example_dir: Path, caplog: pytest.LogCaptureFixture) -> None:
    secret_lines = (
        "Speaker Prospect [0:08:00.000]: Hi Zorblatt, my mail is zorblatt.qux@examplemail.com "
        "and my number is 9876543210."
    )
    text = TRANSCRIPTS["callA"] + secret_lines
    runner = StubRunner()
    with caplog.at_level(logging.DEBUG):
        res = one(example_dir, "callA", text=text, runner=runner)
    assert res.outcomes[0].outcome is Outcome.READY
    blob = everything(res.write_set) + repr(res) + caplog.text
    for raw in ("Zorblatt", "zorblatt.qux@examplemail.com", "9876543210", "reference alpha"):
        assert raw not in blob
    # the model saw masked text only
    assert "Zorblatt" not in runner.prompts[0] and "[EMAIL]" in runner.prompts[0]
    assert "transcript_text" not in repr(call("callA"))


# ------------------------------------------------------------------ outcomes before the model
@pytest.mark.parametrize(
    ("kw", "outcome", "reason", "state"),
    [
        ({"text": None}, Outcome.NO_TRANSCRIPT, "empty_transcript", "no_transcript"),
        ({"text": "   \n  "}, Outcome.NO_TRANSCRIPT, "empty_transcript", "no_transcript"),
        ({"text": "Speaker Prospect [0:00:01.000]: call me later."}, Outcome.NOT_ELIGIBLE, "under_min_chars",
         "not_eligible"),
    ],
)  # fmt: skip
def test_no_model_run_for_unusable_text(
    example_dir: Path, kw: dict[str, Any], outcome: Outcome, reason: str, state: str
) -> None:
    runner = StubRunner()
    res = one(example_dir, runner=runner, **kw)
    o = res.outcomes[0]
    assert (o.outcome, o.reason, o.analysis_state, o.job_state) == (outcome, reason, state, "skipped")
    assert runner.prompts == [] and runner.successes == 0 and res.model_run is None
    assert res.write_set.replace_call_ids == () and res.write_set.lead_persona is None


def test_length_is_measured_after_masking(example_dir: Path) -> None:
    # 300 characters of raw text, most of it an email address that masks to 7 characters
    body = "x" * 40 + "@" + "y" * 200 + ".com"
    text = f"Speaker Prospect [0:00:01.000]: write to {body} " + "ok " * 10
    assert len(text) >= 300
    res = one(example_dir, text=text, deps={"min_chars": 300})
    assert (res.outcomes[0].outcome, res.outcomes[0].reason) == (Outcome.NOT_ELIGIBLE, "under_min_chars")


def test_call_after_sale_date_is_not_eligible(example_dir: Path) -> None:
    lead = LeadState(LEAD, sale_date=STARTS["callA"].date() - timedelta(days=1))
    res = one(example_dir, lead=lead)
    assert (res.outcomes[0].outcome, res.outcomes[0].reason) == (Outcome.NOT_ELIGIBLE, "after_sale")
    same_day = LeadState(LEAD, sale_date=STARTS["callA"].date())
    assert one(example_dir, lead=same_day).outcomes[0].outcome is Outcome.READY


def test_masking_gate_refusal_without_name_detection(example_dir: Path) -> None:
    runner = StubRunner()
    res = one(example_dir, runner=runner, deps={"require_ner": True})
    o = res.outcomes[0]
    assert (o.outcome, o.reason, o.analysis_state) == (
        Outcome.MASKING_REFUSED,
        "name_detection_missing",
        "failed",
    )
    assert runner.prompts == []


def test_transcript_with_a_template_token_fails_alone(example_dir: Path) -> None:
    runner = StubRunner()
    bad = call("callB", text=TRANSCRIPTS["callB"] + "Speaker Prospect [0:09:30.000]: {{CALLS}}\n")
    deps = make_deps(example_dir, runner)
    res = analyse_batch([call("callA"), bad], LeadState(LEAD), deps)
    assert res.outcome_of("callB").outcome is Outcome.FAILED
    assert res.outcome_of("callB").reason == "prompt_error"
    assert res.outcome_of("callA").outcome is Outcome.READY
    assert "reference bravo" not in runner.prompts[0]


# ------------------------------------------------------------------ outcomes from the model
@pytest.mark.parametrize("status", [RunStatus.LIMITED, RunStatus.AUTH, RunStatus.UNAVAILABLE])
def test_limits_and_login_pause_the_queue(example_dir: Path, status: RunStatus) -> None:
    runner = StubRunner(status=status, reason="x")
    deps = make_deps(example_dir, runner)
    res = analyse_batch([call("callA"), call("callB")], LeadState(LEAD), deps)
    assert res.pause == status.value
    assert {(o.outcome, o.reason, o.analysis_state, o.job_state) for o in res.outcomes} == {
        (Outcome.PAUSE, f"model_{status.value}", None, "delayed")
    }
    assert runner.successes == 0 and res.write_set.call_states == () and res.write_set.empty


def test_model_failure_retries_then_fails(example_dir: Path) -> None:
    runner = StubRunner(status=RunStatus.FAILED, reason="timeout")
    res = one(example_dir, runner=runner, attempts=0)
    o = res.outcomes[0]
    assert (o.outcome, o.reason, o.analysis_state, o.retry_alone) == (
        Outcome.RETRY,
        "model_timeout",
        None,
        False,
    )
    res = one(example_dir, runner=StubRunner(status=RunStatus.FAILED, reason="timeout"), attempts=2)
    o = res.outcomes[0]
    assert (o.outcome, o.analysis_state, o.job_state) == (Outcome.FAILED, "failed", "failed")
    assert res.pause is None


def test_unreadable_answer_is_retried_and_not_counted_as_success(example_dir: Path) -> None:
    runner = StubRunner(raw="not json at all")
    res = one(example_dir, runner=runner)
    assert (res.outcomes[0].outcome, res.outcomes[0].reason) == (Outcome.RETRY, "answer_rejected")
    assert res.outcomes[0].retry_alone is True and runner.successes == 0
    assert res.write_set.replace_call_ids == ()


def test_a_rejected_section_does_not_block_the_rest_of_the_batch(example_dir: Path) -> None:
    def answers(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None and "reference bravo" in block:
            s["pain_points"][0]["minute"] = "one"  # fails the schema
        return s

    runner = StubRunner(answers)
    deps = make_deps(example_dir, runner)
    res = analyse_batch([call("callA"), call("callB", attempts=2)], LeadState(LEAD), deps)
    assert res.outcome_of("callA").outcome is Outcome.READY
    assert res.outcome_of("callB").outcome is Outcome.FAILED  # third attempt used up
    assert runner.successes == 1
    assert res.write_set.replace_call_ids == ("callA",)
    assert {it.call_id for it in res.write_set.lead_items} == {"callA"}
    assert [s.columns()["analysis_state"] for s in res.write_set.call_states] == ["ready", "failed"]


# ------------------------------------------------------------------ the real runner, with the fake CLI
@pytest.mark.parametrize(
    ("mode", "outcome", "pause"),
    [("ok", Outcome.READY, None), ("limit", Outcome.PAUSE, "limited"), ("auth", Outcome.PAUSE, "auth"),
     ("garbage", Outcome.RETRY, None), ("crash", Outcome.RETRY, None)],
)  # fmt: skip
def test_with_codex_runner_and_fake_cli(
    example_dir: Path,
    fake_settings: Any,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    outcome: Outcome,
    pause: str | None,
) -> None:
    monkeypatch.setenv("FAKE_CODEX_MODE", mode)
    monkeypatch.setenv("FAKE_CODEX_REPLY", answer(section_1()))
    runner = CodexRunner(fake_settings(HUB_CODEX_MAX_ATTEMPTS=1), sleep=lambda s: None)
    deps = make_deps(example_dir, runner)
    c = CallToAnalyse("call-1", "tx-1", CALL_1_START, CALL_1)
    res = analyse_batch([c], LeadState(LEAD), deps)
    assert res.outcomes[0].outcome is outcome and res.pause == pause
    assert (runner.last_success_at is not None) == (outcome is Outcome.READY)


def test_missing_cli_pauses(example_dir: Path, settings: Any) -> None:
    runner = CodexRunner(settings, sleep=lambda s: None)  # the conftest points it at a missing file
    res = analyse_batch(
        [CallToAnalyse("call-1", "tx-1", CALL_1_START, CALL_1)],
        LeadState(LEAD),
        make_deps(example_dir, runner),
    )
    assert res.pause == "unavailable" and res.outcomes[0].outcome is Outcome.PAUSE


# ------------------------------------------------------------------ lead context and promises
def test_stored_group_code_is_not_passed_as_persona(example_dir: Path) -> None:
    runner = StubRunner()
    lead = LeadState(LEAD, persona_code="PROV", anchor_category="PAIN_E01", persona_changed_at=NOW)
    res = one(example_dir, lead=lead, runner=runner)
    assert res.outcomes[0].outcome is Outcome.READY
    assert "current persona: none yet" in runner.prompts[0]


def test_approved_persona_and_anchor_are_passed(example_dir: Path) -> None:
    runner = StubRunner()
    lead = LeadState(LEAD, persona_code="P92", anchor_category="PAIN_E02", persona_changed_at=NOW)
    one(example_dir, "callB", lead=lead, runner=runner)
    assert "current persona: P92 (anchor PAIN_E02)" in runner.prompts[0]


def _promise(
    key: str, started_name: str | None, made_on: date, what: str = "send the fee plan"
) -> StoredPromise:
    return StoredPromise(key, "advisor", what, made_on, None, STARTS[started_name] if started_name else None)


@pytest.mark.parametrize(("status", "state"), [("delivered", "kept_in_call"), ("replaced", "superseded")])
def test_update_closes_an_earlier_promise_by_key(example_dir: Path, status: str, state: str) -> None:
    def answers(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None and s["promise_updates"]:
            s["promise_updates"][0]["status"] = status
        return s

    lead = LeadState(LEAD, open_promises=(_promise("callC:pr:abc", "callC", date(2026, 11, 25)),))
    res = one(example_dir, "callD", lead=lead, runner=StubRunner(answers))
    (r,) = res.write_set.promise_resolutions
    assert r.columns() == {
        "lead_id": LEAD, "promise_key": "callC:pr:abc", "state": state, "resolved_by_call_id": "callD",
    }  # fmt: skip
    assert res.write_set.call_analysis[0].card["promise_updates"][0]["promise_key"] == "callC:pr:abc"


def test_still_open_update_changes_nothing(example_dir: Path) -> None:
    def answers(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None and s["promise_updates"]:
            s["promise_updates"][0].update(status="still_open", quote=None, minute=None)
        return s

    lead = LeadState(LEAD, open_promises=(_promise("callC:pr:abc", "callC", date(2026, 11, 25)),))
    res = one(example_dir, "callD", lead=lead, runner=StubRunner(answers))
    assert res.write_set.promise_resolutions == ()


def test_only_promises_made_before_the_call_are_offered(example_dir: Path) -> None:
    runner = StubRunner()
    lead = LeadState(
        LEAD,
        open_promises=(
            _promise("callC:pr:later", "callC", date(2026, 11, 25), "send the later brochure"),
            _promise("old:pr:1", None, date(2026, 11, 20), "send the old brochure"),
            _promise("same:pr:1", None, STARTS["callB"].date(), "send the same day brochure"),
        ),
    )
    one(example_dir, "callB", lead=lead, runner=runner)
    prompt = runner.prompts[0]
    assert "PR-1 · made by advisor on 2026-11-20: send the old brochure" in prompt
    assert "later brochure" not in prompt and "same day brochure" not in prompt
    assert "PR-2" not in prompt


def test_unsafe_context_text_is_left_out_and_counted(example_dir: Path) -> None:
    runner = StubRunner()
    lead = LeadState(
        LEAD, open_promises=(_promise("old:pr:1", "callA", date(2026, 11, 23), "call 9876543210"),)
    )
    res = one(example_dir, "callB", lead=lead, runner=runner)
    assert "9876543210" not in runner.prompts[0] and "open promises: none" in runner.prompts[0]
    assert res.write_set.call_analysis[0].checks["context_dropped"] == 1


def test_the_digest_lists_the_other_calls_in_start_order(example_dir: Path) -> None:
    # replaces "the previous summary is the latest earlier call": the lead digest now lists every
    # other analysed call (earlier and later) with its number by start time and its date
    store = MemoryStore()
    runner = StubRunner()
    deps = make_deps(example_dir, runner)
    for name in ("callA", "callC"):
        store.apply(analyse_batch([call(name)], store.lead_state(), deps).write_set)
    analyse_batch([call("callB")], store.lead_state(), deps)
    prompt = runner.prompts[-1]
    a = prompt.index("call 1 · 2026-11-23: Call A with the lead.")
    c = prompt.index("call 3 · 2026-11-25: Call C with the lead.")
    assert a < c and "this call: call 2 of 3 read for this lead, by start time" in prompt
    assert "previous call summary" not in prompt


# ------------------------------------------------------------------ persona change
def test_persona_change_writes_an_activity_event(example_dir: Path) -> None:
    store = MemoryStore()
    deps = make_deps(example_dir, StubRunner())
    for name in ("callA", "callB", "callC"):
        res = analyse_batch([call(name)], store.lead_state(), deps)
        assert res.write_set.activity_events == ()
        store.apply(res.write_set)
    assert store.persona is not None and store.persona.persona_code == "P92"
    first_changed_at = store.persona.changed_at
    later = make_deps(example_dir, StubRunner(), now=NOW + timedelta(hours=1))
    res = analyse_batch([call("callD")], store.lead_state(), later)
    assert res.persona_changed is True
    (ev,) = res.write_set.activity_events
    assert (ev.source, ev.source_id, ev.kind) == ("persona_hub", "persona_change:callD", "persona_change")
    assert ev.title == "Persona changed from P92 to P93 after call 4"
    assert (
        ev.detail["from"] == "P92" and ev.detail["to"] == "P93" and ev.occurred_at == NOW + timedelta(hours=1)
    )
    assert res.write_set.lead_persona is not None
    assert res.write_set.lead_persona.changed_at == NOW + timedelta(hours=1) != first_changed_at
    assert res.write_set.call_analysis[0].persona_before == "P92"


def test_unchanged_persona_keeps_its_changed_at(example_dir: Path) -> None:
    store = MemoryStore()
    store.apply(
        analyse_batch([call("callA")], store.lead_state(), make_deps(example_dir, StubRunner())).write_set
    )
    later = make_deps(example_dir, StubRunner(), now=NOW + timedelta(days=1))
    res = analyse_batch([call("callB")], store.lead_state(), later)
    assert res.write_set.lead_persona is not None
    assert res.write_set.lead_persona.changed_at == NOW and res.write_set.activity_events == ()


# ------------------------------------------------------------------ idempotency and re-reads
def test_same_inputs_give_the_same_write_set(example_dir: Path) -> None:
    store = MemoryStore()
    deps = make_deps(example_dir, StubRunner())
    store.apply(analyse_batch([call("callA")], store.lead_state(), deps).write_set)
    state = store.lead_state()
    first = analyse_batch([call("callB"), call("callC")], state, deps).write_set
    second = analyse_batch([call("callB"), call("callC")], state, deps).write_set
    assert first == second
    store.apply(first)
    snapshot = (store.item_rows(), dict(store.promises), dict(store.exchanges), store.persona)
    store.apply(second)
    assert (store.item_rows(), dict(store.promises), dict(store.exchanges), store.persona) == snapshot


def test_a_re_read_call_replaces_its_items_and_keeps_marked_promises(example_dir: Path) -> None:
    store = MemoryStore()
    deps = make_deps(example_dir, StubRunner())
    store.apply(analyse_batch([call("callC")], store.lead_state(), deps).write_set)
    (key,) = store.promises
    store.marks[key] = "sent"

    def reread(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        assert s is not None
        s["pain_points"] = [dict(s["pain_points"][0], quote="Still the same", category="PAIN_E09")]
        return s

    res = analyse_batch(
        [call("callC", analysis_version=2)], store.lead_state(), make_deps(example_dir, StubRunner(reread))
    )
    store.apply(res.write_set)
    pains = [it for it in store.items.values() if it.kind == "pain"]
    assert [(it.category, it.quote) for it in pains] == [("PAIN_E09", "Still the same")]
    assert list(store.promises) == [key] and store.marks == {key: "sent"}
    assert {k[1] for k in store.analyses} == {1, 2}


def test_internal_faults_carry_no_data(example_dir: Path) -> None:
    class Exploding:
        def mask(self, text: str) -> Any:
            raise ValueError(f"cannot handle {text}")

    deps = make_deps(example_dir, StubRunner(), masker=Exploding())
    with pytest.raises(PipelineError) as info:
        analyse_batch([call("callA")], LeadState(LEAD), deps)
    assert "reference alpha" not in str(info.value) and info.value.__suppress_context__


def test_batch_rules(example_dir: Path) -> None:
    deps = make_deps(example_dir, StubRunner())
    with pytest.raises(ValueError, match="1 to 3"):
        analyse_batch([], LeadState(LEAD), deps)
    with pytest.raises(ValueError, match="twice"):
        analyse_batch([call("callA"), call("callA")], LeadState(LEAD), deps)
    with pytest.raises(ValueError, match="call_id"):
        CallToAnalyse("bad id!", "t", STARTS["callA"], "x")
    with pytest.raises(ValueError, match="changed_at"):
        LeadState(LEAD, persona_code="P91")


# ------------------------------------------------------------------ order independence (design 7.7)
def _groupings(order: tuple[str, ...]) -> list[list[list[str]]]:
    """Every way to cut `order` into consecutive batches of 1 to 3 calls."""
    out: list[list[list[str]]] = []

    def cut(rest: tuple[str, ...], acc: list[list[str]]) -> None:
        if not rest:
            out.append(acc)
            return
        for n in range(1, min(3, len(rest)) + 1):
            cut(rest[n:], [*acc, list(rest[:n])])

    cut(order, [])
    return out


def _final(example_dir: Path, batches: list[list[str]]) -> tuple[Any, ...]:
    store = MemoryStore()
    deps = make_deps(example_dir, StubRunner())
    for batch in batches:
        res = analyse_batch([call(n) for n in batch], store.lead_state(), deps)
        assert {o.outcome for o in res.outcomes} == {Outcome.READY}
        store.apply(res.write_set)
    assert store.persona is not None and store.insight is not None
    persona = (store.persona.persona_code, store.persona.persona_suggested, store.persona.placement)
    return persona, store.item_rows(), store.insight.card, store.insight.source_calls


def test_final_persona_and_items_do_not_depend_on_order_or_grouping(example_dir: Path) -> None:
    reference = _final(example_dir, [[n] for n in ORDER])
    assert reference[0][0] == "P93"
    runs = 0
    for order in itertools.permutations(ORDER):
        for batches in _groupings(order):
            assert _final(example_dir, batches) == reference, batches
            runs += 1
    assert runs == 24 * 7


def test_a_late_call_between_earlier_ones_gives_the_same_result(example_dir: Path) -> None:
    reference = _final(example_dir, [["callA", "callB", "callC"], ["callD"]])
    assert _final(example_dir, [["callD", "callA"], ["callC"], ["callB"]]) == reference


def test_a_repeated_item_is_kept_once_with_its_primary_flag(example_dir: Path) -> None:
    def answers(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None:
            first = dict(s["pain_points"][0], is_primary=False)
            s["pain_points"] = [first, dict(first, is_primary=True)]
        return s

    res = one(example_dir, "callB", runner=StubRunner(answers))
    pains = [it for it in res.write_set.lead_items if it.kind == "pain"]
    assert len(pains) == 1 and pains[0].is_primary is True
    assert res.write_set.call_analysis[0].checks["duplicate_items_dropped"] == 1


# ------------------------------------------------------------------ skill gaps the model assessed
def _with_assessed(block: str) -> dict[str, Any] | None:
    """The default answers, plus a skill gap the model assessed on calls A and B (lead lines)."""
    s = default_answer(block)
    if s is not None and "reference alpha" in block:
        s["skill_gaps"] = [gap("it worries me a lot", "ai_assessed", primary=True)]
    if s is not None and "reference bravo" in block:
        s["skill_gaps"] = [
            gap("there is no ladder above me", "ai_assessed"),
            gap("there is no ladder above me", "ai_assessed", "medium", category="none"),
        ]
    return s


def _all_four(example_dir: Path, answer_for: Any) -> tuple[MemoryStore, StubRunner]:
    store = MemoryStore()
    runner = StubRunner(answer_for)
    deps = make_deps(example_dir, runner)
    for name in ORDER:
        store.apply(analyse_batch([call(name)], store.lead_state(), deps).write_set)
    return store, runner


def test_an_assessed_gap_is_its_own_source_with_its_confidence(example_dir: Path) -> None:
    res = one(example_dir, "callB", runner=StubRunner(_with_assessed))
    (g,) = [it for it in res.write_set.lead_items if it.kind == "gap"]
    assert g.source == "ai_assessed" and g.category == "GAP_E01" and g.quote == "there is no ladder above me"
    assert g.detail == {"speaker": "lead", "gap_source": "ai_assessed", "confidence": "high"}
    assert g.item_id.startswith("callB:gap:")
    checks = res.write_set.call_analysis[0].checks
    assert checks["gap_ai_kept"] == 1 and checks["gap_ai_dropped_medium"] == 1
    assert res.write_set.lead_insight is not None and res.write_set.lead_insight.card["gaps"] == []


def test_assessed_gaps_change_nothing_but_their_own_rows(example_dir: Path) -> None:
    plain, plain_runner = _all_four(example_dir, default_answer)
    assessed, assessed_runner = _all_four(example_dir, _with_assessed)
    assert plain.persona is not None and assessed.persona is not None
    assert assessed.persona.persona_code == plain.persona.persona_code == "P93"
    assert assessed.persona.placement == plain.persona.placement  # the persona rule never saw them
    assert plain.insight is not None and assessed.insight is not None
    assert assessed.insight.card == plain.insight.card  # nor the card's lists of what the lead said
    assert assessed.exchanges == plain.exchanges
    assert assessed_runner.prompts == plain_runner.prompts  # nor the lead digest sent to the model
    extra = [it for key, it in assessed.items.items() if key not in plain.items]
    assert sorted((it.call_id, it.source, it.is_primary) for it in extra) == [
        ("callA", "ai_assessed", True),
        ("callB", "ai_assessed", False),
    ]
    assert {k: v for k, v in assessed.items.items() if k in plain.items} == plain.items


@pytest.mark.parametrize("assessed_first", [True, False])
def test_the_same_gap_said_and_assessed_is_kept_once_as_said(example_dir: Path, assessed_first: bool) -> None:
    def answers(block: str) -> dict[str, Any] | None:
        s = default_answer(block)
        if s is not None:
            said = gap("there is no ladder above me", "self_stated")
            guessed = gap("there is no ladder above me", "ai_assessed", primary=True)
            s["skill_gaps"] = [guessed, said] if assessed_first else [said, guessed]
        return s

    res = one(example_dir, "callB", runner=StubRunner(answers))
    (g,) = [it for it in res.write_set.lead_items if it.kind == "gap"]
    assert (g.source, g.detail["gap_source"], g.is_primary) == ("stated", "self_stated", True)
    assert "confidence" not in g.detail
    assert res.write_set.call_analysis[0].checks["duplicate_items_dropped"] == 1
