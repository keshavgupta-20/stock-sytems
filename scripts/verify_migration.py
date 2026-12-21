"""Check a moved database (and data folder) against the report taken before the move.

    # before the move (source machine), app stopped:
    python scripts/backup_sqlite.py --out backups/sectors_azure_migration.db --counts before.json
    python scripts/verify_migration.py manifest --data data --out data_manifest.json
    # after the move (target machine):
    python scripts/verify_migration.py db /srv/stocksectors/app/db/sectors.db --expect before.json
    python scripts/verify_migration.py data /srv/stocksectors/app/data --expect data_manifest.json

`db` runs PRAGMA integrity_check and foreign_key_check and compares row counts table by
table (a fixed list, see backup_sqlite.COUNT_TABLES). `manifest` / `data` compare every file
of the data folder by relative path, size and SHA-256. Exit code 0 = identical.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from backup_sqlite import check  # noqa: E402

SKIP_DIRS = {"__pycache__", ".tmp"}


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def manifest(folder: Path) -> dict[str, dict]:
    out = {}
    for p in sorted(folder.rglob("*")):
        if p.is_file() and not SKIP_DIRS & set(p.relative_to(folder).parts) \
                and not p.name.endswith(".tmp"):
            out[p.relative_to(folder).as_posix()] = {"size": p.stat().st_size, "sha256": _sha(p)}
    return out


def verify_db(path: Path, expect: Path | None) -> int:
    report = check(path)
    print(f"integrity: {report['integrity']}; foreign key errors: {report['foreign_key_errors']}")
    bad = report["integrity"] != "ok" or report["foreign_key_errors"] > 0
    before = json.loads(expect.read_text(encoding="utf-8"))["counts"] if expect else {}
    for table, n in report["counts"].items():
        want = before.get(table, n)
        # a table the old database did not have yet (schema migration) is allowed to be new
        same = want == n or (want is None and n is not None)
        print(f"  {'OK  ' if same else 'DIFF'} {table}: {n} (before: {want})")
        bad |= not same
    print("RESULT:", "FAILED" if bad else "identical")
    return 1 if bad else 0


def verify_data(folder: Path, expect: Path) -> int:
    want = json.loads(expect.read_text(encoding="utf-8"))
    have = manifest(folder)
    missing = sorted(set(want) - set(have))
    extra = sorted(set(have) - set(want))
    changed = sorted(k for k in set(want) & set(have) if want[k] != have[k])
    for label, items in (("missing", missing), ("changed", changed), ("extra", extra)):
        print(f"{label}: {len(items)}")
        for k in items[:20]:
            print(f"  {k}")
    print(f"files compared: {len(want)}; RESULT:",
          "FAILED" if missing or changed else "identical" + (" (extra files present)" if extra else ""))
    return 1 if missing or changed else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("db")
    d.add_argument("path")
    d.add_argument("--expect", help="JSON from backup_sqlite.py --counts")
    m = sub.add_parser("manifest")
    m.add_argument("--data", required=True)
    m.add_argument("--out", required=True)
    v = sub.add_parser("data")
    v.add_argument("path")
    v.add_argument("--expect", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "db":
        return verify_db(Path(args.path), Path(args.expect) if args.expect else None)
    if args.cmd == "manifest":
        files = manifest(Path(args.data))
        Path(args.out).write_text(json.dumps(files, indent=1), encoding="utf-8")
        print(f"{len(files)} files, {sum(f['size'] for f in files.values()):,} bytes -> {args.out}")
        return 0
    return verify_data(Path(args.path), Path(args.expect))


if __name__ == "__main__":
    sys.exit(main())
