"""The nightly persona and approach figures count leads removed with their analysis through their
removal records while their leads are not stored, or are back with the restore pending or failed
and no live rows yet, so the figures are the same before and after removing an invented cohort,
while one of them is back waiting for its restore, and after the restore (counted from the record
or from the live rows, never both). Real Postgres, role hub_worker, a fake warehouse; every id,
code and text is invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fakes.fake_archive import FakeArchiveWriter, shape_of
from fakes.fake_archive_reads import FakeArchiveReads

from hub_worker.archive.config import ArchiveConfig
from hub_worker.archive.mirror import run_archive_mirror
from hub_worker.archive.restore import restore_pending
from hub_worker.archive.schema import ERASED, TABLE
from hub_worker.archive.writer import ArchiveTables
from hub_worker.db import connect
from hub_worker.db.connection import transaction
from hub_worker.retention.settings import ArchiveSettings, RestoreSettings, RetentionSettings
from hub_worker.retention.step import run_retention
from hub_worker.stats import write_approach_stats, write_persona_stats
from hub_worker.workdays import IST

KEPT = lambda: None  # noqa: E731  # the archive table keeps its rows
CONFIG = ArchiveConfig("p-proj1.arch.snap_v1", "p-proj1.arch.snap_erased", "p-proj1.arch.snap_latest")
PIDS = ("P71", "P72")
NEW = "per_call_test"
T0 = datetime.now(UTC).replace(microsecond=0)
TODAY = T0.astimezone(IST).date()
DAY = timedelta(days=1)
# the cohort: (lead, persona, suggested, method, enrolled, prior customer, soft-removed, sale days ago,
# exchanges [(theme, approach, outcome, has a reply, before the sale, raised days ago)])
COHORT = (
    (
        "T-ST-01",
        "P71",
        None,
        NEW,
        False,
        False,
        False,
        None,
        [("OBJ_X01", "APP_X1", "advanced", True, True, 450), ("OBJ_X02", None, "pushback", False, True, 440)],
    ),
    (
        "T-ST-02",
        "P71",
        None,
        "whole_lead_test",
        True,
        False,
        False,
        420,
        [("OBJ_X01", "APP_X1", "advanced", True, True, 450)],
    ),
    (
        "T-ST-03",
        "P71",
        None,
        NEW,
        True,
        True,
        False,
        300,
        [("OBJ_X01", "APP_X2", "neutral", False, True, 450)],
    ),
    (
        "T-ST-04",
        "P72",
        None,
        NEW,
        False,
        False,
        False,
        None,
        [
            ("OBJ_X01", "APP_X2", "unanswered", False, None, 460),
            ("OBJ_X01", "APP_X1", "advanced", True, True, 455),
        ],
    ),
    (
        "T-ST-05",
        "PROV",
        "P72",
        NEW,
        False,
        False,
        False,
        None,
        [("OBJ_X03", "APP_X1", "advanced", True, True, 450)],
    ),
    (
        "T-ST-06",
        "P72",
        None,
        NEW,
        False,
        False,
        True,
        None,
        [("OBJ_X01", "APP_X1", "advanced", True, True, 450)],
    ),
)


@pytest.fixture(autouse=True)
def personas(su):
    su.execute("update private.app_flag set value = 'false' where name = 'retention_hold'")
    for pid in PIDS:
        su.execute(
            "insert into app.persona (pid, name) values (%s, %s) on conflict do nothing",
            [pid, f"Invented persona {pid}"],
        )
    yield
    for table in ("persona_stat", "approach_stat", "persona"):
        su.execute(f"delete from app.{table} where pid = any(%s)", [list(PIDS)])


def cohort_lead(su, lead_id, code, suggested, method, enrolled, prior, removed, sale_days, exchanges) -> None:
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date, last_attempt_at, enrolled,"
        " prior_customer, sale_date, removed_at) values (%s, 'fu', 'followup', %s, %s, %s, %s, %s, %s)",
        [
            lead_id,
            TODAY - 500 * DAY,
            T0 - 450 * DAY,
            enrolled,
            prior,
            None if sale_days is None else TODAY - sale_days * DAY,
            T0 - 100 * DAY if removed else None,
        ],
    )
    su.execute(
        "insert into private.lead_persona (lead_id, persona_code, persona_suggested, method)"
        " values (%s, %s, %s, %s)",
        [lead_id, code, suggested, method],
    )
    for n, (theme, approach, outcome, reply, before, days) in enumerate(exchanges, 1):
        call = f"{lead_id}-C{n}"
        su.execute(
            "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
            " values (%s, %s, %s, 400000, true)",
            [call, lead_id, T0 - days * DAY],
        )
        su.execute(
            "insert into private.objection_exchange (exchange_id, lead_id, call_id, objection_theme,"
            " advisor_turn, outcome, approach_code, before_sale) values (%s, %s, %s, %s, %s, %s, %s, %s)",
            [
                f"{lead_id}-E{n}",
                lead_id,
                call,
                theme,
                "We can help" if reply else None,
                outcome,
                approach,
                before,
            ],
        )


def figures(su, wconn) -> tuple[dict, list]:
    write_persona_stats(wconn, NEW, as_of=TODAY)
    write_approach_stats(wconn, as_of=TODAY)
    persona = dict(
        su.execute(
            "select pid, stats from app.persona_stat where pid = any(%s) and as_of = %s", [list(PIDS), TODAY]
        ).fetchall()
    )
    approach = su.execute(
        "select pid, objection_theme, approach_code, leads, enrolled, rate, rate_low, rate_high, gate_passed,"
        " example_exchange_ids from app.approach_stat where pid = any(%s) and as_of = %s order by 1, 2, 3",
        [list(PIDS), TODAY],
    ).fetchall()
    return persona, approach


def _connect(url):
    return lambda: connect(url, application_name="hub-worker-test")


def test_the_figures_are_the_same_before_and_after_a_cohort_leaves_and_after_one_comes_back(
    su, wconn, worker_url
):
    for row in COHORT:
        cohort_lead(su, *row)
    # a working lead stays live beside them
    cohort_lead(
        su,
        "T-ST-LIVE",
        "P71",
        None,
        NEW,
        False,
        False,
        False,
        None,
        [("OBJ_X01", "APP_X1", "advanced", True, True, 400)],
    )
    su.execute(
        "update private.lead set last_attempt_at = now() - interval '2 days' where lead_id = 'T-ST-LIVE'"
    )
    before = figures(su, wconn)
    persona, approach = before
    assert (
        persona["P71"]["leads"] == 4
        and persona["P71"]["enrolled"] == 1
        and persona["P72"]["provisional"] == 1
    )
    assert persona["P72"]["leads"] == 1  # the soft-removed lead is not counted
    assert approach and any(r[4] for r in approach)  # some units enrolled within the 60 days

    writer = FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE), CONFIG.erased: shape_of(ERASED)})
    run_archive_mirror(
        _connect(worker_url),
        ArchiveSettings(mode="on", batch=100, sweep_days=31),
        ArchiveTables(CONFIG, writer),
    )
    reads = FakeArchiveReads()
    reads.load(writer.rows(CONFIG.table))
    settings = RetentionSettings(mode="on", analysed_mode="on", keep_enrolled=False)
    got = run_retention(_connect(worker_url), settings, reader=reads, archive_check=KEPT)
    assert got["analysed"]["retired"] == len(COHORT)
    assert su.execute("select count(*) from private.lead where lead_id like 'T-ST-0%'").fetchone()[0] == 0
    assert figures(su, wconn) == before

    # one comes back and is restored: counted once, from its live rows again
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage, entry_date, enrolled, sale_date)"
        " values ('T-ST-02', 'fu', 'followup', %s, true, %s)",
        [TODAY - 500 * DAY, TODAY - 420 * DAY],
    )
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " values ('T-ST-02-C1', 'T-ST-02', %s, 400000, true)",
        [T0 - 450 * DAY],
    )
    with transaction(wconn):
        wconn.execute("select worker.restore_mark_pending(%s)", [["T-ST-02"]])
    # while it is back but not restored (pending, then failed), it counts from its record, once
    assert figures(su, wconn) == before
    su.execute("update private.lead_retired set restore_state = 'failed', restore_error = 'read_error'"
               " where lead_id = 'T-ST-02'")  # fmt: skip
    assert figures(su, wconn) == before
    su.execute("update private.lead_retired set restore_state = 'pending', restore_error = null"
               " where lead_id = 'T-ST-02'")  # fmt: skip
    # after the restore, from its live rows: the record is gone, never both
    assert restore_pending(wconn, reads, RestoreSettings())["restored"] == 1
    assert figures(su, wconn) == before


def test_erased_leads_leave_the_figures(su, wconn, worker_url):
    cohort_lead(su, *COHORT[0])
    writer = FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE), CONFIG.erased: shape_of(ERASED)})
    run_archive_mirror(
        _connect(worker_url),
        ArchiveSettings(mode="on", batch=100, sweep_days=31),
        ArchiveTables(CONFIG, writer),
    )
    reads = FakeArchiveReads()
    reads.load(writer.rows(CONFIG.table))
    run_retention(
        _connect(worker_url),
        RetentionSettings(mode="on", analysed_mode="on"),
        reader=reads,
        archive_check=KEPT,
    )
    assert figures(su, wconn)[0]["P71"]["leads"] == 1
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('T-ST-01', 'ops')")
    assert figures(su, wconn)[0]["P71"]["leads"] == 0  # the trigger deleted its record
    with transaction(wconn):
        assert wconn.execute("select count(*) from worker.retired_units('infinity'::date)").fetchone()[0] == 0
