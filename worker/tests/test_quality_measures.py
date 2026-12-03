"""The gate's measures on small invented cases with known answers, ties and empty strata
included, and the report built from a run folder. Personas P91 to P94; every id is invented."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hub_worker.quality import measures as m
from hub_worker.quality.folder import SAMPLE_FORMAT, RunFolder, write_json
from hub_worker.quality.report import IF_FAILS, build_report, code_measures, render_markdown, write_report
from hub_worker.quality.settings import PassMarks


def item(call_id, kind, category, *, minute=1.0, item_id=None, outcome=None, source="stated", quote="q"):
    detail = {} if outcome is None else {"outcome": outcome}
    return {
        "item_id": item_id or f"{call_id}:{kind}:{category}:{minute}",
        "call_id": call_id,
        "kind": kind,
        "category": category,
        "minute": minute,
        "source": source,
        "detail": detail,
        "quote": quote,
    }


def base_item(call_id, kind, category, *, minute=1.0, item_id=None, outcome=None, source="stated"):
    return {
        "item_id": item_id or f"b:{call_id}:{category}:{minute}",
        "call_id": call_id,
        "kind": kind,
        "category": category,
        "minute": minute,
        "source": source,
        "outcome": outcome,
        "primary": False,
    }


def call(call_id, *, outcome="ready", items=(), checked=0, passed=0, masked=None, batch=None, promises=()):
    return {
        "call_id": call_id,
        "call_no": None,
        "outcome": outcome,
        "items": list(items),
        "promises": list(promises),
        "checks": {"quotes_checked": checked, "quotes_passed": passed},
        "masked_text": masked,
        "batch": batch or [call_id],
    }


def lead(lead_id, final, calls):
    ready = sum(1 for c in calls if c["outcome"] == "ready")
    return {
        "lead_id": lead_id,
        "final": None if final is None else {"persona_code": final},
        "ready_calls": ready,
        "calls": calls,
        "runs": [],
        "tokens": {},
    }


# ------------------------------------------------------------------ personas
def test_persona_agreement_counts_only_read_leads_and_lists_the_changed():
    records = [
        lead("L1", "P91", [call("c1")]),
        lead("L2", "P92", [call("c2")]),
        lead("L3", "PROV", [call("c3")]),
        lead("L4", None, [call("c4", outcome="no_transcript")]),
        lead("L5", "P93", [call("c5", outcome="failed")]),  # no analysed call: not read
    ]
    stored = {"L1": "P91", "L2": "P91", "L3": "P93", "L4": "P92", "L5": "P93"}
    pairs, unread = m.persona_pairs(records, stored)
    assert unread == ["L4", "L5"]
    counted = m.agreement([p for p in pairs if m.counted(p.stored)])
    assert (counted.n, counted.agree, counted.value) == (3, 1, pytest.approx(1 / 3))
    assert m.changed_list(counted) == [
        {"lead_id": "L2", "from": "P91", "to": "P92"},
        {"lead_id": "L3", "from": "P93", "to": "PROV"},
    ]
    empty = m.agreement([])
    assert empty.n == 0 and empty.value is None


def test_counted_means_a_persona_code_not_a_group():
    assert m.counted("P91") and not m.counted("PROV") and not m.counted(None) and not m.counted("INSUF")


# ------------------------------------------------------------------ objections
def test_objection_recall_precision_and_outcomes_per_call():
    baseline = {
        "L1": {
            "items": [
                base_item("c1", "objection", "OBJ_E01", outcome="neutral"),
                base_item("c1", "objection", "OBJ_E02", outcome="pushback"),
                base_item("c2", "objection", "OBJ_E01", outcome="advanced"),
                base_item("c2", "pain", "PAIN_E01"),
                base_item("c2", "objection", None),  # uncoded: not counted
                base_item("c3", "objection", "OBJ_E03", source="confirmed_summary"),  # not the lead's words
            ]
        },
    }
    records = [
        lead(
            "L1",
            "P91",
            [
                call(
                    "c1",
                    items=[
                        item("c1", "objection", "OBJ_E01", outcome="neutral"),
                        item("c1", "objection", "OBJ_E03", outcome="neutral"),
                    ],
                ),
                # the same objection on another call is a separate (call, category) pair
                call("c2", items=[item("c2", "objection", "OBJ_E01", outcome="pushback")]),
                call("c3", items=[]),
                call("c4", outcome="failed", items=[item("c4", "objection", "OBJ_E09")]),  # not analysed
            ],
        ),
    ]
    o = m.objection_counts(records, baseline)
    # stored pairs: (c1,E01) (c1,E02) (c2,E01) = 3; found: (c1,E01) (c1,E03) (c2,E01) = 3; matched 2
    assert (o.calls, o.stored, o.found, o.matched) == (3, 3, 3, 2)
    assert o.recall == pytest.approx(2 / 3) and o.precision == pytest.approx(2 / 3)
    # outcomes: (c1,E01) neutral = neutral, (c2,E01) advanced != pushback
    assert (o.labelled_pairs, o.labels_agree, o.outcome_agreement) == (2, 1, 0.5)
    only = m.objection_counts(records, baseline, only_calls={"c2"})
    assert (only.stored, only.found, only.matched) == (1, 1, 1)


def test_outcome_ties_take_the_earliest_item_then_the_item_id():
    items = [
        item("c1", "objection", "OBJ_E01", minute=5.0, outcome="pushback", item_id="b"),
        item("c1", "objection", "OBJ_E01", minute=2.0, outcome="advanced", item_id="z"),
        item("c1", "objection", "OBJ_E01", minute=2.0, outcome="neutral", item_id="a"),
        item("c1", "objection", "OBJ_E02", minute=None, outcome="neutral", item_id="n1"),
        item("c1", "objection", "OBJ_E02", minute=9.0, outcome="unanswered", item_id="n2"),
    ]
    got = m._earliest_outcomes(items)
    assert got == {"OBJ_E01": "neutral", "OBJ_E02": "unanswered"}  # a minute beats no minute


def test_no_objections_anywhere_is_not_measured():
    o = m.objection_counts([lead("L1", "P91", [call("c1")])], {"L1": {"items": []}})
    assert (o.recall, o.precision, o.outcome_agreement) == (None, None, None)
    assert m.Measure("x", "x", 0, o.recall, 0.85, m.AT_LEAST).result == "not measured"


# ------------------------------------------------------------------ skill gaps the model assessed
def gap_item(call_id, category, source, gap_source, *, item_id):
    it = item(call_id, "gap", category, item_id=item_id, source=source)
    it["detail"] = {"gap_source": gap_source}
    return it


def assessed_records():
    c1 = call(
        "c1",
        items=[
            gap_item("c1", "GAP_E01", "ai_assessed", "ai_assessed", item_id="g1"),
            gap_item("c1", "GAP_E02", "stated", "self_stated", item_id="g2"),
            gap_item("c1", "GAP_E03", "advisor_turn", "advisor_diagnosed", item_id="g3"),
            item("c1", "objection", "OBJ_E01", outcome="neutral"),
        ],
    )
    c1["checks"].update(gap_ai_kept=1, gap_ai_dropped_medium=2, gap_ai_dropped_advisor_line=1)
    c2 = call("c2", items=[gap_item("c2", None, "ai_assessed", "ai_assessed", item_id="g4")])
    unread = gap_item("c3", "GAP_E01", "ai_assessed", "ai_assessed", item_id="g5")
    c3 = call("c3", outcome="failed", items=[unread])
    return [lead("L1", "P91", [c1, c2, c3])]


def test_assessed_gaps_are_counted_on_their_own():
    g = m.assessed_gaps(assessed_records())
    assert (g.calls, g.kept, g.lead_side, g.calls_with_one) == (2, 2, 3, 2)
    assert g.share == pytest.approx(2 / 3)
    assert g.dropped == {
        "gap_ai_dropped_medium": 2,
        "gap_ai_dropped_not_one_line": 0,
        "gap_ai_dropped_advisor_line": 1,
    }
    assert m.assessed_gaps([]).share is None


def test_assessed_gaps_are_never_disagreements_with_the_stored_read():
    baseline = {"L1": {"items": [base_item("c1", "objection", "OBJ_E01", outcome="neutral")]}}
    records = assessed_records()
    without = [
        lead("L1", "P91", [dict(c, items=[i for i in c["items"] if i["kind"] != "gap"]) for c in r["calls"]])
        for r in records
    ]
    for o in (m.objection_counts(records, baseline), m.objection_counts(without, baseline)):
        assert (o.stored, o.found, o.matched, o.recall, o.precision) == (1, 1, 1, 1.0, 1.0)
    assert m.persona_pairs(records, {"L1": "P91"}) == m.persona_pairs(without, {"L1": "P91"})


# ------------------------------------------------------------------ quotes and batches
def test_quote_pass_counts_only_analysed_calls():
    records = [
        lead(
            "L1",
            "P91",
            [
                call("c1", checked=10, passed=9),
                call("c2", checked=10, passed=10),
                call("c3", outcome="retry", checked=5, passed=0),
            ],
        )
    ]
    q = m.quote_counts(records)
    assert (q.calls, q.checked, q.passed, q.value) == (2, 20, 19, 0.95)
    assert m.quote_counts(records, only_calls={"c1"}).value == 0.9
    assert m.quote_counts([]).value is None


TEXT_1 = "Speaker Prospect [0:01:00.000]: The fee is a big amount for me at this point.\n"
TEXT_2 = "Speaker Prospect [0:01:00.000]: My role leads nowhere and the fee is a big amount for me.\n"


def test_wrong_call_quotes_are_found_from_the_masked_text_of_each_call():
    records = [
        lead(
            "L1",
            "P91",
            [
                call(
                    "c1",
                    masked=TEXT_1,
                    batch=["c1", "c2"],
                    items=[
                        item("c1", "objection", "OBJ_E01", quote="The fee is a big amount for me"),
                        item("c1", "pain", "PAIN_E03", quote="My role leads nowhere"),
                    ],
                ),
                call(
                    "c2",
                    masked=TEXT_2,
                    batch=["c1", "c2"],
                    items=[item("c2", "pain", "PAIN_E03", quote="My role leads nowhere")],
                ),
                call("c3", masked=None, items=[item("c3", "pain", "PAIN_E01", quote="anything")]),
            ],
        )
    ]
    w = m.wrong_call(records)
    assert (w.quotes, w.not_in_own_call, w.also_in_other_call, w.unchecked_calls) == (3, 1, 1, 1)


def test_measure_results():
    assert m.Measure("k", "l", 10, 0.9, 0.9, m.AT_LEAST).result == "pass"
    assert m.Measure("k", "l", 10, 0.89, 0.9, m.AT_LEAST).result == "fail"
    assert m.Measure("k", "l", 10, 0.01, 0.01, m.UNDER).result == "fail"
    assert m.Measure("k", "l", 10, 0.009, 0.01, m.UNDER).result == "pass"
    assert m.Measure("k", "l", 10, -0.02, 0.02, m.WITHIN).result == "pass"
    assert m.Measure("k", "l", 10, 0.021, 0.02, m.WITHIN).result == "fail"
    assert m.Measure("k", "l", 10, 0.5).result == "reported"


# ------------------------------------------------------------------ the report from a run folder
def _folder(tmp_path: Path) -> RunFolder:
    folder = RunFolder(tmp_path, "gate-test")
    write_json(
        folder.sample_path,
        {
            "format": SAMPLE_FORMAT,
            "run": "gate-test",
            "spec": {"seed": "s", "batch_size": 3},
            "strata": [],
            "groups": {"wanted": 0, "picked": 0, "short": 0},
            "estimate": {},
            "arms": {
                "A": [{"lead_id": x} for x in ("L1", "L2", "L3")],
                "B": [{"lead_id": "L1"}, {"lead_id": "L2"}],
                "batch": [{"lead_id": "L1"}],
            },
        },
    )
    write_json(
        folder.baseline_path,
        {
            "leads": {
                "L1": {"code": "P91", "items": [base_item("c1", "objection", "OBJ_E01", outcome="neutral")]},
                "L2": {"code": "P92", "items": []},
                "L3": {"code": "NCP", "items": []},
            }
        },
    )
    a_items = [item("c1", "objection", "OBJ_E01", outcome="neutral", quote="The fee is a big amount for me")]
    records = {
        "A": [
            lead("L1", "P91", [call("c1", items=a_items, checked=10, passed=10, masked=TEXT_1)]),
            lead("L2", "P93", [call("c2", checked=10, passed=9)]),
            lead("L3", "NCP", [call("c3", checked=0, passed=0)]),
        ],
        "B": [
            lead("L1", "P91", [call("c1", checked=4, passed=4)]),
            lead("L2", "P92", [call("c2", checked=4, passed=4)]),
        ],
        "batch": [lead("L1", "P91", [call("c1", items=a_items, checked=10, passed=9, masked=TEXT_1)])],
    }
    for arm, recs in records.items():
        for r in recs:
            write_json(folder.lead_path(arm, r["lead_id"]), r)
    return folder


def by_key(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {x["key"]: x for x in report["measures"]}


def test_report_computes_every_code_measure_with_marks_and_consequences(tmp_path):
    folder = _folder(tmp_path)
    report = write_report(folder, PassMarks())
    x = by_key(report)
    assert x["persona_agreement_a"]["n"] == 2 and x["persona_agreement_a"]["value"] == 0.5
    assert x["persona_agreement_a"]["result"] == "fail"
    assert x["persona_agreement_a"]["if_fails"] == IF_FAILS["persona_agreement_a"]
    assert x["persona_agreement_a"]["detail"]["changed"] == [{"lead_id": "L2", "from": "P92", "to": "P93"}]
    assert x["per_call_effect"]["value"] == 1.0 and x["per_call_effect"]["result"] == "reported"
    assert x["effort_effect"]["detail"]["changed"] == [{"lead_id": "L2", "low": "P93", "high": "P92"}]
    assert x["groups_a"]["n"] == 1 and x["groups_a"]["value"] == 1.0
    assert x["quote_pass_a"]["value"] == pytest.approx(19 / 20) and x["quote_pass_a"]["result"] == "fail"
    assert x["objection_recall_a"]["value"] == 1.0 and x["objection_recall_a"]["result"] == "pass"
    assert x["outcome_agreement_a"]["value"] == 1.0
    assert x["batch_quote_pass"]["value"] == pytest.approx(-0.1) and x["batch_quote_pass"]["result"] == "fail"
    assert x["batch_objection_recall"]["value"] == 0.0 and x["batch_objection_recall"]["result"] == "pass"
    assert x["batch_wrong_call"]["value"] == 0.0 and x["batch_wrong_call"]["result"] == "pass"
    # its own line, reported only: the stored read never had skill gaps the model assessed
    assert x["ai_assessed_gaps_a"]["result"] == "reported" and x["ai_assessed_gaps_a"]["n"] == 0
    assert x["ai_assessed_gaps_a"]["mark"] is None and x["ai_assessed_gaps_a"]["if_fails"] == ""
    assert report["coverage"]["A"]["leads_with_results"] == 3
    md = folder.report_md.read_text(encoding="utf-8")
    assert "Arm A persona same as stored" in md and "FAILED: " in md and "- L2: P92 -> P93" in md
    assert folder.report_json.is_file()


def test_report_without_any_result_says_not_measured(tmp_path):
    folder = _folder(tmp_path)
    for arm in ("A", "B", "batch"):
        for p in (folder.arm_dir(arm) / "leads").glob("*.json"):
            p.unlink()
    report = build_report(folder, PassMarks())
    assert all(x["result"] in ("not measured", "reported") for x in report["measures"])
    assert "Measures" in render_markdown(report)


def test_marks_come_from_the_settings(tmp_path):
    folder = _folder(tmp_path)
    loose = PassMarks(persona_agreement=0.5, quote_pass=0.9)
    x = {
        m_.key: m_
        for m_ in code_measures(
            folder.sample(),
            folder.baseline()["leads"],
            {a: list(folder.lead_results(a)) for a in ("A", "B", "batch")},
            loose,
        )
    }
    assert x["persona_agreement_a"].result == "pass" and x["quote_pass_a"].result == "pass"
