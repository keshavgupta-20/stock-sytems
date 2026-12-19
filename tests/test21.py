"""test21: extraction accuracy on 21 real FY2025-26 annual reports.

Run:  pytest tests/test21.py -v            (a file passed by name is collected
                                            even though it is not called test_*.py)

PDFs: put each report at data/test21/<SYMBOL>.pdf (or set TEST21_DIR). Missing
PDFs are skipped, not failed. Drive file ids are listed in DRIVE_FILES so the
owner can match the downloaded files to symbols.

What is checked, per company (all pages are 1-based PDF page numbers):
  1. test_key_pages_chosen      plan_pages() keeps the consolidated P&L, the segment
                                note and the revenue note (the pages holding the answers).
  2. test_key_figures_in_text   every answer figure appears in the chosen pages' text.
  3. test_segment_table_read    page_text_for_ai() keeps the segment-revenue table
                                intact: all FY26 business figures on one row in column
                                order (column-style tables) or each on the row of its
                                own label (row-style tables).
  4. test_revenue_resolved      stocksectors.revenue.resolve_business_revenue() returns
                                each business's revenue for FY26 and FY25 and they add
                                up to the printed total (skipped until that module exists).
  5. test_answer_keys_add_up    the keys themselves are consistent (no PDF needed).

Answer keys were built by reading every report in full and checked by code: business
figures add up to the printed total and each figure appears on its source page.
Values are as printed, in the report's own unit; UNIT converts to Rs crore.
"""
from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path

import pytest

UNIT = {"lakh": 0.01, "crore": 1, "million": 0.1, "thousand": 0.0001, "rupee": 1e-7}

