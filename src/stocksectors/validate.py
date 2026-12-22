"""Module 11, step 2: check an annual report PDF before it is extracted.

Each check that fails gives a reason code; the caller (holds.py) turns failures into a
hold. Checks, in order (later checks are skipped when the file cannot be read):

    V1 pdf_corrupt     PyMuPDF cannot open the file or read a page
    V2 pdf_incomplete  file size differs from the size NSE announced
    V6 needs_ocr       too few pages have a text layer, even after OCR (ocr.py reads the
                       scanned pages first when Tesseract is installed)
    V3 pages_too_few   fewer pages than the minimum, or under half the other year's report
    V4 wrong_report    company name / symbol not on the first 5 pages, or the year not found
    V5 no_financials   no statement of profit and loss found
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

import pymupdf
from rapidfuzz import fuzz

from . import db, extract, ocr, report_context
from .config import fy_shift, get_config

SME_SERIES = {"SM", "ST", "SZ", "SO"}   # NSE Emerge series
NAME_PAGES = 5                          # V4: name must be on these first pages
YEAR_PAGES = 10                         # V4: year label must be on these first pages
NAME_MIN_SCORE = 85                     # V4: fuzzy score for the company name


@dataclass
class Failure:
    """One failed check."""
    code: str
    detail: str


@dataclass
class ValidationResult:
    """Outcome of validate_report."""
    pages: int = 0
    failures: list[Failure] = field(default_factory=list)
    ocr_pages: int = 0          # pages whose text came from OCR
    ocr_quality: float | None = None   # average OCR score of those pages (0-1)
    ocr_error: str = ""
    # "report", or "screener": no statement of profit and loss in the report (not even
    # after OCR), total revenue taken from Screener (screener_pnl_<FY>.json)
    pnl_source: str = "report"
    screener_note: str = ""

    @property
    def ok(self) -> bool:
        return not self.failures

    def detail(self) -> str:
        return "; ".join(f"{f.code}: {f.detail}" for f in self.failures)


Damaged = report_context.Damaged


def _plain_texts(paths: list[Path]) -> list[str]:
    """Plain text of every page of every part (raises on a damaged file)."""
    return report_context.ReportContext("", "", list(paths)).native_plain()


def _compact(text: str) -> str:
    """Lower case letters and digits only (so 'Z-Tech' and 'ZTECH' compare equal)."""
    return re.sub(r"[^a-z0-9]", "", extract._norm_text(text))


def _words(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]", " ", extract._norm_text(text)).split())


def name_on_pages(name: str, symbol: str, texts: list[str]) -> bool:
    """True when the company name or symbol appears on the given pages."""
    core = re.sub(r"\b(limited|ltd)\b", "", _words(name)).strip()
    head_words = _words(" ".join(texts))
    head = _compact(" ".join(texts))
    if symbol.lower() in head or (core and core.replace(" ", "") in head):
        return True
    return bool(core) and fuzz.partial_ratio(core, head_words) >= NAME_MIN_SCORE


def year_pattern(fy: str) -> re.Pattern:
    """'FY26' -> matches 2025-26, 2025-2026, 2025–26, 2025‐26, 2025/26, and the year-end
    date: 31st March 2026, March 31, 2026, 31.03.2026."""
    y2 = 2000 + int(fy[2:])
    dash = "-–—‐‑‒/"
    return re.compile(rf"{y2 - 1}\s*[{dash}]\s*(?:{y2}|{y2 % 100:02d})(?!\d)"
                      rf"|31\s*(?:st)?[\s.,]*mar(?:ch)?[\s.,]*{y2}(?!\d)"
                      rf"|mar(?:ch)?[\s.,]*31\s*(?:st)?[\s.,]*{y2}(?!\d)"
                      rf"|31[./-]0?3[./-]{y2}(?!\d)", re.I)


# profit before tax / exceptional items, in any of the usual spellings: "profit/(loss)",
# "profit(loss)", "profit / loss", "profit or (loss)", "(loss)/profit" ...
PBT = re.compile(r"(?:\(?loss\)?\s*/?\s*)?profit\s*(?:/?\s*\(?(?:or\s+)?loss\)?\s*)?"
                 r"before\s+(?:tax|exceptional)")


def _fuzzy(phrase: str, text: str, score: int = 88) -> bool:
    """The phrase with an OCR slip or two ('revenue trom operations')."""
    return len(text) > len(phrase) and fuzz.partial_ratio(phrase, text) >= score


def has_pnl(texts: list[str], paths: list[Path], ocr_ai: dict[int, str] | None = None) -> bool:
    """V5: a page with revenue, profit before tax and earnings per share rows.

    Plain text finds most statements; reports printed sideways fall back to the
    extractor's layout-aware P&L finder on the candidate pages only.
    """
    norm = [extract._norm_text(t) for t in texts]
    eps = [("per share" in n or "per equity share" in n or _fuzzy("per equity share", n))
           for n in norm]
    for i, n in enumerate(norm):
        revenue = any(k in n for k in ("revenue from operations", "interest earned",
                                       "income from operations")) or \
            _fuzzy("revenue from operations", n) or _fuzzy("income from operations", n)
        profit = "net profit" in n or PBT.search(n) is not None or \
            _fuzzy("profit before tax", n) or _fuzzy("profit before exceptional", n)
        # the statement may run onto the next page (earnings per share at its top)
        if revenue and profit and (eps[i] or (i + 1 < len(eps) and eps[i + 1])):
            return True
    candidates = {i for i, n in enumerate(norm) if "profit" in n and "loss" in n}
    if not candidates:
        return False
    layout = list(texts)
    i = 0
    for path in paths:
        with pymupdf.open(str(path)) as doc:
            for page in doc:
                if i in candidates:
                    layout[i] = (ocr_ai or {}).get(i) or extract.page_text_for_ai(page)
                i += 1
    return extract.find_pnl(layout, [extract._norm_text(t) for t in layout]) is not None


def other_year_pages(symbol: str, fy: str) -> int | None:
    """Page count of the company's other configured year (PDF on disk, else pages file)."""
    cfg = get_config()
    folder = cfg.paths.data / symbol
    for other in cfg.years:
        if other == fy:
            continue
        parts = extract.report_parts(folder, other)
        try:
            if parts:
                return sum(pymupdf.open(str(p)).page_count for p in parts)
        except Exception:
            pass
        pages_file = folder / f"pages_{other}.txt"
        if pages_file.exists():
            m = re.search(r"\(total pages: (\d+)\)", pages_file.read_text(encoding="utf-8")[:2000])
            if m:
                return int(m.group(1))
    return None


