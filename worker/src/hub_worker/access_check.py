"""The nightly production access check (design 10.2).

`worker.access_check()` (migration 20261204000800) compares, for every user who has signed in,
the lead count the access rules should give (written out again from the design: owner, the
owner's HR manager, leadership allowlist, admin list) with the count the API's own identity check
and scope predicate give. It returns counts and opaque user keys of the users whose counts
differ, nothing else, and writes no access-log row and no rate counter.

The result goes to `sync_state` (lane housekeeping, source access_check): `status` ok, failed (a
difference) or error (the check could not run). The monitor loop reads that status, and
`/healthz` warns `access_check_failed` until a later night's check passes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import psycopg

from hub_worker.db import bookkeeping
from hub_worker.db.connection import Timeouts, transaction
from hub_worker.logs import get_logger

log = get_logger(__name__)

LANE, SOURCE = "housekeeping", "access_check"
MAX_LISTED = 50  # differences kept in the state row (each is a key and two counts)


@dataclass(frozen=True)
class AccessCheckResult:
    users_checked: int
    differences: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.differences


def run_access_check(conn: psycopg.Connection, timeouts: Timeouts) -> AccessCheckResult:
    """Run the check and record its result. A check that cannot run records status `error` (in
    its own transaction) and raises."""
    try:
        with transaction(conn, timeouts):
            out = conn.execute("select worker.access_check()").fetchone()[0]  # type: ignore[index]
            result = AccessCheckResult(int(out["users_checked"]), list(out["differences"]))
            now = conn.execute("select pg_catalog.now()").fetchone()[0]  # type: ignore[index]
            bookkeeping.put_state(
                conn, LANE, SOURCE,
                watermark=now if result.ok else None,  # the watermark is the last check that passed
                detail={
                    "status": "ok" if result.ok else "failed",
                    "users_checked": result.users_checked,
                    "differences": len(result.differences),
                    "users": result.differences[:MAX_LISTED],
                    "checked_at": now.isoformat(),
                },
            )  # fmt: skip
    except Exception as exc:
        try:
            with transaction(conn):
                bookkeeping.put_state(
                    conn, LANE, SOURCE, watermark=None,
                    detail={"status": "error", "error": bookkeeping.describe_exception(exc)},
                )  # fmt: skip
        except Exception:
            log.error("access check: could not record that it failed", exc_info=True)
        raise
    if result.ok:
        log.info("access check: %d users, every count matches", result.users_checked)
    else:
        log.warning(
            "access check: %d of %d users differ between the rules and the API (see the Ops page)",
            len(result.differences), result.users_checked,
        )  # fmt: skip
    return result
