"""Build step 6: approvals, merge aliases, reject cascade, tree edits."""
import json

import pytest

from conftest import add_company, copy_fixture, copy_with_pages
from stocksectors import db, importer, proposals, taxonomy
from stocksectors.proposals import ProposalError
from stocksectors.taxonomy import TreeError


def proposal_id(conn, name):
    return conn.execute("SELECT id FROM proposals WHERE proposed_name = ?", (name,)).fetchone()[0]


def link(conn, name):
    return conn.execute("SELECT * FROM company_links WHERE business_name = ?", (name,)).fetchone()


@pytest.fixture
def imported(conn, cfg):
    add_company(conn, "INDOFARM")
    r = importer.import_file(conn, copy_with_pages(cfg, "INDOFARM"))
    assert r.status == "imported", r.error
    return conn


def test_approve_chain_moves_links(imported):
    conn = imported
    with pytest.raises(ProposalError, match="waiting for parent"):
        proposals.approve(conn, proposal_id(conn, "Finance"))
    n1 = proposals.approve(conn, proposal_id(conn, "NBFC"))
    assert link(conn, "Equipment Finance")["node_id"] == n1
    assert link(conn, "Equipment Finance")["proposal_id"] == proposal_id(conn, "Equipment Finance")
    n2 = proposals.approve(conn, proposal_id(conn, "Finance"))
    assert link(conn, "Equipment Finance")["node_id"] == n2
    n3 = proposals.approve(conn, proposal_id(conn, "Equipment Finance"))
    l = link(conn, "Equipment Finance")
    assert l["node_id"] == n3 and l["proposal_id"] is None
    assert db.node_path(conn, n3) == ["NBFC", "Finance", "Equipment Finance"]
    # other links are still parked on Unclassified
    assert link(conn, "Cranes")["node_id"] == db.unclassified_id(conn)


def test_approve_branch(imported):
    conn = imported
    top = proposal_id(conn, "NBFC")
    assert len(proposals.pending_descendants(conn, top)) == 2
    assert proposals.approve_branch(conn, top) == 3
    l = link(conn, "Equipment Finance")
    assert l["proposal_id"] is None
    assert db.node_path(conn, l["node_id"]) == ["NBFC", "Finance", "Equipment Finance"]


def test_approve_branch_all_or_nothing(imported):
    conn = imported
    top = proposal_id(conn, "NBFC")
    # an approved node with the child's name already sits where "Finance" would go
    nbfc = proposals.approve(conn, top)
    conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level, created_at) "
                 "VALUES (?, 'Finance', 2, '2026-01-01')", (nbfc,))
    conn.commit()
    with pytest.raises(ProposalError, match="already exists"):
        proposals.approve_branch(conn, proposal_id(conn, "Finance"))
    assert conn.execute("SELECT status FROM proposals WHERE proposed_name = 'Equipment Finance'"
                        ).fetchone()[0] == "pending"


def test_rename_keeps_alias(imported):
    conn = imported
    node = proposals.rename(conn, proposal_id(conn, "NBFC"), "Non-Bank Finance")
    assert "NBFC" in db.aliases(conn, node)
    assert conn.execute("SELECT status FROM proposals WHERE proposed_name='NBFC'").fetchone()[0] == "renamed"


