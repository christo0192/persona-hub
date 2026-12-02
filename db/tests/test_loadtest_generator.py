"""The load-test generator (tools/loadtest/loadgen.py) at a tiny size: the same seed gives the
same rows, the scope has the shape the load test relies on, every name and email is invented,
and the timing harness's call mix runs against it for every role. The big run stays a manual
command (README, "Load test")."""

from __future__ import annotations

import os
import re
import sys
from datetime import date

import psycopg
import pytest

import pgtest
from helpers import ROOT

sys.path.insert(0, str(ROOT / "tools" / "loadtest"))

import loadbench  # noqa: E402
import loadgen  # noqa: E402

TODAY = date(2026, 12, 2)
CHECKED = ("private.person", "private.app_user", "private.lead", "private.lead_persona", "private.lead_insight",
           "private.lead_item", "private.objection_exchange", "private.promise", "private.call",
           "private.activity_event", "private.access_log", "private.rate_counter", "app.approach_stat")


def tiny(**overrides) -> loadgen.Params:
    p = loadgen.Params(leads=600, today=TODAY, heads=1, managers=3, advisors=12, exited=10, leaders=1, admins=1,
                       pods=3, matched_owners=15, unmatched_owners=6, unmatched_share=0.2,
                       bucket_shares="dcd=0.1,fu=0.05,int=0.05,ni=0.6,other=0.2", analysed_share=0.3,
                       stat_days=3, access_log_days=3, access_log_per_user_day=4, rate_counter_days=1,
                       vocabulary=300, sentences=400, personas=4)
    for key, value in overrides.items():
        setattr(p, key, value)
    return p


def checksums(url: str) -> dict[str, str]:
    out = {}
    with psycopg.connect(url) as conn:
        for table in CHECKED:
            out[table] = conn.execute(
                f"select md5(coalesce(string_agg(t::text, '|' order by t::text), '')) from {table} t"
            ).fetchone()[0]
    return out


@pytest.fixture(scope="module")
def built(server):
    name = f"hub_load_test_{os.getpid()}"
    try:
        url, counts = loadgen.build(server, name, tiny(), log=lambda _m: None)
        yield name, url, counts
    finally:
        pgtest.drop_database(server, name)


# ---------------------------------------------------------------------------
# Pure rules
# ---------------------------------------------------------------------------

def test_thresholds_are_cumulative_and_skewed():
    t = loadgen.zipf_thresholds(5, 1.0)
    assert len(t) == 4 and t == sorted(t) and 0 < t[0] < t[-1] < 1
    assert t[0] > 1 / 5  # rank 1 holds more than an even share
    assert loadgen.zipf_thresholds(1, 1.0) == [2.0]
    assert loadgen.cumulative([1, 1, 2]) == [0.25, 0.5]


def test_vocabulary_is_fixed_and_made_up():
    words = loadgen.vocabulary(500)
    assert words == loadgen.vocabulary(500)
    assert len(set(words)) == 500
    assert all(re.fullmatch(r"[a-z]+x", w) for w in words)


def test_params_are_checked():
    tiny().check()
    for bad in ({"scale": 0}, {"unmatched_share": 1.5}, {"bucket_shares": "ni=1,lost=1"},
                {"persona_share": 0.9, "provisional_share": 0.2}, {"matched_owners": 0}):
        with pytest.raises(ValueError):
            tiny(**bad).check()
    shares = tiny(bucket_shares="ni=3,other=1").shares()
    assert shares["ni"] == 0.75 and shares["dcd"] == 0 and abs(sum(shares.values()) - 1) < 1e-9
    assert tiny(scale=2).n_leads == 1200


def test_database_names_are_guarded():
    with pytest.raises(SystemExit):
        loadgen.check_name("hub_dev")
    assert loadgen.check_name("hub_load_x") == "hub_load_x"


# ---------------------------------------------------------------------------
# A generated database
# ---------------------------------------------------------------------------

def test_counts_follow_the_parameters(built):
    _name, _url, counts = built
    assert counts["private.lead"] == 600
    assert counts["private.person"] == 1 + 3 + 12 + 10
    assert counts["private.app_user"] == 1 + 3 + 12 + 1 + 1  # active people, leadership, admin
    assert 0.2 * 600 < counts["private.lead_insight"] < 0.4 * 600
    assert counts["private.call"] > 600 and counts["private.activity_event"] > 600
    assert counts["private.access_log"] > 0 and counts["private.rate_counter"] > 0


