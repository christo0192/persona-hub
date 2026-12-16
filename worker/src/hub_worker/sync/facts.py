"""The facts sync (design section 4): people from HR, leads, every India lead id, calls and
activity, from a `FactsSource` into Supabase through the worker views.

One run:
1. A `sync_run` row is opened (status running) in its own short transaction.
2. The source is read outside any transaction. Shrink guard: a full-read source (people, leads,
   India ids) that returns fewer than `shrink_guard_ratio` of the rows of the last good run fails
   the run before anything is written.
3. Everything is written in ONE transaction: a failure anywhere rolls all of it back and leaves
   the previous data as it was. The run row is then closed as failed in a separate transaction.
4. Writes use explicit column lists and touch only rows whose content changed (lead rows by
   `row_hash`, other tables by comparing values), so the same snapshot applied twice writes
   nothing the second time.

What the sync never writes: `lead_persona`, `lead_insight`, `lead_item`, `promise`,
`objection_exchange`, `call_analysis`, and on `call` the analysis columns (transcript and
analysis state). Manual owner aliases are never changed.

Rules applied here (design 4.1, 4.5):
- one lead row per lead id: the latest cycle, keeping a sale if any cycle has one; enrolment is
  `sale_date is not null`, never the status;
- `status_bucket` and `stage` through `status_map`;
- owner through `owner_alias` (case and spacing ignored), manager through the owner's HR row; an
  owner that matches nobody, or matches two people, gives null owner and null manager;
- one call row per call id (the longest), for the calls the source hands over: with
  HUB_FACTS_CALLS_KEEP=talked (the default) the source keeps unanswered dials out
  (`sources.facts.CallKeep`). The sync never deletes a call row, so switching `all` to `talked`
  on a database with rows keeps every row it has; there is no shrink guard on calls (they are read
  from a watermark, not in full). `call_no` is the rank among the lead's stored calls;
- at the end of the run the database size is measured and stored (`hub_worker.db_size`);
- a lead missing from the working set but still in the India id list is present (outside the
  working set); a lead missing from both gets `missing_since` and one more `missing_runs`; after
  `missing_runs_to_remove` runs, and only if a direct lookup by id also misses it, it gets
  `removed_at` (soft delete; nothing is hard-deleted, so its analysis survives);
- an India lead outside the working set is looked up directly and stored when a pending
  transcript names it, or when an operator names it for one run (`pull_ids`, used by
  `analysis_import pull-leads`); from then on it is a lead outside the working set like any other;
- leads under erasure suppression are never loaded;
- with HUB_RETENTION_MODE=on (hub_worker.retention) a lead not stored yet is inserted only when it
  is working, would be written enrolled, or a transcript or the operator names it. A lead the
  nightly step removed before (it has a `lead_retired` record), or one whose last dial or entry
  date is before this run's calls read, is inserted only with its whole call history from the
  direct lookup of the same run, or waits for a later run; its record is cleared when it is
  stored. India ids are written only for stored leads; only transcripts of calls in the quiet
  window pull a lead in. dry_run counts all of this (`*_dry` counts) and writes exactly what off
  writes. In every mode, off included, a lead with a removal record is written only with its whole
  call history and its record is cleared then (no records: nothing changes); a lead removed WITH its
  analysis keeps its record, marked pending (`worker.restore_mark_pending`), and the restore that
  runs right after the facts run (hub_worker.archive.restore) puts its analysis back;
- people absent from HR, or marked inactive there, are set inactive (leavers);
- a change of lead status or owner on a lead that already exists writes an `activity_event`;
- the pod mapping (optional, `sync.pods`): read after HR, outside any transaction; a failed,
  empty, shrunken or odd read keeps the last good mapping (`worker.pod_member`) and the run goes
  on. In the write transaction the teams lock is taken first, the mapping and the people's places
  are stored under a savepoint (a failure there is counted, never fatal), and
  `worker.apply_person_teams()` gives every person their team for the current switch; a lead's
  manager is its owner's team manager and its pod the owner's team pod when there is one (HR
  mode: today's HR manager and the CRM pod). Without the key nothing is read or stored;
- the run beats its loop's heartbeat between stages and, from a helper thread, while a stage
  waits on BigQuery or the database (`sync.beat`);
- with HUB_FACTS_DIALS=on the source hands over every dial with `kept` set: the kept rows are the
  calls above, unchanged (and the calls watermark is theirs); the others are the lead's dials
  without a call row, written right after the calls into `lead_dial` by replacing, per lead, the
  slice of dials inside the window this run read (`_write_dials`, sync.dials). With the dials off
  nothing is written there and sync_state facts / dials gets `loaded` false (the page then shows
  the stored calls only).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from hub_worker import db_size
from hub_worker.db import bookkeeping
from hub_worker.db.connection import DEFAULT_TIMEOUTS, Timeouts, transaction
from hub_worker.logs import get_logger
from hub_worker.retention.rule import is_working, last_activity
from hub_worker.retention.settings import RetentionSettings
from hub_worker.sources.facts import (
    ACTIVITY_KINDS,
    ActivityRow,
    CallRow,
    FactsSource,
    LeadRow,
    PersonRow,
    PodMappingUnavailable,
    PodMapRow,
    call_rank,
    dials_on,
    read_pod_mapping,
)
from hub_worker.status_map import StatusMap, StatusMapper
from hub_worker.sync import dials as dialmod
from hub_worker.sync import pods as podmod
from hub_worker.sync.beat import Beater, as_beater
from hub_worker.sync.settings import FactsSettings
from hub_worker.workdays import IST

log = get_logger(__name__)

LANE = "facts"
HASH_VERSION = "v1"
_LEAD_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
_CALL_ID_RE = _LEAD_ID_RE
_SF_ID_RE = re.compile(r"[A-Za-z0-9]{15,18}")
_EMAIL_RE = re.compile(r"[^@\s]+@[^@\s]+")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ACTIVITY_SOURCES = ("salesforce", "transcript")
_REASON_RE = re.compile(r"[^A-Za-z0-9_.]")
POD_STATE = "pod_mapping"  # sync_state facts / pod_mapping: the mapping's health


class SourceShrank(RuntimeError):
    """A full-read source returned far fewer rows than the last good run."""


@dataclass
class FactsReport:
    run_id: int
    ok: bool = False
    counts: Counter[str] = field(default_factory=Counter)
    unknown_statuses: list[tuple[str, int]] = field(default_factory=list)
    error: str | None = None
    # what the source scanned in this run (queries and bytes), when the source reports it
    bq: dict[str, Any] | None = None
    # the database-size measurement at the end of the run (hub_worker.db_size); None when off
    db_size: dict[str, Any] | None = None
    # the pod mapping's and the teams' text fields for sync_run.rows (codes only, never a name)
    pods: dict[str, Any] = field(default_factory=dict)

    @property
    def rows_written(self) -> int:
        return sum(v for k, v in self.counts.items() if k.endswith(("_inserted", "_updated", "_written")))


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def alias_key(text: str | None) -> str | None:
    """Owner names match ignoring case and runs of spaces."""
    if text is None:
        return None
    key = " ".join(text.split()).casefold()
    return key or None


def _clip(text: str | None, limit: int) -> str | None:
    if text is None:
        return None
    text = " ".join(text.split()) if "\n" in text or "\r" in text else text.strip()
    return text[:limit] or None


def _aware(value: datetime | None, what: str) -> datetime | None:
    if value is not None and (value.tzinfo is None or value.tzinfo.utcoffset(value) is None):
        raise ValueError(f"{what}: naive datetime from the source; every instant needs its offset")
    return value


def _jsonable(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return value


LEAD_FACT_COLUMNS = (
    "sf_record_id", "owner_name_raw", "owner_person_id", "manager_person_id", "pod", "lead_status",
    "status_bucket", "stage", "entry_date", "sale_date", "enrolled", "prior_customer", "l10x",
    "n_attempts", "n_connected", "first_attempt_at", "last_attempt_at", "last_connected_at",
    "followup_on", "recontact_on", "role_domain", "experience_band", "city", "channel", "course",
    "laid_off",
)  # fmt: skip


def lead_row_hash(values: dict[str, Any]) -> str:
    """Hash over the facts columns only (design H4), in a fixed order."""
    payload = json.dumps([_jsonable(values[c]) for c in LEAD_FACT_COLUMNS], separators=(",", ":"))
    return f"{HASH_VERSION}:{hashlib.sha256(payload.encode('utf-8')).hexdigest()}"


def dedupe_leads(rows: Iterable[LeadRow]) -> tuple[list[LeadRow], int]:
    """One row per lead id: the latest cycle by `cycle_created_at`, keeping the latest sale date
    of any cycle when the latest cycle has none (DATA-MAP 7.2 item 1). Ties break on the row's
    own values so the result never depends on source order. Returns (rows, rows collapsed)."""
    groups: dict[str, list[LeadRow]] = defaultdict(list)
    for row in rows:
        groups[row.lead_id].append(row)
    out = []
    for lead_id in sorted(groups):
        cycles = groups[lead_id]
        chosen = max(
            cycles,
            key=lambda r: (
                r.cycle_created_at or _EPOCH,
                r.sale_date is not None,
                r.lead_status or "",
                r.owner_name or "",
                repr(r),
            ),
        )
        if chosen.sale_date is None:
            sales = [r.sale_date for r in cycles if r.sale_date is not None]
            if sales:
                chosen = replace(chosen, sale_date=max(sales))
        out.append(chosen)
    return out, sum(len(v) - 1 for v in groups.values())


def dedupe_calls(rows: Iterable[CallRow]) -> tuple[list[CallRow], int]:
    """One row per call id: the longest; ties by later start, then the row's values."""
    best: dict[str, CallRow] = {}
    total = 0
    for row in rows:
        total += 1
        old = best.get(row.call_id)
        if old is None or _call_rank(row) > _call_rank(old):
            best[row.call_id] = row
    return [best[k] for k in sorted(best)], total - len(best)


_call_rank = call_rank  # the same order the sources use to pick the row a call keeps


def _rkey(name: str, retention: RetentionSettings) -> str:
    """A retention count's name in sync_run.rows: `_dry` added in dry_run, where nothing it
    counts is applied."""
    return f"{name}_dry" if retention.dry_run else name


def would_enroll(row: LeadRow, status_map: StatusMap) -> bool:
    """Whether the lead write would mark this row enrolled (`_lead_values`: a sale date, or a
    status the status map reads as enrolled), without counting unknown statuses twice."""
    enrolled = row.sale_date is not None
    return enrolled or status_map.stage(_clip(row.lead_status, 200), enrolled) == "enrolled"


