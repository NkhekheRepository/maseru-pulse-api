"""Market rail — read-only bridge to the LIMI prototype database.

LIMI (Lesotho Informal Market Index) is an adjacent pilot: public Facebook buy/sell group
posts, asking prices, deduplicated (v0.2 repost clustering) and release-gated by
k-anonymity (n>=10) and a confidence threshold. Maseru Pulse never writes to the LIMI
database. The dedupe and index algorithms below are re-implementations of the LIMI
dedupe (v0.2) and index (v0.1) rules so that parity can be verified.

If the LIMI database is not available (e.g. CI), a committed seed snapshot produced from
the LIMI DB is used instead (`seed/market-snapshot.json`).
"""
from __future__ import annotations

import collections
import hashlib
import json
import re
import sqlite3
import statistics
from pathlib import Path
from typing import Any

from . import bands, db
from .config import Settings

STOP = {"the", "a", "an", "for", "sale", "sell", "selling", "lem", "le", "ya", "e", "ke", "ho", "ma", "ho", "with", "and", "&"}


# ---------------------------------------------------------------------------
# LIMI v0.2 dedupe (port of limi/dedupe.py)
# ---------------------------------------------------------------------------

def sig(product: str | None) -> str:
    toks = re.findall(r"[a-z0-9]+", (product or "").lower())
    toks = [t for t in toks if t not in STOP and len(t) > 2]
    return " ".join(sorted(set(toks)))


def cluster_rows(items: list[dict], tol: float = 0.05) -> list[list[dict]]:
    priced = sorted([i for i in items if i.get("price_lsl") is not None], key=lambda d: d["price_lsl"])
    unpriced = [i for i in items if i.get("price_lsl") is None]
    clusters: list[list[dict]] = []
    anchors: list[float] = []
    for it in priced:
        joined = False
        p = it["price_lsl"]
        if clusters:
            anchor = anchors[-1]
            if anchor > 0 and abs(p - anchor) / anchor <= tol:
                clusters[-1].append(it)
                anchors[-1] = sum(x["price_lsl"] for x in clusters[-1]) / len(clusters[-1])
                joined = True
        if not joined:
            clusters.append([it])
            anchors.append(p)
    if unpriced:
        clusters.append(unpriced)
    return clusters


def dedupe_rows(records: list[dict], tol: float = 0.05) -> tuple[list[dict], dict]:
    buckets: dict[str, list[dict]] = collections.defaultdict(list)
    for d in records:
        buckets[sig(d.get("product"))].append(d)
    kept: list[dict] = []
    clusters = 0
    for _key, items in buckets.items():
        for group in cluster_rows(items, tol):
            group.sort(key=lambda d: d.get("captured_at") or "", reverse=True)
            kept.append(group[0])
            if len(group) > 1:
                clusters += 1
    stats = {
        "raw": len(records), "kept": len(kept), "clusters": clusters,
        "repost_rate": round(1 - len(kept) / max(len(records), 1), 4),
    }
    return kept, stats


# ---------------------------------------------------------------------------
# LIMI v0.1 index (port of limi/index.py)
# ---------------------------------------------------------------------------

def pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def confidence(n: int, corroborated_share: float) -> float:
    n_s = min(n / 30.0, 1.0)
    base = 40 * n_s + 40 * corroborated_share
    return round(min(base + 20, 100), 1)


