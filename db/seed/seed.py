"""Fill a Persona Hub database with invented data for the dev environment.

Everything written here is synthetic: people are "Synthetic Advisor 014" and similar,
emails use the reserved .test domain unless --domain says otherwise, lead ids start with
SYN-, and every quote is an invented sentence that says it is synthetic.

    python db/seed/seed.py --database-url postgresql://... [--leads 2000] [--seed 7]
                           [--domain example.test] [--set-domain]

Run it with a role that owns or is a member of hub_api (the migration role). It refuses
to run when the database holds any lead that is not synthetic. Re-running replaces the
previous synthetic rows.

Besides the stored calls, many leads get synthetic dials that have no call row (private.lead_dial,
the dials that did not connect), drawn from a generator of their own so the rest of the data does
not change, and the dials are marked loaded (sync_state facts / dials), so the lead page lists
every dial and the Activity tab has one entry per day dialled.

Lead chat (when the database has it): a status row that says chat is on (the dev stack has no worker,
so it reads "not answering" two minutes later), a few finished synthetic turns on the leads of the
first five advisors, asked by those advisors' dev-stack accounts, and a week of the chat ledger.
Drawn from a generator of their own, so the rest of the data does not change.

Chat transcripts (when the database has the store): the analysed calls of those chat leads get a
synthetic transcript id and a stored compact transcript of invented lines (private.chat_tx_call,
through the store's own write helper), and the leads count as asked at their last turn. The flag
chat_transcripts is left as the migration set it (every part off). A generator of its own again.

Call list (when the database has it): some analysed calls carry a callback date the lead asked for
or a discount ask in their card (the trigger copies them into private.lead_signal), and the open
leads of the first two advisors are shaped so each group of today's list has a few rows: promises
due, a callback date, a CRM follow-up date, buying signals, new leads, leads going cold (one dialled
today without connecting), and one lead ticked "Called" today by that advisor's dev-stack account.
A generator of its own once more.

Pod teams (when the database has them): an invented pod mapping (pods named after the first six
managers, "Manager 01" to "Manager 06", plus the special pods "Leads", "Others" and "Left"), each
person's place in it (by PA name, one by a manual alias, some not placed), one name that matches
nobody, the mapping's health row (sync_state facts / pod_mapping), and leaders decided for four
pods and the three special pods, two left undecided. Teams still come from HR (the flag is set
back to "hr"); every person's stored team is filled for it. No random numbers, so nothing else
changes.

Formatted dates: the leads already have formatted dates from 1 to 120 days back; besides that, 13
leads (the highest ids not owned by the first two advisors and without chat turns, so the call
list and the chat stay as they were) get fixed ones relative to the seed day, so every bucket of
the Leads page's "Formatted date" filter has leads whatever the day: two in this month (its first
day and the seed day), one future-dated (seed day + 7), the first and last day of each of the three
months before, one in the month before those, and three with no formatted date. No random numbers.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import uuid
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

IST = timezone(timedelta(hours=5, minutes=30))
PREFIX = "SYN-"

PODS = ["Pod Alpha", "Pod Bravo", "Pod Charlie", "Pod Delta", "Pod Echo", "Pod Foxtrot"]
STATUSES = {
    "dcd": [("Discovery call done", "followup")],
    "fu": [("Follow up", "followup"), ("Follow up - callback", "followup")],
    "int": [("Interested - ready to enrol", "rte"), ("Interested - enrol later", "later"),
            ("Interested - follow up", "followup")],
    "ni": [("Not interested - price", "lost"), ("Not interested - timing", "lost"),
           ("Not interested - other", "lost")],
    "other": [("New", "new"), ("Junk", "archived"), ("Old inactive", "archived")],
}
BUCKET_WEIGHTS = {"dcd": 20, "fu": 25, "int": 15, "ni": 20, "other": 20}
DOMAINS = ["Synthetic domain: software", "Synthetic domain: data", "Synthetic domain: testing",
           "Synthetic domain: operations", "Synthetic domain: support"]
BANDS = ["0-2 years", "3-5 years", "6-9 years", "10+ years"]
CITIES = ["Sample City North", "Sample City South", "Sample City East", "Sample City West", "Sample Town"]
CHANNELS = ["Sample channel A", "Sample channel B", "Sample channel C"]
CHAT_QUESTIONS = [
    "What has this lead told us about their situation and goals?",
    "What did we promise this lead, and is anything overdue?",
    "What is holding this lead back from enrolling?",
    "How should I open the next call?",
]
CHAT_ANSWERS = [
    "Synthetic answer: on the first call the lead said the work feels repetitive and they want more depth.",
    "Synthetic answer: nothing is overdue in this synthetic record; the last call ended with a follow-up.",
    "Synthetic answer: the fee came up on the first call and has not been answered in full.",
    "Synthetic answer: start from the question they asked last time about the weekly schedule.",
]
# one compact transcript line per speaker turn: L the lead, A the advisor
TX_LINES = [
    "L Synthetic line: the work feels repetitive and I want more depth.",
    "A Synthetic line: what is stopping you from applying right now?",
    "L Synthetic line: mostly the weekday schedule and the fee.",
    "A Synthetic line: the weekend batch and the payment plan may help with both.",
    "L Synthetic line: I will check with my family and come back next week.",
    "A Synthetic line: I will send the brochure and call you after the weekend.",
]
COURSES = ["Sample course 1", "Sample course 2", "Sample course 3"]
PERSONAS = [f"P{i:02d}" for i in range(1, 11)]
GROUPS = ["PROV", "NCP", "LOG", "NMP"]
PAINS = ["PAIN_C01", "PAIN_C02", "PAIN_C03", "PAIN_C04", "PAIN_C05"]
MOTIVATIONS = ["MOT_C01", "MOT_C02", "MOT_C03"]
OBJECTIONS = ["OBJ_C01", "OBJ_C02", "OBJ_C03", "OBJ_C04", "OBJ_C05"]
APPROACHES = ["APP_C01", "APP_C02", "APP_C03"]
QUOTES = {
    "pain": [
        "Synthetic quote: my current work feels repetitive and I want more depth.",
        "Synthetic quote: I keep getting stuck at the same interview round.",
        "Synthetic quote: my team changed and I am not sure where I fit now.",
    ],
    "motivation": [
        "Synthetic quote: I would like a role with more structured learning.",
        "Synthetic quote: I want to be ready for a bigger move next year.",
    ],
    "objection": [
        "Synthetic quote: the fee feels high for me right now.",
        "Synthetic quote: I am not sure I can find the time each week.",
        "Synthetic quote: I need to talk to my family before deciding.",
    ],
    "question": ["Synthetic quote: how long does the programme run?"],
}
SITUATIONS = [
    "Synthetic situation: works in support and wants a move into a build role.",
    "Synthetic situation: between jobs and preparing for interviews.",
    "Synthetic situation: in a stable role but feels the work has stopped growing.",
]
STORY_LINES = [
    "Synthetic story: on the first call the lead mostly asked how the course is structured.",
    "Synthetic story: by the second call they said the fee was the main question at home.",
    "Synthetic story: they were waiting on a manager's answer about study time.",
    "Synthetic story: the lead became more specific about the role they want next.",
    "Synthetic story: they compared weekend and weekday batches.",
]
STORY_CHANGES = [
    "Synthetic change: now asking about the payment plan.",
    "Synthetic change: family has agreed; timing is the open point.",
    "Synthetic change: moved from browsing to comparing batches.",
]
FACTS = [
    ("fee_plan", "Synthetic fact: the fee can be paid in monthly instalments."),
    ("batch_start", "Synthetic fact: new batches start on the first Monday of each month."),
    ("weekly_hours", "Synthetic fact: the course expects about eight hours of study a week."),
]
PROMISES = ["Send the synthetic brochure", "Share a sample schedule", "Call back after the weekend",
            "Send the payment plan outline"]


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", default=os.environ.get("HUB_SEED_DATABASE_URL"))
    parser.add_argument("--leads", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--domain", default="example.test")
    parser.add_argument("--set-domain", action="store_true",
                        help="also set the allowed sign-in domain to --domain")
    args = parser.parse_args(argv)
    if not args.database_url:
        parser.error("--database-url (or HUB_SEED_DATABASE_URL) is required")
    if not 1 <= args.leads <= 50000:
        parser.error("--leads must be 1 to 50000")
    return args


def guard(conn: psycopg.Connection) -> None:
    real = conn.execute("select count(*) from private.lead where lead_id not like %s", [PREFIX + "%"]).fetchone()[0]
    if real:
        raise SystemExit(f"refusing to seed: the database holds {real} leads that are not synthetic")


def clear(conn: psycopg.Connection, domain: str) -> None:
    if conn.execute("select to_regclass('private.pod_leader') is not null").fetchone()[0]:
        # pod decisions and the mapping name synthetic people; teams go back to HR reporting lines
        synthetic = "select person_id from private.person where email like %s"
        conn.execute(f"delete from private.pod_leader where leader_person_id in ({synthetic}) or decided_by like %s",
                     ["synthetic.%@" + domain, "synthetic.%@" + domain])
        conn.execute(f"delete from private.pod_member where person_id in ({synthetic}) or pa_key like 'synth%%'",
                     ["synthetic.%@" + domain])
        conn.execute(f"update private.person set team_manager_id = null where team_manager_id in ({synthetic})",
                     ["synthetic.%@" + domain])
        conn.execute("""update private.app_flag set value = '"hr"', updated_at = now() where name = 'team_source'""")
        conn.execute("delete from private.app_flag where name = 'team_apply'")
    conn.execute("delete from private.lead where lead_id like %s", [PREFIX + "%"])
    conn.execute("delete from private.india_lead_id where lead_id like %s", [PREFIX + "%"])
    conn.execute("delete from private.leadership_allowlist where email like %s", ["synthetic.%@" + domain])
    conn.execute("delete from private.admin_email where email like %s", ["synthetic.%@" + domain])
    conn.execute("delete from private.owner_alias where alias like 'Synthetic %'")
    conn.execute("delete from private.app_user where email like %s", ["synthetic.%@" + domain])
    conn.execute("delete from private.person where email like %s", ["synthetic.%@" + domain])
    conn.execute("delete from private.sync_run where error = 'synthetic'")
    conn.execute("delete from app.persona where name like 'Synthetic persona %'")  # cascades stats, snippets
    conn.execute("delete from app.playbook_snippet where text like 'Synthetic %'")
    conn.execute("delete from app.program_fact where text like 'Synthetic %'")
    conn.execute("delete from app.taxonomy_label where label like 'Synthetic %'")
    conn.execute("delete from private.analysis_job where call_id like 'C-SYN-%'")
    conn.execute("delete from private.transcript_seen where call_id like 'C-SYN-%'")
    conn.execute("delete from private.sync_state where detail ->> 'synthetic' = 'true'")
    if conn.execute("select to_regclass('private.chat_request') is not null").fetchone()[0]:
        # chat turns go with their synthetic leads; the ledgers hold no lead id, and the guard has
        # already refused a database with any real lead, so they are cleared whole
        conn.execute("delete from private.chat_usage")
        conn.execute("delete from private.chat_user_day")


def seed(conn: psycopg.Connection, n_leads: int, rnd: random.Random, domain: str) -> dict[str, int]:
    def email(kind: str, n: int) -> str:
        return f"synthetic.{kind}{n:03d}@{domain}"

    today = datetime.now(IST).date()

    # People: managers, advisors, leadership (allowlist), one admin.
    people: list[dict] = []
    for m in range(1, 13):
        people.append({"email": email("manager", m), "name": f"Synthetic Manager {m:02d}", "level": "L4",
                       "role_hr": "Manager", "pod": PODS[(m - 1) % len(PODS)], "manager_email": None,
                       "active": True})
    for p in range(1, 61):
        manager = None if p in (59, 60) else email("manager", (p - 1) % 12 + 1)
        people.append({"email": email("advisor", p), "name": f"Synthetic Advisor {p:03d}", "level": "L2",
                       "role_hr": "IC", "pod": PODS[(p - 1) % 12 % len(PODS)], "manager_email": manager,
                       "active": p != 58})
    ids: dict[str, int] = {}
    for person in people:
        row = conn.execute(
            """insert into private.person (email, name, pa_name, manager_email, level, role_hr, pod, is_active)
               values (%s, %s, %s, %s, %s, %s, %s, %s) returning person_id""",
            [person["email"], person["name"], person["name"], person["manager_email"], person["level"],
             person["role_hr"], person["pod"], person["active"]],
        ).fetchone()
        ids[person["email"]] = row[0]
        conn.execute(
            "insert into private.owner_alias (alias, person_id, source) values (%s, %s, 'hr_name')",
            [person["name"], row[0]],
        )
    for n in range(1, 4):
        conn.execute("insert into private.leadership_allowlist (email, added_by, note) values (%s, 'seed', %s)",
                     [email("leader", n), "Synthetic leadership account"])
    conn.execute("insert into private.admin_email (email, note) values (%s, 'Synthetic admin')", [email("admin", 1)])

    for i, pid in enumerate(PERSONAS, start=1):
        conn.execute(
            """insert into app.persona (pid, name, one_liner, rule, discovery_questions, how_to_sell, tier,
                   portrait, confirm_by_asking, mix_up_note)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict (pid) do nothing""",
            [pid, f"Synthetic persona {i:02d}", f"Synthetic one-line description {i:02d}",
             f"Synthetic placement rule {i:02d}", Jsonb([f"Synthetic question {i}a", f"Synthetic question {i}b"]),
             Jsonb([f"Synthetic selling note {i}"]), "core" if i <= 6 else "emerging",
             f"Synthetic portrait {i:02d}", f"Synthetic confirming question {i:02d}",
             f"Synthetic note on telling it apart {i:02d}"],
        )
    for i, pid in enumerate(PERSONAS):
        conn.execute("update app.persona set mix_up_with = %s where pid = %s and name like 'Synthetic persona %%'",
                     [PERSONAS[(i + 1) % len(PERSONAS)], pid])

    advisors = [p for p in people if p["level"] == "L2"]
    managers = [p for p in people if p["level"] == "L4"]
    manager_of = {p["email"]: p["manager_email"] for p in people}

    leads, personas, insights, items, calls, analyses, events, promises, exchanges = ([] for _ in range(9))
    # dials without a call row: their own generator, so every other synthetic row stays as it was
    drnd = random.Random(f"dials-{n_leads}")
    dials: list[tuple] = []
    advisor_ids = [ids[p["email"]] for p in advisors]
    stories = {"fresh": 0, "stale": 0}
    buckets = list(BUCKET_WEIGHTS)
    weights = list(BUCKET_WEIGHTS.values())
    for n in range(1, n_leads + 1):
        lead_id = f"{PREFIX}{n:06d}"
        roll = rnd.random()
        if roll < 0.04:
            owner, owner_raw = None, f"Synthetic Unmatched Owner {rnd.randint(1, 5)}"
        elif roll < 0.05:
            owner = rnd.choice(managers)["email"]
            owner_raw = next(p["name"] for p in people if p["email"] == owner)
        else:
            owner = rnd.choice(advisors)["email"]
            owner_raw = next(p["name"] for p in people if p["email"] == owner)
        owner_id = ids.get(owner) if owner else None
        manager_email = manager_of.get(owner) if owner else None
        manager_id = ids.get(manager_email) if manager_email else None
        pod = next((p["pod"] for p in people if p["email"] == owner), None) if owner else None

        bucket = rnd.choices(buckets, weights)[0]
        status, stage = rnd.choice(STATUSES[bucket])
        enrolled = bucket == "int" and rnd.random() < 0.15
        if enrolled:
            stage = "enrolled"
        entry = today - timedelta(days=rnd.randint(1, 120))
        n_calls = 0 if bucket == "other" and rnd.random() < 0.5 else rnd.randint(1, 6)
        call_days = [entry + timedelta(days=rnd.randint(0, max(0, (today - entry).days - 1))) for _ in range(n_calls)]
        call_times = sorted(
            datetime.combine(day, datetime.min.time(), IST)
            + timedelta(hours=rnd.randint(10, 19), minutes=rnd.randint(0, 59))
            for day in call_days
        )
        connected_flags = [rnd.random() < 0.6 for _ in call_times]
        connected_times = [t for t, c in zip(call_times, connected_flags, strict=True) if c]
        n_dials = 0
        if drnd.random() < 0.85:
            n_dials = drnd.randint(18, 45) if drnd.random() < 0.15 else drnd.randint(0, 12)
        if n_dials:
            span = max(1, (today - entry).days)
            packed = sorted(
                (datetime.combine(entry + timedelta(days=drnd.randint(0, span - 1)), datetime.min.time(), IST)
                 + timedelta(hours=drnd.randint(9, 20), minutes=drnd.randint(0, 59), seconds=drnd.randint(0, 59)),
                 0 if drnd.random() < 0.6 else drnd.randint(1, 50) * 1000,
                 None if drnd.random() < 0.1 else (owner_id if owner_id and drnd.random() < 0.8
                                                   else drnd.choice(advisor_ids)))
                for _ in range(n_dials))
            packed.sort(key=lambda d: (d[0], d[1], -1 if d[2] is None else d[2]))
            dials.append((lead_id, packed[0][0], packed[-1][0], [d[0] for d in packed], [d[1] for d in packed],
                          [d[2] for d in packed]))
        leads.append((
            lead_id, f"00Q{n:015d}", owner_raw, owner_id, manager_id, pod, status, bucket, stage, entry,
            entry + timedelta(days=rnd.randint(5, 40)) if enrolled else None, enrolled, rnd.random() < 0.03,
            n_calls + n_dials, len(connected_times), call_times[0] if call_times else None,
            call_times[-1] if call_times else None, connected_times[-1] if connected_times else None,
            today + timedelta(days=rnd.randint(-3, 5)) if bucket == "fu" and rnd.random() < 0.3 else None,
            today + timedelta(days=rnd.randint(1, 30)) if stage == "later" else None,
            rnd.choice(DOMAINS), rnd.choice(BANDS), rnd.choice(CITIES), rnd.choice(CHANNELS), rnd.choice(COURSES),
        ))

        analysed = n_calls > 0 and rnd.random() < 0.7
        if analysed:
            code = rnd.choice(PERSONAS) if rnd.random() < 0.8 else rnd.choice(GROUPS)
            personas.append((lead_id, code, rnd.choice(PERSONAS) if code in GROUPS else None,
                             Jsonb({"anchor": rnd.choice(PAINS), "how": "synthetic"}), call_times[0], "synthetic_v1",
                             "synthetic-rules-1"))
            pain = rnd.choice(QUOTES["pain"])
            objection = rnd.choice(QUOTES["objection"])
            card = {"summary": f"Synthetic summary for {lead_id}: lead weighing a course against current work.",
                    "situation": rnd.choice(SITUATIONS),
                    "pains": [{"category": rnd.choice(PAINS), "quote": pain}],
                    "objections": [{"category": rnd.choice(OBJECTIONS), "quote": objection}]}
            story_roll = rnd.random()
            if n_calls >= 2 and story_roll < 0.7:
                stale = story_roll >= 0.5
                covered = n_calls - 1 if stale else n_calls
                card["story"] = {
                    "text": " ".join(rnd.sample(STORY_LINES, 3))[:600],
                    "what_changed": rnd.choice(STORY_CHANGES) if rnd.random() < 0.7 else None,
                    "as_of_call_id": f"C-{lead_id}-{covered}",
                    "as_of_call_at": call_times[covered - 1].isoformat(),
                    "calls_covered": covered,
                    "model": "synthetic-model",
                    "stale": stale,
                }
                stories["stale" if stale else "fresh"] += 1
            insights.append((
                lead_id,
                Jsonb(card),
                Jsonb({"anchor": rnd.choice(PAINS)}), "synthetic-model", "synthetic-prompt-1", "synthetic-tax-1",
                "synthetic-rules-1", [f"C-{lead_id}-{k}" for k in range(1, n_calls + 1)], call_times[-1],
            ))
            for k, kind in enumerate(["pain", "motivation", "objection", "objection", "question"], start=1):
                if kind == "objection" and k == 4 and rnd.random() < 0.5:
                    continue
                category = {"pain": rnd.choice(PAINS), "motivation": rnd.choice(MOTIVATIONS),
                            "objection": rnd.choice(OBJECTIONS), "question": "QST_C01"}[kind]
                detail = Jsonb({"answered": rnd.random() < 0.6} if kind == "question" else {})
                items.append((f"{lead_id}-i{k}", lead_id, f"C-{lead_id}-1", call_times[0], kind, category,
                              rnd.choice(QUOTES[kind]), rnd.randint(1, 30), k <= 2, "synthetic_v1", False, detail))
            exchanges.append((
                f"{lead_id}-x1", lead_id, f"C-{lead_id}-1", code, rnd.choice(OBJECTIONS), objection,
                "Synthetic reply summary: advisor explained the payment plan.",
                "Synthetic advisor turn: we can look at a plan that fits your month.",
                rnd.choice(["advanced", "pushback", "neutral", "unanswered"]), rnd.choice(APPROACHES), True, enrolled,
            ))

        for k, started in enumerate(call_times, start=1):
            call_id = f"C-{lead_id}-{k}"
            connected = connected_flags[k - 1]
            state = "ready" if analysed and connected else ("logged" if k == n_calls else "no_transcript")
            calls.append((call_id, lead_id, owner_id, started, rnd.randint(30, 2400) * 1000, connected,
                          connected and rnd.random() < 0.7, state, k))
            if state == "ready":
                analyses.append((call_id, 1, lead_id,
                                 Jsonb({"summary": f"Synthetic call summary {k} for {lead_id}."}),
                                 Jsonb({"seen": started.isoformat()}), Jsonb({"quote_pass_rate": 1.0})))
            events.append(("transcript" if connected else "salesforce", f"EV-{call_id}", lead_id, started,
                           "call_logged", owner_id, "Synthetic call logged", Jsonb({"connected": connected})))
        if n_calls:
            events.append(("salesforce", f"EV-{lead_id}-status", lead_id, call_times[-1] + timedelta(minutes=5),
                           "status_change", owner_id, f"Synthetic status change to {status}", Jsonb({})))
            if bucket in ("dcd", "fu", "int") and not enrolled and rnd.random() < 0.35:
                made_on = call_times[-1].date()
                stated = rnd.random() < 0.4
                promises.append((lead_id, f"pk-{lead_id}-1", rnd.choice(["advisor", "lead"]), rnd.choice(PROMISES),
                                 "Synthetic quote: I will send that over shortly.", f"C-{lead_id}-{n_calls}", n_calls,
                                 rnd.randint(1, 30), made_on,
                                 made_on + timedelta(days=rnd.randint(1, 5)) if stated else None,
                                 "stated" if stated else "default_2_working_days"))

    analyses = add_call_signals(analyses, n_leads)
    with conn.cursor() as cur:
        copy_rows(cur, "private.lead", (
            "lead_id", "sf_record_id", "owner_name_raw", "owner_person_id", "manager_person_id", "pod", "lead_status",
            "status_bucket", "stage", "entry_date", "sale_date", "enrolled", "prior_customer", "n_attempts",
            "n_connected", "first_attempt_at", "last_attempt_at", "last_connected_at", "followup_on", "recontact_on",
            "role_domain", "experience_band", "city", "channel", "course"), leads)
        copy_rows(cur, "private.india_lead_id", ("lead_id", "in_working_set"), [(row[0], True) for row in leads])
        cur.executemany(
            """insert into private.lead_persona (lead_id, persona_code, persona_suggested, placement, qualified_at,
                   method, rules_version) values (%s, %s, %s, %s, %s, %s, %s)""", personas)
        cur.executemany(
            """insert into private.lead_insight (lead_id, card, placement, model, prompt_version, taxonomy_version,
                   rules_version, source_calls, analysed_through) values (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            insights)
        copy_rows(cur, "private.lead_item", (
            "item_id", "lead_id", "call_id", "call_started_at", "kind", "category", "quote", "minute", "is_primary",
            "method", "provisional", "detail"), items)
        copy_rows(cur, "private.call", (
            "call_id", "lead_id", "pa_person_id", "started_at", "duration_ms", "connected", "connected_3min",
            "analysis_state", "call_no"), calls)
        # a database migrated only up to an earlier migration (the read tests) has no dials table
        has_dials = cur.execute("select to_regclass('private.lead_dial') is not null").fetchone()[0]
        if not has_dials:
            dials = []
        cur.executemany(
            """insert into private.lead_dial (lead_id, first_at, last_at, dialled_at, duration_ms, pa_person_ids)
               values (%s, %s, %s, %s::timestamptz[], %s::integer[], %s::integer[])""", dials)
        cur.executemany(
            """insert into private.call_analysis (call_id, version, lead_id, card, timings, checks)
               values (%s, %s, %s, %s, %s, %s)""", analyses)
        cur.executemany(
            """insert into private.activity_event (source, source_id, lead_id, occurred_at, kind, actor_person_id,
                   title, detail) values (%s, %s, %s, %s, %s, %s, %s, %s)""", events)
        cur.executemany(
            """insert into private.promise (lead_id, promise_key, made_by, what, quote, call_id, call_no, minute,
                   made_on, due_on, due_source) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""", promises)
        cur.executemany(
            """insert into private.objection_exchange (exchange_id, lead_id, call_id, persona_code, objection_theme,
                   lead_quote, advisor_reply_summary, advisor_turn, outcome, approach_code, before_sale,
                   lead_enrolled) values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""", exchanges)

    conn.execute(
        """insert into private.sync_run (lane, started_at, finished_at, status, rows, error)
           values ('facts', now() - interval '20 minutes', now() - interval '15 minutes', 'ok', %s, 'synthetic')""",
        [Jsonb({"leads": len(leads)})],
    )
    if has_dials:
        kept_from = datetime.combine(today - timedelta(days=183), datetime.min.time(), IST)
        conn.execute(
            """insert into private.sync_state (lane, source, detail) values ('facts', 'dials', %s)
               on conflict (lane, source) do update set detail = excluded.detail, updated_at = now()""",
            [Jsonb({"loaded": True, "kept_from": kept_from.isoformat(), "keep_days": 183, "synthetic": "true"})],
        )
    reference = seed_reference(conn, rnd, today, leads, personas, exchanges, calls)
    reference.update(seed_chat(conn, n_leads, today, leads, insights, calls, ids, domain))
    reference.update(seed_pods(conn, people, ids, domain))
    reference.update(seed_call_list(conn, n_leads, today, ids, domain))
    reference.update(seed_entry_dates(conn, today, ids, domain))
    return {"people": len(people), "leads": len(leads), "calls": len(calls), "dials": sum(len(d[3]) for d in dials),
            "items": len(items),
            "promises": len(promises), "events": len(events), "insights": len(insights),
            "stories": stories["fresh"], "stale_stories": stories["stale"], **reference}


