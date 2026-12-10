"""Teams from the pod mapping (migration 20261215002200_pod_teams).

The fixture world's people are placed in invented pods (Pod Alpha, Pod Beta, the managers' pod
Leads, and the special pods Others and Left); pa_solo has no mapping row and falls back to the
HR pod Pod South. With the switch on 'hr' every lead's manager and every scope is today's; on
'pod' a manager sees exactly the leads owned by the people of the pods they lead, plus their own.
Expected scopes are computed here from the rule, independently of the SQL.

Each test starts from the fixture world: the `pods` fixture saves the lead and person rows it
may change and puts them back afterwards, with the switch on 'hr' and no pod rows.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid

import psycopg
import pytest
from psycopg.types.json import Jsonb

import pgtest
from helpers import PEOPLE, ROOT, Api, ApiError, User, World, expect_error, list_all

sys.path.insert(0, str(ROOT / "db" / "seed"))

import seed  # noqa: E402

NEW = "20261215002200_pod_teams.sql"
LOCK_KEY = 7310245188022

# Invented mapping: person key -> pod label (pa_solo has no row: the HR pod is used).
MAPPING = {
    "mgr_top": "Leads", "mgr_a": "Leads", "mgr_b": "Leads",
    "pa_a1": "Pod Alpha", "pa_a2": "Pod Alpha",
    "pa_b1": "Pod Beta", "pa_bulk": "Pod Beta",
    "pa_left": "Left", "pa_disabled": "Others",
}
# Pod label -> leader key, or None for "no leader". Leaders cross the HR lines on purpose.
DECISIONS = {"Pod Alpha": "mgr_b", "Pod Beta": "mgr_a", "Pod South": "mgr_top",
             "Leads": None, "Others": None, "Left": None}
HR_POD = {key: "Pod North" if key.endswith(("a1", "a2", "_a")) else "Pod South" for key, *_ in PEOPLE}
INACTIVE = {key for key, *rest in PEOPLE if not rest[-1]}
SCOPED = ["pa_a1", "pa_a2", "pa_b1", "pa_solo", "pa_bulk", "mgr_a", "mgr_b", "mgr_top", "leader", "admin"]


def team_manager(key, mapping=MAPPING, decisions=DECISIONS, hr_pod=HR_POD, inactive=INACTIVE):
    pod = mapping.get(key) or hr_pod.get(key)
    if pod is None or pod not in decisions:
        return None
    leader = decisions[pod]
    if leader is None or leader == key or leader in inactive:
        return None
    return leader


def pod_scope(world: World, **rule) -> dict[str, set[str]]:
    """Who sees which lead in pod mode, from the rule."""
    scope: dict[str, set[str]] = {}
    for key, user in world.users.items():
        if user.role in ("leadership", "admin"):
            scope[key] = set(world.leads)
        elif user.role in ("pa", "manager"):
            scope[key] = {lead for lead, f in world.leads.items()
                          if f["owner"] == key or (f["owner"] is not None and team_manager(f["owner"], **rule) == key)}
        else:
            scope[key] = set()
    return scope


def scope_of(as_user, key: str) -> set[str]:
    return {r["lead_id"] for r in list_all(as_user(key))}


def managers(su) -> dict[str, int | None]:
    return dict(su.execute("select lead_id, manager_person_id from private.lead").fetchall())


def set_mapping(su, world: World, mapping=MAPPING, detail: dict | None = None) -> None:
    """The stored mapping and each person's place, as the facts sync writes them."""
    su.execute("delete from private.pod_member")
    su.execute("update private.person set mapped_pod = null, map_state = 'no_row'")
    for key, pod in mapping.items():
        pid = world.person_ids[key]
        (name,) = su.execute("select name from private.person where person_id = %s", [pid]).fetchone()
        su.execute(
            """insert into private.pod_member (pa_key, pa_name, pod, pod_state, match_state, person_id)
               values (lower(%s), %s, %s, 'ok', 'pa_name', %s)""", [name, name, pod, pid])
        su.execute("update private.person set mapped_pod = %s, map_state = 'pa_name' where person_id = %s", [pod, pid])
    labels = sorted(set(mapping.values()))
    put_detail(su, detail or {
        "status": "ok", "reason": None, "read_at": "2026-12-02T08:00:00+00:00",
        "last_good_at": "2026-12-02T08:00:00+00:00", "spellings": len(mapping), "with_pod": len(mapping),
        "empty": 0, "conflicts": 0, "labels": len(labels), "good_with_pod": len(mapping), "team_source": "hr",
        "managers_pod": "Leads", "no_leader_pods": ["Leads", "Others", "Left"]})


def put_detail(su, detail) -> None:
    su.execute(
        """insert into private.sync_state (lane, source, detail) values ('facts', 'pod_mapping', %s)
           on conflict (lane, source) do update set detail = excluded.detail""", [Jsonb(detail)])


@pytest.fixture
def pods(su, world: World):
    leads = su.execute("select lead_id, manager_person_id, pod, removed_at from private.lead").fetchall()
    people = su.execute(
        "select person_id, mapped_pod, map_state, team_pod, team_manager_id, team_from, is_active, pod, level, role_hr "
        "from private.person").fetchall()
    (last_log,) = su.execute("select coalesce(max(id), 0) from private.access_log").fetchone()
    set_mapping(su, world)
    su.execute("select private.apply_person_teams()")
    try:
        yield
    finally:
        su.execute("""insert into private.app_flag (name, value) values ('team_source', '"hr"')
                      on conflict (name) do update set value = excluded.value""")
        su.execute("delete from private.app_flag where name = 'team_apply'")
        # the scope checks log as the fixture users; other modules count those users' rows
        su.execute("delete from private.access_log where id > %s", [last_log])
        su.execute("delete from private.pod_leader")
        su.execute("delete from private.pod_member")
        su.execute("delete from private.sync_state where lane = 'facts' and source = 'pod_mapping'")
        ids = [r[0] for r in people]
        su.execute("delete from private.lead where lead_id <> all(%s)", [[r[0] for r in leads]])
        su.execute("update private.person set team_manager_id = null where team_manager_id <> all(%s)", [ids])
        su.execute("delete from private.owner_alias where person_id <> all(%s)", [ids])
        su.execute("delete from private.person where person_id <> all(%s)", [ids])
        with su.cursor() as cur:
            cur.executemany(
                """update private.person set mapped_pod = %s, map_state = %s, team_pod = %s, team_manager_id = %s,
                          team_from = %s, is_active = %s, pod = %s, level = %s, role_hr = %s
                   where person_id = %s""", [(*r[1:], r[0]) for r in people])
            cur.executemany("update private.lead set manager_person_id = %s, pod = %s, removed_at = %s "
                            "where lead_id = %s",
                            [(*r[1:], r[0]) for r in leads])


def decide_all(admin: Api, world: World, decisions=DECISIONS) -> None:
    for pod, leader in decisions.items():
        admin.call("admin_decide_pod", p_pod=pod, p_decision="leader" if leader else "no_leader",
                   p_person_id=world.person_ids[leader] if leader else None)
    finish(admin)


