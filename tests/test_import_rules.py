"""Import rules added in schema v2: roles by coverage, flags, growth, number check,
CLAUDE.md wording and the report's Companies sheet."""
import io
import json

import pandas as pd
import pytest

from conftest import ROOT, add_company
from stocksectors import importer, report, shares

PAGES = {
    10: "Segment information (Rs in lakhs)\nTiles | 4,28,029.00 | 4,17,201.00\n"
        "Others | 55,007.00 | 46,306.00\nTotal | 4,83,036.00",
    11: "Segment revenue (Rs crore)\nThermal | 11,635.93 | 19,739.07\n"
        "Less inter segment | (4,047.29) | (4,040.59)\nRenewables | 15,027.82",
    12: "Divisional revenue (Rs crore) FY26 FY25\nAPI 2,746 2,438\nFDF 1,987 1,582",
}


def setup_company(cfg, conn, symbol="TESTCO"):
    add_company(conn, symbol)
    folder = cfg.paths.data / symbol
    folder.mkdir(parents=True, exist_ok=True)
    head = [f"# SYMBOL: {symbol}", "# COMPANY: Test", "# FISCAL_YEAR: FY26",
            "# SOURCE: x.pdf (total pages: 20)",
            f"# PAGES_INCLUDED: {', '.join(map(str, PAGES))}", ""]
    body = [f"===== PAGE {n} =====\n{t}\n" for n, t in PAGES.items()]
    (folder / "pages_FY26.txt").write_text("\n".join(head + body), encoding="utf-8")


def biz(name, rev=None, page=None, prev=None, **extra):
    b = {"business_name": name, "evidence_page": page or 10, "confidence": 0.9,
         "path": [{"level": 1, "name": f"Sector {name}", "new": True}],
         "revenue_cr": rev, "revenue_page": page if rev is not None else None,
         "revenue_prev_cr": prev, "revenue_prev_page": page if prev is not None else None}
    b.update(extra)
    return b


def run(cfg, conn, businesses, total=None, symbol="TESTCO", **top):
    data = {"symbol": symbol, "fiscal_year": "FY26", "total_revenue_cr": total,
            "total_revenue_page": 10 if total else None, "businesses": businesses, **top}
    path = cfg.paths.data / symbol / "businesses_FY26.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    links = {row["business_name"]: dict(row) for row in conn.execute(
        "SELECT * FROM company_links WHERE fiscal_year = 'FY26'")}
    check = conn.execute("SELECT * FROM company_checks").fetchone()
    return r, links, (check["flags"] or "").split(",") if check else []


# 1. schema ---------------------------------------------------------------
def test_schema_accepts_new_fields(cfg, conn):
    setup_company(cfg, conn)
    b = biz("Tiles", 4280.29, 10, 4172.01, is_main_business=True, revenue_basis="external",
            revenue_table="segment_note", as_printed="4,28,029.00", unit_printed="lakh",
            revenue_prev_note=None)
    run(cfg, conn, [b], total=4280.29,
        checks={"sum_vs_total_pct_diff": 0.0, "brsr_mismatches": [], "unit_issues": []})


def test_schema_rejects_bad_enum(cfg, conn):
    setup_company(cfg, conn)
    path = cfg.paths.data / "TESTCO" / "businesses_FY26.json"
    path.write_text(json.dumps({"symbol": "TESTCO", "fiscal_year": "FY26", "businesses": [
        biz("X", revenue_table="annual_report")]}), encoding="utf-8")
    r = importer.import_file(conn, path)
    assert r.status == "failed" and "revenue_table" in r.error


# 2. roles when coverage < 50% -----------------------------------------------
def test_roles_incomplete_revenue_uses_main_business():
    roles = shares.assign_roles([None, 2.5, 0.3], is_main=[True, False, False])
    assert roles == ["Primary", "Minor", "Minor"]
    # without revenue: Unknown, never Minor or Primary
    assert shares.assign_roles([None, 3.0, None], is_main=[False, True, False]) == \
        ["Unknown", "Primary", "Unknown"]


