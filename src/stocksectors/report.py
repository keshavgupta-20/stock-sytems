"""Classification report: every company's businesses with sector, sub-sector and category.

Businesses whose node is still waiting for approval show the proposed path, marked
"Pending approval", so the report is useful before the tree is fully approved.
"""
from __future__ import annotations

import io
import sqlite3

import pandas as pd

from . import db

LEVEL_COLS = ["Sector", "Sub-sector", "Category", "Level 4", "Level 5"]


def _path(conn: sqlite3.Connection, node_id: int, proposal_id: int | None,
          unclassified: int, cache: dict) -> tuple[list[str], str]:
    """(names from sector down, status) for one link."""
    key = (node_id, proposal_id)
    if key in cache:
        return cache[key]
    names = [] if node_id == unclassified else db.node_path(conn, node_id)
    pending = []
    pid = proposal_id
    while pid is not None:
        p = conn.execute("SELECT proposed_name, status, parent_proposal_id FROM proposals "
                         "WHERE id = ?", (pid,)).fetchone()
        if p is None or p["status"] != "pending":
            break
        pending.append(p["proposed_name"])
        pid = p["parent_proposal_id"]
    names += list(reversed(pending))
    if pending:
        status = "Pending approval"
    elif not names:
        status = "Unclassified"
    else:
        status = "Approved"
    cache[key] = (names, status)
    return cache[key]


def businesses(conn: sqlite3.Connection, fy: str) -> pd.DataFrame:
    """One row per business link of the fiscal year."""
    unclassified = db.unclassified_id(conn)
    rows = conn.execute("""
        SELECT c.symbol, c.name company, l.fiscal_year, l.business_name, l.description,
               l.node_id, l.proposal_id, l.revenue_cr, l.revenue_prev_cr, l.growth_pct,
               l.revenue_share, l.role, l.evidence_page, l.confidence, l.revenue_source,
               l.is_main, l.revenue_table, l.revenue_basis, l.as_printed, l.unit_printed,
               l.growth_flag, l.flags, l.revenue_prev_note,
               k.coverage_pct, k.flags company_flags, k.revenue_table tables_used,
               f.total_revenue_cr
        FROM company_links l JOIN companies c ON c.id = l.company_id
        LEFT JOIN company_checks k ON k.company_id = l.company_id
             AND k.fiscal_year = l.fiscal_year
        LEFT JOIN company_financials f ON f.company_id = l.company_id
             AND f.fiscal_year = l.fiscal_year AND f.source_report_fy = l.fiscal_year
        WHERE l.fiscal_year = ?
        ORDER BY c.symbol, COALESCE(l.revenue_share, -1) DESC, l.business_name""",
                        (fy,)).fetchall()
    cache: dict = {}
    out = []
    for r in rows:
        names, status = _path(conn, r["node_id"], r["proposal_id"], unclassified, cache)
        levels = (names + [""] * len(LEVEL_COLS))[:len(LEVEL_COLS)]
        out.append({
            "Symbol": r["symbol"], "Company": r["company"], "FY": r["fiscal_year"],
            "Business": r["business_name"],
            **dict(zip(LEVEL_COLS, levels)),
            "Status": status,
            "Revenue (Rs cr)": r["revenue_cr"], "Prev year revenue (Rs cr)": r["revenue_prev_cr"],
            "Growth %": r["growth_pct"], "Growth flag": r["growth_flag"],
            "Share of company revenue %": r["revenue_share"],
            "Role": r["role"], "Main business": bool(r["is_main"]),
            "Flags": (r["flags"] or "").replace(",", "; "),
            "Company total revenue (Rs cr)": r["total_revenue_cr"],
            "Report page": r["evidence_page"], "Revenue table": r["revenue_table"],
            "Revenue basis": r["revenue_basis"], "As printed": r["as_printed"],
            "Unit printed": r["unit_printed"], "Prev year note": r["revenue_prev_note"],
            "Revenue source": r["revenue_source"],
            "Confidence": r["confidence"], "Description": r["description"],
            "_coverage": r["coverage_pct"], "_company_flags": r["company_flags"],
            "_tables": r["tables_used"]})
    df = pd.DataFrame(out)
    if df.empty:
        return pd.DataFrame(columns=["Symbol", "Company", "FY", "Business", *LEVEL_COLS, "Status"])
    # drop level columns no business reaches
    return df.drop(columns=[c for c in LEVEL_COLS[3:] if not df[c].astype(bool).any()])


def _text(v) -> str:
    """Cell value as text: '' for None and NaN (a missing pandas value is NaN, which is
    truthy, so `v or ""` would give 'nan')."""
    return "" if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)


