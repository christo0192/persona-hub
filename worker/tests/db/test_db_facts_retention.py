"""The facts sync with HUB_RETENTION_MODE: which leads it stores, the whole call history of a lead
coming back, the cap on those, India ids for stored leads only, the recency of the transcripts that
pull a lead in, and dry_run writing exactly what off writes. Real Postgres, role hub_worker, the
in-memory facts source; every id and value is invented."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from hub_worker.retention.settings import RetentionSettings
from hub_worker.sources import CallRow, InMemoryFactsSource, LeadRow, PersonRow
from hub_worker.status_map import StatusMap
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)  # 10:00 IST on 4 November: M0..M-2 is September on
DAY = timedelta(days=1)
OLD = date(2026, 3, 2)  # an entry month long gone


def settings(mode: str = "on", **retention) -> FactsSettings:
    return FactsSettings(retention=RetentionSettings(mode=mode, **retention))


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


def leads() -> list[LeadRow]:
    return [
        LeadRow("300001", owner_name="Advisor One", lead_status="chasing", entry_date=date(2026, 10, 20)),
        # entered long ago, never dialled since: not working
        LeadRow("300002", owner_name="Advisor One", lead_status="chasing", entry_date=OLD),
        # entered long ago, dialled ten days ago: working
        LeadRow(
            "300003",
            owner_name="Advisor One",
            lead_status="chasing",
            entry_date=OLD,
            last_attempt_at=NOW - 10 * DAY,
        ),
    ]


def calls() -> list[CallRow]:
    return [
        CallRow("C-300001-1", "300001", NOW - DAY, 300_000, True, True),
        CallRow("C-300002-1", "300002", NOW - DAY, 300_000, True, True),
        CallRow("C-300003-1", "300003", NOW - 10 * DAY, 300_000, True, True),
    ]


def source(lead_rows=None, call_rows=None, **more) -> InMemoryFactsSource:
    values = dict(
        people_rows=[PersonRow("advisor.one@example.test", "Advisor One", pod="Pod A")],
        lead_rows=leads() if lead_rows is None else lead_rows,
        call_rows=calls() if call_rows is None else call_rows,
        india_ids={"300001", "300002", "300003", "300004", "300005", "200001"},
    )
    values.update(more)
    return InMemoryFactsSource(**values)


def stored(su, table: str = "lead", column: str = "lead_id") -> list[str]:
    return [r[0] for r in su.execute(f"select {column} from private.{table} order by 1").fetchall()]


def test_only_working_leads_are_inserted_and_india_ids_only_for_stored_leads(su, wconn, status_map):
    report = run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    assert report.ok
    assert stored(su) == ["300001", "300003"]
    assert stored(su, "call", "call_id") == [
        "C-300001-1",
        "C-300003-1",
    ]  # the skipped lead's call is not kept
    assert stored(su, "india_lead_id") == ["300001", "300003"]
    assert report.counts["leads_skipped_not_working"] == 1
    assert report.counts["india_ids_not_stored"] == 4
    # the shrink guard keeps counting what the source read, not what was stored
    detail = su.execute(
        "select detail from private.sync_state where lane = 'facts' and source = 'leads'"
    ).fetchone()
    assert detail[0] == {"rows": 3}


def test_a_stored_lead_stays_refreshed_until_the_night_lets_it_go(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings("off"), now=NOW)
    assert stored(su) == ["300001", "300002", "300003"]
    declined = LeadRow("300002", owner_name="Advisor One", lead_status="declined", entry_date=OLD)
    changed = [*leads()[:1], declined,
               leads()[2]]  # fmt: skip
    report = run_facts_sync(wconn, source(changed), status_map, settings(), now=NOW + DAY)
    assert report.ok and report.counts["leads_skipped_not_working"] == 0
    assert (
        su.execute("select lead_status from private.lead where lead_id = '300002'").fetchone()[0]
        == "declined"
    )


def returning() -> LeadRow:
    """Entered long ago, dialled twenty days ago: working again, with calls older than the calls
    window of a run that already has a watermark."""
    return LeadRow(
        "300004",
        owner_name="Advisor One",
        lead_status="chasing",
        entry_date=OLD,
        last_attempt_at=NOW - 20 * DAY,
    )


def returning_calls() -> list[CallRow]:
    return [*calls(), CallRow("C-300004-1", "300004", NOW - 20 * DAY, 400_000, True, True),
            CallRow("C-300004-2", "300004", NOW - 25 * DAY, 200_000, True, True)]  # fmt: skip


def test_a_lead_coming_back_is_stored_with_its_whole_call_history(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)  # sets the calls watermark
    src = source([*leads(), returning()], returning_calls())
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert report.ok
    assert "300004" in stored(su)
    assert {"C-300004-1", "C-300004-2"} <= set(stored(su, "call", "call_id"))  # older than the calls read
    assert report.counts["history_lookups"] == 1 and report.counts["leads_return_deferred"] == 0


def test_leads_coming_back_beyond_the_cap_wait_for_a_later_run(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    src = source([*leads(), returning()], returning_calls())
    report = run_facts_sync(wconn, src, status_map, settings(return_run_max=0), now=NOW + DAY)
    assert report.ok and report.counts["leads_return_deferred"] == 1 and report.counts["history_lookups"] == 0
    assert "300004" not in stored(su) and "300004" not in stored(su, "india_lead_id")
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert "300004" in stored(su) and report.counts["history_lookups"] == 1


def test_a_failed_history_lookup_defers_the_lead_and_the_run_still_succeeds(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    src = source([*leads(), returning()], returning_calls(), fail_on="lookup_calls")
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert report.ok
    assert report.counts["history_lookup_failed"] == 1 and report.counts["leads_return_deferred"] == 1
    assert "300004" not in stored(su)


def test_only_a_recent_transcript_pulls_a_lead_in(su, wconn, status_map):
    archived = LeadRow("300005", owner_name="Advisor One", lead_status="chasing", entry_date=OLD)
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
        " values ('C-300005-9', 't-300005-9', '300005', 'pending_lead', now() - interval '100 days')"
    )
    report = run_facts_sync(wconn, source(archive_rows=[archived]), status_map, settings(), now=NOW)
    assert report.ok and report.counts["pending_pull_too_old"] == 1 and "300005" not in stored(su)
    su.execute("update private.transcript_seen set source_call_at = now() - interval '1 day'")
    report = run_facts_sync(wconn, source(archive_rows=[archived]), status_map, settings(), now=NOW + DAY)
    assert report.counts["pending_pull_too_old"] == 0 and "300005" in stored(su)


def _snapshot(su) -> dict[str, list]:
    return {
        "lead": su.execute(
            "select lead_id, entry_date, lead_status, last_attempt_at, missing_runs"
            " from private.lead order by 1"
        ).fetchall(),
        "call": su.execute(
            "select call_id, lead_id, started_at, duration_ms from private.call order by 1"
        ).fetchall(),
        "india_lead_id": su.execute(
            "select lead_id, in_working_set from private.india_lead_id order by 1"
        ).fetchall(),
        "person": su.execute("select email, name from private.person order by 1").fetchall(),
    }


def test_dry_run_writes_exactly_what_off_writes(su, wconn, status_map):
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
        " values ('C-300005-9', 't-300005-9', '300005', 'pending_lead', now() - interval '100 days')"
    )
    archived = LeadRow("300005", owner_name="Advisor One", lead_status="chasing", entry_date=OLD)

    def two_runs(mode: str):
        first = run_facts_sync(wconn, source(archive_rows=[archived]), status_map, settings(mode), now=NOW)
        src = source([*leads(), returning()], returning_calls(), archive_rows=[archived])
        second = run_facts_sync(wconn, src, status_map, settings(mode), now=NOW + DAY)
        return first, second

    off = two_runs("off")
    after_off = _snapshot(su)
    su.execute(
        "truncate private.lead, private.india_lead_id, private.sync_run, private.sync_state, private.person,"
        " private.owner_alias restart identity cascade"
    )
    dry = two_runs("dry_run")
    assert _snapshot(su) == after_off
    assert "300002" in [r[0] for r in after_off["lead"]]  # off and dry_run both keep the quiet lead
    # without the history lookup a lead coming back misses its calls older than the calls read
    assert "300004" in [r[0] for r in after_off["lead"]]
    assert "C-300004-1" not in [r[0] for r in after_off["call"]]
    # off counts nothing of retention; dry_run counts what on would have done, under its own names
    assert not any(
        k.startswith(("leads_skipped", "india_ids_not", "pending_pull", "leads_return"))
        for k in off[0].counts
    )
    assert dry[0].counts["leads_skipped_not_working_dry"] == 1
    assert dry[0].counts["india_ids_not_stored_dry"] == 2  # 300004 (not read yet) and 200001 (no lead)
    assert dry[0].counts["pending_pull_too_old_dry"] == 1
    assert dry[1].counts["leads_returning_dry"] == 1
    assert "history_lookups" not in dry[1].counts


def test_pull_leads_names_every_lead_not_stored_while_retention_is_on(su, wconn):
    from hub_worker.analysis_import import pull

    su.execute("insert into private.lead (lead_id, status_bucket, stage) values ('300001', 'fu', 'followup')")
    su.execute(
        "insert into private.india_lead_id (lead_id, in_working_set, seen_at) values ('300002', false, now())"
    )
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('300009', 'ops')")
    ids = ["300001", "300002", "300003", "300009"]
    complete = pull.plan(wconn, ids)
    assert (complete.to_look_up, complete.left_source, complete.erased) == (["300002"], 1, 1)
    partial = pull.plan(wconn, ids, india_list_complete=False)
    assert (partial.to_look_up, partial.erased, partial.run_checks_india) == (["300002", "300003"], 1, True)
