"""Pure parts of removing analysed leads and restoring them: the settings (analysed removal on only
with the mirror and retention on, the restore's modes and bounds, the archive read limits, the
`--check` lines), the archive row's checks before a restore, the poller holding a returning lead's
transcripts (not closed after 48 hours while pending), and the /healthz warnings. No database, no
network. Every id and value is invented."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

import pytest

from hub_worker.archive.doc import DocError, canonical, digest
from hub_worker.archive.restore import checked_doc, mark_day
from hub_worker.config import ConfigError
from hub_worker.health import MonitorLimits, MonitorReading, conditions
from hub_worker.retention.settings import (
    RestoreSettings,
    RetentionSettings,
    check_line,
    load_archive_read_limits,
    load_restore_settings,
    load_retention_settings,
    restore_check_line,
)
from hub_worker.sync.poller import Decision, Facts, LeadFact, SeenRow, decide
from hub_worker.sync.settings import PollerSettings

NOW = datetime(2026, 11, 20, 6, 0, tzinfo=UTC)


# ------------------------------------------------------------------ settings
def test_analysed_removal_on_needs_retention_and_the_mirror_on():
    s = load_retention_settings({})
    assert (s.analysed_mode, s.night_max_analysed, s.analysed_counting) == ("off", 1500, False)
    dry = load_retention_settings({"HUB_RETENTION_ANALYSED_MODE": "dry_run"})
    assert dry.analysed_counting and not dry.analysed_on and dry.mode == "off"
    on = {
        "HUB_RETENTION_MODE": "on",
        "HUB_ARCHIVE_MODE": "on",
        "HUB_RETENTION_ANALYSED_MODE": "on",
        "HUB_RETENTION_NIGHT_MAX_ANALYSED": "200",
    }
    got = load_retention_settings(on)
    assert got.analysed_on and got.night_max_analysed == 200
    for missing in ("HUB_RETENTION_MODE", "HUB_ARCHIVE_MODE"):
        with pytest.raises(ConfigError, match="HUB_RETENTION_ANALYSED_MODE=on needs"):
            load_retention_settings({**on, missing: "dry_run"})
    for bad in (
        {"HUB_RETENTION_ANALYSED_MODE": "yes"},
        {"HUB_RETENTION_NIGHT_MAX_ANALYSED": "10001"},
        {"HUB_RETENTION_NIGHT_MAX_ANALYSED": "-1"},
    ):
        with pytest.raises(ConfigError):
            load_retention_settings(bad)
    with pytest.raises(ValueError):
        RetentionSettings(analysed_mode="maybe")
    assert check_line(RetentionSettings()) == "retention: off"
    assert check_line(dry) == "retention: off; analysed leads: dry_run, night max 1500"
    assert check_line(got).endswith("; analysed leads: on, night max 200")


def test_restore_settings_have_no_off_and_are_bounded():
    s = load_restore_settings({})
    assert s == RestoreSettings() and (s.mode, s.batch, s.day_max, s.wait_hours) == ("on", 200, 1000, 48)
    held = load_restore_settings(
        {
            "HUB_RESTORE_MODE": "HOLD",
            "HUB_RESTORE_BATCH": "1",
            "HUB_RESTORE_DAY_MAX": "20000",
            "HUB_RESTORE_WAIT_HOURS": "168",
        }
    )
    assert held.hold and (held.batch, held.day_max, held.wait_hours) == (1, 20000, 168)
    for bad in (
        {"HUB_RESTORE_MODE": "off"},
        {"HUB_RESTORE_BATCH": "0"},
        {"HUB_RESTORE_BATCH": "1001"},
        {"HUB_RESTORE_DAY_MAX": "0"},
        {"HUB_RESTORE_WAIT_HOURS": "169"},
    ):
        with pytest.raises(ConfigError):
            load_restore_settings(bad)
    assert restore_check_line(s, True) == "restore: on; batch 200, 1000 a day, wait 48 h; archive readable"
    assert "archive NOT configured" in restore_check_line(s, False)


def test_the_archive_read_limits_are_read_whatever_the_mirror_mode():
    assert load_archive_read_limits({}) == (5_000_000_000, 2_000_000_000)
    assert load_archive_read_limits(
        {"HUB_BQ_DAY_ARCHIVE_MAX_BYTES": "300000000", "HUB_BQ_ARCHIVE_QUERY_MAX_BYTES": "20000000"}
    ) == (300_000_000, 20_000_000)
    for bad in (
        {"HUB_BQ_DAY_ARCHIVE_MAX_BYTES": "99999999"},
        {"HUB_BQ_ARCHIVE_QUERY_MAX_BYTES": "3000000000", "HUB_BQ_DAY_ARCHIVE_MAX_BYTES": "2000000000"},
    ):
        with pytest.raises(ConfigError):
            load_archive_read_limits(bad)


# ------------------------------------------------------------------ the archive row's checks
@dataclass(frozen=True)
class Row:
    content_digest: str
    doc_json: str


def a_doc(lead_id: str = "T-RS-0001", version: int = 1) -> dict:
    return {
        "schema_version": version,
        "lead_id": lead_id,
        "analysed_at": None,
        "analysed_through": None,
        "model": None,
        "prompt_version": None,
        "taxonomy_version": None,
        "rules_version": None,
        "source_calls": None,
        "card": None,
        "placement": None,
        "not_enrolled": None,
        "persona": None,
        "calls": [],
        "items": [],
        "exchanges": [],
        "factors": [],
        "promises": [],
        "persona_events": [],
    }


def test_a_row_is_checked_before_anything_is_written():
    text = canonical(a_doc())
    d = digest(text)
    assert checked_doc("T-RS-0001", d, Row(d, text)) == text
    cases = (
        (Row("0" * 64, text), d, "digest_mismatch"),  # written with another digest than the record's
        (Row(d, text.replace("T-RS-0001", "T-RS-0002")), d, "corrupt"),  # the bytes changed
        (Row(d, text + " "), d, "corrupt"),
        (Row(d, text.replace("T-RS", "T-RSÃ©")), d, "corrupt"),  # not the canonical ASCII text
    )
    for row, record, code in cases:
        with pytest.raises(DocError) as info:
            checked_doc("T-RS-0001", record, row)
        assert info.value.code == code
    other = canonical(a_doc("T-RS-0002"))
    with pytest.raises(DocError, match="another lead"):
        checked_doc("T-RS-0001", digest(other), Row(digest(other), other))
    newer = canonical(a_doc(version=2))
    with pytest.raises(DocError) as info:
        checked_doc("T-RS-0001", digest(newer), Row(digest(newer), newer))
    assert info.value.code == "schema_unknown"
    broken = "{not json"
    with pytest.raises(DocError) as info:
        checked_doc("T-RS-0001", digest(broken), Row(digest(broken), broken))
    assert info.value.code == "corrupt"


def test_the_day_partition_of_a_mark_is_its_utc_date():
    assert mark_day(datetime(2026, 11, 3, 2, 0, tzinfo=UTC)) == date(2026, 11, 3)
    early_ist = datetime.fromisoformat("2026-11-03T01:00:00+05:30")  # still the 2nd in UTC
    assert mark_day(early_ist) == date(2026, 11, 2)


def test_the_manual_restore_refuses_a_bad_id_and_a_missing_archive(capsys):
    from hub_worker.__main__ import EXIT_CONFIG, restore_lead
    from hub_worker.service import Sources

    none = Sources(transcripts=None)  # type: ignore[arg-type]
    assert restore_lead("bad id!", None, none) == EXIT_CONFIG  # type: ignore[arg-type]
    assert restore_lead("T-RS-0001", None, none) == EXIT_CONFIG  # type: ignore[arg-type]
    assert "archive is not configured" in capsys.readouterr().err


# ------------------------------------------------------------------ the poller holds the transcripts
def test_a_returning_leads_transcript_waits_for_its_restore_and_is_not_closed_meanwhile():
    settings = PollerSettings()
    row = SeenRow(
        "T-RS-C9",
        "T-RS-TX9",
        "T-RS-0001",
        NOW,
        NOW - timedelta(hours=72),
        "pending_lead",
        "unknown_lead",
        None,
    )
    facts = Facts(
        india_ids={"T-RS-0001"}, leads={"T-RS-0001": LeadFact(None, False)}, restoring={"T-RS-0001"}
    )
    assert decide(row, facts, NOW, settings) == Decision("pending_lead", "restore_pending")
    # resolved: decided as any other row (here the call is not loaded and the 48 hours have passed)
    facts.restoring.clear()
    assert decide(row, facts, NOW, settings) == Decision("closed", "call_not_loaded")
    # erasure and a removed lead still win
    facts.restoring.add("T-RS-0001")
    assert (
        decide(
            row,
            Facts(india_ids={"T-RS-0001"}, suppressed={"T-RS-0001"}, restoring={"T-RS-0001"}),
            NOW,
            settings,
        ).reason
        == "erasure_suppressed"
    )
    removed = Facts(
        india_ids={"T-RS-0001"}, leads={"T-RS-0001": LeadFact(None, True)}, restoring={"T-RS-0001"}
    )
    assert decide(row, removed, NOW, settings).reason == "lead_removed"


# ------------------------------------------------------------------ /healthz
def reading(**over) -> MonitorReading:
    base = dict(
        read_at=1000.0,
        in_window=True,
        facts_configured=True,
        facts_age_s=600.0,
        waiting_jobs=0,
        oldest_wait_s=None,
        model_paused=False,
        model_paused_until=None,
        model_health_status="ok",
        model_health_age_s=200.0,
    )
    base.update(over)
    return MonitorReading(**base)


def test_the_restore_and_archive_warnings():
    quiet = conditions(reading(), 1000.0, MonitorLimits())
    assert quiet["warnings"] == [] and "restore_pending" not in quiet  # the body is unchanged
    pending = conditions(reading(restore_pending=3), 1000.0, MonitorLimits())
    assert pending["warnings"] == [] and pending["restore_pending"] == 3
    bad = conditions(
        reading(
            restore_pending=3,
            restore_pending_long=2,
            restore_row_missing=1,
            archive_mirror_overdue=True,
            archive_key_missing=True,
        ),
        1000.0,
        MonitorLimits(),
    )
    assert bad["warnings"] == [
        "restore_pending_long",
        "restore_row_missing",
        "archive_mirror_overdue",
        "archive_key_missing",
    ]
    assert (bad["restore_pending_long"], bad["restore_row_missing"]) == (2, 1)
    # failed and partial records, with their counts; a read refused for size, restore or proof
    stuck = conditions(reading(restore_failed=2, restore_partial=1), 1000.0, MonitorLimits())
    assert stuck["warnings"] == ["restore_failed", "restore_partial"]
    assert (stuck["restore_failed"], stuck["restore_partial"]) == (2, 1)
    for over in ({"restore_too_large": 1}, {"proof_too_large": 4}):
        assert conditions(reading(**over), 1000.0, MonitorLimits())["warnings"] == ["archive_query_cap_low"]
