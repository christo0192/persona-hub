"""20261221002800_search_text_index: the stored column private.lead_insight.search_tsv is dropped and
search reads a GIN expression index on the same expression; what search returns does not change.

Proof, on a database built up to the migration before it and filled by the synthetic seed plus
invented edge cards (with and without a story, empty, nested, non-string values):
  * parity: each row's stored search_tsv, read before the migration, equals the expression computed
    from the card after it; api.search_leads returns the same pages (every page, as leadership and
    as an advisor, for common and rare words, phrases, hyphenated words and negations);
  * the planner answers the text-hit query of private.lead_text_hits through lead_insight_search_idx
    (EXPLAIN as hub_api, custom and generic plans, with and without the function's settings);
  * hub_worker can insert and update a card through worker.lead_insight, and the index finds it
    (the index expression uses built-in functions only, so the writer needs no EXECUTE grant);
  * only the expression changed in the two functions' catalog entries, the view keeps its grants,
    and the down file puts back the column, its index, the view and the earlier function texts
    (up, down, up).
"""

from __future__ import annotations

import os
import re
import sys

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

import pgtest
from helpers import ROOT, Api, User, uid

sys.path.insert(0, str(ROOT / "db" / "seed"))

import seed  # noqa: E402

NEW = "20261221002800_search_text_index.sql"
PREV = "20261217002400_search_common_words.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
INDEX = "lead_insight_search_idx"
OLD_INDEX = "lead_insight_search_tsv_idx"
EXPR = "jsonb_to_tsvector('simple'::regconfig, {a}card - 'story', '[\"string\"]'::jsonb)"
TSV = EXPR.format(a="")
FUNCTIONS = ("private.lead_text_hits(tsquery,text)", "api.search_leads(text,text)")
HITS_HEAD = "function private.lead_text_hits("
SEARCH_HEAD = "create or replace function api.search_leads("

# Invented cards beside the seed's: the story must stay out, everything else as stored before.
EDGE_CARDS = {
    "SYN-EDGE-EMPTY": {},
    "SYN-EDGE-STORYONLY": {"story": {"text": "Synthetic story edgestoryword only", "stale": False}},
    "SYN-EDGE-NESTED": {"summary": "Synthetic edgenested summary", "story": "edgestoryword as a string",
                        "pains": [{"quote": "edge quote with story word", "story": "nestedstoryword kept"}]},
    "SYN-EDGE-TYPES": {"summary": "Synthetic edgetypes", "n": 42, "flag": True, "none": None,
                       "list": ["edgelistword", 7, {"deep": "edgedeepword"}]},
    "SYN-EDGE-ODD": {"summary": "Ünïcode café naïve résumé edgeodd 'quoted' a-b c_d", "pains": []},
}


def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    return text[start:text.index("\n$$;\n", start) + len("\n$$;\n")]


def catalog(conn) -> dict:
    out = {}
    for signature in FUNCTIONS:
        out[signature] = conn.execute(
            """select p.prosrc, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid), p.prosecdef,
                      p.proconfig, pg_get_userbyid(p.proowner), p.provolatile, p.proacl::text, p.prolang,
                      p.proretset
               from pg_proc p where p.oid = to_regprocedure(%s)""", [signature]).fetchone()
    return out


def view_state(conn) -> tuple:
    return conn.execute(
        """select c.relacl::text, pg_get_userbyid(c.relowner), c.reloptions,
                  array(select a.attname::text from pg_attribute a
                        where a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped order by a.attnum)
           from pg_class c where c.oid = 'worker.lead_insight'::regclass""").fetchone()


def index_defs(conn) -> dict:
    return dict(conn.execute(
        """select c.relname::text, pg_get_indexdef(c.oid) from pg_index i join pg_class c on c.oid = i.indexrelid
           where i.indrelid = 'private.lead_insight'::regclass""").fetchall())


def column_expr(conn):
    row = conn.execute(
        """select pg_get_expr(d.adbin, d.adrelid) from pg_attrdef d
           join pg_attribute a on a.attrelid = d.adrelid and a.attnum = d.adnum
           where d.adrelid = 'private.lead_insight'::regclass and a.attname = 'search_tsv'
             and not a.attisdropped""").fetchone()
    return row[0] if row else None


