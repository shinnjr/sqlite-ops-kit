# sqlite-ops-kit

Four zero-dependency stdlib Python operational utilities extracted from production hosts:

1. **`telemetry_rollup`**: Read-only multi-site SQLite WAL telemetry & order aggregator rolling normalized counters into one central SQLite archive + atomic JSON snapshot.
2. **`outreach_compliance`**: Country-aware B2B email compliance firewall (blocks automated outreach in opt-in jurisdictions `CA`, `AU`, `JP`, `KR`, `SG`, `NZ`; checks US CAN-SPAM unsubscribe & copy hygiene; manages SQLite suppression/dedupe ledger).
3. **`etl_lock`**: Exclusive `fcntl.flock` mutex + hard wall-clock process-group (`SIGTERM -> SIGKILL`) timeout wrapper for batch ETL jobs.
4. **`shift_runner`**: Single-slot `flock` LLM batch runner that yields during daytime interactive hours (`gpu-gate` idle lane) and runs full speed overnight.

## Quick Start

```bash
git clone https://github.com/shinnjr/sqlite-ops-kit.git
cd sqlite-ops-kit
PYTHONPATH=src python3 -m sqlite_ops_kit.cli check-outreach --country CA
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

All Rights Reserved (Source-Available, View-Only). See [LICENSE](LICENSE).
