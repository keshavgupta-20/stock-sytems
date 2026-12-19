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


def test_tiny_business_goes_to_other(cfg, conn):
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
    assert got["Potash"]["node_id"] == db.other_id(conn)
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
    assert nodes["Bromine"]["revenue_new"] == 99.0  # the 1% slice is not counted in a sector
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
