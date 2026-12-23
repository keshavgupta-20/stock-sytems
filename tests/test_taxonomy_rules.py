"""Tree hygiene rules: Other bucket, no node without revenue, reuse before create,
max depth, retired nodes in old files, empty nodes hidden in the tree."""
import json

from conftest import add_company
from stocksectors import db, importer, taxonomy, ui_data


def node(conn, name, parent=None):
    level = 1 if parent is None else conn.execute(
        "SELECT level FROM taxonomy_nodes WHERE id = ?", (parent,)).fetchone()[0] + 1
    nid = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,?,?)",
                       (parent, name, level)).lastrowid
    conn.commit()
    return nid


def write(cfg, conn, symbol, businesses, total=100.0):
    add_company(conn, symbol)
    data = {"symbol": symbol, "fiscal_year": "FY26", "total_revenue_cr": total,
            "total_revenue_page": 1, "businesses": []}
    for b in businesses:
        b.setdefault("evidence_page", 1)
        b.setdefault("confidence", 0.8)
        if b.get("revenue_cr") is not None:
            b.setdefault("revenue_page", 1)
        data["businesses"].append(b)
    folder = cfg.paths.data / symbol
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pages_FY26.txt").write_text("# PAGES_INCLUDED: 1\n===== PAGE 1 =====\nx\n")
    path = folder / "businesses_FY26.json"
    path.write_text(json.dumps(data))
    return path


def links(conn, symbol):
    return {r["business_name"]: r for r in conn.execute(
        "SELECT l.* FROM company_links l JOIN companies c ON c.id = l.company_id "
        "WHERE c.symbol = ?", (symbol,))}


def proposals(conn):
    return [r[0] for r in conn.execute("SELECT proposed_name FROM proposals")]


def test_tiny_business_gets_its_sector(cfg, conn):
    sec = node(conn, "Chemicals")
    sub = node(conn, "Specialty Chemicals", sec)
    leaf = node(conn, "Bromine", sub)
    path = write(cfg, conn, "TINY", [
        {"business_name": "Bromine", "revenue_cr": 99.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "node_id": sub, "name": "Specialty Chemicals"},
                  {"level": 3, "node_id": leaf, "name": "Bromine"}]},
        {"business_name": "Potash", "revenue_cr": 1.0,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "name": "Fertilizers", "new": True, "closest": [sub],
                   "why_not_closest": "not specialty"}]}])
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "TINY")
    assert got["Bromine"]["node_id"] == leaf
    assert got["Potash"]["node_id"] != db.other_id(conn)   # size does not matter
    assert proposals(conn) == ["Fertilizers"]
    cfg.taxonomy.other_max_pct = 2     # optional setting: small ones may not create nodes
    path = write(cfg, conn, "TINYCAP", [
        {"business_name": "Bromine", "revenue_cr": 99.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "node_id": sub, "name": "Specialty Chemicals"},
                  {"level": 3, "node_id": leaf, "name": "Bromine"}]},
        {"business_name": "Potash", "revenue_cr": 1.0,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "name": "Agrochemicals", "new": True, "closest": [sub],
                   "why_not_closest": "not specialty"}]}])
    assert importer.import_file(conn, path).status == "imported"
    assert links(conn, "TINYCAP")["Potash"]["node_id"] == db.other_id(conn)


def test_tiny_business_keeps_an_existing_node(cfg, conn):
    """Under 2% but its sector already exists: it goes to that sector, not Other."""
    agri = node(conn, "Agriculture Equipment")
    tractors = node(conn, "Tractors", agri)
    pumps = node(conn, "Pumps", agri)
    path = write(cfg, conn, "SMALLPUMP", [
        {"business_name": "Tractors", "revenue_cr": 98.5, "is_main_business": True,
         "path": [{"level": 1, "node_id": agri, "name": "Agriculture Equipment"},
                  {"level": 2, "node_id": tractors, "name": "Tractors"}]},
        {"business_name": "Solar pumps", "revenue_cr": 1.5,
         "path": [{"level": 1, "node_id": agri, "name": "Agriculture Equipment"},
                  {"level": 2, "node_id": pumps, "name": "Pumps"}]}])
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    assert links(conn, "SMALLPUMP")["Solar pumps"]["node_id"] == pumps
    assert proposals(conn) == []


def test_no_node_from_business_without_revenue(cfg, conn):
    sec = node(conn, "Oil and Gas")
    path = write(cfg, conn, "NOREV", [
        {"business_name": "Refining", "revenue_cr": 100.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Oil and Gas"}]},
        {"business_name": "Fuel pumps", "revenue_cr": None,
         "path": [{"level": 1, "node_id": sec, "name": "Oil and Gas"},
                  {"level": 2, "name": "Fuel Retailing", "new": True}]},
        {"business_name": "Known node, no figure", "revenue_cr": None,
         "path": [{"level": 1, "node_id": sec, "name": "Oil and Gas"}]}])
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "NOREV")
    assert got["Fuel pumps"]["node_id"] == db.other_id(conn)
    assert got["Known node, no figure"]["node_id"] == sec
    assert proposals(conn) == []


