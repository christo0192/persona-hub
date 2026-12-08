"""Volume generator for the load test: a database of invented data at a chosen scale.

    python tools/loadtest/loadgen.py --name hub_load [--scale 1] [--seed 1] [--leads 80000] ...
    python tools/loadtest/loadgen.py --name hub_load --drop

Creates database ``--name`` (it must start with ``hub_load``) on the project-local Postgres
(or HUB_TEST_DATABASE_URL) with the Supabase emulation and every migration, exactly as the
database tests do, then fills it with set-based SQL. Everything is invented: people are
"Load Advisor 017" and similar with example.test emails, owner names with no HR row are
"Unmatched Owner 004", lead ids are L0000001 and up, and every quote is a sentence of made-up
words. The same seed, parameters and --today give the same rows.

The defaults are round numbers for a working set of about 80,000 leads and 60 active people.
To mirror a real shape, pass the real ratios on the command line; never write them into this
file. --scale multiplies the leads (and everything per lead); people and the month of access
log stay as given.

The generated database also:
  * sets the sign-in domain to example.test and the clock override to --today 12:00 IST,
    because every date in the data is relative to that day;
  * raises every rate limit to 1,000,000 an hour, so repeated timing runs are not refused
    (the cost of the rate check does not depend on the limit);
  * keeps its parameters in table loadtest.meta for the timing harness (loadbench.py);
  * gives the leads packed dials without a call row (private.lead_dial, migration 20261212001900):
    dials a lead drawn from a piecewise quantile curve through --dials-p50, --dials-p90,
    --dials-p99 and --dials-max (invented round defaults; pass a measured shape on the command
    line), over the last --dial-days days, and marks them loaded, so loadsize.py prints the
    table's real size and loadbench.py times open_lead and lead_activity with them.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import asdict, dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "pgtest"))

import pgtest  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
DOMAIN = "example.test"
DB_PREFIX = "hub_load"
BUCKETS = ("dcd", "fu", "int", "ni", "other")
RARE_WORD = "zorbleflux"

# Invented lead statuses per bucket, with the stage each maps to.
STATUSES: dict[str, list[tuple[str, str]]] = {
    "dcd": [("Discussion held", "followup")],
    "fu": [("Follow-up booked", "followup"), ("Follow-up pending", "followup")],
    "int": [("Keen - enrol soon", "rte"), ("Keen - enrol later", "later"), ("Keen - more questions", "followup")],
    "ni": [("Not now - reason one", "lost"), ("Not now - reason two", "lost"), ("Not now - reason three", "lost"),
           ("Not now - reason four", "lost")],
    "other": [("Fresh", "new"), ("Fresh - no answer", "new"), ("Fresh - call later", "new"),
              ("Parked - stale", "archived"), ("Parked - invalid", "archived"), ("Screening", "followup")],
}
# attempts_day is not stored: the Activity tab computes one entry per day from the dials
EVENT_KINDS = ("call_logged", "task", "email", "status_change", "owner_change")


@dataclass
class Params:
    """Generator parameters. Defaults are invented round numbers, not measured values."""

    leads: int = 80_000
    scale: float = 1.0
    seed: int = 1
    today: date = field(default_factory=lambda: datetime.now(IST).date())
    # people: a three-level tree (heads, managers, advisors) plus people who left
    heads: int = 2
    managers: int = 8
    advisors: int = 50
    exited: int = 150
    leaders: int = 3
    admins: int = 1
    pods: int = 8
    # lead owners: matched to an HR row (advisors still active, or people who left) or not
    matched_owners: int = 90
    owner_active_share: float = 0.6
    owner_skew: float = 1.0
    unmatched_share: float = 0.15
    unmatched_owners: int = 100
    # lead facts
    bucket_shares: str = "dcd=0.04,fu=0.03,int=0.03,ni=0.6,other=0.3"
    enrolled_share: float = 0.03
    prior_customer_share: float = 0.02
    removed_share: float = 0.01
    entry_days: int = 180
    recent_dial_share: float = 0.3
    no_call_share: float = 0.15
    calls_per_lead: float = 3.0
    heavy_share: float = 0.002
    connected_share: float = 0.4
    events_per_lead: float = 4.0
    india_ratio: float = 2.0
    # analysis
    analysed_share: float = 0.25
    persona_share: float = 0.75
    provisional_share: float = 0.15
    items_per_analysed: float = 6.0
    exchanges_per_analysed: float = 2.0
    promises_per_analysed: float = 1.5
    promise_open_share: float = 0.4
    promise_stated_share: float = 0.4
    promise_marked_share: float = 0.1
    history_share: float = 0.1
    rare_share: float = 0.0005
    # reference data and logs
    personas: int = 10
    stat_days: int = 90
    access_log_days: int = 92
    access_log_per_user_day: int = 120
    rate_counter_days: int = 3
    vocabulary: int = 2000
    sentences: int = 5000
    # dials without a call row, per lead: the quantiles of the count and the days they span
    dials_p50: int = 8
    dials_p90: int = 25
    dials_p99: int = 50
    dials_max: int = 200
    dial_days: int = 180

    @property
    def n_leads(self) -> int:
        return max(1, round(self.leads * self.scale))

    def shares(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for part in self.bucket_shares.split(","):
            key, _, value = part.partition("=")
            key = key.strip()
            if key not in BUCKETS:
                raise ValueError(f"unknown bucket in --bucket-shares: {key!r}")
            out[key] = float(value)
        total = sum(out.values())
        if total <= 0 or any(v < 0 for v in out.values()):
            raise ValueError("--bucket-shares must be non-negative with a positive total")
        return {b: out.get(b, 0.0) / total for b in BUCKETS}

    def check(self) -> None:
        for name in ("leads", "advisors", "managers", "heads", "pods", "personas", "vocabulary", "sentences"):
            if getattr(self, name) < 1:
                raise ValueError(f"--{name.replace('_', '-')} must be at least 1")
        for name in ("exited", "leaders", "admins", "unmatched_owners", "stat_days", "access_log_days",
                     "access_log_per_user_day", "rate_counter_days", "entry_days"):
            if getattr(self, name) < 0:
                raise ValueError(f"--{name.replace('_', '-')} must not be negative")
        if not 0 < self.scale <= 10:
            raise ValueError("--scale must be above 0 and at most 10")
        if self.n_leads > 2_000_000:
            raise ValueError("more than 2,000,000 leads is not supported")
        for name in ("owner_active_share", "unmatched_share", "enrolled_share", "prior_customer_share",
                     "removed_share", "recent_dial_share", "no_call_share", "heavy_share", "connected_share",
                     "analysed_share", "persona_share", "provisional_share", "promise_open_share",
                     "promise_stated_share", "promise_marked_share", "history_share", "rare_share"):
            if not 0 <= getattr(self, name) <= 1:
                raise ValueError(f"--{name.replace('_', '-')} must be between 0 and 1")
        if self.persona_share + self.provisional_share > 1:
            raise ValueError("--persona-share plus --provisional-share must be at most 1")
        if self.matched_owners < 1:
            raise ValueError("--matched-owners must be at least 1")
        if not 0 <= self.dials_p50 <= self.dials_p90 <= self.dials_p99 <= self.dials_max <= 1000:
            raise ValueError("--dials-p50 <= --dials-p90 <= --dials-p99 <= --dials-max <= 1000")
        if not 1 <= self.dial_days <= 730:
            raise ValueError("--dial-days must be 1 to 730")
        if self.calls_per_lead < 0 or self.events_per_lead < 0 or self.india_ratio < 1:
            raise ValueError("calls and events per lead must not be negative; --india-ratio at least 1")
        self.shares()

    def to_json(self) -> dict:
        out = asdict(self)
        out["today"] = self.today.isoformat()
        out["n_leads"] = self.n_leads
        return out


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested without a database)
# ---------------------------------------------------------------------------

def zipf_thresholds(n: int, skew: float) -> list[float]:
    """Cumulative bounds for width_bucket: rank k (1-based) has weight 1 / k**skew."""
    weights = [1.0 / (k ** skew) for k in range(1, n + 1)]
    return cumulative(weights)


def cumulative(weights: list[float]) -> list[float]:
    """n-1 inner bounds of the cumulative shares; [2.0] (never reached) for a single class."""
    total = sum(weights)
    out: list[float] = []
    acc = 0.0
    for w in weights[:-1]:
        acc += w / total
        out.append(acc)
    return out or [2.0]


def owner_split(p: Params) -> tuple[int, int]:
    """How many lead owners are active advisors and how many are people who left."""
    active = min(p.advisors, round(p.matched_owners * p.owner_active_share))
    exited = min(p.exited, p.matched_owners - active)
    if active + exited == 0:
        active = 1
    return active, exited


def vocabulary(n: int) -> list[str]:
    """n invented words built from fixed syllables, in a fixed order (rank 1 is the most used)."""
    onsets = ["b", "d", "f", "g", "k", "l", "m", "n", "p", "r", "s", "t", "v", "z"]
    vowels = ["a", "e", "i", "o", "u"]
    syllables = [o + v for o in onsets for v in vowels]
    words: list[str] = []
    size = 2
    while len(words) < n:
        for i in range(len(syllables) ** size):
            parts = []
            x = i
            for _ in range(size):
                parts.append(syllables[x % len(syllables)])
                x //= len(syllables)
            word = "".join(parts) + "x"  # the trailing x keeps every word clearly made up
            words.append(word)
            if len(words) == n:
                break
        size += 1
    return words


def status_rows() -> list[tuple[str, int, str, str]]:
    return [(bucket, i, status, stage)
            for bucket, rows in STATUSES.items()
            for i, (status, stage) in enumerate(rows, start=1)]


def names(p: Params) -> dict[str, list[str]]:
    """Every person name and email the generator writes (for checks)."""
    def two(n: int) -> str:
        return f"{n:02d}"

    def three(n: int) -> str:
        return f"{n:03d}"

    return {
        "heads": [f"Load Head {two(n)}" for n in range(1, p.heads + 1)],
        "managers": [f"Load Manager {two(n)}" for n in range(1, p.managers + 1)],
        "advisors": [f"Load Advisor {three(n)}" for n in range(1, p.advisors + 1)],
        "exited": [f"Load Former {three(n)}" for n in range(1, p.exited + 1)],
        "unmatched": [f"Unmatched Owner {three(n)}" for n in range(1, p.unmatched_owners + 1)],
    }


# ---------------------------------------------------------------------------
# The fill, as set-based SQL
# ---------------------------------------------------------------------------

def _values(p: Params) -> dict:
    shares = p.shares()
    active, exited = owner_split(p)
    no_call = p.no_call_share
    mean_nonzero = p.calls_per_lead / (1 - no_call) if no_call < 1 else 1.0
    p_geo = min(0.999, 1.0 / max(mean_nonzero, 1.0))
    anchor = datetime.combine(p.today, datetime.min.time(), IST) + timedelta(hours=12)
    return {
        "seed": p.seed,
        "leads": p.n_leads,
        "today": p.today,
        "anchor": anchor,
        "heads": p.heads,
        "managers": p.managers,
        "advisors": p.advisors,
        "exited": p.exited,
        "leaders": p.leaders,
        "admins": p.admins,
        "pods": p.pods,
        "n_active_owners": active,
        "n_exited_owners": exited,
        "owner_thr": zipf_thresholds(active + exited, p.owner_skew),
        "unowner_thr": zipf_thresholds(max(1, p.unmatched_owners), p.owner_skew),
        "unmatched": p.unmatched_share if p.unmatched_owners > 0 else 0.0,
        "buckets": list(BUCKETS),
        "bucket_thr": cumulative([shares[b] for b in BUCKETS]),
        "enrolled": p.enrolled_share,
        "prior": p.prior_customer_share,
        "removed": p.removed_share,
        "entry_days": p.entry_days,
        "recent": p.recent_dial_share,
        "no_call": no_call,
        "p_geo": p_geo,
        "heavy": p.heavy_share,
        "connected": p.connected_share,
        "events": p.events_per_lead,
        "india_extra": round((p.india_ratio - 1) * p.n_leads),
        "persona_share": p.persona_share,
        "provisional_share": p.provisional_share,
        "persona_thr": zipf_thresholds(p.personas, 0.8),
        "personas": p.personas,
        "items": p.items_per_analysed,
        "exchanges": p.exchanges_per_analysed,
        "promises": p.promises_per_analysed,
        "promise_open": p.promise_open_share,
        "promise_stated": p.promise_stated_share,
        "promise_marked": p.promise_marked_share,
        "history": p.history_share,
        "rare": p.rare_share,
        "rare_word": RARE_WORD,
        "stat_days": p.stat_days,
        "log_days": p.access_log_days,
        "log_per_day": p.access_log_per_user_day,
        "rate_days": p.rate_counter_days,
        "vocab_thr": zipf_thresholds(p.vocabulary, 1.0),
        "sentences": p.sentences,
        "domain": DOMAIN,
        "d50": p.dials_p50,
        "d90": p.dials_p90,
        "d99": p.dials_p99,
        "dmax": p.dials_max,
        "dial_days": p.dial_days,
    }


def _steps(p: Params) -> list[tuple[str, str]]:
    """(label, statement) in order. Statements use %(name)s parameters from _values only."""
    s_count = int(p.sentences)
    seed = int(p.seed)
    st_fn = (
        "create function loadtest.st(k bigint) returns text language sql stable parallel safe "
        f"return (select s.body from loadtest.sentence s "
        f"where s.idx = 1 + floor(loadtest.r(k, {seed} * 1000 + 13) * {s_count})::int)"
    )
    return [
        ("helpers", """
