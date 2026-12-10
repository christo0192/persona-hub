"""20261217002400_search_common_words bounds every branch of api.search_leads' hit query by its own
order by and limit 51, with the page cursor inside each branch; what the function returns does not
change.

Proof:
  * The previous text (20261215002250_search_speed) is loaded as hub_prev.search_leads, owned by
    hub_api like the original, in the test databases only. Each case calls previous and new in one
    transaction as the same user; they must agree exactly (JSON text, or error code, message and
    detail) and so must the access-log rows they write. Every case walks all its pages to the end,
    handing each page's cursor to both, and the rows of all pages have no duplicate lead.
  * Cases: the queries, actors and odd cursors of test_search_speed.py on its fixture rows, plus
    invented rows where one word is in about half of the analysed texts, one word is rare, ids also
    match as text, and leads are in and out of each scope.
  * On a larger invented set (8,000 leads, 6,000 insight rows with large stored vectors, one word in
    about half of them), the executed plans of the hit query (EXPLAIN ANALYZE, BUFFERS; custom and
    generic plans): for a caller who sees every lead, a common word no longer reads the whole
    insight table and touches a small fraction of the previous buffers on page 1 and on a later
    page, wherever the cursor is; a rare word still uses the GIN index; for advisors and managers
    the new text never touches meaningfully more buffers than the previous one, and far fewer for a
    common word.
  * The migration changes nothing else in the catalog entry, and its down file puts back exactly
    the previous text (up, down, up).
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


def function_text(path) -> str:
    text = path.read_text(encoding="utf-8")
    start = text.index(HEAD)
    end = text.index("\n$$;\n", start) + len("\n$$;\n")
    return text[start:end]


def body(text: str) -> str:
    return text[text.index("as $$\n") + len("as $$\n"):text.rindex("\n$$;")]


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
            su.execute("vacuum analyze")
        before = catalog(url)
        pgtest.apply_files(url, [p for p in files if p.name == NEW])
        after = catalog(url)
        load_prev(url)
    except BaseException:
        pgtest.drop_database(server, name)
        raise
    return url, world, before, after


# ---------------------------------------------------------------------------
# Invented rows: a word in about half of the texts, a rare word, ids that match as text too
# ---------------------------------------------------------------------------

def fill_half(su, world: World) -> None:
    """Leads SYN-000001 .. SYN-000600 (owners A1, Bulk, Solo, none; every 50th removed) with an
    insight row on two of every three; halfword in about half of those, raremoth in three, the
    phrase "halfword plain" in some; leads SYNWORD-001 .. SYNWORD-030 match synword by id, and
    synword is also in the text of some SYN leads and some SYNWORD leads."""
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
           from generate_series(1, 30) as g""",
        {"a1": p["pa_a1"], "bulk": p["pa_bulk"], "solo": p["pa_solo"], "mgr_a": p["mgr_a"], "mgr_b": p["mgr_b"]})
    su.execute(
        """insert into private.lead_insight (lead_id, card)
           select 'SYN-' || lpad(g::text, 6, '0'),
                  jsonb_build_object(
                    'summary', 'Synthetic card w' || (g % 9) || ' w' || (g % 13)
                               || case when md5('h' || g) < '8' then ' halfword' else '' end
                               || case when g % 5 = 0 then ' plain' else ' other' end
                               || case when g in (17, 301, 589) then ' raremoth' else '' end
                               || case when g % 7 = 0 then ' synword' else '' end,
                    'pains', jsonb_build_array(jsonb_build_object('quote', 'quote w' || (g % 11))))
           from generate_series(1, 600) as g where g % 3 <> 0
           union all
           select 'SYNWORD-' || lpad(g::text, 3, '0'), jsonb_build_object('summary', 'synword halfword in an id match')
           from generate_series(1, 30, 4) as g""")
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


@pytest.fixture(scope="module")
def small(server):
    name = f"hub_test_{os.getpid()}_search_cw_small"
    yield prepare(server, name, fill_small)
    pgtest.drop_database(server, name)


