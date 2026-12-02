"""The real facts source on BigQuery, with a fake client: the SQL it sends (read-only, values as
parameters, no table name that is not in the settings), how rows map to the interface types
(odd values included), the windows, and the activity mappings. Every name and id is invented."""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.sources.bigquery_facts import (
    BigQueryFactsSource,
    activity_sql,
    calls_sql,
    india_ids_sql,
    leads_sql,
    lookup_calls_sql,
    months_back,
    people_sql,
)
from hub_worker.sources.bq_runner import BigQueryRunner, BytesCapExceeded, check_read_only
from hub_worker.sources.facts import ActivityRow, CallRow, LeadRow, PersonRow
from hub_worker.sources.facts_config import SOURCES_FILE, FactsSourcesConfig

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)
GB = 1_000_000_000


def config(with_activity: bool = False) -> FactsSourcesConfig:
    data = json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8"))
    if with_activity:
        direct = dict(
            data["_activity_example"][0], name="crm_direct", lead_key_via_lookup=False, id_prefix=""
        )
        data["activity"] = [data["_activity_example"][0], direct]
    return FactsSourcesConfig.from_dict(data)


def allowed_tables(cfg: FactsSourcesConfig) -> set[str]:
    return {cfg.leads, cfg.calls, cfg.people, cfg.lookup or ""} | {m.table for m in cfg.activity}


def kind_of(sql: str) -> str:
    if "hr.employees" in sql:
        return "people"
    if "in_working_set" in sql:
        return "lookup_leads" if "@ids" in sql else "leads"
    if "@id_prefix" in sql:
        return "activity"
    if "dial_log" in sql:
        return "lookup_calls" if "@ids" in sql else "calls"
    return "india_ids"


