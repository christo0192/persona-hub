"""Test helpers: act as a user through the api functions, and the fixture world.

Access checks always run as role ``authenticated`` (or ``anon``) with the request's
JWT claims set the way PostgREST sets them, never as a superuser.
"""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
DOMAIN = "example.test"
# A fixed "now" for the fixture world: Wednesday 2 December 2026, 12:00 IST.
CLOCK = "2026-12-02T12:00:00+05:30"
TODAY = date(2026, 12, 2)
IST = timezone(timedelta(hours=5, minutes=30))


def uid(label: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"persona-hub-test/{label}")


@dataclass
class User:
    key: str
    email: str
    user_id: uuid.UUID
    role: str  # expected effective role: pa, manager, leadership, admin, denied, anon


@dataclass
class World:
    users: dict[str, User]
    scope: dict[str, set[str]]  # user key -> lead ids the user may see
    leads: dict[str, dict]  # lead id -> facts used by tests
    person_ids: dict[str, int]
    open_promise: dict[str, str] = field(default_factory=dict)  # lead id -> an open promise key
    calls: dict[str, list[str]] = field(default_factory=dict)  # lead id -> call ids

    @property
    def all_leads(self) -> set[str]:
        return set(self.leads)


class ApiError(Exception):
    def __init__(self, sqlstate: str | None, message: str, detail: str | None = None):
        super().__init__(f"{sqlstate}: {message}" + (f" ({detail})" if detail else ""))
        self.sqlstate = sqlstate
        self.message = message
        self.detail = detail


class Api:
    """Call api functions as a given user, one transaction per call."""

    def __init__(self, conn: psycopg.Connection, user: User | None, claims: dict | None = None):
        self.conn = conn
        self.user = user
        self.extra_claims = claims or {}

    def _claims(self) -> dict:
        if self.user is None:
            return {"role": "anon"}
        claims = {
            "sub": str(self.user.user_id),
            "role": "authenticated",
            "aud": "authenticated",
            "email": self.user.email,
        }
        claims.update(self.extra_claims)
        return claims

    @contextmanager
    def session(self, rollback: bool = False, setup: list[tuple[str, list]] | None = None):
        """A transaction acting as the user. ``setup`` statements run first, as superuser."""
        with self.conn.transaction(force_rollback=rollback):
            for statement, params in setup or []:
                self.conn.execute(statement, params)
            self.conn.execute(
                "select set_config('request.jwt.claims', %s, true)", [json.dumps(self._claims())]
            )
            role = "anon" if self.user is None else "authenticated"
            self.conn.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
            yield self.conn

    def call(self, schema_fn: str, rollback: bool = False, setup=None, **kwargs):
        schema, fn = schema_fn.split(".") if "." in schema_fn else ("api", schema_fn)
        args = []
        values = []
        for name, value in kwargs.items():
            if isinstance(value, (dict, list)):
                value = Jsonb(value)
            args.append(sql.SQL("{} => %s").format(sql.Identifier(name)))
            values.append(value)
        query = sql.SQL("select {}.{}({})").format(
            sql.Identifier(schema), sql.Identifier(fn), sql.SQL(", ").join(args)
        )
        try:
            with self.session(rollback=rollback, setup=setup) as conn:
                return conn.execute(query, values).fetchone()[0]
        except psycopg.Error as exc:
            raise ApiError(exc.sqlstate, exc.diag.message_primary or str(exc), exc.diag.message_detail) from exc

    def query(self, statement: str, params=None, rollback: bool = True):
        try:
            with self.session(rollback=rollback) as conn:
                return conn.execute(statement, params or []).fetchall()
        except psycopg.Error as exc:
            raise ApiError(exc.sqlstate, exc.diag.message_primary or str(exc), exc.diag.message_detail) from exc


def expect_error(message: str, fn, *args, **kwargs) -> ApiError:
    with pytest.raises(ApiError) as info:
        fn(*args, **kwargs)
    assert info.value.message == message, f"expected {message!r}, got {info.value}"
    return info.value


