"""Sector report export."""
import io

import pandas as pd

from conftest import add_company, copy_fixture, copy_with_pages
from stocksectors import importer, proposals, report


def _imported(conn, cfg):
    add_company(conn, "INDOFARM")
    r = importer.import_file(conn, copy_with_pages(cfg, "INDOFARM"))
    assert r.status == "imported", r.error
    return conn


def test_pending_paths_and_approved(conn, cfg):
    conn = _imported(conn, cfg)
    biz = report.businesses(conn, "FY26")
    assert set(biz["Status"]) == {"Pending approval"}
    row = biz[biz["Business"] == "Equipment Finance"].iloc[0]
    assert (row["Sector"], row["Sub-sector"], row["Category"]) == \
        ("NBFC", "Finance", "Equipment Finance")
    top = conn.execute("SELECT id FROM proposals WHERE proposed_name = 'NBFC'").fetchone()[0]
    proposals.approve_branch(conn, top)
    row = report.businesses(conn, "FY26").set_index("Business").loc["Equipment Finance"]
    assert row["Status"] == "Approved" and row["Category"] == "Equipment Finance"


def test_excel_has_both_sheets(conn, cfg):
    conn = _imported(conn, cfg)
    sheets = pd.read_excel(io.BytesIO(report.to_excel(conn, "FY26")), sheet_name=None)
    assert set(sheets) == {"Companies", "Businesses", "About"}
    comp = sheets["Companies"]
    assert list(comp["Symbol"]) == ["INDOFARM"]
    assert comp.loc[0, "Businesses"] == len(sheets["Businesses"])


def test_empty_year(conn, cfg):
    assert report.businesses(conn, "FY25").empty
    report.to_excel(conn, "FY25")  # no error on an empty year
