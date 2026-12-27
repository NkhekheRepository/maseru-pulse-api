"""Freshness and scheduled review reporting."""
from __future__ import annotations

from . import db, importer, market
from .config import Settings


def freshness_report(con, settings: Settings) -> dict:
    """Per-event review age and market snapshot age, with pass/stale flags."""
    events = importer.list_events(con)
    max_event_age = float(settings.get("freshness.event_review_max_age_days", 7))
    max_market_age = float(settings.get("freshness.market_max_age_days", 14))
    rows: list[dict] = []
    for ev in events:
        lat = con.execute(
            "SELECT ran_at, score, grade FROM integrity_runs WHERE event_id = ? ORDER BY id DESC LIMIT 1", (ev["id"],)
        ).fetchone()
        rep = con.execute(
            "SELECT generated_at FROM report_runs WHERE event_id = ? ORDER BY id DESC LIMIT 1", (ev["id"],)
        ).fetchone()
        review_at = rep["generated_at"] if rep else (lat["ran_at"] if lat else None)
        age = None
        if review_at:
            from datetime import datetime, timezone

            age = round((datetime.now(timezone.utc) - db.parse_dt(review_at)).total_seconds() / 86400.0, 1)
        rows.append({
            "event_id": ev["id"], "name": ev["name"], "last_report_at": rep["generated_at"] if rep else None,
            "last_integrity_at": lat["ran_at"] if lat else None, "age_days": age,
            "status": "stale" if (age is None or age > max_event_age) else "current",
            "integrity": f"{lat['score']} ({lat['grade']})" if lat else None,
        })
    snap = market.latest_snapshot(con)
    m_age = snap.get("freshness_days") if snap else None
    market_block = {
        "snapshot_id": snap["id"] if snap else None,
        "latest_capture_at": snap.get("latest_capture_at") if snap else None,
        "age_days": m_age, "max_age_days": max_market_age,
        "status": "absent" if snap is None else ("stale" if (m_age is None or m_age > max_market_age) else "current"),
    }
    return {
        "generated_at": db.utc_now(),
        "events": rows,
        "market": market_block,
        "ok": all(r["status"] == "current" for r in rows) and market_block["status"] == "current",
    }
