"""Release approvals — explicit human gate before any external product leaves the platform.

Inspired by Palantir Foundry's marking/approval workflow: every externally visible artefact
(MWEP brief, market index release, client report, public claim) carries a classification and
must have an `approved` record before it is shared outside the operator organisation.
"""
from __future__ import annotations

from . import db

VALID_CLASSIFICATIONS = ("INTERNAL", "CLIENT", "PUBLIC")
VALID_STATUSES = ("requested", "approved", "rejected", "withdrawn")


def request(
    con, product_type: str, product_ref: str, classification: str,
    requested_by: str | None = None, note: str | None = None, actor: str = "cli",
) -> dict:
    if classification not in VALID_CLASSIFICATIONS:
        raise ValueError(f"classification must be one of {VALID_CLASSIFICATIONS}")
    cur = con.execute(
        "INSERT INTO approvals(product_type, product_ref, classification, status, requested_by, requested_at, note) "
        "VALUES (?,?,?,'requested',?,?,?)",
        (product_type, product_ref, classification, requested_by, db.utc_now(), note),
    )
    db.audit(con, "approval_request", "approval", str(cur.lastrowid), actor=actor, detail={
        "product_type": product_type, "product_ref": product_ref, "classification": classification,
    })
    con.commit()
    return dict(con.execute("SELECT * FROM approvals WHERE id = ?", (cur.lastrowid,)).fetchone())


def decide(
    con, approval_id: int, decision: str, decided_by: str | None = None,
    note: str | None = None, actor: str = "cli",
) -> dict:
    if decision not in ("approved", "rejected", "withdrawn"):
        raise ValueError("decision must be approved, rejected or withdrawn")
    row = con.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    if row is None:
        raise ValueError(f"unknown approval: {approval_id}")
    if row["status"] != "requested":
        raise ValueError(f"approval #{approval_id} is already {row['status']}")
    con.execute(
        "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ?, note = COALESCE(?, note) WHERE id = ?",
        (decision, decided_by, db.utc_now(), note, approval_id),
    )
    db.audit(con, f"approval_{decision}", "approval", str(approval_id), actor=actor, detail={
        "decided_by": decided_by, "note": note,
    })
    con.commit()
    return dict(con.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone())


def list_approvals(con) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT * FROM approvals ORDER BY id DESC").fetchall()]


def latest_for(con, product_type: str, product_ref: str) -> dict | None:
    row = con.execute(
        "SELECT * FROM approvals WHERE product_type = ? AND product_ref = ? ORDER BY id DESC LIMIT 1",
        (product_type, product_ref),
    ).fetchone()
    return dict(row) if row else None


def release_ready(con, product_type: str, product_ref: str) -> bool:
    row = latest_for(con, product_type, product_ref)
    return bool(row and row["status"] == "approved")


def pending_count(con) -> int:
    return int(con.execute("SELECT COUNT(*) AS n FROM approvals WHERE status = 'requested'").fetchone()["n"])
