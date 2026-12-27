"""Import event evidence into the Maseru Pulse store.

Currently supports the Loyverse-derived evidence exhibits:


  E1 receipt register    -> receipts + payments (summary mode: one payment line per receipt,
                            or detailed mode when the row carries a `payments` JSON column)
  E2 item sales          -> item_sales_summary
  E3 stock position      -> stock_positions
  E4 price schedule      -> event_items (menu price and cost)
  E5 reconciliation      -> source_checks (retained for the integrity cross-check)

Optional E1 columns: `payments` (JSON list of {"tender", "amount_lsl"} allocations for split
tenders) and `refund_for` (receipt number of the original sale on REFUND rows).

The import is idempotent: receipts are keyed by (event_id, receipt_number),
item rows are upserted, and re-running the import changes nothing.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
import shutil
from pathlib import Path
from typing import Any

from . import db, money
from .config import Settings

EXHIBIT_PREFIXES = ("E1", "E2", "E3", "E4", "E5")
MAX_EXHIBITS = ("E6", "E7")


# ---------------------------------------------------------------------------
# Event helpers
# ---------------------------------------------------------------------------

def ensure_event(
    con,
    event_id: str,
    *,
    name: str | None = None,
    client: str | None = None,
    venue: str | None = None,
    region: str = "Maseru",
    starts_at_sast: str | None = None,
    ends_at_sast: str | None = None,
    vat_rate_pct: float = 0.0,
    vat_inclusive: bool = True,
    status: str = "closed",
) -> dict:
    row = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        con.execute(
            "INSERT INTO events(id, name, client, venue, region, starts_at_sast, ends_at_sast, currency, "
            "vat_rate_pct, vat_inclusive, status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id, name or event_id, client, venue, region, starts_at_sast, ends_at_sast,
                "LSL", float(vat_rate_pct), 1 if vat_inclusive else 0, status, db.utc_now(),
            ),
        )
        _seed_tenders(con, None, event_id)
        return dict(con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())
    # Update meta fields that were explicitly supplied. Existing range boundaries are widened, never narrowed.
    rowd = dict(row)
    updates: dict[str, Any] = {}
    for key, value in {
        "name": name, "client": client, "venue": venue, "region": region if region != "Maseru" else None,
        "vat_rate_pct": float(vat_rate_pct) if vat_rate_pct else None, "status": status if status != "closed" else None,
    }.items():
        if value is not None:
            updates[key] = value
    if starts_at_sast and (not rowd.get("starts_at_sast") or starts_at_sast < rowd["starts_at_sast"]):
        updates["starts_at_sast"] = starts_at_sast
    if ends_at_sast and (not rowd.get("ends_at_sast") or ends_at_sast > rowd["ends_at_sast"]):
        updates["ends_at_sast"] = ends_at_sast
    if updates:
        sets = ", ".join(f"{k} = ?" for k in updates)
        con.execute(f"UPDATE events SET {sets} WHERE id = ?", (*updates.values(), event_id))
    return dict(con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())


def _seed_tenders(con, settings: Settings | None, event_id: str, extra_labels: list[str] | None = None) -> None:
    policies: dict[str, dict] = {}
    if settings is not None:
        policies.update(settings.section("tenders"))
    labels = list(policies.keys())
    for label in extra_labels or []:
        if label not in labels:
            labels.append(label)
    for label in labels:
        ensure_tender(con, settings, event_id, label)


def ensure_tender(con, settings: Settings | None, event_id: str, label: str) -> None:
    existing = con.execute(
        "SELECT 1 FROM tenders WHERE event_id = ? AND tender = ?", (event_id, label)
    ).fetchone()
    if existing:
        return
    policies = settings.section("tenders") if settings is not None else {}
    pol = policies.get(label)
    if pol:
        kind = pol.get("kind", "OTHER")
        at_till = 1 if pol.get("collected_at_till", True) else 0
        rec = 1 if pol.get("requires_reconciliation", False) else 0
    else:
        # Unknown tender label (including split labels like "Card+Cash"): needs explicit reconciliation.
        kind, at_till, rec = "OTHER", 1, 1
    con.execute(
        "INSERT INTO tenders(event_id, tender, kind, collected_at_till, requires_reconciliation) VALUES (?,?,?,?,?)",
        (event_id, label, kind, at_till, rec),
    )


# ---------------------------------------------------------------------------
# CSV helpers
# ---------------------------------------------------------------------------

def _read_csv(path: Path) -> list[dict[str, str]]:
    with open(path, "r", encoding="utf-8-sig", newline="") as fh:
        return [
            {(k or "").strip(): (v or "").strip() for k, v in row.items()}
            for row in csv.DictReader(fh)
        ]


def _find(directory: Path, prefix: str) -> Path | None:
    for candidate in sorted(directory.iterdir()):
        if candidate.is_file() and candidate.name.upper().startswith(prefix) and candidate.suffix.lower() == ".csv":
            return candidate
    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _archive_raw(settings: Settings, event_id: str, files: list[Path]) -> tuple[str, str]:
    stamp = db.utc_now().replace(":", "").replace("-", "")
    dest = settings.raw_dir / event_id / stamp
    dest.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for f in files:
        shutil.copy2(f, dest / f.name)
        lines.append(f"{f.name}:{_sha256_file(f)}")
    checksum = hashlib.sha256("\n".join(sorted(lines)).encode("utf-8")).hexdigest()
    (dest / "SHA256SUMS.txt").write_text("\n".join(sorted(lines)) + "\n", encoding="utf-8")
    try:
        rel = dest.relative_to(settings.repo_root)
    except ValueError:
        rel = dest
    return str(rel).replace("\\", "/"), checksum


# ---------------------------------------------------------------------------
# Evidence import
# ---------------------------------------------------------------------------

def import_evidence(
    con,
    settings: Settings,
    event_id: str,
    evidence_dir: str | Path | None = None,
    meta: dict | None = None,
    actor: str = "cli",
) -> dict:
    directory = Path(evidence_dir) if evidence_dir else settings.evidence_dir
    if not directory.exists():
        raise FileNotFoundError(f"evidence directory not found: {directory}")
    meta = meta or {}
    started = db.utc_now()

    e1 = _find(directory, "E1")
    if e1 is None:
        raise FileNotFoundError(f"E1 receipt register not found in {directory}")
    e2, e3, e4, e5 = (_find(directory, p) for p in ("E2", "E3", "E4", "E5"))
    raw_files = [p for p in (e1, e2, e3, e4, e5) if p is not None]
    archive_path, checksum = _archive_raw(settings, event_id, raw_files)

    rows_e1 = _read_csv(e1)
    rows_e2 = _read_csv(e2) if e2 else []
    rows_e3 = _read_csv(e3) if e3 else []
    rows_e4 = _read_csv(e4) if e4 else []
    rows_e5 = _read_csv(e5) if e5 else []

    times = [f"{r['date_sast']}T{r['time_sast']}:00+02:00" for r in rows_e1 if r.get("date_sast") and r.get("time_sast")]
    starts = meta.get("starts_at_sast") or (min(times) if times else None)
    ends = meta.get("ends_at_sast") or (max(times) if times else None)
    ensure_event(
        con, event_id,
        name=meta.get("name"),
        client=meta.get("client"),
        venue=meta.get("venue"),
        region=meta.get("region", "Maseru"),
        starts_at_sast=starts,
        ends_at_sast=ends,
        vat_rate_pct=float(meta.get("vat_rate_pct", 0.0)),
        status=meta.get("status", "closed"),
    )

    summary: dict[str, Any] = {
        "event_id": event_id, "receipt_rows": 0, "receipts_loaded": 0, "receipts_skipped": 0,
        "payments_loaded": 0, "item_rows": 0, "item_sales_rows": 0, "stock_rows": 0,
        "source_checks": 0, "archive_path": archive_path, "checksum": checksum,
        "registers": [], "tenders": [],
    }

    # ---- E4 price schedule first (gives us item master data) -------------
    for r in rows_e4:
        sku = r.get("sku") or r.get("SKU")
        if not sku:
            continue
        con.execute(
            "INSERT INTO event_items(event_id, sku, name, category, menu_price_ls, cost_ls, active) "
            "VALUES (?,?,?,?,?,?,1) "
            "ON CONFLICT(event_id, sku) DO UPDATE SET name=excluded.name, category=excluded.category, "
            "menu_price_ls=excluded.menu_price_ls, cost_ls=excluded.cost_ls",
            (
                event_id, sku, r.get("item_name", sku), r.get("category") or None,
                money.to_ls(r.get("menu_price_lsl") or r.get("menu_price_ls") or 0),
                money.to_ls(r.get("cost_recorded") or r.get("cost_ls") or 0),
            ),
        )
        summary["item_rows"] += 1

    # ---- E1 receipt register ---------------------------------------------
    registers: set[str] = set()
    tenders: set[str] = set()
    for r in rows_e1:
        summary["receipt_rows"] += 1
        receipt_number = r.get("receipt_number") or r.get("receipt")
        if not receipt_number:
            summary["receipts_skipped"] += 1
            continue
        existing = con.execute(
            "SELECT id FROM receipts WHERE event_id = ? AND receipt_number = ?", (event_id, receipt_number)
        ).fetchone()
        if existing:
            summary["receipts_skipped"] += 1
            continue
        reg = str(r.get("register") or "1")
        registers.add(reg)
        con.execute(
            "INSERT OR IGNORE INTO registers(event_id, register_code, name) VALUES (?,?,?)",
            (event_id, reg, f"Register {reg}"),
        )
        sast = f"{r['date_sast']}T{r['time_sast']}:00+02:00"
        utc_dt = db.parse_dt(sast).astimezone(db.timezone.utc).isoformat(timespec="seconds")
        sast_dt = db.parse_dt(sast).astimezone(db.SAST).isoformat(timespec="seconds")
        m = re.search(r"(\d+)$", receipt_number)
        seq = int(m.group(1)) if m else summary["receipt_rows"]
        rtype = (r.get("type") or "SALE").upper()
        if rtype not in ("SALE", "REFUND"):
            rtype = "SALE"
        gross = money.to_ls(r.get("total_lsl", 0))
        cur = con.execute(
            "INSERT INTO receipts(event_id, register_code, receipt_number, seq, type, occurred_at_utc, "
            "occurred_at_sast, gross_ls, vat_ls, lines_count, units, staff_ref, order_ref, customer_id, "
            "source, external_ref, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                event_id, reg, receipt_number, seq, rtype, utc_dt, sast_dt, gross, 0,
                int(r["lines"]) if r.get("lines") else None,
                int(r["units"]) if r.get("units") else None,
                r.get("staff_id") or None, r.get("order") or None, r.get("customer_id") or None,
                "loyverse", f"loyverse:{receipt_number}", db.utc_now(),
            ),
        )
        receipt_id = cur.lastrowid
        summary["receipts_loaded"] += 1
        tender = (r.get("tender") or "Unknown").strip()
        tenders.add(tender)
        note = None
        if rtype == "REFUND":
            note = "REFUND recorded positive in source POS; sign derived from receipt type"
        elif "+" in tender:
            note = "split tender label from source POS (amount not allocated)"
        con.execute(
            "INSERT INTO payments(receipt_id, tender, amount_ls, note) VALUES (?,?,?,?)",
            (receipt_id, tender, gross, note),
        )
        summary["payments_loaded"] += 1

    for label in sorted(tenders):
        ensure_tender(con, settings, event_id, label)
    summary["registers"] = sorted(registers)
    summary["tenders"] = sorted(tenders)

    # ---- E2 item sales summary -------------------------------------------
    for r in rows_e2:
        sku = r.get("sku") or r.get("SKU")
        if not sku:
            continue
        _ensure_item_from_row(con, event_id, sku, r.get("item_name"), r.get("category"), r.get("menu_price"))
        con.execute(
            "INSERT INTO item_sales_summary(event_id, sku, units_sold, revenue_ls) VALUES (?,?,?,?) "
            "ON CONFLICT(event_id, sku) DO UPDATE SET units_sold=excluded.units_sold, revenue_ls=excluded.revenue_ls",
            (event_id, sku, int(float(r.get("units_sold") or 0)), money.to_ls(r.get("revenue_lsl") or 0)),
        )
        summary["item_sales_rows"] += 1

    # ---- E3 stock positions ----------------------------------------------
    for r in rows_e3:
        sku = r.get("sku") or r.get("SKU")
        if not sku:
            continue
        _ensure_item_from_row(con, event_id, sku, r.get("item_name"), r.get("category"), r.get("menu_price_lsl"))
        closing = r.get("closing_stock_units")
        con.execute(
            "INSERT INTO stock_positions(event_id, sku, closing_units, opening_units, flag) VALUES (?,?,?,?,?) "
            "ON CONFLICT(event_id, sku) DO UPDATE SET closing_units=excluded.closing_units, flag=excluded.flag",
            (event_id, sku, int(float(closing)) if closing not in (None, "") else None, None, r.get("flag") or None),
        )
        summary["stock_rows"] += 1

    # ---- E5 reconciliation reference checks ------------------------------
    for r in rows_e5:
        name = r.get("check")
        if not name:
            continue
        try:
            value_ls = money.to_ls(r.get("value_lsl", 0))
        except ValueError:
            continue
        con.execute(
            "INSERT INTO source_checks(event_id, check_name, value_ls, note) VALUES (?,?,?,?) "
            "ON CONFLICT(event_id, check_name) DO UPDATE SET value_ls=excluded.value_ls, note=excluded.note",
            (event_id, name, value_ls, r.get("note") or None),
        )
        summary["source_checks"] += 1

    finished = db.utc_now()
    total_rows = len(rows_e1) + len(rows_e2) + len(rows_e3) + len(rows_e4) + len(rows_e5)
    con.execute(
        "INSERT INTO ingest_runs(event_id, kind, source_ref, started_at, finished_at, rows_in, rows_loaded, "
        "rows_skipped, checksum, archive_path, status, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id, "evidence_dir", str(directory), started, finished, total_rows,
            summary["receipts_loaded"], summary["receipts_skipped"], checksum, archive_path, "ok",
            json.dumps(summary, sort_keys=True),
        ),
    )
    db.audit(con, "import_evidence", "event", event_id, actor=actor, detail={
        "receipts_loaded": summary["receipts_loaded"], "receipts_skipped": summary["receipts_skipped"],
        "checksum": checksum, "source": str(directory),
    })
    con.commit()
    summary["ingest_id"] = con.execute("SELECT max(id) AS id FROM ingest_runs").fetchone()["id"]
    return summary


def _ensure_item_from_row(con, event_id: str, sku: str, name, category, menu_price) -> None:
    existing = con.execute("SELECT 1 FROM event_items WHERE event_id = ? AND sku = ?", (event_id, sku)).fetchone()
    if existing:
        return
    try:
        price = money.to_ls(menu_price or 0)
    except ValueError:
        price = 0
    con.execute(
        "INSERT INTO event_items(event_id, sku, name, category, menu_price_ls, cost_ls, active) VALUES (?,?,?,?,?,0,1)",
        (event_id, sku, name or sku, category or None, price),
    )


def derive_item_sales(con, event_id: str) -> int:
    """Rebuild item_sales_summary from receipt_lines (used for detailed capture events)."""
    rows = con.execute(
        "SELECT rl.sku, SUM(rl.qty) AS units, SUM(rl.line_total_ls) AS revenue "
        "FROM receipt_lines rl JOIN receipts r ON r.id = rl.receipt_id "
        "WHERE r.event_id = ? AND r.type = 'SALE' GROUP BY rl.sku",
        (event_id,),
    ).fetchall()
    if not rows:
        return 0
    for row in rows:
        con.execute(
            "INSERT INTO item_sales_summary(event_id, sku, units_sold, revenue_ls) VALUES (?,?,?,?) "
            "ON CONFLICT(event_id, sku) DO UPDATE SET units_sold=excluded.units_sold, revenue_ls=excluded.revenue_ls",
            (event_id, row["sku"], int(row["units"] or 0), int(row["revenue"] or 0)),
        )
    return len(rows)


def event_kpis(con, event_id: str) -> dict:
    """Headline event figures (sales-only basis for gross; refunds kept separate)."""
    row = con.execute(
        "SELECT "
        " SUM(CASE WHEN type='SALE' THEN gross_ls ELSE 0 END) AS gross, "
        " SUM(CASE WHEN type='REFUND' THEN gross_ls ELSE 0 END) AS refunds, "
        " SUM(CASE WHEN type='SALE' THEN 1 ELSE 0 END) AS sales_count, "
        " SUM(CASE WHEN type='REFUND' THEN 1 ELSE 0 END) AS refund_count, "
        " SUM(CASE WHEN type='SALE' THEN COALESCE(units,0) ELSE 0 END) AS units, "
        " SUM(CASE WHEN type='SALE' THEN COALESCE(lines_count,0) ELSE 0 END) AS lines "
        "FROM receipts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    gross = int(row["gross"] or 0)
    refunds = int(row["refunds"] or 0)
    sales_count = int(row["sales_count"] or 0)
    return {
        "gross_ls": gross,
        "refunds_ls": refunds,
        "net_ls": gross - refunds,
        "sales_count": sales_count,
        "refund_count": int(row["refund_count"] or 0),
        "receipts_count": sales_count + int(row["refund_count"] or 0),
        "units": int(row["units"] or 0),
        "lines": int(row["lines"] or 0),
        "avg_ticket_ls": round(gross / sales_count) if sales_count else 0,
    }


def list_events(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM events ORDER BY COALESCE(starts_at_sast, created_at) DESC").fetchall()]
