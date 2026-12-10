"""20261215002250_search_speed changes how api.search_leads finds its hits; what it returns
changes only for a text query without a positive term (a deliberate change, below).

Proof:
  * The old text of api.search_leads (20261202000400) is loaded as hub_old.search_leads, owned by
    hub_api like the original, in the test databases only; hub_ref.search_leads is the same old
    text with the one deliberate change: the text condition also needs querytree(tsq) <> 'T'.
    Each case calls old, reference and new in one transaction as the same user. New and reference
    must agree exactly (JSON text, or error code, message and detail) and so must the access-log
    rows they write; new and old must agree too, except for queries whose parsed text has no
    positive term (only negations, or a or -b), where the new function returns lead-id matches
    only. Every case walks all its pages, handing each page's cursor to all three functions.
  * Cases: a full lead id, a prefix, a middle fragment, a word, a phrase, websearch operators, a
    query matching both an id and text (the lead appears once, with the id rank), characters that
    need escaping (% _ \\), negations, no match, 2-character queries, invalid queries and cursors,
    as advisors (own leads), managers (their team), leadership and admin (all), and users without
    a role.
  * On generated volume (20,000 leads, 5,000 insight rows), the executed plan of the new hit query
    (EXPLAIN ANALYZE, custom and generic plans) for leadership uses lead_lead_id_trgm_idx and
    lead_insight_search_tsv_idx for selective queries; for an advisor with 20 leads and a manager
    with 400 it starts from the owner / manager indexes and never scans the lead table or the
    insight rows; and old and new are timed side by side for each role and query.
  * The migration changes nothing else in the catalog entry (arguments, result, owner, security
    definer, search_path, volatility, grants), and its down file puts back exactly the old text.
"""

from __future__ import annotations

import base64
import json
import os
import re
import statistics
import time

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

import pgtest
from helpers import ROOT, World, build_world

NEW = "20261215002250_search_speed.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
OLD_PATH = MIGRATIONS / "20261202000400_api_functions.sql"
OLD_HEAD = "create function api.search_leads("
NEW_HEAD = "create or replace function api.search_leads("
OLD_TEXT_CONDITION = "(numnode(v_tsq) > 0 and lt.search_tsv @@ v_tsq)"
REF_TEXT_CONDITION = "(numnode(v_tsq) > 0 and querytree(v_tsq) <> 'T' and lt.search_tsv @@ v_tsq)"


def function_text(path, head: str) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(head)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def body(text: str) -> str:
    return text[text.index("as $$\n") + len("as $$\n"):text.rindex("\n$$;")]


def catalog(url: str) -> tuple:
    with psycopg.connect(url) as conn:
        return conn.execute(
            """select p.prosrc, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid),
                      p.prosecdef, p.proconfig, pg_get_userbyid(p.proowner), p.provolatile, p.proacl::text,
                      l.lanname, p.proretset
               from pg_proc p
               join pg_namespace n on n.oid = p.pronamespace
               join pg_language l on l.oid = p.prolang
               where n.nspname = 'api' and p.proname = 'search_leads'""").fetchone()


def load_old(url: str) -> None:
    """The previous text as hub_old.search_leads and the reference as hub_ref.search_leads, owned by
    hub_api, executable by authenticated only."""
    old = function_text(OLD_PATH, OLD_HEAD)
    assert old.count(OLD_TEXT_CONDITION) == 1
    texts = {"hub_old": old, "hub_ref": old.replace(OLD_TEXT_CONDITION, REF_TEXT_CONDITION)}
    with psycopg.connect(url) as conn:
        for schema, text in texts.items():
            conn.execute(sql.SQL("create schema {} authorization hub_api").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("grant usage on schema {} to authenticated").format(sql.Identifier(schema)))
            conn.execute("set role hub_api")
            conn.execute(text.replace("function api.search_leads(", f"function {schema}.search_leads(", 1))
            conn.execute(sql.SQL("revoke all on function {}.search_leads from public").format(sql.Identifier(schema)))
            conn.execute(sql.SQL("grant all on function {}.search_leads to authenticated").format(
                sql.Identifier(schema)))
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
            su.execute("vacuum analyze")
        before = catalog(url)
        # this migration only: 20261217002400_search_common_words replaces the function again (its
        # tests are in test_search_common_words.py)
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        after = catalog(url)
        load_old(url)
    except BaseException:
        pgtest.drop_database(server, name)
        raise
    return url, world, before, after


