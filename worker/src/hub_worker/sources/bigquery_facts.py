"""The real facts source on BigQuery (design 4.1): people, leads with every funnel cycle, every
India lead id, calls since a watermark, CRM activity, and the direct lookups.

Source rules applied here, in SQL:
- ids are cast to text (`lead_id` everywhere after this module);
- call times come from the call master's local call time, read in `datetime_zone`; never from the
  transcript table's own call time (mis-dated rows);
- the call master is always joined through the leads view (it covers many more leads);
- one row per call id, the longest; rows dated more than an hour ahead are left for a later run,
  so a mis-dated row cannot push the calls watermark into the future;
- with HUB_FACTS_CALLS_KEEP=talked (the default) only calls that connected, connected for 3
  minutes, or lasted at least HUB_FACTS_CALL_KEEP_MIN_MS are returned (`KEEP_TALKED`, judged on
  the one row chosen per call id); unanswered dials never leave BigQuery. `all` returns every dial;
- with HUB_FACTS_DIALS=on (the default) and `talked`, the two calls queries return every dial
  instead, with the same rule as a `kept` column judged on the same chosen row (`KEPT_COLUMN`):
  the same columns are read, so the same bytes are scanned; the facts sync stores the kept calls
  as before and packs the rest into `lead_dial`. `dials_load_sql` is the one-shot first load;
- only the columns the facts need are read.

The rest (one row per lead, enrolment from the sale date, owner matching, status mapping) is the
facts sync's job, so it holds for any source.

Decisions where the data is not yet verified (each has a data check in `hub_worker.checks`):
- Working set: a lead whose latest cycle started in the last `working_months`, or that was
  dialled or sold in that time. "Still open" is read as "still being worked"; an open lead nobody
  has dialled for that long stays out (its id is still kept, so a new call pulls it in).
- `last_attempt_at` / `last_connected_at`: the view holds dates only; they become the start of that
  day in `datetime_zone` (check `lead_dates` compares them with the call master).
- `first_attempt_at`, `followup_on`, `recontact_on`: not in the sources; left empty.
- `prior_customer`: an earlier sale than the start of the cycle (any cycle of the lead).
- `is_active` (HR): the employment status is one of `values.people_active` and no last working day
  has passed. Anything else is inactive (check `people_status`).
- The lead's CRM record id comes from the optional lookup table, latest record per lead.

The full read of the leads view also yields every India lead id, so one facts run scans the view
once: `india_lead_ids()` right after `leads()` returns the ids of that read.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, date, datetime, timedelta
from typing import Any

from hub_worker.sources.bq_runner import BigQueryRunner, Param, QueryStat, as_date, stats_summary
from hub_worker.sources.facts import (
    ActivityRow,
    CallKeep,
    CallRow,
    LeadRow,
    PersonRow,
    PodMappingUnavailable,
    PodMapRow,
)
from hub_worker.sources.facts_config import ActivityMapping, FactsSourcesConfig
from hub_worker.sources.settings import FactsQuerySettings

ID_CHUNK = 50_000
# the loader's default chunk (`--load-dials --chunk-leads`), the size of the dry run's sample
DIALS_LOAD_SAMPLE_IDS = 20_000
FUTURE_SLACK_HOURS = 1
TALKED = CallKeep()  # the default rule: calls that connected or lasted long enough
# the pod mapping is a small table: its dry run and query may take this long before the read
# counts as failed (the facts run then keeps the last good mapping)
POD_MAPPING_TIMEOUT_S = 120.0


# ---------------------------------------------------------------------------------------------
# SQL (built from checked names; every value is a parameter)
# ---------------------------------------------------------------------------------------------


def _cycles_cte(cfg: FactsSourcesConfig, *, by_ids: bool) -> str:
    where = "CAST(l.lead_email AS STRING) IN UNNEST(@ids)" if by_ids else "l.lead_email IS NOT NULL"
    return f"""cycles AS (
  SELECT CAST(l.lead_email AS STRING) AS lead_id,
         l.Lead_created_time AS created_local,
         l.formatted_date AS entry_date,
         l.lead_status, l.PA_name AS owner_name, l.POD AS pod, l.sale_date, l.course,
         l.total_attempt AS n_attempts, l.total_connect AS n_connected,
         l.last_call_attempted_date AS last_attempt_date,
         l.last_call_connected_date AS last_connected_date,
         l.Work_Ex_Category AS experience_band, l.role_domain, l.city, l.channel,
         LOWER(TRIM(l.l10x_flag)) IN UNNEST(@l10x_values) AS l10x,
         LOWER(TRIM(l.laid_off)) IN ('true', 'yes', '1') AS laid_off
  FROM `{cfg.leads}` l
  WHERE {where}
)"""


def _lookup_join(cfg: FactsSourcesConfig) -> tuple[str, str]:
    if cfg.lookup is None or cfg.lookup_columns is None:
        return "", "CAST(NULL AS STRING)"
    c = cfg.lookup_columns
    join = f"""
