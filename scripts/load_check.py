"""API load check (B1): read routes while a pipeline job holds a write open.

    python scripts/load_check.py [--n 50]

Seeds a temporary demo database with every company in EQUITY_L.csv, opens a write
transaction in another thread (as a fetch / import job does) and keeps it open, then calls
/api/stocks, /api/tree and /api/meta n times each and prints p50 / p95 per route.
Target: p95 under 500 ms while the write is open.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

ROUTES = ("/api/stocks", "/api/tree", "/api/meta")
TARGET_MS = 500


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n", type=int, default=50, help="calls per route")
    args = ap.parse_args()

    from scripts.seed_demo import seed
    from stocksectors import companies, config, db

    tmp = Path(tempfile.mkdtemp(prefix="load_check_"))
    path = seed(tmp / "demo.db")
    os.environ["STOCKSECTORS_DB"] = str(path)
    config.set_config(None)
    conn = db.connect(path)
    companies.load_companies(conn, config.get_config().paths.equity_list)
    n = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    conn.close()
    db.init(path)

    from fastapi.testclient import TestClient
    from api.main import app
    client = TestClient(app)
    client.get("/api/meta")   # warm up

    held, release = threading.Event(), threading.Event()

    def writer() -> None:
        w = sqlite3.connect(str(path), timeout=30)
        w.execute("BEGIN IMMEDIATE")
        w.execute("INSERT INTO notes (company_id, body) SELECT id, 'load check' FROM companies LIMIT 1")
        held.set()
        release.wait()
        w.rollback()
        w.close()

    t = threading.Thread(target=writer)
    t.start()
    held.wait()
    print(f"{n:,} companies; a write transaction is open in another thread\n")
    worst = 0.0
    try:
        for route in ROUTES:
            times = []
            for _ in range(args.n):
                t0 = time.perf_counter()
                r = client.get(route)
                times.append((time.perf_counter() - t0) * 1000)
                if r.status_code != 200:
                    print(f"{route}: HTTP {r.status_code} {r.text[:200]}")
                    return 1
            times.sort()
            p50 = statistics.median(times)
            p95 = times[max(0, int(len(times) * 0.95) - 1)]
            worst = max(worst, p95)
            print(f"{route:14} p50 {p50:7.1f} ms   p95 {p95:7.1f} ms   max {times[-1]:7.1f} ms")
    finally:
        release.set()
        t.join()
    ok = worst < TARGET_MS
    print(f"\n{'OK' if ok else 'TOO SLOW'}: worst p95 {worst:.0f} ms (target < {TARGET_MS} ms)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