create schema loadtest;
create function loadtest.r(k bigint, salt bigint) returns double precision
language sql immutable parallel safe
return ((hashint8extended(k, salt) >> 11) & 9007199254740991)::double precision / 9007199254740992.0;
create function loadtest.pick(k bigint, salt bigint, n integer) returns integer
language sql immutable parallel safe
return 1 + least(n - 1, floor(loadtest.r(k, salt) * n)::integer);
create function loadtest.lp(n bigint, w integer) returns text
language sql immutable parallel safe
return lpad(n::text, w, '0');
create table loadtest.meta (key text primary key, value jsonb not null);
create table loadtest.vocab (idx integer primary key, word text not null);
create table loadtest.sentence (idx integer primary key, body text not null);
create table loadtest.status (bucket text, i integer, status text, stage text, primary key (bucket, i));
"""),
        ("sentences", """
insert into loadtest.sentence (idx, body)
select s.i, string_agg(v.word, ' ' order by t.t) || '.'
from generate_series(1, %(sentences)s) as s (i)
cross join lateral generate_series(1, 8 + floor(loadtest.r(s.i, %(seed)s * 1000 + 11) * 12)::int) as t (t)
join loadtest.vocab v
  on v.idx = width_bucket(loadtest.r(s.i::bigint * 100 + t.t, %(seed)s * 1000 + 12), %(vocab_thr)s::float8[]) + 1
