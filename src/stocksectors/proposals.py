"""Module 6: the approval queue. These functions are the only code that creates
tree nodes (besides init-db creating Unclassified). Each runs in one transaction
and ends by calling reresolve_links()."""
from __future__ import annotations

import sqlite3

from . import db
from .taxonomy import add_alias

DECIDED = ("approved", "renamed", "merged")


class ProposalError(Exception):
    """A decision is not allowed (message is shown to the user as is)."""


def _proposal(conn: sqlite3.Connection, proposal_id: int) -> sqlite3.Row:
    p = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    if p is None:
        raise ProposalError(f"Proposal #{proposal_id} does not exist.")
    if p["status"] != "pending":
        raise ProposalError(f"Proposal #{proposal_id} is already {p['status']}.")
    return p


def _ready_parent(conn: sqlite3.Connection, p: sqlite3.Row) -> tuple[int | None, int]:
    """(parent node id or None for a sector, level of the new node); refuses if not ready."""
    if p["parent_proposal_id"] is not None:
        parent = conn.execute("SELECT id, proposed_name, status FROM proposals WHERE id = ?",
                              (p["parent_proposal_id"],)).fetchone()
        raise ProposalError(f"Proposal #{p['id']} is waiting for parent proposal #{parent['id']} "
                            f"('{parent['proposed_name']}', {parent['status']}). Decide that first.")
    if p["parent_node_id"] is None:
        return None, 1
    parent = conn.execute("SELECT level, status FROM taxonomy_nodes WHERE id = ?",
                          (p["parent_node_id"],)).fetchone()
    if parent is None or parent["status"] != "approved":
        raise ProposalError(f"The parent node of proposal #{p['id']} no longer exists.")
    return p["parent_node_id"], parent["level"] + 1


def _create_node(conn: sqlite3.Connection, parent_id: int | None, level: int, name: str,
                 description: str | None) -> int:
    name = (name or "").strip()
    if not name:
        raise ProposalError("Name is empty.")
    for r in conn.execute("SELECT id, name, status FROM taxonomy_nodes WHERE parent_id IS ?",
                          (parent_id,)):
        if db.norm(r["name"]) == db.norm(name) and r["status"] == "approved":
            raise ProposalError(f"'{name}' already exists there (node #{r['id']}). "
                                f"Merge into #{r['id']} instead.")
    return conn.execute("INSERT INTO taxonomy_nodes (parent_id, name, level, description, "
                        "created_at) VALUES (?,?,?,?,?)",
                        (parent_id, name, level, description, db.now())).lastrowid


def _decide(conn: sqlite3.Connection, p: sqlite3.Row, status: str, node_id: int) -> None:
    conn.execute("UPDATE proposals SET status = ?, decided_node_id = ?, decided_at = ? "
                 "WHERE id = ?", (status, node_id, db.now(), p["id"]))
    # child proposals now hang under the decided node; fix their level too
    level = conn.execute("SELECT level FROM taxonomy_nodes WHERE id = ?", (node_id,)).fetchone()[0]
    conn.execute("UPDATE proposals SET parent_node_id = ?, parent_proposal_id = NULL, "
                 "proposed_level = ? WHERE parent_proposal_id = ?", (node_id, level + 1, p["id"]))


def _run(conn: sqlite3.Connection, fn) -> int:
    try:
        result = fn()
        reresolve_links(conn)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise


def _approve_one(conn: sqlite3.Connection, proposal_id: int) -> int:
    p = _proposal(conn, proposal_id)
    parent, level = _ready_parent(conn, p)
    node = _create_node(conn, parent, level, p["proposed_name"], p["description"])
    _decide(conn, p, "approved", node)
    return node


def approve(conn: sqlite3.Connection, proposal_id: int) -> int:
    """Create the proposed node under its approved parent; returns the new node id."""
    return _run(conn, lambda: _approve_one(conn, proposal_id))


def pending_descendants(conn: sqlite3.Connection, proposal_id: int) -> list[int]:
    """Pending proposals below this one (children, grandchildren...), parents first."""
    return [i for i in _descendants(conn, proposal_id)[1:]
            if conn.execute("SELECT status FROM proposals WHERE id = ?",
                            (i,)).fetchone()[0] == "pending"]


