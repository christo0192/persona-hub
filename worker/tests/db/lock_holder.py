"""Helper process for the single-instance lock tests.

Usage: python lock_holder.py <session url> <lock key>

Takes the worker lock and holds it until stdin closes or the process is killed. When another
process already holds the lock it prints "already running" and exits with code 0, which is how
the worker's own entry point behaves.
"""

from __future__ import annotations

import sys

from hub_worker.db.lock import SingleInstanceLock


def main() -> int:
    lock = SingleInstanceLock(sys.argv[1], key=int(sys.argv[2]))
    if not lock.acquire():
        print("already running", flush=True)
        return 0
    print("holding", flush=True)
    sys.stdin.read()
    lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