def list_all(api: Api, filters=None, sort="priority", size=100) -> list[dict]:
    rows: list[dict] = []
    cursor = None
    for _ in range(1000):
        page = api.call("list_leads", p_filters=filters or {}, p_sort=sort, p_cursor=cursor, p_size=size)
        rows.extend(page["rows"])
        cursor = page["next_cursor"]
        if cursor is None:
            return rows
    raise AssertionError("pagination did not end")


# ---------------------------------------------------------------------------
# Fixture world
# ---------------------------------------------------------------------------

PEOPLE = [
    # key, name, level, role_hr, manager key, active
    ("mgr_top", "Fixture Director", "L5", "Manager", None, True),
    ("mgr_a", "Fixture Manager A", "L4", "TL", "mgr_top", True),
    ("mgr_b", "Fixture Manager B", "L3", "Manager", "mgr_top", True),
    ("pa_a1", "Fixture Advisor A1", "L2", "IC", "mgr_a", True),
    ("pa_a2", "Fixture Advisor A2", "L2", "IC", "mgr_a", True),
    ("pa_b1", "Fixture Advisor B1", "L2", "IC", "mgr_b", True),
    ("pa_solo", "Fixture Advisor Solo", "L2", "IC", None, True),
    ("pa_bulk", "Fixture Advisor Bulk", "L2", "IC", "mgr_b", True),
    ("pa_left", "Fixture Advisor Left", "L2", "IC", "mgr_a", False),
    ("pa_disabled", "Fixture Advisor Disabled", "L2", "IC", "mgr_a", True),
]

# Users that sign in. Expected role from the tables (not from any token).
USERS = [
    ("mgr_top", "manager"),
    ("mgr_a", "manager"),
    ("mgr_b", "manager"),
    ("pa_a1", "pa"),
    ("pa_a2", "pa"),
    ("pa_b1", "pa"),
    ("pa_solo", "pa"),
    ("pa_bulk", "pa"),
    ("leader", "leadership"),
    ("admin", "admin"),
    ("pa_left", "denied"),  # inactive in HR
    ("pa_disabled", "denied"),  # disabled by an admin
    ("nobody", "denied"),  # signed in, not in HR, not allowlisted: role none
    ("outsider", "denied"),  # email outside the allowed domain
]

# owner key (or None for an unmatched owner), number of leads
LEAD_GROUPS = [
    ("A1", "pa_a1", 5),
    ("A2", "pa_a2", 4),
    ("B1", "pa_b1", 3),
    ("S", "pa_solo", 2),
    ("MA", "mgr_a", 1),
    ("U", None, 3),
    ("L", "pa_left", 1),
    ("BULK", "pa_bulk", 120),
]

BUCKETS = ["dcd", "fu", "int", "ni", "other"]
STAGES = {"dcd": "followup", "fu": "followup", "int": "rte", "ni": "lost", "other": "new"}


def email_of(key: str) -> str:
    if key == "outsider":
        return "outsider@elsewhere.test"
    return f"{key.replace('_', '.')}@{DOMAIN}"