def compute_index(rows: list[dict], min_cell: int = 10, min_conf: float = 40.0) -> list[dict]:
    # NOTE: this reproduces LIMI index v0.1 exactly, including its quirk that a non-vehicle
    # observation is appended both to its own cell and to the combined reference cell (the same
    # key), so non-vehicle n is double the distinct deduped observations. Parity with the pilot's
    # published cell counts requires keeping it; the quirk is recorded in docs/DATA_GOVERNANCE.md
    # and should be corrected in a future LIMI index version (with a published restatement).
    by_cell: dict[str, list[tuple]] = {}
    for price, cat, offer, ver in (
        (r.get("price_lsl"), r.get("category") or "uncategorised", r.get("offer_type"), r.get("verification"))
        for r in rows
    ):
        cell = f"{cat}::{offer}" if cat == "vehicles" else cat
        by_cell.setdefault(cell, []).append((price, ver))
        by_cell.setdefault(cat, []).append((price, ver))
    out: list[dict] = []
    for cat, items in sorted(by_cell.items()):
        prices = [p for p, _ in items if p is not None]
        n = len(prices)
        if n < min_cell:
            out.append({"category": cat, "n": n, "status": f"suppressed (n<{min_cell})"})
            continue
        corr = sum(1 for _, v in items if v in ("corroborated", "verified", "transaction_confirmed")) / n
        conf = confidence(n, corr)
        status = "publishable" if conf >= min_conf else f"hold (I<{int(min_conf)})"
        out.append({
            "category": cat, "n": n, "status": status,
            "median_lsl": round(statistics.median(prices), 2),
            "iqr_lsl": [round(pct(prices, 0.25), 2), round(pct(prices, 0.75), 2)],
            "p05_p95_lsl": [round(pct(prices, 0.05), 2), round(pct(prices, 0.95), 2)],
            "corroborated_share": round(corr, 3),
            "confidence": conf,
            "at_gate": abs(conf - min_conf) < 1e-9,
        })
    return out


# ---------------------------------------------------------------------------
# LIMI database read (read-only)
# ---------------------------------------------------------------------------

def read_limi(limi_db: Path) -> dict:
    if not limi_db.exists():
        raise FileNotFoundError(f"LIMI database not found: {limi_db}")
    uri = f"file:{limi_db.as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(observations)").fetchall()]
        rows = [dict(r) for r in con.execute("SELECT * FROM observations").fetchall()]
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        deduped_hashes: set[str] | None = None
        if "observations_deduped" in tables:
            deduped_hashes = {r[0] for r in con.execute("SELECT post_ref_hash FROM observations_deduped").fetchall()}
        captures = []
        if "captures" in tables:
            captures = [dict(r) for r in con.execute("SELECT * FROM captures").fetchall()]
    finally:
        con.close()
    checksum = hashlib.sha256(limi_db.read_bytes()).hexdigest()
    return {
        "rows": rows, "cols": cols, "deduped_hashes": deduped_hashes,
        "captures": captures, "checksum": checksum, "path": str(limi_db),
    }


def _age_days(iso_ts: str | None) -> float | None:
    if not iso_ts:
        return None
    from datetime import datetime, timezone

    try:
        dt = db.parse_dt(iso_ts)
    except ValueError:
        return None
    return round((datetime.now(timezone.utc) - dt).total_seconds() / 86400.0, 1)


def _latest_capture(rows: list[dict]) -> str | None:
    stamps = []
    for r in rows:
        stamp = r.get("captured_at")
        if not stamp:
            continue
        try:
            stamps.append((db.parse_dt(stamp), stamp))
        except ValueError:
            continue
    if not stamps:
        return None
    stamps.sort()
    return stamps[-1][1]


def build_live_snapshot(settings: Settings) -> dict:
    limi = read_limi(settings.limi_db)
    rows = limi["rows"]
    kept, stats = dedupe_rows(rows, settings.dedupe_tolerance)
    kept_hashes = {r.get("post_ref_hash") for r in kept}
    existing = limi["deduped_hashes"]
    parity_ok = None if existing is None else (existing == kept_hashes)
    cells = compute_index(kept, settings.min_cell, settings.min_confidence)
    latest = _latest_capture(rows)
    publishable = [c for c in cells if c.get("status") == "publishable"]
    return {
        "generated_at": db.utc_now(),
        "mode": "live",
        "source_db": str(settings.limi_db),
        "source_checksum": limi["checksum"],
        "raw_rows": len(rows),
        "deduped_rows": len(kept),
        "latest_capture_at": latest,
        "freshness_days": _age_days(latest),
        "parity_ok": parity_ok,
        "repost_rate": stats["repost_rate"],
        "clusters": stats["clusters"],
        "cells": cells,
        "publishable_cells": len(publishable),
        "at_gate_cells": [c["category"] for c in publishable if c.get("at_gate")],
        "existing_deduped_rows": len(existing) if existing is not None else None,
    }


