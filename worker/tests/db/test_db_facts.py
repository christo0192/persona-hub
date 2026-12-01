"""Facts sync (design section 4) against a real Postgres, as role hub_worker, with the in-memory
facts source. Every name, id and status here is invented."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

from hub_worker.sources import ActivityRow, CallRow, InMemoryFactsSource, LeadRow, PersonRow
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.facts import (
    LEAD_FACT_COLUMNS,
    SourceShrank,
    dedupe_calls,
    dedupe_leads,
    lead_row_hash,
    run_facts_sync,
)
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)  # 10:00 IST
DAY = timedelta(days=1)


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


def people() -> list[PersonRow]:
    return [
        PersonRow("Manager.One@Example.test", "Manager One", level="L4", role_hr="Manager", pod="Pod A"),
        PersonRow(
            "advisor.one@example.test",
            "Advisor One",
            pa_name="Adv One",
            manager_name="manager one",
            pod="Pod A",
        ),
        PersonRow(
            "advisor.two@example.test", "Advisor Two", manager_email="manager.one@example.test", pod="Pod A"
        ),
        PersonRow("advisor.solo@example.test", "Advisor Solo", pod="Pod B"),  # no manager
    ]


def leads() -> list[LeadRow]:
    return [
        LeadRow(
            "100001",
            cycle_created_at=NOW - 10 * DAY,
            owner_name="advisor   ONE",
            lead_status="chasing",
            sf_record_id="00Q000000000001AAA",
            n_attempts=3,
            n_connected=1,
            entry_date=date(2026, 10, 25),
        ),
        LeadRow(
            "100002", cycle_created_at=NOW - 9 * DAY, owner_name="Adv One", lead_status="keen - call back"
        ),
        LeadRow("100003", cycle_created_at=NOW - 8 * DAY, owner_name="Advisor Two", lead_status="declined"),
        LeadRow(
            "100004", cycle_created_at=NOW - 7 * DAY, owner_name="Somebody Unknown", lead_status="chasing"
        ),
        LeadRow(
            "100005", cycle_created_at=NOW - 6 * DAY, owner_name="Advisor Solo", lead_status="weird new value"
        ),
        # two funnel cycles: the latest has no sale, an earlier one has; the sale is kept
        LeadRow(
            "100006",
            cycle_created_at=NOW - 40 * DAY,
            owner_name="Advisor One",
            lead_status="paid",
            sale_date=date(2026, 9, 30),
        ),
        LeadRow("100006", cycle_created_at=NOW - 5 * DAY, owner_name="Advisor Two", lead_status="chasing"),
    ]


def calls() -> list[CallRow]:
    return [
        CallRow(
            "00T000000000001",
            "100001",
            NOW - 2 * DAY,
            400_000,
            True,
            True,
            pa_email="ADVISOR.ONE@example.test",
        ),
        CallRow("00T000000000002", "100001", NOW - 3 * DAY, 20_000, False, False, pa_name="Adv One"),
        # the same call twice: the longest row wins
        CallRow("00T000000000003", "100003", NOW - DAY, 100_000, True, False, pa_name="Advisor Two"),
        CallRow("00T000000000003", "100003", NOW - DAY, 700_000, True, True, pa_name="Advisor Two"),
        CallRow("X-OTHER-1", "100002", NOW - DAY, 300_000, True, True),
        CallRow("00T000000000009", "999999", NOW - DAY, 300_000, True, True),  # lead not loaded
    ]


def activity() -> list[ActivityRow]:
    return [
        ActivityRow(
            "sf-task-1",
            "100001",
            NOW - DAY,
            "task",
            NOW - DAY,
            actor_email="advisor.one@example.test",
            title="Follow-up task",
            detail={"due": "2026-11-05"},
        ),
        ActivityRow("sf-mail-1", "100002", NOW - DAY, "email", NOW - DAY, actor_name="Adv One"),
        ActivityRow("sf-bad-1", "100002", NOW - DAY, "unknown_kind", NOW - DAY),
    ]


def make_source(**overrides) -> InMemoryFactsSource:
    values = dict(
        people_rows=people(),
        lead_rows=leads(),
        call_rows=calls(),
        activity_rows=activity(),
        india_ids={"100001", "100002", "100003", "100004", "100005", "100006", "200001"},
    )
    values.update(overrides)
    return InMemoryFactsSource(**values)


def table(su, name: str, order: str, columns: str = "t::text") -> list:
    return su.execute(f"select xmin::text, {columns} from private.{name} t order by {order}").fetchall()


def facts_tables(su) -> dict[str, list]:
    return {
        "person": table(su, "person", "email"),
        "owner_alias": table(su, "owner_alias", "alias"),
        "lead": table(su, "lead", "lead_id"),
        "call": table(su, "call", "call_id"),
        "activity_event": table(su, "activity_event", "source, source_id"),
        "india_lead_id": table(su, "india_lead_id", "lead_id"),
    }


def lead(su, lead_id: str) -> dict:
    cur = su.execute("select * from private.lead where lead_id = %s", [lead_id])
    row = cur.fetchone()
    assert row is not None, lead_id
    return dict(zip([d.name for d in cur.description], row, strict=True))


def pid(su, email: str) -> int:
    return su.execute("select person_id from private.person where email = %s", [email]).fetchone()[0]


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_dedupe_leads_keeps_the_latest_cycle_and_any_sale():
    rows, collapsed = dedupe_leads(leads())
    by_id = {r.lead_id: r for r in rows}
    assert collapsed == 1
    assert by_id["100006"].lead_status == "chasing" and by_id["100006"].sale_date == date(2026, 9, 30)
    assert dedupe_leads(reversed(leads()))[0] == rows  # source order does not matter


def test_dedupe_calls_keeps_the_longest():
    rows, collapsed = dedupe_calls(calls())
    assert collapsed == 1
    assert {r.call_id: r.duration_ms for r in rows}["00T000000000003"] == 700_000


def test_row_hash_covers_facts_columns_in_a_fixed_order():
    values = dict.fromkeys(LEAD_FACT_COLUMNS)
    values["lead_status"] = "chasing"
    base = lead_row_hash(values)
    assert base.startswith("v1:") and len(base) <= 128
    assert lead_row_hash(dict(reversed(list(values.items())))) == base
    assert lead_row_hash({**values, "lead_status": "declined"}) != base
    assert lead_row_hash({**values, "last_connected_at": NOW}) == lead_row_hash(
        {**values, "last_connected_at": NOW.astimezone(UTC)}
    )


# ---------------------------------------------------------------------------
# A first load
# ---------------------------------------------------------------------------


def test_first_load(wconn, su, status_map):
    report = run_facts_sync(wconn, make_source(), status_map, now=NOW)
    assert report.ok

    # people: emails lower-cased, managers resolved by email or by name
    manager = pid(su, "manager.one@example.test")
    managers = dict(su.execute("select email, manager_email from private.person").fetchall())
    assert managers["advisor.one@example.test"] == "manager.one@example.test"  # from the manager's name
    assert managers["advisor.two@example.test"] == "manager.one@example.test"
    assert managers["advisor.solo@example.test"] is None
    aliases = dict(su.execute("select alias, source from private.owner_alias").fetchall())
    assert aliases == {
        "Manager One": "hr_name",
        "Advisor One": "hr_name",
        "Adv One": "pa_name",
        "Advisor Two": "hr_name",
        "Advisor Solo": "hr_name",
    }

    one, two, solo = (pid(su, f"advisor.{n}@example.test") for n in ("one", "two", "solo"))
    l1 = lead(su, "100001")
    assert (l1["owner_person_id"], l1["manager_person_id"]) == (one, manager)  # case and spacing ignored
    assert (l1["status_bucket"], l1["stage"], l1["enrolled"]) == ("fu", "followup", False)
    assert l1["sf_record_id"] == "00Q000000000001AAA" and l1["row_hash"].startswith("v1:")
    assert lead(su, "100002")["owner_person_id"] == one  # through the PA-name alias
    assert (lead(su, "100003")["status_bucket"], lead(su, "100003")["stage"]) == ("ni", "lost")
    l4 = lead(su, "100004")
    assert (l4["owner_person_id"], l4["manager_person_id"], l4["owner_name_raw"]) == (
        None,
        None,
        "Somebody Unknown",
    )
    l5 = lead(su, "100005")
    assert (l5["owner_person_id"], l5["manager_person_id"], l5["status_bucket"]) == (solo, None, "other")
    l6 = lead(su, "100006")
    assert (l6["owner_person_id"], l6["enrolled"], l6["stage"], l6["sale_date"]) == (
        two,
        True,
        "enrolled",
        date(2026, 9, 30),
    )
    assert report.unknown_statuses == [("weird new value", 1)]

    # calls: one row per call, PA matched by email then by alias, call numbers by start time
    rows = {
        r[0]: r[1:]
        for r in su.execute(
            "select call_id, lead_id, pa_person_id, duration_ms, call_no, analysis_state from private.call"
        ).fetchall()
    }
    assert rows == {
        "00T000000000001": ("100001", one, 400_000, 2, "logged"),
        "00T000000000002": ("100001", one, 20_000, 1, "logged"),
        "00T000000000003": ("100003", two, 700_000, 1, "logged"),
        "X-OTHER-1": ("100002", None, 300_000, 1, "logged"),
    }
    assert report.counts["calls_unknown_lead"] == 1 and report.counts["calls_deduped"] == 1

    # activity: invalid kind refused, actor matched
    acts = {
        r[0]: r[1:]
        for r in su.execute(
            "select source_id, lead_id, kind, actor_person_id, detail from private.activity_event"
        ).fetchall()
    }
    assert acts == {
        "sf-task-1": ("100001", "task", one, {"due": "2026-11-05"}),
        "sf-mail-1": ("100002", "email", one, {}),
    }
    assert report.counts["activity_rejected"] == 1

    # every India id, with the working-set flag
    ids = dict(su.execute("select lead_id, in_working_set from private.india_lead_id").fetchall())
    assert ids == {**{f"10000{i}": True for i in range(1, 7)}, "200001": False}

    # one run row and the watermarks
    run = su.execute("select status, rows, error, finished_at from private.sync_run").fetchall()
    assert len(run) == 1 and run[0][0] == "ok" and run[0][2] is None and run[0][3] is not None
    assert run[0][1]["leads_inserted"] == 6 and run[0][1]["unknown_status_values"] == [["weird new value", 1]]
    marks = dict(
        su.execute("select source, watermark from private.sync_state where lane = 'facts'").fetchall()
    )
    assert marks["calls"] == NOW - DAY and marks["activity"] == NOW - DAY
    assert marks["leads"] is None


def test_the_same_snapshot_twice_writes_nothing_the_second_time(wconn, su, status_map):
    source = make_source()
    first = run_facts_sync(wconn, source, status_map, now=NOW)
    assert first.rows_written > 0
    before = facts_tables(su)
    second = run_facts_sync(wconn, source, status_map, now=NOW + timedelta(hours=1))
    assert second.ok and second.rows_written == 0, dict(second.counts)
    assert facts_tables(su) == before  # not one row version changed
    # the second run read calls from the watermark minus the 2-day overlap
    assert source.calls_since == [None, NOW - DAY - 2 * DAY]
    assert su.execute("select count(*) from private.sync_run where status = 'ok'").fetchone()[0] == 2


def test_a_changed_row_is_rewritten_and_its_change_is_recorded(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    changed = [
        replace(r, lead_status="declined", owner_name="Advisor Two") if r.lead_id == "100001" else r
        for r in leads()
    ]
    report = run_facts_sync(wconn, make_source(lead_rows=changed), status_map, now=NOW + DAY)
    assert report.counts["leads_updated"] == 1 and report.counts["leads_unchanged"] == 5
    l1 = lead(su, "100001")
    assert (l1["status_bucket"], l1["owner_person_id"]) == ("ni", pid(su, "advisor.two@example.test"))
    assert l1["synced_at"] == NOW + DAY
    events = su.execute(
        "select kind, title, detail from private.activity_event where source = 'persona_hub' order by kind"
    ).fetchall()
    assert events == [
        (
            "owner_change",
            "Owner changed",
            {
                "from": "advisor   ONE",
                "to": "Advisor Two",
                "from_person_id": pid(su, "advisor.one@example.test"),
                "to_person_id": pid(su, "advisor.two@example.test"),
            },
        ),
        ("status_change", "Status changed", {"from": "chasing", "to": "declined"}),
    ]


# ---------------------------------------------------------------------------
# Analysis data is never touched
# ---------------------------------------------------------------------------


def test_the_sync_never_writes_analysis_owned_data(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    su.execute(
        "insert into private.lead_persona (lead_id, persona_code, method) values ('100001', 'P03', 'x')"
    )
    su.execute(
        "insert into private.lead_insight (lead_id, card) values ('100001', %s)", [Jsonb({"s": "card"})]
    )
    su.execute(
        "insert into private.lead_item (item_id, lead_id, kind, category, method)"
        " values ('i1', '100001', 'pain', 'PAIN_C01', 'x')"
    )
    su.execute(
        "insert into private.promise (lead_id, promise_key, made_by, what, made_on, due_source)"
        " values ('100001', 'PR-1', 'advisor', 'send brochure', '2026-11-01', 'default_2_working_days')"
    )
    su.execute(
        "update private.call set transcript_id = 'tx9', transcript_source = 'bq_transcript',"
        " analysis_state = 'ready' where call_id = '00T000000000001'"
    )

    def analysis(su):
        return {
            name: table(su, name, order)
            for name, order in (
                ("lead_persona", "lead_id"),
                ("lead_insight", "lead_id"),
                ("lead_item", "item_id"),
                ("promise", "lead_id, promise_key"),
            )
        } | {
            "call": su.execute(
                "select transcript_id, transcript_source, analysis_state, state_changed_at"
                " from private.call where call_id = '00T000000000001'"
            ).fetchone()
        }

    before = analysis(su)
    changed_leads = [replace(r, lead_status="declined") for r in leads()]
    changed_calls = [replace(c, duration_ms=(c.duration_ms or 0) + 1) for c in calls()]
    report = run_facts_sync(
        wconn, make_source(lead_rows=changed_leads, call_rows=changed_calls), status_map, now=NOW + DAY
    )
    # 100003 was already declined, so five leads change
    assert report.counts["leads_updated"] == 5 and report.counts["calls_updated"] == 4
    assert analysis(su) == before


# ---------------------------------------------------------------------------
# Owners
# ---------------------------------------------------------------------------


def test_manual_aliases_win_and_are_never_changed(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    solo = pid(su, "advisor.solo@example.test")
    # an admin maps the unknown owner, and overrides an HR alias
    su.execute(
        "insert into private.owner_alias (alias, person_id, source)"
        " values ('somebody unknown', %s, 'manual')",
        [solo],
    )
    su.execute(
        "update private.owner_alias set person_id = %s, source = 'manual' where alias = 'Advisor Two'", [solo]
    )
    before = table(su, "owner_alias", "alias")
    run_facts_sync(wconn, make_source(), status_map, now=NOW + DAY)
    assert table(su, "owner_alias", "alias") == before
    assert lead(su, "100004")["owner_person_id"] == solo
    assert lead(su, "100003")["owner_person_id"] == solo


def test_a_name_two_people_share_matches_nobody(wconn, su, status_map):
    twins = [*people(), PersonRow("advisor.twin@example.test", "Advisor Two", pod="Pod B")]
    run_facts_sync(wconn, make_source(people_rows=twins), status_map, now=NOW)
    l3 = lead(su, "100003")
    assert (l3["owner_person_id"], l3["manager_person_id"]) == (None, None)
    assert (
        su.execute("select count(*) from private.owner_alias where alias = 'Advisor Two'").fetchone()[0] == 0
    )


def test_leavers_are_set_inactive_and_keep_their_leads(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    without_two = [p for p in people() if p.email != "advisor.two@example.test"]
    marked = [
        replace(p, is_active=False) if p.email == "advisor.solo@example.test" else p for p in without_two
    ]
    report = run_facts_sync(wconn, make_source(people_rows=marked), status_map, now=NOW + DAY)
    active = dict(su.execute("select email, is_active from private.person").fetchall())
    assert active["advisor.two@example.test"] is False  # left HR
    assert active["advisor.solo@example.test"] is False  # marked inactive in HR
    assert active["advisor.one@example.test"] is True
    assert report.counts["people_deactivated"] == 1
    # the leaver's leads keep their owner and manager (access ends through is_active)
    assert lead(su, "100003")["owner_person_id"] == pid(su, "advisor.two@example.test")
    assert lead(su, "100003")["manager_person_id"] == pid(su, "manager.one@example.test")


def test_a_new_manager_in_hr_moves_the_leads(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    moved = [
        replace(p, manager_name="Advisor Solo") if p.email == "advisor.one@example.test" else p
        for p in people()
    ]
    run_facts_sync(wconn, make_source(people_rows=moved), status_map, now=NOW + DAY)
    solo = pid(su, "advisor.solo@example.test")
    assert {lead(su, i)["manager_person_id"] for i in ("100001", "100002")} == {solo}


# ---------------------------------------------------------------------------
# Missing leads, soft delete, suppression
# ---------------------------------------------------------------------------


def test_missing_leads_are_soft_deleted_after_three_runs_and_a_confirming_lookup(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    su.execute(
        "insert into private.lead_item (item_id, lead_id, kind, category, method)"
        " values ('i1', '100005', 'pain', 'PAIN_C01', 'x')"
    )
    # 100004 leaves the working set but stays in the view; 100005 vanishes from both
    working = [r for r in leads() if r.lead_id not in ("100004", "100005")]
    ids = {"100001", "100002", "100003", "100004", "100006", "200001"}
    for n in (1, 2):
        source = make_source(lead_rows=working, india_ids=ids)
        report = run_facts_sync(wconn, source, status_map, now=NOW + n * DAY)
        assert report.counts["leads_missing"] == 1 and report.counts["leads_removed"] == 0
        assert source.lookups == []  # no lookup before the third run
        l5 = lead(su, "100005")
        assert (l5["missing_since"], l5["missing_runs"], l5["removed_at"]) == (NOW + DAY, n, None)
        l4 = lead(su, "100004")
        assert (l4["missing_since"], l4["missing_runs"]) == (None, 0)  # outside the working set, not missing

    source = make_source(lead_rows=working, india_ids=ids)
    report = run_facts_sync(wconn, source, status_map, now=NOW + 3 * DAY)
    assert source.lookups == [("100005",)]
    assert report.counts["leads_removed"] == 1
    l5 = lead(su, "100005")
    assert (l5["missing_runs"], l5["removed_at"]) == (3, NOW + 3 * DAY)
    # soft delete: the row and its analysis stay
    assert su.execute("select count(*) from private.lead_item where lead_id = '100005'").fetchone()[0] == 1

    # it comes back: flags cleared
    run_facts_sync(wconn, make_source(), status_map, now=NOW + 4 * DAY)
    l5 = lead(su, "100005")
    assert (l5["missing_since"], l5["missing_runs"], l5["removed_at"]) == (None, 0, None)


def test_a_lead_the_lookup_still_finds_is_not_removed(wconn, su, status_map):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    working = [r for r in leads() if r.lead_id != "100005"]
    ids = {"100001", "100002", "100003", "100004", "100006"}
    archived = [r for r in leads() if r.lead_id == "100005"]
    for n in (1, 2, 3):
        run_facts_sync(
            wconn,
            make_source(lead_rows=working, india_ids=ids, archive_rows=archived),
            status_map,
            now=NOW + n * DAY,
        )
    l5 = lead(su, "100005")
    assert l5["removed_at"] is None and l5["missing_runs"] == 0  # the direct lookup found it


def test_erasure_suppression_keeps_a_lead_out(wconn, su, status_map):
    su.execute("insert into private.erasure_suppression (lead_id, requested_by) values ('100001', 'admin')")
    report = run_facts_sync(wconn, make_source(), status_map, now=NOW)
    assert su.execute("select count(*) from private.lead where lead_id = '100001'").fetchone()[0] == 0
    assert su.execute("select count(*) from private.call where lead_id = '100001'").fetchone()[0] == 0
    assert (
        su.execute("select count(*) from private.activity_event where lead_id = '100001'").fetchone()[0] == 0
    )
    assert (
        su.execute("select count(*) from private.india_lead_id where lead_id = '100001'").fetchone()[0] == 0
    )
    assert report.counts["calls_unknown_lead"] == 3


# ---------------------------------------------------------------------------
# Guard and failure
# ---------------------------------------------------------------------------


def _many_leads(n: int) -> list[LeadRow]:
    return [
        LeadRow(f"3{i:05d}", cycle_created_at=NOW, owner_name="Advisor One", lead_status="chasing")
        for i in range(n)
    ]


def test_a_source_that_shrinks_fails_the_run_and_keeps_the_data(wconn, su, status_map):
    big = _many_leads(100)
    run_facts_sync(wconn, make_source(lead_rows=big, india_ids={r.lead_id for r in big}), status_map, now=NOW)
    before = facts_tables(su)
    small = big[:50]
    with pytest.raises(SourceShrank):
        run_facts_sync(
            wconn, make_source(lead_rows=small, india_ids={r.lead_id for r in big}), status_map, now=NOW + DAY
        )
    assert facts_tables(su) == before
    status, error = su.execute(
        "select status, error from private.sync_run order by run_id desc limit 1"
    ).fetchone()
    assert status == "failed" and "SourceShrank" in error
    # an operator can accept the smaller source once
    report = run_facts_sync(
        wconn,
        make_source(lead_rows=small, india_ids={r.lead_id for r in big}),
        status_map,
        now=NOW + DAY,
        allow_shrink=True,
    )
    assert report.ok and report.counts["leads_read"] == 50


@pytest.mark.parametrize("failure", ["database", "python", "source"])
def test_a_failed_run_rolls_back_everything(wconn, su, status_map, failure):
    run_facts_sync(wconn, make_source(), status_map, now=NOW)
    before = facts_tables(su)
    renamed = [replace(p, name=p.name + " Renamed") for p in people()]
    if failure == "database":
        bad_leads = [replace(r, n_attempts=10**12) if r.lead_id == "100003" else r for r in leads()]
        source = make_source(people_rows=renamed, lead_rows=bad_leads)
    elif failure == "python":
        bad_activity = [*activity(), ActivityRow("sf-x", "100001", NOW, "task", NOW, detail={"x": {1, 2}})]
        source = make_source(people_rows=renamed, activity_rows=bad_activity)
    else:
        source = make_source(people_rows=renamed, fail_on="calls")
    with pytest.raises(Exception):  # noqa: B017 - any failure must roll back
        run_facts_sync(wconn, source, status_map, now=NOW + DAY)
    assert facts_tables(su) == before
    runs = su.execute("select status, error, finished_at from private.sync_run order by run_id").fetchall()
    assert [r[0] for r in runs] == ["ok", "failed"]
    assert runs[1][1] and runs[1][2] is not None
    # watermarks did not move
    marks = dict(
        su.execute("select source, watermark from private.sync_state where lane = 'facts'").fetchall()
    )
    assert marks["calls"] == NOW - DAY


def test_naive_datetimes_are_refused(wconn, su, status_map):
    naive = [CallRow("00T000000000077", "100001", datetime(2026, 11, 1, 10, 0), 1000)]
    with pytest.raises(ValueError, match="naive"):
        run_facts_sync(wconn, make_source(call_rows=naive), status_map, now=NOW)
    assert su.execute("select count(*) from private.lead").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Working with the poller
# ---------------------------------------------------------------------------


def test_an_old_lead_named_by_a_transcript_is_pulled_in_and_its_transcript_queued(wconn, su, status_map):
    from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow

    old = LeadRow("400001", cycle_created_at=NOW - 300 * DAY, owner_name="Advisor One", lead_status="chasing")
    old_calls = [
        CallRow("00T000000000401", "400001", NOW - 200 * DAY, 900_000, True, True),
        CallRow("00T000000000402", "400001", NOW - 2 * DAY, 120_000, True, False),
    ]
    ids = {r.lead_id for r in leads()} | {"400001"}
    source = make_source(india_ids=ids, archive_rows=[old], call_rows=[*calls(), *old_calls])
    run_facts_sync(wconn, source, status_map, now=NOW - 3 * DAY)

    # a new transcript for the old lead: India id known, lead row not in Supabase yet
    tsrc = InMemoryTranscriptSource()
    tsrc.add(TranscriptRow("00T000000000402", "t1", "400001", "completed", NOW - DAY, NOW - 2 * DAY))
    poller.poll(wconn, tsrc, now=NOW - DAY)
    assert su.execute("select reason from private.transcript_seen").fetchone()[0] == "lead_not_loaded"

    # the next facts sync pulls the lead and all its calls, then the re-check queues the job
    report = run_facts_sync(wconn, source, status_map, now=NOW)
    assert report.counts["leads_pulled"] == 1
    assert lead(su, "400001")["owner_person_id"] == pid(su, "advisor.one@example.test")
    assert (
        dict(su.execute("select lead_id, in_working_set from private.india_lead_id").fetchall())["400001"]
        is False
    )
    assert su.execute("select count(*) from private.call where lead_id = '400001'").fetchone()[0] == 2
    poller.recheck_open(wconn, now=NOW)
    state = su.execute("select state from private.transcript_seen").fetchone()[0]
    assert state == "job_created"  # qualified by the old 15-minute call
    # on the run after, the pulled lead is outside the working set but present: not missing
    run_facts_sync(wconn, source, status_map, now=NOW + DAY)
    assert lead(su, "400001")["missing_runs"] == 0


def test_settings_batch_size_does_not_change_the_result(wconn, su, status_map):
    many = _many_leads(25)
    run_facts_sync(
        wconn,
        make_source(lead_rows=many, india_ids={r.lead_id for r in many}),
        status_map,
        FactsSettings(batch_size=7),
        now=NOW,
    )
    assert su.execute("select count(*) from private.lead").fetchone()[0] == 25
    assert su.execute("select count(*) from private.india_lead_id").fetchone()[0] == 25
