"""Build step 1-2: schema, companies, manifest sync."""
import os
from pathlib import Path

from conftest import ROOT, add_company
from stocksectors import companies, db, pipeline


def test_tables_created(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"schema_version", "companies", "pipeline_status", "taxonomy_nodes", "node_aliases",
            "proposals", "company_links", "company_financials", "notes",
            "segment_facts"} <= names
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.unclassified_id(conn) is not None


def test_load_equity_list(conn):
    csv = ROOT / "EQUITY_L.csv"
    rows = sum(1 for ln in csv.read_text(encoding="utf-8").splitlines()[1:] if ln.strip())
    counts = companies.load_companies(conn, csv)
    total = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    assert total == rows and counts["inserted"] == rows
    row = db.company_by_symbol(conn, "INDOFARM")
    assert row["isin"] == "INE622H01018" and row["listing_date"] == "2025-01-07"
    again = companies.load_companies(conn, ROOT / "EQUITY_L.csv")
    assert again["updated"] == rows
    assert conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0] == rows


def test_node_helpers(conn):
    a = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'NBFC',1)").lastrowid
    b = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?, 'Finance', 2)", (a,)).lastrowid
    conn.execute("INSERT INTO node_aliases (node_id, alias) VALUES (?, 'Lending')", (b,))
    assert db.node_path(conn, b) == ["NBFC", "Finance"]
    assert db.find_node_by_path(conn, ["nbfc", "LENDING"]) == b
    assert set(db.subtree_ids(conn, a)) == {a, b}
    assert [r["name"] for r in db.children(conn, None)] == ["NBFC"]


def test_sync_manifest(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    add_company(conn, "NEWCO")
    (cfg.paths.data / "manifest.csv").write_text(
        "symbol,company,fy,status,url,path,size_mb,broadcast,checked_at,error\n"
        "INDOFARM,Indo,FY26,downloaded,http://x/a.pdf,data\\INDOFARM\\annual_report_FY26.pdf,1,,,\n"
        "NEWCO,New,FY25,not_filed,,,,,,\n", encoding="utf-8")
    counts = pipeline.sync_manifest(conn)
    assert counts["downloaded"] == 1 and counts["not_filed"] == 1
    row = db.get_stage(conn, cid, "FY26")
    assert row["stage"] == "downloaded"
    assert row["report_path"] == "data/INDOFARM/annual_report_FY26.pdf"
    # a later stage is not pushed back by a re-sync
    db.set_stage(conn, cid, "FY26", "extracted")
    pipeline.sync_manifest(conn)
    assert db.get_stage(conn, cid, "FY26")["stage"] == "extracted"
    assert pipeline.nse_url("INDOFARM", "FY26") == "http://x/a.pdf"


def test_laptop_manifest_paths_do_not_reset_imported_reports(conn, cfg):
    """After the move to Linux the manifest still holds the laptop's Windows paths: an
    imported report must stay imported (it used to go back to 'downloaded')."""
    cid = add_company(conn, "ACC")
    db.set_stage(conn, cid, "FY25", "imported", None, "data/ACC/annual_report_FY25.pdf")
    (cfg.paths.data / "manifest.csv").write_text(
        "symbol,fy,status,path,error\n"
        "ACC,FY25,downloaded,E:\\photos\\134backtest\\data\\ACC\\annual_report_FY25.pdf,\n")
    pipeline.sync_manifest(conn)
    assert db.get_stage(conn, cid, "FY25")["stage"] == "imported"


def test_repair_restores_reports_reset_to_downloaded(conn, cfg):
    cid = add_company(conn, "ACC")
    node = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) "
                        "VALUES (NULL, 'Building Materials', 1)").lastrowid
    conn.execute("INSERT INTO company_links (company_id, fiscal_year, node_id, business_name) "
                 "VALUES (?, 'FY25', ?, 'Cement')", (cid, node))
    db.set_stage(conn, cid, "FY25", "downloaded", None, "data/ACC/annual_report_FY25.pdf")
    other = add_company(conn, "NEWCO")                      # really downloaded, never classified
    db.set_stage(conn, other, "FY25", "downloaded", None, "data/NEWCO/annual_report_FY25.pdf")
    assert pipeline.repair_reset_imports(conn) == ["ACC FY25"]
    row = db.get_stage(conn, cid, "FY25")
    assert row["stage"] == "imported" and row["report_deleted_at"]   # the PDF is gone
    assert db.get_stage(conn, other, "FY25")["stage"] == "downloaded"
    assert pipeline.repair_reset_imports(conn) == []                 # once only



def _report(cfg, symbol, fy, pages=True):
    folder = cfg.paths.data / symbol
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"annual_report_{fy}.pdf").write_bytes(b"%PDF-1.4")
    if pages:
        p = folder / f"pages_{fy}.txt"
        p.write_text("x")
        t = (folder / f"annual_report_{fy}.pdf").stat().st_mtime + 60   # written after
        os.utime(p, (t, t))


def _task(conn, cid, fy, created):
    conn.execute("INSERT INTO ocr_tasks (task_id, idempotency_key, company_id, fiscal_year, "
                 "report_fingerprint, source_sha256, source_blob, part_index, mode, language, "
                 "dpi, pages_json, page_count, ocr_profile_version, status, created_at, "
                 "updated_at) VALUES (?, ?, ?, ?, 'f', 's', 'b', 0, 'extract', 'eng', 300, '[]', "
                 "0, 'v', 'published', ?, ?)",
                 (f"t{cid}{fy}", f"k{cid}{fy}", cid, fy, created, created))


def test_repair_resent_reports(conn, cfg):
    """Reports already extracted that were set back and sent to the OCR workers again."""
    resent = add_company(conn, "DELPHIFX")
    _report(cfg, "DELPHIFX", "FY26")
    db.set_stage(conn, resent, "FY26", "ocr_pending", "Waiting for OCR workers", None)
    _task(conn, resent, "FY26", "2099-01-01 00:00:00")          # planned after the pages
    fresh = add_company(conn, "NEWCO")                           # never extracted
    _report(cfg, "NEWCO", "FY26", pages=False)
    db.set_stage(conn, fresh, "FY26", "ocr_pending", "Waiting for OCR workers", None)
    _task(conn, fresh, "FY26", "2099-01-01 00:00:00")
    redo = add_company(conn, "REDO")                             # job older than its pages
    _report(cfg, "REDO", "FY26")
    db.set_stage(conn, redo, "FY26", "ocr_pending", "Waiting for OCR workers", None)
    _task(conn, redo, "FY26", "2000-01-01 00:00:00")
    reset = add_company(conn, "RESET")                           # reset, not yet re-sent
    _report(cfg, "RESET", "FY25")
    db.set_stage(conn, reset, "FY25", "downloaded", None, None)
    items = pipeline.find_resent(conn)
    assert sorted((i["symbol"], i["fy"], i["to"]) for i in items) == [
        ("DELPHIFX", "FY26", "extracted"), ("RESET", "FY25", "extracted")]
    pipeline.repair_resent(conn, items)
    assert db.get_stage(conn, resent, "FY26")["stage"] == "extracted"
    assert conn.execute("SELECT COUNT(*) FROM ocr_tasks WHERE company_id = ?",
                        (resent,)).fetchone()[0] == 0
    assert db.get_stage(conn, fresh, "FY26")["stage"] == "ocr_pending"
    assert db.get_stage(conn, redo, "FY26")["stage"] == "ocr_pending"
    assert pipeline.find_resent(conn) == []