def approve_branch(conn: sqlite3.Connection, proposal_id: int) -> int:
    """Approve a proposal and every pending proposal below it, as proposed, in one
    transaction; returns how many were approved. Nothing changes if any one fails."""
    def work() -> int:
        ids = [proposal_id] + pending_descendants(conn, proposal_id)
        for pid in ids:  # recursive CTE yields parents before children
            _approve_one(conn, pid)
        return len(ids)
    return _run(conn, work)


def rename(conn: sqlite3.Connection, proposal_id: int, new_name: str) -> int:
    """Approve with a different name; the proposed name becomes an alias."""
    def work() -> int:
        p = _proposal(conn, proposal_id)
        parent, level = _ready_parent(conn, p)
        node = _create_node(conn, parent, level, new_name, p["description"])
        add_alias(conn, node, p["proposed_name"])
        _decide(conn, p, "renamed", node)
        return node
    return _run(conn, work)


def merge(conn: sqlite3.Connection, proposal_id: int, target_node_id: int) -> int:
    """No new node: the proposed name becomes an alias of an approved node at the same level."""
    def work() -> int:
        p = _proposal(conn, proposal_id)
        target = conn.execute("SELECT * FROM taxonomy_nodes WHERE id = ?",
                              (target_node_id,)).fetchone()
        if target is None or target["status"] != "approved" or \
                target["id"] == db.unclassified_id(conn):
            raise ProposalError(f"Node #{target_node_id} is not an approved node.")
        if target["level"] != p["proposed_level"]:
            raise ProposalError(f"Merge target must be at level {p['proposed_level']} "
                                f"(node #{target_node_id} is level {target['level']}).")
        add_alias(conn, target_node_id, p["proposed_name"])
        _decide(conn, p, "merged", target_node_id)
        return target_node_id
    return _run(conn, work)


def _descendants(conn: sqlite3.Connection, proposal_id: int) -> list[int]:
    rows = conn.execute("""
        WITH RECURSIVE sub(id) AS (
          SELECT ? UNION ALL
          SELECT p.id FROM proposals p JOIN sub ON p.parent_proposal_id = sub.id)
        SELECT id FROM sub""", (proposal_id,)).fetchall()
    return [r[0] for r in rows]


def reject(conn: sqlite3.Connection, proposal_id: int) -> int:
    """Reject a proposal and all its child proposals; returns how many were rejected."""
    def work() -> int:
        _proposal(conn, proposal_id)
        ids = _descendants(conn, proposal_id)
        marks = ",".join("?" * len(ids))
        conn.execute(f"UPDATE proposals SET status = 'rejected', decided_at = ? WHERE id IN "
                     f"({marks}) AND status = 'pending'", (db.now(), *ids))
        conn.execute(f"UPDATE company_links SET proposal_id = NULL WHERE proposal_id IN ({marks})",
                     ids)
        return len(ids)
    return _run(conn, work)


def reresolve_links(conn: sqlite3.Connection) -> int:
    """Re-point links that wait for a proposal; returns how many links changed.

    Walk from the link's proposal up through parent_proposal_id. The deepest decided
    proposal gives the node; if none is decided, the top of the chain's parent node
    (an approved node) is used. If the link's own proposal is decided or rejected,
    proposal_id becomes NULL.
    """
    changed = 0
    for link in conn.execute("SELECT id, node_id, proposal_id FROM company_links "
                             "WHERE proposal_id IS NOT NULL").fetchall():
        chain = []
        pid = link["proposal_id"]
        while pid is not None:
            p = conn.execute("SELECT id, status, decided_node_id, parent_proposal_id, "
                             "parent_node_id FROM proposals WHERE id = ?", (pid,)).fetchone()
            chain.append(p)
            pid = p["parent_proposal_id"]
        own = chain[0]
        node = link["node_id"]
        decided = next((p for p in chain if p["status"] in DECIDED), None)
        if own["status"] == "rejected":
            new_proposal = None
        elif decided is not None:
            node = decided["decided_node_id"]
            new_proposal = None if decided is own else own["id"]
        else:
            new_proposal = own["id"]
            if chain[-1]["parent_node_id"] is not None:
                node = chain[-1]["parent_node_id"]
        if node != link["node_id"] or new_proposal != link["proposal_id"]:
            conn.execute("UPDATE company_links SET node_id = ?, proposal_id = ? WHERE id = ?",
                         (node, new_proposal, link["id"]))
            changed += 1
    return changed
