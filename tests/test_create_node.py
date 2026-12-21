"""Creating sectors and sub-sectors by hand (taxonomy.create_node, POST /api/nodes)."""
import json

import pytest
from fastapi.testclient import TestClient

from conftest import add_company, copy_with_pages
from stocksectors import db, importer, taxonomy
from stocksectors.taxonomy import TreeError

H = {"X-Requested-With": "stocksectors"}


def test_create_three_levels_and_no_fourth(conn):
    sector = taxonomy.create_node(conn, None, "  Capital   Goods ", "Machines and plant",
                                  ["Engineering", " "])
    industry = taxonomy.create_node(conn, sector, "Industrial Machinery")
    sub = taxonomy.create_node(conn, industry, "Cranes", aliases=["Lifting Equipment"])
    assert db.node_path(conn, sub) == ["Capital Goods", "Industrial Machinery", "Cranes"]
    levels = dict(conn.execute("SELECT id, level FROM taxonomy_nodes").fetchall())
    assert (levels[sector], levels[industry], levels[sub]) == (1, 2, 3)
    assert db.aliases(conn, sector) == ["Engineering"]
    assert db.aliases(conn, sub) == ["Lifting Equipment"]
    row = conn.execute("SELECT description, status FROM taxonomy_nodes WHERE id = ?",
                       (sector,)).fetchone()
    assert row["description"] == "Machines and plant" and row["status"] == "approved"
    # visible to the classifier (taxonomy.json) and the pickers
    assert "Capital Goods > Industrial Machinery > Cranes" in {n["path"] for n in taxonomy.all_nodes(conn)}
    with pytest.raises(TreeError, match="last level"):
        taxonomy.create_node(conn, sub, "Tower Cranes")


def test_refused_names_and_parents(conn):
    sector = taxonomy.create_node(conn, None, "Textiles")
    taxonomy.create_node(conn, sector, "Yarn")
    with pytest.raises(TreeError, match="already exists"):
        taxonomy.create_node(conn, None, "textiles")
    with pytest.raises(TreeError, match="already exists"):
        taxonomy.create_node(conn, sector, " YARN ")
    taxonomy.create_node(conn, None, "Yarn")          # same name elsewhere is fine
    with pytest.raises(TreeError, match="empty"):
        taxonomy.create_node(conn, None, "   ")
    with pytest.raises(TreeError, match="system node"):
        taxonomy.create_node(conn, None, db.OTHER)
    unclassified = conn.execute("SELECT id FROM taxonomy_nodes WHERE name = ?",
                                (db.UNCLASSIFIED,)).fetchone()[0]
    with pytest.raises(TreeError, match="system node"):
        taxonomy.create_node(conn, unclassified, "Anything")
    with pytest.raises(TreeError, match="does not exist"):
        taxonomy.create_node(conn, 99999, "Anything")


def test_pending_proposal_is_not_duplicated(conn, cfg):
    add_company(conn, "INDOFARM")
    r = importer.import_file(conn, copy_with_pages(cfg, "INDOFARM"))
    assert r.status == "imported", r.error
    # the import proposed a new sector "NBFC": creating it by hand would leave the proposal
    # (and the businesses waiting for it) behind
    with pytest.raises(TreeError, match="Pending proposal #\\d+ .*NBFC"):
        taxonomy.create_node(conn, None, "nbfc")


def test_api_create_similar_and_taxonomy_json(conn, cfg):
    import api.main as api_main
    client = TestClient(api_main.app)
    r = client.post("/api/nodes", json={"name": "Automobiles", "description": "Vehicles"},
                    headers=H)
    assert r.status_code == 200, r.text
    sector = r.json()["node_id"]
    r = client.post("/api/nodes", json={"parent_id": sector, "name": "Tractors",
                                        "aliases": ["Farm Tractors"]}, headers=H)
    assert r.status_code == 200 and r.json()["message"] == "Created Automobiles > Tractors"
    tractors = r.json()["node_id"]
    # taxonomy.json is rewritten for the next classification run
    data = json.loads(cfg.paths.taxonomy_export.read_text(encoding="utf-8"))
    assert "Automobiles > Tractors" in {n["path"] for n in data["nodes"]}

    # duplicate: 400 with the reason; without the CSRF header: refused
    r = client.post("/api/nodes", json={"parent_id": sector, "name": "tractors"}, headers=H)
    assert r.status_code == 400 and "already exists" in r.json()["detail"]
    assert client.post("/api/nodes", json={"name": "Banks"}).status_code == 403

    # similar names at the level the new node would get
    s = client.get("/api/nodes/similar", params={"name": "Tractor", "parent_id": sector}).json()
    assert s["level"] == 2 and s["refused"] is None
    assert s["matches"][0]["node_id"] == tractors and s["matches"][0]["score"] >= 70
    industry = client.post("/api/nodes", json={"parent_id": tractors, "name": "Compact Tractors"},
                           headers=H).json()["node_id"]
    s = client.get("/api/nodes/similar", params={"name": "x", "parent_id": industry}).json()
    assert s["level"] is None and "last level" in s["refused"]