LEFT JOIN (
  SELECT CAST(k.`{c.lead_key}` AS STRING) AS lead_id, CAST(k.`{c.record_id}` AS STRING) AS record_id
  FROM `{cfg.lookup}` k
  WHERE k.`{c.lead_key}` IS NOT NULL
  QUALIFY ROW_NUMBER() OVER (PARTITION BY CAST(k.`{c.lead_key}` AS STRING)
                             ORDER BY k.`{c.created_at}` DESC) = 1
) lk ON lk.lead_id = m.lead_id"""
    return join, "lk.record_id"


_LEAD_OUT = (
    ("cycle_created_at", "TIMESTAMP(m.created_local, @zone)"),
    ("entry_date", "m.entry_date"),
    ("lead_status", "m.lead_status"),
    ("owner_name", "m.owner_name"),
    ("pod", "m.pod"),
    ("sale_date", "m.sale_date"),
    ("course", "m.course"),
    ("n_attempts", "m.n_attempts"),
    ("n_connected", "m.n_connected"),
    ("last_attempt_at", "TIMESTAMP(DATETIME(m.last_attempt_date), @zone)"),
    ("last_connected_at", "TIMESTAMP(DATETIME(m.last_connected_date), @zone)"),
    ("experience_band", "m.experience_band"),
    ("role_domain", "m.role_domain"),
    ("city", "m.city"),
    ("channel", "m.channel"),
    ("l10x", "m.l10x"),
    ("laid_off", "m.laid_off"),
    ("prior_customer", "(m.first_sale IS NOT NULL AND m.first_sale < DATE(m.created_local))"),
)


def leads_sql(cfg: FactsSourcesConfig, *, by_ids: bool = False) -> str:
    """Every cycle of the working-set leads, and one id-only row for every other India lead.
    With `by_ids`: every cycle of the given leads, all marked as wanted."""
    if by_ids:
        flag = "TRUE"
    else:
        flag = (
            "(COALESCE(MAX(c.created_local) OVER w >= DATETIME(@since_date), FALSE)"
            " OR COALESCE(MAX(c.last_attempt_date) OVER w >= @since_date, FALSE)"
            " OR COALESCE(MAX(c.sale_date) OVER w >= @since_date, FALSE))"
        )
    join, record = _lookup_join(cfg)
    outs = [f"IF(m.in_working_set, {expr}, NULL) AS {name}" for name, expr in _LEAD_OUT]
    outs.append(f"IF(m.in_working_set, {record}, NULL) AS sf_record_id")
    select = ",\n       ".join(outs)
    return f"""WITH {_cycles_cte(cfg, by_ids=by_ids)},
marked AS (
  SELECT c.*,
         {flag} AS in_working_set,
         MIN(c.sale_date) OVER w AS first_sale,
         ROW_NUMBER() OVER (PARTITION BY c.lead_id ORDER BY c.created_local DESC) AS cycle_rank
  FROM cycles c
  WINDOW w AS (PARTITION BY c.lead_id)
)
SELECT m.lead_id, m.in_working_set,
       {select}
FROM marked m{join}
WHERE m.in_working_set OR m.cycle_rank = 1
"""


def india_ids_sql(cfg: FactsSourcesConfig) -> str:
    return f"""SELECT DISTINCT CAST(l.lead_email AS STRING) AS lead_id
FROM `{cfg.leads}` l
WHERE l.lead_email IS NOT NULL
"""


def people_sql(cfg: FactsSourcesConfig) -> str:
    return f"""SELECT p.email_id AS email, p.name, p.pa_name, p.reporting_manager AS manager_name, p.level,
       p.role_ic_manager_tl_ AS role_hr, p.pod,
       (COALESCE(LOWER(TRIM(p.employment_status)) IN UNNEST(@active_values), FALSE)
        AND COALESCE(COALESCE(p.actual_lwd, p.lwd) > CURRENT_TIMESTAMP(), TRUE)) AS is_active
