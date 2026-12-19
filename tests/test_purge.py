"""Delete a stock completely (stocksectors.purge, cli delete-stock, API delete routes).

Every test uses the temporary project from conftest.py (cfg / conn), never the real one."""
from __future__ import annotations

import csv
import sqlite3

import pytest

from stocksectors import companies, config, db, download, purge

SYM, ISIN, NAME = "INDOFARM", "INE0AAA01011", "Indo Farm Equipment Limited"


@pytest.fixture(autouse=True)
def _own_db(monkeypatch):
    monkeypatch.delenv("STOCKSECTORS_DB", raising=False)


def _company(conn, symbol, isin, name=None):
    return conn.execute("INSERT INTO companies (symbol, name, isin) VALUES (?, ?, ?)",
                        (symbol, name or f"{symbol} Limited", isin)).lastrowid


def _node(conn, name, parent=None, level=1):
    return conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?, ?, ?)",
                        (parent, name, level)).lastrowid


def _rows_for(conn, cid):
    out = {}
    for table, col in purge.company_tables(conn):
        if col == "company_id":
            out[table] = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE company_id = ?",
                                      (cid,)).fetchone()[0]
    return out


def seed(conn, cfg):
    """INDOFARM with rows in every table and files everywhere; OTHER, INDOFARM2 and
    XINDOFARM as neighbours that must survive."""
    cid = _company(conn, SYM, ISIN, NAME)
    other = _company(conn, "OTHER", "INE0BBB01011", "Other Limited")
    _company(conn, "INDOFARM2", "INE0CCC01011")
    _company(conn, "XINDOFARM", "INE0DDD01011")
    s = _node(conn, "Capital Goods")
    i = _node(conn, "Agricultural Machinery", s, 2)
    leaf = _node(conn, "Tractors and Harvesters", i, 3)
    shared_leaf = _node(conn, "Cranes", i, 3)
    approved_node = _node(conn, "Farm Implements", i, 3)
    # proposals: own pending parent + child, shared pending, approved
    p_own = conn.execute("INSERT INTO proposals (company_id, fiscal_year, proposed_name, "
                         "parent_node_id, proposed_level) VALUES (?, 'FY26', 'Rotavators', ?, 2)",
                         (cid, s)).lastrowid
    p_child = conn.execute("INSERT INTO proposals (company_id, fiscal_year, proposed_name, "
                           "parent_proposal_id, proposed_level) VALUES (?, 'FY26', 'Small "
                           "Rotavators', ?, 3)", (cid, p_own)).lastrowid
    p_shared = conn.execute("INSERT INTO proposals (company_id, fiscal_year, proposed_name, "
                            "parent_node_id, proposed_level) VALUES (?, 'FY26', 'Harvesters', "
                            "?, 3)", (cid, i)).lastrowid
    p_done = conn.execute("INSERT INTO proposals (company_id, fiscal_year, proposed_name, "
                          "parent_node_id, proposed_level, status, decided_node_id) VALUES "
                          "(?, 'FY25', 'Farm Implements', ?, 3, 'approved', ?)",
                          (cid, i, approved_node)).lastrowid
    for fy in ("FY26", "FY25"):
        conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id, "
                     "proposal_id) VALUES (?, ?, 'Tractors', ?, NULL)", (cid, fy, leaf))
        conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id, "
                     "proposal_id) VALUES (?, ?, 'Rotavators', ?, ?)", (cid, fy, s, p_child))
        conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id) "
                     "VALUES (?, ?, 'Cranes', ?)", (cid, fy, shared_leaf))
        conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id) "
                     "VALUES (?, ?, 'Cranes', ?)", (other, fy, shared_leaf))
        for c in (cid, other):
            conn.execute("INSERT INTO company_financials VALUES (?, ?, ?, 'consolidated', 100, 1, 'x')",
                         (c, fy, fy))
            conn.execute("INSERT INTO company_checks (company_id, fiscal_year) VALUES (?, ?)", (c, fy))
            conn.execute("INSERT INTO pipeline_status (company_id, fiscal_year, stage) VALUES "
                         "(?, ?, 'imported')", (c, fy))
            conn.execute("INSERT INTO segment_facts (company_id, period_end, column_type, "
                         "consolidated, segment_name) VALUES (?, ?, 'cur', 1, 'Cranes')", (c, fy))
    conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id, "
                 "proposal_id) VALUES (?, 'FY26', 'Harvesters', ?, ?)", (other, i, p_shared))
    conn.execute("INSERT INTO notes (company_id, body) VALUES (?, 'call the owner')", (cid,))
    conn.execute("INSERT INTO notes (company_id, body) VALUES (?, 'fine')", (other,))
    for st in ("waiting_owner", "blocked", "resolved", "skipped"):
        conn.execute("INSERT INTO holds (symbol, fy, step, attempt, reason, action_needed, status, "
                     "created_at) VALUES (?, 'FY26', 'validate', 1, 'x', 'y', ?, 'now')", (SYM, st))
    conn.execute("INSERT INTO holds (symbol, fy, step, attempt, reason, action_needed, status, "
                 "created_at) VALUES ('OTHER', 'FY26', 'validate', 1, 'x', 'y', 'waiting_owner', 'now')")
    conn.commit()

    root, data = cfg.root, cfg.paths.data
    folder = data / SYM
    folder.mkdir(parents=True)
    (folder / "annual_report_FY26.pdf").write_bytes(b"%PDF-1.4 x" * 100)
    (folder / "pages_FY26.txt").write_text("INDOFARM pages", encoding="utf-8")
    (data / "OTHER").mkdir()
    (data / "OTHER" / "pages_FY26.txt").write_text("customers include INDOFARM", encoding="utf-8")
    fields = download._fetcher().MANIFEST_FIELDS
    with open(data / "manifest.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for s_ in (SYM, "INDOFARM2", "XINDOFARM"):
            for fy in ("FY26", "FY25"):
                w.writerow({"symbol": s_, "fy": fy, "status": "downloaded"})
    sfields = download._screener_module().FIELDS
    with open(data / "manifest_screener.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=sfields)
        w.writeheader()
        w.writerow({"symbol": SYM, "fy": "FY25", "status": "downloaded"})
        w.writerow({"symbol": "INDOFARM2", "fy": "FY25", "status": "downloaded"})
    cfg.paths.queue.write_text(f"{SYM} FY26\nINDOFARM2 FY26\nXINDOFARM FY25\n", encoding="utf-8")
    cfg.paths.equity_list.write_bytes((
        "\ufeffSYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, ISIN NUMBER\r\n"
        f"{SYM},{NAME},EQ,01-JAN-2025,{ISIN}\r\n"
        "INDOFARM2,Indo Two,EQ,01-JAN-2025,INE0CCC01011\r\n"
        "XINDOFARM,X Indo,EQ,01-JAN-2025,INE0DDD01011\r\n").encode("utf-8"))
    (root / "logs").mkdir()
    (root / "logs" / "api.log").write_text(
        f"10:00 job #1 fetch | {SYM} FY26 downloaded\n10:01 isin {ISIN} seen\n"
        "10:02 job #1 fetch | INDOFARM2 FY26 downloaded\n10:03 XINDOFARM ok\n"
        f"10:04 path data/{SYM}/pages_FY26.txt\n", encoding="utf-8")
    return {"cid": cid, "other": other, "leaf": leaf, "shared_leaf": shared_leaf,
            "approved_node": approved_node, "p_own": p_own, "p_child": p_child,
            "p_shared": p_shared, "p_done": p_done}


# ------------------------------------------------------------------ plan
def test_plan_changes_nothing(conn, cfg):
    ids = seed(conn, cfg)
    before = _rows_for(conn, ids["cid"])
    p = purge.plan(conn, SYM.lower())
    assert p["symbol"] == SYM and p["in_database"] and p["isin"] == ISIN
    assert p["tables"]["company_links"] == 6 and p["tables"]["holds"] == 4
    assert p["files"]["manifests"] == {"manifest.csv": 2, "manifest_screener.csv": 1}
    assert p["files"]["queue_lines"] == 1 and p["files"]["equity_lines"] == 1
    assert p["files"]["log_lines"] == 3
    assert [e["path"] for e in p["empty_nodes"]] == [
        "Capital Goods > Agricultural Machinery > Tractors and Harvesters"]
    text = purge.format_plan(p)
    assert "Delete INDOFARM - Indo Farm Equipment Limited (INE0AAA01011)?" in text
    assert _rows_for(conn, ids["cid"]) == before
    assert (cfg.paths.data / SYM).is_dir()


# ------------------------------------------------------------------ database
def test_purge_all_tables(conn, cfg):
    ids = seed(conn, cfg)
    other_before = _rows_for(conn, ids["other"])
    r = purge.purge(conn, SYM, record=False)
    assert all(n == 0 for n in _rows_for(conn, ids["cid"]).values())
    assert db.company_by_symbol(conn, SYM) is None
    assert _rows_for(conn, ids["other"]) == other_before
    assert r["ok"], r["left"]
    assert "Scan: nothing left." in r["message"]


def test_purge_new_table_covered(conn, cfg):
    ids = seed(conn, cfg)
    conn.execute("CREATE TABLE watch_notes (id INTEGER PRIMARY KEY, company_id INTEGER, txt TEXT)")
    conn.execute("INSERT INTO watch_notes (company_id, txt) VALUES (?, 'a'), (?, 'b')",
                 (ids["cid"], ids["other"]))
    conn.commit()
    purge.purge(conn, SYM, record=False)
    assert [r[0] for r in conn.execute("SELECT company_id FROM watch_notes")] == [ids["other"]]


def test_purge_scan_catches_leftover(conn, cfg, monkeypatch):
    seed(conn, cfg)
    # a table the purge does not clean (no company_id / symbol column) that names the stock
    conn.execute("CREATE TABLE scratch (txt TEXT)")
    conn.execute("INSERT INTO scratch VALUES ('remember INDOFARM')")
    conn.commit()
    r = purge.purge(conn, SYM, record=False)
    assert not r["ok"]
    assert any("scratch.txt" in x for x in r["left"])
    assert "Scan FAILED" in r["message"]


def test_purge_proposals(conn, cfg):
    ids = seed(conn, cfg)
    purge.purge(conn, SYM, record=False)
    left = {r["id"]: r for r in conn.execute("SELECT * FROM proposals")}
    assert ids["p_own"] not in left and ids["p_child"] not in left   # own pending + child
    assert ids["p_done"] not in left                                   # approved: row deleted
    assert left[ids["p_shared"]]["company_id"] is None                 # shared: kept, no company
    assert left[ids["p_shared"]]["status"] == "pending"
    node = conn.execute("SELECT status FROM taxonomy_nodes WHERE id = ?",
                        (ids["approved_node"],)).fetchone()
    assert node["status"] == "approved"                                # its node stays


def test_purge_holds_all_statuses(conn, cfg):
    seed(conn, cfg)
    purge.purge(conn, SYM, record=False)
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE symbol = ?", (SYM,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE symbol = 'OTHER'").fetchone()[0] == 1


def test_purge_rollback(conn, cfg, monkeypatch):
    ids = seed(conn, cfg)
    before = _rows_for(conn, ids["cid"])

    def boom(c):
        raise RuntimeError("disk full")
    monkeypatch.setattr(purge, "_after_delete_hook", boom)
    with pytest.raises(RuntimeError):
        purge.purge(conn, SYM, record=False)
    assert _rows_for(conn, ids["cid"]) == before
    assert db.company_by_symbol(conn, SYM) is not None
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE symbol = ?", (SYM,)).fetchone()[0] == 4
    assert (cfg.paths.data / SYM / "pages_FY26.txt").is_file()
    assert SYM in cfg.paths.queue.read_text(encoding="utf-8")


def test_purge_prune_empty_nodes(conn, cfg):
    ids = seed(conn, cfg)
    r = purge.purge(conn, SYM, prune_empty_nodes=True, record=False)
    st = {n: conn.execute("SELECT status FROM taxonomy_nodes WHERE id = ?", (n,)).fetchone()[0]
          for n in (ids["leaf"], ids["shared_leaf"])}
    assert st == {ids["leaf"]: "retired", ids["shared_leaf"]: "approved"}
    assert r["retired_nodes"] == ["Capital Goods > Agricultural Machinery > Tractors and Harvesters"]


# ------------------------------------------------------------------ files
def test_purge_files(conn, cfg):
    seed(conn, cfg)
    data = cfg.paths.data
    r = purge.purge(conn, SYM, record=False)
    assert not (data / SYM).exists()
    assert r["files"] == 2
    with open(data / "manifest.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert sorted({x["symbol"] for x in rows}) == ["INDOFARM2", "XINDOFARM"] and len(rows) == 4
    with open(data / "manifest_screener.csv", newline="", encoding="utf-8") as f:
        assert [x["symbol"] for x in csv.DictReader(f)] == ["INDOFARM2"]
    assert cfg.paths.queue.read_text(encoding="utf-8") == "INDOFARM2 FY26\nXINDOFARM FY25\n"
    eq = cfg.paths.equity_list.read_bytes().decode("utf-8")
    assert eq == ("\ufeffSYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, ISIN NUMBER\r\n"
                  "INDOFARM2,Indo Two,EQ,01-JAN-2025,INE0CCC01011\r\n"
                  "XINDOFARM,X Indo,EQ,01-JAN-2025,INE0DDD01011\r\n")
    # another company's report text may name it: left alone
    assert "INDOFARM" in (data / "OTHER" / "pages_FY26.txt").read_text(encoding="utf-8")


def test_purge_logs(conn, cfg):
    seed(conn, cfg)
    purge.purge(conn, SYM, record=True)
    text = (cfg.root / "logs" / "api.log").read_text(encoding="utf-8")
    assert text == "10:02 job #1 fetch | INDOFARM2 FY26 downloaded\n10:03 XINDOFARM ok\n"
    record = (cfg.root / "logs" / "purge.log").read_text(encoding="utf-8")
    assert f"  {SYM}  rows=" in record and "scan=clean" in record


def test_purge_log_held_open(conn, cfg):
    """A log file a logging handler keeps open is closed, rewritten and reopened."""
    import logging
    seed(conn, cfg)
    lg = logging.getLogger("test_purge_open_log")
    h = logging.FileHandler(cfg.root / "logs" / "api.log", encoding="utf-8")
    lg.addHandler(h)
    try:
        purge.purge(conn, SYM, record=False)
        lg.warning("after the purge")
        h.flush()
        text = (cfg.root / "logs" / "api.log").read_text(encoding="utf-8")
        assert SYM + " FY26" not in text and text.endswith("after the purge\n")
    finally:
        lg.removeHandler(h)
        h.close()


def test_purge_vacuum(conn, cfg):
    seed(conn, cfg)
    purge.purge(conn, SYM, record=False)
    raw = cfg.paths.db.read_bytes()
    assert ISIN.encode() not in raw


def test_purge_unknown_symbol(conn, cfg):
    seed(conn, cfg)
    with pytest.raises(purge.PurgeError, match="No stock NOPE in the database"):
        purge.plan(conn, "nope")
    with pytest.raises(purge.PurgeError):
        purge.purge(conn, "NOPE")
    assert db.company_by_symbol(conn, SYM) is not None


def test_purge_leftover_files_only(conn, cfg):
    folder = cfg.paths.data / "GONECO"
    folder.mkdir(parents=True)
    (folder / "pages_FY26.txt").write_text("x", encoding="utf-8")
    cfg.paths.queue.write_text("GONECO FY26\nKEEP FY26\n", encoding="utf-8")
    p = purge.plan(conn, "GONECO")
    assert not p["in_database"]
    assert "not in database; files only" in purge.format_plan(p)
    r = purge.purge(conn, "GONECO", record=False)
    assert not folder.exists() and r["ok"]
    assert cfg.paths.queue.read_text(encoding="utf-8") == "KEEP FY26\n"


def test_purge_block(conn, cfg):
    seed(conn, cfg)
    (cfg.root / "config.yaml").write_text(
        "years: [FY26, FY25]\n# never loaded\nexclude_symbols:\n  - AGSTRA    # suspended\n",
        encoding="utf-8")
    eq = cfg.paths.equity_list.read_bytes()
    r = purge.purge(conn, SYM, block_it=True, record=False)
    assert r["blocked"]
    text = (cfg.root / "config.yaml").read_text(encoding="utf-8")
    assert "  - AGSTRA    # suspended\n" in text and f"  - {SYM}    # deleted " in text
    # a fresh EQUITY_L.csv from NSE with the stock in it: init-db leaves it out
    cfg.paths.equity_list.write_bytes(eq)
    counts = companies.load_companies(conn, cfg.paths.equity_list)
    conn.commit()
    assert db.company_by_symbol(conn, SYM) is None and counts["skipped"] >= 1
    fresh = config.make_config(root=cfg.root, yaml_path=cfg.root / "config.yaml")
    assert SYM in fresh.exclude_symbols


def test_block_creates_key(cfg):
    assert purge.block("NEWCO", cfg)
    assert "exclude_symbols:\n  - NEWCO" in (cfg.root / "config.yaml").read_text(encoding="utf-8")
    assert not purge.block("NEWCO", cfg)


# ------------------------------------------------------------------ API
@pytest.fixture
def client(conn, cfg):
    from fastapi.testclient import TestClient
    from api.jobs import jobs
    from api.main import app
    jobs.jobs.clear()
    yield TestClient(app, headers={"X-Requested-With": "stocksectors"})
    jobs.jobs.clear()


def test_purge_api_confirm(client, conn, cfg):
    seed(conn, cfg)
    prev = client.get(f"/api/stocks/{SYM}/delete-preview").json()
    assert prev["plan"]["symbol"] == SYM and "Type" not in prev["text"]
    r = client.post(f"/api/stocks/{SYM}/delete", json={"confirm": "INDOFARM2"})
    assert r.status_code == 400
    r = client.post(f"/api/stocks/{SYM}/delete", json={"confirm": "indofarm"})
    assert r.status_code == 400
    assert db.company_by_symbol(conn, SYM) is not None and (cfg.paths.data / SYM).is_dir()
    assert client.get("/api/stocks/NOPE/delete-preview").status_code == 404


def test_purge_job_running(client, conn, cfg):
    import threading
    from api.jobs import jobs
    seed(conn, cfg)
    gate = threading.Event()

    def work(job, c):
        job.emit("downloaded", symbol=SYM, fy="FY26")
        gate.wait(5)
        return "done"
    job = jobs.start("fetch", "Fetch", {"limit": 1}, work)
    try:
        for _ in range(100):
            if job.items:
                break
            gate.wait(0.02)
        r = client.post(f"/api/stocks/{SYM}/delete", json={"confirm": SYM})
        assert r.status_code == 409 and f"job #{job.id}" in r.json()["detail"]
        assert db.company_by_symbol(conn, SYM) is not None
    finally:
        gate.set()
    for _ in range(100):
        if job.status != "running":
            break
        gate.wait(0.02)
    r = client.post(f"/api/stocks/{SYM}/delete", json={"confirm": SYM, "record": False})
    assert r.status_code == 200 and r.json()["ok"], r.json()
    assert f"{SYM} FY26" not in job.items     # the Jobs page stops showing it
    c2 = sqlite3.connect(cfg.paths.db)
    assert c2.execute("SELECT COUNT(*) FROM companies WHERE symbol = ?", (SYM,)).fetchone()[0] == 0
    c2.close()
