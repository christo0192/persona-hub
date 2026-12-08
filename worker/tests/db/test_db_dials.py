"""The dials without a call row (HUB_FACTS_DIALS=on) through the facts run, against a real Postgres
as role hub_worker: what goes to lead_dial and what to call, the window replace (corrections,
deletions, moves, a backfill batch, a pulled lead), the window guard, leads that are not loaded,
suppressed or erased, one transaction, the dials switched off, the nightly prune, and the worker's
grants on the table. Every name and id here is invented."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from psycopg import errors
from psycopg.types.json import Jsonb

import hub_worker.__main__ as cli
from hub_worker.db import transaction
from hub_worker.service import Sources
from hub_worker.sources import CallRow, InMemoryFactsSource, InMemoryTranscriptSource, LeadRow, PersonRow
from hub_worker.sources.facts import mark_kept
from hub_worker.status_map import StatusMap
from hub_worker.sync import facts as facts_sync
from hub_worker.sync.backfill import BatchSource, Snapshot
from hub_worker.sync.dials import PersonIdTooLarge
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)  # 10:00 IST
WORKER = Path(__file__).resolve().parents[2]
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
ONE, TWO = "advisor.one@example.test", "advisor.two@example.test"


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


PEOPLE = [PersonRow(ONE, "Advisor One"), PersonRow(TWO, "Advisor Two")]
LEADS = [
    LeadRow(f"30000{i}", cycle_created_at=NOW - 10 * DAY, owner_name="Advisor One", lead_status="chasing")
    for i in (1, 2, 3)
]
TALKED = CallRow("C-TALK-1", "300001", NOW - DAY, 400_000, True, True, pa_email=ONE)  # sets the watermark


def dial(
    call_id: str,
    at: datetime,
    ms: int | None = 20_000,
    *,
    lead: str = "300001",
    pa: str | None = ONE,
    connected: bool = False,
) -> CallRow:
    return CallRow(call_id, lead, at, ms, connected, False, pa_email=pa)


def source(calls: list[CallRow], **kw) -> InMemoryFactsSource:
    values = dict(
        people_rows=PEOPLE,
        lead_rows=LEADS,
        call_rows=calls,
        dials_enabled=True,
        india_ids={"300001", "300002", "300003", "300005"},
    )
    values.update(kw)
    return InMemoryFactsSource(**values)


def run(wconn, status_map, calls, settings: FactsSettings | None = None, **kw):
    pull = kw.pop("pull_ids", ())
    return run_facts_sync(
        wconn, source(calls, **kw), status_map, settings or FactsSettings(), now=NOW, pull_ids=pull
    )


def packed(su, lead: str) -> list[tuple]:
    row = su.execute(
        "select dialled_at, duration_ms, pa_person_ids, first_at, last_at"
        " from private.lead_dial where lead_id = %s",
        [lead],
    ).fetchone()
    if row is None:
        return []
    a, m, p, first, last = row
    assert (first, last) == ((a[0], a[-1]) if a else (None, None))
    return list(zip(a, m, p, strict=True))


def pid(su, email: str) -> int:
    return su.execute("select person_id from private.person where email = %s", [email]).fetchone()[0]


# ---------------------------------------------------------------------------
# What goes where
# ---------------------------------------------------------------------------


def test_unconnected_dials_go_to_lead_dial_talked_to_call(wconn, su, status_map):
    t = NOW - DAY + HOUR
    report = run(
        wconn,
        status_map,
        [
            TALKED,
            dial("D-1", t),
            dial("D-2", t - HOUR, 0, pa=None),
            dial("D-3", t, 59_999, lead="300002", pa="nobody@example.test"),
        ],
    )
    assert report.ok
    assert [r[0] for r in su.execute("select call_id from private.call").fetchall()] == ["C-TALK-1"]
    one = pid(su, ONE)
    assert packed(su, "300001") == [(t - HOUR, 0, None), (t, 20_000, one)]
    assert packed(su, "300002") == [(t, 59_999, None)]  # an advisor HR does not know: not matched
    c = report.counts
    assert (c["calls_read"], c["dials_read"], c["dials_candidates"], c["dials_leads_written"]) == (1, 4, 3, 2)
    assert (c["dials_guard_held"], c["dials_too_old"], c["dials_rejected"]) == (0, 0, 0)
    # the calls watermark is the talked call's, as before
    mark = su.execute("select watermark from private.sync_state where source = 'calls'").fetchone()[0]
    assert mark == NOW - DAY
    assert su.execute("select detail from private.sync_state where source = 'dials'").fetchone()[0] == {
        "keep_days": 183
    }
    rows = su.execute("select rows from private.sync_run").fetchone()[0]
    assert rows["dials_leads_written"] == 2


def test_same_snapshot_twice_writes_nothing(wconn, su, status_map):
    calls = [TALKED, dial("D-1", NOW - DAY + HOUR), dial("D-2", NOW - 20 * DAY)]
    run(wconn, status_map, calls)
    before = su.execute("select xmin::text, lead_id from private.lead_dial").fetchall()
    report = run(wconn, status_map, calls)
    assert report.counts["dials_leads_written"] == 0 and report.counts["dials_leads_unchanged"] == 1
    assert su.execute("select xmin::text, lead_id from private.lead_dial").fetchall() == before


def test_correction_in_window_updates_the_dial(wconn, su, status_map):
    t = NOW - DAY + HOUR
    run(wconn, status_map, [TALKED, dial("D-1", t)])
    report = run(wconn, status_map, [TALKED, dial("D-1", t, 25_000, pa=TWO)])
    assert report.counts["dials_leads_written"] == 1
    assert packed(su, "300001") == [(t, 25_000, pid(su, TWO))]


def test_dial_that_becomes_talked_moves_to_call(wconn, su, status_map):
    t = NOW - DAY + HOUR
    run(wconn, status_map, [TALKED, dial("D-1", t)])
    run(wconn, status_map, [TALKED, dial("D-1", t, 90_000)])  # it lasted a minute and a half after all
    assert su.execute("select duration_ms from private.call where call_id = 'D-1'").fetchone()[0] == 90_000
    assert packed(su, "300001") == []
    assert su.execute("select first_at from private.lead_dial where lead_id = '300001'").fetchone() == (None,)


def test_call_row_never_listed_as_dial(wconn, su, status_map):
    run(wconn, status_map, [TALKED])
    # the source no longer counts the stored call as talked: it stays a call, never a dial
    report = run(
        wconn, status_map, [replace(TALKED, connected=False, connected_3min=False, duration_ms=5_000)]
    )
    assert su.execute("select count(*) from private.call where call_id = 'C-TALK-1'").fetchone()[0] == 1
    assert packed(su, "300001") == [] and report.counts["dials_candidates"] == 0


def test_dial_deleted_in_window_removed_outside_kept(wconn, su, status_map):
    old, new = NOW - 10 * DAY, NOW - DAY + 2 * HOUR
    run(wconn, status_map, [TALKED, dial("D-OLD", old), dial("D-NEW", new)])  # first run: the whole time line
    assert [r[0] for r in packed(su, "300001")] == [old, new]
    run(wconn, status_map, [TALKED])  # both gone from the source; the window is the last 3 days
    assert [r[0] for r in packed(su, "300001")] == [old]


def test_dial_moved_to_another_lead(wconn, su, status_map):
    t = NOW - DAY + HOUR
    run(wconn, status_map, [TALKED, dial("D-1", t)])
    run(wconn, status_map, [TALKED, dial("D-1", t, lead="300002")])
    assert packed(su, "300001") == [] and [r[0] for r in packed(su, "300002")] == [t]


# ---------------------------------------------------------------------------
# The window guard
# ---------------------------------------------------------------------------

GUARD = FactsSettings(dials_guard_min=3, dials_guard_ratio=0.5)


def test_guard_holds_on_a_shrunken_window(wconn, su, status_map):
    four = [dial(f"D-{n}", NOW - DAY + n * HOUR) for n in range(1, 5)]
    run(wconn, status_map, [TALKED, *four], GUARD)
    late = dial("D-9", NOW - DAY + 9 * HOUR)
    report = run(wconn, status_map, [TALKED, late], GUARD)  # 1 read against 4 stored: under half
    assert report.ok and report.counts["dials_guard_held"] == 1
    assert [r[0] for r in packed(su, "300001")] == [d.started_at for d in four] + [late.started_at]
    # with enough dials read, the window is replaced again
    report = run(wconn, status_map, [TALKED, *four[:3]], GUARD)
    assert report.counts["dials_guard_held"] == 0
    assert [r[0] for r in packed(su, "300001")] == [d.started_at for d in four[:3]]


def test_guard_holds_when_the_source_returns_nothing(wconn, su, status_map):
    four = [dial(f"D-{n}", NOW - DAY + n * HOUR) for n in range(1, 5)]
    run(wconn, status_map, [TALKED, *four], GUARD)
    report = run(wconn, status_map, [], GUARD)  # nothing read at all
    assert report.ok and report.counts["dials_guard_held"] == 1
    assert len(packed(su, "300001")) == 4


class TurningDay(InMemoryFactsSource):
    """A source whose calls window starts a day later when asked again: the clock passed the turn
    of the day while the calls were read (a run with no calls watermark reads from the source's
    working-set start, which moves at 00:00 UTC)."""

    asked = 0

    def calls_window(self, since):
        self.asked += 1
        return (NOW - 3 * DAY + (DAY if self.asked > 1 else timedelta(0)), None)


def test_a_window_that_moves_during_the_read_only_adds(wconn, su, status_map):
    older, newer = dial("D-OLD", NOW - 3 * DAY + HOUR), dial("D-NEW", NOW - DAY + HOUR)
    assert run(wconn, status_map, [TALKED, older, newer]).counts["dials_window_moved"] == 0
    # the read started a day later than the window first given, so it did not return D-OLD; which
    # window it used is not known, so nothing stored may be removed
    src = TurningDay(people_rows=PEOPLE, lead_rows=LEADS, call_rows=[TALKED, newer], dials_enabled=True,
                     india_ids={"300001", "300002", "300003"})  # fmt: skip
    report = run_facts_sync(wconn, src, status_map, FactsSettings(), now=NOW)
    assert report.ok and src.asked == 2
    assert (report.counts["dials_window_moved"], report.counts["dials_guard_held"]) == (1, 1)
    assert [r[0] for r in packed(su, "300001")] == [older.started_at, newer.started_at]


# ---------------------------------------------------------------------------
# Leads not loaded, suppressed, erased; outside the run
# ---------------------------------------------------------------------------


def test_suppressed_and_unknown_leads_not_written(wconn, su, status_map):
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('300003', 'test')")
    t = NOW - DAY + HOUR
    report = run(
        wconn,
        status_map,
        [TALKED, dial("D-1", t, lead="300003"), dial("D-2", t, lead="399999"), dial("bad id!", t)],
    )
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0
    assert (report.counts["dials_unknown_lead"], report.counts["dials_rejected"]) == (2, 1)


def test_a_stored_row_outside_the_run_is_left_alone(wconn, su, status_map):
    t = NOW - DAY + HOUR
    run(wconn, status_map, [TALKED, dial("D-1", t, lead="300002")])
    # the lead is no longer in this run's India list: the query could not have returned its dials
    report = run(wconn, status_map, [TALKED], india_ids={"300001", "300003"})
    assert [r[0] for r in packed(su, "300002")] == [t]
    assert report.counts["dials_leads_outside_run"] == 1


def test_erasing_a_lead_deletes_its_dials(wconn, su, status_map):
    run(wconn, status_map, [TALKED, dial("D-1", NOW - DAY + HOUR)])
    su.execute("delete from private.lead where lead_id = '300001'")
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0


def test_failure_later_in_run_rolls_back_dials(wconn, su, status_map, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("activity write failed")

    monkeypatch.setattr(facts_sync, "_write_activity", broken)
    with pytest.raises(RuntimeError):
        run(wconn, status_map, [TALKED, dial("D-1", NOW - DAY + HOUR)])
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0
    assert su.execute("select count(*) from private.sync_state where source = 'dials'").fetchone()[0] == 0
    assert su.execute("select status from private.sync_run").fetchone()[0] == "failed"


# ---------------------------------------------------------------------------
# A backfill batch and a pulled lead
# ---------------------------------------------------------------------------


class WindowMemory(InMemoryFactsSource):
    """The in-memory source with the backfill's calls_between and activity_between."""

    def calls_between(self, since: datetime, until: datetime | None) -> list[CallRow]:
        rows = [
            c for c in self.call_rows if c.started_at >= since and (until is None or c.started_at < until)
        ]
        return mark_kept(rows, self.call_keep)

    def activity_between(self, since, until):
        return []

    def query_stats(self):
        return {}