def finish(admin: Api, batch: int = 5000) -> int:
    """Apply batches until nothing remains; returns how many leads moved."""
    moved = 0
    for _ in range(200):
        out = admin.call("admin_apply_teams", p_batch=batch)
        moved += out["applied"]
        if out["remaining"] == 0:
            return moved
    raise AssertionError("the apply did not finish")


def flip(admin: Api, to: str) -> tuple[int, int]:
    """Read the preview, flip with its number, finish the batches. Returns (previewed, moved)."""
    preview = admin.call("admin_teams")["preview"]
    assert preview["to"] == to
    out = admin.call("admin_set_team_source", p_source=to, p_expect_leads=preview["leads_changing"])
    assert out["changed"] is True and out["team_source"] == to
    moved = out["applied"] + (finish(admin) if out["remaining"] else 0)
    return preview["leads_changing"], moved


@pytest.fixture
def pod_mode(pods, as_user, world: World):
    admin = as_user("admin")
    decide_all(admin, world)
    flip(admin, "pod")
    return admin


# ---------------------------------------------------------------------------
# The key, the switch and scope
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("label", ["Pod Alpha", "  pod   ALPHA ", "Pod\tAlpha\n", "POD ALPHA", "x", " a  b  c "])
def test_pod_key_matches_the_check_constraint_and_python_rule(su, label):
    python = " ".join(label.split()).lower()
    assert su.execute("select private.pod_key(%s)", [label]).fetchone()[0] == python
    with su.transaction(force_rollback=True):
        su.execute("""insert into private.pod_leader (pod_key, pod, decision, decided_by)
                      values (%s, %s, 'no_leader', 'test')""", [python, " ".join(label.split())])
    for empty in ("", "   ", "\t\n", None):
        assert su.execute("select private.pod_key(%s)", [empty]).fetchone()[0] is None


def test_hr_mode_scope_is_todays_for_every_role(pods, as_user, world, su):
    """Mapping rows and decisions present, the switch on hr: every scope and lead row is today's."""
    before = managers(su)
    decide_all(as_user("admin"), world)
    assert managers(su) == before
    for key in SCOPED:
        assert scope_of(as_user, key) == world.scope[key], key
    assert as_user("admin").call("admin_teams")["warnings"]["out_of_step"] == 0


def test_pod_mode_scope_for_every_role(pod_mode, as_user, world):
    expected = pod_scope(world)
    for key in SCOPED:
        assert scope_of(as_user, key) == expected[key], key


def test_pod_mode_manager_sees_pod_members_leads_and_own(pod_mode, as_user, world):
    lead_of = lambda *groups: {lead for lead, f in world.leads.items() if f["group"] in groups}  # noqa: E731
    assert scope_of(as_user, "mgr_b") == lead_of("A1", "A2")  # leads Pod Alpha, owns nothing
    assert scope_of(as_user, "mgr_a") == lead_of("MA", "B1", "BULK")  # leads Pod Beta, plus own lead
    assert scope_of(as_user, "mgr_top") == lead_of("S")  # Pod South: pa_solo by the HR fallback


def test_pod_mode_pa_sees_own_leads_only(pod_mode, as_user, world):
    for key in ("pa_a1", "pa_a2", "pa_b1", "pa_solo", "pa_bulk"):
        assert scope_of(as_user, key) == {lead for lead, f in world.leads.items() if f["owner"] == key}


def test_pod_mode_leadership_and_admin_see_all(pod_mode, as_user, world):
    for key in ("leader", "admin"):
        assert scope_of(as_user, key) == world.all_leads


def test_switch_both_ways_changes_scope_at_once(pods, as_user, world, su):
    admin = as_user("admin")
    hr_managers = managers(su)
    decide_all(admin, world)
    previewed, moved = flip(admin, "pod")
    assert previewed == moved > 0
    assert scope_of(as_user, "mgr_b") == pod_scope(world)["mgr_b"]
    previewed, moved = flip(admin, "hr")
    assert previewed == moved > 0
    assert managers(su) == hr_managers
    for key in ("mgr_a", "mgr_b", "mgr_top"):
        assert scope_of(as_user, key) == world.scope[key]


def test_pod_move_moves_access_in_one_apply(pod_mode, as_user, world, su):
    """pa_a2 moves from Pod Alpha to Pod Beta in the sheet: until the next apply the old leader keeps
    the leads; one apply moves them, and the old leader keeps none."""
    a2 = {lead for lead, f in world.leads.items() if f["owner"] == "pa_a2"}
    su.execute("update private.person set mapped_pod = 'Pod Beta' where person_id = %s", [world.person_ids["pa_a2"]])
    assert a2 <= scope_of(as_user, "mgr_b")
    out = pod_mode.call("admin_apply_teams")
    assert out["applied"] == len(a2) and out["remaining"] == 0
    assert not (a2 & scope_of(as_user, "mgr_b"))
    assert a2 <= scope_of(as_user, "mgr_a")


def test_person_without_mapping_row_uses_hr_pod(pod_mode, su, world):
    row = su.execute("select map_state, team_pod, team_from, team_manager_id from private.person where person_id = %s",
                     [world.person_ids["pa_solo"]]).fetchone()
    assert row == ("no_row", "Pod South", "hr_fallback", world.person_ids["mgr_top"])


def test_person_without_any_pod_has_no_manager(pod_mode, as_user, su, world):
    su.execute("update private.person set pod = null where person_id = %s", [world.person_ids["pa_solo"]])
    finish(pod_mode)
    row = su.execute("select team_pod, team_from, team_manager_id from private.person where person_id = %s",
                     [world.person_ids["pa_solo"]]).fetchone()
    assert row == (None, "none", None)
    solo = {lead for lead, f in world.leads.items() if f["owner"] == "pa_solo"}
    assert not (solo & scope_of(as_user, "mgr_top"))
    assert solo <= scope_of(as_user, "pa_solo") and solo <= scope_of(as_user, "leader")


def test_undecided_pod_is_owner_leadership_admin_only(pod_mode, as_user, world):
    out = pod_mode.call("admin_decide_pod", p_pod="Pod Beta", p_decision="undecided")
    assert out["remaining"] == 0  # 124 leads fit in one batch
    beta = {lead for lead, f in world.leads.items() if f["owner"] in ("pa_b1", "pa_bulk")}
    assert not (beta & scope_of(as_user, "mgr_a"))
    assert scope_of(as_user, "pa_b1") == {lead for lead in beta if world.leads[lead]["owner"] == "pa_b1"}
    assert beta <= scope_of(as_user, "leader") and beta <= scope_of(as_user, "admin")


