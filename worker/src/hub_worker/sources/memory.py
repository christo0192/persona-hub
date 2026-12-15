"""In-memory sources for tests and local runs. They obey the same filters as the real sources,
including when a row becomes visible, so late-arriving data can be replayed."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hub_worker.captions.ids import is_caption_id
from hub_worker.sources.bigquery import detect_rows
from hub_worker.sources.facts import (
    ActivityRow,
    CallKeep,
    CallRow,
    LeadRow,
    PersonRow,
    PodMappingUnavailable,
    PodMapRow,
    keep_calls,
    mark_kept,
)
from hub_worker.sources.transcripts import TranscriptKey, TranscriptRow, TranscriptText


@dataclass
class _StoredTranscript:
    row: TranscriptRow
    text: str
    visible_at: datetime | None


@dataclass
class InMemoryTranscriptSource:
    """Rows become visible to `detect` once `clock` reaches their `visible_at` (default: at once),
    the way a row lands in the warehouse some time after it was processed."""

    clock: datetime | None = None
    _rows: list[_StoredTranscript] = field(default_factory=list)
    detect_calls: list[tuple[datetime, datetime | None]] = field(default_factory=list)
    fetch_calls: list[tuple[tuple[TranscriptKey, ...], datetime]] = field(default_factory=list)
    # the upper bound of each fetch, in the order of `fetch_calls` (None: none given)
    fetch_ends: list[datetime | None] = field(default_factory=list)
    # HUB_CAPTIONS_MODE for rows added with no transcript id (None): as on BigQuery, off drops them
    # at detect (counted in `last_detect_counts`), dry_run and on give a completed one its caption id
    captions_mode: str = "off"
    last_detect_counts: dict[str, int] = field(default_factory=dict)

    def add(self, row: TranscriptRow, text: str = "", *, visible_at: datetime | None = None) -> None:
        self._rows.append(_StoredTranscript(row, text, visible_at))

    def _visible(self, stored: _StoredTranscript) -> bool:
        return stored.visible_at is None or (self.clock is not None and stored.visible_at <= self.clock)

    def detect(self, *, call_window_start: datetime, processed_after: datetime | None) -> list[TranscriptRow]:
        self.detect_calls.append((call_window_start, processed_after))
        out = []
        for stored in self._rows:
            row = stored.row
            if not self._visible(stored):
                continue
            # partition filter: rows without a partition value are never in range
            if row.source_call_at is None or row.source_call_at < call_window_start:
                continue
            if processed_after is not None and (
                row.processing_timestamp is None or row.processing_timestamp <= processed_after
            ):
                continue
            out.append(row)
        # rows without a transcript id follow the BigQuery source's rule (HUB_CAPTIONS_MODE)
        kept, self.last_detect_counts = detect_rows(
            (
                (r.call_id, r.transcript_id, r.hubspot_id, r.status, r.processing_timestamp, r.source_call_at)
                for r in out
            ),
            self.captions_mode,
        )
        return kept

    def fetch_text(
        self,
        keys: Sequence[TranscriptKey],
        *,
        call_window_start: datetime,
        call_window_end: datetime | None = None,
    ) -> dict[tuple[str, str], TranscriptText]:
        self.fetch_calls.append((tuple(keys), call_window_start))
        self.fetch_ends.append(call_window_end)
        wanted = {(k.call_id, k.transcript_id): k for k in keys}
        out: dict[tuple[str, str], TranscriptText] = {}
        for stored in self._rows:
            row = stored.row
            if not self._visible(stored) or row.status not in (None, "completed"):
                continue
            if row.source_call_at is None or row.source_call_at < call_window_start:
                continue
            if call_window_end is not None and row.source_call_at >= call_window_end:
                continue
            if row.transcript_id is None:
                # a caption row: offered to every caption key of its call with the same lead id
                if row.status != "completed":
                    continue
                matches = [
                    k
                    for k in keys
                    if k.call_id == row.call_id
                    and is_caption_id(k.transcript_id)
                    and k.hubspot_id == row.hubspot_id
                ]
            else:
                k = wanted.get((row.call_id, row.transcript_id))
                matches = [] if k is None or row.hubspot_id != k.hubspot_id else [k]
            for k in matches:
                key = (k.call_id, k.transcript_id)
                if key not in out or len(stored.text) > len(out[key].text):
                    out[key] = TranscriptText(k.call_id, k.transcript_id, k.hubspot_id, stored.text)
        return out


@dataclass
class InMemoryFactsSource:
    """A fixed snapshot of the facts sources. `india_ids` defaults to the lead ids given.

    Calls obey `call_keep` exactly as the BigQuery queries do (`keep_calls`): by default only
    calls that connected or lasted long enough are handed over; `CallKeep("all")` hands over every
    dial. With `dials` (HUB_FACTS_DIALS=on) every dial is handed over with `kept` set by the same
    rule on the same row (`mark_kept`), as the BigQuery queries then do."""

    people_rows: list[PersonRow] = field(default_factory=list)
    lead_rows: list[LeadRow] = field(default_factory=list)
    call_rows: list[CallRow] = field(default_factory=list)
    activity_rows: list[ActivityRow] = field(default_factory=list)
    india_ids: set[str] | None = None
    # leads outside the working set that a direct lookup still finds (old leads called again)
    archive_rows: list[LeadRow] = field(default_factory=list)
    call_keep: CallKeep = field(default_factory=CallKeep)
    # HUB_FACTS_DIALS: off (unset, the default here, or False) hands over kept calls only, as
    # before; unset (None) lets the database tests' fixture run a module with the dials on too,
    # while an explicit False always stays off
    dials_enabled: bool | None = None
    fail_on: str | None = None  # name of a method that raises, to test a failing source
    calls_since: list[datetime | None] = field(default_factory=list)
    # every calls_between read: (since, until, name, keep), and the ids it was restricted to
    calls_between_log: list[tuple[datetime, datetime | None, str, int]] = field(default_factory=list)
    calls_between_india: list[frozenset[str] | None] = field(default_factory=list)
    activity_since: list[datetime | None] = field(default_factory=list)
    lookups: list[tuple[str, ...]] = field(default_factory=list)
    dial_loads: list[tuple[tuple[str, ...], datetime]] = field(default_factory=list)
    # the pod mapping, one row per spelling (None: not configured); `fail_on="pod_mapping"` makes
    # its read fail as the BigQuery source's does (`PodMappingUnavailable`)
    pod_rows: list[PodMapRow] | None = None
    pod_reads: int = 0
    pod_managers_pod: str | None = None
    pod_no_leader_pods: tuple[str, ...] = ()
    # the India ids `calls_between` is restricted to, as on BigQuery: set by a leads read or by
    # `prime_india` (None: not known yet, nothing is filtered)
    _known_india: frozenset[str] | None = field(default=None, repr=False)

    def _check(self, name: str) -> None:
        if self.fail_on == name:
            raise RuntimeError(f"source failed in {name}")

    def people(self) -> list[PersonRow]:
        self._check("people")
        return list(self.people_rows)

    def leads(self) -> list[LeadRow]:
        self._check("leads")
        self._known_india = frozenset(
            self.india_ids if self.india_ids is not None else {r.lead_id for r in self.lead_rows}
        )
        return list(self.lead_rows)

    def known_india(self) -> frozenset[str] | None:
        return self._known_india

    def prime_india(self, ids: Iterable[str]) -> bool:
        """As on BigQuery: restrict `calls_between` to `ids` unless a leads read already did."""
        if self._known_india is not None:
            return False
        self._known_india = frozenset(i for i in ids if i)
        return True

    def india_lead_ids(self) -> set[str]:
        self._check("india_lead_ids")
        if self.india_ids is not None:
            return set(self.india_ids)
        return {r.lead_id for r in self.lead_rows} | {r.lead_id for r in self.archive_rows}

    @property
    def dials(self) -> bool:
        """Every dial is handed over with `kept` set (never with `CallKeep("all")`)."""
        return bool(self.dials_enabled) and not self.call_keep.keeps_all

    def _handed_over(self, rows: list[CallRow]) -> list[CallRow]:
        return mark_kept(rows, self.call_keep) if self.dials else keep_calls(rows, self.call_keep)

    def calls(self, since: datetime | None) -> list[CallRow]:
        self._check("calls")
        self.calls_since.append(since)
        rows = [c for c in self.call_rows if since is None or c.started_at >= since]
        return self._handed_over(rows)

    def calls_between(
        self,
        since: datetime,
        until: datetime | None,
        *,
        name: str = "calls",
        keep: int = 0,
        timeout_s: float | None = None,
    ) -> list[CallRow]:
        """The rows `calls(since)` hands over, started before `until` when it is set, of the known
        India ids only once they are known (as on BigQuery); each read is logged in
        `calls_between_log` as (since, until, name, keep) and its restriction in
        `calls_between_india`."""
        self._check("calls")
        self.calls_between_log.append((since, until, name, keep))
        india = self._known_india
        self.calls_between_india.append(india)
        rows = [
            c
            for c in self.call_rows
            if c.started_at >= since
            and (until is None or c.started_at < until)
            and (india is None or c.lead_id in india)
        ]
        return self._handed_over(rows)

    def calls_window(self, since: datetime | None) -> tuple[datetime, datetime | None]:
        return (since if since is not None else datetime(1970, 1, 1, tzinfo=UTC), None)

    def activity(self, since: datetime | None) -> list[ActivityRow]:
        self._check("activity")
        self.activity_since.append(since)
        return [a for a in self.activity_rows if since is None or a.row_added_at >= since]

    def lookup_leads(self, lead_ids: Iterable[str]) -> list[LeadRow]:
        self._check("lookup_leads")
        wanted = tuple(sorted(set(lead_ids)))
        self.lookups.append(wanted)
        rows = {r.lead_id: r for r in self.archive_rows}
        rows.update({r.lead_id: r for r in self.lead_rows})
        return [rows[i] for i in wanted if i in rows]

    def lookup_calls(self, lead_ids: Iterable[str]) -> list[CallRow]:
        self._check("lookup_calls")
        wanted = set(lead_ids)
        return self._handed_over([c for c in self.call_rows if c.lead_id in wanted])

    def dials_load(self, lead_ids: Iterable[str], cutoff: datetime) -> list[CallRow]:
        """The first load of the dials (`--load-dials`): every dial of the given leads from
        `cutoff`, with `kept` set, as one BigQuery query per chunk of leads."""
        self._check("dials_load")
        wanted = tuple(sorted(set(lead_ids)))
        self.dial_loads.append((wanted, cutoff))
        ids = set(wanted)
        return mark_kept(
            [c for c in self.call_rows if c.lead_id in ids and c.started_at >= cutoff], self.call_keep
        )

    def pod_mapping(self) -> list[PodMapRow] | None:
        if self.pod_rows is None:
            return None
        self.pod_reads += 1
        if self.fail_on == "pod_mapping":
            raise PodMappingUnavailable("RuntimeError")
        return list(self.pod_rows)

    def pod_mapping_labels(self) -> tuple[str | None, tuple[str, ...]]:
        return self.pod_managers_pod, tuple(self.pod_no_leader_pods)