def month_start(day, back: int):
    """The first day of the calendar month `back` months before the month of `day`."""
    months = day.year * 12 + day.month - 1 - back
    return day.replace(year=months // 12, month=months % 12 + 1, day=1)


def seed_entry_dates(conn, today, ids, domain) -> dict[str, int]:
    """Fixed formatted dates on 13 leads, so every "Formatted date" bucket (M0, M-1, M-2, M-3 and
    older, no date) has leads whatever the seed day; see the module docstring."""
    dates = [month_start(today, 0), today, today + timedelta(days=7)]
    for back in (1, 2, 3):
        dates += [month_start(today, back), month_start(today, back - 1) - timedelta(days=1)]
    dates += [month_start(today, 4) + timedelta(days=14), None, None, None]
    keep = [ids[f"synthetic.advisor{n:03d}@{domain}"] for n in (1, 2)]
    query = """select l.lead_id from private.lead l
                where l.lead_id like %s and coalesce(l.owner_person_id, 0) <> all (%s)
                order by l.lead_id desc limit %s"""
    if conn.execute("select to_regclass('private.chat_request') is not null").fetchone()[0]:
        query = """select l.lead_id from private.lead l
                    where l.lead_id like %s and coalesce(l.owner_person_id, 0) <> all (%s)
                      and not exists (select 1 from private.chat_request r where r.lead_id = l.lead_id)
                    order by l.lead_id desc limit %s"""
    leads = [r[0] for r in conn.execute(query, [PREFIX + "%", keep, len(dates)]).fetchall()]
    for lead_id, day in zip(leads, dates, strict=False):
        conn.execute("update private.lead set entry_date = %s where lead_id = %s", [day, lead_id])
    return {"entry_date_leads": len(leads)}


def devstack_user_id(email: str) -> uuid.UUID:
    """The user id the dev stack's sign-in gives an email (tools/devstack/gateway.py)."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"persona-hub-devstack/{email}")


def seed_chat(conn, n_leads, today, leads, insights, calls, ids, domain) -> dict[str, int]:
    """Synthetic lead-chat rows: the status row, finished turns and a week of the ledger."""
    if not conn.execute("select to_regclass('private.chat_request') is not null").fetchone()[0]:
        return {"chat_turns": 0, "chat_usage_days": 0}
    crnd = random.Random(f"chat-{n_leads}")
    conn.execute(
        """insert into private.sync_state (lane, source, detail) values ('analysis', 'chat', %s)
           on conflict (lane, source) do update set detail = excluded.detail, updated_at = now()""",
        [Jsonb({"on": True, "open": True, "reason": None, "until": None, "work_start": "08:00", "work_stop": "22:00",
                "last_claim_at": "21:57", "day_max": 100, "user_day_max": 20, "queue_max": 20, "keep_days": 30,
                "beat_at": datetime.now(IST).isoformat(), "synthetic": "true"})],
    )
    analysed = {row[0] for row in insights}
    calls_of: dict[str, list[tuple]] = {}
    for call in calls:
        calls_of.setdefault(call[1], []).append(call)
    turns = 0
    last_asked: dict[str, datetime] = {}
    for n in range(1, 6):
        email = f"synthetic.advisor{n:03d}@{domain}"
        owner_id = ids.get(email)
        user_id = devstack_user_id(email)
        own = [row[0] for row in leads if row[3] == owner_id and row[0] in analysed and calls_of.get(row[0])][:2]
        for lead_id in own:
            for _ in range(crnd.randint(1, 3)):
                asked = datetime.combine(today - timedelta(days=crnd.randint(0, 10)), datetime.min.time(), IST) \
                    + timedelta(hours=crnd.randint(9, 20), minutes=crnd.randint(0, 59))
                last_asked[lead_id] = max(last_asked.get(lead_id, asked), asked)
                call_id, _lead, _owner, started, *_rest = calls_of[lead_id][0]
                q = crnd.randrange(len(CHAT_QUESTIONS))
                failed = crnd.random() < 0.15
                answer = None if failed else {
                    "text": CHAT_ANSWERS[q], "not_in_record": False,
                    "citations": [{"ref": "C1", "kind": "call", "label": f"Call 1, {started:%d %b}",
                                   "call_id": call_id, "call_no": 1, "call_started_at": started.isoformat(),
                                   "why": "Synthetic: where it was said"}],
                    "what_worked": None, "next_steps": ["Synthetic next step: confirm the weekly schedule."],
                    "coverage": "partial", "confidence": "medium", "model": "synthetic-model",
                    "prompt_version": "synthetic-chat-1", "written_at": (asked + timedelta(seconds=30)).isoformat()}
                conn.execute(
                    """insert into private.chat_request (user_id, lead_id, client_key, asked_at, question,
                           question_masked, state, progress, progress_at, started_at, finished_at, attempts, answer,
                           fail_reason, run)
                       values (%s, %s, %s, %s, %s, true, %s, 'finished', %s, %s, %s, 1, %s, %s, %s)""",
                    [user_id, lead_id, uuid.UUID(int=crnd.getrandbits(128)), asked, CHAT_QUESTIONS[q],
                     "failed" if failed else "done", asked + timedelta(seconds=30), asked + timedelta(seconds=2),
                     asked + timedelta(seconds=30), None if failed else Jsonb(answer),
                     "timeout" if failed else None,
                     Jsonb({"model": "synthetic-model", "prompt_version": "synthetic-chat-1", "seconds": 28.0,
                            "ran_model": True})],
                )
                turns += 1
        conn.execute(
            """insert into private.chat_user_day (user_id, day, asked, ran) values (%s, %s, %s, %s)
               on conflict (user_id, day) do nothing""", [user_id, today, len(own), len(own)])
    for d in range(7):
        ran = crnd.randint(5, 40)
        conn.execute(
            """insert into private.chat_usage (day, asked, ran, failed, expired, refused, input_tokens,
                   cached_input_tokens, output_tokens, reasoning_tokens, seconds)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [today - timedelta(days=d), ran + crnd.randint(0, 5), ran, crnd.randint(0, 3), crnd.randint(0, 2),
             crnd.randint(0, 4), ran * 7000, ran * 1500, ran * 500, ran * 800, ran * 30.0])
    return {"chat_turns": turns, "chat_usage_days": 7,
            "chat_tx_calls": seed_chat_transcripts(conn, n_leads, calls_of, last_asked)}