def query_cases(conn) -> list[str]:
    """Words and phrases taken from the stored text: the most common words, a rare one, a phrase,
    a hyphenated pair, a negation, and the edge cards' words (one only in a story)."""
    common = [r[0] for r in conn.execute(
        "select word from ts_stat('select search_tsv from private.lead_insight') "
        "where word ~ '^[a-z]{4,}$' order by ndoc desc, word limit 3").fetchall()]
    rare = conn.execute(
        "select word from ts_stat('select search_tsv from private.lead_insight') "
        "where word ~ '^[a-z]{4,}$' order by ndoc, word limit 1").fetchone()[0]
    summary = conn.execute(
        "select card ->> 'summary' from private.lead_insight where lead_id like 'SYN-0%' "
        "and card ? 'summary' order by lead_id limit 1").fetchone()[0]
    w1, w2 = re.findall(r"[A-Za-z]{3,}", summary)[:2]
    return [*common, rare, f'"{w1} {w2}"', f"{w1}-{w2}", f"{common[0]} -{common[1]}", "edgestoryword",
            "nestedstoryword", "edgelistword", "edgedeepword", "edgetypes", "café", "42"]


def users(conn) -> dict[str, User]:
    leader = User("leader", "synthetic.leader001@example.test", uid("search-leader"), "leadership")
    advisor = User("advisor", "synthetic.advisor001@example.test", uid("search-advisor"), "pa")
    for user in (leader, advisor):
        conn.execute("insert into private.app_user (user_id, email) values (%s, %s) on conflict do nothing",
                     [user.user_id, user.email])
    return {"leader": leader, "advisor": advisor}


def all_pages(conn, user: User, q: str) -> list:
    pages, cursor = [], None
    for _ in range(200):
        page = Api(conn, user).call("search_leads", p_q=q, p_cursor=cursor)
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("search paging did not end")


def searches(conn, people: dict[str, User], cases: list[str]) -> dict:
    return {(key, q): all_pages(conn, user, q) for key, user in people.items() for q in cases}


def stored_or_computed(conn, column: str) -> dict[str, str]:
    return dict(conn.execute(f"select lead_id, ({column})::text from private.lead_insight").fetchall())


@pytest.fixture(scope="module")
def migrated(server):
    files = pgtest.migration_files()
    names = [p.name for p in files]
    assert NEW in names, f"{NEW} is missing"
    name = f"hub_test_{os.getpid()}_text_index"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < NEW])
        seed.main(["--database-url", url, "--leads", "300", "--set-domain"])
        with psycopg.connect(url, autocommit=True) as conn:
            for lead_id, card in EDGE_CARDS.items():
                conn.execute("insert into private.lead (lead_id, status_bucket, stage) values (%s, 'fu', 'followup')",
                             [lead_id])
                conn.execute("insert into private.lead_insight (lead_id, card) values (%s, %s)", [lead_id, Jsonb(card)])
            conn.execute("update private.rate_limit set per_hour = 1000000")
            people = users(conn)
            cases = query_cases(conn)
            before = {
                "stored": stored_or_computed(conn, "search_tsv"),
                "with_story": conn.execute("select count(*) from private.lead_insight where card ? 'story'"
                                           ).fetchone()[0],
                "without_story": conn.execute("select count(*) from private.lead_insight where not card ? 'story'"
                                              ).fetchone()[0],
                "catalog": catalog(conn),
                "view": view_state(conn),
                "indexes": index_defs(conn),
                "column": column_expr(conn),
                "search": searches(conn, people, cases),
            }
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        with psycopg.connect(url, autocommit=True) as conn:
            after = {"catalog": catalog(conn), "view": view_state(conn), "indexes": index_defs(conn)}
    except BaseException:
        pgtest.drop_database(server, name)
        raise
    yield {"url": url, "before": before, "after": after, "people": people, "cases": cases}
    pgtest.drop_database(server, name)


# ---------------------------------------------------------------------------
# Parity
# ---------------------------------------------------------------------------

def test_the_expression_equals_every_stored_vector(migrated):
    before = migrated["before"]
    assert before["with_story"] >= 3 and before["without_story"] >= 3, before  # both kinds of card
    with psycopg.connect(migrated["url"]) as conn:
        computed = stored_or_computed(conn, TSV)
    assert len(computed) == len(before["stored"]) > 50
    assert computed == before["stored"]
    assert "edgestoryword" not in computed["SYN-EDGE-STORYONLY"] + computed["SYN-EDGE-NESTED"]
    assert "nestedstoryword" in computed["SYN-EDGE-NESTED"] and computed["SYN-EDGE-EMPTY"] == ""


