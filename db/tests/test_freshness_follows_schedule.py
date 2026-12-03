"""20261209001600_freshness_follows_schedule: api.data_freshness takes its amber and red limits
from the facts schedule the worker records (sync_state 'facts' / 'schedule', detail
facts_max_age_s in seconds) instead of a fixed 120 and 360 minutes.

  * amber when the last good facts run is older than the limit, red when older than twice the
    limit or 6 hours, whichever is longer (or never loaded); just under and just over each edge;
  * nothing recorded, or a recorded value that is not a number from 1800 to 43200 seconds: 120
    and 360 minutes exactly as before (out-of-range values are not clamped to the bounds);
  * the rule is the only change: the new text minus the rule is the old text, the catalog entry
    (owner, security definer, search_path, volatility, arguments, result, grants) is unchanged,
    the result keys are the same, and the down file puts back the old text;
  * who may execute it: every signed-in role, never anon, public or service_role.

All rows are invented; every call runs in a rolled-back transaction.
"""

from __future__ import annotations

import re

import pytest
from psycopg.types.json import Jsonb

from helpers import ROOT, ApiError

NEW = "20261209001600_freshness_follows_schedule.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
OLD = MIGRATIONS / "20261202000400_api_functions.sql"
OLD_HEAD = "create function api.data_freshness()"
NEW_HEAD = "create or replace function api.data_freshness()"

KEYS = {
    "server_time", "today", "facts_as_of", "facts_age_minutes", "facts_level", "facts_last_run_status",
    "analysed_through", "analysis_waiting", "analysis_delayed", "maintenance",
}  # fmt: skip

# What the migration adds to the old text, and the two lines of the rule it replaces.
ADDED_DECLARATIONS = "  v_recorded    jsonb;\n  v_limit       numeric;\n"
ADDED_BLOCK = """\
  -- The facts_stale limit the worker recorded for its facts times, in seconds; taken only from
  -- 1800 to 43200 (30 minutes to 12 hours), otherwise 120 minutes as before.
  v_limit := 120;
  select s.detail -> 'facts_max_age_s' into v_recorded
  from private.sync_state s where s.lane = 'facts' and s.source = 'schedule';
  if jsonb_typeof(v_recorded) = 'number' then
    if v_recorded::numeric >= 1800 and v_recorded::numeric <= 43200 then
      v_limit := v_recorded::numeric / 60;
    end if;
  end if;

"""
RULE = {
    "when v_facts_ok is null or v_age > greatest(2 * v_limit, 360) then 'red'":
        "when v_facts_ok is null or v_age > 360 then 'red'",
    "when v_age > v_limit then 'amber'": "when v_age > 120 then 'amber'",
}  # fmt: skip

TIMES = ["08:00", "11:00", "14:00", "17:00", "20:00"]


def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def body(text: str) -> str:
    return text[text.index("as $$\n") + len("as $$\n"):text.rindex("\n$$;")]


def freshness(as_user, ago_minutes: int | None, detail=None, *, lane: str = "facts", source: str = "schedule",
              user: str = "pa_a1") -> dict:  # fmt: skip
    """data_freshness() as `user` with one good facts run `ago_minutes` ago (None: never) and the
    sync_state row (`lane`, `source`) holding `detail` (None: no row)."""
    setup = [
        ("delete from private.sync_run", []),
        ("delete from private.sync_state where source = 'schedule'", []),
    ]
    if ago_minutes is not None:
        setup.append((
            "insert into private.sync_run (lane, started_at, finished_at, status) values "
            "('facts', now() - make_interval(mins => %s) - interval '5 minutes',"
            " now() - make_interval(mins => %s), 'ok')",
            [ago_minutes, ago_minutes]))  # fmt: skip
    if detail is not None:
        setup.append((
            "insert into private.sync_state (lane, source, watermark, detail) values (%s, %s, null, %s)",
            [lane, source, Jsonb(detail)]))  # fmt: skip
    return as_user(user).call("data_freshness", rollback=True, setup=setup)


def schedule(limit_s) -> dict:
    return {"facts_max_age_s": limit_s, "times": TIMES}