group by s.i
"""),
        ("sentence lookup", st_fn),
        ("people", """
update private.app_flag set value = to_jsonb(%(domain)s::text), updated_at = now()
 where name = 'allowed_email_domain';
insert into private.app_flag (name, value)
values ('clock_override', to_jsonb(to_char(%(anchor)s::timestamptz at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')))
on conflict (name) do update set value = excluded.value, updated_at = now();
update private.rate_limit set per_hour = 1000000;

insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
select 'load.head' || loadtest.lp(h, 2) || '@' || %(domain)s, 'Load Head ' || loadtest.lp(h, 2),
       'Load Head ' || loadtest.lp(h, 2), null, 'L5', 'Manager', null, true
from generate_series(1, %(heads)s) as g (h);

insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
select 'load.manager' || loadtest.lp(m, 2) || '@' || %(domain)s, 'Load Manager ' || loadtest.lp(m, 2),
       'Load Manager ' || loadtest.lp(m, 2),
       'load.head' || loadtest.lp(mod(m - 1, %(heads)s) + 1, 2) || '@' || %(domain)s,
       'L4', 'Manager', 'Pod ' || loadtest.lp(mod(m - 1, %(pods)s) + 1, 2), true
from generate_series(1, %(managers)s) as g (m);

insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
select 'load.advisor' || loadtest.lp(a, 3) || '@' || %(domain)s, 'Load Advisor ' || loadtest.lp(a, 3),
       'Load Advisor ' || loadtest.lp(a, 3),
       'load.manager' || loadtest.lp(mod(a - 1, %(managers)s) + 1, 2) || '@' || %(domain)s,
       'L2', 'IC', 'Pod ' || loadtest.lp(mod(mod(a - 1, %(managers)s), %(pods)s) + 1, 2), true
from generate_series(1, %(advisors)s) as g (a);

insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
select 'load.former' || loadtest.lp(e, 3) || '@' || %(domain)s, 'Load Former ' || loadtest.lp(e, 3),
       'Load Former ' || loadtest.lp(e, 3),
       'load.manager' || loadtest.lp(mod(e - 1, %(managers)s) + 1, 2) || '@' || %(domain)s,
       'L2', 'IC', 'Pod ' || loadtest.lp(mod(mod(e - 1, %(managers)s), %(pods)s) + 1, 2), false
from generate_series(1, %(exited)s) as g (e);

insert into private.owner_alias (alias, person_id, source)
select p.name, p.person_id, 'hr_name' from private.person p;

insert into private.leadership_allowlist (email, added_by, note)
select 'load.leader' || loadtest.lp(n, 2) || '@' || %(domain)s, 'loadtest', 'Load test account'
from generate_series(1, %(leaders)s) as g (n);
insert into private.admin_email (email, note)
select 'load.admin' || loadtest.lp(n, 2) || '@' || %(domain)s, 'Load test account'
from generate_series(1, %(admins)s) as g (n);

update private.person set hr_synced_at = %(anchor)s::timestamptz - interval '1 hour';
update private.owner_alias set updated_at = %(anchor)s::timestamptz - interval '1 hour';
update private.leadership_allowlist set added_at = %(anchor)s::timestamptz - interval '30 days';
update private.admin_email set added_at = %(anchor)s::timestamptz - interval '30 days';

insert into private.app_user (user_id, email, person_id, app_role, pod, resolved_from, resolved_at, is_active,
                              created_at)
select md5('persona-hub-loadtest/' || x.email)::uuid, x.email, x.person_id, x.app_role, x.pod, x.src,
       %(anchor)s::timestamptz - interval '1 day', true, %(anchor)s::timestamptz - interval '30 days'
from (
  select p.email, p.person_id, case when p.level in ('L4', 'L5') then 'manager' else 'pa' end as app_role,
         p.pod, 'hr' as src
  from private.person p where p.is_active
  union all
  select a.email, null, 'leadership', null, 'leadership_allowlist' from private.leadership_allowlist a
  union all
  select a.email, null, 'admin', null, 'admin_list' from private.admin_email a
) as x;
"""),
        ("owners", """
create unlogged table loadtest.owner as
with active as (
  select p.person_id, row_number() over (order by loadtest.r(p.person_id, %(seed)s * 1000 + 21), p.person_id) as o
  from private.person p where p.is_active and p.level = 'L2'
), gone as (
  select p.person_id, row_number() over (order by loadtest.r(p.person_id, %(seed)s * 1000 + 21), p.person_id) as o
  from private.person p where not p.is_active
), chosen as (
  select person_id from active where o <= %(n_active_owners)s
  union all
  select person_id from gone where o <= %(n_exited_owners)s
)
select row_number() over (order by loadtest.r(c.person_id, %(seed)s * 1000 + 22), c.person_id)::int as rank,
       p.person_id, p.name, m.person_id as manager_person_id, p.pod
from chosen c
join private.person p on p.person_id = c.person_id
left join private.person m on m.email = p.manager_email;
create unique index on loadtest.owner (rank);

create unlogged table loadtest.unowner as
select n::int as rank, 'Unmatched Owner ' || loadtest.lp(n, 3) as name
from generate_series(1, %(n_unowners)s) as g (n);
create unique index on loadtest.unowner (rank);
"""),
        ("lead draws", """
create unlogged table loadtest.glead as
with d as (
  select g.n::bigint as n,
         loadtest.r(g.n, %(seed)s * 1000 + 1) as u_match,
         loadtest.r(g.n, %(seed)s * 1000 + 2) as u_owner,
         loadtest.r(g.n, %(seed)s * 1000 + 3) as u_bucket,
         loadtest.r(g.n, %(seed)s * 1000 + 4) as u_status,
         loadtest.r(g.n, %(seed)s * 1000 + 5) as u_enrol,
         loadtest.r(g.n, %(seed)s * 1000 + 6) as u_entry,
         loadtest.r(g.n, %(seed)s * 1000 + 7) as u_calls0,
         loadtest.r(g.n, %(seed)s * 1000 + 8) as u_calls,
         loadtest.r(g.n, %(seed)s * 1000 + 9) as u_heavy,
         loadtest.r(g.n, %(seed)s * 1000 + 10) as u_span,
         loadtest.r(g.n, %(seed)s * 1000 + 14) as u_recent,
         loadtest.r(g.n, %(seed)s * 1000 + 15) as u_first,
         loadtest.r(g.n, %(seed)s * 1000 + 16) as u_prior,
         loadtest.r(g.n, %(seed)s * 1000 + 17) as u_removed,
         loadtest.r(g.n, %(seed)s * 1000 + 18) as u_follow,
         loadtest.r(g.n, %(seed)s * 1000 + 19) as u_sale
  from generate_series(1, %(leads)s) as g (n)
), e as (
  select d.*,
         case when d.u_match < %(unmatched)s then null
              else width_bucket(d.u_owner, %(owner_thr)s::float8[]) + 1 end as owner_rank,
         case when d.u_match < %(unmatched)s
              then width_bucket(d.u_owner, %(unowner_thr)s::float8[]) + 1 end as unowner_rank,
         (%(buckets)s::text[])[width_bucket(d.u_bucket, %(bucket_thr)s::float8[]) + 1] as bucket,
         %(today)s::date - floor(d.u_entry * %(entry_days)s)::int as entry_date,
         d.u_heavy < %(heavy)s as heavy,
         case when d.u_heavy < %(heavy)s then 50 + floor(d.u_calls * 100)::int
              when d.u_calls0 < %(no_call)s then 0
              else least(40, 1 + floor(ln(1 - d.u_calls) / ln(1 - %(p_geo)s::float8))::int) end as n_attempts
  from d
)
select e.n, 'L' || loadtest.lp(e.n, 7) as lead_id, e.owner_rank, e.unowner_rank, e.bucket,
       e.u_status, e.u_enrol < %(enrolled)s as enrolled, e.u_prior < %(prior)s as prior_customer,
       e.u_removed < %(removed)s as removed, e.entry_date, e.heavy, e.n_attempts, e.u_calls, e.u_follow, e.u_sale,
       e.first_at,
       case when e.n_attempts <= 1 then e.first_at
            when e.u_recent < %(recent)s
              then greatest(e.first_at, %(anchor)s::timestamptz - (floor(e.u_span * 14) || ' days')::interval
                                        - (floor(e.u_first * 8) || ' hours')::interval)
            else e.first_at + (%(anchor)s::timestamptz - e.first_at) * e.u_span end as last_at
from (
  select e.*,
         least(%(anchor)s::timestamptz - interval '1 hour',
               (e.entry_date::timestamp + interval '10 hours' + (floor(e.u_first * 72) || ' hours')::interval)
                 at time zone 'Asia/Kolkata') as first_at
  from e
) as e;
create unique index on loadtest.glead (n);
"""),
        ("call draws", """
create unlogged table loadtest.gcall as
select l.n, l.lead_id, k.k,
       l.first_at + (l.last_at - l.first_at) * ((k.k - 1)::float8 / greatest(l.n_attempts - 1, 1)) as started_at,
       loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 31) < %(connected)s as connected,
       loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 32) as u_dur
from loadtest.glead l
cross join lateral generate_series(1, l.n_attempts) as k (k);
-- later steps look up one lead's draws (correlated subqueries on n); without this index each
-- lookup reads the whole table, which is quadratic in the leads and does not finish at full volume
create unique index on loadtest.gcall (n, k);
analyze loadtest.gcall;
create unlogged table loadtest.gagg as
select c.n, count(*) filter (where c.connected) as nc, max(c.started_at) filter (where c.connected) as lc,
       min(c.k) filter (where c.connected and c.u_dur > 0.12) as first_long
from loadtest.gcall c group by c.n;
create unique index on loadtest.gagg (n);
"""),
        ("leads", """
insert into private.lead (
  lead_id, sf_record_id, owner_name_raw, owner_person_id, manager_person_id, pod, lead_status, status_bucket,
  stage, entry_date, sale_date, enrolled, prior_customer, n_attempts, n_connected, first_attempt_at,
  last_attempt_at, last_connected_at, followup_on, recontact_on, role_domain, experience_band, city, channel,
  course, laid_off, missing_since, missing_runs, removed_at, row_hash, synced_at)
select l.lead_id, '00Q' || loadtest.lp(l.n, 15), coalesce(o.name, uo.name), o.person_id, o.manager_person_id,
       o.pod, s.status, l.bucket,
       case when l.enrolled then 'enrolled' else s.stage end,
       l.entry_date,
       case when l.enrolled then least(%(today)s::date, l.entry_date + 5 + floor(l.u_sale * 55)::int) end,
       l.enrolled, l.prior_customer, l.n_attempts, coalesce(a.nc, 0),
       case when l.n_attempts > 0 then l.first_at end, case when l.n_attempts > 0 then l.last_at end, a.lc,
       case when l.bucket in ('dcd', 'fu', 'int') and l.u_follow < 0.4
            then %(today)s::date - 5 + floor(l.u_follow * 30)::int end,
       case when s.stage = 'later' then %(today)s::date + 1 + floor(l.u_follow * 40)::int end,
       'Domain ' || loadtest.lp(loadtest.pick(l.n, %(seed)s * 1000 + 50, 12), 2),
       (array['0-2 years', '3-5 years', '6-9 years', '10+ years'])[loadtest.pick(l.n, %(seed)s * 1000 + 51, 4)],
       'City ' || loadtest.lp(loadtest.pick(l.n, %(seed)s * 1000 + 52, 40), 2),
       'Channel ' || chr(64 + loadtest.pick(l.n, %(seed)s * 1000 + 53, 8)),
       'Course ' || loadtest.pick(l.n, %(seed)s * 1000 + 54, 5),
       loadtest.r(l.n, %(seed)s * 1000 + 55) < 0.1,
       case when l.removed then %(anchor)s::timestamptz - interval '12 days' end,
       case when l.removed then 3 else 0 end,
       case when l.removed then %(anchor)s::timestamptz - interval '10 days' end,
       md5(l.lead_id), %(anchor)s::timestamptz - interval '20 minutes'
from loadtest.glead l
left join loadtest.owner o on o.rank = l.owner_rank
left join loadtest.unowner uo on uo.rank = l.unowner_rank
left join loadtest.gagg a on a.n = l.n
join loadtest.status s
  on s.bucket = l.bucket
 and s.i = 1 + floor(l.u_status * (select count(*) from loadtest.status x where x.bucket = l.bucket))::int
"""),
        ("analysed leads", """
create unlogged table loadtest.ganal as
select l.n, l.lead_id, a.nc, a.lc, a.first_long,
       case when u.p < %(persona_share)s
              then 'P' || loadtest.lp(
                     width_bucket(loadtest.r(l.n, %(seed)s * 1000 + 42), %(persona_thr)s::float8[]) + 1, 2)
            when u.p < %(persona_share)s + %(provisional_share)s then 'PROV'
            else (array['NCP', 'LOG', 'NMP', 'INSUF'])[loadtest.pick(l.n, %(seed)s * 1000 + 43, 4)]
       end as persona_code,
       'P' || loadtest.lp(loadtest.pick(l.n, %(seed)s * 1000 + 44, %(personas)s), 2) as suggested
from loadtest.glead l
join loadtest.gagg a on a.n = l.n and a.nc > 0
cross join lateral (select loadtest.r(l.n, %(seed)s * 1000 + 41) as p) as u
where loadtest.r(l.n, %(seed)s * 1000 + 40) < %(analysed_thr)s;
create unique index on loadtest.ganal (n);
"""),
        ("calls", """
insert into private.call (call_id, lead_id, pa_person_id, started_at, duration_ms, connected, connected_3min,
                          transcript_id, transcript_source, analysis_state, state_changed_at, call_no)
select 'C' || loadtest.lp(c.n, 7) || '-' || c.k, c.lead_id, o.person_id, c.started_at,
       case when c.connected then (60 + floor(c.u_dur * 2340))::bigint * 1000
            else (5 + floor(c.u_dur * 55))::bigint * 1000 end,
       c.connected, c.connected and c.u_dur > 0.05,
       case when r.ready then 'T-C' || loadtest.lp(c.n, 7) || '-' || c.k end,
       case when r.ready then 'bq_transcript' end,
       case when r.ready then 'ready' when c.connected then 'no_transcript' else 'logged' end,
       c.started_at + interval '25 minutes', c.k
from loadtest.gcall c
join loadtest.glead l on l.n = c.n
left join loadtest.owner o on o.rank = l.owner_rank
cross join lateral (
  select c.connected and c.u_dur > 0.12 and exists (select 1 from loadtest.ganal g where g.n = c.n) as ready
) as r
"""),
        ("persona and insight", """
insert into private.lead_persona (lead_id, persona_code, persona_suggested, placement, qualified_at, method,
                                  rules_version, changed_at)
select g.lead_id, g.persona_code,
       case when g.persona_code = 'PROV' then g.suggested end,
       jsonb_build_object('anchor', 'PAIN_C' || loadtest.lp(loadtest.pick(g.n, %(seed)s * 1000 + 45, 9), 2),
                          'how', 'loadtest'),
       coalesce(c.started_at, g.lc), 'loadtest_v1', 'lt-1', g.lc + interval '2 hours'
from loadtest.ganal g
left join loadtest.gcall c on c.n = g.n and c.k = g.first_long;

insert into private.lead_insight (lead_id, card, placement, model, prompt_version, taxonomy_version, rules_version,
                                  source_calls, analysed_through, analysed_at)
select g.lead_id,
       jsonb_build_object(
         'summary', loadtest.st(g.n * 64 + 1) || ' ' || loadtest.st(g.n * 64 + 2) || ' '
                    || (select v.word from loadtest.vocab v where v.idx = 1)
                    || case when loadtest.r(g.n, %(seed)s * 1000 + 46) < %(rare)s
                            then ' ' || %(rare_word)s::text else '' end,
         'situation', loadtest.st(g.n * 64 + 3),
         'pains', jsonb_build_array(
            jsonb_build_object('category', 'PAIN_C0' || loadtest.pick(g.n, %(seed)s * 1000 + 47, 9),
                               'quote', loadtest.st(g.n * 64 + 4)),
            jsonb_build_object('category', 'PAIN_C0' || loadtest.pick(g.n, %(seed)s * 1000 + 48, 9),
                               'quote', loadtest.st(g.n * 64 + 5))),
         'motivations', jsonb_build_array(jsonb_build_object('quote', loadtest.st(g.n * 64 + 6))),
         'gaps', jsonb_build_array(jsonb_build_object('quote', loadtest.st(g.n * 64 + 7))),
         'outcomes', jsonb_build_array(jsonb_build_object('quote', loadtest.st(g.n * 64 + 8))),
         'objections', jsonb_build_array(
            jsonb_build_object('quote', loadtest.st(g.n * 64 + 9)),
            jsonb_build_object('quote', loadtest.st(g.n * 64 + 10))),
         'questions', jsonb_build_array(jsonb_build_object('quote', loadtest.st(g.n * 64 + 11))),
         'call_summaries', jsonb_build_array(loadtest.st(g.n * 64 + 12), loadtest.st(g.n * 64 + 13),
                                             loadtest.st(g.n * 64 + 14)),
         'story', jsonb_build_object(
            'text', loadtest.st(g.n * 64 + 15) || ' ' || loadtest.st(g.n * 64 + 16) || ' '
                    || loadtest.st(g.n * 64 + 17),
            'what_changed', loadtest.st(g.n * 64 + 18),
            'calls_covered', g.nc, 'stale', false, 'model', 'loadtest-model')),
       jsonb_build_object('anchor', 'PAIN_C01'),
       'loadtest-model', 'lt-prompt-1', 'lt-tax-1', 'lt-1',
       coalesce((select array_agg('C' || loadtest.lp(c.n, 7) || '-' || c.k order by c.k)
                 from loadtest.gcall c where c.n = g.n and c.connected and c.u_dur > 0.12), '{}'),
       g.lc, g.lc + interval '1 hour'
from loadtest.ganal g;
"""),
        ("items, exchanges, promises", """
insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote, minute,
                               is_primary, method, provisional, what, source, detail)