def build_seed_snapshot(settings: Settings) -> dict:
    seed_path = settings.repo_root / settings.get("paths.market_seed", "seed/market-snapshot.json")
    if not seed_path.exists():
        raise FileNotFoundError(f"LIMI database not available and seed snapshot missing: {seed_path}")
    payload = json.loads(seed_path.read_text(encoding="utf-8"))
    payload = dict(payload)
    payload["mode"] = "seed"
    payload["generated_at"] = payload.get("generated_at") or db.utc_now()
    payload["freshness_days"] = _age_days(payload.get("latest_capture_at"))
    payload["source_db"] = f"seed snapshot ({payload.get('source_db', 'LIMI')})"
    publishable = [c for c in payload.get("cells", []) if c.get("status") == "publishable"]
    payload["publishable_cells"] = len(publishable)
    payload["at_gate_cells"] = [c["category"] for c in publishable if c.get("at_gate")]
    payload["parity_ok"] = None if payload.get("parity_ok") is None else bool(payload.get("parity_ok"))
    return payload


def sync_market(con, settings: Settings, actor: str = "cli") -> dict:
    """Create a new gated market snapshot (live LIMI DB if present, else the seed snapshot)."""
    if settings.limi_db.is_file():
        snap = build_live_snapshot(settings)
    else:
        snap = build_seed_snapshot(settings)
    cur = con.execute(
        "INSERT INTO market_snapshots(generated_at, source_db, source_checksum, raw_rows, deduped_rows, "
        "latest_capture_at, freshness_days, parity_ok, cells_json, summary_json) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            snap["generated_at"], snap["source_db"], snap.get("source_checksum"), snap["raw_rows"],
            snap["deduped_rows"], snap.get("latest_capture_at"), snap.get("freshness_days"),
            1 if snap.get("parity_ok") else (0 if snap.get("parity_ok") is False else None),
            json.dumps(snap["cells"], ensure_ascii=False), json.dumps({k: v for k, v in snap.items() if k != "cells"}),
        ),
    )
    snap_id = cur.lastrowid
    snap["id"] = snap_id
    db.record_lineage(
        con, "market_snapshot", str(snap_id), "maseru_pulse.market@1.0",
        [{"type": "limi_source", "ref": snap["source_db"], "rows": snap["raw_rows"],
          "checksum": snap.get("source_checksum"), "mode": snap["mode"]}],
        snap.get("source_checksum"), settings,
    )
    db.audit(con, "market_sync", "market_snapshot", str(snap_id), actor=actor, detail={
        "mode": snap["mode"], "raw": snap["raw_rows"], "deduped": snap["deduped_rows"],
        "publishable": snap["publishable_cells"], "freshness_days": snap.get("freshness_days"),
    })
    con.commit()
    return snap


def latest_snapshot(con) -> dict | None:
    row = con.execute("SELECT * FROM market_snapshots ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    d = dict(row)
    d["cells"] = json.loads(d.pop("cells_json"))
    try:
        d["summary"] = json.loads(d.pop("summary_json") or "{}")
    except ValueError:
        d["summary"] = {}
    return d


def export_seed_snapshot(con, settings: Settings) -> Path:
    snap = latest_snapshot(con)
    if not snap:
        raise ValueError("no market snapshot available to export")
    target = settings.repo_root / settings.get("paths.market_seed", "seed/market-snapshot.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": snap["generated_at"],
        "source_db": "LIMI (read-only extract)",
        "source_checksum": snap.get("source_checksum"),
        "raw_rows": snap["raw_rows"], "deduped_rows": snap["deduped_rows"],
        "latest_capture_at": snap.get("latest_capture_at"), "parity_ok": snap.get("parity_ok"),
        "repost_rate": snap.get("summary", {}).get("repost_rate"),
        "cells": snap["cells"],
    }
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return target
