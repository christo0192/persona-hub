"""Every dialled call (HUB_FACTS_DIALS): the calls SQL with the dials on and off (off is exactly
today's text, on reads the same columns), the `kept` column against the in-memory rule, the first
load's query, the settings and their refusals, the windows each source reads, and the pure merge of
a lead's packed dials. Every name and id is invented."""

from __future__ import annotations

import copy
import json
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fakes.fake_bigquery import FakeBigQuery

from hub_worker.config import ConfigError
from hub_worker.private_content import PrivateContentError
from hub_worker.sources import InMemoryFactsSource
from hub_worker.sources.bigquery_facts import (
    CALL_ORDER,
    KEEP_TALKED,
    KEPT_COLUMN,
    BigQueryFactsSource,
    call_from_row,
    calls_sql,
    dials_load_sql,
    lookup_calls_sql,
)
from hub_worker.sources.bq_runner import BigQueryRunner, check_read_only
from hub_worker.sources.facts import CallKeep, CallRow, dials_on, mark_kept
from hub_worker.sources.facts_config import SOURCES_FILE, FactsSourcesConfig
from hub_worker.sources.settings import FactsQuerySettings, load_facts_query_settings
from hub_worker.sync.backfill import BatchSource, Snapshot
from hub_worker.sync.dials import (
    Dial,
    PersonIdTooLarge,
    add_missing,
    guard_holds,
    make_dial,
    merge_dials,
    retention_cutoff,
)
from hub_worker.sync.settings import load_facts_settings
from hub_worker.workdays import IST

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)
GB = 1_000_000_000

# Today's SQL, word for word (golden): with HUB_FACTS_DIALS=off nothing may change in it.
TODAY_CALLS_INDIA = """SELECT CAST(cm.call_id AS STRING) AS call_id, CAST(cm.lead_email AS STRING) AS lead_id,
       TIMESTAMP(cm.activity_date_time, @zone) AS started_at, cm.call_duration AS duration_ms,
       COALESCE(cm.is_connected, 0) > 0 AS connected,
       COALESCE(cm.is_connected_3mins, 0) > 0 AS connected_3min,
       cm.PA_name AS pa_name, cm.pa_email
FROM `example-project.crm_views.dial_log` cm
WHERE CAST(cm.lead_email AS STRING) IN UNNEST(@india)
  AND cm.call_id IS NOT NULL
  AND cm.activity_date >= DATE(@since, @zone)
  AND cm.activity_date_time >= DATETIME(@since, @zone)
  AND (@until IS NULL OR cm.activity_date_time < DATETIME(@until, @zone))
  AND cm.activity_date_time <= DATETIME(TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR), @zone)
QUALIFY ROW_NUMBER() OVER (PARTITION BY cm.call_id ORDER BY cm.call_duration DESC, cm.activity_date_time DESC) = 1
  AND (COALESCE(cm.is_connected, 0) > 0 OR COALESCE(cm.is_connected_3mins, 0) > 0 OR COALESCE(cm.call_duration, -1) >= @keep_min_ms)
"""  # noqa: E501
TODAY_INDIA_CTE = """WITH india AS (
  SELECT DISTINCT CAST(l.lead_email AS STRING) AS lead_id FROM `example-project.crm_views.lead_cycles` l WHERE l.lead_email IS NOT NULL
)
"""  # noqa: E501
TODAY_LOOKUP = """SELECT CAST(cm.call_id AS STRING) AS call_id, CAST(cm.lead_email AS STRING) AS lead_id,
       TIMESTAMP(cm.activity_date_time, @zone) AS started_at, cm.call_duration AS duration_ms,
       COALESCE(cm.is_connected, 0) > 0 AS connected,
       COALESCE(cm.is_connected_3mins, 0) > 0 AS connected_3min,
       cm.PA_name AS pa_name, cm.pa_email
FROM `example-project.crm_views.dial_log` cm
WHERE cm.call_id IS NOT NULL
  AND CAST(cm.lead_email AS STRING) IN UNNEST(@ids)
  AND cm.activity_date_time <= DATETIME(TIMESTAMP_ADD(CURRENT_TIMESTAMP(), INTERVAL 1 HOUR), @zone)
QUALIFY ROW_NUMBER() OVER (PARTITION BY cm.call_id ORDER BY cm.call_duration DESC, cm.activity_date_time DESC) = 1
  AND (COALESCE(cm.is_connected, 0) > 0 OR COALESCE(cm.is_connected_3mins, 0) > 0 OR COALESCE(cm.call_duration, -1) >= @keep_min_ms)
"""  # noqa: E501


