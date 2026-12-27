"""Pulse Capture — owned transaction capture contract (sales, refunds, shifts, tender reconciliation).

This module is the owned transaction layer. It records events at line level with
integer-lisente money, gapless per-register numbering, idempotency keys, an open-shift
requirement, a defined tender policy and a hash-chained audit log.

Loyverse remains the event POS system of record for events operated on that platform;
Pulse Capture is the path for events captured directly by Maseru Pulse (register codes
should then be distinct from Loyverse register codes, e.g. "P1").
"""
from __future__ import annotations

import re
from typing import Any

from . import db, governance, money
from .config import Settings
from .importer import ensure_tender


class CaptureError(ValueError):
    """Raised when a capture request violates a control rule."""


def _event(con, event_id: str) -> dict:
    row = con.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
    if row is None:
        raise CaptureError(f"unknown event: {event_id}")
    return dict(row)


def _tender_row(con, event_id: str, tender: str) -> dict:
    row = con.execute(
        "SELECT * FROM tenders WHERE event_id = ? AND tender = ?", (event_id, tender)
    ).fetchone()
    if row is None:
        raise CaptureError(f"tender '{tender}' is not configured for event {event_id}")
    return dict(row)


def _open_shift(con, event_id: str, register_code: str) -> dict:
    row = con.execute(
        "SELECT * FROM shifts WHERE event_id = ? AND register_code = ? AND status = 'open' "
        "ORDER BY id DESC LIMIT 1",
        (event_id, register_code),
    ).fetchone()
    if row is None:
        raise CaptureError(f"no open shift on register {register_code} for event {event_id}")
    return dict(row)


def _next_number(con, event_id: str, register_code: str) -> tuple[int, str]:
    row = con.execute(
        "SELECT COALESCE(MAX(seq), 0) AS m FROM receipts WHERE event_id = ? AND register_code = ?",
        (event_id, register_code),
    ).fetchone()
    seq = int(row["m"] or 0) + 1
    return seq, f"{register_code}-{seq:04d}"


def _idempotent(con, event_id: str, external_ref: str | None) -> dict | None:
    if not external_ref:
        return None
    row = con.execute(
        "SELECT * FROM receipts WHERE event_id = ? AND external_ref = ?", (event_id, external_ref)
    ).fetchone()
    return dict(row) if row else None


# ---------------------------------------------------------------------------
# Shifts
# ---------------------------------------------------------------------------

def open_shift(
    con, event_id: str, register_code: str, opened_by: str | None = None,
    opening_float_ls: int = 0, actor: str = "capture",
) -> dict:
    _event(con, event_id)
    if opening_float_ls < 0:
        raise CaptureError("opening float cannot be negative")
    con.execute(
        "INSERT OR IGNORE INTO registers(event_id, register_code, name) VALUES (?,?,?)",
        (event_id, register_code, f"Register {register_code}"),
    )
    existing = con.execute(
        "SELECT id FROM shifts WHERE event_id = ? AND register_code = ? AND status = 'open'",
        (event_id, register_code),
    ).fetchone()
    if existing:
        raise CaptureError(f"register {register_code} already has an open shift (#{existing['id']})")
    cur = con.execute(
        "INSERT INTO shifts(event_id, register_code, opened_at_utc, opened_by, opening_float_ls, status) "
        "VALUES (?,?,?,?,?,'open')",
        (event_id, register_code, db.utc_now(), opened_by, int(opening_float_ls)),
    )
    shift_id = cur.lastrowid
    db.audit(con, "shift_open", "shift", str(shift_id), actor=actor, detail={
        "event_id": event_id, "register": register_code, "opening_float_ls": int(opening_float_ls),
    })
    con.commit()
    return dict(con.execute("SELECT * FROM shifts WHERE id = ?", (shift_id,)).fetchone())


def close_shift(
    con, event_id: str, register_code: str, counted_cash_ls: int,
    closed_by: str | None = None, actor: str = "capture",
) -> dict:
    shift = _open_shift(con, event_id, register_code)
    if counted_cash_ls < 0:
        raise CaptureError("counted cash cannot be negative")
    cash_labels = [
        r["tender"] for r in con.execute(
            "SELECT tender FROM tenders WHERE event_id = ? AND kind = 'CASH'", (event_id,)
        ).fetchall()
    ]
    expected = int(shift["opening_float_ls"])
    if cash_labels:
        marks = ",".join("?" for _ in cash_labels)
        row = con.execute(
            f"SELECT "
            f" COALESCE(SUM(CASE WHEN r.type='SALE' THEN p.amount_ls ELSE 0 END),0) AS cash_in, "
            f" COALESCE(SUM(CASE WHEN r.type='REFUND' THEN p.amount_ls ELSE 0 END),0) AS cash_out "
            f"FROM payments p JOIN receipts r ON r.id = p.receipt_id "
            f"WHERE r.event_id = ? AND r.register_code = ? AND r.occurred_at_utc >= ? "
            f"AND p.tender IN ({marks})",
            (event_id, register_code, shift["opened_at_utc"], *cash_labels),
        ).fetchone()
        expected += int(row["cash_in"] or 0) - int(row["cash_out"] or 0)
    variance = int(counted_cash_ls) - expected
    now = db.utc_now()
    con.execute(
        "UPDATE shifts SET closed_at_utc = ?, closed_by = ?, counted_cash_ls = ?, expected_cash_ls = ?, "
        "variance_ls = ?, status = 'closed' WHERE id = ?",
        (now, closed_by, int(counted_cash_ls), expected, variance, shift["id"]),
    )
    db.audit(con, "shift_close", "shift", str(shift["id"]), actor=actor, detail={
        "event_id": event_id, "register": register_code, "expected_cash_ls": expected,
        "counted_cash_ls": int(counted_cash_ls), "variance_ls": variance,
    })
    con.commit()
    result = dict(con.execute("SELECT * FROM shifts WHERE id = ?", (shift["id"],)).fetchone())
    result["event_id"] = event_id
    return result