def test_backfill_batch_replaces_its_slice_only(wconn, su, status_map):
    d40, d20 = dial("D-40", NOW - 40 * DAY), dial("D-20", NOW - 20 * DAY)
    run(wconn, status_map, [TALKED, d40, d20])
    base = WindowMemory(
        people_rows=PEOPLE,
        lead_rows=LEADS,
        call_rows=[TALKED, dial("D-35", NOW - 35 * DAY), d20],
        dials_enabled=True,
        india_ids={"300001", "300002", "300003"},
    )
    batch = BatchSource(
        base, Snapshot(PEOPLE, LEADS, {"300001", "300002", "300003"}), NOW - 45 * DAY, NOW - 30 * DAY, None
    )
    report = run_facts_sync(wconn, batch, status_map, FactsSettings(), now=NOW)
    assert report.ok
    # D-40 is gone from the source inside the batch's slice; D-20 lies outside it and stays
    assert [r[0] for r in packed(su, "300001")] == [NOW - 35 * DAY, NOW - 20 * DAY]


def test_pulled_lead_gets_full_history(wconn, su, status_map):
    run(wconn, status_map, [TALKED])  # a watermark: later runs read the last 3 days only
    archive = [
        LeadRow("300005", cycle_created_at=NOW - 400 * DAY, owner_name="Advisor Two", lead_status="chasing")
    ]
    old = dial("D-OLD", NOW - 100 * DAY, lead="300005", pa=TWO)
    report = run(wconn, status_map, [TALKED, old], archive_rows=archive, pull_ids=["300005"])
    assert report.counts["leads_pulled"] == 1
    assert packed(su, "300005") == [(NOW - 100 * DAY, 20_000, pid(su, TWO))]