def test_special_pods_no_leader(pod_mode, as_user, su, world):
    special = {lead for lead, f in world.leads.items() if f["group"] in ("MA", "L")}
    assert {managers(su)[lead] for lead in special} == {None}
    assert scope_of(as_user, "mgr_a") >= {lead for lead in special if world.leads[lead]["owner"] == "mgr_a"}
    for key in ("mgr_b", "mgr_top"):
        assert not (special & scope_of(as_user, key))
    assert special <= scope_of(as_user, "leader")


def test_inactive_leader_counts_as_no_leader(pod_mode, su, world):
    su.execute("update private.person set is_active = false where person_id = %s", [world.person_ids["mgr_top"]])
    finish(pod_mode)
    solo = [lead for lead, f in world.leads.items() if f["owner"] == "pa_solo"]
    assert {managers(su)[lead] for lead in solo} == {None}
    pod = next(p for p in pod_mode.call("admin_teams")["pods"] if p["pod"] == "Pod South")
    assert pod["warnings"] == ["leader_inactive"] and pod["leader"]["is_active"] is False


def test_leader_inside_own_pod_is_not_own_manager(pod_mode, as_user, su, world):
    su.execute("update private.person set mapped_pod = 'Pod Beta' where person_id = %s", [world.person_ids["mgr_a"]])
    finish(pod_mode)
    assert su.execute("select team_pod, team_manager_id from private.person where person_id = %s",
                      [world.person_ids["mgr_a"]]).fetchone() == ("Pod Beta", None)
    assert managers(su)["T-MA-001"] is None
    assert "T-MA-001" in scope_of(as_user, "mgr_a")


def test_unowned_and_removed_leads_untouched(pods, as_user, su, world):
    admin = as_user("admin")
    removed, unowned = "T-A1-005", "T-U-001"
    su.execute("update private.lead set removed_at = now() where lead_id = %s", [removed])
    su.execute("update private.lead set manager_person_id = %s where lead_id = %s",
               [world.person_ids["mgr_b"], unowned])
    before = managers(su)
    decide_all(admin, world)
    flip(admin, "pod")
    after = managers(su)
    assert after[removed] == before[removed] == world.person_ids["mgr_a"]  # removed: never touched
    assert after[unowned] is None  # unowned: no manager


# ---------------------------------------------------------------------------
# The preview and the gates
# ---------------------------------------------------------------------------

def test_preview_gain_lose_move_people_and_managers(pods, as_user, su, world):
    admin = as_user("admin")
    decide_all(admin, world)
    hr_of = {key: m for key, _n, _l, _r, m, _a in PEOPLE}
    now_after = [(hr_of.get(f["owner"]) if f["owner"] else None, team_manager(f["owner"]) if f["owner"] else None)
                 for f in world.leads.values()]
    preview = admin.call("admin_teams")["preview"]
    assert preview["to"] == "pod" and preview["leads_checked"] == len(world.leads)
    assert preview["leads_changing"] == sum(1 for n, a in now_after if n != a)
    assert preview["leads_gain_manager"] == sum(1 for n, a in now_after if n is None and a is not None)
    assert preview["leads_lose_manager"] == sum(1 for n, a in now_after if n is not None and a is None)
    assert preview["leads_move"] == sum(1 for n, a in now_after if n and a and n != a)
    active = [k for k, *rest in PEOPLE if rest[-1]]
    assert preview["people_changing"] == sum(1 for k in active if hr_of.get(k) != team_manager(k))
    assert preview["leads_pod_changing"] == sum(
        1 for f in world.leads.values() if f["owner"] and (MAPPING.get(f["owner"]) or HR_POD[f["owner"]])
        != ("Pod North" if f["group"] in ("A1", "A2", "MA", "L") else "Pod South"))
    rows = {m["person_id"]: m for m in preview["managers"]}
    for key in ("mgr_a", "mgr_b", "mgr_top"):
        pid = world.person_ids[key]
        now = sum(1 for n, _a in now_after if n == key)
        after = sum(1 for _n, a in now_after if a == key)
        moved_in = sum(1 for n, a in now_after if a == key and n != a)
        moved_out = sum(1 for n, a in now_after if n == key and n != a)
        assert (rows[pid]["leads_now"], rows[pid]["leads_after"], rows[pid]["leads_in"], rows[pid]["leads_out"]) == (
            now, after, moved_in, moved_out), key
        assert rows[pid]["name"] and rows[pid]["signed_in"] is True and rows[pid]["is_active"] is True
    before = managers(su)
    previewed, moved = flip(admin, "pod")
    after = managers(su)
    assert previewed == moved == sum(1 for lead in before if before[lead] != after[lead])


def test_preview_of_current_source_is_zero(pods, as_user, world):
    admin = as_user("admin")
    assert admin.call("admin_teams")["warnings"]["out_of_step"] == 0
    decide_all(admin, world)
    assert admin.call("admin_teams")["warnings"]["out_of_step"] == 0
    flip(admin, "pod")
    assert admin.call("admin_teams")["warnings"]["out_of_step"] == 0
    admin.call("admin_decide_pod", p_pod="Pod Alpha", p_decision="leader", p_person_id=world.person_ids["mgr_top"])
    finish(admin)
    teams = admin.call("admin_teams")
    assert teams["warnings"]["out_of_step"] == 0 and teams["apply"]["pending"] is False


def gate(admin: Api, to: str, n: int) -> str | None:
    with pytest.raises(ApiError) as info:
        admin.call("admin_set_team_source", p_source=to, p_expect_leads=n)
    assert info.value.sqlstate == "55000" and info.value.message == "invalid_state"
    return info.value.detail


def test_flip_refused_mapping_not_loaded(pods, as_user, su, world):
    admin = as_user("admin")
    decide_all(admin, world)
    n = admin.call("admin_teams")["preview"]["leads_changing"]
    put_detail(su, {"status": "error", "reason": "SourceQueryError", "read_at": "2026-12-02T08:00:00+00:00"})
    assert gate(admin, "pod", n) == "mapping_not_loaded"
    su.execute("delete from private.sync_state where lane = 'facts' and source = 'pod_mapping'")
    assert gate(admin, "pod", n) == "mapping_not_loaded"


def test_flip_refused_pods_undecided(pods, as_user, world):
    admin = as_user("admin")
    decide_all(admin, world, {k: v for k, v in DECISIONS.items() if k != "Pod South"})
    teams = admin.call("admin_teams")
    assert teams["warnings"]["pods_undecided"] == 1
    assert gate(admin, "pod", teams["preview"]["leads_changing"]) == "pods_undecided"


def test_flip_refused_preview_stale(pods, as_user, su, world):
    admin = as_user("admin")
    decide_all(admin, world)
    n = admin.call("admin_teams")["preview"]["leads_changing"]
    assert gate(admin, "pod", n + 1) == "preview_stale"
    # the picture changes after the admin read it (pa_solo's pod now has no leader): stale again
    admin.call("admin_decide_pod", p_pod="Pod South", p_decision="no_leader")
    assert gate(admin, "pod", n) == "preview_stale"
    assert su.execute("select private.team_source()").fetchone()[0] == "hr"


