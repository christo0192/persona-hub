"""`CaptionReader`: the transcript source as every consumer of transcript text sees it.

It wraps the transcript source and offers the same methods (`detect` and the dry runs pass
through; `fetch_text`, `fetch_text_ahead` when the source has it, `probe_text`). Keys with a real
transcript id go through untouched: their texts are exactly the source's. A caption key's text is
converted (`convert.convert`) right after the read, before anything else sees it: the job runner's
fetch-ahead cache, the masker, the chat store and the quality tools only ever hold converted text.
The raw text is dropped as soon as it is converted. Conversion runs before the job's lease heartbeat
starts, so it is bounded: every pattern is linear and the raw text is capped (`convert.RAW_FACTOR`
times HUB_CAPTIONS_MAX_CHARS), which keeps one text to a few seconds, far below the lease.

A text that is not handed on comes back as a `TranscriptText` with `refused` set to a fixed code
and no text: every consumer already treats an empty text as nothing to analyse. Unless the mode
is on (off or dry_run) caption keys are not read at all (`captions_off`): their jobs wait.

The roles need the people: the call rows (advisor, the lead's owner) are read once per fetch, the
roster (people and aliases) once until `invalidate` (after each facts run). When either cannot be
read, or the roster is empty, every caption text of that fetch is `captions_error` (retried),
never converted without the staff names.

The confirmed staff list (`roles.StaffList`), when there is one, is the file `captions/staff.json`
in the private directory, written by the owner, never in the image or the repository:

    {"version": 1, "people": [{"labels": ["Display Name", "name@example.org"], "takes_calls": true}]}

It is read with the roster, kept in the same cache and dropped by the same `invalidate`. No file:
the decisions are exactly those without a list. A file that cannot be used (unreadable, not that
shape, over `roles.STAFF_MAX_BYTES`, more than `STAFF_MAX_PEOPLE` people or `STAFF_MAX_LABELS`
labels for one person): the decisions are those without a list, and one warning names the error
type, never the content. Its labels are never logged, stored or printed; counts are.

Logs: one line per fetch with caption keys, counts and codes only. Nothing raised here carries
text: a failure while reading the people is caught and only its type logged.
"""

from __future__ import annotations

import json
import os
import threading
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

import psycopg

from hub_worker.captions import convert as conv
from hub_worker.captions import roles as roles_mod
from hub_worker.captions.ids import is_caption_id
from hub_worker.captions.roles import CallPeople, Person, Roster, StaffList
from hub_worker.captions.settings import CaptionSettings
from hub_worker.db.connection import transaction
from hub_worker.logs import get_logger
from hub_worker.sources.transcripts import AheadFetch, TranscriptKey, TranscriptText

log = get_logger(__name__)

Pair = tuple[str, str]


class PeopleLookup(Protocol):
    def roster(self) -> Roster: ...

    def calls(self, call_ids: Sequence[str]) -> dict[str, CallPeople]: ...


class RosterEmpty(RuntimeError):
    """No person to match a label against: caption texts are not converted."""


_CALL_PEOPLE = """
select c.call_id, c.pa_person_id, l.owner_person_id
  from worker.call c join worker.lead l on l.lead_id = c.lead_id
 where c.call_id = any(%s)
"""
_PEOPLE = "select p.person_id, p.email, p.name, p.pa_name, p.is_active from worker.person p"
_ALIASES = "select a.person_id, a.alias from worker.owner_alias a where a.source <> 'sf_owner_id'"


def staff_file(private_dir: str | os.PathLike[str]) -> Path:
    """Where the confirmed staff list lives in the private directory."""
    return Path(private_dir) / "captions" / "staff.json"


class StaffListTooLarge(ValueError):
    """The staff list file is over its bounds (bytes, people or labels)."""


class StaffListMalformed(ValueError):
    """The staff list file is not of the expected shape."""


