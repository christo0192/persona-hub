"""Logging that keeps lead data out of log lines.

Rules:
- Messages are written by code, never built from transcript text, quotes, summaries or model output.
- Lead and call ids are logged only through `ref()`, a keyed hash: the same id gives the same
  reference for a given HUB_LOG_SALT, so an operator can compute the reference of an id they hold
  and search for it, but the log alone does not reveal the id.
- As a safety net, `ScrubFilter` masks anything in a formatted message that looks like an email,
  a phone number, a long digit run (lead ids are long digit runs) or a CRM record id, and cuts
  every message to a fixed length.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import sys
import traceback

MAX_MESSAGE_CHARS = 300

_SCRUB = (
    (re.compile(r"\b[\w.\-+]+@[\w\-]+(?:\.[\w\-]+)*\b"), "[email]"),
    (re.compile(r"\b00[0-9A-Za-z]{13,16}\b"), "[record]"),
    (re.compile(r"(?<!\d)(?:\+?91[\s\-]?)?[6-9]\d{4}[\s\-]?\d{5}(?!\d)"), "[number]"),
    (re.compile(r"\d{6,}"), "[number]"),
)

_salt: bytes = secrets.token_bytes(16)


def set_log_salt(salt: str | None) -> None:
    """Fix the salt so references stay stable across restarts. Without one, a random salt is used
    and references only match within one process run."""
    global _salt
    _salt = salt.encode("utf-8") if salt else secrets.token_bytes(16)


def ref(kind: str, value: object) -> str:
    """A short keyed reference for an id, e.g. ref("call", "00T...") -> "call#3f2a9c1d0b"."""
    digest = hashlib.blake2b(str(value).encode("utf-8"), key=_salt, digest_size=5).hexdigest()
    return f"{kind}#{digest}"


def scrub(text: str) -> str:
    for pattern, replacement in _SCRUB:
        text = pattern.sub(replacement, text)
    if len(text) > MAX_MESSAGE_CHARS:
        text = text[:MAX_MESSAGE_CHARS] + "...[cut]"
    return text


class ScrubFilter(logging.Filter):
    """Formats the record's message once, scrubs it, and drops the arguments."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:  # a bad format string must not leak its arguments either
            message = str(record.msg)
        record.msg = scrub(message)
        record.args = None
        if record.exc_info:
            # exception messages can carry data values; keep the type and where it was raised only
            exc_type, _, tb = record.exc_info
            where = ""
            if tb is not None:
                last = traceback.extract_tb(tb)[-1]
                where = f" at {os.path.basename(last.filename)}:{last.lineno}"
            record.msg = f"{record.msg} [{exc_type.__name__ if exc_type else 'error'}{where}]"
            record.exc_info = None
            record.exc_text = None
        return True


def configure_logging(level: str = "INFO", salt: str | None = None) -> None:
    set_log_salt(salt)
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    handler.addFilter(ScrubFilter())
    root.addHandler(handler)
    root.setLevel(level)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not any(isinstance(f, ScrubFilter) for f in logger.filters):
        logger.addFilter(ScrubFilter())
    return logger