def seed_chat_transcripts(conn, n_leads, calls_of, last_asked) -> int:
    """Stored compact transcripts of invented lines for the analysed calls of the chat leads."""
    if not conn.execute("select to_regclass('private.chat_tx_call') is not null").fetchone()[0]:
        return 0
    trnd = random.Random(f"chat-tx-{n_leads}")
    stored = 0
    for lead_id in sorted(last_asked):
        for call_id, _lead, _owner, _started, _ms, _connected, _c3, state, _k in calls_of[lead_id]:
            if state != "ready":
                continue
            conn.execute("update private.call set transcript_id = %s where call_id = %s and transcript_id is null",
                         [f"T-{call_id}", call_id])
            transcript_id = conn.execute("select transcript_id from private.call where call_id = %s",
                                         [call_id]).fetchone()[0]
            first = trnd.randrange(len(TX_LINES))
            lines = [TX_LINES[(first + i) % len(TX_LINES)] for i in range(trnd.randint(4, len(TX_LINES)))]
            starts, pos = [], 0
            for i, line in enumerate(lines):
                if i % 2 == 0:
                    starts.append(pos)
                pos += len(line) + 1
            out = conn.execute(
                "select private.chat_tx_store_call(%s, %s, 'analysis')",
                [lead_id, Jsonb({"call_id": call_id, "transcript_id": transcript_id, "body": "\n".join(lines),
                                 "starts": starts, "at_s": [i * 90 for i in range(len(starts))], "turns": len(lines),
                                 "masker": "m1"})]).fetchone()[0]
            stored += out["result"] == "stored"
        conn.execute("update private.chat_tx_lead set last_used_at = %s where lead_id = %s",
                     [last_asked[lead_id], lead_id])
    return stored


