"""Writing the warehouse archive: the sources file's `archive` object, the tables checked once, load
jobs only (WRITE_APPEND, NDJSON, the definition's schema, never a query), a failed job, and
`--archive-init` (creates what is missing, a no-op when it exists, a message when the key may
not). Fakes only; no network. Every name is invented."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest
from fakes.fake_archive import FakeArchiveWriter, shape_of

from hub_worker.archive.config import ArchiveConfig, load_archive_config
from hub_worker.archive.mirror import open_spool
from hub_worker.archive.schema import ERASED, TABLE, Field
from hub_worker.archive.writer import (
    JOB_TIMEOUT_S,
    UPLOAD_TIMEOUT_S,
    ArchiveCallFailed,
    ArchiveError,
    ArchiveExpiring,
    ArchiveForbidden,
    ArchiveLoadFailed,
    ArchiveNotReady,
    ArchiveTables,
    GoogleArchiveWriter,
    init_archive,
    missing_columns,
    reason_codes,
)
from hub_worker.config import ConfigError
from hub_worker.private_content import PrivateContentError
from hub_worker.retention.settings import load_archive_settings

EXAMPLE = Path(__file__).resolve().parents[1] / "private.example"
CONFIG = ArchiveConfig("p-proj1.arch.snap_v1", "p-proj1.arch.snap_erased", "p-proj1.arch.snap_latest")


# ------------------------------------------------------------------ the sources file
def test_the_example_names_an_archive_and_a_missing_object_means_not_configured(tmp_path):
    cfg = load_archive_config(EXAMPLE)
    assert cfg is not None and cfg.dataset == "example-project.hub_archive"
    data = json.loads((EXAMPLE / "sources.json").read_text(encoding="utf-8"))
    del data["archive"]
    (tmp_path / "sources.json").write_text(json.dumps(data), encoding="utf-8")
    assert load_archive_config(tmp_path) is None
    assert load_archive_config(tmp_path / "nowhere") is None


@pytest.mark.parametrize(
    "archive, message",
    [
        ("p-proj1.arch.snap", "must be an object"),
        ({"table": "p-proj1.arch.snap"}, "table and erased"),
        ({"table": "p-proj1.arch.snap", "erased": "p-proj1.arch.e", "other": "x"}, "nothing else"),
        ({"table": "snap", "erased": "p-proj1.arch.e"}, "project.dataset.table"),
        ({"table": "p-proj1.arch.snap", "erased": "p-proj1.other.e"}, "one dataset"),
        ({"table": "p-proj1.arch.snap", "erased": "p-proj1.arch.snap"}, "different"),
        ({"table": "p-proj1.arch.snap", "erased": "p-proj1.arch.e", "latest": "p-proj1.arch.e"}, "different"),
    ],
)
def test_a_wrong_archive_object_is_refused(tmp_path, archive, message):
    shutil.copy(EXAMPLE / "sources.json", tmp_path / "sources.json")
    data = json.loads((tmp_path / "sources.json").read_text(encoding="utf-8"))
    data["archive"] = archive
    (tmp_path / "sources.json").write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(PrivateContentError, match=message):
        load_archive_config(tmp_path)


def test_the_view_name_defaults_from_the_table():
    cfg = ArchiveConfig.from_dict({"table": "p-proj1.arch.snap_v1", "erased": "p-proj1.arch.e", "_note": "x"})
    assert cfg.latest == "p-proj1.arch.snap_v1_latest"


# ------------------------------------------------------------------ the tables, checked once
def test_tables_are_checked_once_and_a_missing_or_narrow_table_stops_everything():
    fake = FakeArchiveWriter()
    tables = ArchiveTables(CONFIG, fake)
    with pytest.raises(ArchiveNotReady, match="does not exist"):
        tables.append_snapshots(io.BytesIO(b"{}\n"))
    assert fake.loads == []
    fake.tables[CONFIG.table] = shape_of(TABLE)[:-1]  # promises missing
    fake.tables[CONFIG.erased] = shape_of(ERASED)
    with pytest.raises(ArchiveNotReady, match="lacks 1"):
        tables.ready()
    # a table with more columns than this code writes is fine (the layout only grows)
    fake.tables[CONFIG.table] = [*shape_of(TABLE), *shape_of((Field("later_col", "STRING"),))]
    tables.ready()
    tables.ready()
    assert fake.described.count(CONFIG.table) == 3  # twice refused, once accepted, then never again
    assert tables.append_snapshots(io.BytesIO(b'{"a":1}\n')) == "job_001"
    assert tables.append_erased(io.BytesIO(b'{"b":1}\n')) == "job_002"
    assert [(t, data) for t, _f, data in fake.loads] == [
        (CONFIG.table, b'{"a":1}\n'),
        (CONFIG.erased, b'{"b":1}\n'),
    ]


def test_missing_columns_compares_type_mode_and_nested_fields():
    have = shape_of(TABLE)
    assert missing_columns(have, TABLE) == []
    legacy = [
        s if s.name != "schema_version" else s.__class__("schema_version", "INTEGER", "REQUIRED")
        for s in have
    ]
    assert missing_columns(legacy, TABLE) == []  # the API's legacy type names
    wrong = [s if s.name != "model" else s.__class__("model", "INT64", "NULLABLE") for s in have]
    assert missing_columns(wrong, TABLE) == ["model"]
    calls = next(s for s in have if s.name == "calls")
    narrow = [
        s if s.name != "calls" else s.__class__("calls", "RECORD", "REPEATED", calls.fields[:-1])
        for s in have
    ]
    assert missing_columns(narrow, TABLE) == ["calls.created_at"]


# ------------------------------------------------------------------ the Google adapter (fake client)
class _Job:
    def __init__(self, fail: bool = False, errors=None) -> None:
        self.job_id = "load_job_x1"
        self.errors = errors
        self._fail = fail
        self.waited: list = []

    def result(self, timeout=None):
        self.waited.append(timeout)
        if self._fail:
            raise RuntimeError("Error while reading data, error message: JSON parsing error in row 1")
        return self


class _Client:
    def __init__(self, job: _Job) -> None:
        self.job = job
        self.loads: list = []

    def load_table_from_file(self, fileobj, table, job_config=None, timeout=None):
        from google.cloud.bigquery.client import _check_mode

        _check_mode(fileobj)  # the library's own refusal of a stream it cannot upload
        self.loads.append((fileobj.read(), table, job_config, timeout))
        return self.job

    def query(self, *a, **k):  # pragma: no cover - must never be called
        raise AssertionError("the archive writer must never send query text")


def _writer(job: _Job) -> tuple[GoogleArchiveWriter, _Client]:
    w = GoogleArchiveWriter("p-proj1", None, "US")
    client = _Client(job)
    w._client = client
    return w, client


def _spool(data: bytes):
    f = open_spool()
    f.write(data)
    f.seek(0)
    return f


@pytest.mark.parametrize("size", [1, 12 << 20])  # a tiny load and one larger than any in-memory spool
def test_the_load_file_the_mirror_hands_over_passes_the_librarys_mode_check(size):
    pytest.importorskip("google.cloud.bigquery")
    from google.cloud.bigquery.client import _check_mode

    with _spool(b"x" * (size - 1) + b"\n") as f:
        _check_mode(f)  # raises ValueError for a stream the library refuses
        assert f.read(1) == b"x" or size == 1
    with tempfile.SpooledTemporaryFile(max_size=1 << 20) as memory, pytest.raises(ValueError):
        _check_mode(memory)  # what the first version handed over: refused


def test_the_google_writer_appends_ndjson_with_the_schema_timeouts_and_no_query():
    pytest.importorskip("google.cloud.bigquery")
    from google.cloud import bigquery

    w, client = _writer(_Job())
    with _spool(b'{"x":1}\n') as f:
        assert w.append(CONFIG.table, TABLE, f) == "load_job_x1"
    data, table, config, timeout = client.loads[0]
    assert data == b'{"x":1}\n' and table == CONFIG.table and timeout == UPLOAD_TIMEOUT_S
    assert client.job.waited == [JOB_TIMEOUT_S]
    assert config.write_disposition == bigquery.WriteDisposition.WRITE_APPEND
    assert config.create_disposition == bigquery.CreateDisposition.CREATE_NEVER
    assert config.source_format == bigquery.SourceFormat.NEWLINE_DELIMITED_JSON
    assert config.max_bad_records == 0
    assert [f.name for f in config.schema] == [f.name for f in TABLE]


@pytest.mark.parametrize(
    "job", [_Job(fail=True), _Job(errors=[{"reason": "invalid", "message": "row 1: bad value in snap_v1"}])]
)
def test_a_failed_load_job_raises_without_the_library_text(job):
    pytest.importorskip("google.cloud.bigquery")
    w, _ = _writer(job)
    with _spool(b"{}\n") as f, pytest.raises(ArchiveLoadFailed) as info:
        w.append(CONFIG.table, TABLE, f)
    text = str(info.value)
    assert "row 1" not in text and "snap_v1" not in text and info.value.__cause__ is None
    assert info.value.job_id == "load_job_x1" and "load_job_x1" in text
    assert info.value.reasons == (() if job.errors is None else ("invalid",))


def test_reason_codes_keep_only_short_codes():
    assert reason_codes(
        [{"reason": "invalid", "message": "x"}, {"reason": "bad code with spaces"}, "x", {}]
    ) == ["invalid"]
    assert reason_codes(None) == []


def test_the_fake_writer_refuses_a_stream_the_library_would_refuse():
    # the guard runs without the library, so every environment exercises it
    fake = FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE)})
    with tempfile.SpooledTemporaryFile(max_size=1 << 20) as memory:
        memory.write(b"{}\n")
        memory.seek(0)
        with pytest.raises(ValueError):
            fake.append(CONFIG.table, TABLE, memory)
    with _spool(b"{}\n") as f:
        assert fake.append(CONFIG.table, TABLE, f) == "job_001"


class _Http(Exception):
    def __init__(
        self, code, text="POST https://example.invalid/projects/p-proj1/datasets/arch/tables/snap_v1"
    ):
        super().__init__(text)
        self.code = code


class _Getter:
    def __init__(self, exc):
        self.exc = exc

    def get_table(self, name, timeout=None):
        raise self.exc

    def create_table(self, table, exists_ok=False, timeout=None):
        raise self.exc

    def load_table_from_file(self, *a, **k):
        raise self.exc


def test_the_google_writer_sorts_and_wraps_every_library_error():
    w = GoogleArchiveWriter("p-proj1", None, "US")
    w._client = _Getter(_Http(404))
    assert w.describe(CONFIG.table) is None
    w._client = _Getter(_Http(403))
    with pytest.raises(ArchiveForbidden):
        w.describe(CONFIG.table)
    w._client = _Getter(TimeoutError("read timed out for snap_v1"))
    for call in (lambda: w.describe(CONFIG.table), lambda: w.append(CONFIG.table, TABLE, io.BytesIO(b""))):
        with pytest.raises(ArchiveError) as info:
            call()
        text = str(info.value)
        assert "snap_v1" not in text and "https" not in text and info.value.__cause__ is None
        assert info.value.__suppress_context__


def test_creating_wraps_library_errors_too():
    pytest.importorskip("google.cloud.bigquery")
    w = GoogleArchiveWriter("p-proj1", None, "US")
    w._client = _Getter(_Http(403))
    with pytest.raises(ArchiveForbidden):
        w.create_view(CONFIG.latest, "SELECT 1")
    w._client = _Getter(_Http(500))
    with pytest.raises(ArchiveCallFailed) as info:
        w.create_table(CONFIG.table, TABLE, partition_field="archived_at", cluster_fields=("lead_id",),
                       description="x")  # fmt: skip
    assert "example.invalid" not in str(info.value)


# ------------------------------------------------------------------ --archive-init
def test_init_creates_what_is_missing_and_then_does_nothing():
    fake = FakeArchiveWriter()
    lines: list[str] = []
    assert init_archive(CONFIG, fake, lines.append) == 0
    assert set(fake.tables) == {CONFIG.table, CONFIG.erased} and set(fake.views) == {CONFIG.latest}
    assert fake.tables[CONFIG.table] == shape_of(TABLE)
    assert f"FROM `{CONFIG.table}` s" in fake.views[CONFIG.latest]
    assert lines == [
        "archive init: the snapshot table was created",
        "archive init: the erased-ids table was created",
        "archive init: the latest view was created",
    ]
    lines.clear()
    assert init_archive(CONFIG, fake, lines.append) == 0
    assert all(line.endswith("nothing to do") for line in lines) and len(lines) == 3
    assert not any("p-proj1" in line for line in lines)  # never a name


@pytest.mark.parametrize("flag, text", [("forbid_create", "may not read or create"),
                                        ("forbid_read", "may not read or create"),
                                        ("no_dataset", "dataset does not exist")])  # fmt: skip
def test_init_says_what_the_owner_does_when_the_key_may_not(flag, text):
    fake = FakeArchiveWriter(**{flag: True})
    lines: list[str] = []
    assert init_archive(CONFIG, fake, lines.append) == 1
    assert text in lines[-1] and "p-proj1" not in lines[-1]
    assert fake.tables == {} and fake.views == {}


# ------------------------------------------------------------------ the command line
def test_the_cli_builds_the_archive_only_with_key_and_object(settings, tmp_path):
    from hub_worker.__main__ import build_archive, describe_archive

    assert build_archive(settings, {}) is None  # the example has the object, but no key is set
    line = describe_archive(settings, {})
    assert line.startswith("archive: not configured (no HUB_BQ_ARCHIVE_CREDENTIALS; mode off")
    assert "example-project" not in line and "hub_archive" not in line
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    env = {"HUB_BQ_ARCHIVE_CREDENTIALS": str(key), "HUB_BQ_PROJECT": "p-proj1", "HUB_ARCHIVE_MODE": "on"}
    built = build_archive(settings, env, writer=FakeArchiveWriter())
    assert (
        isinstance(built, ArchiveTables)
        and built.config.table == "example-project.hub_archive.lead_analysis_v1"
    )
    assert isinstance(build_archive(settings, env).writer, GoogleArchiveWriter)  # nothing connects yet
    assert describe_archive(settings, env).startswith("archive: configured (mode on")
    assert "settings invalid" in describe_archive(settings, {"HUB_ARCHIVE_MODE": "sometimes"})


def test_off_reads_nothing_of_the_archive_and_check_reports_the_problem(tmp_path, monkeypatch):
    from hub_worker.__main__ import build_archive, describe_archive
    from hub_worker.config import load_settings

    data = json.loads((EXAMPLE / "sources.json").read_text(encoding="utf-8"))
    data["archive"] = {"table": "not a table"}
    for name in EXAMPLE.iterdir():
        shutil.copy(name, tmp_path / name.name)
    (tmp_path / "sources.json").write_text(json.dumps(data), encoding="utf-8")
    settings = load_settings({"HUB_PRIVATE_DIR": str(tmp_path)})
    missing = {"HUB_BQ_ARCHIVE_CREDENTIALS": str(tmp_path / "no-such-key.json")}
    assert build_archive(settings, {}) is None  # a wrong archive object, mode off: nothing checked
    assert build_archive(settings, missing) is None  # a key path naming no file, mode off
    assert load_archive_settings(missing).mode == "off"
    assert describe_archive(settings, {}).startswith("archive: settings invalid (sources.json: archive")
    with pytest.raises(PrivateContentError):
        build_archive(settings, {"HUB_ARCHIVE_MODE": "dry_run"})  # not off: checked
    plain = load_settings()
    line = describe_archive(plain, missing)
    assert (
        line.startswith("archive: settings invalid (HUB_BQ_ARCHIVE_CREDENTIALS") and "no-such-key" not in line
    )
    with pytest.raises(ConfigError):
        load_archive_settings({**missing, "HUB_ARCHIVE_MODE": "on"})


def test_the_init_command_exit_codes(settings, tmp_path):
    from hub_worker.__main__ import EXIT_CONFIG, archive_init

    lines: list[str] = []
    assert archive_init(settings, {}, writer=FakeArchiveWriter(), out=lines.append) == EXIT_CONFIG
    assert lines == [
        "archive init: not configured (needs HUB_BQ_ARCHIVE_CREDENTIALS and the archive object of "
        "sources.json)"
    ]
    key = tmp_path / "key.json"
    key.write_text("{}", encoding="utf-8")
    env = {"HUB_BQ_ARCHIVE_CREDENTIALS": str(key), "HUB_BQ_PROJECT": "p-proj1"}
    fake = FakeArchiveWriter()
    assert archive_init(settings, env, writer=fake, out=lines.append) == 0
    assert len(fake.tables) == 2 and len(fake.views) == 1

    class Boom(FakeArchiveWriter):
        def describe(self, table):
            raise RuntimeError("Not found: Table example-project:hub_archive.lead_analysis_v1")

    lines.clear()
    assert archive_init(settings, env, writer=Boom(), out=lines.append) == 1
    assert lines == ["archive init FAILED (RuntimeError); nothing else was changed"]


# ------------------------------------------------------------------ table and partition expiration
@pytest.mark.parametrize("found", ["table expiration", "partition expiration"])
def test_an_expiring_snapshot_table_stops_the_mirror_and_init_says_so(found):
    fake = FakeArchiveWriter(tables={CONFIG.table: shape_of(TABLE), CONFIG.erased: shape_of(ERASED)})
    tables = ArchiveTables(CONFIG, fake)
    assert tables.expiry_problem() is None
    tables.ready()
    fake.expiring[CONFIG.table] = found
    assert found in tables.expiry_problem() and "snap_v1" not in tables.expiry_problem()
    with pytest.raises(ArchiveExpiring, match=found):
        ArchiveTables(CONFIG, fake).ready()
    with _spool(b"{}\n") as f, pytest.raises(ArchiveExpiring):
        ArchiveTables(CONFIG, fake).append_snapshots(f)
    assert fake.loads == []
    lines: list[str] = []
    assert init_archive(CONFIG, fake, lines.append) == 1
    assert found in lines[-1] and "refuse to run" in lines[-1]


def test_the_google_writer_reads_both_expirations_from_the_table():
    class _Partitioning:
        def __init__(self, ms):
            self.expiration_ms = ms

    class _Table:
        def __init__(self, expires=None, ms=None):
            self.schema = []
            self.expires = expires
            self.time_partitioning = _Partitioning(ms)

    class _Tables:
        def __init__(self, table):
            self.table = table

        def get_table(self, name, timeout=None):
            return self.table

    w = GoogleArchiveWriter("p-proj1", None, "US")
    both = "table expiration and a partition expiration"
    for table, want in ((_Table(), None), (_Table(ms=86_400_000), "partition expiration"),
                        (_Table(expires="2027-01-01"), "table expiration"),
                        (_Table(expires="2027-01-01", ms=1), both)):  # fmt: skip
        w._client = _Tables(table)
        assert w.expiry(CONFIG.table) == want
