"""Annual reports added by hand, for company-years the downloader could not handle.

Used by `cli.py attach-report` and the Pipeline page. A file is accepted only if
PyMuPDF can read every page, so a second cut-off download is refused up front.
"""
from __future__ import annotations

import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pymupdf

from . import db, extract
from .config import get_config

DAMAGED_MARK = "damaged or incomplete"


class ManualReportError(Exception):
    """The file or the request is not acceptable (message is shown to the user as is)."""


@dataclass
class Attached:
    symbol: str
    fy: str
    files: list[Path]
    pages: int
    replaced: list[Path]
    stage: str          # stage after the optional extract
    message: str


def _head(data: bytes | Path, n: int = 5) -> bytes:
    if isinstance(data, Path):
        with data.open("rb") as f:
            return f.read(n)
    return data[:n]


def _open_pdf(data: bytes | Path):
    return pymupdf.open(data) if isinstance(data, Path) else \
        pymupdf.open(stream=data, filetype="pdf")


def check_pdf(name: str, data: bytes | Path) -> int:
    """Page count of a readable PDF (bytes or a file); raises ManualReportError otherwise."""
    if not _head(data).startswith(b"%PDF"):
        raise ManualReportError(f"{name}: not a PDF file.")
    try:
        with _open_pdf(data) as doc:
            if doc.page_count == 0:
                raise ManualReportError(f"{name}: the PDF has no pages.")
            for page in doc:  # a cut-off file fails here, not at open()
                page.get_text("text")
            return doc.page_count
    except ManualReportError:
        raise
    except Exception as e:
        raise ManualReportError(f"{name}: the PDF is damaged or incomplete ({e}). "
                                "Download it again from the company website or NSE.") from e


def attach_report(conn: sqlite3.Connection, symbol: str, fy: str,
                  files: list[tuple[str, bytes | Path]], run_extract: bool = True) -> Attached:
    """Store PDF(s) as data/<SYMBOL>/annual_report_<FY>.pdf (or _partN), set the stage
    to downloaded, and by default extract the pages right away.

    Several files are treated as parts of one report, in the order given. Existing
    report files for that year are kept as *.replaced, not deleted. Each file is given
    as bytes or as the path of a file to copy (an upload saved to a temp file).
    """
    cfg = get_config()
    symbol = symbol.strip().upper()
    if fy not in cfg.years:
        raise ManualReportError(f"{fy}: not a configured fiscal year ({', '.join(cfg.years)}).")
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        raise ManualReportError(f"{symbol}: not in the companies table. Check the symbol, or "
                                "run: python cli.py init-db")
    if not files:
        raise ManualReportError("No file given.")
    pages = sum(check_pdf(name, data) for name, data in files)

    folder = cfg.paths.data / company["symbol"]
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    replaced = []
    for old in extract.report_parts(folder, fy):
        target = old.with_name(f"{old.stem}.replaced-{stamp}.pdf.bak")
        old.rename(target)
        replaced.append(target)
    if len(files) == 1:
        targets = [folder / f"annual_report_{fy}.pdf"]
    else:
        targets = [folder / f"annual_report_{fy}_part{i}.pdf" for i in range(1, len(files) + 1)]
    for target, (_, data) in zip(targets, files):
        if isinstance(data, Path):
            shutil.copyfile(data, target)
        else:
            target.write_bytes(data)

    names = ", ".join(n for n, _ in files)
    db.set_stage(conn, company["id"], fy, "downloaded",
                 f"Report added by hand ({names}, {pages} pages)", cfg.rel(targets[0]),
                 commit=False)
    conn.execute("UPDATE pipeline_status SET report_deleted_at = NULL WHERE company_id = ? "
                 "AND fiscal_year = ?", (company["id"], fy))
    conn.commit()

    stage, message = "downloaded", "Saved. Run: python cli.py extract --symbols " + symbol
    if run_extract:
        try:
            from .holds import check_and_extract  # validates first; failures become holds
            stage = check_and_extract(conn, symbol, fy, force=True)
            message = db.get_stage(conn, company["id"], fy)["message"] or ""
        except extract.ExtractError as e:
            stage, message = "downloaded", str(e)
    return Attached(symbol, fy, targets, pages, replaced, stage, message)


def needs_input(conn: sqlite3.Connection, fy: str | None = None) -> list[dict]:
    """Company-years that the automatic pipeline cannot finish without the user:
    damaged downloads, download errors, reports not on NSE, scanned PDFs and holds."""
    sql = ("SELECT c.id company_id, c.symbol, c.name, p.fiscal_year fy, p.stage, p.message, "
           "(SELECT h.reason FROM holds h WHERE h.symbol = c.symbol AND h.fy = p.fiscal_year "
           " AND h.status IN ('waiting_owner', 'blocked') ORDER BY h.id DESC LIMIT 1) reason "
           "FROM pipeline_status p JOIN companies c ON c.id = p.company_id WHERE "
           "(p.stage IN ('not_filed', 'needs_ocr', 'on_hold') OR p.message LIKE ? OR "
           " p.message LIKE 'Download error%')")
    params: list = [f"%{DAMAGED_MARK}%"]
    if fy:
        sql += " AND p.fiscal_year = ?"
        params.append(fy)
    out = []
    for r in conn.execute(sql + " ORDER BY p.fiscal_year DESC, c.symbol", params):
        d = dict(r)
        d["problem"] = (f"On hold: {d['reason'].replace('_', ' ').replace('nse', 'NSE')}" if d["stage"] == "on_hold" and d["reason"]
                        else _problem(d["stage"], d["message"] or ""))
        out.append(d)
    return out


def _problem(stage: str, message: str) -> str:
    if stage == "not_filed":
        return "Not on NSE"
    if stage == "needs_ocr":
        return "Scanned PDF (no text)"
    if DAMAGED_MARK in message:
        return "Download damaged"
    return "Download failed"