def add_call_signals(analyses: list[tuple], n_leads: int) -> list[tuple]:
    """Some analysed calls get the two signals the call list reads from a call's card: a callback date
    the lead asked for (a few days after the call) and a discount ask. A generator of their own."""
    srnd = random.Random(f"call-signals-{n_leads}")
    out = []
    for call_id, version, lead_id, card, timings, checks in analyses:
        body = dict(card.obj)
        started = datetime.fromisoformat(timings.obj["seen"])
        if srnd.random() < 0.25:
            body["next_step"] = {"what": "Synthetic next step: call back to confirm the batch.",
                                 "quote": "Synthetic quote: call me later this week.", "minute": 20.0,
                                 "callback_on": (started.date() + timedelta(days=srnd.randint(1, 6))).isoformat()}
        if srnd.random() < 0.15:
            body["price"] = {"quoted": None, "monthly_emi": None, "discounts": [],
                             "discount_asks": [{"quote": "Synthetic quote: is there any discount?", "minute": 25.0}]}
        out.append((call_id, version, lead_id, Jsonb(body), timings, checks))
    return out


def seed_call_list(conn, n_leads, today, ids, domain) -> dict[str, int]:
    """Today's call list for the first two advisors: their open leads, in lead id order, shaped one
    per role so each group of the list has rows, and one lead ticked "Called" today by the advisor's
    dev-stack account (plus an old tick the nightly prune would remove)."""
    if not conn.execute("select to_regclass('private.call_list_done') is not null").fetchone()[0]:
        return {"call_list_leads": 0, "call_list_ticks": 0, "call_signals": 0}
    now = datetime.now(IST)
    tried = now - timedelta(minutes=20)
    if tried.date() != today:
        tried = now

    def at(days_ago: int, hour: int) -> datetime:
        return datetime.combine(today - timedelta(days=days_ago), datetime.min.time(), IST) + timedelta(hours=hour)

    def new_call(lead_id: str, owner: int, started: datetime, card: dict) -> None:
        call_no = conn.execute("select coalesce(max(call_no), 0) + 1 from private.call where lead_id = %s",
                               [lead_id]).fetchone()[0]
        call_id = f"C-{lead_id}-cl{call_no}"
        conn.execute(
            """insert into private.call (call_id, lead_id, pa_person_id, started_at, duration_ms, connected,
                   connected_3min, analysis_state, call_no) values (%s, %s, %s, %s, 900000, true, true, 'ready', %s)""",
            [call_id, lead_id, owner, started, call_no])
        conn.execute(
            """insert into private.call_analysis (call_id, version, lead_id, card, timings, checks)
               values (%s, 1, %s, %s, %s, %s)""",
            [call_id, lead_id, Jsonb({"summary": f"Synthetic call summary for {lead_id}.", **card}),
             Jsonb({"seen": started.isoformat()}), Jsonb({"quote_pass_rate": 1.0})])
        conn.execute(
            """update private.lead set last_connected_at = %s, last_attempt_at = greatest(last_attempt_at, %s),
                   n_attempts = n_attempts + 1, n_connected = n_connected + 1 where lead_id = %s""",
            [started, started, lead_id])

    def quiet(lead_id: str, connected: datetime, attempted: datetime | None = None) -> None:
        conn.execute("update private.lead set last_connected_at = %s, last_attempt_at = %s where lead_id = %s",
                     [connected, attempted or connected, lead_id])

    def shape(role: int, lead: str, owner: int) -> None:
        if role == 0:  # the advisor's promise, overdue
            conn.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, quote, made_on, due_on,
                       due_source) values (%s, %s, 'advisor', %s, 'Synthetic quote: I will send it today.', %s, %s,
                       'stated')""",
                [lead, f"pk-{lead}-cl", PROMISES[0], today - timedelta(days=4), today - timedelta(days=1)])
        elif role == 1:  # the lead's promise, due today
            conn.execute(
                """insert into private.promise (lead_id, promise_key, made_by, what, quote, made_on, due_on,
                       due_source) values (%s, %s, 'lead', 'Synthetic: decide after a talk at home',
                       'Synthetic quote: let me decide by then.', %s, %s, 'stated')""",
                [lead, f"pk-{lead}-cl", today - timedelta(days=3), today])
        elif role == 2:  # asked to be called back today
            new_call(lead, owner, at(2, 11), {"next_step": {
                "what": "Synthetic next step: call back.", "quote": "Synthetic quote: call me back then.",
                "minute": 12.0, "callback_on": today.isoformat()}})
        elif role == 3:  # CRM follow-up date yesterday
            conn.execute("update private.lead set followup_on = %s where lead_id = %s",
                         [today - timedelta(days=1), lead])
        elif role == 4:  # ready to enrol
            conn.execute("update private.lead set stage = 'rte' where lead_id = %s", [lead])
        elif role == 5:  # a discount asked for yesterday
            new_call(lead, owner, at(1, 16), {"price": {"discount_asks": [
                {"quote": "Synthetic quote: is there any discount?", "minute": 25.0}]}})
        elif role == 6:
            quiet(lead, at(4, 15))
        elif role == 7:
            quiet(lead, at(9, 12))
        elif role == 8:  # going cold, dialled today without connecting
            quiet(lead, at(5, 11), tried)
        else:  # going cold; ticked "Called" below
            quiet(lead, at(6, 17))

    roles = 10
    shaped = ticks = 0
    for n in (1, 2):
        email = f"synthetic.advisor{n:03d}@{domain}"
        owner = ids[email]
        pool = [r[0] for r in conn.execute(
            """select l.lead_id from private.lead l
                where l.owner_person_id = %s and l.lead_id like %s and l.status_bucket in ('dcd', 'fu', 'int')
                  and not l.enrolled and l.stage in ('new', 'followup')
                  and exists (select 1 from private.call c where c.lead_id = l.lead_id)
                order by l.lead_id""", [owner, PREFIX + "%"]).fetchall()]
        spare = [r[0] for r in conn.execute(
            """select l.lead_id from private.lead l
                where l.owner_person_id = %s and l.lead_id like %s and not l.enrolled
                  and not exists (select 1 from private.call c where c.lead_id = l.lead_id)
                order by l.lead_id limit 2""", [owner, PREFIX + "%"]).fetchall()]
        # one group after another first, so even an advisor with few open leads gets several groups
        for role, lead_id in zip((0, 2, 4, 6, 1, 3, 5, 7, 8, 9), pool[:roles], strict=False):
            shape(role, lead_id, owner)
            shaped += 1
        if len(pool) >= roles:  # the last shaped lead is ticked "Called" today, and once 9 days ago
            user_id = devstack_user_id(email)
            for days_ago in (0, 9):
                conn.execute("insert into private.call_list_done (user_id, lead_id, day, done_at) "
                             "values (%s, %s, %s, %s)",
                             [user_id, pool[roles - 1], today - timedelta(days=days_ago), now])
                ticks += 1
        for k, lead_id in enumerate(spare):  # never dialled
            conn.execute(
                """update private.lead set status_bucket = 'dcd', lead_status = %s, stage = 'new', n_attempts = 0,
                       n_connected = 0, first_attempt_at = null, last_attempt_at = null, last_connected_at = null,
                       entry_date = %s where lead_id = %s""",
                [STATUSES["dcd"][0][0], today - timedelta(days=k + 1), lead_id])
            conn.execute("delete from private.lead_dial where lead_id = %s", [lead_id])
            shaped += 1
    signals = conn.execute(
        "select count(*) from private.lead_signal where callback_on is not null or discount_ask").fetchone()[0]
    return {"call_list_leads": shaped, "call_list_ticks": ticks, "call_signals": signals}


POD_LABELS = [f"Manager {m:02d}" for m in range(1, 7)]
MANAGERS_POD, OTHERS_POD, LEFT_POD = "Leads", "Others", "Left"


def seed_pods(conn, people, ids, domain) -> dict[str, int]:
    """Invented pod mapping, places and leader decisions; teams stay on HR."""
    if not conn.execute("select to_regclass('private.pod_leader') is not null").fetchone()[0]:
        return {"pod_members": 0, "pod_decisions": 0}
    members: list[tuple[str, str, str | None, str | None]] = []  # spelling, pod, person email, how placed
    for person in people:
        name, email = person["name"], person["email"]
        if person["level"] == "L4":
            members.append((name, MANAGERS_POD, email, "pa_name"))
            continue
        p = int(email.split("advisor")[1].split("@")[0])
        if p <= 50:
            members.append((name, POD_LABELS[(p - 1) % 6], email, "pa_name"))
        elif p == 54:
            members.append((name, None, email, "empty_pod"))  # a row with no pod: the HR pod is used
        elif p in (55, 56):
            members.append((name, OTHERS_POD, email, "pa_name"))
        elif p == 57:
            members.append((f"Synth Advisor {p:03d}", POD_LABELS[3], email, "alias"))  # another spelling
        elif p == 58:
            members.append((name, LEFT_POD, email, "pa_name"))
        elif p in (59, 60):
            members.append((name, POD_LABELS[1], email, "pa_name"))
        # 51 to 53: no row in the mapping (the HR pod is used)
    members.append(("Synthetic Advisor 999", POD_LABELS[2], None, None))  # matches nobody
    alias = next(m for m in members if m[3] == "alias")
    conn.execute("insert into private.owner_alias (alias, person_id, source) values (%s, %s, 'manual')",
                 [alias[0], ids[alias[2]]])
    for spelling, pod, email, how in members:
        placed = how in ("pa_name", "alias")
        conn.execute(
            """insert into private.pod_member (pa_key, pa_name, pod, pod_state, match_state, person_id)
               values (%s, %s, %s, %s, %s, %s)""",
            [" ".join(spelling.split()).lower(), spelling, pod, "ok" if pod else "empty",
             how if placed else "none" if email is None else "pa_name", ids.get(email) if email else None],
        )
        if email:
            conn.execute("update private.person set mapped_pod = %s, map_state = %s where email = %s",
                         [pod if placed else None, how, email])
    conn.execute("update private.person set map_state = 'no_row' where email like %s and map_state = 'not_loaded'",
                 ["synthetic.%@" + domain])
    with_pod = sum(1 for m in members if m[1])
    labels = sorted({m[1] for m in members if m[1]})
    now = datetime.now(IST).isoformat()
    conn.execute(
        """insert into private.sync_state (lane, source, detail) values ('facts', 'pod_mapping', %s)
           on conflict (lane, source) do update set detail = excluded.detail, updated_at = now()""",
        [Jsonb({"status": "ok", "reason": None, "read_at": now, "last_good_at": now, "spellings": len(members),
                "with_pod": with_pod, "empty": len(members) - with_pod, "conflicts": 0, "labels": len(labels),
                "good_with_pod": with_pod, "team_source": "hr", "managers_pod": MANAGERS_POD,
                "no_leader_pods": [MANAGERS_POD, OTHERS_POD, LEFT_POD], "synthetic": "true"})],
    )
    by = f"synthetic.admin001@{domain}"
    decisions = [(POD_LABELS[m - 1], "leader", ids[f"synthetic.manager{m:03d}@{domain}"]) for m in range(1, 5)]
    decisions += [(label, "no_leader", None) for label in (MANAGERS_POD, OTHERS_POD, LEFT_POD)]
    for label, decision, leader in decisions:
        conn.execute(
            """insert into private.pod_leader (pod_key, pod, decision, leader_person_id, decided_by)
               values (%s, %s, %s, %s, %s)""",
            [label.lower(), label, decision, leader, by],
        )
    conn.execute("select private.apply_person_teams()")
    return {"pod_members": len(members), "pod_decisions": len(decisions)}


def wilson(enrolled: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    p = enrolled / n
    centre = p + z * z / (2 * n)
    spread = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5
    denom = 1 + z * z / n
    return max(0.0, (centre - spread) / denom), min(1.0, (centre + spread) / denom)


def seed_reference(conn, rnd, today, leads, personas, exchanges, calls) -> dict[str, int]:
    """Persona and approach statistics, labels, program facts, playbook snippets and a little Ops
    state, so every screen of the app has something to show."""
    enrolled = {row[0]: row[11] for row in leads}
    placed: dict[str, list[str]] = {}
    for lead_id, code, suggested, *_ in personas:
        placed.setdefault(code, []).append(lead_id)
        if code == "PROV" and suggested:
            placed.setdefault("~" + suggested, []).append(lead_id)
    for pid in PERSONAS:
        ids = placed.get(pid, [])
        conn.execute(
            "insert into app.persona_stat (pid, as_of, stats) values (%s, %s, %s) on conflict do nothing",
            [pid, today, Jsonb({"leads": len(ids), "enrolled": sum(enrolled[i] for i in ids),
                                "provisional": len(placed.get("~" + pid, [])), "source": "synthetic"})],
        )

    cells: dict[tuple[str, str, str], list[tuple[str, str, bool]]] = {}
    for ex in exchanges:
        exchange_id, lead_id, _call, code, theme, *_rest = ex
        approach = ex[9]
        if code in PERSONAS:
            cells.setdefault((code, theme, approach), []).append((exchange_id, lead_id, bool(ex[11])))
    approach_rows = 0
    for (pid, theme, approach), rows in sorted(cells.items()):
        lead_ids = {r[1] for r in rows}
        n = len(lead_ids)
        e = len({r[1] for r in rows if r[2]})
        low, high = wilson(e, n)
        conn.execute(
            """insert into app.approach_stat (pid, objection_theme, approach_code, as_of, leads, enrolled, rate,
                   rate_low, rate_high, gate_passed, example_exchange_ids)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) on conflict do nothing""",
            [pid, theme, approach, today, n, e, round(e / n, 4), round(low, 4), round(high, 4),
             n >= 30 and e >= 10, [r[0] for r in rows[:3]]],
        )
        approach_rows += 1

    labels = [(c, "pain", f"Synthetic pain {c[-2:]}") for c in PAINS]
    labels += [(c, "motivation", f"Synthetic motivation {c[-2:]}") for c in MOTIVATIONS]
    labels += [(c, "objection", f"Synthetic objection {c[-2:]}") for c in OBJECTIONS]
    labels += [(c, "approach", f"Synthetic approach {c[-2:]}") for c in APPROACHES]
    labels += [("QST_C01", "question", "Synthetic question type 01")]
    for code, kind, label in labels:
        conn.execute(
            "insert into app.taxonomy_label (code, kind, label, taxonomy_version) values (%s, %s, %s, 'synthetic-1') "
            "on conflict (code) do nothing", [code, kind, label])

    fact_ids: dict[str, int] = {}
    for topic, text in FACTS:
        fact_ids[topic] = conn.execute(
            """insert into app.program_fact (topic, text, valid_from, approved_by, approved_at, version)
               values (%s, %s, now() - interval '7 days', 'seed', now() - interval '7 days', 1) returning fact_id""",
            [topic, text]).fetchone()[0]
    conn.execute("insert into app.program_fact (topic, text, version) values "
                 "('fee_plan', 'Synthetic fact draft: a new fee plan waiting for approval.', 2)")

    snippets = 0
    for i, pid in enumerate(PERSONAS):
        conn.execute(
            """insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, fact_ids, approved_by,
                   approved_at, version, active)
               values (%s, 'objection', %s, %s, %s, 'seed', now() - interval '3 days', 1, true)""",
            [pid, OBJECTIONS[i % len(OBJECTIONS)], f"Synthetic snippet for {pid}: walk through the payment plan.",
             [fact_ids["fee_plan"]]])
        snippets += 1
    conn.execute(
        """insert into app.playbook_snippet (pid, trigger_kind, trigger_code, text, fact_ids, version, active)
           values ('P01', 'objection', %s, 'Synthetic snippet draft: a reply waiting for approval.', %s, 2, false),
                  (null, 'pain', 'PAIN_C01', 'Synthetic snippet for any persona: ask what a better week looks like.',
                   '{}', 1, false)""",
        [OBJECTIONS[0], [fact_ids["fee_plan"]]])
    conn.execute("update app.playbook_snippet set approved_by = 'seed', approved_at = now(), active = true "
                 "where pid is null and text like 'Synthetic snippet for any persona%'")
    snippets += 2

    # Ops: the latest calls get finished jobs; a few wait, one is delayed, one failed.
    recent = sorted(calls, key=lambda c: c[3], reverse=True)[:40]
    states = ["done"] * 32 + ["queued"] * 4 + ["delayed"] * 2 + ["failed"] * 2
    for (call_id, lead_id, _owner, started, *_rest), state in zip(recent, states, strict=False):
        transcript_id = f"T-{call_id}"
        seen = started + timedelta(minutes=rnd.randint(5, 40))
        conn.execute(
            """insert into private.transcript_seen (call_id, transcript_id, hubspot_id, first_seen_at, state)
               values (%s, %s, %s, %s, 'job_created')""", [call_id, transcript_id, lead_id, seen])
        finished = seen + timedelta(minutes=rnd.randint(1, 20)) if state in ("done", "failed") else None
        conn.execute(
            """insert into private.analysis_job (call_id, transcript_id, lead_id, priority, state, attempts,
                   last_error, created_at, finished_at)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            [call_id, transcript_id, lead_id, rnd.randint(1, 3), state, 3 if state == "failed" else 1,
             "Synthetic error: schema check failed" if state == "failed" else None, seen, finished])
    conn.execute(
        """insert into private.sync_state (lane, source, watermark, detail)
           values ('analysis', 'codex_health', now() - interval '6 minutes', %s)
           on conflict (lane, source) do nothing""",
        [Jsonb({"status": "ok", "source": "probe", "synthetic": "true"})])
    return {"approach_stats": approach_rows, "labels": len(labels), "facts": len(FACTS) + 1,
            "snippets": snippets, "jobs": min(len(recent), len(states))}


def copy_rows(cur: psycopg.Cursor, table: str, columns: tuple[str, ...], rows: list[tuple]) -> None:
    schema, name = table.split(".")
    statement = sql.SQL("copy {}.{} ({}) from stdin").format(
        sql.Identifier(schema), sql.Identifier(name), sql.SQL(", ").join(sql.Identifier(c) for c in columns))
    with cur.copy(statement) as copy:
        for row in rows:
            copy.write_row(row)


def main(argv: list[str] | None = None) -> dict[str, int]:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    rnd = random.Random(args.seed)
    with psycopg.connect(args.database_url) as conn:
        with conn.transaction():
            guard(conn)
            clear(conn, args.domain)
            if args.set_domain:
                conn.execute("update private.app_flag set value = %s, updated_at = now() "
                             "where name = 'allowed_email_domain'", [Jsonb(args.domain)])
            counts = seed(conn, args.leads, rnd, args.domain)
    print(", ".join(f"{k}: {v}" for k, v in counts.items()))
    return counts


if __name__ == "__main__":
    main()
