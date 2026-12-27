"""Value-band construction and k-anonymity suppression shared by intelligence and MWEP."""
from __future__ import annotations

from . import money


def make_bands(thresholds_lsl: list[float]) -> list[dict]:
    """Build [low_ls, high_ls, label] bands from LSL thresholds, e.g. [0,100,250,500,1000,2500]."""
    edges = sorted({int(round(float(t) * 100)) for t in thresholds_lsl})
    if not edges or edges[0] != 0:
        edges.insert(0, 0)
    bands: list[dict] = []
    for i, low in enumerate(edges):
        if i + 1 < len(edges):
            high = edges[i + 1]
            label = f"{money.fmt(low)}–{money.fmt(high - 100)}"
        else:
            high = None
            label = f"{money.fmt(low)}+"
        bands.append({"low_ls": low, "high_ls": high, "label": label})
    return bands


def band_for(amount_ls: int, bands: list[dict]) -> dict:
    for b in bands:
        low, high = b["low_ls"], b["high_ls"]
        if amount_ls >= low and (high is None or amount_ls < high):
            return b
    return bands[-1]


def apply_suppression(rows: list[dict], k: int, count_key: str = "count") -> list[dict]:
    """Mark cells with count < k as suppressed.

    Complementary suppression: if exactly one cell is suppressed and there are
    published cells, the smallest published cell is suppressed as well so that the
    single suppressed value cannot be recovered by differencing against a total.
    Mutates and returns the list of dicts (each gets 'suppressed' and 'reason').
    """
    for r in rows:
        r["suppressed"] = int(r.get(count_key, 0)) < k
        r["reason"] = "small cell (n<k)" if r["suppressed"] else ""
    suppressed_idx = [i for i, r in enumerate(rows) if r["suppressed"]]
    published_idx = [i for i, r in enumerate(rows) if not r["suppressed"]]
    if len(suppressed_idx) == 1 and published_idx:
        victim = min(published_idx, key=lambda i: int(rows[i].get(count_key, 0)))
        rows[victim]["suppressed"] = True
        rows[victim]["reason"] = "complementary suppression"
    return rows