SMALL_QUERIES = [
    "halfword", "raremoth", "halfword w3", "w3 halfword", '"halfword plain"', '"plain halfword"', "SYN-0001",
    "SYN-00", "synword", "SYNWORD-01", "halfword -plain", "halfword or raremoth", "-halfword", "-halfword -plain",
    "raremoth or -halfword", "quote", "Synthetic", "SY", "w1",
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
    assert stats["ok"] > 500 and stats["error"] > 50 and stats["multi_page"] >= 20 and stats["mixed_page"] >= 8, stats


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
    # synword: the 30 SYNWORD ids first (rank 0, also those whose text matches), then text only
    syn = [r for page in walk_new(url, world, "leader", "synword") for r in page["rows"]]
    assert [r["matched"] for r in syn[:30]] == ["lead_id"] * 30
    assert all(r["matched"] == "text" and r["lead_id"].startswith("SYN-") for r in syn[30:]) and len(syn) > 60


def walk_new(url, world, key, q):
    with psycopg.connect(url, autocommit=True) as conn:
        return walk(conn, world, key, q)


ODD_CURSORS = [
    {"kind": "search", "k": 0, "id": "SYNWORD-010"},
    {"kind": "search", "k": 1, "id": "AMIXQ-005"},
    {"kind": "search", "k": 1, "id": "ZZZ"},
    {"kind": "search", "k": 1.5, "id": "A"},
    {"kind": "search", "k": 2, "id": "SYN-000300"},
    {"kind": "search", "k": 2, "id": "0"},
    {"kind": "search", "k": 2, "id": "zzz"},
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
            for q in ("halfword", "synword", "SYN-0001", "mixq", "-halfword"):
                for cursor in cursors:
                    got = both(conn, world, key, q, cursor)
                    assert got["api"] == got["hub_prev"], (key, q, cursor, got)
                    seen.add(got["api"][0][0] if got["api"][0][0] == "ok" else got["api"][0][2])
        # a forged cursor past the text rank: an empty page, not an error
        got = both(conn, world, "leader", "halfword", cursor_of({"kind": "search", "k": 3, "id": "A"}))
        assert json.loads(got["api"][0][1]) == {"rows": [], "next_cursor": None}
    assert seen == {"ok", "invalid_cursor", "not_authorised"}


def test_catalog_entry_is_unchanged(small):
    _url, _world, before, after = small
    assert before[1:] == after[1:]
    assert before[0] != after[0], "search_leads was not replaced"
    assert after[3] is True and after[4] == ['search_path=""'] and after[5] == "hub_api"
    assert body(function_text(MIGRATIONS / NEW)) == after[0].strip("\n")


def test_up_down_up(small):
    url, _world, before, after = small
    assert body(function_text(MIGRATIONS / PREV)) == before[0].strip("\n")
    assert function_text(MIGRATIONS / PREV) in DOWN.read_text(encoding="utf-8")
    pgtest.apply_files(url, [DOWN])
    try:
        assert catalog(url) == before
    finally:
        pgtest.apply_files(url, [MIGRATIONS / NEW])
    assert catalog(url) == after


def test_only_the_hits_changed():
    """Outside the hit query (from "select m.*" to ") as h") the new text is the previous text plus
    the cursor bound v_after; no dynamic SQL, no index, grant or setting changes."""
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
    ]
    for line in added:
        assert new.count(line) == 1, line
        new = new.replace(line, "")
    new = new.replace("(see 20261215002250_search_speed)", "(see the note at the top)")
    assert cut(prev) == cut(new)
    text = (MIGRATIONS / NEW).read_text(encoding="utf-8")
    assert "execute" not in new.lower() and "format(" not in new.lower()
    assert not re.search(r"^\s*(create|drop)\s+index\b|^\s*(grant|revoke|alter)\b|enable_", text, re.I | re.M)


# ---------------------------------------------------------------------------
# Volume: plans and buffers
# ---------------------------------------------------------------------------

VOLUME_LEADS = 8_000
COMMON = "halfword"
RARE = "quillfeather"


def fill_volume(su, world: World) -> None:
    """Leads H0000001 .. H0008000: advisor Solo owns 20 (no manager); A1 and A2 own 1,000 each
    (manager A, about 2,000); B1 owns about 2,000 and Bulk the rest (manager B, about 6,000). An
    insight row on three of every four leads, of invented words w0 .. w2999: a summary and six pain
    quotes, about 190 words, so the stored vectors are a few kilobytes and kept out of line;
    halfword in about half of the rows, quillfeather in four."""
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
                               || case when md5(g::text) < '8' then ' ' || %s else '' end
                               || case when g %% 1999 = 7 then ' ' || %s else '' end,
                    'pains', (select jsonb_agg(jsonb_build_object('quote',
                                (select string_agg('w' || ((g * 31 + q * 977 + k * 7907) %% 3000), ' ')
                                 from generate_series(1, 25) as k)))
                              from generate_series(1, 6) as q))
           from generate_series(1, %s) as g where g %% 4 <> 0""",
        [COMMON, RARE, VOLUME_LEADS])


@pytest.fixture(scope="module")
def volume(server):
    name = f"hub_test_{os.getpid()}_search_cw_volume"
    yield prepare(server, name, fill_volume)
    pgtest.drop_database(server, name)


# PL/pgSQL passes each variable (and each field of a record variable) as a parameter.
PARAMS = ["v_prefix", "v_like", "v_tsq", "v_cursor", "v_ck", "v_cid", "v", "v_text", "v_wide", "v.person_id",
          "v_after"]
PARAM_TYPES = "text, text, tsquery, jsonb, numeric, text, private.access_ctx, boolean, boolean, bigint, text"
ROLE_OF = {"leader": "leadership", "pa_solo": "pa", "mgr_a": "manager", "pa_b1": "pa", "mgr_b": "manager"}
MODES = ["force_custom_plan", "force_generic_plan"]


def hit_query(text: str) -> str:
    """The hit query of a search_leads body (from "select m.*" to ") as h") without its comments,
    with its variables as parameters $1 .. $11 (the previous text has no v_after)."""
    start = text.index("select m.*")
    query = re.sub(r"--[^\n]*", "", text[start:text.index("\n    ) as h", start)])
    names = sorted(PARAMS, key=len, reverse=True)  # v.person_id before v
    pattern = re.compile(r"(?<![\w.$])(" + "|".join(re.escape(n) for n in names) + r")(?![\w])")
    query = pattern.sub(lambda m: f"${PARAMS.index(m.group(1)) + 1}", query)
    assert not re.search(r"(?<![\w.$])v_\w+", query), query
    return query


def explain(conn, world: World, text: str, key: str, q: str, mode: str, cursor: dict | None = None):
    """The executed plan of a body's hit query (EXPLAIN ANALYZE) for a user and cursor, custom or
    generic: (the nodes that ran, the shared buffers it touched)."""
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
                "numnode({t}) > 0 and querytree({t}) <> 'T', {wide}, {person}, {after})").format(
                    p=sql.Literal(esc + "%"), l=sql.Literal("%" + esc + "%"), t=tsq,
                    c=sql.Literal(None if cursor is None else json.dumps(cursor)), ck=sql.Literal(ck),
                    cid=sql.Literal(cid), person=sql.Literal(person), role=sql.Literal(role),
                    wide=sql.Literal(role == "leadership"), after=sql.Literal(after))).fetchone()[0]
    finally:
        conn.execute("deallocate all")
    top = plan[0]["Plan"]
    ran = [n for n in plan_nodes(top) if n.get("Actual Loops", 0) > 0]
    return ran, top.get("Shared Hit Blocks", 0) + top.get("Shared Read Blocks", 0)


def describe(nodes: list[dict]) -> str:
    return " | ".join(n["Node Type"] + (f" on {n['Relation Name']}" if "Relation Name" in n else "")
                      + (f" using {n['Index Name']}" if "Index Name" in n else "") for n in nodes)


def seq_scans(nodes: list[dict], relation: str) -> list[dict]:
    return [n for n in nodes if n["Node Type"] == "Seq Scan" and n.get("Relation Name") == relation]


def texts():
    return body(function_text(MIGRATIONS / PREV)), body(function_text(MIGRATIONS / NEW))


def next_cursor(conn, world: World, key: str, q: str, pages: int) -> dict:
    """The cursor the new function hands out after the given number of pages."""
    cursor = None
    for _ in range(pages):
        with conn.transaction(force_rollback=True):
            conn.execute("select set_config('request.jwt.claims', %s, true)", [claims(world, key)])
            conn.execute("set local role authenticated")
            out = run(conn, "api", q, cursor)
        cursor = json.loads(out[1])["next_cursor"]
    return json.loads(base64.b64decode(cursor))


def test_volume_is_what_the_plans_need(volume):
    url, _world, _before, _after = volume
    with psycopg.connect(url) as conn:
        insights, common, rare, tsv = conn.execute(
            "select count(*), count(*) filter (where search_tsv @@ %s::tsquery), "
            "count(*) filter (where search_tsv @@ %s::tsquery), avg(pg_column_size(search_tsv))::int "
            "from private.lead_insight", [COMMON, RARE]).fetchone()
    assert insights >= 6000 and 0.4 < common / insights < 0.6 and 1 <= rare <= 10 and tsv > 2000, (
        insights, common, rare, tsv)


@pytest.mark.parametrize("mode", MODES)
def test_wide_common_word_first_page(volume, mode):
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        new_nodes, new_b = explain(conn, world, new, "leader", COMMON, mode)
        old_nodes, old_b = explain(conn, world, prev, "leader", COMMON, mode)
    print(f"\n[{mode}] leader {COMMON!r}: prev {old_b} buf, new {new_b} buf\n  new: {describe(new_nodes)}")
    assert seq_scans(new_nodes, "lead_insight") == [], describe(new_nodes)
    if mode == "force_custom_plan":
        # the previous text read every insight row and decompressed every vector
        assert seq_scans(old_nodes, "lead_insight"), describe(old_nodes)
        assert "lead_insight_pkey" in {n.get("Index Name") for n in new_nodes}, describe(new_nodes)
        assert new_b * 10 <= old_b, (new_b, old_b)
    else:
        # a generic plan cannot know the word is common: the GIN index, as before
        assert new_b <= 1.1 * old_b + 100, (new_b, old_b)


@pytest.mark.parametrize("pages", [1, 40])
def test_wide_common_word_later_page_is_bounded(volume, pages):
    """Page 2 and page 41 (the cursor near the start and well into the table) cost about what page
    1 costs: the walk starts at the cursor (an index condition on lead_id), not before it."""
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        cursor = next_cursor(conn, world, "leader", COMMON, pages)
        assert cursor["k"] == 2
        _n1, first_b = explain(conn, world, new, "leader", COMMON, "force_custom_plan")
        new_nodes, new_b = explain(conn, world, new, "leader", COMMON, "force_custom_plan", cursor)
        _o, old_b = explain(conn, world, prev, "leader", COMMON, "force_custom_plan", cursor)
    print(f"\npage {pages + 1} after {cursor['id']}: prev {old_b} buf, new {new_b} buf (page 1 {first_b})")
    walks = [n for n in new_nodes if n.get("Index Name") == "lead_insight_pkey"]
    assert walks and all("lead_id >" in n.get("Index Cond", "") for n in walks), describe(new_nodes)
    assert new_b <= 1.5 * first_b + 100 and new_b * 10 <= old_b, (new_b, first_b, old_b)


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("q", [RARE, f"{COMMON} w12", "H00012", "00"])
def test_wide_other_queries(volume, q, mode):
    """A rare word still uses the GIN index; two words, an id fragment and a short fragment cost
    what they cost before (a generic plan may add a range read of lead_insight_pkey)."""
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        new_nodes, new_b = explain(conn, world, new, "leader", q, mode)
        _o, old_b = explain(conn, world, prev, "leader", q, mode)
    print(f"\n[{mode}] leader {q!r}: prev {old_b} buf, new {new_b} buf")
    assert seq_scans(new_nodes, "lead_insight") == [], describe(new_nodes)
    if q == RARE:
        assert "lead_insight_search_tsv_idx" in {n.get("Index Name") for n in new_nodes}, describe(new_nodes)
    assert new_b <= 1.1 * old_b + 50, (new_b, old_b)


NARROW = ("pa_solo", "mgr_a", "pa_b1", "mgr_b")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("key", NARROW)
def test_narrow_scopes(volume, key, mode):
    """Advisors and managers: never meaningfully more buffers than before for any query, far fewer
    for a common word in a custom plan (except the 20-lead scope, already small); the text is never
    found through the GIN index, and the two small scopes never read the whole lead table."""
    url, world, _before, _after = volume
    prev, new = texts()
    with psycopg.connect(url, autocommit=True) as conn:
        for q in (COMMON, RARE, f"{COMMON} w12", "H00012", "00"):
            new_nodes, new_b = explain(conn, world, new, key, q, mode)
            _o, old_b = explain(conn, world, prev, key, q, mode)
            print(f"\n[{mode}] {key} {q!r}: prev {old_b} buf, new {new_b} buf")
            assert new_b <= 1.2 * old_b + 50, (q, new_b, old_b)
            assert "lead_insight_search_tsv_idx" not in {n.get("Index Name") for n in new_nodes}, describe(new_nodes)
            if key in ("pa_solo", "mgr_a"):
                assert seq_scans(new_nodes, "lead") == [], describe(new_nodes)
            if q == COMMON and mode == "force_custom_plan" and key != "pa_solo":
                assert new_b * 5 <= old_b, (q, new_b, old_b)
        if mode == "force_custom_plan" and key != "pa_solo":
            cursor = next_cursor(conn, world, key, COMMON, 1)
            _n, new_b = explain(conn, world, new, key, COMMON, mode, cursor)
            _o, old_b = explain(conn, world, prev, key, COMMON, mode, cursor)
            print(f"[{mode}] {key} {COMMON!r} page 2: prev {old_b} buf, new {new_b} buf")
            assert new_b * 5 <= old_b, (new_b, old_b)


@pytest.mark.parametrize("key", ["leader", "mgr_a"])
def test_previous_and_new_agree_on_volume(volume, key):
    """Every page of the common word, the rare word and two words, to the end."""
    url, world, _before, _after = volume
    with psycopg.connect(url, autocommit=True) as conn:
        for q in (COMMON, RARE, f"{COMMON} w12"):
            pages = walk(conn, world, key, q)
            assert "error" not in pages[0]
            if q == COMMON:
                assert len(pages) > 15
