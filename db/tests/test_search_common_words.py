"""20261217002400_search_common_words: api.search_leads finds its text hits only through the GIN
index (private.lead_text_hits, with sequential and plain index scans switched off inside it), and
every branch of the hit query stops at 51 rows; what the function returns does not change.

Proof:
  * The previous text (20261215002250_search_speed) is loaded as hub_prev.search_leads, owned by
    hub_api like the original, in the test databases only. Each case calls previous and new in one
    transaction as the same user; they must agree exactly (JSON text, or error code, message and
    detail) and so must the access-log rows they write. Every case walks all its pages to the end,
    handing each page's cursor to both, and the rows of all pages have no duplicate lead.
  * Cases: the queries, actors and odd cursors of test_search_speed.py on its fixture rows, plus
    invented rows: a word in about half of the analysed texts, a rare word, a word only in the last
    tenth of the ids, ids that also match as text, more than 50 contains-only id matches followed by
    text hits (a rank-1 cursor in plain paging), an insight row with an empty vector, leads without
    an insight row, removed leads, leads in and out of each scope, on a shuffled insight heap.
  * On a larger invented set (8,000 leads, 6,000 insight rows with large stored vectors on a shuffled
    heap; a word in about half of them, one in about a sixth, one only in the last tenth of the ids,
    one rare): the lookup's plan is the GIN bitmap scan and nothing else; no node of the hit query
    tests search_tsv row by row; a search of plain words reads no stored vector at all (the TOAST
    block counters of the insight table, flushed in the session, do not move), from the first call,
    after seven calls and after other roles' searches on the same connection, and with generic
    plans; buffers are compared with the previous function's, page 1 and a later page. Phrases,
    hyphenated words and negations give the index a loosened query (private.search_loose_query,
    checked on hand-made queries and as a superset on the fixture rows) and test the exact query
    only on the candidates read before the cut, in order: their TOAST reads stay near what 51 vectors
    need, and the plan has no sort between that test and the cut.
  * The migration changes nothing else in api.search_leads' catalog entry, adds only the private
    helper, and its down file drops the helper and puts back exactly the previous text (up, down,
    up).
"""

from __future__ import annotations

import base64
import json
import os
import re

import psycopg
import pytest
from psycopg import sql
from test_search_speed import ACTORS, QUERIES, catalog, claims, cursor_of, fill_edges, plan_nodes, run

import pgtest
from helpers import ROOT, World, build_world

NEW = "20261217002400_search_common_words.sql"
PREV = "20261215002250_search_speed.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
HEAD = "create or replace function api.search_leads("
LOOKUP = "private.lead_text_hits(tsquery, text)"
LOOSE = "private.search_loose_query(tsquery)"


