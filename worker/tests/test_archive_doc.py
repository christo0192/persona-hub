"""The archive's document and table definition: canonical text, digest stability (decimals),
snapshot ids, the shape check, upgrades, the row built field by field against the one schema
definition, the load-job schema and the DDL template. Every id, code and text is invented."""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from hub_worker.archive import doc as D
from hub_worker.archive.schema import (
    ERASED,
    SCHEMA_VERSION,
    TABLE,
    Field,
    RowMismatch,
    bigquery_schema,
    check_row,
    render_ddl,
    render_template,
)

REPO = Path(__file__).resolve().parents[2]
TS = "2026-11-02T04:30:00.000000Z"


def sample_doc() -> dict:
    """A document as worker.archive_docs builds it (invented values)."""
    return {
        "schema_version": 1,
        "lead_id": "T-AR-0001",
        "analysed_at": TS,
        "analysed_through": "2026-11-01T10:00:00.250000Z",
        "model": "model-x",
        "prompt_version": "p9",
        "taxonomy_version": "t3",
        "rules_version": "r2",
        "source_calls": ["T-CALL-2", "T-CALL-1"],
        "card": {"summary": "Wants a calmer role", "score": Decimal("1.10"), "tags": ["a", "b"], "n": 3},
        "placement": {"group": "PX", "weight": Decimal("0.5")},
        "not_enrolled": None,
        "persona": {
            "code": "P07", "suggested": None, "placement": {}, "qualified_at": TS, "method": "rule_anchor",
            "rules_version": "r2", "changed_at": TS,
        },
        "calls": [
            {
                "call_id": "T-CALL-1", "transcript_id": "T-TX-1", "started_at": TS, "version": 2,
                "card": {"summary": "First talk"}, "persona_before": None, "persona_after": "P07",
                "model": "model-x", "prompt_version": "p9", "rules_version": "r2",
                "transcript_source": "bq_transcript", "timings": {"read_s": Decimal("12.0")}, "checks": None,
                "created_at": TS,
            },
            {
                "call_id": "T-CALL-2", "transcript_id": None, "started_at": None, "version": 1, "card": {},
                "persona_before": "P07", "persona_after": "P07", "model": None, "prompt_version": None,
                "rules_version": None, "transcript_source": None, "timings": None, "checks": {"ok": True},
                "created_at": TS,
            },
        ],
        "items": [
            {
                "item_id": "T-IT-1", "call_id": "T-CALL-1", "call_started_at": TS, "kind": "pain",
                "category": "PAIN_X01", "quote": "I feel “stuck” here", "minute": Decimal("3.0"),
                "is_primary": True, "method": "read", "provisional": False, "what": "Feels stuck",
                "source": "stated", "detail": {"speaker": "lead"},
            },
        ],
        "exchanges": [
            {
                "exchange_id": "T-EX-1", "call_id": "T-CALL-1", "persona_code": "P07",
                "objection_theme": "OBJ_X01", "lead_quote": "Too costly",
                "advisor_reply_summary": "Explained plans", "advisor_turn": None, "outcome": "advanced",
                "approach_code": "APP_X01", "before_sale": True, "lead_enrolled": False,
            },
        ],
        "factors": [
            {
                "factor_id": "T-AF-1", "call_id": "T-CALL-1", "call_started_at": TS, "category": "ADV_X01",
                "what": "Did not ask about goals", "quote": "Let us move on", "quote_speaker": "advisor",
                "minute": Decimal("10.5"), "is_primary": False,
            },
        ],
        "promises": [
            {
                "promise_key": "T-PR-1", "made_by": "advisor", "what": "Send the brochure", "quote": None,
                "call_id": "T-CALL-1", "call_no": 1, "minute": None, "made_on": "2026-11-01", "due_on": None,
                "due_source": "default_2_working_days", "resolved_by_call_id": None, "state": "open",
                "mark": {"mark": "sent", "marked_at": TS},
            },
            {
                "promise_key": "T-PR-2", "made_by": "lead", "what": "Share a resume",
                "quote": "I will send it",
                "call_id": None, "call_no": None, "minute": Decimal("1.5"), "made_on": "2026-11-01",
                "due_on": "2026-11-04", "due_source": "stated", "resolved_by_call_id": None, "state": "open",
                "mark": None,
            },
        ],
        "persona_events": [
            {
                "source_id": "persona_change:T-CALL-1", "occurred_at": TS,
                "title": "Persona changed from P01 to P07 after call 1",
                "detail": {"from": "P01", "to": "P07", "call_no": 1},
            },
        ],
    }  # fmt: skip


