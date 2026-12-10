"""Teams from the pod mapping, in the facts run, against a real Postgres as role hub_worker with
the in-memory facts source: what is stored, the guards, HR mode against pod mode, the teams lock,
the heartbeat of a long facts tick and the batched re-check. Every name and label is invented."""

from __future__ import annotations

import itertools
import re
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from factories import add_call, add_india_ids, add_lead, job_rows

from hub_worker.db import transaction
from hub_worker.sources import (
    InMemoryFactsSource,
    InMemoryTranscriptSource,
    LeadRow,
    PersonRow,
    TranscriptRow,
)
from hub_worker.sources.facts import CallRow, PodMapRow
from hub_worker.status_map import StatusMap
from hub_worker.sync import poller
from hub_worker.sync.beat import Beater
from hub_worker.sync.facts import run_facts_sync
from hub_worker.sync.settings import FactsSettings

NOW = datetime(2026, 12, 9, 4, 30, tzinfo=UTC)
DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
TEAMS_LOCK = 7310245188022


@pytest.fixture
def status_map(example_dir) -> StatusMap:
    return StatusMap.load(example_dir)


@pytest.fixture
def teams(su: psycopg.Connection) -> Iterator[None]:
    """The team switch is back on HR after the test (the database fixture keeps app flags)."""
    su.execute("delete from private.pod_leader")
    su.execute("update private.app_flag set value = '\"hr\"'::jsonb where name = 'team_source'")
    yield
    su.execute("update private.app_flag set value = '\"hr\"'::jsonb where name = 'team_source'")
    su.execute("delete from private.pod_leader")


def people() -> list[PersonRow]:
    return [
        PersonRow("manager.a@example.test", "Manager Alpha", level="L4", role_hr="Manager", pod="Pod A"),
        PersonRow("leader.b@example.test", "Leader Beta", level="L4", role_hr="Manager", pod="Pod B"),
        PersonRow("advisor.1@example.test", "Advisor One", pa_name="Adv One", manager_name="Manager Alpha",
                  pod="Pod A"),
        PersonRow("advisor.2@example.test", "Advisor Two", manager_email="manager.a@example.test",
                  pod="Pod A"),
        PersonRow("advisor.3@example.test", "Advisor Three", manager_email="leader.b@example.test",
                  pod="Pod B"),
    ]  # fmt: skip


def leads() -> list[LeadRow]:
    return [
        LeadRow("200001", cycle_created_at=NOW - 5 * DAY, owner_name="Advisor One", pod="Crm Pod 1",
                lead_status="chasing"),
        LeadRow("200002", cycle_created_at=NOW - 4 * DAY, owner_name="Advisor Two", pod="Crm Pod 2",
                lead_status="chasing"),
        LeadRow("200003", cycle_created_at=NOW - 3 * DAY, owner_name="Advisor Three", pod="Crm Pod 3",
                lead_status="chasing"),
        LeadRow("200004", cycle_created_at=NOW - 2 * DAY, owner_name="Somebody Unknown", pod="Crm Pod 4",
                lead_status="chasing"),
    ]  # fmt: skip


def mapping(**moves: str | None) -> list[PodMapRow]:
    """Advisor One in Pod B (by PA name), Advisor Two in Pod A, Advisor Three has no row, one name
    matches nobody; `moves` changes a spelling's label."""
    labels = {"adv one": "Pod B", "advisor two": "Pod A", "nobody known": "Pod A"}
    labels.update(moves)
    return [
        PodMapRow(k, k.title(), v, 1 if v else 0, 1) for k, v in sorted(labels.items())
    ]


def source(**kw: Any) -> InMemoryFactsSource:
    kw.setdefault("pod_rows", mapping())
    return InMemoryFactsSource(
        people_rows=people(),
        lead_rows=leads(),
        dials_enabled=False,
        pod_managers_pod="Pod Managers",
        pod_no_leader_pods=("Pod Managers", "Pod Exited"),
        **kw,
    )


def run(wconn, src, status_map, **kw: Any):
    settings = kw.pop("settings", FactsSettings())
    return run_facts_sync(wconn, src, status_map, settings, now=kw.pop("now", NOW), **kw)


