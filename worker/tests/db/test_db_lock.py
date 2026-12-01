"""Single-instance lock (design 7.12): one holder; a second process exits cleanly; the lock frees
when the holder's connection dies."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_worker.db import AlreadyRunning, SingleInstanceLock

HOLDER = Path(__file__).resolve().parent / "lock_holder.py"


@pytest.fixture
def key() -> int:
    # A key per test process keeps parallel test runs on one server apart from each other
    # and from a real worker.
    return 0x7E57_0000_0000 + os.getpid()


def _start_holder(url: str, key: int) -> subprocess.Popen:
    proc = subprocess.Popen(
        [sys.executable, str(HOLDER), url, str(key)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    line = proc.stdout.readline().strip()
    assert line == "holding", (line, proc.stderr.read() if proc.poll() is not None else "")
    return proc


def _wait_acquire(lock: SingleInstanceLock, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if lock.acquire():
            return True
        time.sleep(0.2)
    return False


def test_one_holder_at_a_time_in_process(su, worker_url, key):
    first = SingleInstanceLock(worker_url, key=key)
    second = SingleInstanceLock(worker_url, key=key)
    try:
        assert first.acquire()
        assert first.is_held()
        assert not second.acquire()
        with pytest.raises(AlreadyRunning):
            second.acquire_or_raise()
        first.release()
        assert not first.is_held()
        assert second.acquire()
    finally:
        first.release()
        second.release()


def test_second_process_exits_cleanly(su, worker_url, key):
    holder = _start_holder(worker_url, key)
    try:
        second = subprocess.run(
            [sys.executable, str(HOLDER), worker_url, str(key)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert second.returncode == 0
        assert second.stdout.strip() == "already running"
    finally:
        holder.kill()
        holder.wait(timeout=30)


def test_lock_frees_when_the_holder_process_dies(su, worker_url, key):
    holder = _start_holder(worker_url, key)
    lock = SingleInstanceLock(worker_url, key=key)
    try:
        assert not lock.acquire()
        holder.kill()  # no clean release: the session ends with the process
        holder.wait(timeout=30)
        assert _wait_acquire(lock)
    finally:
        lock.release()
        if holder.poll() is None:
            holder.kill()


def test_lock_frees_when_the_server_ends_the_holder_session(su, worker_url, key):
    holder = SingleInstanceLock(worker_url, key=key, application_name="hub-worker-lock-victim")
    other = SingleInstanceLock(worker_url, key=key)
    try:
        assert holder.acquire()
        assert not other.acquire()
        su.execute(
            "select pg_terminate_backend(pid) from pg_stat_activity "
            "where application_name = 'hub-worker-lock-victim' and pid <> pg_backend_pid()"
        )
        assert _wait_acquire(other)
        assert not holder.is_held()  # the old holder can tell it lost the lock and must stop
    finally:
        holder.release()
        other.release()
