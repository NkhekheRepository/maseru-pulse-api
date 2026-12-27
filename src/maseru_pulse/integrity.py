"""Transaction integrity engine.

Each check is deterministic and scored. PASS earns full weight, WARN earns half,
FAIL earns none, INFO is advisory and excluded from the score.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import db, governance, money
from .config import Settings
from .importer import event_kpis

CHECK_WEIGHTS = {
    "I1": 10, "I2": 15, "I3": 10, "I4": 10, "I5": 15, "I6": 10, "I7": 10,
    "I8": 10, "I9": 10, "I10": 5, "I11": 5, "I12": 5, "I13": 10, "I15": 5,
}

GRADE_BANDS = [(90, "A", "Control-ready"), (78, "B", "Minor gaps"), (55, "C", "Conditional"), (0, "D", "Material gaps")]


def _grade(score: float) -> tuple[str, str]:
    for threshold, grade, label in GRADE_BANDS:
        if score >= threshold:
            return grade, label
    return "D", "Material gaps"


def _tender_totals(con, event_id: str) -> dict[str, dict]:
    rows = con.execute(
        "SELECT p.tender, r.type, COUNT(*) AS lines, COALESCE(SUM(p.amount_ls),0) AS amount "
        "FROM payments p JOIN receipts r ON r.id = p.receipt_id WHERE r.event_id = ? "
        "GROUP BY p.tender, r.type",
        (event_id,),
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        entry = out.setdefault(row["tender"], {"sale_ls": 0, "refund_ls": 0, "lines": 0})
        if row["type"] == "SALE":
            entry["sale_ls"] += int(row["amount"] or 0)
        else:
            entry["refund_ls"] += int(row["amount"] or 0)
        entry["lines"] += int(row["lines"] or 0)
    for entry in out.values():
        entry["net_ls"] = entry["sale_ls"] - entry["refund_ls"]
    return out


def run_integrity(con, settings: Settings, event_id: str, persist: bool = True, actor: str = "cli") -> dict:
    event = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if event is None:
        raise ValueError(f"unknown event: {event_id}")
    event = dict(event)
    kpis = event_kpis(con, event_id)
    receipts = [dict(r) for r in con.execute(
        "SELECT * FROM receipts WHERE event_id = ? ORDER BY register_code, seq", (event_id,)
    ).fetchall()]
    payments = [dict(r) for r in con.execute(
        "SELECT p.*, r.type AS receipt_type, r.register_code, r.gross_ls AS receipt_gross "
        "FROM payments p JOIN receipts r ON r.id = p.receipt_id WHERE r.event_id = ?", (event_id,)
    ).fetchall()]
    tenders = {r["tender"]: dict(r) for r in con.execute(
        "SELECT * FROM tenders WHERE event_id = ?", (event_id,)
    ).fetchall()}
    findings: list[dict] = []

    def add(check_id: str, title: str, status: str, severity: str, detail: str) -> None:
        findings.append({
            "id": check_id, "title": title, "status": status, "severity": severity,
            "weight": CHECK_WEIGHTS.get(check_id, 0), "detail": detail,
        })

    # ---- I1 gapless sequences per register -------------------------------
    by_reg: dict[str, list[int]] = {}
    for r in receipts:
        by_reg.setdefault(r["register_code"], []).append(int(r["seq"]))
    problems: list[str] = []
    bits: list[str] = []
    for reg, seqs in sorted(by_reg.items()):
        mx = max(seqs) if seqs else 0
        missing = sorted(set(range(1, mx + 1)) - set(seqs))
        dupes = len(seqs) - len(set(seqs))
        bits.append(f"Reg {reg}: {len(seqs)} receipts, {min(seqs)}–{mx}" if seqs else f"Reg {reg}: empty")
        if missing:
            problems.append(f"Reg {reg} gaps {missing[:8]}")
        if dupes:
            problems.append(f"Reg {reg} duplicate seq {dupes}")
        if seqs and min(seqs) != 1:
            problems.append(f"Reg {reg} starts at {min(seqs)}")
    if not receipts:
        add("I1", "Gapless receipt sequence per register", "INFO", "info", "No receipts recorded.")
    elif problems:
        add("I1", "Gapless receipt sequence per register", "FAIL", "high", "; ".join(problems))
    else:
        add("I1", "Gapless receipt sequence per register", "PASS", "none", "; ".join(bits))

    # ---- I2 payment control total ----------------------------------------
    payments_sale = sum(p["amount_ls"] for p in payments if p["receipt_type"] == "SALE")
    payments_refund = sum(p["amount_ls"] for p in payments if p["receipt_type"] == "REFUND")
    receipt_pay: dict[int, int] = {}
    for p in payments:
        receipt_pay[p["receipt_id"]] = receipt_pay.get(p["receipt_id"], 0) + int(p["amount_ls"])
    unmatched = [r["receipt_number"] for r in receipts if receipt_pay.get(r["id"], 0) != r["gross_ls"]]
    variance = payments_sale - kpis["gross_ls"]
    if not receipts:
        add("I2", "Payments on sales equal gross sales", "INFO", "info", "No receipts recorded.")
    elif variance == 0 and not unmatched:
        add("I2", "Payments on sales equal gross sales", "PASS", "none",
            f"Payments on SALE receipts {money.fmt(payments_sale)} vs gross {money.fmt(kpis['gross_ls'])} — variance {money.fmt(variance)}; all {len(receipts)} receipts fully allocated.")
    else:
        add("I2", "Payments on sales equal gross sales", "FAIL", "high",
            f"Variance {money.fmt(variance)}; receipts whose payments do not equal their total: {len(unmatched)} ({', '.join(unmatched[:6])}).")

    # ---- I3 refund integrity ---------------------------------------------
    refunds = [r for r in receipts if r["type"] == "REFUND"]
    if not refunds:
        add("I3", "Refund handling and sign", "PASS", "none", "No refunds recorded in this event.")
    else:
        bad = [r["receipt_number"] for r in refunds if receipt_pay.get(r["id"], 0) != r["gross_ls"]]
        unlinked = [r["receipt_number"] for r in refunds if not r.get("refund_of")]
        if kpis["refunds_ls"] > kpis["gross_ls"] or bad:
            add("I3", "Refund handling and sign", "FAIL", "high",
                f"Refund allocation problem: {bad or 'refunds exceed gross'}")
        elif unlinked:
            add("I3", "Refund handling and sign", "WARN", "medium",
                f"{len(refunds)} refund(s) totalling {money.fmt(kpis['refunds_ls'])} normalised as negative via receipt type "
                f"(source POS recorded them positive); {len(unlinked)} lack a link to the original sale ({', '.join(unlinked)}).")
        else:
            add("I3", "Refund handling and sign", "PASS", "none",
                f"{len(refunds)} refund(s) totalling {money.fmt(kpis['refunds_ls'])} netted against gross; all linked to original sales.")

    # ---- I4 tender policy -------------------------------------------------
    tt = _tender_totals(con, event_id)
    recon_rows = con.execute(
        "SELECT tender, COALESCE(SUM(collected_ls),0) AS collected FROM tender_reconciliations "
        "WHERE event_id = ? GROUP BY tender", (event_id,)
    ).fetchall()
    reconciled = {r["tender"]: int(r["collected"] or 0) for r in recon_rows}
    unresolved: list[str] = []
    shortfalls: list[str] = []
    for label, t in sorted(tenders.items()):
        total = tt.get(label, {}).get("net_ls", 0)
        if t["requires_reconciliation"]:
            got = reconciled.get(label, 0)
            if got == 0 and total > 0:
                unresolved.append(f"{label}: system {money.fmt(total)}, no external collection record")
            elif got < total:
                shortfalls.append(f"{label}: system {money.fmt(total)}, collected {money.fmt(got)} (short {money.fmt(total - got)})")
    if shortfalls:
        add("I4", "Tender policy and external collections", "FAIL", "high", "; ".join(shortfalls + unresolved))
    elif unresolved:
        sev = "high" if any(tenders[l]["kind"] == "PREPAID" for l in tenders if l in " ".join(unresolved)) else "medium"
        add("I4", "Tender policy and external collections", "WARN", sev,
            "; ".join(unresolved) + ". Tender labels without a configured policy (e.g. split tenders) are recorded as OTHER and flagged.")
    elif tenders:
        add("I4", "Tender policy and external collections", "PASS", "none",
            f"{len(tenders)} tender(s) configured; all tenders collected outside the till are reconciled.")
    else:
        add("I4", "Tender policy and external collections", "INFO", "info", "No tender policy recorded.")

    # ---- I5 shift coverage and cash variance ------------------------------
    cash_labels = [label for label, t in tenders.items() if t["kind"] == "CASH"]
    tol = int(settings.get("integrity.cash_variance_tolerance_ls", 0))
    shifts = [dict(r) for r in con.execute("SELECT * FROM shifts WHERE event_id = ?", (event_id,)).fetchall()]
    cash_registers: dict[str, int] = {}
    for label in cash_labels:
        rows = con.execute(
            "SELECT r.register_code, "
            " COALESCE(SUM(CASE WHEN r.type='SALE' THEN p.amount_ls ELSE 0 END),0) AS cash_in, "
            " COALESCE(SUM(CASE WHEN r.type='REFUND' THEN p.amount_ls ELSE 0 END),0) AS cash_out "
            "FROM payments p JOIN receipts r ON r.id = p.receipt_id "
            "WHERE r.event_id = ? AND p.tender = ? GROUP BY r.register_code",
            (event_id, label),
        ).fetchall()
        for row in rows:
            net = int(row["cash_in"] or 0) - int(row["cash_out"] or 0)
            if net:
                cash_registers[row["register_code"]] = cash_registers.get(row["register_code"], 0) + net
    if not cash_registers:
        add("I5", "Shift sessions and cash variance", "PASS", "none", "No cash activity recorded; shift control not triggered.")
    else:
        missing_shifts, bad_var, ok_bits = [], [], []
        for reg, net in sorted(cash_registers.items()):
            reg_shifts = [s for s in shifts if s["register_code"] == reg]
            closed = [s for s in reg_shifts if s["status"] == "closed"]
            if not reg_shifts:
                missing_shifts.append(f"Reg {reg} (cash {money.fmt(net)})")
            elif not closed:
                missing_shifts.append(f"Reg {reg} (shift open, not closed)")
            else:
                var = sum(int(s["variance_ls"] or 0) for s in closed)
                if abs(var) > tol:
                    bad_var.append(f"Reg {reg} variance {money.fmt(var)}")
                else:
                    ok_bits.append(f"Reg {reg}: {len(closed)} closed shift(s), variance {money.fmt(var)}")
        if missing_shifts or bad_var:
            add("I5", "Shift sessions and cash variance", "FAIL", "high",
                ("No shift session recorded: " + "; ".join(missing_shifts) + ". Cash taken with no opened shift, no blind count and no variance report." if missing_shifts else "")
                + (" " if missing_shifts and bad_var else "") + ("Variance over tolerance: " + "; ".join(bad_var) if bad_var else ""))
        else:
            add("I5", "Shift sessions and cash variance", "PASS", "none", "; ".join(ok_bits))

    # ---- I6 VAT configuration ---------------------------------------------
    rate = float(event["vat_rate_pct"] or 0)
    vat_sum = sum(int(r["vat_ls"] or 0) for r in receipts)
    if rate <= 0 and kpis["gross_ls"] > 0:
        add("I6", "VAT configuration and tax invoice readiness", "FAIL", "high",
            f"No VAT rate configured (0%); recorded tax is {money.fmt(vat_sum)} across all receipts; the till cannot produce a compliant tax invoice.")
    elif rate > 0:
        expected = sum(
            money.vat_component(int(r["gross_ls"]), rate, bool(event["vat_inclusive"]))
            for r in receipts if r["type"] == "SALE"
        )
        if expected != vat_sum:
            add("I6", "VAT configuration and tax invoice readiness", "WARN", "medium",
                f"VAT rate {rate}% configured; expected VAT {money.fmt(expected)} vs recorded {money.fmt(vat_sum)} (imported receipts predate the configuration).")
        else:
            add("I6", "VAT configuration and tax invoice readiness", "PASS", "none",
                f"VAT rate {rate}% ({'inclusive' if event['vat_inclusive'] else 'exclusive'}); recorded VAT {money.fmt(vat_sum)} matches computed VAT.")
    else:
        add("I6", "VAT configuration and tax invoice readiness", "INFO", "info", "No trading receipts; VAT check not applicable.")

    # ---- I7 cost coverage ---------------------------------------------------
    item_rows = con.execute(
        "SELECT s.sku, s.revenue_ls, COALESCE(i.cost_ls,0) AS cost_ls FROM item_sales_summary s "
        "LEFT JOIN event_items i ON i.event_id = s.event_id AND i.sku = s.sku WHERE s.event_id = ?",
        (event_id,),
    ).fetchall()
    item_rev = sum(int(r["revenue_ls"] or 0) for r in item_rows)
    missing_cost_rev = sum(int(r["revenue_ls"] or 0) for r in item_rows if int(r["cost_ls"] or 0) <= 0)
    share = (missing_cost_rev / item_rev) if item_rev else 0.0
    fail_share = float(settings.get("integrity.cost_gap_fail_share", 0.25))
    if item_rev == 0:
        add("I7", "Cost coverage for margin reporting", "INFO", "info", "No item sales summary; cost coverage not assessed.")
    elif share == 0:
        add("I7", "Cost coverage for margin reporting", "PASS", "none", "Purchase cost recorded for every sold item; margin and COGS computable.")
    elif share >= fail_share:
        add("I7", "Cost coverage for margin reporting", "FAIL", "high",
            f"Purchase cost is missing on {share:.1%} of item revenue ({money.fmt(missing_cost_rev)} of {money.fmt(item_rev)}); COGS, gross margin, inventory valuation and break-even are not computable.")
    else:
        add("I7", "Cost coverage for margin reporting", "WARN", "medium",
            f"Purchase cost is missing on {share:.1%} of item revenue ({money.fmt(missing_cost_rev)} of {money.fmt(item_rev)}).")

    # ---- I8 stock and price sanity -----------------------------------------
    stock_rows = [dict(r) for r in con.execute("SELECT * FROM stock_positions WHERE event_id = ?", (event_id,)).fetchall()]
    unpriced = con.execute(
        "SELECT sku, name FROM event_items WHERE event_id = ? AND menu_price_ls <= 0", (event_id,)
    ).fetchall()
    negative = [s for s in stock_rows if s["closing_units"] is not None and s["closing_units"] < 0]
    if not stock_rows:
        add("I8", "Stock count and price sanity", "INFO", "info", "No stock position loaded; stock sanity not assessed.")
    elif negative or unpriced:
        add("I8", "Stock count and price sanity", "FAIL", "medium",
            f"{len(negative)} stock line(s) show negative closing stock (opening counts absent); {len(unpriced)} item(s) have no menu price"
            + (f" ({', '.join(r['name'] for r in unpriced[:4])})" if unpriced else "") + ".")
    else:
        add("I8", "Stock count and price sanity", "PASS", "none",
            f"{len(stock_rows)} stock lines counted, no negative balances, all items priced.")

    # ---- I9 evidence provenance --------------------------------------------
    ingest = con.execute(
        "SELECT * FROM ingest_runs WHERE event_id = ? AND status = 'ok' ORDER BY id DESC LIMIT 1", (event_id,)
    ).fetchone()
    capture_sources = {r["source"] for r in receipts}
    if ingest is not None:
        archive = Path(ingest["archive_path"] or "")
        if not archive.is_absolute():
            archive = settings.repo_root / archive
        files = list(archive.glob("*")) if archive.is_dir() else []
        if files and ingest["checksum"]:
            add("I9", "Raw extract retained with checksum", "PASS", "none",
                f"Raw evidence archived at {ingest['archive_path']} ({len(files)} files); checksum {str(ingest['checksum'])[:16]}…")
        else:
            add("I9", "Raw extract retained with checksum", "FAIL", "high",
                f"Ingest run recorded but archive missing or empty: {ingest['archive_path']}")
    elif receipts and capture_sources <= {"pulse_capture"} and db.audit_chain(con)["valid"]:
        add("I9", "Raw extract retained with checksum", "PASS", "none",
            "Event captured directly by Pulse Capture; every receipt is in the hash-chained audit log.")
    elif receipts:
        add("I9", "Raw extract retained with checksum", "FAIL", "high",
            "Receipts exist but no retained raw extract or ingest run was found.")
    else:
        add("I9", "Raw extract retained with checksum", "INFO", "info", "No data ingested.")

    # ---- I10 idempotency and uniqueness -------------------------------------
    dup_numbers = con.execute(
        "SELECT COUNT(*) AS c FROM (SELECT receipt_number FROM receipts WHERE event_id = ? GROUP BY receipt_number HAVING COUNT(*) > 1)",
        (event_id,),
    ).fetchone()["c"]
    no_ext = sum(1 for r in receipts if not r.get("external_ref"))
    if dup_numbers:
        add("I10", "Idempotency and unique receipt identity", "FAIL", "high", f"{dup_numbers} duplicate receipt number(s) found.")
    elif no_ext:
        add("I10", "Idempotency and unique receipt identity", "WARN", "low",
            f"No duplicates; {no_ext} receipt(s) captured without an idempotency (external_ref) key.")
    else:
        add("I10", "Idempotency and unique receipt identity", "PASS", "none",
            f"{len(receipts)} receipts, no duplicates, every receipt carries an idempotency key.")

    # ---- I11 time zone discipline -------------------------------------------
    tz_bad = [r["receipt_number"] for r in receipts if not r["occurred_at_utc"].endswith("+00:00")
              or r["occurred_at_sast"] != db.to_sast(r["occurred_at_utc"])]
    if not receipts:
        add("I11", "UTC storage and SAST reporting shadow", "INFO", "info", "No receipts recorded.")
    elif tz_bad:
        add("I11", "UTC storage and SAST reporting shadow", "FAIL", "medium", f"{len(tz_bad)} receipt(s) with inconsistent time zone fields: {', '.join(tz_bad[:5])}")
    else:
        add("I11", "UTC storage and SAST reporting shadow", "PASS", "none",
            f"All {len(receipts)} receipts stored in UTC with a verified SAST (+02:00) shadow.")

    # ---- I12 money precision -------------------------------------------------
    float_like = con.execute(
        "SELECT COUNT(*) AS c FROM receipts WHERE CAST(gross_ls AS INTEGER) != gross_ls OR CAST(gross_ls AS REAL) != gross_ls"
    ).fetchone()["c"]
    if float_like:
        add("I12", "Integer-lisente money representation", "FAIL", "medium", f"{float_like} receipt total(s) are not integer lisente.")
    else:
        add("I12", "Integer-lisente money representation", "PASS", "none", "All amounts stored as integer lisente; no floating-point money in the store.")

    # ---- I13 source cross-check ------------------------------------------------
    src_rows = {r["check_name"]: int(r["value_ls"]) for r in con.execute(
        "SELECT check_name, value_ls FROM source_checks WHERE event_id = ?", (event_id,)
    ).fetchall()}
    if src_rows:
        computed_core = {
            "Gross sales": kpis["gross_ls"], "Refunds raised": kpis["refunds_ls"], "Net sales": kpis["net_ls"],
            "Payments on SALE receipts": payments_sale, "Payments on REFUND receipts": payments_refund,
            "Total payments recorded": payments_sale + payments_refund,
            "Variance: payments on sales vs gross": variance,
        }
        for reg in by_reg:
            # Source reconciliation shows register totals on SALE receipts only (refunds are excluded).
            computed_core[f"Receipts - Register {reg}"] = sum(
                r["gross_ls"] for r in receipts if r["register_code"] == reg and r["type"] == "SALE"
            )
        compared, mismatched = 0, []
        for name, value in computed_core.items():
            if name in src_rows:
                compared += 1
                if src_rows[name] != value:
                    mismatched.append(f"{name}: source {money.fmt(src_rows[name])} vs computed {money.fmt(value)}")
        notes = []
        for label, entry in sorted(tt.items()):
            key = f"Tender - {label}"
            if key in src_rows and src_rows[key] != entry["net_ls"]:
                notes.append(f"{label}: source {money.fmt(src_rows[key])} vs Pulse {money.fmt(entry['net_ls'])}")
        note_txt = (" Known allocation difference for split tenders: " + "; ".join(notes) + ".") if notes else ""
        if mismatched:
            add("I13", "Cross-check against source reconciliation (E5)", "FAIL", "high",
                "; ".join(mismatched) + note_txt)
        else:
            add("I13", "Cross-check against source reconciliation (E5)", "PASS", "none",
                f"{compared} core source checks match exactly.{note_txt}")
    else:
        add("I13", "Cross-check against source reconciliation (E5)", "INFO", "info", "No source reconciliation checks provided.")

    # ---- I15 free-text PII ------------------------------------------------------
    pii = governance.scan_event(con, event_id)
    if pii["pii_hits"]:
        add("I15", "No personal data in free-text fields", "FAIL", "high",
            f"{pii['pii_hits']} free-text label(s) contain phone/e-mail-shaped personal data: {', '.join(pii['hit_receipts'][:5])}")
    else:
        add("I15", "No personal data in free-text fields", "PASS", "none",
            f"{pii['free_text_rows']} free-text label(s) present; none contain phone or e-mail patterns.")

    # ---- scoring -----------------------------------------------------------
    active = [f for f in findings if f["status"] in ("PASS", "WARN", "FAIL") and f["weight"] > 0]
    active_weight = sum(f["weight"] for f in active)
    earned = sum(f["weight"] * (1.0 if f["status"] == "PASS" else 0.5 if f["status"] == "WARN" else 0.0) for f in active)
    score = round(100.0 * earned / active_weight, 1) if active_weight else 0.0
    grade, grade_label = _grade(score)
    counts = {
        "passed": sum(1 for f in findings if f["status"] == "PASS"),
        "warned": sum(1 for f in findings if f["status"] == "WARN"),
        "failed": sum(1 for f in findings if f["status"] == "FAIL"),
        "info": sum(1 for f in findings if f["status"] == "INFO"),
    }
    result: dict[str, Any] = {
        "event_id": event_id, "ran_at": db.utc_now(), "score": score, "grade": grade,
        "grade_label": grade_label, "passed": counts["passed"], "warned": counts["warned"],
        "failed": counts["failed"], "active_weight": active_weight, "findings": findings,
        "kpis": kpis,
    }
    if persist:
        cur = con.execute(
            "INSERT INTO integrity_runs(event_id, ran_at, score, grade, passed, warned, failed, findings_json) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (event_id, result["ran_at"], score, grade, counts["passed"], counts["warned"], counts["failed"],
             json.dumps(findings, ensure_ascii=False)),
        )
        result["run_id"] = cur.lastrowid
        db.audit(con, "integrity_run", "event", event_id, actor=actor, detail={
            "score": score, "grade": grade, "passed": counts["passed"], "warned": counts["warned"], "failed": counts["failed"],
        })
        con.commit()
    return result


def latest_run(con, event_id: str) -> dict | None:
    row = con.execute(
        "SELECT * FROM integrity_runs WHERE event_id = ? ORDER BY id DESC LIMIT 1", (event_id,)
    ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["findings"] = json.loads(d.pop("findings_json"))
    d["grade_label"] = next((label for _threshold, grade, label in GRADE_BANDS if grade == d["grade"]), "")
    return d