def test_flip_to_the_same_source_changes_nothing(pods, as_user, su):
    out = as_user("admin").call("admin_set_team_source", p_source="hr", p_expect_leads=0)
    assert out["changed"] is False and out["team_source"] == "hr" and out["applied"] == 0


@pytest.mark.parametrize("args, detail", [
    ({"p_source": "both", "p_expect_leads": 0}, "source"),
    ({"p_source": None, "p_expect_leads": 0}, "source"),
    ({"p_source": "pod", "p_expect_leads": -1}, "expect_leads"),
    ({"p_source": "pod", "p_expect_leads": None}, "expect_leads"),
])
def test_set_team_source_validation(pods, as_user, args, detail):
    with pytest.raises(ApiError) as info:
        as_user("admin").call("admin_set_team_source", **args)
    assert info.value.message == "invalid_argument" and info.value.detail == detail


def test_decide_pod_validation(pods, as_user, world):
    admin = as_user("admin")
    cases = [
        ({"p_pod": "Pod Alpha", "p_decision": "maybe"}, "invalid_argument", "decision"),
        ({"p_pod": "Pod Alpha", "p_decision": None}, "invalid_argument", "decision"),
        ({"p_pod": "Pod Alpha", "p_decision": "leader"}, "invalid_argument", "person_id"),
        ({"p_pod": "Pod Alpha", "p_decision": "no_leader", "p_person_id": world.person_ids["mgr_a"]},
         "invalid_argument", "person_id"),
        ({"p_pod": "   ", "p_decision": "no_leader"}, "invalid_argument", "pod"),
        ({"p_pod": None, "p_decision": "no_leader"}, "invalid_argument", "pod"),
        ({"p_pod": "x" * 101, "p_decision": "no_leader"}, "invalid_argument", "pod"),
        ({"p_pod": "Pod Alpha", "p_decision": "leader", "p_person_id": 99999999}, "not_found", None),
        ({"p_pod": "Pod Alpha", "p_decision": "leader", "p_person_id": world.person_ids["pa_a1"]},
         "invalid_argument", "leader_not_manager"),
        ({"p_pod": "Pod Alpha", "p_decision": "leader", "p_person_id": world.person_ids["pa_left"]},
         "invalid_argument", "leader_not_manager"),
    ]
    for args, message, detail in cases:
        err = expect_error(message, admin.call, "admin_decide_pod", **args)
        assert err.detail == detail, args
    # a long label with many spaces is fine once its spaces are single; the same pod twice is one row
    out = admin.call("admin_decide_pod", p_pod="  Pod   Alpha ", p_decision="leader",
                     p_person_id=world.person_ids["mgr_b"])
    assert out["pod"] == "Pod Alpha" and out["ok"] is True
    admin.call("admin_decide_pod", p_pod="pod alpha", p_decision="no_leader")
    pods = [p for p in admin.call("admin_teams")["pods"] if p["pod_key"] == "pod alpha"]
    assert len(pods) == 1 and pods[0]["decision"] == "no_leader" and pods[0]["decided_by"] == "admin@example.test"
    admin.call("admin_decide_pod", p_pod="Pod Alpha", p_decision="undecided")
    assert next(p for p in admin.call("admin_teams")["pods"] if p["pod_key"] == "pod alpha")["decision"] == "undecided"


def test_decide_pod_in_hr_mode_changes_no_lead(pods, as_user, su, world):
    admin = as_user("admin")
    before = managers(su)
    for pod, leader in DECISIONS.items():
        out = admin.call("admin_decide_pod", p_pod=pod, p_decision="leader" if leader else "no_leader",
                         p_person_id=world.person_ids[leader] if leader else None)
        assert out["team_source"] == "hr" and out["leads_changed"] == 0 and out["remaining"] == 0
    assert managers(su) == before


TEAM_CALLS = [
    ("admin_teams", {}),
    ("admin_decide_pod", {"p_pod": "Pod Alpha", "p_decision": "no_leader"}),
    ("admin_set_team_source", {"p_source": "hr", "p_expect_leads": 0}),
    ("admin_apply_teams", {}),
]


@pytest.mark.parametrize("fn, args", TEAM_CALLS)
@pytest.mark.parametrize("key", ["pa_a1", "mgr_a", "leader", "pa_disabled", "nobody"])
def test_team_functions_admin_only(as_user, key, fn, args):
    expect_error("not_authorised", as_user(key).call, fn, rollback=True, **args)


def test_admin_team_calls_refused_while_lock_held(pods, as_user, db_url):
    admin = as_user("admin")
    with psycopg.connect(db_url) as other:
        other.execute("select pg_advisory_xact_lock(%s)", [LOCK_KEY])  # a facts run holding the teams lock
        for fn, args in TEAM_CALLS[1:]:
            if fn == "admin_set_team_source":
                args = {"p_source": "pod", "p_expect_leads": 0}
            err = expect_error("invalid_state", admin.call, fn, **args)
            assert err.detail == "sync_running", fn
        assert admin.call("admin_teams")["team_source"] == "hr"  # reading never waits
        other.rollback()
    assert admin.call("admin_apply_teams")["remaining"] == 0


def test_worker_lock_waits_for_nothing_and_admin_is_then_refused(pods, as_user, db_url, su):
    """worker.lock_teams() and worker.apply_person_teams() as hub_worker, in one transaction: the admin
    is refused while it is open."""
    with psycopg.connect(db_url) as w:
        w.execute("set role hub_worker")
        w.execute("select worker.lock_teams()")
        out = w.execute("select worker.apply_person_teams()").fetchone()[0]
        assert out == {"team_source": "hr", "people_changed": 0}
        err = expect_error("invalid_state", as_user("admin").call, "admin_apply_teams")
        assert err.detail == "sync_running"
        w.rollback()


# ---------------------------------------------------------------------------
# The trigger
# ---------------------------------------------------------------------------

def test_trigger_forces_team_manager_in_pod_mode_only(pods, as_user, su, world):
    top = world.person_ids["mgr_top"]
    with su.transaction(force_rollback=True):  # HR mode: whatever is written stays
        su.execute("update private.lead set manager_person_id = %s where lead_id = 'T-A1-001'", [top])
        assert managers(su)["T-A1-001"] == top
    decide_all(as_user("admin"), world)
    flip(as_user("admin"), "pod")
    with su.transaction(force_rollback=True):
        su.execute("update private.lead set manager_person_id = %s where lead_id = 'T-A1-001'", [top])
        assert managers(su)["T-A1-001"] == world.person_ids["mgr_b"]
        # an owner change takes the new owner's team manager
        su.execute("update private.lead set owner_person_id = %s where lead_id = 'T-A1-001'",
                   [world.person_ids["pa_b1"]])
        assert managers(su)["T-A1-001"] == world.person_ids["mgr_a"]
        su.execute("""insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage)
                      values ('T-ZZ-NEW', %s, %s, 'dcd', 'new'), ('T-ZZ-NONE', null, %s, 'dcd', 'new')""",
                   [world.person_ids["pa_solo"], world.person_ids["mgr_a"], top])
        got = managers(su)
        assert got["T-ZZ-NEW"] == top and got["T-ZZ-NONE"] is None
    with su.transaction(force_rollback=True):  # an older worker writing an HR manager through its view
        su.execute("set local role hub_worker")
        su.execute("update worker.lead set manager_person_id = %s where lead_id = 'T-A2-001'",
                   [world.person_ids["mgr_a"]])
        su.execute("reset role")
        assert managers(su)["T-A2-001"] == world.person_ids["mgr_b"]


