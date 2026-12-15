"""Nightly statistics with no model (design 7, the scheduled-work table): `app.persona_stat` and
`app.approach_stat`, recomputed from the current rows through the worker's views.

`persona_stat`, one row per persona for today (IST), the shape the importer writes and the app
reads (`leads`, `enrolled`, `provisional`), plus the method split of design 7.11:
  - leads:       leads whose `lead_persona.persona_code` is the persona;
  - enrolled:    of those, leads whose facts row says enrolled and not a prior customer
                 (`lead.enrolled and not lead.prior_customer`);
  - provisional: leads in the Provisional group (`PROV`) whose suggested persona is this one;
  - by_method:   the three counts per `lead_persona.method` (the earlier whole-lead analysis and
                 the live per-call method keep their own label);
  - new_method / new_method_leads: the live per-call method (`HUB_ITEM_METHOD`) and how many of
                 the persona's leads it placed ("of which since launch, new method: n").
  Removed leads (`removed_at`) and erased leads (`erasure_suppression`) are not counted. Leads the
  nightly retention step removed WITH their analysis still count, from their removal record
  (persona, suggestion, method, enrolled and prior customer frozen at removal), until a restore
  brings their live rows back, so the figures do not move when quiet leads leave. A rerun
  on the same day replaces that day's nightly rows; earlier days are never touched, and a row of
  the same day written by the importer (its `source` is not "nightly") is kept as it is.

`approach_stat`, "what moved leads forward" (design 7.10), for today (IST):
  - unit: a lead and an objection theme, at the first time the lead raised it (earliest call
    start, then exchange id) before the sale (`before_sale` not false and the call on or before
    the sale date). The unit's approach is the approach code of that first exchange; a first
    raise without a code is not a unit. Its persona is the lead's current persona (counted
    personas only);
  - outcome: enrolled within 60 days: a sale date 0 to 60 days after the day of the first raise.
    Only units whose 60 days have passed are counted, so a recent raise is not counted as "did
    not enrol" before its window has closed;
  - compared within persona and objection theme. Every approach in a cell gets a row with leads,
    enrolled, the rate and its 95% Wilson score interval;
  - the gate (`gate_passed`, at most one row per cell, the winner): the approach with the highest
    rate among those with at least 30 leads; at least 10 of its leads enrolled; the 95% interval
    of the difference between its rate and the pooled rate of the rest of the cell excludes zero
    (Newcombe's hybrid score interval, method 10, built from the two Wilson intervals); and the
    split-half check: with the cell's leads split in two by a stable hash of the lead id, the
    winner's rate is above the rest's in both halves. The design's "and the next quarter" needs
    data that does not exist yet on the night; it is left to a person reading the results later.
  Why these intervals: the counts are small (30 leads is the floor), where the normal
  approximation (Wald) gives intervals that leave [0, 1] and cover badly; Wilson's interval stays
  inside [0, 1] and covers close to 95% at these sizes, and Newcombe's difference interval is the
  standard companion for two independent proportions.
  Leads removed with their analysis count through their text-free exchanges (theme, approach,
  outcome, whether a reply was recorded, before the sale, when raised) and the persona and sale date
  frozen at removal, the same way.
  When no exchange carries an approach code (the approach list is not approved yet), nothing is
  written and one log line says so.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from hub_worker.db.connection import transaction
from hub_worker.logs import get_logger

log = get_logger(__name__)

SOURCE = "nightly"
Z95 = 1.959963984540054
OUTCOME_DAYS = 60
MIN_LEADS = 30
MIN_ENROLLED = 10
MAX_EXAMPLES = 3

_TODAY = "select (pg_catalog.now() at time zone 'Asia/Kolkata')::date"

# ------------------------------------------------------------------------------ persona_stat
_PERSONA_COUNTS = """
select lp.persona_code, lp.persona_suggested, coalesce(lp.method, 'unknown'),
       count(*), count(*) filter (where l.enrolled and not l.prior_customer)
  from worker.lead_persona lp
  join worker.lead l on l.lead_id = lp.lead_id
 where l.removed_at is null
   and lp.persona_code is not null
   and not exists (select 1 from worker.erasure_suppression e where e.lead_id = lp.lead_id)
 group by 1, 2, 3
