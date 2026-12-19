"""Create db/demo.db with clearly fictional data for UI development.

    python scripts/seed_demo.py
    STOCKSECTORS_DB=db/demo.db streamlit run app.py      (macOS/Linux)
    set STOCKSECTORS_DB=db/demo.db && streamlit run app.py   (Windows cmd)

All revenue figures below are invented demo numbers, not real company data.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stocksectors import companies, db, shares, taxonomy  # noqa: E402
from stocksectors.config import get_config  # noqa: E402

SYMBOLS = ["INDOFARM", "ACE", "ESCORTS", "BAJFINANCE", "CHOLAFIN", "ARVIND", "VTL"]

# business -> (node key or None for Unclassified, proposal key or None, FY26 rev, FY25 rev, FY24 rev)
LINKS = {
    "INDOFARM": [("Cranes", "cranes", None, 230.0, 200.0, 185.0),
                 ("Tractors", "tractors", None, 140.0, 150.0, 140.0),
                 ("Equipment Finance", "equip", None, 22.0, 18.0, 15.0)],
    "ACE": [("Mobile Cranes", "cranes", None, 2200.0, 1950.0, 1700.0),
            ("Tractors", "tractors", None, 190.0, 180.0, 170.0)],
    "ESCORTS": [("Agri Machinery", "tractors", None, 7800.0, 7400.0, 7000.0),
                ("Construction Equipment", "cranes", None, 1900.0, 1700.0, 1500.0)],
    "BAJFINANCE": [("Auto Loans", "newcar", None, 9000.0, 8000.0, 7000.0),
                   ("Equipment Loans", "equip", None, 6000.0, 5200.0, 4600.0),
                   ("Two-Wheeler Loans", "finance", "twowheeler", 15000.0, 13500.0, 12000.0)],
    "CHOLAFIN": [("Vehicle Finance", "equip", None, 12000.0, 9000.0, 8000.0),
                 ("Car Loans", "newcar", None, 3000.0, 4200.0, 3900.0)],
    "ARVIND": [("Fabrics", None, "textiles", 5200.0, 5000.0, 4800.0),
               ("Engineered Materials", "transport", None, 900.0, 800.0, 700.0)],
    "VTL": [("Yarn", None, "cottonyarn", 6100.0, 5800.0, 5600.0)],
}

STAGES = {
    ("INDOFARM", "FY26"): "imported", ("INDOFARM", "FY25"): "imported",
    ("BAJFINANCE", "FY26"): "imported", ("BAJFINANCE", "FY25"): "ai_done",
    ("CHOLAFIN", "FY26"): "imported", ("CHOLAFIN", "FY25"): "import_failed",
    ("ACE", "FY26"): "imported", ("ACE", "FY25"): "pending",
    ("ESCORTS", "FY26"): "extracted", ("ESCORTS", "FY25"): "downloaded",
    ("ARVIND", "FY26"): "imported", ("ARVIND", "FY25"): "needs_ocr",
    ("VTL", "FY26"): "queued_ai", ("VTL", "FY25"): "not_filed",
}
MESSAGES = {
    ("INDOFARM", "FY26"): "ALERT: Primary sector changed: Automobiles (FY25) -> Capital Goods (FY26) [demo]",
    ("CHOLAFIN", "FY26"): "ALERT: NBFC > Finance > Equipment / Vehicle Finance share moved 68.2% -> 80.0% (FY25 to FY26) [demo]",
    ("CHOLAFIN", "FY25"): "schema: businesses/0: 'path' is a required property [demo]",
    ("ARVIND", "FY25"): "Scanned PDF (no text layer); OCR is out of scope for v1",
}


def node(conn, parent: int | None, name: str, level: int, desc: str) -> int:
    return conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level, description) "
                        "VALUES (?,?,?,?)", (parent, name, level, desc)).lastrowid


def proposal(conn, company: int, name: str, level: int, desc: str, reason: str, page: int,
             parent_node: int | None = None, parent_prop: int | None = None) -> int:
    closest = taxonomy.closest_matches(conn, name, level, 3)
    return conn.execute(
        "INSERT INTO proposals (company_id, fiscal_year, proposed_name, parent_node_id, "
        "parent_proposal_id, proposed_level, description, reason, evidence_page, closest_matches) "
        "VALUES (?, 'FY26', ?, ?, ?, ?, ?, ?, ?, ?)",
        (company, name, parent_node, parent_prop, level, desc, reason, page,
         json.dumps(closest))).lastrowid


def seed(path: Path) -> Path:
    """Build the demo database at path (replaces an existing file)."""
    if path.exists():
        path.unlink()
    conn = db.connect(path)
    unclassified = db.ensure_unclassified(conn)
    companies.load_companies(conn, get_config().paths.equity_list, set(SYMBOLS))
    cid = {s: db.company_by_symbol(conn, s)["id"] for s in SYMBOLS}
    for s in ("INDOFARM", "BAJFINANCE"):
        companies.set_watchlist(conn, cid[s], True)

    autos = node(conn, None, "Automobiles", 1, "Vehicles and vehicle-like machinery")
    transport = node(conn, autos, "Transport manufacturing", 2, "Makers of vehicles and machines")
    n = {"transport": transport,
         "cranes": node(conn, transport, "Cranes", 3, "Mobile and pick and carry cranes"),
         "tractors": node(conn, transport, "Tractors", 3, "Farm tractors")}
    nbfc = node(conn, None, "NBFC", 1, "Non-banking finance companies")
    n["finance"] = node(conn, nbfc, "Finance", 2, "Lending businesses")
    n["newcar"] = node(conn, n["finance"], "New Car Finance", 3, "Loans for new cars")
    n["equip"] = node(conn, n["finance"], "Equipment / Vehicle Finance", 3,
                      "Loans for commercial vehicles and equipment")
    conn.execute("INSERT INTO node_aliases (node_id, alias) VALUES (?, 'Auto'), (?, 'Vehicles')",
                 (autos, autos))
    conn.commit()

    p = {"twowheeler": proposal(conn, cid["BAJFINANCE"], "Two-Wheeler Finance", 3,
                                "Loans for two-wheelers", "Company reports a two-wheeler loan book",
                                87, parent_node=n["finance"]),
         "textiles": proposal(conn, cid["ARVIND"], "Textiles", 1, "Fibres, yarn, fabrics, garments",
                              "Largest segment is textiles", 42)}
    p["spinning"] = proposal(conn, cid["VTL"], "Spinning", 2, "Yarn spinning mills",
                             "Company runs spinning mills", 15, parent_prop=p["textiles"])
    p["cottonyarn"] = proposal(conn, cid["VTL"], "Cotton Yarn", 3, "Cotton and blended yarn",
                               "Yarn is the main product", 16, parent_prop=p["spinning"])

    for sym, rows in LINKS.items():
        for fy, idx, prev_idx in (("FY26", 3, 4), ("FY25", 4, 5)):
            revs = [r[idx] for r in rows]
            share_list = shares.compute_shares(revs, None)
            roles = shares.assign_roles(share_list)
            for r, share, role in zip(rows, share_list, roles):
                name, nkey, pkey = r[0], r[1], r[2]
                node_id = n[nkey] if nkey else unclassified
                conn.execute(
                    "INSERT INTO company_links (company_id, fiscal_year, business_name, description,"
                    " node_id, proposal_id, revenue_cr, revenue_prev_cr, growth_pct, revenue_share,"
                    " role, revenue_source, evidence_page, confidence) VALUES "
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (cid[sym], fy, name, f"{name} (demo)", node_id, p[pkey] if pkey else None,
                     r[idx], r[prev_idx], shares.growth_pct(r[idx], r[prev_idx]), share, role,
                     "annual_report", 12, 0.85))
            total = sum(revs)
            prev_total = sum(r[prev_idx] for r in rows)
            prev_fy = "FY25" if fy == "FY26" else "FY24"
            conn.execute("INSERT INTO company_financials VALUES (?,?,?,?,?,?,?)",
                         (cid[sym], fy, fy, "consolidated", total, 112, "annual_report"))
            conn.execute("INSERT INTO company_financials VALUES (?,?,?,?,?,?,?)",
                         (cid[sym], prev_fy, fy, "consolidated", prev_total, 112, "annual_report"))

    for (sym, fy), stage in STAGES.items():
        conn.execute("INSERT INTO pipeline_status (company_id, fiscal_year, report_path, stage, "
                     "message, updated_at) VALUES (?,?,?,?,?,?)",
                     (cid[sym], fy, f"data/{sym}/annual_report_{fy}.pdf", stage,
                      MESSAGES.get((sym, fy)), f"2026-12-{10 + len(sym) % 6:02d} 10:{len(sym):02d}:00"))
    conn.execute("INSERT INTO notes (company_id, body, created_at) VALUES (?, ?, ?)",
                 (cid["INDOFARM"], "Demo note: tower crane plant starts FY27.", "2026-12-12 09:00:00"))
    conn.execute("INSERT INTO notes (company_id, body, created_at) VALUES (?, ?, ?)",
                 (cid["BAJFINANCE"], "Demo note: watch two-wheeler loan growth.", "2026-12-13 09:00:00"))
    conn.commit()
    conn.close()
    return path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", default=str(ROOT / "db" / "demo.db"))
    path = seed(Path(parser.parse_args().path))
    print(f"Demo database written to {path} ({len(SYMBOLS)} fictional-data companies).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