FROM `{cfg.people}` p
"""


def pod_mapping_sql(cfg: FactsSourcesConfig) -> str:
    """The pod mapping: one row per normalised advisor spelling (trimmed, single
    spaces, lower case, as `sync.facts.alias_key`), with the first spelling as written, how many
    source rows carry it, how many distinct non-empty pod labels it has, and the label. Only the
    two configured columns are referenced, so nothing else of the table is read or billed; rows
    with an empty spelling drop out. Deterministic: MIN and COUNT(DISTINCT) ignore NULLs and
    order. No parameters."""
    if cfg.pod_mapping is None or cfg.pod_mapping_columns is None:
        raise ValueError("the pod mapping is not configured")
    c = cfg.pod_mapping_columns
    spaced = r"TRIM(REGEXP_REPLACE(CAST(m.`{col}` AS STRING), r'\s+', ' '))"
    name = spaced.format(col=c.pa_name)
    pod = spaced.format(col=c.pod)
    return f"""SELECT k AS pa_key,
       MIN(name) AS pa_name,
       COUNT(*) AS source_rows,
       COUNT(DISTINCT pod) AS pods,
       MIN(pod) AS pod
FROM (
  SELECT LOWER({name}) AS k,
         {name} AS name,
         NULLIF({pod}, '') AS pod
  FROM `{cfg.pod_mapping}` m
  WHERE m.`{c.pa_name}` IS NOT NULL
)
WHERE k IS NOT NULL AND k <> ''
GROUP BY k
ORDER BY k
"""


# `started_at` is the call master's call-time column as given. Whether that column is the start of
# the call or its end (or log) time is an open question for the owner: check V1 measures the
# transcript delay against both readings. Nothing here changes until that is decided.
_CALL_COLUMNS = """CAST(cm.call_id AS STRING) AS call_id, CAST(cm.lead_email AS STRING) AS lead_id,
       TIMESTAMP(cm.activity_date_time, @zone) AS started_at, cm.call_duration AS duration_ms,
       COALESCE(cm.is_connected, 0) > 0 AS connected,
       COALESCE(cm.is_connected_3mins, 0) > 0 AS connected_3min,
       cm.PA_name AS pa_name, cm.pa_email"""

_NOT_AHEAD = (
    "cm.activity_date_time <= DATETIME(TIMESTAMP_ADD(CURRENT_TIMESTAMP(),"
    f" INTERVAL {FUTURE_SLACK_HOURS} HOUR), @zone)"
)
# the row kept per call id: the longest, then the latest (sources.facts.call_rank, NULLs last)
CALL_ORDER = "cm.call_duration DESC, cm.activity_date_time DESC"
_ONE_PER_CALL = f"QUALIFY ROW_NUMBER() OVER (PARTITION BY cm.call_id ORDER BY {CALL_ORDER}) = 1"
# HUB_FACTS_CALLS_KEEP=talked (sources.facts.CallKeep): the same three tests as `CallKeep.keeps`,
# on the same columns `_CALL_COLUMNS` maps (a negative or missing duration never passes). It sits
# in QUALIFY, so it judges the one row chosen for the call id, after the choice, and unanswered
# dials never leave BigQuery.
KEEP_TALKED = (
    "(COALESCE(cm.is_connected, 0) > 0 OR COALESCE(cm.is_connected_3mins, 0) > 0"
    " OR COALESCE(cm.call_duration, -1) >= @keep_min_ms)"
)


# HUB_FACTS_DIALS=on: the same rule as a column instead of a filter. QUALIFY keeps one row per
# call id as before, and `kept` is evaluated on that row, so a call id is judged exactly as with the
# rule in QUALIFY. It names only columns `_CALL_COLUMNS` already reads (BigQuery bills the columns
# a query references), so the scan is the same.
KEPT_COLUMN = f"{KEEP_TALKED} AS kept"


def _call_columns(dials: bool) -> str:
    return f"{_CALL_COLUMNS},\n       {KEPT_COLUMN}" if dials else _CALL_COLUMNS


def _one_per_call(keep: CallKeep, dials: bool = False) -> str:
    if keep.keeps_all or dials:
        return _ONE_PER_CALL
    return f"{_ONE_PER_CALL}\n  AND {KEEP_TALKED}"


def dials_apply(keep: CallKeep, dials: bool | None) -> bool:
    """The dials form is used only with `talked`: with `all` every dial is a call row already.
    Unset (None) is off."""
    return bool(dials) and not keep.keeps_all


def keep_params(keep: CallKeep) -> list[Param]:
    """The parameters the calls queries need for `keep` (none for `all`; with the dials on the
    rule is in the `kept` column and needs the same one)."""
    return [] if keep.keeps_all else [Param("keep_min_ms", "INT64", keep.min_ms)]


def _india_cte(cfg: FactsSourcesConfig) -> str:
    return f"""WITH india AS (
  SELECT DISTINCT CAST(l.lead_email AS STRING) AS lead_id FROM `{cfg.leads}` l WHERE l.lead_email IS NOT NULL
)
"""


def calls_sql(
    cfg: FactsSourcesConfig, *, india_ids: bool = False, keep: CallKeep = TALKED, dials: bool = False
) -> str:
    """Calls of India leads made from @since (and before @until when it is set), one row per call
    id, only the calls `keep` keeps (`talked` needs @keep_min_ms; `all` is the query without the
    rule). With `dials` (and `talked`): every dial, with the rule as the `kept` column.

    The call master is restricted to the leads view's ids: by a join on the view, or, with
    `india_ids`, by the array @india of the ids this run's leads read already returned (the same
    restriction without scanning the view a second time)."""
    if india_ids:
        head, join = "", "\nWHERE CAST(cm.lead_email AS STRING) IN UNNEST(@india)\n  AND "
    else:
        head, join = _india_cte(cfg), "\nJOIN india ON india.lead_id = CAST(cm.lead_email AS STRING)\nWHERE "
    dials = dials_apply(keep, dials)
    return f"""{head}SELECT {_call_columns(dials)}
