import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from sqlite_ops_kit import (
    OutreachLedger,
    can_auto_send,
    check_gate_status,
    classify_channel,
    classify_non_code_pause,
    classify_user_agent,
    inspect_and_plan_repairs,
    is_corporate_b2b_email,
    lint_outreach_copy,
    parse_launchd_plist,
    prune_archive,
    rollup_sites,
    run_shift,
    run_with_lock,
    select_lane_base_url,
)


def _start_mock_gate(idle: bool = True):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            payload = {"upstream_ok": True, "in_flight": None if idle else "job-1", "queue_depth_by_priority": {"0": 0, "1": 0 if idle else 1}}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _fmt, *_args) -> None:
            return

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"


class SqliteOpsKitTests(unittest.TestCase):
    def test_multi_window_telemetry_rollup_bots_funnel_refunds_and_pruning(self) -> None:
        self.assertEqual(classify_user_agent("PerplexityBot/1.0"), ("bot", "PerplexityBot", "ai_search"))
        self.assertEqual(classify_user_agent("Mozilla/5.0 Chrome/124.0"), ("human", "human", "human"))
        self.assertEqual(classify_channel("https://chatgpt.com/"), "AI Search & Agents")
        self.assertEqual(classify_channel("", utm_source="reddit", utm_medium="social"), "Social & Communities")

        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        old_ms = int((now - timedelta(days=10)).timestamp() * 1000)
        fresh_ms = int((now - timedelta(hours=2)).timestamp() * 1000)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            con = sqlite3.connect(str(tmp / "rich.sqlite"))
            con.execute("PRAGMA journal_mode=WAL;")
            con.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, ts_ms INTEGER, event_name TEXT, user_agent TEXT, referrer TEXT, utm_source TEXT, utm_medium TEXT);")
            con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, ts_ms INTEGER, status TEXT, amount_cents INTEGER, refunded_cents INTEGER);")
            con.execute("INSERT INTO events (ts_ms, event_name, user_agent, referrer) VALUES (?, 'page_view', 'Mozilla/5.0', 'https://chatgpt.com/')", (fresh_ms,))
            con.execute("INSERT INTO events (ts_ms, event_name, user_agent, referrer) VALUES (?, 'sandbox_query', 'Mozilla/5.0', '')", (fresh_ms,))
            con.execute("INSERT INTO events (ts_ms, event_name, user_agent, referrer) VALUES (?, 'page_view', 'GPTBot/1.0', '')", (old_ms,))
            con.execute("INSERT INTO orders (ts_ms, status, amount_cents, refunded_cents) VALUES (?, 'paid', 10000, 2000)", (fresh_ms,))
            con.execute("INSERT INTO orders (ts_ms, status, amount_cents, refunded_cents) VALUES (?, 'paid', 5000, 0)", (old_ms,))
            con.commit()
            con.close()

            con_s = sqlite3.connect(str(tmp / "simple.sqlite"))
            con_s.execute("PRAGMA journal_mode=WAL;")
            con_s.execute("CREATE TABLE events (id INTEGER PRIMARY KEY);")
            con_s.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, status TEXT, amount_cents INTEGER);")
            con_s.execute("INSERT INTO events DEFAULT VALUES;")
            con_s.execute("INSERT INTO orders (status, amount_cents) VALUES ('paid', 2900);")
            con_s.commit()
            con_s.close()

            snap = rollup_sites(
                [
                    {"id": "rich", "domain": "r.example.com", "db_path": str(tmp / "rich.sqlite")},
                    {"id": "simple", "domain": "s.example.com", "db_path": str(tmp / "simple.sqlite")},
                ],
                tmp / "archive.sqlite",
                tmp / "snapshot.json",
                now_utc=now,
            )
            self.assertEqual(snap["totals"]["events"], 4)
            self.assertEqual(snap["totals"]["gross_cents"], 17900)
            self.assertEqual(snap["totals"]["refunded_cents"], 2000)
            self.assertEqual(snap["totals"]["revenue_cents"], 15900)
            w24 = snap["windows"]["24h"]
            self.assertEqual(w24["gross_cents"], 12900)
            self.assertEqual(w24["net_cents"], 10900)
            self.assertEqual(w24["channels"].get("AI Search & Agents"), 1)
            self.assertEqual(snap["windows"]["all"]["bots_by_category"].get("ai_training"), 1)

            con_a = sqlite3.connect(str(tmp / "archive.sqlite"))
            con_a.execute("INSERT INTO rollup_snapshots (site_id, domain, events, orders, revenue_cents, recorded_at_utc) VALUES ('old', 'o.com', 1, 0, 0, '2025-01-01T00:00:00Z')")
            con_a.commit()
            con_a.close()
            self.assertEqual(prune_archive(tmp / "archive.sqlite", keep_days=90, now_utc=now), 1)

    def test_outreach_compliance_daily_cap_and_queue_export(self) -> None:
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
            tmp = Path(td)
            ledger = OutreachLedger(tmp / "outreach.sqlite")
            try:
                p1, ins1 = ledger.upsert_prospect({"region_slug": "denver", "country_code": "US", "organization_name": "Acme Ops", "contact_email": "ops@acme.example"})
                p2, _ = ledger.upsert_prospect({"region_slug": "austin", "country_code": "US", "organization_name": "Beta Data", "contact_email": "team@beta.example"})
                p3, _ = ledger.upsert_prospect({"region_slug": "toronto", "country_code": "CA", "organization_name": "North Co", "contact_email": "hi@north.example"})
                self.assertTrue(ins1 and p1.startswith("prs_"))
                ledger.suppress("acme.example")
                self.assertTrue(ledger.is_suppressed("alice@acme.example"))
                q = ledger.export_approved_queue(tmp / "queue.json", daily_cap=5)
                self.assertEqual([item["prospect_id"] for item in q], [p2])
                ledger.record_send(p2, "team@beta.example")
                self.assertEqual(ledger.daily_send_count(), 1)
                self.assertFalse(p3 in [item["prospect_id"] for item in q])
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

    def test_etl_lock_shift_runner_gate_probe_and_auto_repair(self) -> None:
        self.assertEqual(select_lane_base_url("http://127.0.0.1:8010", local_hour=14), ("http://127.0.0.1:8010/p2-idle/v1", True))
        self.assertEqual(select_lane_base_url("http://127.0.0.1:8010", local_hour=2), ("http://127.0.0.1:8010/p2/v1", False))

        srv, t, gate_url = _start_mock_gate(idle=True)
        try:
            idle, payload = check_gate_status(gate_url)
            self.assertTrue(idle and payload["upstream_ok"])
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                lockf = tmp / "shift.lock"
                staged = tmp / "staged"
                staged.mkdir()
                res = run_shift(
                    [sys.executable, "-c", f"import pathlib; (pathlib.Path({str(staged)!r}) / 'ds1').mkdir()"],
                    lock_path=lockf,
                    gate_root=gate_url,
                    staged_dir=staged,
                    ledger_path=tmp / "shift.jsonl",
                    finish_gate=lambda dirs: (len(dirs) == 1, "verified"),
                )
                self.assertTrue(res["executed"] and res["finish_gate_ok"])
                self.assertEqual(len(res["touched_dirs"]), 1)
                self.assertTrue((tmp / "shift.jsonl").is_file())

                to_rc = run_with_lock([sys.executable, "-c", "import time; time.sleep(5)"], lock_path=tmp / "l2.lock", timeout_sec=1)
                self.assertEqual(to_rc, 124)

                # Auto-repair plist parsing, non-code pause guard, cooldown, and receipt
                self.assertEqual(classify_non_code_pause("HTTP 429 rate limit exceeded"), "quota_or_rate_limit")
                err_log = tmp / "job1.err.log"
                err_log.write_text("Traceback (most recent call last):\n  File 'x.py', line 1\nValueError: bad col\n", encoding="utf-8")
                plist_p = tmp / "com.example.job1.plist"
                with plist_p.open("wb") as pf:
                    plistlib.dump({"Label": "com.example.job1", "ProgramArguments": ["/usr/bin/python3", "/opt/job1.py"], "StandardErrorPath": str(err_log)}, pf)

                job = parse_launchd_plist(plist_p)
                self.assertEqual(job.label, "com.example.job1")
                ledger_p = tmp / "repairs.jsonl"
                rep1 = inspect_and_plan_repairs([job], ledger_path=ledger_p, dry_run=True, now_epoch=1000.0)
                self.assertEqual(rep1["fixes_attempted"], 1)
                self.assertEqual(rep1["decisions"][0]["action"], "planned_repair")

                rep2 = inspect_and_plan_repairs([job], ledger_path=ledger_p, dry_run=True, cooldown_sec=1800, now_epoch=1500.0)
                self.assertEqual(rep2["decisions"][0]["action"], "skipped_cooldown")
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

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
