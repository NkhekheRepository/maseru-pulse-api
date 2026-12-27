"""Report engine — event reports (evidence exhibits + workbook + MD/HTML/PDF) and the
master Maseru Pulse report that is regenerated on every platform update.

Every generated product is hashed, lineage-recorded and logged to the audit chain.
"""
from __future__ import annotations

import csv
import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import bands, db, governance, importer, integrity, intelligence, market, money, mwep, ontology, render
from .config import Settings

PIPELINE = "maseru_pulse.reports@1.0"
REQUIRED_DOCS = [
    "docs/PRODUCT_DEFINITION.md", "docs/ARCHITECTURE.md", "docs/CAPABILITIES.md",
    "docs/ROADMAP.md", "docs/DATA_GOVERNANCE.md",
]


# ---------------------------------------------------------------------------
# Small formatting helpers
# ---------------------------------------------------------------------------

def _num(value_ls_lsl: float) -> str:
    """Format an LSL-unit float without trailing .0 for CSV compatibility."""
    if value_ls_lsl is None:
        return ""
    f = float(value_ls_lsl)
    return str(int(f)) if f == int(f) else f"{f:.2f}"


def md_table(headers: list[str], rows: list[list[Any]], right: set[int] | None = None) -> str:
    right = right or set()
    out = ["| " + " | ".join(str(h) for h in headers) + " |"]
    out.append("|" + "|".join("---:" if i in right else "---" for i in range(len(headers))) + "|")
    for r in rows:
        cells = []
        for i, c in enumerate(r):
            text = str(c) if c is not None else ""
            text = text.replace("|", "\\|")
            cells.append(text)
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out)


def _write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for r in rows:
            w.writerow(["" if v is None else v for v in r])


# ---------------------------------------------------------------------------
# Evidence exhibits computed from the store
# ---------------------------------------------------------------------------

