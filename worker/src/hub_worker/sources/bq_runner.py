"""One guarded way to run a BigQuery query (design 4.7), used by the facts source, the
transcript source and the data checks.

Every query:
- must be one read-only statement (`SELECT` or `WITH ... SELECT`); anything else is refused
  before it reaches BigQuery;
- carries its values as query parameters (`Param`); table and column names come from settings
  and are checked before they are placed in the text (see `facts_config`);
- is dry-run first; a dry run over the per-query cap, or one that would pass the total
  allowance, is refused without running;
- runs with `maximum_bytes_billed` set to the per-query cap and in the configured location;
- is recorded (`QueryStat`: name, dry-run bytes, bytes processed and billed) so a run can write
  what it scanned to `sync_run`.

The total allowance is either per process (one-shot commands: the data checks, the facts
backfill) or, for the long-running worker, per calendar day in a given time zone: the count
starts again at midnight there (`day_zone`, with an injected `clock`). The long-running worker
passes its shared day account (`account`, see `sources.bq_day`): every runner of the process
then counts against one of that account's allowances (`kind`), which a restart keeps.

Errors are sorted for the retry rule of design 4.7: `SourceTransientError` (BigQuery 5xx, rate
limits, network and auth transport errors) may be retried by the caller's backoff;
`SourceQueryError` (a 4xx such as a renamed column, or a refused query) fails the run at once.

The BigQuery library is never imported here. `GoogleBigQueryClient` (imported lazily) adapts it;
tests pass a fake with the same two methods.
"""

from __future__ import annotations

import contextlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Protocol

PARAM_TYPES = ("STRING", "INT64", "FLOAT64", "BOOL", "DATE", "TIMESTAMP")
_PARAM_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_STAT_NAME = re.compile(r"[a-z][a-z0-9_]{0,62}")