def config() -> FactsSourcesConfig:
    return FactsSourcesConfig.from_dict(json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8")))


def source(dials: bool, keep: CallKeep | None = None) -> tuple[BigQueryFactsSource, FakeBigQuery]:
    keep = keep or CallKeep()
    fake = FakeBigQuery(respond=lambda sql, params: [])
    settings = FactsQuerySettings(calls_keep=keep.mode, call_keep_min_ms=keep.min_ms, dials=dials)
    runner = BigQueryRunner(fake, "US", 5 * GB, 20 * GB)
    return BigQueryFactsSource(config(), runner, settings, now=lambda: NOW), fake


def cm_columns(sql: str) -> set[str]:
    """The columns of the calls view a query references (what BigQuery bills)."""
    return set(re.findall(r"\bcm\.([A-Za-z_][A-Za-z0-9_]*)", sql))


# ------------------------------------------------------------------ the SQL


def test_calls_sql_dials_on_selects_every_dial_with_kept_column() -> None:
    cfg = config()
    for sql in (calls_sql(cfg, dials=True), calls_sql(cfg, india_ids=True, dials=True)):
        check_read_only(sql)
        assert f"       {KEEP_TALKED} AS kept\nFROM" in sql
        # one row per call id as before, and no keep rule in QUALIFY: every dial leaves BigQuery
        assert sql.rstrip().endswith(
            f"QUALIFY ROW_NUMBER() OVER (PARTITION BY cm.call_id ORDER BY {CALL_ORDER}) = 1"
        )
        assert sql.count(KEEP_TALKED) == 1 and "@keep_min_ms" in sql
    # the only difference from today's SQL: the rule moves from QUALIFY to the kept column
    on, off = calls_sql(cfg, india_ids=True, dials=True), calls_sql(cfg, india_ids=True)
    assert on.replace(f",\n       {KEPT_COLUMN}", "") == off.replace(f"\n  AND {KEEP_TALKED}", "")


def test_calls_sql_dials_off_is_todays_sql() -> None:
    cfg = config()
    assert calls_sql(cfg, india_ids=True) == TODAY_CALLS_INDIA
    assert calls_sql(cfg, india_ids=True, dials=False) == TODAY_CALLS_INDIA
    joined = TODAY_INDIA_CTE + TODAY_CALLS_INDIA.replace(
        "WHERE CAST(cm.lead_email AS STRING) IN UNNEST(@india)\n  AND cm.call_id",
        "JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)\nWHERE cm.call_id",
    )
    assert calls_sql(cfg) == joined
    assert lookup_calls_sql(cfg) == TODAY_LOOKUP
    # with keep all the dials never apply: the query is today's `all` query
    everything = CallKeep("all")
    assert calls_sql(cfg, keep=everything, dials=True) == calls_sql(cfg, keep=everything)
    # the source with the dials off sends exactly that text
    src, fake = source(dials=False)
    src.leads()
    src.calls(NOW - timedelta(days=2))
    src.lookup_calls(["900001"])
    sent = [c.sql for c in fake.runs() if "dial_log" in c.sql]
    assert sent == [TODAY_CALLS_INDIA, TODAY_LOOKUP]


def test_calls_sql_dials_reads_same_columns_on_and_off() -> None:
    cfg = config()
    pairs = [
        (calls_sql(cfg, dials=True), calls_sql(cfg)),
        (calls_sql(cfg, india_ids=True, dials=True), calls_sql(cfg, india_ids=True)),
        (lookup_calls_sql(cfg, dials=True), lookup_calls_sql(cfg)),
    ]
    for on, off in pairs:
        assert cm_columns(on) == cm_columns(off)
        assert re.findall(r"`([^`]+)`", on) == re.findall(r"`([^`]+)`", off)  # the same tables
    assert cm_columns(dials_load_sql(cfg)) == cm_columns(calls_sql(cfg))


# Invented dials: (call id, connected, connected for 3 minutes, duration ms, minutes after NOW - 1 day)
DIALS = [
    ("C-01", 1, 0, 20_000, 0),
    ("C-02", 0, 1, 10_000, 1),
    ("C-03", 0, 0, 60_000, 2),
    ("C-04", 0, 0, 59_999, 3),
    ("C-05", 0, 0, None, 4),
    ("C-06", None, None, 0, 5),
    ("C-07", 0, 0, -5, 6),
    ("C-08", 0, 0, 900_000, 7),
    ("C-09", 0, 0, 30_000, 8),  # the longest row of C-09 did not connect ...
    ("C-09", 1, 0, 10_000, 9),  # ... so the call is not kept
    ("C-10", 1, 0, 70_000, 10),
    ("C-10", 0, 0, 5_000, 11),
]


def _rows() -> list[CallRow]:
    base = NOW - timedelta(days=1)
    return [
        CallRow(
            cid,
            "100001",
            base + timedelta(minutes=m),
            ms if ms is None or ms >= 0 else None,
            bool(c),
            bool(c3),
        )
        for cid, c, c3, ms, m in DIALS
    ]


def _sql_kept_column(min_ms: int) -> dict[str, bool]:
    """The `kept` column of the dials query evaluated by SQLite on the same rows: one row per call
    id in the query's order, then the module's own column text."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "create table dials (call_id text, is_connected int, is_connected_3mins int,"
        " call_duration int, activity_date_time text)"
    )
    base = NOW - timedelta(days=1)
    db.executemany(
        "insert into dials values (?, ?, ?, ?, ?)",
        [(cid, c, c3, ms, (base + timedelta(minutes=m)).isoformat()) for cid, c, c3, ms, m in DIALS],
    )
    sql = (
        f"select cm.call_id, {KEPT_COLUMN} from (select d.*, row_number() over (partition by d.call_id"
        f" order by {CALL_ORDER.replace('cm.', 'd.')}) as rn from dials d) as cm where cm.rn = 1"
    )
    return {r[0]: bool(r[1]) for r in db.execute(sql, {"keep_min_ms": min_ms}).fetchall()}


@pytest.mark.parametrize("min_ms", [60_000, 0, 30_000, 300_000])
def test_kept_column_matches_callkeep_on_invented_rows(min_ms: int) -> None:
    keep = CallKeep("talked", min_ms)
    memory = InMemoryFactsSource(call_rows=_rows(), call_keep=keep, dials_enabled=True)
    rows = memory.calls(None)
    assert len(rows) == len(DIALS)  # every dial is handed over
    by_id = {r.call_id: r.kept for r in rows}
    assert by_id == _sql_kept_column(min_ms)
    # every row of a call id carries its call's flag, and the kept ones are the rule's
    assert {r.call_id for r in rows if r.kept} == {
        c.call_id for c in InMemoryFactsSource(call_rows=_rows(), call_keep=keep).calls(None)
    }
    assert {r.kept for r in rows if r.call_id == "C-10"} == {by_id["C-10"]}
    assert [r.kept for r in mark_kept(_rows(), keep)] == [r.kept for r in rows]
    assert {(r.call_id, r.kept) for r in memory.lookup_calls(["100001"])} == {
        (r.call_id, r.kept) for r in rows
    }


def test_lookup_calls_sql_dials_on() -> None:
    cfg = config()
    sql = lookup_calls_sql(cfg, dials=True)
    check_read_only(sql)
    assert "IN UNNEST(@ids)" in sql and f"{KEEP_TALKED} AS kept" in sql
    assert sql.rstrip().endswith("cm.activity_date_time DESC) = 1")
    src, fake = source(dials=True)
    src.lookup_calls(["900001"])
    src.calls(NOW - timedelta(days=2))
    for run in [c for c in fake.runs() if "dial_log" in c.sql]:
        assert " AS kept" in run.sql and run.params["keep_min_ms"] == 60_000


def test_dials_load_sql_shape() -> None:
    sql = dials_load_sql(config())
    check_read_only(sql)
    assert "`example-project.crm_views.dial_log` cm" in sql and "lead_cycles" not in sql
    for part in (
        "cm.call_id IS NOT NULL",
        "IN UNNEST(@ids)",
        "cm.activity_date >= DATE(@cutoff, @zone)",
        "cm.activity_date_time >= DATETIME(@cutoff, @zone)",
        "INTERVAL 1 HOUR",
        " AS kept",
    ):
        assert part in sql
    assert sql.rstrip().endswith("cm.activity_date_time DESC) = 1")
    src, fake = source(dials=True)
    cutoff = datetime(2026, 5, 5, tzinfo=IST)
    src.dials_load(["900002", "900001", ""], cutoff)
    (run,) = fake.runs()
    assert run.params["ids"] == ["900001", "900002"] and run.params["cutoff"] == cutoff
    assert set(re.findall(r"@([a-z][a-z0-9_]*)", run.sql)) == set(run.params)
    assert "900001" not in run.sql


def test_planned_queries_include_dials_load() -> None:
    on, _ = source(dials=True)
    planned = {n: (sql, params) for n, sql, params in on.planned_queries(sample_ids=3)}
    sql, params = planned["dials_load"]
    assert sql == dials_load_sql(config())
    assert {p.name for p in params} == {"zone", "ids", "cutoff", "keep_min_ms"}
    for name in ("calls", "calls_joined", "calls_backfill_batch", "lookup_calls"):
        assert " AS kept" in planned[name][0]
    off, _ = source(dials=False)
    assert "dials_load" not in {n for n, _, _ in off.planned_queries(sample_ids=3)}
    assert on.describe()["dials"] == "on" and "dials" not in off.describe()


def test_call_from_row_reads_kept_default_true() -> None:
    base = {"call_id": "C-1", "lead_id": "100001", "started_at": NOW}
    assert call_from_row(base).kept is True  # no column: the dials are off
    assert call_from_row({**base, "kept": False}).kept is False
    assert call_from_row({**base, "kept": True}).kept is True
    assert call_from_row({**base, "kept": None}).kept is True
    assert CallRow("C-1", "100001", NOW).kept is True


# ------------------------------------------------------------------ settings and refusals


def test_config_dials_on_with_keep_all_refused() -> None:
    with pytest.raises(ConfigError, match="HUB_FACTS_DIALS"):
        load_facts_query_settings({"HUB_FACTS_DIALS": "on", "HUB_FACTS_CALLS_KEEP": "all"})
    with pytest.raises(ConfigError, match="HUB_FACTS_DIALS"):
        load_facts_query_settings({"HUB_FACTS_DIALS": "maybe"})
    assert load_facts_query_settings({}).dials is True  # on by default
    assert load_facts_query_settings({"HUB_FACTS_DIALS": "OFF"}).dials is False
    # keep all without the setting: every dial is a call row, the dials stay off
    assert load_facts_query_settings({"HUB_FACTS_CALLS_KEEP": "all"}).dials is False
    # built in code: off, as before (unset, which only the database tests' fixture may turn on)
    assert FactsQuerySettings().dials is None and not source(dials=None)[0].dials


def _activity(**change: Any) -> dict[str, Any]:
    data = json.loads((EXAMPLE / SOURCES_FILE).read_text(encoding="utf-8"))
    mapping = copy.deepcopy(data["_activity_example"][0])
    mapping.update(change)
    data["activity"] = [mapping]
    return data


def test_activity_mapping_attempts_day_refused() -> None:
    with pytest.raises(PrivateContentError, match="attempts come from the calls source"):
        FactsSourcesConfig.from_dict(_activity(kind="attempts_day"))


def test_activity_mapping_dials_prefix_refused() -> None:
    with pytest.raises(PrivateContentError, match="dials:"):
        FactsSourcesConfig.from_dict(_activity(id_prefix="dials:"))
    assert FactsSourcesConfig.from_dict(_activity(id_prefix="dial:")).activity[0].id_prefix == "dial:"


def test_dials_settings_bounds() -> None:
    s = load_facts_settings({})
    assert (s.dials_keep_days, s.dials_max_per_lead, s.dials_guard_ratio, s.dials_guard_min) == (
        183,
        400,
        0.5,
        200,
    )
    for name, bad in (
        ("HUB_FACTS_DIALS_KEEP_DAYS", "29"),
        ("HUB_FACTS_DIALS_KEEP_DAYS", "731"),
        ("HUB_FACTS_DIALS_MAX_PER_LEAD", "49"),
        ("HUB_FACTS_DIALS_MAX_PER_LEAD", "1001"),
        ("HUB_FACTS_DIALS_GUARD_RATIO", "1.5"),
        ("HUB_FACTS_DIALS_GUARD_MIN", "-1"),
    ):
        with pytest.raises(ConfigError, match=name):
            load_facts_settings({name: bad})
    edge = load_facts_settings(
        {
            "HUB_FACTS_DIALS_KEEP_DAYS": "30",
            "HUB_FACTS_DIALS_MAX_PER_LEAD": "1000",
            "HUB_FACTS_DIALS_GUARD_RATIO": "0",
            "HUB_FACTS_DIALS_GUARD_MIN": "0",
        }
    )
    assert (edge.dials_keep_days, edge.dials_max_per_lead, edge.dials_guard_ratio, edge.dials_guard_min) == (
        30,
        1000,
        0.0,
        0,
    )


# ------------------------------------------------------------------ the windows


def test_calls_window_bigquery_memory_batch() -> None:
    bq, _ = source(dials=True)
    since = NOW - timedelta(days=2)
    assert bq.calls_window(since) == (since, None)
    assert bq.calls_window(None) == (bq.window_start(), None)
    assert bq.dials and dials_on(bq) and not dials_on(source(dials=False)[0])
    assert not source(dials=True, keep=CallKeep("all"))[0].dials  # never with keep all
    memory = InMemoryFactsSource(dials_enabled=True)
    assert memory.calls_window(since) == (since, None)
    assert memory.calls_window(None) == (datetime(1970, 1, 1, tzinfo=UTC), None)
    assert dials_on(memory) and not dials_on(InMemoryFactsSource())
    start, end = NOW - timedelta(days=60), NOW - timedelta(days=29)
    batch = BatchSource(bq, Snapshot([], [], set()), start, end, None)
    assert batch.calls_window(since) == (start, end) and batch.dials is True
    assert BatchSource(memory, Snapshot([], [], set()), start, end, None).calls_window(None) == (start, end)


# ------------------------------------------------------------------ the merge of a lead's dials

T0 = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)


def d(minutes: int, ms: int | None = 1_000, pa: int | None = 7) -> Dial:
    return Dial(T0 + timedelta(minutes=minutes), ms, pa)


def test_merge_dials_replaces_only_the_window() -> None:
    stored = [d(0), d(10), d(20), d(30), d(40)]
    lo, hi = T0 + timedelta(minutes=10), T0 + timedelta(minutes=30)
    # the source now has one dial in [10, 30) instead of two, with a corrected duration
    new, dropped = merge_dials(stored, [d(15, 9_000)], lo, hi, 400)
    assert new == [d(0), d(15, 9_000), d(30), d(40)] and dropped == 0
    # an open window (hi None) replaces everything from lo on
    new, _ = merge_dials(stored, [d(25)], lo, None, 400)
    assert new == [d(0), d(25)]
    # an empty read of the window deletes the window's dials, nothing else
    assert merge_dials(stored, [], lo, hi, 400)[0] == [d(0), d(30), d(40)]
    # the same read twice gives the same list
    once = merge_dials(stored, [d(10), d(20)], lo, hi, 400)[0]
    assert once == stored and merge_dials(once, [d(10), d(20)], lo, hi, 400)[0] == stored


def test_merge_dials_cap_keeps_newest() -> None:
    stored = [d(m) for m in range(0, 60)]
    new, dropped = merge_dials(stored, [d(100), d(101)], T0 + timedelta(minutes=90), None, 50)
    assert dropped == 12 and len(new) == 50
    assert new[0] == d(12) and new[-1] == d(101)


def test_merge_dials_sort_is_stable_on_ties() -> None:
    same = [d(5, 2_000, 9), d(5, None, 9), d(5, 2_000, None), d(5, 1_000, 3)]
    a, _ = merge_dials([], same, T0, None, 400)
    b, _ = merge_dials([], list(reversed(same)), T0, None, 400)
    assert a == b == [d(5, None, 9), d(5, 1_000, 3), d(5, 2_000, None), d(5, 2_000, 9)]
    # two dials at the same second by the same advisor are two dials
    assert len(merge_dials([], [d(5), d(5)], T0, None, 400)[0]) == 2


def test_retention_cutoff_is_the_start_of_the_ist_day() -> None:
    # the drop itself (a dial before the cutoff is never written, `dials_too_old`) is checked by
    # the facts run against a database: test_db_dials.py, test_dials_older_than_the_retention_are_dropped
    now = datetime(2026, 12, 7, 20, 0, tzinfo=UTC)  # already 8 Dec in IST
    assert retention_cutoff(now, 183) == datetime(2026, 6, 8, tzinfo=IST)
    assert retention_cutoff(datetime(2026, 12, 7, 18, 29, tzinfo=UTC), 183) == datetime(
        2026, 6, 7, tzinfo=IST
    )


def test_insert_only_adds_what_is_missing_and_keeps_the_rest() -> None:
    stored = [d(0), d(10, 1_000, 7), d(20)]
    new, _ = add_missing(stored, [d(10, 5_000, 7), d(10, 1_000, 8), d(30)], 400)
    # same time and advisor as a stored dial: not added again; another advisor or time: added
    assert new == [d(0), d(10, 1_000, 7), d(10, 1_000, 8), d(20), d(30)]


def test_guard_holds_on_few_or_no_dials_read_and_a_ratio_of_0_is_off() -> None:
    assert guard_holds(400, 199, 0.5, 200) and guard_holds(400, 0, 0.5, 200)
    assert not guard_holds(400, 200, 0.5, 200)  # half read: the window is replaced
    assert not guard_holds(199, 0, 0.5, 200) and not guard_holds(0, 0, 0.5, 0)  # too few stored
    assert guard_holds(1, 0, 0.5, 0)  # a minimum of 0 does not switch it off
    # a ratio of 0: nothing is fewer than none, so the guard is off, also on an empty read
    assert not guard_holds(400, 0, 0.0, 200) and not guard_holds(400, 1, 0.0, 200)


def test_make_dial_bounds() -> None:
    assert make_dial(T0, -5, 1) == Dial(T0, None, 1)
    assert make_dial(T0, 3_000_000_000, 1) == Dial(T0, None, 1)
    assert make_dial(T0, 2_147_483_647, 2_147_483_647).pa == 2_147_483_647
    with pytest.raises(PersonIdTooLarge, match="person id"):
        make_dial(T0, 1, 2_147_483_648)
