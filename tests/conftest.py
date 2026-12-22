"""Shared pytest fixtures: temporary config, database and generated PDFs."""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

from stocksectors import config, db  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"

FILLER = ("This page contains general information about the company, its board of directors "
          "and corporate governance practices. The board met several times during the year "
          "to review strategy and compliance matters. ") * 3


@pytest.fixture
def cfg(tmp_path: Path):
    """Active config pointing at a temporary project folder."""
    c = config.make_config(root=tmp_path, overrides={"cleanup": {"auto_after_import": False},
                                                       "download": {"screener_fallback": False},
                                                       "validate": {"screener_pnl_fallback": False},
                                                       # tests turn OCR on themselves (test_ocr.py)
                                                       "ocr": {"enabled": False}})
    c.paths.data.mkdir(parents=True, exist_ok=True)
    config.set_config(c)
    yield c
    config.set_config(None)


@pytest.fixture
def conn(cfg):
    """Fresh database with the Unclassified node."""
    c = db.connect(cfg.paths.db)
    db.ensure_unclassified(c)
    yield c
    c.close()


def add_company(conn, symbol: str, name: str | None = None) -> int:
    """Insert a test company and return its id."""
    cur = conn.execute("INSERT INTO companies (symbol, name, isin) VALUES (?, ?, ?)",
                       (symbol, name or f"{symbol} Limited", f"INE{symbol[:6]:0<6}01011"))
    conn.commit()
    return cur.lastrowid


def make_indofarm_pdf(path: Path) -> Path:
    """6-page report: p2 business overview, p4 segment table, others filler."""
    doc = pymupdf.open()
    texts = [
        FILLER,
        ("Business Overview. Indo Farm Equipment Limited manufactures hydraulic pick and carry "
         "cranes and tractors at its plants in Baddi. Through its NBFC subsidiary, Barota "
         "Finance Limited, it provides equipment finance to customers. " * 2),
        FILLER,
        ("Note 38: Segment Information (Ind AS 108)\nThe operating segments are Cranes, "
         "Tractor and NBFC.\nSegment revenue (Rs crore)  FY26  FY25\n"
         "Cranes  225.05  198.10\nTractor  141.70  133.20\nNBFC  21.36  17.40\n"
         "Total revenue from operations  388.11  348.70"),
        "Segment table continued: segment assets and liabilities by segment. " * 4,
        FILLER,
    ]
    for t in texts:
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), t, fontsize=9)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def make_scanned_pdf(path: Path) -> Path:
    """5 pages with an image only and no text."""
    doc = pymupdf.open()
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
    pix.clear_with(200)
    for _ in range(5):
        page = doc.new_page()
        page.insert_image(pymupdf.Rect(50, 50, 500, 500), pixmap=pix)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def copy_with_pages(cfg, symbol: str, name: str = "businesses_FY26.json") -> Path:
    """copy_fixture plus a pages file, so revenue figures are kept: a business without
    revenue gets 10 cr (the importer creates no sector node without revenue)."""
    import json
    dest = copy_fixture(cfg, symbol, name)
    data = json.loads(dest.read_text(encoding="utf-8"))
    pages = {data.get("total_revenue_page"), data.get("total_revenue_prev_page")}
    for b in data["businesses"]:
        if b.get("revenue_cr") is None:
            b["revenue_cr"], b["revenue_page"] = 10.0, 4
        pages |= {b.get("revenue_page"), b.get("revenue_prev_page"), b.get("evidence_page")}
    dest.write_text(json.dumps(data), encoding="utf-8")
    pages = sorted(p for p in pages if p)
    fy = data["fiscal_year"]
    (dest.parent / f"pages_{fy}.txt").write_text(
        f"# PAGES_INCLUDED: {', '.join(map(str, pages))}\n"
        + "".join(f"===== PAGE {p} =====\ntest page\n" for p in pages), encoding="utf-8")
    return dest


def copy_fixture(cfg, symbol: str, name: str) -> Path:
    """Copy tests/fixtures/<symbol>/<name> into the temp data folder."""
    dest = cfg.paths.data / symbol / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy(FIXTURES / symbol / name, dest)
    return dest
