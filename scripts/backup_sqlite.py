"""Consistent SQLite backup with the SQLite Backup API (safe while the app runs).

    python scripts/backup_sqlite.py                       # db -> backups/sectors_<time>.db
    python scripts/backup_sqlite.py --out /srv/stocksectors/backups/sectors_final.db
    python scripts/backup_sqlite.py --upload              # also to Blob processing-backups
    python scripts/backup_sqlite.py --counts counts.json  # write row counts for verify_migration

Never copy a live WAL database file by hand: the copy can miss committed pages. The
backup is checked with PRAGMA integrity_check and foreign_key_check before it is kept.
Upload uses the VM's managed identity (requirements-azure.txt); no keys.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Fixed list (never user input): the tables compared before and after a move.
COUNT_TABLES = ("companies", "taxonomy_nodes", "node_aliases", "company_links",
                "company_financials", "proposals", "holds", "waiting", "pipeline_status",
                "company_checks", "segment_facts", "notes", "ocr_tasks", "processing_runs")


def row_counts(conn: sqlite3.Connection) -> dict[str, int | None]:
    have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    return {t: (conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] if t in have else None)
            for t in COUNT_TABLES}


def check(path: Path) -> dict:
    """integrity_check, foreign_key_check and row counts of a database file."""
    conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    try:
        return {"integrity": conn.execute("PRAGMA integrity_check").fetchone()[0],
                "foreign_key_errors": len(conn.execute("PRAGMA foreign_key_check").fetchall()),
                "counts": row_counts(conn)}
    finally:
        conn.close()


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def backup(source: Path, out: Path) -> dict:
    if not source.exists():
        raise FileNotFoundError(source)
    if out.exists():
        raise FileExistsError(f"{out} exists; choose another --out (backups are never overwritten)")
    out.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source.resolve().as_posix()}?mode=ro", uri=True, timeout=60)
    dst = sqlite3.connect(str(out))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    report = check(out)
    if report["integrity"] != "ok" or report["foreign_key_errors"]:
        bad = out.with_suffix(".FAILED.db")
        out.replace(bad)
        raise RuntimeError(f"backup failed its checks ({report}); kept as {bad} for inspection")
    report.update(source=str(source), backup=str(out), bytes=out.stat().st_size,
                  sha256=sha256(out), created_at=datetime.now().isoformat(timespec="seconds"))
    return report


def upload(path: Path, report: dict) -> str:
    from stocksectors.azure_cloud import settings
    from stocksectors.azure_cloud.blob_storage import make_blob_store
    s = settings.load()
    if s.problem():
        raise RuntimeError(f"Azure is not configured: {s.problem()}")
    blobs = make_blob_store(s)
    name = f"sqlite/{path.name}"
    if not blobs.upload_file(s.backup_container, name, path, overwrite=False):
        raise FileExistsError(f"{s.backup_container}/{name} already exists")
    blobs.upload_bytes(s.backup_container, name + ".json", json.dumps(report, indent=2).encode(),
                       overwrite=False)
    return f"{s.backup_container}/{name}"


def main(argv: list[str] | None = None) -> int:
    from stocksectors.config import get_config
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--db", help="source database (default: STOCKSECTORS_DB / config.yaml)")
    ap.add_argument("--out", help="backup file (default backups/sectors_<time>.db)")
    ap.add_argument("--upload", action="store_true", help="also upload to Blob processing-backups")
    ap.add_argument("--counts", help="write the check report (counts, sha256) to this JSON file")
    args = ap.parse_args(argv)
    source = Path(args.db) if args.db else Path(get_config().db_path)
    out = Path(args.out) if args.out else (
        ROOT / "backups" / f"sectors_{datetime.now():%Y%m%d_%H%M%S}.db")
    report = backup(source, out)
    print(f"Backup: {out} ({report['bytes']:,} bytes, sha256 {report['sha256'][:16]}…)")
    print(f"integrity: {report['integrity']}; foreign key errors: {report['foreign_key_errors']}")
    for t, n in report["counts"].items():
        print(f"  {t}: {'—' if n is None else n}")
    if args.counts:
        Path(args.counts).write_text(json.dumps(report, indent=2), encoding="utf-8")
        print(f"Report written: {args.counts}")
    if args.upload:
        print(f"Uploaded: {upload(out, report)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
