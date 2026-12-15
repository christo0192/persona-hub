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
from hub_worker.archive.doc import canonical, parse_doc, snapshot_from_text
from hub_worker.archive.mirror import (
    ERASED_SOURCE,
    LANE,
    STATE_SOURCE,
    MirrorFailed,
    db_digest,
    overdue_slices,
    run_archive_mirror,
)
from hub_worker.archive.schema import ERASED, TABLE
from hub_worker.archive.writer import ArchiveLoadFailed, ArchiveNotReady, ArchiveTables
from hub_worker.db import connect
from hub_worker.db.connection import transaction
from hub_worker.retention.settings import ArchiveSettings
from hub_worker.workdays import IST

CONFIG = ArchiveConfig("p-proj1.arch.snap_v1", "p-proj1.arch.snap_erased", "p-proj1.arch.snap_latest")
USER = "00000000-0000-0000-0000-0000000000ab"
ON = ArchiveSettings(mode="on", batch=100, night_max=5000)
SWEEP_EVERY_NIGHT = ArchiveSettings(mode="on", batch=100, sweep_days=1)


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
            "select lead_id, changed_at, archived_digest, stale from worker.archive_changed(%s, %s, %s)",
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


def quiet_night(su, ids: list[str], days: int = 31, hour: int = 17) -> datetime:
    """A time whose full-check slice (of `days`) holds none of `ids`, so a test that is about the
    changed-leads order sees no full-check sends (the slice follows the IST day number)."""
    used = {
        r[0]
        for r in su.execute(
            "select (('x' || substr(md5(u.id), 1, 7))::bit(28)::integer %% %s)"
            " from unnest(%s::text[]) u (id)",
            [days, ids],
        ).fetchall()
    }
    free = next(s for s in range(days) if s not in used)
    day = datetime(2026, 11, 3, tzinfo=UTC).date()
    while day.toordinal() % days != free:
        day += timedelta(days=1)
    return datetime(day.year, day.month, day.day, hour, 30, tzinfo=UTC)


def sweep(conn, slices: int, slice_: int, after: str | None, limit: int) -> dict:
    with transaction(conn):
        return conn.execute(
            "select worker.archive_sweep(%s, %s, %s, %s)", [slices, slice_, after, limit]
        ).fetchone()[0]


def marks(su) -> dict[str, str]:
    return dict(su.execute("select lead_id, content_digest from private.lead_archive_mark").fetchall())