def test_trigger_matches_a_statement_level_correction(pods, as_user, su, world):
    """The bulk lead write gives the same rows with the triggers as with the triggers off and the
    correction run by hand after the write, and every written lead has its owner's team manager."""
    decide_all(as_user("admin"), world)
    flip(as_user("admin"), "pod")
    top = world.person_ids["mgr_top"]
    bulk_update = "update private.lead set manager_person_id = %s, synced_at = now() where removed_at is null"
    bulk_insert = """insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage)
                     select 'T-ZZ-' || g, (array[%s, %s, %s, null]::bigint[])[1 + g %% 4], %s, 'dcd', 'new'
                       from generate_series(1, 400) as g"""
    owners = [world.person_ids[k] for k in ("pa_a1", "pa_b1", "pa_solo")]
    results = []
    for with_trigger in (True, False):
        with su.transaction(force_rollback=True):
            if not with_trigger:
                su.execute("alter table private.lead disable trigger lead_team_guard_insert")
                su.execute("alter table private.lead disable trigger lead_team_guard_update")
            started = time.perf_counter()
            su.execute(bulk_update, [top])
            su.execute(bulk_insert, [*owners, top])
            if not with_trigger:  # the statement-level correction, same transaction
                su.execute("""update private.lead l set manager_person_id = o.team_manager_id
                                from private.person o
                               where o.person_id = l.owner_person_id
                                 and l.manager_person_id is distinct from o.team_manager_id""")
                su.execute("update private.lead set manager_person_id = null "
                           "where owner_person_id is null and manager_person_id is not null")
            results.append((managers(su), time.perf_counter() - started))
    assert results[0][0] == results[1][0]
    assert len(results[0][0]) == len(world.leads) + 400
    team = dict(su.execute("select person_id, team_manager_id from private.person").fetchall())
    owner = dict(su.execute("select lead_id, owner_person_id from private.lead").fetchall())
    for g in range(1, 401):  # the inserted leads, owned as in bulk_insert
        owner[f"T-ZZ-{g}"] = [*owners, None][g % 4]
    for lead, manager in results[0][0].items():
        assert manager == (team[owner[lead]] if owner[lead] else None), lead


# ---------------------------------------------------------------------------
# Proposals
# ---------------------------------------------------------------------------

def add_person(su, key: str, name: str, *, level="L4", role_hr="Manager", mapped: str | None = None,
               pa_name: str | None = None, active=True) -> int:
    pid = su.execute(
        """insert into private.person (email, name, pa_name, level, role_hr, pod, is_active, mapped_pod, map_state)
           values (%s, %s, %s, %s, %s, 'Pod South', %s, %s, %s) returning person_id""",
        [f"zz.{key}@example.test", name, pa_name or name, level, role_hr, active, mapped,
         "pa_name" if mapped else "no_row"]).fetchone()[0]
    return pid


def proposals(su) -> dict[str, tuple]:
    return {r[0]: r[1:] for r in su.execute("select * from private.pod_proposals()").fetchall()}


def test_proposals(pods, su, world):
    anna = add_person(su, "anna", "Zz Anna Rao", mapped="Leads")
    add_person(su, "ann_pa", "Zz Member One", level="L2", role_hr="IC", mapped="Ann")
    add_person(su, "anna_pa", "Zz Member Two", level="L2", role_hr="IC", mapped="Anna")
    add_person(su, "ravi_k", "Zz Ravi K", mapped="Leads")
    add_person(su, "ravi_m", "Zz Ravi M", mapped="Leads")
    add_person(su, "ravi_p", "Zz Ravi P", mapped="Pod Beta")  # outside the managers' pod
    add_person(su, "ravi_pa", "Zz Member Three", level="L2", role_hr="IC", mapped="Ravi")
    meera = add_person(su, "meera", "Zz Person Nine", pa_name="Meera Nine", mapped="Leads")
    add_person(su, "meera_pa", "Zz Member Four", level="L2", role_hr="IC", mapped="Meera")
    add_person(su, "kiran", "Zz Kiran S", mapped="Pod Beta")
    add_person(su, "kiran_pa", "Zz Member Five", level="L2", role_hr="IC", mapped="Kiran")
    got = proposals(su)
    assert got["anna"] == ("leader", anna, "name_in_managers_pod")
    assert got["ann"] == ("none", None, "no_candidate")  # "Ann" is not a whole word of "Anna"
    assert got["ravi"] == ("none", None, "several_candidates")
    assert got["meera"] == ("leader", meera, "name_in_managers_pod")  # found by the PA name
    assert got["kiran"] == ("none", None, "no_candidate")  # the only candidate is outside the managers' pod
    assert got["others"] == ("no_leader", None, "configured_no_leader")
    assert got["left"] == ("no_leader", None, "configured_no_leader")
    assert got["pod alpha"] == ("none", None, "no_candidate")
    # managers' pod not set: any active person counts
    put_detail(su, {"status": "ok", "last_good_at": "2026-12-02T08:00:00+00:00", "no_leader_pods": ["Others"]})
    got = proposals(su)
    assert got["kiran"][0] == "leader" and got["ravi"][2] == "several_candidates"
    assert got["leads"] == ("none", None, "no_candidate") and got["others"][0] == "no_leader"
    # malformed values mean "not set", never an error
    put_detail(su, {"status": "ok", "managers_pod": 7, "no_leader_pods": "Others"})
    assert proposals(su)["others"] == ("none", None, "no_candidate")


# ---------------------------------------------------------------------------
# What the screens read
# ---------------------------------------------------------------------------

def test_me_hr_mode_unchanged_and_pod_mode_team_values(pods, as_user, world):
    me = as_user("mgr_a").call("me")
    assert (me["pod"], me["manager"]["person_id"], me["reports"]) == ("Pod North", world.person_ids["mgr_top"], 3)
    assert me["team_source"] == "hr" and me["leads_pods"] == []
    decide_all(as_user("admin"), world)
    flip(as_user("admin"), "pod")
    me = as_user("mgr_a").call("me")
    assert (me["pod"], me["manager"], me["reports"]) == ("Leads", None, 2)
    assert me["team_source"] == "pod" and me["leads_pods"] == ["Pod Beta"]
    assert me["leads_in_scope"] == len(pod_scope(world)["mgr_a"])
    pa = as_user("pa_a1").call("me")
    assert (pa["pod"], pa["manager"]["person_id"], pa["leads_pods"]) == ("Pod Alpha", world.person_ids["mgr_b"], [])
    assert as_user("leader").call("me")["pod"] is None