def test_search_returns_the_same_pages(migrated):
    with psycopg.connect(migrated["url"], autocommit=True) as conn:
        after = searches(conn, migrated["people"], migrated["cases"])
    before = migrated["before"]["search"]
    assert after == before
    # the cases reach text hits, more than one page, and the story stays unsearchable
    rows = {k: [r for p in pages for r in p["rows"]] for k, pages in after.items()}
    assert any(r["matched"] == "text" for k, rs in rows.items() for r in rs if k[1].startswith('"'))
    assert any(len(pages) > 1 for pages in after.values())
    assert rows[("leader", "edgestoryword")] == []
    assert [r["lead_id"] for r in rows[("leader", "nestedstoryword")]] == ["SYN-EDGE-NESTED"]


# ---------------------------------------------------------------------------
# The index, the planner and the writer
# ---------------------------------------------------------------------------

def test_the_old_column_and_index_are_gone_and_nothing_reads_them(migrated):
    after = migrated["after"]
    assert set(after["indexes"]) == {"lead_insight_pkey", INDEX}
    assert after["indexes"][INDEX] == (
        "CREATE INDEX lead_insight_search_idx ON private.lead_insight USING gin "
        "(jsonb_to_tsvector('simple'::regconfig, (card - 'story'::text), '[\"string\"]'::jsonb))")
    with psycopg.connect(migrated["url"]) as conn:
        assert column_expr(conn) is None
        readers = conn.execute(
            """select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid = p.pronamespace
               where n.nspname in ('api', 'app', 'private', 'worker') and p.prosrc like '%search_tsv%'""").fetchall()
        assert readers == []
        assert conn.execute("select count(*) from pg_proc where proname = 'insight_search_tsv'").fetchone()[0] == 0


def hit_query(conn) -> str:
    src = conn.execute("select prosrc from pg_proc where oid = to_regprocedure(%s)", [FUNCTIONS[0]]).fetchone()[0]
    query = re.sub(r"\bp_tsq\b", "$1", re.sub(r"\bp_after\b", "$2", src))
    assert "$1" in query and "$2" in query and TSV.replace("card", "lt.card") in query, query
    return query


def plan_nodes(plan: dict) -> list[dict]:
    out = [plan]
    for child in plan.get("Plans", []):
        out.extend(plan_nodes(child))
    return out


@pytest.mark.parametrize("settings", ["function", "default"])
@pytest.mark.parametrize("mode", ["force_custom_plan", "force_generic_plan"])
@pytest.mark.parametrize("q", ["word", "phrase"])
def test_the_text_hit_query_uses_the_index(migrated, settings, mode, q):
    """EXPLAIN of private.lead_text_hits' own text, as hub_api: with the function's settings (the
    lookup as it runs) the GIN index is the only path; with default settings (no scan switched
    off) the index must still be usable, so the query's expression matches the index's."""
    tsq = migrated["cases"][0] if q == "word" else migrated["cases"][4]
    with psycopg.connect(migrated["url"], autocommit=True) as conn:
        query = hit_query(conn)
        config = conn.execute("select proconfig from pg_proc where oid = to_regprocedure(%s)",
                              [FUNCTIONS[0]]).fetchone()[0]
        with conn.transaction(force_rollback=True):
            conn.execute("set local role hub_api")
            conn.execute(sql.SQL("set local plan_cache_mode = {}").format(sql.Literal(mode)))
            if settings == "function":
                for item in config:
                    key, value = item.split("=", 1)
                    conn.execute(sql.SQL("select set_config({}, {}, true)").format(
                        sql.Literal(key), sql.Literal(value.strip('"'))))
            else:
                conn.execute("set local enable_seqscan = off")  # a small table: make the index the cheap path
            conn.execute("prepare hits (tsquery, text) as " + query)
            plan = conn.execute(sql.SQL("explain (format json) execute hits(websearch_to_tsquery('simple', {}), '')")
                                .format(sql.Literal(tsq))).fetchone()[0]
    nodes = plan_nodes(plan[0]["Plan"])
    assert INDEX in {n.get("Index Name") for n in nodes}, nodes
    assert not [n for n in nodes if n["Node Type"] == "Seq Scan"], nodes