def _staff_people(doc: Any) -> list[tuple[list[str], bool]]:
    """The people of a parsed staff list: strict shape, bounded. Raises without any content."""
    if not isinstance(doc, dict) or set(doc) - {"version", "people"}:
        raise StaffListMalformed
    version, people = doc.get("version"), doc.get("people")
    if type(version) is not int or version != 1 or not isinstance(people, list):
        raise StaffListMalformed
    if len(people) > roles_mod.STAFF_MAX_PEOPLE:
        raise StaffListTooLarge
    out: list[tuple[list[str], bool]] = []
    for p in people:
        if not isinstance(p, dict) or "labels" not in p or set(p) - {"labels", "takes_calls"}:
            raise StaffListMalformed
        labels, takes = p["labels"], p.get("takes_calls", False)
        if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
            raise StaffListMalformed
        if not isinstance(takes, bool):
            raise StaffListMalformed
        if len(labels) > roles_mod.STAFF_MAX_LABELS:
            raise StaffListTooLarge
        out.append((labels, takes))
    return out


def read_staff(path: Path | None, keep: frozenset[str] = frozenset()) -> StaffList:
    """The staff list at `path` (module text). Never raises: no file gives an empty list in state
    `none`; a file that cannot be used gives an empty list in state `unusable` and one warning
    with the error type only."""
    if path is None:
        return StaffList()
    try:
        try:
            size = os.stat(path).st_size
        except FileNotFoundError:
            return StaffList()
        if size > roles_mod.STAFF_MAX_BYTES:
            raise StaffListTooLarge
        with open(path, "rb") as f:
            data = f.read(roles_mod.STAFF_MAX_BYTES + 1)
        if len(data) > roles_mod.STAFF_MAX_BYTES:
            raise StaffListTooLarge
        staff = StaffList(_staff_people(json.loads(data.decode("utf-8-sig"))), keep, state="read")
        del data
    except Exception as exc:  # the type only: a message could quote the file
        log.warning("caption reader: the staff list cannot be used (%s); roles are decided without it",
                    type(exc).__name__)  # fmt: skip
        return StaffList(state="unusable", error=type(exc).__name__)
    log.info("caption reader: staff list read: %d people, %d labels in use, %d ignored",
             staff.people, staff.labels, staff.ignored)  # fmt: skip
    return staff


class DbPeople:
    """The people of the database: the roster cached until `invalidate`, the call rows per fetch.
    `staff_path`: the confirmed staff list's file, read with the roster (module text)."""

    def __init__(
        self,
        connect: Callable[[], psycopg.Connection],
        keep: Callable[[], frozenset[str]],
        staff_path: Path | None = None,
    ) -> None:
        self._connect = connect
        self._keep = keep
        self._staff_path = staff_path
        self._lock = threading.Lock()
        self._roster: Roster | None = None

    def invalidate(self) -> None:
        with self._lock:
            self._roster = None

    def roster(self) -> Roster:
        with self._lock:
            if self._roster is None:
                with self._connect() as conn, transaction(conn):
                    people = conn.execute(_PEOPLE).fetchall()
                    aliases = conn.execute(_ALIASES).fetchall()
                names: dict[int, list[str]] = {}
                for pid, name, pa_name in ((r[0], r[2], r[3]) for r in people):
                    names.setdefault(int(pid), []).extend(n for n in (name, pa_name) if n)
                for pid, alias in aliases:
                    names.setdefault(int(pid), []).append(str(alias))
                emails = {int(r[0]): r[1] for r in people}
                active = {int(r[0]): bool(r[4]) for r in people}
                keep = self._keep()
                self._roster = Roster(
                    (
                        Person(pid, emails.get(pid), tuple(n), active.get(pid, False))
                        for pid, n in names.items()
                    ),
                    keep,
                    staff=read_staff(self._staff_path, keep),
                )
            return self._roster

    def calls(self, call_ids: Sequence[str]) -> dict[str, CallPeople]:
        with self._connect() as conn, transaction(conn):
            rows = conn.execute(_CALL_PEOPLE, [list(call_ids)]).fetchall()
        return {
            str(cid): CallPeople(None if pa is None else int(pa), None if owner is None else int(owner))
            for cid, pa, owner in rows
        }


