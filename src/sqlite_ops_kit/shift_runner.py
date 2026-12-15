"""Idle-yielding local LLM shift lane selector, gpu-gate health prober, lock/process-group runner, and ledger."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def select_lane_base_url(
    gate_root: str,
    *,
    local_hour: int | None = None,
    force_lane: str | None = None,
    daytime_start_hour: int = 6,
    daytime_end_hour: int = 22,
) -> tuple[str, bool]:
    """Return `(base_url, is_daytime_idle_mode)` routing daytime batch work to `/p2-idle/v1`."""
    root = gate_root.rstrip("/")
    if force_lane in {"p2", "p2-idle", "p1", "p0"}:
        return f"{root}/{force_lane}/v1", force_lane == "p2-idle"
    hr = datetime.now().hour if local_hour is None else int(local_hour)
    if daytime_start_hour <= hr < daytime_end_hour:
        return f"{root}/p2-idle/v1", True
    return f"{root}/p2/v1", False


def check_gate_status(gate_root: str, *, timeout_sec: float = 3.0) -> tuple[bool, dict[str, Any]]:
    """Query `gpu-gate /status` (falling back to `/health`) and return `(is_idle, payload)`."""
    base = gate_root.rstrip("/")
    last_err = ""
    for suffix in ("/status", "/health"):
        try:
            with urllib.request.urlopen(f"{base}{suffix}", timeout=timeout_sec) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not data.get("upstream_ok", True):
                return False, data
            q = data.get("queue_depth_by_priority") or {}
            queued_high = int(q.get("0", 0)) + int(q.get("1", 0))
            is_idle = data.get("in_flight") is None and queued_high == 0
            return is_idle, data
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = str(exc)
    return False, {"error": last_err}


@contextlib.contextmanager
def try_single_slot_lock(lock_path: Path):
    """Acquire non-blocking exclusive flock; yields True if acquired, False if another shift owns the slot."""
    lock_path = Path(lock_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()} {datetime.now(UTC).isoformat()}\n".encode("ascii"))
        yield True
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def run_process_group(cmd: list[str], *, timeout_sec: int, env: dict[str, str] | None = None) -> tuple[int, str, str, bool]:
    """Run cmd in its own process group; cleanly SIGTERM/SIGKILL whole tree on timeout."""
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
        start_new_session=True,
    )
    try:
        stdout_text, stderr_text = proc.communicate(timeout=max(1, timeout_sec))
        return proc.returncode, stdout_text or "", stderr_text or "", False
    except subprocess.TimeoutExpired:
        for sig, grace in ((signal.SIGTERM, 3), (signal.SIGKILL, 3)):
            with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
                os.killpg(proc.pid, sig)
            try:
                stdout_text, stderr_text = proc.communicate(timeout=grace)
                break
            except subprocess.TimeoutExpired:
                stdout_text, stderr_text = "", ""
        else:
            stdout_text, stderr_text = "", ""
        stderr_text = (stderr_text or "") + f"\nTimed out after {timeout_sec}s"
        return 124, stdout_text or "", stderr_text, True


def is_transient_model_error(stdout_text: str, stderr_text: str) -> bool:
    blob = f"{stdout_text}\n{stderr_text}"
    return ("Repetition Detected" in blob and "Response Stopped" in blob) or ("context length exceeded" in blob.lower())


def snapshot_staged_mtimes(staged_dir: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    if not staged_dir.is_dir():
        return out
    for p in staged_dir.iterdir():
        if p.is_dir() and not p.name.startswith("."):
            mtimes = [p.stat().st_mtime]
            for child in p.iterdir():
                if child.is_file():
                    mtimes.append(child.stat().st_mtime)
            out[p.name] = max(mtimes)
    return out


def find_touched_staged_dirs(before: dict[str, float], staged_dir: Path) -> list[Path]:
    after = snapshot_staged_mtimes(staged_dir)
    return [staged_dir / name for name, mtime in sorted(after.items()) if name not in before or mtime > before[name] + 0.01]


def run_shift(
    cmd: list[str],
    *,
    lock_path: Path,
    gate_root: str = "",
    staged_dir: Path | None = None,
    ledger_path: Path | None = None,
    timeout_sec: int = 900,
    finish_gate: Callable[[list[Path]], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Execute a bounded P2 shift under mutex lock, optional gate probe, and JSONL ledger recording."""
    gate_info: dict[str, Any] = {}
    if gate_root:
        is_idle, gate_info = check_gate_status(gate_root)
        if not is_idle and "error" not in gate_info:
            return {"executed": False, "skipped_reason": "gate_busy", "gate": gate_info, "rc": 0}

    before_mtimes = snapshot_staged_mtimes(staged_dir) if staged_dir else {}
    with try_single_slot_lock(lock_path) as acquired:
        if not acquired:
            return {"executed": False, "skipped_reason": "slot_locked", "rc": 0}
        rc, out, err, timed_out = run_process_group(cmd, timeout_sec=timeout_sec)

    touched = find_touched_staged_dirs(before_mtimes, staged_dir) if staged_dir else []
    gate_ok, gate_note = (True, "")
    if finish_gate is not None and touched:
        gate_ok, gate_note = finish_gate(touched)

    transient = is_transient_model_error(out, err)
    summary = {
        "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "executed": True,
        "rc": rc,
        "timed_out": timed_out,
        "transient_model_error": transient,
        "touched_dirs": [str(p) for p in touched],
        "finish_gate_ok": gate_ok,
        "finish_gate_note": gate_note,
        "stdout_tail": out.strip()[-500:],
        "stderr_tail": err.strip()[-500:],
    }
    if ledger_path is not None:
        lp = Path(ledger_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        with lp.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary) + "\n")
    return summary