def retention_filter(
    rows: list[LeadRow],
    stored: set[str],
    named: set[str],
    retired: set[str],
    today: date,
    window_start: datetime,
    latest_call: dict[str, datetime],
    retention: RetentionSettings,
    status_map: StatusMap,
    *,
    apply: bool,
) -> tuple[list[LeadRow], set[str], list[str]]:
    """The leads read, filtered by the working-lead rule (hub_worker.retention.rule): (rows to
    write, ids skipped as not working, ids that need their whole call history first).

    A row of a stored lead is always kept (it stays refreshed until the nightly step lets it go).
    A row of a lead not stored yet is kept when a pending transcript or the operator names it, when
    the rule says it is working on `today`, or (keep_enrolled) when the write would mark it
    enrolled. The rule's last activity is the latest IST day of the row's last dial, its sale date
    and the lead's latest call in this run's calls read (`latest_call`).

    A kept row of a lead not stored yet needs its whole call history first when the nightly step
    removed it before (`retired`), or when its last dial or entry date is before `window_start`
    (the start of this run's calls read), since the read cannot see its older calls. Those ids
    come named leads first, then the most recently active. `apply` False (dry_run) returns every
    row unchanged and only reports."""
    kept: list[LeadRow] = []
    skipped: set[str] = set()
    history: list[tuple[bool, int, str]] = []
    window_day = window_start.astimezone(IST).date()
    for row in rows:
        lead_id = row.lead_id
        if lead_id in stored:
            kept.append(row)
            continue
        last = last_activity(row.last_attempt_at, row.sale_date, latest_call.get(lead_id))
        keep = (
            lead_id in named
            or is_working(row.entry_date, last, today, retention.months_back, retention.quiet_days)
            or (retention.keep_enrolled and would_enroll(row, status_map))
        )
        if not keep:
            skipped.add(lead_id)
            if not apply:
                kept.append(row)
            continue
        kept.append(row)
        older = (row.last_attempt_at is not None and row.last_attempt_at < window_start) or (
            row.entry_date is not None and row.entry_date < window_day
        )
        if lead_id in retired or older:
            recent = max((d for d in (last, row.entry_date) if d is not None), default=date.min)
            history.append((lead_id not in named, -recent.toordinal(), lead_id))
    history.sort()
    return kept, skipped, [lead_id for _, _, lead_id in history]


_RETIRED_CHUNK = 10_000  # the most ids worker.retired_among and worker.clear_retired take


def _retired_among(conn: psycopg.Connection, ids: set[str]) -> set[str]:
    """The given lead ids that have a removal record (worker.retired_among)."""
    out: set[str] = set()
    for chunk in _chunks(sorted(i for i in ids if _LEAD_ID_RE.fullmatch(i or "")), _RETIRED_CHUNK):
        out.update(r[0] for r in conn.execute("select worker.retired_among(%s)", [list(chunk)]).fetchall())
    return out


def _clear_retired(conn: psycopg.Connection, ids: set[str]) -> int:
    """Deletes the removal records WITHOUT analysis of the given lead ids (worker.clear_retired);
    returns how many. An analysed record is resolved by the restore, never here."""
    n = 0
    for chunk in _chunks(sorted(ids), _RETIRED_CHUNK):
        n += int(conn.execute("select worker.clear_retired(%s)", [list(chunk)]).fetchone()[0])  # type: ignore[index]
    return n


def _mark_restore_pending(conn: psycopg.Connection, ids: set[str]) -> int:
    """The given stored leads that were removed WITH their analysis: their restore becomes pending
    (worker.restore_mark_pending; hub_worker.archive.restore runs it after this run). Returns how
    many."""
    n = 0
    for chunk in _chunks(sorted(ids), _RETIRED_CHUNK):
        n += int(conn.execute("select worker.restore_mark_pending(%s)", [list(chunk)]).fetchone()[0])  # type: ignore[index]
    return n


def _latest_calls(rows: Iterable[CallRow]) -> dict[str, datetime]:
    """Each lead's latest call start among the given calls."""
    latest: dict[str, datetime] = {}
    for row in rows:
        if row.started_at is not None and (row.lead_id not in latest or row.started_at > latest[row.lead_id]):
            latest[row.lead_id] = row.started_at
    return latest


def _lookup_history(
    source: FactsSource, pulled_ids: set[str], history: set[str], report: FactsReport
) -> tuple[list[CallRow], set[str]]:
    """Every call of the pulled leads and of the leads coming back (`history`), in one direct
    lookup. Returns (calls, the ids of `history` the lookup covered). A lookup that fails with
    leads coming back is tried again for the pulled leads alone: those coming back are then not
    covered and wait for a later run (a pulled lead's lookup failing still fails the run, as
    before)."""
    if not history:
        return (_trim_calls(source.lookup_calls(sorted(pulled_ids))) if pulled_ids else []), set()
    try:
        return _trim_calls(source.lookup_calls(sorted(pulled_ids | history))), set(history)
    except Exception as exc:
        log.warning(
            "facts run: the call-history lookup for %d returning leads failed (%s); they come back "
            "in a later run",
            len(history),
            type(exc).__name__,
        )
        report.counts["history_lookup_failed"] = 1
        return (_trim_calls(source.lookup_calls(sorted(pulled_ids))) if pulled_ids else []), set()


@dataclass(frozen=True)
class _Person:
    email: str
    name: str
    pa_name: str | None
    manager_email: str | None
    manager_name_raw: str | None
    level: str | None
    role_hr: str | None
    pod: str | None
    is_active: bool

    def values(self) -> tuple:
        return (self.name, self.pa_name, self.manager_email, self.manager_name_raw, self.level,
                self.role_hr, self.pod, self.is_active)  # fmt: skip


def name_owners(people: Iterable[tuple[str, str | None, str | None]]) -> dict[str, set[str]]:
    """Name key -> the emails of the people (email, HR name, PA name) whose HR name or PA name has
    that key (`alias_key`)."""
    owners_of: dict[str, set[str]] = defaultdict(set)
    for email, name, pa_name in people:
        for text in (name, pa_name):
            key = alias_key(text)
            if key:
                owners_of[key].add(email)
    return owners_of


def shared_names(owners_of: dict[str, set[str]]) -> set[str]:
    """The name keys two or more people share: ambiguous, so never resolved to one person."""
    return {k for k, v in owners_of.items() if len(v) > 1}


def normalise_people(rows: Iterable[PersonRow]) -> tuple[list[_Person], int, set[str]]:
    """Clean HR rows: lower-case emails, one row per email (active first), manager email from the
    manager's name when HR gives only a name. Returns (people, rejected, ambiguous name keys)."""
    by_email: dict[str, PersonRow] = {}
    rejected = 0
    for row in rows:
        email = (row.email or "").strip().lower()
        name = _clip(row.name, 200)
        if not _EMAIL_RE.fullmatch(email) or not name:
            rejected += 1
            continue
        old = by_email.get(email)
        if old is None or (row.is_active, row.name) > (old.is_active, old.name):
            by_email[email] = replace(row, email=email)
    # name -> emails, to turn a manager's name into an email and to find names two people share
    owners_of = name_owners((email, row.name, row.pa_name) for email, row in by_email.items())
    ambiguous = shared_names(owners_of)
    people = []
    for email in sorted(by_email):
        row = by_email[email]
        manager_email = (row.manager_email or "").strip().lower() or None
        if manager_email is not None and not _EMAIL_RE.fullmatch(manager_email):
            manager_email = None
        if manager_email is None:
            candidates = owners_of.get(alias_key(row.manager_name) or "", set())
            manager_email = next(iter(candidates)) if len(candidates) == 1 else None
        people.append(
            _Person(
                email=email,
                name=_clip(row.name, 200) or email,
                pa_name=_clip(row.pa_name, 200),
                manager_email=manager_email if manager_email != email else None,
                manager_name_raw=_clip(row.manager_name, 200),
                level=_clip(row.level, 20),
                role_hr=_clip(row.role_hr, 100),
                pod=_clip(row.pod, 100),
                is_active=bool(row.is_active),
            )
        )
    return people, rejected, ambiguous


# ---------------------------------------------------------------------------
# SQL (every statement a constant; values as parameters only)
# ---------------------------------------------------------------------------

_PEOPLE_EXISTING = """
select email, name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active
  from worker.person
"""

_PERSON_UPSERT = """
insert into worker.person as t
       (email, name, pa_name, manager_email, manager_name_raw, level, role_hr, pod, is_active, hr_synced_at)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
on conflict (email) do update
   set name = excluded.name, pa_name = excluded.pa_name, manager_email = excluded.manager_email,
       manager_name_raw = excluded.manager_name_raw, level = excluded.level, role_hr = excluded.role_hr,
       pod = excluded.pod, is_active = excluded.is_active, hr_synced_at = excluded.hr_synced_at
 where (t.name, t.pa_name, t.manager_email, t.manager_name_raw, t.level, t.role_hr, t.pod, t.is_active)
       is distinct from
       (excluded.name, excluded.pa_name, excluded.manager_email, excluded.manager_name_raw, excluded.level,
        excluded.role_hr, excluded.pod, excluded.is_active)
"""

_PERSON_DEACTIVATE = """
update worker.person set is_active = false, hr_synced_at = %s
 where email = any(%s) and is_active
"""

_ALIAS_UPSERT = """
insert into worker.owner_alias as t (alias, person_id, source, updated_at)
values (%s, %s, %s, %s)
on conflict (alias) do update
   set person_id = excluded.person_id, source = excluded.source, updated_at = excluded.updated_at
 where t.source <> 'manual'
   and (t.person_id, t.source) is distinct from (excluded.person_id, excluded.source)
"""

_LEADS_EXISTING = """
select lead_id, row_hash, lead_status, owner_name_raw, owner_person_id, manager_person_id,
       missing_since, missing_runs, removed_at, pod
  from worker.lead
"""

