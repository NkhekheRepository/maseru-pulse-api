"""Pulse Ontology — the typed object graph behind the platform.

Inspired by operational-intelligence platforms (Palantir Foundry ontology, Mastercard
Intelligence data products): every business object has a type, stable id, source system,
classification and freshness; relationships are explicit links. Row-level transactions
are represented as counts on the Event object, never as individual nodes in this graph.
"""
from __future__ import annotations

import json
from typing import Any

from . import db, importer
from .config import Settings

OBJECT_TYPES = {
    "Event": {"description": "A trading session operated at a venue for a client", "source": "pulse.events"},
    "Client": {"description": "Organisation on whose behalf an event is operated", "source": "pulse.events"},
    "Venue": {"description": "Physical location of an event", "source": "pulse.events"},
    "Register": {"description": "Till / point of sale within an event", "source": "pulse.registers"},
    "Tender": {"description": "Payment method with collection policy", "source": "pulse.tenders"},
    "ItemCategory": {"description": "Product category in the event catalogue", "source": "pulse.event_items"},
    "Indicator": {"description": "Derived intelligence metric with coverage and confidence", "source": "pulse.intelligence"},
    "MarketCell": {"description": "Gated asking-price index cell from the market rail", "source": "pulse.market_snapshots"},
    "Evidence": {"description": "Retained raw source extract with checksum", "source": "pulse.ingest_runs"},
    "Report": {"description": "Generated report product", "source": "pulse.report_runs"},
    "MWEPBrief": {"description": "k-anonymised MWEP aggregate brief", "source": "pulse.mwep_outputs"},
}

LINK_TYPES = {
    "FOR_CLIENT": "Event -> Client",
    "AT_VENUE": "Event -> Venue",
    "HAS_REGISTER": "Event -> Register",
    "ACCEPTS_TENDER": "Event -> Tender",
    "HAS_CATEGORY": "Event -> ItemCategory",
    "HAS_EVIDENCE": "Event -> Evidence",
    "PRODUCES_INDICATOR": "Event -> Indicator",
    "PRODUCES_REPORT": "Event -> Report",
    "PRODUCES_MWEP": "Event -> MWEPBrief",
    "USES_MARKET_CELL": "MWEPBrief -> MarketCell",
    "FROM_SOURCE": "MarketCell -> Evidence",
}


def _node(nid: str, ntype: str, label: str, props: dict | None = None) -> dict:
    return {"id": nid, "type": ntype, "label": label, "properties": props or {}}


def _link(src: str, rel: str, dst: str, meta: dict | None = None) -> dict:
    return {"from": src, "rel": rel, "to": dst, "properties": meta or {}}