# ------------------------------------------------------------------ the document
def test_the_sql_document_matches_the_python_shape_and_keeps_its_bytes(su, wconn, new_wconn):
    add_analysis(su, "T-AR-0001")
    for source, source_id, kind, days in (
        ("persona_hub", "persona_change:T-AR-0001-C1", "persona_change", 1),
        ("persona_hub", "persona_change:T-AR-0001-C2", "persona_change", 0),
        ("salesforce", "task:T-TASK-1", "task", 0),  # CRM activity: not the archive's
    ):
        su.execute(
            "insert into private.activity_event"
            " (source, source_id, lead_id, occurred_at, kind, title, detail)"
            " values (%s, %s, 'T-AR-0001', timestamptz '2026-11-02 04:30:00+00' + make_interval(days => %s),"
            ' %s, \'Persona changed\', \'{"from": "P01", "to": "P07"}\')',
            [source, source_id, days, kind],
        )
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
    assert d["promises"][0]["mark"] == {"mark": "sent", "marked_at": "2026-11-02T04:30:00.000000Z"}
    assert USER not in snap.doc_json and "marked_by" not in snap.doc_json  # no user id
    assert [e["source_id"] for e in d["persona_events"]] == ["persona_change:T-AR-0001-C2",
                                                          "persona_change:T-AR-0001-C1"]  # fmt: skip
    assert d["persona_events"][0]["detail"] == {"from": "P01", "to": "P07"}
    assert d["persona_events"][1]["occurred_at"] == "2026-11-03T04:30:00.000000Z"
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
             "digest": "a" * 64, "db_digest": "c" * 64},
            {"lead_id": "T-AR-GONE", "archived_at": "2026-11-03T00:00:00.000000Z", "analysed_at": None,
             "digest": "b" * 64, "db_digest": "c" * 64},
        ])]).fetchone()[0]  # fmt: skip
    assert n == 1 and marks(su) == {"T-AR-0002": "a" * 64}
    assert {r[0]: r[2] for r in changed(wconn)}["T-AR-0002"] == "a" * 64
    for bad in ([{"lead_id": "T-AR-0002", "archived_at": None, "digest": "a" * 64, "db_digest": "c" * 64}],
                [{"lead_id": "T-AR-0002", "archived_at": "2026-11-03T00:00:00Z", "digest": "a" * 64}],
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
        "insert into private.erasure_suppression (lead_id, requested_by, requested_at)"
        " values ('T-AR-GONE', 'admin', now() - interval '2 hours')"
    )
    writer = ready_writer()
    tables = ArchiveTables(CONFIG, writer)
    base = quiet_night(su, [f"T-AR-{i:04d}" for i in range(3)])
    clock = iter(base + timedelta(minutes=m) for m in range(100))
    settings = ArchiveSettings(mode="on", batch=2, night_max=5000, sweep_days=31)
    got = run_archive_mirror(_connect(worker_url), settings, tables, now=lambda: next(clock))
    assert (got["sent"], got["backfill"], got["mirror"], got["pages"], got["erased_sent"]) == (3, 3, 0, 2, 1)
    assert got["sweep_checked"] == 0 and got["sweep_finished"] is True and got["out_of_time"] is False
    assert got["load_jobs"] == ["job_001", "job_002", "job_003"] and got["finished"] is True
    rows = writer.rows(CONFIG.table)
    assert [r["lead_id"] for r in rows] == ["T-AR-0000", "T-AR-0001", "T-AR-0002"]
    assert all(r["reason"] == "backfill" and r["archived_at"][11:15] == "17:3" for r in rows)
    assert marks(su) == {r["lead_id"]: r["content_digest"] for r in rows}
    assert writer.rows(CONFIG.erased) == [
        {"lead_id": "T-AR-GONE", "erased_at": writer.rows(CONFIG.erased)[0]["erased_at"]}
    ]
    kept = state(su)
    assert kept["after_lead"] == "T-AR-0002" and kept["night"]["sent"] == 3
    archived = su.execute(
        "select archived_at from private.lead_archive_mark where lead_id = 'T-AR-0000'"
    ).fetchone()[0]
    assert archived == base + timedelta(minutes=1)  # the first time read went to tonight's slice

    # the next night: nothing changed, nothing sent (the hour of overlap is read and skipped)
    got = run_archive_mirror(
        _connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: next(clock)
    )
    assert got["sent"] == 0 and got["unchanged"] == 3 and got["erased_sent"] == 0  # a quiet night
    assert got["docs_read"] == 0 and len(writer.loads) == 3  # unchanged leads are not even downloaded
    # a user marks a promise: that lead goes again, as a change
    su.execute(
        "insert into private.promise_mark (lead_id, promise_key, marked_by, marked_at, mark)"
        " values ('T-AR-0001', 'K2', %s, now(), 'not_needed')",
        [USER],
    )
    got = run_archive_mirror(
        _connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: next(clock)
    )
    assert (got["sent"], got["mirror"], got["docs_read"]) == (1, 1, 1)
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
    settings = ArchiveSettings(mode="on", batch=2, sweep_days=31)
    night = quiet_night(su, [f"T-AR-{i:04d}" for i in range(4)])
    with pytest.raises(ArchiveLoadFailed) as info:
        run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert "job_002" in str(info.value) and "invalid" in str(info.value)
    assert set(marks(su)) == {"T-AR-0000", "T-AR-0001"}  # the first page only
    kept = state(su)
    assert kept["after_lead"] == "T-AR-0001" and kept["night"]["failed"] == "ArchiveLoadFailed"
    assert kept["night"]["failed_job"] == "job_002" and kept["night"]["failed_reasons"] == ["invalid"]
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert got["sent"] == 2 and set(marks(su)) == {f"T-AR-{i:04d}" for i in range(4)}