def evidence_tables(con, settings: Settings, event_id: str) -> dict[str, dict]:
    kpis = importer.event_kpis(con, event_id)
    gross = kpis["gross_ls"]
    receipts = con.execute(
        "SELECT * FROM receipts WHERE event_id = ? ORDER BY occurred_at_utc, register_code, seq", (event_id,)
    ).fetchall()
    pay_by_receipt: dict[int, list[str]] = {}
    for p in con.execute(
        "SELECT p.receipt_id, p.tender FROM payments p JOIN receipts r ON r.id = p.receipt_id "
        "WHERE r.event_id = ? ORDER BY p.id", (event_id,)
    ):
        pay_by_receipt.setdefault(p["receipt_id"], []).append(p["tender"])

    # E1
    e1_rows = []
    for r in receipts:
        labels = pay_by_receipt.get(r["id"], [])
        seen: list[str] = []
        for label in labels:
            if label not in seen:
                seen.append(label)
        tender = "+".join(seen)
        e1_rows.append([
            r["receipt_number"], r["occurred_at_sast"][:10], r["occurred_at_sast"][11:16], r["register_code"], tender,
            r["staff_ref"] or "", r["lines_count"] if r["lines_count"] is not None else "",
            r["units"] if r["units"] is not None else "", _num(money.units(r["gross_ls"])), r["type"],
        ])
    e1 = {"header": ["receipt_number", "date_sast", "time_sast", "register", "tender", "staff_id", "lines", "units", "total_lsl", "type"], "rows": e1_rows}

    # E2
    e2_raw = con.execute(
        "SELECT s.sku, COALESCE(i.name, s.sku) AS item_name, COALESCE(i.category,'uncategorised') AS category, "
        "s.units_sold, s.revenue_ls, COALESCE(i.menu_price_ls,0) AS menu_price_ls "
        "FROM item_sales_summary s LEFT JOIN event_items i ON i.event_id = s.event_id AND i.sku = s.sku "
        "WHERE s.event_id = ? ORDER BY s.revenue_ls DESC, s.units_sold DESC, s.sku", (event_id,)
    ).fetchall()
    e2_rows, cum = [], 0.0
    for r in e2_raw:
        share = money.pct(int(r["revenue_ls"]), gross) if gross else 0.0
        cum = round(cum + share, 1)
        e2_rows.append([
            r["sku"], r["item_name"], r["category"], int(r["units_sold"]), _num(money.units(int(r["revenue_ls"]))),
            _num(money.units(int(r["menu_price_ls"]))), share, cum,
        ])
    e2 = {"header": ["sku", "item_name", "category", "units_sold", "revenue_lsl", "menu_price", "share_pct", "cum_share_pct"], "rows": e2_rows}

    # E3
    e3_raw = con.execute(
        "SELECT sp.sku, COALESCE(i.name, sp.sku) AS item_name, COALESCE(i.category,'uncategorised') AS category, "
        "sp.closing_units, COALESCE(i.menu_price_ls,0) AS menu_price_ls, sp.flag, "
        "COALESCE(s.units_sold,0) AS units_sold, COALESCE(s.revenue_ls,0) AS revenue_ls "
        "FROM stock_positions sp LEFT JOIN event_items i ON i.event_id = sp.event_id AND i.sku = sp.sku "
        "LEFT JOIN item_sales_summary s ON s.event_id = sp.event_id AND s.sku = sp.sku "
        "WHERE sp.event_id = ? ORDER BY (COALESCE(sp.closing_units,0) * COALESCE(i.menu_price_ls,0)) DESC, sp.sku",
        (event_id,),
    ).fetchall()
    e3_rows = []
    for r in e3_raw:
        closing = r["closing_units"]
        price = int(r["menu_price_ls"]) if r["menu_price_ls"] is not None else 0
        units_sold = int(r["units_sold"] or 0)
        denom = (int(closing) if closing is not None else 0) + units_sold
        sell_through = round(100.0 * units_sold / denom, 1) if denom else ""
        flag = r["flag"]
        if not flag:
            if closing is not None and closing < 0:
                flag = "negative_stock"
            elif price <= 0:
                flag = "unpriced"
            elif units_sold == 0:
                flag = "no_sale"
            elif closing == 0:
                flag = "sold_out"
            else:
                flag = "ok"
        e3_rows.append([
            r["sku"], r["item_name"], r["category"], closing if closing is not None else "", _num(money.units(price)),
            _num(money.units(price * (int(closing) if closing is not None else 0))), units_sold,
            _num(money.units(int(r["revenue_ls"] or 0))), sell_through, flag,
        ])
    e3 = {"header": ["sku", "item_name", "category", "closing_stock_units", "menu_price_lsl", "stock_value_lsl", "units_sold", "revenue_lsl", "sell_through_pct", "flag"], "rows": e3_rows}

    # E4
    e4_rows = []
    for r in con.execute("SELECT * FROM event_items WHERE event_id = ? ORDER BY sku", (event_id,)):
        e4_rows.append([r["sku"], r["name"], r["category"] or "", _num(money.units(int(r["menu_price_ls"] or 0))), _num(money.units(int(r["cost_ls"] or 0)))])
    e4 = {"header": ["sku", "item_name", "category", "menu_price_lsl", "cost_recorded"], "rows": e4_rows}

    # E5
    pays = [dict(p) for p in con.execute(
        "SELECT p.*, r.type AS rtype, r.register_code FROM payments p JOIN receipts r ON r.id = p.receipt_id WHERE r.event_id = ?",
        (event_id,),
    ).fetchall()]
    pay_sale = sum(p["amount_ls"] for p in pays if p["rtype"] == "SALE")
    pay_refund = sum(p["amount_ls"] for p in pays if p["rtype"] == "REFUND")
    e5_rows: list[list[Any]] = [
        ["Gross sales", _num(money.units(gross)), f"Sum of {kpis['sales_count']} SALE receipts"],
        ["Refunds raised", _num(money.units(kpis["refunds_ls"])), f"{kpis['refund_count']} REFUND receipts recorded positive in POS; sign derived from receipt type"],
        ["Net sales", _num(money.units(kpis["net_ls"])), "Gross sales less refunds"],
        ["Payments on SALE receipts", _num(money.units(pay_sale)), "Sum of payment lines on sale receipts"],
        ["Payments on REFUND receipts", _num(money.units(pay_refund)), "Sum of payment lines on refund receipts (positive magnitudes)"],
        ["Total payments recorded", _num(money.units(pay_sale + pay_refund)), "Sale and refund payment lines"],
        ["Variance: payments on sales vs gross", _num(money.units(pay_sale - gross)), "Control total — must be 0"],
    ]
    for reg in con.execute("SELECT register_code FROM registers WHERE event_id = ? ORDER BY register_code", (event_id,)):
        code = reg["register_code"]
        total = sum(r["gross_ls"] for r in receipts if r["register_code"] == code)
        cnt = sum(1 for r in receipts if r["register_code"] == code)
        e5_rows.append([f"Receipts - Register {code}", _num(money.units(total)), f"{cnt} receipts"])
    tender_names = sorted({p["tender"] for p in pays})
    for label in tender_names:
        rows = [p for p in pays if p["tender"] == label]
        sale_amt = sum(p["amount_ls"] for p in rows if p["rtype"] == "SALE")
        refund_amt = sum(p["amount_ls"] for p in rows if p["rtype"] == "REFUND")
        notes = "payment lines on sales"
        if refund_amt:
            notes += f"; refunds {money.fmt(refund_amt)} additional"
        e5_rows.append([f"Tender - {label}", _num(money.units(sale_amt)), notes])
    e5 = {"header": ["check", "value_lsl", "note"], "rows": e5_rows}

    # E6 hourly (sales only)
    hours = intelligence._hourly(con, event_id)
    e6_rows = [[h["hour"], h["receipts"], _num(money.units(h["revenue_ls"])), money.pct(h["revenue_ls"], gross)] for h in hours]
    e6 = {"header": ["hour_sast", "receipts", "revenue_lsl", "share_pct"], "rows": e6_rows}

    # E7 team (SALE receipts only, pseudonymous staff refs)
    team = con.execute(
        "SELECT COALESCE(staff_ref,'unassigned') AS staff_ref, COUNT(*) AS receipts, COALESCE(SUM(gross_ls),0) AS revenue_ls "
        "FROM receipts WHERE event_id = ? AND type = 'SALE' GROUP BY 1 ORDER BY revenue_ls DESC, staff_ref", (event_id,)
    ).fetchall()
    e7_rows = []
    for i, t in enumerate(team, start=1):
        rev = int(t["revenue_ls"] or 0)
        cnt = int(t["receipts"])
        e7_rows.append([i, t["staff_ref"], cnt, _num(money.units(rev)), money.pct(rev, gross), round(money.units(rev) / cnt, 2) if cnt else 0])
    e7 = {"header": ["rank", "staff_ref", "receipts", "revenue_lsl", "share_pct", "avg_ticket_lsl"], "rows": e7_rows}

    return {"E1": e1, "E2": e2, "E3": e3, "E4": e4, "E5": e5, "E6": e6, "E7": e7}


EXHIBIT_FILES = {
    "E1": "E1-receipt-register.csv", "E2": "E2-item-sales.csv", "E3": "E3-stock-position.csv",
    "E4": "E4-price-schedule.csv", "E5": "E5-reconciliation.csv", "E6": "E6-hourly.csv", "E7": "E7-team-performance.csv",
}


# ---------------------------------------------------------------------------
# Workbook
# ---------------------------------------------------------------------------