def test_import_flags_incomplete_revenue(cfg, conn):
    setup_company(cfg, conn)
    _, links, flags = run(cfg, conn, [
        biz("Spirits", is_main_business=True),
        biz("Feed", 150.27, 10, 115.46, as_printed="4,28,029.00", unit_printed="lakh")],
        total=6050.4)
    assert "incomplete_revenue" in flags
    assert links["Spirits"]["role"] == "Primary"
    assert links["Feed"]["role"] == "Minor"


def test_normal_coverage_keeps_largest_share_primary():
    assert shares.assign_roles([58.0, 36.5, 5.5], is_main=[False, False, True]) == \
        ["Primary", "Secondary", "Minor"]


# 3. shares over 100 ---------------------------------------------------------
def test_shares_over_100(cfg, conn):
    setup_company(cfg, conn)
    _, _, flags = run(cfg, conn, [biz("A", 80, 10), biz("B", 21, 10)], total=100)
    assert "shares_over_100" not in flags  # 101% is within the 102% limit
    # 105% does not reconcile: Module 11 puts the company-year on hold, nothing written
    path = cfg.paths.data / "TESTCO" / "businesses_FY26.json"
    path.write_text(json.dumps({"symbol": "TESTCO", "fiscal_year": "FY26",
                                "total_revenue_cr": 100, "total_revenue_page": 10,
                                "businesses": [biz("A", 80, 10), biz("B", 25, 10)]}),
                    encoding="utf-8")
    r = importer.import_file(conn, path)
    assert r.status == "on_hold" and "revenue_not_reconciled" in r.error
    hold = conn.execute("SELECT * FROM holds").fetchone()
    assert hold["step"] == "classify" and hold["status"] == "waiting_owner"
    # with the hold check off, the old behaviour (flag only) remains
    cfg.holds.hold_on_unreconciled = False
    _, _, flags = run(cfg, conn, [biz("A", 80, 10), biz("B", 25, 10)], total=100)
    assert "shares_over_100" in flags


# 4. mixed tables ------------------------------------------------------------
def test_mixed_tables(cfg, conn):
    setup_company(cfg, conn)
    _, _, flags = run(cfg, conn, [biz("A", 60, 10, revenue_table="segment_note"),
                                  biz("B", 40, 10, revenue_table="mdna")], total=100)
    assert "mixed_tables" in flags
    _, _, flags = run(cfg, conn, [biz("A", 60, 10, revenue_table="segment_note"),
                                  biz("B", 40, 10, revenue_table="segment_note")], total=100)
    assert "mixed_tables" not in flags


# 5. growth ------------------------------------------------------------------
@pytest.mark.parametrize("cur, prev, expected", [
    (110, 100, (10.0, None)),
    (100, None, (None, "not_comparable")),      # prev missing
    (100, 0, (None, "not_comparable")),         # prev <= 0
    (782.3, 2.4, (None, "not_comparable")),     # prev < 5% of current (Zydus MedTech)
    (310, 100, (None, "not_comparable")),       # +210%
    (15, 100, (None, "not_comparable")),        # -85%
    (300, 100, (200.0, None)),                  # +200% is the limit
    (None, 100, (None, None)),
])
def test_growth_rules(cur, prev, expected):
    assert shares.growth(cur, prev) == expected


def test_growth_stored_with_flag(cfg, conn):
    setup_company(cfg, conn)
    _, links, _ = run(cfg, conn, [biz("MedTech", 782.3, 10, 2.4)], total=782.3)
    assert links["MedTech"]["growth_pct"] is None
    assert links["MedTech"]["growth_flag"] == "not_comparable"


# 6. prev missing ------------------------------------------------------------
def test_prev_missing(cfg, conn):
    setup_company(cfg, conn)
    r, links, _ = run(cfg, conn, [biz("A", 100, 10, revenue_prev_note="not printed")],
                      total=100)
    assert "prev_missing" in links["A"]["flags"]
    assert any("prev_missing (not printed)" in w for w in r.warnings)