def test_new_node_must_show_closest_and_why(cfg, conn):
    sec = node(conn, "Textiles")
    node(conn, "Yarns", sec)
    node(conn, "Fabrics", sec)
    b = {"business_name": "Shirts", "revenue_cr": 100.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Textiles"},
                  {"level": 2, "name": "Apparel", "new": True}]}
    r = importer.import_file(conn, write(cfg, conn, "NOWHY", [b]))
    assert r.status == "failed" and "closest" in r.error
    b["path"][1].update(closest=[2, 3], why_not_closest="")
    b["path"][1]["closest"] = [n["id"] for n in taxonomy.all_nodes(conn) if n["level"] == 2]
    (cfg.paths.data / "NOWHY" / "businesses_FY26.json").write_text(json.dumps(
        {"symbol": "NOWHY", "fiscal_year": "FY26", "total_revenue_cr": 100.0,
         "total_revenue_page": 1, "businesses": [b]}))
    r = importer.import_file(conn, cfg.paths.data / "NOWHY" / "businesses_FY26.json")
    assert r.status == "failed" and "why_not_closest" in r.error
    b["path"][1]["why_not_closest"] = "garments are not yarn or fabric"
    (cfg.paths.data / "NOWHY" / "businesses_FY26.json").write_text(json.dumps(
        {"symbol": "NOWHY", "fiscal_year": "FY26", "total_revenue_cr": 100.0,
         "total_revenue_page": 1, "businesses": [b]}))
    r = importer.import_file(conn, cfg.paths.data / "NOWHY" / "businesses_FY26.json")
    assert r.status == "imported", r.error
    reason = conn.execute("SELECT reason FROM proposals WHERE proposed_name = 'Apparel'"
                          ).fetchone()[0]
    assert "Textiles > Yarns" in reason and "garments are not yarn" in reason


def test_new_level_deeper_than_three_refused(cfg, conn):
    a = node(conn, "A")
    b = node(conn, "B", a)
    c = node(conn, "C", b)
    path = write(cfg, conn, "DEEP", [
        {"business_name": "X", "revenue_cr": 100.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": a, "name": "A"}, {"level": 2, "node_id": b, "name": "B"},
                  {"level": 3, "node_id": c, "name": "C"},
                  {"level": 4, "name": "D", "new": True}]}])
    r = importer.import_file(conn, path)
    assert r.status == "failed" and "deeper than 3" in r.error


def test_old_file_follows_merged_and_removed_nodes(cfg, conn):
    cfg.taxonomy.other_bucket_max_pct = 0   # this test is about retired nodes, not the 5% cap
    sec = node(conn, "Logistics")
    ports = node(conn, "Ports", sec)
    old = node(conn, "Port Operations", ports)
    keep = node(conn, "Ports and Terminals", ports)
    gone = node(conn, "General Trading", sec)
    taxonomy.merge_nodes(conn, old, keep)
    taxonomy.retire_node(conn, gone)
    path = write(cfg, conn, "OLDFILE", [
        {"business_name": "Port", "revenue_cr": 90.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Logistics"},
                  {"level": 2, "node_id": ports, "name": "Ports"},
                  {"level": 3, "node_id": old, "name": "Port Operations"}]},
        {"business_name": "Trading", "revenue_cr": 10.0,
         "path": [{"level": 1, "node_id": sec, "name": "Logistics"},
                  {"level": 2, "node_id": gone, "name": "General Trading"}]}])
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "OLDFILE")
    assert got["Port"]["node_id"] == keep
    assert got["Trading"]["node_id"] == db.other_id(conn)


def test_tree_hides_other_and_marks_empty(cfg, conn):
    sec = node(conn, "Chemicals")
    full = node(conn, "Bromine", sec)
    empty = node(conn, "Construction Chemicals", sec)
    path = write(cfg, conn, "TREE", [
        {"business_name": "Bromine", "revenue_cr": 99.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "node_id": full, "name": "Bromine"}]},
        {"business_name": "Mortar", "revenue_cr": None,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "node_id": empty, "name": "Construction Chemicals"}]},
        {"business_name": "Salt", "revenue_cr": 1.0,
         "path": [{"level": 1, "node_id": sec, "name": "Chemicals"},
                  {"level": 2, "node_id": full, "name": "Bromine"}]}])
    assert importer.import_file(conn, path).status == "imported"
    nodes = {n["name"]: n for n in ui_data.tree_combined(conn)["nodes"]}
    assert db.OTHER not in nodes
    assert nodes["Construction Chemicals"]["empty"] is True
    assert nodes["Bromine"]["empty"] is False
    assert nodes["Bromine"]["revenue_new"] == 100.0  # the 1% slice keeps its existing node
    assert all(n["name"] != db.OTHER for n in taxonomy.all_nodes(conn))


