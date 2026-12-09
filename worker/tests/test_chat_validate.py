"""The chat answer checks (chat.validate). Invented data only."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from chat_fixtures import CALL_B, GROUP, SNIPPET_ID, answer, context, masker

from hub_worker.chat.context import Rendered, render
from hub_worker.chat.validate import facts_check, secret_found, validate

OK_ITEMS = {"agent_message": 1, "reasoning": 2}
NOW = datetime(2026, 12, 9, 4, 40, tzinfo=UTC)


def rendered(group: Any = GROUP, **ctx: Any) -> Rendered:
    return render(context(**ctx), "What did we promise and what is the fee?", group=group, nonce="abcd1234")


def check(raw: str, r: Rendered | None = None, **kw: Any) -> Any:
    kw.setdefault("items", OK_ITEMS)
    return validate(
        raw,
        r or rendered(),
        masker=masker(),
        program_names=("Puzzle Bootcamp", "Cloud Track"),
        model="test-model",
        prompt_version="chat-v1",
        now=NOW,
        **kw,
    )


def test_a_good_answer_is_resolved_into_the_stored_shape() -> None:
    worked = {
        "text": "Among 46 enrolled leads like this one, half raised the fee (linked to enrolment).",
        "refs": ["W1", "W5", "B4", "C3"],
    }
    got = check(answer(what_worked=worked))
    assert got.ok and got.code is None
    a = got.answer
    assert a["text"].startswith("On call 3") and a["coverage"] == "full" and a["confidence"] == "high"
    assert a["citations"][0] == {
        "ref": "P1",
        "kind": "promise",
        "label": "Promise: Send the fee plan",
        "call_id": CALL_B,
        "call_no": 3,
        "call_started_at": None,
        "why": "the promise",
    }
    assert (
        a["citations"][1]["ref"] == "C3"
        and a["citations"][1]["call_started_at"] == "2026-12-02T04:32:00+00:00"
    )
    ww = a["what_worked"]
    assert ww["refs"] == ["W1", "W5", "B4"] and ww["basis"]["leads"] == 46
    assert ww["playbook_snippet_ids"] == [SNIPPET_ID]
    assert got.checks["refs_dropped"] == 1  # C3 is not a what-worked ref
    assert (a["model"], a["prompt_version"], a["written_at"]) == ("test-model", "chat-v1", NOW.isoformat())
    json.dumps(a)  # storable as is


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "not json",
        "[1, 2]",
        answer(extra="x"),
        answer(answer=""),
        answer(answer="x" * 1201),
        answer(not_in_record="no"),
        answer(citations=[{"ref": "P1", "why": "w" * 121}]),
        answer(citations=[{"ref": "P1", "note": "x"}]),
        answer(citations=[{"ref": f"I{i}"} for i in range(9)]),
        answer(next_steps=["a", "b", "c", "d"]),
        answer(next_steps=["x" * 161]),
        answer(coverage="most"),
        answer(confidence="sure"),
        answer(what_worked={"text": "x"}),
        answer(what_worked={"text": "x", "refs": ["W1"] * 7}),
        answer(what_worked={"text": "x" * 601, "refs": ["W1"]}),
    ],
)
def test_validate_schema_and_lengths(raw: str | None) -> None:
    got = check(raw)  # type: ignore[arg-type]
    assert not got.ok and got.code == "invalid_output" and got.answer is None


def test_validate_drops_unknown_and_misplaced_refs() -> None:
    got = check(
        answer(citations=[{"ref": "P1"}, {"ref": "Z9"}, {"ref": "W1"}, {"ref": "B1"}, {"ref": "I99"}])
    )
    assert got.ok and [c["ref"] for c in got.answer["citations"]] == ["P1"]
    assert got.checks["refs_dropped"] == 4
    # a what-worked block whose refs are all record refs has nothing to stand on: dropped
    got = check(answer(what_worked={"text": "It worked.", "refs": ["P1", "C3"]}))
    assert got.ok and got.answer["what_worked"] is None and got.checks["what_worked_dropped"] == 1
    # no group and no playbook in the context: what_worked is set to null
    bare = rendered(group=None, playbook={})
    got = check(answer(what_worked={"text": "It worked.", "refs": ["W1"]}), bare)
    assert got.ok and got.answer["what_worked"] is None and got.checks["what_worked_dropped"] == 1


def test_validate_ungrounded_without_evidence() -> None:
    got = check(answer(citations=[{"ref": "W1"}, {"ref": "Q7"}]))
    assert not got.ok and got.code == "ungrounded"
    assert check(answer(citations=[])).code == "ungrounded"


def test_validate_not_in_record_forces_coverage() -> None:
    got = check(answer(not_in_record=True, citations=[], coverage="full", answer="The record does not say."))
    assert got.ok and got.answer["coverage"] == "none" and got.answer["not_in_record"] is True
    assert got.checks["coverage_forced"] == 1
    partial = check(answer(not_in_record=True, citations=[], coverage="partial", answer="Not in the record."))
    assert partial.ok and partial.answer["coverage"] == "partial"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("The fee plan is 45,000 in parts.", None),  # the amount is in a call summary
        ("They asked for Rs 45,000 in parts.", None),
        ("Offer a discount of Rs 9,999.", "ungrounded_fact"),
        ("The fee is ₹ 1,20,000.", "ungrounded_fact"),
        ("Quote 2 lakh as the price.", "ungrounded_fact"),
        ("Half of the group raised the fee (50%).", "ungrounded_fact"),  # a group figure: what_worked only
        ("About 73% of leads enrol.", "ungrounded_fact"),
        ("Pitch the Puzzle Bootcamp.", "ungrounded_fact"),
        ("Call again in 11 days and on Friday.", None),  # ordinary advice: counted, never refused
    ],
)
def test_validate_facts_numbers_and_dates_must_be_sent(text: str, code: str | None) -> None:
    got = check(answer(answer=text))
    assert got.code == code, got.checks
    if text.startswith("Call again"):
        assert got.ok and got.checks["loose_numbers"] == 1 and got.checks["loose_dates"] == 1


def test_facts_check_counts_the_kinds() -> None:
    code, counts = facts_check(["Rs 500 and 12% and 3 calls in March"], "the record says 7", ())
    assert code == "ungrounded_fact"
    assert counts["ungrounded_money"] == 1 and counts["ungrounded_percent"] == 1
    assert counts["loose_numbers"] == 3 and counts["loose_dates"] == 1


@pytest.mark.parametrize(
    "text",
    [
        "token eyJhbGciOiJIUzI1NiJ9 here",
        "key AbCdEfGhIjKlMnOpQrStUvWxYz0123 here",
        "see auth.json",
        "the file /data/private/x",
        "set HUB_LOG_SALT",
        "-----BEGIN PRIVATE KEY-----",
        "use sk-abc to log in",
    ],
)
def test_validate_secret_scan(text: str) -> None:
    assert secret_found(text)
    got = check(answer(next_steps=[text[:160]]))
    assert not got.ok and got.code == "unsafe_output" and got.checks["secret"] == 1


def test_secret_scan_leaves_ordinary_words_alone() -> None:
    for text in ("Ask about the task-based plan.", "a risk-free trial", "a well-known option"):
        assert not secret_found(text)


@pytest.mark.parametrize(
    "items",
    [
        {"agent_message": 1, "command_execution": 1},
        {"agent_message": 1, "unknown": 1},
        {"agent_message": 1, "web_search": 2},
    ],
)
def test_validate_refuses_tool_use(items: dict[str, int]) -> None:
    got = check(answer(), items=items)
    assert not got.ok and got.code == "unsafe_output" and got.checks["tool_used"] >= 1
    assert got.tool_items and "agent_message" not in got.tool_items
    # HUB_CHAT_TOOL_ITEMS=count: recorded, not refused
    counted = check(answer(), items=items, tool_items="count")
    assert counted.ok and counted.checks["tool_items"] >= 1 and counted.tool_items


def test_validate_masks_names_in_answer() -> None:
    got = check(answer(answer="Hi Zorvanta, the fee plan is due. Mail it to someone@example.com."))
    assert got.ok and got.checks["masked_in_answer"] == 1
    assert "Zorvanta" not in got.answer["text"] and "[NAME]" in got.answer["text"]
    assert "[EMAIL]" in got.answer["text"] and "example.com" not in got.answer["text"]


# ------------------------------------------------------------------ review fixes
PEER_GROUP = {
    **GROUP,
    "peer_replies": [
        {
            "theme_code": "OBJ_C01",
            "theme_label": "Fee too high",
            "reply_summary": "Advisor offered a Rs 15,000 scholarship and a 20% discount",
        },
    ],
}


def test_group_and_peer_lines_never_ground_the_main_answer() -> None:
    r = rendered(group=PEER_GROUP)
    got = check(answer(answer="Offer this lead a Rs 15,000 scholarship and a 20% discount."), r)
    assert not got.ok and got.code == "ungrounded_fact"
    steps = check(answer(next_steps=["Offer a 20% discount."]), r)
    assert steps.code == "ungrounded_fact"
    # the same figures may stand in what_worked, which cites the group lines
    worked = {
        "text": "Similar leads were offered a Rs 15,000 scholarship; half raised the fee (50%).",
        "refs": ["W1"],
    }
    ok = check(answer(what_worked=worked), r)
    assert ok.ok and ok.answer["what_worked"]["text"].startswith("Similar leads")


@pytest.mark.parametrize(
    ("why", "code"),
    [
        ("sk-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 token", "unsafe_output"),
        ("the record says Rs 9 lakh discount", "ungrounded_fact"),
        ("100% off was promised", "ungrounded_fact"),
        ("see auth.json", "unsafe_output"),
    ],
)
def test_citation_reasons_are_checked_like_the_answer(why: str, code: str) -> None:
    got = check(answer(citations=[{"ref": "P1", "why": why}]))
    assert not got.ok and got.code == code


def test_grouped_phone_numbers_are_masked_everywhere_in_the_answer() -> None:
    worked = {"text": "Ask like they did: call 98765 43210.", "refs": ["W1"]}
    got = check(
        answer(
            answer="Call the lead on 98765 43210 today.",
            next_steps=["Ring +91 98765-43210."],
            citations=[{"ref": "P1", "why": "number 9876 543 210"}],
            what_worked=worked,
        )
    )
    assert got.ok, got.checks
    a = got.answer
    assert a["text"] == "Call the lead on [PHONE] today." and a["next_steps"] == ["Ring [PHONE]."]
    assert a["citations"][0]["why"] == "number [PHONE]" and "[PHONE]" in a["what_worked"]["text"]
    assert "98765" not in json.dumps(a)


def test_a_huge_amount_never_crashes_the_checks() -> None:
    got = check(answer(answer="Offer them Rs " + "9" * 400 + " lakh now"))
    assert not got.ok and got.code == "ungrounded_fact"
    code, counts = facts_check(["Rs " + "9" * 400 + " lakh"], "nothing", ())
    assert code == "ungrounded_fact" and counts["ungrounded_money"] == 1


def test_any_crash_inside_the_checks_is_an_invalid_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    import hub_worker.chat.validate as v

    def boom(*a: Any, **k: Any) -> Any:
        raise RuntimeError("broken check")

    monkeypatch.setattr(v, "facts_check", boom)
    got = check(answer())
    assert not got.ok and got.code == "invalid_output" and got.checks["check_error"] == 1


@pytest.mark.parametrize(
    ("text", "fact"),
    [
        ("Explained the part payment option.", False),
        ("Offered Rs 8,000 a month", True),
        ("Gave a 20% discount", True),
        ("Joined after the 15 Jan batch", True),
        ("Called back on Friday", True),
        ("Sent it on 12/11/2026", True),
    ],
)
def test_fact_like_spots_amounts_percentages_and_dates(text: str, fact: bool) -> None:
    from hub_worker.chat.validate import fact_like

    assert fact_like(text) is fact


def _with_fact(text: str) -> dict[str, Any]:
    ctx = context()
    ctx["playbook"]["snippets"][0]["facts"] = [{"fact_id": 1, "topic": "fees", "text": text}]
    return ctx


def test_an_approved_program_fact_grounds_the_main_answer() -> None:
    r = render(
        _with_fact("The program fee is Rs 2,50,000 with a 10% early discount."),
        "What is the fee?",
        group=GROUP,
        nonce="abcd1234",
    )
    got = check(
        answer(
            answer="The fee is Rs 2,50,000, with a 10% early discount.",
            next_steps=["Mention the 10% early discount."],
        ),
        r,
    )
    assert got.ok, got.checks
    # without that approved fact the same answer is refused
    bare = render(context(), "What is the fee?", group=GROUP, nonce="abcd1234")
    assert (
        check(answer(answer="The fee is Rs 2,50,000, with a 10% early discount."), bare).code
        == "ungrounded_fact"
    )


@pytest.mark.parametrize("where", ["figure", "peer_reply"])
def test_the_same_amount_only_in_a_group_line_is_refused(where: str) -> None:
    group = dict(GROUP)
    if where == "figure":
        group["note"] = "Rs 2,50,000 and 10% figure among peers"
    else:
        group["peer_replies"] = [
            {
                "theme_code": "OBJ_C01",
                "theme_label": "Fee too high",
                "reply_summary": "Quoted Rs 2,50,000 with a 10% early discount",
            }
        ]
    r = render(context(), "What is the fee?", group=group, nonce="abcd1234")
    assert "2,50,000" in r.parts["GROUP"] and "2,50,000" not in r.parts["PLAYBOOK"]
    got = check(answer(answer="The fee is Rs 2,50,000, with a 10% early discount."), r)
    assert not got.ok and got.code == "ungrounded_fact"
    # what_worked may still use it, citing the group line
    worked = {"text": "Similar leads heard Rs 2,50,000 with a 10% early discount.", "refs": ["W1"]}
    assert check(answer(what_worked=worked), r).ok
