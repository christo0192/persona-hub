"""In-memory sources for tests and local runs. They obey the same filters as the real sources,
including when a row becomes visible, so late-arriving data can be replayed."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from hub_worker.sources.facts import ActivityRow, CallKeep, CallRow, LeadRow, PersonRow, keep_calls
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
        return out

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
            key = (row.call_id, row.transcript_id)
            if key not in wanted or not self._visible(stored) or row.status not in (None, "completed"):
                continue
            if row.source_call_at is None or row.source_call_at < call_window_start:
                continue
            if call_window_end is not None and row.source_call_at >= call_window_end:
                continue
            if row.hubspot_id != wanted[key].hubspot_id:
                continue
            if key not in out or len(stored.text) > len(out[key].text):
                out[key] = TranscriptText(row.call_id, row.transcript_id, row.hubspot_id, stored.text)
        return out


@dataclass
class InMemoryFactsSource:
    """A fixed snapshot of the facts sources. `india_ids` defaults to the lead ids given.

    Calls obey `call_keep` exactly as the BigQuery queries do (`keep_calls`): by default only
    calls that connected or lasted long enough are handed over; `CallKeep("all")` hands over every
    dial."""

    people_rows: list[PersonRow] = field(default_factory=list)
    lead_rows: list[LeadRow] = field(default_factory=list)
    call_rows: list[CallRow] = field(default_factory=list)
    activity_rows: list[ActivityRow] = field(default_factory=list)
    india_ids: set[str] | None = None
    # leads outside the working set that a direct lookup still finds (old leads called again)
    archive_rows: list[LeadRow] = field(default_factory=list)
    call_keep: CallKeep = field(default_factory=CallKeep)
    fail_on: str | None = None  # name of a method that raises, to test a failing source
    calls_since: list[datetime | None] = field(default_factory=list)
    activity_since: list[datetime | None] = field(default_factory=list)
    lookups: list[tuple[str, ...]] = field(default_factory=list)

    def _check(self, name: str) -> None:
        if self.fail_on == name:
            raise RuntimeError(f"source failed in {name}")

    def people(self) -> list[PersonRow]:
        self._check("people")
        return list(self.people_rows)

    def leads(self) -> list[LeadRow]:
        self._check("leads")
        return list(self.lead_rows)

    def india_lead_ids(self) -> set[str]:
        self._check("india_lead_ids")
        if self.india_ids is not None:
            return set(self.india_ids)
        return {r.lead_id for r in self.lead_rows} | {r.lead_id for r in self.archive_rows}

    def calls(self, since: datetime | None) -> list[CallRow]:
        self._check("calls")
        self.calls_since.append(since)
        rows = [c for c in self.call_rows if since is None or c.started_at >= since]
        return keep_calls(rows, self.call_keep)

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
        return keep_calls([c for c in self.call_rows if c.lead_id in wanted], self.call_keep)
