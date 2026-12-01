"""Where facts come from (design 4.1): people from HR, leads, every India lead id, calls and
activity. The interface carries no BigQuery; a source implementation applies the source rules of
design 4.1 (ids cast to text, `activity_date_time` for calls, call master joined through the
leads view) and hands over typed rows. The facts sync applies the rest (one row per lead and per
call, enrolment from `sale_date`, owner matching, status mapping) so they hold for any source.

Every datetime must carry its UTC offset.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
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


class FactsSource(Protocol):
    def people(self) -> list[PersonRow]: ...

    def leads(self) -> list[LeadRow]:
        """The working set: leads whose latest cycle started in the last 6 months or is open."""
        ...

    def india_lead_ids(self) -> set[str]:
        """Every India lead id in the leads view, working set or not."""
        ...

    def calls(self, since: datetime | None) -> list[CallRow]:
        """Calls of India leads started at or after `since` (None: the backfill window)."""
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
        working set, so their earlier calls count towards qualification)."""
        ...