def test_merge_creates_alias(imported, cfg):
    conn = imported
    proposals.approve(conn, proposal_id(conn, "NBFC"))
    finance = proposals.approve(conn, proposal_id(conn, "Finance"))
    new_car = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?, "
                           "'New Car Finance', 3)", (finance,)).lastrowid
    conn.commit()
    add_company(conn, "AUTOFIN")
    data = {"symbol": "AUTOFIN", "fiscal_year": "FY26", "businesses": [{
        "business_name": "Car loans", "evidence_page": 1, "confidence": 0.7,
        "revenue_cr": 10.0, "revenue_page": 1, "path": [
            {"level": 1, "name": "NBFC", "new": True}, {"level": 2, "name": "Finance", "new": True},
            {"level": 3, "name": "Auto Loans", "new": True, "closest": [new_car],
             "why_not_closest": "test: proposed anyway, the owner merges it"}]}]}
    path = cfg.paths.data / "AUTOFIN" / "businesses_FY26.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    (path.parent / "pages_FY26.txt").write_text("# PAGES_INCLUDED: 1\n===== PAGE 1 =====\nx\n")
    importer.import_file(conn, path)
    pid = proposal_id(conn, "Auto Loans")
    with pytest.raises(ProposalError, match="level"):
        proposals.merge(conn, pid, finance)
    proposals.merge(conn, pid, new_car)
    assert "Auto Loans" in db.aliases(conn, new_car)
    assert link(conn, "Car loans")["node_id"] == new_car
    before = conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    r = importer.import_file(conn, path)
    assert r.proposals_created == 0
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == before
    assert link(conn, "Car loans")["node_id"] == new_car


def test_reject_cascades(imported):
    conn = imported
    nbfc = proposals.approve(conn, proposal_id(conn, "NBFC"))
    n = proposals.reject(conn, proposal_id(conn, "Finance"))
    assert n == 2
    statuses = {r["proposed_name"]: r["status"] for r in conn.execute("SELECT * FROM proposals")}
    assert statuses["Finance"] == statuses["Equipment Finance"] == "rejected"
    l = link(conn, "Equipment Finance")
    assert l["node_id"] == nbfc and l["proposal_id"] is None


def test_reuse_pending_proposal(imported, cfg):
    conn = imported
    proposals.approve(conn, proposal_id(conn, "NBFC"))
    proposals.approve(conn, proposal_id(conn, "Finance"))
    add_company(conn, "NBFCCO")
    r1 = importer.import_file(conn, copy_with_pages(cfg, "NBFCCO"))
    assert r1.status == "imported" and r1.proposals_created == 1
    add_company(conn, "OTHERCO")
    data = json.loads((cfg.paths.data / "NBFCCO" / "businesses_FY26.json").read_text())
    data["symbol"] = "OTHERCO"
    path = cfg.paths.data / "OTHERCO" / "businesses_FY26.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data))
    (path.parent / "pages_FY26.txt").write_text(
        (cfg.paths.data / "NBFCCO" / "pages_FY26.txt").read_text())
    r2 = importer.import_file(conn, path)
    assert r2.proposals_created == 0 and r2.proposals_reused == 1
    assert conn.execute("SELECT COUNT(*) FROM proposals WHERE proposed_name = "
                        "'Two-Wheeler Finance'").fetchone()[0] == 1


def test_move_node_cycle(conn):
    a = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'A',1)").lastrowid
    b = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,'B',2)", (a,)).lastrowid
    c = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,'C',3)", (b,)).lastrowid
    conn.commit()
    with pytest.raises(TreeError):
        taxonomy.move_node(conn, a, b)
    taxonomy.move_node(conn, b, None)
    levels = {r["name"]: r["level"] for r in conn.execute("SELECT * FROM taxonomy_nodes")}
    assert levels["B"] == 1 and levels["C"] == 2


def test_rename_and_merge_nodes(conn):
    a = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'A',1)").lastrowid
    b = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (NULL,'B',1)").lastrowid
    c = conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level) VALUES (?,'C',2)", (b,)).lastrowid
    conn.commit()
    taxonomy.rename_node(conn, a, "Alpha")
    assert db.aliases(conn, a) == ["A"]
    with pytest.raises(TreeError):
        taxonomy.merge_nodes(conn, c, a)
    taxonomy.merge_nodes(conn, b, a)
    assert db.find_node_by_path(conn, ["B", "C"]) == c
    assert conn.execute("SELECT status FROM taxonomy_nodes WHERE id = ?", (b,)).fetchone()[0] == "retired"
