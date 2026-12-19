"""One-off clean-up of the sector tree (December 2026).

What it does, in one transaction-safe run (a copy of the database is saved first):
  1. Industrial Products is folded into Capital Goods.
  2. Transport Infrastructure + Logistics become one sector, Transport and Logistics.
  3. Oil and Gas gets a Midstream and Distribution group: LPG import and LPG terminals.
  4. Catch-all nodes go: General Trading, Business Support Services, Marketing Services.
     Their businesses move to each company's Other Businesses bucket.
  5. Nodes made from businesses with no revenue go (their businesses move to Other).
  6. Businesses under taxonomy.other_max_pct of company revenue move to Other.
  7. Every sector gets the same depth (Sector > Industry > Sub-industry) and
     one-company leaf names become generic.
  8. businesses_<FY>.json files are rewritten to the new node ids (copies kept in
     backups/restructure_<time>/), with their file times kept so nothing re-imports.

Run:  python scripts/restructure_tree_2026_12.py [--dry-run]
Undo: copy the saved database back over db/sectors.db.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from stocksectors import db, taxonomy  # noqa: E402
from stocksectors.config import get_config  # noqa: E402
from stocksectors.proposals import _create_node  # noqa: E402


def log(msg: str) -> None:
    print(msg)


def node(conn: sqlite3.Connection, node_id: int) -> sqlite3.Row:
    return conn.execute("SELECT * FROM taxonomy_nodes WHERE id = ?", (node_id,)).fetchone()


def rename(conn, node_id: int, name: str) -> None:
    old = node(conn, node_id)["name"]
    if old != name:
        taxonomy.rename_node(conn, node_id, name)
        log(f"  rename  #{node_id} '{old}' -> '{name}'")


def merge(conn, source: int, target: int) -> None:
    s, t = node(conn, source)["name"], node(conn, target)["name"]
    taxonomy.merge_nodes(conn, source, target)
    log(f"  merge   #{source} '{s}' into #{target} '{t}'")


def move(conn, node_id: int, parent: int) -> None:
    taxonomy.move_node(conn, node_id, parent)
    log(f"  move    #{node_id} '{node(conn, node_id)['name']}' under #{parent} "
        f"'{node(conn, parent)['name']}'")


def create(conn, parent: int, name: str, description: str) -> int:
    level = node(conn, parent)["level"] + 1
    with conn:
        nid = _create_node(conn, parent, level, name, description)
    log(f"  create  #{nid} '{name}' under #{parent} '{node(conn, parent)['name']}'")
    return nid


def retire(conn, node_id: int, why: str) -> None:
    name = node(conn, node_id)["name"]
    n = taxonomy.retire_node(conn, node_id)
    log(f"  remove  #{node_id} '{name}' ({why}); {n} business link(s) -> Other Businesses")


def relink(conn, link_ids: list[int], node_id: int, why: str) -> None:
    with conn:
        for lid in link_ids:
            conn.execute("UPDATE company_links SET node_id = ?, proposal_id = NULL WHERE id = ?",
                         (node_id, lid))
    log(f"  relink  links {link_ids} -> #{node_id} '{node(conn, node_id)['name']}' ({why})")


def restructure(conn: sqlite3.Connection) -> None:
    other = db.ensure_other(conn)
    conn.commit()

    log("1. Capital Goods absorbs Industrial Products")
    merge(conn, 28, 103)
    for nid, name in [(111, "Aerospace Components"), (105, "Tractors and Farm Equipment"),
                      (109, "Compressors and Parts"), (107, "Process Equipment"),
                      (99, "Precision Components"), (97, "Industrial Hoses and Fittings")]:
        rename(conn, nid, name)

    log("2. One Transport and Logistics sector")
    rename(conn, 112, "Transport and Logistics")
    merge(conn, 130, 112)
    rename(conn, 113, "Logistics Services")
    rename(conn, 115, "Freight Forwarding")
    rename(conn, 116, "Rail and Container Logistics")

    log("3. Oil and Gas midstream group")
    mid = create(conn, 66, "Midstream and Distribution",
                 "Importing, storing and distributing crude, gas and LPG: terminals, "
                 "pipelines and bulk distribution")
    move(conn, 141, mid)
    move(conn, 118, mid)
    rename(conn, 139, "Drilling Services")
    relink(conn, [r[0] for r in conn.execute(
        "SELECT id FROM company_links WHERE node_id = 75")], 139,
        "oilfield services at the industry level -> its sub-industry")

    log("4. Catch-all nodes removed")
    for nid in (51, 25, 24):
        retire(conn, nid, "catch-all")

    log("5. Nodes made from businesses with no revenue removed")
    for nid in (121, 79, 140, 88, 128):
        retire(conn, nid, "no revenue")
    retire(conn, 126, "no sub-nodes left")

    log("6. Businesses under the minimum share -> Other Businesses")
    pct = get_config().taxonomy.other_max_pct
    small = [r[0] for r in conn.execute(
        "SELECT id FROM company_links WHERE revenue_share < ? AND node_id != ?", (pct, other))]
    if small:
        relink(conn, small, other, f"under {pct}% of company revenue")

    log("7. Same depth everywhere and generic leaf names")
    pharma = create(conn, 64, "Pharmaceutical Manufacturing",
                    "Making drug substances and medicines, own brands or for others")
    for nid in (69, 68, 70):
        move(conn, nid, pharma)
    tex = create(conn, 65, "Textile Manufacturing", "Spinning, weaving, knitting and processing")
    for nid in (71, 74, 72):
        move(conn, nid, tex)
    merge(conn, 146, 145)
    rename(conn, 145, "Apparel Brands")
    dist = create(conn, 50, "Distribution",
                  "Buying from makers and selling on to businesses: chemicals, food, goods")
    for nid in (73, 149):
        move(conn, nid, dist)
    rename(conn, 134, "Hotels")
    rename(conn, 135, "Hotels and Resorts")
    rename(conn, 93, "Processed Foods")
    rename(conn, 123, "Fashion Retail Stores")
    rename(conn, 143, "Residential Development")
    relink(conn, [r[0] for r in conn.execute(
        "SELECT id FROM company_links WHERE node_id = 11")], 57,
        "speciality chemicals at the industry level -> Chemical Intermediates")
    relink(conn, [r[0] for r in conn.execute(
        "SELECT id FROM company_links WHERE node_id = 12")], 83,
        "agrochemicals at the industry level -> Crop Protection Chemicals")


# ------------------------------------------------------------------ businesses files
def _chain(conn, node_id: int) -> list[dict]:
    out, cur = [], node_id
    while cur is not None:
        r = node(conn, cur)
        out.append({"level": r["level"], "node_id": r["id"], "name": r["name"]})
        cur = r["parent_id"]
    return out[::-1]


def _rewrite_path(conn, symbol: str, fy: str, b: dict, other: int) -> list[dict] | None:
    """New path for one business, or None to leave it as it is."""
    link = conn.execute(
        "SELECT l.node_id FROM company_links l JOIN companies c ON c.id = l.company_id "
        "WHERE c.symbol = ? AND l.fiscal_year = ? AND lower(l.business_name) = lower(?)",
        (symbol, fy, b["business_name"].strip())).fetchone()
    if link is not None:
        live = db.live_node(conn, link["node_id"])
        if live is None or live == other or node(conn, live)["name"] == db.UNCLASSIFIED:
            return None  # Other bucket / waiting: the importer routes it again by itself
        return _chain(conn, live)
    # not imported yet (on hold): map old ids, turn approved "new" levels into node ids
    path, parent = [], None
    for e in b["path"]:
        if not (e.get("new", False) or e.get("node_id") is None):
            live = db.live_node(conn, e["node_id"])
            if live is None or live == other:
                return None
            path, parent = _chain(conn, live), live
            continue
        found = db.find_child(conn, parent, e["name"]) if parent is not None or not path else None
        if found:
            path, parent = _chain(conn, found), found
            continue
        rest = {k: v for k, v in e.items() if k not in ("level", "node_id")}
        path.append({"level": len(path) + 1, **rest})
        parent = -1  # deeper levels stay new
    return path


def rewrite_files(conn, backup_dir: Path, dry: bool) -> None:
    cfg = get_config()
    other = db.other_id(conn)
    changed = 0
    for f in sorted(cfg.paths.data.glob("*/businesses_FY*.json")):
        data = json.loads(f.read_text(encoding="utf-8"))
        symbol, fy = f.parent.name.upper(), data.get("fiscal_year")
        touched = False
        for b in data.get("businesses", []):
            new = _rewrite_path(conn, symbol, fy, b, other)
            if new is not None and new != b["path"]:
                b["path"], touched = new, True
        if touched:
            changed += 1
            if not dry:
                st = f.stat()
                dest = backup_dir / f.parent.name / f.name
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, dest)
                f.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                             encoding="utf-8")
                os.utime(f, (st.st_atime, st.st_mtime))  # do not trigger a re-import
    log(f"8. businesses files rewritten to the new node ids: {changed}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="run on a copy of the database and change no files")
    args = ap.parse_args()
    cfg = get_config()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    src = cfg.db_path
    backup_dir = ROOT / "backups" / f"restructure_{stamp}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    saved = backup_dir / src.name
    shutil.copy2(src, saved)
    target = backup_dir / f"dry_run_{src.name}" if args.dry_run else src
    if args.dry_run:
        shutil.copy2(src, target)
    log(f"database saved to {saved.relative_to(ROOT)}")
    conn = db.connect(target)
    already = conn.execute("SELECT status FROM taxonomy_nodes WHERE id = 28").fetchone()
    if already and already["status"] != "approved":
        log("The tree was already restructured (Industrial Products is gone). Nothing done.")
        return 0
    restructure(conn)
    rewrite_files(conn, backup_dir, args.dry_run)
    if not args.dry_run:
        taxonomy.export_taxonomy(conn)
        log("taxonomy.json exported")
    n = conn.execute("SELECT COUNT(*) FROM taxonomy_nodes WHERE status = 'approved'").fetchone()[0]
    log(f"done: {n} approved nodes" + (" (dry run, nothing changed)" if args.dry_run else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
