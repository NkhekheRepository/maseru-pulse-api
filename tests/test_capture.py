import pytest

from maseru_pulse import capture, db, importer, integrity, money

EID = "pulse-capture-test"


def _setup(con, settings):
    importer.ensure_event(con, EID, name="Capture Test Event", client="Test Client", region="Maseru",
                          vat_rate_pct=15.0, vat_inclusive=True, status="open")
    for label in ("Cash", "Card", "Packages"):
        importer.ensure_tender(con, settings, EID, label)
    con.execute(
        "INSERT INTO event_items(event_id, sku, name, category, menu_price_ls, cost_ls, active) VALUES (?,?,?,?,?,?,1)",
        (EID, "A", "Item A", "Test", 10000, 4000),
    )
    con.execute(
        "INSERT INTO event_items(event_id, sku, name, category, menu_price_ls, cost_ls, active) VALUES (?,?,?,?,?,?,1)",
        (EID, "B", "Item B", "Test", 2500, 1000),
    )
    con.commit()


def test_full_capture_lifecycle_scores_grade_a(settings, con):
    _setup(con, settings)
    shift = capture.open_shift(con, EID, "P1", opened_by="tester", opening_float_ls=50000)
    assert shift["status"] == "open"
    with pytest.raises(capture.CaptureError):
        capture.open_shift(con, EID, "P1")

    sale = capture.create_sale(
        con, settings, EID, "P1", tender="Cash",
        lines=[{"sku": "A", "qty": 2}], staff_ref="s1", external_ref="ext-1",
        order_ref="Table 5 — call 5812 3456 or guest@example.com",
    )
    assert sale["idempotent_replay"] is False
    r1 = sale["receipt"]
    assert r1["receipt_number"] == "P1-0001"
    assert r1["gross_ls"] == 20000
    assert r1["vat_ls"] == money.vat_component(20000, 15.0, True) == 2609
    # Free-text personal data is redacted at capture.
    assert "5812 3456" not in r1["order_ref"] and "[redacted]" in r1["order_ref"]
    assert "guest@example.com" not in r1["order_ref"]

    # Idempotent replay: same key returns the original receipt without a new row.
    replay = capture.create_sale(con, settings, EID, "P1", tender="Cash",
                                 lines=[{"sku": "A", "qty": 2}], external_ref="ext-1")
    assert replay["idempotent_replay"] is True
    assert replay["receipt"]["id"] == r1["id"]
    assert con.execute("SELECT COUNT(*) AS n FROM receipts").fetchone()["n"] == 1

    sale2 = capture.create_sale(con, settings, EID, "P1", tender="Card",
                                lines=[{"sku": "A", "qty": 1}, {"sku": "B", "qty": 2}], external_ref="ext-2")
    assert sale2["receipt"]["receipt_number"] == "P1-0002"
    assert sale2["receipt"]["gross_ls"] == 15000
    assert sale2["receipt"]["units"] == 3

    # Partial refund, then over-refund rejected, then the remainder refunded.
    ref1 = capture.create_refund(con, settings, EID, "P1", "P1-0001", amount_ls=5000, tender="Cash",
                                 reason="tester", external_ref="ext-r1")
    assert ref1["receipt"]["receipt_number"] == "P1-0003"
    assert ref1["receipt"]["refund_of"] == "P1-0001"
    with pytest.raises(capture.CaptureError):
        capture.create_refund(con, settings, EID, "P1", "P1-0001", amount_ls=15001, tender="Cash")
    ref2 = capture.create_refund(con, settings, EID, "P1", "P1-0001", tender="Cash", external_ref="ext-r2")
    assert ref2["receipt"]["gross_ls"] == 15000
    with pytest.raises(capture.CaptureError):
        capture.create_refund(con, settings, EID, "P1", "P1-0001", amount_ls=100, tender="Cash")

    closed = capture.close_shift(con, EID, "P1", counted_cash_ls=50000, closed_by="tester")
    assert closed["expected_cash_ls"] == 50000  # 500 float + 200 sale - 200 refunds
    assert closed["variance_ls"] == 0
    with pytest.raises(capture.CaptureError):
        capture.close_shift(con, EID, "P1", counted_cash_ls=1)
    # Capturing with no open shift is refused.
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="Cash", amount_ls=1000)

    assert importer.derive_item_sales(con, EID) == 2
    k = importer.event_kpis(con, EID)
    assert (k["gross_ls"], k["refunds_ls"], k["net_ls"]) == (35000, 20000, 15000)

    res = integrity.run_integrity(con, settings, EID, actor="pytest")
    by_id = {f["id"]: f["status"] for f in res["findings"]}
    assert by_id["I1"] == "PASS"
    assert by_id["I2"] == "PASS"
    assert by_id["I3"] == "PASS"
    assert by_id["I5"] == "PASS"
    assert by_id["I6"] == "PASS"
    assert by_id["I7"] == "PASS"
    assert by_id["I10"] == "PASS"
    assert by_id["I9"] == "PASS"
    assert res["score"] == 100.0 and res["grade"] == "A"
    assert db.audit_chain(con)["valid"]


def test_capture_validation_rules(settings, con):
    _setup(con, settings)
    capture.open_shift(con, EID, "P1")
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="Cash", amount_ls=0)
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="Cash", lines=[{"sku": "NOPE", "qty": 1}])
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="Cash", lines=[{"sku": "A", "qty": 1}], amount_ls=1)
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="TenderX", amount_ls=1000)
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", tender="Cash", lines=[{"sku": "A", "qty": 0}])
    # Tender amounts must sum to the sale total.
    with pytest.raises(capture.CaptureError):
        capture.create_sale(con, settings, EID, "P1", amount_ls=10000, tender_amounts={"Cash": 6000, "Card": 3000})
    sale = capture.create_sale(con, settings, EID, "P1", lines=[{"sku": "B", "qty": 2}],
                               tender_amounts={"Cash": 2500, "Card": 2500})
    assert sale["receipt"]["gross_ls"] == 5000
    assert [p["tender"] for p in sale["payments"]] == ["Cash", "Card"]
    shift = capture.close_shift(con, EID, "P1", counted_cash_ls=2600)
    assert shift["variance_ls"] == 100  # over by M1.00
    # Packages reconciliation is recorded separately (prepaid, outside the till).
    rec = capture.reconcile_tender(con, EID, "Packages", 10760000, reconciled_by="tester", note="prepaid batch")
    assert rec["collected_ls"] == 10760000


def test_shifts_and_refund_errors(settings, con):
    _setup(con, settings)
    with pytest.raises(capture.CaptureError):
        capture.open_shift(con, EID, "P1", opening_float_ls=-1)
    with pytest.raises(capture.CaptureError):
        capture.open_shift(con, "unknown-event", "P1")
    capture.open_shift(con, EID, "P1")
    with pytest.raises(capture.CaptureError):
        capture.create_refund(con, settings, EID, "P1", "P1-9999", amount_ls=100)
    # Split-tender original requires an explicit refund tender.
    sale = capture.create_sale(con, settings, EID, "P1", lines=[{"sku": "B", "qty": 2}],
                               tender_amounts={"Cash": 2500, "Card": 2500})
    with pytest.raises(capture.CaptureError):
        capture.create_refund(con, settings, EID, "P1", sale["receipt"]["receipt_number"], amount_ls=1000)
    ref = capture.create_refund(con, settings, EID, "P1", sale["receipt"]["receipt_number"], amount_ls=1000, tender="Card")
    assert ref["receipt"]["gross_ls"] == 1000