# Fields:
#   unit        unit the figures are printed in
#   total       (FY26, FY25) consolidated revenue from operations (bank: total income)
#   seg_total   (FY26, FY25) when the segment table adds up to something else (total income)
#   biz         {business: (FY26, FY25)} as printed; None = not disclosed
#   pl_page / seg_page / rev_page / mdna_page   source pages
#   style       'column' (businesses are columns) or 'row' (one business per row)
#   labels      first words of each business row label, for row-style tables
#   image_pages pages whose figures exist only as an image (OCR needed; not tested for text)
KEYS: dict[str, dict] = {
    "ADFFOODS": dict(unit="lakh", pl_page=230, seg_page=269, style="column",
        total=(68323.17, 58958.15),
        biz={"Process and Preserved Foods": (58086.19, 50504.12), "Distribution Business": (10236.98, 8454.03)},
        traps=["year labels are rows (2025-26 / 2024-25), not columns"]),
    "ADVAIT": dict(unit="lakh", pl_page=288, seg_page=331, style="row",
        labels=["Power Transmission", "New & Renewable"],
        total=(71452.44, 39766.29), seg_total=(72724.76, 40461.84),
        biz={"Power Transmission Service": (45915.97, 30163.34), "New & Renewable Energy": (26808.80, 10298.51)},
        traps=["segment revenue = total income (incl. other income)", "FY25 restated; restatement table p338 looks like a P&L"]),
    "ASTRAMICRO": dict(unit="lakh", pl_page=282, seg_page=326, rev_page=315, single_segment=True,
        total=(116280.16, 105117.92),
        biz={"RF & Microwave defence/space electronics": (116280.16, 105117.92)},
        traps=["segment note is geographic only"]),
    "EVERVIE": dict(unit="lakh", pl_page=158, seg_page=222, style="row",
        labels=["Real Estate", "Health Care"],
        total=(8971.09, 2720.33),
        biz={"Real Estate": (3292.29, 1690.24), "Health Care Services": (5678.80, 1030.09)},
        traps=["renamed from PVP Ventures", "segment table headed 'As at'"]),
    "FCL": dict(unit="lakh", pl_page=220, rev_page=243, single_segment=True,
        total=(77222.56, 53333.28),
        biz={"Speciality chemicals": (77222.56, 53333.28)},
        image_pages=list(range(2, 32)),
        traps=["corporate overview pp2-31 is images only", "standalone revenue fell while consolidated rose"]),
    "GMDCLTD": dict(unit="crore", pl_page=284, seg_page=328, style="column",
        total=(2653.38, 2850.84),
        biz={"Mining": (2437.66, 2690.56), "Power": (215.72, 160.28)},
        traps=["header words extracted out of order", "fi ligature dropped: 'identied'"]),
    "NIYOGIN": dict(unit="lakh", pl_page=153, seg_page=192, style="column",
        total=(28693.09, 30397.84), seg_total=(32081.46, 30901.86),
        biz={"Financing related activities": (15578.13, 14352.76), "Technology related activities": (16503.33, 16549.10)},
        traps=["segment revenue = total income", "'16,549.10 30,901.86' merged into one cell"]),
    "OSELDEVICE": dict(unit="lakh", pl_page=140, rev_page=160, mdna_page=90,
        total=(29266.81, 18646.87),
        biz={"Hearing Aids (MedTech)": (12290.0, None), "LED Displays & Digital Signage": (12000.0, None),
             "Mobile Handsets (Philips licence)": (4980.0, None)},
        image_pages=[7, 90], approximate=True,
        traps=["business split only in an image table (MD&A p90)", "OCR reads 'Rs 49.8' as '249.8'"]),
    "PAISALO": dict(unit="lakh", pl_page=144, single_segment=True,
        total=(94369.76, 77110.66),
        biz={"NBFC lending": (94369.76, 77110.66)},
        traps=["all pages are 2-page spreads", "no segment note"]),
    "PATELENG": dict(unit="million", pl_page=71, seg_page=94, style="column",
        total=(51027.42, 50933.59),
        biz={"EPC": (50984.53, 50371.86), "Real estate": (42.89, 561.73)},
        traps=["Rs million", "P&L on the right half of a spread next to the balance sheet"]),
    "RELIANCE": dict(unit="crore", pl_page=140, seg_page=168, style="column",
        total=(1075675, 980136), seg_total=(1175919, 1071174),
        biz={"O2C": (658991, 625928), "Oil and Gas": (19008, 19957), "Retail": (365820, 326872),
             "Digital Services": (59777, 50318), "Others": (72323, 48099)},
        traps=["use External Turnover row", "FY25 printed 625,928 (international grouping)"]),
    "RENUKA": dict(unit="million", pl_page=194, seg_page=279, style="column",
        total=(91689.27, 109142.70),
        biz={"Sugar - Milling": (18169.81, 21571.13), "Sugar - Refinery": (61022.51, 74912.02), "Trading": (2057.93, 810.28),
             "Co-Generation": (782.30, 773.45), "Distillery": (9232.80, 10094.01), "Engineering": (260.76, 764.80),
             "Other": (163.16, 217.01)},
        traps=["page printed sideways", "segment and year interleaved: 20 number columns"]),
    "RIRPOWER": dict(unit="lakh", pl_page=126, rev_page=146, single_segment=True, style="row",
        labels=["Semiconductor", "Power Rectifier", "Others", "Sale of Traded"],
        total=(9087.42, 8620.63),
        biz={"Semiconductor devices": (4008.07, 3914.21), "Power rectifier assemblies": (2644.18, 2499.48),
             "Other manufactured goods": (1892.92, 1602.80), "Traded goods": (542.26, 604.14)},
        traps=["product split only in the revenue note"]),
    "RTNPOWER": dict(unit="crore", pl_page=123, rev_page=152, single_segment=True,
        total=(2991.36, 3283.83),
        biz={"Thermal power generation": (2991.36, 3283.83)},
        traps=["P&L has no title and no 'Total income'", "revenue note header says 2025/2024",
               "consolidated pp123/152 = standalone pp199/230 (same figures)",
               "standalone note p230 mis-adds 2,991.96 vs 2,991.36"]),
    "SHUKRAPHAR": dict(unit="lakh", pl_page=141, rev_page=155, single_segment=True, style="row",
        labels=["-Product", "Sale of services", "Commission"],
        total=(5670.61, 3258.73),
        biz={"Products": (3973.63, 1031.26), "Services": (387.27, 335.27), "Commission income": (1309.72, 1892.20)},
        traps=["page 1 is a digital-signature block"]),
    "SMSPHARMA": dict(unit="lakh", pl_page=182, rev_page=218, single_segment=True,
        total=(88687.10, 78274.81),
        biz={"APIs and intermediates": (88687.10, 78274.81)},
        traps=["domestic/export split is geography, not business"]),
    "SOUTHBANK": dict(unit="crore", pl_page=468, seg_page=500, style="column", bank=True,
        total=(11855.27, 11226.29),
        biz={"Treasury": (2596.37, 2204.18), "Corporate/Wholesale Banking": (3442.33, 3646.52),
             "Retail Banking": (5340.06, 4883.01), "Other Banking Operations": (476.51, 492.58)},
        children={"Retail Banking": {"Digital Banking": (853.04, 843.03), "Other Retail Banking": (4487.02, 4039.98)}},
        traps=["page printed sideways", "P&L in Rs thousands, segment note in Rs crore",
               "retail sub-split on the next page (p501)"]),
    "SUTLEJTEX": dict(unit="crore", pl_page=244, seg_page=294, style="column",
        total=(2575.49, 2676.76),
        biz={"Yarn": (2396.60, 2481.76), "Home Textiles": (178.89, 195.00)},
        traps=["blank inter-segment cell", "FY25 table on p295"]),
    "TARIL": dict(unit="crore", pl_page=218, rev_page=248, single_segment=True,
        total=(2508.80, 2019.39),
        biz={"Transformers and reactors": (2508.80, 2019.39)},
        traps=["1,956 broken ligatures", "MD&A quotes standalone 2,395.49"]),
    "YATHARTH": dict(unit="million", pl_page=216, rev_page=251, single_segment=True,
        total=(12071.72, 8856.21),
        biz={"Hospitals": (12071.72, 8856.21)},
        traps=["INR millions, not lakhs"]),
    "ZTECH": dict(unit="rupee", seg_page=80, style="column", standalone_only=True,
        total=(1557935184, 943990372),
        biz={"Theme parks": (1126138183, 733841796), "Other (engineering + chemical recovery)": (431797001, 210148576)},
        traps=["AS-17 SME", "plain rupees, no unit printed", "MD&A names 3 businesses, note 2"]),
}

