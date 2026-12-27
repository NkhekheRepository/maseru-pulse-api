"""MWEP — Maseru Weekend Economic Pulse aggregate layer (contract mwep-1.0).

MWEP is a k-anonymised, aggregate-only interface between event transaction data and
economic-intelligence outputs. It never contains receipt ids, staff references, customer
data, guest labels or item-level rows. Small cells are suppressed and complementary
suppression prevents differencing. Public claims are gated by the claim firewall and by
human approval (`approvals` table). Every output is hashed and lineage-recorded.
"""
from __future__ import annotations

import hashlib
import json
import statistics
from pathlib import Path
from typing import Any

from . import bands, db, governance, importer, market, money
from .config import Settings

# NOTE: wording is deliberately checked against the claim firewall in config/pulse.toml.
INTERPRETATION_LIMITS = [
    "Directional signal for Maseru event commerce; not a national statistical release and not an authoritative count.",
    "Event aggregates cover only events operated on Maseru Pulse/Loyverse in the stated period; coverage is partial.",
    "Cells with fewer than k receipts are suppressed; one additional cell may be suppressed to prevent differencing.",
    "Market context is asking prices from public posts, deduplicated, and is not a record of completed sales.",
    "No claim of cause and effect is made, and no comparison to prior periods is implied where no comparable period exists.",
]


def _pct(part: int | float, whole: int | float) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def aggregate_event(con, settings: Settings, event_id: str) -> dict:
    k = settings.k_anonymity
    ev = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev is None:
        raise ValueError(f"unknown event: {event_id}")
    ev = dict(ev)
    kpis = importer.event_kpis(con, event_id)
    sale_rows = [int(r["gross_ls"]) for r in con.execute(
        "SELECT gross_ls FROM receipts WHERE event_id = ? AND type = 'SALE'", (event_id,)
    ).fetchall()]
    gross = kpis["gross_ls"]

    band_defs = bands.make_bands(settings.get("mwep.value_bands", [0, 100, 250, 500, 1000, 2500]))
    band_rows = [{"label": b["label"], "count": 0, "gross_ls": 0} for b in band_defs]
    for amount in sale_rows:
        idx = next((i for i, b in enumerate(band_defs) if amount >= b["low_ls"] and (b["high_ls"] is None or amount < b["high_ls"])), len(band_defs) - 1)
        band_rows[idx]["count"] += 1
        band_rows[idx]["gross_ls"] += amount
    bands.apply_suppression(band_rows, k, "count")
    band_out = []
    for r in band_rows:
        band_out.append({
            "band": r["label"],
            "receipts": None if r["suppressed"] else r["count"],
            "gross_ls": None if r["suppressed"] else r["gross_ls"],
            "share_pct": None if r["suppressed"] else _pct(r["gross_ls"], gross),
            "suppressed": r["suppressed"],
            "reason": r["reason"] or None,
        })

    tender_rows_raw = con.execute(
        "SELECT p.tender, COALESCE(SUM(p.amount_ls),0) AS amount_ls, COUNT(*) AS count "
        "FROM payments p JOIN receipts r ON r.id = p.receipt_id "
        "WHERE r.event_id = ? AND r.type = 'SALE' GROUP BY p.tender ORDER BY amount_ls DESC",
        (event_id,),
    ).fetchall()
    tender_rows = [{"tender": t["tender"], "count": int(t["count"] or 0), "amount_ls": int(t["amount_ls"] or 0)} for t in tender_rows_raw]
    tender_total = sum(t["amount_ls"] for t in tender_rows)
    bands.apply_suppression(tender_rows, k, "count")
    tender_out = []
    for t in tender_rows:
        if t["suppressed"]:
            tender_out.append({"tender": None, "receipts": None, "amount_ls": None, "share_pct": None,
                               "suppressed": True, "reason": t["reason"]})
        else:
            tender_out.append({"tender": t["tender"], "receipts": t["count"], "amount_ls": t["amount_ls"],
                               "share_pct": _pct(t["amount_ls"], tender_total), "suppressed": False, "reason": None})

    suppressed_total = sum(1 for r in band_out if r["suppressed"]) + sum(1 for t in tender_out if t["suppressed"])
    return {
        "event_ref": event_id,
        "region": ev.get("region") or "Maseru",
        "starts_at_sast": ev.get("starts_at_sast"),
        "ends_at_sast": ev.get("ends_at_sast"),
        "trading_hours": _trading_hours(ev.get("starts_at_sast"), ev.get("ends_at_sast")),
        "tables": ["events", "receipts", "payments"],
        "sales_receipts": kpis["sales_count"],
        "gross_ls": gross,
        "refunds_ls": kpis["refunds_ls"],
        "net_ls": kpis["net_ls"],
        "median_ticket_ls": int(statistics.median(sale_rows)) if sale_rows else None,
        "average_ticket_ls": kpis["avg_ticket_ls"],
        "receipts_count_suppressed": kpis["sales_count"] < k,
        "value_bands": band_out,
        "tender_mix": tender_out,
        "suppressed_cells": suppressed_total,
        "excluded_dimensions": ["receipt ids", "staff references", "customer data", "item-level rows", "guest labels"],
        "coverage": "single event; no prior comparable period",
    }


