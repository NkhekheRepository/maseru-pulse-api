"""Data governance: PII redaction, publication policy, claim firewall and retention."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import Settings

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
# Lesotho mobile numbers: 8 digits, optionally +266 and separators.
PHONE_RE = re.compile(r"(?:(?:\+|00)\s*266[\s-]?)?\b\d{4}[\s-]?\d{4}\b")
REDACTED = "[redacted]"


def detect_pii(text: str | None) -> dict:
    if not text:
        return {"has_pii": False, "email": [], "phone": []}
    emails = EMAIL_RE.findall(text)
    phones = PHONE_RE.findall(text)
    return {"has_pii": bool(emails or phones), "email": emails, "phone": phones}


def redact_text(text: str | None) -> str | None:
    """Remove e-mail addresses and phone-number-shaped strings from free text."""
    if text is None:
        return None
    cleaned = EMAIL_RE.sub(REDACTED, text)
    cleaned = PHONE_RE.sub(REDACTED, cleaned)
    return cleaned


def scan_event(con, event_id: str) -> dict:
    """Report free-text order_ref fields that contain PII (should be zero after capture redaction)."""
    rows = con.execute(
        "SELECT receipt_number, order_ref FROM receipts WHERE event_id = ? AND order_ref IS NOT NULL AND order_ref != ''",
        (event_id,),
    ).fetchall()
    hits = []
    for r in rows:
        res = detect_pii(r["order_ref"])
        if res["has_pii"]:
            hits.append(r["receipt_number"])
    return {"free_text_rows": len(rows), "pii_hits": len(hits), "hit_receipts": hits}


def policy(settings: Settings) -> dict:
    return {
        "version": "1.0",
        "principles": [
            "Aggregates only on every external surface; no row-level transaction or observation endpoints.",
            "k-anonymity floor applies to every published cell; small cells are suppressed.",
            "Complementary suppression prevents recovering a single suppressed cell by differencing.",
            "Personal data is minimised: no customer names, phone numbers or e-mail addresses stored; free-text labels are redacted on capture.",
            "Staff identifiers are pseudonymous references only (no names in reports).",
            "Market observations are public posts only; asking prices are labelled as asking prices, never as sale prices.",
            "Human approval is required before any external publication of an index, MWEP extract or client claim.",
        ],
        "external_surface": "aggregates_only",
        "k_anonymity_min": settings.k_anonymity,
        "min_cell": settings.min_cell,
        "min_confidence": settings.min_confidence,
        "row_level_api": False,
        "api": {
            "host": settings.get("api.host", "127.0.0.1"),
            "port": settings.get("api.port", 8430),
            "auth": "permitting none; localhost bind only; read-only",
            "write_path": "local CLI (pulse capture / import); not exposed over HTTP",
        },
        "pii": {
            "stored_direct_identifiers": [],
            "pseudonymous": ["staff_ref", "post_ref_hash (sha256)"],
            "free_text_fields": ["receipts.order_ref (redacted on capture)"],
            "customer_fields": ["receipts.customer_id (optional; NULL in evidenced events)"],
        },
        "retention": {
            "raw_extract_days": settings.get("retention.raw_extract_days", 730),
            "report_days": settings.get("retention.report_days", 730),
            "deletion": "manual, approved, logged in the audit chain",
        },
        "audit": {"mechanism": "append-only hash-chained audit_log", "update_in_place": False},
        "secrets": {
            "storage": "environment variables or git-ignored .env; never committed",
            "rotation": "documented in docs/OPERATIONS.md",
        },
        "claims": {
            "forbidden_phrases": list(settings.get("claims.forbidden_phrases", [])),
            "rule": "Generated external copy is scanned; any hit blocks release.",
        },
        "release_gate": "pulse mwep build (k-anonymised) + human approval before external sharing",
    }


def check_claim(text: str, settings: Settings) -> list[str]:
    low = (text or "").lower()
    return [p for p in settings.get("claims.forbidden_phrases", []) if p.lower() in low]


def retention_status(settings: Settings) -> list[dict]:
    """List raw extract folders older than the configured retention period (report only)."""
    days = int(settings.get("retention.raw_extract_days", 730))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows: list[dict] = []
    if settings.raw_dir.exists():
        for p in sorted(settings.raw_dir.rglob("*")):
            if p.is_dir():
                mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
                if mtime < cutoff:
                    rows.append({"path": str(p), "age_days": (datetime.now(timezone.utc) - mtime).days,
                                 "action": "review for deletion"})
    return rows
