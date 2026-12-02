"""A lead read call by call through the production pipeline with the stub model runner: the same
results as production applying each write set in turn, masked text only, a usage limit drops the
lead, a rejected answer is retried, batches of calls. Invented calls (the pipeline fixtures)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pipeline_fixtures import LEAD, STARTS, TRANSCRIPTS, MemoryStore, StubRunner, call, make_deps

from hub_worker.analysis.pipeline import analyse_batch
from hub_worker.masking import Masker, MaskWords
from hub_worker.model_runner import RunResult, RunStatus
from hub_worker.quality.baseline import LeadPlan, PlannedCall
from hub_worker.quality.folder import dumps
from hub_worker.quality.replay import LeadReplay
from hub_worker.quality.shadow import RecordingMasker, read_lead

ORDER = ("callA", "callB", "callC", "callD")
EMAIL = "someone.invented@example.test"


def plan(names=ORDER) -> LeadPlan:
    calls = tuple(PlannedCall(n, STARTS[n], 600_000, i + 1, f"t-{n}") for i, n in enumerate(names))
    return LeadPlan(LEAD, calls, False, None, None)


def setup(example_dir, runner=None) -> tuple[Any, RecordingMasker, Any]:
    masker = RecordingMasker(Masker(MaskWords.load(example_dir)))
    runner = runner or StubRunner()
    return make_deps(example_dir, runner, masker=masker), masker, runner


def ids(names=ORDER) -> dict[str, str]:
    return {n: f"t-{n}" for n in names}


def test_reads_every_call_in_order_like_production(example_dir):
    deps, masker, runner = setup(example_dir)
    read = read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker, meta={"arm": "A"})
    assert read.complete and read.pause is None
    r = read.record
    assert r is not None
    assert [c["outcome"] for c in r["calls"]] == ["ready"] * 4
    assert len(runner.prompts) == 4 and len(r["runs"]) == 4  # one model run per call
    assert r["tokens"]["input_tokens"] == 4000 and r["tokens"]["output_tokens"] == 800
    assert r["arm"] == "A" and r["batch_size"] == 1 and r["ready_calls"] == 4

    # production: the same pipeline, each write set applied to the stored state before the next call
    store = MemoryStore()
    prod = StubRunner()
    for name in ORDER:
        result = analyse_batch([call(name)], store.lead_state(), make_deps(example_dir, prod))
        store.apply(result.write_set)
    assert store.persona is not None
    assert r["final"]["persona_code"] == store.persona.persona_code == "P93"
    assert [c["persona_after"] for c in r["calls"]] == [store.analyses[(n, 1)].persona_after for n in ORDER]
    # the promise made on call C and kept on call D, as production records it
    c, d = r["calls"][2], r["calls"][3]
    assert len(c["promises"]) == 1
    assert d["resolutions"] == [
        {
            "lead_id": LEAD,
            "promise_key": c["promises"][0]["promise_key"],
            "state": "kept_in_call",
            "resolved_by_call_id": "callD",
        }
    ]
    assert [it["item_id"] for it in d["items"]] == [
        it.item_id for it in store.items.values() if it.call_id == "callD"
    ]
    # the prompts the model saw are the prompts production built
    assert runner.prompts == prod.prompts


def test_only_masked_text_is_kept(example_dir):
    deps, masker, _ = setup(example_dir)
    texts = dict(TRANSCRIPTS)
    texts["callB"] = texts["callB"].replace("A friend of mine", f"Mail me at {EMAIL}. A friend of mine")
    read = read_lead(plan(), texts, ids(), deps, masker)
    assert read.record is not None
    dumped = dumps(read.record)
    assert EMAIL not in dumped
    b = read.record["calls"][1]
    assert b["masked_text"] is not None and EMAIL not in b["masked_text"]
    assert b["mask_counts"].get("EMAIL") == 1
    assert masker.masked_for(texts["callB"]) is None  # nothing kept after the lead


def test_a_call_without_text_is_recorded_and_not_read(example_dir):
    deps, masker, runner = setup(example_dir)
    texts = {n: TRANSCRIPTS[n] for n in ("callA", "callC", "callD")}
    read = read_lead(plan(), texts, ids(), deps, masker)
    assert read.record is not None
    b = read.record["calls"][1]
    assert (b["outcome"], b["reason"], b["attempts"]) == ("no_transcript", "transcript_not_found", 0)
    assert len(runner.prompts) == 3


def test_a_usage_limit_drops_the_lead(example_dir):
    deps, masker, _ = setup(example_dir, StubRunner(status=RunStatus.LIMITED, reason="usage_limit"))
    read = read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker)
    assert not read.complete and read.pause == "limited" and read.record is None
    assert len(read.runs) == 1


class FlakyRunner(StubRunner):
    """Answers nonsense on the given run numbers (1-based), else like the stub."""

    def __init__(self, bad: set[int]) -> None:
        super().__init__()
        self.bad = bad

    def run(self, prompt: str) -> RunResult:
        if len(self.prompts) + 1 in self.bad:
            self.prompts.append(prompt)
            return RunResult(RunStatus.OK, "not an answer", {"input_tokens": 5}, 1, 0.1, "ok")
        return super().run(prompt)


def test_a_rejected_answer_is_retried_at_once_and_failed_after_the_attempts(example_dir):
    deps, masker, runner = setup(example_dir, FlakyRunner({1}))
    read = read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker)
    assert read.record is not None
    a = read.record["calls"][0]
    assert (a["outcome"], a["attempts"]) == ("ready", 2)
    assert len(runner.prompts) == 5
    deps, masker, runner = setup(example_dir, FlakyRunner({1, 2, 3}))
    read = read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker)
    assert read.record is not None
    a = read.record["calls"][0]
    assert (a["outcome"], a["reason"], a["attempts"]) == ("failed", "answer_rejected", 3)
    assert [c["outcome"] for c in read.record["calls"][1:]] == ["ready"] * 3


def test_batches_of_calls_use_fewer_model_runs_and_the_same_rule(example_dir):
    deps, masker, runner = setup(example_dir)
    read = read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker, batch_size=3)
    assert read.record is not None
    assert len(runner.prompts) == 2
    assert read.record["calls"][0]["batch"] == ["callA", "callB", "callC"]
    assert read.record["calls"][3]["batch"] == ["callD"]
    assert read.record["final"]["persona_code"] == "P93"
    with pytest.raises(ValueError, match="batch_size"):
        read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, masker, batch_size=4)


def test_the_pipeline_must_mask_through_the_recorder(example_dir):
    deps = make_deps(example_dir, StubRunner())
    with pytest.raises(ValueError, match="recording masker"):
        read_lead(plan(), dict(TRANSCRIPTS), ids(), deps, RecordingMasker(deps.masker))


def test_replay_state_matches_the_in_memory_store_of_the_pipeline_tests(example_dir):
    store = MemoryStore()
    replay = LeadReplay(LEAD, call_starts=STARTS)
    runner = StubRunner()
    for name in ORDER:
        result = analyse_batch([call(name)], replay.state(), make_deps(example_dir, runner))
        store.apply(result.write_set)
        replay.apply(result.write_set)
        mine, theirs = replay.state(), store.lead_state()
        assert sorted(mine.items, key=lambda i: i.item_id) == sorted(theirs.items, key=lambda i: i.item_id)
        assert sorted(mine.open_promises, key=lambda p: p.promise_key) == sorted(
            theirs.open_promises, key=lambda p: p.promise_key
        )
        assert [p.call_id for p in mine.prior_calls] == sorted(p.call_id for p in theirs.prior_calls)
        assert (mine.persona_code, mine.anchor_category) == (theirs.persona_code, theirs.anchor_category)
        assert mine.previous_card == json.loads(json.dumps(theirs.previous_card))
    with pytest.raises(ValueError, match="another lead"):
        replay.apply(type(result.write_set)(lead_id="L999"))