def _trading_hours(starts: str | None, ends: str | None) -> float | None:
    if not starts or not ends:
        return None
    try:
        delta = db.parse_dt(ends) - db.parse_dt(starts)
        return round(delta.total_seconds() / 3600.0, 1)
    except ValueError:
        return None


def _period_for(events: list[dict]) -> str:
    starts = [e["starts_at_sast"] for e in events if e.get("starts_at_sast")]
    ends = [e["ends_at_sast"] or e.get("starts_at_sast") for e in events if e.get("starts_at_sast")]
    if not starts:
        return db.utc_now()[:7]
    a, b = min(starts)[:10], max(ends)[:10]
    return a if a == b else f"{a}/{b}"


def build_mwep(
    con, settings: Settings, event_id: str | None = None, period: str | None = None,
    actor: str = "cli", persist: bool = True,
) -> dict:
    if event_id:
        events = [dict(con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone() or {})]
        if not events[0]:
            raise ValueError(f"unknown event: {event_id}")
    else:
        events = [dict(r) for r in con.execute(
            "SELECT * FROM events WHERE status IN ('closed','open') ORDER BY starts_at_sast"
        ).fetchall()]
    events = [e for e in events if importer.event_kpis(con, e["id"])["sales_count"] > 0]
    if not events:
        raise ValueError("no closed events with sales receipts — import an event first")
    period = period or _period_for(events)
    if market.latest_snapshot(con) is None:
        market.sync_market(con, settings, actor=actor)
    snap = market.latest_snapshot(con)

    k = settings.k_anonymity
    aggregates = [aggregate_event(con, settings, e["id"]) for e in events]
    cells = []
    for c in snap["cells"]:
        if c.get("status") != "publishable" or "median_lsl" not in c:
            continue
        cells.append({
            "category": c["category"], "n": c["n"], "median_lsl": c["median_lsl"], "iqr_lsl": c.get("iqr_lsl"),
            "confidence": c.get("confidence"), "corroborated_share": c.get("corroborated_share"),
            "at_gate": bool(c.get("at_gate")), "basis": "asking prices",
        })
    payload: dict[str, Any] = {
        "contract_version": settings.get("mwep.contract_version", "mwep-1.0"),
        "generated_at": db.utc_now(),
        "period": period,
        "region": "Maseru",
        "k_threshold": k,
        "classification": "CLIENT — release requires approval (approvals table)",
        "release_status": "PILOT — internal and approved-partner use only; not for public release without approval",
        "event_aggregates": aggregates,
        "market_context": {
            "source": "LIMI pilot snapshot (public market-group asking prices, deduplicated)",
            "basis": "asking prices — not a record of completed sales",
            "latest_capture_at": snap.get("latest_capture_at"),
            "freshness_days": snap.get("freshness_days"),
            "is_stale": bool(snap.get("freshness_days") is not None and snap["freshness_days"] > float(settings.get("freshness.market_max_age_days", 14))),
            "cells": cells,
            "suppressed_cells": sum(1 for c in snap["cells"] if c.get("status") != "publishable"),
            "total_cells": len(snap["cells"]),
        },
        "interpretation_limits": INTERPRETATION_LIMITS,
        "provenance": {
            "events": [e["id"] for e in events],
            "market_snapshot_id": snap["id"],
            "market_source_checksum": snap.get("source_checksum"),
            "generated_by": "maseru_pulse.mwep@1.0",
        },
        "suppressed_cells": sum(a["suppressed_cells"] for a in aggregates) + sum(1 for c in snap["cells"] if c.get("status") != "publishable"),
    }

    markdown = mwep_markdown(payload, settings)
    violations = governance.check_claim(markdown, settings)
    if violations:
        raise ValueError(f"claim firewall triggered: {violations}")
    payload["claims_check"] = {"passed": True, "forbidden_phrases_checked": len(settings.get("claims.forbidden_phrases", []))}

    # The digest covers the canonical payload BEFORE the digest field itself is attached
    # (payload_sha256 is excluded when re-computing it). The Markdown brief is then rendered
    # with the final digest so the distributed brief carries the same fingerprint as the JSON.
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    payload["payload_sha256"] = sha
    raw = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    markdown = mwep_markdown(payload, settings)
    violations = governance.check_claim(markdown, settings)
    if violations:
        raise ValueError(f"claim firewall triggered: {violations}")

    out_dir = settings.mwep_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    safe_period = period.replace("/", "_")
    json_path = out_dir / f"mwep-{safe_period}.json"
    md_path = out_dir / f"mwep-{safe_period}.md"
    json_path.write_text(raw + "\n", encoding="utf-8")
    md_path.write_text(markdown, encoding="utf-8")

    mwep_id = None
    if persist:
        cur = con.execute(
            "INSERT INTO mwep_outputs(period, contract_version, generated_at, k_threshold, suppressed_cells, "
            "payload_json, payload_sha256, status) VALUES (?,?,?,?,?,?,?,?)",
            (period, payload["contract_version"], payload["generated_at"], k, payload["suppressed_cells"],
             raw, sha, "pilot"),
        )
        mwep_id = cur.lastrowid
        db.record_lineage(
            con, "mwep", f"{mwep_id}:{period}", "maseru_pulse.mwep@1.0",
            [{"type": "event", "ref": a["event_ref"], "rows": a["sales_receipts"]} for a in aggregates]
            + [{"type": "market_snapshot", "ref": str(snap["id"]), "checksum": snap.get("source_checksum")}],
            sha, settings,
        )
        db.audit(con, "mwep_build", "mwep", str(mwep_id), actor=actor, detail={
            "period": period, "suppressed_cells": payload["suppressed_cells"], "sha256": sha,
        })
        con.commit()
    return {
        "id": mwep_id, "period": period, "sha256": sha, "json_path": str(json_path),
        "md_path": str(md_path), "suppressed_cells": payload["suppressed_cells"], "payload": payload,
    }