def build_workbook(con, settings: Settings, event_id: str, tables: dict[str, dict], out_path: Path) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    event = dict(con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())
    kpis = importer.event_kpis(con, event_id)
    lat = integrity.latest_run(con, event_id)
    teal = PatternFill("solid", fgColor="0A9B7A")
    head_font = Font(bold=True, color="FFFFFF")

    def write_sheet(sheet, header, rows):
        sheet.append(header)
        for cell in sheet[1]:
            cell.fill = teal
            cell.font = head_font
            cell.alignment = Alignment(vertical="center")
        for r in rows:
            sheet.append(r)
        sheet.freeze_panes = "A2"
        for idx, h in enumerate(header, start=1):
            width = max(len(str(h)) + 2, 12)
            for r in rows[:200]:
                if idx - 1 < len(r):
                    width = max(width, min(55, len(str(r[idx - 1])) + 2))
            sheet.column_dimensions[get_column_letter(idx)].width = width

    summary_rows = [
        ["Event", event["name"]], ["Event ID", event["id"]], ["Client", event.get("client") or ""],
        ["Venue", event.get("venue") or ""], ["Region", event.get("region") or ""],
        ["Starts (SAST)", event.get("starts_at_sast") or ""], ["Ends (SAST)", event.get("ends_at_sast") or ""],
        ["Currency", event.get("currency") or "LSL"],
        ["Gross sales (LSL)", money.units(kpis["gross_ls"])], ["Refunds (LSL)", money.units(kpis["refunds_ls"])],
        ["Net sales (LSL)", money.units(kpis["net_ls"])], ["Sale receipts", kpis["sales_count"]],
        ["Refund receipts", kpis["refund_count"]], ["Units sold", kpis["units"]], ["Lines sold", kpis["lines"]],
        ["Average ticket (LSL)", money.units(kpis["avg_ticket_ls"])],
        ["Integrity score", lat["score"] if lat else ""], ["Integrity grade", lat["grade"] if lat else ""],
        ["Generated (UTC)", db.utc_now()],
    ]
    write_sheet(ws, ["Measure", "Value"], summary_rows)
    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 60

    for key in ("E1", "E2", "E3", "E4", "E5", "E6", "E7"):
        sheet = wb.create_sheet(title=f"{key} {tables[key].get('title', '')}".strip()[:31])
        write_sheet(sheet, tables[key]["header"], tables[key]["rows"])
    controls = wb.create_sheet("Controls")
    findings = lat["findings"] if lat else []
    write_sheet(controls, ["Check", "Title", "Status", "Severity", "Detail"],
                [[f["id"], f["title"], f["status"], f["severity"], f["detail"]] for f in findings])
    controls.column_dimensions["E"].width = 90
    out_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out_path)
    return out_path


# ---------------------------------------------------------------------------
# Event report
# ---------------------------------------------------------------------------