def test_filter_options_and_breakdown_pa_pod_follow_team_pod(pods, as_user, world):
    def pa_pods():
        api = as_user("leader")
        options = {r["person_id"]: r["pod"] for r in api.call("lead_filter_options")["pas"]}
        owners = {r["person_id"]: r["pod"] for r in api.call("home_breakdown")["by_owner"] if r["person_id"]}
        return options, owners
    options, owners = pa_pods()
    assert options[world.person_ids["pa_a1"]] == owners[world.person_ids["pa_a1"]] == "Pod North"
    decide_all(as_user("admin"), world)
    flip(as_user("admin"), "pod")
    options, owners = pa_pods()
    assert options[world.person_ids["pa_a1"]] == owners[world.person_ids["pa_a1"]] == "Pod Alpha"
    assert options[world.person_ids["pa_solo"]] == "Pod South"
    # the lead's own pod follows at the next facts run, not at the flip
    assert {r["pod"] for r in as_user("leader").call("lead_filter_options")["pods"]} == {"Pod North", "Pod South"}


def test_admin_list_people_team_fields(pod_mode, world):
    rows = {r["person_id"]: r for r in pod_mode.call("admin_list_people")["rows"]}
    a1 = rows[world.person_ids["pa_a1"]]
    assert {k: a1[k] for k in ("team_pod", "team_manager_id", "team_manager_name", "team_from", "mapped_pod",
                               "map_state")} == {
        "team_pod": "Pod Alpha", "team_manager_id": world.person_ids["mgr_b"], "team_manager_name": "Fixture Manager B",
        "team_from": "mapping", "mapped_pod": "Pod Alpha", "map_state": "pa_name"}
    solo = rows[world.person_ids["pa_solo"]]
    assert (solo["team_from"], solo["map_state"], solo["mapped_pod"]) == ("hr_fallback", "no_row", None)


def test_admin_teams_shape_and_warnings(pods, as_user, su, world):
    su.execute("""insert into private.pod_member (pa_key, pa_name, pod, pod_state, match_state)
                  values ('zz nobody', 'Zz Nobody', 'Pod Beta', 'ok', 'none')""")
    admin = as_user("admin")
    teams = admin.call("admin_teams")
    assert set(teams) == {"team_source", "mapping", "people", "pods", "unmapped_people", "unmatched_spellings",
                          "warnings", "apply", "preview"}
    assert teams["team_source"] == "hr"
    assert teams["mapping"] == {"configured": True, "status": "ok", "reason": None,
                                "read_at": "2026-12-02T08:00:00+00:00", "last_good_at": "2026-12-02T08:00:00+00:00",
                                "spellings": 9, "with_pod": 9, "empty": 0, "conflicts": 0, "labels": 5}
    active = [k for k, *rest in PEOPLE if rest[-1]]
    assert teams["people"] == {"active": len(active), "placed_by_pa_name": len([k for k in active if k in MAPPING]),
                               "placed_by_alias": 0, "no_row": 1, "empty_pod": 0, "conflict": 0, "ambiguous": 0,
                               "not_loaded": 0, "pod_differs_from_hr": len([k for k in active if k in MAPPING])}
    by_key = {p["pod_key"]: p for p in teams["pods"]}
    assert set(by_key) == {"pod alpha", "pod beta", "pod south", "leads", "others", "left"}
    assert [p["pod_key"] for p in teams["pods"]] == sorted(by_key)
    alpha = by_key["pod alpha"]
    assert alpha == {"pod": "Pod Alpha", "pod_key": "pod alpha", "in_use": True, "active_members": 2,
                     "owned_leads": 9, "decision": "undecided", "leader": None, "decided_by": None,
                     "decided_at": None, "proposal": {"kind": "none", "person_id": None, "name": None,
                                                     "note": "no_candidate"}, "warnings": ["undecided"]}
    assert by_key["left"]["active_members"] == 0 and by_key["left"]["owned_leads"] == 1  # the leaver's lead
    assert by_key["others"]["proposal"]["kind"] == "no_leader"
    assert teams["unmapped_people"] == [{"person_id": world.person_ids["pa_solo"], "name": "Fixture Advisor Solo",
                                         "map_state": "no_row", "hr_pod": "Pod South"}]
    assert teams["unmatched_spellings"] == [{"pa_name": "Zz Nobody", "pod": "Pod Beta", "match_state": "none"}]
    assert teams["warnings"] == {"pods_undecided": 6, "leaders_inactive": 0, "leaders_not_manager": 0,
                                 "people_unplaced": 1, "spellings_ambiguous": 0, "out_of_step": 0,
                                 "mapping_held": False}
    assert teams["apply"] == {"pending": False, "since": None, "remaining": 0}
    assert teams["preview"]["to"] == "pod"

    decide_all(admin, world)
    su.execute("update private.person set is_active = false where person_id = %s", [world.person_ids["mgr_top"]])
    su.execute("update private.person set level = 'L2', role_hr = 'IC' where person_id = %s",
               [world.person_ids["mgr_b"]])
    teams = admin.call("admin_teams")
    by_key = {p["pod_key"]: p for p in teams["pods"]}
    assert by_key["pod south"]["warnings"] == ["leader_inactive"]
    assert by_key["pod alpha"]["warnings"] == ["leader_not_manager"] and by_key["pod alpha"]["leader"]["role"] == "pa"
    assert by_key["pod beta"]["leader"] == {"person_id": world.person_ids["mgr_a"], "name": "Fixture Manager A",
                                            "is_active": True, "role": "manager"}
    assert by_key["pod beta"]["decided_by"] == "admin@example.test" and by_key["pod beta"]["warnings"] == []
    assert (teams["warnings"]["pods_undecided"], teams["warnings"]["leaders_inactive"],
            teams["warnings"]["leaders_not_manager"]) == (0, 1, 1)
    # a decided pod nobody is in any more stays listed, not in use
    admin.call("admin_decide_pod", p_pod="Pod Gamma", p_decision="no_leader")
    gamma = next(p for p in admin.call("admin_teams")["pods"] if p["pod_key"] == "pod gamma")
    assert gamma["in_use"] is False and gamma["warnings"] == []


def test_mapping_not_read_lists_nobody_as_unplaced(pods, as_user, su):
    su.execute("delete from private.sync_state where lane = 'facts' and source = 'pod_mapping'")
    teams = as_user("admin").call("admin_teams")
    assert teams["mapping"]["configured"] is False and teams["mapping"]["status"] == "off"
    assert teams["unmapped_people"] == [] and teams["mapping"]["spellings"] is None