def function_text(path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(HEAD)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def body(text: str) -> str:
    return text[text.index("as $$\n") + len("as $$\n"):text.rindex("\n$$;")]


def lookup_entry(url: str, name: str = LOOKUP):
    """A helper's catalog entry, or None."""
    with psycopg.connect(url) as conn:
        return conn.execute(
            """select p.prosrc, p.proconfig, pg_get_userbyid(p.proowner), p.prosecdef, p.provolatile, p.proretset,
                      pg_get_function_result(p.oid)
               from pg_proc p where p.oid = to_regprocedure(%s)""", [name]).fetchone()


def load_prev(url: str) -> None:
    """The previous text as hub_prev.search_leads, owned by hub_api, executable by authenticated."""
    text = function_text(MIGRATIONS / PREV).replace("function api.search_leads(", "function hub_prev.search_leads(", 1)
    with psycopg.connect(url) as conn:
        conn.execute("create schema hub_prev authorization hub_api")
        conn.execute("grant usage on schema hub_prev to authenticated")
        conn.execute("set role hub_api")
        conn.execute(text)
        conn.execute("revoke all on function hub_prev.search_leads from public")
        conn.execute("grant all on function hub_prev.search_leads to authenticated")
        conn.execute("reset role")
        conn.commit()


def prepare(server: str, name: str, fill) -> tuple[str, World, tuple, tuple]:
    files = pgtest.migration_files()
    assert NEW in [p.name for p in files], f"{NEW} is missing"
    url = pgtest.create_database(server, name)
    try:
        pgtest.bootstrap(url)
        pgtest.apply_files(url, [p for p in files if p.name < NEW])
        with psycopg.connect(url, autocommit=True) as su:
            with su.transaction():
                world = build_world(su)
            with su.transaction():
                fill(su, world)
            su.execute("update private.rate_limit set per_hour = 1000000")
            # in these test databases only: no background analyze reads the stored vectors while the
            # TOAST counters are compared
            su.execute("alter table private.lead_insight set (autovacuum_enabled = false, "
                       "toast.autovacuum_enabled = false)")
            su.execute("vacuum analyze")
        before = catalog(url)
        assert lookup_entry(url) is None and lookup_entry(url, LOOSE) is None
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        after = catalog(url)
        load_prev(url)
    except BaseException:
        pgtest.drop_database(server, name)
        raise
    return url, world, before, after


# ---------------------------------------------------------------------------
# Invented rows for the comparisons
# ---------------------------------------------------------------------------

def fill_half(su, world: World) -> None:
    """Leads SYN-000001 .. SYN-000600 (owners A1, Bulk, Solo, none; every 50th removed) with an
    insight row on two of every three, inserted in shuffled order: halfword in about half, raremoth
    in three, lateword only from SYN-000541 on, the phrase "halfword plain" in some, xq in some.
    Leads SYNWORD-001 .. SYNWORD-030 match synword by id (synword is also in some texts); AXQ-001 ..
    AXQ-020 match xq inside the id (rank 1; with the fixture's MIXQ leads 60 of them);
    SYN-EMPTY has an insight row whose vector is empty."""
    p = world.person_ids
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, lead_status, status_bucket, stage,
                                     removed_at)
           select 'SYN-' || lpad(g::text, 6, '0'),
                  case g %% 4 when 0 then %(a1)s when 1 then %(bulk)s when 2 then %(solo)s end,
                  case g %% 4 when 0 then %(mgr_a)s when 1 then %(mgr_b)s end,
                  'Synthetic status', 'fu', 'followup', case when g %% 50 = 0 then now() end
           from generate_series(1, 600) as g
           union all
           select 'SYNWORD-' || lpad(g::text, 3, '0'), %(bulk)s, %(mgr_b)s, 'Synthetic status', 'fu', 'followup', null
           from generate_series(1, 30) as g
           union all
           select 'AXQ-' || lpad(g::text, 3, '0'), %(bulk)s, %(mgr_b)s, 'Synthetic status', 'fu', 'followup', null
           from generate_series(1, 20) as g
           union all
           select 'SYN-EMPTY', %(a1)s, %(mgr_a)s, 'Synthetic status', 'fu', 'followup', null""",
        {"a1": p["pa_a1"], "bulk": p["pa_bulk"], "solo": p["pa_solo"], "mgr_a": p["mgr_a"], "mgr_b": p["mgr_b"]})
    su.execute(
        """insert into private.lead_insight (lead_id, card)
           select x.lead_id, x.card from (
             select 'SYN-' || lpad(g::text, 6, '0') as lead_id,
                    jsonb_build_object(
                      'summary', 'Synthetic card w' || (g % 9) || ' w' || (g % 13)
                                 || case when md5('h' || g) < '8' then ' halfword' else '' end
                                 || case when g % 5 = 0 then ' plain' else ' other' end
                                 || case when g in (17, 301, 589) then ' raremoth' else '' end
                                 || case when g > 540 then ' lateword' else '' end
                                 || case when g % 6 = 1 then ' xq' else '' end
                                 || case when md5('f' || g) < '8' then ' a follow-up call' else '' end
                                 || case when md5('p' || g) < '8' then ' at a steady pace' else '' end
                                 || case when md5('a' || g) < '8' then ' alpha w2' else '' end
                                 || case when md5('b' || g) < '8' then ' w4 beta' else '' end
                                 || case when g % 41 = 0 then ' alpha beta' else '' end
                                 || case when g in (29, 433) then ' a co-founder at a quiet harbor' else '' end
                                 || case when g % 9 = 4 then ' it''s done' else '' end
                                 || case when g % 7 = 0 then ' synword' else '' end,
                      'pains', jsonb_build_array(jsonb_build_object('quote', 'quote w' || (g % 11)))) as card,
                    md5('s' || g) as shuffle
             from generate_series(1, 600) as g where g % 3 <> 0
             union all
             select 'SYNWORD-' || lpad(g::text, 3, '0'),
                    jsonb_build_object('summary', 'synword halfword in an id match'), md5('t' || g)
             from generate_series(1, 30, 4) as g
             union all
             select 'SYN-EMPTY', jsonb_build_object('n', 1), '0') as x
           order by x.shuffle""")
    for n in range(1, 4):
        su.execute(
            """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote, method)
               values (%s, %s, %s, timestamptz '2026-11-20 10:00+05:30' + make_interval(mins => %s), 'pain',
                       'PAIN_C01', %s, 'fixture')""",
            [f"SYN-00000{n}-q", f"SYN-00000{n}", f"C-SYN-{n}", n, "a halfword quote with plain words around it"])


def fill_small(su, world: World) -> None:
    fill_edges(su, world)
    fill_half(su, world)


# ---------------------------------------------------------------------------
# Previous and new, side by side
# ---------------------------------------------------------------------------

def both(conn: psycopg.Connection, world: World, key: str, q, cursor=None) -> dict[str, tuple]:
    """Previous and new in one transaction, each with the access-log rows it wrote; rolled back."""
    out = {}
    with conn.transaction(force_rollback=True):
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
        for schema in ("hub_prev", "api"):
            seen = conn.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]
            conn.execute("set local role authenticated")
            result = run(conn, schema, q, cursor)
            conn.execute("reset role")
            logged = [r[0] for r in conn.execute(
                "select to_jsonb(a) - 'id' from private.access_log a where a.id > %s order by a.id", [seen])]
            out[schema] = (result, logged)
    return out


def walk(conn, world: World, key: str, q) -> list[dict]:
    """Every page of a search, previous and new compared page by page; the new pages, or one
    {"error": ...} entry."""
    pages = []
    cursor = None
    for _ in range(200):
        got = both(conn, world, key, q, cursor)
        assert got["api"] == got["hub_prev"], (key, q, cursor, got)
        result = got["api"][0]
        if result[0] != "ok":
            return [{"error": result[1:]}]
        page = json.loads(result[1])
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            ids = [r["lead_id"] for pg in pages for r in pg["rows"]]
            assert len(ids) == len(set(ids)), (key, q)
            assert all(len(pg["rows"]) == 50 for pg in pages[:-1]), (key, q)
            return pages
    raise AssertionError("pagination did not end")


def walk_new(url, world, key, q):
    with psycopg.connect(url, autocommit=True) as conn:
        return walk(conn, world, key, q)


def decode(cursor: str) -> dict:
    return json.loads(base64.b64decode(cursor))


@pytest.fixture(scope="module")
def small(server):
    name = f"hub_test_{os.getpid()}_search_cw_small"
    yield prepare(server, name, fill_small)
    pgtest.drop_database(server, name)


SMALL_QUERIES = [
    "halfword", "raremoth", "lateword", "xq", "halfword w3", "w3 halfword", '"halfword plain"', '"plain halfword"',
    '"synthetic card"', "SYN-0001", "SYN-00", "synword", "SYNWORD-01", "halfword -plain", "lateword -halfword",
    "halfword or raremoth", "lateword or raremoth", "-halfword", "-halfword -plain", "raremoth or -halfword",
    "halfw", "half*", "halfword:*", "halfword & plain", "quote", "Synthetic", "SY", "w1", "SYN-EMPTY",
    # phrases: common, rare, both words common but seldom adjacent, hyphenated (common and rare),
    # with other words, with or, with negations (the negated part is left to the exact test)
    '"steady pace"', '"quiet harbor"', '"alpha beta"', '"beta alpha"', "follow-up", "co-founder", "follow-up call",
    '"steady pace" halfword', '"steady pace" or raremoth', "follow-up or co-founder", 'halfword -"steady pace"',
    '-"steady pace" halfword', "-follow-up halfword", "follow-up -halfword", '"steady pace" -follow-up',
    '-"steady pace" -follow-up', "follow-up or -halfword", "part-time-follow-up", '"a steady pace call"',
    # text the query parser must not take for operators
    "it's", "it's done", "'it''s'", '"don\'t stop"', "a <-> b", "halfword <-> plain", "!halfword", "halfword !plain",
    "<halfword>", "halfword <2> plain", "a\\b halfword", 'half"word', '"half""word"', "(halfword | plain)",
    "halfword & !plain", "follow-up's", "steady--pace",
    # negations without any phrase: the exact query, answered by the index alone
    "halfword -follow", "halfword -raremoth", "halfword or plain -lateword", "lateword -halfword -plain", "\\'", "'''",
]


def test_previous_and_new_are_identical(small):
    url, world, _before, _after = small
    stats = {"ok": 0, "error": 0, "multi_page": 0, "mixed_page": 0, "pages": 0}
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ACTORS:
            for q in SMALL_QUERIES + QUERIES:
                pages = walk(conn, world, key, q)
                if "error" in pages[0]:
                    stats["error"] += 1
                    continue
                stats["ok"] += 1
                stats["pages"] += len(pages)
                stats["multi_page"] += len(pages) > 1
                stats["mixed_page"] += sum(len({r["matched"] for r in page["rows"]}) == 2 for page in pages)
    print(f"\n{stats}")
    assert stats["ok"] > 600 and stats["error"] > 50 and stats["multi_page"] >= 25 and stats["mixed_page"] >= 10, stats


def test_expected_results(small):
    """A few results spelled out, so the comparisons above are not equal wrong answers."""
    url, world, _before, _after = small
    with psycopg.connect(url, autocommit=True) as conn:
        rows = [r for page in walk(conn, world, "leader", "halfword") for r in page["rows"]]
        expected = conn.execute(
            """select count(*) from private.lead_insight lt join private.lead l using (lead_id)
               where l.removed_at is null and lt.search_tsv @@ 'halfword'::tsquery""").fetchone()[0]
        assert len(rows) == expected > 150
        assert [r["lead_id"] for r in rows] == sorted(r["lead_id"] for r in rows)
        rare = [r["lead_id"] for page in walk(conn, world, "leader", "raremoth") for r in page["rows"]]
        assert rare == ["SYN-000017", "SYN-000301", "SYN-000589"]
        # all three on advisor Bulk's leads (g % 4 = 1), none on advisor Solo's
        assert [r["lead_id"] for page in walk(conn, world, "pa_bulk", "raremoth") for r in page["rows"]] == rare
        assert walk(conn, world, "pa_solo", "raremoth") == [{"rows": [], "next_cursor": None}]
        late = [r["lead_id"] for page in walk(conn, world, "leader", "lateword") for r in page["rows"]]
        assert len(late) > 30 and all(i > "SYN-000540" for i in late)
        assert walk(conn, world, "leader", "SYN-EMPTY")[0]["rows"][0]["matched"] == "lead_id"
    # synword: the 30 SYNWORD ids first (rank 0, also those whose text matches), then text only
    syn = [r for page in walk_new(url, world, "leader", "synword") for r in page["rows"]]
    assert [r["matched"] for r in syn[:30]] == ["lead_id"] * 30
    assert all(r["matched"] == "text" and r["lead_id"].startswith("SYN-") for r in syn[30:]) and len(syn) > 60


def test_a_rank_one_cursor_followed_by_text_hits(small):
    """Plain paging, no forged cursor: more than 50 ids contain xq (rank 1), so page 1 ends on a
    rank-1 cursor and page 2 holds the rest of them and then text hits."""
    url, world, _before, _after = small
    for key in ("leader", "pa_bulk", "mgr_b"):
        pages = walk_new(url, world, key, "xq")
        assert decode(pages[0]["next_cursor"])["k"] == 1, key
        kinds = [r["matched"] for r in pages[1]["rows"]]
        assert kinds[0] == "lead_id" and kinds[-1] == "text", (key, kinds)


ODD_CURSORS = [
    {"kind": "search", "k": 0, "id": "SYNWORD-010"},
    {"kind": "search", "k": 1, "id": "AMIXQ-005"},
    {"kind": "search", "k": 1, "id": "AXQ-015"},
    {"kind": "search", "k": 1, "id": "ZZZ"},
    {"kind": "search", "k": 1.5, "id": "A"},
    {"kind": "search", "k": 2, "id": "SYN-000300"},
    {"kind": "search", "k": 2, "id": "SYN-000540"},
    {"kind": "search", "k": 2, "id": "0"},
    {"kind": "search", "k": 2, "id": "zzz"},
    {"kind": "search", "k": 2.0, "id": "SYN-000100"},
    {"kind": "search", "k": 2.5, "id": "A"},
    {"kind": "search", "k": 3, "id": "A"},
    {"kind": "search", "k": -1, "id": "Z"},
    {"kind": "search", "k": "2", "id": "A"},
    {"kind": "search", "k": 2, "id": "bad id!"},
    {"kind": "list:priority", "k": 2, "id": "A"},
]


def test_odd_cursors_are_identical(small):
    url, world, _before, _after = small
    cursors = [cursor_of(c) for c in ODD_CURSORS] + ["not base64 !", "e30="]
    seen = set()
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ("leader", "admin", "pa_bulk", "mgr_b", "pa_solo", "nobody"):
            for q in ("halfword", "lateword", "xq", "synword", "SYN-0001", "mixq", "-halfword", '"halfword plain"'):
                for cursor in cursors:
                    got = both(conn, world, key, q, cursor)
                    assert got["api"] == got["hub_prev"], (key, q, cursor, got)
                    seen.add(got["api"][0][0] if got["api"][0][0] == "ok" else got["api"][0][2])
        # a forged cursor past the text rank: an empty page, not an error
        got = both(conn, world, "leader", "halfword", cursor_of({"kind": "search", "k": 3, "id": "A"}))
        assert json.loads(got["api"][0][1]) == {"rows": [], "next_cursor": None}
    assert seen == {"ok", "invalid_cursor", "not_authorised"}


def test_catalog_entry_is_unchanged(small):
    url, _world, before, after = small
    assert before[1:] == after[1:]
    assert before[0] != after[0], "search_leads was not replaced"
    assert after[3] is True and after[4] == ['search_path=""'] and after[5] == "hub_api"
    assert body(function_text(MIGRATIONS / NEW)) == after[0].strip("\n")


def test_the_lookup_is_declared_as_designed(small):
    """Private helpers like the others (owner hub_api, not a definer, search_path '', execute for
    no API role: test_catalog checks the last for every private function); the lookup has the three
    scan switches and its work_mem set on the function itself, so they apply only while it runs."""
    url, _world, _before, _after = small
    src, config, owner, secdef, volatility, retset, result = lookup_entry(url)
    assert owner == "hub_api" and secdef is False and volatility == "s" and retset and result == "SETOF text"
    assert sorted(config) == ['enable_indexonlyscan=off', 'enable_indexscan=off', 'enable_seqscan=off',
                              'search_path=""', 'work_mem=64MB']
    assert "lt.lead_id || '' > p_after" in src and "order by lt.lead_id" in src
    _src, config, owner, secdef, volatility, retset, result = lookup_entry(url, LOOSE)
    assert (owner, secdef, volatility, retset, result, config) == (
        "hub_api", False, "i", False, "tsquery", ['search_path=""'])
    with psycopg.connect(url) as conn:
        for role in ("anon", "authenticated", "service_role"):
            for name in (LOOKUP, LOOSE):
                got = conn.execute("select has_function_privilege(%s, %s, 'execute')", [role, name]).fetchone()[0]
                assert got is False, (role, name)
        work_mem = conn.execute("show work_mem").fetchone()[0]
        # the bound's expression keeps the column's collation, so the bound and the order agree
        same = conn.execute("select collation for (lead_id || '') = collation for (lead_id) "
                            "from private.lead_insight limit 1").fetchone()[0]
        assert same is True
        # the settings stay inside the function
        conn.execute("select count(*) from private.lead_text_hits(websearch_to_tsquery('simple', 'halfword'), '')")
        assert conn.execute("show enable_seqscan").fetchone()[0] == "on"
        assert conn.execute("show enable_indexscan").fetchone()[0] == "on"
        assert conn.execute("show enable_indexonlyscan").fetchone()[0] == "on"
        assert conn.execute("show work_mem").fetchone()[0] == work_mem != "64MB"


def test_up_down_up(small):
    url, _world, before, after = small
    lookup, loose = lookup_entry(url), lookup_entry(url, LOOSE)
    assert body(function_text(MIGRATIONS / PREV)) == before[0].strip("\n")
    assert function_text(MIGRATIONS / PREV) in DOWN.read_text(encoding="utf-8")
    pgtest.apply_files(url, [DOWN])
    try:
        assert catalog(url) == before
        assert lookup_entry(url) is None and lookup_entry(url, LOOSE) is None
    finally:
        pgtest.apply_files(url, [MIGRATIONS / NEW])
    assert catalog(url) == after
    assert lookup_entry(url) == lookup and lookup_entry(url, LOOSE) == loose


def test_only_the_hits_changed():
    """Outside the hit query (from "select m.*" to ") as h") the new text is the previous text plus
    the cursor bound v_after and the loose query; no dynamic SQL; the migration's only grant changes
    are the helpers' revokes, and its only scan switches are on the lookup."""
    def cut(text: str) -> str:
        start = text.index("select m.*")
        return text[:start] + text[text.index("\n    ) as h", start):]

    prev = body(function_text(MIGRATIONS / PREV))
    new = body(function_text(MIGRATIONS / NEW))
    added = [
        "  v_after  text;\n",
        "  -- the text branches' lower bound on lead_id: the cursor's id when the cursor is on a text hit,\n"
        "  -- else '' (below every lead id, which is never empty); see the note at the top\n"
        "  v_after := case when v_cursor is not null and v_ck = 2 then v_cid else '' end;\n",
        "  v_loose  tsquery;\n  v_recheck boolean;\n",
        "  -- the query the GIN index is given: for a query with a phrase a looser one that needs no recheck\n"
        "  -- of the stored vectors, and then the exact query is tested on the candidates a page can reach\n"
        "  -- (v_recheck); otherwise the exact query itself (see the note at the top)\n"
        "  v_loose := private.search_loose_query(v_tsq);\n"
        "  v_recheck := v_loose is not null;\n"
        "  v_loose := coalesce(v_loose, v_tsq);\n",
    ]
    for line in added:
        assert new.count(line) == 1, line
        new = new.replace(line, "")
    new = new.replace("(see 20261215002250_search_speed)", "(see the note at the top)")
    assert cut(prev) == cut(new)
    assert "execute" not in new.lower() and "format(" not in new.lower() and "enable_" not in new
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    code = re.sub(r"--[^\n]*", "", text)
    assert not re.search(r"^\s*(create|drop)\s+index\b|^\s*(grant|alter)\b", code, re.I | re.M)
    assert re.findall(r"^[ \t]*revoke\b.*$", code, re.I | re.M) == [
        "revoke all on function private.lead_text_hits(tsquery, text) from public, anon, authenticated, service_role;",
        "revoke all on function private.search_loose_query(tsquery) from public, anon, authenticated, service_role;"]
    switches = re.findall(r"^set (enable_\w+) = off$", code, re.M)
    assert switches == ["enable_seqscan", "enable_indexscan", "enable_indexonlyscan"]
    assert code.index("set enable_seqscan") < code.index("create or replace function api.search_leads")
    assert code.index("create function private.lead_text_hits") < code.index("set enable_seqscan")