def test_share_changes_with_only_one_year(cfg, conn):
    """Stock page: a company whose other year is on hold (no businesses) must not crash."""
    sec = node(conn, "Pharmaceuticals")
    cid = add_company(conn, "ONEYEAR")
    conn.execute("INSERT INTO company_links (company_id, fiscal_year, business_name, node_id, "
                 "revenue_share) VALUES (?, 'FY25', 'APIs', ?, 60.0)", (cid, sec))
    conn.commit()
    out = ui_data.company_share_changes(conn, cid)
    assert list(out["share_fy25"]) == [60.0] and out["share_fy26"].isna().all()


def test_residual_other_business(cfg, conn):
    """'Others' = total minus the named businesses, computed, in the Other bucket, no node."""
    cfg.taxonomy.other_bucket_max_pct = 0   # placement only; the 5% cap has its own test
    sec = node(conn, "Pharmaceuticals")
    api = node(conn, "APIs", sec)
    path = write(cfg, conn, "RESID", [
        {"business_name": "APIs", "revenue_cr": 80.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Pharmaceuticals"},
                  {"level": 2, "node_id": api, "name": "APIs"}]},
        {"business_name": "Others", "revenue_cr": 25.0, "revenue_basis": "residual",
         "revenue_table": "residual", "as_printed": None,
         "path": [{"level": 1, "name": "Other Businesses", "new": True}]}], total=100.0)
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "RESID")
    assert got["Others"]["node_id"] == db.other_id(conn)
    assert got["Others"]["revenue_cr"] == 20.0          # computed, not the 25 in the file
    assert got["Others"]["role"] == "Other" and "residual" in got["Others"]["flags"]
    assert "number_not_on_page" not in (got["Others"]["flags"] or "")
    assert proposals(conn) == []
    nodes = {n["name"]: n for n in ui_data.tree_combined(conn)["nodes"]}
    assert nodes["Pharmaceuticals"]["revenue_new"] == 80.0


def test_two_residuals_refused(cfg, conn):
    sec = node(conn, "Pharmaceuticals")
    other = {"revenue_basis": "residual", "path": [{"level": 1, "name": "Other Businesses",
                                                    "new": True}]}
    path = write(cfg, conn, "TWORES", [
        {"business_name": "APIs", "revenue_cr": 80.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": sec, "name": "Pharmaceuticals"}]},
        {"business_name": "Others A", **other}, {"business_name": "Others B", **other}])
    r = importer.import_file(conn, path)
    assert r.status == "failed" and "residual" in r.error


def test_unreadable_reasons():
    """no_financials explains itself: scanned statements, undecodable fonts, picture labels."""
    from stocksectors import validate
    text = "x" * 400
    scanned = [text] * 30 + [""] * 10 + [text] * 20
    assert "have no text" in validate._why_unreadable(scanned, 200)
    garbage = "\u0110\u011e\u016f\u01c7\u0102" * 100
    assert "cannot be decoded" in validate._why_unreadable([garbage] * 40, 200)
    labels = ["STATEMENT OF PROFIT AND LOSS " + "25,620.71 333.80 20,816.89 " * 40]
    assert "drawn as" in validate._why_unreadable([text] * 10 + labels, 200)
    assert validate._why_unreadable([text] * 50, 200) is None


def test_short_total_goes_to_other(cfg, conn):
    """Businesses short of the total: the rest is added as 'Others' (Other bucket), no hold.
    Businesses over the total still wait for the owner."""
    cfg.taxonomy.other_bucket_max_pct = 0   # placement only; the 5% cap has its own test
    sec = node(conn, "Pharmaceuticals")
    api = node(conn, "APIs", sec)
    p = [{"level": 1, "node_id": sec, "name": "Pharmaceuticals"},
         {"level": 2, "node_id": api, "name": "APIs"}]
    path = write(cfg, conn, "SHORT", [
        {"business_name": "APIs", "revenue_cr": 80.0, "is_main_business": True, "path": p}],
        total=100.0)
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "SHORT")
    assert got["Others"]["node_id"] == db.other_id(conn)
    assert got["Others"]["revenue_cr"] == 20.0 and "auto_residual" in got["Others"]["flags"]
    assert proposals(conn) == []
    path = write(cfg, conn, "OVER", [
        {"business_name": "APIs", "revenue_cr": 120.0, "is_main_business": True, "path": p}],
        total=100.0)
    r = importer.import_file(conn, path)
    assert r.status != "imported" and "more than the total" in (r.error or r.hold or "")


