"""The data checks of milestone M1 (design 7.2 V1 to V7, section 8 checks 1 to 6, the real list
of lead-status values, the owner-key test) plus the checks that settle this worker's own
assumptions about the sources.

Every check:
- builds its SQL from the private source names (`sources.json`) and the transcript table
  setting, never from names in the code;
- runs through `BigQueryRunner`: read-only, parameters for values, dry run first, byte caps;
- returns aggregates and counts only: no lead ids, no transcript text, no names of people. Pods
  are named after people, so pods are numbered (`pod_1` is the pod with the most calls), never
  named. Text columns are only ever measured (lengths, pattern counts), never selected.

Run with `python -m hub_worker.checks` (see `__main__`).
"""

# The module is mostly SQL text, which reads better on long lines than wrapped.
# ruff: noqa: E501

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from hub_worker.sources.bq_runner import Param
from hub_worker.sources.facts_config import (
    FactsSourcesConfig,
    TimeColumn,
    checked_column,
    checked_project,
)
from hub_worker.sources.settings import checked_table
from hub_worker.status_map import StatusMap

Query = tuple[str, str, list[Param]]


class CheckNotConfigured(RuntimeError):
    """The check needs a name that the private sources file does not give."""


@dataclass(frozen=True)
class CheckContext:
    cfg: FactsSourcesConfig
    transcript_table: str | None
    location: str = "US"
    status_map: StatusMap | None = None

    @property
    def zone(self) -> Param:
        return Param("zone", "STRING", self.cfg.datetime_zone)

    @property
    def checks(self) -> dict[str, Any]:
        return self.cfg.checks

    def transcripts(self) -> str:
        if not self.transcript_table:
            raise CheckNotConfigured("needs HUB_BQ_TRANSCRIPT_TABLE")
        return checked_table(self.transcript_table, "HUB_BQ_TRANSCRIPT_TABLE")

    def lookup(self) -> tuple[str, Any]:
        if self.cfg.lookup is None or self.cfg.lookup_columns is None:
            raise CheckNotConfigured("needs tables.lookup in sources.json")
        return self.cfg.lookup, self.cfg.lookup_columns

    def section(self, key: str) -> Any:
        value = self.checks.get(key)
        if value is None:
            raise CheckNotConfigured(f"needs checks.{key} in sources.json")
        return value


@dataclass(frozen=True)
class Check:
    name: str
    title: str
    build: Callable[[CheckContext], list[Query]]
    reduce: Callable[[CheckContext, dict[str, list[dict[str, Any]]]], dict[str, Any]]
    summary: Callable[[dict[str, Any]], str]
    tags: tuple[str, ...] = field(default_factory=tuple)


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------


def _plain(value: Any) -> Any:
    """JSON-safe aggregates."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, 4)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    return value


def _rows(rows: list[dict[str, Any]], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    """Only the declared aggregate columns of each row (anything else a query returns is dropped)."""
    return [{k: _plain(r.get(k)) for k in keys} for r in rows]


def _share(part: Any, whole: Any) -> float | None:
    try:
        return round(float(part) / float(whole), 4) if whole else None
    except (TypeError, ValueError):
        return None


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.1f}%"


def _india(cfg: FactsSourcesConfig) -> str:
    return f"SELECT DISTINCT CAST(l.lead_email AS STRING) AS lead_id FROM `{cfg.leads}` l WHERE l.lead_email IS NOT NULL"


def _split(table: str) -> tuple[str, str, str]:
    project, dataset, name = table.split(".")
    return project, dataset, name


def _int(p: str, v: int) -> Param:
    return Param(p, "INT64", int(v))


def _region(location: str) -> str:
    return f"region-{location.lower()}"


def _working_set_cte(cfg: FactsSourcesConfig) -> str:
    """Working-set lead ids, with the source's rule (latest cycle, last dial or sale within @months)."""
    return f"""ws AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id
  FROM `{cfg.leads}` l
  WHERE l.lead_email IS NOT NULL
  GROUP BY 1
  HAVING COALESCE(MAX(l.Lead_created_time) >= DATETIME(DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH)), FALSE)
      OR COALESCE(MAX(l.last_call_attempted_date) >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH), FALSE)
      OR COALESCE(MAX(l.sale_date) >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH), FALSE)
)"""


def _norm(expr: str) -> str:
    """Owner names match ignoring case and runs of spaces (as the facts sync does)."""
    return f"LOWER(TRIM(REGEXP_REPLACE({expr}, r'\\s+', ' ')))"


# ---------------------------------------------------------------------------------------------
# V1 to V7 (design 7.2)
# ---------------------------------------------------------------------------------------------


def _v_calls_cte(cfg: FactsSourcesConfig, *, min_ms_param: bool = True, extra: str = "") -> str:
    cond = " AND cm.call_duration > @min_ms" if min_ms_param else ""
    return f"""india AS ({_india(cfg)}),
calls AS (
  SELECT cm.call_id,
         MAX(cm.activity_date_time) AS started_local,
         MAX(cm.call_duration) AS duration_ms,
         MAX(COALESCE(cm.is_connected, 0)) > 0 AS connected{extra}
  FROM `{cfg.calls}` cm
  JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days DAY){cond}
    AND cm.activity_date < CURRENT_DATE(@zone)
  GROUP BY cm.call_id
)"""


def _tx_cte(t: str) -> str:
    return f"""tx AS (
  SELECT call_id,
         MIN(processing_timestamp) AS first_processed,
         MAX(processing_timestamp) AS last_processed,
         COUNT(*) AS rows_per_call
  FROM `{t}`
  WHERE hubspot_call_datetime >= TIMESTAMP(DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days + 1 DAY), @zone)
    AND status = 'completed'
  GROUP BY call_id
)"""


# The call-time column of the call master: whether it is the start of the call or its end (or the
# time the call was logged) is not settled. The first measurement put the first transcript
# processing time about 9 minutes before "call time plus duration" for most calls, which fits an
# end or log time. So V1 measures the delay against both readings, side by side:
#   as_given       processing time minus the call time as given (right if it is the end time)
#   plus_duration  processing time minus (call time + duration) (right if it is the start time)
# A reading is consistent when few or none of its delays are negative (a transcript cannot be
# processed before the call ended).
V1_READINGS = ("as_given", "plus_duration")
V1_CONSISTENT_MAX_NEGATIVE_SHARE = 0.02


