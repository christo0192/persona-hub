"""Caption rows at the transcript source (hub_worker.captions.ids, sources.bigquery, sources.memory):
the synthetic id, detect in each mode, the fetch SQL unchanged without caption keys, the caption
variant's bounds and filters, and which row a caption key gets. A fake BigQuery client; invented ids
and text only."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.captions.ids import caption_id, is_caption_id, rank
from hub_worker.sources.bigquery import _FETCH_OPEN_SQL, _FETCH_SQL, BigQueryTranscriptSource, detect_rows
from hub_worker.sources.memory import InMemoryTranscriptSource
from hub_worker.sources.settings import BigQuerySettings
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, fetch_window

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
TABLE = "test-project-1.some_dataset.some_table"


def settings() -> BigQuerySettings:
    return BigQuerySettings(
        project="test-project-1", transcript_table=TABLE, credentials_path=None, location="US",
        max_bytes_billed=1_000_000_000,
    )  # fmt: skip


def test_the_caption_id_is_stable_and_fits() -> None:
    a = caption_id("c1", NOW)
    assert a == caption_id("c1", NOW.astimezone(UTC)) == caption_id("c1", NOW + timedelta(0))
    assert len(a) == 36 and a.startswith("vtt-") and is_caption_id(a)
    assert a != caption_id("c1", NOW + timedelta(microseconds=1)) != caption_id("c2", NOW)
    assert caption_id("c1", None) == caption_id("c1", None) != a
    with pytest.raises(ValueError):
        caption_id("c1", datetime(2026, 1, 1))
    assert not is_caption_id("t1") and not is_caption_id(None)


def test_rank_a_real_id_beats_a_caption_whatever_the_time() -> None:
    cap = caption_id("c1", NOW + timedelta(days=1))
    assert rank("t1", NOW) > rank(cap, NOW + timedelta(days=1))
    assert rank("t2", NOW + timedelta(hours=1)) > rank("t1", NOW)  # real ids: newest first, as before
    assert rank(caption_id("c1", NOW), NOW + timedelta(hours=1)) > rank(cap, NOW)


def raw(call: str | None, tid: str | None, status: str | None = "completed") -> tuple:
    return (call, tid, "L1", status, NOW, NOW)


@pytest.mark.parametrize("mode", ["off", "dry_run", "on"])
def test_detect_rows_per_mode(mode: str) -> None:
    rows, counts = detect_rows(
        [
            raw("c1", "t1"),
            raw("c2", None),
            raw("c3", None, "failed"),
            raw(None, None),
            raw("c4", "vtt-0123456789abcdef0123456789abcdef"),  # the reserved prefix on a real id
        ],
        mode,
    )
    assert counts == {"no_id_completed": 1, "no_id_other": 1, "reserved_prefix": 1}
    ids = [(r.call_id, r.transcript_id) for r in rows]
    if mode == "off":
        assert ids == [("c1", "t1")]
    else:
        assert ids == [("c1", "t1"), ("c2", caption_id("c2", NOW))]


def detect_fake(rows: list[dict[str, Any]]) -> FakeBigQuery:
    return FakeBigQuery(respond=lambda sql, p: rows)


def bq_row(call: str, tid: str | None, status: str = "completed") -> dict[str, Any]:
    return {"call_id": call, "transcript_id": tid, "hubspot_id": "L1", "status": status,
            "processing_timestamp": NOW, "hubspot_call_datetime": NOW}  # fmt: skip


@pytest.mark.parametrize("mode", ["off", "dry_run", "on"])
def test_bigquery_detect_per_mode_sends_the_same_query(mode: str) -> None:
    fake = detect_fake([bq_row("c1", "t1"), bq_row("c2", None), bq_row("c3", None, "queued")])
    source = BigQueryTranscriptSource(settings(), fake, captions_mode=mode)
    rows = source.detect(call_window_start=NOW - timedelta(days=2), processed_after=None)
    assert source.last_detect_counts["no_id_completed"] == 1
    assert source.last_detect_counts["no_id_other"] == 1
    assert len(rows) == (1 if mode == "off" else 2)
    assert "transcript_id IS NULL" not in fake.runs()[0].sql


def text_fake(rows: list[dict[str, Any]]) -> FakeBigQuery:
    return FakeBigQuery(respond=lambda sql, p: rows if "call_ids" in p else [])


def text_row(call: str, tid: str | None, text: str, lead: str = "L1") -> dict[str, Any]:
    return {"call_id": call, "transcript_id": tid, "hubspot_id": lead, "transcript_text": text}


def test_without_caption_keys_the_fetch_sql_and_parameters_are_exactly_as_before() -> None:
    keys = [TranscriptKey("c1", "t1", "L1", NOW), TranscriptKey("c2", "t2", "L1", NOW - timedelta(days=3))]
    for mode in ("off", "on"):
        fake = text_fake([])
        source = BigQueryTranscriptSource(settings(), fake, captions_mode=mode)
        start, end = fetch_window(keys)
        source.fetch_text(keys, call_window_start=start, call_window_end=end)
        run = fake.runs()[0]
        assert run.sql == _FETCH_SQL.format(table=TABLE)
        assert list(run.params) == ["call_window_start", "call_window_end", "hubspot_ids", "call_ids",
                                    "transcript_ids"]  # fmt: skip
        assert run.params["transcript_ids"] == ["t1", "t2"]
        fake2 = text_fake([])
        BigQueryTranscriptSource(settings(), fake2).fetch_text(
            [TranscriptKey("c1", "t1", "L1", None)], call_window_start=start
        )
        assert fake2.runs()[0].sql == _FETCH_OPEN_SQL.format(table=TABLE)


def test_the_caption_variant_keeps_both_bounds_and_the_lead_filter() -> None:
    cap = caption_id("c2", NOW)
    keys = [TranscriptKey("c1", "t1", "L1", NOW), TranscriptKey("c2", cap, "L1", NOW)]
    fake = text_fake([])
    source = BigQueryTranscriptSource(settings(), fake, captions_mode="on")
    start, end = fetch_window(keys)
    source.fetch_text(keys, call_window_start=start, call_window_end=end)
    run = fake.runs()[0]
    for clause in (
        "hubspot_call_datetime >= @call_window_start",
        "hubspot_call_datetime < @call_window_end",
        "hubspot_id IN UNNEST(@hubspot_ids)",
        "call_id IN UNNEST(@call_ids)",
        "status = 'completed'",
        "transcript_id IS NULL AND call_id IN UNNEST(@caption_call_ids)",
    ):
        assert clause in run.sql
    assert run.params["transcript_ids"] == ["t1"]  # the synthetic id is never sent as an id
    assert run.params["caption_call_ids"] == ["c2"]
    assert run.params["call_window_end"] == end


def test_the_longest_caption_row_wins_and_a_lead_mismatch_is_ignored() -> None:
    cap = caption_id("c2", NOW)
    keys = [TranscriptKey("c1", "t1", "L1", NOW), TranscriptKey("c2", cap, "L1", NOW)]
    fake = text_fake([
        text_row("c1", "t1", "real text"),
        text_row("c2", None, "WEBVTT\n\n"),
        text_row("c2", None, "WEBVTT\n\n00:01.000 --> 00:02.000\nA: the full file"),
        text_row("c2", None, "WEBVTT " + "x" * 500, lead="L9"),  # another lead: never this key's
    ])  # fmt: skip
    source = BigQueryTranscriptSource(settings(), fake, captions_mode="on")
    start, end = fetch_window(keys)
    got = source.fetch_text(keys, call_window_start=start, call_window_end=end)
    assert got[("c1", "t1")].text == "real text"
    assert got[("c2", cap)].text.endswith("the full file")


def test_the_memory_source_follows_the_same_rules() -> None:
    src = InMemoryTranscriptSource(captions_mode="off")
    src.add(TranscriptRow("c1", "t1", "L1", "completed", NOW, NOW), "real")
    src.add(TranscriptRow("c2", None, "L1", "completed", NOW, NOW), "short")  # type: ignore[arg-type]
    src.add(TranscriptRow("c2", None, "L1", "completed", NOW, NOW), "the longer one")  # type: ignore[arg-type]
    src.add(TranscriptRow("c2", None, "L2", "completed", NOW, NOW), "x" * 99)  # type: ignore[arg-type]
    found = src.detect(call_window_start=NOW - timedelta(days=1), processed_after=None)
    assert [r.call_id for r in found] == ["c1"]
    assert src.last_detect_counts["no_id_completed"] == 3
    src.captions_mode = "on"
    rows = src.detect(call_window_start=NOW - timedelta(days=1), processed_after=None)
    assert {r.transcript_id for r in rows} == {"t1", caption_id("c2", NOW)}
    key = TranscriptKey("c2", caption_id("c2", NOW), "L1", NOW)
    start, end = fetch_window([key])
    assert src.fetch_text([key], call_window_start=start, call_window_end=end)[
        ("c2", key.transcript_id)
    ].text == "the longer one"