def pid(su, email: str) -> int:
    return su.execute("select person_id from private.person where email = %s", [email]).fetchone()[0]


def persons(su) -> dict[str, tuple]:
    return {
        r[0]: tuple(r[1:])
        for r in su.execute(
            "select email, mapped_pod, map_state, team_pod, team_manager_id, team_from from private.person"
        ).fetchall()
    }


def lead_rows(su) -> dict[str, tuple]:
    return {
        r[0]: tuple(r[1:])
        for r in su.execute(
            "select lead_id, owner_person_id, manager_person_id, pod, row_hash, xmin::text from private.lead"
        ).fetchall()
    }


def members(su) -> dict[str, tuple]:
    return {
        r[0]: tuple(r[1:])
        for r in su.execute("select pa_key, pod, pod_state, match_state, person_id from private.pod_member")
    }


def pod_state(su) -> dict[str, Any] | None:
    row = su.execute(
        "select detail from private.sync_state where lane = 'facts' and source = 'pod_mapping'"
    ).fetchone()
    return None if row is None else row[0]


def last_rows(su) -> dict[str, Any]:
    return su.execute(
        "select rows from private.sync_run where lane = 'facts' order by run_id desc limit 1"
    ).fetchone()[0]


def decide(su, pod: str, leader_email: str | None) -> None:
    su.execute(
        "insert into private.pod_leader (pod_key, pod, decision, leader_person_id, decided_by)"
        " values (lower(%s), %s, %s, %s, 'admin@example.test')",
        [pod, pod, "leader" if leader_email else "no_leader",
         pid(su, leader_email) if leader_email else None],
    )


def to_pods(su) -> None:
    su.execute("update private.app_flag set value = '\"pod\"'::jsonb where name = 'team_source'")


# ------------------------------------------------------------------ storing


def test_first_run_stores_mapping_and_person_states(wconn, su, status_map, teams):
    report = run(wconn, source(), status_map)
    one, two = pid(su, "advisor.1@example.test"), pid(su, "advisor.2@example.test")
    assert members(su) == {
        "adv one": ("Pod B", "ok", "pa_name", one),
        "advisor two": ("Pod A", "ok", "alias", two),
        "nobody known": ("Pod A", "ok", "none", None),
    }
    p = persons(su)
    assert p["advisor.1@example.test"][:2] == ("Pod B", "pa_name")
    assert p["advisor.2@example.test"][:2] == ("Pod A", "alias")
    assert p["advisor.3@example.test"][:2] == (None, "no_row")
    # HR mode: every person's team is today's HR manager, no team pod
    assert p["advisor.1@example.test"][2:] == (None, pid(su, "manager.a@example.test"), "hr")
    detail = pod_state(su)
    assert detail is not None
    assert {k: detail[k] for k in ("status", "reason", "spellings", "with_pod", "labels", "good_with_pod",
                                   "team_source", "managers_pod", "no_leader_pods")} == {
        "status": "ok", "reason": None, "spellings": 3, "with_pod": 3, "labels": 2, "good_with_pod": 3,
        "team_source": "hr", "managers_pod": "Pod Managers", "no_leader_pods": ["Pod Managers", "Pod Exited"],
    }  # fmt: skip
    assert detail["last_good_at"] == detail["read_at"]
    rows = last_rows(su)
    assert (rows["pod_map_status"], rows["team_source"], rows["pod_map_spellings"]) == ("ok", "hr", 3)
    assert (rows["active_by_pa_name"], rows["active_by_alias"], rows["active_no_row"]) == (1, 1, 3)
    assert rows["spellings_unmatched"] == 1 and report.ok
    # a second run of the same snapshot writes nothing more
    run(wconn, source(), status_map)
    assert last_rows(su)["pod_members_written"] == 0 and last_rows(su)["people_pod_updated"] == 0


