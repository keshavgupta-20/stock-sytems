"""Module 3 + tree edits: taxonomy queries, export for the AI, matching, owner edits."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from rapidfuzz import fuzz

from . import db
from .config import get_config


class TreeError(Exception):
    """A tree edit is not allowed (message is shown to the user as is)."""


# ------------------------------------------------------------------ queries
def all_nodes(conn: sqlite3.Connection, include_unclassified: bool = False) -> list[dict]:
    """Every approved node with path and aliases, sorted by path."""
    rows = conn.execute("SELECT * FROM taxonomy_nodes WHERE status = 'approved'").fetchall()
    by_id = {r["id"]: r for r in rows}
    alias_map: dict[int, list[str]] = {}
    for a in conn.execute("SELECT node_id, alias FROM node_aliases ORDER BY alias"):
        alias_map.setdefault(a["node_id"], []).append(a["alias"])

    def path(nid: int) -> list[str]:
        names = []
        while nid is not None and nid in by_id:
            names.append(by_id[nid]["name"])
            nid = by_id[nid]["parent_id"]
        return names[::-1]

    out = []
    for r in rows:
        p = path(r["id"])
        if r["parent_id"] is None and p and p[0] == db.OTHER:
            continue  # system bucket: never offered as a sector
        if not include_unclassified and p and p[0] == db.UNCLASSIFIED and r["parent_id"] is None:
            continue
        out.append({"id": r["id"], "parent_id": r["parent_id"], "level": r["level"],
                    "name": r["name"], "path": " > ".join(p), "description": r["description"],
                    "aliases": alias_map.get(r["id"], [])})
    return sorted(out, key=lambda n: n["path"].lower())


def proposal_path(conn: sqlite3.Connection, proposal_id: int) -> list[str]:
    """Names from sector down to a proposal (through parent proposals and parent node)."""
    names: list[str] = []
    pid: int | None = proposal_id
    node: int | None = None
    while pid is not None:
        p = conn.execute("SELECT proposed_name, parent_proposal_id, parent_node_id FROM proposals "
                         "WHERE id = ?", (pid,)).fetchone()
        names.append(p["proposed_name"])
        node, pid = p["parent_node_id"], p["parent_proposal_id"]
    return (db.node_path(conn, node) if node else []) + names[::-1]


def export_taxonomy(conn: sqlite3.Connection, path: Path | None = None) -> dict:
    """Write taxonomy.json: approved nodes (with aliases) and pending proposals."""
    path = path or get_config().paths.taxonomy_export
    pending = [{"proposal_id": r["id"], "path": " > ".join(proposal_path(conn, r["id"]))}
               for r in conn.execute("SELECT id FROM proposals WHERE status = 'pending' ORDER BY id")]
    data = {"exported_at": datetime.now().isoformat(timespec="seconds"),
            "nodes": all_nodes(conn), "pending_proposals": pending}
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return data


# ------------------------------------------------------------------ matching
def closest_matches(conn: sqlite3.Connection, name: str, level: int,
                    count: int | None = None) -> list[dict]:
    """Top approved nodes at the same level by rapidfuzz token_set_ratio on name and aliases."""
    count = count or get_config().matching.closest_count
    scored = []
    for n in all_nodes(conn):
        if n["level"] != level:
            continue
        score = max(fuzz.token_set_ratio(db.norm(name), db.norm(c))
                    for c in [n["name"], *n["aliases"]])
        scored.append({"node_id": n["id"], "path": n["path"], "score": round(score)})
    return sorted(scored, key=lambda s: -s["score"])[:count]


# ------------------------------------------------------------------ owner edits
def _node(conn: sqlite3.Connection, node_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM taxonomy_nodes WHERE id = ?", (node_id,)).fetchone()
    if row is None or row["status"] != "approved":
        raise TreeError(f"Node #{node_id} does not exist or is retired.")
    if row["parent_id"] is None and row["name"] in db.SYSTEM_NODES:
        raise TreeError(f"The {row['name']} system node cannot be edited.")
    return row


def _sibling_conflict(conn: sqlite3.Connection, parent_id: int | None, name: str,
                      exclude: int) -> int | None:
    for r in conn.execute("SELECT id, name FROM taxonomy_nodes WHERE parent_id IS ? AND id != ?",
                          (parent_id, exclude)):
        if db.norm(r["name"]) == db.norm(name):
            return r["id"]
    return None


def add_alias(conn: sqlite3.Connection, node_id: int, alias: str) -> None:
    """Add an alias unless it equals the node name."""
    node = conn.execute("SELECT name FROM taxonomy_nodes WHERE id = ?", (node_id,)).fetchone()
    if node and db.norm(node["name"]) != db.norm(alias):
        conn.execute("INSERT OR IGNORE INTO node_aliases (node_id, alias) VALUES (?, ?)",
                     (node_id, alias.strip()))


def rename_node(conn: sqlite3.Connection, node_id: int, new_name: str) -> None:
    """Rename a node; the old name becomes an alias."""
    node = _node(conn, node_id)
    new_name = (new_name or "").strip()
    if not new_name:
        raise TreeError("New name is empty.")
    if _sibling_conflict(conn, node["parent_id"], new_name, node_id):
        raise TreeError(f"A node named '{new_name}' already exists there. Use Merge instead.")
    with conn:
        conn.execute("UPDATE taxonomy_nodes SET name = ? WHERE id = ?", (new_name, node_id))
        conn.execute("DELETE FROM node_aliases WHERE node_id = ? AND lower(alias) = lower(?)",
                     (node_id, new_name))
        add_alias(conn, node_id, node["name"])


def move_node(conn: sqlite3.Connection, node_id: int, new_parent_id: int | None) -> None:
    """Move a node (None = make it a sector); levels of the whole subtree are recalculated."""
    node = _node(conn, node_id)
    if new_parent_id is not None:
        parent = _node(conn, new_parent_id)
        if new_parent_id in db.subtree_ids(conn, node_id):
            raise TreeError("Cannot move a node under itself or one of its own descendants.")
        base_level = parent["level"]
    else:
        base_level = 0
    if _sibling_conflict(conn, new_parent_id, node["name"], node_id):
        raise TreeError(f"The new parent already has a child named '{node['name']}'. "
                        "Merge the two nodes instead.")
    shift = base_level + 1 - node["level"]
    with conn:
        conn.execute("UPDATE taxonomy_nodes SET parent_id = ? WHERE id = ?", (new_parent_id, node_id))
        ids = db.subtree_ids(conn, node_id)
        conn.execute(f"UPDATE taxonomy_nodes SET level = level + ? WHERE id IN "
                     f"({','.join('?' * len(ids))})", (shift, *ids))
        conn.execute(f"UPDATE proposals SET proposed_level = proposed_level + ? WHERE status = "
                     f"'pending' AND parent_node_id IN ({','.join('?' * len(ids))})", (shift, *ids))


def merge_nodes(conn: sqlite3.Connection, source_id: int, target_id: int) -> None:
    """Merge source into target (same level): links, children, aliases move; source retired."""
    source, target = _node(conn, source_id), _node(conn, target_id)
    if source_id == target_id:
        raise TreeError("Pick a different node to merge into.")
    if source["level"] != target["level"]:
        raise TreeError(f"Merge needs nodes at the same level (source is level {source['level']}, "
                        f"target is level {target['level']}).")
    for child in db.children(conn, source_id):
        clash = _sibling_conflict(conn, target_id, child["name"], -1)
        if clash:
            raise TreeError(f"Both nodes have a child named '{child['name']}'. Merge child "
                            f"#{child['id']} into #{clash} first.")
    with conn:
        conn.execute("UPDATE taxonomy_nodes SET parent_id = ? WHERE parent_id = ?",
                     (target_id, source_id))
        conn.execute("UPDATE company_links SET node_id = ? WHERE node_id = ?", (target_id, source_id))
        conn.execute("UPDATE proposals SET parent_node_id = ? WHERE parent_node_id = ? AND "
                      "status = 'pending'", (target_id, source_id))
        for a in db.aliases(conn, source_id):
            add_alias(conn, target_id, a)
        conn.execute("DELETE FROM node_aliases WHERE node_id = ?", (source_id,))
        add_alias(conn, target_id, source["name"])
        conn.execute("UPDATE taxonomy_nodes SET status = 'retired', name = ?, merged_into = ? "
                     "WHERE id = ?", (f"{source['name']} (merged #{source_id})", target_id,
                                      source_id))


def retire_node(conn: sqlite3.Connection, node_id: int, links_to: int | None = None) -> int:
    """Remove a node that has no sub-nodes. Its businesses move to ``links_to`` (default: the
    company's Other Businesses bucket); files that still name the node follow it there.
    Returns the number of business links moved."""
    node = _node(conn, node_id)
    if db.children(conn, node_id):
        raise TreeError(f"'{node['name']}' still has sub-nodes. Move or merge them first.")
    target = links_to if links_to is not None else db.ensure_other(conn)
    if links_to is not None:
        _node(conn, links_to)
    with conn:
        n = conn.execute("UPDATE company_links SET node_id = ? WHERE node_id = ?",
                         (target, node_id)).rowcount
        conn.execute("UPDATE proposals SET parent_node_id = ? WHERE parent_node_id = ? AND "
                     "status = 'pending'", (node["parent_id"], node_id))
        conn.execute("DELETE FROM node_aliases WHERE node_id = ?", (node_id,))
        conn.execute("UPDATE taxonomy_nodes SET status = 'retired', name = ?, merged_into = ? "
                     "WHERE id = ?", (f"{node['name']} (removed #{node_id})", target, node_id))
    return n


def edit_link(conn: sqlite3.Connection, link_id: int, node_id: int) -> None:
    """Owner moves one business to another node (marks the link as manual)."""
    _node(conn, node_id)
    with conn:
        cur = conn.execute("UPDATE company_links SET node_id = ?, proposal_id = NULL, "
                           "revenue_source = 'manual' WHERE id = ?", (node_id, link_id))
        if cur.rowcount == 0:
            raise TreeError(f"Business link #{link_id} not found.")