def test_batches_resume_after_an_interruption(pods, as_user, su, world):
    """1,200 more leads: the flip moves the first batch, the loop stops (a closed tab), a later
    call continues in lead_id order, and the total equals the preview."""
    su.execute("""insert into private.lead (lead_id, owner_person_id, manager_person_id, status_bucket, stage)
                  select 'T-ZZ-' || lpad(g::text, 4, '0'), %s, %s, 'dcd', 'new' from generate_series(1, 1200) as g""",
               [world.person_ids["pa_bulk"], world.person_ids["mgr_b"]])
    admin = as_user("admin")
    decide_all(admin, world)
    before = managers(su)
    n = admin.call("admin_teams")["preview"]["leads_changing"]
    assert n > 1200
    out = admin.call("admin_set_team_source", p_source="pod", p_expect_leads=n, p_batch=500)
    assert (out["applied"], out["remaining"]) == (500, n - 500)
    teams = admin.call("admin_teams")  # the page after a reload
    assert teams["team_source"] == "pod"
    assert teams["apply"]["pending"] is True and teams["apply"]["remaining"] == n - 500 and teams["apply"]["since"]
    assert teams["warnings"]["out_of_step"] == n - 500
    moved_first = {lead for lead in before if before[lead] != managers(su)[lead]}
    assert sorted(moved_first) == sorted(moved_first)[:500] and len(moved_first) == 500
    out = admin.call("admin_apply_teams", p_batch=1)  # clamped to 500
    assert (out["applied"], out["remaining"]) == (500, n - 1000)
    total = 1000 + finish(admin, batch=500)
    assert total == n
    assert admin.call("admin_apply_teams") == {"ok": True, "team_source": "pod", "people_changed": 0,
                                               "applied": 0, "remaining": 0}
    after = managers(su)
    assert sum(1 for lead in before if before[lead] != after[lead]) == n
    assert admin.call("admin_teams")["apply"] == {"pending": False, "since": None, "remaining": 0}
    assert su.execute("select count(*) from private.app_flag where name = 'team_apply'").fetchone()[0] == 0


@pytest.mark.parametrize("detail, status", [
    ({"status": "held", "reason": "shrank", "read_at": "2026-12-03T08:00:00+00:00",
      "last_good_at": "2026-12-02T08:00:00+00:00", "spellings": 3, "with_pod": 3, "labels": 2}, "held"),
    ({"status": "held", "reason": "empty", "read_at": "2026-12-03T08:00:00+00:00",
      "last_good_at": "2026-12-02T08:00:00+00:00", "spellings": 0, "with_pod": 0}, "held"),
    ({"status": 5, "reason": "x y; drop", "read_at": "not a time", "last_good_at": "2026-12-02T08:00:00+00:00",
      "spellings": "402", "with_pod": -1, "labels": 1.5, "managers_pod": 7, "no_leader_pods": "Leads"}, "error"),
])
def test_held_or_damaged_mapping_keeps_the_last_good_one(pod_mode, as_user, su, world, detail, status):
    """The facts sync keeps the stored mapping when a read is empty, shrank or failed; the database
    keeps using it, scope does not move, and a damaged health row never breaks the Admin read."""
    members = su.execute("select * from private.pod_member order by pa_key").fetchall()
    before = managers(su)
    put_detail(su, detail)
    teams = pod_mode.call("admin_teams")
    assert teams["mapping"]["status"] == status and teams["warnings"]["mapping_held"] is True
    if status == "error":
        assert teams["mapping"]["reason"] is None and teams["mapping"]["read_at"] is None
        assert (teams["mapping"]["spellings"], teams["mapping"]["with_pod"], teams["mapping"]["labels"]) == (
            None, None, None)
    assert finish(pod_mode) == 0
    assert managers(su) == before
    assert su.execute("select * from private.pod_member order by pa_key").fetchall() == members
    assert scope_of(as_user, "mgr_b") == pod_scope(world)["mgr_b"]


@pytest.mark.parametrize("value", ['"POD"', "true", '{"source": "pod"}', '" pod"', None])
def test_damaged_or_missing_flag_is_hr(pods, as_user, su, world, value):
    if value is None:
        su.execute("delete from private.app_flag where name = 'team_source'")
    else:
        su.execute("update private.app_flag set value = %s::jsonb where name = 'team_source'", [value])
    assert su.execute("select private.team_source()").fetchone()[0] == "hr"
    assert as_user("mgr_a").call("me")["team_source"] == "hr"
    with su.transaction(force_rollback=True):
        su.execute("update private.lead set manager_person_id = null where lead_id = 'T-A1-001'")
        assert managers(su)["T-A1-001"] is None  # the trigger stays off


# ---------------------------------------------------------------------------
# The nightly access check
# ---------------------------------------------------------------------------

def access_check(su, *setup: str) -> dict:
    with su.transaction(force_rollback=True):
        for s in setup:
            su.execute(s)
        su.execute("set local role hub_worker")
        return su.execute("select worker.access_check()").fetchone()[0]


def test_access_check_agrees_in_pod_mode(pod_mode, su, world):
    assert access_check(su) == {"users_checked": len(world.users), "differences": []}


def test_access_check_reports_a_wrong_manager_in_pod_mode(pod_mode, su, world):
    """Written out from the pod rule, not from the stored teams: a stale team and a lead moved with
    the trigger off both show."""
    result = access_check(
        su, "alter table private.lead disable trigger lead_team_guard_insert",
        "alter table private.lead disable trigger lead_team_guard_update",
        f"update private.person set team_manager_id = {world.person_ids['mgr_top']} "
        f"where person_id = {world.person_ids['pa_a1']}",
        f"update private.lead set manager_person_id = {world.person_ids['mgr_top']} where lead_id = 'T-A1-001'")
    got = {d["user_key"]: (d["expected"], d["api"]) for d in result["differences"]}
    key = {k: hashlib.sha256(str(world.users[k].user_id).encode()).hexdigest()[:16] for k in ("mgr_b", "mgr_top")}
    assert got == {key["mgr_b"]: (9, 8), key["mgr_top"]: (2, 3)}


# ---------------------------------------------------------------------------
# The migration on seeded data: before and after
# ---------------------------------------------------------------------------

NEW_KEYS = {"team_source", "leads_pods"}
PEOPLE_KEYS = {"team_pod", "team_manager_id", "team_manager_name", "team_from", "mapped_pod", "map_state"}


def seed_users(url: str) -> list[User]:
    """An app_user for every synthetic person, leadership account and the admin."""
    with psycopg.connect(url, autocommit=True) as conn:
        emails = [r[0] for r in conn.execute(
            "select email from private.person union select email from private.leadership_allowlist "
            "union select email from private.admin_email order by 1").fetchall()]
        users = [User(e, e, uuid.uuid5(uuid.NAMESPACE_URL, f"pod-teams-test/{e}"), "any") for e in emails]
        for u in users:
            conn.execute("insert into private.app_user (user_id, email) values (%s, %s) on conflict do nothing",
                         [u.user_id, u.email])
        conn.execute("update private.rate_limit set per_hour = 1000000")
    return users