_LEAD_UPSERT = """
insert into worker.lead as t
       (lead_id, sf_record_id, owner_name_raw, owner_person_id, manager_person_id, pod, lead_status,
        status_bucket, stage, entry_date, sale_date, enrolled, prior_customer, l10x, n_attempts,
        n_connected, first_attempt_at, last_attempt_at, last_connected_at, followup_on, recontact_on,
        role_domain, experience_band, city, channel, course, laid_off, missing_since, missing_runs,
        removed_at, row_hash, synced_at)
values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, null, 0, null, %s, %s)
on conflict (lead_id) do update
   set sf_record_id = excluded.sf_record_id, owner_name_raw = excluded.owner_name_raw,
       owner_person_id = excluded.owner_person_id, manager_person_id = excluded.manager_person_id,
       pod = excluded.pod, lead_status = excluded.lead_status, status_bucket = excluded.status_bucket,
       stage = excluded.stage, entry_date = excluded.entry_date, sale_date = excluded.sale_date,
       enrolled = excluded.enrolled, prior_customer = excluded.prior_customer, l10x = excluded.l10x,
       n_attempts = excluded.n_attempts, n_connected = excluded.n_connected,
       first_attempt_at = excluded.first_attempt_at, last_attempt_at = excluded.last_attempt_at,
       last_connected_at = excluded.last_connected_at, followup_on = excluded.followup_on,
       recontact_on = excluded.recontact_on, role_domain = excluded.role_domain,
       experience_band = excluded.experience_band, city = excluded.city, channel = excluded.channel,
       course = excluded.course, laid_off = excluded.laid_off,
       missing_since = null, missing_runs = 0, removed_at = null,
       row_hash = excluded.row_hash, synced_at = excluded.synced_at
 where t.row_hash is distinct from excluded.row_hash
    or t.missing_since is not null or t.missing_runs <> 0 or t.removed_at is not null
    or (t.owner_person_id, t.manager_person_id, t.pod)
       is distinct from (excluded.owner_person_id, excluded.manager_person_id, excluded.pod)
"""

# a lead this run did not read: its owner, its manager (the owner's team manager) and, when the
# owner has a team pod (pod mode), its pod; with no team pod the pod is left as it is
_LEAD_OWNER_FIX = """
update worker.lead set owner_person_id = %s, manager_person_id = %s, pod = coalesce(%s::text, pod)
 where lead_id = %s
   and (owner_person_id, manager_person_id, pod)
       is distinct from (%s::bigint, %s::bigint, coalesce(%s::text, pod))
"""

# the teams: the lock first, then every person's team for the current switch
_LOCK_TEAMS = "select worker.lock_teams()"
_APPLY_PERSON_TEAMS = "select worker.apply_person_teams()"
_PERSON_TEAMS = "select person_id, team_manager_id, team_pod from worker.person"

_POD_MEMBERS = "select pa_key, pa_name, pod, pod_state, match_state, person_id from worker.pod_member"
_POD_PEOPLE = "select person_id, email, name, pa_name, is_active, mapped_pod, map_state from worker.person"
_POD_ALIASES = "select alias, person_id, source from worker.owner_alias"

_POD_MEMBER_UPSERT = """
insert into worker.pod_member as t (pa_key, pa_name, pod, pod_state, match_state, person_id, synced_at)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (pa_key) do update
   set pa_name = excluded.pa_name, pod = excluded.pod, pod_state = excluded.pod_state,
       match_state = excluded.match_state, person_id = excluded.person_id, synced_at = excluded.synced_at
 where (t.pa_name, t.pod, t.pod_state, t.match_state, t.person_id)
       is distinct from
       (excluded.pa_name, excluded.pod, excluded.pod_state, excluded.match_state, excluded.person_id)
"""

_POD_MEMBER_MATCH = """
update worker.pod_member set match_state = %s, person_id = %s
 where pa_key = %s and (match_state, person_id) is distinct from (%s::text, %s::bigint)
"""

_POD_MEMBER_DELETE = "delete from worker.pod_member where pa_key = any(%s)"

_PERSON_POD = """
update worker.person set mapped_pod = %s, map_state = %s
 where person_id = %s and (mapped_pod, map_state) is distinct from (%s::text, %s::text)
"""

_LEAD_PRESENT = """
update worker.lead set missing_since = null, missing_runs = 0, removed_at = null
 where lead_id = any(%s) and (missing_since is not null or missing_runs <> 0 or removed_at is not null)
"""

_LEAD_MISSING = """
update worker.lead set missing_since = coalesce(missing_since, %s), missing_runs = missing_runs + 1
 where lead_id = any(%s) and removed_at is null
"""

_LEAD_REMOVE = """
update worker.lead set removed_at = %s
 where lead_id = any(%s) and removed_at is null
"""

_EVENT_INSERT = """
insert into worker.activity_event
       (source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail)
values ('persona_hub', %s, %s, %s, %s, null, %s, %s)
on conflict (source, source_id) do nothing
"""

_INDIA_EXISTING = "select lead_id, in_working_set from worker.india_lead_id"

_INDIA_UPSERT = """
insert into worker.india_lead_id as t (lead_id, in_working_set, seen_at)
select u.lead_id, u.in_working_set, %s
  from unnest(%s::text[], %s::boolean[]) as u (lead_id, in_working_set)
on conflict (lead_id) do update
   set in_working_set = excluded.in_working_set, seen_at = excluded.seen_at
 where t.in_working_set is distinct from excluded.in_working_set
"""

_CALLS_EXISTING = """
select call_id, lead_id, pa_person_id, started_at, duration_ms, connected, connected_3min
  from worker.call where call_id = any(%s)
"""

_CALL_UPSERT = """
insert into worker.call as t
       (call_id, lead_id, pa_person_id, started_at, duration_ms, connected, connected_3min)
values (%s, %s, %s, %s, %s, %s, %s)
on conflict (call_id) do update
   set lead_id = excluded.lead_id, pa_person_id = excluded.pa_person_id, started_at = excluded.started_at,
       duration_ms = excluded.duration_ms, connected = excluded.connected,
       connected_3min = excluded.connected_3min
 where (t.lead_id, t.pa_person_id, t.started_at, t.duration_ms, t.connected, t.connected_3min)
       is distinct from
       (excluded.lead_id, excluded.pa_person_id, excluded.started_at, excluded.duration_ms,
        excluded.connected,
        excluded.connected_3min)
"""

# design 7.7 (R-call): call_no is the rank by start time among the lead's STORED calls, recomputed
# when a call is added (with HUB_FACTS_CALLS_KEEP=talked, unanswered dials are not stored and not
# counted)
_CALL_NUMBERS = """
update worker.call c set call_no = r.n
  from (select x.call_id, row_number() over (partition by x.lead_id order by x.started_at, x.call_id) as n
          from worker.call x where x.lead_id = any(%s)) as r
 where c.call_id = r.call_id and c.call_no is distinct from r.n
"""

_ACTIVITY_EXISTING = """
select source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail
  from worker.activity_event
 where (source, source_id) in (select u.s, u.i from unnest(%s::text[], %s::text[]) as u (s, i))
"""

_ACTIVITY_UPSERT = """
insert into worker.activity_event as t
       (source, source_id, lead_id, occurred_at, kind, actor_person_id, title, detail)
values (%s, %s, %s, %s, %s, %s, %s, %s)
on conflict (source, source_id) do update
   set lead_id = excluded.lead_id, occurred_at = excluded.occurred_at, kind = excluded.kind,
       actor_person_id = excluded.actor_person_id, title = excluded.title, detail = excluded.detail
 where (t.lead_id, t.occurred_at, t.kind, t.actor_person_id, t.title, t.detail)
       is distinct from
       (excluded.lead_id, excluded.occurred_at, excluded.kind, excluded.actor_person_id, excluded.title,
        excluded.detail)
"""

_PENDING_LEAD_IDS = """
select distinct hubspot_id from worker.transcript_seen
 where state = 'pending_lead' and hubspot_id is not null
"""

# with retention on, only a transcript of a recent call may pull a lead in: a re-processed
# transcript of an old call must not bring a quiet lead back (its row closes after 48 hours)
_RECENT_PENDING_LEAD_IDS = """
select distinct hubspot_id from worker.transcript_seen
 where state = 'pending_lead' and hubspot_id is not null
   and (source_call_at is null or source_call_at >= now() - make_interval(days => %s))
"""


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


@dataclass
class _Snapshot:
    people: list[PersonRow]
    leads: list[LeadRow]
    india_ids: set[str]
    calls: list[CallRow]
    activity: list[ActivityRow]
    # HUB_FACTS_DIALS=on: the rows the source handed over with `kept` false (no call row)
    dials: list[CallRow] = field(default_factory=list)


def _split_kept(rows: list[CallRow], dials: bool) -> tuple[list[CallRow], list[CallRow]]:
    """(calls, dials): with the dials on, the rows the keep rule keeps and the others; with the
    dials off every row handed over is a call, exactly as before."""
    if not dials:
        return rows, []
    return [r for r in rows if r.kept], [r for r in rows if not r.kept]


def _trim_calls(rows: Iterable[CallRow]) -> list[CallRow]:
    return [replace(c, call_id=(c.call_id or "").strip(), lead_id=(c.lead_id or "").strip()) for c in rows]


def _trim_ids(snap: _Snapshot) -> _Snapshot:
    """Ids are compared as text everywhere (design 4.1); surrounding spaces are not part of an id."""
    return _Snapshot(
        people=snap.people,
        leads=[replace(r, lead_id=(r.lead_id or "").strip()) for r in snap.leads],
        india_ids={(i or "").strip() for i in snap.india_ids},
        calls=_trim_calls(snap.calls),
        activity=[replace(a, lead_id=(a.lead_id or "").strip()) for a in snap.activity],
        dials=_trim_calls(snap.dials),
    )