def test_same_seed_same_rows_other_seed_other_rows(server, built):
    _name, url, _counts = built
    first = checksums(url)
    name = f"hub_load_test_{os.getpid()}_b"
    try:
        again, _ = loadgen.build(server, name, tiny(), log=lambda _m: None)
        assert checksums(again) == first
        other, _ = loadgen.build(server, name, tiny(seed=2), log=lambda _m: None)
        changed = checksums(other)
        assert changed["private.lead"] != first["private.lead"]
        assert changed["private.call"] != first["private.call"]
    finally:
        pgtest.drop_database(server, name)


def test_scope_shape(built):
    _name, url, _counts = built
    with psycopg.connect(url) as conn:
        total = conn.execute("select count(*) from private.lead").fetchone()[0]
        unmatched = conn.execute("select count(*) from private.lead where owner_person_id is null").fetchone()[0]
        assert 0.12 * total < unmatched < 0.28 * total
        per_owner = [r[0] for r in conn.execute(
            "select count(*) from private.lead where owner_person_id is not null group by owner_person_id "
            "order by 1 desc").fetchall()]
        assert per_owner[0] > 2.5 * (sum(per_owner) / len(per_owner))  # a few owners hold very many
        buckets = dict(conn.execute("select status_bucket, count(*) from private.lead group by 1").fetchall())
        assert max(buckets, key=buckets.get) == "ni"
        # leads owned by people who left stay visible to their manager (manager_person_id is set)
        gone = conn.execute(
            "select count(*), count(l.manager_person_id) from private.lead l "
            "join private.person p on p.person_id = l.owner_person_id where not p.is_active").fetchone()
        assert gone[0] > 0 and gone[0] == gone[1]
        # every open promise belongs to an analysed lead, and some are open
        assert conn.execute("select count(*) from private.promise where state = 'open'").fetchone()[0] > 0
        assert conn.execute(
            "select count(*) from private.promise p where not exists "
            "(select 1 from private.lead_insight i where i.lead_id = p.lead_id)").fetchone()[0] == 0


def test_only_invented_names_and_example_test_emails(built):
    _name, url, _counts = built
    p = tiny()
    allowed = set().union(*loadgen.names(p).values())
    vocab = set(loadgen.vocabulary(p.vocabulary)) | {loadgen.RARE_WORD}
    with psycopg.connect(url) as conn:
        people = conn.execute("select name, email, pa_name from private.person").fetchall()
        assert people and all(n in allowed and pa == n for n, _e, pa in people)
        emails = [r[0] for r in conn.execute(
            "select email from private.person union all select email from private.app_user "
            "union all select email from private.leadership_allowlist union all select email from private.admin_email"
        ).fetchall()]
        assert emails and all(re.fullmatch(r"load\.[a-z]+[0-9]+@example\.test", e) for e in emails)
        owners = {r[0] for r in conn.execute("select distinct owner_name_raw from private.lead").fetchall()}
        assert owners <= allowed
        assert conn.execute("select count(*) from private.lead where lead_id !~ '^L[0-9]{7}$'").fetchone()[0] == 0
        texts = [r[0] for r in conn.execute(
            "select quote from private.lead_item union all select advisor_turn from private.objection_exchange "
            "union all select card ->> 'summary' from private.lead_insight").fetchall()]
        words = {w for t in texts for w in re.findall(r"[a-z]+", t)}
        assert words and words <= vocab


def test_harness_mix_runs_for_every_role(built):
    _name, url, _counts = built
    with psycopg.connect(url, autocommit=True) as conn:
        meta = dict(conn.execute("select key, value from loadtest.meta").fetchall())
        actors = loadbench.pick_actors(conn)
        assert set(actors) == set(loadbench.ROLES)
        assert actors["pa_many"].person_id != actors["pa_few"].person_id
        for role in loadbench.ROLES:
            actor = actors[role]
            cases = loadbench.cases_for(conn, actor, meta)
            cases += loadbench.add_followups(conn, actor, cases, depth=3)
            assert len({c.name for c in cases}) == len(cases)
            for case in cases:
                _t, result = loadbench.call(conn, actor, case.fn, case.args)
                assert result is not None, (role, case.name)
            # the harness's own scope count agrees with the api
            _t, home = loadbench.call(conn, actor, "home_counts", {})
            assert home["in_scope"] == actor.leads_in_scope, role


def test_percentiles():
    assert loadbench.percentile([1, 2, 3, 4, 5], 50) == 3
    assert loadbench.percentile([1, 2, 3, 4, 5], 100) == 5
    assert loadbench.percentile([10], 95) == 10
    s = loadbench.summary([0.001, 0.002, 0.003])
    assert s["n"] == 3 and s["p50"] == 2.0 and s["max"] == 3.0
