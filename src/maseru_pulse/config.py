"""Configuration loading for Maseru Pulse."""
from __future__ import annotations

import copy
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "pulse.toml"

DEFAULTS: dict[str, Any] = {
    "paths": {"data_dir": "data", "limi_db": "", "evidence_dir": "", "market_seed": "seed/market-snapshot.json"},
    "gates": {"min_cell": 10, "min_confidence": 40, "k_anonymity": 10, "dedupe_tolerance": 0.05},
    "api": {"host": "127.0.0.1", "port": 8430},
    "vat": {"default_rate_pct": 0.0},
    "freshness": {"market_max_age_days": 14, "event_review_max_age_days": 7},
    "retention": {"raw_extract_days": 730, "report_days": 730},
    "integrity": {"cash_variance_tolerance_ls": 0, "cost_gap_fail_share": 0.25},
    "tenders": {
        "Cash": {"kind": "CASH", "collected_at_till": True, "requires_reconciliation": False},
        "Card": {"kind": "CARD", "collected_at_till": True, "requires_reconciliation": False},
        "Mpesa": {"kind": "MOBILE", "collected_at_till": True, "requires_reconciliation": False},
        "Packages": {"kind": "PREPAID", "collected_at_till": False, "requires_reconciliation": True},
    },
    "mwep": {"contract_version": "mwep-1.0", "value_bands": [0, 100, 250, 500, 1000, 2500]},
    "claims": {"forbidden_phrases": []},
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


@dataclass(frozen=True)
class Settings:
    repo_root: Path
    config_path: Path | None
    config: dict

    # ---- resolved paths -------------------------------------------------
    @property
    def data_dir(self) -> Path:
        env = os.environ.get("PULSE_DATA_DIR")
        if env:
            return Path(env)
        raw = Path(self.config["paths"]["data_dir"])
        return raw if raw.is_absolute() else self.repo_root / raw

    @property
    def db_path(self) -> Path:
        env = os.environ.get("PULSE_DB")
        if env:
            return Path(env)
        return self.data_dir / "pulse.db"

    @property
    def raw_dir(self) -> Path:
        return self.data_dir / "raw"

    @property
    def reports_dir(self) -> Path:
        return self.repo_root / "reports"

    @property
    def mwep_dir(self) -> Path:
        return self.repo_root / "reports" / "mwep"

    @property
    def seed_dir(self) -> Path:
        return self.repo_root / "seed"

    @property
    def limi_db(self) -> Path:
        env = os.environ.get("PULSE_LIMI_DB")
        raw = (env or self.config["paths"].get("limi_db", "") or "").strip()
        if not raw:
            # No LIMI database configured: return a path that does not exist so callers fall back to the seed.
            return self.repo_root / "data" / "limi-absent.db"
        p = Path(raw)
        return p if p.is_absolute() else self.repo_root / p

    @property
    def evidence_dir(self) -> Path:
        raw = self.config["paths"].get("evidence_dir", "")
        p = Path(raw)
        return p if p.is_absolute() else self.repo_root / p

    @property
    def assets_dir(self) -> Path:
        return self.repo_root / "assets"

    # ---- accessors ------------------------------------------------------
    def section(self, name: str) -> dict:
        return self.config.get(name, {})

    def get(self, dotted: str, default: Any = None) -> Any:
        node: Any = self.config
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node

    @property
    def min_cell(self) -> int:
        return int(self.get("gates.min_cell", 10))

    @property
    def min_confidence(self) -> float:
        return float(self.get("gates.min_confidence", 40))

    @property
    def k_anonymity(self) -> int:
        return int(self.get("gates.k_anonymity", 10))

    @property
    def dedupe_tolerance(self) -> float:
        return float(self.get("gates.dedupe_tolerance", 0.05))


def load_settings(
    db: str | os.PathLike | None = None,
    config_path: str | os.PathLike | None = None,
    data_dir: str | os.PathLike | None = None,
    limi_db: str | os.PathLike | None = None,
) -> Settings:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    raw: dict = {}
    if path and path.exists():
        with open(path, "rb") as fh:
            raw = tomllib.load(fh)
    cfg = _deep_merge(DEFAULTS, raw)
    settings = Settings(repo_root=REPO_ROOT, config_path=path if path.exists() else None, config=cfg)
    # Runtime overrides are applied through env vars so Settings stays hashable/frozen-friendly.
    if db is not None:
        os.environ["PULSE_DB"] = str(db)
    if data_dir is not None:
        os.environ["PULSE_DATA_DIR"] = str(data_dir)
    if limi_db is not None:
        os.environ["PULSE_LIMI_DB"] = str(limi_db)
    return settings
