"""Read-only multi-site SQLite WAL telemetry aggregator & atomic JSON snapshotter."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_site_counts(db_path: Path) -> dict[str, int]:
    if not db_path.is_file():
        return {"events": 0, "orders": 0, "revenue_cents": 0}
    uri = f"file:{db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        events = int(con.execute("SELECT COUNT(*) FROM events").fetchone()[0]) if "events" in tables else 0
        if "orders" in tables:
            row = con.execute("SELECT COUNT(*), COALESCE(SUM(amount_cents), 0) FROM orders WHERE status = 'paid'").fetchone()
            orders, rev = int(row[0] or 0), int(row[1] or 0)
        else:
            orders, rev = 0, 0
        return {"events": events, "orders": orders, "revenue_cents": rev}
    finally:
        con.close()


def rollup_sites(sites: list[dict[str, str]], archive_db: Path, snapshot_json: Path) -> dict[str, Any]:
    archive_db = Path(archive_db)
    snapshot_json = Path(snapshot_json)
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    snapshot_json.parent.mkdir(parents=True, exist_ok=True)

    now = utc_now_iso()
    per_site: list[dict[str, Any]] = []
    totals = {"events": 0, "orders": 0, "revenue_cents": 0}

    con = sqlite3.connect(str(archive_db), timeout=15.0)
    try:
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute(
            """
            CREATE TABLE IF NOT EXISTS rollup_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                events INTEGER NOT NULL,
                orders INTEGER NOT NULL,
                revenue_cents INTEGER NOT NULL,
                recorded_at_utc TEXT NOT NULL
            )
            """
        )
        for s in sites:
            sid = str(s["id"])
            dom = str(s.get("domain") or sid)
            counts = _read_site_counts(Path(s["db_path"]))
            con.execute(
                "INSERT INTO rollup_snapshots (site_id, domain, events, orders, revenue_cents, recorded_at_utc) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, dom, counts["events"], counts["orders"], counts["revenue_cents"], now),
            )
            per_site.append({"id": sid, "domain": dom, **counts})
            totals["events"] += counts["events"]
            totals["orders"] += counts["orders"]
            totals["revenue_cents"] += counts["revenue_cents"]
        con.commit()
    finally:
        con.close()

    snapshot = {"generated_at_utc": now, "totals": totals, "sites": per_site}
    tmp = snapshot_json.with_suffix(snapshot_json.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, snapshot_json)
    return snapshot
