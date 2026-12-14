"""The warehouse archive, in the database: the document the SQL builds matches the Python shape and
hashes the same whatever the session's time zone, decimals kept; arrays in key order, the latest
analysis of each call, promise marks; the changed leads paged by (changed_at, lead_id) through any
tie; marks; and the nightly step in its modes against a fake writer (sent, marked, skipped when
unchanged, sent again when changed, nothing marked when a load fails, erased ids appended). As
role hub_worker; every id, code and text is invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fakes.fake_archive import FakeArchiveWriter, shape_of
from psycopg import errors
from psycopg.types.json import Jsonb

from hub_worker.archive.config import ArchiveConfig
from hub_worker.archive.doc import DocError, canonical, parse_doc, snapshot_from_text
from hub_worker.archive.mirror import ERASED_SOURCE, LANE, STATE_SOURCE, MirrorFailed, run_archive_mirror
from hub_worker.archive.schema import ERASED, TABLE
from hub_worker.archive.writer import ArchiveLoadFailed, ArchiveNotReady, ArchiveTables
from hub_worker.db import connect
from hub_worker.db.connection import transaction
from hub_worker.retention.settings import ArchiveSettings

CONFIG = ArchiveConfig("p-proj1.arch.snap_v1", "p-proj1.arch.snap_erased", "p-proj1.arch.snap_latest")
USER = "00000000-0000-0000-0000-0000000000ab"
ON = ArchiveSettings(mode="on", batch=100, night_max=5000)


def add_lead(su, lead_id: str) -> None:
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage) values (%s, 'fu', 'followup')", [lead_id]
    )


def add_analysis(su, lead_id: str, *, at: str = "2026-11-02 10:00:00+05:30") -> None:
    """A whole analysed lead: two calls (one analysed twice), a card, a persona, items, an
    exchange, a factor and two promises (one marked)."""
    add_lead(su, lead_id)
    for n in (1, 2):
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected, transcript_id)"
            " values (%s, %s, %s::timestamptz - make_interval(days => %s), 600000, true, %s)",
            [f"{lead_id}-C{n}", lead_id, at, n, f"{lead_id}-TX{n}"],
        )
    for call, version, summary in (("C1", 1, "old read"), ("C1", 2, "new read"), ("C2", 1, "second call")):
        su.execute(
            "insert into private.call_analysis"
            " (call_id, version, lead_id, card, persona_after, timings, created_at)"
            " values (%s, %s, %s, %s, 'P07', '{\"read_s\": 12.50}', %s)",
            [f"{lead_id}-{call}", version, lead_id, Jsonb({"summary": summary}), at],
        )
    su.execute(
        "insert into private.lead_insight (lead_id, card, placement, model, source_calls, analysed_at)"
        " values (%s, '{\"summary\": \"Wants a calmer role\", \"score\": 1.10}'::jsonb, '{}', 'model-x',"
        " %s, %s)",
        [lead_id, [f"{lead_id}-C2", f"{lead_id}-C1"], at],
    )
    su.execute(
        "insert into private.lead_persona (lead_id, persona_code, method, changed_at)"
        " values (%s, 'P07', 'rule_anchor', %s)",
        [lead_id, at],
    )
    for item, minute in (("I2", "7.0"), ("I1", "3.5")):
        su.execute(
            "insert into private.lead_item (item_id, lead_id, call_id, kind, category, quote, minute, method)"
            " values (%s, %s, %s, 'pain', 'PAIN_X01', 'I feel stuck', %s, 'read')",
            [f"{lead_id}-{item}", lead_id, f"{lead_id}-C1", minute],
        )
    su.execute(
        "insert into private.objection_exchange (exchange_id, lead_id, call_id, objection_theme, outcome)"
        " values (%s, %s, %s, 'OBJ_X01', 'advanced')",
        [f"{lead_id}-E1", lead_id, f"{lead_id}-C1"],
    )
    su.execute(
        "insert into private.advisor_factor"
        " (factor_id, lead_id, call_id, call_started_at, what, quote, quote_speaker)"
        " values (%s, %s, %s, %s, 'Did not ask about goals', 'Let us move on', 'advisor')",
        [f"{lead_id}-F1", lead_id, f"{lead_id}-C1", at],
    )
    for key, due in (("K2", None), ("K1", "2026-11-05")):
        su.execute(
            "insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_on, due_source)"
            " values (%s, %s, 'advisor', 'Send the brochure', '2026-11-02', %s,"
            " case when %s::date is null then 'default_2_working_days' else 'stated' end)",
            [lead_id, key, due, due],
        )
    su.execute(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, marked_at, mark)"
        " values (%s, 'K1', %s, %s, 'sent')",
        [lead_id, USER, at],
    )


def docs(conn, ids: list[str]) -> dict[str, str]:
    with transaction(conn):
        return dict(
            conn.execute("select d.lead_id, d.doc::text from worker.archive_docs(%s) d", [ids]).fetchall()
        )


def changed(conn, after=None, after_lead=None, limit=100) -> list[tuple]:
    with transaction(conn):
        return conn.execute(
            "select lead_id, changed_at, archived_digest from worker.archive_changed(%s, %s, %s)",
            [after, after_lead, limit],
        ).fetchall()


def ready_writer() -> FakeArchiveWriter:
    return FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE), CONFIG.erased: shape_of(ERASED)})


def _connect(url):
    return lambda: connect(url, application_name="hub-worker-test")


def state(su, source: str = STATE_SOURCE) -> dict | None:
    row = su.execute(
        "select detail from private.sync_state where lane = %s and source = %s", [LANE, source]
    ).fetchone()
    return None if row is None else row[0]


def marks(su) -> dict[str, str]:
    return dict(su.execute("select lead_id, content_digest from private.lead_archive_mark").fetchall())


# ------------------------------------------------------------------ the document
def test_the_sql_document_matches_the_python_shape_and_keeps_its_bytes(su, wconn, new_wconn):
    add_analysis(su, "T-AR-0001")
    text = docs(wconn, ["T-AR-0001", "T-AR-NONE"])
    assert set(text) == {"T-AR-0001"}
    snap = snapshot_from_text(text["T-AR-0001"])  # validates against the schema's shape
    d = snap.doc
    assert d["schema_version"] == 1 and d["lead_id"] == "T-AR-0001"
    assert d["analysed_at"] == "2026-11-02T04:30:00.000000Z"  # UTC text
    assert (
        '"score":1.10' in snap.doc_json
        and '"minute":3.5' in snap.doc_json
        and '"read_s":12.50' in snap.doc_json
    )
    assert d["source_calls"] == ["T-AR-0001-C2", "T-AR-0001-C1"]  # stored order kept
    assert [c["call_id"] for c in d["calls"]] == ["T-AR-0001-C1", "T-AR-0001-C2"]
    assert d["calls"][0]["version"] == 2 and d["calls"][0]["card"] == {"summary": "new read"}  # latest only
    assert d["calls"][0]["transcript_id"] == "T-AR-0001-TX1"
    assert [i["item_id"] for i in d["items"]] == ["T-AR-0001-I1", "T-AR-0001-I2"]
    assert [p["promise_key"] for p in d["promises"]] == ["K1", "K2"]
    assert d["promises"][0]["mark"] == {
        "mark": "sent",
        "marked_at": "2026-11-02T04:30:00.000000Z",
        "marked_by": USER,
    }
    assert d["promises"][0]["due_on"] == "2026-11-05" and d["promises"][1]["mark"] is None
    assert d["persona"]["code"] == "P07" and d["factors"][0]["quote_speaker"] == "advisor"
    # nothing about the lead beyond its id: no lead fact column appears anywhere
    for word in ("status_bucket", "owner", "phone", "email", "city", "course"):
        assert word not in snap.doc_json
    # the same bytes in a session with another time zone
    other = new_wconn()
    other.execute("set timezone to 'Asia/Kolkata'")
    again = snapshot_from_text(docs(other, ["T-AR-0001"])["T-AR-0001"])
    assert again.doc_json == snap.doc_json and again.content_digest == snap.content_digest
    assert canonical(parse_doc(snap.doc_json)) == snap.doc_json


def test_documents_leave_out_erased_leads_and_refuse_bad_ids(su, wconn):
    add_analysis(su, "T-AR-0001")
    su.execute(
        "insert into private.erasure_suppression (lead_id, requested_by) values ('T-AR-0001', 'admin')"
    )
    assert docs(wconn, ["T-AR-0001"]) == {}
    assert changed(wconn) == []
    with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
        wconn.execute("select * from worker.archive_docs(%s)", [["bad id!"]])


# ------------------------------------------------------------------ changed leads and marks
def test_changed_leads_page_through_any_tie_and_carry_their_mark(su, wconn):
    for i in range(5):
        add_lead(su, f"T-AR-{i:04d}")
        su.execute(
            "insert into private.lead_persona (lead_id, persona_code, changed_at) values (%s, 'P01', %s)",
            [f"T-AR-{i:04d}", "2026-11-01 00:00:00+00"],  # all five share one changed_at
        )
    add_lead(su, "T-AR-ITEM")  # items only: the earliest time
    su.execute(
        "insert into private.lead_item (item_id, lead_id, kind, method)"
        " values ('T-IT-9', 'T-AR-ITEM', 'question', 'read')"
    )
    add_lead(su, "T-AR-QUIET")  # no analysis at all: never listed
    first = changed(wconn, limit=3)
    assert [r[0] for r in first] == ["T-AR-ITEM", "T-AR-0000", "T-AR-0001"]
    assert first[0][1] == datetime(2000, 1, 1, tzinfo=UTC)
    rest = changed(wconn, first[-1][1], first[-1][0], limit=10)
    assert [r[0] for r in rest] == ["T-AR-0002", "T-AR-0003", "T-AR-0004"]
    assert all(r[2] is None for r in first + rest)
    with transaction(wconn):
        n = wconn.execute("select worker.mark_archived(%s)", [Jsonb([
            {"lead_id": "T-AR-0002", "archived_at": "2026-11-03T00:00:00.000000Z", "analysed_at": None,
             "digest": "a" * 64},
            {"lead_id": "T-AR-GONE", "archived_at": "2026-11-03T00:00:00.000000Z", "analysed_at": None,
             "digest": "b" * 64},
        ])]).fetchone()[0]  # fmt: skip
    assert n == 1 and marks(su) == {"T-AR-0002": "a" * 64}
    assert {r[0]: r[2] for r in changed(wconn)}["T-AR-0002"] == "a" * 64
    for bad in ([{"lead_id": "T-AR-0002", "archived_at": None, "digest": "a" * 64}],
                [{"lead_id": "T-AR-0002", "archived_at": "2026-11-03T00:00:00Z", "digest": "short"}],
                {"not": "an array"}):  # fmt: skip
        with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select worker.mark_archived(%s)", [Jsonb(bad)])
    with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
        wconn.execute("select * from worker.archive_changed(null, null, 0)")
    # a mark goes with its lead
    su.execute("delete from private.lead where lead_id = 'T-AR-0002'")
    assert marks(su) == {}


# ------------------------------------------------------------------ the nightly step
def test_off_and_on_without_configuration_do_nothing(su, worker_url):
    add_analysis(su, "T-AR-0001")
    assert run_archive_mirror(_connect(worker_url), ArchiveSettings(), None) == {"mode": "off"}
    assert run_archive_mirror(_connect(worker_url), ON, None) == {"mode": "on", "skipped": "not configured"}
    assert marks(su) == {} and state(su) is None


def test_the_dry_run_counts_and_writes_nothing(su, worker_url):
    add_analysis(su, "T-AR-0001")
    add_analysis(su, "T-AR-0002")
    su.execute(
        "insert into private.erasure_suppression (lead_id, requested_by) values ('T-AR-GONE', 'admin')"
    )
    got = run_archive_mirror(_connect(worker_url), ArchiveSettings(mode="dry_run", batch=100), None)
    assert got["mode"] == "dry_run" and got["would_send"] == 2 and got["backfill"] == 2 and got["bytes"] > 0
    assert got["erased_pending"] == 1 and got["finished"] is True and "load_jobs" not in got
    assert marks(su) == {} and state(su) is None and state(su, ERASED_SOURCE) is None


def test_on_sends_marks_skips_unchanged_and_sends_changes_again(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    su.execute(
        "insert into private.erasure_suppression (lead_id, requested_by) values ('T-AR-GONE', 'admin')"
    )
    writer = ready_writer()
    tables = ArchiveTables(CONFIG, writer)
    clock = iter(datetime(2026, 11, 3, 17, 30, tzinfo=UTC) + timedelta(minutes=m) for m in range(100))
    settings = ArchiveSettings(mode="on", batch=2, night_max=5000)
    got = run_archive_mirror(_connect(worker_url), settings, tables, now=lambda: next(clock))
    assert (got["sent"], got["backfill"], got["mirror"], got["pages"], got["erased_sent"]) == (3, 3, 0, 2, 1)
    assert got["load_jobs"] == ["job_001", "job_002", "job_003"] and got["finished"] is True
    rows = writer.rows(CONFIG.table)
    assert [r["lead_id"] for r in rows] == ["T-AR-0000", "T-AR-0001", "T-AR-0002"]
    assert all(r["reason"] == "backfill" and r["archived_at"].startswith("2026-11-03T17:3") for r in rows)
    assert marks(su) == {r["lead_id"]: r["content_digest"] for r in rows}
    assert writer.rows(CONFIG.erased) == [
        {"lead_id": "T-AR-GONE", "erased_at": writer.rows(CONFIG.erased)[0]["erased_at"]}
    ]
    kept = state(su)
    assert kept["after_lead"] == "T-AR-0002" and kept["night"]["sent"] == 3
    archived = su.execute(
        "select archived_at from private.lead_archive_mark where lead_id = 'T-AR-0000'"
    ).fetchone()[0]
    assert archived == datetime(2026, 11, 3, 17, 30, tzinfo=UTC)

    # the next night: nothing changed, nothing sent (the hour of overlap is read and skipped)
    got = run_archive_mirror(
        _connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: next(clock)
    )
    assert got["sent"] == 0 and got["unchanged"] == 3 and len(writer.loads) == 4  # one more erased page
    # a user marks a promise: that lead goes again, as a change
    su.execute(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, marked_at, mark)"
        " values ('T-AR-0001', 'K2', %s, now(), 'not_needed')",
        [USER],
    )
    got = run_archive_mirror(
        _connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: next(clock)
    )
    assert (got["sent"], got["mirror"]) == (1, 1)
    last = writer.rows(CONFIG.table)[-1]
    assert (
        last["lead_id"] == "T-AR-0001"
        and last["reason"] == "mirror"
        and marks(su)["T-AR-0001"] == last["content_digest"]
    )


def test_a_failed_load_marks_nothing_and_keeps_the_position(su, worker_url):
    for i in range(4):
        add_analysis(su, f"T-AR-{i:04d}")
    writer = ready_writer()
    writer.fail_load_at = 2
    settings = ArchiveSettings(mode="on", batch=2)
    with pytest.raises(ArchiveLoadFailed):
        run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))
    assert set(marks(su)) == {"T-AR-0000", "T-AR-0001"}  # the first page only
    kept = state(su)
    assert kept["after_lead"] == "T-AR-0001" and kept["night"]["failed"] == "ArchiveLoadFailed"
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))
    assert got["sent"] == 2 and set(marks(su)) == {f"T-AR-{i:04d}" for i in range(4)}


def test_the_night_limit_and_a_missing_table(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    writer = ready_writer()
    got = run_archive_mirror(_connect(worker_url), ArchiveSettings(mode="on", batch=100, night_max=2),
                             ArchiveTables(CONFIG, writer))  # fmt: skip
    assert got["sent"] == 2 and got["finished"] is False and set(marks(su)) == {"T-AR-0000", "T-AR-0001"}
    got = run_archive_mirror(_connect(worker_url), ArchiveSettings(mode="on", batch=100, night_max=2),
                             ArchiveTables(CONFIG, writer))  # fmt: skip
    assert got["sent"] == 1 and got["finished"] is True and len(marks(su)) == 3
    empty = FakeArchiveWriter()
    with pytest.raises(ArchiveNotReady):
        run_archive_mirror(_connect(worker_url), ON, ArchiveTables(CONFIG, empty))
    assert empty.loads == []


def test_an_invalid_document_is_skipped_and_fails_the_step(su, worker_url, monkeypatch):
    for i in range(2):
        add_analysis(su, f"T-AR-{i:04d}")
    import hub_worker.archive.mirror as mirror

    real = mirror.snapshot_from_text

    def broken(text: str):
        snap = real(text)
        if snap.lead_id == "T-AR-0000":
            raise DocError("schema_unknown", "an invented newer version")
        return snap

    monkeypatch.setattr(mirror, "snapshot_from_text", broken)
    writer = ready_writer()
    with pytest.raises(MirrorFailed):
        run_archive_mirror(_connect(worker_url), ON, ArchiveTables(CONFIG, writer))
    assert set(marks(su)) == {"T-AR-0001"} and state(su)["night"]["invalid"] == 1