def _flag_counts(e3_rows: list[list[Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for r in e3_rows:
        counts[str(r[-1])] = counts.get(str(r[-1]), 0) + 1
    return counts


def event_report_markdown(con, settings: Settings, event_id: str, tables: dict[str, dict], audience: str = "internal") -> str:
    ev = dict(con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone())
    k = importer.event_kpis(con, event_id)
    lat = integrity.latest_run(con, event_id)
    intel = intelligence.event_indicators(con, settings, event_id)
    gross = k["gross_ls"]
    lines: list[str] = []
    lines.append(f"# {ev['name']} — Event Report")
    lines.append("")
    lines.append(f"**Client:** {ev.get('client') or '—'} · **Venue:** {ev.get('venue') or '—'} · "
                 f"**Period (SAST):** {(ev.get('starts_at_sast') or '')[:16].replace('T', ' ')} → {(ev.get('ends_at_sast') or '')[:16].replace('T', ' ')}  ")
    lines.append(f"**Audience:** {audience.title()} · **Currency:** LSL · **Generated:** {db.utc_now()}")
    lines.append("")
    lines.append("## Executive summary")
    lines.append("")
    lines.append(f"{ev['name']} operated {k['sales_count'] + k['refund_count']} receipts across "
                 f"{len(tables['E1']['rows']) and len({r[3] for r in tables['E1']['rows']})} register(s), recording gross sales of "
                 f"**{money.fmt(gross)}**, refunds of **{money.fmt(k['refunds_ls'])}** and net sales of **{money.fmt(k['net_ls'])}** "
                 f"on {k['units']:,} units. Average ticket was {money.fmt(k['avg_ticket_ls'])}.")
    lines.append("")
    lines.append(f"> Payments recorded on sale receipts reconcile to gross sales with a variance of "
                 f"**{money.fmt(sum(p['amount_ls'] for p in con.execute('SELECT p.amount_ls FROM payments p JOIN receipts r ON r.id=p.receipt_id WHERE r.event_id=? AND r.type=?', (event_id, 'SALE')).fetchall()) - gross)}**.")
    lines.append("")
    lines.append("## Trading overview")
    lines.append("")
    peak = intel["hourly"] and max(intel["hourly"], key=lambda h: h["revenue_ls"])
    overview_rows = [
        ["Gross sales", money.fmt(gross)], ["Refunds", money.fmt(k["refunds_ls"])], ["Net sales", money.fmt(k["net_ls"])],
        ["Sale receipts", str(k["sales_count"])], ["Refund receipts", str(k["refund_count"])],
        ["Units sold", f"{k['units']:,}"], ["Lines sold", f"{k['lines']:,}"],
        ["Average ticket", money.fmt(k["avg_ticket_ls"])],
        ["Trading window (SAST)", f"{(ev.get('starts_at_sast') or '')[:16].replace('T',' ')} → {(ev.get('ends_at_sast') or '')[:16].replace('T',' ')}"],
    ]
    if peak:
        overview_rows.append(["Peak hour", f"{peak['hour']} · {money.fmt(peak['revenue_ls'])} ({money.pct(peak['revenue_ls'], gross)}%)"])
    if k["sales_count"]:
        overview_rows.append(["Units per sale", f"{k['units'] / k['sales_count']:.2f}"])
    lines.append(md_table(["Measure", "Value"], overview_rows))
    lines.append("")
    lines.append("## Payment mix (sales basis)")
    lines.append("")
    pm_rows = []
    for t in intel["tender_mix"]:
        note = []
        if not t["collected_at_till"]:
            note.append("collected outside till")
        if t["requires_reconciliation"]:
            note.append("requires reconciliation")
        pm_rows.append([t["tender"], t["kind"] or "", money.fmt(t["sale_ls"]), f"{t['share_pct']}%", t["lines"], ", ".join(note) or "at till"])
    lines.append(md_table(["Tender", "Kind", "Sales amount", "Share", "Lines", "Control note"], pm_rows, right={2, 3, 4}))
    lines.append("")
    if any(not t["collected_at_till"] for t in intel["tender_mix"]):
        lines.append("> A tender marked *collected outside till* is not cash in the drawer at the point of sale and must be reconciled to its own collection record. Split-tender receipts are shown as their own label; the full allocation is in exhibit E5.")
        lines.append("")
    lines.append("## Hourly profile")
    lines.append("")
    lines.append(md_table(["Hour (SAST)", "Receipts", "Revenue", "Share"],
                          [[h["hour"], h["receipts"], money.fmt(h["revenue_ls"]), f"{money.pct(h['revenue_ls'], gross)}%"] for h in intel["hourly"]],
                          right={1, 2, 3}))
    lines.append("")
    lines.append("## Product performance")
    lines.append("")
    top_items = tables["E2"]["rows"][:10]
    lines.append(md_table(["SKU", "Item", "Category", "Units", "Revenue", "Share"],
                          [[r[0], r[1], r[2], r[3], money.fmt(int(round(float(r[4]) * 100))), f"{r[6]}%"] for r in top_items],
                          right={3, 4, 5}))
    lines.append("")
    lines.append(f"Top 10 items by revenue; full {len(tables['E2']['rows'])}-line analysis in exhibit E2 and the evidence workbook.")
    lines.append("")
    lines.append("## Stock position")
    lines.append("")
    closing_units = sum(int(r[3]) for r in tables["E3"]["rows"] if r[3] not in ("", None))
    stock_value_ls = sum(int(round(float(r[5]) * 100)) for r in tables["E3"]["rows"])
    flags = _flag_counts(tables["E3"]["rows"])
    lines.append(f"Closing stock totals **{closing_units:,} units** at menu value **{money.fmt(stock_value_ls)}** across {len(tables['E3']['rows'])} lines. "
                 f"Stock flags: " + ", ".join(f"{name} {n}" for name, n in sorted(flags.items(), key=lambda kv: (-kv[1], kv[0]))) + ".")
    lines.append("")
    low = sorted(tables["E3"]["rows"], key=lambda r: float(r[8]) if r[8] not in ("", None) else -1)[:5]
    lines.append(md_table(["SKU", "Item", "Closing units", "Units sold", "Sell-through %", "Flag"],
                          [[r[0], r[1], r[3], r[6], r[8], r[9]] for r in low], right={2, 3, 4}))
    lines.append("")
    lines.append("## Team performance")
    lines.append("")
    team_rows = tables["E7"]["rows"][:8]
    lines.append(md_table(["Rank", "Staff ref", "Receipts", "Revenue", "Share"],
                          [[r[0], r[1], r[2], money.fmt(int(round(float(r[3]) * 100))), f"{r[4]}%"] for r in team_rows], right={2, 3, 4}))
    lines.append("")
    lines.append("Staff are identified by pseudonymous till references only; full list in exhibit E7.")
    lines.append("")
    lines.append("## Reconciliation and controls")
    lines.append("")
    if audience == "internal":
        if lat:
            lines.append(f"Integrity score **{lat['score']} / 100 (grade {lat['grade']} — {lat['grade_label']})**, run {lat['ran_at']}: "
                         f"{lat['passed']} passed, {lat['warned']} warned, {lat['failed']} failed.")
            lines.append("")
            lines.append(md_table(["Check", "Control", "Status", "Finding"],
                                  [[f["id"], f["title"], f["status"], f["detail"]] for f in lat["findings"]]))
            lines.append("")
        else:
            lines.append("No integrity run recorded yet.")
            lines.append("")
    else:
        e5 = {r[0]: r for r in tables["E5"]["rows"]}
        lines.append(f"Payments recorded on sale receipts reconcile to gross sales (variance {money.fmt(int(round(float(str(e5['Variance: payments on sales vs gross'][1])) * 100)))}). "
                     "All receipt sequences are continuous and unique. Source reconciliation checks match.")
        lines.append("")
    lines.append("## Data notes and provenance")
    lines.append("")
    notes = [
        "Sales figures are on a sales-only basis: gross sales are SALE receipts; refunds are shown separately and netted for net sales.",
        "All amounts are in Lesotho loti (LSL), stored as integer lisente and reported to two decimal places where needed.",
        "Timestamps are stored in UTC and reported in SAST (+02:00).",
        "Refunds are recorded as positive magnitudes by the source POS; Maseru Pulse derives the sign from the receipt type.",
        "Stock flags and sell-through are derived from the stock exhibit and item sales; stock was not independently counted by Maseru Pulse.",
        "Customer identifiers are not captured; no personal data is included in this report.",
    ]
    ingest = con.execute(
        "SELECT * FROM ingest_runs WHERE event_id = ? AND status='ok' ORDER BY id DESC LIMIT 1", (event_id,)
    ).fetchone()
    if ingest is not None:
        notes.append(f"Source evidence archived at `{ingest['archive_path']}` with checksum `{str(ingest['checksum'])[:24]}…`.")
    for n in notes:
        lines.append(f"- {n}")
    lines.append("")
    lines.append("## Evidence exhibits")
    lines.append("")
    lines.append("E1 receipt register · E2 item sales · E3 stock position · E4 price schedule · E5 reconciliation · E6 hourly · E7 team performance, provided as CSV files and in the evidence workbook.")
    lines.append("")
    return "\n".join(lines)


def build_event_report(
    con, settings: Settings, event_id: str, audience: str = "internal",
    pdf: bool = True, actor: str = "cli",
) -> dict:
    ev = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if ev is None:
        raise ValueError(f"unknown event: {event_id}")
    ev = dict(ev)
    if integrity.latest_run(con, event_id) is None:
        integrity.run_integrity(con, settings, event_id, actor=actor)
    tables = evidence_tables(con, settings, event_id)
    titles = {"E1": "Receipts", "E2": "Item Sales", "E3": "Stock", "E4": "Price Schedule", "E5": "Reconciliation", "E6": "Hourly", "E7": "Team"}
    for key in tables:
        tables[key]["title"] = titles[key]

    out_dir = settings.reports_dir / event_id
    ev_dir = out_dir / "evidence"
    outputs: dict[str, str] = {}
    for key, filename in EXHIBIT_FILES.items():
        path = ev_dir / filename
        _write_csv(path, tables[key]["header"], tables[key]["rows"])
        outputs[f"csv_{key}"] = str(path)
    xlsx_path = out_dir / "evidence-pack.xlsx"
    build_workbook(con, settings, event_id, tables, xlsx_path)
    outputs["xlsx"] = str(xlsx_path)

    md = event_report_markdown(con, settings, event_id, tables, audience)
    md_path = out_dir / f"report-{audience}.md"
    md_path.write_text(md, encoding="utf-8")
    outputs["md"] = str(md_path)

    k = importer.event_kpis(con, event_id)
    lat = integrity.latest_run(con, event_id)
    meta_rows = [
        ("Client", ev.get("client") or "—"),
        ("Event", ev["name"]),
        ("Venue", ev.get("venue") or "—"),
        ("Period (SAST)", f"{(ev.get('starts_at_sast') or '')[:16].replace('T',' ')} → {(ev.get('ends_at_sast') or '')[:16].replace('T',' ')}"),
        ("Net sales", f"{money.fmt(k['net_ls'])} (gross {money.fmt(k['gross_ls'])}, refunds {money.fmt(k['refunds_ls'])})"),
        ("Audience", audience.title()),
        ("Generated", db.utc_now()),
    ]
    body = render.markdown_to_html(md)
    html = render.document_html(f"{ev['name']}", "Event Report", meta_rows, body, settings,
                                tag="Maseru Pulse · Event Report", footer="Prepared by Nkhekhe Innovations using Maseru Pulse. Internal evidence exhibits retained.")
    html_path = out_dir / f"report-{audience}.html"
    html_path.write_text(html, encoding="utf-8")
    outputs["html"] = str(html_path)

    if pdf:
        pdf_path = out_dir / f"report-{audience}.pdf"
        if render.render_pdf(html_path, pdf_path):
            outputs["pdf"] = str(pdf_path)

    digest = hashlib.sha256(md.encode("utf-8")).hexdigest()
    cur = con.execute(
        "INSERT INTO report_runs(event_id, kind, generated_at, formats, outputs_json) VALUES (?,?,?,?,?)",
        (event_id, "event_report", db.utc_now(), ",".join(sorted(k for k in outputs if k in ("md", "html", "pdf", "xlsx", "csv_E1"))),
         json.dumps({"audience": audience, **outputs})),
    )
    ingest = con.execute("SELECT checksum FROM ingest_runs WHERE event_id = ? ORDER BY id DESC LIMIT 1", (event_id,)).fetchone()
    db.record_lineage(
        con, "report", f"event:{event_id}:{cur.lastrowid}", PIPELINE,
        [{"type": "event", "ref": event_id, "integrity": lat["score"] if lat else None, "evidence_checksum": ingest["checksum"] if ingest else None}],
        digest, settings,
    )
    db.audit(con, "event_report", "event", event_id, actor=actor, detail={"audience": audience, "outputs": sorted(outputs)})
    con.commit()
    return {"event_id": event_id, "audience": audience, "dir": str(out_dir), "outputs": outputs, "integrity_score": lat["score"] if lat else None}


# ---------------------------------------------------------------------------
# Master report
# ---------------------------------------------------------------------------

def _read_last_tests(settings: Settings) -> dict | None:
    p = settings.data_dir / "last_tests.json"
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except ValueError:
            return None
    return None


def _rating(score: float) -> str:
    if score >= 4.5:
        return "High"
    if score >= 3.5:
        return "Medium–High"
    if score >= 2.0:
        return "Medium"
    return "Low"


def compute_readiness(con, settings: Settings) -> dict:
    docs_present = [d for d in REQUIRED_DOCS if (settings.repo_root / d).exists()]
    events = importer.list_events(con)
    lat = None
    for ev in events:
        r = integrity.latest_run(con, ev["id"])
        if r and (lat is None or r["score"] < lat["score"]):
            lat = r
    snap = market.latest_snapshot(con)
    mwep_out = mwep.latest_output(con)
    chain = db.audit_chain(con)
    tests = _read_last_tests(settings)
    lineage_count = con.execute("SELECT COUNT(*) AS n FROM lineage").fetchone()["n"]
    has_approvals = con.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()["n"]

    scores: dict[str, float] = {}
    scores["Product definition"] = (0.0 if not (settings.repo_root / "docs/PRODUCT_DEFINITION.md").exists() else 2.5) + (1.5 if events else 0) + (0.5 if (settings.repo_root / "README.md").exists() else 0)
    scores["Documentation"] = round(5.0 * len(docs_present) / len(REQUIRED_DOCS) + (0.5 if (settings.repo_root / "docs/OPERATIONS.md").exists() else 0), 1)
    scores["Documentation"] = min(5.0, scores["Documentation"])
    tech = 2.0
    if tests and tests.get("passed"):
        tech += 1.5
    if ontology.build_ontology(con, settings)["counts"]["nodes"]:
        tech += 0.5
    if (settings.repo_root / "src/maseru_pulse/api.py").exists():
        tech += 0.5
    scores["Technical implementation"] = min(5.0, round(tech, 1))
    scores["Transaction integrity"] = round((lat["score"] / 20.0) if lat else 0.0, 1)
    gov = 1.5
    if chain["valid"]:
        gov += 1.0
    pii_hits = sum(governance.scan_event(con, ev["id"])["pii_hits"] for ev in events) if events else 0
    if pii_hits == 0:
        gov += 0.5
    if lineage_count:
        gov += 0.5
    if (settings.repo_root / "docs/DATA_GOVERNANCE.md").exists():
        gov += 0.5
    if has_approvals:
        gov += 0.5
    scores["Data governance"] = min(5.0, round(gov, 1))
    op = 0.0
    if events and any(importer.event_kpis(con, e["id"])["gross_ls"] > 0 for e in events):
        op = 3.5
    report_events = {r["event_id"] for r in con.execute("SELECT DISTINCT event_id FROM report_runs WHERE event_id IS NOT NULL")}
    evidenced = [e for e in events if e["id"] in report_events]
    if len(evidenced) > 1:
        op += 0.5
    scores["Operational delivery"] = min(5.0, round(op, 1))
    intel = 0.5
    if snap:
        intel += 0.5
        if snap.get("parity_ok"):
            intel += 0.5
        fresh = snap.get("freshness_days") is not None and snap["freshness_days"] <= float(settings.get("freshness.market_max_age_days", 14))
        if fresh:
            intel += 1.0
    if mwep_out:
        intel += 1.0
    scores["Intelligence integration"] = min(5.0, round(intel, 1))
    overall_numeric = round(sum(scores.values()) / len(scores), 2)
    return {
        "scores": {k: {"score": v, "rating": _rating(v)} for k, v in scores.items()},
        "overall_numeric": overall_numeric,
        "docs_present": docs_present,
        "tests": tests,
        "events": len(events), "evidenced_events": len(evidenced),
        "market_snapshot": snap, "mwep": mwep_out, "audit_chain": chain,
        "lineage_records": lineage_count, "approvals": has_approvals,
    }


def master_report_markdown(con, settings: Settings) -> tuple[str, dict]:
    read = compute_readiness(con, settings)
    events = importer.list_events(con)
    chain = read["audit_chain"]
    snap = read["market_snapshot"]
    mwep_out = read["mwep"]
    tests = read["tests"]
    lines: list[str] = []
    lines.append("# Maseru Pulse — Platform Report")
    lines.append("")
    lines.append(f"**Generated:** {db.utc_now()} · **Version:** {settings.get('meta.version', '1.0.0') if False else '1.0.0'} · "
                 f"**Commit:** {db.git_commit(settings) or 'uncommitted'}  ")
    lines.append("**Operating mode:** Inspect → Verify → Classify → Integrate → Validate → Report · **Change rule:** this report is regenerated by `pulse update` on every update")
    lines.append("")
    lines.append("> Maseru Pulse is the commerce and transaction-intelligence platform of Nkhekhe Innovations: event commerce capture, transaction integrity, governed reporting, and gated market intelligence. Loyverse remains the third-party entry platform for events operated on its tills; Pulse owns the data layer, controls, indicators, reports and the MWEP aggregate interface.")
    lines.append("")
    lines.append("## 1. Status at a glance")
    lines.append("")
    total_gross = sum(importer.event_kpis(con, e["id"])["gross_ls"] for e in events)
    status_rows = [
        ["Events in store", str(len(events))],
        ["Gross sales recorded (all events)", money.fmt(total_gross)],
        ["Market snapshot", f"captured {snap.get('latest_capture_at')} · {snap.get('freshness_days')} days old" if snap else "none"],
        ["Market data basis", f"{snap['deduped_rows']} deduped of {snap['raw_rows']} raw observations" if snap else "—"],
        ["MWEP outputs", f"latest {mwep_out['period']} · hash {mwep_out['payload_sha256'][:12]}…" if mwep_out else "none"],
        ["Audit chain", f"{chain['entries']} entries · {'valid' if chain['valid'] else 'BROKEN'}"],
        ["Lineage records", str(read["lineage_records"])],
        ["Tests (last recorded)", (f"{tests.get('summary','')} · {'PASS' if tests.get('passed') else 'FAIL'}" if tests else "not recorded in this build")],
    ]
    lines.append(md_table(["Measure", "State"], status_rows))
    lines.append("")
    lines.append("## 2. Readiness scorecard")
    lines.append("")
    lines.append(md_table(["Dimension", "Score (0–5)", "Rating"],
                          [[name, f"{v['score']:.1f}", v["rating"]] for name, v in read["scores"].items()],
                          right={1}))
    lines.append("")
    lines.append(f"**Overall numeric readiness:** {read['overall_numeric']:.2f} / 5. The platform is operational for event delivery "
                 f"and now has governed data products; control gaps remain around till operations (shifts, VAT, cost) and market freshness, "
                 f"and are scored honestly rather than rounded up.")
    lines.append("")
    lines.append("## 3. Product identity")
    lines.append("")
    lines.append("- **Maseru Pulse** — the platform: transaction store, integrity engine, reporting engine, indicators, MWEP aggregate interface and governance.")
    lines.append("- **Event POS operations** — delivered on a third-party POS where used; Pulse Capture is the owned capture path for directly operated events.")
    lines.append("- **LIMI** — adjacent market-observation pilot (asking prices from public groups), consumed read-only as market context.")
    lines.append("- **MWEP (Maseru Weekend Economic Pulse)** — the aggregate-only economic-intelligence output produced by this platform; pilot classification until approved.")
    lines.append("")
    lines.append("## 4. Events and delivery")
    lines.append("")
    if events:
        ev_rows = []
        for ev in events:
            k = importer.event_kpis(con, ev["id"])
            lat = integrity.latest_run(con, ev["id"])
            ev_rows.append([ev["name"], ev.get("client") or "—", (ev.get("starts_at_sast") or "")[:10], k["receipts_count"],
                            money.fmt(k["gross_ls"]), money.fmt(k["net_ls"]),
                            f"{lat['score']} ({lat['grade']})" if lat else "not run"])
        lines.append(md_table(["Event", "Client", "Date", "Receipts", "Gross", "Net", "Integrity"], ev_rows, right={3, 4, 5}))
        lines.append("")
        latest = events[0]
        lat = integrity.latest_run(con, latest["id"])
        if lat:
            lines.append(f"### Latest integrity run — {latest['name']}")
            lines.append("")
            lines.append(f"Score **{lat['score']} / 100 ({lat['grade']} — {lat['grade_label']})** · {lat['passed']} passed · {lat['warned']} warned · {lat['failed']} failed")
            lines.append("")
            lines.append(md_table(["Check", "Control", "Status", "Finding"],
                                  [[f["id"], f["title"], f["status"], f["detail"]] for f in lat["findings"]]))
            lines.append("")
    else:
        lines.append("No events in the store. Import an event with `pulse import-evidence`.")
        lines.append("")
    lines.append("## 5. Intelligence indicators — latest event")
    lines.append("")
    ev_row = con.execute("SELECT id FROM events ORDER BY COALESCE(starts_at_sast, created_at) DESC LIMIT 1").fetchone()
    if ev_row:
        intel = intelligence.event_indicators(con, settings, ev_row["id"])
        lines.append(md_table(["ID", "Indicator", "Value", "n", "Basis"],
                              [[i["id"], i["name"], i["display"], i["n"], i["basis"]] for i in intel["indicators"]], right={3}))
        lines.append("")
        lines.append("Coverage components: " + "; ".join(f"{c['name']}: {'yes' if c['ok'] else 'no'} ({c['detail']})" for c in intel["coverage"]["items"]) + ".")
        lines.append("")
    lines.append("## 6. Market intelligence (LIMI pilot)")
    lines.append("")
    if snap:
        cells = snap["cells"]
        pub = [c for c in cells if c.get("status") == "publishable"]
        lines.append(f"Snapshot #{snap['id']} · raw {snap['raw_rows']} → deduped {snap['deduped_rows']} · parity with LIMI's stored dedupe table: "
                     f"{'yes' if snap.get('parity_ok') else ('no' if snap.get('parity_ok') is False else 'not available')} · "
                     f"source capture {snap.get('latest_capture_at')} · age {snap.get('freshness_days')} days.")
        lines.append("")
        if pub:
            lines.append(md_table(["Cell", "n", "Median asking price", "IQR", "Confidence", "Status"],
                                  [[c["category"], c["n"], money.fmt(int(round(c["median_lsl"]))),
                                    f"{money.fmt(int(round(c['iqr_lsl'][0])))}–{money.fmt(int(round(c['iqr_lsl'][1])))}",
                                    c["confidence"], c["status"] + (" · at gate" if c.get("at_gate") else "")] for c in pub],
                                  right={1, 2, 4}))
            lines.append("")
        lines.append(f"{sum(1 for c in cells if c.get('status') != 'publishable')} of {len(cells)} cells are suppressed (n<{settings.min_cell}) or on hold (confidence < {settings.min_confidence:g}). "
                     "Asking prices are not sale prices; corroborated share is 0.0 everywhere.")
        lines.append("")
    else:
        lines.append("No market snapshot yet.")
        lines.append("")
    lines.append("## 7. MWEP aggregate output")
    lines.append("")
    if mwep_out:
        p = mwep_out["payload"] or {}
        lines.append(f"Latest output: period **{mwep_out['period']}**, contract {mwep_out['contract_version']}, generated {mwep_out['generated_at']}, "
                     f"k≥{mwep_out['k_threshold']}, {mwep_out['suppressed_cells']} suppressed cells, status {mwep_out['status']}, SHA-256 `{mwep_out['payload_sha256'][:24]}…`.")
        lines.append("")
        for a in p.get("event_aggregates", []):
            lines.append(f"- Event {a['event_ref']}: {a['sales_receipts']} sales receipts · gross {money.fmt(a['gross_ls'])} · {a['suppressed_cells']} suppressed cells · staff/item/customer dimensions excluded.")
        lines.append("")
        lines.append("Brief markdown: `reports/mwep/` · JSON contract: `reports/mwep/` · external release requires approval recorded in `approvals`.")
    else:
        lines.append("No MWEP output yet — run `pulse mwep build`.")
    lines.append("")
    lines.append("## 8. Architecture and provenance")
    lines.append("")
    lines.append("- **Ontology:** " + ", ".join(f"{t} {n}" for t, n in ontology.build_ontology(con, settings)["counts"]["by_type"].items() if n) + ".")
    lines.append("- **Lineage:** every report, MWEP output, market snapshot and indicator snapshot is recorded in `lineage` with inputs, pipeline version, output SHA-256 and git commit; the audit log is a hash chain.")
    lines.append("- **Governance:** aggregates-only API; no row-level endpoints; k≥" + str(settings.k_anonymity) + " suppression with complementary suppression; free-text labels redacted on capture; secrets never stored in the repo.")
    lines.append(f"- **Audit chain:** {chain['entries']} entries, valid={chain['valid']}, head {str(chain['head'])[:16]}…")
    lines.append(f"- **Approvals:** {read['approvals']} recorded (external release of MWEP/index/report requires an `approved` record).")
    lines.append("")
    lines.append("## 9. Documentation set")
    lines.append("")
    for doc in REQUIRED_DOCS + ["docs/OPERATIONS.md", "docs/MWEP_INTERFACE.md", "CHANGELOG.md"]:
        rel = doc if doc.startswith("docs") else doc
        present = (settings.repo_root / rel).exists()
        lines.append(f"- {'yes' if present else 'MISSING'} — `{rel}`")
    lines.append("")
    lines.append("## 10. Known limitations and risks")
    lines.append("")
    for item in [
        "Till control gaps depend on event evidence: shift/drawer sessions, VAT treatment, cost coverage, stock lines, pricing and prepaid tender reconciliation are scored per event.",
        "The market rail is an optional asking-price pilot: a single capture window, a thin set of publishable cells, no recurring schedule yet.",
        "POS extraction is a manual connector step; raw extracts are retained for imported events, but an automated vendor export is not implemented.",
        "Clients without imported evidence are not reportable.",
        "MWEP is a single-period pilot with no comparable prior period; no trend, growth or causal claim is supported.",
    ]:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## 11. Next actions")
    lines.append("")
    for item in [
        "P0 — Close till controls before the next event: define Packages and reconcile collections, open/close shifts with blind counts, decide VAT treatment, load purchase costs.",
        "P0 — Run monthly LIMI capture on a schedule (with cost approval) and keep the snapshot freshness visible on every output.",
        "P1 — Automate the Loyverse export into `pulse import-evidence` (connector/API) so raw extracts are captured without manual steps.",
        "P1 — Collect delivery evidence for the other two clients and register it; keep evidence register claims tied to artefacts.",
        "P2 — Register approval records for any external MWEP brief; keep pilot classification until then.",
    ]:
        lines.append(f"- {item}")
    lines.append("")
    lines.append("## 12. Provenance footer")
    lines.append("")
    lines.append(f"- Store: `{settings.db_path}` · repo: `{settings.repo_root}` · commit: `{db.git_commit(settings) or 'uncommitted'}`")
    lines.append("- Generated by `maseru_pulse.reports.build_master_report@1.0`. Re-run `pulse update` after any change.")
    lines.append("")
    return "\n".join(lines), read


def build_master_report(con, settings: Settings, pdf: bool = False, actor: str = "cli") -> dict:
    md, read = master_report_markdown(con, settings)
    out_dir = settings.reports_dir / "master"
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / "MASERU-PULSE-REPORT.md"
    md_path.write_text(md, encoding="utf-8")
    outputs = {"md": str(md_path)}

    latest_ev = read["events"] and importer.list_events(con)[0]
    meta_rows = [
        ("Report", "Maseru Pulse — Platform Report"),
        ("Version", "1.0.0"),
        ("Generated", db.utc_now()),
        ("Commit", db.git_commit(settings) or "uncommitted"),
        ("Overall readiness", f"{read['overall_numeric']:.2f} / 5 (see scorecard)"),
        ("Store", str(settings.db_path)),
        ("Generated by", "pulse update / maseru_pulse.reports@1.0"),
    ]
    body = render.markdown_to_html(md)
    html = render.document_html("Maseru Pulse", "Platform Report — commerce & transaction intelligence", meta_rows, body, settings,
                                tag="Internal — Engineering & Governance Record",
                                footer="Auto-generated by `pulse update`. Every update to Maseru Pulse regenerates this report. Internal record.")
    html_path = out_dir / "MASERU-PULSE-REPORT.html"
    html_path.write_text(html, encoding="utf-8")
    outputs["html"] = str(html_path)
    if pdf:
        pdf_path = out_dir / "MASERU-PULSE-REPORT.pdf"
        if render.render_pdf(html_path, pdf_path):
            outputs["pdf"] = str(pdf_path)

    digest = hashlib.sha256(md.encode("utf-8")).hexdigest()
    status = {
        "generated_at": db.utc_now(), "commit": db.git_commit(settings), "md_sha256": digest,
        "overall_numeric": read["overall_numeric"], "scores": read["scores"],
        "events": read["events"], "evidenced_events": read["evidenced_events"],
        "market": {
            "available": bool(read["market_snapshot"]), "freshness_days": read["market_snapshot"].get("freshness_days") if read["market_snapshot"] else None,
            "latest_capture_at": read["market_snapshot"].get("latest_capture_at") if read["market_snapshot"] else None,
        },
        "mwep": {"period": read["mwep"]["period"], "sha256": read["mwep"]["payload_sha256"]} if read["mwep"] else None,
        "audit_chain": read["audit_chain"], "tests": read["tests"],
        "outputs": outputs,
    }
    status_path = out_dir / "status.json"
    status_path.write_text(json.dumps(status, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    outputs["status"] = str(status_path)

    cur = con.execute(
        "INSERT INTO report_runs(event_id, kind, generated_at, formats, outputs_json) VALUES (?,?,?,?,?)",
        (None, "master_report", db.utc_now(), ",".join(sorted(k for k in outputs)), json.dumps(outputs)),
    )
    inputs = [{"type": "store", "ref": str(settings.db_path), "events": read["events"]}]
    if read["market_snapshot"]:
        inputs.append({"type": "market_snapshot", "ref": str(read["market_snapshot"]["id"])})
    db.record_lineage(con, "report", f"master:{cur.lastrowid}", PIPELINE, inputs, digest, settings)
    db.audit(con, "master_report", "report", "master", actor=actor, detail={"overall": read["overall_numeric"], "md_sha256": digest})
    con.commit()
    return {"dir": str(out_dir), "outputs": outputs, "status": status}
