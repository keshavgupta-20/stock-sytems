"""Total revenue from Screener when the report has no statement of profit and loss."""
import json

import pymupdf
import pytest

from conftest import FILLER, add_company
from stocksectors import db, extract, holds, importer, ocr, screener_pnl, validate

SYMBOL = "NOPNL"


def screener_page(basis="Consolidated", row="Sales", values=("368", "379", "408", "415")):
    """A cut-down Screener company page: Profit & Loss table for Mar 2024..Mar 2026 + TTM."""
    keys = ["2024-03-31", "2025-03-31", "2026-03-31"]
    heads = "".join(f'<th class="" data-date-key="{k}">Mar {k[:4]}</th>' for k in keys)
    cells = "".join(f'<td class="">{v}</td>' for v in values)
    return f"""<html><section id="profit-loss" class="card">
      <p class="sub" style="margin: 0;">{basis} Figures in Rs. Crores</p>
      <table class="data-table"><thead><tr><th class="text"></th>{heads}<th>TTM</th></tr></thead>
      <tbody><tr class="stripe"><td class="text"><button>{row}&nbsp;<span>+</span></button></td>
      {cells}</tr><tr><td class="text">Expenses +</td><td>1</td><td>2</td><td>3</td><td>4</td></tr>
      </tbody></table>
      <table><thead><tr><th>Compounded Sales Growth</th></tr></thead></table></section></html>"""


# ------------------------------------------------------------------ parsing / fetching
def test_parse_sales_row_by_march_year():
    p = screener_pnl.parse_pnl(screener_page())
    assert p == {"basis": "consolidated", "row": "Sales",
                 "years": {"FY24": 368.0, "FY25": 379.0, "FY26": 408.0}}   # TTM ignored


def test_parse_bank_revenue_row_and_thousands():
    p = screener_pnl.parse_pnl(screener_page("Standalone", "Revenue",
                                             ("1,10,000", "336,367", "348,615", "1")))
    assert p["basis"] == "standalone" and p["years"]["FY26"] == 348615.0
    assert screener_pnl.parse_pnl("<html>no table</html>") is None


class FakeScreener:
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def page(self, path):
        self.asked.append(path)
        return self.pages.get(path)


def test_fetch_prefers_consolidated_else_standalone(cfg, monkeypatch):
    fake = FakeScreener({f"/company/{SYMBOL}/consolidated/": screener_page(),
                         f"/company/{SYMBOL}/": screener_page("Standalone")})
    monkeypatch.setattr(screener_pnl, "_client", lambda: fake)
    rec = screener_pnl.fetch(SYMBOL, "FY26")
    assert (rec["basis"], rec["total_revenue_cr"], rec["total_revenue_prev_cr"]) == \
        ("consolidated", 408.0, 379.0)
    # Screener shows standalone figures on the consolidated address: use the standalone page
    fake = FakeScreener({f"/company/{SYMBOL}/consolidated/": screener_page("Standalone"),
                         f"/company/{SYMBOL}/": screener_page("Standalone", values=("1", "2", "3"))})
    monkeypatch.setattr(screener_pnl, "_client", lambda: fake)
    assert screener_pnl.fetch(SYMBOL, "FY26")["basis"] == "standalone"
    assert len(fake.asked) == 2


def test_fetch_without_the_year_says_why(cfg, monkeypatch):
    page = screener_page(values=("368", "379", "", ""))
    monkeypatch.setattr(screener_pnl, "_client", lambda: FakeScreener(
        {f"/company/{SYMBOL}/consolidated/": page, f"/company/{SYMBOL}/": page}))
    with pytest.raises(screener_pnl.ScreenerPnlError, match="Mar 2026"):
        screener_pnl.fetch(SYMBOL, "FY26")


# ------------------------------------------------------------------ check V5 + extraction
@pytest.fixture
def report(cfg, conn, monkeypatch):
    """A readable report of the right company and year, without a P&L; OCR 'ran'."""
    cfg.validate.min_pages_main = 3
    cfg.validate.screener_pnl_fallback = True
    cfg.ocr.enabled = True
    monkeypatch.setattr(ocr, "available", lambda: True)
    monkeypatch.setattr(ocr, "fill", lambda *a, **k: {})
    add_company(conn, SYMBOL, "Nopnl Industries Limited")
    path = cfg.paths.data / SYMBOL / "annual_report_FY26.pdf"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = pymupdf.open()
    texts = ["Nopnl Industries Limited Annual Report 2025-26. " + FILLER,
             "Segment information: the company has one segment, Pumps. " + FILLER,
             FILLER, FILLER]
    for t in texts:
        doc.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800), t, fontsize=9)
    doc.save(str(path))
    calls = []

    def fetch(symbol, fy):
        calls.append((symbol, fy))
        return {"symbol": symbol, "fy": fy, "source": "screener", "basis": "consolidated",
                "row": "Sales", "unit": "crore", "url": "https://www.screener.in/x/",
                "total_revenue_cr": 408.0, "total_revenue_prev_cr": 379.0}
    monkeypatch.setattr(screener_pnl, "fetch", fetch)
    return path, calls


