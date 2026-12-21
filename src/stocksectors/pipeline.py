"""Pipeline state helpers: manifest sync, AI queue, status summary."""
from __future__ import annotations

import csv
import sqlite3
from functools import lru_cache
from pathlib import Path

from . import db
from .config import get_config
from .errors import UserError

STAGES = ["pending", "downloaded", "not_filed", "ocr_pending", "ocr_processing", "extracted",
          "needs_ocr", "queued_ai", "ai_done", "imported", "import_failed", "on_hold", "skipped",
          "waiting"]
# only the owner moves these (Module 11 holds; Waiting tab)
OWNER_STAGES = {"on_hold", "skipped", "waiting"}
# remote OCR still reading the report (ocr.backend: azure): machine states, never holds.
# holds.drain_ocr_pending moves them on; needs_ocr stays the genuine "could not read" outcome
OCR_WAIT_STAGES = {"ocr_pending", "ocr_processing"}
LATER_THAN_DOWNLOADED = {"extracted", "needs_ocr", "queued_ai", "ai_done", "imported",
                         "import_failed"} | OCR_WAIT_STAGES

VSCODE_INSTRUCTION = "Process the queue"


def read_manifest(path: Path) -> list[dict[str, str]]:
    """Rows of data/manifest.csv ([] if missing)."""
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


@lru_cache(maxsize=4)
def _manifest_urls(path: str, mtime: float) -> dict[tuple[str, str], str]:
    return {(r["symbol"], r["fy"]): r.get("url") or "" for r in read_manifest(Path(path))}


def nse_url(symbol: str, fy: str) -> str | None:
    """NSE URL of the annual report from data/manifest.csv (cached by file mtime)."""
    path = get_config().paths.data / "manifest.csv"
    if not path.exists():
        return None
    return _manifest_urls(str(path), path.stat().st_mtime).get((symbol, fy)) or None


def sync_manifest(conn: sqlite3.Connection, manifest_path: Path | None = None,
                  symbols: set[str] | None = None) -> dict[str, int]:
    """Copy manifest.csv results into pipeline_status.

    downloaded -> stage downloaded (+report_path) unless the row is already further along;
    not_filed -> stage not_filed; error -> message only. Returns counts per outcome.
    """
    cfg = get_config()
    manifest_path = manifest_path or cfg.paths.data / "manifest.csv"
    counts = {"downloaded": 0, "not_filed": 0, "error": 0, "unchanged": 0, "unknown": 0}
    for r in read_manifest(manifest_path):
        sym, fy, status = r["symbol"].upper(), r["fy"], r.get("status", "")
        if symbols and sym not in symbols:
            continue
        company = db.company_by_symbol(conn, sym)
        if company is None:
            print(f"  {sym}: not in companies table. Run: python cli.py init-db")
            counts["unknown"] += 1
            continue
        current = db.get_stage(conn, company["id"], fy)
        if current and current["stage"] in OWNER_STAGES:
            counts["unchanged"] += 1
            continue
        path = cfg.rel(cfg.abs(r["path"])) if r.get("path") else None
        if status == "downloaded":
            if current and current["stage"] in LATER_THAN_DOWNLOADED and \
                    current["report_path"] == path:
                counts["unchanged"] += 1
                continue
            db.set_stage(conn, company["id"], fy, "downloaded", None, path, commit=False)
            conn.execute("UPDATE pipeline_status SET report_deleted_at = NULL WHERE "
                         "company_id = ? AND fiscal_year = ?", (company["id"], fy))
            counts["downloaded"] += 1
        elif status == "not_filed":
            db.set_stage(conn, company["id"], fy, "not_filed",
                         "No annual report on NSE for this year", None, commit=False)
            counts["not_filed"] += 1
        else:
            if current and current["stage"] in LATER_THAN_DOWNLOADED:
                counts["unchanged"] += 1   # fixed meanwhile (e.g. owner's file + resume)
                continue
            stage = current["stage"] if current else "pending"
            db.set_stage(conn, company["id"], fy, stage,
                         f"Download error: {r.get('error', '')}. "
                         f"Retry: python cli.py fetch --symbols {sym}", None, commit=False)
            counts["error"] += 1
    conn.commit()
    return counts


