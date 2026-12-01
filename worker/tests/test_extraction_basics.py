"""Schema checker, transcript parsing and quote checks, date resolution."""

from __future__ import annotations

from datetime import date

import pytest
from extraction_fixtures import CALL_1, CALL_2, section_1

from hub_worker.extraction.dates import resolve_due
from hub_worker.extraction.schema import BATCH_OUTPUT, CALL_OUTPUT
from hub_worker.extraction.schema_check import SchemaDefinitionError, check_schema, validate
from hub_worker.extraction.transcript import Transcript, norm, parse_timestamp


class TestSchemaCheck:
    def test_unsupported_keywords_are_refused(self) -> None:
        with pytest.raises(SchemaDefinitionError, match="unsupported"):
            check_schema({"type": "object", "oneOf": []})
        with pytest.raises(SchemaDefinitionError, match="additionalProperties"):
            check_schema({"type": "object", "additionalProperties": True})
        with pytest.raises(SchemaDefinitionError, match="unknown type"):
            check_schema({"type": "decimal"})

    def test_booleans_are_not_numbers(self) -> None:
        assert validate(True, {"type": "number"}) == ["$: expected number"]
        assert validate(1, {"type": "integer"}) == []
        assert validate(1.5, {"type": ["number", "null"], "maximum": 1}) == ["$: above 1"]

    def test_objects_are_strict(self) -> None:
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["a"],
            "properties": {"a": {"type": "string", "pattern": "x[0-9]", "maxLength": 3}},
        }
        assert validate({"a": "x1"}, schema) == []
        errors = validate({"a": "x10y", "b": 1}, schema)
        assert "$: unexpected field b" in errors
        assert "$.a: longer than 3" in errors and "$.a: does not match the expected form" in errors
        assert validate({}, schema) == ["$: missing a"]

    def test_the_v6_fixture_matches_the_schema(self) -> None:
        assert validate(section_1(), CALL_OUTPUT) == []
        assert validate({"calls": [section_1()]}, BATCH_OUTPUT) == []
        assert validate({"calls": [section_1()] * 4}, BATCH_OUTPUT) == ["$.calls: more than 3 items"]

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("role_source", "guessed"),
            ("logistics_only", "no"),
            (
                "pain_points",
                [{"what": "x", "quote": "y", "minute": 1, "category": "pain c1", "is_primary": False}],
            ),
            (
                "objections",
                [{"what": "x", "quote": "y", "minute": 1, "category": "none", "is_primary": False}],
            ),
            ("call_key", "call-1"),
            ("promise_updates", [{"key": "P1", "status": "delivered", "quote": None, "minute": None}]),
        ],
    )
    def test_bad_sections_fail(self, field: str, value: object) -> None:
        s = section_1()
        s[field] = value
        assert validate(s, CALL_OUTPUT)


class TestTranscript:
    def test_parse_labels_roles_and_minutes(self) -> None:
        t = Transcript.parse(CALL_1)
        assert len(t.utterances) == 13
        assert t.utterances[0].role == "advisor" and t.utterances[1].role == "lead"
        assert t.utterances[1].minute == pytest.approx(9.5 / 60)
        assert t.roles_explicit is True
        g = Transcript.parse(CALL_2)
        assert {u.role for u in g.utterances} == {"generic"} and g.roles_explicit is False

    def test_timestamps(self) -> None:
        assert parse_timestamp("0:12:34.567") == pytest.approx(12 + 34.567 / 60)
        assert parse_timestamp("12:30") == 12.5
        assert parse_timestamp("1:75:00") is None
        assert parse_timestamp("abc") is None

    def test_quote_check_is_whitespace_and_case_blind_only(self) -> None:
        t = Transcript.parse(CALL_1)
        assert t.contains("i LOST my   job last month")
        assert not t.contains("I lost my job last month.")  # punctuation is not forgiven
        assert not t.contains("I lost my job last year")
        assert not t.contains("")
        assert not t.contains("job fast. The fee")  # across lines it does not match
        assert norm("  A\n b\tC ") == "a b c"

    def test_speaker_and_minute_of_a_quote(self) -> None:
        t = Transcript.parse(CALL_1)
        assert t.speaker_of("weak at puzzles") == "lead"
        assert t.minute_of("weak at puzzles") == 4.0
        assert t.speaker_of("not said") is None

    def test_confirmed_pair(self) -> None:
        t = Transcript.parse(CALL_1)
        assert t.confirmed_pair("looking for a fresh start quickly", "Yes, exactly")
        assert not t.confirmed_pair("Hello, this is the advisor", "Yes, exactly")  # not adjacent
        assert not t.confirmed_pair("I need a job fast", "The fee of 2.5 lakh")  # lead then lead
        g = Transcript.parse(CALL_2)
        assert g.confirmed_pair("So the travel is the main thing", "Yes, that is it.")

    def test_cut_reply(self) -> None:
        t = Transcript.parse(CALL_1)
        text, why = t.cut_reply(2.5, 3.0, 2.0)
        assert why == "ok"
        assert (
            text
            == "We have an EMI option of 12,000 per month. Many people in your place joined and found roles."
        )
        assert t.cut_reply(None, 3.0, 2.0) == (None, "no_position")
        assert t.cut_reply(3.0, 2.5, 2.0) == (None, "bad_window")
        assert t.cut_reply(2.5, 9.0, 2.0) == (None, "bad_window")
        assert t.cut_reply(1.0, 1.5, 2.0) == (None, "before_objection")
        assert t.cut_reply(4.0, 4.0, 2.0) == (None, "not_found")  # only the lead spoke then

    def test_cut_reply_with_generic_labels_takes_the_other_speaker(self) -> None:
        g = Transcript.parse(CALL_2)
        text, why = g.cut_reply(0.3, 0.4, 0.13)
        assert (text, why) == ("So the travel is the main thing pushing you?", "ok")


CALL_DAY = date(2026, 11, 30)  # a Monday


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("by Monday", date(2026, 12, 7)),
        ("next Tuesday", date(2026, 12, 1)),
        ("on friday", date(2026, 12, 4)),
        ("tomorrow evening", date(2026, 12, 1)),
        ("tomorrow at 10.30", date(2026, 12, 1)),
        ("day after tomorrow", date(2026, 12, 2)),
        ("tonight", CALL_DAY),
        ("in 3 days", date(2026, 12, 3)),
        ("after three days", date(2026, 12, 3)),
        ("15th December", date(2026, 12, 15)),
        ("December 15", date(2026, 12, 15)),
        ("15/12", date(2026, 12, 15)),
        ("5-1-2027", date(2027, 1, 5)),
        ("the 5th", date(2026, 12, 5)),
        ("by 30th", CALL_DAY),
        ("next week", None),
        ("soon", None),
        ("1st week of January", None),
        ("15 March", None),  # more than 90 days ahead
        ("31/02", None),
        (None, None),
    ],
)
def test_resolve_due(text: str | None, expected: date | None) -> None:
    assert resolve_due(text, CALL_DAY) == expected