LOOSE_CASES = [
    # (tsquery text, the loose form's text, or None when the exact query is to be used as it is)
    ("'a'", None),
    ("'a' & 'b' | 'c'", None),
    ("'a' <-> 'b'", "'a' & 'b'"),
    ("'a' <3> 'b' & 'c'", "'a' & 'b' & 'c'"),
    ("'a' <-> 'b' | 'c' <-> 'd'", "'a' & 'b' | 'c' & 'd'"),
    ("( 'a' | 'b' ) <-> 'c'", "( 'a' | 'b' ) & 'c'"),
    ("'a' & !'b'", None),
    ("'a' | 'b' & !'c'", None),
    ("'a' & !( 'b' <-> 'c' )", "'a'"),
    ("!( 'b' <-> 'c' ) & 'a' <-> 'd'", "'a' & 'd'"),
    ("'a' | !'b'", None),
    ("!'a'", None),
    # lexemes holding what would be operators outside quotes, quotes and backslashes
    ("'a<->b' <-> 'c!d'", "'a<->b' & 'c!d'"),
    ("'it''s' <-> 'x'", "'it''s' & 'x'"),
    ("'a\\\\b' <-> '&|()'", "'a\\\\b' & '&|()'"),
    ("'x' <-> 'y':*", "'x' & 'y':*"),
]


