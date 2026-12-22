"""Whole-report extraction on an OCR worker VM (ocr.backend: azure,
ocr.remote.extract_on_worker: true).

Without it the workers only OCR pages and the database VM does the rest. With it the
database VM hands a whole report to a worker and only records what came back:

    database VM                         OCR worker (4 vCPU, Tesseract)
    -----------                         ------------------------------
    build_task: PDF parts, SHA-256,     downloads the parts (and the OCR cache),
    company name/series, expected       checks every SHA-256, then runs in a fresh
    size, the other year's page count,  process (python -m stocksectors.remote_extract):
    the NSE link, the config      --->  checks V1-V6, OCR of scanned pages and
                                        pictures, page selection, pages_<FY>.txt,
                                        selection_<FY>.csv, ocr_<FY>.json
    apply: writes those files into  <---  outcome + files (result JSON in Blob Storage)
    data/<SYMBOL>/, sets the stage;
    holds.check_and_extract then makes
    the holds exactly as before

The checks and the extraction are the same code as on the laptop (:func:`run_steps`,
used by holds.check_and_extract on every machine); the worker runs them against a
throw-away SQLite file holding only this company, so it never sees the real database.
A worker never decides about holds: it returns what the checks found and the database VM
applies the business rules. The job travels through the ``ocr_tasks`` table and the
queues as an OCR task with mode ``extract`` (azure_cloud/coordinator.py), so publishing,
retries, dead letters and the leader VM work as they do for page OCR.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

from . import db, extract, validate
from .config import get_config

log = logging.getLogger(__name__)

JOB_FILE = "job.json"
OUTCOME_FILE = "outcome.json"
PLACEHOLDER_STAGE = "remote_extract"   # the worker's stage row before extraction touched it
STAGES_FROM_WORKER = ("downloaded", "needs_ocr", "extracted")
# config sections the worker must not take from the database VM (its own machine's)
_LOCAL_ONLY = {"paths", "azure", "root"}
_LOCAL_OCR = {"tessdata", "backend", "workers"}


# ------------------------------------------------------------------ shared
def run_steps(conn: sqlite3.Connection, symbol: str, fy: str, paths: list[Path],
              force_checks: bool, ctx) -> dict:
    """Checks V1-V6 (unless ``force_checks``), then extraction. Returns what happened:
    {"kind": "validate_failed", "code", "detail"} | {"kind": "extract_error", "message"}
    | {"kind": "stage", "stage"}. Raises ocr.OcrPending while remote page OCR is busy.
    No hold is made here: the caller (holds.check_and_extract) does that."""
    try:
        if not force_checks:
            # full-page OCR (scanned / badly encoded pages) is merged before the checks run
            result = validate.validate_report(conn, symbol, fy, paths, ctx=ctx)
            if not result.ok:
                return {"kind": "validate_failed", "code": result.failures[0].code,
                        "detail": result.detail()}
        # picture OCR is only planned for reports that passed the checks
        stage = extract.extract_company(conn, symbol, fy, force=True, ctx=ctx)
    except extract.ExtractError as e:
        return {"kind": "extract_error", "message": str(e)}
    return {"kind": "stage", "stage": stage}


def _plain(value):
    """Config namespaces -> JSON-able dicts."""
    if isinstance(value, Path):
        return str(value)
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return {k: _plain(v) for k, v in vars(value).items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


# ------------------------------------------------------------------ database VM
def enabled() -> bool:
    """Whole reports go to the OCR workers (azure backend, extract_on_worker on)."""
    from . import ocr
    if not (ocr.enabled() and ocr.remote()):
        return False
    return bool(getattr(get_config().ocr.remote, "extract_on_worker", False))


def config_snapshot() -> dict:
    """The settings that change the outcome, as the database VM has them. Paths, Azure
    names and the machine's own Tesseract settings stay the worker's."""
    out = {k: v for k, v in _plain(get_config()).items() if k not in _LOCAL_ONLY}
    out["ocr"] = {k: v for k, v in out.get("ocr", {}).items() if k not in _LOCAL_OCR}
    return out


def app_build() -> str:
    """The code version: a result made by other code is not reused (part of the key)."""
    from .ocr_worker import build_id
    return build_id()


def build_job(conn: sqlite3.Connection, company: sqlite3.Row, fy: str, paths: list[Path],
              force_checks: bool, reports_container: str) -> dict:
    """Everything a worker needs to extract the report, and nothing from elsewhere."""
    import pymupdf
    from . import ocr
    from .azure_cloud import contracts as c
    symbol = company["symbol"]
    fingerprint = ocr.report_fingerprint(paths)
    parts, pages = [], 0
    for i, p in enumerate(paths):
        try:
            with pymupdf.open(str(p)) as doc:
                pages += doc.page_count
        except Exception:          # a broken file: the worker's check V1 says so
            pass
        parts.append({"part_index": i, "name": p.name, "sha256": ocr.file_sha256(p),
                      "bytes": p.stat().st_size,
                      "blob": c.blob_ref(reports_container,
                                         c.source_blob_name(symbol, fy, fingerprint, i))})
    status = db.get_stage(conn, company["id"], fy)
    job = {"symbol": symbol, "fy": fy, "report_fingerprint": fingerprint,
           "company": {"name": company["name"], "series": company["series"]},
           "expected_bytes": status["expected_bytes"] if status is not None else None,
           "other_year_pages": validate.other_year_pages(symbol, fy),
           "nse_listed": validate.nse_listed_file(symbol, fy, paths),
           "force_checks": bool(force_checks), "page_count": pages,
           "build": app_build(), "config": config_snapshot(), "parts": parts}
    cache = ocr.cache_file(symbol, fy)
    if cache.exists():
        sha = ocr.file_sha256(cache)
        job["cache"] = {"sha256": sha, "blob": c.blob_ref(
            reports_container, f"{symbol}/{fy}/{fingerprint}/ocr-cache-{sha[:16]}.json")}
    return job


def build_task(conn: sqlite3.Connection, company: sqlite3.Row, fy: str, paths: list[Path],
               force_checks: bool, reports_container: str):
    import uuid
    from . import ocr
    from .azure_cloud import contracts as c
    cfg = get_config().ocr
    job = build_job(conn, company, fy, paths, force_checks, reports_container)
    first = job["parts"][0]
    common = dict(source_sha256=first["sha256"], report_fingerprint=job["report_fingerprint"],
                  part_index=0, pages=[], mode=c.EXTRACT, dpi=int(cfg.dpi),
                  language=cfg.language)
    key = c.idempotency_key(profile=ocr.profile_version(), job=job, **common)
    return c.OcrTask(task_id=str(uuid.uuid4()), idempotency_key=key, symbol=company["symbol"],
                     fiscal_year=fy, source_blob=first["blob"],
                     ocr_profile_version=ocr.profile_version(), job=job, **common)


def run(conn: sqlite3.Connection, company: sqlite3.Row, fy: str, paths: list[Path],
        force_checks: bool = False) -> dict:
    """Send the report to a worker (once: the job's key is reused while it is queued) and
    apply its outcome when it is in. Returns the outcome like :func:`run_steps`; raises
    ocr.OcrPending while the job is queued or running (a machine stage, not a hold)."""
    from . import ocr
    from .azure_cloud import coordinator
    coord = coordinator.get()
    task = build_task(conn, company, fy, paths, force_checks, coord.settings.reports_container)
    # the same job may be recorded already, also under an older key (planned before an
    # update of the app): its result is used, the report is not sent again
    same = coord.find_extract_job(company["id"], fy, task.job)
    key = same["idempotency_key"] if same is not None else task.idempotency_key
    if same is None:
        coord.submit(company["id"], [task], paths)
    row = coord.wait([key], ocr.remote_wait_seconds(), noun="extraction jobs")[0]
    symbol = company["symbol"]
    if row["status"] != "completed":       # dead_letter / cancelled: gave up for good
        coord.forget(task_id=row["task_id"])   # resume plans a fresh job
        return {"kind": "extract_error",
                "message": f"{symbol} {fy}: the OCR worker could not extract the report "
                           f"({row['last_error'] or row['status']}). To try again: "
                           f"python cli.py resume {symbol} --fy {fy}"}
    result = coord.read_result(row)
    outcome = dict(result.outcome or {})
    apply(conn, company, fy, outcome)
    # applied (files and stage now hold it): drop its rows and any queued copy
    coord.forget_extract_jobs(company["id"], fy, task.job)
    log.info("%s %s extracted by %s: %s", symbol, fy, result.worker_id, outcome.get("kind"))
    return outcome


def apply(conn: sqlite3.Connection, company: sqlite3.Row, fy: str, outcome: dict) -> list[str]:
    """Write the worker's files into data/<SYMBOL>/ and set the stage it reached.
    Only plain file names of this year are written, never a PDF. Returns the names."""
    from .azure_cloud.contracts import _FILE_NAME
    folder = get_config().paths.data / company["symbol"]
    folder.mkdir(parents=True, exist_ok=True)
    written = []
    for name, text in sorted((outcome.get("files") or {}).items()):
        if fy not in name or not _FILE_NAME.fullmatch(name) or name.lower().endswith(".pdf") \
                or name.startswith("."):
            log.warning("worker file %r for %s %s ignored", name, company["symbol"], fy)
            continue
        tmp = folder / f".{name}.part"
        tmp.write_text(text, encoding="utf-8", newline="")
        os.replace(tmp, folder / name)
        written.append(name)
    row = outcome.get("stage_row")
    if row and row.get("stage") in STAGES_FROM_WORKER:
        db.set_stage(conn, company["id"], fy, row["stage"], row.get("message"),
                     row.get("report_path"))
    return written


# ------------------------------------------------------------------ OCR worker
def _files(folder: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()} \
        if folder.exists() else {}


def run_job(jobdir: Path) -> dict:
    """Extract the report in ``jobdir`` (job.json + data/<SYMBOL>/<parts>). Run in a fresh
    process: it replaces the active config. Writes and returns the outcome."""
    from . import ocr
    from .config import _merge, make_config, set_config
    from .report_context import ReportContext
    jobdir = Path(jobdir).resolve()
    job = json.loads((jobdir / JOB_FILE).read_text(encoding="utf-8"))
    symbol, fy = job["symbol"], job["fy"]
    local = {"paths": {"data": str(jobdir / "data"), "db": str(jobdir / "work.db")},
             "ocr": {"backend": "local", "tessdata": job.get("tessdata") or "",
                     "workers": int(job.get("ocr_processes") or os.cpu_count() or 1)}}
    cfg = make_config(overrides=_merge(job["config"], local), root=jobdir)
    set_config(cfg)
    started = time.monotonic()
    conn = db.connect(jobdir / "work.db")
    try:
        cid = conn.execute(
            "INSERT INTO companies (symbol, name, isin, series) VALUES (?, ?, ?, ?)",
            (symbol, job["company"]["name"], f"REMOTE-{symbol}",
             job["company"].get("series"))).lastrowid
        conn.execute("INSERT INTO pipeline_status (company_id, fiscal_year, stage, "
                     "expected_bytes, updated_at) VALUES (?, ?, ?, ?, ?)",
                     (cid, fy, PLACEHOLDER_STAGE, job.get("expected_bytes"), db.now()))
        conn.commit()
        folder = cfg.paths.data / symbol
        paths = extract.report_parts(folder, fy)
        if [p.name for p in paths] != [p["name"] for p in job["parts"]]:
            raise RuntimeError(f"report parts {[p.name for p in paths]} do not match the job")
        ctx = ReportContext(symbol, fy, paths, precomputed={
            "other_year_pages": job.get("other_year_pages"),
            "nse_listed": job.get("nse_listed")})
        before = _files(folder)
        outcome = run_steps(conn, symbol, fy, paths, bool(job.get("force_checks")), ctx)
        row = db.get_stage(conn, cid, fy)
    finally:
        conn.close()
    if row is not None and row["stage"] != PLACEHOLDER_STAGE:
        outcome["stage_row"] = {"stage": row["stage"], "message": row["message"],
                                "report_path": row["report_path"]}
    files = {}
    for name, data in _files(folder).items():
        if name.lower().endswith(".pdf") or before.get(name) == data or fy not in name:
            continue
        try:
            files[name] = data.decode("utf-8")
        except UnicodeDecodeError:
            log.warning("%s is not UTF-8 text; not returned", name)
    outcome["files"] = files
    outcome["seconds"] = round(time.monotonic() - started, 1)
    outcome["ocr_backend"] = "local" if ocr.available() else "unavailable"
    (jobdir / OUTCOME_FILE).write_text(json.dumps(outcome, ensure_ascii=False), encoding="utf-8")
    return outcome


def main(argv: list[str] | None = None) -> int:
    """python -m stocksectors.remote_extract <jobdir> (started by the OCR worker)."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: python -m stocksectors.remote_extract <jobdir>", file=sys.stderr)
        return 2
    # this process extracts with local Tesseract and its own throw-away database
    os.environ["STOCKSECTORS_OCR_BACKEND"] = "local"
    for name in ("STOCKSECTORS_DB", "STOCKSECTORS_ROLE"):
        os.environ.pop(name, None)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run_job(Path(args[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