select g.lead_id || '-i' || j.j, g.lead_id, 'C' || loadtest.lp(g.n, 7) || '-' || c.k, c.started_at, k.kind,
       case k.kind
         when 'pain' then 'PAIN_C0' || loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 62, 9)
         when 'motivation' then 'MOT_C' || loadtest.lp(loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 62, 16), 2)
         when 'objection' then 'OBJ_C' || loadtest.lp(loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 62, 16), 2)
         when 'gap' then 'GAP_C0' || loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 62, 6)
         when 'outcome' then 'OUT_C0' || loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 62, 5)
       end,
       loadtest.st(g.n * 64 + 20 + j.j), loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 63, 40), j.j <= 2,
       'loadtest_v1', false, loadtest.st(g.n * 64 + 40 + j.j),
       case when loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 64) < 0.1 then 'advisor_turn'
            when loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 64) < 0.2 then 'confirmed_summary'
            else 'stated' end,
       case when k.kind = 'question'
            then jsonb_build_object('answered', loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 65) < 0.6)
            else '{}'::jsonb end
from loadtest.ganal g
cross join lateral generate_series(1, floor(loadtest.r(g.n, %(seed)s * 1000 + 60) * (2 * %(items)s + 1))::int) as j (j)
cross join lateral (
  select (array['pain', 'objection', 'motivation', 'question', 'pain', 'gap', 'objection', 'outcome'])
           [loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 61, 8)] as kind) as k
