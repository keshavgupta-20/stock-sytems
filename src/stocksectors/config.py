"""Load config.yaml into an attribute-style object.

All modules call :func:`get_config` at call time. Tests (and the demo UI) can
replace the active config with :func:`set_config`. The environment variable
``STOCKSECTORS_DB`` overrides ``paths.db`` (used for the demo database).
"""
from __future__ import annotations

import copy
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "businesses.schema.json"

DEFAULTS: dict[str, Any] = {
    "paths": {
        "db": "db/sectors.db",
        "data": "data",
        "equity_list": "EQUITY_L.csv",
        "taxonomy_export": "taxonomy.json",
        "queue": "queue.txt",
        "holds_report": "holds_report.md",
    },
    "years": ["FY26", "FY25"],
    "exclude_symbols": [],   # never loaded, fetched or shown (e.g. suspended by NSE)
    "extract": {"max_tokens": 15000, "max_pages": 25, "min_chars_per_page": 200},
    "shares": {"primary_min": 40, "secondary_min": 10, "sum_tolerance": 5,
               "coverage_min": 50, "over_100_pct": 102, "verify_tolerance_pct": 0.5},
    "matching": {"similar_threshold": 85, "closest_count": 3},
    "taxonomy": {"other_max_pct": 0, "max_depth": 3, "closest_required": 3,
                 # Other businesses together (small ones + the unexplained rest) at or above
                 # this % of revenue: the company goes on hold instead of being imported
                 "other_bucket_max_pct": 5},
    "alerts": {"share_move_points": 15},
    "growth": {"basis_preference": "consolidated", "prev_min_pct": 5,
               "min_pct": -80, "max_pct": 200},
    "cleanup": {"auto_after_import": True, "wait_for_approvals": False},
    "xbrl": {"enabled": False},
    "download": {"retries": 3, "backoff_seconds": [10, 60, 300], "ask_after_seconds": 70,
                 "screener_fallback": True, "screener_delay": 4},
    "validate": {"min_pages_main": 60, "min_pages_sme": 30, "min_ratio_vs_other_year": 0.5,
                 "min_text_pages_share": 0.7,
                 # no statement of profit and loss, not even after OCR: total revenue
                 # from the company's Screener page instead of a hold
                 "screener_pnl_fallback": True},
    "holds": {"pause_all": False, "hold_on_unreconciled": True},
    "upload": {"max_files": 10, "max_mb": 150},   # reports added by hand in the web UI
    # scanned pages are read with Tesseract (tessdata "" = find the usual install folder)
    "ocr": {"enabled": True, "tessdata": "", "language": "eng", "dpi": 400, "workers": 4,
            "pictures": True, "picture_min_share": 0.1,
            # local = Tesseract on this machine (laptop, tests); azure = Ubuntu OCR workers
            # through Service Bus + Blob Storage (the database VM never runs Tesseract)
            "backend": "local",
            "remote": {"task_batch_pages": 3, "max_concurrent_tasks_per_vm": 2,
                       "task_wait_timeout_seconds": 1800, "result_poll_interval_seconds": 2,
                       "max_application_attempts": 5, "lock_renewal_enabled": True,
                       "profile_version": "1", "republish_after_seconds": 7200,
                       "heartbeat_stale_seconds": 180,
                       # true: an OCR worker runs the whole extraction of a report (checks,
                       # OCR, page selection, pages file); false: workers only OCR pages
                       "extract_on_worker": True}},
    # Azure endpoints and names only: authentication is the VM's managed identity, never a key
    "azure": {"enabled": False, "storage_account_url": "", "reports_container": "annual-reports",
              "ocr_results_container": "ocr-results", "backup_container": "processing-backups",
              "service_bus_namespace": "", "ocr_tasks_queue": "ocr-tasks",
              "ocr_results_queue": "ocr-results",
              "emulator_dir": "",    # a folder: Blob + Service Bus emulated on disk (dev/pilot)
              # single = one machine does everything; database = SQLite + API VM (no queue
              # traffic); leader = OCR leader VM (queues + Blob, task state via the
              # database VM's internal API)
              "role": "single", "database_api_url": "", "leader_ips": ""},
}


class Config(SimpleNamespace):
    """Nested settings; ``paths`` values are absolute :class:`Path` objects."""

    root: Path

    @property
    def db_path(self) -> Path:
        """Database path, honouring the STOCKSECTORS_DB environment variable."""
        env = os.environ.get("STOCKSECTORS_DB")
        if env:
            p = Path(env)
            return p if p.is_absolute() else self.root / p
        return self.paths.db

    def rel(self, path: Path | str) -> str:
        """Path relative to the project root as a forward-slash string (for display/storage)."""
        p = Path(path)
        try:
            return p.resolve().relative_to(self.root.resolve()).as_posix()
        except ValueError:
            return p.as_posix()

    def abs(self, path: Path | str) -> Path:
        """Resolve a stored (possibly relative, possibly backslashed) path against the root."""
        p = Path(str(path).replace("\\", "/"))
        return p if p.is_absolute() else self.root / p


def _merge(base: dict, extra: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _ns(d: Any) -> Any:
    if isinstance(d, dict):
        return SimpleNamespace(**{k: _ns(v) for k, v in d.items()})
    return d


def make_config(overrides: dict | None = None, root: Path | None = None,
                yaml_path: Path | None = None) -> Config:
    """Build a Config from defaults, an optional YAML file and optional overrides."""
    data = copy.deepcopy(DEFAULTS)
    if yaml_path and Path(yaml_path).exists():
        with open(yaml_path, encoding="utf-8") as f:
            data = _merge(data, yaml.safe_load(f) or {})
    data = _merge(data, overrides or {})
    root = Path(root or (Path(yaml_path).parent if yaml_path else PROJECT_ROOT)).resolve()
    cfg = Config(**{k: _ns(v) for k, v in data.items()})
    cfg.root = root
    for key, value in vars(cfg.paths).items():
        p = Path(value)
        setattr(cfg.paths, key, p if p.is_absolute() else root / p)
    return cfg


_active: Config | None = None


def get_config() -> Config:
    """Return the active config, loading PROJECT_ROOT/config.yaml on first use."""
    global _active
    if _active is None:
        _active = make_config(yaml_path=PROJECT_ROOT / "config.yaml")
    return _active


def set_config(cfg: Config | None) -> None:
    """Replace the active config (None = reload from config.yaml next time)."""
    global _active
    _active = cfg


def fy_shift(fy: str, delta: int) -> str:
    """'FY26', -1 -> 'FY25'."""
    return f"FY{int(fy[2:]) + delta:02d}"


def fy_end_date(fy: str) -> str:
    """'FY26' -> '2026-03-31'."""
    return f"20{fy[2:]}-03-31"