def test_dials_older_than_the_retention_are_dropped(wconn, su, status_map):
    report = run(wconn, status_map, [TALKED, dial("D-OLD", NOW - 200 * DAY), dial("D-1", NOW - DAY + HOUR)])
    assert report.counts["dials_too_old"] == 1
    assert [r[0] for r in packed(su, "300001")] == [NOW - DAY + HOUR]


# ---------------------------------------------------------------------------
# Off, and a person id out of range
# ---------------------------------------------------------------------------


def test_dials_off_writes_nothing_and_unsets_loaded(wconn, su, status_map):
    su.execute(
        "insert into private.sync_state (lane, source, detail) values ('facts', 'dials', %s)",
        [Jsonb({"loaded": True, "kept_from": "2026-05-05T00:00:00+05:30", "keep_days": 183})],
    )
    report = run(wconn, status_map, [TALKED, dial("D-1", NOW - DAY + HOUR)], dials_enabled=False)
    assert report.ok and not any(k.startswith("dials_") for k in report.counts)
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0
    detail = su.execute("select detail from private.sync_state where source = 'dials'").fetchone()[0]
    assert detail == {"loaded": False, "kept_from": "2026-05-05T00:00:00+05:30", "keep_days": 183}
    # without a dials row, a run with the dials off writes none
    su.execute("delete from private.sync_state where source = 'dials'")
    run(wconn, status_map, [TALKED], dials_enabled=False)
    assert su.execute("select count(*) from private.sync_state where source = 'dials'").fetchone()[0] == 0