def test_the_worker_writes_cards_through_its_view(migrated):
    """hub_worker inserts and updates a card through worker.lead_insight (an index expression over a
    private function would fail here: hub_worker may execute no private function), and the index
    finds the new text."""
    lead_id = "SYN-EDGE-WORKER"
    with psycopg.connect(migrated["url"], autocommit=True) as conn, conn.transaction(force_rollback=True):
        conn.execute("insert into private.lead (lead_id, status_bucket, stage) values (%s, 'fu', 'followup')",
                     [lead_id])
        conn.execute("set local role hub_worker")
        conn.execute("insert into worker.lead_insight (lead_id, card) values (%s, %s)",
                     [lead_id, Jsonb({"summary": "Synthetic workerfirstword", "story": "workerstoryword"})])
        conn.execute("update worker.lead_insight set card = %s where lead_id = %s",
                     [Jsonb({"summary": "Synthetic workersecondword", "pains": [{"quote": "workerquoteword"}]}),
                      lead_id])
        conn.execute("reset role")
        conn.execute("set local enable_seqscan = off")

        def found(word: str) -> list:
            return [r[0] for r in conn.execute(
                f"select lead_id from private.lead_insight where {TSV} @@ to_tsquery('simple', %s)", [word])]

        assert found("workersecondword") == [lead_id] and found("workerquoteword") == [lead_id]
        assert found("workerfirstword") == [] and found("workerstoryword") == []
        plan = "\n".join(r[0] for r in conn.execute(
            f"explain select lead_id from private.lead_insight where {TSV} @@ to_tsquery('simple', 'x')"))
        assert INDEX in plan, plan


# ---------------------------------------------------------------------------
# Catalog, view and the down file
# ---------------------------------------------------------------------------

def test_only_the_expression_changed():
    hits_prev = function_text(MIGRATIONS / PREV, "create " + HITS_HEAD)
    search_prev = function_text(MIGRATIONS / PREV, SEARCH_HEAD)
    hits_new = function_text(MIGRATIONS / NEW, "create or replace " + HITS_HEAD)
    search_new = function_text(MIGRATIONS / NEW, SEARCH_HEAD)
    assert hits_new == hits_prev.replace("create function", "create or replace function", 1).replace(
        "lt.search_tsv @@ p_tsq", EXPR.format(a="lt.") + " @@ p_tsq")
    assert search_prev.count("x.search_tsv @@ v_tsq") == 2
    assert search_new == search_prev.replace("x.search_tsv @@ v_tsq", EXPR.format(a="x.") + " @@ v_tsq")
    assert "search_tsv" not in hits_new + search_new
    # the down file holds the previous texts verbatim
    down = DOWN.read_text(encoding="utf-8")
    assert hits_prev.replace("create function", "create or replace function", 1) in down
    assert search_prev in down
    assert down.index("add column search_tsv") < down.index(HITS_HEAD)  # the column before its reader


def test_catalog_entries_change_only_their_text(migrated):
    before, after = migrated["before"]["catalog"], migrated["after"]["catalog"]
    for signature in FUNCTIONS:
        assert before[signature] is not None and after[signature] is not None, signature
        assert before[signature][1:] == after[signature][1:], signature
        assert before[signature][0] != after[signature][0], signature


def test_the_view_keeps_its_grants(migrated):
    before, after = migrated["before"]["view"], migrated["after"]["view"]
    assert before[:3] == after[:3]
    assert after[3] == [c for c in before[3] if c != "search_tsv"]
    with psycopg.connect(migrated["url"]) as conn:
        for privilege in ("select", "insert", "update", "delete"):
            assert conn.execute("select has_table_privilege('hub_worker', 'worker.lead_insight', %s)",
                                [privilege]).fetchone()[0], privilege
        for role in ("anon", "authenticated", "service_role"):
            assert not conn.execute("select has_table_privilege(%s, 'worker.lead_insight', 'select')",
                                    [role]).fetchone()[0], role


def test_down_and_up_again(migrated):
    url, before, after = migrated["url"], migrated["before"], migrated["after"]
    pgtest.apply_files(url, [DOWN])
    with psycopg.connect(url) as conn:
        assert column_expr(conn) == before["column"]
        assert index_defs(conn) == before["indexes"]
        assert catalog(conn) == before["catalog"]
        acl, owner, options, columns = view_state(conn)
        assert (acl, owner, options) == before["view"][:3]
        assert sorted(columns) == sorted(before["view"][3]) and columns[-1] == "search_tsv"
        assert stored_or_computed(conn, "search_tsv") == before["stored"]
    pgtest.apply_files(url, [MIGRATIONS / NEW])
    with psycopg.connect(url) as conn:
        assert catalog(conn) == after["catalog"]
        assert view_state(conn) == after["view"]
        assert index_defs(conn) == after["indexes"]
        assert stored_or_computed(conn, TSV) == before["stored"]