def test_the_loose_query(small):
    """private.search_loose_query on hand-made queries (lexemes with operator characters, quotes and
    backslashes), and on every query of this file: never a phrase operator or a negation in what it
    returns, and on the fixture rows every exact match is a loose match."""
    url, _world, _before, _after = small
    with psycopg.connect(url) as conn:
        for text, expected in LOOSE_CASES:
            got = conn.execute("select private.search_loose_query(%s::tsquery)::text", [text]).fetchone()[0]
            assert got == expected, (text, got, expected)
        checked = 0
        for q in SMALL_QUERIES + QUERIES + LAZY + NEGATED:
            if q is None or len(q.strip()) < 2:
                continue
            exact, loose, tree = conn.execute(
                "select t::text, private.search_loose_query(t)::text, querytree(t) "
                "from websearch_to_tsquery('simple', %s) as t", [q]).fetchone()
            if loose is None:
                # no phrase operator (the index answers it exactly), or nothing it can search
                assert "<" not in exact or tree == "T", (q, exact)
                continue
            assert "<" not in loose and "!" not in loose, (q, loose)
            missed = conn.execute(
                """select count(*) from private.lead_insight
                   where search_tsv @@ websearch_to_tsquery('simple', %s) and not search_tsv @@ %s::tsquery""",
                [q, loose]).fetchone()[0]
            assert missed == 0, (q, exact, loose)
            checked += 1
    assert checked >= 25, checked


# ---------------------------------------------------------------------------
# Volume: plans, stored vectors read, buffers
# ---------------------------------------------------------------------------

