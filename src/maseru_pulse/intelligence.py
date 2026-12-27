"""Intelligence indicators — the 'product' layer of Maseru Pulse.

Design references:
  * Mastercard SpendingPulse / Intelligence Center — indicator cards carrying value,
    basis, coverage (n), confidence and freshness; dimensional drill-downs.
  * Palantir Foundry — every indicator is a governed data product with lineage.

Indicators are computed from the event store and the gated market snapshot. They are
internal (localhost) figures; external releases go through MWEP aggregation and approval.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from . import bands, db, importer, integrity, money
from .config import Settings


def _hourly(con, event_id: str) -> list[dict]:
    rows = con.execute(
        "SELECT substr(occurred_at_sast, 1, 13) AS hour_bin, COUNT(*) AS receipts, COALESCE(SUM(gross_ls),0) AS revenue_ls "
        "FROM receipts WHERE event_id = ? AND type = 'SALE' GROUP BY hour_bin ORDER BY hour_bin",
        (event_id,),
    ).fetchall()
    return [{"hour": r["hour_bin"][11:13] + ":00", "bin": r["hour_bin"], "receipts": int(r["receipts"]),
             "revenue_ls": int(r["revenue_ls"])} for r in rows]


def _tender_mix(con, event_id: str) -> list[dict]:
    rows = con.execute(
        "SELECT p.tender, t.kind, t.collected_at_till, t.requires_reconciliation, "
        " COUNT(*) AS lines, COALESCE(SUM(CASE WHEN r.type='SALE' THEN p.amount_ls ELSE 0 END),0) AS sale_ls, "
        " COALESCE(SUM(CASE WHEN r.type='REFUND' THEN p.amount_ls ELSE 0 END),0) AS refund_ls "
        "FROM payments p JOIN receipts r ON r.id = p.receipt_id "
        "LEFT JOIN tenders t ON t.event_id = r.event_id AND t.tender = p.tender "
        "WHERE r.event_id = ? GROUP BY p.tender ORDER BY sale_ls DESC",
        (event_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _category_mix(con, event_id: str) -> list[dict]:
    rows = con.execute(
        "SELECT COALESCE(i.category,'uncategorised') AS category, COALESCE(SUM(s.units_sold),0) AS units, "
        " COALESCE(SUM(s.revenue_ls),0) AS revenue_ls "
        "FROM item_sales_summary s LEFT JOIN event_items i ON i.event_id = s.event_id AND i.sku = s.sku "
        "WHERE s.event_id = ? GROUP BY 1 ORDER BY revenue_ls DESC",
        (event_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def event_indicators(con, settings: Settings, event_id: str) -> dict:
    ev = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev is None:
        raise ValueError(f"unknown event: {event_id}")
    ev = dict(ev)
    k = importer.event_kpis(con, event_id)
    gross = k["gross_ls"]
    hourly = _hourly(con, event_id)
    tenders = _tender_mix(con, event_id)
    cats = _category_mix(con, event_id)
    band_defs = bands.make_bands(settings.get("mwep.value_bands", [0, 100, 250, 500, 1000, 2500]))
    band_rows = [{"label": b["label"], "low_ls": b["low_ls"], "high_ls": b["high_ls"], "count": 0, "gross_ls": 0} for b in band_defs]
    for r in con.execute("SELECT gross_ls FROM receipts WHERE event_id = ? AND type = 'SALE'", (event_id,)):
        idx = next((i for i, b in enumerate(band_defs) if r["gross_ls"] >= b["low_ls"] and (b["high_ls"] is None or r["gross_ls"] < b["high_ls"])), len(band_defs) - 1)
        band_rows[idx]["count"] += 1
        band_rows[idx]["gross_ls"] += int(r["gross_ls"])

    peak = max(hourly, key=lambda h: h["revenue_ls"]) if hourly else None
    top_tender = tenders[0] if tenders else None
    top_cat = cats[0] if cats else None
    latest_integrity = integrity.latest_run(con, event_id)

    # ---- coverage ---------------------------------------------------------
    payments_sale = sum(int(t["sale_ls"]) for t in tenders)
    item_rev = sum(int(c["revenue_ls"]) for c in cats)
    cost_rows = con.execute(
        "SELECT COALESCE(SUM(CASE WHEN COALESCE(i.cost_ls,0) > 0 THEN s.revenue_ls ELSE 0 END),0) AS with_cost, "
        " COALESCE(SUM(s.revenue_ls),0) AS total FROM item_sales_summary s "
        "LEFT JOIN event_items i ON i.event_id = s.event_id AND i.sku = s.sku WHERE s.event_id = ?",
        (event_id,),
    ).fetchone()
    cost_cov = (int(cost_rows["with_cost"]) / int(cost_rows["total"])) if cost_rows["total"] else 0.0
    cash_tenders = [t["tender"] for t in tenders if (t["kind"] or "") == "CASH"]
    cash_regs = set()
    if cash_tenders:
        for t in tenders:
            if t["tender"] in cash_tenders:
                for regrow in con.execute(
                    "SELECT DISTINCT r.register_code FROM payments p JOIN receipts r ON r.id = p.receipt_id "
                    "WHERE r.event_id = ? AND p.tender = ?", (event_id, t["tender"]),
                ):
                    cash_regs.add(regrow["register_code"])
    closed_shift_regs = {r["register_code"] for r in con.execute(
        "SELECT DISTINCT register_code FROM shifts WHERE event_id = ? AND status = 'closed'", (event_id,)
    )}
    shift_cov = (len(cash_regs & closed_shift_regs) / len(cash_regs)) if cash_regs else 1.0
    ingest_ok = con.execute(
        "SELECT 1 FROM ingest_runs WHERE event_id = ? AND status='ok' AND archive_path IS NOT NULL LIMIT 1", (event_id,)
    ).fetchone() is not None
    stock_rows = con.execute("SELECT COUNT(*) AS n FROM stock_positions WHERE event_id = ?", (event_id,)).fetchone()["n"]
    neg_stock = con.execute(
        "SELECT COUNT(*) AS n FROM stock_positions WHERE event_id = ? AND closing_units < 0", (event_id,)
    ).fetchone()["n"]
    coverage_items = [
        {"name": "Payments allocated", "ok": bool(tenders) and payments_sale == gross, "detail": "payments on sales equal gross"},
        {"name": "Cost recorded", "ok": cost_cov >= 0.95, "detail": f"{cost_cov:.0%} of item revenue carries purchase cost"},
        {"name": "Shifts closed", "ok": shift_cov >= 1.0, "detail": f"{shift_cov:.0%} of cash registers have a closed shift"},
        {"name": "VAT configured", "ok": float(ev.get("vat_rate_pct") or 0) > 0, "detail": f"rate {ev.get('vat_rate_pct')}%"},
        {"name": "Raw extract retained", "ok": ingest_ok, "detail": "source evidence archived with checksum"},
        {"name": "Stock count clean", "ok": stock_rows > 0 and neg_stock == 0, "detail": f"{neg_stock} negative line(s)"},
    ]
    coverage_score = round(100.0 * sum(1 for c in coverage_items if c["ok"]) / len(coverage_items), 1)

    ind: list[dict] = []

    def indicator(iid: str, name: str, value: Any, display: str, unit: str, basis: str, n: int, confidence: str) -> None:
        ind.append({
            "id": iid, "name": name, "value": value, "display": display, "unit": unit,
            "basis": basis, "n": n, "confidence": confidence, "freshness_days": 0,
            "classification": "INTERNAL", "event_id": event_id,
        })

    indicator("EP-01", "Gross sales", gross, money.fmt(gross), "LSL", "SALE receipts only", k["sales_count"], "high" if ingest_ok else "medium")
    indicator("EP-02", "Refund rate", round(100.0 * k["refunds_ls"] / gross, 2) if gross else 0.0,
              f"{round(100.0 * k['refunds_ls'] / gross, 2) if gross else 0.0}%", "%", "refunds / gross sales", k["refund_count"], "high")
    indicator("EP-03", "Average ticket", k["avg_ticket_ls"], money.fmt(k["avg_ticket_ls"]), "LSL", "gross / SALE receipts", k["sales_count"], "high")
    indicator("EP-04", "Units per sale", round(k["units"] / k["sales_count"], 2) if k["sales_count"] else 0.0,
              f"{round(k['units'] / k['sales_count'], 2) if k['sales_count'] else 0.0}", "units", "units / SALE receipts", k["sales_count"], "high")
    if peak:
        share = money.pct(peak["revenue_ls"], gross)
        indicator("EP-05", "Peak-hour revenue share", share, f"{share}% at {peak['hour']}", "%", "best hour by revenue (SAST)", peak["receipts"], "high")
    if top_tender:
        tshare = money.pct(top_tender["sale_ls"], payments_sale)
        indicator("EP-06", "Top tender share", tshare, f"{top_tender['tender']} {tshare}%", "%", "share of payments on sales", int(top_tender["lines"]), "high")
    if top_cat:
        cshare = money.pct(top_cat["revenue_ls"], gross)
        indicator("EP-07", "Top category share", cshare, f"{top_cat['category']} {cshare}%", "%", "category revenue / gross sales", int(top_cat["units"]), "medium")
    if latest_integrity:
        indicator("EP-08", "Integrity score", latest_integrity["score"], f"{latest_integrity['score']} ({latest_integrity['grade']})", "score",
                  f"latest integrity run {latest_integrity['ran_at']}", 1, "high")
    suppressed = bands.apply_suppression([dict(r) for r in band_rows], settings.k_anonymity, "count")
    top_band = max((r for r in band_rows if r["count"]), key=lambda r: r["count"], default=None)
    if top_band:
        bshare = money.pct(top_band["count"], k["sales_count"])
        indicator("EP-09", "Modal ticket band", bshare, f"{top_band['label']} ({bshare}% of sales)", "%", "receipt value bands (k≥%d)" % settings.k_anonymity, top_band["count"], "high")
    indicator("EP-10", "Data coverage score", coverage_score, f"{coverage_score}%", "%", "six control coverage components", len(coverage_items), "high")

    return {
        "event_id": event_id, "event_name": ev["name"], "generated_at": db.utc_now(),
        "kpis": k, "indicators": ind, "hourly": hourly,
        "tender_mix": [{
            "tender": t["tender"], "kind": t["kind"], "sale_ls": int(t["sale_ls"]), "refund_ls": int(t["refund_ls"]),
            "share_pct": money.pct(int(t["sale_ls"]), payments_sale), "lines": int(t["lines"]),
            "collected_at_till": bool(t["collected_at_till"]) if t["collected_at_till"] is not None else True,
            "requires_reconciliation": bool(t["requires_reconciliation"]) if t["requires_reconciliation"] is not None else False,
        } for t in tenders],
        "category_mix": [{"category": c["category"], "units": int(c["units"]), "revenue_ls": int(c["revenue_ls"]),
                          "share_pct": money.pct(int(c["revenue_ls"]), gross)} for c in cats],
        "value_bands": suppressed, "coverage": {"score": coverage_score, "items": coverage_items},
        "integrity": {"score": latest_integrity["score"], "grade": latest_integrity["grade"]} if latest_integrity else None,
    }


def market_indicators(con, settings: Settings) -> dict:
    snap = con.execute("SELECT * FROM market_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if snap is None:
        return {"available": False, "reason": "no market snapshot yet — run `pulse market sync`", "cells": [], "freshness_days": None}
    cells = json.loads(snap["cells_json"])
    published = [c for c in cells if "median_lsl" in c]
    return {
        "available": True, "generated_at": snap["generated_at"], "basis": "asking prices (public posts, deduplicated)",
        "raw_rows": snap["raw_rows"], "deduped_rows": snap["deduped_rows"], "parity_ok": bool(snap["parity_ok"]) if snap["parity_ok"] is not None else None,
        "latest_capture_at": snap["latest_capture_at"], "freshness_days": snap["freshness_days"],
        "cells": published, "suppressed_cells": sum(1 for c in cells if "median_lsl" not in c),
        "stale": bool(snap["freshness_days"] is not None and snap["freshness_days"] > float(settings.get("freshness.market_max_age_days", 14))),
    }


def latest_indicators(con, settings: Settings) -> dict:
    ev_row = con.execute(
        "SELECT id FROM events WHERE status IN ('closed','open') ORDER BY COALESCE(starts_at_sast, created_at) DESC LIMIT 1"
    ).fetchone()
    ev = event_indicators(con, settings, ev_row["id"]) if ev_row else None
    return {"generated_at": db.utc_now(), "event": ev, "market": market_indicators(con, settings)}


def record_snapshot_lineage(con, settings: Settings, payload: dict) -> int:
    """Store an indicator snapshot lineage record (Palantir-style provenance)."""
    sha = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()
    inputs: list[dict] = []
    if payload.get("event"):
        inputs.append({"type": "event", "ref": payload["event"]["event_id"]})
    if payload.get("market", {}).get("available"):
        inputs.append({"type": "market_snapshot", "ref": payload["market"].get("generated_at")})
    return db.record_lineage(
        con, "indicator_snapshot", payload["generated_at"], "maseru_pulse.intelligence@1.0",
        inputs, sha, settings,
    )
