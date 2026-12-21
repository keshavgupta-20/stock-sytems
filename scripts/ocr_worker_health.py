"""Readiness check of remote OCR from either side.

    # on an Ubuntu worker (as the stockocr user, with /etc/stocksectors/worker.env loaded):
    python scripts/ocr_worker_health.py worker
    # on the database VM (as the stocksectors user, with /etc/stocksectors/database.env loaded):
    python scripts/ocr_worker_health.py coordinator

worker:      Tesseract + eng data, PyMuPDF, scratch space, Blob read/write, Service Bus
             receive (same as python -m stocksectors.ocr_worker --health).
coordinator: config, Blob + Service Bus access with the VM identity, worker heartbeats,
             task counts (python cli.py ocr status gives the same numbers).
Exit code 0 = ready.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))


def coordinator() -> int:
    from stocksectors import ocr
    from stocksectors.azure_cloud import coordinator as coord_mod
    if not ocr.remote():
        print("FAIL config.yaml ocr.backend is not azure")
        return 1
    if not ocr.available():
        print(f"FAIL {ocr.unavailable_reason()}")
        return 1
    coord = coord_mod.get()
    ok = True
    try:
        coord.blobs.list_names(coord.settings.reports_container, "_probe_")
        print("OK   blob access (annual-reports)")
    except Exception as e:
        ok = False
        print(f"FAIL blob access: {e}")
    try:
        coord.dispatch_results(max_messages=50)
        print("OK   service bus receive (ocr-results)")
    except Exception as e:
        ok = False
        print(f"FAIL service bus: {e}")
    s = coord.status()
    healthy = [w for w in s["workers"] if w["healthy"]]
    print(f"{'OK  ' if healthy else 'WARN'} workers healthy: {len(healthy)} of {len(s['workers'])}")
    for w in s["workers"]:
        print(f"       {w.get('worker_id')}: seen {w['age_seconds']} s ago, build {w.get('build')}, "
              f"tesseract {w.get('tesseract')}")
    builds = {w.get("build") for w in healthy}
    if len(builds) > 1:
        ok = False
        print(f"FAIL workers run different builds: {sorted(map(str, builds))}")
    print(f"     tasks: {s['tasks']}")
    return 0 if ok else 1


def main() -> int:
    which = sys.argv[1] if len(sys.argv) > 1 else "worker"
    if which == "coordinator":
        return coordinator()
    from stocksectors import ocr_worker
    return ocr_worker.main(["--health"])


if __name__ == "__main__":
    sys.exit(main())
