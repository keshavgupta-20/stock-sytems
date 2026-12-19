"""Module 10: delete annual report PDFs once their data is safely imported."""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from . import db
from .config import get_config


@dataclass
class CleanupResult:
    """Files deleted (or that would be deleted in a dry run) and skip reasons."""
    files: list[Path] = field(default_factory=list)
    bytes: int = 0
    skipped: list[str] = field(default_factory=list)

    @property
    def mb(self) -> float:
        return round(self.bytes / 1e6, 1)

    def add(self, other: "CleanupResult") -> None:
        self.files += other.files
        self.bytes += other.bytes
        self.skipped += other.skipped


def report_files(folder: Path, fy: str) -> list[Path]:
    """annual_report_<FY>.pdf / .zip / _partN.pdf that exist in folder."""
    found = [folder / f"annual_report_{fy}.pdf", folder / f"annual_report_{fy}.zip"]
    found += sorted(folder.glob(f"annual_report_{fy}_part*.pdf"))
    return [p for p in found if p.is_file()]


def _inside(path: Path, folder: Path) -> bool:
    try:
        path.resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def why_not_deletable(conn: sqlite3.Connection, company_id: int, fy: str) -> str | None:
    """Reason a company-year's report must be kept, or None if it may be deleted.

    Besides its own import, every other configured year must be imported too (or not
    filed / skipped by the owner), and no hold may be open for the company (Module 11).
    """
    cfg = get_config()
    status = db.get_stage(conn, company_id, fy)
    symbol = conn.execute("SELECT symbol FROM companies WHERE id = ?", (company_id,)).fetchone()[0]
    if status is None or status["stage"] != "imported":
        return f"{symbol} {fy}: stage is {status['stage'] if status else 'pending'}, not imported"
    folder = cfg.paths.data / symbol
    for name in (f"pages_{fy}.txt", f"businesses_{fy}.json"):
        if not (folder / name).exists():
            return f"{symbol} {fy}: {name} is missing"
    from .holds import has_open_hold
    if has_open_hold(conn, symbol):
        return f"{symbol}: a hold is open for this company; both reports are kept"
    for other in cfg.years:
        if other == fy:
            continue
        row = db.get_stage(conn, company_id, other)
        other_stage = row["stage"] if row else "pending"
        if other_stage not in ("imported", "not_filed", "skipped"):
            return (f"{symbol} {fy}: {other} is {other_stage}, not imported; both reports are "
                    "deleted together once both years are classified")
    if cfg.cleanup.wait_for_approvals:
        n = conn.execute("SELECT COUNT(*) FROM proposals WHERE company_id = ? AND fiscal_year = ? "
                         "AND status = 'pending'", (company_id, fy)).fetchone()[0]
        if n:
            return f"{symbol} {fy}: {n} proposal(s) still pending"
    return None


def cleanup_company(conn: sqlite3.Connection, company_id: int, fy: str,
                    dry_run: bool = False) -> CleanupResult:
    """Delete one company-year's report files if allowed."""
    cfg = get_config()
    result = CleanupResult()
    reason = why_not_deletable(conn, company_id, fy)
    if reason:
        result.skipped.append(reason)
        return result
    symbol = conn.execute("SELECT symbol FROM companies WHERE id = ?", (company_id,)).fetchone()[0]
    for path in report_files(cfg.paths.data / symbol, fy):
        if not _inside(path, cfg.paths.data):
            result.skipped.append(f"{symbol} {fy}: {path} is outside the data folder")
            continue
        result.files.append(path)
        result.bytes += path.stat().st_size
    if dry_run or not result.files:
        return result
    for path in result.files:
        path.unlink()
    conn.execute("UPDATE pipeline_status SET report_deleted_at = ?, report_bytes_freed = "
                 "COALESCE(report_bytes_freed, 0) + ? WHERE company_id = ? AND fiscal_year = ?",
                 (db.now(), result.bytes, company_id, fy))
    conn.commit()
    return result


def cleanup(conn: sqlite3.Connection, symbols: set[str] | None = None, dry_run: bool = False,
            pairs: list[tuple[int, str]] | None = None) -> CleanupResult:
    """Clean every imported company-year (optionally limited to symbols or (id, fy) pairs)."""
    if pairs is None:
        rows = conn.execute("SELECT p.company_id, p.fiscal_year, c.symbol FROM pipeline_status p "
                            "JOIN companies c ON c.id = p.company_id WHERE p.stage = 'imported' "
                            "ORDER BY c.symbol").fetchall()
        pairs = [(r["company_id"], r["fiscal_year"]) for r in rows
                 if not symbols or r["symbol"] in symbols]
    total = CleanupResult()
    for cid, fy in pairs:
        total.add(cleanup_company(conn, cid, fy, dry_run))
    return total