# ---------------------------------------------------------------------------
# Sales and refunds
# ---------------------------------------------------------------------------

def create_sale(
    con, settings: Settings, event_id: str, register_code: str,
    tender: str | None = None,
    amount_ls: int | None = None,
    lines: list[dict] | None = None,
    tender_amounts: dict[str, int] | None = None,
    staff_ref: str | None = None,
    external_ref: str | None = None,
    order_ref: str | None = None,
    customer_id: str | None = None,
    occurred_at_utc: str | None = None,
    actor: str = "capture",
) -> dict:
    event = _event(con, event_id)
    if event["status"] == "archived":
        raise CaptureError("event is archived")
    _open_shift(con, event_id, register_code)

    prior = _idempotent(con, event_id, external_ref)
    if prior is not None:
        return {"idempotent_replay": True, "receipt": prior}

    prepared_lines: list[dict] = []
    if lines:
        for line in lines:
            sku = str(line.get("sku") or "").strip()
            if not sku:
                raise CaptureError("each line requires a sku")
            item = con.execute(
                "SELECT * FROM event_items WHERE event_id = ? AND sku = ?", (event_id, sku)
            ).fetchone()
            if item is None:
                raise CaptureError(f"sku '{sku}' is not in the event catalogue")
            qty = int(line.get("qty") or 0)
            if qty <= 0:
                raise CaptureError("line qty must be positive")
            unit_price = line.get("unit_price_ls")
            if unit_price is None:
                unit_price = int(item["menu_price_ls"])
            unit_price = int(unit_price)
            if unit_price < 0:
                raise CaptureError("unit price cannot be negative")
            prepared_lines.append({
                "sku": sku, "qty": qty, "unit_price_ls": unit_price,
                "line_total_ls": qty * unit_price, "cost_ls": int(item["cost_ls"] or 0),
            })
        computed = sum(l["line_total_ls"] for l in prepared_lines)
        if amount_ls is not None and int(amount_ls) != computed:
            raise CaptureError("amount_ls does not equal the sum of the lines")
        amount_ls = computed
    if amount_ls is None or int(amount_ls) <= 0:
        raise CaptureError("a positive sale amount or at least one line is required")
    amount_ls = int(amount_ls)

    payments: list[tuple[str, int]] = []
    if tender_amounts:
        for label, amt in tender_amounts.items():
            _tender_row(con, event_id, label)
            if int(amt) <= 0:
                raise CaptureError("payment amounts must be positive")
            payments.append((label, int(amt)))
        if sum(a for _, a in payments) != amount_ls:
            raise CaptureError("tender amounts do not sum to the sale amount")
    else:
        if not tender:
            raise CaptureError("a tender is required")
        _tender_row(con, event_id, tender)
        payments.append((tender, amount_ls))

    seq, number = _next_number(con, event_id, register_code)
    utc = occurred_at_utc or db.utc_now()
    sast = db.to_sast(utc)
    vat = money.vat_component(amount_ls, float(event["vat_rate_pct"] or 0), bool(event["vat_inclusive"]))
    clean_order = governance.redact_text(order_ref)
    units = sum(l["qty"] for l in prepared_lines) if prepared_lines else None
    cur = con.execute(
        "INSERT INTO receipts(event_id, register_code, receipt_number, seq, type, occurred_at_utc, "
        "occurred_at_sast, gross_ls, vat_ls, lines_count, units, staff_ref, order_ref, customer_id, "
        "refund_of, source, external_ref, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id, register_code, number, seq, "SALE", utc, sast, amount_ls, vat,
            len(prepared_lines) if prepared_lines else None, units, staff_ref, clean_order or None,
            customer_id, None, "pulse_capture", external_ref, db.utc_now(),
        ),
    )
    receipt_id = cur.lastrowid
    for line in prepared_lines:
        con.execute(
            "INSERT INTO receipt_lines(receipt_id, sku, qty, unit_price_ls, line_total_ls, cost_ls) VALUES (?,?,?,?,?,?)",
            (receipt_id, line["sku"], line["qty"], line["unit_price_ls"], line["line_total_ls"], line["cost_ls"]),
        )
    for label, amt in payments:
        con.execute("INSERT INTO payments(receipt_id, tender, amount_ls) VALUES (?,?,?)", (receipt_id, label, amt))
    db.audit(con, "sale_capture", "receipt", number, actor=actor, detail={
        "event_id": event_id, "register": register_code, "amount_ls": amount_ls,
        "tender": [t for t, _ in payments],
    })
    con.commit()
    return {
        "idempotent_replay": False,
        "receipt": dict(con.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()),
        "payments": [{"tender": t, "amount_ls": a} for t, a in payments],
        "lines": prepared_lines,
    }


