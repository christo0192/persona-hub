"""The weekly audit's picking and comparing, and the quality settings, without a database.
Invented ids and codes only."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pipeline_fixtures import LEAD, MemoryStore, StubRunner, call, make_deps

from hub_worker.analysis.pipeline import analyse_batch
from hub_worker.config import ConfigError
from hub_worker.quality.audit import AuditCall, compare, match_promises, pick_calls, week_of
from hub_worker.quality.sample import rank
from hub_worker.quality.settings import (
    AuditSettings,
    load_audit_settings,
    load_gate_settings,
    load_pass_marks,
    parse_window,
)
from hub_worker.sources.transcripts import TranscriptKey
from hub_worker.workdays import IST

T = datetime(2026, 12, 2, 18, 0, tzinfo=UTC)


def cand(call_id: str, stratum: str) -> AuditCall:
    return AuditCall(call_id, f"L-{call_id}", 1, stratum, T, 600_000, 1, TranscriptKey(call_id, "t", "L", T))


def test_calls_are_picked_in_turn_across_strata_by_hash():
    cands = [cand(f"a{i}", "P91") for i in range(10)] + [cand(f"b{i}", "P92") for i in range(2)]
    cands += [cand(f"c{i}", "NONE") for i in range(5)]
    picked = pick_calls(cands, 9, "week-1")
    strata = [c.stratum for c in picked]
    assert strata[:3] == ["NONE", "P91", "P92"]  # in turn, strata by code
    # rounds: NONE P91 P92 | NONE P91 P92 | NONE P91 | NONE
    assert strata.count("P92") == 2 and strata.count("P91") == 3 and strata.count("NONE") == 4
    p91 = [c.call_id for c in picked if c.stratum == "P91"]
    assert p91 == sorted((f"a{i}" for i in range(10)), key=lambda x: rank("week-1", x))[:3]
    assert pick_calls(cands, 9, "week-1") == picked
    assert pick_calls(cands, 9, "week-2") != picked
    assert len(pick_calls(cands, 100, "w")) == len(cands)
    assert pick_calls([], 5, "w") == []


def test_promises_match_by_maker_and_overlapping_quote_once_each():
    stored = [("advisor", "I will send you the fee plan in writing."), ("lead", "I will call you back")]
    reread = [
        ("advisor", "send you the fee plan"),
        ("advisor", "send you the fee plan"),
        ("advisor", "call you back"),
    ]
    assert match_promises(stored, reread) == 1
    assert match_promises([], reread) == 0
    assert match_promises(stored, [("lead", "I will  CALL you back today")]) == 1


def test_compare_counts_codes_only(example_dir):
    store = MemoryStore()
    runner = StubRunner()
    for name in ("callA", "callB", "callC"):
        store.apply(analyse_batch([call(name)], store.lead_state(), make_deps(example_dir, runner)).write_set)
    state = store.lead_state()
    result = analyse_batch([call("callA")], state, make_deps(example_dir, runner))
    stored_promises = [(p.made_by, p.quote) for p in store.promises.values() if p.call_id == "callA"]
    got = compare(state, result.write_set, "callA", stored_promises)
    assert got == {
        # PAIN_E02 (1 call + primary) ties PAIN_E03 (2 calls); the earlier call wins: P92
        "persona_stored": "P92",
        "persona_reread": "P92",
        "persona_agrees": True,
        "objections_stored": 1,
        "objections_reread": 1,
        "objections_matched": 1,
        "promises_stored": 0,
        "promises_reread": 0,
        "promises_matched": 0,
        "quotes_checked": got["quotes_checked"],
        "quotes_passed": got["quotes_passed"],
    }
    assert got["quotes_checked"] >= 2 and got["quotes_passed"] == got["quotes_checked"]
    assert all(isinstance(v, int | bool | str) for v in got.values())  # no text beyond codes
    assert LEAD not in got.values()


def test_week_of_is_the_monday_in_ist():
    assert week_of(datetime(2026, 12, 6, 20, 0, tzinfo=UTC)).isoformat() == "2026-12-07"  # Monday 01:30 IST
    assert week_of(datetime(2026, 12, 6, 12, 0, tzinfo=UTC)).isoformat() == "2026-11-30"


def test_quality_settings():
    a = load_audit_settings({})
    assert a == AuditSettings() and a.enabled is False and a.calls == 40 and a.effort == "high"
    on = load_audit_settings({"HUB_QUALITY_AUDIT": "true", "HUB_QUALITY_AUDIT_CALLS": "10"})
    assert on.enabled and on.calls == 10
    with pytest.raises(ConfigError, match="HUB_QUALITY_AUDIT_EFFORT"):
        load_audit_settings({"HUB_QUALITY_AUDIT_EFFORT": "huge"})
    marks = load_pass_marks({"HUB_GATE_MARK_PERSONA_AGREEMENT": "0.8"})
    assert marks.persona_agreement == 0.8 and marks.quote_pass == 0.97
    with pytest.raises(ConfigError, match="HUB_GATE_MARK_SPEAKER"):
        load_pass_marks({"HUB_GATE_MARK_SPEAKER": "1.5"})
    gate = load_gate_settings({})
    assert (gate.effort_a, gate.effort_b, gate.window.text()) == ("low", "high", "22:30-07:30")


def test_the_night_window_may_cross_midnight():
    w = parse_window("22:30-07:30")

    def at(h: int, m: int) -> datetime:
        return datetime(2026, 12, 2, h, m, tzinfo=IST)

    assert w.is_open(at(23, 0)) and w.is_open(at(3, 0)) and w.is_open(at(22, 30))
    assert not w.is_open(at(7, 30)) and not w.is_open(at(12, 0))
    day = parse_window("09:00-17:00")
    assert day.is_open(at(9, 0)) and not day.is_open(at(17, 0))
    for bad in ("9-17", "22:30-22:30", "25:00-01:00"):
        with pytest.raises(ConfigError):
            parse_window(bad)


def test_the_replay_tools_pick_a_calls_transcript_as_the_poller_does() -> None:
    """detect_keys ranks with the poller's rule (hub_worker.captions.ids.rank): a real id beats a
    caption row of the call whatever the times; among caption rows the newest wins."""
    from datetime import timedelta

    from hub_worker.captions.ids import caption_id
    from hub_worker.quality.baseline import detect_keys
    from hub_worker.sources.memory import InMemoryTranscriptSource
    from hub_worker.sources.transcripts import TranscriptRow

    src = InMemoryTranscriptSource(captions_mode="on")
    src.add(TranscriptRow("c1", "t-real", "L1", "completed", T - timedelta(hours=5), T))
    src.add(TranscriptRow("c1", None, "L1", "completed", T, T), "x")  # type: ignore[arg-type]
    src.add(TranscriptRow("c2", None, "L1", "completed", T - timedelta(hours=2), T), "x")  # type: ignore[arg-type]
    src.add(TranscriptRow("c2", None, "L1", "completed", T - timedelta(hours=1), T), "x")  # type: ignore[arg-type]
    keys = detect_keys(src, {"c1": ("L1", T), "c2": ("L1", T)})
    assert keys["c1"].transcript_id == "t-real"
    assert keys["c2"].transcript_id == caption_id("c2", T - timedelta(hours=1))
