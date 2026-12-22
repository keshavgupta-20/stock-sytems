"""Total revenue from Screener when the report's statement of profit and loss is missing.

Used by check V5 (validate.py): when neither the report's text nor OCR gives a statement
of profit and loss, the company's Screener page (https://www.screener.in/company/<SYMBOL>/)
supplies total revenue for the year and the year before: the "Sales" row (banks and
NBFCs: "Revenue") of its Profit & Loss table, in Rs. crore. Consolidated figures when
Screener has them, else standalone.

The figures are saved in data/<SYMBOL>/screener_pnl_<FY>.json together with the SHA-256
of the report's PDF parts: a saved record is used only for the same report. Extraction
writes them into the pages file's header, Claude copies them into businesses_<FY>.json
("total_revenue_source": "screener") and the importer checks them against this file.
Business figures still come only from the report.
"""
from __future__ import annotations

import html as html_lib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .config import fy_shift, get_config

BASE = "https://www.screener.in"
ROW_LABELS = ("sales", "revenue")          # first matching row of the P&L table
TOLERANCE_PCT = 0.5                        # importer: copied figure vs saved figure


class ScreenerPnlError(RuntimeError):
    """Screener gave no usable figure (message says why)."""


# ------------------------------------------------------------------ parsing
def _text(fragment: str) -> str:
    return " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def _number(cell: str) -> float | None:
    s = _text(cell).replace(",", "")
    try:
        return float(s)
    except ValueError:
        return None


def parse_pnl(page_html: str) -> dict | None:
    """{"basis", "row", "years": {"FY26": 408.0, ...}} from a Screener company page's
    Profit & Loss table, None when the page has no such table. Only columns for a year
    ending 31 March count (FY26 = "Mar 2026"); TTM and other year-ends are ignored."""
    start = page_html.find('id="profit-loss"')
    if start < 0:
        return None
    end = page_html.find("</section>", start)
    section = page_html[start:end if end > 0 else None]
    sub = re.search(r'<p class="sub"[^>]*>(.*?)</p>', section, re.S)
    basis = "consolidated" if sub and "consolidated" in _text(sub.group(1)).lower() \
        else "standalone"
    table = re.search(r"<table[^>]*>(.*?)</table>", section, re.S)
    if not table:
        return None
    head = re.search(r"<thead[^>]*>(.*?)</thead>", table.group(1), re.S)
    if not head:
        return None
    columns = []
    for th in re.findall(r"<th([^>]*)>.*?</th>", head.group(1), re.S):
        m = re.search(r'data-date-key="(\d{4})-03-31"', th)
        columns.append(f"FY{int(m.group(1)) % 100:02d}" if m else None)
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", table.group(1), re.S):
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if not cells:
            continue
        label = _text(cells[0]).rstrip("+ ").strip()
        if label.lower() not in ROW_LABELS:
            continue
        years = {}
        # cells line up with the header: column 0 is the row label
        for fy, cell in zip(columns[1:], cells[1:]):
            value = _number(cell)
            if fy and value is not None:
                years[fy] = value
        return {"basis": basis, "row": label, "years": years}
    return None


# ------------------------------------------------------------------ fetching
def _client():
    """screener_reports.Screener (project root). Not through download.py: the OCR worker
    VMs, which run this check too, do not install that module's dependencies."""
    import sys
    from .config import PROJECT_ROOT
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    import screener_reports
    return screener_reports.Screener(delay=get_config().download.screener_delay)


def fetch(symbol: str, fy: str) -> dict:
    """Screener's total revenue for ``fy`` and the year before, consolidated when
    available. Raises ScreenerPnlError when Screener has no figure for ``fy``."""
    client = _client()
    tried = []
    for basis, path in (("consolidated", f"/company/{symbol}/consolidated/"),
                        ("standalone", f"/company/{symbol}/")):
        page = client.page(path)
        if page is None:
            raise ScreenerPnlError(f"no Screener page for {symbol}")
        pnl = parse_pnl(page)
        if pnl is None:
            tried.append(f"{basis}: no Profit & Loss table")
            continue
        if pnl["basis"] != basis:   # Screener showed the other basis instead
            tried.append(f"{basis}: not on Screener")
            continue
        if pnl["years"].get(fy) is None:
            tried.append(f"{basis}: no 'Mar {2000 + int(fy[2:])}' {pnl['row']} figure")
            continue
        return {"symbol": symbol, "fy": fy, "source": "screener", "basis": basis,
                "row": pnl["row"], "unit": "crore", "url": BASE + path,
                "total_revenue_cr": pnl["years"][fy],
                "total_revenue_prev_cr": pnl["years"].get(fy_shift(fy, -1))}
    raise ScreenerPnlError("; ".join(tried) or "no figure on Screener")


# ------------------------------------------------------------------ saved record
def record_file(symbol: str, fy: str) -> Path:
    return get_config().paths.data / symbol.upper() / f"screener_pnl_{fy}.json"


def _fingerprint(paths: list[Path]) -> list[str]:
    from .ocr import file_sha256
    return [file_sha256(p) for p in paths]


def load(symbol: str, fy: str, paths: list[Path] | None = None) -> dict | None:
    """The saved record, None when missing, unreadable or (``paths`` given) saved for a
    different report."""
    f = record_file(symbol, fy)
    try:
        rec = json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if paths is not None and rec.get("report_sha256") != _fingerprint(paths):
        return None
    return rec


def get(symbol: str, fy: str, paths: list[Path]) -> dict:
    """The saved record for this report, else fetch from Screener and save it.
    Raises ScreenerPnlError (or a network error) when there is no figure."""
    rec = load(symbol, fy, paths)
    if rec is not None:
        return rec
    rec = fetch(symbol.upper(), fy)
    rec["report_sha256"] = _fingerprint(paths)
    rec["fetched_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    f = record_file(symbol, fy)
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, indent=2), encoding="utf-8")
    tmp.replace(f)
    return rec


def header_lines(rec: dict) -> list[str]:
    """The pages file header lines that tell the classifier to use these figures."""
    prev = rec.get("total_revenue_prev_cr")
    prev_txt = f"{fy_shift(rec['fy'], -1)} {prev:.2f} cr" if prev is not None \
        else f"{fy_shift(rec['fy'], -1)} not on Screener"
    return ["# TOTAL_REVENUE_SOURCE: screener (the report's statement of profit and loss "
            "was not found)",
            f"# SCREENER_PNL: {rec['fy']} {rec['total_revenue_cr']:.2f} cr, {prev_txt} "
            f"({rec['basis']}, Screener row \"{rec['row']}\", {rec['url']})"]


def check_copied(rec: dict | None, fy: str, total: float | None,
                 total_prev: float | None) -> str | None:
    """Importer: None when businesses_<FY>.json copied the saved figures, else why not."""
    if rec is None or rec.get("fy") != fy:
        return f"total_revenue_source is screener but screener_pnl_{fy}.json is missing"
    for label, copied, saved in (("total_revenue_cr", total, rec.get("total_revenue_cr")),
                                 ("total_revenue_prev_cr", total_prev,
                                  rec.get("total_revenue_prev_cr"))):
        if saved is None:
            if copied is not None:
                return f"{label} {copied} but Screener has no figure"
            continue
        if copied is None or abs(copied - saved) > abs(saved) * TOLERANCE_PCT / 100:
            return f"{label} {copied} does not match Screener's {saved:,.2f} cr"
    return None