@pytest.mark.parametrize("with_key", [False, True])
def test_hr_mode_run_writes_no_lead(wconn, su, status_map, teams, with_key):
    src = source() if with_key else source(pod_rows=None)
    run(wconn, src, status_map)
    first = lead_rows(su)
    manager = pid(su, "manager.a@example.test")
    assert first["200001"][1:3] == (manager, "Crm Pod 1")  # HR manager and the CRM pod
    assert first["200003"][1:3] == (pid(su, "leader.b@example.test"), "Crm Pod 3")
    assert first["200004"][:3] == (None, None, "Crm Pod 4")
    run(wconn, source() if with_key else source(pod_rows=None), status_map)
    assert lead_rows(su) == first  # same hashes, same row versions: nothing rewritten
    assert last_rows(su)["leads_updated"] == 0 and last_rows(su)["lead_owners_updated"] == 0


def test_with_and_without_the_key_the_leads_are_the_same(wconn, su, status_map, teams):
    run(wconn, source(pod_rows=None), status_map)
    without = {k: v[:4] for k, v in lead_rows(su).items()}
    without_people = {k: v[2:] for k, v in persons(su).items()}
    run(wconn, source(), status_map)  # the key added: people placed, leads untouched
    assert {k: v[:4] for k, v in lead_rows(su).items()} == without
    assert {k: v[2:] for k, v in persons(su).items()} == without_people
    assert last_rows(su)["leads_updated"] == 0 and last_rows(su)["teams_people_changed"] == 0


def test_mapping_not_configured_writes_nothing(wconn, su, status_map, teams):
    src = source(pod_rows=None)
    run(wconn, src, status_map)
    assert src.pod_reads == 0
    assert members(su) == {} and pod_state(su) is None
    assert {v[1] for v in persons(su).values()} == {"not_loaded"}
    rows = last_rows(su)
    assert rows["pod_map_status"] == "off" and rows["team_source"] == "hr"
    assert not any(k.startswith(("pod_map_spellings", "active_by")) for k in rows)


# ------------------------------------------------------------------ pod mode