FROM `{cfg.calls}` cm{join}cm.call_id IS NOT NULL
  AND cm.activity_date >= DATE(@since, @zone)
  AND cm.activity_date_time >= DATETIME(@since, @zone)
  AND (@until IS NULL OR cm.activity_date_time < DATETIME(@until, @zone))
  AND {_NOT_AHEAD}
{_one_per_call(keep, dials)}
"""


def lookup_calls_sql(cfg: FactsSourcesConfig, *, keep: CallKeep = TALKED, dials: bool = False) -> str:
    """Every call of the given leads (already known India leads), whenever made, one row per call
    id, only the calls `keep` keeps. With `dials` (and `talked`): every dial, with `kept`."""
    dials = dials_apply(keep, dials)
    return f"""SELECT {_call_columns(dials)}
FROM `{cfg.calls}` cm
WHERE cm.call_id IS NOT NULL
  AND CAST(cm.lead_email AS STRING) IN UNNEST(@ids)
  AND {_NOT_AHEAD}
{_one_per_call(keep, dials)}
"""


def dials_load_sql(cfg: FactsSourcesConfig) -> str:
    """The first load of the dials (`--load-dials`): every dial of the leads @ids made from
    @cutoff, one row per call id, with `kept` (needs @keep_min_ms). The call view is not
    partitioned, so one query scans it once (about the bytes of one calls query)."""
    return f"""SELECT {_call_columns(True)}
FROM `{cfg.calls}` cm
WHERE cm.call_id IS NOT NULL
  AND CAST(cm.lead_email AS STRING) IN UNNEST(@ids)
  AND cm.activity_date >= DATE(@cutoff, @zone)
  AND cm.activity_date_time >= DATETIME(@cutoff, @zone)
  AND {_NOT_AHEAD}
{_ONE_PER_CALL}
"""


def activity_sql(cfg: FactsSourcesConfig, m: ActivityMapping, *, india_ids: bool = False) -> str:
    """One CRM activity source, restricted to India leads (a join on the leads view, or with
    `india_ids` the array @india), rows landed in [@since, @until)."""
    a = "a"
    added = m.row_added_at.expr(a)
    if m.lead_key_via_lookup:
        assert cfg.lookup is not None and cfg.lookup_columns is not None
        c = cfg.lookup_columns
        lead_expr = "map.lead_id"
        lead_from = f"""