# ---------------------------------------------------------------------------
# Invented rows for the search cases (added to the fixture world of helpers.py)
# ---------------------------------------------------------------------------

def add_lead(su, lead_id: str, owner: int | None, manager: int | None, removed: bool = False) -> None:
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, lead_status, status_bucket, stage,
                                     removed_at)
           values (%s, %s, %s, 'Synthetic status fu', 'fu', 'followup', case when %s then now() end)""",
        [lead_id, owner, manager, removed])


def add_insight(su, lead_id: str, card: dict) -> None:
    su.execute("insert into private.lead_insight (lead_id, card) values (%s, %s)", [lead_id, Jsonb(card)])


def add_item(su, lead_id: str, n: int, quote: str, minute: int | None) -> None:
    """A pain item; minute None leaves its call time empty."""
    su.execute(
        """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote, method)
           values (%s, %s, %s, timestamptz '2026-11-20 10:00+05:30' + make_interval(mins => %s::integer), 'pain',
                   'PAIN_C01', %s, 'fixture')""",
        [f"{lead_id}-s{n}", lead_id, f"C-{lead_id}-s", minute, quote])


def fill_edges(su, world: World) -> None:
    p = world.person_ids
    a1, mgr_a, bulk, mgr_b = p["pa_a1"], p["mgr_a"], p["pa_bulk"], p["mgr_b"]
    # an id and text match on the same lead, a contains-only id match, text-only matches
    add_lead(su, "ZEBRA-001", a1, mgr_a)
    add_insight(su, "ZEBRA-001", {"summary": "Synthetic zebra crossing story for the lead", "pains": []})
    add_item(su, "ZEBRA-001", 1, "the zebra walked across slowly today with friends and family", 5)
    add_item(su, "ZEBRA-001", 2, "an earlier zebra remark", 1)
    add_lead(su, "OKZEBRA-002", a1, mgr_a)
    add_lead(su, "ZEBRA-RM", a1, mgr_a, removed=True)  # removed: out of every scope
    add_insight(su, "ZEBRA-RM", {"summary": "zebra on a removed lead"})
    add_lead(su, "ZEBRA-UN", None, None)  # no owner: leadership and admin only
    add_insight(su, "ZEBRA-UN", {"summary": "zebra without an owner"})
    add_lead(su, "TXT-NOSUM", a1, mgr_a)  # text match without a summary: no snippet
    add_insight(su, "TXT-NOSUM", {"pains": [{"quote": "zebra stripes only in a pain"}]})
    add_lead(su, "TXT-NULLTIME", a1, mgr_a)  # a quote without a call time, and one with
    add_insight(su, "TXT-NULLTIME", {"summary": "nothing relevant here", "pains": [{"quote": "zebra"}]})
    add_item(su, "TXT-NULLTIME", 1, "zebra quote without a time", None)
    add_item(su, "TXT-NULLTIME", 2, "zebra quote with a time and more words around it", 3)
    # characters that need escaping in a pattern: _ and %; - is an ordinary character
    add_lead(su, "UND_ER-001", a1, mgr_a)
    add_lead(su, "UNDXER-002", a1, mgr_a)
    add_lead(su, "PCT-50-001", a1, mgr_a)
    # ids and text over more than one page, ranks 0, 1 and 2 mixed (advisor Bulk, manager B)
    for n in range(1, 31):
        add_lead(su, f"MIXQ-{n:03d}", bulk, mgr_b)
    for n in range(1, 11):
        add_lead(su, f"AMIXQ-{n:03d}", bulk, mgr_b)
    for n in range(1, 81):
        words = "mixq pagerword" if n <= 40 else "pagerword"
        add_insight(su, f"T-BULK-{n:03d}", {"summary": f"Synthetic bulk summary {words} number {n}",
                                             "pains": [{"quote": "zebra" if n % 10 == 0 else "plain"}]})
    add_insight(su, "MIXQ-007", {"summary": "mixq also in the text of an id match"})


# ---------------------------------------------------------------------------
# Old, reference and new, side by side
# ---------------------------------------------------------------------------

def claims(world: World, key: str) -> str:
    user = world.users[key]
    return json.dumps({"sub": str(user.user_id), "role": "authenticated", "aud": "authenticated",
                       "email": user.email})


def run(conn: psycopg.Connection, schema: str, q, cursor) -> tuple:
    query = sql.SQL("select {}.search_leads(p_q => %s, p_cursor => %s)::text").format(sql.Identifier(schema))
    try:
        with conn.transaction():
            return ("ok", conn.execute(query, [q, cursor]).fetchone()[0])
    except psycopg.Error as exc:
        return ("error", exc.sqlstate, exc.diag.message_primary, exc.diag.message_detail)


def three(conn: psycopg.Connection, world: World, key: str, q, cursor=None) -> dict[str, tuple]:
    """Old, reference and new in one transaction (same rows), each with the access-log rows it
    wrote (none after an error, as before); rolled back afterwards."""
    out = {}
    with conn.transaction(force_rollback=True):
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
        for schema in ("hub_old", "hub_ref", "api"):
            seen = conn.execute("select coalesce(max(id), 0) from private.access_log").fetchone()[0]
            conn.execute("set local role authenticated")
            result = run(conn, schema, q, cursor)
            conn.execute("reset role")
            logged = [r[0] for r in conn.execute(
                "select to_jsonb(a) - 'id' from private.access_log a where a.id > %s order by a.id", [seen])]
            out[schema] = (result, logged)
    return out


def text_has_no_positive_term(conn, q) -> bool:
    if q is None:
        return False
    return conn.execute("select numnode(t) > 0 and querytree(t) = 'T' "
                        "from websearch_to_tsquery('simple', btrim(%s)) as t", [q]).fetchone()[0]


def walk(conn, world: World, key: str, q, stats: dict | None = None) -> list[dict]:
    """Every page of a search, compared page by page; returns the new pages, or one {"error": ...}
    entry."""
    negation_only = text_has_no_positive_term(conn, q)
    pages = []
    cursor = None
    for _ in range(50):
        got = three(conn, world, key, q, cursor)
        old, ref, new = got["hub_old"], got["hub_ref"], got["api"]
        assert new == ref, (key, q, cursor, ref, new)
        assert len(new[1]) == (1 if new[0][0] == "ok" else 0), new
        if not negation_only:
            assert new == old, (key, q, cursor, old, new)
        elif stats is not None:
            stats["changed"] += new != old
        if new[0][0] != "ok":
            return [{"error": new[0][1:]}]
        page = json.loads(new[0][1])
        if negation_only:
            assert all(r["matched"] == "lead_id" for r in page["rows"]), page
        pages.append(page)
        cursor = page["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("pagination did not end")


def cursor_of(obj) -> str:
    return base64.b64encode(json.dumps(obj).encode()).decode()


ACTORS = ["pa_a1", "pa_a2", "pa_bulk", "pa_solo", "mgr_a", "mgr_b", "mgr_top", "leader", "admin",
          "nobody", "pa_disabled", "outsider"]
QUERIES = [
    # full ids, prefixes, middle fragments, case, spaces around
    "T-A1-001", "ZEBRA-001", "T-B", "MIXQ", "A1-00", "ULK-01", "zEbRa-0", "  T-S-00  ",
    # words, phrases, websearch operators
    "kiwiword", "commonword", "zebra", "pagerword", "synthetic summary", '"synthetic pain quote"',
    "kiwiword or zebra", "commonword -kiwiword", "Synthetic", "zebra -mixq -plain",
    # an id and text both
    "mixq", "zebra-001 zebra",
    # escaping
    "D_E", "UND_", "%ER", "50%", "a\\b", "\\\\", "%%", "__", "_%", "%_\\",
    # no positive term: lead-id matches only
    "-kiwiword", '-"synthetic pain"', "-zebra -kiwiword", "zebra or -kiwiword", "-001", "--zebra",
    # no match, two characters, the longest
    "nothingmatcheshere", "A1", "ze", "T-", "-0", "x" * 100,
    # invalid
    "", "x", " x ", None, "x" * 101,
]


@pytest.fixture(scope="module")
def edges(server):
    name = f"hub_test_{os.getpid()}_search_edges"
    yield prepare(server, name, fill_edges)
    pgtest.drop_database(server, name)


def test_old_and_new_are_identical(edges):
    url, world, _before, _after = edges
    stats = {"ok": 0, "error": 0, "multi_page": 0, "mixed_page": 0, "changed": 0}
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ACTORS:
            for q in QUERIES:
                pages = walk(conn, world, key, q, stats)
                if "error" in pages[0]:
                    stats["error"] += 1
                    continue
                stats["ok"] += 1
                stats["multi_page"] += len(pages) > 1
                stats["mixed_page"] += sum(len({r["matched"] for r in page["rows"]}) == 2 for page in pages)
    assert stats["ok"] > 300 and stats["error"] > 50 and stats["multi_page"] >= 4 and stats["mixed_page"] >= 4, stats
    assert stats["changed"] >= 10, stats  # the negation-only queries did return text matches before


def test_odd_cursors_are_identical(edges):
    url, world, _before, _after = edges
    cursors = [
        cursor_of({"kind": "search", "k": 0, "id": "MIXQ-010"}),
        cursor_of({"kind": "search", "k": 1, "id": "AMIXQ-005"}),
        cursor_of({"kind": "search", "k": 1.5, "id": "A"}),
        cursor_of({"kind": "search", "k": 2, "id": "T-BULK-020"}),
        cursor_of({"kind": "search", "k": -1, "id": "Z"}),
        cursor_of({"kind": "search", "k": 3, "id": "A"}),
        cursor_of({"kind": "search", "k": "0", "id": "A"}),
        cursor_of({"kind": "search", "k": 0, "id": "bad id!"}),
        cursor_of({"kind": "list:priority", "k": 0, "id": "A"}),
        "not base64 !", "e30=",
    ]
    seen = set()
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ("leader", "pa_bulk", "mgr_b", "nobody"):
            for q in ("mixq", "pagerword", "MIXQ"):
                for cursor in cursors:
                    got = three(conn, world, key, q, cursor)
                    assert got["hub_old"] == got["hub_ref"] == got["api"], (key, q, cursor, got)
                    seen.add(got["api"][0][0] if got["api"][0][0] == "ok" else got["api"][0][2])
    assert seen == {"ok", "invalid_cursor", "not_authorised"}


def new_rows(url: str, world: World, key: str, q: str) -> list[dict]:
    with psycopg.connect(url, autocommit=True) as conn:
        return [r for page in walk(conn, world, key, q) for r in page["rows"]]


def test_expected_results(edges):
    """A few results spelled out, so the comparisons above are not equal wrong answers."""
    url, world, _before, _after = edges
    rows = new_rows(url, world, "leader", "zebra")
    ids = [r["lead_id"] for r in rows]
    assert len(ids) == len(set(ids))
    assert ids[:3] == ["ZEBRA-001", "ZEBRA-UN", "OKZEBRA-002"] and "ZEBRA-RM" not in ids
    by_id = {r["lead_id"]: r for r in rows}
    assert by_id["ZEBRA-001"]["matched"] == "lead_id"
    assert by_id["ZEBRA-001"]["snippet"] == "earlier [[zebra]] remark"  # the earlier call's quote
    assert by_id["OKZEBRA-002"]["matched"] == "lead_id" and by_id["OKZEBRA-002"]["snippet"] is None
    assert by_id["TXT-NOSUM"]["matched"] == "text" and by_id["TXT-NOSUM"]["snippet"] is None
    assert by_id["TXT-NULLTIME"]["snippet"].startswith("[[zebra]] quote with a time")
    assert by_id["T-BULK-010"]["matched"] == "text"
    pager = {r["lead_id"]: r for r in new_rows(url, world, "leader", "pagerword")}
    assert len(pager) == 80 and "[[pagerword]]" in pager["T-BULK-010"]["snippet"]
    assert [r["lead_id"] for r in new_rows(url, world, "pa_a1", "zebra")][:1] == ["ZEBRA-001"]
    assert "ZEBRA-UN" not in [r["lead_id"] for r in new_rows(url, world, "mgr_a", "zebra")]
    assert new_rows(url, world, "pa_solo", "zebra") == []
    # an id match and a text match on the same lead: once, with the id rank
    for key in ("leader", "pa_bulk", "mgr_b"):
        mixq = new_rows(url, world, key, "mixq")
        assert len(mixq) == 80 and [r["lead_id"] for r in mixq].count("MIXQ-007") == 1
        assert next(r for r in mixq if r["lead_id"] == "MIXQ-007")["matched"] == "lead_id"
        assert [r["lead_id"] for r in mixq[30:40]] == [f"AMIXQ-{n:03d}" for n in range(1, 11)]
        assert [r["matched"] for r in mixq] == ["lead_id"] * 40 + ["text"] * 40
    # escaped pattern characters
    assert [r["lead_id"] for r in new_rows(url, world, "leader", "D_E")] == ["UND_ER-001"]
    assert new_rows(url, world, "leader", "%%") == [] and new_rows(url, world, "leader", "__") == []
    # no positive term: lead-id matches only; a positive term with a negation searches as before
    assert new_rows(url, world, "leader", "-kiwiword") == []
    assert new_rows(url, world, "pa_a1", "zebra or -kiwiword") == []
    assert [r["lead_id"] for r in new_rows(url, world, "leader", "-001")] == [
        r["lead_id"] for r in new_rows(url, world, "leader", "001") if r["lead_id"].upper().find("-001") >= 0]
    assert {r["lead_id"] for r in new_rows(url, world, "leader", "zebra -mixq -plain")} >= {"ZEBRA-UN", "TXT-NOSUM"}
    assert "T-BULK-010" not in {r["lead_id"] for r in new_rows(url, world, "leader", "zebra -mixq -plain")}


def test_catalog_entry_is_unchanged(edges):
    _url, _world, before, after = edges
    # everything but the text: arguments, result, definer, search_path, owner, volatility, grants,
    # language, set-returning
    assert before[1:] == after[1:]
    assert before[0] != after[0], "search_leads was not replaced"
    assert after[3] is True and after[4] == ['search_path=""'] and after[5] == "hub_api"


def test_the_down_file_puts_back_the_old_text(edges):
    url, _world, before, after = edges
    assert body(function_text(OLD_PATH, OLD_HEAD)) == before[0].strip("\n")
    down = DOWN.read_text(encoding="utf-8")
    assert function_text(OLD_PATH, OLD_HEAD).replace("create function", "create or replace function", 1) in down
    pgtest.apply_files(url, [DOWN])
    try:
        assert catalog(url) == before
    finally:
        pgtest.apply_files(url, [MIGRATIONS / NEW])
    assert catalog(url) == after


# The lines the new text adds outside the hit query: two variables and how they are set.
ADDED = [
    "  v_text   boolean;\n",
    "  v_wide   boolean;\n",
    "  -- the text is searched only for a query with a positive term (see the note at the top)\n",
    "  v_text := numnode(v_tsq) > 0 and querytree(v_tsq) <> 'T';\n",
    "  -- the roles private.in_scope lets see every lead: keep this list in step with in_scope\n",
    "  v_wide := coalesce(v.app_role in ('leadership', 'admin'), false);\n",
]


def test_only_the_hits_changed():
    """Outside the hit query (from "select m.*" to "limit 51") the new text is the old text plus
    the lines in ADDED."""
    def cut(text: str) -> str:
        start = text.index("select m.*")
        return text[:start] + text[text.index("limit 51", start):]

    old = body(function_text(OLD_PATH, OLD_HEAD))
    new = body(function_text(MIGRATIONS / NEW, NEW_HEAD))
    for line in ADDED:
        assert new.count(line) == 1, line
        new = new.replace(line, "")
    assert cut(old) == cut(new)
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    assert "execute" not in new.lower() and "format(" not in new.lower()
    assert not re.search(r"^\s*(create|drop)\s+index\b|^\s*(grant|revoke|alter)\b", text, re.I | re.M)


def test_the_wide_roles_are_the_scope_rules(edges):
    """v_wide in the function, WIDE_ROLES in this file and private.in_scope name the same roles: a
    role added to in_scope's list alone would be searched as a narrow scope (fewer leads)."""
    url, _world, _before, after = edges
    roles = "(" + ", ".join(f"'{r}'" for r in WIDE_ROLES) + ")"
    with psycopg.connect(url) as conn:
        scope_rule = conn.execute("select prosrc from pg_proc where oid = 'private.in_scope'::regproc").fetchone()[0]
    assert f"(v).app_role in {roles}" in scope_rule
    assert f"v_wide := coalesce(v.app_role in {roles}, false);" in after[0]