def capture(url: str, users: list[User]) -> dict:
    with psycopg.connect(url, autocommit=True) as conn:
        out = {"leads": conn.execute(
            "select lead_id, owner_person_id, manager_person_id, pod, row_hash from private.lead order by 1"
        ).fetchall(),
               "scope": {}, "api": {}}
        for u in users:  # what the API's own predicate gives each user (private.current_access, private.in_scope)
            with conn.transaction(force_rollback=True):
                conn.execute("select set_config('request.jwt.claims', %s, true)",
                             [json.dumps({"sub": str(u.user_id), "role": "authenticated"})])
                try:
                    with conn.transaction():
                        out["scope"][u.email] = conn.execute(
                            "with c as (select private.current_access() as v) "
                            "select coalesce(array_agg(l.lead_id order by l.lead_id), '{}') "
                            "from private.lead l, c where private.in_scope(l, c.v)").fetchone()[0]
                except psycopg.errors.InsufficientPrivilege:
                    out["scope"][u.email] = None
        picked = [u for u in users if u.email.split(".")[1].startswith(("manager00", "advisor00", "leader", "admin"))]
        for u in picked:
            api = Api(conn, u)
            try:
                me = api.call("me")
            except ApiError:
                continue
            out["api"][u.email] = {
                "me": {k: v for k, v in me.items() if k not in NEW_KEYS},
                "options": api.call("lead_filter_options"),
                "breakdown": api.call("home_breakdown"),
            }
            if me["role"] == "admin":
                rows = api.call("admin_list_people")["rows"]
                out["api"][u.email]["people"] = [{k: v for k, v in r.items() if k not in PEOPLE_KEYS} for r in rows]
    return out


@pytest.fixture(scope="module")
def seeded(server):
    name = f"hub_test_{os.getpid()}_podseed"
    files = pgtest.migration_files()
    assert NEW in [p.name for p in files]
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < NEW])
        seed.main(["--database-url", url, "--leads", "400", "--set-domain"])
        users = seed_users(url)
        before = capture(url, users)
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        yield url, users, before, capture(url, users)
    finally:
        pgtest.drop_database(server, name)


def test_migration_fills_person_teams_and_changes_no_lead(seeded):
    url, _users, before, after = seeded
    assert after["leads"] == before["leads"]
    with psycopg.connect(url) as conn:
        assert conn.execute("select private.team_source(), private.team_preview('hr') ->> 'leads_changing'"
                            ).fetchone() == ("hr", "0")
        wrong = conn.execute(
            """select count(*) from private.person p
               where p.team_from is distinct from 'hr' or p.team_pod is not null
                  or p.team_manager_id is distinct from (
                       select m.person_id from private.person m
                        where m.email = p.manager_email and m.person_id <> p.person_id)
            """).fetchone()[0]
        assert wrong == 0
        assert conn.execute("select count(*) from private.person where map_state <> 'not_loaded'").fetchone()[0] == 0


def test_hr_mode_scope_is_todays_on_seeded_data(seeded):
    """Every user's scope, and what me, the filter options, the home breakdown and the people list
    return, are the same after the migration, and again with a mapping and pod decisions stored."""
    url, users, before, after = seeded
    assert len(before["scope"]) == len(users) > 70
    assert sum(1 for s in before["scope"].values() if s is None) >= 1  # the inactive advisor
    assert after["scope"] == before["scope"]
    assert after["api"] == before["api"] and len(before["api"]) >= 8
    with psycopg.connect(url, autocommit=True) as conn:
        people = [{"name": n, "email": e, "level": lv} for n, e, lv in conn.execute(
            "select name, email, level from private.person where email like 'synthetic.%'").fetchall()]
        ids = dict(conn.execute("select email, person_id from private.person").fetchall())
        with conn.transaction():
            counts = seed.seed_pods(conn, people, ids, "example.test")
        assert counts["pod_members"] == 70 and counts["pod_decisions"] == 7
    again = capture(url, users)
    assert again["leads"] == before["leads"] and again["scope"] == before["scope"] and again["api"] == before["api"]


# ---------------------------------------------------------------------------
# Review round: HR decisions never move leads; who holds the lock; a demoted leader; a stale marker
# ---------------------------------------------------------------------------

def test_decision_in_hr_mode_never_rewrites_an_out_of_step_lead(pods, as_user, su, world):
    """A lead already out of step in HR mode stays as it is when a pod is decided; only an explicit
    apply moves it, and the decision says how many it would move."""
    su.execute("update private.lead set manager_person_id = %s where lead_id = 'T-A1-001'",
               [world.person_ids["mgr_top"]])
    admin = as_user("admin")
    out = admin.call("admin_decide_pod", p_pod="Pod Alpha", p_decision="leader",
                     p_person_id=world.person_ids["mgr_b"])
    assert (out["team_source"], out["applied"], out["leads_changed"], out["remaining"]) == ("hr", 0, 0, 1)
    assert managers(su)["T-A1-001"] == world.person_ids["mgr_top"]
    teams = admin.call("admin_teams")
    assert teams["warnings"]["out_of_step"] == 1 and teams["apply"]["pending"] is False
    assert admin.call("admin_apply_teams")["applied"] == 1
    assert managers(su)["T-A1-001"] == world.person_ids["mgr_a"]


def test_two_admins_collide_on_their_own_lock(pods, as_user, db_url):
    with psycopg.connect(db_url) as other:
        other.execute("select pg_advisory_xact_lock(%s)", [LOCK_KEY + 1])  # another admin's call, still open
        err = expect_error("invalid_state", as_user("admin").call, "admin_apply_teams")
        assert err.detail == "admin_busy"
        other.rollback()


def test_demoted_leader_manages_nobody(pod_mode, as_user, su, world):
    alpha = {lead for lead, f in world.leads.items() if f["group"] in ("A1", "A2")}
    su.execute("update private.person set level = 'L2', role_hr = 'IC' where person_id = %s",
               [world.person_ids["mgr_b"]])
    assert finish(pod_mode) == len(alpha)
    assert {managers(su)[lead] for lead in alpha} == {None}
    assert not (alpha & scope_of(as_user, "mgr_b"))
    assert access_check(su) == {"users_checked": len(world.users), "differences": []}
    pod = next(p for p in pod_mode.call("admin_teams")["pods"] if p["pod_key"] == "pod alpha")
    assert pod["warnings"] == ["leader_not_manager"]


def test_a_stale_apply_marker_does_not_hide_the_alarm(pods, as_user, su, world):
    admin = as_user("admin")
    su.execute("update private.lead set manager_person_id = %s where lead_id = 'T-A1-001'",
               [world.person_ids["mgr_top"]])
    su.execute("""insert into private.app_flag (name, value, updated_at)
                  values ('team_apply', '{"since": "2026-12-01T08:00:00+00:00"}', now() - interval '2 hours')""")
    teams = admin.call("admin_teams")
    assert teams["apply"]["pending"] is False and teams["warnings"]["out_of_step"] == 1
    su.execute("update private.app_flag set updated_at = now() where name = 'team_apply'")
    assert admin.call("admin_teams")["apply"]["pending"] is True
