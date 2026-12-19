"""Build step 5: import validation, proposals, revenue rules, shares and roles."""
import json

import pytest

from conftest import add_company, copy_fixture, make_indofarm_pdf
from stocksectors import db, extract, importer, shares, taxonomy


@pytest.fixture
def indofarm(conn, cfg):
    """INDOFARM with an extracted pages file and the businesses fixture in place."""
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_indofarm_pdf(cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf")
    extract.extract_company(conn, "INDOFARM", "FY26")
    path = copy_fixture(cfg, "INDOFARM", "businesses_FY26.json")
    return cid, path


def write_json(cfg, symbol, fy, data):
    path = cfg.paths.data / symbol / f"businesses_{fy}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def one_business(symbol, path, **extra):
    b = {"business_name": "Biz", "evidence_page": 1, "confidence": 0.5, "path": path}
    b.update(extra)
    return {"symbol": symbol, "fiscal_year": "FY26", "businesses": [b]}


def test_compute_shares():
    assert shares.compute_shares([225.05, 141.70, 21.36], None) == [58.0, 36.5, 5.5]
    assert shares.compute_shares([50, None], 200) == [25.0, None]
    assert shares.compute_shares([None, None], None) == [None, None]


def test_assign_roles():
    assert shares.assign_roles([58.0, 36.5, 5.5]) == ["Primary", "Secondary", "Minor"]
    assert shares.assign_roles([None, None]) == ["Primary", "Unknown"]
    assert shares.assign_roles([30.0, 20.0, None]) == ["Primary", "Secondary", "Unknown"]


def test_first_import_creates_chained_proposals(conn, indofarm):
    cid, path = indofarm
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    assert r.businesses == 3
    props = conn.execute("SELECT * FROM proposals ORDER BY id").fetchall()
    levels = [p["proposed_level"] for p in props]
    assert levels.count(1) == 2 and levels.count(2) == 3 and levels.count(3) == 3
    capital = [p for p in props if p["proposed_name"] == "Capital Goods"]
    assert len(capital) == 1  # shared parent reused
    links = conn.execute("SELECT * FROM company_links WHERE company_id = ?", (cid,)).fetchall()
    unclassified = db.unclassified_id(conn)
    assert all(l["node_id"] == unclassified for l in links)
    assert all(l["proposal_id"] is not None for l in links)
    by_name = {l["business_name"]: l for l in links}
    assert by_name["Cranes"]["revenue_share"] == 58.0 and by_name["Cranes"]["role"] == "Primary"
    assert by_name["Tractors"]["role"] == "Secondary"
    assert by_name["Equipment Finance"]["role"] == "Minor"
    assert by_name["Cranes"]["growth_pct"] == 13.6
    assert db.get_stage(conn, cid, "FY26")["stage"] == "imported"
    data = taxonomy.export_taxonomy(conn)
    assert len(data["pending_proposals"]) == 8
    assert "Capital Goods > Agricultural Machinery > Tractors" in \
        [p["path"] for p in data["pending_proposals"]]


def test_reimport_replaces_links(conn, indofarm):
    _, path = indofarm
    importer.import_file(conn, path)
    n1 = conn.execute("SELECT COUNT(*) FROM company_links").fetchone()[0]
    p1 = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    importer.import_file(conn, path)
    assert conn.execute("SELECT COUNT(*) FROM company_links").fetchone()[0] == n1 == 3
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == p1


def test_schema_rejects_bad_json(conn, cfg):
    cid = add_company(conn, "BADCO")
    path = write_json(cfg, "BADCO", "FY26", {"symbol": "BADCO", "fiscal_year": "FY26",
                                             "businesses": [{"business_name": "X",
                                                             "evidence_page": 1,
                                                             "confidence": 0.5}]})
    r = importer.import_file(conn, path)
    assert r.status == "failed" and "path" in r.error
    assert db.get_stage(conn, cid, "FY26")["stage"] == "on_hold"  # Module 11 classify hold
    assert conn.execute("SELECT reason FROM holds").fetchone()[0] == "import_rejected"
    gap = one_business("BADCO", [{"level": 1, "name": "A", "new": True},
                                 {"level": 3, "name": "C", "new": True}])
    r = importer.import_file(conn, write_json(cfg, "BADCO", "FY26", gap))
    assert r.status == "failed" and "levels" in r.error
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0


def test_unknown_node_id(conn, cfg):
    add_company(conn, "BADCO")
    data = one_business("BADCO", [{"level": 1, "node_id": 999, "name": "Ghost"}])
    r = importer.import_file(conn, write_json(cfg, "BADCO", "FY26", data))
    assert r.status == "failed" and "999" in r.error


def test_new_then_existing_is_error(conn, cfg):
    add_company(conn, "BADCO")
    nid = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'A',1)").lastrowid
    data = one_business("BADCO", [{"level": 1, "name": "New", "new": True},
                                  {"level": 2, "node_id": nid, "name": "A"}])
    r = importer.import_file(conn, write_json(cfg, "BADCO", "FY26", data))
    assert r.status == "failed"


def test_revenue_page_not_included(conn, indofarm, cfg):
    cid, path = indofarm
    data = json.loads(path.read_text())
    data["businesses"][0]["revenue_page"] = 6   # page 6 is filler, not included
    path.write_text(json.dumps(data))
    r = importer.import_file(conn, path)
    assert r.status == "imported"
    assert any("Cranes" in w and "dropped" in w for w in r.warnings)
    cranes = conn.execute("SELECT * FROM company_links WHERE business_name='Cranes'").fetchone()
    # no revenue and only a new path: no node is created, it waits in Other businesses
    assert cranes["revenue_cr"] is None and cranes["role"] == "Other"
    assert cranes["node_id"] == db.other_id(conn)
    assert "dropped" in db.get_stage(conn, cid, "FY26")["message"]


def test_financials_written(conn, indofarm):
    cid, path = indofarm
    data = json.loads(path.read_text())
    data.update(total_revenue_cr=388.11, total_revenue_page=4,
                total_revenue_prev_cr=348.70, total_revenue_prev_page=4)
    path.write_text(json.dumps(data))
    importer.import_file(conn, path)
    rows = {r["fiscal_year"]: r["total_revenue_cr"] for r in conn.execute(
        "SELECT * FROM company_financials WHERE company_id = ?", (cid,))}
    assert rows == {"FY26": 388.11, "FY25": 348.70}


def test_existing_node_id_path(conn, cfg):
    add_company(conn, "GOODCO")
    a = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'NBFC',1)").lastrowid
    b = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,'Finance',2)", (a,)).lastrowid
    conn.commit()
    data = one_business("GOODCO", [{"level": 1, "node_id": a, "name": "NBFC"},
                                   {"level": 2, "node_id": b, "name": "Lending"}])
    r = importer.import_file(conn, write_json(cfg, "GOODCO", "FY26", data))
    assert r.status == "imported" and r.proposals_created == 0
    assert any("Lending" in w for w in r.warnings)
    link = conn.execute("SELECT * FROM company_links").fetchone()
    assert link["node_id"] == b and link["proposal_id"] is None


def test_files_to_import_skips_done(conn, indofarm):
    _, path = indofarm
    assert importer.files_to_import(conn) == [path]
    importer.import_file(conn, path)
    assert importer.files_to_import(conn) == []