def test_the_night_limit_and_a_missing_table(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    writer = ready_writer()
    limited = ArchiveSettings(mode="on", batch=100, night_max=2, sweep_days=31)
    night = quiet_night(su, [f"T-AR-{i:04d}" for i in range(3)])
    got = run_archive_mirror(_connect(worker_url), limited, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert got["sent"] == 2 and got["finished"] is False and set(marks(su)) == {"T-AR-0000", "T-AR-0001"}
    got = run_archive_mirror(_connect(worker_url), limited, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert got["sent"] == 1 and got["finished"] is True and len(marks(su)) == 3
    empty = FakeArchiveWriter()
    with pytest.raises(ArchiveNotReady):
        run_archive_mirror(_connect(worker_url), ON, ArchiveTables(CONFIG, empty))
    assert empty.loads == []


@pytest.mark.parametrize("sweep_days", [31, 1])  # the changed leads, then the full check
def test_a_page_far_larger_than_the_day_limit_drains_over_days_without_skipping(
    su, wconn, worker_url, sweep_days
):
    ids = [f"T-AR-{i:04d}" for i in range(5)]
    for lead in ids:
        add_analysis(su, lead)
    size = len(snapshot_from_text(docs(wconn, ["T-AR-0000"])["T-AR-0000"]).doc_json)
    # one page of all five; room for two documents a UTC day
    settings = ArchiveSettings(mode="on", batch=100, sweep_days=sweep_days, query_max_bytes=size * 10)
    writer = ready_writer()
    night = quiet_night(su, ids)
    sent: list[str] = []
    for day in range(3):
        when = night + timedelta(days=31 * day)  # later UTC days of the same full-check slice
        tables = ArchiveTables(CONFIG, writer)
        got = run_archive_mirror(_connect(worker_url), settings, tables, now=lambda w=when: w)
        new = [r["lead_id"] for r in writer.rows(CONFIG.table)][len(sent):]
        assert got["sent"] == len(new) and got.get("oversize", 0) == 0
        sent += new
        assert got.get("stopped") == ("day_bytes" if day < 2 else None)
    assert sent == ids  # in order, none skipped, none twice
    assert set(marks(su)) == set(ids)


def test_a_document_above_the_day_limit_is_sent_alone(su, wconn, worker_url):
    ids = [f"T-AR-{i:04d}" for i in range(2)]
    for lead in ids:
        add_analysis(su, lead)
    size = len(snapshot_from_text(docs(wconn, ["T-AR-0000"])["T-AR-0000"]).doc_json)
    # the day's limit: half a document
    settings = ArchiveSettings(mode="on", batch=100, sweep_days=31, query_max_bytes=size * 2)
    writer = ready_writer()
    night = quiet_night(su, ids)
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert (got["sent"], got["oversize"], got["stopped"]) == (1, 1, "day_bytes")
    assert set(marks(su)) == {"T-AR-0000"} and state(su)["after_lead"] == "T-AR-0000"
    nxt = night + timedelta(days=31)
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: nxt)
    assert (got["sent"], got["oversize"]) == (1, 1) and set(marks(su)) == set(ids)


def test_a_utc_days_documents_stay_under_a_quarter_of_the_read_back_cap(su, wconn, worker_url):
    ids = [f"T-AR-{i:04d}" for i in range(3)]
    for lead in ids:
        add_analysis(su, lead)
    size = len(snapshot_from_text(docs(wconn, ["T-AR-0000"])["T-AR-0000"]).doc_json)
    # room for two documents a UTC day: the quarter of the cap is 2.5 documents
    settings = ArchiveSettings(mode="on", batch=1, sweep_days=31, query_max_bytes=size * 10)
    writer = ready_writer()
    night = quiet_night(su, ids)
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: night)
    assert (got["sent"], got["stopped"], got["finished"]) == (2, "day_bytes", False)
    assert got["day_bytes"] == 2 * size and set(marks(su)) == {"T-AR-0000", "T-AR-0001"}
    kept = state(su)
    assert kept["day_bytes"] == {"day": night.date().isoformat(), "bytes": 2 * size}
    assert kept["after_lead"] == "T-AR-0001"  # the position stays behind what was not sent
    # a second run on the same UTC day continues the sum: nothing more goes
    tables = ArchiveTables(CONFIG, writer)
    again = run_archive_mirror(_connect(worker_url), settings, tables, now=lambda: night)
    assert (again["sent"], again["stopped"]) == (0, "day_bytes") and len(writer.loads) == 2
    # the next UTC day the rest goes
    nxt = night + timedelta(days=31)  # the same slice of the full check, a later day
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer), now=lambda: nxt)
    assert got["sent"] == 1 and "stopped" not in got and len(marks(su)) == 3