VOLUME_LEADS = 8_000
COMMON = "halfword"
MID = "midword"
LATE = "lateten"
RARE = "quillfeather"
TWO = f"{COMMON} w12"
PHRASE = f'"{COMMON} tailword"'
PLAIN = [COMMON, MID, LATE, RARE, TWO]
HYPHEN = "follow-up"
HYPHEN_RARE = "co-founder"
PHRASE_COMMON = '"steady pace"'
PHRASE_RARE = '"quiet harbor"'
PHRASE_APART = '"alpha beta"'
NEGATED = ['steady -"quiet harbor"', '-"quiet harbor" steady', "-follow-up halfword"]
# negations without any phrase operator: the exact query goes to the index, which needs no vector
EXACT_NEGATED = [f"{COMMON} -steady", f"{COMMON} -{RARE}", f"{COMMON} or {MID} -{LATE}"]
LAZY = [HYPHEN, PHRASE_COMMON, PHRASE_APART, PHRASE, HYPHEN_RARE, PHRASE_RARE, f"{PHRASE_COMMON} {COMMON}",
        f"{HYPHEN} or {RARE}"]


def fill_volume(su, world: World) -> None:
    """Leads H0000001 .. H0008000: advisor Solo owns 20 (no manager); A1 and A2 own 1,000 each
    (manager A, about 2,000); B1 owns about 2,000 and Bulk the rest (manager B, about 6,000). An
    insight row on three of every four leads, inserted in shuffled order, of invented words
    w0 .. w2999: a summary and six pain quotes, about 190 words, so the stored vectors are a few
    kilobytes and kept out of line; halfword in about half of the rows (followed by tailword in a
    fifth of those, the phrase; tailword is elsewhere in a seventh of all rows), midword in about a
    sixth, lateten in the rows of the last tenth of the ids only, quillfeather in four."""
    p = world.person_ids
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, lead_status, status_bucket, stage)
           select 'H' || lpad(g::text, 7, '0'),
                  case when g %% 400 = 1 then %(solo)s when g %% 8 = 5 then %(a1)s when g %% 8 = 6 then %(a2)s
                       when g %% 8 in (2, 3) then %(b1)s else %(bulk)s end,
                  case when g %% 400 = 1 then null when g %% 8 in (5, 6) then %(mgr_a)s else %(mgr_b)s end,
                  'Synthetic status', 'fu', 'followup'
           from generate_series(1, %(n)s) as g""",
        {"solo": p["pa_solo"], "a1": p["pa_a1"], "a2": p["pa_a2"], "b1": p["pa_b1"], "bulk": p["pa_bulk"],
         "mgr_a": p["mgr_a"], "mgr_b": p["mgr_b"], "n": VOLUME_LEADS})
    su.execute(
        """insert into private.lead_insight (lead_id, card)
           select 'H' || lpad(g::text, 7, '0'),
                  jsonb_build_object(
                    'summary', (select string_agg('w' || ((g * 7919 + k * 104729) %% 3000), ' ')
                                from generate_series(1, 40) as k)
                               || case when md5(g::text) < '8'
                                       then ' ' || %s || case when g %% 5 = 0 then ' tailword' else '' end
                                       else '' end
                               || case when g %% 7 = 0 then ' tailword w1' else '' end
                               || case when md5('f' || g) < '66' then ' a follow-up call' else '' end
                               || case when md5('p' || g) < '66' then ' at a steady pace' else '' end
                               || case when md5('a' || g) < '8' then ' alpha w2' else '' end
                               || case when md5('b' || g) < '8' then ' w3 beta' else '' end
                               || case when g %% 97 = 0 then ' alpha beta' else '' end
                               || case when g %% 1999 = 11 then ' a co-founder' else '' end
                               || case when g %% 1999 = 13 then ' a quiet harbor' else '' end
                               || case when md5('m' || g) < '28' then ' ' || %s else '' end
                               || case when g > %s * 9 / 10 then ' ' || %s else '' end
                               || case when g %% 1999 = 7 then ' ' || %s else '' end,
                    'pains', (select jsonb_agg(jsonb_build_object('quote',
                                (select string_agg('w' || ((g * 31 + q * 977 + k * 7907) %% 3000), ' ')
                                 from generate_series(1, 25) as k)))
                              from generate_series(1, 6) as q))
           from generate_series(1, %s) as g where g %% 4 <> 0
           order by md5('s' || g)""",
        [COMMON, MID, VOLUME_LEADS, LATE, RARE, VOLUME_LEADS])


@pytest.fixture(scope="module")
def volume(server):
    name = f"hub_test_{os.getpid()}_search_cw_volume"
    yield prepare(server, name, fill_volume)
    pgtest.drop_database(server, name)


# PL/pgSQL passes each variable (and each field of a record variable) as a parameter.
PARAMS = ["v_prefix", "v_like", "v_tsq", "v_cursor", "v_ck", "v_cid", "v", "v_text", "v_wide", "v.person_id",
          "v_after", "v_loose", "v_recheck"]
PARAM_TYPES = ("text, text, tsquery, jsonb, numeric, text, private.access_ctx, boolean, boolean, bigint, text, "
               "tsquery, boolean")
ROLE_OF = {"leader": "leadership", "pa_solo": "pa", "mgr_a": "manager", "pa_b1": "pa", "mgr_b": "manager"}
MODES = ["force_custom_plan", "force_generic_plan"]


def hit_query(text: str) -> str:
    """The hit query of a search_leads body (from "select m.*" to ") as h") without its comments,
    with its variables as parameters $1 .. $13 (the previous text has no v_after, v_loose, v_recheck)."""
    start = text.index("select m.*")
    query = re.sub(r"--[^\n]*", "", text[start:text.index("\n    ) as h", start)])
    names = sorted(PARAMS, key=len, reverse=True)  # v.person_id before v
    pattern = re.compile(r"(?<![\w.$])(" + "|".join(re.escape(n) for n in names) + r")(?![\w])")
    query = pattern.sub(lambda m: f"${PARAMS.index(m.group(1)) + 1}", query)
    assert not re.search(r"(?<![\w.$])v_\w+", query), query
    return query


def explain(conn, world: World, text: str, key: str, q: str, mode: str, cursor: dict | None = None):
    """The executed plan of a body's hit query (EXPLAIN ANALYZE) for a user and cursor, custom or
    generic: (the nodes that ran, the shared buffers it touched, the lookup's included)."""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    role = ROLE_OF[key]
    person = world.person_ids.get(key)
    ck = None if cursor is None else cursor["k"]
    cid = None if cursor is None else cursor["id"]
    after = cid if ck == 2 else ""
    tsq = sql.SQL("websearch_to_tsquery('simple', {})").format(sql.Literal(q))
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("set local plan_cache_mode = {}").format(sql.Literal(mode)))
            conn.execute(f"prepare hits ({PARAM_TYPES}) as " + hit_query(text))
            plan = conn.execute(sql.SQL(
                "explain (analyze, buffers, format json) execute hits({p}, {l}, {t}, {c}::jsonb, {ck}::numeric, {cid}, "
                "row(null, null, {person}, {role}, null)::private.access_ctx, "
                "numnode({t}) > 0 and querytree({t}) <> 'T', {wide}, {person}, {after}, "
                "coalesce(private.search_loose_query({t}), {t}), private.search_loose_query({t}) is not null)").format(
                    p=sql.Literal(esc + "%"), l=sql.Literal("%" + esc + "%"), t=tsq,
                    c=sql.Literal(None if cursor is None else json.dumps(cursor)), ck=sql.Literal(ck),
                    cid=sql.Literal(cid), person=sql.Literal(person), role=sql.Literal(role),
                    wide=sql.Literal(role == "leadership"), after=sql.Literal(after))).fetchone()[0]
    finally:
        conn.execute("deallocate all")
    top = plan[0]["Plan"]
    LAST_PLAN[0] = top
    ran = [n for n in plan_nodes(top) if n.get("Actual Loops", 0) > 0]
    return ran, top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)