join loadtest.gcall c on c.n = g.n and c.k = coalesce(g.first_long, 1);

insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code, objection_theme, lead_quote,
                                        advisor_reply_summary, advisor_turn, outcome, approach_code, before_sale,
                                        lead_enrolled)
select g.lead_id || '-x' || j.j, g.lead_id, 'C' || loadtest.lp(g.n, 7) || '-' || coalesce(g.first_long, 1),
       g.persona_code, 'OBJ_C' || loadtest.lp(loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 71, 16), 2),
       loadtest.st(g.n * 64 + 50 + j.j), loadtest.st(g.n * 64 + 55 + j.j),
       loadtest.st(g.n * 64 + 58 + j.j) || ' ' || loadtest.st(g.n * 64 + 61 + j.j),
       (array['advanced', 'pushback', 'neutral', 'unanswered'])
         [loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 72, 4)],
       'APP_C0' || loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 73, 8), true, l.enrolled
from loadtest.ganal g
join loadtest.glead l on l.n = g.n
cross join lateral generate_series(1, floor(loadtest.r(g.n, %(seed)s * 1000 + 70) * (2 * %(exchanges)s + 1))::int)
  as j (j);

insert into private.promise (lead_id, promise_key, made_by, what, quote, call_id, call_no, minute, made_on, due_on,
                             due_source, resolved_by_call_id, state)