class World:
    """Canned source rows, answered by query kind."""

    def __init__(self) -> None:
        self.rows: dict[str, list[dict[str, Any]]] = {k: [] for k in (
            "people", "leads", "lookup_leads", "india_ids", "calls", "lookup_calls", "activity")}  # fmt: skip

    def __call__(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return self.rows[kind_of(sql)]


def make(
    cfg: FactsSourcesConfig | None = None, **fake_kw: Any
) -> tuple[BigQueryFactsSource, FakeBigQuery, World]:
    world = World()
    fake = FakeBigQuery(respond=world, **fake_kw)
    source = BigQueryFactsSource(
        cfg or config(), BigQueryRunner(fake, "US", 5 * GB, 20 * GB), now=lambda: NOW
    )
    return source, fake, world


# ------------------------------------------------------------------ SQL shape


@pytest.mark.parametrize("with_activity", [False, True])
def test_every_query_is_read_only_and_names_only_configured_tables(with_activity: bool) -> None:
    cfg = config(with_activity)
    source, _, _ = make(cfg)
    planned = source.planned_queries(sample_ids=3)
    names = [n for n, _, _ in planned]
    assert {
        "people",
        "leads",
        "india_ids",
        "calls",
        "calls_backfill_batch",
        "lookup_leads",
        "lookup_calls",
    } <= set(names)
    for _, sql, params in planned:
        check_read_only(sql)
        tables = {t for t in re.findall(r"`([^`]+)`", sql) if "." in t}  # the rest are column names
        assert tables and tables <= allowed_tables(cfg)
        for p in params:  # every parameter the text names is passed, and only those
            assert f"@{p.name}" in sql
        assert set(re.findall(r"@([a-z][a-z0-9_]*)", sql)) <= {p.name for p in params}


def test_values_never_appear_in_the_sql_text() -> None:
    source, fake, _ = make()
    source.lookup_leads(["900001", "900002"])
    source.lookup_calls(["900001"])
    source.calls(NOW - timedelta(days=3))
    for c in fake.calls:
        assert "900001" not in c.sql and "900002" not in c.sql and "2026-" not in c.sql
    assert fake.runs()[0].params["ids"] == ["900001", "900002"]


def test_source_rules_are_in_the_sql() -> None:
    cfg = config()
    lead = leads_sql(cfg)
    assert "CAST(l.lead_email AS STRING) AS lead_id" in lead
    assert "l.sale_date" in lead and "@since_date" in lead
    calls = calls_sql(cfg)
    assert "cm.activity_date_time" in calls and "hubspot_call_datetime" not in calls
    assert "JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)" in calls
    assert "QUALIFY ROW_NUMBER() OVER (PARTITION BY cm.call_id" in calls and "call_duration DESC" in calls
    assert "CURRENT_TIMESTAMP(), INTERVAL 1 HOUR" in calls  # rows dated ahead wait for a later run
    assert "IN UNNEST(@india)" in calls_sql(cfg, india_ids=True)
    assert cfg.leads not in calls_sql(cfg, india_ids=True)  # no second scan of the leads view
    assert (
        "@ids" in lookup_calls_sql(cfg)
        and "email_id" in people_sql(cfg)
        and "@active_values" in people_sql(cfg)
    )
    assert "DISTINCT" in india_ids_sql(cfg)


# ------------------------------------------------------------------ rows


def test_people_rows_with_odd_values() -> None:
    source, _, world = make()
    world.rows["people"] = [
        {"email": " Advisor.One@Example.TEST ", "name": "Advisor One", "pa_name": "", "manager_name": None,
         "level": "L2", "role_hr": "IC", "pod": "Pod A", "is_active": True},
        {"email": None, "name": None, "is_active": None},
        {"email": "x@example.test", "name": "  ", "is_active": "true"},
    ]  # fmt: skip
    people = source.people()
    assert people[0] == PersonRow(
        "Advisor.One@Example.TEST", "Advisor One", None, None, None, "L2", "IC", "Pod A", True
    )
    assert people[1] == PersonRow("", "", is_active=False)  # the sync rejects it
    assert people[2].is_active is True and people[2].name == ""


def test_leads_keep_working_set_cycles_and_hand_every_id_to_india_ids() -> None:
    source, fake, world = make()
    created = datetime(2026, 10, 1, 5, 0, tzinfo=UTC)
    world.rows["leads"] = [
        {"lead_id": "100001", "in_working_set": True, "cycle_created_at": created, "lead_status": "chasing",
         "owner_name": " Advisor One ", "entry_date": date(2026, 10, 1), "sale_date": None, "n_attempts": 3.0,
         "n_connected": float("nan"), "last_attempt_at": datetime(2026, 10, 2), "l10x": True,
         "laid_off": "true", "prior_customer": False, "sf_record_id": "00Q000000000001AAA", "course": ""},
        {"lead_id": "100001", "in_working_set": True, "cycle_created_at": created - timedelta(days=90),
         "sale_date": "2026-07-10"},
        {"lead_id": "200002", "in_working_set": False},  # outside the working set: id only
        {"lead_id": None, "in_working_set": True},
    ]  # fmt: skip
    leads = source.leads()
    assert [r.lead_id for r in leads] == ["100001", "100001"]
    first = leads[0]
    assert isinstance(first, LeadRow)
    assert first.owner_name == "Advisor One" and first.course is None and first.l10x and first.laid_off
    assert first.n_attempts == 3 and first.n_connected is None
    assert first.last_attempt_at == datetime(2026, 10, 2, tzinfo=UTC)  # naive TIMESTAMP read as UTC
    assert leads[1].sale_date == date(2026, 7, 10)
    runs = len(fake.runs())
    assert source.india_lead_ids() == {"100001", "200002"}
    assert len(fake.runs()) == runs  # no second scan
    world.rows["india_ids"] = [{"lead_id": "300003"}, {"lead_id": None}]
    assert source.india_lead_ids() == {"300003"}  # a later call reads the ids itself
    assert kind_of(fake.runs()[-1].sql) == "india_ids"


def test_the_working_set_window_is_months_back() -> None:
    source, fake, _ = make()
    source.leads()
    assert fake.runs()[0].params["since_date"] == date(2026, 5, 4)
    assert months_back(date(2026, 8, 31), 6) == date(2026, 2, 28)
    assert months_back(date(2026, 3, 31), 1) == date(2026, 2, 28)
    assert months_back(date(2026, 1, 15), 13) == date(2024, 12, 15)


def test_calls_map_odd_values_and_drop_unusable_rows() -> None:
    source, _, world = make()
    t = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
    world.rows["calls"] = [
        {"call_id": "00T000000000001", "lead_id": "100001", "started_at": t, "duration_ms": 400000,
         "connected": True, "connected_3min": True, "pa_name": "Adv One", "pa_email": "ADV.ONE@example.test"},
        {"call_id": "00T000000000002", "lead_id": "100001", "started_at": "2026-11-03T07:00:00Z",
         "duration_ms": -5, "connected": 0, "connected_3min": None},
        {"call_id": "00T000000000003", "lead_id": "100001", "started_at": None},
        {"call_id": None, "lead_id": "100001", "started_at": t},
    ]  # fmt: skip
    calls = source.calls(t - timedelta(days=2))
    assert calls[0] == CallRow(
        "00T000000000001", "100001", t, 400000, True, True, "Adv One", "ADV.ONE@example.test"
    )
    assert calls[1].duration_ms is None and calls[1].connected is False
    assert calls[1].started_at == datetime(2026, 11, 3, 7, 0, tzinfo=UTC)
    assert len(calls) == 2


def test_calls_watermark_window_and_the_india_restriction() -> None:
    source, fake, _ = make()
    since = NOW - timedelta(days=5)
    source.calls(since)
    first = fake.runs()[-1]
    assert first.params["since"] == since and first.params["until"] is None
    assert "JOIN india" in first.sql and "india" not in first.params  # no leads read yet: join the view
    source.calls(None)
    assert fake.runs()[-1].params["since"] == datetime(2026, 5, 4, tzinfo=UTC)  # the backfill window
    source.leads()
    source.calls(since)
    last = fake.runs()[-1]
    assert "IN UNNEST(@india)" in last.sql and last.params["india"] == []
    source.calls_between(since, NOW)
    assert fake.runs()[-1].params["until"] == NOW


def test_byte_caps_apply_to_every_source_query() -> None:
    source, fake, _ = make(dry_bytes=6 * GB)
    with pytest.raises(BytesCapExceeded):
        source.leads()
    assert fake.runs() == []


def test_query_stats_report_each_query_once() -> None:
    source, _, _ = make(dry_bytes=2_000, billed=10_485_760)
    source.people()
    source.leads()
    source.india_lead_ids()
    stats = source.query_stats()
    assert stats["queries"] == 2 and stats["bytes_billed"] == 2 * 10_485_760
    assert set(stats["per_query"]) == {"people", "leads"}
    # the allowance's running total goes to sync_run too (per process here; per day in the service)
    assert stats["process_used_bytes"] == 2 * 10_485_760 and stats["process_cap_bytes"] == 20 * GB
    again = source.query_stats()
    assert again["queries"] == 0 and again["process_used_bytes"] == 2 * 10_485_760


# ------------------------------------------------------------------ activity mappings


def test_no_activity_configured_means_no_query() -> None:
    source, fake, _ = make()
    assert source.activity(None) == [] and fake.calls == []


def test_activity_mappings_build_their_own_sql_and_rows() -> None:
    cfg = config(with_activity=True)
    via, direct = cfg.activity
    source, fake, world = make(cfg)
    world.rows["activity"] = [
        {"source_id": "task:T1", "lead_id": "100001", "occurred_at": NOW - timedelta(hours=3),
         "row_added_at": NOW - timedelta(hours=1), "actor_email": "adv.one@example.test", "actor_name": None,
         "title": "Call back", "d_state": "Open"},
        {"source_id": None, "lead_id": "100001", "occurred_at": NOW, "row_added_at": NOW},
        {"source_id": "T2", "lead_id": "100001", "occurred_at": NOW, "row_added_at": None},
    ]  # fmt: skip
    rows = source.activity(NOW - timedelta(days=2))
    # two mappings, one good row from each answer
    assert [type(r) for r in rows] == [ActivityRow, ActivityRow]
    a = rows[0]
    assert (a.source_id, a.kind, a.source, a.title) == ("task:T1", "task", "salesforce", "Call back")
    assert a.detail == {"state": "Open"} and a.actor_email == "adv.one@example.test"
    runs = fake.runs()
    assert runs[0].params["id_prefix"] == "task:" and runs[0].params["w0"] == "Follow up"
    assert runs[0].params["since"] == NOW - timedelta(days=2)
    assert "JOIN (" in runs[0].sql and cfg.lookup in runs[0].sql  # mapped through the lookup
    assert cfg.lookup not in runs[1].sql  # the direct mapping reads its own lead key
    for sql in (activity_sql(cfg, via), activity_sql(cfg, direct), activity_sql(cfg, direct, india_ids=True)):
        check_read_only(sql)
        assert "`task_ref`" in sql and "`loaded_at`" in sql and "TIMESTAMP(a.`due_at`, @zone)" in sql
    source.activity(None)
    assert fake.runs()[-1].params["since"] == NOW - timedelta(days=90)