@dataclass(frozen=True)
class CaptionReport:
    """One caption text the reader converted: its key, counts and (the check command) detail."""

    key: TranscriptKey
    stats: conv.ConvertStats
    detail: conv.CallDetail | None = field(default=None, repr=False)


def _pair(k: TranscriptKey) -> Pair:
    return (k.call_id, k.transcript_id)


def _refused(k: TranscriptKey, code: str) -> TranscriptText:
    return TranscriptText(k.call_id, k.transcript_id, k.hubspot_id, "", refused=code)


class CaptionReader:
    """See the module text. Thread-safe as far as the source it wraps is."""

    def __init__(
        self,
        source: Any,
        settings: CaptionSettings,
        people: PeopleLookup | None,
        keep: Callable[[], frozenset[str]] = frozenset,
    ) -> None:
        self._source = source
        self.settings = settings
        self._people = people
        self._keep = keep
        # offered only when the wrapped source offers them (callers look for them with getattr)
        if callable(getattr(source, "fetch_text_ahead", None)):
            self.fetch_text_ahead = self._fetch_text_ahead
        if callable(getattr(source, "probe_text", None)):
            self.probe_text = source.probe_text
        if callable(getattr(source, "detect_dry_run", None)):
            self.detect_dry_run = source.detect_dry_run

    # ------------------------------------------------------------ passed through
    @property
    def source(self) -> Any:
        return self._source

    @property
    def runner(self) -> Any:
        return getattr(self._source, "runner", None)

    @property
    def poll_reserve_bytes(self) -> int:
        return int(getattr(self._source, "poll_reserve_bytes", 0) or 0)

    @property
    def last_detect_counts(self) -> Mapping[str, int]:
        return getattr(self._source, "last_detect_counts", {}) or {}

    def detect(self, **kw: Any) -> Any:
        return self._source.detect(**kw)

    def invalidate(self) -> None:
        """The roster is read again at the next caption fetch (after a facts run)."""
        invalidate = getattr(self._people, "invalidate", None)
        if callable(invalidate):
            invalidate()

    # ------------------------------------------------------------ the texts
    def fetch_text(self, keys: Sequence[TranscriptKey], **kw: Any) -> dict[Pair, TranscriptText]:
        return self.fetch_text_report(keys, **kw)[0]

    def fetch_text_report(
        self, keys: Sequence[TranscriptKey], **kw: Any
    ) -> tuple[dict[Pair, TranscriptText], list[conv.ConvertStats]]:
        """`fetch_text`, and the counts of each caption text converted."""
        texts, reports = self.fetch_text_checked(keys, detail=False, **kw)
        return texts, [r.stats for r in reports]

    def fetch_text_checked(
        self, keys: Sequence[TranscriptKey], *, detail: bool = True, **kw: Any
    ) -> tuple[dict[Pair, TranscriptText], list[CaptionReport]]:
        """`fetch_text`, and per caption text converted its key, counts and (with `detail`) what
        the check command reads of it (`convert.CallDetail`, memory only)."""
        caption = [k for k in keys if is_caption_id(k.transcript_id)]
        if not caption:
            return self._source.fetch_text(keys, **kw), []
        if not self.settings.on:
            real = [k for k in keys if not is_caption_id(k.transcript_id)]
            out = dict(self._source.fetch_text(real, **kw)) if real else {}
            for k in caption:
                out[_pair(k)] = _refused(k, conv.OFF)
            log.info("caption reader: %d caption keys not read (captions not on)", len(caption))
            return out, []
        texts = self._source.fetch_text(keys, **kw)
        reports = self._read(caption, texts, detail=detail)
        return texts, reports

    def _fetch_text_ahead(self, keys: Sequence[TranscriptKey], **kw: Any) -> AheadFetch | None:
        ahead = self._source.fetch_text_ahead
        caption = [k for k in keys if is_caption_id(k.transcript_id)]
        if not caption:
            return ahead(keys, **kw)
        if not self.settings.on:
            real = [k for k in keys if not is_caption_id(k.transcript_id)]
            result = ahead(real, **kw) if real else AheadFetch({}, 0, 0)
            if result is None:
                return None
            texts = dict(result.texts)
            for k in caption:
                texts[_pair(k)] = _refused(k, conv.OFF)
            return AheadFetch(texts, result.dry_run_bytes, result.bytes_counted)
        result = ahead(keys, **kw)
        if result is None:
            return None
        texts = dict(result.texts)
        if isinstance(result.texts, dict):
            result.texts.clear()  # the raw texts are held only by `texts` from here
        self._read(caption, texts)
        return AheadFetch(texts, result.dry_run_bytes, result.bytes_counted)

    def _read(
        self, caption: Sequence[TranscriptKey], texts: dict[Pair, TranscriptText], *, detail: bool = False
    ) -> list[CaptionReport]:
        """Convert, in place, the caption texts `texts` holds (module text)."""
        present = [k for k in caption if _pair(k) in texts]
        if not present:
            return []
        try:
            if self._people is None:
                raise RosterEmpty("no people lookup")
            roster = self._people.roster()
            if not len(roster):
                raise RosterEmpty("the roster is empty")
            people = self._people.calls(sorted({k.call_id for k in present}))
            keep = self._keep()
        except Exception as exc:
            for k in present:
                texts[_pair(k)] = _refused(k, conv.ERROR)
            log.warning("caption reader: the people could not be read (%s); %d caption texts wait",
                        type(exc).__name__, len(present))  # fmt: skip
            return []
        codes: Counter[str] = Counter()
        stats: list[conv.ConvertStats] = []
        reports: list[CaptionReport] = []
        for k in present:
            raw = texts.pop(_pair(k))
            hubspot_id = raw.hubspot_id
            result = conv.convert(
                raw.text, people.get(k.call_id, CallPeople(None, None)), roster, keep=keep,
                max_chars=self.settings.max_chars, detail=detail,
            )  # fmt: skip
            del raw  # the raw caption text is dropped here
            texts[_pair(k)] = TranscriptText(k.call_id, k.transcript_id, hubspot_id, result.text,
                                             refused=result.refused)  # fmt: skip
            stats.append(result.stats)
            reports.append(CaptionReport(k, result.stats, result.detail))
            if result.refused is not None:
                codes[result.refused] += 1
            elif result.stats.fmt == "plain":
                codes["plain"] += 1
            else:
                codes["converted"] += 1
            if result.stats.error is not None:
                log.warning("caption reader: a conversion failed (%s)", result.stats.error)
        refusals = sorted((c, n) for c, n in codes.items() if c not in ("converted", "plain"))
        log.info(
            "caption reader: %d caption texts: %d converted, %d plain, %d refused (%s); %d names scrubbed; "
            "%dk characters in, %dk out",
            len(present), codes["converted"], codes["plain"], sum(n for _, n in refusals),
            ",".join(f"{c} {n}" for c, n in refusals) or "none",
            sum(s.names_scrubbed for s in stats), sum(s.chars_in for s in stats) // 1000,
            sum(s.chars_out for s in stats) // 1000,
        )  # fmt: skip
        listed = sum(1 for s in stats if s.listed_staff or s.listed_advisor)
        if listed:
            log.info("caption reader: %d caption texts with a listed staff member (%d of them standing in)",
                     listed, sum(1 for s in stats if s.listed_advisor))  # fmt: skip
        return reports
