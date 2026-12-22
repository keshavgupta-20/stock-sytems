"""Module 9: revenue (not profit) for three years and year-on-year growth."""
from __future__ import annotations

import sqlite3

from . import db
from .config import fy_shift, get_config
from .shares import growth_pct


def _years() -> list[str]:
    """Report years plus the comparative year before the oldest, oldest first: FY24..FY26."""
    years = sorted(get_config().years)
    return [fy_shift(years[0], -1)] + years


def _financials(conn: sqlite3.Connection, company_id: int) -> dict[tuple[str, str], float]:
    """{(fiscal_year, source_report_fy): revenue}."""
    return {(r["fiscal_year"], r["source_report_fy"]): r["total_revenue_cr"] for r in conn.execute(
        "SELECT fiscal_year, source_report_fy, total_revenue_cr FROM company_financials "
        "WHERE company_id = ?", (company_id,))}


def revenue_series(conn: sqlite3.Connection, company_id: int) -> dict[str, float | None]:
    """{'FY24': ..., 'FY25': ..., 'FY26': ...}; each year's value from its own report,
    falling back to the next year's comparative."""
    fin = _financials(conn, company_id)
    return {y: fin.get((y, y), fin.get((y, fy_shift(y, 1)))) for y in _years()}


def revenue_sources(conn: sqlite3.Connection, company_id: int) -> dict[str, dict]:
    """Per year: value, source report and page (for captions in the UI)."""
    rows = {(r["fiscal_year"], r["source_report_fy"]): r for r in conn.execute(
        "SELECT * FROM company_financials WHERE company_id = ?", (company_id,))}
    out = {}
    for y in _years():
        r = rows.get((y, y)) or rows.get((y, fy_shift(y, 1)))
        out[y] = ({"value": r["total_revenue_cr"], "source_report_fy": r["source_report_fy"],
                   "page": r["page"], "source": r["revenue_source"], "basis": r["basis"]}
                  if r else {"value": None, "source_report_fy": None, "page": None,
                             "source": None, "basis": None})
    return out


def company_growth_detail(conn: sqlite3.Connection, company_id: int) -> dict[str, dict]:
    """{'FY26': {'growth': 9.0, 'mixed_source': False}, ...} using same-report pairs."""
    fin = _financials(conn, company_id)
    out = {}
    for y in _years()[1:]:
        prev_y = fy_shift(y, -1)
        cur = fin.get((y, y))
        prev, mixed = fin.get((prev_y, y)), False
        if cur is None:
            cur, prev = fin.get((y, fy_shift(y, 1))), fin.get((prev_y, fy_shift(y, 1)))
        if prev is None:
            prev, mixed = fin.get((prev_y, prev_y)), True
        g = growth_pct(cur, prev)
        out[y] = {"growth": g, "mixed_source": mixed and g is not None}
    return out


def company_growth(conn: sqlite3.Connection, company_id: int) -> dict[str, float | None]:
    """{'FY25': 7.0, 'FY26': 9.0} using same-report pairs."""
    return {y: d["growth"] for y, d in company_growth_detail(conn, company_id).items()}


def business_growth(conn: sqlite3.Connection, company_id: int, fiscal_year: str) -> list[dict]:
    """Per business: revenue_prev_cr, revenue_cr, growth_pct (+ mixed_source flag).

    The previous-year figure comes from the same report; if missing, from the previous
    year's own report (same business name), marked mixed_source.
    """
    prev_rows = {r["business_name"].lower(): r["revenue_cr"] for r in conn.execute(
        "SELECT business_name, revenue_cr FROM company_links WHERE company_id = ? AND "
        "fiscal_year = ?", (company_id, fy_shift(fiscal_year, -1)))}
    out = []
    for r in conn.execute("SELECT id, business_name, revenue_cr, revenue_prev_cr FROM "
                          "company_links WHERE company_id = ? AND fiscal_year = ? ORDER BY id",
                          (company_id, fiscal_year)):
        prev, mixed = r["revenue_prev_cr"], False
        if prev is None and prev_rows.get(r["business_name"].lower()) is not None:
            prev, mixed = prev_rows[r["business_name"].lower()], True
        out.append({"link_id": r["id"], "business_name": r["business_name"],
                    "revenue_prev_cr": prev, "revenue_cr": r["revenue_cr"],
                    "growth_pct": growth_pct(r["revenue_cr"], prev), "mixed_source": mixed})
    return out


def node_growth(conn: sqlite3.Connection, node_id: int, fiscal_year: str) -> float | None:
    """Revenue-weighted growth of all businesses in the subtree that have both years:
    sum(current) / sum(previous) - 1, in %."""
    ids = db.subtree_ids(conn, node_id)
    row = conn.execute(
        f"SELECT SUM(revenue_cr) cur, SUM(revenue_prev_cr) prev FROM company_links WHERE "
        f"fiscal_year = ? AND revenue_cr IS NOT NULL AND revenue_prev_cr IS NOT NULL AND "
        f"node_id IN ({','.join('?' * len(ids))})", (fiscal_year, *ids)).fetchone()
    return growth_pct(row["cur"], row["prev"])
