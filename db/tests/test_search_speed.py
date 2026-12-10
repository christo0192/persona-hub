"""20261214002200_search_speed changes how api.search_leads finds its hits, never what it returns.

Proof:
  * The old text of api.search_leads (20261202000400) is loaded as hub_old.search_leads, owned by
    hub_api like the original, in the test databases only. Each case calls the old and the new
    function in one transaction as the same user and their JSON text must be identical (rows,
    order, matched, snippet, next_cursor); errors must match too (code, message, detail). Every
    case walks all its pages, handing each page's cursor to both functions.
  * Cases: a full lead id, a prefix, a middle fragment, a word, a phrase, websearch operators, a
    query matching both an id and text (the lead appears once, with the id rank), characters that
    need escaping (% _ \\), no match, 2-character queries, invalid queries and cursors, as advisors
    (own leads), managers (their team), leadership and admin (all), and users without a role.
  * On generated volume (20,000 leads, 5,000 insight rows), the plan of the new hit query uses
    lead_lead_id_trgm_idx for the id branch and lead_insight_search_tsv_idx for the text branch and
    never scans the whole lead table for a selective query, with custom and generic plans; and the
    new function answers selective searches in well under a second, faster than the old text.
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

NEW = "20261214002200_search_speed.sql"
MIGRATIONS = ROOT / "supabase" / "migrations"
DOWN = ROOT / "supabase" / "migrations_down" / NEW
OLD_PATH = MIGRATIONS / "20261202000400_api_functions.sql"
OLD_HEAD = "create function api.search_leads("
NEW_HEAD = "create or replace function api.search_leads("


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
    """The previous text as hub_old.search_leads, owned by hub_api, executable by authenticated only."""
    text = function_text(OLD_PATH, OLD_HEAD)
    with psycopg.connect(url) as conn:
        conn.execute("create schema hub_old authorization hub_api")
        conn.execute("grant usage on schema hub_old to authenticated")
        conn.execute("set role hub_api")
        conn.execute(text.replace("function api.search_leads(", "function hub_old.search_leads(", 1))
        conn.execute("revoke all on function hub_old.search_leads from public")
        conn.execute("grant all on function hub_old.search_leads to authenticated")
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
        pgtest.apply_files(url, [p for p in files if p.name >= NEW])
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
# Old and new, side by side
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


def old_and_new(conn: psycopg.Connection, world: World, key: str, q, cursor=None) -> tuple[tuple, tuple]:
    """Both texts in one transaction (same rows), rolled back afterwards."""
    with conn.transaction(force_rollback=True):
        conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
        conn.execute("set local role authenticated")
        return run(conn, "hub_old", q, cursor), run(conn, "api", q, cursor)


def walk(conn, world: World, key: str, q) -> list[dict]:
    """Every page of a search, old and new compared page by page; returns the new pages, or one
    {"error": ...} entry."""
    pages = []
    cursor = None
    for _ in range(50):
        old, new = old_and_new(conn, world, key, q, cursor)
        assert old == new, (key, q, cursor, old, new)
        if new[0] != "ok":
            return [{"error": new[1:]}]
        page = json.loads(new[1])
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
    "kiwiword or zebra", "commonword -kiwiword", "Synthetic",
    # an id and text both
    "mixq", "zebra-001 zebra",
    # escaping
    "D_E", "UND_", "%ER", "50%", "a\\b", "\\\\", "%%", "__", "_%", "%_\\",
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
    stats = {"ok": 0, "error": 0, "multi_page": 0, "mixed_page": 0}
    with psycopg.connect(url, autocommit=True) as conn:
        for key in ACTORS:
            for q in QUERIES:
                pages = walk(conn, world, key, q)
                if "error" in pages[0]:
                    stats["error"] += 1
                    continue
                stats["ok"] += 1
                stats["multi_page"] += len(pages) > 1
                stats["mixed_page"] += sum(len({r["matched"] for r in page["rows"]}) == 2 for page in pages)
    assert stats["ok"] > 250 and stats["error"] > 50 and stats["multi_page"] >= 4 and stats["mixed_page"] >= 4, stats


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
                    old, new = old_and_new(conn, world, key, q, cursor)
                    assert old == new, (key, q, cursor, old, new)
                    seen.add(new[0] if new[0] == "ok" else new[2])
    assert seen == {"ok", "invalid_cursor", "not_authorised"}


def new_rows(url: str, world: World, key: str, q: str) -> list[dict]:
    with psycopg.connect(url, autocommit=True) as conn:
        return [r for page in walk(conn, world, key, q) for r in page["rows"]]


def test_expected_results(edges):
    """A few results spelled out, so the comparison above is not two equal wrong answers."""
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
    mixq = new_rows(url, world, "leader", "mixq")
    assert len(mixq) == 80 and [r["lead_id"] for r in mixq].count("MIXQ-007") == 1
    assert next(r for r in mixq if r["lead_id"] == "MIXQ-007")["matched"] == "lead_id"
    assert [r["lead_id"] for r in mixq[30:40]] == [f"AMIXQ-{n:03d}" for n in range(1, 11)]
    assert [r["matched"] for r in mixq] == ["lead_id"] * 40 + ["text"] * 40
    # escaped pattern characters
    assert [r["lead_id"] for r in new_rows(url, world, "leader", "D_E")] == ["UND_ER-001"]
    assert new_rows(url, world, "leader", "%%") == [] and new_rows(url, world, "leader", "__") == []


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


def test_only_the_hits_changed():
    """Outside the hit query (from "select m.*" to "limit 51") the new text is the old text."""
    def cut(text: str) -> str:
        start = text.index("select m.*")
        return text[:start] + text[text.index("limit 51", start):]

    old = body(function_text(OLD_PATH, OLD_HEAD))
    new = body(function_text(MIGRATIONS / NEW, NEW_HEAD))
    assert cut(old) == cut(new)
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    assert "execute" not in new.lower() and "format(" not in new.lower()
    assert not re.search(r"^\s*(create|drop)\s+index\b|^\s*(grant|revoke|alter)\b", text, re.I | re.M)


# ---------------------------------------------------------------------------
# Volume: plans and timing
# ---------------------------------------------------------------------------

VOLUME_LEADS = 20_000
VOLUME_INSIGHTS = 5_000
RARE = "quillfeather"


def fill_volume(su, world: World) -> None:
    p = world.person_ids
    owners = [p["pa_a1"], p["pa_a2"], p["pa_b1"], p["pa_bulk"]]
    managers = [p["mgr_a"], p["mgr_a"], p["mgr_b"], p["mgr_b"]]
    su.execute(
        """insert into private.lead (lead_id, owner_person_id, manager_person_id, lead_status, status_bucket, stage)
           select 'V' || lpad(g::text, 7, '0'), (%s::bigint[])[1 + g %% 4], (%s::bigint[])[1 + g %% 4],
                  'Synthetic status', 'fu', 'followup'
           from generate_series(1, %s) as g""",
        [owners, managers, VOLUME_LEADS])
    # Cards of invented words w0 .. w2999: a summary and six pain quotes, about 190 words each, so
    # the stored tsvectors are a few kilobytes as on a real card; the rare word is in 5 cards.
    su.execute(
        """insert into private.lead_insight (lead_id, card)
           select 'V' || lpad((g * 4)::text, 7, '0'),
                  jsonb_build_object(
                    'summary', (select string_agg('w' || ((g * 7919 + k * 104729) %% 3000), ' ')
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


def hit_query(text: str) -> str:
    """The hit query of a search_leads text with its variables as parameters $1 .. $7, the way
    PL/pgSQL passes them."""
    start = text.index("select m.*")
    end = text.index("limit 51", start) + len("limit 51")
    query = text[start:end]
    for n, name in enumerate(("v_prefix", "v_like", "v_tsq", "v_cursor", "v_ck", "v_cid"), start=1):
        query = re.sub(rf"\b{name}\b", f"${n}", query)
    return re.sub(r"\bv\b", "$7", query)


def plan_nodes(plan: dict) -> list[dict]:
    out = [plan]
    for child in plan.get("Plans", []):
        out.extend(plan_nodes(child))
    return out


def explain(conn, text: str, q: str, mode: str) -> list[dict]:
    """The plan of a text's hit query for leadership, first page, custom or generic."""
    esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    try:
        with conn.transaction(force_rollback=True):
            conn.execute(sql.SQL("set local plan_cache_mode = {}").format(sql.Literal(mode)))
            conn.execute("prepare hits (text, text, tsquery, jsonb, numeric, text, private.access_ctx) as "
                         + hit_query(text))
            plan = conn.execute(sql.SQL(
                "explain (format json) execute hits({}, {}, websearch_to_tsquery('simple', {}), null, null, null, "
                "row(null, null, null, 'leadership', null)::private.access_ctx)").format(
                    sql.Literal(esc + "%"), sql.Literal("%" + esc + "%"), sql.Literal(q))).fetchone()[0]
    finally:
        conn.execute("deallocate all")
    return plan_nodes(plan[0]["Plan"])


def describe(nodes: list[dict]) -> str:
    return " | ".join(n["Node Type"] + (f" on {n['Relation Name']}" if "Relation Name" in n else "")
                      + (f" using {n['Index Name']}" if "Index Name" in n else "") for n in nodes)


@pytest.mark.parametrize("q", [RARE, "V001234", "0012345"])
@pytest.mark.parametrize("mode", ["force_custom_plan", "force_generic_plan"])
def test_the_hit_query_uses_both_indexes(volume, q, mode):
    url, _world, _before, after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        nodes = explain(conn, after[0], q, mode)
        old_nodes = explain(conn, body(function_text(OLD_PATH, OLD_HEAD)), q, mode)
    print(f"\n[{mode}] q={q!r}\n  new: {describe(nodes)}\n  old: {describe(old_nodes)}")
    assert {"lead_lead_id_trgm_idx", "lead_insight_search_tsv_idx"} <= {n.get("Index Name") for n in nodes}, \
        describe(nodes)
    whole = [n for n in nodes if n["Node Type"] == "Seq Scan" and n.get("Relation Name") in ("lead", "lead_insight")]
    assert whole == [], describe(nodes)
    # the old text could use neither index: it read every lead
    assert not {"lead_lead_id_trgm_idx", "lead_insight_search_tsv_idx"} & {n.get("Index Name") for n in old_nodes}


def timed(conn, world: World, schema: str, q: str, runs: int = 5) -> tuple[float, str]:
    times = []
    out = None
    for _ in range(runs):
        with conn.transaction(force_rollback=True):
            conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, "leader")])
            conn.execute("set local role authenticated")
            started = time.perf_counter()
            out = run(conn, schema, q, None)
            times.append(time.perf_counter() - started)
    assert out[0] == "ok", out
    return statistics.median(times), out[1]