def test_an_invalid_document_is_counted_and_the_rest_of_its_page_goes_on(su, worker_url):
    ids = [f"T-AR-{i:04d}" for i in range(3)]
    for lead in ids:
        add_analysis(su, lead)
    # a NULL inside an array column: the row cannot be built for this lead
    su.execute(
        "update private.lead_insight set source_calls = array['T-AR-0001-C1', null]"
        " where lead_id = 'T-AR-0001'"
    )
    writer = ready_writer()
    settings = ArchiveSettings(mode="on", batch=100, sweep_days=31)
    with pytest.raises(MirrorFailed):
        run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer),
                           now=lambda: quiet_night(su, ids))  # fmt: skip
    assert set(marks(su)) == {"T-AR-0000", "T-AR-0002"}
    assert [r["lead_id"] for r in writer.rows(CONFIG.table)] == ["T-AR-0000", "T-AR-0002"]
    kept = state(su)
    assert kept["after_lead"] == "T-AR-0002" and kept["night"]["invalid"] == 1  # the position moved on
    assert kept["night"]["failed"] == "MirrorFailed" and kept["night"]["invalid_codes"] == {"RowMismatch": 1}
    # once the data is right, the next night sends it
    su.execute(
        "update private.lead_insight set source_calls = array['T-AR-0001-C1'] where lead_id = 'T-AR-0001'"
    )
    got = run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, writer))
    assert got["invalid"] == 0 and len(marks(su)) == 3 and got["backfill"] == 1  # no mark yet: backfill


# ------------------------------------------------------------------ the full check
def test_the_slices_cover_every_analysed_lead_once_a_cycle(su, wconn):
    ids = [f"T-AR-{i:04d}" for i in range(40)]
    for lead in ids:
        add_lead(su, lead)
        su.execute(
            "insert into private.lead_item (item_id, lead_id, kind, method)"
            " values (%s, %s, 'question', 'read')",
            [f"{lead}-I", lead],
        )
    add_lead(su, "T-AR-QUIET")  # no analysis: never in a slice
    seen: list[str] = []
    checked = 0
    for s in range(7):
        after = None
        while True:
            got = sweep(wconn, 7, s, after, 5)
            if got["checked"] == 0:
                break
            checked += got["checked"]
            seen.extend(x["lead_id"] for x in got["stale"])  # none has a mark: every one differs
            assert all(x["marked"] is False for x in got["stale"])
            after = got["last_lead"]
    assert sorted(seen) == ids and checked == len(ids)  # each once, none twice
    for bad in ((0, 0), (7, 7), (32, 0)):
        with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
            wconn.execute("select * from worker.archive_sweep(%s, %s, null, 10)", list(bad))


def test_the_full_check_sends_what_the_changed_order_cannot_see(su, worker_url):
    add_analysis(su, "T-AR-A1", at="2026-11-05 10:00:00+00")
    add_analysis(su, "T-AR-A2", at="2026-11-05 10:00:00+00")
    add_analysis(su, "T-AR-B", at="2026-11-10 10:00:00+00")
    writer = ready_writer()
    first = run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, writer))
    assert first["backfill"] == 3 and first["sweep_checked"] == 3 and first["sweep_stale"] == 3
    before = marks(su)
    # no stamp moves for any of these
    su.execute("update private.lead_item set quote = 'Other words now' where item_id = 'T-AR-A1-I1'")
    su.execute("delete from private.lead_item where item_id = 'T-AR-A2-I2'")  # a shorter document
    add_analysis(su, "T-AR-C", at="2026-11-01 10:00:00+00")  # first written with an older stamp
    add_lead(su, "T-AR-D")  # items only
    su.execute(
        "insert into private.lead_item (item_id, lead_id, kind, method)"
        " values ('T-AR-D-I', 'T-AR-D', 'question', 'read')"
    )
    got = run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, writer))
    assert (got["sweep"], got["sweep_stale"], got["sweep_checked"], got["docs_read"]) == (2, 4, 5, 4)
    assert (got["backfill"], got["mirror"], got["sent"], got["sweep_finished"]) == (2, 0, 4, True)
    sent = {r["lead_id"]: r["reason"] for r in writer.rows(CONFIG.table)[3:]}
    assert sent == {"T-AR-A1": "sweep", "T-AR-A2": "sweep", "T-AR-C": "backfill", "T-AR-D": "backfill"}
    now = marks(su)
    assert now["T-AR-B"] == before["T-AR-B"] and now["T-AR-A1"] != before["T-AR-A1"] and len(now) == 5
    again = run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, writer))
    assert again["sent"] == 0 and again["sweep_checked"] == 5 and again["docs_read"] == 0  # checked in place