def catalog(conn) -> tuple:
    return conn.execute(
        """select p.prosrc, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid), p.prosecdef,
                  p.proconfig, pg_get_userbyid(p.proowner), p.provolatile, p.proacl::text, l.lanname, p.proretset
             from pg_proc p
             join pg_namespace n on n.oid = p.pronamespace
             join pg_language l on l.oid = p.prolang
            where n.nspname = 'api' and p.proname = 'data_freshness'"""
    ).fetchall()


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

# (recorded limit in seconds, the last minute that is still fresh, the last minute that is amber)
EDGES = [
    (7200, 120, 360),  # hourly: exactly as before
    (10800, 180, 360),  # 3 hours: twice is under 6 hours, so red stays at 6 hours
    (14400, 240, 480),  # production (five runs, 3 hours apart, plus one hour): red at twice
    (1800, 30, 360),  # the shortest limit taken
    (43200, 720, 1440),  # the longest limit taken
]


@pytest.mark.parametrize(("limit_s", "fresh_to", "amber_to"), EDGES)
def test_the_levels_follow_the_recorded_limit(as_user, limit_s, fresh_to, amber_to):
    detail = schedule(limit_s)
    assert freshness(as_user, fresh_to - 1, detail)["facts_level"] == "fresh"
    assert freshness(as_user, fresh_to, detail)["facts_level"] == "fresh"  # not older than the limit
    assert freshness(as_user, fresh_to + 1, detail)["facts_level"] == "amber"
    assert freshness(as_user, amber_to, detail)["facts_level"] == "amber"
    assert freshness(as_user, amber_to + 1, detail)["facts_level"] == "red"


def test_a_limit_of_part_minutes_compares_with_the_whole_minutes_shown(as_user):
    # 5000 s is 83.3 minutes: 83 is not older, 84 is
    detail = schedule(5000)
    assert freshness(as_user, 83, detail)["facts_level"] == "fresh"
    assert freshness(as_user, 84, detail)["facts_level"] == "amber"
    assert freshness(as_user, 361, detail)["facts_level"] == "red"


@pytest.mark.parametrize("detail", [None, schedule(14400)], ids=["nothing_recorded", "recorded"])
def test_never_loaded_is_red(as_user, detail):
    result = freshness(as_user, None, detail)
    assert result["facts_level"] == "red" and result["facts_as_of"] is None and result["facts_age_minutes"] is None


DEFAULTS = [
    pytest.param(None, id="no_row"),
    pytest.param({"times": TIMES}, id="no_limit_key"),
    pytest.param({}, id="empty_detail"),
    pytest.param(schedule(1799), id="under_30_minutes"),
    pytest.param(schedule(43201), id="over_12_hours"),
    pytest.param(schedule(86400), id="a_day"),
    pytest.param(schedule(0), id="zero"),
    pytest.param(schedule(-14400), id="negative"),
    pytest.param(schedule(1e12), id="huge"),
    pytest.param(schedule("14400"), id="a_string"),
    pytest.param(schedule(None), id="json_null"),
    pytest.param(schedule(True), id="a_boolean"),
    pytest.param(schedule([14400]), id="an_array"),
    pytest.param(schedule({"s": 14400}), id="an_object"),
    pytest.param("14400", id="detail_a_string"),
    pytest.param([14400], id="detail_an_array"),
]


@pytest.mark.parametrize("detail", DEFAULTS)
def test_without_a_sensible_recorded_limit_the_levels_are_as_before(as_user, detail):
    assert freshness(as_user, 120, detail)["facts_level"] == "fresh"
    assert freshness(as_user, 121, detail)["facts_level"] == "amber"
    assert freshness(as_user, 360, detail)["facts_level"] == "amber"
    assert freshness(as_user, 361, detail)["facts_level"] == "red"


@pytest.mark.parametrize(("lane", "source"), [("analysis", "schedule"), ("housekeeping", "schedule")])
def test_only_the_facts_lane_schedule_row_counts(as_user, lane, source):
    detail = schedule(14400)
    assert freshness(as_user, 121, detail, lane=lane, source=source)["facts_level"] == "amber"
    assert freshness(as_user, 121, detail)["facts_level"] == "fresh"