"""
# the leads removed with their analysis, frozen at removal, in the same shape (counted until a
# restore brings their live rows back; worker.retired_persona_counts)
_RETIRED_PERSONA_COUNTS = (
    "select persona_code, persona_suggested, method, leads, enrolled from worker.retired_persona_counts()"
)
_PIDS = "select pid from worker.persona order by pid"
_SAME_DAY = "select pid, coalesce(stats ->> 'source', '') from worker.persona_stat where as_of = %s"
_UPSERT_PERSONA_STAT = """
insert into worker.persona_stat as t (pid, as_of, stats) values (%s, %s, %s)
on conflict (pid, as_of) do update set stats = excluded.stats
 where coalesce(t.stats ->> 'source', '') = 'nightly' and t.stats is distinct from excluded.stats
"""


def persona_stats(
    rows: Iterable[tuple[str, str | None, str, int, int]], pids: Sequence[str], new_method: str
) -> dict[str, dict[str, Any]]:
    """The `stats` object per persona from grouped rows (code, suggested, method, leads,
    enrolled). Pure, for the tests."""
    def zero() -> dict[str, int]:
        return {"leads": 0, "enrolled": 0, "provisional": 0}

    per: dict[str, dict[str, Any]] = {}
    by: dict[str, dict[str, dict[str, int]]] = {pid: defaultdict(zero) for pid in pids}
    for code, suggested, method, n, enrolled in rows:
        if code in by:
            by[code][method]["leads"] += int(n)
            by[code][method]["enrolled"] += int(enrolled)
        elif code == "PROV" and suggested in by:
            by[suggested][method]["provisional"] += int(n)
    for pid in pids:
        methods = {m: dict(v) for m, v in sorted(by[pid].items())}
        per[pid] = {
            "leads": sum(v["leads"] for v in methods.values()),
            "enrolled": sum(v["enrolled"] for v in methods.values()),
            "provisional": sum(v["provisional"] for v in methods.values()),
            "source": SOURCE,
            "by_method": methods,
            "new_method": new_method,
            "new_method_leads": methods.get(new_method, {}).get("leads", 0),
        }
    return per


@dataclass
class PersonaStatReport:
    as_of: date | None = None
    personas: int = 0
    written: int = 0  # rows inserted or changed
    unchanged: int = 0
    kept_import_rows: int = 0  # same-day rows of the importer, left as they are


def write_persona_stats(
    conn: psycopg.Connection, new_method: str, *, as_of: date | None = None
) -> PersonaStatReport:
    """Recompute today's `persona_stat` row of every persona in one transaction."""
    report = PersonaStatReport()
    with transaction(conn), conn.cursor() as cur:
        day = as_of or conn.execute(_TODAY).fetchone()[0]  # type: ignore[index]
        pids = [r[0] for r in conn.execute(_PIDS).fetchall()]
        rows = conn.execute(_PERSONA_COUNTS).fetchall() + conn.execute(_RETIRED_PERSONA_COUNTS).fetchall()
        existing = dict(conn.execute(_SAME_DAY, [day]).fetchall())
        stats = persona_stats(rows, pids, new_method)
        for pid in pids:
            cur.execute(_UPSERT_PERSONA_STAT, [pid, day, Jsonb(stats[pid])])
            if cur.rowcount > 0:
                report.written += 1
            elif existing.get(pid, SOURCE) != SOURCE:
                report.kept_import_rows += 1
            else:
                report.unchanged += 1
    report.as_of = day
    report.personas = len(pids)
    log.info(
        "persona_stat: %d personas for %s, %d written, %d unchanged, %d import rows kept",
        report.personas, day, report.written, report.unchanged, report.kept_import_rows,
    )  # fmt: skip
    return report


# ------------------------------------------------------------------------------ approach_stat
_ANY_CODE = (
    "select exists (select 1 from worker.objection_exchange where approach_code is not null)"
    " or exists (select 1 from worker.retired_units('infinity'::date))"
)
# the first raises of leads removed with their analysis (worker.retired_units), the same columns as
# _UNITS: their text-free exchanges and the persona and sale date frozen at removal
_RETIRED_UNITS = """
select lead_id, persona_code, objection_theme, approach_code, exchange_id, raised_on, sale_date, outcome,
       has_reply
  from worker.retired_units(%s)
"""