LAST_PLAN: list[dict] = [{}]  # the whole plan of the last explain(), for the tests that check its shape


def exact_tests(plan: dict, path: tuple = ()) -> list[tuple[dict, tuple]]:
    """(the node that applies the exact test of a loosened query, the nodes above it) for every such
    node that tested a row: the filter that calls a SubPlan."""
    out = []
    tested = plan.get("Actual Rows", 0) + plan.get("Rows Removed by Filter", 0)
    if "SubPlan" in plan.get("Filter", "") and tested > 0:
        out.append((plan, path))
    for child in plan.get("Plans", []):
        out.extend(exact_tests(child, (*path, plan)))
    return out


def explain_lookup(conn, q: str, after: str) -> list[dict]:
    """The executed plan of the helper's own query, read from the catalog, under its own settings."""
    src, config = conn.execute("select prosrc, proconfig from pg_proc where oid = %s::regprocedure",
                               [LOOKUP]).fetchone()
    query = src.replace("p_tsq", sql.SQL("websearch_to_tsquery('simple', {})").format(sql.Literal(q)).as_string(conn))
    query = query.replace("p_after", sql.Literal(after).as_string(conn))
    with conn.transaction(force_rollback=True):
        for item in config:
            name, value = item.split("=", 1)
            conn.execute("select set_config(%s, %s, true)", [name, value])
        plan = conn.execute("explain (analyze, buffers, format json) " + query).fetchone()[0]
    return [n for n in plan_nodes(plan[0]["Plan"]) if n.get("Actual Loops", 0) > 0]


def describe(nodes: list[dict]) -> str:
    return " | ".join(n["Node Type"] + (f" on {n['Relation Name']}" if "Relation Name" in n else "")
                      + (f" using {n['Index Name']}" if "Index Name" in n else "") for n in nodes)


def row_by_row_vector_tests(nodes: list[dict]) -> list[dict]:
    """Nodes that test search_tsv on each row they pass (a filter, or a join condition)."""
    keys = ("Filter", "Join Filter", "Hash Cond", "Merge Cond")
    return [n for n in nodes if any("search_tsv" in n.get(k, "") for k in keys)]


def texts():
    return body(function_text(MIGRATIONS / PREV)), body(function_text(MIGRATIONS / NEW))


def vectors_read(conn) -> int:
    """TOAST blocks of the insight table touched so far (heap and index, hits and reads). The
    session's pending statistics are flushed first (pg_stat_force_next_flush takes effect when the
    statement ends) and the snapshot is cleared, so the figure includes every earlier statement."""
    conn.execute("select pg_stat_force_next_flush()")
    conn.execute("select pg_stat_clear_snapshot()")
    return conn.execute(
        """select coalesce(toast_blks_hit, 0) + coalesce(toast_blks_read, 0) + coalesce(tidx_blks_hit, 0)
                  + coalesce(tidx_blks_read, 0)
           from pg_statio_all_tables where relid = 'private.lead_insight'::regclass""").fetchone()[0]


def call(conn, world: World, key: str, schema: str, q: str, cursor: str | None = None) -> tuple[dict, int]:
    """One call of a search function as a user, on this connection: (the page, TOAST blocks read)."""
    before = vectors_read(conn)
    with conn.transaction():
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
        conn.execute("set local role authenticated")
        out = run(conn, schema, q, cursor)
    assert out[0] == "ok", out
    return json.loads(out[1]), vectors_read(conn) - before


def test_volume_is_what_the_plans_need(volume):
    url, _world, _before, _after = volume
    with psycopg.connect(url) as conn:
        insights, common, mid, late, late_min, rare, tsv = conn.execute(
            """select count(*), count(*) filter (where search_tsv @@ %s::tsquery),
                      count(*) filter (where search_tsv @@ %s::tsquery),
                      count(*) filter (where search_tsv @@ %s::tsquery),
                      min(lead_id) filter (where search_tsv @@ %s::tsquery),
                      count(*) filter (where search_tsv @@ %s::tsquery), avg(pg_column_size(search_tsv))::int
               from private.lead_insight""", [COMMON, MID, LATE, LATE, RARE]).fetchone()
        correlation = conn.execute("select correlation from pg_stats where schemaname = 'private' "
                                   "and tablename = 'lead_insight' and attname = 'lead_id'").fetchone()[0]
    assert insights >= 6000 and 0.4 < common / insights < 0.6 and 0.1 < mid / insights < 0.25, (insights, common, mid)
    assert 0.05 < late / insights < 0.15 and late_min > "H0007200", (late, late_min)
    assert 1 <= rare <= 10 and tsv > 2000 and abs(correlation) < 0.2, (rare, tsv, correlation)


@pytest.mark.parametrize("q", [COMMON, MID, LATE, RARE, TWO, PHRASE])
@pytest.mark.parametrize("after", ["", "H0004000"])
def test_the_lookup_uses_only_the_gin_index(volume, q, after):
    """Whatever the word's frequency: one bitmap scan of the GIN index, no vector tested row by row
    (a phrase only rechecks the rows that hold all its words), and the right ids in order."""
    url, _world, _before, _after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        nodes = explain_lookup(conn, q, after)
        got = [r[0] for r in conn.execute(
            "select * from private.lead_text_hits(websearch_to_tsquery('simple', %s), %s)", [q, after])]
        want = [r[0] for r in conn.execute(
            "select lead_id from private.lead_insight where search_tsv @@ websearch_to_tsquery('simple', %s) "
            "and lead_id > %s order by lead_id", [q, after])]
    assert got == want and (len(got) > 0 or q == RARE)
    scans = [n for n in nodes if n.get("Relation Name") == "lead_insight" or "Index Name" in n]
    assert [n["Node Type"] for n in scans] == ["Bitmap Heap Scan", "Bitmap Index Scan"], describe(nodes)
    assert scans[1]["Index Name"] == "lead_insight_search_tsv_idx", describe(nodes)
    assert row_by_row_vector_tests(nodes) == [], describe(nodes)
    if q != PHRASE:
        assert scans[0].get("Rows Removed by Index Recheck", 0) == 0 and scans[0].get("Lossy Heap Blocks", 0) == 0


