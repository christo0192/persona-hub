"""Where facts come from (design 4.1): people from HR, leads, every India lead id, calls and
activity. The interface carries no BigQuery; a source implementation applies the source rules of
design 4.1 (ids cast to text, `activity_date_time` for calls, call master joined through the
leads view) and hands over typed rows. The facts sync applies the rest (one row per lead and per
call, enrolment from `sale_date`, owner matching, status mapping) so they hold for any source.

Every datetime must carry its UTC offset.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any, Protocol


@dataclass(frozen=True)
class PersonRow:
    email: str
    name: str
    pa_name: str | None = None
    manager_email: str | None = None
    manager_name: str | None = None  # the HR "reporting manager" as written, usually a name
    level: str | None = None
    role_hr: str | None = None
    pod: str | None = None
    is_active: bool = True


@dataclass(frozen=True)
class LeadRow:
    lead_id: str
    # the funnel cycle this row describes; one lead may come with several cycles
    cycle_created_at: datetime | None = None
    sf_record_id: str | None = None
    owner_name: str | None = None
    pod: str | None = None
    lead_status: str | None = None
    entry_date: date | None = None
    sale_date: date | None = None
    prior_customer: bool = False
    l10x: bool = False
    n_attempts: int | None = None
    n_connected: int | None = None
    first_attempt_at: datetime | None = None
    last_attempt_at: datetime | None = None
    last_connected_at: datetime | None = None
    followup_on: date | None = None
    recontact_on: date | None = None
    role_domain: str | None = None
    experience_band: str | None = None
    city: str | None = None
    channel: str | None = None
    course: str | None = None
    # the lead form says the lead was laid off (the persona rule's lead-form step)
    laid_off: bool = False


@dataclass(frozen=True)
class CallRow:
    call_id: str
    lead_id: str
    started_at: datetime
    duration_ms: int | None = None
    connected: bool = False
    connected_3min: bool = False
    pa_name: str | None = None
    pa_email: str | None = None
    # HUB_FACTS_DIALS=on: whether the keep rule (`CallKeep`) keeps this call id, judged on the row
    # chosen for it (`call_rank`). A row with `kept` false is a dial that gets no call row; the
    # facts sync packs it into `lead_dial` instead. With the dials off every row handed over is kept.
    kept: bool = True


# Which calls get a row (HUB_FACTS_CALLS_KEEP). The call source holds one row per dial and most
# dials are never answered; the app's counts come from the lead row's own summary columns, so a
# dial nobody answered needs no row of its own. `talked` (the default) keeps a call that connected,
# connected for 3 minutes, or lasted at least `min_ms` (a real conversation with a wrong connected
# flag); `all` keeps every dial, as before.
CALLS_KEEP_MODES = ("talked", "all")
CALL_KEEP_MIN_MS_DEFAULT = 60_000


@dataclass(frozen=True)
class CallKeep:
    mode: str = "talked"
    min_ms: int = CALL_KEEP_MIN_MS_DEFAULT

    def __post_init__(self) -> None:
        if self.mode not in CALLS_KEEP_MODES:
            raise ValueError(f"calls keep mode must be one of {', '.join(CALLS_KEEP_MODES)}")
        if self.min_ms < 0:
            raise ValueError("the minimum duration of a kept call cannot be negative")

    @property
    def keeps_all(self) -> bool:
        return self.mode == "all"

    def keeps(self, row: CallRow) -> bool:
        """The rule for one row (the row a source hands over for its call id)."""
        if self.keeps_all:
            return True
        return bool(row.connected) or bool(row.connected_3min) or (
            row.duration_ms is not None and row.duration_ms >= self.min_ms
        )


def call_rank(row: CallRow) -> tuple:
    """The order that picks the one row kept per call id: the longest, then the later start, then
    the row's own values (so the choice never depends on source order)."""
    return (row.duration_ms if row.duration_ms is not None else -1, row.started_at, repr(row))


def keep_calls(rows: Iterable[CallRow], keep: CallKeep) -> list[CallRow]:
    """The rows of the call ids `keep` keeps. The rule is applied to the row that is stored for a
    call id (the longest, `call_rank`), exactly as the BigQuery query applies it after choosing one
    row per call; every row of a kept call id is returned, so the sync's own de-duplication still
    sees them. With `all`, every row."""
    rows = list(rows)
    if keep.keeps_all:
        return rows
    best: dict[str, CallRow] = {}
    for row in rows:
        old = best.get(row.call_id)
        if old is None or call_rank(row) > call_rank(old):
            best[row.call_id] = row
    kept = {call_id for call_id, row in best.items() if keep.keeps(row)}
    return [r for r in rows if r.call_id in kept]


