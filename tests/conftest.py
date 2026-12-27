"""Shared test fixtures.

Each test gets an isolated temporary repository root and database so that tests
never touch your store or the demo evidence pack.
"""
from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest

from maseru_pulse import db, importer
from maseru_pulse.config import DEFAULTS, Settings

REPO = Path(__file__).resolve().parents[1]
EVENT_ID = "demo-weekend-2026-12"
SEED_EVIDENCE = REPO / "demo" / "evidence" / EVENT_ID

FORBIDDEN = [
    "predicts the economy", "measures inflation", "official statistic", "authoritative measurement",
    "guaranteed", "causal", "transaction prices",
]


def make_settings(tmp_path: Path, limi_db: Path | None = None) -> Settings:
    cfg = copy.deepcopy(DEFAULTS)
    cfg["paths"]["limi_db"] = str(limi_db or (tmp_path / "limi-absent.db"))
    cfg["paths"]["evidence_dir"] = str(SEED_EVIDENCE)
    cfg["paths"]["market_seed"] = "seed/market-snapshot.json"
    cfg["claims"]["forbidden_phrases"] = list(FORBIDDEN)
    return Settings(repo_root=tmp_path, config_path=None, config=cfg)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Copy the demo evidence and the synthetic market seed into the temporary repo root.
    shutil.copytree(REPO / "demo", tmp_path / "demo")
    shutil.copytree(REPO / "seed", tmp_path / "seed")
    monkeypatch.setenv("PULSE_DB", str(tmp_path / "data" / "pulse.db"))
    monkeypatch.setenv("PULSE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("PULSE_LIMI_DB", raising=False)
    return make_settings(tmp_path)


@pytest.fixture
def con(settings):
    connection = db.ensure_db(settings)
    yield connection
    connection.close()


def import_demo(con, settings) -> dict:
    return importer.import_evidence(
        con, settings, EVENT_ID, SEED_EVIDENCE,
        meta={
            "name": "Demo Weekend Showcase", "client": "Demo Client",
            "venue": "Demo Venue, Maseru", "region": "Maseru", "status": "closed",
        },
    )


@pytest.fixture
def demo(settings, con):
    result = import_demo(con, settings)
    return {"con": con, "settings": settings, "import": result}
