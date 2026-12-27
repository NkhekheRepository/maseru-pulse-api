"""SQLite access layer, time helpers and the hash-chained audit log."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .config import REPO_ROOT

SCHEMA_PATH = REPO_ROOT / "schema" / "pulse.sql"
SCHEMA_VERSION = "1.0"
SAST = timezone(timedelta(hours=2))


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_dt(value: str) -> datetime:
    """Parse an ISO-8601 timestamp, tolerating a trailing Z."""
    text = value.strip().replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_sast(value: str | datetime) -> str:
    dt = parse_dt(value) if isinstance(value, str) else value
    return dt.astimezone(SAST).isoformat(timespec="seconds")


def sast_to_utc(value: str | datetime) -> str:
    dt = parse_dt(value) if isinstance(value, str) else value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SAST)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def sast_local(value: str) -> datetime:
    return parse_dt(value).astimezone(SAST)


def connect(path: str | os.PathLike) -> sqlite3.Connection:
    path = str(path)
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def init_db(target: str | os.PathLike | sqlite3.Connection) -> sqlite3.Connection:
    """Create the schema if needed and return an open connection."""
    con = target if isinstance(target, sqlite3.Connection) else connect(target)
    con.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    con.execute(
        "INSERT INTO meta(key, value) VALUES('schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    con.commit()
    return con


def ensure_db(settings) -> sqlite3.Connection:
    con = connect(settings.db_path)
    return init_db(con)


# ---------------------------------------------------------------------------
# Audit log (append-only, hash-chained)
# ---------------------------------------------------------------------------

def _canonical(detail: Any) -> str:
    return json.dumps(detail or {}, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def audit(
    con: sqlite3.Connection,
    action: str,
    entity: str | None = None,
    entity_id: str | None = None,
    actor: str = "system",
    detail: dict | None = None,
) -> dict:
    row = con.execute("SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
    prev = row["entry_hash"] if row else "genesis"
    at = utc_now()
    payload = "|".join([prev, at, actor, action, entity or "", entity_id or "", _canonical(detail)])
    entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    cur = con.execute(
        "INSERT INTO audit_log(at_utc, actor, action, entity, entity_id, detail_json, prev_hash, entry_hash) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (at, actor, action, entity, entity_id, _canonical(detail), prev, entry_hash),
    )
    return {"seq": cur.lastrowid, "entry_hash": entry_hash}


def audit_chain(con: sqlite3.Connection) -> dict:
    rows = con.execute("SELECT * FROM audit_log ORDER BY seq").fetchall()
    prev = "genesis"
    valid = True
    broken_at = None
    for r in rows:
        payload = "|".join([
            prev, r["at_utc"], r["actor"], r["action"], r["entity"] or "",
            r["entity_id"] or "", r["detail_json"] or "{}",
        ])
        h = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        if r["prev_hash"] != prev or h != r["entry_hash"]:
            valid = False
            broken_at = r["seq"]
            break
        prev = r["entry_hash"]
    return {
        "entries": len(rows),
        "valid": valid,
        "broken_at": broken_at,
        "head": rows[-1]["entry_hash"] if rows else None,
        "last_at": rows[-1]["at_utc"] if rows else None,
    }


def git_commit(settings=None) -> str | None:
    """Short HEAD commit of the repository, or None when git is unavailable."""
    import subprocess

    root = settings.repo_root if settings is not None else REPO_ROOT
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )
        return (out.stdout.strip() or None) if out.returncode == 0 else None
    except Exception:
        return None


def record_lineage(
    con: sqlite3.Connection, output_type: str, output_ref: str, pipeline: str,
    inputs: list[dict], output_sha256: str | None = None, settings=None,
) -> int:
    cur = con.execute(
        "INSERT INTO lineage(output_type, output_ref, generated_at, pipeline, inputs_json, output_sha256, git_commit, environment) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (output_type, output_ref, utc_now(), pipeline, json.dumps(inputs, sort_keys=True, default=str),
         output_sha256, git_commit(settings), "local"),
    )
    return cur.lastrowid


def meta_get(con: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = con.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(con: sqlite3.Connection, key: str, value: str) -> None:
    con.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