# Drive file ids of the reviewed PDFs (owner's folder), to match downloads to symbols.
DRIVE_FILES = {
    "ADFFOODS": "1JD4dLXFRTdki4EZa3KHF4PHntH1sgJY6", "ADVAIT": "1YWd4h_JCiUREfTf9GOHrDjAn6JLFsq5H",
    "ASTRAMICRO": "1J95AxJ9y8RNEufcymQcSZxgD8mtoTreb", "EVERVIE": "1YvAhZUtKaJPtZ8UnXlCvC8zHvKhCd6lL",
    "FCL": "1-bx3lrXgFpwD1sIe9CZfp7kv9w42pNBZ", "GMDCLTD": "13rhspfh2Bup7qjTj3ssEeW_78zhL5uoN",
    "NIYOGIN": "1-U-xqxeggcCK7bpLbl2tk98mXzmwkxWn", "OSELDEVICE": "1EzhMWXlG2K51wModoOszKqKBsy9hug48",
    "PAISALO": "1TRcy1ZaeB3BdxXwEpjnKiXIsq0SLgVE0", "PATELENG": "1NUOC5vWKZd3LcBvMsSlVx_cAXHUXOEWi",
    "RELIANCE": "1tjt84QVsQp46RAoU9XY36T_QSjsHh_OZ", "RENUKA": "1IlxO8FePKP9vy7hEYDxTxU1k6Yq0_uEe",
    "RIRPOWER": "1eIL1XiS9QbnF9XK1mSI1hHud6d-d4Xx0", "RTNPOWER": "1g_bHD9sFJJ6VDveRbSMX508l7e6Y66Yi",
    "SHUKRAPHAR": "1NHVnuQ4NR89jKyHVpJALNmbWL36afGLj", "SMSPHARMA": "1Qk2jJerpAW8gZXvbowPc6XtvWoiTdfvx",
    "SOUTHBANK": "1bY0g4LRnCt8y23lPeBR7JJi6j0cLvjJR", "SUTLEJTEX": "1KZF4fjIE2qdHqXa61xjjgVm_m817wsnN",
    "TARIL": "1Dn9C9VXN0T2PsTVwp4Xvr8quO2pjBH8y", "YATHARTH": "19ToWfBlOcTFSGy3C_MRJd6QwNSeFG9UY",
    "ZTECH": "14C_k3yBAaY6ha0WBgDDporgNr-5h3p51",
}

MAX_PAGES, MAX_TOKENS = 25, 15000
PDF_DIR = Path(os.environ.get("TEST21_DIR", "data/test21"))
SYMBOLS = sorted(KEYS)


# ------------------------------------------------------------------ helpers
def number_forms(x: float) -> set[str]:
    """Ways a figure can be printed: 1,16,280.16 (Indian), 116,280.16, and without decimals."""
    s = f"{abs(x):,.2f}"
    ip, dp = s.split(".")
    digits = ip.replace(",", "")
    ind = digits if len(digits) <= 3 else re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", digits[:-3]) + "," + digits[-3:]
    forms = {f"{ind}.{dp}", f"{ip}.{dp}"}
    if x == int(x):
        forms |= {ind, ip}
    return forms


def has_number(x: float, text: str) -> bool:
    return any(re.search(r"(?<![\d,.])" + re.escape(f) + r"(?!\d)", text) for f in number_forms(x))


def first_pos(x: float, text: str) -> int | None:
    pos = [m.start() for f in number_forms(x) for m in re.finditer(r"(?<![\d,.])" + re.escape(f) + r"(?!\d)", text)]
    return min(pos) if pos else None


