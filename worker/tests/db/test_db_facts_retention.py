"""The facts sync with HUB_RETENTION_MODE: which leads it stores, the whole call history of a lead
coming back (removed before, or active before this run's calls read), the cap on those, India ids
for stored leads only, the recency of the transcripts that pull a lead in, and dry_run writing
exactly what off writes. Real Postgres, role hub_worker, the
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
        # entered long ago, no dial and no call for a hundred days: not working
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
        CallRow("C-300002-1", "300002", NOW - 100 * DAY, 300_000, True, True),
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
    # a second lead coming back, dialled less recently than 300004
    later = LeadRow("300010", owner_name="Advisor One", lead_status="chasing", entry_date=OLD,
                    last_attempt_at=NOW - 30 * DAY)  # fmt: skip
    src = source([*leads(), returning(), later], returning_calls())
    report = run_facts_sync(wconn, src, status_map, settings(return_run_max=1), now=NOW + DAY)
    assert report.ok and report.counts["leads_return_deferred"] == 1 and report.counts["history_lookups"] == 1
    assert "300004" in stored(su) and "300010" not in stored(su)
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert "300010" in stored(su) and report.counts["history_lookups"] == 1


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


def retire_record(su, *ids: str) -> None:
    """The removal record the nightly step leaves (worker.retire_leads)."""
    for lead_id in ids:
        su.execute("insert into private.lead_retired (lead_id) values (%s)", [lead_id])


def records(su) -> list[str]:
    return stored(su, "lead_retired")


def pending_transcript(su, lead_id: str) -> None:
    su.execute(
        "insert into private.transcript_seen (call_id, transcript_id, hubspot_id, state, source_call_at)"
        " values (%s, %s, %s, 'pending_lead', now() - interval '1 day')",
        [f"C-{lead_id}-9", f"t-{lead_id}-9", lead_id],
    )


def removed_lead(lead_id: str, entry_date: date = OLD) -> LeadRow:
    return LeadRow(lead_id, owner_name="Advisor One", lead_status="chasing", entry_date=entry_date)


def old_call(lead_id: str) -> CallRow:
    return CallRow(f"C-{lead_id}-1", lead_id, NOW - 200 * DAY, 500_000, True, True)


def test_a_removed_lead_named_by_a_transcript_comes_back_with_its_old_calls(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)  # sets the calls watermark
    retire_record(su, "300006")
    pending_transcript(su, "300006")
    src = source([*leads(), removed_lead("300006")], [*calls(), old_call("300006")])
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert report.ok and "300006" in stored(su)
    assert "C-300006-1" in stored(su, "call", "call_id")  # 200 days old: only the direct lookup has it
    assert records(su) == [] and report.counts["retired_cleared"] == 1
    assert report.counts["leads_returning_retired"] == 1 and report.counts["history_lookups"] == 1


def test_a_removed_lead_back_with_a_new_cycle_comes_back_with_its_old_calls(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    retire_record(su, "300007")
    # a new cycle entered today: the entry date alone would not ask for the history
    src = source([*leads(), removed_lead("300007", date(2026, 11, 5))], [*calls(), old_call("300007")])
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert report.ok and "300007" in stored(su)
    assert "C-300007-1" in stored(su, "call", "call_id")
    assert records(su) == []


def test_a_failed_lookup_defers_a_named_removed_lead_and_its_transcript_stays_pending(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    retire_record(su, "300006")
    pending_transcript(su, "300006")
    src = source([*leads(), removed_lead("300006")], [*calls(), old_call("300006")], fail_on="lookup_calls")
    report = run_facts_sync(wconn, src, status_map, settings(), now=NOW + DAY)
    assert report.ok and report.counts["leads_return_deferred"] == 1
    assert "300006" not in stored(su) and records(su) == ["300006"]
    state = su.execute("select state from private.transcript_seen where hubspot_id = '300006'").fetchone()[0]
    assert state == "pending_lead"


def test_the_cap_takes_named_leads_first(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings(), now=NOW)
    retire_record(su, "300006")
    pending_transcript(su, "300006")
    # 300004 was dialled more recently, but 300006 is named by a transcript
    src = source([*leads(), returning(), removed_lead("300006")], [*returning_calls(), old_call("300006")])
    report = run_facts_sync(wconn, src, status_map, settings(return_run_max=1), now=NOW + DAY)
    assert report.ok and report.counts["leads_return_deferred"] == 1
    assert "300006" in stored(su) and "300004" not in stored(su)


def test_the_filter_counts_enrolment_and_this_runs_calls_like_the_night(su, wconn, status_map):
    sold = LeadRow("300008", owner_name="Advisor One", lead_status="chasing", entry_date=OLD,
                   sale_date=date(2026, 3, 10))  # fmt: skip
    rows = [*leads(), sold]
    # a call in this run's read is activity, as a stored call is for the nightly rule
    called = [c for c in calls() if c.lead_id != "300002"] + [
        CallRow("C-300002-2", "300002", NOW - 2 * DAY, 300_000, True, True)
    ]
    report = run_facts_sync(wconn, source(rows, called), status_map, settings(keep_enrolled=False), now=NOW)
    assert stored(su) == ["300001", "300002", "300003"] and report.counts["leads_skipped_not_working"] == 1
    report = run_facts_sync(wconn, source(rows, called), status_map, settings(), now=NOW + DAY)
    assert "300008" in stored(su)  # keep_enrolled on: written enrolled, so kept


@pytest.mark.parametrize("mode", ["off", "dry_run"])
def test_a_removed_lead_comes_back_with_its_old_calls_in_every_mode(su, wconn, status_map, mode):
    run_facts_sync(wconn, source(), status_map, settings(mode), now=NOW)
    retire_record(su, "300006")
    src = source([*leads(), removed_lead("300006")], [*calls(), old_call("300006")])
    report = run_facts_sync(wconn, src, status_map, settings(mode), now=NOW + DAY)
    assert report.ok and "300006" in stored(su)
    assert "C-300006-1" in stored(su, "call", "call_id")  # 200 days old: only the direct lookup has it
    assert records(su) == []
    assert (report.counts["leads_returning_retired"], report.counts["history_lookups"]) == (1, 1)
    assert report.counts["retired_cleared"] == 1


def test_with_the_mode_off_a_failed_lookup_defers_a_removed_lead_and_keeps_its_record(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings("off"), now=NOW)
    retire_record(su, "300006")
    src = source([*leads(), removed_lead("300006")], [*calls(), old_call("300006")], fail_on="lookup_calls")
    report = run_facts_sync(wconn, src, status_map, settings("off"), now=NOW + DAY)
    assert report.ok and report.counts["leads_return_deferred"] == 1
    assert "300006" not in stored(su) and records(su) == ["300006"]


def test_with_no_records_the_mode_off_looks_nothing_up(su, wconn, status_map):
    run_facts_sync(wconn, source(), status_map, settings("off"), now=NOW)
    src = source([*leads(), removed_lead("300006")], [*calls(), old_call("300006")], fail_on="lookup_calls")
    report = run_facts_sync(wconn, src, status_map, settings("off"), now=NOW + DAY)
    # no direct lookup ran (it would have failed), the lead is stored as before, without its old call
    assert report.ok and "300006" in stored(su) and "C-300006-1" not in stored(su, "call", "call_id")
    assert not any(k.startswith(("leads_return", "history_", "retired_")) for k in report.counts)