def test_the_new_search_is_fast_on_volume(volume):
    url, world, _before, _after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        size = conn.execute("select pg_database_size(current_database())").fetchone()[0]
        leads, insights, tsv = conn.execute(
            "select (select count(*) from private.lead), (select count(*) from private.lead_insight), "
            "(select avg(pg_column_size(search_tsv))::int from private.lead_insight)").fetchone()
        print(f"\nvolume: {leads} leads, {insights} insight rows, tsvector {tsv} bytes on average, "
              f"database {size // 1_000_000} MB")
        assert leads >= VOLUME_LEADS and insights >= VOLUME_INSIGHTS
        for q, selective in ((RARE, True), ("V001234", True), ("0012345", True), ("w1234", False)):
            new_s, new_out = timed(conn, world, "api", q)
            old_s, old_out = timed(conn, world, "hub_old", q)
            assert new_out == old_out, q
            print(f"  q={q!r}: old {old_s * 1000:.1f} ms, new {new_s * 1000:.1f} ms (median of 5), "
                  f"{len(json.loads(new_out)['rows'])} rows on the first page")
            assert new_s < 1.0, (q, new_s)
            if selective:
                assert new_s < old_s, (q, new_s, old_s)
        # every page the same for an advisor, a manager and admin on the volume too
        for key in ("pa_bulk", "mgr_b", "admin"):
            for q in (RARE, "V00123", "w1234", "V0012345"):
                walk(conn, world, key, q)