def key_pages(k: dict) -> list[int]:
    pages = [k[f] for f in ("pl_page", "seg_page", "rev_page", "mdna_page") if k.get(f)]
    return [p for p in pages if p not in k.get("image_pages", [])]


def pdf_path(symbol: str) -> Path:
    p = PDF_DIR / f"{symbol}.pdf"
    if not p.exists():
        pytest.skip(f"{p} not found (download the report from Drive id {DRIVE_FILES[symbol]})")
    return p


@lru_cache(maxsize=32)
def ai_texts(symbol: str) -> tuple[str, ...]:
    """page_text_for_ai() of every page, cached per report."""
    import pymupdf
    from stocksectors import extract
    with pymupdf.open(str(pdf_path(symbol))) as doc:
        return tuple(extract.page_text_for_ai(page) for page in doc)


# ------------------------------------------------------------------ tests
@pytest.mark.parametrize("symbol", SYMBOLS)
def test_answer_keys_add_up(symbol):
    k = KEYS[symbol]
    target = k.get("seg_total", k["total"])
    for y in (0, 1):
        vals = [v[y] for v in k["biz"].values()]
        if None in vals:
            continue
        tol = 0.01 * target[y] if k.get("approximate") else max(0.05, abs(target[y]) * 1e-4)
        assert abs(sum(vals) - target[y]) <= tol, f"FY{26 - y}: businesses add to {sum(vals)}, total {target[y]}"


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_key_pages_chosen(symbol):
    from stocksectors import extract
    plan = extract.plan_pages(list(ai_texts(symbol)), MAX_PAGES, MAX_TOKENS)
    chosen = {i + 1 for i in plan.chosen}
    missing = [p for p in key_pages(KEYS[symbol]) if p not in chosen]
    assert not missing, f"key pages not chosen: {missing}; chosen: {sorted(chosen)}"


@pytest.mark.parametrize("symbol", SYMBOLS)
def test_key_figures_in_text(symbol):
    from stocksectors import extract
    k = KEYS[symbol]
    plan = extract.plan_pages(list(ai_texts(symbol)), MAX_PAGES, MAX_TOKENS)
    text = "\n".join(plan.texts[i] for i in plan.chosen)
    figures = list(k["total"])
    if not k.get("image_pages") or k.get("seg_page"):
        figures += [v for pair in k["biz"].values() for v in pair if v is not None and not k.get("approximate")]
    missing = [f for f in figures if not has_number(f, text)]
    assert not missing, f"figures missing from the pages file: {missing}"


SEGMENT_CASES = [s for s in SYMBOLS if KEYS[s].get("style") and
                 not (KEYS[s].get("single_segment") and KEYS[s].get("style") != "row")]


@pytest.mark.parametrize("symbol", SEGMENT_CASES)
def test_segment_table_read(symbol):
    k = KEYS[symbol]
    page = k.get("seg_page") or k.get("rev_page")
    texts = ai_texts(symbol)
    lines = (texts[page - 1] + "\n" + (texts[page] if page < len(texts) else "")).split("\n")
    fy26 = [v[0] for v in k["biz"].values()]
    if k["style"] == "column":
        def in_order(line):
            pos = 0
            for v in fy26:
                p = first_pos(v, line[pos:])
                if p is None:
                    return False
                pos += p + 1
            return True
        assert any(in_order(l) for l in lines), \
            f"no single row holds all FY26 business figures {fy26} in order (table broken by layout)"
    else:
        for label, v in zip(k["labels"], fy26):
            assert any(label.split()[0] in l and has_number(v, l) for l in lines), \
                f"'{label}' and {v} are not on the same row"


@pytest.mark.parametrize("symbol", [s for s in SYMBOLS if KEYS[s].get("seg_page") and not KEYS[s].get("single_segment")])
@pytest.mark.parametrize("year", [0, 1], ids=["FY26", "FY25"])
def test_revenue_resolved(symbol, year):
    revenue = pytest.importorskip("stocksectors.revenue",
                                  reason="stocksectors/revenue.py (resolve_business_revenue) not built yet")
    k = KEYS[symbol]
    texts = ai_texts(symbol)
    p = k["seg_page"]
    pages = [texts[p - 1], texts[p] if p < len(texts) else ""]
    totals = [k["total"][year]] + ([k["seg_total"][year]] if "seg_total" in k else [])
    got = revenue.resolve_business_revenue(pages, totals)
    assert got is not None, "no segment row adds up to the printed total"
    want = sorted(round(v[year], 2) for v in k["biz"].values() if v[year])
    assert sorted(round(x, 2) for x in got.values if x) == want