def create_refund(
    con, settings: Settings, event_id: str, register_code: str,
    original_receipt_number: str,
    amount_ls: int | None = None,
    tender: str | None = None,
    reason: str | None = None,
    external_ref: str | None = None,
    staff_ref: str | None = None,
    occurred_at_utc: str | None = None,
    actor: str = "capture",
) -> dict:
    _event(con, event_id)
    _open_shift(con, event_id, register_code)

    prior = _idempotent(con, event_id, external_ref)
    if prior is not None:
        return {"idempotent_replay": True, "receipt": prior}

    original = con.execute(
        "SELECT * FROM receipts WHERE event_id = ? AND receipt_number = ? AND type = 'SALE'",
        (event_id, original_receipt_number),
    ).fetchone()
    if original is None:
        raise CaptureError(f"original sale not found: {original_receipt_number}")
    already = con.execute(
        "SELECT COALESCE(SUM(gross_ls),0) AS s FROM receipts WHERE event_id = ? AND type='REFUND' AND refund_of = ?",
        (event_id, original_receipt_number),
    ).fetchone()["s"]
    remaining = int(original["gross_ls"]) - int(already or 0)
    if remaining <= 0:
        raise CaptureError("original sale is already fully refunded")
    amount_ls = int(amount_ls) if amount_ls is not None else remaining
    if amount_ls <= 0 or amount_ls > remaining:
        raise CaptureError(f"refund must be between 1 and {remaining} lisente (remaining refundable)")

    if not tender:
        rows = con.execute("SELECT tender FROM payments WHERE receipt_id = ?", (original["id"],)).fetchall()
        if len(rows) != 1:
            raise CaptureError("original sale has multiple tenders; specify the refund tender")
        tender = rows[0]["tender"]
    _tender_row(con, event_id, tender)

    seq, number = _next_number(con, event_id, register_code)
    utc = occurred_at_utc or db.utc_now()
    sast = db.to_sast(utc)
    cur = con.execute(
        "INSERT INTO receipts(event_id, register_code, receipt_number, seq, type, occurred_at_utc, "
        "occurred_at_sast, gross_ls, vat_ls, lines_count, units, staff_ref, order_ref, customer_id, "
        "refund_of, source, external_ref, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id, register_code, number, seq, "REFUND", utc, sast, amount_ls, 0, None, None,
            staff_ref, None, None, original_receipt_number, "pulse_capture", external_ref, db.utc_now(),
        ),
    )
    receipt_id = cur.lastrowid
    con.execute(
        "INSERT INTO payments(receipt_id, tender, amount_ls, note) VALUES (?,?,?,?)",
        (receipt_id, tender, amount_ls, reason),
    )
    db.audit(con, "refund_capture", "receipt", number, actor=actor, detail={
        "event_id": event_id, "register": register_code, "amount_ls": amount_ls,
        "original": original_receipt_number, "tender": tender, "reason": reason,
    })
    con.commit()
    return {
        "idempotent_replay": False,
        "receipt": dict(con.execute("SELECT * FROM receipts WHERE id = ?", (receipt_id,)).fetchone()),
        "payments": [{"tender": tender, "amount_ls": amount_ls}],
    }


def reconcile_tender(
    con, event_id: str, tender: str, collected_ls: int, reconciled_by: str | None = None,
    note: str | None = None, actor: str = "capture",
) -> dict:
    _event(con, event_id)
    _tender_row(con, event_id, tender)
    if int(collected_ls) < 0:
        raise CaptureError("collected amount cannot be negative")
    cur = con.execute(
        "INSERT INTO tender_reconciliations(event_id, tender, collected_ls, reconciled_by, reconciled_at, note) "
        "VALUES (?,?,?,?,?,?)",
        (event_id, tender, int(collected_ls), reconciled_by, db.utc_now(), note),
    )
    db.audit(con, "tender_reconcile", "tender", f"{event_id}:{tender}", actor=actor, detail={
        "collected_ls": int(collected_ls), "reconciled_by": reconciled_by,
    })
    con.commit()
    return dict(con.execute("SELECT * FROM tender_reconciliations WHERE id = ?", (cur.lastrowid,)).fetchone())