def test_the_time_budget_stops_after_the_current_page(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    ticks = iter([0.0, 0.0, 0.0, 0.0] + [61.0] * 10)  # start, the full check's two looks, one cursor page
    settings = ArchiveSettings(mode="on", batch=1, minutes=1, sweep_days=31)
    writer = ready_writer()
    night = quiet_night(su, [f"T-AR-{i:04d}" for i in range(3)])
    got = run_archive_mirror(
        _connect(worker_url),
        settings,
        ArchiveTables(CONFIG, writer),
        clock=lambda: next(ticks),
        now=lambda: night,
    )
    assert (got["sent"], got["out_of_time"], got["finished"], got["sweep_finished"]) == (1, True, False, True)
    assert state(su)["night"]["out_of_time"] is True and len(marks(su)) == 1


def test_the_database_digest_is_the_digest_of_the_document_the_worker_reads(su, wconn):
    add_analysis(su, "T-AR-0001")
    text = docs(wconn, ["T-AR-0001"])["T-AR-0001"]
    slice_ = su.execute("select ('x' || substr(md5('T-AR-0001'), 1, 7))::bit(28)::integer % 3").fetchone()[0]
    assert sweep(wconn, 3, slice_, None, 10)["stale"] == [{"lead_id": "T-AR-0001", "marked": False}]
    with transaction(wconn):
        wconn.execute("select worker.mark_archived(%s)", [Jsonb([{
            "lead_id": "T-AR-0001", "archived_at": "2026-11-03T00:00:00.000000Z", "analysed_at": None,
            "digest": "a" * 64, "db_digest": db_digest(text),
        }])])  # fmt: skip
    # the digest the full check and the change order compare is the digest of what archive_docs returned
    got = sweep(wconn, 3, slice_, None, 10)
    assert got["checked"] == 1 and got["stale"] == []
    assert [r[3] for r in changed(wconn)] == [False]
    su.execute("update private.lead_item set what = 'Edited' where item_id = 'T-AR-0001-I1'")
    assert sweep(wconn, 3, slice_, None, 10)["stale"] == [{"lead_id": "T-AR-0001", "marked": True}]
    assert [r[3] for r in changed(wconn)] == [True]


def test_a_cursor_at_its_limit_no_longer_starves_the_full_check_and_a_cut_slice_resumes(su, worker_url):
    ids = [f"T-AR-{i:04d}" for i in range(3)]
    for lead in ids:
        add_analysis(su, lead)
    writer = ready_writer()
    one = ArchiveSettings(mode="on", batch=100, night_max=1, sweep_days=1)
    got = run_archive_mirror(_connect(worker_url), one, ArchiveTables(CONFIG, writer))
    assert (got["sent"], got["sweep_checked"], got["sweep_finished"]) == (1, 3, False)  # checking is free
    assert state(su)["sweep"]["resume"] == {"0": "T-AR-0000"}
    got = run_archive_mirror(_connect(worker_url), one, ArchiveTables(CONFIG, writer))
    assert (got["sent"], got["sweep_checked"]) == (1, 2)  # resumed after the lead it stopped at
    got = run_archive_mirror(_connect(worker_url), one, ArchiveTables(CONFIG, writer))
    assert (got["sent"], got["sweep_checked"], got["sweep_finished"]) == (1, 1, True)
    kept = state(su)["sweep"]
    assert kept["resume"] == {} and "0" in kept["done"] and len(marks(su)) == 3


def test_overdue_slices_are_counted(su, worker_url):
    add_analysis(su, "T-AR-0001")
    today = datetime.now(UTC).astimezone(IST).date()
    old = (today - timedelta(days=30)).isoformat()
    su.execute(
        "insert into private.sync_state (lane, source, detail) values (%s, %s, %s)",
        [LANE, STATE_SOURCE, Jsonb({"sweep": {"slices": 7, "since": old, "done": {"1": old}}})],
    )
    got = run_archive_mirror(_connect(worker_url), ArchiveSettings(mode="dry_run", sweep_days=7), None)
    assert got["sweep_finished"] is True and got["sweep_overdue"] == 6  # tonight's slice is done, six are not
    assert overdue_slices({"since": today.isoformat()}, 7, today) == 0  # a new full check is not behind


def test_a_late_erasure_is_still_sent_and_a_quiet_night_sends_nothing(su, worker_url):
    writer = ready_writer()
    settings = ArchiveSettings(mode="on", sweep_days=31)
    assert (
        run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))["erased_sent"] == 0
    )
    # committed after that run read, but stamped before it started (a long transaction)
    su.execute(
        "insert into private.erasure_suppression (lead_id, requested_by, requested_at)"
        " values ('T-AR-LATE', 'admin', now() - interval '30 minutes')"
    )
    got = run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))
    assert got["erased_sent"] == 1 and [r["lead_id"] for r in writer.rows(CONFIG.erased)] == ["T-AR-LATE"]
    su.execute("update private.erasure_suppression set requested_at = now() - interval '3 hours'")
    assert (
        run_archive_mirror(_connect(worker_url), settings, ArchiveTables(CONFIG, writer))["erased_sent"] == 0
    )