def test_person_id_too_large_fails_the_run(wconn, su, status_map):
    su.execute(
        "insert into private.person (person_id, email, name) overriding system value "
        "values (3000000000, 'advisor.big@example.test', 'Advisor Big')"
    )
    with pytest.raises(PersonIdTooLarge):
        run(wconn, status_map, [TALKED, dial("D-1", NOW - DAY + HOUR, pa="advisor.big@example.test")])
    status, error = su.execute("select status, error from private.sync_run").fetchone()
    assert status == "failed" and "person id" in error
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# The nightly prune
# ---------------------------------------------------------------------------


def _row(su, lead: str, *ages_days: int) -> None:
    now = su.execute("select now()").fetchone()[0]
    ats = sorted(now - timedelta(days=a) for a in ages_days)
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage) values (%s, 'fu', 'followup')"
        " on conflict do nothing",
        [lead],
    )
    su.execute(
        "insert into private.lead_dial (lead_id, first_at, last_at, dialled_at, duration_ms, pa_person_ids)"
        " values (%s, %s, %s, %s::timestamptz[], %s::integer[], %s::integer[])",
        [
            lead,
            ats[0] if ats else None,
            ats[-1] if ats else None,
            ats,
            list(range(len(ats))),
            [None] * len(ats),
        ],
    )


