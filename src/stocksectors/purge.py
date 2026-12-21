"""Delete a stock completely (docs: DELETE_STOCK_PLAN.md).

The owner gives a symbol; every trace of it goes: database rows (one transaction), its
data folder, its manifest rows, its queue.txt / EQUITY_L.csv lines and its log lines.
Then the database file is compacted and a scan proves nothing is left. Cannot be undone.

    p = plan(conn, "INDOFARM")          # dry run: what would go (changes nothing)
    print(format_plan(p))
    result = purge(conn, "INDOFARM")    # the delete; result["left"] lists leftovers

No UI here: cli.py delete-stock and the API routes call these functions.
"""
from __future__ import annotations

import csv
import logging
import os
import re
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

from . import db
from .config import get_config

# A company table with neither a company_id nor a symbol column: table -> WHERE clause with
# the named parameters :cid and :symbol. None today; add one here if a table like that comes.
PURGE_EXTRA: dict[str, str] = {}

# The shared sector tree and housekeeping: never touched.
SHARED_TABLES = {"taxonomy_nodes", "node_aliases", "schema_version"}
# Handled by their own rules (proposals: step 3.2; companies: deleted last).
SPECIAL_TABLES = {"proposals", "companies"}

MANIFESTS = ("manifest.csv", "manifest_bse.csv", "manifest_screener.csv")
# Text files under data/ that the scan reads (PDFs and ZIPs are compressed: not readable)
SCAN_SUFFIXES = {".csv", ".txt", ".json", ".md", ".log", ".tmp", ".bak", ".yaml"}
RECORD_LOG = "purge.log"

log = logging.getLogger("stocksectors")


class PurgeError(Exception):
    """The purge cannot start (unknown symbol, bad input)."""


# ------------------------------------------------------------------ helpers
def word_re(text: str) -> re.Pattern:
    """The symbol as a whole word: INDOFARM matches 'INDOFARM FY26' and 'data/INDOFARM/',
    never 'XINDOFARM' or 'INDOFARM2'. Case-sensitive (symbols are upper case)."""
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(text) + r"(?![A-Za-z0-9])")


def _tables(conn: sqlite3.Connection) -> dict[str, list[sqlite3.Row]]:
    """Every user table and its columns, read from the database itself."""
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
    return {t: conn.execute(f'PRAGMA table_info("{t}")').fetchall() for t in names}