def build_v1(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    sql = f"""WITH {_v_calls_cte(ctx.cfg)},
{_tx_cte(t)},
j AS (
  SELECT c.*, tx.first_processed, tx.last_processed, tx.rows_per_call,
         TIMESTAMP_DIFF(tx.first_processed, TIMESTAMP(c.started_local, @zone), MINUTE) AS lag_as_given_min,
         TIMESTAMP_DIFF(tx.first_processed,
           TIMESTAMP_ADD(TIMESTAMP(c.started_local, @zone), INTERVAL DIV(c.duration_ms, 1000) SECOND),
           MINUTE) AS lag_plus_duration_min,
         IFNULL(EXTRACT(HOUR FROM c.started_local), -1) AS hour_local
  FROM calls c LEFT JOIN tx USING (call_id)
)
SELECT hour_local AS call_hour_local,
       COUNT(*) AS calls_over_5_min,
       COUNTIF(first_processed IS NOT NULL) AS with_transcript,
       COUNTIF(lag_as_given_min IS NOT NULL) AS measured_as_given,
       APPROX_QUANTILES(lag_as_given_min, 20) AS lag_as_given_min_5pct_steps,
       COUNTIF(lag_as_given_min < 0) AS negative_as_given,
       COUNTIF(lag_plus_duration_min IS NOT NULL) AS measured_plus_duration,
       APPROX_QUANTILES(lag_plus_duration_min, 20) AS lag_plus_duration_min_5pct_steps,
       COUNTIF(lag_plus_duration_min < 0) AS negative_plus_duration,
       COUNTIF(rows_per_call > 1) AS calls_with_several_rows,
       COUNTIF(TIMESTAMP_DIFF(last_processed, first_processed, MINUTE) > 60) AS rewritten_after_1h
FROM j
GROUP BY ROLLUP (hour_local)
ORDER BY call_hour_local
"""
    return [("v1_lag", sql, [ctx.zone, _int("days", 7), _int("min_ms", 300_000)])]


_V1_KEYS = ("call_hour_local", "calls_over_5_min", "with_transcript",
            "measured_as_given", "lag_as_given_min_5pct_steps", "negative_as_given",
            "measured_plus_duration", "lag_plus_duration_min_5pct_steps", "negative_plus_duration",
            "calls_with_several_rows", "rewritten_after_1h")  # fmt: skip
_V1_MEANING = {
    "as_given": "first processing time minus the call time as given (right if the column is the end "
    "or log time of the call)",
    "plus_duration": "first processing time minus (call time + duration) (right if the column is the "
    "start of the call)",
}


def _median(steps: Any) -> Any:
    return steps[len(steps) // 2] if isinstance(steps, list) and steps else None


def _v1_reading(name: str, overall: dict[str, Any] | None, hours: list[dict[str, Any]]) -> dict[str, Any]:
    """One reading's delays: from the ROLLUP total row; without one, counts summed over the hours
    (percentiles cannot be summed)."""
    if overall is not None:
        measured, negative = overall[f"measured_{name}"], overall[f"negative_{name}"]
        steps = overall[f"lag_{name}_min_5pct_steps"]
    else:
        measured = sum(h[f"measured_{name}"] or 0 for h in hours)
        negative = sum(h[f"negative_{name}"] or 0 for h in hours)
        steps = None
    return {
        "meaning": _V1_MEANING[name],
        "measured": measured or 0,
        "minutes_5pct_steps": steps,
        "median_min": _median(steps),
        "negative": negative or 0,
        "share_negative": _share(negative or 0, measured),
    }


def v1_verdict(readings: dict[str, dict[str, Any]]) -> str:
    """`as_given`, `plus_duration`, `both`, `neither` or `unknown` (nothing measured)."""
    ok = [n for n in V1_READINGS if readings[n]["share_negative"] is not None
          and readings[n]["share_negative"] <= V1_CONSISTENT_MAX_NEGATIVE_SHARE]  # fmt: skip
    if all(readings[n]["share_negative"] is None for n in V1_READINGS):
        return "unknown"
    if len(ok) == 2:
        return "both"
    return ok[0] if ok else "neither"


def reduce_v1(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["v1_lag"], _V1_KEYS)
    overall = next((r for r in rows if r["call_hour_local"] is None), None)  # the ROLLUP total
    hours = [r for r in rows if r["call_hour_local"] is not None]
    total = overall["calls_over_5_min"] if overall else sum(r["calls_over_5_min"] or 0 for r in hours)
    with_tx = overall["with_transcript"] if overall else sum(r["with_transcript"] or 0 for r in hours)
    readings = {n: _v1_reading(n, overall, hours) for n in V1_READINGS}
    verdict = v1_verdict(readings)
    return {
        "days": 7,
        "by_hour": hours,
        "calls_over_5_min": total or 0,
        "with_transcript": with_tx or 0,
        "coverage": _share(with_tx, total),
        "readings": readings,
        "consistent_reading": verdict,
        "consistent_max_negative_share": V1_CONSISTENT_MAX_NEGATIVE_SHARE,
        "note": "call_hour_local is the hour of the call time as given; V1b (first seen by the poller) "
        "is measured by running the poller, not by a query",
    }


_V1_VERDICT_TEXT = {
    "as_given": "consistent: the call time as given (it reads as the end or log time of the call)",
    "plus_duration": "consistent: call time plus duration (the call time reads as the start)",
    "both": "consistent: both readings (few negatives either way)",
    "neither": "consistent: neither reading (both have many negative delays)",
    "unknown": "consistent: not known (no delays measured)",
}


def summary_v1(r: dict[str, Any]) -> str:
    parts = []
    for n, label in (("as_given", "vs call time as given"), ("plus_duration", "vs call time plus duration")):
        x = r["readings"][n]
        parts.append(f"{label}: median {x['median_min']} min, {x['negative']} negative "
                     f"({_pct(x['share_negative'])})")  # fmt: skip
    return (
        f"{r['calls_over_5_min']} calls over 5 min in 7 days, {_pct(r['coverage'])} with a transcript; "
        + "; ".join(parts)
        + f"; {_V1_VERDICT_TEXT[r['consistent_reading']]}"
    )


def build_v2(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    sql = f"""WITH {_v_calls_cte(ctx.cfg, extra=", ANY_VALUE(cm.POD) AS pod")},
{_tx_cte(t)}
SELECT DATE(c.started_local) AS day, c.pod,
       COUNT(*) AS calls_over_5_min,
       COUNTIF(tx.call_id IS NOT NULL) AS with_transcript
FROM calls c LEFT JOIN tx USING (call_id)
GROUP BY day, pod
"""
    return [("v2_coverage", sql, [ctx.zone, _int("days", 14), _int("min_ms", 300_000)])]


def reduce_v2(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = res["v2_coverage"]
    by_day: dict[str, list[int]] = {}
    by_pod: dict[Any, list[int]] = {}
    for r in rows:
        n, w = int(r.get("calls_over_5_min") or 0), int(r.get("with_transcript") or 0)
        d = _plain(r.get("day"))
        by_day.setdefault(d, [0, 0])
        by_day[d][0] += n
        by_day[d][1] += w
        by_pod.setdefault(r.get("pod"), [0, 0])
        by_pod[r.get("pod")][0] += n
        by_pod[r.get("pod")][1] += w
    pods = sorted(by_pod.values(), key=lambda v: -v[0])  # names dropped: pods are named after people
    total = sum(v[0] for v in by_day.values())
    with_tx = sum(v[1] for v in by_day.values())
    return {
        "days": 14,
        "coverage": _share(with_tx, total),
        "by_day": [{"day": d, "calls_over_5_min": v[0], "with_transcript": v[1], "coverage": _share(v[1], v[0])}
                   for d, v in sorted(by_day.items())],
        "by_pod": [{"pod": f"pod_{i + 1}", "calls_over_5_min": v[0], "with_transcript": v[1],
                    "coverage": _share(v[1], v[0])} for i, v in enumerate(pods)],
        "pods_under_85pct": sum(1 for v in pods if v[0] >= 20 and (_share(v[1], v[0]) or 0) < 0.85),
    }  # fmt: skip


def summary_v2(r: dict[str, Any]) -> str:
    return (f"coverage {_pct(r['coverage'])} over 14 days; {len(r['by_pod'])} pods, "
            f"{r['pods_under_85pct']} under 85% (with 20+ calls)")  # fmt: skip


def build_v3(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    sql = f"""WITH {_v_calls_cte(ctx.cfg, min_ms_param=False)},
{_tx_cte(t)}
SELECT c.connected,
       CASE WHEN c.duration_ms IS NULL THEN 'unknown'
            WHEN c.duration_ms < 15000 THEN 'a_under_15s'
            WHEN c.duration_ms < 30000 THEN 'b_15_30s'
            WHEN c.duration_ms < 60000 THEN 'c_30_60s'
            WHEN c.duration_ms < 180000 THEN 'd_1_3min'
            WHEN c.duration_ms < 300000 THEN 'e_3_5min'
            ELSE 'f_over_5min' END AS duration_band,
       COUNT(*) AS calls,
       COUNTIF(tx.call_id IS NOT NULL) AS with_transcript,
       MIN(IF(tx.call_id IS NOT NULL, c.duration_ms, NULL)) AS min_ms_with_transcript
FROM calls c LEFT JOIN tx USING (call_id)
GROUP BY connected, duration_band
ORDER BY connected, duration_band
"""
    return [("v3_min_length", sql, [ctx.zone, _int("days", 30)])]


def reduce_v3(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["v3_min_length"], ("connected", "duration_band", "calls", "with_transcript",
                                        "min_ms_with_transcript"))  # fmt: skip
    for r in rows:
        r["coverage"] = _share(r["with_transcript"], r["calls"])
    return {"days": 30, "bands": rows}


def summary_v3(r: dict[str, Any]) -> str:
    parts = [f"{b['duration_band'][2:]}{'+' if b['connected'] else '-'} {_pct(b['coverage'])}"
             for b in r["bands"] if b["connected"]]  # fmt: skip
    return "transcribed share by duration (connected): " + ", ".join(parts)


def build_v4(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    rows_sql = f"""WITH recent AS (
  SELECT call_id, transcript_id, processing_timestamp, hubspot_call_datetime
  FROM `{t}`
  WHERE processing_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
),
per_call AS (
  SELECT call_id, COUNT(*) AS n_rows, COUNT(DISTINCT transcript_id) AS n_transcript_ids,
         TIMESTAMP_DIFF(MAX(processing_timestamp), MIN(processing_timestamp), MINUTE) AS spread_min
  FROM recent GROUP BY call_id
),
last7 AS (
  SELECT DATE(hubspot_call_datetime, @zone) AS call_day, DATE(processing_timestamp, @zone) AS processed_day,
         TIMESTAMP_DIFF(hubspot_call_datetime, processing_timestamp, HOUR) AS call_minus_processed_h
  FROM recent
  WHERE processing_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
)
SELECT
  (SELECT COUNT(*) FROM recent) AS rows_processed,
  (SELECT COUNT(*) FROM per_call) AS calls,
  (SELECT COUNTIF(n_rows > 1) FROM per_call) AS calls_with_several_rows,
  (SELECT COUNTIF(n_transcript_ids > 1) FROM per_call) AS calls_with_changed_transcript_id,
  (SELECT APPROX_QUANTILES(spread_min, 20) FROM per_call WHERE n_rows > 1) AS spread_min_5pct_steps,
  (SELECT COUNT(*) FROM last7) AS rows_last_7d,
  (SELECT COUNTIF(call_day < DATE_SUB(processed_day, INTERVAL 1 DAY)) FROM last7) AS before_day_before,
  (SELECT COUNTIF(call_day > processed_day) FROM last7) AS after_day_of,
  (SELECT COUNTIF(call_minus_processed_h < -48) FROM last7) AS outside_48h_poll,
  (SELECT APPROX_QUANTILES(call_minus_processed_h, 20) FROM last7) AS call_minus_processed_h_5pct_steps,
  (SELECT COUNTIF(hubspot_call_datetime > CURRENT_TIMESTAMP()) FROM recent) AS future_dated_rows
"""
    master_sql = f"""WITH india AS ({_india(ctx.cfg)}),
cm AS (
  SELECT cm.call_id, MAX(cm.activity_date_time) AS started_local, MAX(cm.call_duration) AS duration_ms
  FROM `{ctx.cfg.calls}` cm
  JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days DAY)
  GROUP BY cm.call_id
),
tx AS (
  SELECT call_id, MIN(hubspot_call_datetime) AS source_call_at
  FROM `{t}`
  WHERE hubspot_call_datetime >= TIMESTAMP(DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days + 1 DAY), @zone)
  GROUP BY call_id
)
SELECT COUNT(*) AS calls_with_both,
       COUNTIF(ABS(TIMESTAMP_DIFF(tx.source_call_at, TIMESTAMP(cm.started_local, @zone), MINUTE)) > 1440)
         AS source_time_more_than_1_day_off,
       APPROX_QUANTILES(TIMESTAMP_DIFF(tx.source_call_at, TIMESTAMP(cm.started_local, @zone), MINUTE), 20)
         AS source_minus_master_min_5pct_steps,
       APPROX_QUANTILES(TIMESTAMP_DIFF(tx.source_call_at,
           TIMESTAMP_SUB(TIMESTAMP(cm.started_local, @zone), INTERVAL DIV(cm.duration_ms, 1000) SECOND), MINUTE), 20)
         AS source_minus_master_less_duration_min_5pct_steps
FROM cm JOIN tx USING (call_id)
"""
    return [
        ("v4_rewrites", rows_sql, [ctx.zone, _int("days", 30)]),
        ("v4_time_vs_master", master_sql, [ctx.zone, _int("days", 30)]),
    ]


def reduce_v4(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    a = _rows(res["v4_rewrites"], ("rows_processed", "calls", "calls_with_several_rows",
                                   "calls_with_changed_transcript_id", "spread_min_5pct_steps", "rows_last_7d",
                                   "before_day_before", "after_day_of", "outside_48h_poll",
                                   "call_minus_processed_h_5pct_steps", "future_dated_rows"))  # fmt: skip
    b = _rows(res["v4_time_vs_master"], ("calls_with_both", "source_time_more_than_1_day_off",
                                         "source_minus_master_min_5pct_steps",
                                         "source_minus_master_less_duration_min_5pct_steps"))  # fmt: skip
    out: dict[str, Any] = {"days": 30, **(a[0] if a else {}), **(b[0] if b else {})}
    out["share_missed_by_today_yesterday_poll"] = _share(
        (out.get("before_day_before") or 0) + (out.get("after_day_of") or 0), out.get("rows_last_7d")
    )
    out["share_outside_48h_poll"] = _share(out.get("outside_48h_poll"), out.get("rows_last_7d"))
    # the call master's time read two ways (see V1): as given, and as the end of the call (minus
    # its duration gives the start); the median nearer zero says which one the transcript
    # source's own call time agrees with
    out["source_minus_master_median_min"] = _median(out.get("source_minus_master_min_5pct_steps"))
    out["source_minus_master_less_duration_median_min"] = _median(
        out.get("source_minus_master_less_duration_min_5pct_steps")
    )
    out["note"] = ("first seen minus processing_timestamp (V1b) needs the poller's own log; "
                   "'less_duration' reads the call master's time as the end of the call")  # fmt: skip
    return out


def summary_v4(r: dict[str, Any]) -> str:
    return (f"{r.get('calls_with_several_rows')} of {r.get('calls')} calls have several rows, "
            f"{r.get('calls_with_changed_transcript_id')} changed transcript id; "
            f"{_pct(r.get('share_outside_48h_poll'))} of last-7-day rows outside a 48 h poll; "
            f"{r.get('source_time_more_than_1_day_off')} of {r.get('calls_with_both')} India calls off by over 1 day; "
            f"source minus master median {r.get('source_minus_master_median_min')} min as given, "
            f"{r.get('source_minus_master_less_duration_median_min')} min with the master time read as the end")  # fmt: skip


def build_v5(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    cfg = ctx.cfg
    sql = f"""WITH recent AS (
  SELECT call_id, hubspot_id, MIN(processing_timestamp) AS first_processed
  FROM `{t}`
  WHERE processing_timestamp >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
    AND hubspot_call_datetime >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days + 60 DAY)
    AND status = 'completed'
  GROUP BY call_id, hubspot_id
),
owners AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         ARRAY_AGG(l.PA_name IGNORE NULLS ORDER BY l.Lead_created_time DESC LIMIT 1)[SAFE_OFFSET(0)] AS owner_name
  FROM `{cfg.leads}` l WHERE l.lead_email IS NOT NULL GROUP BY 1
),
cm AS (
  SELECT cm.call_id, ANY_VALUE(cm.PA_name) AS pa_name, ANY_VALUE(cm.pa_email) AS pa_email
  FROM `{cfg.calls}` cm
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days + 60 DAY)
  GROUP BY cm.call_id
)
SELECT CASE WHEN TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), r.first_processed, MINUTE) < 60 THEN 'a_under_1h'
            WHEN TIMESTAMP_DIFF(CURRENT_TIMESTAMP(), r.first_processed, MINUTE) < 1440 THEN 'b_1h_to_1d'
            ELSE 'c_over_1d' END AS processed_age,
       COUNT(*) AS transcripts,
       COUNTIF(o.lead_id IS NOT NULL) AS india_lead,
       COUNTIF(o.lead_id IS NOT NULL AND cm.call_id IS NOT NULL) AS india_in_call_master,
       COUNTIF(o.lead_id IS NOT NULL AND cm.pa_email IS NOT NULL) AS india_with_pa_email,
       COUNTIF(o.lead_id IS NOT NULL AND cm.call_id IS NOT NULL
               AND {_norm("cm.pa_name")} = {_norm("o.owner_name")}) AS india_caller_is_owner
FROM recent r
LEFT JOIN owners o ON o.lead_id = CAST(r.hubspot_id AS STRING)
LEFT JOIN cm ON cm.call_id = r.call_id
GROUP BY processed_age
ORDER BY processed_age
"""
    return [("v5_tie", sql, [ctx.zone, _int("days", 7)])]


def reduce_v5(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["v5_tie"], ("processed_age", "transcripts", "india_lead", "india_in_call_master",
                                 "india_with_pa_email", "india_caller_is_owner"))  # fmt: skip
    for r in rows:
        r["share_india"] = _share(r["india_lead"], r["transcripts"])
        r["share_in_call_master"] = _share(r["india_in_call_master"], r["india_lead"])
        r["share_caller_is_owner"] = _share(r["india_caller_is_owner"], r["india_in_call_master"])
    total = {k: sum(r[k] or 0 for r in rows) for k in ("transcripts", "india_lead", "india_in_call_master",
                                                       "india_caller_is_owner")}  # fmt: skip
    return {
        "days": 7,
        "by_processed_age": rows,
        "share_india": _share(total["india_lead"], total["transcripts"]),
        "share_in_call_master": _share(total["india_in_call_master"], total["india_lead"]),
        "share_caller_is_owner": _share(total["india_caller_is_owner"], total["india_in_call_master"]),
        "note": "reaching the call master within 1 hour / 1 day is read from the age buckets",
    }


def summary_v5(r: dict[str, Any]) -> str:
    return (f"{_pct(r['share_india'])} of new transcripts are India leads; {_pct(r['share_in_call_master'])} "
            f"of those are in the call master; caller is the lead owner in {_pct(r['share_caller_is_owner'])}")  # fmt: skip


def build_v6(ctx: CheckContext) -> list[Query]:
    t = ctx.transcripts()
    sql = f"""WITH india AS ({_india(ctx.cfg)}),
tx AS (
  SELECT t.call_id,
         LENGTH(t.transcript_text) AS chars,
         REGEXP_CONTAINS(t.transcript_text, r'Speaker Prospect') AS has_prospect,
         REGEXP_CONTAINS(t.transcript_text, r'Speaker Sales Rep') AS has_rep,
         REGEXP_CONTAINS(t.transcript_text, r'Speaker [A-Z] \\[') AS has_generic
  FROM `{t}` t
  JOIN india ON india.lead_id = CAST(t.hubspot_id AS STRING)
  WHERE t.hubspot_call_datetime >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL @days DAY)
    AND t.status = 'completed'
)
SELECT COUNT(*) AS transcripts,
       COUNTIF(has_prospect AND has_rep) AS explicit_both,
       COUNTIF(has_rep AND NOT has_prospect) AS rep_only,
       COUNTIF(has_prospect AND NOT has_rep) AS prospect_only,
       COUNTIF(NOT has_prospect AND NOT has_rep AND has_generic) AS generic_only,
       COUNTIF(NOT has_prospect AND NOT has_rep AND NOT has_generic) AS no_labels,
       COUNTIF(COALESCE(chars, 0) = 0) AS empty_text,
       APPROX_QUANTILES(chars, 10) AS chars_deciles
FROM tx
"""
    return [("v6_speakers", sql, [_int("days", 14)])]


def reduce_v6(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    keys = ("transcripts", "explicit_both", "rep_only", "prospect_only", "generic_only", "no_labels",
            "empty_text", "chars_deciles")  # fmt: skip
    row = (_rows(res["v6_speakers"], keys) or [{}])[0]
    row["days"] = 14
    row["share_explicit_both"] = _share(row.get("explicit_both"), row.get("transcripts"))
    row["share_generic_only"] = _share(row.get("generic_only"), row.get("transcripts"))
    return row


def summary_v6(r: dict[str, Any]) -> str:
    return (f"{r.get('transcripts')} India transcripts in 14 days: explicit labels {_pct(r.get('share_explicit_both'))}, "
            f"generic only {_pct(r.get('share_generic_only'))}, no labels {r.get('no_labels')}")  # fmt: skip


def build_v7(ctx: CheckContext) -> list[Query]:
    project, dataset, name = _split(ctx.transcripts())
    base = f"`{project}.{dataset}.INFORMATION_SCHEMA"
    p = [Param("table_name", "STRING", name)]
    cols = f"""SELECT column_name, data_type, is_partitioning_column, clustering_ordinal_position
FROM {base}.COLUMNS`
WHERE table_name = @table_name
ORDER BY ordinal_position
"""
    parts = f"""SELECT COUNT(*) AS partitions,
       MIN(IF(partition_id NOT IN ('__NULL__', '__UNPARTITIONED__'), partition_id, NULL)) AS first_partition,
       MAX(IF(partition_id NOT IN ('__NULL__', '__UNPARTITIONED__'), partition_id, NULL)) AS last_partition,
       MAX(LENGTH(partition_id)) AS partition_id_length,
       SUM(total_rows) AS total_rows,
       COUNTIF(SAFE.PARSE_DATE('%Y%m%d', SUBSTR(partition_id, 1, 8)) > CURRENT_DATE()) AS future_partitions,
       SUM(IF(SAFE.PARSE_DATE('%Y%m%d', SUBSTR(partition_id, 1, 8)) > CURRENT_DATE(), total_rows, 0)) AS future_rows
FROM {base}.PARTITIONS`
WHERE table_name = @table_name
"""
    tables = f"""SELECT table_type,
       REGEXP_EXTRACT(ddl, r'PARTITION BY [^\\n]+') AS partition_by,
       REGEXP_EXTRACT(ddl, r'CLUSTER BY [^\\n]+') AS cluster_by,
       REGEXP_CONTAINS(ddl, r'require_partition_filter\\s*=\\s*true') AS requires_partition_filter
FROM {base}.TABLES`
WHERE table_name = @table_name
"""
    return [("v7_columns", cols, p), ("v7_partitions", parts, p), ("v7_table", tables, p)]


def reduce_v7(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    cols = _rows(res["v7_columns"], ("column_name", "data_type", "is_partitioning_column",
                                     "clustering_ordinal_position"))  # fmt: skip
    parts = (_rows(res["v7_partitions"], ("partitions", "first_partition", "last_partition",
                                          "partition_id_length", "total_rows", "future_partitions",
                                          "future_rows")) or [{}])[0]  # fmt: skip
    table = (_rows(res["v7_table"], ("table_type", "partition_by", "cluster_by", "requires_partition_filter"))
             or [{}])[0]  # fmt: skip
    granularity = {8: "day", 10: "hour", 6: "month", 4: "year"}.get(parts.get("partition_id_length") or 0)
    names = {c["column_name"] for c in cols}
    return {
        "columns": cols,
        "partitions": parts,
        "table": table,
        "partition_granularity": granularity,
        "partition_column": next((c["column_name"] for c in cols if c["is_partitioning_column"] == "YES"), None),
        "clustering": [c["column_name"] for c in sorted(
            (c for c in cols if c["clustering_ordinal_position"]), key=lambda c: c["clustering_ordinal_position"])],
        "has_processing_timestamp": "processing_timestamp" in names,
    }  # fmt: skip


def summary_v7(r: dict[str, Any]) -> str:
    return (f"partitioned by {r['partition_column']} per {r['partition_granularity']}, clustered by "
            f"{','.join(r['clustering']) or 'nothing'}; {r['partitions'].get('future_partitions')} future partitions; "
            f"processing_timestamp {'present' if r['has_processing_timestamp'] else 'MISSING'}")  # fmt: skip


# ---------------------------------------------------------------------------------------------
# Section 8: CRM activity checks 1 to 6
# ---------------------------------------------------------------------------------------------

_INTERESTING = r"(?i)task|event|email|history|callback|call_back|follow|owner|status|due|disposition"


def build_s8_1(ctx: CheckContext) -> list[Query]:
    inv = ctx.section("inventory")
    projects = [checked_project(p, "checks.inventory.projects") for p in inv.get("projects", [])]
    datasets = [str(d) for d in inv.get("datasets", [])]
    pattern = str(inv.get("dataset_pattern", "$^"))
    if not projects:
        raise CheckNotConfigured("needs checks.inventory.projects")
    out = []
    for i, project in enumerate(projects):
        sql = f"""SELECT table_schema, table_name,
       ARRAY_AGG(column_name ORDER BY ordinal_position) AS columns,
       ARRAY_AGG(IF(REGEXP_CONTAINS(column_name, @interesting), column_name, NULL) IGNORE NULLS) AS interesting_columns
FROM `{project}.{_region(ctx.location)}.INFORMATION_SCHEMA.COLUMNS`
WHERE table_schema IN UNNEST(@datasets) OR REGEXP_CONTAINS(LOWER(table_schema), @pattern)
GROUP BY table_schema, table_name
ORDER BY table_schema, table_name
"""
        out.append((f"s8_inventory_{i}", sql, [
            Param("datasets", "STRING", datasets, array=True), Param("pattern", "STRING", pattern),
            Param("interesting", "STRING", _INTERESTING)]))  # fmt: skip
    return out


def reduce_s8_1(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    tables = []
    for name in sorted(res):
        tables += _rows(res[name], ("table_schema", "table_name", "columns", "interesting_columns"))
    return {
        "tables": tables,
        "datasets": sorted({t["table_schema"] for t in tables}),
        "tables_with_interesting_columns": [f"{t['table_schema']}.{t['table_name']}" for t in tables
                                            if t["interesting_columns"]],
    }  # fmt: skip


def summary_s8_1(r: dict[str, Any]) -> str:
    return (
        f"{len(r['tables'])} tables in {len(r['datasets'])} datasets; "
        f"{len(r['tables_with_interesting_columns'])} with task/event/email/history/owner/status columns"
    )


def build_s8_2(ctx: CheckContext) -> list[Query]:
    lookup, c = ctx.lookup()
    cfg = ctx.cfg
    sql = f"""WITH {_working_set_cte(cfg)},
india AS ({_india(cfg)}),
talked AS (
  SELECT DISTINCT CAST(cm.lead_email AS STRING) AS lead_id
  FROM `{cfg.calls}` cm
  JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL 90 DAY)
    AND COALESCE(cm.is_connected, 0) > 0 AND cm.call_duration > 300000
),
lk AS (
  SELECT CAST(k.`{c.lead_key}` AS STRING) AS lead_id, COUNT(DISTINCT k.`{c.record_id}`) AS records
  FROM `{lookup}` k WHERE k.`{c.lead_key}` IS NOT NULL GROUP BY 1
)
SELECT 'working_set' AS population, COUNT(*) AS leads, COUNTIF(lk.lead_id IS NOT NULL) AS matched,
       COUNTIF(lk.records > 1) AS several_records
FROM ws LEFT JOIN lk USING (lead_id)
UNION ALL
SELECT 'talked_over_5_min_90d', COUNT(*), COUNTIF(lk.lead_id IS NOT NULL), COUNTIF(lk.records > 1)
FROM talked LEFT JOIN lk USING (lead_id)
"""
    return [("s8_lookup_match", sql, [ctx.zone, _int("months", 6)])]


def reduce_s8_2(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["s8_lookup_match"], ("population", "leads", "matched", "several_records"))
    for r in rows:
        r["match_rate"] = _share(r["matched"], r["leads"])
    return {"populations": rows, "target": 0.98,
            "note": "the design asks for the leads analysed in the earlier run; those ids are not in BigQuery, so the "
                    "working set and the leads with a connected call over 5 minutes in 90 days stand in"}  # fmt: skip


def summary_s8_2(r: dict[str, Any]) -> str:
    return "; ".join(f"{p['population']}: {_pct(p['match_rate'])} of {p['leads']}" for p in r["populations"])


def _time(spec: Any, what: str) -> TimeColumn:
    return TimeColumn.parse(spec, what)


def build_s8_3(ctx: CheckContext) -> list[Query]:
    cl = ctx.section("change_log")
    table = checked_table(cl.get("table", ""), "checks.change_log.table")
    field_col = checked_column(cl.get("field_column"), "checks.change_log.field_column")
    obj_col = checked_column(cl.get("object_column"), "checks.change_log.object_column")
    t = _time(cl.get("time"), "checks.change_log.time")
    project, dataset, name = _split(table)
    cols = f"""SELECT column_name, data_type
FROM `{project}.{dataset}.INFORMATION_SCHEMA.COLUMNS`
WHERE table_name = @table_name
ORDER BY ordinal_position
"""
    counts = f"""SELECT CAST(a.`{obj_col}` AS STRING) AS object_type, CAST(a.`{field_col}` AS STRING) AS field_name,
       COUNT(*) AS changes, MIN({t.expr("a")}) AS first_at, MAX({t.expr("a")}) AS last_at
FROM `{table}` a
GROUP BY object_type, field_name
ORDER BY changes DESC
LIMIT 60
"""
    return [("s8_change_columns", cols, [Param("table_name", "STRING", name)]),
            ("s8_change_counts", counts, [ctx.zone])]  # fmt: skip


_VALUE_WORDS = ("old", "new", "value", "before", "after", "from", "to_")


def reduce_s8_3(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    cols = _rows(res["s8_change_columns"], ("column_name", "data_type"))
    counts = _rows(res["s8_change_counts"], ("object_type", "field_name", "changes", "first_at", "last_at"))
    value_cols = [c["column_name"] for c in cols
                  if any(w in c["column_name"].lower() for w in _VALUE_WORDS)]  # fmt: skip
    return {"columns": cols, "value_like_columns": value_cols, "stores_values": bool(value_cols),
            "changes_by_field": counts}  # fmt: skip


def summary_s8_3(r: dict[str, Any]) -> str:
    return (f"{len(r['columns'])} columns; old/new value columns: {', '.join(r['value_like_columns']) or 'none'}; "
            f"{len(r['changes_by_field'])} object/field pairs counted")  # fmt: skip


def build_s8_4(ctx: CheckContext) -> list[Query]:
    out = []
    for i, h in enumerate(ctx.section("history")):
        table = checked_table(h.get("table", ""), f"checks.history[{i}].table")
        t = _time(h.get("time"), f"checks.history[{i}].time")
        e = t.expr("a")
        sql = f"""SELECT COUNT(*) AS rows_total, MIN({e}) AS earliest, MAX({e}) AS latest,
       COUNTIF({e} >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)) AS rows_last_7d
FROM `{table}` a
"""
        out.append((f"s8_history_{i}", sql, [ctx.zone]))
    return out


def reduce_s8_4(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    names = [str(h.get("name", f"table_{i}")) for i, h in enumerate(ctx.section("history"))]
    out = []
    for i, name in enumerate(names):
        row = (_rows(res.get(f"s8_history_{i}", []), ("rows_total", "earliest", "latest", "rows_last_7d"))
               or [{}])[0]  # fmt: skip
        out.append({"source": name, **row})
    return {"sources": out}


def summary_s8_4(r: dict[str, Any]) -> str:
    return "; ".join(f"{s['source']}: from {str(s.get('earliest'))[:10]} ({s.get('rows_total')} rows)"
                     for s in r["sources"])  # fmt: skip


def build_s8_5(ctx: CheckContext) -> list[Query]:
    out = []
    for i, h in enumerate(ctx.section("landing")):
        table = checked_table(h.get("table", ""), f"checks.landing[{i}].table")
        ev = _time(h.get("event_time"), f"checks.landing[{i}].event_time").expr("a")
        ld = _time(h.get("landed_time"), f"checks.landing[{i}].landed_time").expr("a")
        sql = f"""SELECT EXTRACT(HOUR FROM {ld} AT TIME ZONE @zone) AS landed_hour_local,
       COUNT(*) AS rows_landed,
       APPROX_QUANTILES(TIMESTAMP_DIFF({ld}, {ev}, MINUTE), 20) AS lag_minutes_in_5pct_steps,
       COUNTIF(TIMESTAMP_DIFF({ld}, {ev}, MINUTE) < 0) AS negative_lag
FROM `{table}` a
WHERE {ld} >= TIMESTAMP_SUB(CURRENT_TIMESTAMP(), INTERVAL 7 DAY)
GROUP BY landed_hour_local
ORDER BY landed_hour_local
"""
        out.append((f"s8_landing_{i}", sql, [ctx.zone]))
    return out


def reduce_s8_5(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    names = [str(h.get("name", f"table_{i}")) for i, h in enumerate(ctx.section("landing"))]
    out = []
    for i, name in enumerate(names):
        rows = _rows(res.get(f"s8_landing_{i}", []), ("landed_hour_local", "rows_landed",
                                                      "lag_minutes_in_5pct_steps", "negative_lag"))  # fmt: skip
        out.append({"source": name, "by_hour": rows})
    return {"sources": out, "note": "transcript lag (processing_timestamp vs call time) is check v1"}


def summary_s8_5(r: dict[str, Any]) -> str:
    parts = []
    for s in r["sources"]:
        meds = sorted(
            h["lag_minutes_in_5pct_steps"][10] for h in s["by_hour"] if h.get("lag_minutes_in_5pct_steps")
        )
        parts.append(f"{s['source']}: median hourly lag {meds[len(meds) // 2] if meds else None} min")
    return "; ".join(parts)


def build_s8_6(ctx: CheckContext) -> list[Query]:
    ok = ctx.section("owner_key")
    cfg = ctx.cfg
    table = checked_table(ok.get("table", ""), "checks.owner_key.table")
    lead_key = checked_column(ok.get("lead_key"), "checks.owner_key.lead_key")
    email = checked_column(ok.get("owner_email"), "checks.owner_key.owner_email")
    name = checked_column(ok.get("owner_name"), "checks.owner_key.owner_name")
    t = _time(ok.get("time"), "checks.owner_key.time").expr("a")
    sql = f"""WITH {_working_set_cte(cfg)},
owners AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         ARRAY_AGG(l.PA_name IGNORE NULLS ORDER BY l.Lead_created_time DESC LIMIT 1)[SAFE_OFFSET(0)] AS owner_name
  FROM `{cfg.leads}` l JOIN ws ON ws.lead_id = CAST(l.lead_email AS STRING) GROUP BY 1
),
crm AS (
  SELECT CAST(a.`{lead_key}` AS STRING) AS lead_id,
         ARRAY_AGG(STRUCT(LOWER(TRIM(a.`{email}`)) AS email, a.`{name}` AS name) ORDER BY {t} DESC LIMIT 1)[SAFE_OFFSET(0)] AS latest
  FROM `{table}` a
  JOIN ws ON ws.lead_id = CAST(a.`{lead_key}` AS STRING)
  GROUP BY 1
),
hr AS (
  SELECT LOWER(TRIM(p.email_id)) AS email, ANY_VALUE(p.name) AS name, ANY_VALUE(p.pa_name) AS pa_name
  FROM `{cfg.people}` p WHERE p.email_id IS NOT NULL GROUP BY 1
)
SELECT COUNT(*) AS working_set_leads,
       COUNTIF(crm.lead_id IS NOT NULL) AS in_crm_table,
       COUNTIF(crm.latest.email IS NOT NULL AND crm.latest.email != '') AS with_owner_email,
       COUNTIF(hr.email IS NOT NULL) AS owner_email_in_hr,
       COUNTIF(hr.email IS NOT NULL AND ({_norm("hr.name")} = {_norm("o.owner_name")}
                                       OR {_norm("hr.pa_name")} = {_norm("o.owner_name")})) AS email_agrees_with_owner_name,
       COUNTIF({_norm("crm.latest.name")} = {_norm("o.owner_name")}) AS crm_name_equals_view_owner,
       COUNT(DISTINCT crm.latest.email) AS distinct_owner_emails
FROM ws
LEFT JOIN owners o USING (lead_id)
LEFT JOIN crm USING (lead_id)
LEFT JOIN hr ON hr.email = crm.latest.email
"""
    return [("s8_owner_key", sql, [ctx.zone, _int("months", 6)])]


def reduce_s8_6(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    keys = ("working_set_leads", "in_crm_table", "with_owner_email", "owner_email_in_hr",
            "email_agrees_with_owner_name", "crm_name_equals_view_owner", "distinct_owner_emails")  # fmt: skip
    row = (_rows(res["s8_owner_key"], keys) or [{}])[0]
    row["share_with_owner_email"] = _share(row.get("with_owner_email"), row.get("working_set_leads"))
    row["share_email_in_hr"] = _share(row.get("owner_email_in_hr"), row.get("with_owner_email"))
    return row


def summary_s8_6(r: dict[str, Any]) -> str:
    return (f"{_pct(r.get('share_with_owner_email'))} of working-set leads carry an owner email in the CRM table; "
            f"{_pct(r.get('share_email_in_hr'))} of those emails are in HR; "
            f"{r.get('email_agrees_with_owner_name')} agree with the view's owner name")  # fmt: skip


# ---------------------------------------------------------------------------------------------
# Status list, owner names, and this worker's own assumptions
# ---------------------------------------------------------------------------------------------


def build_statuses(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    sql = f"""WITH {_working_set_cte(cfg)},
latest AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         ARRAY_AGG(l.lead_status ORDER BY l.Lead_created_time DESC LIMIT 1)[SAFE_OFFSET(0)] AS lead_status,
         LOGICAL_OR(l.sale_date IS NOT NULL) AS enrolled
  FROM `{cfg.leads}` l WHERE l.lead_email IS NOT NULL GROUP BY 1
)
SELECT TRIM(lead_status) AS lead_status, COUNT(*) AS leads,
       COUNTIF(ws.lead_id IS NOT NULL) AS working_set_leads,
       COUNTIF(enrolled) AS enrolled_leads
FROM latest LEFT JOIN ws USING (lead_id)
GROUP BY 1
ORDER BY leads DESC
"""
    return [("lead_status_values", sql, [ctx.zone, _int("months", 6)])]


def reduce_statuses(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["lead_status_values"], ("lead_status", "leads", "working_set_leads", "enrolled_leads"))
    unknown = 0
    for r in rows:
        if ctx.status_map is not None:
            result = ctx.status_map.classify(r["lead_status"], False)
            r["bucket"], r["stage"], r["known"] = result.bucket, result.stage, result.known
            if not result.known:
                unknown += r["working_set_leads"] or 0
    return {"values": rows, "distinct_values": len(rows), "working_set_leads_with_unknown_status": unknown,
            "mapped_with": "private status_map.json" if ctx.status_map is not None else None}  # fmt: skip


def summary_statuses(r: dict[str, Any]) -> str:
    unknown = sum(1 for v in r["values"] if v.get("known") is False)
    return (
        f"{r['distinct_values']} status values; {unknown} not in the status map, covering "
        f"{r['working_set_leads_with_unknown_status']} working-set leads"
    )


def build_owner_match(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    sql = f"""WITH {_working_set_cte(cfg)},
owners AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         {_norm("ARRAY_AGG(l.PA_name IGNORE NULLS ORDER BY l.Lead_created_time DESC LIMIT 1)[SAFE_OFFSET(0)]")} AS owner
  FROM `{cfg.leads}` l JOIN ws ON ws.lead_id = CAST(l.lead_email AS STRING) GROUP BY 1
),
hr_keys AS (
  SELECT {_norm("p.name")} AS k, LOWER(TRIM(p.email_id)) AS email, 'name' AS via
  FROM `{cfg.people}` p WHERE p.name IS NOT NULL
  UNION ALL
  SELECT {_norm("p.pa_name")}, LOWER(TRIM(p.email_id)), 'alias'
  FROM `{cfg.people}` p WHERE p.pa_name IS NOT NULL
),
per_key AS (
  SELECT k, COUNT(DISTINCT email) AS people, LOGICAL_OR(via = 'name') AS via_name
  FROM hr_keys GROUP BY k
),
classed AS (
  SELECT o.owner,
         CASE WHEN o.owner IS NULL OR o.owner = '' THEN 'no_owner'
              WHEN pk.k IS NULL THEN 'none'
              WHEN pk.people > 1 THEN 'ambiguous'
              WHEN pk.via_name THEN 'by_name'
              ELSE 'by_alias' END AS matched
  FROM owners o
  LEFT JOIN per_key pk ON pk.k = o.owner
)
SELECT matched, COUNT(DISTINCT owner) AS owners, COUNT(*) AS leads
FROM classed
GROUP BY matched
ORDER BY matched
"""
    return [("owner_match", sql, [ctx.zone, _int("months", 6)])]


def reduce_owner_match(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["owner_match"], ("matched", "owners", "leads"))
    leads = sum(r["leads"] or 0 for r in rows)
    return {"classes": rows, "working_set_leads": leads,
            "note": "by_name: the view's owner equals one HR name (case and spaces ignored); by_alias: one "
                    "HR pa_name; ambiguous: more than one person; none: no HR row"}  # fmt: skip


def summary_owner_match(r: dict[str, Any]) -> str:
    return ", ".join(f"{c['matched']} {c['owners']} owners / {c['leads']} leads" for c in r["classes"])


def build_values(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    lead_cols = ("l10x_flag", "laid_off", "alumni_stats", "leads_stats", "channel", "Work_Ex_Category")
    casts = ", ".join(f"COALESCE(TRIM(CAST(l.`{c}` AS STRING)), '(null)') AS {c}" for c in lead_cols)
    leads_sql = f"""WITH v AS (SELECT {casts} FROM `{cfg.leads}` l)
SELECT column_name, value, COUNT(*) AS cycle_rows
FROM v UNPIVOT (value FOR column_name IN ({", ".join(lead_cols)}))
GROUP BY column_name, value
ORDER BY column_name, cycle_rows DESC
"""
    hr_sql = f"""SELECT TRIM(p.employment_status) AS employment_status,
       CASE WHEN COALESCE(p.actual_lwd, p.lwd) IS NULL THEN 'none'
            WHEN COALESCE(p.actual_lwd, p.lwd) > CURRENT_TIMESTAMP() THEN 'future'
            ELSE 'past' END AS last_working_day,
       COUNT(*) AS people,
       COUNTIF(p.email_id IS NULL OR NOT REGEXP_CONTAINS(p.email_id, r'^[^@\\s]+@[^@\\s]+$')) AS bad_email,
       COUNTIF(p.pa_name IS NOT NULL) AS with_pa_name,
       COUNTIF(p.reporting_manager IS NOT NULL) AS with_manager
FROM `{cfg.people}` p
GROUP BY 1, 2
ORDER BY people DESC
"""
    return [("value_lists_leads", leads_sql, []), ("value_lists_people", hr_sql, [])]


def reduce_values(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    leads = _rows(res["value_lists_leads"], ("column_name", "value", "cycle_rows"))
    columns: dict[str, list[dict[str, Any]]] = {}
    for r in leads:
        values = columns.setdefault(r["column_name"], [])
        if len(values) < 40:
            values.append({"value": r["value"], "cycle_rows": r["cycle_rows"]})
    people = _rows(res["value_lists_people"], ("employment_status", "last_working_day", "people", "bad_email",
                                               "with_pa_name", "with_manager"))  # fmt: skip
    active = set(ctx.cfg.people_active_values)
    would_be_active = sum(r["people"] or 0 for r in people
                          if (r["employment_status"] or "").strip().lower() in active
                          and r["last_working_day"] != "past")  # fmt: skip
    l10x = set(ctx.cfg.l10x_values)
    l10x_rows = sum(v["cycle_rows"] or 0 for v in columns.get("l10x_flag", [])
                    if (v["value"] or "").strip().lower() in l10x)  # fmt: skip
    return {"lead_columns": columns, "people": people, "people_active_with_current_config": would_be_active,
            "l10x_cycle_rows_with_current_config": l10x_rows}  # fmt: skip


def summary_values(r: dict[str, Any]) -> str:
    total = sum(p["people"] or 0 for p in r["people"])
    return (
        f"{r['people_active_with_current_config']} of {total} HR rows active with the configured values; "
        f"{r['l10x_cycle_rows_with_current_config']} cycle rows flagged l10x"
    )


def build_lead_dates(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    sql = f"""WITH {_working_set_cte(cfg)},
view AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         MAX(l.last_call_attempted_date) AS view_attempt, MAX(l.last_call_connected_date) AS view_connect
  FROM `{cfg.leads}` l JOIN ws ON ws.lead_id = CAST(l.lead_email AS STRING) GROUP BY 1
),
master AS (
  SELECT CAST(cm.lead_email AS STRING) AS lead_id,
         MAX(DATE(cm.activity_date_time)) AS master_attempt,
         MAX(IF(COALESCE(cm.is_connected, 0) > 0, DATE(cm.activity_date_time), NULL)) AS master_connect,
         COUNTIF(cm.activity_date_time > CURRENT_DATETIME(@zone)) AS ahead_rows
  FROM `{cfg.calls}` cm JOIN ws ON ws.lead_id = CAST(cm.lead_email AS STRING)
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH)
  GROUP BY 1
)
SELECT COUNT(*) AS leads,
       COUNTIF(view_attempt = master_attempt) AS attempt_same_day,
       COUNTIF(view_attempt < master_attempt) AS attempt_view_earlier,
       COUNTIF(view_attempt > master_attempt) AS attempt_view_later,
       COUNTIF(view_attempt IS NULL AND master_attempt IS NOT NULL) AS attempt_view_missing,
       COUNTIF(view_attempt IS NOT NULL AND master_attempt IS NULL) AS attempt_master_missing,
       COUNTIF(view_connect = master_connect) AS connect_same_day,
       COUNTIF(view_connect < master_connect) AS connect_view_earlier,
       COUNTIF(view_connect > master_connect) AS connect_view_later,
       SUM(ahead_rows) AS call_rows_dated_ahead_of_now
FROM view LEFT JOIN master USING (lead_id)
"""
    return [("lead_dates", sql, [ctx.zone, _int("months", 6)])]


_LEAD_DATE_KEYS = ("leads", "attempt_same_day", "attempt_view_earlier", "attempt_view_later",
                   "attempt_view_missing", "attempt_master_missing", "connect_same_day", "connect_view_earlier",
                   "connect_view_later", "call_rows_dated_ahead_of_now")  # fmt: skip


def reduce_lead_dates(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    row = (_rows(res["lead_dates"], _LEAD_DATE_KEYS) or [{}])[0]
    row["share_attempt_same_day"] = _share(row.get("attempt_same_day"), row.get("leads"))
    return row


def summary_lead_dates(r: dict[str, Any]) -> str:
    return (
        f"view's last attempt date equals the call master's for {_pct(r.get('share_attempt_same_day'))} of "
        f"{r.get('leads')} working-set leads (earlier {r.get('attempt_view_earlier')}, later "
        f"{r.get('attempt_view_later')}); {r.get('call_rows_dated_ahead_of_now')} call rows dated ahead"
    )


def build_working_set(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    sql = f"""WITH per_lead AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id, COUNT(*) AS cycles,
         COALESCE(MAX(l.Lead_created_time) >= DATETIME(DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH)), FALSE) AS by_created,
         COALESCE(MAX(l.last_call_attempted_date) >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH), FALSE) AS by_attempt,
         COALESCE(MAX(l.sale_date) >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @months MONTH), FALSE) AS by_sale,
         LOGICAL_OR(l.sale_date IS NOT NULL) AS enrolled,
         COUNT(DISTINCT l.sale_date) AS sale_dates
  FROM `{cfg.leads}` l WHERE l.lead_email IS NOT NULL GROUP BY 1
)
SELECT COUNT(*) AS india_leads, SUM(cycles) AS cycle_rows,
       COUNTIF(by_created OR by_attempt OR by_sale) AS working_set,
       COUNTIF(by_created) AS by_created,
       COUNTIF(by_attempt AND NOT by_created) AS only_by_attempt,
       COUNTIF(by_sale AND NOT by_created AND NOT by_attempt) AS only_by_sale,
       SUM(IF(by_created OR by_attempt OR by_sale, cycles, 0)) AS working_set_cycle_rows,
       COUNTIF((by_created OR by_attempt OR by_sale) AND enrolled) AS working_set_enrolled,
       COUNTIF(sale_dates > 1) AS leads_with_several_sale_dates,
       COUNTIF(NOT REGEXP_CONTAINS(lead_id, r'^[A-Za-z0-9_-]{{1,64}}$')) AS ids_the_sync_rejects
FROM per_lead
"""
    return [("working_set", sql, [ctx.zone, _int("months", 6)])]


_WS_KEYS = ("india_leads", "cycle_rows", "working_set", "by_created", "only_by_attempt", "only_by_sale",
            "working_set_cycle_rows", "working_set_enrolled", "leads_with_several_sale_dates",
            "ids_the_sync_rejects")  # fmt: skip


def reduce_working_set(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    row = (_rows(res["working_set"], _WS_KEYS) or [{}])[0]
    row["months"] = 6
    return row


def summary_working_set(r: dict[str, Any]) -> str:
    return (
        f"{r.get('working_set')} working-set leads ({r.get('only_by_attempt')} only by a recent dial) of "
        f"{r.get('india_leads')} India leads; {r.get('ids_the_sync_rejects')} ids the sync would reject"
    )


def build_call_ids(ctx: CheckContext) -> list[Query]:
    cfg = ctx.cfg
    sql = f"""WITH india AS ({_india(cfg)}),
calls AS (
  SELECT DISTINCT CAST(cm.call_id AS STRING) AS call_id
  FROM `{cfg.calls}` cm JOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)
  WHERE cm.activity_date >= DATE_SUB(CURRENT_DATE(@zone), INTERVAL @days DAY)
)
SELECT SUBSTR(call_id, 1, 3) AS prefix, LENGTH(call_id) AS id_length, COUNT(*) AS calls,
       COUNTIF(NOT REGEXP_CONTAINS(call_id, r'^[A-Za-z0-9_-]{{1,64}}$')) AS ids_the_sync_rejects
FROM calls
GROUP BY prefix, id_length
ORDER BY calls DESC
LIMIT 30
"""
    return [("call_ids", sql, [ctx.zone, _int("days", 90)])]


def reduce_call_ids(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    rows = _rows(res["call_ids"], ("prefix", "id_length", "calls", "ids_the_sync_rejects"))
    total = sum(r["calls"] or 0 for r in rows)
    task = sum(r["calls"] or 0 for r in rows if str(r["prefix"] or "").startswith("00T"))
    return {"days": 90, "groups": rows, "calls": total, "share_task_ids": _share(task, total)}


def summary_call_ids(r: dict[str, Any]) -> str:
    return f"{_pct(r['share_task_ids'])} of {r['calls']} India call ids in 90 days start with 00T"


def build_pod_mapping(ctx: CheckContext) -> list[Query]:
    """Teams from pods: the mapping table's spellings and pods, and its join to HR by
    PA name, as counts only. Only the two configured columns of the mapping are read."""
    cfg = ctx.cfg
    if cfg.pod_mapping is None or cfg.pod_mapping_columns is None:
        raise CheckNotConfigured("needs tables.pod_mapping and pod_mapping in sources.json")
    c = cfg.pod_mapping_columns
    sql = f"""WITH raw AS (
  SELECT {_norm(f"CAST(m.`{c.pa_name}` AS STRING)")} AS k,
         NULLIF({_norm(f"CAST(m.`{c.pod}` AS STRING)")}, '') AS pod
  FROM `{cfg.pod_mapping}` m
),
spell AS (
  SELECT k, COUNT(*) AS n, COUNT(DISTINCT pod) AS pods, MIN(pod) AS pod
  FROM raw WHERE k IS NOT NULL AND k <> '' GROUP BY k
),
per_pod AS (SELECT pod, COUNT(*) AS n FROM spell WHERE pods = 1 GROUP BY pod),
hr AS (
  SELECT {_norm("p.pa_name")} AS k,
         NULLIF({_norm("p.pod")}, '') AS hr_pod,
         (COALESCE(LOWER(TRIM(p.employment_status)) IN UNNEST(@active_values), FALSE)
          AND COALESCE(COALESCE(p.actual_lwd, p.lwd) > CURRENT_TIMESTAMP(), TRUE)) AS active
  FROM `{cfg.people}` p
  WHERE p.email_id IS NOT NULL
),
joined AS (
  SELECT hr.active, hr.hr_pod, s.pods, s.pod AS map_pod, s.k IS NOT NULL AS has_row
  FROM hr LEFT JOIN spell s ON s.k = hr.k
)
SELECT
  (SELECT COUNT(*) FROM raw) AS rows_read,
  (SELECT COUNTIF(k IS NULL OR k = '') FROM raw) AS blank_rows,
  (SELECT COUNT(*) FROM spell) AS spellings,
  (SELECT COUNTIF(n > 1) FROM spell) AS duplicate_spellings,
  (SELECT COUNTIF(pods = 0) FROM spell) AS empty_pod,
  (SELECT COUNTIF(pods > 1) FROM spell) AS conflicts,
  (SELECT COUNT(*) FROM per_pod) AS labels,
  ARRAY(SELECT n FROM per_pod ORDER BY n DESC) AS spellings_per_pod,
  (SELECT COUNT(*) FROM joined) AS hr_people,
  (SELECT COUNTIF(has_row) FROM joined) AS hr_matched_by_pa_name,
  (SELECT COUNTIF(active) FROM joined) AS active,
  (SELECT COUNTIF(active AND pods = 1 AND map_pod = hr_pod) FROM joined) AS active_same_pod,
  (SELECT COUNTIF(active AND pods = 1 AND map_pod IS DISTINCT FROM hr_pod) FROM joined) AS active_other_pod,
  (SELECT COUNTIF(active AND NOT has_row) FROM joined) AS active_no_row,
  (SELECT COUNTIF(active AND hr_pod IS NOT NULL AND hr_pod NOT IN (SELECT pod FROM per_pod)) FROM joined)
    AS active_hr_pod_not_a_label
"""
    active = Param("active_values", "STRING", list(cfg.people_active_values), array=True)
    return [("pod_mapping", sql, [active])]


_POD_COUNTS = (
    "rows_read", "blank_rows", "spellings", "duplicate_spellings", "empty_pod", "conflicts", "labels",
    "hr_people", "hr_matched_by_pa_name", "active", "active_same_pod", "active_other_pod", "active_no_row",
    "active_hr_pod_not_a_label",
)  # fmt: skip


def reduce_pod_mapping(ctx: CheckContext, res: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """Counts only; pods are numbered (`pod_1` has the most spellings), never named."""
    row = (res.get("pod_mapping") or [{}])[0]
    out: dict[str, Any] = {k: int(row.get(k) or 0) for k in _POD_COUNTS}
    sizes = sorted((int(n or 0) for n in (row.get("spellings_per_pod") or [])), reverse=True)
    out["spellings_per_pod"] = [{"pod": f"pod_{i + 1}", "spellings": n} for i, n in enumerate(sizes)]
    out["note"] = ("spellings: distinct advisor spellings (case and spaces ignored); empty_pod: no label; "
                   "conflicts: two labels on one spelling; active_*: active HR people by their PA name")  # fmt: skip
    return out


def summary_pod_mapping(r: dict[str, Any]) -> str:
    return (
        f"{r['spellings']} names in {r['labels']} pods; {r['hr_matched_by_pa_name']} of {r['hr_people']} HR "
        f"people found by PA name; active: {r['active_same_pod']} same pod, {r['active_other_pod']} other pod, "
        f"{r['active_no_row']} no row"
    )


CHECKS: tuple[Check, ...] = (
    Check("v1", "V1 transcript lag by hour", build_v1, reduce_v1, summary_v1, ("transcripts",)),
    Check("v2", "V2 coverage of India calls per day and pod", build_v2, reduce_v2, summary_v2, ("transcripts",)),
    Check("v3", "V3 call length with and without a transcript", build_v3, reduce_v3, summary_v3, ("transcripts",)),
    Check("v4", "V4 rewrites, order and mis-dated rows", build_v4, reduce_v4, summary_v4, ("transcripts",)),
    Check("v5", "V5 tie of new transcripts to lead and PA", build_v5, reduce_v5, summary_v5, ("transcripts",)),
    Check("v6", "V6 speaker labels on recent calls", build_v6, reduce_v6, summary_v6, ("transcripts",)),
    Check("v7", "V7 transcript table metadata", build_v7, reduce_v7, summary_v7, ("transcripts",)),
    Check("s8_1", "Section 8 check 1: CRM tables and columns", build_s8_1, reduce_s8_1, summary_s8_1),
    Check("s8_2", "Section 8 check 2: lead to CRM record match", build_s8_2, reduce_s8_2, summary_s8_2),
    Check("s8_3", "Section 8 check 3: does the change log hold values", build_s8_3, reduce_s8_3, summary_s8_3),
    Check("s8_4", "Section 8 check 4: history depth per source", build_s8_4, reduce_s8_4, summary_s8_4),
    Check("s8_5", "Section 8 check 5: landing lag", build_s8_5, reduce_s8_5, summary_s8_5),
    Check("s8_6", "Section 8 check 6: owner key", build_s8_6, reduce_s8_6, summary_s8_6),
    Check("statuses", "Lead-status values with counts", build_statuses, reduce_statuses, summary_statuses),
    Check("owner_match", "Owner names against HR: by name, by alias, none", build_owner_match,
          reduce_owner_match, summary_owner_match),
    Check("values", "Flag values and HR employment statuses", build_values, reduce_values, summary_values),
    Check("lead_dates", "View dates against the call master", build_lead_dates, reduce_lead_dates,
          summary_lead_dates),
    Check("working_set", "Working-set size and id shape", build_working_set, reduce_working_set,
          summary_working_set),
    Check("call_ids", "Call id prefixes", build_call_ids, reduce_call_ids, summary_call_ids),
    Check("pod_mapping", "Pod mapping: names, pods and the join to HR", build_pod_mapping, reduce_pod_mapping,
          summary_pod_mapping, ("pod_mapping",)),
)  # fmt: skip

BY_NAME = {c.name: c for c in CHECKS}
