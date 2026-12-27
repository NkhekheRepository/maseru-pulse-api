"""Money helpers. All amounts in the Maseru Pulse store are integer lisente (1 LSL = 100)."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any


def to_ls(value: Any) -> int:
    """Convert a decimal LSL amount (number, string, Decimal) to integer lisente."""
    if value is None:
        return 0
    if isinstance(value, bool):
        raise ValueError("boolean is not a money value")
    if isinstance(value, int):
        return value * 100
    s = str(value).strip().replace(" ", "").replace(",", "")
    for prefix in ("M", "LSL", "LSL"):
        if s.upper().startswith(prefix):
            s = s[len(prefix):]
            break
    if s in ("", "-", "+"):
        raise ValueError(f"invalid money value: {value!r}")
    try:
        dec = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"invalid money value: {value!r}") from exc
    if dec != dec:  # NaN
        raise ValueError(f"invalid money value: {value!r}")
    return int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def from_units(units: Any) -> int:
    """Convert a number already expressed in whole LSL units to lisente."""
    if units is None:
        return 0
    return int((Decimal(str(units)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def fmt(value_ls: int | None, prefix: str = "M") -> str:
    """Format integer lisente as 'M1,234' or 'M1,234.50'."""
    if value_ls is None:
        return "—"
    value_ls = int(value_ls)
    sign = "-" if value_ls < 0 else ""
    whole, frac = divmod(abs(value_ls), 100)
    body = f"{whole:,}"
    if frac:
        body += f".{frac:02d}"
    return f"{sign}{prefix}{body}"


def units(value_ls: int | None) -> float:
    """Return lisente as LSL float rounded to 2 dp (for charts / CSV compatibility)."""
    if value_ls is None:
        return 0.0
    return round(int(value_ls) / 100.0, 2)


def pct(part: int | float, whole: int | float, digits: int = 1) -> float:
    if not whole:
        return 0.0
    return round(100.0 * part / whole, digits)


def vat_component(gross_ls: int, rate_pct: float, inclusive: bool = True) -> int:
    """VAT portion of a gross amount, in lisente.

    If prices are VAT-inclusive: vat = gross * r / (1 + r).
    If VAT is added on top: vat = gross * r (the gross already includes it at till).
    """
    if not rate_pct:
        return 0
    r = Decimal(str(rate_pct)) / Decimal(100)
    gross = Decimal(int(gross_ls))
    if inclusive:
        vat = gross * r / (Decimal(1) + r)
    else:
        vat = gross * r
    return int(vat.quantize(Decimal("1"), rounding=ROUND_HALF_UP))