def mwep_markdown(payload: dict, settings: Settings) -> str:
    k = payload["k_threshold"]
    lines: list[str] = []
    lines.append(f"# MWEP — Maseru Weekend Economic Pulse · Pilot Brief")
    lines.append("")
    lines.append(f"**Period:** {payload['period']} · **Region:** {payload['region']} · **Contract:** {payload['contract_version']}  ")
    lines.append(f"**Generated:** {payload['generated_at']} · **k-anonymity threshold:** k ≥ {k}  ")
    lines.append(f"**Status:** {payload['release_status']}")
    lines.append("")
    lines.append("> MWEP is a directional pulse built from aggregated event-commerce records and public market asking prices. "
                 "It is a pilot indicator: not a national statistical release, not an authoritative count, and it makes no claim of cause and effect.")
    lines.append("")
    lines.append("## Event commerce aggregates")
    lines.append("")
    for i, a in enumerate(payload["event_aggregates"], start=1):
        label = "Event A" if i == 1 else f"Event {i}"
        lines.append(f"### {label} · {a['region']} · {a.get('starts_at_sast','')[:10]}" if a.get("starts_at_sast") else f"### {label} · {a['region']}")
        lines.append("")
        lines.append(f"- Sales receipts: **{a['sales_receipts']}** · Gross {money.fmt(a['gross_ls'])} · Refunds {money.fmt(a['refunds_ls'])} · Net {money.fmt(a['net_ls'])}")
        lines.append(f"- Median ticket {money.fmt(a['median_ticket_ls'])} · Average ticket {money.fmt(a['average_ticket_ls'])} · Trading hours {a.get('trading_hours','n/a')}")
        lines.append("")
        lines.append("**Transaction value bands**")
        lines.append("")
        lines.append("| Band | Receipts | Gross | Share |")
        lines.append("|---|---:|---:|---:|")
        for b in a["value_bands"]:
            if b["suppressed"]:
                lines.append(f"| {b['band']} | suppressed | suppressed | suppressed |")
            else:
                lines.append(f"| {b['band']} | {b['receipts']} | {money.fmt(b['gross_ls'])} | {b['share_pct']}% |")
        lines.append("")
        lines.append("**Tender mix (sales basis)**")
        lines.append("")
        lines.append("| Tender | Receipts | Amount | Share |")
        lines.append("|---|---:|---:|---:|")
        for t in a["tender_mix"]:
            if t["suppressed"]:
                lines.append("| suppressed | suppressed | suppressed | suppressed |")
            else:
                lines.append(f"| {t['tender']} | {t['receipts']} | {money.fmt(t['amount_ls'])} | {t['share_pct']}% |")
        lines.append("")
    m = payload["market_context"]
    lines.append("## Market context — asking prices (LIMI pilot)")
    lines.append("")
    lines.append(f"Source capture: {m.get('latest_capture_at')} · Age at generation: {m.get('freshness_days')} day(s)"
                 + (" · **STALE — treat as context only**" if m.get("is_stale") else ""))
    lines.append("")
    if m["cells"]:
        lines.append("| Category | n | Median asking price | IQR | Confidence | Note |")
        lines.append("|---|---:|---:|---:|---:|---|")
        for c in m["cells"]:
            note = "on the gate" if c.get("at_gate") else ""
            lines.append(f"| {c['category']} | {c['n']} | {money.fmt(int(round(c['median_lsl'])))} | {money.fmt(int(round(c['iqr_lsl'][0])))}–{money.fmt(int(round(c['iqr_lsl'][1])))} | {c['confidence']} | {note} |")
        lines.append("")
    lines.append(f"{m['suppressed_cells']} of {m['total_cells']} market cells are suppressed or on hold (n<{settings.min_cell} or confidence below {settings.min_confidence:g}).")
    lines.append("")
    lines.append("## Interpretation limits")
    lines.append("")
    for item in payload["interpretation_limits"]:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## Provenance")
    lines.append("")
    lines.append(f"- Inputs: events {', '.join(payload['provenance']['events'])}; market snapshot #{payload['provenance']['market_snapshot_id']} "
                 f"(checksum {str(payload['provenance']['market_source_checksum'])[:16]}…)")
    lines.append(f"- Output SHA-256 (payload digest): `{payload.get('payload_sha256', '—')}`")
    lines.append(f"- Excluded by design: {', '.join(payload['event_aggregates'][0]['excluded_dimensions'])}.")
    lines.append("")
    return "\n".join(lines)


def latest_output(con, period: str | None = None) -> dict | None:
    if period:
        row = con.execute("SELECT * FROM mwep_outputs WHERE period = ? ORDER BY id DESC LIMIT 1", (period,)).fetchone()
    else:
        row = con.execute("SELECT * FROM mwep_outputs ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    d = dict(row)
    try:
        d["payload"] = json.loads(d["payload_json"])
    except ValueError:
        d["payload"] = None
    return d