select g.lead_id, 'pk-' || g.lead_id || '-' || j.j,
       case when loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 81) < 0.7 then 'advisor' else 'lead' end,
       loadtest.st(g.n * 64 + 30 + j.j), loadtest.st(g.n * 64 + 34 + j.j), 'C' || loadtest.lp(g.n, 7) || '-' || c.k,
       c.k, loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 82, 40),
       m.made_on,
       case when st.stated then m.made_on + loadtest.pick(g.n * 100 + j.j, %(seed)s * 1000 + 84, 7) end,
       case when st.stated then 'stated' else 'default_2_working_days' end,
       case when not st.open and loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 85) < 0.6
            then 'C' || loadtest.lp(g.n, 7) || '-' || c.k end,
       case when st.open then 'open'
            when loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 85) < 0.6 then 'kept_in_call'
            else 'superseded' end
from loadtest.ganal g
cross join lateral generate_series(1, floor(loadtest.r(g.n, %(seed)s * 1000 + 80) * (2 * %(promises)s + 1))::int)
  as j (j)
join loadtest.gcall c on c.n = g.n
 and c.k = (select max(x.k) from loadtest.gcall x where x.n = g.n and x.connected)
cross join lateral (select (c.started_at at time zone 'Asia/Kolkata')::date - (j.j - 1) as made_on) as m
cross join lateral (
  select loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 83) < %(promise_stated)s as stated,
         loadtest.r(g.n * 100 + j.j, %(seed)s * 1000 + 86) < %(promise_open)s as open) as st;

insert into private.promise_mark (lead_id, promise_key, marked_by, marked_at, mark)
select p.lead_id, p.promise_key, md5('persona-hub-loadtest/load.admin01@' || %(domain)s)::uuid,
       (p.made_on::timestamp at time zone 'Asia/Kolkata') + interval '1 day',
       case when loadtest.r(hashtext(p.promise_key), %(seed)s * 1000 + 88) < 0.5 then 'sent' else 'not_needed' end
from private.promise p
where p.state = 'open' and loadtest.r(hashtext(p.promise_key), %(seed)s * 1000 + 87) < %(promise_marked)s;
"""),
        ("call analyses and jobs", """
insert into private.call_analysis (call_id, version, lead_id, card, persona_before, persona_after, model,
                                   prompt_version, rules_version, transcript_source, timings, checks, created_at)
select c.call_id, 1, c.lead_id,
       jsonb_build_object('summary', loadtest.st(hashtext(c.call_id)::bigint + 5000000000),
                          'items', 1 + mod(abs(hashtext(c.call_id)), 6)),
       null, g.persona_code, 'loadtest-model', 'lt-prompt-1', 'lt-1', 'bq_transcript',
       jsonb_build_object('seen', c.started_at), jsonb_build_object('quote_pass_rate', 1.0),
       c.started_at + interval '30 minutes'
from private.call c
join loadtest.ganal g on g.lead_id = c.lead_id
where c.analysis_state = 'ready';

insert into private.transcript_seen (call_id, transcript_id, hubspot_id, processing_timestamp, first_seen_at,
                                     state, closed_at)
select c.call_id, c.transcript_id, c.lead_id, c.started_at + interval '10 minutes',
       c.started_at + interval '12 minutes', 'job_created', null
from private.call c where c.transcript_id is not null;

insert into private.analysis_job (call_id, transcript_id, lead_id, priority, state, attempts, created_at,
                                  started_at, finished_at, next_attempt_at)
select c.call_id, c.transcript_id, c.lead_id, 2,
       case when c.started_at < %(anchor)s::timestamptz - interval '1 day' then 'done'
            else (array['done', 'queued', 'delayed', 'failed'])[1 + mod(abs(hashtext(c.call_id)), 4)] end,
       1, c.started_at + interval '12 minutes', c.started_at + interval '13 minutes',
       c.started_at + interval '20 minutes', c.started_at + interval '12 minutes'
from private.call c where c.transcript_id is not null;
"""),
        ("activity", """
insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail)
select x.source, 'EV' || loadtest.lp(l.n, 7) || '-' || e.e, l.lead_id,
       l.first_at - interval '2 days'
         + (%(anchor)s::timestamptz - l.first_at + interval '2 days')
           * loadtest.r(l.n * 1000 + e.e, %(seed)s * 1000 + 91),
       x.kind, o.person_id, 'Load event: ' || x.kind, '{}'::jsonb
from loadtest.glead l
left join loadtest.owner o on o.rank = l.owner_rank
cross join lateral generate_series(
  1, case when l.heavy then 200 + floor(l.u_calls * 200)::int
          else floor(loadtest.r(l.n, %(seed)s * 1000 + 90) * (2 * %(events)s + 1))::int end) as e (e)
cross join lateral (
  select case when loadtest.r(l.n * 1000 + e.e, %(seed)s * 1000 + 92) < 0.7 then 'salesforce'
              when loadtest.r(l.n * 1000 + e.e, %(seed)s * 1000 + 92) < 0.9 then 'transcript'
              else 'persona_hub' end as source,
         (array['call_logged', 'task', 'email', 'status_change', 'owner_change'])
           [loadtest.pick(l.n * 1000 + e.e, %(seed)s * 1000 + 93, 5)] as kind) as x
"""),
        ("insight history and lead ids", """
insert into private.lead_insight_history (lead_id, analysed_at, card, placement, superseded_at)
select li.lead_id, li.analysed_at - interval '9 days', li.card, li.placement,
       %(anchor)s::timestamptz - (floor(loadtest.r(g.n, %(seed)s * 1000 + 101) * 60) || ' days')::interval
from private.lead_insight li
join loadtest.ganal g on g.lead_id = li.lead_id
where loadtest.r(g.n, %(seed)s * 1000 + 100) < %(history)s;

insert into private.india_lead_id (lead_id, in_working_set, seen_at)
select l.lead_id, true, %(anchor)s::timestamptz - interval '1 hour' from loadtest.glead l
union all
select 'X' || loadtest.lp(n, 7), false, %(anchor)s::timestamptz - interval '1 hour'
from generate_series(1, %(india_extra)s) as g (n);
"""),
        ("reference data", """
insert into app.persona (pid, name, one_liner, rule, discovery_questions, how_to_sell, tier, portrait,
                         confirm_by_asking, mix_up_note)