LOOKUP_QUERIES = [COMMON, MID, LATE, RARE, TWO, PHRASE]


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("key", ["leader", "pa_solo", "mgr_a", "mgr_b"])
def test_the_hit_query_tests_no_vector(volume, key, mode):
    """For every caller and query the hit query finds its candidates only through the lookup (a
    function scan); the insight table is otherwise read only by the exact test of a loosened query,
    one primary-key probe per tested candidate, and for plain words not at all; the narrow scopes
    read about their own leads, never the lead table."""
    url, world, _before, _after = volume
    _prev, new = texts()
    scope = {"pa_solo": 20, "mgr_a": 2000, "mgr_b": 6000}.get(key)
    with psycopg.connect(url, autocommit=True) as conn:
        for q in LOOKUP_QUERIES + [HYPHEN, PHRASE_COMMON, NEGATED[0]]:
            nodes, _b = explain(conn, world, new, key, q, mode)
            assert row_by_row_vector_tests(nodes) == [], (q, describe(nodes))
            insight = [n for n in nodes if n.get("Relation Name") == "lead_insight"]
            if q in PLAIN:
                assert insight == [], (q, describe(nodes))
            assert all(n["Node Type"] == "Index Scan" and n["Index Name"] == "lead_insight_pkey"
                       and n["Parent Relationship"] == "SubPlan" for n in insight), (q, describe(nodes))
            assert any(n["Node Type"] == "Function Scan" for n in nodes), (q, describe(nodes))
            if key in ("pa_solo", "mgr_a"):
                read = sum((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)
                            + n.get("Rows Removed by Index Recheck", 0)) * n.get("Actual Loops", 1)
                           for n in nodes if n.get("Relation Name") == "lead")
                # two narrow branches, each over the caller's leads; the table has 8,000
                assert read <= 2 * scope + 100, (q, read, describe(nodes))


def test_plain_words_read_no_stored_vector(volume):
    """The real functions, one connection: a plain-word search reads no TOAST block of the insight
    table, page 1 and the next page, for every caller; a phrase reads only its candidate rows; the
    previous function read thousands for a common word (so the counter does count)."""
    url, world, _before, _after = volume
    figures = []
    with psycopg.connect(url, autocommit=True) as conn:
        _page, prev_common = call(conn, world, "leader", "hub_prev", COMMON)
        assert prev_common > 1000, prev_common
        for key in ("leader", "pa_solo", "mgr_a", "mgr_b"):
            for q in PLAIN + [PHRASE]:
                page, first = call(conn, world, key, "api", q)
                later = 0
                if page["next_cursor"]:
                    _p, later = call(conn, world, key, "api", q, page["next_cursor"])
                _p, prev = call(conn, world, key, "hub_prev", q)
                figures.append(f"{key:8} {q!r:22} TOAST blocks prev {prev:6}  new {first:4} / next page {later:4}")
                if q == PHRASE:
                    bound = prev_phrase_bound(conn, q)
                    assert first <= bound and later <= bound, (key, q, first, later)
                else:
                    assert first == 0 and later == 0, (key, q, first, later)
    print("\n" + "\n".join(figures))


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("key", ["leader", "mgr_a"])
def test_the_exact_test_streams_in_candidate_order(volume, key, mode):
    """A loosened phrase: the exact test sits directly under the branch's cut (a Limit), on the
    candidates already in order, so it stops with the 51st hit instead of testing every candidate
    before a sort."""
    url, world, _before, _after = volume
    _prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        for q in (HYPHEN, PHRASE_COMMON):
            explain(conn, world, new, key, q, mode)
            tests = exact_tests(LAST_PLAN[0])
            assert len(tests) == 1, (q, len(tests))
            node, path = tests[0]
            between = []
            for above in reversed(path):
                if above["Node Type"] == "Limit":
                    break
                between.append(above["Node Type"])
            assert "Sort" not in between and path, (q, between)
            tested = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            # the branch's 51 rows, plus the few candidates the exact test or the scope rejected
            assert tested <= 80, (q, node["Node Type"], tested)


def phrase_figures(conn, world, key: str, q: str) -> tuple[int, int, int, int]:
    """TOAST blocks read by the previous and the new function, page 1 and page 2."""
    page, new1 = call(conn, world, key, "api", q)
    _p, old1 = call(conn, world, key, "hub_prev", q)
    new2 = old2 = 0
    if page["next_cursor"]:
        _p, new2 = call(conn, world, key, "api", q, page["next_cursor"])
        _p, old2 = call(conn, world, key, "hub_prev", q, page["next_cursor"])
    return old1, old2, new1, new2


@pytest.mark.parametrize("mode", ["auto", "force_generic_plan"])
def test_phrases_read_only_the_vectors_a_page_needs(volume, mode):
    """Hyphenated words, phrases and negations through the real functions. A caller who sees every
    lead: a common hyphenated word, a common phrase, a phrase with another word or with or, and a
    negation read about what 51 vectors need, a small fraction of the previous function's reads,
    page 1 and page 2; a phrase whose words are common but seldom adjacent tests its candidates in
    order until 51 hits, still no more than before. Advisors and managers: only their own
    candidates, never more than before beyond a small margin."""
    url, world, _before, _after = volume
    figures = []
    per_page = 8 * 51 + 50  # a few TOAST blocks (chunks and TOAST index) per tested vector
    with psycopg.connect(url, autocommit=True) as conn:
        if mode != "auto":
            conn.execute(sql.SQL("set plan_cache_mode = {}").format(sql.Literal(mode)))
        for key in ("leader", "mgr_a", "mgr_b", "pa_solo"):
            for q in LAZY + NEGATED:
                old1, old2, new1, new2 = phrase_figures(conn, world, key, q)
                figures.append(f"{key:8} {q!r:28} TOAST blocks prev {old1:6} / {old2:6}  new {new1:5} / {new2:5}")
                if key == "leader" and q not in (PHRASE_APART, HYPHEN_RARE, PHRASE_RARE):
                    assert new1 <= per_page and new2 <= per_page, (key, q, new1, new2)
                    assert new1 * 10 <= old1 and new2 * 10 <= max(old2, old1), (key, q, old1, new1, old2, new2)
                else:
                    assert new1 <= old1 + 50 and new2 <= max(old2, old1) + 50, (key, q, old1, new1, old2, new2)
    print("\n" + "\n".join(figures))


