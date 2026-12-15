import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from sqlite_ops_kit import (
    OutreachLedger,
    can_auto_send,
    is_corporate_b2b_email,
    lint_outreach_copy,
    rollup_sites,
    run_with_lock,
    select_lane_base_url,
)


class SqliteOpsKitTests(unittest.TestCase):
    def test_telemetry_rollup_aggregates_wal_dbs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            for name, ev_n, amt in [("s1.sqlite", 5, 2900), ("s2.sqlite", 3, 7500)]:
                con = sqlite3.connect(str(tmp / name))
                con.execute("PRAGMA journal_mode=WAL;")
                con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY);")
                con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, amount_cents INTEGER);")
                for _ in range(ev_n):
                    con.execute("INSERT INTO events DEFAULT VALUES;")
                con.execute("INSERT INTO orders (status, amount_cents) VALUES ('paid', ?);", (amt,))
                con.commit()
                con.close()

            snap = rollup_sites(
                [
                    {"id": "site-a", "domain": "a.example.com", "db_path": str(tmp / "s1.sqlite")},
                    {"id": "site-b", "domain": "b.example.com", "db_path": str(tmp / "s2.sqlite")},
                ],
                tmp / "archive.sqlite",
                tmp / "snapshot.json",
            )
            self.assertEqual(snap["totals"]["events"], 8)
            self.assertEqual(snap["totals"]["orders"], 2)
            self.assertEqual(snap["totals"]["revenue_cents"], 10400)
            self.assertTrue((tmp / "snapshot.json").is_file())

    def test_outreach_compliance_and_ledger(self) -> None:
        self.assertFalse(can_auto_send("CA")[0])
        self.assertFalse(can_auto_send("AU")[0])
        self.assertTrue(can_auto_send("US")[0])
        self.assertFalse(is_corporate_b2b_email("owner@gmail.com"))
        self.assertTrue(is_corporate_b2b_email("ops@acme-corp.example"))
        self.assertEqual(
            lint_outreach_copy(
                "Quick dataset note for your team",
                "Hello, here is a verified local update with clear contact information. Reply stop to unsubscribe.",
            ),
            [],
        )
        with tempfile.TemporaryDirectory() as td:
            ledger = OutreachLedger(Path(td) / "outreach.sqlite")
            try:
                pid, inserted = ledger.upsert_prospect({"region_slug": "denver", "country_code": "US", "organization_name": "Acme Ops", "contact_email": "ops@acme.example"})
                self.assertTrue(inserted and pid.startswith("prs_"))
                ledger.suppress("acme.example")
                self.assertTrue(ledger.is_suppressed("alice@acme.example"))
            finally:
                ledger.close()

        cli = subprocess.run(
            [sys.executable, "-m", "sqlite_ops_kit.cli", "check-outreach", "--country", "JP"],
            check=False,
            cwd=ROOT,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
            capture_output=True,
            text=True,
        )
        self.assertEqual(cli.returncode, 0)
        self.assertFalse(json.loads(cli.stdout)["allowed"])

    def test_etl_lock_timeout_and_shift_runner_lanes(self) -> None:
        self.assertEqual(select_lane_base_url("http://127.0.0.1:8010", local_hour=14), ("http://127.0.0.1:8010/p2-idle/v1", True))
        self.assertEqual(select_lane_base_url("http://127.0.0.1:8010", local_hour=2), ("http://127.0.0.1:8010/p2/v1", False))

        with tempfile.TemporaryDirectory() as td:
            lockf = Path(td) / "test.lock"
            ok_rc = run_with_lock([sys.executable, "-c", "print('ok')"], lock_path=lockf, timeout_sec=5)
            self.assertEqual(ok_rc, 0)
            to_rc = run_with_lock([sys.executable, "-c", "import time; time.sleep(5)"], lock_path=lockf, timeout_sec=1)
            self.assertEqual(to_rc, 124)

    def test_hygiene_no_secrets_private_domains_or_dashes(self) -> None:
        banned = ["kopek" + "tides", "altdata" + "feeds", "shinns" + "list", "shinn" + "gov", "livepolitical" + "data", "shinn" + "company", "l5o." + "io", "rentcap" + "atlas"]
        home_pat = re.compile(r"\x2fUsers\x2f")
        ts_pat = re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+\b")
        mit_pat = re.compile(r"\b" + "MI" + r"T\b")
        for p in ROOT.rglob("*"):
            if not p.is_file() or any(part in {".git", "__pycache__", ".venv", "venv", ".pytest_cache"} or part.endswith(".egg-info") for part in p.parts):
                continue
            txt = p.read_text(encoding="utf-8", errors="replace")
            self.assertNotIn("\u2014", txt, f"em-dash in {p}")
            self.assertNotIn("\u2013", txt, f"en-dash in {p}")
            self.assertIsNone(home_pat.search(txt), f"home path in {p}")
            self.assertIsNone(ts_pat.search(txt), f"tailscale IP in {p}")
            self.assertIsNone(mit_pat.search(txt), f"unexpected license term in {p}")
            low = txt.lower()
            for dom in banned:
                self.assertNotIn(dom, low, f"private domain in {p}")


if __name__ == "__main__":
    unittest.main()
