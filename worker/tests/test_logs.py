from __future__ import annotations

import logging

import pytest

from hub_worker.logs import MAX_MESSAGE_CHARS, ScrubFilter, get_logger, ref, scrub, set_log_salt


def test_scrub_masks_identifiers_and_contact_details() -> None:
    text = (
        "lead 300000123456 call 00T5g000012AbCdEAF mail someone@example.com "
        "phone +91 98765 43210 and 9876543210 on 2026-12-02 took 42 s"
    )
    out = scrub(text)
    assert "300000123456" not in out
    assert "00T5g000012AbCdEAF" not in out
    assert "someone@example.com" not in out
    assert "98765" not in out and "9876543210" not in out
    # dates and small numbers stay readable
    assert "2026-12-02" in out and "42 s" in out


def test_scrub_cuts_long_messages() -> None:
    out = scrub("x" * 1000)
    assert len(out) <= MAX_MESSAGE_CHARS + len("...[cut]")
    assert scrub(out) == out


def test_ref_is_stable_for_a_salt_and_hides_the_value() -> None:
    set_log_salt("fixed-salt")
    a, b = ref("lead", "300000123456"), ref("lead", "300000123456")
    assert a == b and a.startswith("lead#") and "300000123456" not in a
    set_log_salt("other-salt")
    assert ref("lead", "300000123456") != a
    set_log_salt(None)


def test_filter_formats_scrubs_and_drops_arguments(caplog: pytest.LogCaptureFixture) -> None:
    log = get_logger("hub_worker.test")
    with caplog.at_level(logging.INFO, logger="hub_worker.test"):
        log.info("job for %s finished", "300000123456")
    rec = caplog.records[-1]
    assert rec.args is None
    assert "300000123456" not in rec.getMessage()
    assert "[number]" in rec.getMessage()


def test_filter_keeps_exception_type_but_not_its_message() -> None:
    try:
        raise ValueError("quote: I was laid off in March")
    except ValueError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "job failed", None, sys.exc_info())
    ScrubFilter().filter(record)
    msg = record.getMessage()
    assert "ValueError" in msg and "laid off" not in msg
    assert record.exc_info is None