def build_world(su: psycopg.Connection) -> World:
    """Insert the fixture world (as superuser) and return what the tests expect."""
    su.execute("update private.app_flag set value = %s where name = 'allowed_email_domain'", [Jsonb(DOMAIN)])
    su.execute(
        "insert into private.app_flag (name, value) values ('clock_override', %s)",
        [Jsonb(CLOCK)],
    )

    person_ids: dict[str, int] = {}
    for key, name, level, role_hr, manager, active in PEOPLE:
        row = su.execute(
            """insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
               values (%s, %s, %s, %s, %s, %s, %s, %s) returning person_id""",
            [email_of(key), name, name, email_of(manager) if manager else None, level, role_hr,
             "Pod North" if key.endswith(("a1", "a2", "_a")) else "Pod South", active],
        ).fetchone()
        person_ids[key] = row[0]

    su.execute("insert into private.leadership_allowlist (email, added_by) values (%s, 'fixture')",
               [email_of("leader")])
    su.execute("insert into private.admin_email (email) values (%s)", [email_of("admin")])

    users: dict[str, User] = {}
    for key, role in USERS:
        user = User(key=key, email=email_of(key), user_id=uid(key), role=role)
        users[key] = user
        su.execute(
            """insert into private.app_user (user_id, email, person_id, app_role, is_active,
                                             disabled_by_admin, disabled_at)
               values (%s, %s, %s, %s, true, %s, %s)""",
            [user.user_id, user.email, person_ids.get(key), "pa" if role == "denied" else role,
             key == "pa_disabled", datetime.now(UTC) if key == "pa_disabled" else None],
        )

    manager_of = {key: manager for key, _n, _l, _r, manager, _a in PEOPLE}
    leads: dict[str, dict] = {}
    open_promise: dict[str, str] = {}
    calls: dict[str, list[str]] = {}
    base = datetime(2026, 11, 2, 10, 0, tzinfo=IST)
    serial = 0
    for group, owner, count in LEAD_GROUPS:
        for i in range(1, count + 1):
            serial += 1
            lead_id = f"T-{group}-{i:03d}"
            bucket = BUCKETS[serial % len(BUCKETS)]
            stage = STAGES[bucket]
            owner_id = person_ids.get(owner) if owner else None
            manager_key = manager_of.get(owner) if owner else None
            manager_id = person_ids.get(manager_key) if manager_key else None
            # Some nulls and ties so every sort has to break ties on lead_id.
            entry = None if serial % 7 == 0 else date(2026, 10, 1) + timedelta(days=serial % 5)
            last_attempt = None if serial % 6 == 0 else base + timedelta(hours=serial % 9)
            last_connected = None if serial % 4 == 0 else base + timedelta(days=serial % 3)
            n_attempts = 0 if serial % 11 == 0 else 3
            su.execute(
                """insert into private.lead (lead_id, sf_record_id, owner_name_raw, owner_person_id,
                       manager_person_id, pod, lead_status, status_bucket, stage, entry_date, enrolled,
                       prior_customer, n_attempts, n_connected, first_attempt_at, last_attempt_at,
                       last_connected_at, role_domain, experience_band, city, channel, course)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                           'Synthetic domain', '3-5 years', 'Sample City', 'Sample channel', 'Sample course')""",
                [lead_id, f"00Q{serial:015d}", "Unmatched Owner One" if owner is None else owner,
                 owner_id, manager_id, "Pod North" if group in ("A1", "A2", "MA", "L") else "Pod South",
                 f"Synthetic status {bucket}", bucket, stage, entry, serial % 13 == 0, serial % 9 == 0,
                 n_attempts, 1 if n_attempts else 0,
                 base if n_attempts else None, last_attempt if n_attempts else None,
                 last_connected if n_attempts else None],
            )
            leads[lead_id] = {"owner": owner, "bucket": bucket, "group": group}
            su.execute(
                """insert into private.lead_persona (lead_id, persona_code, persona_suggested, method)
                   values (%s, %s, %s, 'fixture')""",
                [lead_id, f"P{(serial % 3) + 1:02d}" if serial % 5 else "PROV", "P02"],
            )
            if group == "BULK":
                continue
            # Rich rows only for the small groups.
            pain_quote = "Synthetic pain quote kiwiword" if group == "B1" else "Synthetic pain quote"
            su.execute(
                """insert into private.lead_insight (lead_id, card, analysed_through)
                   values (%s, %s, %s)""",
                [lead_id,
                 Jsonb({"summary": f"Synthetic summary commonword marker{group.lower()} for {lead_id}",
                        "pains": [{"quote": pain_quote}]}),
                 base],
            )
            su.execute(
                """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category,
                       quote, minute, is_primary, method)
                   values (%s, %s, %s, %s, 'objection', %s, %s, 4, true, 'fixture'),
                          (%s, %s, %s, %s, 'pain', 'PAIN_C01', %s, 2, true, 'fixture')""",
                [f"{lead_id}-o1", lead_id, f"C-{lead_id}-1", base, "OBJ_C0" + str(serial % 3 + 1),
                 "Synthetic objection about the fee commonword",
                 f"{lead_id}-p1", lead_id, f"C-{lead_id}-1", base, pain_quote],
            )
            calls[lead_id] = []
            for n in (1, 2):
                call_id = f"C-{lead_id}-{n}"
                calls[lead_id].append(call_id)
                su.execute(
                    """insert into private.call (call_id, lead_id, pa_person_id, started_at, duration_ms,
                           connected, analysis_state, call_no)
                       values (%s, %s, %s, %s, 420000, true, %s, %s)""",
                    [call_id, lead_id, owner_id, base + timedelta(days=n, minutes=serial),
                     "ready" if n == 1 else "logged", n],
                )
            su.execute(
                """insert into private.call_analysis (call_id, version, lead_id, card)
                   values (%s, 1, %s, %s)""",
                [f"C-{lead_id}-1", lead_id, Jsonb({"summary": f"Synthetic call summary {lead_id}"})],
            )
            for n in range(1, 4):
                su.execute(
                    """insert into private.activity_event (source, source_id, lead_id, occurred_at, kind,
                           actor_person_id, title)
                       values ('salesforce', %s, %s, %s, 'task', %s, 'Synthetic task')""",
                    [f"E-{lead_id}-{n}", lead_id, base + timedelta(days=n), owner_id],
                )
            key = f"pk-{lead_id}"
            su.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, quote, call_id, made_on,
                       due_on, due_source)
                   values (%s, %s, 'advisor', 'Send the synthetic brochure', 'Synthetic promise quote',
                           %s, %s, null, 'default_2_working_days')""",
                [lead_id, key, f"C-{lead_id}-1", TODAY - timedelta(days=7)],
            )
            open_promise[lead_id] = key

    # One lead with a long activity timeline and many calls, for pagination.
    long_lead = "T-A1-001"
    for n in range(4, 124):
        su.execute(
            """insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, title)
               values (%s, %s, %s, %s, 'email', 'Synthetic email')""",
            ["persona_hub" if n % 2 else "salesforce", f"E-{long_lead}-{n}", long_lead,
             # pairs share a timestamp so the tie-break on (source, source_id) is exercised
             base + timedelta(hours=n // 2)],
        )
    for n in range(3, 63):
        call_id = f"C-{long_lead}-{n}"
        calls[long_lead].append(call_id)
        su.execute(
            """insert into private.call (call_id, lead_id, pa_person_id, started_at, duration_ms, connected,
                   call_no)
               values (%s, %s, %s, %s, 60000, false, %s)""",
            [call_id, long_lead, person_ids["pa_a1"], base + timedelta(minutes=n // 2), n],
        )

    build_reference(su)
    restore_reference(su)

    scope = compute_scope(users, leads, person_ids, manager_of)
    return World(users=users, scope=scope, leads=leads, person_ids=person_ids,
                 open_promise=open_promise, calls=calls)


# Exchanges named in the fixture approach statistics; the last id does not exist.
EXAMPLE_EXCHANGES = ["X-T-A1-001-1", "X-T-B1-001-1", "X-MISSING"]
FACT_CURRENT, FACT_DRAFT = 9001, 9002
SNIPPET_ACTIVE, SNIPPET_DRAFT = 9101, 9102


def build_reference(su: psycopg.Connection) -> None:
    """Personas, their statistics, labels, objection exchanges and one question item with a
    detail, for the persona pages and the lead page."""
    for n in (1, 2, 3):
        su.execute(
            """insert into app.persona (pid, name, one_liner, rule, discovery_questions, how_to_sell, tier,
                   portrait, confirm_by_asking, mix_up_note)
               values (%s, %s, %s, %s, %s, %s, 'core', %s, %s, %s)""",
            [f"P{n:02d}", f"Fixture persona {n}", f"Fixture one-liner {n}", f"Fixture rule {n}",
             Jsonb([f"Fixture question {n}a"]), Jsonb([f"Fixture selling note {n}"]), f"Fixture portrait {n}",
             f"Fixture confirm question {n}", f"Fixture mix-up note {n}"],
        )
    su.execute("update app.persona set mix_up_with = 'P02' where pid = 'P01'")
    su.execute(
        """insert into app.persona_stat (pid, as_of, stats) values
           ('P01', '2026-11-30', '{"leads": 1, "marker": "old"}'),
           ('P01', '2026-12-01', '{"leads": 2, "marker": "latest"}'),
           ('P02', '2026-12-01', '{"leads": 3}')"""
    )
    su.execute(
        """insert into app.approach_stat (pid, objection_theme, approach_code, as_of, leads, enrolled, rate,
               rate_low, rate_high, gate_passed, example_exchange_ids)
           values ('P01', 'OBJ_C01', 'APP_C01', '2026-12-01', 40, 10, 0.25, 0.12, 0.38, true, %s),
                  ('P01', 'OBJ_C01', 'APP_C02', '2026-12-01', 12, 1, null, null, null, false, '{}'),
                  ('P01', 'OBJ_C02', 'APP_C09', '2026-11-30', 30, 3, 0.1, 0.02, 0.2, false, '{}')""",
        [EXAMPLE_EXCHANGES],
    )
    for lead_id in ("T-A1-001", "T-B1-001"):
        su.execute(
            """insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code, objection_theme,
                   lead_quote, advisor_reply_summary, advisor_turn, outcome, approach_code, before_sale,
                   lead_enrolled)
               values (%s, %s, %s, 'P01', 'OBJ_C01', 'Fixture lead quote', 'Fixture reply summary',
                       'Fixture advisor turn', 'advanced', 'APP_C01', true, false)""",
            [f"X-{lead_id}-1", lead_id, f"C-{lead_id}-1"],
        )
    su.execute(
        """insert into private.lead_item (item_id, lead_id, call_id, call_started_at, kind, category, quote,
               method, detail)
           values ('T-A1-002-q1', 'T-A1-002', 'C-T-A1-002-1', %s, 'question', null,
                   'Fixture question quote', 'fixture', '{"answered": false}')""",
        [datetime(2026, 11, 3, 10, 0, tzinfo=IST)],
    )
    su.execute(
        """insert into app.taxonomy_label (code, kind, label, description) values
           ('OBJ_C01', 'objection', 'Fixture objection one', null),
           ('APP_C01', 'approach', 'Fixture approach one', 'Fixture description'),
           ('PAIN_C01', 'pain', 'Fixture pain one', null)"""
    )


def restore_reference(conn: psycopg.Connection) -> None:
    """Program facts and playbook snippets back to the fixture state (one current and one draft
    of each), so tests that approve, retire or delete them start from the same rows."""
    conn.execute("delete from app.playbook_snippet")
    conn.execute("delete from app.program_fact")
    conn.execute(
        """insert into app.program_fact (fact_id, topic, text, valid_from, approved_by, approved_at, version)
           overriding system value values
           (%s, 'fee_plan', 'Fixture fact, current', now() - interval '1 day', 'fixture', now() - interval '1 day', 1),
           (%s, 'fee_plan', 'Fixture fact, draft', now() - interval '1 hour', null, null, 2)""",
        [FACT_CURRENT, FACT_DRAFT],
    )
    conn.execute(
        """insert into app.playbook_snippet (snippet_id, pid, trigger_kind, trigger_code, text, fact_ids,
               approved_by, approved_at, version, active)
           overriding system value values
           (%s, 'P01', 'objection', 'OBJ_C01', 'Fixture snippet, active', %s, 'fixture', now() - interval '1 day',
            1, true),
           (%s, 'P01', 'objection', 'OBJ_C01', 'Fixture snippet, draft', %s, null, null, 2, false)""",
        [SNIPPET_ACTIVE, [FACT_CURRENT], SNIPPET_DRAFT, [FACT_CURRENT]],
    )


def compute_scope(users, leads, person_ids, manager_of) -> dict[str, set[str]]:
    """Expected scope from the design rule, computed independently of the SQL."""
    scope: dict[str, set[str]] = {}
    for key, user in users.items():
        if user.role in ("leadership", "admin"):
            scope[key] = set(leads)
        elif user.role in ("pa", "manager"):
            scope[key] = {
                lead_id
                for lead_id, facts in leads.items()
                if facts["owner"] == key
                or (facts["owner"] is not None and manager_of.get(facts["owner"]) == key)
            }
        else:
            scope[key] = set()
    return scope