# ------------------------------------------------------------------ canonical text and digest
def test_canonical_text_is_sorted_compact_ascii_and_keeps_decimals():
    text = D.canonical({"b": [Decimal("1.10"), 2, None, True], "a": {"z": "é\n", "y": Decimal("0.0000001")}})
    assert text == '{"a":{"y":0.0000001,"z":"\\u00e9\\n"},"b":[1.10,2,null,true]}'
    assert text.isascii()
    with pytest.raises(TypeError, match="floats"):
        D.canonical({"x": 1.5})


def test_the_digest_survives_a_round_trip_through_the_database_text():
    # what the database hands over: jsonb text with its own key order and spacing
    db_text = json.dumps(
        {"lead_id": "T-AR-0001", "card": {"score": "PLACEHOLDER", "n": 3}}, separators=(", ", ": ")
    ).replace('"PLACEHOLDER"', "1.10")
    first = D.canonical(D.parse_doc(db_text))
    again = D.canonical(D.parse_doc(first))
    assert first == again and '"score":1.10' in first
    assert D.digest(first) == D.digest(again) == hashlib.sha256(first.encode()).hexdigest()
    # a float reading would have lost the trailing zero and changed the digest
    assert D.digest(json.dumps(json.loads(db_text), sort_keys=True, separators=(",", ":"))) != D.digest(first)


def test_snapshot_id_depends_only_on_lead_and_content():
    a = D.snapshot_id("T-AR-0001", "a" * 64)
    assert a == D.snapshot_id("T-AR-0001", "a" * 64)
    assert a != D.snapshot_id("T-AR-0002", "a" * 64) != D.snapshot_id("T-AR-0001", "b" * 64)
    assert a == hashlib.sha256(f"T-AR-0001:{'a' * 64}".encode()).hexdigest()


