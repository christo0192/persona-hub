"""Health watchdog: restarts the worker when its /healthz stays failing.

Fly's machine checks report a failing /healthz but do not restart the machine by themselves.
This small loop, started by the entrypoint as the worker's own user in service mode, asks
http://127.0.0.1:<port>/healthz every 30 seconds. When the answer has not been 200 for
HUB_WATCHDOG_STALE_S seconds (default 300) it kills the worker with SIGKILL, so the process
exits non-zero and the restart policy (`on-failure`) starts it again; unfinished jobs come back
through lease expiry. During the first HUB_WATCHDOG_GRACE_S seconds (default 600; start-up,
name model loading, waiting for 08:00) failures do not count. It ends when the worker ends.

usage: hub_watchdog.py <worker pid>
"""

from __future__ import annotations

import os
import signal
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass
class Watch:
    started: float
    grace_s: float
    stale_s: float
    failing_since: float | None = None

    def observe(self, now: float, healthy: bool) -> bool:
        """Record one answer; True when the worker must be restarted."""
        if healthy or now - self.started < self.grace_s:
            self.failing_since = None
            return False
        if self.failing_since is None:
            self.failing_since = now
        return now - self.failing_since >= self.stale_s


def healthy(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:  # noqa: S310
            return r.status == 200
    except (urllib.error.URLError, OSError, ValueError):
        return False


def is_worker(pid: int) -> bool:
    """The pid is still the worker (not ended, not reused by another program)."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"hub_worker" in f.read()
    except OSError:
        return False


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1 or not args[0].isdigit():
        print("usage: hub_watchdog.py <worker pid>", file=sys.stderr)
        return 2
    pid = int(args[0])
    port = int(os.environ.get("HUB_HEALTH_PORT", "8080"))
    watch = Watch(time.monotonic(), float(os.environ.get("HUB_WATCHDOG_GRACE_S", "600")),
                  float(os.environ.get("HUB_WATCHDOG_STALE_S", "300")))
    interval = float(os.environ.get("HUB_WATCHDOG_INTERVAL_S", "30"))
    while True:
        time.sleep(interval)
        if not is_worker(pid):
            return 0
        if watch.observe(time.monotonic(), healthy(port)):
            print(f"hub-watchdog: /healthz failing for {watch.stale_s:.0f} s; killing the worker so it restarts",
                  file=sys.stderr, flush=True)
            if is_worker(pid):
                os.kill(pid, signal.SIGKILL)
            return 0


if __name__ == "__main__":
    sys.exit(main())