# The first raise of each (lead, objection theme) before the sale, with the lead's current
# persona and sale date; only mature units (the 60 days after the raise have passed).
_UNITS = """
with raised as (
  select x.exchange_id, x.lead_id, x.objection_theme, x.approach_code, x.outcome,
         x.advisor_turn is not null or x.advisor_reply_summary is not null as has_reply,
         coalesce(c.started_at, i.call_started_at) as raised_at
    from worker.objection_exchange x
    left join worker.call c on c.call_id = x.call_id
    left join worker.lead_item i on i.item_id = x.exchange_id
   where x.before_sale is distinct from false
),
first_raise as (
  select distinct on (r.lead_id, r.objection_theme) r.*,
         (r.raised_at at time zone 'Asia/Kolkata')::date as raised_on
    from raised r
   where r.raised_at is not null
   order by r.lead_id, r.objection_theme, r.raised_at, r.exchange_id
)
select f.lead_id, lp.persona_code, f.objection_theme, f.approach_code, f.exchange_id, f.raised_on,
       l.sale_date, f.outcome, f.has_reply
  from first_raise f
  join worker.lead l on l.lead_id = f.lead_id
  join worker.lead_persona lp on lp.lead_id = f.lead_id
  join worker.persona p on p.pid = lp.persona_code
 where l.removed_at is null
   and not exists (select 1 from worker.erasure_suppression e where e.lead_id = f.lead_id)
   and f.approach_code is not null
   and (l.sale_date is null or f.raised_on <= l.sale_date)
   and f.raised_on <= %s
"""
_DELETE_DAY = "delete from worker.approach_stat where as_of = %s"
_INSERT_APPROACH = """
insert into worker.approach_stat
       (pid, objection_theme, approach_code, as_of, leads, enrolled, rate, rate_low, rate_high, gate_passed,
        example_exchange_ids)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
"""


def half_of(lead_id: str) -> int:
    """The lead's half for the split-half check: stable across nights and machines."""
    return hashlib.sha256(lead_id.encode("utf-8")).digest()[0] % 2


@dataclass(frozen=True)
class Unit:
    lead_id: str
    pid: str
    theme: str
    approach: str
    exchange_id: str
    enrolled: bool
    half: int
    example_rank: tuple[int, int, int] = (1, 1, 1)  # lower first: has a reply, advanced, enrolled


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval of k successes in n trials."""
    if n <= 0:
        return 0.0, 1.0
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def newcombe(k1: int, n1: int, k2: int, n2: int, z: float = Z95) -> tuple[float, float]:
    """Newcombe's hybrid score interval (method 10) of p1 - p2."""
    p1, p2 = k1 / n1, k2 / n2
    l1, u1 = wilson(k1, n1, z)
    l2, u2 = wilson(k2, n2, z)
    d = p1 - p2
    return d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)


@dataclass(frozen=True)
class ApproachRow:
    pid: str
    theme: str
    approach: str
    leads: int
    enrolled: int
    rate: float
    rate_low: float
    rate_high: float
    gate_passed: bool
    examples: tuple[str, ...]


@dataclass
class CellDecision:
    """Why a cell's winner passed or not (for the tests and the log)."""

    winner: str | None = None
    reasons: list[str] = field(default_factory=list)  # failed conditions; empty when it passed

    @property
    def passed(self) -> bool:
        return self.winner is not None and not self.reasons


def decide(units: Sequence[Unit]) -> CellDecision:
    """The statistics gate of one (persona, objection) cell."""
    by: dict[str, list[Unit]] = defaultdict(list)
    for u in units:
        by[u.approach].append(u)

    def rate(us: Sequence[Unit]) -> float:
        return sum(u.enrolled for u in us) / len(us)

    eligible = [a for a, us in by.items() if len(us) >= MIN_LEADS]
    if not eligible:
        return CellDecision(None, ["no approach has 30 leads"])
    winner = min(eligible, key=lambda a: (-rate(by[a]), -len(by[a]), a))
    mine = by[winner]
    rest = [u for u in units if u.approach != winner]
    out = CellDecision(winner)
    k1 = sum(u.enrolled for u in mine)
    if k1 < MIN_ENROLLED:
        out.reasons.append("fewer than 10 enrolled")
    if not rest:
        out.reasons.append("nothing to compare with")
        return out
    low, _high = newcombe(k1, len(mine), sum(u.enrolled for u in rest), len(rest))
    if not low > 0:
        out.reasons.append("interval includes zero")
    for h in (0, 1):
        a = [u for u in mine if u.half == h]
        b = [u for u in rest if u.half == h]
        if not a or not b or not rate(a) > rate(b):
            out.reasons.append(f"split half {h} does not hold")
            break
    return out