select 'P' || loadtest.lp(n, 2), 'Load persona ' || loadtest.lp(n, 2), loadtest.st(9000000000 + n),
       loadtest.st(9000000100 + n), jsonb_build_array(loadtest.st(9000000200 + n), loadtest.st(9000000300 + n)),
       jsonb_build_array(loadtest.st(9000000400 + n)), case when n <= 6 then 'core' else 'emerging' end,
       loadtest.st(9000000500 + n), loadtest.st(9000000600 + n), loadtest.st(9000000700 + n)
from generate_series(1, %(personas)s) as g (n);
update app.persona set mix_up_with = 'P' || loadtest.lp(mod(substr(pid, 2)::int, %(personas)s) + 1, 2)
where %(personas)s > 1;

insert into app.persona_stat (pid, as_of, stats)
select p.pid, %(today)s::date - d.d,
       jsonb_build_object('leads', 1000 + d.d, 'enrolled', 30, 'provisional', 100, 'source', 'loadtest',
                          'by_week', (select jsonb_agg(w) from generate_series(1, 26) as w))
from app.persona p cross join generate_series(0, greatest(%(stat_days)s - 1, 0)) as d (d);

insert into app.approach_stat (pid, objection_theme, approach_code, as_of, leads, enrolled, rate, rate_low,
                               rate_high, gate_passed, example_exchange_ids)
select p.pid, t.theme, a.code, %(today)s::date - d.d, 40, 8, 0.2, 0.1, 0.35, true,
       case when d.d = 0 then coalesce((
         select array_agg(x.exchange_id order by x.exchange_id)
         from (select ox.exchange_id from private.objection_exchange ox
               where ox.persona_code = p.pid and ox.objection_theme = t.theme and ox.approach_code = a.code
               order by ox.exchange_id limit 3) as x), '{}') else '{}' end
from app.persona p
cross join (select 'OBJ_C' || loadtest.lp(n, 2) as theme from generate_series(1, 16) as g (n)) as t
cross join (select 'APP_C0' || n as code from generate_series(1, 8) as g (n)) as a
cross join generate_series(0, least(29, greatest(%(stat_days)s - 1, 0))) as d (d);

insert into app.taxonomy_label (code, kind, label, taxonomy_version)
select c.code, c.kind, 'Load label ' || c.code, 'lt-tax-1'
from (
  select 'PAIN_C0' || n as code, 'pain' as kind from generate_series(1, 9) as g (n)
  union all select 'MOT_C' || loadtest.lp(n, 2), 'motivation' from generate_series(1, 16) as g (n)
  union all select 'OBJ_C' || loadtest.lp(n, 2), 'objection' from generate_series(1, 16) as g (n)
  union all select 'GAP_C0' || n, 'gap' from generate_series(1, 6) as g (n)
  union all select 'OUT_C0' || n, 'outcome' from generate_series(1, 5) as g (n)
  union all select 'APP_C0' || n, 'approach' from generate_series(1, 8) as g (n)
) as c;

insert into app.program_fact (topic, text, valid_from, approved_by, approved_at, version)
select 'topic_' || n, 'Load fact ' || n || ': ' || loadtest.st(9000001000 + n),
       %(anchor)s::timestamptz - interval '30 days', 'loadtest', %(anchor)s::timestamptz - interval '30 days', 1
from generate_series(1, 6) as g (n);

insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, fact_ids, approved_by, approved_at,
                                  version, active)
select p.pid, 'objection', 'OBJ_C' || loadtest.lp(k, 2), 'Load snippet: ' || loadtest.st(9000002000 + k),
       (select array_agg(f.fact_id order by f.fact_id) from app.program_fact f where f.fact_id <= 2),
       'loadtest', %(anchor)s::timestamptz - interval '3 days', 1, true
from app.persona p cross join generate_series(1, 3) as g (k);

insert into private.sync_run (lane, started_at, finished_at, status, rows)
select 'facts', %(anchor)s::timestamptz - (h || ' hours')::interval,
       %(anchor)s::timestamptz - (h || ' hours')::interval + interval '4 minutes', 'ok',
       jsonb_build_object('leads', 120)
from generate_series(1, 24 * 30) as g (h);
"""),
        ("access log and rate counters", """
insert into private.access_log (user_id, app_role, action, lead_id, filters, rows_returned, at)
select u.user_id, u.app_role, x.action,
       case when x.action <> 'list' and x.action <> 'search'
            then 'L' || loadtest.lp(
                   loadtest.pick(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 112, %(leads)s), 7)
       end,
       case when x.action = 'list'
              then jsonb_build_object('filters', jsonb_build_object('todo', 'today'), 'sort', 'priority', 'size', 50,
                                      'page', false)
            when x.action = 'search' then jsonb_build_object('q', 'load', 'page', false) end,
       case when x.action in ('list', 'search') then 50 else 1 end,
       (dd.day::timestamp + interval '9 hours 30 minutes'
         + (floor(loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 113) * 570) || ' minutes')::interval)
         at time zone 'Asia/Kolkata'
from (select row_number() over (order by a.user_id) as k, a.user_id, a.app_role from private.app_user a) as u
cross join (
  select row_number() over (order by g.d) as k, g.d::date as day
  from generate_series(%(today)s::date - %(log_days)s, %(today)s::date, interval '1 day') as g (d)
  where extract(isodow from g.d) < 6) as dd
cross join generate_series(1, %(log_per_day)s) as e (e)
cross join lateral (
  select case when loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 111) < 0.5 then 'list'
              when loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 111) < 0.8 then 'open_lead'
              when loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 111) < 0.88 then 'search'
              when loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 111) < 0.93 then 'lead_activity'
              when loadtest.r(u.k * 100000 + dd.k * 1000 + e.e, %(seed)s * 1000 + 111) < 0.98 then 'call_card'
              else 'mark_promise' end as action) as x;

insert into private.rate_counter (user_id, action, minute, n)
select u.user_id, a.action,
       (dd.day::timestamp + interval '9 hours 30 minutes' + (m.m || ' minutes')::interval) at time zone 'Asia/Kolkata',
       1 + loadtest.pick(u.k * 10000000 + dd.k * 100000 + m.m * 10 + a.k, %(seed)s * 1000 + 121, 4)
from (select row_number() over (order by x.user_id) as k, x.user_id from private.app_user x) as u
cross join (select row_number() over (order by g.d) as k, g.d::date as day
            from generate_series(%(today)s::date - greatest(%(rate_days)s - 1, 0), %(today)s::date,
                                 interval '1 day') as g (d)) as dd
cross join generate_series(0, 569) as m (m)
cross join (values (1, 'list'), (2, 'open'), (3, 'home'), (4, 'search'), (5, 'options')) as a (k, action)
where %(rate_days)s > 0
  and loadtest.r(u.k * 10000000 + dd.k * 100000 + m.m * 10 + a.k, %(seed)s * 1000 + 120) < 0.15;
"""),
        ("dials", """
insert into private.lead_dial (lead_id, first_at, last_at, dialled_at, duration_ms, pa_person_ids)
select x.lead_id, min(x.at), max(x.at),
       array_agg(x.at order by x.at, x.ms, x.pa), array_agg(x.ms order by x.at, x.ms, x.pa),
       array_agg(x.pa order by x.at, x.ms, x.pa)