JOIN (
  SELECT DISTINCT CAST(k.`{c.record_id}` AS STRING) AS record_id, CAST(k.`{c.lead_key}` AS STRING) AS lead_id
  FROM `{cfg.lookup}` k
) map ON map.record_id = CAST({a}.`{m.lead_key}` AS STRING)"""
    else:
        lead_expr = f"CAST({a}.`{m.lead_key}` AS STRING)"
        lead_from = ""
    if india_ids:
        head, india_where = "", [f"{lead_expr} IN UNNEST(@india)"]
    else:
        head, india_where = _india_cte(cfg), []
        lead_from += f"\nJOIN india ON india.lead_id = {lead_expr}"

    def text(col: str | None) -> str:
        return "CAST(NULL AS STRING)" if col is None else f"CAST({a}.`{col}` AS STRING)"

    cols = [
        f"CONCAT(@id_prefix, CAST({a}.`{m.key}` AS STRING)) AS source_id",
        f"{lead_expr} AS lead_id",
        f"{m.occurred_at.expr(a)} AS occurred_at",
        f"{added} AS row_added_at",
        f"{text(m.actor_email)} AS actor_email",
        f"{text(m.actor_name)} AS actor_name",
        f"{text(m.title)} AS title",
    ]
    cols += [f"{text(col)} AS d_{key}" for key, col in m.detail]
    where = [f"{a}.`{m.key}` IS NOT NULL", f"{added} >= @since", f"(@until IS NULL OR {added} < @until)"]
    where += [f"CAST({a}.`{col}` AS STRING) = @w{i}" for i, (col, _) in enumerate(m.where_equals)]
    where += india_where
    select = ",\n       ".join(cols)
    cond = "\n  AND ".join(where)
    return f"""{head}SELECT {select}
