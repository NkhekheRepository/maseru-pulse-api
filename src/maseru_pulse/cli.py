"""Command-line interface — `pulse <command>`."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from . import (
    approvals, capture, db, governance, importer, integrity, intelligence, market, mwep, ontology, reports,
    render, scheduler,
)
from .config import load_settings


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _con(settings):
    return db.ensure_db(settings)


def _parse_line(spec: str) -> dict:
    parts = spec.split(":")
    if len(parts) < 2:
        raise SystemExit(f"invalid --line '{spec}' (expected SKU:QTY[:UNIT_PRICE_LSL])")
    line = {"sku": parts[0], "qty": int(parts[1])}
    if len(parts) >= 3 and parts[2] not in ("", "menu"):
        line["unit_price_ls"] = int(round(float(parts[2]) * 100))  # LSL -> lisente
    return line


def _parse_tenders(spec: str | None) -> dict | None:
    if not spec:
        return None
    out: dict[str, int] = {}
    for piece in spec.split(","):
        if "=" not in piece:
            raise SystemExit(f"invalid --tender-amount '{piece}' (expected Label=AMOUNT_LSL)")
        label, amt = piece.split("=", 1)
        out[label.strip()] = int(round(float(amt)))
    return out


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_init(settings, args) -> int:
    con = _con(settings)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    settings.raw_dir.mkdir(parents=True, exist_ok=True)
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    db.audit(con, "init", "store", str(settings.db_path), actor="cli")
    con.commit()
    con.close()
    _out({"db": str(settings.db_path), "repo": str(settings.repo_root), "schema": db.SCHEMA_VERSION})
    return 0


def cmd_import(settings, args) -> int:
    con = _con(settings)
    meta = {
        "name": args.name, "client": args.client, "venue": args.venue, "region": args.region,
        "starts_at_sast": args.starts, "ends_at_sast": args.ends, "vat_rate_pct": args.vat_rate,
        "status": "closed" if args.closed else None,
    }
    meta = {k: v for k, v in meta.items() if v is not None}
    result = importer.import_evidence(con, settings, args.event, args.dir, meta=meta)
    con.close()
    _out(result)
    return 0


def cmd_integrity(settings, args) -> int:
    con = _con(settings)
    event_ids = [args.event] if args.event else [e["id"] for e in importer.list_events(con)]
    for eid in event_ids:
        res = integrity.run_integrity(con, settings, eid)
        _out({"event_id": eid, "score": res["score"], "grade": res["grade"], "passed": res["passed"],
              "warned": res["warned"], "failed": res["failed"], "run_id": res.get("run_id")})
    con.close()
    return 0


def cmd_report(settings, args) -> int:
    con = _con(settings)
    audiences = ["internal", "client"] if args.audience == "both" else [args.audience]
    if args.event:
        event_ids = [args.event]
    else:
        event_ids = [e["id"] for e in importer.list_events(con)]
        event_ids = [e for e in event_ids if importer.event_kpis(con, e)["sales_count"] > 0]
    for eid in event_ids:
        for aud in audiences:
            res = reports.build_event_report(con, settings, eid, audience=aud, pdf=not args.no_pdf)
            _out(res)
    con.close()
    return 0


def cmd_master(settings, args) -> int:
    con = _con(settings)
    res = reports.build_master_report(con, settings, pdf=not args.no_pdf)
    con.close()
    _out({"dir": res["dir"], "outputs": res["outputs"], "overall": res["status"]["overall_numeric"],
          "scores": res["status"]["scores"]})
    return 0


def cmd_market(settings, args) -> int:
    con = _con(settings)
    if args.action == "sync":
        snap = market.sync_market(con, settings)
        _out({k: v for k, v in snap.items() if k != "cells"} | {"cells": len(snap["cells"])})
    elif args.action == "show":
        snap = market.latest_snapshot(con)
        _out(snap or {"error": "no market snapshot"})
    elif args.action == "export-seed":
        path = market.export_seed_snapshot(con, settings)
        _out({"seed": str(path)})
    con.close()
    return 0


def cmd_mwep(settings, args) -> int:
    con = _con(settings)
    if args.action == "build":
        res = mwep.build_mwep(con, settings, event_id=args.event, period=args.period)
        _out({k: v for k, v in res.items() if k != "payload"})
    elif args.action == "show":
        out = mwep.latest_output(con)
        if out:
            out.pop("payload_json", None)
        _out(out or {"error": "no MWEP output"})
    con.close()
    return 0


def cmd_freshness(settings, args) -> int:
    con = _con(settings)
    rep = scheduler.freshness_report(con, settings)
    con.close()
    _out(rep)
    return 0 if rep["ok"] or not args.strict else 2


def cmd_status(settings, args) -> int:
    con = _con(settings)
    events = importer.list_events(con)
    rows = []
    for ev in events:
        k = importer.event_kpis(con, ev["id"])
        lat = integrity.latest_run(con, ev["id"])
        rows.append({"id": ev["id"], "name": ev["name"], "receipts": k["receipts_count"],
                     "gross_ls": k["gross_ls"], "net_ls": k["net_ls"],
                     "integrity": f"{lat['score']} ({lat['grade']})" if lat else None})
    snap = market.latest_snapshot(con)
    out = mwep.latest_output(con)
    _out({
        "db": str(settings.db_path), "events": rows,
        "market": {"snapshot_id": snap["id"], "freshness_days": snap.get("freshness_days"),
                   "publishable": sum(1 for c in snap["cells"] if c.get("status") == "publishable")} if snap else None,
        "mwep": {"period": out["period"], "sha256": out["payload_sha256"][:16] + "…"} if out else None,
        "audit_chain": db.audit_chain(con),
        "lineage_records": con.execute("SELECT COUNT(*) AS n FROM lineage").fetchone()["n"],
        "pending_approvals": approvals.pending_count(con),
    })
    con.close()
    return 0


def cmd_serve(settings, args) -> int:
    import uvicorn

    from .api import create_app

    app = create_app(settings)
    host = args.host or str(settings.get("api.host", "127.0.0.1"))
    port = int(args.port or settings.get("api.port", 8430))
    print(f"Maseru Pulse dashboard: http://{host}:{port}/  (read-only; Ctrl+C to stop)")
    uvicorn.run(app, host=host, port=port, log_level="warning")
    return 0


# ---- Capture -----------------------------------------------------------------

def cmd_shift_open(settings, args) -> int:
    con = _con(settings)
    _out(capture.open_shift(con, args.event, args.register, opened_by=args.by, opening_float_ls=args.float_ls))
    con.close()
    return 0


def cmd_shift_close(settings, args) -> int:
    con = _con(settings)
    _out(capture.close_shift(con, args.event, args.register, counted_cash_ls=args.counted_ls, closed_by=args.by))
    con.close()
    return 0


def cmd_sale(settings, args) -> int:
    con = _con(settings)
    res = capture.create_sale(
        con, settings, args.event, args.register, tender=args.tender,
        amount_ls=args.amount_ls, lines=[_parse_line(s) for s in (args.line or [])] or None,
        tender_amounts=_parse_tenders(args.tender_amount), staff_ref=args.staff,
        external_ref=args.ref, order_ref=args.order, occurred_at_utc=args.at,
    )
    _out(res)
    con.close()
    return 0


def cmd_refund(settings, args) -> int:
    con = _con(settings)
    res = capture.create_refund(
        con, settings, args.event, args.register, args.original, amount_ls=args.amount_ls,
        tender=args.tender, reason=args.reason, external_ref=args.ref, staff_ref=args.staff, occurred_at_utc=args.at,
    )
    _out(res)
    con.close()
    return 0


def cmd_reconcile(settings, args) -> int:
    con = _con(settings)
    _out(capture.reconcile_tender(con, args.event, args.tender, args.collected_ls, reconciled_by=args.by, note=args.note))
    con.close()
    return 0


# ---- Approvals ---------------------------------------------------------------

def cmd_approval(settings, args) -> int:
    con = _con(settings)
    if args.action == "request":
        _out(approvals.request(con, args.type, args.ref, args.classification, requested_by=args.by, note=args.note))
    elif args.action == "decide":
        _out(approvals.decide(con, args.id, args.decision, decided_by=args.by, note=args.note))
    elif args.action == "list":
        _out({"approvals": approvals.list_approvals(con)})
    con.close()
    return 0


def cmd_ontology(settings, args) -> int:
    con = _con(settings)
    graph = ontology.build_ontology(con, settings)
    con.close()
    if args.json:
        _out(graph)
    else:
        _out({"generated_at": graph["generated_at"], "counts": graph["counts"]})
    return 0


def cmd_lineage(settings, args) -> int:
    con = _con(settings)
    _out(ontology.provenance(con))
    con.close()
    return 0


# ---- Update (single command that keeps the platform and report current) --------

def run_tests(settings) -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(settings.repo_root / "src") + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    # No extra -q here: pyproject's addopts already carries -q, and double -q suppresses the
    # "N passed" summary line that the readiness score records.
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--tb=short"], cwd=str(settings.repo_root), capture_output=True, text=True,
        timeout=900, env=env,
    )
    tail = [ln for ln in (proc.stdout + "\n" + proc.stderr).strip().splitlines() if ln.strip()]
    summary_line = tail[-1] if tail else ""
    for ln in reversed(tail):
        if "passed" in ln or "failed" in ln or "error" in ln:
            summary_line = ln.strip("= ").strip()
            break
    result = {
        "ran_at": db.utc_now(), "returncode": proc.returncode, "passed": proc.returncode == 0,
        "summary": summary_line[:300],
    }
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "last_tests.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    return result


def cmd_update(settings, args) -> int:
    con = _con(settings)
    steps: list[dict] = []
    event_ids = [args.event] if args.event else [e["id"] for e in importer.list_events(con)]
    reportable = [e for e in event_ids if importer.event_kpis(con, e)["sales_count"] > 0]

    for eid in reportable:
        res = integrity.run_integrity(con, settings, eid, actor="pulse-update")
        steps.append({"step": f"integrity:{eid}", "score": res["score"], "grade": res["grade"]})

    try:
        snap = market.sync_market(con, settings, actor="pulse-update")
        steps.append({"step": "market_sync", "mode": snap["mode"], "raw": snap["raw_rows"],
                      "deduped": snap["deduped_rows"], "freshness_days": snap.get("freshness_days"),
                      "publishable": snap["publishable_cells"]})
    except FileNotFoundError as exc:
        steps.append({"step": "market_sync", "skipped": str(exc)})

    if reportable:
        try:
            res = mwep.build_mwep(con, settings, event_id=args.event if args.event else None, actor="pulse-update")
            steps.append({"step": "mwep_build", "period": res["period"], "sha256": res["sha256"][:16] + "…",
                          "suppressed": res["suppressed_cells"]})
        except Exception as exc:  # noqa: BLE001 — reported, never hidden
            steps.append({"step": "mwep_build", "error": str(exc)})
        for eid in reportable:
            for aud in ("internal", "client"):
                res = reports.build_event_report(con, settings, eid, audience=aud, pdf=not args.no_pdf, actor="pulse-update")
                steps.append({"step": f"event_report:{eid}:{aud}", "outputs": sorted(res["outputs"])})

    if args.tests:
        t = run_tests(settings)
        steps.append({"step": "tests", "passed": t["passed"], "summary": t["summary"]})

    master = reports.build_master_report(con, settings, pdf=not args.no_pdf, actor="pulse-update")
    steps.append({"step": "master_report", "dir": master["dir"], "overall": master["status"]["overall_numeric"],
                  "outputs": sorted(master["outputs"])})
    fresh = scheduler.freshness_report(con, settings)
    steps.append({"step": "freshness", "ok": fresh["ok"]})
    con.close()
    _out({"updated_at": db.utc_now(), "steps": steps})
    return 0


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pulse", description="Maseru Pulse — commerce & transaction-intelligence platform CLI")
    p.add_argument("--db", help="override store path (default: data/pulse.db)")
    p.add_argument("--config", help="override config path (default: config/pulse.toml)")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("init", help="create the store and directories")
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("import-evidence", help="import a Loyverse-derived evidence directory for an event")
    sp.add_argument("--event", required=True)
    sp.add_argument("--dir", dest="dir", default=None)
    sp.add_argument("--name"); sp.add_argument("--client"); sp.add_argument("--venue")
    sp.add_argument("--region", default=None); sp.add_argument("--starts"); sp.add_argument("--ends")
    sp.add_argument("--vat-rate", type=float, default=None, dest="vat_rate")
    sp.add_argument("--closed", action="store_true")
    sp.set_defaults(func=cmd_import)

    sp = sub.add_parser("integrity", help="run the transaction integrity checks")
    sp.add_argument("--event")
    sp.set_defaults(func=cmd_integrity)

    sp = sub.add_parser("report", help="build event report(s) and evidence exhibits")
    sp.add_argument("--event"); sp.add_argument("--audience", choices=["internal", "client", "both"], default="both")
    sp.add_argument("--no-pdf", action="store_true")
    sp.set_defaults(func=cmd_report)

    sp = sub.add_parser("master-report", help="build the master Maseru Pulse report")
    sp.add_argument("--no-pdf", action="store_true")
    sp.set_defaults(func=cmd_master)

    sp = sub.add_parser("market", help="market rail (LIMI read-only bridge)")
    sp.add_argument("action", choices=["sync", "show", "export-seed"])
    sp.set_defaults(func=cmd_market)

    sp = sub.add_parser("mwep", help="MWEP aggregate brief")
    sp.add_argument("action", choices=["build", "show"])
    sp.add_argument("--event"); sp.add_argument("--period")
    sp.set_defaults(func=cmd_mwep)

    sp = sub.add_parser("freshness", help="freshness report for events and market rail")
    sp.add_argument("--strict", action="store_true", help="exit 2 when anything is stale")
    sp.set_defaults(func=cmd_freshness)

    sp = sub.add_parser("status", help="store summary")
    sp.set_defaults(func=cmd_status)

    sp = sub.add_parser("serve", help="serve the read-only localhost API and dashboard")
    sp.add_argument("--host"); sp.add_argument("--port", type=int)
    sp.set_defaults(func=cmd_serve)

    sp = sub.add_parser("update", help="one command: integrity → market → MWEP → reports → master report")
    sp.add_argument("--no-pdf", action="store_true"); sp.add_argument("--tests", action="store_true")
    sp.add_argument("--event")
    sp.set_defaults(func=cmd_update)

    sp = sub.add_parser("ontology", help="show the object graph counts")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_ontology)

    sp = sub.add_parser("lineage", help="show provenance records and the audit chain")
    sp.set_defaults(func=cmd_lineage)

    # capture
    sp = sub.add_parser("shift-open", help="open a shift on a register")
    sp.add_argument("--event", required=True); sp.add_argument("--register", required=True)
    sp.add_argument("--float-ls", type=int, default=0, dest="float_ls"); sp.add_argument("--by")
    sp.set_defaults(func=cmd_shift_open)

    sp = sub.add_parser("shift-close", help="close a shift with a counted cash total")
    sp.add_argument("--event", required=True); sp.add_argument("--register", required=True)
    sp.add_argument("--counted-ls", type=int, required=True, dest="counted_ls"); sp.add_argument("--by")
    sp.set_defaults(func=cmd_shift_close)

    sp = sub.add_parser("sale", help="capture a sale (Pulse Capture)")
    sp.add_argument("--event", required=True); sp.add_argument("--register", required=True)
    sp.add_argument("--tender"); sp.add_argument("--amount-ls", type=int, dest="amount_ls")
    sp.add_argument("--line", action="append", help="SKU:QTY[:UNIT_PRICE_LSL] (repeatable)")
    sp.add_argument("--tender-amount", dest="tender_amount", help="Label=AMOUNT_LSL[,Label=AMOUNT_LSL]")
    sp.add_argument("--staff"); sp.add_argument("--ref", help="idempotency key"); sp.add_argument("--order")
    sp.add_argument("--at", help="occurred_at UTC ISO timestamp")
    sp.set_defaults(func=cmd_sale)

    sp = sub.add_parser("refund", help="capture a refund against an original sale")
    sp.add_argument("--event", required=True); sp.add_argument("--register", required=True)
    sp.add_argument("--original", required=True, help="receipt number of the original sale")
    sp.add_argument("--amount-ls", type=int, dest="amount_ls"); sp.add_argument("--tender")
    sp.add_argument("--reason"); sp.add_argument("--ref"); sp.add_argument("--staff"); sp.add_argument("--at")
    sp.set_defaults(func=cmd_refund)

    sp = sub.add_parser("reconcile-tender", help="record an external collection for a tender (e.g. Packages)")
    sp.add_argument("--event", required=True); sp.add_argument("--tender", required=True)
    sp.add_argument("--collected-ls", type=int, required=True, dest="collected_ls")
    sp.add_argument("--by"); sp.add_argument("--note")
    sp.set_defaults(func=cmd_reconcile)

    sp = sub.add_parser("approval", help="release approvals for external products")
    sp.add_argument("action", choices=["request", "decide", "list"])
    sp.add_argument("--type"); sp.add_argument("--ref"); sp.add_argument("--classification", default="CLIENT")
    sp.add_argument("--id", type=int); sp.add_argument("--decision", choices=["approved", "rejected", "withdrawn"])
    sp.add_argument("--by"); sp.add_argument("--note")
    sp.set_defaults(func=cmd_approval)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings(db=args.db, config_path=args.config)
    return int(args.func(settings, args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
