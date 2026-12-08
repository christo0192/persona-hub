"""The first load of the dials (`python -m hub_worker --load-dials`) against a real Postgres as
role hub_worker: one source query and one transaction per chunk, each lead written once, `loaded`
set only by the last chunk, resume after a failed chunk, restart, removed and erased leads skipped,
kept calls without a call row counted, the lock, and the dry run. Every name and id is invented."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes.fake_bigquery import FakeBigQuery
from psycopg.types.json import Jsonb

import hub_worker.__main__ as cli
from hub_worker.db import connect
from hub_worker.db.lock import SingleInstanceLock
from hub_worker.service import Sources
from hub_worker.sources import CallRow, InMemoryFactsSource, InMemoryTranscriptSource
from hub_worker.sources.bigquery_facts import BigQueryFactsSource
from hub_worker.sources.bq_runner import BigQueryRunner
from hub_worker.sources.facts_config import FactsSourcesConfig
from hub_worker.sources.settings import FactsQuerySettings
from hub_worker.sync.dials_load import PROGRESS, run_dials_load
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 11, 4, 4, 30, tzinfo=UTC)
DAY = timedelta(days=1)
GB = 1_000_000_000
WORKER = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _keep_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "configure_logging", lambda *a, **k: None)


def leads(su, n: int, prefix: str = "LD-") -> list[str]:
    ids = [f"{prefix}{i:05d}" for i in range(1, n + 1)]
    su.execute(
        "insert into private.lead (lead_id, status_bucket, stage)"
        " select u, 'fu', 'followup' from unnest(%s::text[]) u",
        [ids],
    )
    return ids


def dial(call_id: str, lead: str, at: datetime, ms: int = 20_000, **kw) -> CallRow:
    return CallRow(call_id, lead, at, ms, kw.pop("connected", False), False, pa_email=kw.pop("pa", None))


class Recording(InMemoryFactsSource):
    """Records whether the dials were marked loaded while each chunk was read, and can fail once."""

    def __init__(self, su, rows, fail_at: int | None = None):
        super().__init__(call_rows=rows, dials_enabled=True)
        self.su, self.fail_at, self.loaded_seen = su, fail_at, []

    def dials_load(self, lead_ids, cutoff):
        detail = self.su.execute("select detail from private.sync_state where source = 'dials'").fetchone()
        self.loaded_seen.append((detail or [{}])[0].get("loaded"))
        if self.fail_at is not None and len(self.dial_loads) + 1 == self.fail_at:
            self.dial_loads.append((tuple(lead_ids), cutoff))
            raise RuntimeError("source failed in dials_load")
        return super().dials_load(lead_ids, cutoff)


def load(worker_url, source, lines, **kw):
    return run_dials_load(
        lambda: connect(worker_url), source, FactsSettings(), now=NOW, out=lines.append, **kw
    )


def state(su, source: str) -> dict:
    row = su.execute("select detail from private.sync_state where lane = 'facts' and source = %s", [source])
    found = row.fetchone()
    return found[0] if found else {}


def test_load_writes_each_lead_once_and_sets_loaded_last(su, worker_url):
    ids = leads(su, 2_500)
    su.execute("insert into private.person (email, name) values ('advisor.one@example.test', 'Advisor One')")
    rows = [dial(f"D-{n}", lead, NOW - (n % 50) * DAY, pa="advisor.one@example.test") for n, lead in
            enumerate(ids[::7])]  # fmt: skip
    rows.append(dial("D-OLD", ids[0], NOW - 400 * DAY))  # before the cutoff: not read
    src = Recording(su, rows)
    lines: list[str] = []
    result = load(worker_url, src, lines, chunk_leads=1_000)
    assert result.ok and result.finished and result.chunks_run == 3
    # one query per chunk, every lead in exactly one, in id order
    chunks = [c[0] for c in src.dial_loads]
    assert [len(c) for c in chunks] == [1_000, 1_000, 500]
    assert [i for c in chunks for i in c] == sorted(ids)
    assert src.loaded_seen == [False, False, False]  # never loaded while the load runs
    detail = state(su, "dials")
    assert detail["loaded"] is True and detail["keep_days"] == 183
    assert datetime.fromisoformat(detail["kept_from"]) == datetime.fromisoformat("2026-05-05T00:00:00+05:30")
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == len(ids[::7])
    pid = su.execute("select person_id from private.person").fetchone()[0]
    assert su.execute("select count(*) from private.lead_dial where pa_person_ids[1] = %s", [pid]).fetchone()[
        0
    ] == (len(ids[::7]))
    assert state(su, PROGRESS)["finished"] is True and state(su, PROGRESS)["chunks_done"] == 3
    assert len(lines) == 5 and "chunk 1 of 3: leads 1000" in lines[1] and "lead-days" in lines[1]
    assert all("LD-" not in line for line in lines)  # counts only
    # a finished load is not repeated
    again: list[str] = []
    assert load(worker_url, Recording(su, rows), again, chunk_leads=1_000).chunks_run == 0
    assert "already complete" in again[0]


def test_load_resumes_after_failed_chunk(su, worker_url):
    ids = leads(su, 2_100)
    rows = [dial(f"D-{i}", lead, NOW - DAY) for i, lead in enumerate(ids)]
    lines: list[str] = []
    failing = Recording(su, rows, fail_at=2)
    result = load(worker_url, failing, lines, chunk_leads=1_000)
    assert not result.ok and result.chunks_run == 1 and "failed" in lines[-1]
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 1_000
    assert state(su, "dials").get("loaded") is False
    progress = state(su, PROGRESS)
    assert progress["chunks_done"] == 1 and progress["leads_done"] == 1_000 and not progress["finished"]
    # the progress row names no lead (admins see sync_state on the Ops page): a count and a hash
    assert progress["lead_count"] == 2_100 and len(progress["lead_set"]) == 64
    assert not any(lead in str(progress) for lead in ids)
    resumed = Recording(su, rows)
    result = load(worker_url, resumed, lines, chunk_leads=5_000)  # the stored chunk size wins
    assert result.ok and [len(c[0]) for c in resumed.dial_loads] == [1_000, 100]
    assert resumed.dial_loads[0][0][0] == ids[1_000]
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 2_100
    assert state(su, "dials")["loaded"] is True


def test_resume_refuses_when_the_leads_changed_since_the_start(su, worker_url, example_dir):
    ids = leads(su, 2_100)
    rows = [dial(f"D-{i}", lead, NOW - DAY) for i, lead in enumerate(ids)]
    assert not load(worker_url, Recording(su, rows, fail_at=2), [], chunk_leads=1_000).ok
    # between the attempts a facts run adds a lead whose id sorts before the leads already done
    early = leads(su, 1, prefix="LD-0")[0]
    late = [*rows, dial("D-EARLY", early, NOW - 2 * DAY)]
    lines: list[str] = []
    resumed = Recording(su, late)
    result = load(worker_url, resumed, lines, chunk_leads=1_000)
    assert not result.ok and not result.finished and resumed.dial_loads == []  # nothing read
    assert "REFUSED" in lines[-1] and "--load-dials --restart" in lines[-1]
    assert "2100 then, 2101 now" in lines[-1]
    assert state(su, "dials").get("loaded") is False and not state(su, PROGRESS)["finished"]
    # the command line says so with a non-zero exit
    factory = lambda settings, env: Sources(InMemoryTranscriptSource(), Recording(su, late))  # noqa: E731
    assert cli.main(["--load-dials"], _env(example_dir, worker_url), sources_factory=factory) == 1
    # a restart loads every lead, the new one too
    assert load(worker_url, Recording(su, late), [], chunk_leads=1_000, restart=True).ok
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 2_101
    sizes = dict(su.execute("select lead_id, cardinality(dialled_at) from private.lead_dial").fetchall())
    assert sizes[early] == 1
    assert state(su, "dials")["loaded"] is True


def test_load_resolves_advisors_as_the_facts_run_does(su, worker_url):
    """A name two people share in HR is ambiguous for the facts run (advisor not known); the load
    must not give the dials made under that name to whichever person the stored alias names."""
    ids = leads(su, 1)
    su.execute(
        "insert into private.person (email, name) values ('advisor.one@example.test', 'Advisor Shared'),"
        " ('advisor.two@example.test', 'Advisor Shared'), ('advisor.three@example.test', 'Advisor Three')"
    )
    one, three = (
        su.execute("select person_id from private.person where email = %s", [e]).fetchone()[0]
        for e in ("advisor.one@example.test", "advisor.three@example.test")
    )
    # the alias was stored when only the first person had the name
    su.execute(
        "insert into private.owner_alias (alias, person_id, source) values ('Advisor Shared', %s, 'hr_name'),"
        " ('Advisor Three', %s, 'hr_name')",
        [one, three],
    )
    rows = [
        CallRow("D-SHARED", ids[0], NOW - 2 * DAY, 20_000, pa_name="Advisor Shared"),
        CallRow("D-THREE", ids[0], NOW - DAY, 20_000, pa_name="advisor  three"),
    ]
    assert load(worker_url, Recording(su, rows), []).ok
    pas = su.execute("select pa_person_ids from private.lead_dial where lead_id = %s", [ids[0]]).fetchone()[0]
    assert pas == [None, three]


def test_load_restart_unsets_loaded_first(su, worker_url):
    ids = leads(su, 5)
    lines: list[str] = []
    assert load(worker_url, Recording(su, [dial("D-1", ids[0], NOW - DAY)]), lines).ok
    assert state(su, "dials")["loaded"] is True
    src = Recording(su, [dial("D-2", ids[1], NOW - DAY)])
    assert load(worker_url, src, lines, restart=True).ok
    assert src.loaded_seen == [False]
    # each lead's row is its full list again: the dial gone from the source is gone
    rows = dict(su.execute("select lead_id, cardinality(dialled_at) from private.lead_dial").fetchall())
    assert rows == {ids[0]: 0, ids[1]: 1}
    assert state(su, "dials")["loaded"] is True


def test_load_skips_removed_and_erased(su, worker_url):
    ids = leads(su, 4)
    su.execute("update private.lead set removed_at = now() where lead_id = %s", [ids[0]])
    su.execute(
        "insert into private.erasure_suppression (lead_id, requested_by) values (%s, 'test')", [ids[1]]
    )
    src = Recording(su, [dial(f"D-{i}", lead, NOW - DAY) for i, lead in enumerate(ids)])
    assert load(worker_url, src, []).ok
    assert src.dial_loads[0][0] == tuple(ids[2:])
    got = {r[0] for r in su.execute("select lead_id from private.lead_dial").fetchall()}
    assert got == set(ids[2:])


def test_load_counts_kept_not_stored(su, worker_url):
    ids = leads(su, 2)
    su.execute(
        "insert into private.call (call_id, lead_id, started_at, duration_ms, connected)"
        " values ('C-STORED', %s, %s, 400000, true)",
        [ids[0], NOW - 2 * DAY],
    )
    rows = [
        dial("C-STORED", ids[0], NOW - 2 * DAY, 400_000, connected=True),  # kept, stored: a call
        dial("C-MISSING", ids[1], NOW - 3 * DAY, 400_000, connected=True),  # kept, no call row
        dial("D-1", ids[1], NOW - DAY),
    ]
    lines: list[str] = []
    assert load(worker_url, Recording(su, rows), lines).ok
    assert "kept rows 2, kept_not_stored 1" in lines[1]
    assert dict(su.execute("select lead_id, cardinality(dialled_at) from private.lead_dial").fetchall()) == {
        ids[1]: 1
    }


# ---------------------------------------------------------------------------
# The command line
# ---------------------------------------------------------------------------


def _env(example_dir: Path, worker_url: str, **extra: str) -> dict[str, str]:
    env = {
        "HUB_PRIVATE_DIR": str(example_dir),
        "HUB_LOG_SALT": "a-test-salt-of-enough-length",
        "HUB_MASK_REQUIRE_NER": "false",
        "HUB_HEALTH_PORT": "0",
        "HUB_DATABASE_URL": worker_url,
        "HUB_BQ_PROJECT": "test-project",
        "HUB_BQ_TRANSCRIPT_TABLE": "test-project.dataset.table",
        "HUB_CODEX_BIN": str(WORKER / "tests" / "no-model-cli-in-tests"),
    }
    env.update(extra)
    return env


def test_load_refuses_while_lock_held(su, worker_url, example_dir, capsys):
    leads(su, 3)
    src = InMemoryFactsSource(dials_enabled=True)
    factory = lambda settings, env: Sources(InMemoryTranscriptSource(), src)  # noqa: E731
    with SingleInstanceLock(worker_url):
        assert cli.main(["--load-dials"], _env(example_dir, worker_url), sources_factory=factory) == 4
    assert "holds the lock" in capsys.readouterr().err and src.dial_loads == []
    assert state(su, "dials") == {}
    # without the dials on, or with a chunk out of range, it refuses to start
    off = lambda settings, env: Sources(InMemoryTranscriptSource(), InMemoryFactsSource())  # noqa: E731
    assert cli.main(["--load-dials"], _env(example_dir, worker_url), sources_factory=off) == 2
    assert cli.main(["--load-dials", "--chunk-leads", "999"], _env(example_dir, worker_url),
                    sources_factory=factory) == 2  # fmt: skip
    # and it runs when the lock is free
    assert cli.main(["--load-dials"], _env(example_dir, worker_url), sources_factory=factory) == 0
    assert state(su, "dials")["loaded"] is True and len(src.dial_loads) == 1


def test_load_dry_run_reads_nothing(su, worker_url, example_dir, capsys):
    leads(su, 2_500)
    fake = FakeBigQuery(respond=lambda sql, params: [], dry_bytes=900_000_000)
    settings = FactsQuerySettings(dials=True)
    runner = BigQueryRunner(fake, "US", 5 * GB, 20 * GB)
    src = BigQueryFactsSource(FactsSourcesConfig.load(example_dir), runner, settings, now=lambda: NOW)
    factory = lambda s, env: Sources(InMemoryTranscriptSource(), src)  # noqa: E731
    args = ["--load-dials", "--dry-run", "--chunk-leads", "1000"]
    assert cli.main(args, _env(example_dir, worker_url), sources_factory=factory) == 0
    out = capsys.readouterr().out
    assert "900,000,000 bytes" in out and "2500 leads in 3 chunks" in out and "2,700,000,000 bytes" in out
    assert fake.runs() == []  # dry runs only: nothing read or billed
    assert su.execute("select count(*) from private.lead_dial").fetchone()[0] == 0
    assert state(su, "dials") == {} and state(su, PROGRESS) == {}


def test_check_says_whether_the_dials_are_loaded(su, worker_url, example_dir, capsys):
    env = _env(example_dir, worker_url)
    assert cli.main(["--check"], env) == 0
    assert "dials: on, keep 183 days, max 400 a lead; loaded no, kept from not set" in capsys.readouterr().out
    su.execute(
        "insert into private.sync_state (lane, source, detail) values ('facts', 'dials', %s)",
        [Jsonb({"loaded": True, "kept_from": "2026-06-08T00:00:00+05:30"})],
    )
    assert cli.main(["--check"], {**env, "HUB_FACTS_DIALS_KEEP_DAYS": "90"}) == 0
    out = capsys.readouterr().out
    assert "dials: on, keep 90 days, max 400 a lead; loaded yes, kept from 2026-06-08T00:00:00+05:30" in out
    assert cli.main(["--check"], {**env, "HUB_FACTS_DIALS": "off"}) == 0
    assert "dials: off; loaded yes" in capsys.readouterr().out