def nse_listed_file(symbol: str, fy: str, paths: list[Path]) -> str | None:
    """The NSE link this exact file was downloaded from for this symbol (data/manifest.csv,
    same size), or None. NSE's own list for the symbol is trusted on the company name:
    a renamed company keeps filing under its old name (ABCIND = former A B Cotspin)."""
    import csv
    if len(paths) != 1 or not paths[0].exists():
        return None
    size = paths[0].stat().st_size  # manifest size_mb may be MB (10^6) or MiB
    data = get_config().paths.data
    # NSE's list, or Screener's page, for this symbol (Screener links to NSE or BSE files)
    for manifest, hosts in ((data / "manifest.csv", ("nseindia",)),
                            (data / "manifest_screener.csv", ("nseindia", "bseindia"))):
        if not manifest.exists():
            continue
        with open(manifest, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                url = row.get("url") or row.get("pdf_url") or ""
                if (row.get("symbol", "").upper() == symbol and row.get("fy") == fy
                        and any(h in url for h in hosts) and row.get("status") == "downloaded"):
                    try:
                        mb = float(row.get("size_mb") or 0)
                        same = any(abs(mb - size / unit) <= max(0.02, mb * 0.01)
                                   for unit in (1_000_000, 1_048_576))
                    except ValueError:
                        same = False
                    if same:
                        return url
    return None


def _why_unreadable(texts: list[str], min_chars: int) -> str | None:
    """Why the statement of profit and loss could not be read, when the reason is visible:
    a run of scanned pages in the financial-statements half, or a font with no text map."""
    n = len(texts)
    scanned = [i + 1 for i, t in enumerate(texts) if len(t.strip()) < min_chars and i >= n // 3]
    garbled = []
    for i, t in enumerate(texts):
        letters = [c for c in t if c.isalpha()]
        odd = sum(1 for c in letters if ord(c) > 0x24F or 0x100 <= ord(c) <= 0x24F)
        if len(letters) > 200 and odd / len(letters) > 0.3:
            garbled.append(i + 1)
    if len(garbled) >= max(5, n // 10):
        return (f"the PDF's text cannot be decoded on {len(garbled)} pages (e.g. pages "
                f"{', '.join(map(str, garbled[:5]))}): its font has no text map, so the "
                "statements read as garbage. A searchable copy (OCR) or another download is needed")
    for i, t in enumerate(texts):
        flat = re.sub(r"\s+", "", t)
        if re.search(r"statement\s+of\s+profit", t, re.I) and flat:
            letters = sum(c.isalpha() for c in flat)
            if letters / len(flat) < 0.35:
                return (f"page {i + 1} has the statement of profit and loss, but only its "
                        "numbers are text: the row names (Revenue, Expenses ...) are drawn as "
                        "pictures. A searchable copy (OCR) or another download is needed")
    if len(scanned) >= 5:
        return (f"pages {_ranges(scanned)} have no text: the financial statements are probably "
                "scanned images. A searchable copy (OCR) or another download is needed")
    return None


def _ranges(pages: list[int]) -> str:
    out, start = [], pages[0]
    for a, b in zip(pages, pages[1:] + [None]):
        if b != a + 1:
            out.append(f"{start}-{a}" if a != start else str(a))
            start = b
    return ", ".join(out[:6]) + (" ..." if len(out) > 6 else "")


def validate_report(conn: sqlite3.Connection, symbol: str, fy: str,
                    paths: list[Path] | None = None,
                    ctx: report_context.ReportContext | None = None) -> ValidationResult:
    """Run checks V1-V6 on the report of one company-year.

    ``ctx`` (optional) holds the report's native text, read once for validation and
    extraction. With remote OCR, raises ocr.OcrPending while scanned pages are still
    being read: no check result is given for a report whose text is not all in yet."""
    cfg = get_config()
    v = cfg.validate
    company = db.company_by_symbol(conn, symbol)
    symbol = symbol.upper()
    paths = paths if paths is not None else extract.report_parts(cfg.paths.data / symbol, fy)
    if ctx is None or not ctx.matches(paths):
        ctx = report_context.ReportContext(symbol, fy, list(paths))
    result = ValidationResult()
    fail = result.failures.append

    # V1 opens
    try:
        texts = ctx.native_plain()
    except Exception as e:  # PyMuPDF raises many kinds of errors on broken files
        fail(Failure("pdf_corrupt", f"PyMuPDF cannot read the file ({e})"))
        return result
    result.pages = len(texts)
    if not texts:
        fail(Failure("pdf_corrupt", "the PDF has no pages"))
        return result

    # V2 complete
    status = db.get_stage(conn, company["id"], fy) if company else None
    expected = status["expected_bytes"] if status is not None else None
    if expected and len(paths) == 1 and paths[0].stat().st_size != expected:
        fail(Failure("pdf_incomplete", f"file has {paths[0].stat().st_size:,} bytes, NSE "
                                       f"announced {expected:,}"))

    # V6 has text: scanned pages are read with OCR first (cached in ocr_<FY>.json)
    ocr_ai: dict[int, str] = {}
    if ocr.enabled():
        try:
            ocr_ai = {i: p.ai for i, p in
                      ocr.fill(paths, texts, cache=ocr.cache_file(symbol, fy),
                               report=(symbol, fy)).items()}
        except ocr.OcrPending:   # remote OCR not finished: not a failed check, come back later
            raise
        except Exception as e:  # OCR trouble must not hide the other checks
            ocr_ai = {}
            result.ocr_error = str(e)
    result.ocr_pages = len(ocr_ai)
    scores = {i: ocr.quality(texts[i]) for i in ocr_ai}
    result.ocr_quality = sum(scores.values()) / len(scores) if scores else None
    # an OCR'd page counts as text only when its OCR is readable (quality score)
    with_text = sum(1 for i, t in enumerate(texts)
                    if len(t.strip()) >= cfg.extract.min_chars_per_page
                    and scores.get(i, 1.0) >= ocr.QUALITY_MIN)
    share = with_text / len(texts)
    if share < v.min_text_pages_share:
        if ocr_ai:
            how = (f" even after OCR of {len(ocr_ai)} scanned pages (average OCR quality "
                   f"{result.ocr_quality:.0%}; poor scan?)")
        elif ocr.available():
            how = f" (OCR could not read them{': ' + result.ocr_error if result.ocr_error else ''})"
        else:
            how = f" ({ocr.unavailable_reason()})"
        fail(Failure("needs_ocr", f"only {with_text} of {len(texts)} pages ({share:.0%}) have "
                                  f"text{how}; at least {v.min_text_pages_share:.0%} needed"))
        return result

    pnl = has_pnl(texts, paths, ocr_ai)

    # V3 enough pages
    sme = company is not None and (company["series"] or "").upper() in SME_SERIES
    minimum = v.min_pages_sme if sme else v.min_pages_main
    if len(texts) < minimum:
        fail(Failure("pages_too_few", f"{len(texts)} pages; a {'SME' if sme else 'main board'} "
                                      f"annual report has at least {minimum}"))
    else:
        other = (ctx.precomputed["other_year_pages"] if "other_year_pages" in ctx.precomputed
                 else other_year_pages(symbol, fy))
        # a shorter report than last year's is fine when it has the statements
        if other and len(texts) < v.min_ratio_vs_other_year * other and not pnl:
            fail(Failure("pages_too_few", f"{len(texts)} pages, under "
                                          f"{v.min_ratio_vs_other_year:.0%} of the other "
                                          f"year's {other} pages"))

    # V4 right report
    name = company["name"] if company else symbol
    if not name_on_pages(name, symbol, texts[:NAME_PAGES]) and not (
            ctx.precomputed["nse_listed"] if "nse_listed" in ctx.precomputed
            else nse_listed_file(symbol, fy, paths)):
        fail(Failure("wrong_report", f"'{name}' / {symbol} not found on the first "
                                     f"{NAME_PAGES} pages"))
    first = "\n".join(texts[:YEAR_PAGES])
    # a report that opens with a long notice: the year is in the statements' headings
    headings = "\n".join(t[:600] for t in texts
                         if re.search(r"(?i)balance\s+sheet|statement\s+of\s+profit", t[:600]))
    # ... unless the first pages carry last year's label (then it is last year's report)
    prev_label = year_pattern(fy_shift(fy, -1)).search(first)
    if not year_pattern(fy).search(first) and (prev_label or
                                               not year_pattern(fy).search(headings)):
        prev = fy_shift(fy, -1)
        hint = f"; it looks like the {prev} report" if year_pattern(prev).search(first) else ""
        y2 = 2000 + int(fy[2:])
        fail(Failure("wrong_report", f"no '{y2 - 1}-{y2 % 100:02d}' on the first "
                                     f"{YEAR_PAGES} pages{hint}"))

    # V5 has financial statements; when neither the text nor OCR has the statement of
    # profit and loss, total revenue comes from Screener (if it has the year)
    if not pnl and _screener_fallback(symbol, fy, paths, result):
        return result
    if not pnl:
        why = _why_unreadable(texts, cfg.extract.min_chars_per_page)
        if why:
            if not ocr.available():
                why += f" ({ocr.unavailable_reason()})"
            fail(Failure("needs_ocr", f"no readable statement of profit and loss: {why}"))
        else:
            fail(Failure("no_financials", "no statement of profit and loss found (only a "
                                          "notice or a part of the report?)"))
        if result.screener_note:
            last = result.failures[-1]
            last.detail += f"; Screener: {result.screener_note}"
    return result


def _screener_fallback(symbol: str, fy: str, paths: list[Path],
                       result: ValidationResult) -> bool:
    """True when Screener supplied total revenue for a report without a statement of
    profit and loss. Only after OCR had its chance (OCR on and working, no OCR error),
    and only when every other check passed: a wrong or incomplete report stays on hold."""
    from . import screener_pnl
    if not getattr(get_config().validate, "screener_pnl_fallback", False) or result.failures:
        return False
    if not (ocr.enabled() and ocr.available()) or result.ocr_error:
        result.screener_note = "not tried (OCR did not run, so the P&L may still be readable)"
        return False
    try:
        rec = screener_pnl.get(symbol, fy, paths)
    except Exception as e:  # no figure on Screener, network trouble: the hold says why
        result.screener_note = str(e) or e.__class__.__name__
        return False
    result.pnl_source = "screener"
    result.screener_note = (f"total revenue {rec['total_revenue_cr']:,.2f} cr "
                            f"({rec['basis']}) from Screener")
    return True