def build_ontology(con, settings: Settings) -> dict:
    """Build the object graph from current database state."""
    nodes: list[dict] = []
    links: list[dict] = []
    events = importer.list_events(con)
    client_ids: set[str] = set()
    venue_ids: set[str] = set()

    for ev in events:
        eid = ev["id"]
        kpis = importer.event_kpis(con, eid)
        latest = con.execute(
            "SELECT score, grade, ran_at FROM integrity_runs WHERE event_id = ? ORDER BY id DESC LIMIT 1", (eid,)
        ).fetchone()
        nodes.append(_node(f"event:{eid}", "Event", ev["name"], {
            "client": ev.get("client"), "venue": ev.get("venue"), "region": ev.get("region"),
            "starts_at_sast": ev.get("starts_at_sast"), "ends_at_sast": ev.get("ends_at_sast"),
            "status": ev.get("status"), "gross_ls": kpis["gross_ls"], "receipts": kpis["receipts_count"],
            "integrity_score": latest["score"] if latest else None,
            "classification": "INTERNAL", "source": "loyverse" if ev.get("id") else "pulse",
        }))
        if ev.get("client"):
            cid = ev["client"]
            if cid not in client_ids:
                client_ids.add(cid)
                nodes.append(_node(f"client:{cid}", "Client", cid, {"classification": "INTERNAL"}))
            links.append(_link(f"event:{eid}", "FOR_CLIENT", f"client:{cid}"))
        if ev.get("venue"):
            vid = ev["venue"]
            if vid not in venue_ids:
                venue_ids.add(vid)
                nodes.append(_node(f"venue:{vid}", "Venue", vid, {"region": ev.get("region"), "classification": "INTERNAL"}))
            links.append(_link(f"event:{eid}", "AT_VENUE", f"venue:{vid}"))
        for reg in con.execute("SELECT * FROM registers WHERE event_id = ? ORDER BY register_code", (eid,)):
            rid = f"register:{eid}:{reg['register_code']}"
            nodes.append(_node(rid, "Register", reg["name"] or f"Register {reg['register_code']}", {
                "event_id": eid, "register_code": reg["register_code"],
            }))
            links.append(_link(f"event:{eid}", "HAS_REGISTER", rid))
        for t in con.execute("SELECT * FROM tenders WHERE event_id = ? ORDER BY tender", (eid,)):
            tid = f"tender:{eid}:{t['tender']}"
            nodes.append(_node(tid, "Tender", t["tender"], {
                "kind": t["kind"], "collected_at_till": bool(t["collected_at_till"]),
                "requires_reconciliation": bool(t["requires_reconciliation"]),
            }))
            links.append(_link(f"event:{eid}", "ACCEPTS_TENDER", tid))
        cats = con.execute(
            "SELECT COALESCE(category,'uncategorised') AS cat, COUNT(*) AS n FROM event_items WHERE event_id = ? GROUP BY 1",
            (eid,),
        ).fetchall()
        for c in cats:
            cid = f"category:{eid}:{c['cat']}"
            nodes.append(_node(cid, "ItemCategory", c["cat"], {"items": int(c["n"]), "event_id": eid}))
            links.append(_link(f"event:{eid}", "HAS_CATEGORY", cid))
        ingest = con.execute(
            "SELECT * FROM ingest_runs WHERE event_id = ? AND status='ok' ORDER BY id DESC LIMIT 1", (eid,)
        ).fetchone()
        if ingest is not None:
            evid = f"evidence:{eid}:{ingest['id']}"
            nodes.append(_node(evid, "Evidence", f"Raw extract {ingest['source_ref']}", {
                "checksum": ingest["checksum"], "archive_path": ingest["archive_path"],
                "rows_in": ingest["rows_in"], "captured_at": ingest["finished_at"],
            }))
            links.append(_link(f"event:{eid}", "HAS_EVIDENCE", evid))
        rep = con.execute(
            "SELECT * FROM report_runs WHERE event_id = ? AND kind = 'event_report' ORDER BY id DESC LIMIT 1", (eid,)
        ).fetchone()
        if rep is not None:
            rnid = f"report:{eid}:{rep['id']}"
            nodes.append(_node(rnid, "Report", f"Event report — {ev['name']}", {
                "generated_at": rep["generated_at"], "formats": rep["formats"], "classification": "INTERNAL",
            }))
            links.append(_link(f"event:{eid}", "PRODUCES_REPORT", rnid))

    # ---- market cells --------------------------------------------------------
    snap = con.execute("SELECT * FROM market_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if snap is not None:
        source_id = f"source:limi:{snap['source_checksum'][:12] if snap['source_checksum'] else snap['id']}"
        nodes.append(_node(source_id, "Evidence", "LIMI market capture (read-only)", {
            "source_db": snap["source_db"], "checksum": snap["source_checksum"],
            "raw_rows": snap["raw_rows"], "deduped_rows": snap["deduped_rows"],
            "latest_capture_at": snap["latest_capture_at"], "freshness_days": snap["freshness_days"],
        }))
        try:
            cells = json.loads(snap["cells_json"])
        except (TypeError, ValueError):
            cells = []
        for cell in cells:
            if cell.get("status") == "suppressed (n<10)" or "median_lsl" not in cell:
                continue
            cid = f"market_cell:{snap['id']}:{cell['category']}"
            nodes.append(_node(cid, "MarketCell", cell["category"], {
                "n": cell.get("n"), "median_lsl": cell.get("median_lsl"), "confidence": cell.get("confidence"),
                "status": cell.get("status"), "at_gate": cell.get("at_gate", False),
                "basis": "asking prices", "freshness_days": snap["freshness_days"],
            }))
            links.append(_link(cid, "FROM_SOURCE", source_id))
        mwep = con.execute("SELECT * FROM mwep_outputs ORDER BY id DESC LIMIT 1").fetchone()
        if mwep is not None:
            mid = f"mwep:{mwep['id']}"
            nodes.append(_node(mid, "MWEPBrief", f"MWEP {mwep['period']}", {
                "contract_version": mwep["contract_version"], "generated_at": mwep["generated_at"],
                "suppressed_cells": mwep["suppressed_cells"], "status": mwep["status"],
                "sha256": mwep["payload_sha256"],
            }))
            for cell in cells:
                if cell.get("status") == "suppressed (n<10)" or "median_lsl" not in cell:
                    continue
                links.append(_link(mid, "USES_MARKET_CELL", f"market_cell:{snap['id']}:{cell['category']}"))
            for ev in events:
                links.append(_link(mid, "DERIVES_FROM_EVENT", f"event:{ev['id']}"))

    return {
        "generated_at": db.utc_now(),
        "object_types": OBJECT_TYPES,
        "link_types": LINK_TYPES,
        "counts": {
            "nodes": len(nodes), "links": len(links),
            "by_type": {t: sum(1 for n in nodes if n["type"] == t) for t in OBJECT_TYPES},
        },
        "nodes": nodes,
        "links": links,
    }


def provenance(con) -> dict:
    """Lineage records plus the audit-chain state."""
    rows = [dict(r) for r in con.execute("SELECT * FROM lineage ORDER BY id DESC LIMIT 50").fetchall()]
    for r in rows:
        try:
            r["inputs"] = json.loads(r.pop("inputs_json"))
        except (TypeError, ValueError):
            r["inputs"] = []
    return {"generated_at": db.utc_now(), "records": rows, "audit_chain": db.audit_chain(con)}
