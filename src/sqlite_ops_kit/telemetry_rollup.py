"""Read-only multi-site SQLite WAL telemetry aggregator, multi-window funnel/bot/UTM rollup, and atomic JSON snapshotter."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

AI_BOT_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("oai-searchbot", "OAI-SearchBot", "ai_search"),
    ("chatgpt-user", "ChatGPT-User", "ai_search"),
    ("gptbot", "GPTBot", "ai_training"),
    ("claude-searchbot", "Claude-SearchBot", "ai_search"),
    ("claudebot", "ClaudeBot", "ai_training"),
    ("perplexitybot", "PerplexityBot", "ai_search"),
    ("perplexity-user", "Perplexity-User", "ai_search"),
    ("google-extended", "Google-Extended", "ai_training"),
    ("bytespider", "Bytespider", "ai_training"),
    ("ccbot", "CCBot", "ai_training"),
)
SEARCH_BOT_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("googlebot", "Googlebot", "search_engine"),
    ("bingbot", "Bingbot", "search_engine"),
    ("duckduckbot", "DuckDuckBot", "search_engine"),
    ("twitterbot", "Twitterbot", "social_preview"),
    ("linkedinbot", "LinkedInBot", "social_preview"),
    ("ahrefsbot", "AhrefsBot", "seo_monitor"),
    ("semrushbot", "SemrushBot", "seo_monitor"),
)
AI_REFERRERS: frozenset[str] = frozenset({"chatgpt.com", "chat.openai.com", "perplexity.ai", "claude.ai", "gemini.google.com"})
SEARCH_REFERRERS: frozenset[str] = frozenset({"google.com", "bing.com", "duckduckgo.com", "search.brave.com", "kagi.com"})
SOCIAL_REFERRERS: frozenset[str] = frozenset({"x.com", "t.co", "linkedin.com", "reddit.com", "news.ycombinator.com", "github.com", "youtube.com"})

FUNNEL_CHECKOUT_EVENTS: frozenset[str] = frozenset({"checkout_start", "begin_checkout", "stripe_checkout_start"})
FUNNEL_INTENT_EVENTS: frozenset[str] = frozenset({"sandbox_query", "api_key_copy", "pricing_view", "dataset_download"})
FUNNEL_ENGAGED_EVENTS: frozenset[str] = frozenset({"scroll_50", "scroll_75", "tab_switch", "filter_apply"})


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_user_agent(ua: str) -> tuple[str, str, str]:
    low = (ua or "").strip().lower()
    if not low:
        return "human", "human", "human"
    for needle, name, cat in AI_BOT_PATTERNS:
        if needle in low:
            return "bot", name, cat
    for needle, name, cat in SEARCH_BOT_PATTERNS:
        if needle in low:
            return "bot", name, cat
    if "bot/" in low or "crawler" in low or "spider" in low:
        return "bot", "generic_bot", "crawler"
    return "human", "human", "human"


def classify_channel(referrer: str = "", utm_source: str = "", utm_medium: str = "") -> str:
    src = (utm_source or "").strip().lower()
    med = (utm_medium or "").strip().lower()
    ref_host = (urlparse(referrer or "").hostname or "").lower().removeprefix("www.")
    if src in {"chatgpt", "perplexity", "claude"} or ref_host in AI_REFERRERS:
        return "AI Search & Agents"
    if med in {"organic", "search"} or ref_host in SEARCH_REFERRERS or ref_host.startswith("google."):
        return "Organic Search"
    if med in {"social", "community"} or ref_host in SOCIAL_REFERRERS:
        return "Social & Communities"
    if not ref_host and not src:
        return "Direct / None"
    return "Other Referral"


def _parse_row_dt(raw: Any, now: datetime) -> datetime:
    if isinstance(raw, (int, float)) and raw > 0:
        sec = float(raw) / 1000.0 if raw > 1e11 else float(raw)
        return datetime.fromtimestamp(sec, tz=UTC)
    if isinstance(raw, str) and raw.strip():
        txt = raw.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(txt)
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return now


def _empty_window() -> dict[str, Any]:
    return {
        "events": 0,
        "human_events": 0,
        "bot_events": 0,
        "bots_by_category": {},
        "channels": {},
        "funnel": {"visits": 0, "engaged": 0, "high_intent": 0, "checkout_start": 0, "paid": 0},
        "orders": 0,
        "gross_cents": 0,
        "refunded_cents": 0,
        "net_cents": 0,
    }


def _read_site_metrics(db_path: Path, *, now_utc: datetime | None = None) -> dict[str, Any]:
    now = now_utc or datetime.now(UTC)
    cutoffs = {
        "24h": now - timedelta(hours=24),
        "7d": now - timedelta(days=7),
        "30d": now - timedelta(days=30),
        "all": datetime(1970, 1, 1, tzinfo=UTC),
    }
    windows = {k: _empty_window() for k in cutoffs}
    if not db_path.is_file():
        return {"events": 0, "orders": 0, "revenue_cents": 0, "windows": windows}

    uri = f"file:{db_path}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    con.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "events" in tables:
            cols = {r["name"] for r in con.execute("PRAGMA table_info(events)").fetchall()}
            ts_col = "ts_ms" if "ts_ms" in cols else ("created_at_utc" if "created_at_utc" in cols else ("created_at" if "created_at" in cols else ""))
            ev_col = "event_name" if "event_name" in cols else ("event_type" if "event_type" in cols else "")
            ua_col = "user_agent" if "user_agent" in cols else ""
            ref_col = "referrer" if "referrer" in cols else ""
            utm_s_col = "utm_source" if "utm_source" in cols else ""
            utm_m_col = "utm_medium" if "utm_medium" in cols else ""

            sel = [
                f"{ts_col} AS _ts" if ts_col else "NULL AS _ts",
                f"{ev_col} AS _ev" if ev_col else "'page_view' AS _ev",
                f"{ua_col} AS _ua" if ua_col else "'' AS _ua",
                f"{ref_col} AS _ref" if ref_col else "'' AS _ref",
                f"{utm_s_col} AS _us" if utm_s_col else "'' AS _us",
                f"{utm_m_col} AS _um" if utm_m_col else "'' AS _um",
            ]
            for r in con.execute(f"SELECT {', '.join(sel)} FROM events"):
                ev_dt = _parse_row_dt(r["_ts"], now)
                t_cls, _, b_cat = classify_user_agent(str(r["_ua"] or ""))
                chan = classify_channel(str(r["_ref"] or ""), str(r["_us"] or ""), str(r["_um"] or ""))
                ev_name = str(r["_ev"] or "page_view").strip().lower()
                for wkey, cutoff in cutoffs.items():
                    if ev_dt < cutoff:
                        continue
                    w = windows[wkey]
                    w["events"] += 1
                    if t_cls == "bot":
                        w["bot_events"] += 1
                        w["bots_by_category"][b_cat] = w["bots_by_category"].get(b_cat, 0) + 1
                    else:
                        w["human_events"] += 1
                        w["channels"][chan] = w["channels"].get(chan, 0) + 1
                        if ev_name in FUNNEL_CHECKOUT_EVENTS:
                            w["funnel"]["checkout_start"] += 1
                        elif ev_name in FUNNEL_INTENT_EVENTS:
                            w["funnel"]["high_intent"] += 1
                        elif ev_name in FUNNEL_ENGAGED_EVENTS:
                            w["funnel"]["engaged"] += 1
                        else:
                            w["funnel"]["visits"] += 1

        if "orders" in tables:
            ocols = {r["name"] for r in con.execute("PRAGMA table_info(orders)").fetchall()}
            ts_col = "ts_ms" if "ts_ms" in ocols else ("created_at_utc" if "created_at_utc" in ocols else ("created_at" if "created_at" in ocols else ""))
            ref_col = "refunded_cents" if "refunded_cents" in ocols else "0"
            osel = [
                f"{ts_col} AS _ts" if ts_col else "NULL AS _ts",
                "status",
                "COALESCE(amount_cents, 0) AS _amt",
                f"COALESCE({ref_col}, 0) AS _refamt",
            ]
            for r in con.execute(f"SELECT {', '.join(osel)} FROM orders WHERE status IN ('paid', 'refunded')"):
                o_dt = _parse_row_dt(r["_ts"], now)
                amt = int(r["_amt"] or 0)
                ref_amt = int(r["_refamt"] or 0)
                if r["status"] == "refunded" and ref_amt == 0:
                    ref_amt = amt
                for wkey, cutoff in cutoffs.items():
                    if o_dt < cutoff:
                        continue
                    w = windows[wkey]
                    if r["status"] == "paid":
                        w["orders"] += 1
                        w["funnel"]["paid"] += 1
                        w["gross_cents"] += amt
                    w["refunded_cents"] += ref_amt
                    w["net_cents"] = w["gross_cents"] - w["refunded_cents"]
    finally:
        con.close()

    all_w = windows["all"]
    return {
        "events": all_w["events"],
        "orders": all_w["orders"],
        "revenue_cents": all_w["net_cents"],
        "windows": windows,
    }


def prune_archive(archive_db: Path, *, keep_days: int = 90, now_utc: datetime | None = None) -> int:
    if not archive_db.is_file():
        return 0
    now = now_utc or datetime.now(UTC)
    cutoff = (now - timedelta(days=max(1, keep_days))).strftime("%Y-%m-%dT%H:%M:%SZ")
    con = sqlite3.connect(str(archive_db), timeout=15.0)
    try:
        cur = con.execute("DELETE FROM rollup_snapshots WHERE recorded_at_utc < ?", (cutoff,))
        con.commit()
        return int(cur.rowcount or 0)
    finally:
        con.close()


def rollup_sites(
    sites: list[dict[str, str]],
    archive_db: Path,
    snapshot_json: Path,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    archive_db = Path(archive_db)
    snapshot_json = Path(snapshot_json)
    archive_db.parent.mkdir(parents=True, exist_ok=True)
    snapshot_json.parent.mkdir(parents=True, exist_ok=True)

    now_dt = now_utc or datetime.now(UTC)
    now = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    per_site: list[dict[str, Any]] = []
    totals = {"events": 0, "orders": 0, "revenue_cents": 0, "gross_cents": 0, "refunded_cents": 0}
    agg_windows = {k: _empty_window() for k in ("24h", "7d", "30d", "all")}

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
            metrics = _read_site_metrics(Path(s["db_path"]), now_utc=now_dt)
            con.execute(
                "INSERT INTO rollup_snapshots (site_id, domain, events, orders, revenue_cents, recorded_at_utc) VALUES (?, ?, ?, ?, ?, ?)",
                (sid, dom, metrics["events"], metrics["orders"], metrics["revenue_cents"], now),
            )
            per_site.append({"id": sid, "domain": dom, **metrics})
            totals["events"] += metrics["events"]
            totals["orders"] += metrics["orders"]
            totals["revenue_cents"] += metrics["revenue_cents"]
            all_w = metrics["windows"]["all"]
            totals["gross_cents"] += all_w["gross_cents"]
            totals["refunded_cents"] += all_w["refunded_cents"]
            for wk, dst in agg_windows.items():
                src = metrics["windows"][wk]
                for scalar in ("events", "human_events", "bot_events", "orders", "gross_cents", "refunded_cents", "net_cents"):
                    dst[scalar] += src[scalar]
                for fk in dst["funnel"]:
                    dst["funnel"][fk] += src["funnel"][fk]
                for bcat, bcnt in src["bots_by_category"].items():
                    dst["bots_by_category"][bcat] = dst["bots_by_category"].get(bcat, 0) + bcnt
                for cname, ccnt in src["channels"].items():
                    dst["channels"][cname] = dst["channels"].get(cname, 0) + ccnt
        con.commit()
    finally:
        con.close()

    snapshot = {"generated_at_utc": now, "totals": totals, "windows": agg_windows, "sites": per_site}
    tmp = snapshot_json.with_suffix(snapshot_json.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(snapshot, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, snapshot_json)
    return snapshot
