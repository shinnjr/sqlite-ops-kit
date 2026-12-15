"""Exclusive fcntl.flock ETL mutex & hard wall-clock process-group timeout wrapper."""

from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import subprocess
import time
from pathlib import Path


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        pgid = os.getpgid(proc.pid)
    except OSError:
        pgid = proc.pid
    for sig, wait_sec in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 1.0)):
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(pgid, sig)
        deadline = time.monotonic() + wait_sec
        while time.monotonic() < deadline:
            if proc.poll() is not None and not _group_alive(pgid):
                break
            time.sleep(0.1)
        if proc.poll() is not None and not _group_alive(pgid):
            break
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=1.0)


def run_with_lock(cmd: list[str], *, lock_path: Path, timeout_sec: int = 2700, non_blocking: bool = False) -> int:
    lock_path = Path(lock_path).expanduser()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
    try:
        try:
            fcntl.flock(fd, flags)
        except BlockingIOError:
            return 0
        proc = subprocess.Popen(cmd, start_new_session=True)
        try:
            rc = proc.wait(timeout=timeout_sec if timeout_sec > 0 else None)
            return (128 + (-rc)) if rc < 0 else rc
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            return 124
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
