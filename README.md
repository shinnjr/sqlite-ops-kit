# sqlite-ops-kit

Multi-site read-only WAL SQLite telemetry rollup (24h/7d/30d/all windows, bot/AI-search classification, funnel conversion, UTM/referrer channels, gross/refund/net revenue, 90-day pruning), exclusive `fcntl.flock` + process-group timeout locks, `gpu-gate` idle shift runner, bounded LaunchAgent log auto-repair worker, and B2B outreach compliance + suppression ledger.

## Modules

- **`telemetry_rollup`**: Read-only WAL inspection across `24h`, `7d`, `30d`, and `all` windows with AI/search/social bot detection, conversion funnel tracking, UTM attribution, refund netting, and `prune_archive`.
- **`shift_runner`**: `gpu-gate` `/status` probing, daytime/overnight lane routing (`p2-idle` vs `p2`), non-blocking slot locks, process-group timeout termination, staged directory diff detection, and JSONL receipts.
- **`auto_repair`**: Parses `plist` definitions, extracts tracebacks, pauses cleanly on auth/quota/network failures instead of thrashing code, enforces cooldowns and run caps, and writes repair receipts.
- **`outreach_compliance`**: Country-aware opt-in/CAN-SPAM gate, corporate email verifier, daily send caps, approved queue JSON export, and suppression ledger.
- **`etl_lock`**: Exclusive `flock` mutex + clean `SIGTERM`/`SIGKILL` process-group timeout reaper.

## Quick Start

```bash
git clone https://github.com/shinnjr/sqlite-ops-kit.git
cd sqlite-ops-kit
PYTHONPATH=src python3 -m sqlite_ops_kit.cli check-outreach --country US
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

All Rights Reserved (Source-Available, View-Only). See [LICENSE](LICENSE).
