from maseru_pulse import money


def test_to_ls_parses_strings_and_numbers():
    assert money.to_ls("46547") == 4654700
    assert money.to_ls("1,234.50") == 123450
    assert money.to_ls("M100") == 10000
    assert money.to_ls("LSL 12.34") == 1234
    assert money.to_ls(None) == 0
    assert money.to_ls(12) == 1200


def test_to_ls_rejects_garbage():
    for bad in ("abc", "", "  ", True):
        try:
            money.to_ls(bad)
            raise AssertionError(f"expected ValueError for {bad!r}")
        except ValueError:
            pass


def test_fmt_and_units():
    assert money.fmt(4654700) == "M46,547"
    assert money.fmt(123450) == "M1,234.50"
    assert money.fmt(-500) == "-M5"
    assert money.fmt(None) == "\u2014"
    assert money.units(4654700) == 46547.0
    assert money.pct(41.6, 100) == 41.6
    assert money.pct(1, 0) == 0.0


def test_vat_component_inclusive_and_exclusive():
    # VAT-inclusive at 15%: 115.00 gross contains 15.00 VAT.
    assert money.vat_component(11500, 15, True) == 1500
    # VAT-exclusive: 100.00 net carries 15.00 VAT.
    assert money.vat_component(10000, 15, False) == 1500
    # Zero rate and rounding.
    assert money.vat_component(11500, 0, True) == 0
    assert money.vat_component(1000, 15, True) == 130  # 130.43 lisente -> 130
