"""Caption transcripts (hub_worker.captions) against a real Postgres as role hub_worker: which row of a
call wins, the dry run, the sweep's catch-up cap, caption jobs claimed alone, the job runner's
refused texts and the mode off, and the requeue. In-memory source; invented ids, names and text."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from captions_fixtures import conversation, vtt
from factories import add_call, add_india_ids, add_lead, call_state, job_rows

from hub_worker.captions import __main__ as cli
from hub_worker.captions.ids import caption_id
from hub_worker.captions.reader import CaptionReader, DbPeople
from hub_worker.captions.settings import CaptionSettings
from hub_worker.db import connect, queue
from hub_worker.job_runner import JobRunner, RunnerSettings
from hub_worker.sources import InMemoryTranscriptSource, TranscriptRow
from hub_worker.sync import poller
from hub_worker.sync.settings import PollerSettings

NOW = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
ON = CaptionSettings(mode="on")
S = PollerSettings()


def seen(su) -> dict[tuple[str, str], tuple[str, str | None]]:
    return {
        (r[0], r[1]): (r[2], r[3])
        for r in su.execute("select call_id, transcript_id, state, reason from private.transcript_seen")
    }


def lead_and_call(su, lead: str = "L1", call: str = "C1", at: datetime = NOW - timedelta(hours=2)) -> None:
    add_lead(su, lead)
    add_india_ids(su, lead)
    add_call(su, call, lead, at)


def source(mode: str = "on") -> InMemoryTranscriptSource:
    return InMemoryTranscriptSource(captions_mode=mode)


def cap_row(call: str, processed: datetime, at: datetime = NOW - timedelta(hours=2), lead: str = "L1"):
    return TranscriptRow(call, None, lead, "completed", processed, at)  # type: ignore[arg-type]


def real_row(call: str, tid: str, processed: datetime, at: datetime = NOW - timedelta(hours=2)):
    return TranscriptRow(call, tid, "L1", "completed", processed, at)


def set_job(su, call: str, tid: str, state: str) -> None:
    lease = "now() + interval '5 minutes'" if state == "running" else "null"
    su.execute(
        f"update private.analysis_job set state = %s, lease_until = {lease}, worker_id = 'w', batch_id = 'b'"
        " where call_id = %s and transcript_id = %s",
        [state, call, tid],
    )


# ------------------------------------------------------------------ which row wins


def test_mode_off_and_dry_run_record_nothing_and_count(wconn, su):
    lead_and_call(su)
    for mode in ("off", "dry_run"):
        src = source(mode)
        src.add(cap_row("C1", NOW - timedelta(hours=1)), "WEBVTT")
        r = poller.poll(wconn, src, S, now=NOW, captions=CaptionSettings(mode=mode))
        assert r.captions_no_id == 1 and r.captions_recorded == 0
        assert r.captions_detected == (0 if mode == "off" else 1)
        assert seen(su) == {} and job_rows(su) == {}


def test_a_caption_row_becomes_a_job_with_the_mode_on(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(cap_row("C1", NOW - timedelta(hours=1)), "WEBVTT")
    r = poller.poll(wconn, src, S, now=NOW, captions=ON)
    cap = caption_id("C1", NOW - timedelta(hours=1))
    assert r.captions_recorded == 1 and r.jobs_created == 1
    assert seen(su) == {("C1", cap): ("job_created", None)}
    assert call_state(su, "C1") == ("analysing", cap)
    # without the caption settings (a caller that does not know them) a caption row is not recorded
    lead_and_call(su, "L2", "C2")
    src.add(TranscriptRow("C2", None, "L2", "completed", NOW, NOW - timedelta(hours=2)), "x")  # type: ignore[arg-type]
    assert poller.poll(wconn, src, S, now=NOW).captions_recorded == 0


def test_rule_1_a_caption_read_that_is_done_stands(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(cap_row("C1", NOW - timedelta(hours=3)), "WEBVTT")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    cap = caption_id("C1", NOW - timedelta(hours=3))
    set_job(su, "C1", cap, "done")
    src.add(real_row("C1", "t-real", NOW - timedelta(minutes=10)), "real text")
    src.add(cap_row("C1", NOW - timedelta(minutes=5)), "WEBVTT again")
    poller.poll(wconn, src, S, now=NOW + timedelta(minutes=5), captions=ON)
    s = seen(su)
    assert s[("C1", "t-real")] == ("closed", "captions_read")
    assert s[("C1", caption_id("C1", NOW - timedelta(minutes=5)))] == ("closed", "captions_read")
    assert set(job_rows(su)) == {("C1", cap)}  # no second model run


def test_rule_2_a_caption_read_in_flight_makes_the_others_wait(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(cap_row("C1", NOW - timedelta(hours=3)), "WEBVTT")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    cap = caption_id("C1", NOW - timedelta(hours=3))
    set_job(su, "C1", cap, "running")
    src.add(real_row("C1", "t-real", NOW - timedelta(minutes=10)), "real text")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    assert seen(su)[("C1", "t-real")] == ("pending_lead", "read_in_progress")
    # never closed by the 48-hour rule while the read runs
    poller.recheck_open(wconn, S, now=NOW + timedelta(hours=72))
    assert seen(su)[("C1", "t-real")] == ("pending_lead", "read_in_progress")
    # the read ends refused: the real transcript proceeds
    su.execute("update private.analysis_job set state = 'skipped', lease_until = null, finished_at = now()")
    poller.recheck_open(wconn, S, now=NOW + timedelta(hours=1))
    assert seen(su)[("C1", "t-real")] == ("job_created", None)
    assert call_state(su, "C1") == ("analysing", "t-real")


def test_rule_3_a_real_id_beats_a_queued_caption_whatever_the_time(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(cap_row("C1", NOW - timedelta(minutes=5)), "WEBVTT")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    cap = caption_id("C1", NOW - timedelta(minutes=5))
    src.add(real_row("C1", "t-real", NOW - timedelta(minutes=20)), "real text")  # older, still wins
    poller.poll(wconn, src, S, now=NOW + timedelta(minutes=1), captions=ON)
    jobs = job_rows(su)
    assert jobs[("C1", "t-real")]["state"] == "queued"
    assert jobs[("C1", cap)]["state"] == "skipped"
    assert call_state(su, "C1") == ("analysing", "t-real")


def test_rule_4_among_captions_the_newest_wins(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(cap_row("C1", NOW - timedelta(hours=2)), "WEBVTT")
    src.add(cap_row("C1", NOW - timedelta(hours=1)), "WEBVTT longer")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    s = seen(su)
    assert s[("C1", caption_id("C1", NOW - timedelta(hours=1)))] == ("job_created", None)
    assert s[("C1", caption_id("C1", NOW - timedelta(hours=2)))] == ("closed", "superseded")


def test_rule_5_real_ids_among_themselves_unchanged(wconn, su):
    lead_and_call(su)
    src = source()
    src.add(real_row("C1", "t1", NOW - timedelta(hours=2)), "a")
    src.add(real_row("C1", "t2", NOW - timedelta(hours=1)), "b")
    poller.poll(wconn, src, S, now=NOW, captions=ON)
    assert seen(su) == {("C1", "t2"): ("job_created", None), ("C1", "t1"): ("closed", "superseded")}


# ------------------------------------------------------------------ the sweep's catch-up


def test_the_sweep_records_old_caption_rows_newest_first_up_to_the_cap(wconn, su):
    add_lead(su, "L1")
    add_india_ids(su, "L1")
    for i in range(5):
        add_call(su, f"C{i}", "L1", NOW - timedelta(days=10 + i))
    add_call(su, "Cnew", "L1", NOW - timedelta(hours=3))
    src = source()
    for i in range(5):
        src.add(cap_row(f"C{i}", NOW - timedelta(days=10 + i), NOW - timedelta(days=10 + i)), "WEBVTT")
    src.add(cap_row("Cnew", NOW - timedelta(hours=3), NOW - timedelta(hours=3)), "WEBVTT")
    capped = CaptionSettings(mode="on", catchup_per_night=2)
    r = poller.poll(wconn, src, S, now=NOW, sweep=True, captions=capped)
    recorded = {k[0] for k in seen(su)}
    assert recorded == {"Cnew", "C0", "C1"}  # the live one uncapped, then the two newest old ones
    assert (r.captions_recorded, r.captions_deferred, r.captions_already_seen) == (3, 3, 0)
    r2 = poller.poll(wconn, src, S, now=NOW + timedelta(days=1), sweep=True, captions=capped)
    assert {k[0] for k in seen(su)} == {"Cnew", "C0", "C1", "C2", "C3"}
    assert (r2.captions_recorded, r2.captions_deferred, r2.captions_already_seen) == (2, 1, 2)


# ------------------------------------------------------------------ the queue


def test_a_caption_job_is_claimed_alone(wconn, su):
    add_lead(su, "L1")
    for c in ("C1", "C2", "C3"):
        add_call(su, c, "L1", NOW - timedelta(hours=1))
    queue.enqueue(wconn, call_id="C1", transcript_id=caption_id("C1", NOW), lead_id="L1", priority=1)
    queue.enqueue(wconn, call_id="C2", transcript_id="t2", lead_id="L1", priority=2)
    queue.enqueue(wconn, call_id="C3", transcript_id=caption_id("C3", NOW), lead_id="L1", priority=2)
    b1 = queue.claim_batch(wconn, "w1", max_calls=3)
    assert [j.call_id for j in b1.jobs] == ["C1"]
    su.execute("update private.analysis_job set state = 'done', lease_until = null where call_id = 'C1'")
    b2 = queue.claim_batch(wconn, "w1", max_calls=3)
    assert [j.call_id for j in b2.jobs] == ["C2"]  # a caption job never joins a batch


# ------------------------------------------------------------------ the job runner


def caption_world(su, wconn, text: str, *, person: bool = True) -> tuple[InMemoryTranscriptSource, str]:
    if person:
        su.execute(
            "insert into private.person (email, name) values ('zorvan.quillet@example.org', 'Zorvan Quillet')"
        )
    add_lead(su, "L1")
    add_india_ids(su, "L1")
    add_call(su, "C1", "L1", NOW - timedelta(hours=2))
    su.execute(
        "update private.call set pa_person_id = (select person_id from private.person limit 1)"
        " where call_id = 'C1'"
    )
    src = source()
    processed = datetime.now(UTC) - timedelta(hours=1)
    src.add(cap_row("C1", processed, datetime.now(UTC) - timedelta(hours=2)), text)
    poller.poll(wconn, src, S, captions=ON)
    return src, caption_id("C1", processed)


def runner(worker_url, src, mode: str = "on", deps=None) -> JobRunner:
    def conn():
        return connect(worker_url, application_name="hub-worker-test")

    reader = CaptionReader(src, CaptionSettings(mode=mode), DbPeople(conn, frozenset), frozenset)
    return JobRunner(conn, reader, deps or (lambda: (_ for _ in ()).throw(AssertionError("no deps"))),
                     RunnerSettings(slots=1, heartbeat_s=0.2), worker_id="w-captions")  # fmt: skip


def test_a_refused_caption_text_is_skipped_with_its_code(wconn, su, worker_url):
    one_speaker = vtt(conversation()[:1])
    src, cap = caption_world(su, wconn, one_speaker)
    report = runner(worker_url, src).tick()
    job = job_rows(su)[("C1", cap)]
    assert job["state"] == "skipped" and job["last_error"] == "captions_single_speaker"
    assert call_state(su, "C1") == ("not_eligible", cap)
    assert report.actions["not_eligible"] == 1


def test_an_empty_caption_text_is_no_transcript_and_no_roster_is_retried(wconn, su, worker_url):
    src, cap = caption_world(su, wconn, "WEBVTT\n\n")
    runner(worker_url, src).tick()
    assert call_state(su, "C1") == ("no_transcript", cap)
    su.execute("truncate private.analysis_job, private.transcript_seen, private.call, private.lead,"
               " private.person restart identity cascade")  # fmt: skip
    src, cap = caption_world(su, wconn, vtt(conversation()), person=False)
    runner(worker_url, src).tick()
    job = job_rows(su)[("C1", cap)]
    assert job["state"] == "queued" and job["last_error"] == "captions_error" and job["attempts"] == 1


def test_with_the_mode_off_a_caption_job_waits_a_day_without_an_attempt(wconn, su, worker_url):
    src, cap = caption_world(su, wconn, vtt(conversation()))
    report = runner(worker_url, src, mode="off").tick()
    job = job_rows(su)[("C1", cap)]
    assert job["state"] == "delayed" and job["last_error"] == "captions_off" and job["attempts"] == 0
    assert report.actions["captions_off"] == 1
    assert src.fetch_calls == []  # nothing was read


def test_a_converted_caption_text_reaches_the_model_without_names(wconn, su, worker_url, example_dir):
    from pipeline_fixtures import StubRunner, make_deps

    src, _ = caption_world(su, wconn, vtt(conversation()))
    model = StubRunner()
    runner(worker_url, src, deps=lambda: make_deps(example_dir, model)).tick()
    assert model.prompts
    prompt = model.prompts[0]
    assert "Speaker Sales Rep - 1 [" in prompt and "Speaker Prospect - 1 [" in prompt
    for word in ("Zorvan", "Quillet", "Mira", "Testlead", "WEBVTT", "-->"):
        assert word not in prompt


# ------------------------------------------------------------------ the requeue


def test_the_requeue_counts_then_puts_back_at_most_the_cap(wconn, su, worker_url):
    add_lead(su, "L1")
    for i in range(3):
        add_call(su, f"C{i}", "L1", NOW - timedelta(hours=1))
        tid = caption_id(f"C{i}", NOW)
        queue.enqueue(wconn, call_id=f"C{i}", transcript_id=tid, lead_id="L1", priority=2)
    su.execute("update private.analysis_job set state = 'skipped', finished_at = now(),"
               " last_error = 'captions_lead_ambiguous'")  # fmt: skip
    su.execute("update private.call set analysis_state = 'not_eligible'")
    lines: list[str] = []

    def conn():
        return connect(worker_url, application_name="hub-worker-test")

    settings = CaptionSettings(mode="on", catchup_per_night=2)
    assert cli.requeue("captions_lead_ambiguous", settings, lines.append, yes=False, connect=conn) == 0
    assert "3 caption jobs" in lines[-1] and {j["state"] for j in job_rows(su).values()} == {"skipped"}
    assert cli.requeue("captions_lead_ambiguous", settings, lines.append, yes=True, connect=conn) == 0
    states = sorted(j["state"] for j in job_rows(su).values())
    assert states == ["queued", "queued", "skipped"]
    assert sorted(call_state(su, f"C{i}")[0] for i in range(3)) == ["analysing", "analysing", "not_eligible"]
    assert cli.requeue("not_a_code", settings, lines.append, yes=True, connect=conn) == cli.EXIT_CONFIG