def test_archive_time_is_utc_with_microseconds():
    at = datetime(2026, 11, 2, 10, 0, 0, 5, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert D.archive_time(at) == "2026-11-02T04:30:00.000005Z"
    with pytest.raises(ValueError):
        D.archive_time(datetime(2026, 11, 2))


# ------------------------------------------------------------------ shape, version, upgrades
def test_a_snapshot_from_the_database_text_round_trips():
    doc = sample_doc()
    text = D.canonical(doc)
    snap = D.snapshot_from_text(text)
    assert snap.lead_id == "T-AR-0001" and snap.doc_json == text and snap.content_digest == D.digest(text)
    assert snap.analysed_at == TS
    assert D.snapshot_from_text(snap.doc_json).content_digest == snap.content_digest


@pytest.mark.parametrize(
    "change, code",
    [
        (lambda d: d.pop("items"), "corrupt"),
        (lambda d: d.update(extra=1), "corrupt"),
        (lambda d: d["calls"][0].pop("card"), "corrupt"),
        (lambda d: d["promises"][0]["mark"].update(by="x"), "corrupt"),
        (lambda d: d.update(items={}), "corrupt"),
        (lambda d: d.update(lead_id=""), "corrupt"),
        (lambda d: d.update(schema_version=2), "schema_unknown"),
        (lambda d: d.update(schema_version=True), "schema_unknown"),
    ],
)
def test_a_document_off_the_shape_is_refused(change, code):
    doc = sample_doc()
    change(doc)
    with pytest.raises(D.DocError) as info:
        D.validate(doc)
    assert info.value.code == code


def test_a_document_without_card_or_persona_is_valid():
    doc = sample_doc()
    for key in (
        "analysed_at",
        "analysed_through",
        "model",
        "prompt_version",
        "taxonomy_version",
        "rules_version",
        "source_calls",
        "card",
        "placement",
        "not_enrolled",
        "persona",
    ):
        doc[key] = None  # fmt: skip
    doc.update(calls=[], items=[], exchanges=[], factors=[], promises=[], persona_events=[])
    D.validate(doc)
    row = D.to_row(D.snapshot_from_text(D.canonical(doc)), datetime(2026, 11, 3, tzinfo=UTC), "backfill")
    assert row["source_calls"] == [] and row["card_json"] is None and row["persona"] is None


def test_upgrade_steps_an_older_document_up_and_refuses_unknown_versions():
    def v0_to_v1(old: dict) -> dict:
        new = {k: v for k, v in old.items() if k != "factor_list"}
        new["factors"] = old["factor_list"]
        new["schema_version"] = 1
        return new

    old = sample_doc()
    old["factor_list"] = old.pop("factors")
    old["schema_version"] = 0
    up = D.upgrade(copy.deepcopy(old), {0: v0_to_v1})
    D.validate(up)
    assert up == sample_doc()
    assert D.upgrade(sample_doc()) == sample_doc()  # current: unchanged
    for version in (0, SCHEMA_VERSION + 1, "1", None):
        doc = {**sample_doc(), "schema_version": version}
        with pytest.raises(D.DocError) as info:
            D.upgrade(doc)
        assert info.value.code == "schema_unknown"
    with pytest.raises(D.DocError):
        D.upgrade({**old}, {0: lambda d: {**d, "schema_version": 0}})  # a step that does not move


# ------------------------------------------------------------------ the row against the definition
def _walk(fields, prefix=""):
    for f in fields:
        yield prefix + f.name, f.type, f.mode
        yield from _walk(f.fields, prefix + f.name + ".")


def test_the_row_matches_the_schema_field_by_field():
    snap = D.snapshot_from_text(D.canonical(sample_doc()))
    row = D.to_row(snap, datetime(2026, 11, 3, 1, 2, 3, tzinfo=UTC), "mirror")
    check_row(row)  # every field, every type
    assert list(row) == [f.name for f in TABLE]
    assert row["archived_at"] == "2026-11-03T01:02:03.000000Z" and row["reason"] == "mirror"
    assert row["schema_version"] == 1 and row["doc_json"] == snap.doc_json
    assert row["snapshot_id"] == D.snapshot_id("T-AR-0001", snap.content_digest)
    assert row["card_json"] == D.canonical(sample_doc()["card"])
    assert row["calls"][0]["timings_json"] == '{"read_s":12.0}' and row["calls"][1]["timings_json"] is None
    assert row["items"][0]["detail_json"] == '{"speaker":"lead"}' and row["items"][0]["minute"] == Decimal(
        "3.0"
    )
    assert row["persona"]["placement_json"] == "{}"
    assert row["promises"][1]["mark"] is None and row["promises"][0]["mark"] == {
        "mark": "sent",
        "marked_at": TS,
    }
    assert row["persona_events"][0]["detail_json"] == '{"call_no":1,"from":"P01","to":"P07"}'
    assert "marked_by" not in row["doc_json"]  # no user id anywhere
    line = D.ndjson_line(row)
    assert line.endswith(b"\n") and line.isascii() and b'"minute":3.0' in line
    assert json.loads(line, parse_float=Decimal)["doc_json"] == snap.doc_json
    # the typed columns hold nothing the document does not: every leaf value is in it
    assert D.digest(row["doc_json"]) == row["content_digest"]
    with pytest.raises(ValueError):
        D.to_row(snap, datetime(2026, 11, 3, tzinfo=UTC), "other")


def test_check_row_refuses_extra_missing_and_mistyped_fields():
    row = D.to_row(
        D.snapshot_from_text(D.canonical(sample_doc())), datetime(2026, 11, 3, tzinfo=UTC), "mirror"
    )
    for bad in (
        {**row, "extra": 1},
        {k: v for k, v in row.items() if k != "model"},
        {**row, "schema_version": "1"},
        {**row, "archived_at": "2026-11-03 00:00:00"},
        {**row, "lead_id": None},
        {**row, "items": [{**row["items"][0], "minute": 3.0}]},
        {**row, "source_calls": [None]},
    ):
        with pytest.raises(RowMismatch):
            check_row(bad)


def test_the_load_job_schema_is_the_definition():
    pytest.importorskip("google.cloud.bigquery")

    def flat(schema, prefix=""):
        for f in schema:
            yield prefix + f.name, f.field_type, f.mode
            yield from flat(f.fields, prefix + f.name + ".")

    for fields in (TABLE, ERASED):
        assert list(flat(bigquery_schema(fields))) == list(_walk(fields))


def test_the_template_file_is_rendered_from_the_definition():
    path = REPO / "docs" / "archive" / "lead_analysis_v1.sql.template"
    assert path.read_text(encoding="ascii").replace("\r\n", "\n") == render_template()
    ddl = render_ddl("p-proj1.d.t", "p-proj1.d.e", "p-proj1.d.v")
    for name, kind, mode in _walk(TABLE):
        leaf = name.rsplit(".", 1)[-1]
        assert f"{leaf} " in ddl, name
        if mode == "REQUIRED":
            assert f"  {leaf} {kind} NOT NULL" in ddl
    assert "PARTITION BY DATE(archived_at)" in ddl and "CLUSTER BY lead_id" in ddl
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY s.lead_id" in ddl


def test_field_definitions_are_checked():
    with pytest.raises(ValueError):
        Field("x", "FLOAT")
    with pytest.raises(ValueError):
        Field("x", "RECORD")