def read_queue(path: Path | None = None) -> list[str]:
    """Lines of queue.txt ('SYMBOL FY')."""
    path = path or get_config().paths.queue
    if not path.exists():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def write_queue(lines: list[str], path: Path | None = None) -> None:
    """Rewrite queue.txt."""
    path = path or get_config().paths.queue
    path.write_text("".join(f"{ln}\n" for ln in lines), encoding="utf-8")


def build_queue(conn: sqlite3.Connection, limit: int = 10, symbols: set[str] | None = None,
                fy: str | None = None) -> list[str]:
    """Append the next extracted symbol-years to queue.txt and mark them queued_ai.

    Returns the lines added. The caller exports the taxonomy first.
    """
    sql = ("SELECT c.id, c.symbol, p.fiscal_year FROM pipeline_status p "
           "JOIN companies c ON c.id = p.company_id WHERE p.stage = 'extracted'")
    params: list = []
    if fy:
        sql += " AND p.fiscal_year = ?"
        params.append(fy)
    rows = conn.execute(sql + " ORDER BY c.symbol, p.fiscal_year DESC", params).fetchall()
    if symbols:
        rows = [r for r in rows if r["symbol"] in symbols]
    existing = read_queue()
    added = []
    for r in rows[:limit] if limit else rows:
        line = f"{r['symbol']} {r['fiscal_year']}"
        if line not in existing:
            added.append(line)
        db.set_stage(conn, r["id"], r["fiscal_year"], "queued_ai", None, commit=False)
    conn.commit()
    write_queue(existing + added)
    return added


def requeue(conn: sqlite3.Connection, company_id: int, fy: str) -> str:
    """Put one company-year back on queue.txt (pages file must exist)."""
    cfg = get_config()
    company = conn.execute("SELECT symbol FROM companies WHERE id = ?", (company_id,)).fetchone()
    pages = cfg.paths.data / company["symbol"] / f"pages_{fy}.txt"
    if not pages.exists():
        raise UserError(f"{company['symbol']} {fy}: no pages file. "
                         f"Run: python cli.py extract --symbols {company['symbol']}")
    line = f"{company['symbol']} {fy}"
    lines = read_queue()
    if line not in lines:
        write_queue(lines + [line])
    db.set_stage(conn, company_id, fy, "queued_ai", None)
    return line


def mark_ai_done(conn: sqlite3.Connection) -> int:
    """queued_ai rows whose businesses JSON now exists -> ai_done. Returns count."""
    cfg = get_config()
    n = 0
    for r in conn.execute("SELECT p.company_id, p.fiscal_year, c.symbol FROM pipeline_status p "
                          "JOIN companies c ON c.id = p.company_id WHERE p.stage = 'queued_ai'"):
        if (cfg.paths.data / r["symbol"] / f"businesses_{r['fiscal_year']}.json").exists():
            db.set_stage(conn, r["company_id"], r["fiscal_year"], "ai_done", None, commit=False)
            n += 1
    conn.commit()
    return n


def stage_counts(conn: sqlite3.Connection, fy: str | None = None) -> dict[str, int]:
    """Count of symbol-years per stage (all stages listed, in pipeline order)."""
    sql = "SELECT stage, COUNT(*) n FROM pipeline_status"
    params: tuple = ()
    if fy:
        sql += " WHERE fiscal_year = ?"
        params = (fy,)
    found = {r["stage"]: r["n"] for r in conn.execute(sql + " GROUP BY stage", params)}
    return {s: found.get(s, 0) for s in STAGES} | {k: v for k, v in found.items()
                                                   if k not in STAGES}
