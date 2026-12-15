"""Bounded self-healing background job & LaunchAgent log inspector with non-code pause guards."""

from __future__ import annotations

import json
import plistlib
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

NON_CODE_PAUSE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("auth_expired", re.compile(r"(unauthorized|invalid_grant|token\s+expired|http\s+401|http\s+403)", re.IGNORECASE)),
    ("quota_or_rate_limit", re.compile(r"(rate\s*limit|too\s+many\s+requests|quota\s+exceeded|http\s+429|out\s+of\s+credits)", re.IGNORECASE)),
    ("network_unreachable", re.compile(r"(connection\s+refused|name\s+resolution|nodename\s+nor\s+servname|timed\s+out)", re.IGNORECASE)),
)


@dataclass(frozen=True)
class JobSpec:
    label: str
    script_path: Path | None
    log_paths: tuple[Path, ...]


def parse_launchd_plist(plist_path: Path) -> JobSpec:
    """Parse a macOS LaunchAgent `.plist` XML/binary file for Label, ProgramArguments script, and log paths."""
    with Path(plist_path).open("rb") as fh:
        data = plistlib.load(fh)
    label = str(data.get("Label") or Path(plist_path).stem)
    prog_args = data.get("ProgramArguments") or []
    script_path: Path | None = None
    for arg in prog_args:
        s = str(arg)
        if s.endswith((".py", ".sh", ".mjs")):
            script_path = Path(s)
            break
    logs = []
    for k in ("StandardErrorPath", "StandardOutPath"):
        if data.get(k):
            logs.append(Path(str(data[k])))
    return JobSpec(label=label, script_path=script_path, log_paths=tuple(logs))


def classify_non_code_pause(log_text: str) -> str:
    """Return pause category if log tail shows an external auth, quota, or network outage rather than a code bug."""
    tail = (log_text or "")[-4000:]
    for reason, pat in NON_CODE_PAUSE_PATTERNS:
        if pat.search(tail):
            return reason
    return ""


def extract_failure_excerpt(log_text: str, max_chars: int = 2400) -> str:
    txt = (log_text or "").strip()
    if not txt:
        return ""
    idx = txt.rfind("Traceback (most recent call last):")
    if idx >= 0:
        return txt[idx : idx + max_chars].strip()
    return txt[-max_chars:].strip()


def inspect_and_plan_repairs(
    jobs: list[JobSpec],
    *,
    ledger_path: Path | None = None,
    dry_run: bool = True,
    cooldown_sec: int = 1800,
    max_fixes_per_run: int = 2,
    repair_fn: Callable[[JobSpec, str], dict[str, Any]] | None = None,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    """Inspect job logs for tracebacks, pause external outages, enforce cooldowns, and emit receipts."""
    now = now_epoch if now_epoch is not None else time.time()
    recent_labels: dict[str, float] = {}
    if ledger_path and Path(ledger_path).is_file():
        for ln in Path(ledger_path).read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
                recent_labels[rec["label"]] = max(recent_labels.get(rec["label"], 0.0), float(rec.get("ts_epoch", 0.0)))
            except (json.JSONDecodeError, KeyError, ValueError):
                continue

    decisions: list[dict[str, Any]] = []
    fixes_attempted = 0
    for job in jobs:
        combined_logs = "\n".join(p.read_text(encoding="utf-8", errors="replace")[-6000:] for p in job.log_paths if p.is_file())
        pause_reason = classify_non_code_pause(combined_logs)
        excerpt = extract_failure_excerpt(combined_logs)
        has_error = "traceback" in excerpt.lower() or "error:" in excerpt.lower() or "syntaxerror" in excerpt.lower()
        if not has_error and not pause_reason:
            decisions.append({"label": job.label, "action": "healthy"})
            continue
        if pause_reason:
            decisions.append({"label": job.label, "action": "paused_non_code", "reason": pause_reason})
            continue
        last_ts = recent_labels.get(job.label)
        if last_ts is not None and (now - last_ts) < cooldown_sec:
            decisions.append({"label": job.label, "action": "skipped_cooldown"})
            continue
        if fixes_attempted >= max_fixes_per_run:
            decisions.append({"label": job.label, "action": "skipped_run_cap"})
            continue

        entry: dict[str, Any] = {
            "ts_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "ts_epoch": round(now, 3),
            "label": job.label,
            "script_path": str(job.script_path) if job.script_path else "",
            "excerpt": excerpt[:600],
            "dry_run": dry_run,
            "action": "planned_repair" if dry_run else "applied_repair",
        }
        if not dry_run and repair_fn is not None:
            outcome = repair_fn(job, excerpt)
            entry["outcome"] = outcome
        fixes_attempted += 1
        decisions.append(entry)
        if ledger_path is not None:
            lp = Path(ledger_path)
            lp.parent.mkdir(parents=True, exist_ok=True)
            with lp.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")

    return {"inspected": len(jobs), "fixes_attempted": fixes_attempted, "decisions": decisions}