# Statements and clauses that change something. A read-only query never needs any of them as a
# keyword; column names that merely contain the letters are not matched (word boundaries).
_WRITE_WORDS = re.compile(
    r"\b(insert|update|delete|merge|create|drop|alter|truncate|replace|grant|revoke|export|load|call"
    r"|declare|set|execute|begin|commit|rollback|undrop)\b",
    re.IGNORECASE,
)
_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.DOTALL)
_STRING = re.compile(r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|`[^`]*`")


@dataclass(frozen=True)
class Param:
    """A query parameter. `array` makes it ARRAY<type>."""

    name: str
    type: str
    value: Any
    array: bool = False

    def __post_init__(self) -> None:
        if not _PARAM_NAME.fullmatch(self.name):
            raise ValueError(f"bad parameter name {self.name!r}")
        if self.type not in PARAM_TYPES:
            raise ValueError(f"bad parameter type {self.type!r}")
        if self.array and not isinstance(self.value, (list, tuple)):
            raise ValueError(f"array parameter {self.name} needs a list")


@dataclass(frozen=True)
class QueryStat:
    name: str
    dry_run_bytes: int
    bytes_processed: int = 0
    bytes_billed: int = 0
    ran: bool = False
    refused: str | None = None
    rows: int = 0


class SourceError(RuntimeError):
    """A query to the source failed."""


class SourceQueryError(SourceError):
    """Not worth retrying: a bad query, a missing column or table, a permission problem, or a
    query the guard refused."""


class SourceTransientError(SourceError):
    """Worth retrying with backoff: the service or the network failed for a while."""


class BytesCapExceeded(SourceQueryError):
    """The dry run says the query would scan more than the per-query cap."""


class TotalBytesCapExceeded(SourceQueryError):
    """The process (or, for the long-running worker, the day) has used, or this query would take
    it past, its total byte allowance. `resets_at`, when known, is when the allowance starts
    again (the next midnight of the day's zone); None for a per-process total."""

    def __init__(self, message: str, *, resets_at: datetime | None = None) -> None:
        super().__init__(message)
        self.resets_at = resets_at


class PollReserveRefusal(TotalBytesCapExceeded):
    """A transcript text fetch would leave less of the day's transcripts allowance than the
    reserve kept for detect polls and the nightly sweep (HUB_BQ_POLL_RESERVE_BYTES). Unlike a
    spent allowance it stops text fetches only: polls go on using the reserve. `resets_at` is
    the next 00:00 of the day's zone. On the facts allowance it is a calls refresh that would leave
    less than the reserve kept for today's remaining fixed facts runs (those go on)."""


class QueryTimedOut(SourceTransientError):
    """A query was submitted and the client stopped waiting for it (its time ran out). BigQuery may
    still run and bill it, so the runner counts its dry-run bytes (the cautious side) and the
    client asks BigQuery to cancel it."""


class DayAccountUnavailable(SourceQueryError):
    """The long-running worker's day account (`sources.bq_day`) could not be read or saved, so
    no BigQuery read runs until it can (fail closed: a read is never left uncounted)."""


class ReadOnlyViolation(SourceQueryError):
    """The text is not a single read-only SELECT."""


def is_transient_source_error(exc: BaseException) -> bool:
    return isinstance(exc, SourceTransientError)


_TRANSIENT_HTTP = {429, 500, 502, 503, 504}
_TRANSIENT_REASONS = {"backendError", "rateLimitExceeded", "internalError", "jobBackendError"}
_TRANSIENT_NAMES = {
    "TransportError", "RefreshError", "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout",
    "ChunkedEncodingError", "RetryError", "ServiceUnavailable", "InternalServerError", "BadGateway",
    "GatewayTimeout", "TooManyRequests", "DeadlineExceeded",
}  # fmt: skip


def classify(exc: BaseException) -> bool:
    """True when `exc`, raised by the BigQuery client, is transient (design 4.7: 5xx and network
    errors are retried; a 4xx query error is not). Works on class names and the HTTP code so the
    library need not be imported."""
    if isinstance(exc, SourceError):
        return isinstance(exc, SourceTransientError)
    code = getattr(exc, "code", None)
    if isinstance(code, int):
        if code in _TRANSIENT_HTTP:
            return True
        if code == 403:
            reasons = {e.get("reason") for e in (getattr(exc, "errors", None) or []) if isinstance(e, dict)}
            return bool(reasons & _TRANSIENT_REASONS)
        return False
    names = {cls.__name__ for cls in type(exc).__mro__}
    if names & _TRANSIENT_NAMES:
        return True
    return isinstance(exc, (ConnectionError, TimeoutError))


def _first_line(exc: BaseException, limit: int = 300) -> str:
    text = str(exc).splitlines()[0] if str(exc) else ""
    return f"{type(exc).__name__}: {text[:limit]}"


def check_read_only(sql: str) -> str:
    """Return the statement when it is one read-only SELECT; raise ReadOnlyViolation otherwise.
    Quoted text and comments are ignored when looking for keywords."""
    bare = _STRING.sub("''", _COMMENT.sub(" ", sql)).strip()
    if bare.endswith(";"):
        bare = bare[:-1].rstrip()
    if ";" in bare:
        raise ReadOnlyViolation("one statement only")
    first = bare.split(None, 1)[0].upper() if bare else ""
    if first not in ("SELECT", "WITH", "("):
        raise ReadOnlyViolation("only SELECT queries are allowed")
    found = _WRITE_WORDS.search(bare)
    if found:
        raise ReadOnlyViolation(f"keyword {found.group(1).upper()} is not allowed in a read-only query")
    return sql


class BigQueryClient(Protocol):
    """What the runner needs from BigQuery."""

    def dry_run(self, sql: str, params: Sequence[Param], *, location: str) -> int: ...

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int
    ) -> tuple[list[dict[str, Any]], int, int]:
        """(rows as dicts, bytes processed, bytes billed). A client that takes `timeout_s` (the
        Google one) gets it as a keyword when the caller sets one; on running out of it after the
        query was submitted it raises `QueryTimedOut`."""
        ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


class DayAllowance(Protocol):
    """What the runner needs from the long-running worker's shared day account
    (`sources.bq_day.DayAccount`): one allowance per `kind`, counted across every runner that
    shares the account and kept across a restart."""

    def limit(self, kind: str) -> int: ...

    def used(self, kind: str) -> int: ...

    def begin(self, kind: str, name: str, *, keep: int = 0) -> None: ...

    def admit(self, kind: str, name: str, dry_bytes: int, *, reserve: bool, keep: int = 0) -> None: ...

    def room(self, kind: str, *, keep: int = 0) -> int: ...

    def settle(self, kind: str, reserved: int, used: int) -> None: ...

    def release(self, kind: str, reserved: int) -> None: ...


@dataclass
class BigQueryRunner:
    """Runs guarded queries and keeps the byte account: of this process, or of the current day
    in `day_zone` when that is set (the long-running worker). With `account` set, the day's
    count is the shared day account's allowance `kind` instead of this runner's own (the
    long-running worker: one account for every BigQuery read, kept across a restart)."""

    client: BigQueryClient
    location: str
    max_bytes_per_query: int
    max_bytes_total: int
    stats: list[QueryStat] = field(default_factory=list)
    # billed (or processed, if larger): over the life of this runner, or today when per day
    used_bytes: int = 0
    # None: `max_bytes_total` is for the life of this process. A zone: it is a per-day allowance
    # and `used_bytes` starts again when the calendar day changes in that zone.
    day_zone: tzinfo | None = None
    clock: Callable[[], datetime] = _utc_now
    # the shared day account and the allowance of it this runner counts against (see above)
    account: DayAllowance | None = None
    kind: str = "facts"
    # False: no QueryStat is kept (a runner whose statistics nobody takes, e.g. the transcript
    # source's, would otherwise grow its list all day)
    keep_stats: bool = True
    _day: date | None = field(default=None, init=False, repr=False)

    def _today(self) -> date | None:
        """The current day in `day_zone` (None when the allowance is per process). Starting a new
        day resets the count."""
        if self.day_zone is None:
            return None
        today = self.clock().astimezone(self.day_zone).date()
        if self._day != today:
            self._day = today
            self.used_bytes = 0
        return today

    def use_process_cap(self, max_bytes_total: int) -> None:
        """From now on count per process against `max_bytes_total` (a one-shot command); the
        shared day account, if any, is left alone."""
        self.account = None
        self.day_zone = None
        self._day = None
        self.max_bytes_total = max_bytes_total

    def day_used_bytes(self) -> int:
        """Bytes used so far today (per-day allowance) or in this process."""
        if self.account is not None:
            return self.account.used(self.kind)
        self._today()
        return self.used_bytes

    def cap_bytes(self) -> int:
        """The allowance counted against: the day account's for `kind`, or `max_bytes_total`."""
        return self.account.limit(self.kind) if self.account is not None else self.max_bytes_total

    def _stat(self, stat: QueryStat) -> None:
        if self.keep_stats:
            self.stats.append(stat)

    def _cap_text(self) -> str:
        if self.day_zone is None:
            return f"the total cap of {self.max_bytes_total} for this process"
        return f"the day's cap of {self.max_bytes_total}"

    def _resets_text(self, today: date | None) -> str:
        if today is None or self.day_zone is None:
            return "no more queries in this process"
        nxt = today + timedelta(days=1)
        zone = self.day_zone.tzname(datetime(nxt.year, nxt.month, nxt.day)) or str(self.day_zone)
        return f"it resets at 00:00 {zone} on {nxt.isoformat()}"

    def _guarded_dry_run(
        self, name: str, sql: str, params: Sequence[Param], *, reserve: bool = False, keep: int = 0,
        admit: bool = True, timeout_s: float | None = None,
    ) -> int:  # fmt: skip
        """The checks before a query runs, and its dry run. With the day account and `reserve`,
        the dry-run bytes are held against the allowance until the query settles, so two
        threads cannot both pass the last gap. `keep`: bytes of the day account's allowance the
        query must leave (the poll reserve of text fetches; ignored without the day account).
        `admit` False: no check against the allowance after the dry run (a probe)."""
        if not _STAT_NAME.fullmatch(name):
            raise ValueError(f"bad query name {name!r}")
        check_read_only(sql)
        if self.account is not None:
            try:
                # not read or saved, spent, or no room above `keep`: no dry run
                self.account.begin(self.kind, name, keep=keep)
            except TotalBytesCapExceeded:
                self._stat(QueryStat(name, 0, refused="total cap reached"))
                raise
            except DayAccountUnavailable:
                self._stat(QueryStat(name, 0, refused="day account unavailable"))
                raise
            today = None
        else:
            today = self._today()
            if self.used_bytes >= self.max_bytes_total:
                self._stat(QueryStat(name, 0, refused="total cap reached"))
                used = "today" if today is not None else "this process"
                raise TotalBytesCapExceeded(
                    f"{name}: {used} has used {self.used_bytes} bytes of {self._cap_text()}; "
                    f"{self._resets_text(today)}",
                    resets_at=self._resets_at(today),
                )
        try:
            limit = {"timeout_s": timeout_s} if timeout_s is not None else {}
            dry = int(self.client.dry_run(sql, list(params), location=self.location, **limit) or 0)
        except Exception as exc:
            raise self._wrap(name, exc) from exc
        if dry > self.max_bytes_per_query:
            self._stat(QueryStat(name, dry, refused="over the per-query cap"))
            raise BytesCapExceeded(
                f"{name}: the dry run says {dry} bytes, over the per-query cap of {self.max_bytes_per_query}"
            )
        if not admit:
            return dry
        if self.account is not None:
            try:
                self.account.admit(self.kind, name, dry, reserve=reserve, keep=keep)
            except TotalBytesCapExceeded:
                self._stat(QueryStat(name, dry, refused="would pass the total cap"))
                raise
            return dry
        if self.used_bytes + dry > self.max_bytes_total:
            self._stat(QueryStat(name, dry, refused="would pass the total cap"))
            used = "today" if today is not None else "already"
            raise TotalBytesCapExceeded(
                f"{name}: the dry run says {dry} bytes; with {self.used_bytes} used {used} that passes "
                f"{self._cap_text()}; {self._resets_text(today)}",
                resets_at=self._resets_at(today),
            )
        return dry

    def _resets_at(self, today: date | None) -> datetime | None:
        if today is None or self.day_zone is None:
            return None
        nxt = today + timedelta(days=1)
        return datetime(nxt.year, nxt.month, nxt.day, tzinfo=self.day_zone)

    def dry_run(self, name: str, sql: str, params: Sequence[Param] = ()) -> int:
        """Dry run only: the bytes the query would scan. Nothing runs and nothing is billed."""
        dry = self._guarded_dry_run(name, sql, params)
        self._stat(QueryStat(name, dry))
        return dry

    def probe(
        self,
        name: str,
        sql: str,
        params: Sequence[Param] = (),
        *,
        keep: int = 0,
        timeout_s: float | None = None,
    ) -> int:
        """The bytes a query would scan, from its dry run, with every check before it (read
        only, the day account readable, the kind not spent, room above `keep`) and the per-query
        cap (`BytesCapExceeded`), but without the check against the allowance: the caller
        compares the bytes with `room` and decides. Nothing is held, run or billed, and a probe
        never marks the allowance spent."""
        dry = self._guarded_dry_run(name, sql, params, keep=keep, admit=False, timeout_s=timeout_s)
        self._stat(QueryStat(name, dry))
        return dry

    def room(self, *, keep: int = 0) -> int:
        """Bytes a query may still scan now: what the day account's allowance has left above
        `keep` (counting the holds of running queries), or what this runner's own total has
        left (`keep` is ignored then)."""
        if self.account is not None:
            return self.account.room(self.kind, keep=keep)
        self._today()
        return max(0, self.max_bytes_total - self.used_bytes)

    def query(
        self, name: str, sql: str, params: Sequence[Param] = (), *, keep: int = 0
    ) -> list[dict[str, Any]]:
        return self.query_counted(name, sql, params, keep=keep)[0]

    def query_counted(
        self,
        name: str,
        sql: str,
        params: Sequence[Param] = (),
        *,
        keep: int = 0,
        timeout_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:
        """`query`, also returning (dry-run bytes, bytes counted). `keep`: bytes of the day
        account's allowance the query must leave, else `PollReserveRefusal`. `timeout_s`: how long
        the client may take for the dry run and for the query (None: the client's own). A query
        that ran out of time after it was submitted (`QueryTimedOut`) is counted with its dry-run
        bytes, once: BigQuery may bill it although no rows came back."""
        dry = self._guarded_dry_run(name, sql, params, reserve=True, keep=keep, timeout_s=timeout_s)
        limit = {"timeout_s": timeout_s} if timeout_s is not None else {}
        try:
            rows, processed, billed = self.client.run(
                sql,
                list(params),
                location=self.location,
                maximum_bytes_billed=self.max_bytes_per_query,
                **limit,
            )
        except QueryTimedOut:
            if self.account is not None:
                self.account.settle(self.kind, dry, dry)
            else:
                self._today()
                self.used_bytes += dry
            self._stat(QueryStat(name, dry, refused="timed_out"))
            raise
        except Exception as exc:
            if self.account is not None:
                self.account.release(self.kind, dry)
            self._stat(QueryStat(name, dry, refused="failed"))
            raise self._wrap(name, exc) from exc
        used = max(int(processed or 0), int(billed or 0))
        if self.account is not None:
            # counted and saved; a save that fails stops the next read (fail closed), not this one
            self.account.settle(self.kind, dry, used)
        else:
            self._today()  # a query that ran across midnight counts for the new day
            self.used_bytes += used
        self._stat(QueryStat(name, dry, int(processed or 0), int(billed or 0), ran=True, rows=len(rows)))
        return rows, dry, used

    @staticmethod
    def _wrap(name: str, exc: BaseException) -> SourceError:
        if isinstance(exc, SourceError):
            return exc
        cls = SourceTransientError if classify(exc) else SourceQueryError
        return cls(f"{name}: {_first_line(exc)}")

    def take_stats(self) -> list[QueryStat]:
        """The queries recorded since the last call, and forget them (the byte total stays)."""
        out, self.stats = self.stats, []
        return out


def stats_summary(stats: Sequence[QueryStat], runner: BigQueryRunner | None = None) -> dict[str, Any]:
    """The shape written to `sync_run.rows` under `bq`: totals and bytes per query name; with
    `runner`, also the bytes its allowance has used (`day_used_bytes` when per day, else
    `process_used_bytes`) and that allowance (`day_cap_bytes` or `process_cap_bytes`)."""
    per_query: dict[str, dict[str, int]] = {}
    for s in stats:
        q = per_query.setdefault(s.name, {"queries": 0, "dry_run_bytes": 0, "bytes_billed": 0})
        q["queries"] += 1
        q["dry_run_bytes"] += s.dry_run_bytes
        q["bytes_billed"] += s.bytes_billed
    out: dict[str, Any] = {
        "queries": sum(1 for s in stats if s.ran),
        "refused": sum(1 for s in stats if s.refused),
        "bytes_processed": sum(s.bytes_processed for s in stats),
        "bytes_billed": sum(s.bytes_billed for s in stats),
        "per_query": per_query,
    }
    if runner is not None:
        scope = "process" if runner.day_zone is None and runner.account is None else "day"
        out[f"{scope}_used_bytes"] = runner.day_used_bytes()
        out[f"{scope}_cap_bytes"] = runner.cap_bytes()
    return out


# ---------------------------------------------------------------------------------------------
# The adapter to the real library (imported only when a client is first needed)
# ---------------------------------------------------------------------------------------------

BQ_SCOPE = "https://www.googleapis.com/auth/bigquery"


def make_google_client(project: str, credentials_path: Any, location: str) -> Any:
    """A google.cloud.bigquery.Client. Running a query (a job) needs the `bigquery` scope: the
    read-only scope cannot insert jobs, even dry runs. What the key may read is decided by the
    service account's roles; what the worker may run is decided by `check_read_only`."""
    from google.cloud import bigquery

    credentials = None
    if credentials_path is not None:
        from google.oauth2 import service_account

        credentials = service_account.Credentials.from_service_account_file(
            str(credentials_path), scopes=[BQ_SCOPE]
        )
    return bigquery.Client(project=project, credentials=credentials, location=location)


def _to_library(params: Sequence[Param]) -> list[Any]:
    from google.cloud import bigquery

    out: list[Any] = []
    for p in params:
        if p.array:
            out.append(bigquery.ArrayQueryParameter(p.name, p.type, list(p.value)))
        else:
            out.append(bigquery.ScalarQueryParameter(p.name, p.type, p.value))
    return out


def _plain(value: Any) -> Any:
    return value


_TIMEOUT_NAMES = {
    "TimeoutError",
    "Timeout",
    "ReadTimeout",
    "ConnectTimeout",
    "DeadlineExceeded",
    "RetryError",
}


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or bool({c.__name__ for c in type(exc).__mro__} & _TIMEOUT_NAMES)


class GoogleBigQueryClient:
    """`BigQueryClient` over google-cloud-bigquery. `timeout_s`: the most any one call may take
    (None: the library's defaults, which wait and retry for minutes). With a time set (here or
    per call, the smaller wins) every request of the call gets it, retries stop at it, and a
    failed job is not re-submitted. A query whose result is not back in time is cancelled on the
    server (best effort) and `QueryTimedOut` is raised: it was submitted, so it may be billed."""

    def __init__(self, client: Any, timeout_s: float | None = None) -> None:
        self._client = client
        self._timeout_s = timeout_s

    def _time(self, timeout_s: float | None) -> float | None:
        times = [t for t in (self._timeout_s, timeout_s) if t is not None]
        return max(0.1, min(times)) if times else None

    @staticmethod
    def _bounded(t: float | None) -> dict[str, Any]:
        if t is None:
            return {}
        from google.cloud.bigquery.retry import DEFAULT_RETRY

        return {"timeout": t, "retry": DEFAULT_RETRY.with_deadline(t), "job_retry": None}

    def dry_run(
        self, sql: str, params: Sequence[Param], *, location: str, timeout_s: float | None = None
    ) -> int:
        from google.cloud import bigquery

        config = bigquery.QueryJobConfig(
            dry_run=True, use_query_cache=False, query_parameters=_to_library(params)
        )
        job = self._client.query(
            sql, job_config=config, location=location, **self._bounded(self._time(timeout_s))
        )
        return int(job.total_bytes_processed or 0)

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int,
        timeout_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:  # fmt: skip
        from google.cloud import bigquery

        config = bigquery.QueryJobConfig(
            query_parameters=_to_library(params), maximum_bytes_billed=int(maximum_bytes_billed)
        )
        t = self._time(timeout_s)
        bounded = self._bounded(t)
        job = self._client.query(sql, job_config=config, location=location, **bounded)
        if t is None:
            result = job.result()
            rows = [{k: _plain(v) for k, v in row.items()} for row in result]
            return rows, int(job.total_bytes_processed or 0), int(job.total_bytes_billed or 0)
        try:
            result = job.result(timeout=t, retry=bounded["retry"], job_retry=None)
            rows = [{k: _plain(v) for k, v in row.items()} for row in result]
        except Exception as exc:
            if not _is_timeout(exc):
                raise
            with contextlib.suppress(Exception):  # best effort: the bytes are counted whatever happens
                job.cancel(timeout=min(t, 10.0))
            raise QueryTimedOut(f"the query was submitted and gave no result within {t:g} s") from None
        return rows, int(job.total_bytes_processed or 0), int(job.total_bytes_billed or 0)


class LazyGoogleClient:
    """`GoogleBigQueryClient` created on the first query, so a process can start (and `--check`
    can run) without the library or the key being touched."""

    def __init__(
        self, project: str, credentials_path: Any, location: str, timeout_s: float | None = None
    ) -> None:
        self._args = (project, credentials_path, location)
        self._timeout_s = timeout_s
        self._client: GoogleBigQueryClient | None = None

    def _get(self) -> GoogleBigQueryClient:
        if self._client is None:
            self._client = GoogleBigQueryClient(make_google_client(*self._args), self._timeout_s)
        return self._client

    def dry_run(
        self, sql: str, params: Sequence[Param], *, location: str, timeout_s: float | None = None
    ) -> int:
        return self._get().dry_run(sql, params, location=location, timeout_s=timeout_s)

    def run(
        self, sql: str, params: Sequence[Param], *, location: str, maximum_bytes_billed: int,
        timeout_s: float | None = None,
    ) -> tuple[list[dict[str, Any]], int, int]:  # fmt: skip
        return self._get().run(
            sql, params, location=location, maximum_bytes_billed=maximum_bytes_billed, timeout_s=timeout_s
        )


def as_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])