def mark_kept(rows: Iterable[CallRow], keep: CallKeep) -> list[CallRow]:
    """Every row, with `kept` set by `keep` on the row chosen for its call id (`call_rank`), as the
    BigQuery calls queries set their `kept` column with HUB_FACTS_DIALS=on: the same rule on the
    same row as `keep_calls`, only reported instead of applied."""
    rows = list(rows)
    best: dict[str, CallRow] = {}
    for row in rows:
        old = best.get(row.call_id)
        if old is None or call_rank(row) > call_rank(old):
            best[row.call_id] = row
    kept = {call_id for call_id, row in best.items() if keep.keeps(row)}
    return [replace(r, kept=r.call_id in kept) for r in rows]


def dials_on(source: object) -> bool:
    """Whether a facts source hands over every dial with `kept` set (HUB_FACTS_DIALS=on and calls
    kept `talked`). A source without the attribute hands over kept calls only (the dials are off)."""
    return bool(getattr(source, "dials", False))


ACTIVITY_KINDS = ("call_logged", "task", "email", "status_change", "owner_change", "attempts_day")


@dataclass(frozen=True)
class ActivityRow:
    source_id: str
    lead_id: str
    occurred_at: datetime
    kind: str
    row_added_at: datetime  # when the row landed in the source; the watermark column
    actor_email: str | None = None
    actor_name: str | None = None
    title: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    source: str = "salesforce"


@dataclass(frozen=True)
class PodMapRow:
    """One advisor spelling of the pod mapping table, as the source groups it (one row per
    normalised spelling; `sync.pods` normalises and validates it again)."""

    pa_key: str  # the normalised spelling: trimmed, single spaces, lower case
    pa_name: str  # the first spelling as written (MIN), trimmed
    pod: str | None  # the label when `pods` == 1
    pods: int  # distinct non-empty labels on this spelling (0: empty, 2 or more: a conflict)
    source_rows: int


class PodMappingUnavailable(RuntimeError):
    """The pod mapping could not be read (the message is the class name of the source's error,
    never a name or a label). The facts run goes on with the last good mapping."""


def read_pod_mapping(source: object) -> list[PodMapRow] | None:
    """The source's pod mapping, or None when it has none (not configured, or a source without
    the method). `PodMappingUnavailable` passes through."""
    take = getattr(source, "pod_mapping", None)
    if not callable(take):
        return None
    rows = take()
    return None if rows is None else list(rows)


class FactsSource(Protocol):
    def people(self) -> list[PersonRow]: ...

    def leads(self) -> list[LeadRow]:
        """The working set: leads whose latest cycle started in the last 6 months or is open."""
        ...

    def india_lead_ids(self) -> set[str]:
        """Every India lead id in the leads view, working set or not."""
        ...

    def calls(self, since: datetime | None) -> list[CallRow]:
        """Calls of India leads started at or after `since` (None: the backfill window), only
        those the source's `CallKeep` keeps; with the dials on (`dials_on`), every dial with
        `kept` set instead."""
        ...

    def calls_window(self, since: datetime | None) -> tuple[datetime, datetime | None]:
        """The window [start, end) the next `calls(since)` reads (end None: up to now). The facts
        sync replaces the stored dials of that window with the dials it read."""
        ...

    def activity(self, since: datetime | None) -> list[ActivityRow]:
        """Activity rows that landed at or after `since`."""
        ...

    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]:
        """A direct lookup by id, inside or outside the working set. A lead missing from the
        result is gone from the source."""
        ...

    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]:
        """Every call of the given leads, whenever made (for leads pulled in from outside the
        working set, so their earlier calls count towards qualification), only those the
        source's `CallKeep` keeps; with the dials on, every dial with `kept` set instead."""
        ...

    def pod_mapping(self) -> list[PodMapRow] | None:
        """The pod mapping, one row per normalised advisor spelling. None: not configured.
        Optional: the facts sync reads it through `read_pod_mapping`, so a source without the
        method means "off". Any read failure is raised as `PodMappingUnavailable`."""
        ...