def test_prune_dials_trims_and_deletes_empty(wconn, su):
    _row(su, "P-OLD", 50, 40)  # every dial older than 30 days: deleted
    _row(su, "P-MIX", 50, 10, 5)  # trimmed to the two recent ones
    _row(su, "P-NEW", 10)  # untouched
    _row(su, "P-EMPTY")  # an empty row: deleted
    with transaction(wconn):
        counts = wconn.execute("select worker.prune_dials(30)").fetchone()[0]
    assert (counts["lead_dial_deleted"], counts["lead_dial_trimmed"]) == (2, 1)
    rows = dict(su.execute("select lead_id, duration_ms from private.lead_dial").fetchall())
    assert rows == {"P-MIX": [1, 2], "P-NEW": [0]}
    first = su.execute(
        "select first_at, dialled_at[1] from private.lead_dial where lead_id = 'P-MIX'"
    ).fetchone()
    assert first[0] == first[1]
    with transaction(wconn):
        again = wconn.execute("select worker.prune_dials(30)").fetchone()[0]
    assert (again["lead_dial_deleted"], again["lead_dial_trimmed"]) == (0, 0)


def test_prune_dials_moves_kept_from_forward_only(wconn, su):
    late, early = "2099-01-01T00:00:00+05:30", "2020-01-01T00:00:00+05:30"
    for value in (early, late):
        su.execute(
            "insert into private.sync_state (lane, source, detail) values ('facts', 'dials', %s)"
            " on conflict (lane, source) do update set detail = excluded.detail",
            [Jsonb({"loaded": True, "kept_from": value})],
        )
        with transaction(wconn):
            cutoff = wconn.execute("select worker.prune_dials(30)").fetchone()[0]["cutoff"]
        kept = su.execute(
            "select detail ->> 'kept_from' from private.sync_state where source = 'dials'"
        ).fetchone()[0]
        got = datetime.fromisoformat(kept)
        assert got == (datetime.fromisoformat(cutoff) if value == early else datetime.fromisoformat(late))
    loaded = su.execute(
        "select detail -> 'loaded' from private.sync_state where source = 'dials'"
    ).fetchone()[0]
    assert loaded is True


@pytest.mark.parametrize("days", [None, 29, 731])
def test_prune_dials_refuses_bad_days(wconn, su, days):
    _row(su, "P-OLD", 50)
    with pytest.raises(errors.InvalidParameterValue), transaction(wconn):
        wconn.execute("select worker.prune_dials(%s)", [days])
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 1


def _env(example_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    return {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_HEALTH_PORT": "0",
        "HUB_DRAIN_TIMEOUT_S": "1",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
        "HUB_CODEX_BIN": str(WORKER / "tests" / "no-model-cli-in-tests"),
        **extra,
    }


@pytest.mark.parametrize("facts", ["none", "dials off", "dials on"])
def test_the_nightly_step_prunes_the_dials_only_while_they_are_on(
    su, worker_url, example_dir, monkeypatch, facts
):
    """With the dials off (or no facts source) the nightly step never calls worker.prune_dials: the
    documented rollback switches them off and then drops the function, and the step must not fail
    every night after it; the other prunes keep their counts."""
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)
    _row(su, "P-NIGHT", 300)  # older than the 183 days kept
    source = {"none": None, "dials off": InMemoryFactsSource(dials_enabled=False),
              "dials on": InMemoryFactsSource(dials_enabled=True)}[facts]  # fmt: skip

    def sources(settings, env) -> Sources:
        return Sources(transcripts=InMemoryTranscriptSource(), facts=source)

    assert cli.main(["--housekeeping"], _env(example_dir, worker_url), sources_factory=sources) == 0
    rows = su.execute("select rows from private.sync_run where lane = 'housekeeping'").fetchone()[0]
    assert rows["failed_steps"] == []
    pruned = rows["steps"]["prune_history"]
    assert "seen_keep_days" in pruned and "access_log_keep_days" in pruned
    left = su.execute("select count(*) from private.lead_dial").fetchone()[0]
    if facts == "dials on":
        assert (pruned["lead_dial_deleted"], pruned["dials_keep_days"], left) == (1, 183, 0)
    else:
        assert pruned["dials_prune"] == "off" and "lead_dial_deleted" not in pruned and left == 1


# ---------------------------------------------------------------------------
# The worker's door
# ---------------------------------------------------------------------------


def test_worker_lead_dial_grants(wconn, su):
    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('G-1', 'fu', 'followup')")
    with transaction(wconn):
        wconn.execute("insert into worker.lead_dial (lead_id) values ('G-1')")
        wconn.execute("update worker.lead_dial set synced_at = now() where lead_id = 'G-1'")
        assert wconn.execute("select count(*) from worker.lead_dial").fetchone()[0] == 1
    for statement in (
        "delete from worker.lead_dial",
        "update worker.lead_dial set lead_id = 'G-2'",
        "select * from private.lead_dial",
    ):
        with pytest.raises(errors.InsufficientPrivilege), transaction(wconn):
            wconn.execute(statement)