def test_the_result_keeps_its_keys_and_types(as_user):
    result = freshness(as_user, 30, schedule(14400))
    assert set(result) == KEYS
    assert result["facts_age_minutes"] == 30 and isinstance(result["facts_age_minutes"], int)
    assert isinstance(result["facts_as_of"], str) and isinstance(result["server_time"], str)
    assert result["facts_last_run_status"] == "ok" and isinstance(result["maintenance"], bool)
    assert isinstance(result["analysis_waiting"], int) and isinstance(result["analysis_delayed"], int)


# ---------------------------------------------------------------------------
# The only change, the catalog entry, the down file
# ---------------------------------------------------------------------------

def test_the_rule_is_the_only_change_to_the_text():
    old = function_text(OLD, OLD_HEAD)
    new = function_text(MIGRATIONS / NEW, NEW_HEAD)
    # the same head (arguments, result, language, volatility, security definer, search_path)
    assert new[:new.index("as $$\n")] == old[:old.index("as $$\n")].replace(OLD_HEAD, NEW_HEAD, 1)
    undone = body(new)
    for piece in (ADDED_DECLARATIONS, ADDED_BLOCK, *RULE):
        assert undone.count(piece) == 1, piece
    undone = undone.replace(ADDED_DECLARATIONS, "").replace(ADDED_BLOCK, "")
    for new_line, old_line in RULE.items():
        undone = undone.replace(new_line, old_line)
    assert undone == body(old)
    # same keys in the same order, no dynamic SQL, the same rate limit and still no access log
    keys = re.compile(r"^    '(\w+)', ", re.M)
    assert keys.findall(body(new)) == keys.findall(body(old)) and set(keys.findall(body(new))) == KEYS
    assert "execute" not in body(new).lower() and "format(" not in body(new).lower()
    assert body(new).count("private.rate_check(v, 'fresh')") == 1 and "log_access" not in body(new)
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    assert not re.search(r"^\s*(grant|revoke|alter|drop|create\s+(table|index))\b", text, re.I | re.M)


def test_the_catalog_entry_is_unchanged_and_the_down_file_puts_back_the_old_text(su):
    [now] = catalog(su)
    assert now[0].strip("\n") == body(function_text(MIGRATIONS / NEW, NEW_HEAD))
    assert now[1:7] == ("", "jsonb", True, ['search_path=""'], "hub_api", "v")
    with su.transaction(force_rollback=True):
        su.execute("set local role hub_test_migrator")
        su.execute(DOWN.read_text(encoding="utf-8"))
        su.execute("reset role")
        [down] = catalog(su)
        assert down[0].strip("\n") == body(function_text(OLD, OLD_HEAD))
        assert down[1:] == now[1:]  # arguments, result, definer, search_path, owner, volatility, grants
        su.execute("set local role hub_test_migrator")
        su.execute((MIGRATIONS / NEW).read_text(encoding="utf-8"))
        su.execute("reset role")
        assert catalog(su) == [now]


def test_who_may_execute_it(su, as_user):
    oid = su.execute("select 'api.data_freshness()'::regprocedure::oid").fetchone()[0]
    public = su.execute(
        "select count(*) from aclexplode((select proacl from pg_proc where oid = %s)) a where a.grantee = 0", [oid]
    ).fetchone()[0]
    assert public == 0
    for role in ("anon", "service_role", "hub_worker"):
        assert not su.execute("select has_function_privilege(%s, %s, 'execute')", [role, oid]).fetchone()[0], role
    assert su.execute("select has_function_privilege('authenticated', %s, 'execute')", [oid]).fetchone()[0]
    with pytest.raises(ApiError) as info:
        freshness(as_user, 30, schedule(14400), user=None)
    assert info.value.sqlstate == "42501"
    for user in ("pa_a1", "leader", "admin"):
        assert freshness(as_user, 241, schedule(14400), user=user)["facts_level"] == "amber"