def companies(biz: pd.DataFrame) -> pd.DataFrame:
    """One row per company: main business (the Primary one), coverage, flags and all
    sectors it is in. Companies with flags come first."""
    if biz.empty:
        return pd.DataFrame()
    out = []
    for sym, g in biz.groupby("Symbol", sort=True):
        share = "Share of company revenue %"
        prim = g[g["Role"] == "Primary"]
        if prim.empty:
            prim = g
        top = prim.sort_values(["Main business", share], ascending=[False, False],
                               na_position="last").iloc[0]
        sector_share = g.groupby("Sector")[share].sum(min_count=1).sort_values(ascending=False)
        flags = [f for f in _text(top["_company_flags"]).split(",") if f]
        biz_flags: dict[str, int] = {}
        for fl in g["Flags"]:
            for f in filter(None, (x.strip() for x in _text(fl).split(";"))):
                biz_flags[f] = biz_flags.get(f, 0) + 1
        not_comp = int((g["Growth flag"] == "not_comparable").sum())
        if not_comp:
            biz_flags["growth_not_comparable"] = not_comp
        flags += [f"{k} ({v})" for k, v in sorted(biz_flags.items())]
        out.append({
            "Symbol": sym, "Company": top["Company"], "FY": top["FY"],
            "Main sector": top["Sector"], "Main sub-sector": top["Sub-sector"],
            "Main category": top.get("Category", ""),
            "Main business": top["Business"],
            "Main business share %": top[share] if pd.notna(top[share]) else None,
            "Revenue coverage %": top["_coverage"],
            "Flags": "; ".join(flags),
            "Revenue table used": top["_tables"],
            "All sectors (share %)": "; ".join(
                f"{s} ({v:.0f}%)" if pd.notna(v) else s for s, v in sector_share.items() if s),
            "Businesses": len(g),
            "Businesses pending approval": int((g["Status"] == "Pending approval").sum()),
            "Company total revenue (Rs cr)": top["Company total revenue (Rs cr)"]})
    df = pd.DataFrame(out)
    df["_flagged"] = df["Flags"].astype(bool)
    return (df.sort_values(["_flagged", "Symbol"], ascending=[False, True])
              .drop(columns="_flagged").reset_index(drop=True))


def to_excel(conn: sqlite3.Connection, fy: str) -> bytes:
    """Excel workbook: Companies sheet, Businesses sheet, About sheet."""
    biz = businesses(conn, fy)
    comp = companies(biz)
    biz = biz.drop(columns=[c for c in biz.columns if c.startswith("_")])
    about = pd.DataFrame([
        ("Fiscal year", f"{fy} (year ended 31 March 20{fy[2:]})"),
        ("Businesses sheet", "One row per business line: Sector › Sub-sector › Category"),
        ("Companies sheet", "One row per company: its Primary business, revenue coverage, "
                            "flags and every sector it is in. Flagged companies come first."),
        ("Status", "Approved = in the approved tree; Pending approval = proposed path, not "
                   "yet approved in the Approval queue; Unclassified = no path"),
        ("Revenue", "Rs crore, copied from the annual report page given (empty when not "
                    "printed); external revenue (after inter-segment eliminations)"),
        ("Share %", "Business revenue / company total revenue from operations"),
        ("Revenue coverage %", "Sum of the known shares. Below 50%: incomplete_revenue, and "
                               "the main business is the one the report describes as main"),
        ("incomplete_revenue", "Known figures explain less than 50% of revenue"),
        ("shares_over_100", "Shares add up to more than 102% (overlapping or gross figures)"),
        ("mixed_tables", "Figures of one company come from different tables"),
        ("number_not_on_page", "The figure could not be found on its cited page, or does not "
                               "convert to the crore value"),
        ("prev_missing", "Current revenue known, previous year not"),
        ("growth_not_comparable", "Previous year missing, <= 0, below 5% of current, or "
                                  "growth outside -80%..+200%; growth left empty"),
    ], columns=["Item", "Meaning"])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        comp.to_excel(xw, sheet_name="Companies", index=False)
        biz.to_excel(xw, sheet_name="Businesses", index=False)
        about.to_excel(xw, sheet_name="About", index=False)
        for ws in xw.book.worksheets:
            ws.freeze_panes = "C2"
            for col in ws.columns:
                width = max(len(str(c.value or "")) for c in col[:200])
                ws.column_dimensions[col[0].column_letter].width = min(max(10, width + 2), 60)
    return buf.getvalue()