FROM `{m.table}` {a}{lead_from}
WHERE {cond}
"""


# ---------------------------------------------------------------------------------------------
# Row mapping (odd values are made safe here; the sync rejects what is still wrong)
# ---------------------------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return int(number)


def _bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return bool(value)


def _ts(value: Any) -> datetime | None:
    """BigQuery TIMESTAMP values are UTC; a value without an offset is read as UTC."""
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime):
        if isinstance(value, date):
            return datetime(value.year, value.month, value.day, tzinfo=UTC)
        return None
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        return value.replace(tzinfo=UTC)
    return value


def person_from_row(r: dict[str, Any]) -> PersonRow:
    return PersonRow(
        email=_text(r.get("email")) or "",
        name=_text(r.get("name")) or "",
        pa_name=_text(r.get("pa_name")),
        manager_name=_text(r.get("manager_name")),
        level=_text(r.get("level")),
        role_hr=_text(r.get("role_hr")),
        pod=_text(r.get("pod")),
        is_active=_bool(r.get("is_active")),
    )


def lead_from_row(r: dict[str, Any]) -> LeadRow:
    return LeadRow(
        lead_id=_text(r.get("lead_id")) or "",
        cycle_created_at=_ts(r.get("cycle_created_at")),
        sf_record_id=_text(r.get("sf_record_id")),
        owner_name=_text(r.get("owner_name")),
        pod=_text(r.get("pod")),
        lead_status=_text(r.get("lead_status")),
        entry_date=as_date(r.get("entry_date")),
        sale_date=as_date(r.get("sale_date")),
        prior_customer=_bool(r.get("prior_customer")),
        l10x=_bool(r.get("l10x")),
        n_attempts=_int(r.get("n_attempts")),
        n_connected=_int(r.get("n_connected")),
        last_attempt_at=_ts(r.get("last_attempt_at")),
        last_connected_at=_ts(r.get("last_connected_at")),
        role_domain=_text(r.get("role_domain")),
        experience_band=_text(r.get("experience_band")),
        city=_text(r.get("city")),
        channel=_text(r.get("channel")),
        course=_text(r.get("course")),
        laid_off=_bool(r.get("laid_off")),
    )


def call_from_row(r: dict[str, Any]) -> CallRow | None:
    started = _ts(r.get("started_at"))
    call_id, lead_id = _text(r.get("call_id")), _text(r.get("lead_id"))
    if started is None or call_id is None or lead_id is None:
        return None
    duration = _int(r.get("duration_ms"))
    kept = r.get("kept", True)  # no `kept` column (the dials are off): every row is a kept call
    return CallRow(
        call_id=call_id,
        lead_id=lead_id,
        started_at=started,
        duration_ms=duration if duration is None or duration >= 0 else None,
        connected=_bool(r.get("connected")),
        connected_3min=_bool(r.get("connected_3min")),
        pa_name=_text(r.get("pa_name")),
        pa_email=_text(r.get("pa_email")),
        kept=True if kept is None else _bool(kept),
    )


def activity_from_row(m: ActivityMapping, r: dict[str, Any]) -> ActivityRow | None:
    occurred, added = _ts(r.get("occurred_at")), _ts(r.get("row_added_at"))
    source_id, lead_id = _text(r.get("source_id")), _text(r.get("lead_id"))
    if occurred is None or added is None or source_id is None or lead_id is None:
        return None
    detail = {k: r.get(f"d_{k}") for k, _ in m.detail if r.get(f"d_{k}") is not None}
    return ActivityRow(
        source_id=source_id[:128],
        lead_id=lead_id,
        occurred_at=occurred,
        kind=m.kind,
        row_added_at=added,
        actor_email=_text(r.get("actor_email")),
        actor_name=_text(r.get("actor_name")),
        title=_text(r.get("title")),
        detail=detail,
        source=m.source,
    )


def pod_row_from_row(r: dict[str, Any]) -> PodMapRow | None:
    """One row of `pod_mapping_sql`; None for a row without a spelling."""
    key, name = _text(r.get("pa_key")), _text(r.get("pa_name"))
    if key is None:
        return None
    pods = _int(r.get("pods")) or 0
    return PodMapRow(
        pa_key=key,
        pa_name=name or key,
        pod=_text(r.get("pod")) if pods == 1 else None,
        pods=max(pods, 0),
        source_rows=max(_int(r.get("source_rows")) or 0, 0),
    )


def months_back(today: date, months: int) -> date:
    """The same day `months` calendar months earlier (clamped to the month's end)."""
    y, mo = divmod(today.year * 12 + (today.month - 1) - months, 12)
    mo += 1
    for day in (today.day, 30, 29, 28):
        try:
            return date(y, mo, day)
        except ValueError:
            continue
    raise ValueError("unreachable")


# ---------------------------------------------------------------------------------------------
# The source
# ---------------------------------------------------------------------------------------------


class BigQueryFactsSource:
    """`FactsSource` over BigQuery. One instance per process: its runner keeps the byte account."""

    def __init__(
        self,
        config: FactsSourcesConfig,
        runner: BigQueryRunner,
        settings: FactsQuerySettings | None = None,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.runner = runner
        self.settings = settings or FactsQuerySettings()
        self._now = now or (lambda: datetime.now(UTC))
        self._india_from_leads: set[str] | None = None
        # the ids of the latest full leads read: calls and activity are restricted to them
        # instead of scanning the leads view again (None until a leads read in this process)
        self._known_india: frozenset[str] | None = None

    # ------------------------------------------------------------ helpers
    def _zone(self) -> Param:
        return Param("zone", "STRING", self.config.datetime_zone)

    def _india(self) -> list[Param]:
        if self._known_india is None:
            return []
        return [Param("india", "STRING", sorted(self._known_india), array=True)]

    def window_start(self) -> datetime:
        """Start of the working-set window (and of calls(None)), midnight UTC of that day."""
        d = months_back(self._now().astimezone(UTC).date(), self.settings.working_months)
        return datetime(d.year, d.month, d.day, tzinfo=UTC)

    def query_stats(self) -> dict[str, Any]:
        """Bytes and queries since the last call, for `sync_run` (and forgets them), with the
        bytes the runner's allowance (the day's, in the long-running worker) has used so far."""
        return stats_summary(self.runner.take_stats(), self.runner)

    def take_query_stats(self) -> list[QueryStat]:
        return self.runner.take_stats()

    def describe(self) -> dict[str, Any]:
        out = {**self.config.describe(), "calls_keep": self.settings.calls_keep}
        if self.dials:
            out["dials"] = "on"
        return out

    @property
    def call_keep(self) -> CallKeep:
        return self.settings.call_keep

    @property
    def dials(self) -> bool:
        """HUB_FACTS_DIALS=on with `talked`: the calls queries hand over every dial with `kept`."""
        return dials_apply(self.call_keep, self.settings.dials)

    def calls_window(self, since: datetime | None) -> tuple[datetime, datetime | None]:
        return (since if since is not None else self.window_start(), None)

    # ------------------------------------------------------------ FactsSource
    def people(self) -> list[PersonRow]:
        rows = self.runner.query(
            "people", people_sql(self.config),
            [Param("active_values", "STRING", list(self.config.people_active_values), array=True)],
        )  # fmt: skip
        return [person_from_row(r) for r in rows]

    def _lead_params(self) -> list[Param]:
        return [self._zone(), Param("l10x_values", "STRING", list(self.config.l10x_values), array=True)]

    def leads(self) -> list[LeadRow]:
        since = self.window_start().date()
        rows = self.runner.query(
            "leads", leads_sql(self.config), [*self._lead_params(), Param("since_date", "DATE", since)]
        )
        ids: set[str] = set()
        out = []
        for r in rows:
            lead_id = _text(r.get("lead_id"))
            if lead_id is None:
                continue
            ids.add(lead_id)
            if _bool(r.get("in_working_set")):
                out.append(lead_from_row(r))
        self._india_from_leads = ids
        self._known_india = frozenset(ids)
        return out

    def india_lead_ids(self) -> set[str]:
        if self._india_from_leads is not None:
            ids, self._india_from_leads = self._india_from_leads, None
            return ids
        rows = self.runner.query("india_ids", india_ids_sql(self.config), [])
        return {t for r in rows if (t := _text(r.get("lead_id"))) is not None}

    def known_india(self) -> frozenset[str] | None:
        """The ids the calls and activity queries are restricted to (None: not known in this
        process yet; the queries then join the leads view)."""
        return self._known_india

    def prime_india(self, ids: Iterable[str]) -> bool:
        """Restrict the calls and activity queries to `ids` (the India lead ids the database keeps)
        when no leads read in this process has set them yet, so a calls read after a restart does
        not scan the leads view as well. A later leads read replaces them as usual. Returns whether
        the ids were set."""
        if self._known_india is not None:
            return False
        self._known_india = frozenset(i for i in ids if i)
        return True

    def calls_between(
        self,
        since: datetime,
        until: datetime | None,
        *,
        name: str = "calls",
        keep: int = 0,
        timeout_s: float | None = None,
    ) -> list[CallRow]:
        """Calls from `since` to `until`. `keep`: bytes of the day's facts allowance the read must
        leave (the calls refresh's reserve for the fixed runs; 0 for the fixed runs). `timeout_s`:
        how long the dry run and the query may take (None: the client's own limit)."""
        india = self._india()
        call_keep = self.call_keep
        params = [
            self._zone(),
            Param("since", "TIMESTAMP", since),
            Param("until", "TIMESTAMP", until),
            *india,
            *keep_params(call_keep),
        ]
        sql = calls_sql(self.config, india_ids=bool(india), keep=call_keep, dials=self.dials)
        if timeout_s is None:
            rows = self.runner.query(name, sql, params, keep=keep)
        else:
            rows = self.runner.query_counted(name, sql, params, keep=keep, timeout_s=timeout_s)[0]
        return [c for r in rows if (c := call_from_row(r)) is not None]

    def calls(self, since: datetime | None) -> list[CallRow]:
        return self.calls_between(since if since is not None else self.window_start(), None)

    def activity_between(
        self, since: datetime, until: datetime | None, *, mappings: Sequence[ActivityMapping] | None = None
    ) -> list[ActivityRow]:
        out: list[ActivityRow] = []
        india = self._india()
        for m in self.config.activity if mappings is None else mappings:
            params = [
                self._zone(),
                Param("since", "TIMESTAMP", since),
                Param("until", "TIMESTAMP", until),
                Param("id_prefix", "STRING", m.id_prefix),
                *(Param(f"w{i}", "STRING", value) for i, (_, value) in enumerate(m.where_equals)),
                *india,
            ]
            sql = activity_sql(self.config, m, india_ids=bool(india))
            rows = self.runner.query(f"activity_{m.name}", sql, params)
            out.extend(a for r in rows if (a := activity_from_row(m, r)) is not None)
        return out

    def activity_start(self) -> datetime:
        return self._now().astimezone(UTC) - timedelta(days=self.settings.activity_backfill_days)

    def activity(self, since: datetime | None) -> list[ActivityRow]:
        if not self.config.activity:
            return []
        return self.activity_between(since if since is not None else self.activity_start(), None)

    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]:
        wanted = sorted({i for i in lead_ids if i})
        out: list[LeadRow] = []
        for i in range(0, len(wanted), ID_CHUNK):
            rows = self.runner.query(
                "lookup_leads",
                leads_sql(self.config, by_ids=True),
                [*self._lead_params(), Param("ids", "STRING", wanted[i : i + ID_CHUNK], array=True)],
            )
            out.extend(lead_from_row(r) for r in rows if _text(r.get("lead_id")))
        return out

    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]:
        wanted = sorted({i for i in lead_ids if i})
        keep = self.call_keep
        out: list[CallRow] = []
        for i in range(0, len(wanted), ID_CHUNK):
            params = [self._zone(), Param("ids", "STRING", wanted[i : i + ID_CHUNK], array=True)]
            rows = self.runner.query(
                "lookup_calls",
                lookup_calls_sql(self.config, keep=keep, dials=self.dials),
                [*params, *keep_params(keep)],
            )
            out.extend(c for r in rows if (c := call_from_row(r)) is not None)
        return out

    def pod_mapping(self) -> list[PodMapRow] | None:
        """The pod mapping, or None when `tables.pod_mapping` is not set. Any failure
        (the query, a timeout, the per-query cap, the day account, an odd row) is raised as
        `PodMappingUnavailable` with the error's class name only, so the facts run keeps the last
        good mapping and never depends on BigQuery's error classes."""
        if self.config.pod_mapping is None:
            return None
        try:
            rows, _, _ = self.runner.query_counted(
                "pod_mapping", pod_mapping_sql(self.config), [], timeout_s=POD_MAPPING_TIMEOUT_S
            )
            return [p for r in rows if (p := pod_row_from_row(r)) is not None]
        except Exception as exc:
            raise PodMappingUnavailable(type(exc).__name__) from None

    def pod_mapping_labels(self) -> tuple[str | None, tuple[str, ...]]:
        """The managers' pod and the pods with no leader, from sources.json (for the proposals)."""
        c = self.config.pod_mapping_columns
        return (None, ()) if c is None else (c.managers_pod, c.no_leader_pods)

    def dials_load_params(self, lead_ids: Sequence[str], cutoff: datetime) -> list[Param]:
        return [
            self._zone(),
            Param("ids", "STRING", list(lead_ids), array=True),
            Param("cutoff", "TIMESTAMP", cutoff),
            Param("keep_min_ms", "INT64", self.call_keep.min_ms),
        ]

    def dials_load(self, lead_ids: Iterable[str], cutoff: datetime) -> list[CallRow]:
        """The first load of the dials: one query for the given leads (one chunk of the loader)."""
        wanted = sorted({i for i in lead_ids if i})
        rows = self.runner.query(
            "dials_load", dials_load_sql(self.config), self.dials_load_params(wanted, cutoff)
        )
        return [c for r in rows if (c := call_from_row(r)) is not None]

    # ------------------------------------------------------------ dry runs (bytes only)
    def planned_queries(self, sample_ids: int = 200_000) -> list[tuple[str, str, list[Param]]]:
        """Every query one facts run makes, with sample parameters, for `--dry-run` reports."""
        now = self._now().astimezone(UTC)
        start = self.window_start()
        # a sample id list as large as the real one, so the dry run sees a realistic request
        sample = [Param("india", "STRING", [str(10**11 + i) for i in range(sample_ids)], array=True)]
        recent = [Param("since", "TIMESTAMP", now - timedelta(days=2)), Param("until", "TIMESTAMP", None)]
        batch = [Param("since", "TIMESTAMP", start), Param("until", "TIMESTAMP", start + timedelta(days=31))]
        active = Param("active_values", "STRING", list(self.config.people_active_values), array=True)
        since_date = Param("since_date", "DATE", start.date())
        keep = self.call_keep
        kp = keep_params(keep)
        dials = self.dials
        out: list[tuple[str, str, list[Param]]] = [
            ("people", people_sql(self.config), [active]),
            ("leads", leads_sql(self.config), [*self._lead_params(), since_date]),
            ("india_ids", india_ids_sql(self.config), []),
            ("calls", calls_sql(self.config, india_ids=True, keep=keep, dials=dials),
             [self._zone(), *recent, *sample, *kp]),
            ("calls_joined", calls_sql(self.config, keep=keep, dials=dials), [self._zone(), *recent, *kp]),
            ("calls_backfill_batch", calls_sql(self.config, india_ids=True, keep=keep, dials=dials),
             [self._zone(), *batch, *sample, *kp]),
            ("lookup_leads", leads_sql(self.config, by_ids=True),
             [*self._lead_params(), Param("ids", "STRING", ["0"], array=True)]),
            ("lookup_calls", lookup_calls_sql(self.config, keep=keep, dials=dials),
             [self._zone(), Param("ids", "STRING", ["0"], array=True), *kp]),
        ]  # fmt: skip
        if dials:
            # the first load (`--load-dials`): one query per chunk of DIALS_LOAD_SAMPLE_IDS leads
            ids = [str(10**11 + i) for i in range(min(sample_ids, DIALS_LOAD_SAMPLE_IDS))]
            out.append(("dials_load", dials_load_sql(self.config), self.dials_load_params(ids, start)))
        if self.config.pod_mapping is not None:
            out.append(("pod_mapping", pod_mapping_sql(self.config), []))
        for m in self.config.activity:
            out.append(
                (
                    f"activity_{m.name}",
                    activity_sql(self.config, m, india_ids=True),
                    [
                        self._zone(),
                        *recent,
                        Param("id_prefix", "STRING", m.id_prefix),
                        *(Param(f"w{i}", "STRING", v) for i, (_, v) in enumerate(m.where_equals)),
                        *sample,
                    ],
                )
            )
        return out