def _chunks(seq: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for i in range(0, len(seq), size):
        yield seq[i : i + size]


def _executemany(conn: psycopg.Connection, sql: str, rows: Sequence[Sequence[Any]], size: int) -> None:
    with conn.cursor() as cur:
        for chunk in _chunks(rows, size):
            cur.executemany(sql, chunk)


def _guard(name: str, rows: int, last: dict[str, Any], settings: FactsSettings, report: FactsReport) -> None:
    report.counts[f"{name}_read"] = rows
    previous = last.get("rows")
    if not isinstance(previous, int) or previous < settings.shrink_guard_min_rows:
        return
    if rows < previous * settings.shrink_guard_ratio:
        raise SourceShrank(
            f"{name}: the source returned {rows} rows against {previous} in the last good run "
            f"(below {settings.shrink_guard_ratio:.0%}); run refused, previous data kept"
        )


def run_facts_sync(
    conn: psycopg.Connection,
    source: FactsSource,
    status_map: StatusMap,
    settings: FactsSettings | None = None,
    *,
    now: datetime | None = None,
    timeouts: Timeouts | None = None,
    allow_shrink: bool = False,
    pull_ids: Iterable[str] = (),
    beat: Callable[[], None] | Beater | None = None,
) -> FactsReport:
    """One facts run. Returns the report of a successful run; on failure the run is logged as
    failed in `sync_run` and the exception is raised again (the caller decides on retries with
    `hub_worker.db.is_transient`). `allow_shrink` lets an operator accept a smaller source once.

    `pull_ids`: lead ids an operator asks to have looked up directly in this run, exactly like the
    ids a pending transcript names (`analysis_import pull-leads`): only those in this run's India
    id list, outside the working set, not yet stored and not erased are looked up. Empty (the
    ordinary run): nothing changes, not even the counts.

    `beat`: the loop's heartbeat (`ctx.beat`), called between the run's stages and, while a stage
    waits on the source or the database, at least every 20 s (`sync.beat`). `allow_shrink` also
    accepts a shrunken pod mapping once."""
    settings = settings or FactsSettings()
    beater = as_beater(beat)
    asked = {(i or "").strip() for i in pull_ids} - {""}
    write_timeouts = timeouts or Timeouts(
        statement_ms=300_000, lock_ms=30_000, idle_in_transaction_ms=600_000
    )

    with transaction(conn, DEFAULT_TIMEOUTS):
        run_id = bookkeeping.start_run(conn, LANE)
        db_now = conn.execute("select now()").fetchone()[0]  # type: ignore[index]
        states = {
            name: bookkeeping.get_state(conn, LANE, name)
            for name in ("people", "leads", "india_ids", "calls", "activity")
        }
        suppressed = {r[0] for r in conn.execute("select lead_id from worker.erasure_suppression").fetchall()}
    now = now or db_now
    report = FactsReport(run_id=run_id)

    try:
        _aware(now, "now")
        calls_since = states["calls"].watermark - settings.overlap if states["calls"].watermark else None
        activity_since = (
            states["activity"].watermark - settings.overlap if states["activity"].watermark else None
        )
        with_dials = dials_on(source)
        with beater.stage("facts source read"):
            # the window the calls read covers: its stored dials are replaced by what the read returns
            window = source.calls_window(calls_since) if with_dials else None
            people_read = source.people()
            pod_read, pod_error = _read_pods(source)
            leads_read, india_read = source.leads(), source.india_lead_ids()
            calls_read = source.calls(calls_since)
            window_moved = False
            if window is not None:
                # with no calls watermark the window starts from the source's clock (its working-set
                # start); asked again after the read, a different answer means the day turned during
                # the read, so which of the two the read used is not known: this run only adds dials
                after = source.calls_window(calls_since)
                if after != window:
                    window_moved = True
                    window = (min(window[0], after[0]), None if None in (window[1], after[1]) else window[1])
            activity_read = source.activity(activity_since)
        beater()
        kept_calls, unkept = _split_kept(calls_read, with_dials)
        snap = _trim_ids(
            _Snapshot(
                people=people_read,
                leads=leads_read,
                india_ids=india_read,
                calls=kept_calls,
                activity=activity_read,
                dials=unkept,
            )
        )
        people, rejected_people, ambiguous_names = normalise_people(snap.people)
        report.counts["people_rejected"] = rejected_people
        leads, collapsed = dedupe_leads(r for r in snap.leads if r.lead_id not in suppressed)
        report.counts["leads_deduped"] = collapsed
        india_ids = {i for i in snap.india_ids if _LEAD_ID_RE.fullmatch(i or "") and i not in suppressed}
        report.counts["india_ids_rejected"] = len(snap.india_ids) - len(india_ids)
        if not allow_shrink:
            _guard("people", len(people), states["people"].detail, settings, report)
            _guard("leads", len(leads), states["leads"].detail, settings, report)
            _guard("india_ids", len(india_ids), states["india_ids"].detail, settings, report)
        else:
            report.counts.update(
                people_read=len(people), leads_read=len(leads), india_ids_read=len(india_ids)
            )

        # Leads outside the working set that need a direct lookup: India leads named by a pending
        # transcript (or asked for by an operator, `pull_ids`), and leads about to be removed (the
        # lookup must confirm they are gone).
        working = {r.lead_id for r in leads if _LEAD_ID_RE.fullmatch(r.lead_id)}
        retention = settings.retention
        beater()
        with transaction(conn, DEFAULT_TIMEOUTS):
            existing_rows = conn.execute(
                "select lead_id, missing_runs, removed_at from worker.lead"
            ).fetchall()
            pending = {r[0] for r in conn.execute(_PENDING_LEAD_IDS).fetchall()}
            if retention.counting:
                recent = {
                    r[0] for r in conn.execute(_RECENT_PENDING_LEAD_IDS, [retention.quiet_days]).fetchall()
                }
                report.counts[_rkey("pending_pull_too_old", retention)] = len(pending - recent)
                if retention.on:
                    pending = recent
            existing_ids = {r[0] for r in existing_rows}
            # the leads not stored that the nightly step removed before (worker.retire_leads), read
            # in every mode: a removed lead must come back with its old calls even after the mode
            # is switched back to off (no records: nothing changes)
            not_stored = (working | pending | asked) - existing_ids
            retired = _retired_among(conn, not_stored)

        # Keep only working leads (hub_worker.retention): a row of the leads read that is not stored
        # yet is written only when the rule says it is working, it would be written enrolled, or a
        # pending transcript (or `pull_ids`) names it. A lead the nightly step removed before, or
        # whose activity is older than the calls window, needs its whole call history first: it is
        # written only in a run whose direct calls lookup covered it (at most return_run_max a
        # run, named leads first, then the most recently active); the rest qualify again in the
        # next run, because they are still not stored. A lead named but not in the read is pulled
        # with its whole history as before. With dry_run all of this is only counted and every
        # write is the same as with the mode off, except for removed leads: in every mode a lead
        # with a removal record is written only with its whole call history (same cap, named
        # leads first, then by id), and its record is cleared then.
        history_wanted: list[str] = []
        leads_read_n = len(leads)  # the shrink guard's state stays the count read, filter or not
        if retention.counting:
            leads, skipped, history_wanted = retention_filter(
                leads,
                existing_ids,
                pending | asked,
                retired,
                now.astimezone(IST).date(),
                window[0] if window is not None else source.calls_window(calls_since)[0],
                _latest_calls(snap.calls),
                retention,
                status_map,
                apply=retention.on,
            )
            report.counts[_rkey("leads_skipped_not_working", retention)] = len(skipped)
            if retention.dry_run:
                report.counts["leads_returning_dry"] = len(history_wanted)
        if not retention.on:
            named = pending | asked
            history_wanted = sorted(working & retired, key=lambda i: (i not in named, i))
        if retention.on or history_wanted:
            report.counts["leads_returning_retired"] = len(set(history_wanted) & retired)
        history_ask = set(history_wanted[: retention.return_run_max])
        deferred = set(history_wanted[retention.return_run_max :])
        to_pull = sorted(((pending | asked) & india_ids) - working - existing_ids - suppressed)
        to_confirm = sorted(
            lead_id
            for lead_id, runs, removed in existing_rows
            if removed is None
            and lead_id not in working
            and lead_id not in india_ids
            and runs + 1 >= settings.missing_runs_to_remove
        )
        with beater.stage("facts lookups"):
            wanted = to_pull + to_confirm
            looked_up = (
                [replace(r, lead_id=(r.lead_id or "").strip()) for r in source.lookup_leads(wanted)]
                if wanted
                else []
            )
            found = {r.lead_id for r in looked_up}
        # A lead the direct lookup finds is present in the view (so an India lead), even when the
        # full read missed it; it is refreshed from the looked-up row and never counted missing.
        pulled_rows, _ = dedupe_leads(
            r for r in looked_up if r.lead_id not in suppressed and _LEAD_ID_RE.fullmatch(r.lead_id)
        )
        pulled_ids = {r.lead_id for r in pulled_rows}
        india_ids |= pulled_ids
        with beater.stage("facts lookups"):
            pulled_read, covered = _lookup_history(source, pulled_ids, history_ask, report)
        pulled_calls, pulled_dials = _split_kept(pulled_read, with_dials)
        confirmed_gone = set(to_confirm) - found
        deferred |= history_ask - covered
        if deferred:
            leads = [r for r in leads if r.lead_id not in deferred]
        if retention.on or history_wanted:
            report.counts["history_lookups"] = len(covered)
            report.counts["leads_return_deferred"] = len(deferred)
        # the leads whose whole call history this run read (their dials window is all time)
        whole_line = pulled_ids | covered

        mapper = StatusMapper(status_map)
        beater()
        with beater.stage("facts write"), transaction(conn, write_timeouts):
            # the teams lock first, before any person or lead row: an admin team change never
            # runs beside this transaction (admins only try the lock)
            conn.execute(_LOCK_TEAMS)
            person_ids = _write_people(conn, people, now, settings, report)
            owner_of = _write_aliases(conn, people, person_ids, ambiguous_names, now, settings, report)
            pod_detail = None
            if pod_read is not None or pod_error is not None:
                pod_detail = _write_pods(
                    conn, pod_read, pod_error, _pod_labels(source), now, settings, allow_shrink, report
                )
            else:
                report.pods["pod_map_status"] = "off"
                # the key was removed after a mapping was read: say so (the stored mapping and the
                # people's places stay as they are); never read before, nothing is written
                prev = bookkeeping.get_state(conn, LANE, POD_STATE).detail
                if prev:
                    pod_detail = {**prev, "status": "off", "reason": None}
            # every person's team for the current switch (HR mode: today's HR manager, no pod)
            teams = conn.execute(_APPLY_PERSON_TEAMS).fetchone()[0]  # type: ignore[index]
            teams = teams if isinstance(teams, dict) else {}
            team_source = teams.get("team_source") if teams.get("team_source") in ("hr", "pod") else "hr"
            report.pods["team_source"] = team_source
            report.counts["teams_people_changed"] = int(teams.get("people_changed") or 0)
            if pod_detail is not None:
                bookkeeping.put_state(
                    conn, LANE, POD_STATE, watermark=None, detail={**pod_detail, "team_source": team_source}
                )
                if report.pods["pod_map_status"] != "off":
                    _log_pods(run_id, report)
            # a lead's manager is its owner's team manager; its pod the owner's team pod, if any
            manager_of: dict[int, int | None] = {}
            team_pod_of: dict[int, str] = {}
            for pid, manager, team_pod in conn.execute(_PERSON_TEAMS).fetchall():
                manager_of[pid] = manager
                if team_pod:
                    team_pod_of[pid] = team_pod

            lead_ids_now = _write_leads(
                conn,
                leads + [r for r in pulled_rows if r.lead_id not in working],
                working | pulled_ids,
                india_ids,
                confirmed_gone,
                owner_of,
                manager_of,
                mapper,
                run_id,
                now,
                settings,
                report,
                team_pod_of=team_pod_of,
            )
            report.counts["leads_pulled"] = len(pulled_ids - working)
            if asked:
                report.counts["leads_pull_asked"] = len(asked)
                report.counts["leads_pull_looked_up"] = len(asked.intersection(to_pull))
                report.counts["leads_pull_found"] = len(asked.intersection(to_pull) & pulled_ids)
            # with retention on, only the ids of leads stored after this write are kept (the
            # nightly worker.prune_india_ids clears the rest); dry_run only counts them
            if retention.counting:
                report.counts[_rkey("india_ids_not_stored", retention)] = len(india_ids - lead_ids_now)
            _write_india_ids(
                conn, india_ids & lead_ids_now if retention.on else india_ids, working, now, settings, report
            )
            # a lead stored again has its whole call history now: its removal record goes (with
            # the mode on every newly stored lead is cleared; otherwise only those with a record);
            # a lead removed WITH its analysis keeps its record, marked pending: the restore after
            # this run puts the analysis back and resolves the record
            back = (lead_ids_now - existing_ids) if retention.on else (retired & lead_ids_now)
            if back & retired:
                pending_restores = _mark_restore_pending(conn, back & retired)
                if pending_restores:
                    report.counts["restore_marked_pending"] = pending_restores
            if retention.on or back:
                report.counts["retired_cleared"] = _clear_retired(conn, back)
            _write_calls(
                conn,
                list(snap.calls) + pulled_calls,
                lead_ids_now,
                suppressed,
                person_ids,
                owner_of,
                settings,
                report,
            )
            if with_dials:
                assert window is not None
                _write_dials(
                    conn,
                    snap.dials + pulled_dials,
                    window,
                    whole_line,
                    lead_ids_now,
                    india_ids,
                    suppressed,
                    person_ids,
                    owner_of,
                    settings,
                    now,
                    report,
                    read=len(calls_read) + len(pulled_read),
                    insert_only=window_moved,
                )
            else:
                _dials_off(conn)
            _write_activity(
                conn, snap.activity, lead_ids_now, suppressed, person_ids, owner_of, settings, report
            )

            unknown = mapper.unknown_report()
            report.unknown_statuses = unknown[:20]
            report.counts["unknown_statuses"] = sum(n for _, n in unknown)
            for name, n in (("people", len(people)), ("leads", leads_read_n), ("india_ids", len(india_ids))):
                bookkeeping.put_state(conn, LANE, name, watermark=None, detail={"rows": n})
            call_stamps = [c.started_at for c in snap.calls if c.started_at is not None]
            if call_stamps:
                bookkeeping.put_state(conn, LANE, "calls", watermark=max(call_stamps), detail={})
            activity_stamps = [a.row_added_at for a in snap.activity if a.row_added_at is not None]
            if activity_stamps:
                bookkeeping.put_state(conn, LANE, "activity", watermark=max(activity_stamps), detail={})
            # the database-size watch, after this run's writes (a savepoint: never fails the run)
            report.db_size = db_size.measure_and_record(conn, settings.size_watch, now=db_now)
            report.ok = True
            report.bq = source_query_stats(source)
            bookkeeping.finish_run(conn, run_id, ok=True, rows=_run_rows(report))
    except BaseException as exc:
        report.ok = False
        report.error = bookkeeping.describe_exception(exc)
        report.bq = source_query_stats(source) or report.bq
        try:
            with transaction(conn, DEFAULT_TIMEOUTS):
                bookkeeping.finish_run(conn, run_id, ok=False, rows=_run_rows(report), error=report.error)
        except Exception:
            log.error("facts run %d failed and could not be recorded as failed", run_id)
        log.error("facts run %d failed: %s", run_id, report.error)
        raise
    log.info("facts run %d ok: %d rows written", run_id, report.rows_written)
    return report


def _run_rows(report: FactsReport) -> dict[str, Any]:
    rows: dict[str, Any] = dict(sorted(report.counts.items()))
    rows.update(sorted(report.pods.items()))
    if report.unknown_statuses:
        rows["unknown_status_values"] = [[s, n] for s, n in report.unknown_statuses]
    if report.bq:
        rows["bq"] = report.bq
    if report.db_size:
        rows["db_size"] = {k: report.db_size[k] for k in _RUN_SIZE_KEYS if k in report.db_size}
    return rows


# what of the size measurement goes into the run's sync_run row (the cause of growth included)
_RUN_SIZE_KEYS = ("size_mb", "limit_mb", "pct", "level", "largest", "error")


def source_query_stats(source: FactsSource) -> dict[str, Any] | None:
    """The queries and bytes the source reports for this run (design 4.2: `sync_run` records the
    bytes scanned), or None for a source that does not report them. Never fails the run."""
    take = getattr(source, "query_stats", None)
    if not callable(take):
        return None
    try:
        stats = take()
    except Exception:
        log.warning("facts source: could not read its query statistics")
        return None
    return stats if isinstance(stats, dict) else None


# ---------------------------------------------------------------------------
# Writers (all inside the run's transaction)
# ---------------------------------------------------------------------------


def _write_people(
    conn: psycopg.Connection,
    people: list[_Person],
    now: datetime,
    settings: FactsSettings,
    report: FactsReport,
) -> dict[str, int]:
    existing = {r[0]: tuple(r[1:]) for r in conn.execute(_PEOPLE_EXISTING).fetchall()}
    changed = [p for p in people if existing.get(p.email) != p.values()]
    report.counts["people_inserted"] = sum(1 for p in changed if p.email not in existing)
    report.counts["people_updated"] = sum(1 for p in changed if p.email in existing)
    _executemany(conn, _PERSON_UPSERT, [(p.email, *p.values(), now) for p in changed], settings.batch_size)
    in_hr = {p.email for p in people}
    leavers = sorted(email for email, values in existing.items() if email not in in_hr and values[-1])
    if leavers:
        conn.execute(_PERSON_DEACTIVATE, [now, leavers])
    report.counts["people_deactivated"] = len(leavers)
    return dict(conn.execute("select email, person_id from worker.person").fetchall())


def _write_aliases(
    conn: psycopg.Connection,
    people: list[_Person],
    person_ids: dict[str, int],
    ambiguous: set[str],
    now: datetime,
    settings: FactsSettings,
    report: FactsReport,
) -> dict[str, int | None]:
    """Keep hr_name and pa_name aliases in step with HR, never touching manual ones, and return
    the owner lookup: alias key -> person id (None when ambiguous)."""
    existing = {
        r[0]: (r[1], r[2])
        for r in conn.execute("select alias, person_id, source from worker.owner_alias").fetchall()
    }
    wanted: dict[str, tuple[int, str]] = {}
    for person in people:
        pid = person_ids[person.email]
        for text, source in ((person.name, "hr_name"), (person.pa_name, "pa_name")):
            key = alias_key(text)
            if key is None or key in ambiguous or text is None:
                continue
            alias = " ".join(text.split())
            if alias not in wanted or source == "hr_name":
                wanted[alias] = (pid, source)
    writes = [
        (alias, pid, source, now)
        for alias, (pid, source) in sorted(wanted.items())
        if alias not in existing or (existing[alias][1] != "manual" and existing[alias] != (pid, source))
    ]
    _executemany(conn, _ALIAS_UPSERT, writes, settings.batch_size)
    report.counts["aliases_written"] = len(writes)
    return owner_lookup(conn, ambiguous)


def owner_lookup(
    conn: psycopg.Connection, ambiguous: set[str] | frozenset[str] = frozenset()
) -> dict[str, int | None]:
    """Alias key -> person id from the stored aliases (None when two people share it, or the
    name is in `ambiguous`); an admin's manual alias wins."""
    by_key: dict[str, set[int]] = defaultdict(set)
    manual: dict[str, set[int]] = defaultdict(set)
    for alias, pid, source in conn.execute(
        "select alias, person_id, source from worker.owner_alias"
    ).fetchall():
        key = alias_key(alias)
        if key is None:
            continue
        by_key[key].add(pid)
        if source == "manual":
            manual[key].add(pid)
    owner_of: dict[str, int | None] = {}
    for key, pids in by_key.items():
        if len(manual.get(key, ())) == 1:
            owner_of[key] = next(iter(manual[key]))  # an admin's mapping wins
        elif len(pids) == 1 and key not in ambiguous:
            owner_of[key] = next(iter(pids))
        else:
            owner_of[key] = None
    return owner_of


def stored_owner_lookup(conn: psycopg.Connection) -> dict[str, int | None]:
    """The owner lookup for a writer that reads no HR snapshot (the dials load, sync.dials_load):
    `owner_lookup` with the names two people share found the way the facts run finds them
    (`name_owners`, `shared_names`), over the HR copy the facts runs keep (`worker.person`). One
    difference is left: that copy also keeps people who have since left HR's list, so a name they
    share with someone still there is ambiguous here (advisor not known), never someone else's."""
    rows = conn.execute("select email, name, pa_name from worker.person").fetchall()
    return owner_lookup(conn, shared_names(name_owners((r[0], r[1], r[2]) for r in rows)))


def _resolve_owner(
    owner_name: str | None,
    owner_of: dict[str, int | None],
    manager_of: dict[int, int | None],
    team_pod_of: dict[int, str] | None = None,
) -> tuple[int | None, int | None, str | None]:
    """(owner, the owner's team manager, the owner's team pod or None)."""
    owner = owner_of.get(alias_key(owner_name) or "")
    if owner is None:
        return None, None, None
    return owner, manager_of.get(owner), (team_pod_of or {}).get(owner)


def _lead_values(
    row: LeadRow,
    owner_of: dict[str, int | None],
    manager_of: dict[int, int | None],
    mapper: StatusMapper,
    team_pod_of: dict[int, str] | None = None,
) -> dict[str, Any]:
    for name in ("cycle_created_at", "first_attempt_at", "last_attempt_at", "last_connected_at"):
        _aware(getattr(row, name), f"lead {name}")
    enrolled = row.sale_date is not None
    status = _clip(row.lead_status, 200)
    result = mapper.classify(status, enrolled)
    owner_raw = _clip(row.owner_name, 200)
    owner, manager, team_pod = _resolve_owner(owner_raw, owner_of, manager_of, team_pod_of)
    sf_id = (row.sf_record_id or "").strip()
    return {
        "sf_record_id": sf_id if _SF_ID_RE.fullmatch(sf_id) else None,
        "owner_name_raw": owner_raw,
        "owner_person_id": owner,
        "manager_person_id": manager,
        # the owner's team pod (pod mode), else the CRM row's pod (HR mode: always the CRM pod)
        "pod": team_pod or _clip(row.pod, 100),
        "lead_status": status,
        "status_bucket": result.bucket,
        "stage": result.stage,
        "entry_date": row.entry_date,
        "sale_date": row.sale_date,
        "enrolled": enrolled,
        "prior_customer": bool(row.prior_customer),
        "l10x": bool(row.l10x),
        "n_attempts": max(int(row.n_attempts or 0), 0),
        "n_connected": max(int(row.n_connected or 0), 0),
        "first_attempt_at": row.first_attempt_at,
        "last_attempt_at": row.last_attempt_at,
        "last_connected_at": row.last_connected_at,
        "followup_on": row.followup_on,
        "recontact_on": row.recontact_on,
        "role_domain": _clip(row.role_domain, 200),
        "experience_band": _clip(row.experience_band, 100),
        "city": _clip(row.city, 200),
        "channel": _clip(row.channel, 200),
        "course": _clip(row.course, 200),
        "laid_off": bool(row.laid_off),
    }


def _write_leads(
    conn: psycopg.Connection,
    rows: list[LeadRow],
    present_rows: set[str],
    india_ids: set[str],
    confirmed_gone: set[str],
    owner_of: dict[str, int | None],
    manager_of: dict[int, int | None],
    mapper: StatusMapper,
    run_id: int,
    now: datetime,
    settings: FactsSettings,
    report: FactsReport,
    *,
    team_pod_of: dict[int, str] | None = None,
) -> set[str]:
    """Upsert the given lead rows; mark the rest present, missing or removed. Returns every lead
    id in the table afterwards. `manager_of` and `team_pod_of`: each person's team manager and
    team pod (`worker.apply_person_teams`)."""
    existing = {r[0]: r[1:] for r in conn.execute(_LEADS_EXISTING).fetchall()}
    writes, events = [], []
    rejected = team_repairs = 0
    for row in rows:
        lead_id = (row.lead_id or "").strip()
        if not _LEAD_ID_RE.fullmatch(lead_id):
            rejected += 1
            continue
        values = _lead_values(row, owner_of, manager_of, mapper, team_pod_of)
        row_hash = lead_row_hash(values)
        old = existing.get(lead_id)
        if old is not None:
            old_hash, old_status, old_owner, old_owner_id, old_manager = old[:5]
            missing_since, missing_runs, removed_at, old_pod = old[5:]
            # the hash describes the row as this worker last wrote it; an admin's team apply (or the
            # team trigger) changes the manager without it, so the stored owner, manager and pod are
            # compared too: a lead they differ on is written again (no extra query: `old` is loaded)
            team_same = (old_owner_id, old_manager, old_pod) == (
                values["owner_person_id"], values["manager_person_id"], values["pod"]
            )
            if old_hash == row_hash and missing_since is None and missing_runs == 0 and removed_at is None:
                if team_same:
                    continue
                team_repairs += 1
            if old_status != values["lead_status"]:
                events.append(
                    (
                        f"status_change:{run_id}:{lead_id}",
                        lead_id,
                        now,
                        "status_change",
                        "Status changed",
                        Jsonb({"from": old_status, "to": values["lead_status"]}),
                    )
                )
            if old_owner != values["owner_name_raw"]:
                events.append(
                    (
                        f"owner_change:{run_id}:{lead_id}",
                        lead_id,
                        now,
                        "owner_change",
                        "Owner changed",
                        Jsonb(
                            {
                                "from": old_owner,
                                "to": values["owner_name_raw"],
                                "from_person_id": old_owner_id,
                                "to_person_id": values["owner_person_id"],
                            }
                        ),
                    )
                )
        writes.append((lead_id, *(values[c] for c in LEAD_FACT_COLUMNS), row_hash, now))
    report.counts["leads_rejected"] = rejected
    report.counts["leads_inserted"] = sum(1 for w in writes if w[0] not in existing)
    report.counts["leads_updated"] = sum(1 for w in writes if w[0] in existing)
    report.counts["leads_unchanged"] = len(rows) - rejected - len(writes)
    # leads written only because their stored owner, manager or pod was not this run's
    report.counts["leads_team_repaired"] = team_repairs
    _executemany(conn, _LEAD_UPSERT, writes, settings.batch_size)
    _executemany(conn, _EVENT_INSERT, events, settings.batch_size)
    report.counts["status_change_events_written"] = sum(1 for e in events if e[3] == "status_change")
    report.counts["owner_change_events_written"] = sum(1 for e in events if e[3] == "owner_change")

    # Leads not refreshed by this run.
    present, missing, owner_fixes = [], [], []
    for lead_id, old in existing.items():
        _, _, owner_raw, owner_id, manager_id, missing_since, runs, removed_at, pod = old
        if lead_id in present_rows:
            continue
        if lead_id in india_ids:
            if missing_since is not None or runs != 0 or removed_at is not None:
                present.append(lead_id)
        elif removed_at is None:
            missing.append(lead_id)
        if removed_at is None or lead_id in india_ids:
            owner, manager, team_pod = _resolve_owner(owner_raw, owner_of, manager_of, team_pod_of)
            if (owner, manager) != (owner_id, manager_id) or (team_pod is not None and team_pod != pod):
                owner_fixes.append((owner, manager, team_pod, lead_id, owner, manager, team_pod))
    if present:
        conn.execute(_LEAD_PRESENT, [present])
    if missing:
        conn.execute(_LEAD_MISSING, [now, missing])
        gone = [
            lead_id
            for lead_id in missing
            if existing[lead_id][6] + 1 >= settings.missing_runs_to_remove and lead_id in confirmed_gone
        ]
        if gone:
            conn.execute(_LEAD_REMOVE, [now, gone])
        report.counts["leads_removed"] = len(gone)
    _executemany(conn, _LEAD_OWNER_FIX, owner_fixes, settings.batch_size)
    report.counts["leads_marked_present"] = len(present)
    report.counts["leads_missing"] = len(missing)
    report.counts["lead_owners_updated"] = len(owner_fixes)
    return set(existing) | {w[0] for w in writes}


def _read_pods(source: FactsSource) -> tuple[list[PodMapRow] | None, str | None]:
    """The pod mapping read: (rows, None); (None, None) when not configured; (None,
    reason) when the read failed, the reason a code (the error's class name)."""
    try:
        return read_pod_mapping(source), None
    except PodMappingUnavailable as exc:
        reason = _REASON_RE.sub("_", str(exc) or type(exc).__name__)[:80] or "PodMappingUnavailable"
        return None, reason


def _pod_labels(source: FactsSource) -> tuple[str | None, list[str]]:
    """The managers' pod and the pods with no leader (sources.json), copied to the mapping's
    sync_state so the database can make its leader proposals."""
    take = getattr(source, "pod_mapping_labels", None)
    if not callable(take):
        return None, []
    managers, no_leader = take()
    return managers, list(no_leader)


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _write_pods(
    conn: psycopg.Connection,
    rows: list[PodMapRow] | None,
    error: str | None,
    labels: tuple[str | None, list[str]],
    now: datetime,
    settings: FactsSettings,
    allow_shrink: bool,
    report: FactsReport,
) -> dict[str, Any]:
    """Judge the read, store the mapping (an `ok` verdict only) and every person's place, under a
    savepoint: a failure here is counted and logged, the mapping stored before stays, and the run
    goes on. Returns the detail for sync_state facts / pod_mapping (without `team_source`)."""
    prev = bookkeeping.get_state(conn, LANE, POD_STATE).detail
    good_with_pod = _count(prev.get("good_with_pod"))
    fresh: list[podmod.MemberRow] | None = None
    read_counts: Counter[str] | None = None
    if error is not None:
        status, reason = "error", error
    else:
        fresh, read_counts = podmod.normalise_mapping(rows or [])
        status, reason = podmod.mapping_verdict(fresh, good_with_pod, settings, allow_shrink)
    try:
        with conn.transaction():  # a savepoint inside the run's transaction
            stored_counts = _store_pods(conn, fresh if status == "ok" else None, now, settings, report)
    except Exception as exc:
        if conn.info.transaction_status != TransactionStatus.INTRANS:
            raise  # the connection itself failed: the run fails as any other
        status, reason = "error", _REASON_RE.sub("_", f"write_{type(exc).__name__}")[:80]
        stored_counts = Counter()
        log.warning("facts run: the pod mapping could not be stored (%s); the stored one stays", reason)
    ok = status == "ok"
    shown = read_counts if read_counts is not None else Counter(
        {k: _count(prev.get(k)) for k in ("spellings", "with_pod", "empty", "conflicts", "labels")}
    )
    report.pods["pod_map_status"] = status
    report.pods["pod_map_reason"] = reason
    for key in ("spellings", "with_pod", "empty", "conflicts", "labels", "rejected"):
        report.counts[f"pod_map_{key}"] = int((read_counts or Counter()).get(key, 0))
    report.counts.update(stored_counts)
    managers, no_leader = labels
    return {
        "status": status,
        "reason": reason,
        "read_at": _jsonable(now),
        "last_good_at": _jsonable(now) if ok else prev.get("last_good_at"),
        "spellings": shown["spellings"],
        "with_pod": shown["with_pod"],
        "empty": shown["empty"],
        "conflicts": shown["conflicts"],
        "labels": shown["labels"],
        "good_with_pod": shown["with_pod"] if ok else good_with_pod,
        "managers_pod": managers,
        "no_leader_pods": no_leader,
    }


def _store_pods(
    conn: psycopg.Connection,
    fresh: list[podmod.MemberRow] | None,
    now: datetime,
    settings: FactsSettings,
    report: FactsReport,
) -> Counter[str]:
    """`fresh` (an ok read) replaces the stored mapping; None keeps it and only refreshes how each
    spelling matches (new HR people, new aliases). Then every person's place: written only once
    some mapping is stored (before that every person stays `not_loaded`)."""
    stored = {r[0]: tuple(r[1:]) for r in conn.execute(_POD_MEMBERS).fetchall()}
    if fresh is not None:
        members = fresh
    else:
        members = [podmod.MemberRow(k, v[0], v[1], v[2]) for k, v in sorted(stored.items())]
    people_rows = conn.execute(_POD_PEOPLE).fetchall()
    persons = [podmod.PersonInfo(r[0], r[1], r[2], r[3], bool(r[4])) for r in people_rows]
    aliases = [podmod.AliasInfo(r[0], r[1], r[2]) for r in conn.execute(_POD_ALIASES).fetchall()]
    result = podmod.match_people(members, persons, aliases)
    counts: Counter[str] = Counter(result.counts)
    deleted = 0
    if fresh is not None:
        gone = sorted(set(stored) - {m.pa_key for m in members})
        for chunk in _chunks(gone, settings.batch_size):
            conn.execute(_POD_MEMBER_DELETE, [list(chunk)])
        deleted = len(gone)
        writes = []
        for m in members:
            match, pid = result.members[m.pa_key]
            values = (m.pa_name, m.pod, m.pod_state, match, pid)
            if stored.get(m.pa_key) != values:
                writes.append((m.pa_key, *values, now))
        _executemany(conn, _POD_MEMBER_UPSERT, writes, settings.batch_size)
    else:
        writes = [
            (match, pid, key, match, pid)
            for key, (match, pid) in sorted(result.members.items())
            if stored[key][3:5] != (match, pid)
        ]
        _executemany(conn, _POD_MEMBER_MATCH, writes, settings.batch_size)
    counts["pod_members_written"] = len(writes)
    counts["pod_members_deleted"] = deleted
    if members:
        changed = [
            (pod, state, r[0], pod, state)
            for r in people_rows
            for pod, state in [result.people[r[0]]]
            if (r[5], r[6]) != (pod, state)
        ]
        _executemany(conn, _PERSON_POD, changed, settings.batch_size)
        counts["people_pod_updated"] = len(changed)
    else:
        # no mapping stored yet: every person stays not_loaded, so nobody is counted as unplaced
        counts.update({name: 0 for name in podmod.COUNT_NAMES})
        counts["people_pod_updated"] = 0
    return counts


def _log_pods(run_id: int, report: FactsReport) -> None:
    """One line per run, counts and codes only; a held or failed read adds a warning."""
    c, t = report.counts, report.pods
    placed = c["active_by_pa_name"] + c["active_by_alias"]
    unplaced = c["active_no_row"] + c["active_empty_pod"] + c["active_conflict"] + c["active_ambiguous"]
    log.info(
        "facts run %d: pod mapping %s: %d names, %d with a pod, %d pods; active people placed %d, "
        "not placed %d; teams from %s, %d people changed team",
        run_id, t.get("pod_map_status"), c["pod_map_spellings"], c["pod_map_with_pod"], c["pod_map_labels"],
        placed, unplaced, t.get("team_source"), c["teams_people_changed"],
    )  # fmt: skip
    if t.get("pod_map_status") == "held":
        log.warning(
            "facts run %d: pod mapping held (%s): %d names with a pod read; the last good mapping stays",
            run_id, t.get("pod_map_reason"), c["pod_map_with_pod"],
        )  # fmt: skip
    elif t.get("pod_map_status") == "error":
        log.warning(
            "facts run %d: pod mapping not read (%s); the last good mapping stays",
            run_id,
            t.get("pod_map_reason"),
        )


def _write_india_ids(
    conn: psycopg.Connection,
    india_ids: set[str],
    working: set[str],
    now: datetime,
    settings: FactsSettings,
    report: FactsReport,
) -> None:
    """The India lead ids given (never deleted here). The caller passes every India id, or with
    retention on only those of stored leads (the nightly `worker.prune_india_ids` deletes the
    ids left without a lead). `in_working_set` follows this run's working set."""
    existing = dict(conn.execute(_INDIA_EXISTING).fetchall())
    wanted = {i: (i in working) for i in india_ids}
    for lead_id, flag in existing.items():
        if lead_id not in wanted and flag:
            wanted[lead_id] = False  # no longer in the view's working set; the id is kept
    writes = sorted((i, f) for i, f in wanted.items() if existing.get(i) is not f)
    for chunk in _chunks(writes, settings.batch_size):
        conn.execute(_INDIA_UPSERT, [now, [w[0] for w in chunk], [w[1] for w in chunk]])
    report.counts["india_ids_inserted"] = sum(1 for i, _ in writes if i not in existing)
    report.counts["india_ids_updated"] = sum(1 for i, _ in writes if i in existing)


def _person_for(
    email: str | None, name: str | None, person_ids: dict[str, int], owner_of: dict[str, int | None]
) -> int | None:
    if email:
        pid = person_ids.get(email.strip().lower())
        if pid is not None:
            return pid
    return owner_of.get(alias_key(name) or "")


def _write_calls(
    conn: psycopg.Connection,
    rows: list[CallRow],
    lead_ids: set[str],
    suppressed: set[str],
    person_ids: dict[str, int],
    owner_of: dict[str, int | None],
    settings: FactsSettings,
    report: FactsReport,
) -> set[str]:
    """Write the calls; returns the lead ids whose calls changed (their `call_no` recomputed)."""
    valid, rejected, unknown_lead = [], 0, 0
    for row in rows:
        _aware(row.started_at, "call started_at")
        if row.started_at is None or not _CALL_ID_RE.fullmatch(row.call_id or ""):
            rejected += 1
        elif row.lead_id in suppressed or row.lead_id not in lead_ids:
            unknown_lead += 1
        else:
            valid.append(row)
    calls, collapsed = dedupe_calls(valid)
    report.counts.update(
        calls_read=len(rows),
        calls_rejected=rejected,
        calls_unknown_lead=unknown_lead,
        calls_deduped=collapsed,
    )
    wanted = {}
    for c in calls:
        duration = c.duration_ms if c.duration_ms is not None and c.duration_ms >= 0 else None
        wanted[c.call_id] = (
            c.lead_id,
            _person_for(c.pa_email, c.pa_name, person_ids, owner_of),
            c.started_at,
            duration,
            bool(c.connected),
            bool(c.connected_3min),
        )
    existing: dict[str, tuple] = {}
    for chunk in _chunks(sorted(wanted), settings.batch_size):
        existing.update({r[0]: tuple(r[1:]) for r in conn.execute(_CALLS_EXISTING, [list(chunk)]).fetchall()})
    writes = [(cid, *vals) for cid, vals in sorted(wanted.items()) if existing.get(cid) != vals]
    _executemany(conn, _CALL_UPSERT, writes, settings.batch_size)
    report.counts["calls_inserted"] = sum(1 for w in writes if w[0] not in existing)
    report.counts["calls_updated"] = sum(1 for w in writes if w[0] in existing)
    touched = sorted({w[1] for w in writes} | {existing[w[0]][0] for w in writes if w[0] in existing})
    for chunk in _chunks(touched, settings.batch_size):
        conn.execute(_CALL_NUMBERS, [list(chunk)])
    return set(touched)


def _write_dials(
    conn: psycopg.Connection,
    rows: list[CallRow],
    window: tuple[datetime, datetime | None],
    whole_line: set[str],
    lead_ids: set[str],
    india_ids: set[str],
    suppressed: set[str],
    person_ids: dict[str, int],
    owner_of: dict[str, int | None],
    settings: FactsSettings,
    now: datetime,
    report: FactsReport,
    *,
    read: int,
    insert_only: bool = False,
    count_overlapping: bool = False,
) -> None:
    """The lead's dials without a call row (sync.dials), right after the calls, in the run's
    transaction. `rows`: the dials this run read (kept false), from the calls read of `window` and
    from the direct lookup of the pulled leads (`whole_line`: their lookup read their whole
    history, so their window is all time). Per affected lead, the stored dials inside its window
    are replaced by the ones read; outside it they stay. Only leads this run's query could have
    returned (in `india_ids` and in the table) are rebuilt; another stored row overlapping the
    window is left as it is. The window guard turns the run insert-only when the source returned
    far fewer dials than are stored for the window; `insert_only` does so too (the run cannot be
    sure which window its read covered). Counts go to `sync_run.rows`; `count_overlapping` adds
    `dials_overlapping`, the stored rows read for the window (the calls refresh logs it)."""
    lo, hi = window
    valid: list[CallRow] = []
    rejected = unknown_lead = 0
    for row in rows:
        _aware(row.started_at, "dial started_at")
        if row.started_at is None or not _CALL_ID_RE.fullmatch(row.call_id or ""):
            rejected += 1
        elif row.lead_id in suppressed or row.lead_id not in lead_ids:
            unknown_lead += 1
        else:
            valid.append(row)
    unique, _ = dedupe_calls(valid)
    # a dial with a call row (written in this run or before) is never listed twice
    with_call = dialmod.stored_call_ids(conn, [r.call_id for r in unique], settings.batch_size)
    cutoff = dialmod.retention_cutoff(now, settings.dials_keep_days)
    candidates: dict[str, list[dialmod.Dial]] = defaultdict(list)
    n_candidates = too_old = 0
    for row in unique:
        if row.call_id in with_call:
            continue
        n_candidates += 1
        dial = dialmod.make_dial(
            row.started_at, row.duration_ms, _person_for(row.pa_email, row.pa_name, person_ids, owner_of)
        )
        if dial.at < cutoff:
            too_old += 1
            continue
        candidates[row.lead_id].append(dial)

    stored: dict[str, list[dialmod.Dial]] = {}
    for lead_id, a, m, p in conn.execute(dialmod.OVERLAPPING, {"lo": lo, "hi": hi}).fetchall():
        stored[lead_id] = dialmod.unpack(a, m, p)
    overlapping = set(stored)
    more = sorted((set(candidates) | (whole_line & lead_ids)) - overlapping)
    stored.update(dialmod.read_packed(conn, more, settings.batch_size))
    in_run = india_ids & lead_ids
    affected = set(candidates) | (overlapping & in_run) | (whole_line & set(stored))
    outside_run = overlapping - affected

    def window_of(lead_id: str) -> tuple[datetime, datetime | None]:
        return (dialmod.EPOCH, None) if lead_id in whole_line else (lo, hi)

    in_store = sum(
        1 for lead in affected for d in stored.get(lead, ()) if dialmod.in_window(d.at, *window_of(lead))
    )
    in_source = sum(
        1 for lead in affected for d in candidates.get(lead, ()) if dialmod.in_window(d.at, *window_of(lead))
    )
    held = insert_only or dialmod.guard_holds(
        in_store, in_source, settings.dials_guard_ratio, settings.dials_guard_min
    )
    if insert_only:
        log.warning(
            "facts run: the calls window moved while the calls were read; dials only added this run"
        )
    elif held:
        log.warning(
            "facts run: dials guard held: %d dials read for the window against %d stored; only adding",
            in_source,
            in_store,
        )

    writes: list[tuple[Any, ...]] = []
    dropped_cap = unchanged = 0
    for lead_id in sorted(affected):
        old = stored.get(lead_id, [])
        new_dials = candidates.get(lead_id, [])
        if held:
            merged, dropped = dialmod.add_missing(old, new_dials, settings.dials_max_per_lead)
        else:
            merged, dropped = dialmod.merge_dials(
                old, new_dials, *window_of(lead_id), settings.dials_max_per_lead
            )
        dropped_cap += dropped
        if merged == old:
            unchanged += 1
            continue
        writes.append(dialmod.packed_row(lead_id, merged, now))
    dialmod.write_packed(conn, writes, settings.batch_size)
    dialmod.update_state(conn, keep_days=settings.dials_keep_days)
    report.counts.update(
        dials_read=read,
        dials_rejected=rejected,
        dials_unknown_lead=unknown_lead,
        dials_candidates=n_candidates,
        dials_too_old=too_old,
        dials_leads_written=len(writes),
        dials_leads_unchanged=unchanged,
        dials_leads_outside_run=len(outside_run),
        dials_dropped_cap=dropped_cap,
        dials_guard_held=1 if held else 0,
        dials_window_moved=1 if insert_only else 0,
    )
    if count_overlapping:
        report.counts["dials_overlapping"] = len(overlapping)


def write_calls_only(
    conn: psycopg.Connection,
    kept: list[CallRow],
    dials: list[CallRow],
    window: tuple[datetime, datetime | None] | None,
    settings: FactsSettings,
    now: datetime,
    report: FactsReport,
    *,
    read_ids: Iterable[str] = (),
) -> set[str]:
    """Calls (and dials) of one calls read outside a facts run, in the caller's transaction, with
    the facts run's own writers. Returns the lead ids whose calls changed.

    The leads are the stored ones not removed (a new or removed lead is left to the next facts
    run: its calls count as `calls_unknown_lead`), the people and the owner lookup those the facts
    runs stored. With `window` (the dials on) the dials of the read replace the stored ones of that
    window per lead, as in a facts run with no pulled lead, but only for the leads the read could
    have returned (`read_ids`: the ids the calls query was restricted to; empty when not known, so
    only leads with dials in the read are rebuilt): a stored lead outside them keeps its dials.
    None writes no dial. The calls watermark moves to the newest kept call read (never back).
    Nothing else is written: no person, alias, pod, team, lead, India id, activity or run."""
    lead_ids = {
        r[0] for r in conn.execute("select lead_id from worker.lead where removed_at is null").fetchall()
    }
    suppressed = {r[0] for r in conn.execute("select lead_id from worker.erasure_suppression").fetchall()}
    person_ids: dict[str, int] = dict(conn.execute("select email, person_id from worker.person").fetchall())
    owner_of = stored_owner_lookup(conn)
    india_ids = set(read_ids) - suppressed
    touched = _write_calls(conn, kept, lead_ids, suppressed, person_ids, owner_of, settings, report)
    if window is not None:
        _write_dials(
            conn,
            dials,
            window,
            set(),
            lead_ids,
            india_ids,
            suppressed,
            person_ids,
            owner_of,
            settings,
            now,
            report,
            read=len(kept) + len(dials),
            insert_only=False,
            count_overlapping=True,
        )
    starts = [c.started_at for c in kept if c.started_at is not None]
    if starts:
        bookkeeping.put_state(conn, LANE, "calls", watermark=max(starts), detail={})
    return touched


_LEAD_STORED = "select 1 from worker.lead where lead_id = %s"
LEAD_ERASED = "select 1 from worker.erasure_suppression where lead_id = %s"
_CALL_LEADS = "select call_id, lead_id from worker.call where call_id = any(%s)"
# a loaded lead's India id: added when absent; an existing row (and its working-set flag) is left
_INDIA_ADD = """
insert into worker.india_lead_id (lead_id, in_working_set, seen_at) values (%s, false, %s)
on conflict (lead_id) do nothing
"""


def person_teams(conn: psycopg.Connection) -> tuple[dict[int, int | None], dict[int, str]]:
    """Each person's team manager and team pod, as a facts run reads them after its teams apply."""
    manager_of: dict[int, int | None] = {}
    team_pod_of: dict[int, str] = {}
    for pid, manager, team_pod in conn.execute(_PERSON_TEAMS).fetchall():
        manager_of[pid] = manager
        if team_pod:
            team_pod_of[pid] = team_pod
    return manager_of, team_pod_of


def lead_owner(
    conn: psycopg.Connection, row: LeadRow, status_map: StatusMap
) -> tuple[int | None, int | None]:
    """(owner, manager) the facts writer would store for `row` now: its own `_lead_values` over the
    stored owner aliases (`stored_owner_lookup`) and the people's teams."""
    manager_of, team_pod_of = person_teams(conn)
    values = _lead_values(row, stored_owner_lookup(conn), manager_of, StatusMapper(status_map), team_pod_of)
    return values["owner_person_id"], values["manager_person_id"]


def store_one_lead(
    conn: psycopg.Connection,
    row: LeadRow,
    calls: list[CallRow],
    dials: list[CallRow] | None,
    status_map: StatusMap,
    settings: FactsSettings,
    now: datetime,
    report: FactsReport,
) -> bool:
    """Store ONE lead that is not stored, with its whole call history, outside a facts run, in the
    caller's transaction, with the facts run's own writers (a lead the person asked to load again,
    sync.lead_load). Returns False, writing nothing but the teams lock, when the lead is stored
    already or under erasure.

    The teams lock comes first, as in a fixed run, so an admin's team change never runs beside this
    write (admins only try the lock) and the owner's manager read here is the one stored. Written:
    the lead row (`_lead_values`, `lead_row_hash`, the run's upsert), its India id (added when absent,
    outside the working set), its removal record resolved as a facts run resolves it (an analysed record
    becomes pending for the restore, an unanalysed one is cleared), its calls (`_write_calls` for this
    lead only; a call id stored under another lead is left to the fixed runs) and, with `dials` (None:
    the dials are off), its dials with its whole history as the window (`_write_dials`). Nothing of
    any other lead: never `_write_leads` or `_write_india_ids`, which treat their input as the whole
    picture and would mark every other lead missing or out of the working set. No activity is read,
    as for a lead coming back through a fixed run."""
    lead_id = (row.lead_id or "").strip()
    if not _LEAD_ID_RE.fullmatch(lead_id):
        raise ValueError("store_one_lead: the row has no valid lead id")
    conn.execute(_LOCK_TEAMS)
    if conn.execute(LEAD_ERASED, [lead_id]).fetchone() or conn.execute(_LEAD_STORED, [lead_id]).fetchone():
        return False
    row = replace(row, lead_id=lead_id)
    one = {lead_id}
    owner_of = stored_owner_lookup(conn)
    manager_of, team_pod_of = person_teams(conn)
    values = _lead_values(row, owner_of, manager_of, StatusMapper(status_map), team_pod_of)
    conn.execute(_LEAD_UPSERT, [lead_id, *(values[c] for c in LEAD_FACT_COLUMNS), lead_row_hash(values), now])
    conn.execute(_INDIA_ADD, [lead_id, now])
    marked = _mark_restore_pending(conn, one)
    if marked:
        report.counts["restore_marked_pending"] = marked
    report.counts["retired_cleared"] = _clear_retired(conn, one)
    person_ids: dict[str, int] = dict(conn.execute("select email, person_id from worker.person").fetchall())
    mine = [c for c in _trim_calls(calls) if c.lead_id == lead_id]
    elsewhere = {
        cid
        for chunk in _chunks(sorted({c.call_id for c in mine}), settings.batch_size)
        for cid, owner in conn.execute(_CALL_LEADS, [list(chunk)]).fetchall()
        if owner != lead_id
    }
    if elsewhere:
        report.counts["calls_of_other_leads"] = len(elsewhere)
        mine = [c for c in mine if c.call_id not in elsewhere]
    _write_calls(conn, mine, one, set(), person_ids, owner_of, settings, report)
    if dials is not None:
        own_dials = [d for d in _trim_calls(dials) if d.lead_id == lead_id]
        _write_dials(
            conn, own_dials, (now, now), one, one, one, set(), person_ids, owner_of, settings, now, report,
            read=len(mine) + len(own_dials),
        )  # fmt: skip
    report.counts["leads_inserted"] = 1
    return True


# what the calls refresh (sync.calls_refresh) uses of a facts run's read side
split_kept = _split_kept
trim_calls = _trim_calls


def _dials_off(conn: psycopg.Connection) -> None:
    """HUB_FACTS_DIALS=off: nothing is written to lead_dial, and the page is told the dials are not
    complete (sync_state facts / dials `loaded` false, written only when it was true)."""
    if dialmod.state_detail(conn).get("loaded") is True:
        dialmod.update_state(conn, loaded=False)


def _write_activity(
    conn: psycopg.Connection,
    rows: list[ActivityRow],
    lead_ids: set[str],
    suppressed: set[str],
    person_ids: dict[str, int],
    owner_of: dict[str, int | None],
    settings: FactsSettings,
    report: FactsReport,
) -> None:
    wanted: dict[tuple[str, str], tuple] = {}
    rejected = unknown_lead = 0
    for row in rows:
        _aware(row.occurred_at, "activity occurred_at")
        _aware(row.row_added_at, "activity row_added_at")
        if (
            row.source not in _ACTIVITY_SOURCES
            or row.kind not in ACTIVITY_KINDS
            or not row.source_id
            or len(row.source_id) > 128
            or row.occurred_at is None
        ):
            rejected += 1
            continue
        if row.lead_id in suppressed or row.lead_id not in lead_ids:
            unknown_lead += 1
            continue
        detail = json.loads(json.dumps(row.detail or {}, default=_jsonable))
        wanted[(row.source, row.source_id)] = (
            row.lead_id,
            row.occurred_at,
            row.kind,
            _person_for(row.actor_email, row.actor_name, person_ids, owner_of),
            _clip(row.title, 500),
            detail,
        )
    report.counts.update(
        activity_read=len(rows), activity_rejected=rejected, activity_unknown_lead=unknown_lead
    )
    existing: dict[tuple[str, str], tuple] = {}
    keys = sorted(wanted)
    for chunk in _chunks(keys, settings.batch_size):
        for r in conn.execute(_ACTIVITY_EXISTING, [[k[0] for k in chunk], [k[1] for k in chunk]]).fetchall():
            existing[(r[0], r[1])] = tuple(r[2:])
    writes = [
        (*key, *vals[:5], Jsonb(vals[5])) for key, vals in sorted(wanted.items()) if existing.get(key) != vals
    ]
    _executemany(conn, _ACTIVITY_UPSERT, writes, settings.batch_size)
    report.counts["activity_inserted"] = sum(1 for w in writes if (w[0], w[1]) not in existing)
    report.counts["activity_updated"] = sum(1 for w in writes if (w[0], w[1]) in existing)