def _pharma(conn):
    sec = node(conn, "Pharmaceuticals")
    api = node(conn, "APIs", sec)
    return [{"level": 1, "node_id": sec, "name": "Pharmaceuticals"},
            {"level": 2, "node_id": api, "name": "APIs"}]


def test_other_bucket_of_5_pct_or_more_goes_on_hold(cfg, conn):
    """Other businesses (small ones + the unexplained rest) must stay under 5%."""
    p = _pharma(conn)
    path = write(cfg, conn, "BIGOTHER", [
        {"business_name": "APIs", "revenue_cr": 94.0, "is_main_business": True, "path": p}],
        total=100.0)
    r = importer.import_file(conn, path)
    assert r.status == "on_hold" and "other_too_large" in (r.error or r.hold or "")
    assert links(conn, "BIGOTHER") == {}
    r = importer.import_file(conn, path, force=True)      # the owner can accept it
    assert r.status == "imported", r.error
    assert links(conn, "BIGOTHER")["Others"]["revenue_cr"] == 6.0


def test_other_bucket_under_5_pct_is_imported(cfg, conn):
    p = _pharma(conn)
    path = write(cfg, conn, "SMALLOTHER", [
        {"business_name": "APIs", "revenue_cr": 96.0, "is_main_business": True, "path": p}],
        total=100.0)
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    assert links(conn, "SMALLOTHER")["Others"]["node_id"] == db.other_id(conn)


def _external(**over):
    b = {"business_name": "Formulations", "revenue_cr": 30.0, "revenue_table": "external",
         "revenue_basis": "external", "as_printed": "300", "unit_printed": "million",
         "revenue_page": None, "source_url": "https://example.com/investor-presentation.pdf"}
    b.update(over)
    return b


def test_external_figure_splits_the_rest(cfg, conn):
    p = _pharma(conn)
    path = write(cfg, conn, "EXTSPLIT", [
        {"business_name": "APIs", "revenue_cr": 70.0, "is_main_business": True, "path": p},
        _external(path=p)], total=100.0)
    r = importer.import_file(conn, path)
    assert r.status == "imported", r.error
    got = links(conn, "EXTSPLIT")["Formulations"]
    assert got["revenue_cr"] == 30.0 and "external_figure" in got["flags"]
    assert got["source_url"] == "https://example.com/investor-presentation.pdf"
    flags = conn.execute("SELECT k.flags FROM company_checks k JOIN companies c "
                         "ON c.id = k.company_id WHERE c.symbol = 'EXTSPLIT'").fetchone()[0]
    assert "external_figures" in (flags or "")


def test_external_figure_needs_https_source_and_matching_number(cfg, conn):
    p = _pharma(conn)
    main = {"business_name": "APIs", "revenue_cr": 70.0, "is_main_business": True, "path": p}
    path = write(cfg, conn, "EXTBAD", [dict(main), _external(path=p, source_url=None)])
    r = importer.import_file(conn, path)
    assert r.status != "imported" and "source_url" in (r.error or "")
    path = write(cfg, conn, "BADEXT", [dict(main), _external(path=p, as_printed="250")])
    r = importer.import_file(conn, path)
    assert r.status != "imported" and "external figure" in (r.error or "")


def test_stock_with_businesses_in_two_sectors_is_listed_in_both(cfg, conn):
    """All stocks page and stock header: a company is in every sector it has a business in."""
    health = node(conn, "Healthcare")
    ivd = node(conn, "Diagnostics", health)
    chem = node(conn, "Chemicals")
    crop = node(conn, "Crop Protection", chem)
    path = write(cfg, conn, "TWOSEC", [
        {"business_name": "Kits", "revenue_cr": 92.0, "is_main_business": True,
         "path": [{"level": 1, "node_id": health, "name": "Healthcare"},
                  {"level": 2, "node_id": ivd, "name": "Diagnostics"}]},
        {"business_name": "Bio-pesticides", "revenue_cr": 8.0,
         "path": [{"level": 1, "node_id": chem, "name": "Chemicals"},
                  {"level": 2, "node_id": crop, "name": "Crop Protection"}]}])
    assert importer.import_file(conn, path).status == "imported"
    row = next(r for r in ui_data.all_stocks(conn)["rows"] if r["symbol"] == "TWOSEC")
    assert row["sector"] == "Healthcare"                    # primary stays first
    assert row["sectors"] == ["Healthcare", "Chemicals"]
    assert [p["node_id"] for p in row["paths"]] == [ivd, crop]
    cid = row["company_id"]
    assert ui_data.company_header(conn, cid)["other_paths"] == ["Chemicals › Crop Protection"]