def test_a_failing_full_check_still_lets_the_changed_leads_go(su, worker_url, monkeypatch):
    import hub_worker.archive.mirror as mirror

    for i in range(2):
        add_analysis(su, f"T-AR-{i:04d}")
    monkeypatch.setattr(mirror, "_SWEEP", "select worker.no_such_check(%s, %s, %s, %s)")
    writer = ready_writer()
    with pytest.raises(errors.UndefinedFunction):
        run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, writer))
    assert set(marks(su)) == {"T-AR-0000", "T-AR-0001"}  # sent by the changed-leads order
    night = state(su)["night"]
    assert (
        night["failed"] == "UndefinedFunction" and night["failed_in"] == "full_check" and night["sent"] == 2
    )


def test_a_slice_resumes_only_past_pages_that_were_sent(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    writer = ready_writer()
    writer.fail_load_at = 1  # the full check's first page
    one = ArchiveSettings(mode="on", batch=100, night_max=1, sweep_days=1)
    with pytest.raises(ArchiveLoadFailed):
        run_archive_mirror(_connect(worker_url), one, ArchiveTables(CONFIG, writer))
    kept = state(su)
    assert kept["sweep"].get("resume", {}) == {} and kept["night"]["failed_in"] == "full_check"
    assert set(marks(su)) == {"T-AR-0000"}  # the changed-leads order sent one
    got = run_archive_mirror(_connect(worker_url), one, ArchiveTables(CONFIG, writer))
    assert (got["sweep_checked"], got["sent"]) == (3, 1)  # the failed page is checked again from the start
    assert state(su)["sweep"]["resume"] == {"0": "T-AR-0001"}


def test_another_number_of_slices_starts_the_check_clean(su, worker_url):
    for i in range(3):
        add_analysis(su, f"T-AR-{i:04d}")
    su.execute(
        "insert into private.sync_state (lane, source, detail) values (%s, %s, %s)",
        [LANE, STATE_SOURCE, Jsonb({"sweep": {"slices": 7, "since": "2026-01-01",
                                              "resume": {"0": "T-AR-0002"}, "done": {"3": "2026-01-02"}}})],
    )  # fmt: skip
    got = run_archive_mirror(_connect(worker_url), SWEEP_EVERY_NIGHT, ArchiveTables(CONFIG, ready_writer()))
    assert got["sweep_checked"] == 3 and got["sweep_overdue"] == 0  # not resumed after T-AR-0002
    kept = state(su)["sweep"]
    assert kept["slices"] == 1 and kept["resume"] == {} and set(kept["done"]) == {"0"}