def test_pod_mode_run_sets_managers_from_leaders(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    decide(su, "Pod A", "manager.a@example.test")
    decide(su, "Pod B", "leader.b@example.test")
    to_pods(su)
    run(wconn, source(), status_map)
    m, b = pid(su, "manager.a@example.test"), pid(su, "leader.b@example.test")
    rows = lead_rows(su)
    assert rows["200001"][1:3] == (b, "Pod B")  # mapped to Pod B: its leader, its pod
    assert rows["200002"][1:3] == (m, "Pod A")
    assert rows["200003"][1:3] == (b, "Pod B")  # no row: the HR pod, Pod B
    assert rows["200004"][:3] == (None, None, "Crm Pod 4")  # unknown owner: CRM pod
    p = persons(su)
    assert p["advisor.3@example.test"][2:] == ("Pod B", b, "hr_fallback")
    assert p["manager.a@example.test"][2:] == ("Pod A", None, "hr_fallback")  # never their own manager
    assert last_rows(su)["team_source"] == "pod"
    assert pod_state(su)["team_source"] == "pod"
    # no lead is out of step with its owner's team
    assert su.execute("select private.team_preview('pod')").fetchone()[0]["leads_changing"] == 0


def test_pod_move_in_sheet_moves_leads_at_next_run(wconn, su, status_map, teams):
    # 200005 is stored but outside this run's working set (an India lead read by the owner fix)
    outside = LeadRow("200005", cycle_created_at=NOW - 300 * DAY, owner_name="Adv One", pod="Crm Pod 5",
                      lead_status="chasing")  # fmt: skip
    src = source()
    src.lead_rows = [*leads(), outside]
    run(wconn, src, status_map)
    decide(su, "Pod A", "manager.a@example.test")
    decide(su, "Pod B", "leader.b@example.test")
    to_pods(su)
    rest = source(india_ids={"200001", "200002", "200003", "200004", "200005"})
    run(wconn, rest, status_map)
    b, m = pid(su, "leader.b@example.test"), pid(su, "manager.a@example.test")
    assert lead_rows(su)["200005"][1:3] == (b, "Pod B")
    # the sheet moves Advisor One to Pod A: both leads move manager and pod in one run
    ids = {"200001", "200002", "200003", "200004", "200005"}
    moved = source(india_ids=ids, pod_rows=mapping(**{"adv one": "Pod A"}))
    run(wconn, moved, status_map)
    rows = lead_rows(su)
    assert rows["200001"][1:3] == (m, "Pod A")
    assert rows["200005"][1:3] == (m, "Pod A")
    assert last_rows(su)["lead_owners_updated"] == 1


def test_lead_pod_follows_owner_team_pod_in_pod_mode_and_crm_pod_in_hr_mode(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    decide(su, "Pod A", "manager.a@example.test")
    decide(su, "Pod B", None)  # no leader: nobody manages it
    to_pods(su)
    run(wconn, source(), status_map)
    rows = lead_rows(su)
    assert rows["200001"][1:3] == (None, "Pod B")
    assert rows["200002"][2] == "Pod A"
    su.execute("update private.app_flag set value = '\"hr\"'::jsonb where name = 'team_source'")
    run(wconn, source(), status_map)
    rows = lead_rows(su)
    assert rows["200001"][1:3] == (pid(su, "manager.a@example.test"), "Crm Pod 1")
    assert rows["200002"][2] == "Crm Pod 2"


def test_the_nightly_access_check_passes_after_a_pod_mode_run(wconn, su, status_map, teams):
    from hub_worker.access_check import run_access_check
    from hub_worker.db.connection import DEFAULT_TIMEOUTS

    su.execute(
        "update private.app_flag set value = '\"example.test\"'::jsonb where name = 'allowed_email_domain'"
    )
    try:
        run(wconn, source(), status_map)
        decide(su, "Pod A", "manager.a@example.test")
        decide(su, "Pod B", "leader.b@example.test")
        to_pods(su)
        run(wconn, source(), status_map)
        users = ("manager.a", "leader.b", "advisor.1", "advisor.3")
        for i, email in enumerate(f"{u}@example.test" for u in users):
            su.execute(
                "insert into private.app_user (user_id, email) values (%s, %s)",
                [f"00000000-0000-0000-0000-0000000002{i:02d}", email],
            )
        result = run_access_check(wconn, DEFAULT_TIMEOUTS)
        assert result.users_checked == 4 and result.ok, result.differences
        # a lead whose manager is not its owner's pod leader is a difference
        # (written past the team trigger, as an older writer or a fault would)
        su.execute("set session_replication_role = replica")
        try:
            su.execute(
                "update private.lead set manager_person_id = %s where lead_id = '200002'",
                [pid(su, "leader.b@example.test")],
            )
        finally:
            su.execute("set session_replication_role = origin")
        assert not run_access_check(wconn, DEFAULT_TIMEOUTS).ok
    finally:
        su.execute(
            "delete from private.app_user where user_id::text like '00000000-0000-0000-0000-0000000002%'"
        )
        su.execute("update private.app_flag set value = 'null'::jsonb where name = 'allowed_email_domain'")


# ------------------------------------------------------------------ the guards


def test_mapping_error_keeps_last_good_and_run_succeeds(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    good, good_people, good_state = members(su), persons(su), pod_state(su)
    report = run(wconn, source(fail_on="pod_mapping"), status_map, now=NOW + DAY)
    assert report.ok
    assert members(su) == good and persons(su) == good_people
    detail = pod_state(su)
    assert (detail["status"], detail["reason"]) == ("error", "RuntimeError")
    assert detail["last_good_at"] == good_state["last_good_at"]
    assert detail["read_at"] != detail["last_good_at"]
    assert detail["good_with_pod"] == 3 and detail["spellings"] == 3
    assert last_rows(su)["pod_map_status"] == "error"


def test_mapping_empty_keeps_last_good(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    good = members(su)
    empty = [PodMapRow("adv one", "Adv One", None, 0, 1)]
    for rows in ([], empty):
        report = run(wconn, source(pod_rows=rows), status_map, allow_shrink=True)
        assert report.ok and members(su) == good
        assert (pod_state(su)["status"], pod_state(su)["reason"]) == ("held", "empty")


def test_mapping_shrink_held_then_allow_shrink_accepts(wconn, su, status_map, teams):
    settings = FactsSettings(pod_map_guard_min=2)
    run(wconn, source(), status_map, settings=settings)
    small = [PodMapRow("adv one", "Adv One", "Pod B", 1, 1)]
    run(wconn, source(pod_rows=small), status_map, settings=settings)
    assert (pod_state(su)["status"], pod_state(su)["reason"]) == ("held", "shrank")
    assert len(members(su)) == 3
    run(wconn, source(pod_rows=small), status_map, settings=settings, allow_shrink=True)
    assert pod_state(su)["status"] == "ok" and list(members(su)) == ["adv one"]
    assert last_rows(su)["pod_members_deleted"] == 2
    assert persons(su)["advisor.2@example.test"][:2] == (None, "no_row")


def test_too_many_pods_held(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    shifted = [PodMapRow(f"advisor {i}", f"Advisor {i}", f"Label {i}", 1, 1) for i in range(41)]
    run(wconn, source(pod_rows=shifted), status_map, allow_shrink=True)
    assert (pod_state(su)["status"], pod_state(su)["reason"]) == ("held", "too_many_pods")
    assert len(members(su)) == 3


def test_new_hr_person_placed_from_stored_mapping_while_held(wconn, su, status_map, teams):
    src = source()
    src.people_rows = [p for p in people() if p.email != "advisor.2@example.test"]
    run(wconn, src, status_map)
    assert members(su)["advisor two"][2:] == ("none", None)
    run(wconn, source(fail_on="pod_mapping"), status_map)  # the new HR person arrives; the sheet fails
    two = pid(su, "advisor.2@example.test")
    assert members(su)["advisor two"] == ("Pod A", "ok", "alias", two)
    assert persons(su)["advisor.2@example.test"][:2] == ("Pod A", "alias")


def test_failure_later_in_run_rolls_back_mapping_and_teams(wconn, su, status_map, teams):
    run(wconn, source(pod_rows=None), status_map)
    bad = CallRow("C-BAD", "200001", datetime(2026, 12, 8, 10, 0), 600_000, True, True)  # no offset
    with pytest.raises(ValueError):
        run(wconn, source(call_rows=[bad]), status_map)
    assert members(su) == {} and pod_state(su) is None
    assert {v[1] for v in persons(su).values()} == {"not_loaded"}


def test_a_bad_row_in_the_store_step_is_counted_not_fatal(wconn, su, status_map, teams, monkeypatch):
    from hub_worker.sync import pods as podmod

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("x")

    run(wconn, source(), status_map)
    good = members(su)
    monkeypatch.setattr(podmod, "match_people", broken)
    report = run(wconn, source(pod_rows=mapping(**{"advisor two": "Pod B"})), status_map)
    assert report.ok and members(su) == good
    assert (pod_state(su)["status"], pod_state(su)["reason"]) == ("error", "write_KeyError")
    assert lead_rows(su)["200001"][2] == "Crm Pod 1"


# ------------------------------------------------------------------ the teams lock


def test_run_waits_for_admin_lock_and_admin_refused_during_run(wconn, su, status_map, teams, hub_db):
    run(wconn, source(), status_map)
    holder = psycopg.connect(hub_db[0], autocommit=False)
    try:
        holder.execute("select pg_advisory_xact_lock(%s)", [TEAMS_LOCK])
        done = threading.Event()
        errors: list[BaseException] = []

        def go() -> None:
            try:
                run(wconn, source(), status_map)
            except BaseException as exc:  # pragma: no cover - reported below
                errors.append(exc)
            finally:
                done.set()

        worker = threading.Thread(target=go)
        worker.start()
        time.sleep(1.0)
        assert not done.is_set()  # the run waits for the lock
        holder.rollback()
        worker.join(30)
        assert done.is_set() and not errors
    finally:
        holder.close()
    # while a run holds the lock, an admin team change is refused at once
    with transaction(wconn):
        wconn.execute("select worker.lock_teams()")
        with pytest.raises(psycopg.errors.ObjectNotInPrerequisiteState) as caught:
            su.execute("select private.teams_lock_or_busy()")
        assert caught.value.diag.message_detail == "sync_running"


# ------------------------------------------------------------------ heartbeat


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.beater: Beater | None = None

    def __call__(self) -> float:
        return self.t

    def work(self, seconds: float) -> None:
        """`seconds` of work in steps of 10 s, each seen by the running stage's helper thread."""
        for _ in range(int(seconds // 10)):
            self.t += 10
            deadline = time.monotonic() + 5
            while self.beater is not None and (self.beater.observed or 0) < self.t:
                assert time.monotonic() < deadline, "no stage was running while the source worked"
                time.sleep(0.001)


class SlowSource(InMemoryFactsSource):
    """Every read of the source takes minutes of (fake) time."""

    clock: FakeClock | None = None

    def _slow(self, seconds: float) -> None:
        assert self.clock is not None
        self.clock.work(seconds)

    def people(self):  # type: ignore[no-untyped-def]
        self._slow(120)
        return super().people()

    def pod_mapping(self):  # type: ignore[no-untyped-def]
        self._slow(60)
        return super().pod_mapping()

    def leads(self):  # type: ignore[no-untyped-def]
        self._slow(180)
        return super().leads()

    def calls(self, since):  # type: ignore[no-untyped-def]
        self._slow(180)
        return super().calls(since)

    def activity(self, since):  # type: ignore[no-untyped-def]
        self._slow(60)
        return super().activity(since)

    def lookup_leads(self, lead_ids):  # type: ignore[no-untyped-def]
        self._slow(90)
        return super().lookup_leads(lead_ids)


def test_a_ten_minute_facts_tick_keeps_the_heartbeat_under_a_minute(
    wconn, su, status_map, teams, monkeypatch
):
    for i in range(7):  # gone from the source for runs: the run looks them up directly
        add_lead(su, f"OLD{i}")
        su.execute("update private.lead set missing_runs = 5 where lead_id = %s", [f"OLD{i}"])
    src = SlowSource(people_rows=people(), lead_rows=leads(), dials_enabled=False, pod_rows=mapping())
    tsrc = InMemoryTranscriptSource()
    for i in range(7):
        tsrc.add(TranscriptRow(f"U-{i}", "t1", f"UNKNOWN{i}", "completed", NOW - DAY, NOW - DAY))
    poller.poll(wconn, tsrc, now=NOW)
    clock = FakeClock()
    src.clock = clock
    beats: list[float] = []
    beater = Beater(lambda: beats.append(clock()), clock=clock, poll_s=0.001)
    clock.beater = beater
    # each re-check batch takes 45 s of (fake) time
    real = poller._evaluate_open

    def slow_batch(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        clock.t += 45

    monkeypatch.setattr(poller, "_evaluate_open", slow_batch)
    start = clock()
    # the loop body of Service.sync_facts, with the same calls
    run(wconn, src, status_map, beat=beater)
    beater()
    report = poller.recheck_open(wconn, now=NOW, beat=beater, batch_size=2)
    end = clock()
    assert end - start >= 600  # a facts tick of more than ten minutes
    points = [start, *beats, end]
    assert max(b - a for a, b in itertools.pairwise(points)) <= 60
    assert report.still_open == 7


# ------------------------------------------------------------------ the re-check in batches


def seed_open_rows(su, wconn) -> None:
    t0 = NOW - 3 * DAY
    for lead_id, minutes in (("LQ", 10), ("LS", 1), ("LT", 10)):
        add_india_ids(su, lead_id)
        add_lead(su, lead_id)
        add_call(su, f"{lead_id}-1", lead_id, t0, minutes * 60_000)
    add_india_ids(su, "LW")
    add_lead(su, "LW")  # loaded, its call not
    src = InMemoryTranscriptSource()
    rows = [
        ("LQ-1", "t1", "LQ"), ("LQ-1", "t2", "LQ"), ("LS-1", "t1", "LS"), ("LT-1", "t1", "LT"),
        ("LW-1", "t1", "LW"), ("U-1", "t1", "UNKNOWN1"), ("U-2", "t1", "UNKNOWN2"), ("U-3", "t1", None),
        ("LQ-9", "t1", "LQ"),
    ]  # fmt: skip
    for i, (call_id, tid, lead_id) in enumerate(rows):
        src.add(TranscriptRow(call_id, tid, lead_id, "completed", t0 + timedelta(minutes=i), t0))
    poller.poll(wconn, src, now=t0 + timedelta(hours=1))
    # leads and calls arrive after the poll: the re-check finds them
    add_india_ids(su, "UNKNOWN1")
    add_lead(su, "UNKNOWN1")
    add_call(su, "U-1", "UNKNOWN1", t0, 900_000)


def outcome(su, report) -> tuple:
    seen = su.execute(
        "select call_id, transcript_id, state, reason, closed_at, retries from private.transcript_seen"
        " order by 1, 2"
    ).fetchall()
    jobs = {k: {n: v for n, v in row.items() if n != "next_attempt_at"} for k, row in job_rows(su).items()}
    calls = su.execute(
        "select call_id, analysis_state, transcript_id from private.call order by 1"
    ).fetchall()
    counts = (report.jobs_created, report.still_open, report.waiting_for_call, report.closed_call_not_loaded,
              dict(report.changes))  # fmt: skip
    return seen, jobs, calls, counts


def test_recheck_in_batches_matches_one_transaction(wconn, su):
    results = []
    for batch in (0, 2, 3, 1000):
        su.execute(
            "truncate private.analysis_job, private.transcript_seen, private.india_lead_id, private.call,"
            " private.lead, private.sync_state restart identity cascade"
        )
        seed_open_rows(su, wconn)
        first = poller.recheck_open(wconn, now=NOW - 3 * DAY + 2 * HOUR, batch_size=batch)
        second = poller.recheck_open(wconn, now=NOW + 3 * DAY, batch_size=batch)
        results.append((outcome(su, first), outcome(su, second)[3]))
    assert results[0][0][3][0] >= 1  # the re-check made a job
    assert results[0][0][3][1] >= 3  # and left rows open
    assert all(r == results[0] for r in results[1:])


def test_recheck_beats_between_batches(wconn, su):
    seed_open_rows(su, wconn)
    beats: list[int] = []
    poller.recheck_open(wconn, now=NOW, beat=lambda: beats.append(1), batch_size=2)
    open_rows = 7  # rows still open after the poll
    assert len(beats) >= open_rows // 2 + 1


# ------------------------------------------------------------------ an admin's apply, repaired by a run


def admin_apply(su, batch: int | None) -> None:
    """What the admin functions do: every person's team, then `batch` leads (None: no lead)."""
    su.execute("select private.apply_person_teams()")
    if batch is not None:
        su.execute("select private.apply_lead_teams(%s)", [batch])


def set_source(su, mode: str) -> None:
    su.execute("update private.app_flag set value = %s::jsonb where name = 'team_source'", [f'"{mode}"'])


def set_leader(su, pod: str, email: str) -> None:
    su.execute(
        "update private.pod_leader set leader_person_id = %s where pod_key = lower(%s)", [pid(su, email), pod]
    )


def out_of_step(su) -> int:
    sql = "select private.team_preview(private.team_source()) ->> 'leads_changing'"
    return int(su.execute(sql).fetchone()[0])


def pods_decided(wconn, su, status_map) -> None:
    run(wconn, source(), status_map)
    decide(su, "Pod A", "manager.a@example.test")
    decide(su, "Pod B", "leader.b@example.test")


def test_flip_back_to_hr_with_the_apply_abandoned_is_repaired_by_a_run(wconn, su, status_map, teams):
    pods_decided(wconn, su, status_map)  # every lead hashed with its HR manager
    set_source(su, "pod")
    admin_apply(su, 100_000)
    set_source(su, "hr")
    admin_apply(su, None)  # the flip back: people only, the lead loop abandoned
    hr_manager, leader = pid(su, "manager.a@example.test"), pid(su, "leader.b@example.test")
    assert lead_rows(su)["200001"][1] == leader and out_of_step(su) > 0
    run(wconn, source(), status_map)
    assert lead_rows(su)["200001"][1] == hr_manager
    assert out_of_step(su) == 0
    assert su.execute("select private.teams_remaining()").fetchone()[0] == 0
    assert last_rows(su)["leads_team_repaired"] >= 1


def pod_run_then_leader_change(wconn, su, status_map) -> None:
    """Pod mode, a run (hashes name Leader Beta for Pod B), then Pod B given to Manager Alpha with
    the apply finished, then given back to Leader Beta."""
    pods_decided(wconn, su, status_map)
    set_source(su, "pod")
    admin_apply(su, 100_000)
    run(wconn, source(), status_map)
    set_leader(su, "Pod B", "manager.a@example.test")
    admin_apply(su, 100_000)
    set_leader(su, "Pod B", "leader.b@example.test")


def test_pod_mode_apply_half_done_then_a_run_leaves_nothing_out_of_step(wconn, su, status_map, teams):
    pod_run_then_leader_change(wconn, su, status_map)
    admin_apply(su, 1)  # one lead moved, the loop stops
    assert out_of_step(su) > 0
    run(wconn, source(), status_map)
    assert out_of_step(su) == 0
    leader = pid(su, "leader.b@example.test")
    assert lead_rows(su)["200001"][1] == leader and lead_rows(su)["200003"][1] == leader


def test_a_leader_changed_without_an_apply_is_repaired_by_a_run(wconn, su, status_map, teams):
    pod_run_then_leader_change(wconn, su, status_map)
    admin_apply(su, None)
    assert out_of_step(su) > 0
    run(wconn, source(), status_map)
    assert out_of_step(su) == 0
    assert last_rows(su)["leads_team_repaired"] >= 1


@pytest.mark.parametrize("mode", ["hr", "pod"])
def test_a_run_where_nothing_differs_writes_no_lead(wconn, su, status_map, teams, monkeypatch, mode):
    pods_decided(wconn, su, status_map)
    if mode == "pod":
        set_source(su, "pod")
        admin_apply(su, 100_000)
    run(wconn, source(), status_map)
    before = lead_rows(su)
    statements: list[tuple[str, int]] = []
    real_execute, real_many = psycopg.Connection.execute, psycopg.Cursor.executemany

    def execute(self, query, params=None, **kw):  # type: ignore[no-untyped-def]
        statements.append((str(query), 1))
        return real_execute(self, query, params, **kw)

    def executemany(self, query, params_seq, **kw):  # type: ignore[no-untyped-def]
        rows = list(params_seq)
        statements.append((str(query), len(rows)))
        return real_many(self, query, rows, **kw)

    monkeypatch.setattr(psycopg.Connection, "execute", execute)
    monkeypatch.setattr(psycopg.Cursor, "executemany", executemany)
    run(wconn, source(), status_map)
    monkeypatch.undo()
    assert lead_rows(su) == before  # same row versions: no lead row written
    rows = last_rows(su)
    assert (rows["leads_updated"], rows["lead_owners_updated"], rows["leads_team_repaired"]) == (0, 0, 0)
    lead_statements = [(q, n) for q, n in statements if re.search(r"\bworker\.lead\b(?!_)", q)]
    writes = [(q, n) for q, n in lead_statements if q.lstrip().startswith(("insert", "update")) and n]
    assert writes == []
    # the same two bulk reads of the lead table as before the change, nothing per lead
    assert len([q for q, _ in lead_statements if q.lstrip().startswith("select")]) == 2


# ------------------------------------------------------------------ the key removed, odd sources


def test_removing_the_key_reports_off_and_keeps_the_mapping(wconn, su, status_map, teams):
    run(wconn, source(), status_map)
    good, last_good = members(su), pod_state(su)["last_good_at"]
    run(wconn, source(pod_rows=None), status_map)
    detail = pod_state(su)
    assert (detail["status"], detail["reason"], detail["last_good_at"]) == ("off", None, last_good)
    assert members(su) == good and last_rows(su)["pod_map_status"] == "off"


def test_a_read_failing_otherwise_than_unavailable_fails_the_run(wconn, su, status_map, teams):
    class Odd(InMemoryFactsSource):
        def pod_mapping(self):  # type: ignore[no-untyped-def]
            raise ValueError("not a source failure")

    with pytest.raises(ValueError):
        run(wconn, Odd(people_rows=people(), lead_rows=leads(), dials_enabled=False), status_map)
    assert members(su) == {} and pod_state(su) is None