# 7. number check ------------------------------------------------------------
@pytest.mark.parametrize("printed, unit, rev, ok", [
    ("4,28,029.00", "lakh", 4280.29, True),           # lakh, Indian commas
    ("428029", "lakh", 4280.29, True),                # same number without commas
    ("11,635.93 - 4,047.29", "crore", 7588.64, True),  # gross - inter-segment
    ("2,746", "crore", 2746, True),
    ("4,28,029.00", "crore", 4280.29, False),         # wrong unit
    ("4,28,029.00", "lakh", 4310.00, False),          # off by 0.7%
    ("9,999.99", "crore", 9999.99, False),            # not on the page
    (None, "crore", 100.0, False),                    # missing
    ("2,746", None, 2746, False),                     # unit missing
])
def test_verify_printed(printed, unit, rev, ok):
    text = "\n".join(PAGES.values())
    assert (importer.verify_printed(printed, unit, rev, text, 0.5) is None) == ok


def test_number_not_on_page_flag(cfg, conn):
    setup_company(cfg, conn)
    _, links, _ = run(cfg, conn, [
        biz("Good", 4280.29, 10, as_printed="4,28,029.00", unit_printed="lakh"),
        biz("Bad", 550.07, 11, as_printed="55,007.00", unit_printed="lakh")], total=4830.36)
    assert "number_not_on_page" not in (links["Good"]["flags"] or "")
    assert "number_not_on_page" in links["Bad"]["flags"]  # cited page 11, number is on 10


# 8. CLAUDE.md ---------------------------------------------------------------
def test_claude_md_has_rules():
    text = (ROOT / "CLAUDE.md").read_text(encoding="utf-8")
    for phrase in ("EXTERNAL revenue", "segment note > revenue note", "is_main_business",
                   "ALWAYS copy the PREVIOUS-year", "below 90%", "as_printed",
                   "list each part as its own"):
        assert phrase in text, phrase


# 9. Excel Companies sheet ---------------------------------------------------
def test_report_companies_sheet(cfg, conn):
    setup_company(cfg, conn, "FLAGGED")
    run(cfg, conn, [biz("Main", is_main_business=True), biz("Side", 10, 10)], total=1000,
        symbol="FLAGGED")
    setup_company(cfg, conn, "AAACLEAN")
    run(cfg, conn, [biz("Only", 4280.29, 10, 4172.01, as_printed="4,28,029.00",
                        unit_printed="lakh", revenue_table="segment_note", is_main_business=True)],
        total=4280.29, symbol="AAACLEAN")
    comp = pd.read_excel(io.BytesIO(report.to_excel(conn, "FY26")), sheet_name="Companies")
    for col in ("Revenue coverage %", "Flags", "Revenue table used"):
        assert col in comp.columns
    assert list(comp["Symbol"]) == ["FLAGGED", "AAACLEAN"]  # flagged first
    flagged = comp.iloc[0]
    assert "incomplete_revenue" in flagged["Flags"]
    assert flagged["Main business"] == "Main"
    clean = comp.iloc[1]
    assert clean["Revenue coverage %"] == 100.0 and pd.isna(clean["Flags"])
    assert clean["Revenue table used"] == "segment_note"


def test_report_companies_nan_flags_are_not_flags():
    """B13: a missing flag value from pandas is NaN; it must not become the flag 'nan'."""
    row = {"Symbol": "AAACLEAN", "Company": "Clean", "FY": "FY26", "Role": "Primary",
           "Main business": True, "Share of company revenue %": 100.0, "Sector": "S",
           "Sub-sector": "SS", "_company_flags": float("nan"), "Flags": float("nan"),
           "Growth flag": None, "Business": "Only", "_coverage": 100.0,
           "_tables": "segment_note", "Status": "Approved",
           "Company total revenue (Rs cr)": 10.0}
    biz_df = pd.DataFrame([row])
    out = report.companies(biz_df)
    assert out.iloc[0]["Flags"] == ""
