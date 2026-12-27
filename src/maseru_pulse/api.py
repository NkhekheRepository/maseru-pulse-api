"""Read-only local HTTP API for Maseru Pulse.

Security posture:
  * Bind to 127.0.0.1 only (configurable).
  * Read-only: no POST/PUT/PATCH/DELETE handlers; capture/import/approval happen via CLI.
  * Aggregates only: no endpoint returns row-level receipts, payments, staff or customer data.
  * Every response is computed from the local SQLite store; the LIMI database is never touched.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse

from . import (
    approvals, db, governance, importer, integrity, intelligence, market, mwep, ontology, reports,
)
from .config import Settings, load_settings

VERSION = "1.0.0"
TEMPLATE = Path(__file__).resolve().parent / "templates" / "dashboard.html"


def _event_summary(con, ev: dict) -> dict:
    k = importer.event_kpis(con, ev["id"])
    lat = integrity.latest_run(con, ev["id"])
    return {
        "id": ev["id"], "name": ev["name"], "client": ev.get("client"), "venue": ev.get("venue"),
        "region": ev.get("region"), "starts_at_sast": ev.get("starts_at_sast"), "ends_at_sast": ev.get("ends_at_sast"),
        "currency": ev.get("currency"), "status": ev.get("status"),
        "kpis": k,
        "integrity": {"score": lat["score"], "grade": lat["grade"], "ran_at": lat["ran_at"],
                      "passed": lat["passed"], "warned": lat["warned"], "failed": lat["failed"]} if lat else None,
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    app = FastAPI(
        title="Maseru Pulse API", version=VERSION,
        description="Read-only, aggregates-only local API. Row-level transaction data is never exposed.",
        docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json",
    )

    def con():
        return db.ensure_db(settings)

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def dashboard() -> HTMLResponse:
        if TEMPLATE.exists():
            return HTMLResponse(TEMPLATE.read_text(encoding="utf-8"))
        return HTMLResponse("<h1>Maseru Pulse</h1><p>Dashboard template missing.</p>")

    @app.get("/health")
    def health() -> dict:
        c = con()
        try:
            chain = db.audit_chain(c)
            return {
                "status": "ok", "version": VERSION, "schema": db.meta_get(c, "schema_version"),
                "audit_chain_valid": chain["valid"], "at": db.utc_now(),
            }
        finally:
            c.close()

    @app.get("/api/v1/meta")
    def meta() -> dict:
        c = con()
        try:
            events = importer.list_events(c)
            snap = market.latest_snapshot(c)
            out = mwep.latest_output(c)
            return {
                "platform": "Maseru Pulse", "version": VERSION, "generated_at": db.utc_now(),
                "events": len(events), "market_snapshot_id": snap["id"] if snap else None,
                "mwep_latest_period": out["period"] if out else None,
                "audit_chain": db.audit_chain(c), "policy": "aggregates_only",
                "row_level_api": False,
            }
        finally:
            c.close()

    @app.get("/api/v1/events")
    def events() -> dict:
        c = con()
        try:
            return {"events": [_event_summary(c, e) for e in importer.list_events(c)]}
        finally:
            c.close()

    @app.get("/api/v1/events/{event_id}")
    def event_detail(event_id: str) -> dict:
        c = con()
        try:
            row = c.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail="event not found")
            ev = dict(row)
            base = _event_summary(c, ev)
            base["registers"] = [dict(r) for r in c.execute(
                "SELECT register_code, name FROM registers WHERE event_id = ? ORDER BY register_code", (event_id,)
            ).fetchall()]
            base["tenders"] = [dict(r) for r in c.execute(
                "SELECT tender, kind, collected_at_till, requires_reconciliation FROM tenders WHERE event_id = ? ORDER BY tender",
                (event_id,),
            ).fetchall()]
            base["shifts"] = [dict(r) for r in c.execute(
                "SELECT register_code, opened_at_utc, closed_at_utc, opening_float_ls, expected_cash_ls, counted_cash_ls, "
                "variance_ls, status FROM shifts WHERE event_id = ? ORDER BY id", (event_id,)
            ).fetchall()]
            base["ingest"] = [dict(r) for r in c.execute(
                "SELECT id, source_ref, started_at, finished_at, rows_in, rows_loaded, checksum, archive_path, status "
                "FROM ingest_runs WHERE event_id = ? ORDER BY id DESC LIMIT 5", (event_id,)
            ).fetchall()]
            return base
        finally:
            c.close()

    @app.get("/api/v1/events/{event_id}/integrity")
    def event_integrity(event_id: str) -> dict:
        c = con()
        try:
            lat = integrity.latest_run(c, event_id)
            if lat is None:
                raise HTTPException(status_code=404, detail="no integrity run for this event")
            return lat
        finally:
            c.close()

    @app.get("/api/v1/events/{event_id}/indicators")
    def event_indicators(event_id: str) -> dict:
        c = con()
        try:
            if c.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="event not found")
            return intelligence.event_indicators(c, settings, event_id)
        finally:
            c.close()

    @app.get("/api/v1/events/{event_id}/top-items")
    def event_top_items(event_id: str, limit: int = 10) -> dict:
        c = con()
        try:
            if c.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
                raise HTTPException(status_code=404, detail="event not found")
            rows = c.execute(
                "SELECT s.sku, COALESCE(i.name, s.sku) AS name, COALESCE(i.category,'uncategorised') AS category, "
                "s.units_sold, s.revenue_ls FROM item_sales_summary s "
                "LEFT JOIN event_items i ON i.event_id=s.event_id AND i.sku=s.sku "
                "WHERE s.event_id=? ORDER BY s.revenue_ls DESC, s.units_sold DESC LIMIT ?",
                (event_id, max(1, min(limit, 50))),
            ).fetchall()
            total = c.execute("SELECT COALESCE(SUM(revenue_ls),0) AS t FROM item_sales_summary WHERE event_id=?", (event_id,)).fetchone()["t"]
            return {"event_id": event_id, "total_revenue_ls": int(total or 0), "items": [
                {"sku": r["sku"], "name": r["name"], "category": r["category"], "units_sold": int(r["units_sold"] or 0),
                 "revenue_ls": int(r["revenue_ls"] or 0),
                 "share_pct": round((int(r["revenue_ls"] or 0) / total * 100), 1) if total else 0.0}
                for r in rows
            ]}
        finally:
            c.close()

    @app.get("/api/v1/top-items")
    def top_items(limit: int = 10) -> dict:
        c = con()
        try:
            rows = c.execute(
                "SELECT s.sku, MAX(COALESCE(i.name,s.sku)) AS name, MAX(COALESCE(i.category,'uncategorised')) AS category, "
                "SUM(s.units_sold) AS units_sold, SUM(s.revenue_ls) AS revenue_ls "
                "FROM item_sales_summary s LEFT JOIN event_items i ON i.event_id=s.event_id AND i.sku=s.sku "
                "GROUP BY s.sku ORDER BY revenue_ls DESC, units_sold DESC LIMIT ?",
                (max(1, min(limit, 50)),),
            ).fetchall()
            total = c.execute("SELECT COALESCE(SUM(revenue_ls),0) AS t FROM item_sales_summary").fetchone()["t"]
            return {"scope": "all_events", "total_revenue_ls": int(total or 0), "items": [
                {"sku": r["sku"], "name": r["name"], "category": r["category"], "units_sold": int(r["units_sold"] or 0),
                 "revenue_ls": int(r["revenue_ls"] or 0),
                 "share_pct": round((int(r["revenue_ls"] or 0) / total * 100), 1) if total else 0.0}
                for r in rows
            ]}
        finally:
            c.close()

    @app.get("/api/v1/indicators/latest")
    def indicators_latest() -> dict:
        c = con()
        try:
            return intelligence.latest_indicators(c, settings)
        finally:
            c.close()

    @app.get("/api/v1/market/index")
    def market_index() -> dict:
        c = con()
        try:
            snap = market.latest_snapshot(c)
            if snap is None:
                raise HTTPException(status_code=404, detail="no market snapshot — run `pulse market sync`")
            cells = [x for x in snap["cells"] if x.get("status") == "publishable" and "median_lsl" in x]
            return {
                "snapshot_id": snap["id"], "generated_at": snap["generated_at"], "basis": "asking prices",
                "source_db": snap["source_db"], "raw_rows": snap["raw_rows"], "deduped_rows": snap["deduped_rows"],
                "parity_ok": None if snap.get("parity_ok") is None else bool(snap.get("parity_ok")),
                "latest_capture_at": snap.get("latest_capture_at"),
                "freshness_days": snap.get("freshness_days"), "stale": bool(
                    snap.get("freshness_days") is not None
                    and snap["freshness_days"] > float(settings.get("freshness.market_max_age_days", 14))
                ),
                "cells": cells,
                "suppressed_cells": sum(1 for x in snap["cells"] if x.get("status") != "publishable"),
                "total_cells": len(snap["cells"]),
                "note": "Asking prices from public posts, deduplicated; seeking prices only, not sale prices.",
            }
        finally:
            c.close()

    @app.get("/api/v1/market/freshness")
    def market_freshness() -> dict:
        c = con()
        try:
            snap = market.latest_snapshot(c)
            if snap is None:
                raise HTTPException(status_code=404, detail="no market snapshot")
            max_age = float(settings.get("freshness.market_max_age_days", 14))
            age = snap.get("freshness_days")
            stale = age is None or age > max_age
            return {
                "snapshot_id": snap["id"], "latest_capture_at": snap.get("latest_capture_at"),
                "freshness_days": age, "max_age_days": max_age, "stale": stale,
                "status": "stale — capture required" if stale else "fresh",
                "at_gate_cells": [x["category"] for x in snap["cells"] if x.get("at_gate")],
            }
        finally:
            c.close()

    @app.get("/api/v1/mwep/latest")
    def mwep_latest(period: str | None = None) -> dict:
        c = con()
        try:
            out = mwep.latest_output(c, period=period)
            if out is None:
                raise HTTPException(status_code=404, detail="no MWEP output - run `pulse mwep build`")
            out.pop("payload_json", None)
            out["approval"] = approvals.latest_for(c, "mwep", out["period"])
            return out
        finally:
            c.close()

    @app.get("/api/v1/mwep/outputs")
    def mwep_outputs() -> dict:
        c = con()
        try:
            rows = c.execute(
                "SELECT id, period, contract_version, generated_at, k_threshold, suppressed_cells, payload_sha256, status "
                "FROM mwep_outputs ORDER BY id DESC LIMIT 20"
            ).fetchall()
            return {"outputs": [dict(r) for r in rows]}
        finally:
            c.close()

    @app.get("/api/v1/governance/policy")
    def governance_policy() -> dict:
        return governance.policy(settings)

    @app.get("/api/v1/governance/retention")
    def governance_retention() -> dict:
        return {"raw_extract_days": int(settings.get("retention.raw_extract_days", 730)),
                "report_days": int(settings.get("retention.report_days", 730)),
                "items_eligible": governance.retention_status(settings)}

    @app.get("/api/v1/ontology")
    def ontology_graph() -> dict:
        c = con()
        try:
            return ontology.build_ontology(c, settings)
        finally:
            c.close()

    @app.get("/api/v1/lineage")
    def lineage() -> dict:
        c = con()
        try:
            return ontology.provenance(c)
        finally:
            c.close()

    @app.get("/api/v1/approvals")
    def approval_list() -> dict:
        c = con()
        try:
            return {"approvals": approvals.list_approvals(c)}
        finally:
            c.close()

    return app