def test_no_pnl_takes_screener_total_and_extracts(cfg, conn, report):
    path, calls = report
    result = validate.validate_report(conn, SYMBOL, "FY26")
    assert result.ok and result.pnl_source == "screener", result.detail()
    rec = json.loads((cfg.paths.data / SYMBOL / "screener_pnl_FY26.json").read_text())
    assert rec["report_sha256"] == [ocr.file_sha256(path)]
    validate.validate_report(conn, SYMBOL, "FY26")
    assert len(calls) == 1                       # saved record reused for the same report

    assert holds.check_and_extract(conn, SYMBOL, "FY26") == "extracted"
    head = (cfg.paths.data / SYMBOL / "pages_FY26.txt").read_text(encoding="utf-8")[:800]
    assert "# TOTAL_REVENUE_SOURCE: screener" in head
    assert "# SCREENER_PNL: FY26 408.00 cr, FY25 379.00 cr (consolidated" in head
    assert holds.open_hold(conn, SYMBOL, "FY26") is None
    stage = db.get_stage(conn, db.company_by_symbol(conn, SYMBOL)["id"], "FY26")
    assert "total revenue from Screener" in stage["message"]


def test_saved_record_of_another_report_is_not_used(cfg, conn, report):
    path, calls = report
    validate.validate_report(conn, SYMBOL, "FY26")
    path.write_bytes(path.read_bytes() + b"\n%changed\n")      # a different report now
    assert screener_pnl.load(SYMBOL, "FY26", [path]) is None
    validate.validate_report(conn, SYMBOL, "FY26")
    assert len(calls) == 2


def test_screener_without_the_year_keeps_the_hold(cfg, conn, report, monkeypatch):
    def none(symbol, fy):
        raise screener_pnl.ScreenerPnlError("consolidated: no 'Mar 2026' Sales figure")
    monkeypatch.setattr(screener_pnl, "fetch", none)
    result = validate.validate_report(conn, SYMBOL, "FY26")
    assert [f.code for f in result.failures] == ["no_financials"]
    assert "Screener: consolidated: no 'Mar 2026' Sales figure" in result.detail()


def test_without_ocr_screener_is_not_tried(cfg, conn, report, monkeypatch):
    path, calls = report
    monkeypatch.setattr(ocr, "available", lambda: False)
    result = validate.validate_report(conn, SYMBOL, "FY26")
    assert not result.ok and calls == []
    assert "OCR did not run" in result.detail()


def test_other_failed_checks_stay_on_hold(cfg, conn, report):
    path, calls = report
    cfg.validate.min_pages_main = 60                            # pages_too_few
    result = validate.validate_report(conn, SYMBOL, "FY26")
    assert "pages_too_few" in [f.code for f in result.failures] and calls == []


# ------------------------------------------------------------------ importer
def _import(cfg, conn, report, extract_first=True, **top):
    if extract_first:
        holds.check_and_extract(conn, SYMBOL, "FY26")
    folder = cfg.paths.data / SYMBOL
    pages = folder / "pages_FY26.txt"
    page_no = min(extract.pages_included(pages), default=1)
    data = {"symbol": SYMBOL, "fiscal_year": "FY26", "total_revenue_source": "screener",
            "total_revenue_cr": 408.0, "total_revenue_page": None,
            "total_revenue_prev_cr": 379.0, "total_revenue_prev_page": None,
            "businesses": [{"business_name": "Pumps", "is_main_business": True,
                            "evidence_page": page_no, "confidence": 0.9,
                            "path": [{"level": 1, "name": "Capital Goods", "new": True,
                                      "closest": [], "why_not_closest": "empty tree"}],
                            "revenue_cr": None, "revenue_page": None,
                            "revenue_prev_cr": None, "revenue_prev_page": None,
                            "revenue_prev_note": "not printed"}]}
    data.update(top)
    path = folder / "businesses_FY26.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return importer.import_file(conn, path)


def test_importer_accepts_the_copied_screener_total(cfg, conn, report):
    r = _import(cfg, conn, report)
    assert r.status != "failed", r.error
    rows = {x["fiscal_year"]: dict(x) for x in conn.execute("SELECT * FROM company_financials")}
    assert rows["FY26"]["total_revenue_cr"] == 408.0 and rows["FY25"]["total_revenue_cr"] == 379.0
    assert {x["revenue_source"] for x in rows.values()} == {"screener"}
    assert rows["FY26"]["page"] is None and rows["FY26"]["basis"] == "consolidated"


def test_importer_refuses_a_total_that_is_not_screeners(cfg, conn, report):
    r = _import(cfg, conn, report, total_revenue_cr=500.0)
    assert r.status == "failed" and "does not match Screener" in r.error


def test_importer_refuses_screener_when_the_report_has_a_pnl(cfg, conn, report):
    holds.check_and_extract(conn, SYMBOL, "FY26")
    pages = cfg.paths.data / SYMBOL / "pages_FY26.txt"
    text = pages.read_text(encoding="utf-8").replace("# TOTAL_REVENUE_SOURCE: screener", "")
    pages.write_text(text, encoding="utf-8")
    r = _import(cfg, conn, report, extract_first=False)
    assert r.status == "failed" and "does not say the report has no P&L" in r.error
