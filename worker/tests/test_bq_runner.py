"""The guarded BigQuery runner: read-only text, parameters, dry run first, the byte caps, the
statistics and the retry classification. A fake client; no network, no BigQuery library."""

from __future__ import annotations

import pytest
from fakes.fake_bigquery import FakeBigQuery, HttpError, TransportError

from hub_worker.sources.bq_runner import (
    BigQueryRunner,
    BytesCapExceeded,
    Param,
    ReadOnlyViolation,
    SourceQueryError,
    SourceTransientError,
    TotalBytesCapExceeded,
    check_read_only,
    classify,
    is_transient_source_error,
    stats_summary,
)

GB = 1_000_000_000


def runner(fake: FakeBigQuery, per_query: int = 5 * GB, total: int = 20 * GB) -> BigQueryRunner:
    return BigQueryRunner(fake, "US", per_query, total)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "  with a AS (SELECT 1 AS x) SELECT x FROM a",
        "SELECT updated_at, set_name, call_id FROM `p-proj1.d.t` WHERE note = 'drop table x; insert'",
        "SELECT REGEXP_REPLACE(name, r'\\s+', ' ') FROM `p-proj1.d.t` -- delete this comment\n",
        "SELECT 1;",
    ],
)
def test_read_only_queries_pass(sql: str) -> None:
    assert check_read_only(sql) == sql


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO `p.d.t` VALUES (1)",
        "SELECT 1; DROP TABLE `p.d.t`",
        "DECLARE x INT64 DEFAULT 1; SELECT x",
        "CREATE TABLE `p.d.t` AS SELECT 1",
        "SELECT 1 FROM t WHERE x IN (SELECT 1) UNION ALL MERGE",
        "EXPORT DATA OPTIONS (uri='gs://x') AS SELECT 1",
        "",
    ],
)
def test_anything_else_is_refused(sql: str) -> None:
    with pytest.raises(ReadOnlyViolation):
        check_read_only(sql)


def test_a_refused_query_never_reaches_bigquery() -> None:
    fake = FakeBigQuery()
    with pytest.raises(ReadOnlyViolation):
        runner(fake).query("bad", "DELETE FROM `p.d.t` WHERE true")
    assert fake.calls == []


def test_params_are_checked() -> None:
    with pytest.raises(ValueError):
        Param("bad-name", "STRING", "x")
    with pytest.raises(ValueError):
        Param("ok", "VARCHAR", "x")
    with pytest.raises(ValueError):
        Param("ids", "STRING", "not-a-list", array=True)


def test_dry_run_first_then_the_capped_run_in_the_location() -> None:
    fake = FakeBigQuery(respond=lambda sql, p: [{"n": p["x"]}], dry_bytes=123)
    r = runner(fake, per_query=4 * GB)
    rows = r.query("one", "SELECT @x AS n", [Param("x", "INT64", 7)])
    assert rows == [{"n": 7}]
    assert [c.kind for c in fake.calls] == ["dry", "run"]
    assert fake.calls[1].maximum_bytes_billed == 4 * GB
    assert {c.location for c in fake.calls} == {"US"}
    assert fake.calls[1].params == {"x": 7}
    assert r.used_bytes == 123


def test_dry_run_only_never_runs() -> None:
    fake = FakeBigQuery(dry_bytes=555)
    r = runner(fake)
    assert r.dry_run("probe", "SELECT 1") == 555
    assert [c.kind for c in fake.calls] == ["dry"]
    assert r.used_bytes == 0


def test_per_query_cap_refuses_without_running() -> None:
    fake = FakeBigQuery(dry_bytes=6 * GB)
    r = runner(fake)
    with pytest.raises(BytesCapExceeded) as e:
        r.query("big", "SELECT 1")
    assert isinstance(e.value, SourceQueryError) and not is_transient_source_error(e.value)
    assert [c.kind for c in fake.calls] == ["dry"]
    assert r.take_stats()[0].refused == "over the per-query cap"


def test_total_cap_refuses_the_query_that_would_pass_it_and_everything_after() -> None:
    fake = FakeBigQuery(dry_bytes=4 * GB)
    r = runner(fake, total=10 * GB)
    r.query("a", "SELECT 1")
    r.query("b", "SELECT 1")
    with pytest.raises(TotalBytesCapExceeded):
        r.query("c", "SELECT 1")  # 8 used + 4 would pass 10
    assert len(fake.runs()) == 2
    fake.dry_bytes = 1
    r.query("d", "SELECT 1")  # 1 more still fits under 10
    r.used_bytes = 10 * GB
    before = len(fake.calls)
    with pytest.raises(TotalBytesCapExceeded):
        r.query("e", "SELECT 1")
    assert len(fake.calls) == before  # not even a dry run once the cap is reached


def test_billed_bytes_count_against_the_total() -> None:
    fake = FakeBigQuery(dry_bytes=100, billed=10_485_760)  # BigQuery bills at least 10 MB
    r = runner(fake)
    r.query("small", "SELECT 1")
    assert r.used_bytes == 10_485_760
    s = stats_summary(r.take_stats())
    assert (
        s["queries"] == 1
        and s["bytes_billed"] == 10_485_760
        and s["per_query"]["small"]["dry_run_bytes"] == 100
    )
    assert r.take_stats() == []  # taken once


@pytest.mark.parametrize(
    ("exc", "transient"),
    [
        (HttpError(500), True),
        (HttpError(503), True),
        (HttpError(429), True),
        (HttpError(403, reasons=("rateLimitExceeded",)), True),
        (HttpError(403, reasons=("accessDenied",)), False),
        (HttpError(400, "Unrecognized name: lead_status"), False),
        (HttpError(404, "Not found: Table"), False),
        (ConnectionError("reset"), True),
        (TimeoutError("read timed out"), True),
        (TransportError("dns"), True),
        (ValueError("bad"), False),
    ],
)
def test_retry_classification(exc: BaseException, transient: bool) -> None:
    assert classify(exc) is transient
    fake = FakeBigQuery(fail_run=exc)
    with pytest.raises(SourceTransientError if transient else SourceQueryError) as e:
        runner(fake).query("q", "SELECT 1")
    assert is_transient_source_error(e.value) is transient
    assert "q:" in str(e.value)


def test_a_failing_dry_run_is_classified_too() -> None:
    fake = FakeBigQuery(fail_dry=HttpError(400, "Syntax error"))
    with pytest.raises(SourceQueryError):
        runner(fake).query("q", "SELECT 1")
    assert fake.runs() == []