from (
  select l.lead_id,
         %(anchor)s::timestamptz
           - %(dial_days)s * loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 131) * interval '1 day' as at,
         case when loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 132) < 0.7 then 0
              else 1000 * (1 + floor(loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 133) * 59))::int end as ms,
         case when loadtest.r(l.n * 1000 + k.k, %(seed)s * 1000 + 134) < 0.8 then o.person_id::int end as pa
  from loadtest.glead l
  left join loadtest.owner o on o.rank = l.owner_rank
  cross join lateral (select loadtest.r(l.n, %(seed)s * 1000 + 130) as u) as q
  cross join lateral generate_series(1, least(%(dmax)s, case
      when q.u < 0.5 then floor(q.u / 0.5 * %(d50)s)
      when q.u < 0.9 then %(d50)s + floor((q.u - 0.5) / 0.4 * (%(d90)s - %(d50)s))
      when q.u < 0.99 then %(d90)s + floor((q.u - 0.9) / 0.09 * (%(d99)s - %(d90)s))
      else %(d99)s + floor((q.u - 0.99) / 0.01 * (%(dmax)s - %(d99)s)) end)::int) as k (k)
) as x
group by x.lead_id;

insert into private.sync_state (lane, source, detail)
values ('facts', 'dials', jsonb_build_object(
  'loaded', true, 'keep_days', %(dial_days)s,
  'kept_from', ((%(today)s::date - %(dial_days)s)::timestamp at time zone 'Asia/Kolkata')))
on conflict (lane, source) do update set detail = excluded.detail;
"""),
        ("clean up", """
drop table loadtest.glead, loadtest.gcall, loadtest.gagg, loadtest.ganal, loadtest.owner, loadtest.unowner;
"""),
    ]


def fill(conn: psycopg.Connection, p: Params, log=print) -> dict[str, int]:
    """Fill an empty migrated database. conn must be a superuser connection with autocommit off."""
    p.check()
    values = _values(p)
    values["n_unowners"] = p.unmatched_owners
    vocab = vocabulary(p.vocabulary)
    steps = _steps(p)
    # Client-side binding: a step holds several statements, and every value is a number, a date
    # or a list of numbers or fixed words, quoted by psycopg.
    with psycopg.ClientCursor(conn) as cur:
        # a database migrated only up to an earlier migration (the read tests) has no dials table
        has_dials = cur.execute("select to_regclass('private.lead_dial') is not null").fetchone()[0]
        for label, statement in steps:
            if label == "dials" and not has_dials:
                continue
            started = time.monotonic()
            if label == "sentences":
                with cur.copy("copy loadtest.vocab (idx, word) from stdin") as copy:
                    for i, word in enumerate(vocab, start=1):
                        copy.write_row((i, word))
                with cur.copy("copy loadtest.status (bucket, i, status, stage) from stdin") as copy:
                    for row in status_rows():
                        copy.write_row(row)
            if label == "analysed leads":
                with_calls, total = cur.execute(
                    "select count(*) filter (where a.nc > 0), count(*) from loadtest.glead l "
                    "left join loadtest.gagg a on a.n = l.n").fetchone()
                values["analysed_thr"] = min(1.0, p.analysed_share * total / with_calls) if with_calls else 0.0
            cur.execute(statement, values if "%(" in statement else None)
            log(f"  {label}: {time.monotonic() - started:.1f} s")
        cur.execute(
            "insert into loadtest.meta (key, value) values ('params', %s), ('common_word', %s), ('rare_word', %s), "
            "('anchor', %s)",
            [Jsonb(p.to_json()), Jsonb(vocab[0]), Jsonb(RARE_WORD), Jsonb(values["anchor"].isoformat())])
    return counts(conn)


COUNTED = ("private.person", "private.app_user", "private.lead", "private.lead_persona", "private.lead_insight",
           "private.lead_insight_history", "private.lead_item", "private.objection_exchange", "private.promise",
           "private.promise_mark", "private.call", "private.call_analysis", "private.analysis_job",
           "private.activity_event", "private.lead_dial", "private.india_lead_id", "private.access_log",
           "private.rate_counter", "app.persona_stat", "app.approach_stat")


def counts(conn: psycopg.Connection) -> dict[str, int]:
    out = {}
    for table in COUNTED:
        if conn.execute("select to_regclass(%s) is null", [table]).fetchone()[0]:
            continue  # a table of a later migration
        schema, name = table.split(".")
        out[table] = conn.execute(sql.SQL("select count(*) from {}.{}").format(
            sql.Identifier(schema), sql.Identifier(name))).fetchone()[0]
    return out


def check_name(name: str) -> str:
    if not name.startswith(DB_PREFIX):
        raise SystemExit(f"database name must start with {DB_PREFIX!r}: {name!r}")
    return name


def build(server: str, name: str, p: Params, log=print) -> tuple[str, dict[str, int]]:
    """Create database name (dropping an earlier one of that name), migrate it and fill it."""
    check_name(name)
    p.check()
    started = time.monotonic()
    log(f"creating {name}: Supabase emulation and every migration")
    url = pgtest.fresh_hub_database(name, server)
    log(f"filling {name} with {p.n_leads} invented leads (seed {p.seed}, today {p.today})")
    with psycopg.connect(url) as conn:
        result = fill(conn, p, log)
        conn.commit()
    with psycopg.connect(url, autocommit=True) as conn:
        log("  vacuum analyze")
        conn.execute("vacuum analyze")
    log(f"done in {time.monotonic() - started:.0f} s")
    return url, result


def database_bytes(url: str) -> int:
    with psycopg.connect(url) as conn:
        return conn.execute("select pg_database_size(current_database())").fetchone()[0]


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default=DB_PREFIX, help="database to create (must start with hub_load)")
    ap.add_argument("--drop", action="store_true", help="drop the database and exit")
    ap.add_argument("--min-free-gb", type=float, default=2.5,
                    help="refuse to start when less than this is free on the database's disk")
    defaults = Params()
    for f in fields(Params):
        flag = "--" + f.name.replace("_", "-")
        default = getattr(defaults, f.name)
        if f.name == "today":
            ap.add_argument(flag, type=date.fromisoformat, default=None,
                            help="the day the data is relative to (default: today in IST)")
        else:
            ap.add_argument(flag, type=type(default), default=default, help=f"default {default}")
    return ap


def params_from(args: argparse.Namespace) -> Params:
    p = Params()
    for f in fields(Params):
        value = getattr(args, f.name)
        if value is not None:
            setattr(p, f.name, value)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    name = check_name(args.name)
    server = pgtest.server_url()
    if args.drop:
        pgtest.drop_database(server, name)
        print(f"dropped {name}")
        return 0
    p = params_from(args)
    try:
        p.check()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    import shutil

    free = shutil.disk_usage(pgtest.STATE_DIR if pgtest.STATE_DIR.exists() else ROOT).free / 1024 ** 3
    if free < args.min_free_gb:
        raise SystemExit(f"only {free:.1f} GB free; refusing to generate (limit {args.min_free_gb} GB)")
    url, result = build(server, name, p, log=lambda m: print(m, flush=True))
    print(json.dumps({"database": name, "bytes": database_bytes(url), "rows": result}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