@pytest.mark.parametrize("mode", ["auto", "force_generic_plan"])
def test_negations_without_a_phrase_read_no_vector(volume, mode):
    """A common word without another common word, without a rare word, and an or with a negation:
    no phrase anywhere, so the lookup gets the exact query (no loose form, the exact test never
    runs) and no stored vector is read, page 1 and page 2, wide and narrow; results equal the
    previous function's on every page."""
    url, world, _before, _after = volume
    _prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        if mode != "auto":
            conn.execute(sql.SQL("set plan_cache_mode = {}").format(sql.Literal(mode)))
        for q in EXACT_NEGATED:
            loose = conn.execute("select private.search_loose_query(websearch_to_tsquery('simple', %s))",
                                 [q]).fetchone()[0]
            assert loose is None, (q, loose)
            for key in ("leader", "mgr_a", "mgr_b", "pa_solo"):
                old1, old2, new1, new2 = phrase_figures(conn, world, key, q)
                assert new1 == 0 and new2 == 0, (key, q, old1, new1, old2, new2)
                if mode == "auto":
                    for plan_mode in MODES:
                        explain(conn, world, new, key, q, plan_mode)
                        probes = [n for n in plan_nodes(LAST_PLAN[0])
                                  if n.get("Relation Name") == "lead_insight" and n.get("Actual Loops", 0) > 0]
                        assert probes == [], (key, q, plan_mode)  # the exact test never ran
            if mode == "auto":
                for key in ("leader", "mgr_a"):
                    assert "error" not in walk(conn, world, key, q)[0]


def prev_phrase_bound(conn, q: str) -> int:
    """A bound on the TOAST blocks a recheck of the phrase may read: a few per row that holds every
    word of the phrase (its chunks and the TOAST index), far below one per stored vector."""
    candidates = conn.execute(
        "select count(*) from private.lead_insight where search_tsv @@ plainto_tsquery('simple', %s)",
        [q.strip('"')]).fetchone()[0]
    return 8 * candidates + 50


def test_from_the_first_call_and_whatever_the_session_did(volume):
    """The plan cache cannot bring the vectors back: a leader's common-word search reads none on
    the first call of a connection, after seven calls, after five rare-word searches of a manager on
    the same connection (which made the previous round's plan go generic), and with generic plans
    forced for the whole session."""
    url, world, _before, _after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        _p, first = call(conn, world, "leader", "api", COMMON)
        assert first == 0
        for _ in range(7):
            assert call(conn, world, "leader", "api", COMMON)[1] == 0
        for _ in range(5):
            assert call(conn, world, "mgr_b", "api", RARE)[1] == 0
        for q in (COMMON, MID, LATE):
            assert call(conn, world, "leader", "api", q)[1] == 0, q
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("set plan_cache_mode = force_generic_plan")
        for key in ("mgr_b", "pa_solo", "leader", "leader", "mgr_a"):
            for q in (RARE, COMMON, MID):
                assert call(conn, world, key, "api", q)[1] == 0, (key, q)


def later_cursor(conn, world: World, key: str, q: str, pages: int) -> dict:
    """The cursor the new function hands out after the given number of pages."""
    cursor = None
    for _ in range(pages):
        page, _t = call(conn, world, key, "api", q, cursor)
        cursor = page["next_cursor"]
    return decode(cursor)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("key", ["leader", "pa_solo", "mgr_a", "pa_b1", "mgr_b"])
def test_buffers_against_the_previous_function(volume, key, mode):
    """Shared buffers of the hit query (the lookup included), previous and new. Wide: a common word
    costs a small fraction, the other queries what they cost before. Advisor B1 and the managers:
    never more than before. The 20-lead advisor: a rare word costs no more than before; a frequent
    word now costs at most the lookup over the insight table's main rows (in memory normally), where
    before it decompressed its own leads' vectors; a phrase adds the recheck of its candidate rows."""
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        main_pages, gin_pages = conn.execute(
            "select pg_relation_size('private.lead_insight') / 8192, "
            "pg_relation_size('private.lead_insight_search_tsv_idx') / 8192").fetchone()
        for q in LOOKUP_QUERIES:
            _n, new_b = explain(conn, world, new, key, q, mode)
            _o, old_b = explain(conn, world, prev, key, q, mode)
            print(f"\n[{mode}] {key} {q!r}: prev {old_b} buf, new {new_b} buf")
            if key == "leader":
                if q == COMMON:
                    assert new_b * 5 <= old_b if mode == "force_custom_plan" else new_b <= old_b, (q, new_b, old_b)
                else:
                    assert new_b <= 1.1 * old_b + 60, (q, new_b, old_b)
            elif key == "pa_solo":
                if q == RARE:
                    assert new_b <= old_b, (q, new_b, old_b)
                else:
                    # a phrase also rechecks the vectors of the rows holding all its words
                    recheck = prev_phrase_bound(conn, q) if q == PHRASE else 0
                    assert new_b <= main_pages + gin_pages + recheck + 300, (q, new_b, main_pages, gin_pages)
            else:
                assert new_b <= old_b, (q, new_b, old_b)


@pytest.mark.parametrize("key", ["leader", "mgr_a"])
@pytest.mark.parametrize("q", [COMMON, MID])
def test_a_later_page_costs_no_more_than_the_first(volume, key, q):
    """Page 2 and a page well into the results: the lookup starts at the cursor."""
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        _n, first_b = explain(conn, world, new, key, q, "force_custom_plan")
        for pages in (1, 10 if q == COMMON else 3):
            cursor = later_cursor(conn, world, key, q, pages)
            assert cursor["k"] == 2
            _n, new_b = explain(conn, world, new, key, q, "force_custom_plan", cursor)
            _o, old_b = explain(conn, world, prev, key, q, "force_custom_plan", cursor)
            print(f"\n{key} {q!r} page {pages + 1} after {cursor['id']}: prev {old_b} buf, new {new_b} buf "
                  f"(page 1 {first_b})")
            assert new_b <= first_b + 50 and new_b <= 1.1 * old_b + 60, (new_b, first_b, old_b)


@pytest.mark.parametrize("key", ["leader", "mgr_a", "pa_solo"])
def test_previous_and_new_agree_on_volume(volume, key):
    """Every page of the common, middle, clustered and rare words, two words, phrases, hyphenated
    words and negations, to the end."""
    url, world, _before, _after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        for q in LOOKUP_QUERIES + LAZY + NEGATED:
            pages = walk(conn, world, key, q)
            assert "error" not in pages[0]
            if q == COMMON and key != "pa_solo":
                assert len(pages) > 15
