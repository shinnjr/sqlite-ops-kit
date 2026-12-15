"""CLI entrypoint for sqlite-ops-kit."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .auto_repair import inspect_and_plan_repairs, parse_launchd_plist
from .etl_lock import run_with_lock
from .outreach_compliance import can_auto_send, classify_jurisdiction
from .telemetry_rollup import rollup_sites


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite ops rollup, outreach compliance, shift runner, auto-repair, and ETL lock CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_co = sub.add_parser("check-outreach", help="Check country B2B outreach compliance")
    p_co.add_argument("--country", required=True)

    p_ro = sub.add_parser("rollup", help="Roll up site SQLite telemetry from JSON config")
    p_ro.add_argument("--config", required=True)

    p_ar = sub.add_parser("inspect-plist", help="Inspect a LaunchAgent plist and plan bounded repairs (--dry-run)")
    p_ar.add_argument("--plist", required=True)

    p_lk = sub.add_parser("lock", help="Run a command under flock + hard timeout")
    p_lk.add_argument("--lockfile", required=True)
    p_lk.add_argument("--timeout", type=int, default=600)
    p_lk.add_argument("cmd_args", nargs=argparse.REMAINDER)

    args = parser.parse_args(argv)
    if args.cmd == "check-outreach":
        allowed, reason = can_auto_send(args.country)
        print(json.dumps({"country": args.country.upper(), "regime": classify_jurisdiction(args.country), "allowed": allowed, "reason": reason}, indent=2))
        return 0
    if args.cmd == "rollup":
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        snap = rollup_sites(cfg["sites"], Path(cfg["archive_db"]), Path(cfg["snapshot_json"]))
        print(json.dumps(snap, indent=2))
        return 0
    if args.cmd == "inspect-plist":
        spec = parse_launchd_plist(Path(args.plist))
        res = inspect_and_plan_repairs([spec], dry_run=True)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "lock":
        cmd = [c for c in args.cmd_args if c != "--"] if args.cmd_args and args.cmd_args[0] == "--" else args.cmd_args
        if not cmd:
            return 2
        return run_with_lock(cmd, lock_path=Path(args.lockfile), timeout_sec=args.timeout)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