# ---------------------------------------------------------------------------
# Volume: plans and timing
# ---------------------------------------------------------------------------

VOLUME_LEADS = 20_000
VOLUME_INSIGHTS = 5_000
RARE = "quillfeather"


def fill_volume(su, world: World) -> None:
    """Leads V0000001 .. V0020000; an insight row on every fourth (1, 5, 9, ...). Scopes of four
    sizes: advisor Solo owns 20 leads (no manager); advisors A1 and A2 own 200 each, so manager A has
    about 400 (plus the fixture leads); advisor B1 owns about 4,900 and advisor Bulk the rest, both
    under manager B, who so has about 19,600."""
    p = world.person_ids
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, lead_status, status_bucket, stage)
           select 'V' || lpad(g::text, 7, '0'),
                  case when g %% 1000 = 1 then %(solo)s when g %% 100 = 5 then %(a1)s when g %% 100 = 9 then %(a2)s
                       when g %% 16 in (1, 2, 3, 4) then %(b1)s else %(bulk)s end,
                  case when g %% 1000 = 1 then null when g %% 100 in (5, 9) then %(mgr_a)s else %(mgr_b)s end,
                  'Synthetic status', 'fu', 'followup'
           from generate_series(1, %(n)s) as g""",
        {"solo": p["pa_solo"], "a1": p["pa_a1"], "a2": p["pa_a2"], "b1": p["pa_b1"], "bulk": p["pa_bulk"],
         "mgr_a": p["mgr_a"], "mgr_b": p["mgr_b"], "n": VOLUME_LEADS})
    # Cards of invented words w0 .. w2999 plus commonword in every card: a summary and six pain
    # quotes, about 190 words each, so the stored tsvectors are a few kilobytes as on a real card;
    # the rare word is in 5 cards.
    su.execute(
        """insert into private.lead_insight (lead_id, card)
           select 'V' || lpad((g * 4 - 3)::text, 7, '0'),
                  jsonb_build_object(
                    'summary', 'commonword ' || (select string_agg('w' || ((g * 7919 + k * 104729) %% 3000), ' ')
                                                 from generate_series(1, 40) as k)
                               || case when g %% 1000 = 7 then ' ' || %s else '' end,
                    'pains', (select jsonb_agg(jsonb_build_object('quote',
                                (select string_agg('w' || ((g * 31 + q * 977 + k * 7907) %% 3000), ' ')
                                 from generate_series(1, 25) as k)))
                              from generate_series(1, 6) as q))
           from generate_series(1, %s) as g""",
        [RARE, VOLUME_INSIGHTS])


@pytest.fixture(scope="module")
def volume(server):
    name = f"hub_test_{os.getpid()}_search_volume"
    yield prepare(server, name, fill_volume)
    pgtest.drop_database(server, name)


# PL/pgSQL passes each variable (and each field of a record variable) as a parameter.
PARAMS = ["v_prefix", "v_like", "v_tsq", "v_cursor", "v_ck", "v_cid", "v", "v_text", "v_wide", "v.person_id"]
PARAM_TYPES = "text, text, tsquery, jsonb, numeric, text, private.access_ctx, boolean, boolean, bigint"


def hit_query(text: str) -> str:
    """The hit query of a search_leads text (from "select m.*" to "limit 51") without its comments,
    with its variables as parameters $1 .. $10."""
    start = text.index("select m.*")
    end = text.index("limit 51", start) + len("limit 51")
    query = re.sub(r"--[^\n]*", "", text[start:end])
    names = sorted(PARAMS, key=len, reverse=True)  # v.person_id before v
    pattern = re.compile(r"(?<![\w.$])(" + "|".join(re.escape(n) for n in names) + r")(?![\w])")
    query = pattern.sub(lambda m: f"${PARAMS.index(m.group(1)) + 1}", query)
    assert not re.search(r"(?<![\w.$])v_\w+", query), query
    return query


def plan_nodes(plan: dict) -> list[dict]:
    out = [plan]
    for child in plan.get("Plans", []):
        out.extend(plan_nodes(child))
    return out


ROLE_OF = {"leader": "leadership", "admin": "admin", "pa_solo": "pa", "mgr_a": "manager", "pa_b1": "pa",
           "mgr_b": "manager"}
# The roles private.in_scope lets see every lead. The migration's v_wide repeats the same list and
# must stay in step with in_scope: test_the_wide_roles_are_the_scope_rules checks all three.
WIDE_ROLES = ("leadership", "admin")


def explain(conn, world: World, text: str, key: str, q: str, mode: str) -> tuple[list[dict], int]:
    """The executed plan of a text's hit query (EXPLAIN ANALYZE) for a user's first page, custom or
    generic, and the shared buffers it touched."""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    role = ROLE_OF[key]
    person = world.person_ids.get(key)
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("set local plan_cache_mode = {}").format(sql.Literal(mode)))
            conn.execute(f"prepare hits ({PARAM_TYPES}) as " + hit_query(text))
            plan = conn.execute(sql.SQL(
                "explain (analyze, buffers, format json) execute hits({p}, {l}, websearch_to_tsquery('simple', {q}), "
                "null, null, null, row(null, null, {person}, {role}, null)::private.access_ctx, "
                "numnode(websearch_to_tsquery('simple', {q})) > 0 and querytree(websearch_to_tsquery('simple', {q})) "
                "<> 'T', {wide}, {person})").format(
                    p=sql.Literal(esc + "%"), l=sql.Literal("%" + esc + "%"), q=sql.Literal(q),
                    person=sql.Literal(person), role=sql.Literal(role),
                    wide=sql.Literal(role in WIDE_ROLES))).fetchone()[0]
    finally:
        conn.execute("deallocate all")
    top = plan[0]["Plan"]
    return plan_nodes(top), top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)


def executed(nodes: list[dict]) -> list[dict]:
    return [n for n in nodes if n.get("Actual Loops", 0) > 0]


def describe(nodes: list[dict]) -> str:
    return " | ".join(n["Node Type"] + (f" on {n['Relation Name']}" if "Relation Name" in n else "")
                      + (f" using {n['Index Name']}" if "Index Name" in n else "") for n in nodes)


MODES = ["force_custom_plan", "force_generic_plan"]


@pytest.mark.parametrize("q", [RARE, "V001234", "0012345"])
@pytest.mark.parametrize("mode", MODES)
def test_wide_scope_uses_both_indexes(volume, q, mode):
    url, world, _before, after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        nodes, _ = explain(conn, world, after[0], "leader", q, mode)
        old_nodes, _ = explain(conn, world, body(function_text(OLD_PATH, OLD_HEAD)), "leader", q, mode)
    ran = executed(nodes)
    assert {"lead_lead_id_trgm_idx", "lead_insight_search_tsv_idx"} <= {n.get("Index Name") for n in ran}, \
        describe(ran)
    whole = [n for n in ran if n["Node Type"] == "Seq Scan" and n.get("Relation Name") in ("lead", "lead_insight")]
    assert whole == [], describe(ran)
    # the old text could use neither index: it read every lead
    assert not {"lead_lead_id_trgm_idx", "lead_insight_search_tsv_idx"} & {n.get("Index Name") for n in old_nodes}


NARROW_QUERIES = [RARE, "commonword", "00", "-" + RARE, "V0012"]


@pytest.mark.parametrize("q", NARROW_QUERIES)
@pytest.mark.parametrize("key", ["pa_solo", "mgr_a"])
@pytest.mark.parametrize("mode", MODES)
def test_narrow_scope_starts_from_the_callers_leads(volume, mode, key, q):
    url, world, _before, after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        nodes, _ = explain(conn, world, after[0], key, q, mode)
    ran = executed(nodes)
    seq = [n for n in ran if n["Node Type"] == "Seq Scan" and n.get("Relation Name") == "lead"]
    assert seq == [], describe(ran)
    # lead rows read: about the caller's own leads (20 or about 400), never the table
    read = sum((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)
                + n.get("Rows Removed by Index Recheck", 0)) * n.get("Actual Loops", 1)
               for n in ran if n.get("Relation Name") == "lead")
    assert read <= 1000, (read, describe(ran))
    # never the whole set of text matches through the GIN index
    assert "lead_insight_search_tsv_idx" not in {n.get("Index Name") for n in ran}, describe(ran)
    insight = [n for n in ran if n.get("Relation Name") == "lead_insight"]
    if q.startswith("-"):
        assert insight == [], describe(ran)  # no text part: the insight table is not read
    elif mode == "force_custom_plan":
        # the planner knows the scope is small: one insight row per lead, by primary key
        assert all(n.get("Index Name") == "lead_insight_pkey" for n in insight), describe(ran)
    # (a generic plan, which cannot know the scope's size, may instead hash-join one sequential read
    # of the insight table, as the old function did for every caller; only the caller's leads'
    # vectors are tested either way, and test_old_and_new_by_scope_on_volume bounds the cost)
    print(f"\n[{mode}] {key} q={q!r}: {describe(ran)} (lead rows read {read})")


def timed(conn, world: World, key: str, schema: str, q: str, mode: str, runs: int = 5) -> tuple[float, str]:
    times = []
    out = None
    for _ in range(runs):
        with conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("set local plan_cache_mode = {}").format(sql.Literal(mode)))
            conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
            conn.execute("set local role authenticated")
            started = time.perf_counter()
            out = run(conn, schema, q, None)
            times.append(time.perf_counter() - started)
    assert out[0] == "ok", out
    return statistics.median(times), out[1]


# Scope sizes in the volume (about; the fixture world adds a few leads): an advisor with 20, a
# manager with 400, an advisor with 5,000 and a manager with 20,000, against leadership (all).
SCOPES = ("pa_solo", "mgr_a", "pa_b1", "mgr_b")
SCOPE_QUERIES = [RARE, "commonword", "V00123", "01234", "00", "-" + RARE]


def test_old_and_new_by_scope_on_volume(volume):
    """Old and new side by side for every scope size, query and plan mode: time (median of 5 after
    warming both) and shared buffers of the hit query (EXPLAIN ANALYZE, deterministic). For the
    narrow scopes the new query never touches more buffers than the old one beyond a small margin,
    and is never slower beyond a generous margin; for the two small scopes it touches far fewer.
    For leadership, selective queries are faster; everything is under a second."""
    url, world, _before, after = volume
    old_text = body(function_text(OLD_PATH, OLD_HEAD))
    with psycopg.connect(url, autocommit=True) as conn:
        size = conn.execute("select pg_database_size(current_database())").fetchone()[0]
        leads, insights, tsv = conn.execute(
            "select (select count(*) from private.lead), (select count(*) from private.lead_insight), "
            "(select avg(pg_column_size(search_tsv))::int from private.lead_insight)").fetchone()
        print(f"\nvolume: {leads} leads, {insights} insight rows, tsvector {tsv} bytes on average, "
              f"database {size // 1_000_000} MB")
        assert leads >= VOLUME_LEADS and insights >= VOLUME_INSIGHTS
        for key in ("leader", *SCOPES):
            in_scope = conn.execute(
                "select count(*) from private.lead where removed_at is null and (%s or owner_person_id = %s "
                "or manager_person_id = %s)", [key == "leader", world.person_ids.get(key), world.person_ids.get(key)]
            ).fetchone()[0]
            for q in SCOPE_QUERIES:
                for mode in MODES:
                    for schema in ("api", "hub_old"):  # warm both
                        timed(conn, world, key, schema, q, mode, runs=3)
                    new_s, new_out = timed(conn, world, key, "api", q, mode)
                    old_s, old_out = timed(conn, world, key, "hub_old", q, mode)
                    _ref_s, ref_out = timed(conn, world, key, "hub_ref", q, mode, runs=1)
                    assert new_out == ref_out, (key, q, mode)
                    if not q.startswith("-"):
                        assert new_out == old_out, (key, q, mode)
                    _n, new_b = explain(conn, world, after[0], key, q, mode)
                    _o, old_b = explain(conn, world, old_text, key, q, mode)
                    print(f"  {key:8} {in_scope:6} {mode[6:12]:6} q={q!r:16} old {old_s * 1000:6.1f} ms {old_b:6} buf"
                          f"   new {new_s * 1000:6.1f} ms {new_b:6} buf")
                    assert new_s < 1.0, (key, q, mode, new_s)
                    if key == "leader" and q in (RARE, "V00123"):
                        assert new_s < old_s, (key, q, mode, new_s, old_s)  # about ten times faster
                    if key != "leader":
                        # buffers are deterministic: one primary-key probe per lead in scope (the
                        # previous narrow shape) touched about four times the old figure at 20,000
                        assert new_b <= 1.5 * old_b + 200, (key, q, mode, new_b, old_b)
                        assert new_s < 1.5 * old_s + 0.010, (key, q, mode, new_s, old_s)
                    if key in ("pa_solo", "mgr_a"):  # measured two to ten times faster
                        assert new_s < old_s + 0.002, (key, q, mode, new_s, old_s)