def company_tables(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(table, column) pairs cleaned for one company, found from the schema: every table
    with a company_id column (by id), every table with a symbol column (by symbol), plus
    PURGE_EXTRA. Tables added later are covered with no code change."""
    out = []
    for table, cols in sorted(_tables(conn).items()):
        if table in SHARED_TABLES or table in SPECIAL_TABLES:
            continue
        names = {c["name"] for c in cols}
        if "company_id" in names:
            out.append((table, "company_id"))
        elif "symbol" in names:
            out.append((table, "symbol"))
        elif table in PURGE_EXTRA:
            out.append((table, "extra"))
    return out


def _where(table: str, column: str) -> str:
    if column == "company_id":
        return "company_id = :cid"
    if column == "symbol":
        return "UPPER(symbol) = :symbol"
    return PURGE_EXTRA[table]


def _paths(cfg) -> dict[str, Path]:
    data = Path(cfg.paths.data)
    return {"data": data, "queue": Path(cfg.paths.queue),
            "equity": Path(cfg.paths.equity_list),
            "holds_report": Path(cfg.paths.holds_report),
            "taxonomy": Path(cfg.paths.taxonomy_export),
            "logs": Path(cfg.root) / "logs", "config": Path(cfg.root) / "config.yaml"}


def _lines_matching(path: Path, patterns: list[re.Pattern]) -> int:
    if not path.is_file():
        return 0
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        return sum(1 for line in f if any(p.search(line) for p in patterns))


def _queue_lines(path: Path, symbol: str) -> int:
    if not path.is_file():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines()
               if line.split()[:1] == [symbol])


def _split_lines(text: str) -> list[str]:
    """Lines with their own line ends (\n or \r\n kept as they are). Unlike splitlines(),
    never breaks a line at form feeds or Unicode separators inside report text."""
    return re.findall(r"[^\n]*\n|[^\n]+$", text)


def _equity_rows(path: Path, symbol: str) -> tuple[list[str], int]:
    """(all lines with their line ends, index of the SYMBOL column)."""
    with open(path, encoding="utf-8", newline="") as f:
        lines = _split_lines(f.read())
    if not lines:
        return lines, -1
    header = next(csv.reader([lines[0].lstrip("\ufeff")]))
    cols = [h.strip().upper() for h in header]
    return lines, cols.index("SYMBOL") if "SYMBOL" in cols else -1


def _is_symbol_line(line: str, idx: int, symbol: str) -> bool:
    try:
        row = next(csv.reader([line]))
    except (csv.Error, StopIteration):
        return False
    return len(row) > idx and row[idx].strip().upper() == symbol


def _equity_lines(path: Path, symbol: str) -> int:
    if not path.is_file():
        return 0
    lines, idx = _equity_rows(path, symbol)
    return 0 if idx < 0 else sum(1 for line in lines[1:] if _is_symbol_line(line, idx, symbol))


def _manifest_rows(path: Path, symbol: str) -> int:
    if not path.is_file():
        return 0
    with open(path, newline="", encoding="utf-8") as f:
        return sum(1 for r in csv.DictReader(f) if (r.get("symbol") or "").upper() == symbol)


def _log_files(logs: Path) -> list[Path]:
    if not logs.is_dir():
        return []
    return sorted(p for p in logs.iterdir() if p.is_file() and p.name != RECORD_LOG)


def _folder_size(folder: Path) -> tuple[int, int]:
    files = [p for p in folder.rglob("*") if p.is_file()] if folder.is_dir() else []
    return len(files), sum(p.stat().st_size for p in files)


def _mb(n: int) -> str:
    return f"{n / 1e6:.1f} MB"


# ------------------------------------------------------------------ step 2: plan
def plan(conn: sqlite3.Connection, symbol: str) -> dict[str, Any]:
    """Everything a purge of ``symbol`` would remove. Changes nothing.

    Raises PurgeError when the symbol is unknown and nothing of it is left anywhere."""
    symbol = (symbol or "").strip().upper()
    if not symbol or not re.fullmatch(r"[A-Z0-9&\-_.]+", symbol):
        raise PurgeError(f"'{symbol}' is not a stock symbol.")
    cfg = get_config()
    paths = _paths(cfg)
    company = db.company_by_symbol(conn, symbol)
    cid = company["id"] if company else None
    isin = company["isin"] if company else None
    params = {"cid": cid, "symbol": symbol}

    tables: dict[str, int] = {}
    if company:
        for table, column in company_tables(conn):
            tables[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE '
                                         f"{_where(table, column)}", params).fetchone()[0]
    else:   # holds are by symbol: they can outlive the company row
        for table, column in company_tables(conn):
            if column == "symbol":
                tables[table] = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE '
                                             f"{_where(table, column)}", params).fetchone()[0]

    stages = [f"{r['fiscal_year']} {r['stage']}" for r in conn.execute(
        "SELECT fiscal_year, stage FROM pipeline_status WHERE company_id = ? "
        "ORDER BY fiscal_year DESC", (cid,))] if cid else []
    hold_states = [r[0] for r in conn.execute(
        "SELECT status FROM holds WHERE UPPER(symbol) = ? ORDER BY id", (symbol,))]
    props = _proposal_plan(conn, cid) if cid else {"delete": [], "keep": [], "rows": 0,
                                                   "detail": {}}
    folder = paths["data"] / symbol
    n_files, n_bytes = _folder_size(folder)
    patterns = [word_re(symbol)] + ([re.compile(re.escape(isin))] if isin else [])
    files = {
        "folder": cfg.rel(folder) + "/", "folder_exists": folder.is_dir(),
        "files": n_files, "bytes": n_bytes,
        "manifests": {m: _manifest_rows(paths["data"] / m, symbol) for m in MANIFESTS
                      if (paths["data"] / m).is_file()},
        "queue_lines": _queue_lines(paths["queue"], symbol),
        "equity_lines": _equity_lines(paths["equity"], symbol),
        "log_lines": sum(_lines_matching(p, patterns) for p in _log_files(paths["logs"])),
    }
    leftovers = (files["folder_exists"] or any(files["manifests"].values())
                 or files["queue_lines"] or files["equity_lines"] or any(tables.values()))
    if not company and not leftovers:
        raise PurgeError(f"No stock {symbol} in the database.")
    return {
        "symbol": symbol, "in_database": company is not None, "company_id": cid,
        "name": company["name"] if company else None, "isin": isin,
        "tables": {**tables, "proposals": props["rows"],
                   "companies": 1 if company else 0},
        "stages": stages, "holds": hold_states, "proposals": props["detail"],
        "files": files, "empty_nodes": _nodes_left_empty(conn, cid) if cid else [],
        "elsewhere": _elsewhere(cfg, symbol, isin),
    }


def _proposal_plan(conn: sqlite3.Connection, cid: int) -> dict[str, Any]:
    """Step 3.2. Own proposals are deleted, except the ones another company still needs:
    a pending (or decided) proposal that another company's business links to, or that another
    company's proposal hangs under, is kept with company_id NULL. Parents of a kept proposal
    are kept too (the child points at them)."""
    own = {r["id"]: r for r in conn.execute(
        "SELECT id, status, parent_proposal_id FROM proposals WHERE company_id = ?", (cid,))}
    keep: set[int] = set()
    for pid in own:
        used = conn.execute(
            "SELECT 1 FROM company_links WHERE proposal_id = ? AND company_id != ? UNION ALL "
            "SELECT 1 FROM proposals WHERE parent_proposal_id = ? AND "
            "(company_id IS NULL OR company_id != ?) LIMIT 1", (pid, cid, pid, cid)).fetchone()
        if used:
            keep.add(pid)
    changed = True
    while changed:   # a kept child keeps its own parents
        changed = False
        for pid in list(keep):
            parent = own[pid]["parent_proposal_id"] if pid in own else None
            if parent in own and parent not in keep:
                keep.add(parent)
                changed = True
    delete = [p for p in own if p not in keep]
    detail = {
        "pending_own": sum(1 for p in delete if own[p]["status"] == "pending"),
        "pending_shared": sum(1 for p in keep if own[p]["status"] == "pending"),
        "decided": sum(1 for p in delete if own[p]["status"] != "pending"),
        "decided_shared": sum(1 for p in keep if own[p]["status"] != "pending"),
    }
    return {"delete": delete, "keep": sorted(keep), "rows": len(own), "detail": detail}


def _nodes_left_empty(conn: sqlite3.Connection, cid: int) -> list[dict]:
    """Sector nodes this company is in that no other company is in."""
    rows = conn.execute(
        "SELECT DISTINCT node_id FROM company_links WHERE company_id = ? AND node_id NOT IN "
        "(SELECT node_id FROM company_links WHERE company_id != ?)", (cid, cid)).fetchall()
    out = []
    for (node_id,) in rows:
        node = conn.execute("SELECT name, status FROM taxonomy_nodes WHERE id = ?",
                            (node_id,)).fetchone()
        if node is None or node["status"] != "approved":
            continue
        if node["name"] in ("Unclassified", "Other Businesses"):
            continue
        sub = db.subtree_ids(conn, node_id)   # another company anywhere below: not empty
        if conn.execute(f"SELECT 1 FROM company_links WHERE company_id != ? AND node_id IN "
                        f"({','.join('?' * len(sub))}) LIMIT 1", (cid, *sub)).fetchone():
            continue
        out.append({"id": node_id, "path": " > ".join(db.node_path(conn, node_id))})
    return out


def _elsewhere(cfg, symbol: str, isin: str | None) -> list[str]:
    """Places the purge never touches (backups, tests, answer keys, docs) that still name
    the stock: listed so the owner can decide."""
    root = Path(cfg.root)
    pat = word_re(symbol).pattern.encode()
    found = []
    candidates: list[Path] = []
    for sub in ("backups", "tests", "docs"):
        d = root / sub
        if d.is_dir():
            candidates += [p for p in d.rglob("*") if p.is_file()
                           and "__pycache__" not in p.parts and p.stat().st_size < 200_000_000]
    candidates += sorted(root.glob("*answer_key*.json"))
    for p in candidates:
        try:
            data = p.read_bytes()
        except OSError:
            continue
        if re.search(pat, data) or (isin and isin.encode() in data):
            found.append(cfg.rel(p))
    return found


def format_plan(p: dict[str, Any]) -> str:
    """The dry-run text shown before the owner confirms."""
    t, f, pr = p["tables"], p["files"], p["proposals"]
    head = (f"{p['symbol']} - {p['name']} ({p['isin']})" if p["in_database"]
            else f"{p['symbol']} (not in database; files only)")
    lines = [f"Delete {head}?", "", "Database"]
    for table, n in t.items():
        if table in ("proposals", "companies", "holds", "pipeline_status"):
            continue
        lines.append(f"  {table:<20} {n} row{'s' if n != 1 else ''}")
    if "pipeline_status" in t:
        extra = f"   ({', '.join(p['stages'])})" if p["stages"] else ""
        lines.append(f"  {'pipeline_status':<20} {t['pipeline_status']} rows{extra}")
    if p["in_database"]:
        bits = []
        if pr.get("pending_own"):
            bits.append(f"pending own {pr['pending_own']} -> deleted")
        if pr.get("pending_shared"):
            bits.append(f"pending shared {pr['pending_shared']} -> kept, no company")
        if pr.get("decided"):
            bits.append(f"approved/decided {pr['decided']} -> row deleted, its sector node stays")
        if pr.get("decided_shared"):
            bits.append(f"decided, used by others {pr['decided_shared']} -> kept, no company")
        lines.append(f"  {'proposals':<20} {t['proposals']} rows" + (f"   ({'; '.join(bits)})" if bits else ""))
    states = ", ".join(sorted(set(p["holds"]))) if p["holds"] else ""
    lines.append(f"  {'holds':<20} {t.get('holds', 0)} rows" + (f"   ({states})" if states else ""))
    lines.append(f"  {'companies':<20} {t['companies']} row")
    lines += ["Files",
              f"  {f['folder']:<20} " + (f"{f['files']} files, {_mb(f['bytes'])}"
                                          if f["folder_exists"] else "not there"),
              "  manifests            " + (", ".join(f"{m} {n} rows" for m, n in f["manifests"].items())
                                           or "none"),
              f"  queue.txt {f['queue_lines']} line(s), EQUITY_L.csv {f['equity_lines']} line(s), "
              f"logs {f['log_lines']} line(s)"]
    if p["empty_nodes"]:
        lines.append("Sector tree")
        n = len(p["empty_nodes"])
        lines.append(f"  {n} node{'s' if n != 1 else ''} will have no companies left:")
        lines += [f"    {e['path']}" for e in p["empty_nodes"]]
        lines.append("  (kept; use --prune-empty-nodes to retire them)")
    if p["elsewhere"]:
        lines.append("Not touched (still names the stock; your call)")
        lines += [f"  {x}" for x in p["elsewhere"]]
    return "\n".join(lines)


# ------------------------------------------------------------------ step 3: database
def _delete_rows(conn: sqlite3.Connection, p: dict[str, Any]) -> dict[str, int]:
    """One transaction: all of it or nothing."""
    cid, symbol = p["company_id"], p["symbol"]
    params = {"cid": cid, "symbol": symbol}
    counts: dict[str, int] = {}
    conn.commit()   # close the driver's implicit transaction before BEGIN IMMEDIATE
    conn.execute("BEGIN IMMEDIATE")
    try:
        props = _proposal_plan(conn, cid) if cid else {"delete": [], "keep": []}
        for table, column in company_tables(conn):
            if cid is None and column != "symbol":
                continue
            counts[table] = conn.execute(f'DELETE FROM "{table}" WHERE {_where(table, column)}',
                                         params).rowcount
        if props["keep"]:
            conn.execute(f"UPDATE proposals SET company_id = NULL WHERE id IN "
                         f"({','.join('?' * len(props['keep']))})", props["keep"])
        if props["delete"]:   # one statement: parent/child order does not matter
            counts["proposals"] = conn.execute(
                f"DELETE FROM proposals WHERE id IN ({','.join('?' * len(props['delete']))})",
                props["delete"]).rowcount
        if cid is not None:
            counts["companies"] = conn.execute("DELETE FROM companies WHERE id = ?",
                                               (cid,)).rowcount
        counts.update(_scrub_run_history(conn, symbol))
        _after_delete_hook(conn)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return counts


def _scrub_run_history(conn: sqlite3.Connection, symbol: str) -> dict[str, int]:
    """Job history (processing_runs / processing_run_events) has no company column: events
    naming the stock are deleted, and its name is cut out of run titles and parameters."""
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if not {"processing_runs", "processing_run_events"} <= have:
        return {}
    word = word_re(symbol)
    gone = [(r[0], r[1]) for r in conn.execute(
        "SELECT run_id, seq, event_json FROM processing_run_events WHERE INSTR(event_json, ?) > 0",
        (symbol,)) if word.search(r[2])]
    conn.executemany("DELETE FROM processing_run_events WHERE run_id = ? AND seq = ?", gone)
    cols = ("title", "params_json", "progress_json", "summary", "last_error")
    edited = 0
    for r in conn.execute("SELECT id, " + ", ".join(cols) + " FROM processing_runs WHERE "
                          + " OR ".join(f"INSTR(COALESCE({c}, ''), ?) > 0" for c in cols),
                          (symbol,) * len(cols)).fetchall():
        new = {c: word.sub("[deleted stock]", r[c]) if isinstance(r[c], str) else r[c]
               for c in cols}
        if any(new[c] != r[c] for c in cols):
            conn.execute("UPDATE processing_runs SET " + ", ".join(f"{c} = ?" for c in cols)
                         + " WHERE id = ?", (*new.values(), r["id"]))
            edited += 1
    out = {}
    if gone:
        out["processing_run_events"] = len(gone)
    if edited:
        out["processing_runs"] = edited
    return out


def _after_delete_hook(conn: sqlite3.Connection) -> None:
    """Tests replace this to fail halfway (rollback test)."""


def _prune_empty(conn: sqlite3.Connection, node_ids: list[int]) -> list[str]:
    """--prune-empty-nodes: retire nodes left with no companies, no live children and no
    pending proposals under them, deepest first, with the tree's own retire_node."""
    from . import taxonomy
    todo: set[int] = set()
    for nid in node_ids:   # the node and its ancestors may all be empty now
        cur = nid
        while cur is not None:
            todo.add(cur)
            cur = conn.execute("SELECT parent_id FROM taxonomy_nodes WHERE id = ?",
                               (cur,)).fetchone()[0]
    levels = {n: conn.execute("SELECT level FROM taxonomy_nodes WHERE id = ?", (n,)).fetchone()[0]
              for n in todo}
    retired = []
    for nid in sorted(todo, key=lambda n: -levels[n]):
        node = conn.execute("SELECT name, status FROM taxonomy_nodes WHERE id = ?",
                            (nid,)).fetchone()
        if node["status"] != "approved" or node["name"] in ("Unclassified", "Other Businesses"):
            continue
        busy = conn.execute(
            "SELECT (SELECT COUNT(*) FROM company_links WHERE node_id = :n) + "
            "(SELECT COUNT(*) FROM taxonomy_nodes WHERE parent_id = :n AND status != 'retired') + "
            "(SELECT COUNT(*) FROM proposals WHERE parent_node_id = :n AND status = 'pending')",
            {"n": nid}).fetchone()[0]
        if busy:
            continue
        path = " > ".join(db.node_path(conn, nid))
        taxonomy.retire_node(conn, nid)
        retired.append(path)
    return retired


# ------------------------------------------------------------------ step 4: files
def _rewrite(path: Path, keep) -> int:
    """Keep the lines keep(line) accepts; write a temp file next to it, then os.replace.
    Line ends and encoding are kept. Returns the number of lines dropped."""
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        lines = _split_lines(f.read())
    kept = [line for line in lines if keep(line)]
    dropped = len(lines) - len(kept)
    if dropped:
        tmp = path.with_name(path.name + ".purge-tmp")
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
            f.writelines(kept)
        os.replace(tmp, path)
    return dropped


def _file_handlers(path: Path) -> list[logging.FileHandler]:
    """Open logging handlers writing to path (the API keeps logs/api.log open)."""
    target = os.path.normcase(os.path.abspath(path))
    loggers = [logging.getLogger()] + [lg for lg in logging.Logger.manager.loggerDict.values()
                                       if isinstance(lg, logging.Logger)]
    out = []
    for lg in loggers:
        for h in lg.handlers:
            if isinstance(h, logging.FileHandler) and \
                    os.path.normcase(os.path.abspath(h.baseFilename)) == target and h not in out:
                out.append(h)
    return out


def _rewrite_log(path: Path, patterns: list[re.Pattern]) -> int:
    """Drop matching lines; a file a log handler holds open is closed, rewritten, reopened."""
    keep = lambda line: not any(p.search(line) for p in patterns)  # noqa: E731
    handlers = _file_handlers(path)
    for h in handlers:
        h.acquire()
    try:
        for h in handlers:
            if h.stream:
                h.stream.close()
                h.stream = None
        return _rewrite(path, keep)
    finally:
        for h in handlers:
            if h.stream is None and not getattr(h, "delay", False):
                h.stream = h._open()
            h.release()


def _clean_files(p: dict[str, Any], cfg) -> dict[str, Any]:
    from . import download
    symbol, isin = p["symbol"], p["isin"]
    paths = _paths(cfg)
    out: dict[str, Any] = {"files": 0, "bytes": 0, "lines": 0, "problems": []}

    folder = paths["data"] / symbol
    if folder.is_dir():
        out["files"], out["bytes"] = _folder_size(folder)
        failed: list[str] = []
        shutil.rmtree(folder, onexc=lambda fn, path, exc: failed.append(f"{path} ({exc})"))
        if failed or folder.exists():
            out["problems"].append(
                f"could not delete {', '.join(failed[:5]) or cfg.rel(folder)}: close it (a PDF "
                f"viewer?) and run delete-stock {symbol} again")

    data = paths["data"]
    for name in MANIFESTS:
        mpath = data / name
        if not mpath.is_file() or not _manifest_rows(mpath, symbol):
            continue
        try:
            if name == "manifest.csv":
                rows = download._fetcher().load_manifest(mpath)
                download.update_manifest(mpath, {k: None for k in rows
                                                 if k[0].upper() == symbol})
            elif name == "manifest_screener.csv":
                scr = download._screener_module()
                rows = scr.read_csv(mpath)
                drop = [k for k in rows if k[0].upper() == symbol]
                for k in drop:
                    rows.pop(k)
                scr.write_csv(mpath, rows)
            else:   # manifest_bse.csv: no loader left in the code; keep its columns as they are
                drop = []
                header_done = []

                def keep_bse(line: str) -> bool:
                    if not header_done:
                        header_done.append(True)
                        return True
                    row = next(csv.reader([line]), [])
                    gone = bool(row) and row[0].strip().upper() == symbol
                    if gone:
                        drop.append(line)
                    return not gone
                _rewrite(mpath, keep_bse)
            out["lines"] += len(drop)
        except Exception as e:  # noqa: BLE001  report, keep going
            out["problems"].append(f"{name}: {e}")

    if paths["queue"].is_file():
        out["lines"] += _rewrite(paths["queue"], lambda line: line.split()[:1] != [symbol])
    if paths["equity"].is_file():
        lines, idx = _equity_rows(paths["equity"], symbol)
        if idx >= 0:
            first = [True]

            def keep_eq(line: str) -> bool:
                if first[0]:
                    first[0] = False
                    return True
                return not _is_symbol_line(line, idx, symbol)
            out["lines"] += _rewrite(paths["equity"], keep_eq)

    patterns = [word_re(symbol)] + ([re.compile(re.escape(isin))] if isin else [])
    for lp in _log_files(paths["logs"]):
        try:
            out["lines"] += _rewrite_log(lp, patterns)
        except OSError as e:
            out["problems"].append(f"{cfg.rel(lp)}: {e} (rewrite it later)")
    return out


def _refresh_reports(conn: sqlite3.Connection) -> list[str]:
    from . import holds, taxonomy
    problems = []
    try:
        holds.write_report(conn)
    except Exception as e:  # noqa: BLE001
        problems.append(f"holds_report.md: {e}")
    try:
        taxonomy.export_taxonomy(conn)
    except Exception as e:  # noqa: BLE001
        problems.append(f"taxonomy.json: {e}")
    return problems


# ------------------------------------------------------------------ step 5: compact
def vacuum(conn: sqlite3.Connection) -> str | None:
    """Make the database file forget deleted rows. Returns None, or why it failed."""
    try:
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("VACUUM")
        # WAL mode: VACUUM writes the new copy to the -wal file; copy it into the main
        # file and empty the -wal, or the old bytes stay in the main file
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        if busy:
            return "another connection is reading the database; compact later with: python cli.py vacuum"
        return None
    except sqlite3.OperationalError as e:
        return f"{e}; compact later with: python cli.py vacuum"


# ------------------------------------------------------------------ step 6: scan
def scan(symbol: str, isin: str | None, name: str | None, company_id: int | None,
         conn: sqlite3.Connection | None = None) -> list[str]:
    """Every place that still holds the stock ([] = gone)."""
    cfg = get_config()
    paths = _paths(cfg)
    symbol = symbol.upper()
    own = conn is None
    if own:
        conn = sqlite3.connect(f"file:{Path(cfg.db_path).as_posix()}?mode=ro", uri=True,
                               timeout=30)
    word = word_re(symbol)
    found: list[str] = []
    try:
        for table, cols in _tables(conn).items():
            for c in cols:
                col = c[1]
                if col == "company_id" and company_id is not None:
                    n = conn.execute(f'SELECT COUNT(*) FROM "{table}" WHERE company_id = ?',
                                     (company_id,)).fetchone()[0]
                    if n:
                        found.append(f"database {table}.company_id = {company_id}: {n} rows")
                    continue
                needles = [symbol] + [x for x in (isin, name) if x]
                rows = conn.execute(
                    f'SELECT "{col}" FROM "{table}" WHERE typeof("{col}") = \'text\' AND ('
                    + " OR ".join(f'INSTR("{col}", ?) > 0' for _ in needles) + ")",
                    needles).fetchall()
                hits = [r[0] for r in rows if word.search(r[0]) or (isin and isin in r[0])
                        or (name and r[0] == name)]
                if hits:
                    found.append(f"database {table}.{col}: {len(hits)} rows "
                                 f"(e.g. {hits[0][:80]!r})")
    finally:
        if own:
            conn.close()

    # (file, look for the symbol too?). Other companies' folders are checked for the ISIN
    # only: their report text names other listed companies as customers, peers, suppliers.
    files: list[tuple[Path, bool]] = []
    data_dir = paths["data"]
    if data_dir.is_dir():
        for f in data_dir.rglob("*"):
            if f.is_file() and f.suffix.lower() in SCAN_SUFFIXES:
                files.append((f, f.parent == data_dir))
        if (data_dir / symbol).exists():
            found.append(f"{cfg.rel(data_dir / symbol)}/ still exists")
    files += [(paths[k], True) for k in ("queue", "equity", "holds_report", "taxonomy")
              if paths[k].is_file()]
    files += [(f, True) for f in _log_files(paths["logs"])]
    pat = word.pattern.encode()
    for f, by_symbol in files:
        try:
            data = f.read_bytes()
        except OSError as e:
            found.append(f"{cfg.rel(f)}: cannot read ({e})")
            continue
        if (by_symbol and re.search(pat, data)) or (isin and isin.encode() in data):
            found.append(cfg.rel(f))

    if isin:
        for f in (Path(cfg.db_path), Path(str(cfg.db_path) + "-wal")):
            if f.is_file() and isin.encode() in f.read_bytes():
                found.append(f"{cfg.rel(f)}: raw bytes still hold {isin} (run: python cli.py vacuum)")
    return found


# ------------------------------------------------------------------ step 7: block
def block(symbol: str, cfg=None) -> bool:
    """Add the symbol to exclude_symbols in config.yaml (comments kept) and to the running
    config. Returns False when it was already there."""
    import yaml
    cfg = cfg or get_config()
    symbol = symbol.upper()
    current = [str(s).upper() for s in (getattr(cfg, "exclude_symbols", None) or [])]
    if symbol not in current:
        cfg.exclude_symbols = list(getattr(cfg, "exclude_symbols", None) or []) + [symbol]
    path = _paths(cfg)["config"]
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    loaded = (yaml.safe_load(text) or {}) if text else {}
    if symbol in [str(s).upper() for s in (loaded.get("exclude_symbols") or [])]:
        return False
    entry = f"  - {symbol}    # deleted {datetime.now():%Y-%m-%d}\n"
    lines = text.splitlines(keepends=True)
    for i, line in enumerate(lines):
        m = re.match(r"exclude_symbols:\s*(\[\s*\])?\s*(#.*)?$", line.rstrip("\r\n"))
        if m:
            if m.group(1):   # "exclude_symbols: []" becomes a block list
                lines[i] = "exclude_symbols:" + (f"   {m.group(2)}" if m.group(2) else "") + "\n"
            lines.insert(i + 1, entry)
            break
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += ["\n", "# stocks never loaded, fetched or shown\n", "exclude_symbols:\n", entry]
    new = "".join(lines)
    check = yaml.safe_load(new) or {}
    if symbol not in [str(s).upper() for s in (check.get("exclude_symbols") or [])]:
        raise PurgeError("could not add the symbol to exclude_symbols in config.yaml; "
                         "add it by hand")
    tmp = path.with_name(path.name + ".purge-tmp")
    tmp.write_text(new, encoding="utf-8")
    os.replace(tmp, path)
    return True


# ------------------------------------------------------------------ the whole purge
def purge(conn: sqlite3.Connection, symbol: str, *, block_it: bool = False,
          prune_empty_nodes: bool = False, record: bool = True,
          compact: bool = True) -> dict[str, Any]:
    """Delete one stock completely. Returns the counts, the scan result and any problems.
    The database part is one transaction; files are touched only after it commits."""
    cfg = get_config()
    p = plan(conn, symbol)
    symbol = p["symbol"]
    counts = _delete_rows(conn, p)
    problems: list[str] = []
    retired: list[str] = []
    if prune_empty_nodes and p["empty_nodes"]:
        try:
            retired = _prune_empty(conn, [e["id"] for e in p["empty_nodes"]])
        except Exception as e:  # noqa: BLE001
            problems.append(f"retiring empty sectors failed: {e}")
    files = _clean_files(p, cfg)
    problems += files["problems"]
    problems += _refresh_reports(conn)
    vacuum_error = vacuum(conn) if compact else None
    if vacuum_error:
        problems.append(f"database not compacted: {vacuum_error}")
    blocked = False
    if block_it:
        try:
            blocked = block(symbol, cfg)
        except Exception as e:  # noqa: BLE001
            problems.append(f"block: {e}")
    left = scan(symbol, p["isin"], p["name"], p["company_id"], conn)
    rows = sum(counts.values())
    result = {
        "symbol": symbol, "name": p["name"], "rows": rows, "tables": counts,
        "files": files["files"], "bytes": files["bytes"], "lines": files["lines"],
        "retired_nodes": retired, "blocked": blocked, "left": left, "problems": problems,
        "elsewhere": p["elsewhere"], "ok": not left,
    }
    result["message"] = (
        f"{symbol} deleted: {rows} database rows, {files['files']} files "
        f"({_mb(files['bytes'])}), {files['lines']} lines from files. "
        + ("Scan: nothing left." if not left else f"Scan FAILED: {len(left)} places still hold it."))
    if record:
        _record(cfg, result)
    return result


def _record(cfg, result: dict[str, Any]) -> None:
    """logs/purge.log: the only record kept that the stock existed (--no-record skips it)."""
    logs = _paths(cfg)["logs"]
    try:
        logs.mkdir(parents=True, exist_ok=True)
        with open(logs / RECORD_LOG, "a", encoding="utf-8") as f:
            f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {result['symbol']}  rows={result['rows']} "
                    f"files={result['files']} bytes={result['bytes']} lines={result['lines']} "
                    f"scan={'clean' if result['ok'] else 'FAILED'}\n")
    except OSError:
        pass


def job_items_to_drop(symbol: str) -> re.Pattern:
    """Keys "<SYMBOL> <FY>" in api/jobs.py items."""
    return re.compile(rf"^{re.escape(symbol.upper())} FY\d+$")

