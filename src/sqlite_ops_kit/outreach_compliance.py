"""Country opt-in email compliance rules, copy linter, daily send caps, and WAL SQLite suppression ledger."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

OPT_IN_ONLY_COUNTRIES = {"CA", "AU", "JP", "KR", "SG", "NZ"}
CAN_SPAM_COUNTRIES = {"US"}
PERSONAL_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "ymail.com", "hotmail.com", "outlook.com",
    "live.com", "msn.com", "icloud.com", "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com",
}
BANNED_COPY_RE = re.compile(r"\b(fraud|scam|criminal|illegal|crook|guaranteed\s+3x|guaranteed\s+win)\b", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def classify_jurisdiction(country_code: str) -> str:
    cc = str(country_code or "").strip().upper()
    if cc in CAN_SPAM_COUNTRIES:
        return "CAN_SPAM_OPT_OUT"
    if cc in OPT_IN_ONLY_COUNTRIES:
        return "OPT_IN_ONLY_NO_COLD"
    return "STRICT_B2B_REVIEW"


def is_corporate_b2b_email(email: str) -> bool:
    e = str(email or "").strip().lower()
    if not re.match(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", e):
        return False
    local, domain = e.split("@", 1)
    if domain in PERSONAL_EMAIL_DOMAINS:
        return False
    return not any(bad in local for bad in ("noreply", "no-reply", "donotreply", "privacy", "dpo", "abuse", "postmaster", "mailer-daemon"))


def can_auto_send(country_code: str, *, allow_intl_b2b: bool = False) -> tuple[bool, str]:
    regime = classify_jurisdiction(country_code)
    if regime == "CAN_SPAM_OPT_OUT":
        return True, "US CAN-SPAM B2B permitted with opt-out and postal address."
    if regime == "OPT_IN_ONLY_NO_COLD":
        return False, f"Blocked by opt-in law ({country_code.upper()}): inbound/partner portal only."
    if allow_intl_b2b:
        return True, f"Strict corporate B2B review mode enabled for {country_code.upper()}."
    return False, f"Queued for manual B2B review ({country_code.upper()} safe default)."


def lint_outreach_copy(subject: str, body: str) -> list[str]:
    issues: list[str] = []
    m = BANNED_COPY_RE.search(f"{subject}\n{body}")
    if m:
        issues.append(f"Banned term detected: '{m.group(0)}'")
    if "unsubscribe" not in body.lower() and "opt out" not in body.lower() and "reply stop" not in body.lower():
        issues.append("Missing clear opt-out / unsubscribe instruction.")
    if len(subject.strip()) < 8 or len(subject.strip()) > 110:
        issues.append("Subject line must be between 8 and 110 characters.")
    if len(body.strip()) < 60:
        issues.append("Message body is too short.")
    return issues


class OutreachLedger:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS prospects (
                prospect_id TEXT PRIMARY KEY,
                region_slug TEXT NOT NULL,
                country_code TEXT NOT NULL,
                organization_name TEXT NOT NULL,
                contact_email TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'discovered',
                discovered_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS suppression_list (
                email_or_domain TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                added_at_utc TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outreach_send_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                prospect_id TEXT NOT NULL,
                recipient_email TEXT NOT NULL,
                sent_at_utc TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'SENT'
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def suppress(self, email_or_domain: str, reason: str = "unsubscribed") -> None:
        key = str(email_or_domain or "").strip().lower()
        if not key:
            return
        self.conn.execute("INSERT OR REPLACE INTO suppression_list (email_or_domain, reason, added_at_utc) VALUES (?, ?, ?)", (key, reason, utc_now_iso()))
        self.conn.commit()

    def is_suppressed(self, email: str) -> bool:
        e = str(email or "").strip().lower()
        if "@" not in e:
            return False
        dom = e.split("@", 1)[1]
        return self.conn.execute("SELECT 1 FROM suppression_list WHERE email_or_domain IN (?, ?) LIMIT 1", (e, dom)).fetchone() is not None

    def upsert_prospect(self, item: dict[str, Any]) -> tuple[str, bool]:
        raw_key = f"{item['region_slug']}|{item['organization_name']}".lower()
        pid = "prs_" + hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:12]
        exists = self.conn.execute("SELECT 1 FROM prospects WHERE prospect_id = ?", (pid,)).fetchone() is not None
        self.conn.execute(
            "INSERT OR IGNORE INTO prospects (prospect_id, region_slug, country_code, organization_name, contact_email, discovered_at_utc) VALUES (?, ?, ?, ?, ?, ?)",
            (pid, item["region_slug"], item["country_code"].upper(), item["organization_name"], str(item.get("contact_email") or "").lower(), utc_now_iso()),
        )
        self.conn.commit()
        return pid, not exists

    def daily_send_count(self, *, day_utc: str = "") -> int:
        day = day_utc or datetime.now(UTC).strftime("%Y-%m-%d")
        row = self.conn.execute("SELECT COUNT(*) FROM outreach_send_log WHERE sent_at_utc LIKE ?", (f"{day}%",)).fetchone()
        return int(row[0] or 0)

    def record_send(self, prospect_id: str, recipient_email: str, *, sent_at_utc: str = "") -> None:
        ts = sent_at_utc or utc_now_iso()
        self.conn.execute(
            "INSERT INTO outreach_send_log (prospect_id, recipient_email, sent_at_utc, status) VALUES (?, ?, ?, 'SENT')",
            (prospect_id, recipient_email.strip().lower(), ts),
        )
        self.conn.execute("UPDATE prospects SET status = 'sent' WHERE prospect_id = ?", (prospect_id,))
        self.conn.commit()

    def export_approved_queue(self, out_json: Path, *, daily_cap: int = 25, allow_intl_b2b: bool = False) -> list[dict[str, Any]]:
        remaining = max(0, daily_cap - self.daily_send_count())
        rows = self.conn.execute("SELECT * FROM prospects WHERE status = 'discovered' ORDER BY discovered_at_utc ASC").fetchall()
        queue: list[dict[str, Any]] = []
        for r in rows:
            if len(queue) >= remaining:
                break
            email = str(r["contact_email"] or "")
            allowed, _ = can_auto_send(r["country_code"], allow_intl_b2b=allow_intl_b2b)
            if not allowed or not is_corporate_b2b_email(email) or self.is_suppressed(email):
                continue
            queue.append(dict(r))
        out_json = Path(out_json)
        out_json.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_json.with_suffix(out_json.suffix + f".tmp.{os.getpid()}")
        tmp.write_text(json.dumps({"count": len(queue), "remaining_daily_cap": remaining, "items": queue}, indent=2), encoding="utf-8")
        os.replace(tmp, out_json)
        return queue