def approach_rows(units: Iterable[Unit]) -> tuple[list[ApproachRow], dict[tuple[str, str], CellDecision]]:
    """Every approach row of every cell, and each cell's gate decision. Pure."""
    cells: dict[tuple[str, str], list[Unit]] = defaultdict(list)
    for u in units:
        cells[(u.pid, u.theme)].append(u)
    rows: list[ApproachRow] = []
    decisions: dict[tuple[str, str], CellDecision] = {}
    for (pid, theme), cell in sorted(cells.items()):
        decision = decide(cell)
        decisions[(pid, theme)] = decision
        by: dict[str, list[Unit]] = defaultdict(list)
        for u in cell:
            by[u.approach].append(u)
        for approach, us in sorted(by.items()):
            n, k = len(us), sum(u.enrolled for u in us)
            low, high = wilson(k, n)
            examples = tuple(u.exchange_id for u in sorted(us, key=lambda u: (u.example_rank, u.exchange_id)))
            rows.append(ApproachRow(
                pid, theme, approach, n, k, round(k / n, 4), round(low, 4), round(high, 4),
                decision.passed and decision.winner == approach, examples[:MAX_EXAMPLES],
            ))  # fmt: skip
    return rows, decisions


@dataclass
class ApproachStatReport:
    as_of: date | None = None
    skipped_no_codes: bool = False
    units: int = 0
    cells: int = 0
    rows: int = 0
    passed: int = 0


def _unit(row: tuple[Any, ...]) -> Unit:
    lead_id, pid, theme, approach, exchange_id, raised_on, sale_date, outcome, has_reply = row
    enrolled = sale_date is not None and 0 <= (sale_date - raised_on).days <= OUTCOME_DAYS
    rank = (0 if has_reply else 1, 0 if outcome == "advanced" else 1, 0 if enrolled else 1)
    return Unit(lead_id, pid, theme, approach, exchange_id, enrolled, half_of(lead_id), rank)


def write_approach_stats(conn: psycopg.Connection, *, as_of: date | None = None) -> ApproachStatReport:
    """Recompute today's `approach_stat` rows in one transaction (replacing today's, never
    touching earlier days). Writes nothing when no exchange has an approach code."""
    report = ApproachStatReport()
    with transaction(conn), conn.cursor() as cur:
        day = as_of or conn.execute(_TODAY).fetchone()[0]  # type: ignore[index]
        report.as_of = day
        if not conn.execute(_ANY_CODE).fetchone()[0]:  # type: ignore[index]
            report.skipped_no_codes = True
            log.info("approach_stat: no exchange carries an approach code yet; nothing written")
            return report
        mature = date.fromordinal(day.toordinal() - OUTCOME_DAYS)
        live = conn.execute(_UNITS, [mature]).fetchall()
        units = [_unit(r) for r in live + conn.execute(_RETIRED_UNITS, [mature]).fetchall()]
        rows, decisions = approach_rows(units)
        cur.execute(_DELETE_DAY, [day])
        for r in rows:
            values = [r.pid, r.theme, r.approach, day, r.leads, r.enrolled, r.rate, r.rate_low, r.rate_high,
                      r.gate_passed, list(r.examples)]  # fmt: skip
            cur.execute(_INSERT_APPROACH, values)
    report.units = len(units)
    report.cells = len(decisions)
    report.rows = len(rows)
    report.passed = sum(1 for d in decisions.values() if d.passed)
    log.info(
        "approach_stat: %d units in %d cells for %s, %d rows, %d cells passed the gate",
        report.units, report.cells, day, report.rows, report.passed,
    )  # fmt: skip
    return report
