"""Stock Sectors REST API (FastAPI) for the React UI.

Run:  python -m uvicorn api.main:app --port 8000
The Express server (server/index.js) starts this for you and proxies /api to it.

Every endpoint calls the same backend functions as the CLI and the old Streamlit UI
(stocksectors.ui_data, holds, importer, manual, proposals, taxonomy, ...). Long work
(fetch, extract, import) runs as a background job with a live event stream: see jobs.py.
"""
from __future__ import annotations

import asyncio
import json
import math
import os
import sys
import filecmp
import tempfile
import threading
import uuid

import pymupdf
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile  # noqa: E402
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from stocksectors import (cleanup, companies, db, download, extract, holds, importer,  # noqa: E402
                          locks, manual, pipeline, proposals, purge, taxonomy, ui_data, validate, waiting)
from stocksectors.config import get_config  # noqa: E402
from stocksectors.errors import UserError  # noqa: E402
from stocksectors.holds import HoldError  # noqa: E402
from stocksectors.proposals import ProposalError  # noqa: E402
from stocksectors.taxonomy import TreeError  # noqa: E402

from .internal import router as internal_router  # noqa: E402
from .jobs import Job, JobConflict, jobs  # noqa: E402
from .logs import log  # noqa: E402

app = FastAPI(title="Stock Sectors API", version="1.0")
app.include_router(internal_router)   # /internal/ocr: the OCR leader VM only (role database)


@app.on_event("startup")
def _hello() -> None:
    cfg = get_config()
    db.init(cfg.db_path)   # schema, migrations, WAL: once, not per request (B1)
    log.info("API ready · database %s · data folder %s · logs also in logs/api.log",
             cfg.rel(cfg.db_path), cfg.rel(cfg.paths.data))
    try:   # downloads cut off by the last shutdown or crash: show them as holds
        conn = db.connect(cfg.db_path, check_same_thread=False)
        try:
            stuck = holds.hold_stuck(conn)
        finally:
            conn.close()
        if stuck:
            log.warning("startup: %d downloads did not finish last time -> on hold "
                        "(download_interrupted): %s", len(stuck), ", ".join(stuck[:15]))
    except Exception:   # never stop the API for this
        log.exception("startup: check for unfinished downloads failed")
    try:   # imported reports a manifest path mix-up set back to 'downloaded': restore
        from stocksectors import pipeline
        conn = db.connect(cfg.db_path, check_same_thread=False)
        try:
            fixed = pipeline.repair_reset_imports(conn)
        finally:
            conn.close()
        if fixed:
            log.warning("startup: %d imported report(s) had been set back to 'downloaded'; "
                        "status restored: %s", len(fixed), ", ".join(fixed[:15]))
    except Exception:
        log.exception("startup: status repair failed")
    try:   # runs the last process left running: shown again, as interrupted
        n = jobs.recover()
        if n:
            log.warning("startup: %d run(s) were interrupted by the last shutdown", n)
    except Exception:
        log.exception("startup: run history not loaded")
    try:   # remote OCR: consume results in the background; finish reports left waiting
        from stocksectors import ocr
        if ocr.remote() and ocr.available():
            from stocksectors.azure_cloud import coordinator
            coord = coordinator.get()
            if coord.role == "database":
                log.info("remote OCR: database role; the OCR leader VM handles the queues")
            else:
                coord.start_background()
                log.info("remote OCR: result dispatcher started")
            start_ocr_drain()
        elif ocr.remote():
            log.warning("remote OCR selected but not configured: %s", ocr.unavailable_reason())
    except JobConflict as e:
        log.warning("startup: reports waiting for OCR not resumed yet: %s", e)
    except Exception:
        log.exception("startup: remote OCR could not start")
    try:   # holds made before OCR existed (or without Tesseract): check them again with OCR
        start_ocr_recheck()
    except JobConflict as e:
        log.warning("startup: OCR re-check of held reports not started: %s", e)
    except Exception:
        log.exception("startup: OCR re-check of held reports could not start")


def _ocr_recheck_work(job: Job, conn) -> str:
    counts: dict[str, int] = {}

    def item(sym, fy, stage):
        counts[stage] = counts.get(stage, 0) + 1
        company = db.company_by_symbol(conn, sym)
        row = db.get_stage(conn, company["id"], fy) if company else None
        job.emit("on_hold" if stage == "on_hold" else "done_item", symbol=sym, fy=fy,
                 stage=stage, detail=row["message"] if row is not None else None)
        log.info("OCR re-check: %s %s -> %s", sym, fy, stage)
    from stocksectors import ocr
    # remote OCR: submit every held report's pages at once instead of waiting per report;
    # a report whose OCR is still running keeps its hold until the next re-check
    wait = 0 if ocr.remote() else None
    if wait is None:
        done = holds.recheck_with_ocr(conn, on_item=item)
    else:
        with ocr.remote_wait(wait):
            done = holds.recheck_with_ocr(conn, on_item=item)
    return (f"Re-checked {len(done)} held reports with OCR: "
            + (", ".join(f"{k} {v}" for k, v in counts.items()) or "nothing to do"))


def start_ocr_recheck():
    """Start a background job that re-checks held scanned reports with OCR (None: nothing)."""
    from stocksectors import ocr
    if not ocr.available() or jobs.running("extract"):
        return None
    job = jobs.start("extract", "Re-check held scanned reports with OCR", {}, _ocr_recheck_work)
    log.info("startup: re-checking held scanned reports with OCR (job #%d)", job.id)
    return job


def _emit_stage(job: Job, conn, sym: str, fy: str, stage: str) -> None:
    company = db.company_by_symbol(conn, sym)
    row = db.get_stage(conn, company["id"], fy) if company else None
    detail = row["message"] if row is not None else None
    kind = ("on_hold" if stage == "on_hold" else
            "ocr_waiting" if stage in pipeline.OCR_WAIT_STAGES else "done_item")
    job.emit(kind, symbol=sym, fy=fy, stage=stage, detail=detail)


def _drain(job: Job, conn, counts: dict[str, int] | None = None) -> list:
    """Phase 2 of extraction with remote OCR: finish reports as their OCR comes back."""
    waiting = holds.ocr_waiting_reports(conn)
    if not waiting:
        return []
    job.log(f"{len(waiting)} report(s) waiting for the OCR workers; finishing them as "
            "results come back (stop the job to leave them waiting: they resume later)")

    def item(sym, fy, stage):
        if counts is not None:
            counts[stage] = counts.get(stage, 0) + 1
            counts["ocr_pending"] = max(0, counts.get("ocr_pending", 0) - 1)
        _emit_stage(job, conn, sym, fy, stage)

    done = holds.drain_ocr_pending(conn, on_item=item, should_stop=lambda: job.stop_requested)
    left = holds.ocr_waiting_reports(conn)
    job.progress = {**job.progress, "ocr_waiting": len(left)}
    return done


def _ocr_drain_work(job: Job, conn) -> str:
    counts: dict[str, int] = {}
    done = _drain(job, conn, counts)
    left = len(holds.ocr_waiting_reports(conn))
    return (f"Finished {len(done)} report(s) after remote OCR"
            + (f": {', '.join(f'{k} {v}' for k, v in counts.items() if v)}" if counts else "")
            + (f"; {left} still waiting" if left else ""))


def start_ocr_drain():
    """Start a job that finishes reports waiting for remote OCR (None: none waiting)."""
    from stocksectors import ocr
    if not ocr.remote() or jobs.running("extract"):
        return None
    conn = db.connect(get_config().db_path, check_same_thread=False)
    try:
        waiting = holds.ocr_waiting_reports(conn)
    finally:
        conn.close()
    if not waiting:
        return None
    job = jobs.start("extract", f"Finish {len(waiting)} reports waiting for OCR", {},
                     _ocr_drain_work)
    log.info("remote OCR: finishing %d waiting reports (job #%d)", len(waiting), job.id)
    return job
USER_ERRORS = (ProposalError, TreeError, HoldError, manual.ManualReportError,
               extract.ExtractError, UserError)


async def _user_error(request: Request, exc: Exception):
    """Known user errors -> 400 with the message as is (shown in the UI)."""
    log.warning("%s %s refused: %s", request.method, request.url.path, exc)
    return JSONResponse({"detail": str(exc)}, status_code=400)


async def _conflict(request: Request, exc: Exception):
    """A job of that kind is already running."""
    log.warning("%s %s refused: %s", request.method, request.url.path, exc)
    return JSONResponse({"detail": str(exc)}, status_code=409)


for _cls in USER_ERRORS:
    app.add_exception_handler(_cls, _user_error)
app.add_exception_handler(JobConflict, _conflict)


async def _server_error(request: Request, exc: Exception):
    """Anything else is a bug: log the traceback with an id, show the id to the user."""
    err_id = uuid.uuid4().hex[:6]
    log.error("error %s on %s %s", err_id, request.method, request.url.path,
              exc_info=(type(exc), exc, exc.__traceback__))
    return JSONResponse({"detail": f"Something went wrong (error id {err_id}). "
                                   f"Details are in logs/api.log.", "error_id": err_id},
                        status_code=500)


app.add_exception_handler(Exception, _server_error)


# ------------------------------------------------------------------ CSRF guard (B3)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "stocksectors"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _allowed_origin(origin: str) -> bool:
    """A page served from this machine (any port: the Express server, or Vite in dev),
    or one listed in STOCKSECTORS_ORIGINS (comma separated)."""
    extra = {o.strip().rstrip("/") for o in os.environ.get("STOCKSECTORS_ORIGINS", "").split(",")
             if o.strip()}
    if origin.rstrip("/") in extra:
        return True
    u = urlsplit(origin)
    return u.scheme in ("http", "https") and (u.hostname or "") in _LOCAL_HOSTS


@app.middleware("http")
async def _csrf_guard(request: Request, call_next):
    """Every request that changes something must carry X-Requested-With: stocksectors.
    A browser sends a custom header cross-site only after a CORS preflight, which this API
    never allows, so another web site cannot post here (e.g. a file upload form). Requests
    whose Origin is another site are refused too."""
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path.startswith("/api"):
        origin = request.headers.get("origin")
        if request.headers.get(CSRF_HEADER, "").lower() != CSRF_VALUE or \
                (origin and not _allowed_origin(origin)):
            log.warning("%s %s refused: missing CSRF header or foreign origin (%s)",
                        request.method, request.url.path, origin or "no origin")
            return JSONResponse({"detail": "Refused: this request did not come from the "
                                           "Stock Sectors app."}, status_code=403)
    return await call_next(request)


# ------------------------------------------------------------------ helpers
def get_conn() -> Iterator:
    """Read-write connection: for routes that change data (POST, PUT, DELETE)."""
    conn = db.connect(get_config().db_path, check_same_thread=False)
    try:
        yield conn
    finally:
        conn.close()


def get_read_conn() -> Iterator:
    """Read-only connection for GET routes: never takes the write lock, so a running
    job (fetch, extract, import) cannot block it (B1)."""
    conn = db.connect(get_config().db_path, check_same_thread=False, readonly=True)
    try:
        yield conn
    finally:
        conn.close()


def clean(obj: Any) -> Any:
    """JSON-safe copy: NaN/NA -> None, numpy scalars -> Python, DataFrame -> records."""
    if isinstance(obj, pd.DataFrame):
        return clean(obj.to_dict("records"))
    if isinstance(obj, dict):
        return {str(k): clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [clean(v) for v in obj]
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return None if math.isnan(f) or math.isinf(f) else f
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, Path):
        return str(obj)
    if obj is pd.NA or obj is pd.NaT:
        return None
    return obj


def _company(conn, company_id: int):
    row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
    if row is None:
        raise HTTPException(404, f"company #{company_id} not found")
    return row


def _symbol_row(conn, symbol: str):
    row = db.company_by_symbol(conn, symbol.upper())
    if row is None:
        raise HTTPException(404, f"{symbol}: not in the companies table")
    return row


def _fy(fy: str | None) -> str:
    years = list(get_config().years)
    if fy is None:
        return years[0]
    if fy not in years:
        raise HTTPException(400, f"{fy}: not a configured year ({', '.join(years)})")
    return fy


def _company_dir(symbol: str) -> Path:
    folder = (get_config().paths.data / symbol.upper()).resolve()
    if folder.parent != get_config().paths.data.resolve():
        raise HTTPException(400, "bad symbol")
    return folder


# ------------------------------------------------------------------ meta / sidebar
_queue_cache: dict = {}


def _queue_lines() -> int:
    """Lines in queue.txt, re-read only when the file changes (B7: meta is polled)."""
    path = get_config().paths.queue
    try:
        st = path.stat()
        stamp = (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return 0
    if _queue_cache.get("stamp") != stamp:
        _queue_cache.update(stamp=stamp, n=len(pipeline.read_queue(path)))
    return _queue_cache["n"]


class _ReadCache:
    """Finished JSON answers of the big read-only pages, reused until the database changes.

    SQLite's data_version changes whenever another connection commits, so one idle read-only
    connection per database tells whether an answer is still current. The version is read
    before computing: a commit during the computation makes the next request compute again."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._path: str | None = None
        self._conn = None
        self._answers: dict[str, tuple[int, bytes]] = {}
        self._busy: dict[str, threading.Lock] = {}

    def _version(self) -> int:
        path = str(get_config().db_path)
        with self._lock:
            if path != self._path:
                if self._conn is not None:
                    self._conn.close()
                self._answers.clear()
                self._conn = db.connect(path, check_same_thread=False, readonly=True)
                self._path = path
            return self._conn.execute("PRAGMA data_version").fetchone()[0]

    def get(self, key: str, compute: Callable[[], Any]) -> bytes:
        with self._lock:
            busy = self._busy.setdefault(key, threading.Lock())
        with busy:   # the same page asked twice at once is computed once
            version = self._version()
            hit = self._answers.get(key)
            if hit is None or hit[0] != version:
                hit = (version, JSONResponse(clean(compute())).body)
                self._answers[key] = hit
            return hit[1]


_read_cache = _ReadCache()


def _cached(key: str, compute: Callable[[], Any]) -> Response:
    return Response(_read_cache.get(key, compute), media_type="application/json")


@app.get("/api/meta")
def meta(conn=Depends(get_read_conn)):
    cfg = get_config()
    foot = ui_data.footer(conn)
    return clean({"years": list(cfg.years), "db_path": cfg.rel(cfg.db_path),
                  "companies": foot["companies"], "last_import": foot["last_import"],
                  "pending_proposals": conn.execute(
                      "SELECT COUNT(*) FROM proposals WHERE status='pending'").fetchone()[0],
                  "open_holds": ui_data.open_holds_count(conn),
                  **waiting.counts(conn),
                  "stages": pipeline.STAGES, "vscode_instruction": pipeline.VSCODE_INSTRUCTION,
                  "queue_lines": _queue_lines(),
                  "share_move_points": cfg.alerts.share_move_points,
                  "running_jobs": [j.public() for j in jobs.running()]})


@app.get("/api/stocks")
def stocks(conn=Depends(get_read_conn)):
    """Every company in one list, whatever its sector (All stocks page)."""
    return _cached("stocks", lambda: ui_data.all_stocks(conn))


@app.get("/api/companies")
def company_list(conn=Depends(get_read_conn)):
    return _cached("companies", lambda: ui_data.company_options(conn))


# ------------------------------------------------------------------ dashboard
_WORK_COUNTS: dict[tuple, tuple[float, int, int]] = {}
WORK_COUNTS_TTL = 30.0  # seconds


def _work_counts(conn) -> tuple[int, int]:
    """(reports to extract, files to import) for the dashboard buttons. Counting means
    checking every folder in data/ (seconds with thousands of stocks), so the counts are
    kept for WORK_COUNTS_TTL seconds; the jobs themselves always recount."""
    import time
    cfg = get_config()
    key = (str(cfg.paths.db), str(cfg.paths.data))
    hit = _WORK_COUNTS.get(key)
    if hit and time.monotonic() - hit[0] < WORK_COUNTS_TTL:
        return hit[1], hit[2]
    counts = (len(ui_data.downloaded_targets(conn)), len(importer.files_to_import(conn)))
    _WORK_COUNTS[key] = (time.monotonic(), *counts)
    return counts


@app.get("/api/dashboard")
def dashboard(conn=Depends(get_read_conn)):
    """Both years on one page: stage counts per year and sector growth."""
    def compute():
        years = list(get_config().years)
        counts = {y: dict(zip(*[ui_data.stage_counts(conn, y)[c] for c in ("stage", "count")]))
                  for y in years}
        return {"years": years, "metrics": ui_data.dashboard_metrics(conn, years[0]),
                "stage_counts": [{"stage": st, **{y: counts[y].get(st, 0) for y in years}}
                                 for st in pipeline.STAGES],
                "sectors": ui_data.sector_growth(conn),
                "latest_imports": ui_data.latest_imports(conn, 10),
                "alerts": ui_data.alerts(conn, 20)}
    page = json.loads(_read_cache.get("dashboard", compute))
    # files on disk, not only the database: counted apart
    page["to_extract"], page["to_import"] = _work_counts(conn)
    return page


@app.get("/api/report.xlsx")
def report_xlsx(fy: str | None = None, conn=Depends(get_read_conn)):
    fy = _fy(fy)
    return Response(ui_data.classification_report(conn, fy),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="sector_report_{fy}.xlsx"'})


# ------------------------------------------------------------------ sector tree
@app.get("/api/tree")
def tree(conn=Depends(get_read_conn)):
    """Every approved node with companies, revenue of both years and growth
    (the client builds the tree)."""
    def compute():
        t = ui_data.tree_combined(conn)
        parents = {n["parent_id"] for n in t["nodes"] if n["parent_id"] is not None}
        aliases = ui_data.node_aliases(conn)
        for n in t["nodes"]:
            n["has_children"] = n["node_id"] in parents
            n["aliases"] = aliases.get(n["node_id"], [])
        return t
    return _cached("tree", compute)


@app.get("/api/tree/companies")
def tree_companies(min_share: float = 0.0, conn=Depends(get_read_conn)):
    """The stocks of every leaf node in one call: {node_id: [company rows]} (B5)."""
    def compute():
        return {str(k): v for k, v in ui_data.leaf_companies_combined(conn, min_share).items()}
    # only the page's own request is kept: other min_share values would pile up
    return clean(compute()) if min_share else _cached("tree/companies", compute)


@app.get("/api/tree/nodes/{node_id}")
def node(node_id: int, conn=Depends(get_read_conn)):
    d = ui_data.node_detail(conn, node_id, sorted(get_config().years)[-1])
    if not d:
        raise HTTPException(404, f"node #{node_id} not found")
    return clean(d | {"node_id": node_id})


@app.get("/api/tree/nodes/{node_id}/companies")
def node_companies(node_id: int, min_share: float = 0.0, conn=Depends(get_read_conn)):
    """Companies with a business in this node or anywhere below it, both years."""
    return clean(ui_data.node_companies_combined(conn, node_id, min_share))


@app.get("/api/nodes/options")
def node_options(level: int | None = None, conn=Depends(get_read_conn)):
    return clean(ui_data.node_options(conn, level))


class NameBody(BaseModel):
    name: str


class MoveBody(BaseModel):
    parent_id: int | None = None


class TargetBody(BaseModel):
    target_id: int


class NodeCreateBody(BaseModel):
    parent_id: int | None = None      # None = a new sector
    name: str
    description: str | None = None
    aliases: list[str] = []


@app.get("/api/nodes/similar")
def node_similar(name: str, parent_id: int | None = None, conn=Depends(get_read_conn)):
    """Existing nodes at the level a new node would get, closest names first (reuse before
    create). Also gives that level, or why nothing can be added there."""
    try:
        level = taxonomy.new_node_level(conn, parent_id)
    except TreeError as e:
        return {"level": None, "refused": str(e), "matches": []}
    matches = taxonomy.closest_matches(conn, name, level, 5) if name.strip() else []
    return {"level": level, "refused": None, "matches": matches}


@app.post("/api/nodes")
def node_create(body: NodeCreateBody, conn=Depends(get_conn)):
    """Create a sector or sub-sector by hand. taxonomy.json is written again, so the next
    classification run can use the new node."""
    node_id = taxonomy.create_node(conn, body.parent_id, body.name, body.description, body.aliases)
    path = " > ".join(db.node_path(conn, node_id))
    log.info("tree: node #%s created: %s", node_id, path)
    try:
        taxonomy.export_taxonomy(conn)
    except Exception:
        log.exception("tree: taxonomy.json not rewritten after creating node #%s", node_id)
    return {"ok": True, "message": f"Created {path}", "node_id": node_id}


@app.post("/api/nodes/{node_id}/rename")
def node_rename(node_id: int, body: NameBody, conn=Depends(get_conn)):
    taxonomy.rename_node(conn, node_id, body.name)
    log.info("tree: node #%s renamed to '%s'", node_id, body.name)
    return {"ok": True, "message": f"Renamed to {body.name}"}


@app.post("/api/nodes/{node_id}/move")
def node_move(node_id: int, body: MoveBody, conn=Depends(get_conn)):
    taxonomy.move_node(conn, node_id, body.parent_id)
    log.info("tree: node #%s moved under %s", node_id, body.parent_id or "top level")
    return {"ok": True, "message": "Node moved"}


@app.post("/api/nodes/{node_id}/merge")
def node_merge(node_id: int, body: TargetBody, conn=Depends(get_conn)):
    taxonomy.merge_nodes(conn, node_id, body.target_id)
    log.info("tree: node #%s merged into #%s", node_id, body.target_id)
    return {"ok": True, "message": "Nodes merged", "node_id": body.target_id}


# ------------------------------------------------------------------ company (stock) page
def _files(symbol: str) -> list[dict]:
    folder = _company_dir(symbol)
    if not folder.exists():
        return []
    out = []
    for f in sorted(folder.iterdir()):
        if f.is_file():
            st = f.stat()
            out.append({"name": f.name, "size": st.st_size,
                        "modified": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                        "kind": f.suffix.lower().lstrip(".")})
    return out


@app.get("/api/company/{company_id}")
def company(company_id: int, conn=Depends(get_read_conn)):
    """Everything known about one stock, both years."""
    row = _company(conn, company_id)
    sym = row["symbol"]
    cfg = get_config()
    years = {}
    for year in cfg.years:
        biz = cfg.paths.data / sym / f"businesses_{year}.json"
        years[year] = {"businesses_json": biz.exists(),
                       "pages_txt": (cfg.paths.data / sym / f"pages_{year}.txt").exists(),
                       "report_files": [p.name for p in extract.report_parts(cfg.paths.data / sym, year)],
                       "nse_url": pipeline.nse_url(sym, year)}
    fin = db_rows(conn, "SELECT * FROM company_financials WHERE company_id = ? ORDER BY "
                        "fiscal_year DESC", (company_id,))
    return clean({
        "company": dict(row),
        "header": ui_data.company_header(conn, company_id),
        "revenue": ui_data.company_revenue(conn, company_id),
        "exposure": {y: ui_data.company_exposure(conn, company_id, y) for y in cfg.years},
        "businesses": {y: ui_data.company_businesses(conn, company_id, y) for y in cfg.years},
        "share_changes": ui_data.company_share_changes(conn, company_id),
        "share_years": sorted(cfg.years),
        "notes": ui_data.company_notes(conn, company_id),
        "pipeline": ui_data.company_pipeline(conn, company_id),
        "holds": [dict(h) for h in holds.list_holds(conn, ["waiting_owner", "blocked", "retrying",
                                                           "resolved", "skipped", "moved"], sym)],
        "waiting": [w for w in waiting.list_waiting(conn) if w["symbol"] == sym],
        "financials": fin, "files": _files(sym), "years": years,
        "proposals_waiting": int(conn.execute(
            "SELECT COUNT(*) FROM company_links WHERE company_id = ? AND proposal_id IS NOT NULL",
            (company_id,)).fetchone()[0])})


def db_rows(conn, sql: str, params: tuple = ()) -> list[dict]:
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    except Exception:
        return []


class WatchBody(BaseModel):
    on: bool


@app.post("/api/company/{company_id}/watchlist")
def set_watch(company_id: int, body: WatchBody, conn=Depends(get_conn)):
    _company(conn, company_id)
    companies.set_watchlist(conn, company_id, body.on)
    log.info("watchlist: company #%s %s", company_id, "added" if body.on else "removed")
    return {"ok": True}


class NoteBody(BaseModel):
    body: str


@app.post("/api/company/{company_id}/notes")
def add_note(company_id: int, body: NoteBody, conn=Depends(get_conn)):
    _company(conn, company_id)
    companies.add_note(conn, company_id, body.body)
    log.info("note added to company #%s", company_id)
    return {"ok": True, "message": "Note added"}


class LinkMoveBody(BaseModel):
    node_id: int


@app.post("/api/links/{link_id}/move")
def move_link(link_id: int, body: LinkMoveBody, conn=Depends(get_conn)):
    taxonomy.edit_link(conn, link_id, body.node_id)
    log.info("business link #%s moved to node #%s", link_id, body.node_id)
    return {"ok": True, "message": "Business moved"}


@app.get("/api/files/{symbol}/{name}")
def get_file(symbol: str, name: str):
    """A file from data/<SYMBOL>/ (PDF opens in the browser; add #page=N)."""
    folder = _company_dir(symbol)
    path = (folder / name).resolve()
    if path.parent != folder or not path.is_file():
        raise HTTPException(404, f"{name} not found for {symbol}")
    media = {".pdf": "application/pdf", ".json": "application/json", ".txt": "text/plain; charset=utf-8",
             ".csv": "text/csv; charset=utf-8", ".md": "text/plain; charset=utf-8"}.get(
        path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media,
                        headers={"Content-Disposition": f'inline; filename="{path.name}"'})


# ------------------------------------------------------------------ businesses JSON editor
def _biz_path(symbol: str, fy: str) -> Path:
    return _company_dir(symbol) / f"businesses_{_fy(fy)}.json"


@app.get("/api/businesses/{symbol}/{fy}")
def get_businesses(symbol: str, fy: str, conn=Depends(get_read_conn)):
    row = _symbol_row(conn, symbol)
    path = _biz_path(row["symbol"], fy)
    stage = db.get_stage(conn, row["id"], fy)
    return clean({
        "symbol": row["symbol"], "fy": fy, "exists": path.exists(),
        "text": path.read_text(encoding="utf-8") if path.exists() else None,
        "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
        if path.exists() else None,
        "backup_exists": path.with_suffix(".json.bak").exists(),
        "stage": stage["stage"] if stage else None,
        "stage_message": stage["message"] if stage else None,
        "hold": dict(h) if (h := holds.open_hold(conn, row["symbol"], fy)) else None,
        "template": json.dumps({"symbol": row["symbol"], "fiscal_year": fy, "source": "owner",
                                "businesses": [{"business_name": "", "evidence_page": 0,
                                                "confidence": 1.0, "is_main_business": True,
                                                "path": [{"level": 1, "name": ""}]}]}, indent=2)})


class BizBody(BaseModel):
    text: str
    run_import: bool = True
    replace_manual: bool = True


def _validate_text(conn, symbol: str, fy: str, text: str) -> tuple[dict | None, list[str]]:
    """Parse + schema + tree-path checks, exactly as the importer does."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return None, [f"JSON does not parse: line {e.lineno}, column {e.colno}: {e.msg}"]
    tmp = Path(tempfile.mkdtemp(prefix="biz_")) / f"businesses_{fy}.json"
    try:
        tmp.write_text(text, encoding="utf-8")
        importer.load_and_validate(conn, tmp, symbol, fy)
    except importer.ImportFailed as e:
        return data, [str(e)]
    finally:
        tmp.unlink(missing_ok=True)
        tmp.parent.rmdir()
    return data, []


@app.post("/api/businesses/{symbol}/{fy}/validate")
def validate_businesses(symbol: str, fy: str, body: BizBody, conn=Depends(get_conn)):
    row = _symbol_row(conn, symbol)
    data, errors = _validate_text(conn, row["symbol"], _fy(fy), body.text)
    summary = None
    if data and isinstance(data.get("businesses"), list):
        revs = [b.get("revenue_cr") for b in data["businesses"] if isinstance(b, dict)]
        known = [r for r in revs if isinstance(r, (int, float))]
        total = data.get("total_revenue_cr")
        summary = {"businesses": len(revs), "revenue_sum": round(sum(known), 2) if known else None,
                   "total_revenue_cr": total,
                   "coverage_pct": round(sum(known) / total * 100, 1)
                   if known and isinstance(total, (int, float)) and total else None,
                   "needs_owner": data.get("needs_owner"), "source": data.get("source", "ai")}
    return {"ok": not errors, "errors": errors, "summary": summary}


@app.put("/api/businesses/{symbol}/{fy}")
def save_businesses(symbol: str, fy: str, body: BizBody, conn=Depends(get_conn)):
    """Validate, keep the old file as .json.bak, save, and (by default) import it."""
    row = _symbol_row(conn, symbol)
    sym, fy = row["symbol"], _fy(fy)
    data, errors = _validate_text(conn, sym, fy, body.text)
    if errors:
        raise HTTPException(400, "Not saved: " + "; ".join(errors))
    path = _biz_path(sym, fy)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.replace(path.with_suffix(".json.bak"))
    path.write_text(body.text, encoding="utf-8")
    log.info("businesses: %s saved (old file kept as .json.bak)", get_config().rel(path))
    if not body.run_import:
        return {"ok": True, "status": "saved", "message": f"Saved {path.name} (not imported)"}
    stage = db.get_stage(conn, row["id"], fy)
    if stage and stage["stage"] == "on_hold" and holds.open_hold(conn, sym, fy):
        r = holds.resume(conn, sym, fy)          # a classify hold re-imports the edited file
        log.info("businesses: %s %s hold resumed -> %s: %s", sym, fy, r.stage, r.message)
        if r.stage != "on_hold":
            jobs.mark_fixed(sym, fy, "businesses JSON edited and imported")
        return {"ok": r.stage != "on_hold", "status": r.stage, "message": r.message}
    r = importer.import_file(conn, path, replace_manual=body.replace_manual)
    log.info("businesses: import %s", r.summary())
    if r.status == "imported":
        jobs.mark_fixed(sym, fy, "businesses JSON edited and imported")
    return {"ok": r.status == "imported", "status": r.status, "message": r.summary(),
            "warnings": r.warnings, "alerts": r.alerts}


@app.post("/api/businesses/{symbol}/{fy}/restore-backup")
def restore_backup(symbol: str, fy: str, conn=Depends(get_conn)):
    row = _symbol_row(conn, symbol)
    path = _biz_path(row["symbol"], fy)
    bak = path.with_suffix(".json.bak")
    if not bak.exists():
        raise HTTPException(404, "no backup file")
    text = bak.read_text(encoding="utf-8")
    return {"text": text}


# ------------------------------------------------------------------ approvals
@app.get("/api/proposals")
def proposal_list(company_id: int | None = None, level: int | None = None,
                  conn=Depends(get_read_conn)):
    return clean({"proposals": ui_data.pending_proposals(conn, company_id, level),
                  "companies": ui_data.proposal_companies(conn),
                  "total": int(conn.execute("SELECT COUNT(*) FROM proposals WHERE "
                                            "status='pending'").fetchone()[0])})


@app.post("/api/proposals/{pid}/approve")
def proposal_approve(pid: int, branch: bool = False, conn=Depends(get_conn)):
    (proposals.approve_branch if branch else proposals.approve)(conn, pid)
    log.info("approval: proposal #%s approved%s", pid, " with sub-levels" if branch else "")
    return {"ok": True, "message": "Approved" + (" with sub-levels" if branch else "")}


@app.post("/api/proposals/{pid}/rename")
def proposal_rename(pid: int, body: NameBody, conn=Depends(get_conn)):
    proposals.rename(conn, pid, body.name)
    log.info("approval: proposal #%s approved as '%s'", pid, body.name)
    return {"ok": True, "message": f"Approved as '{body.name}'"}


@app.post("/api/proposals/{pid}/merge")
def proposal_merge(pid: int, body: TargetBody, conn=Depends(get_conn)):
    proposals.merge(conn, pid, body.target_id)
    log.info("approval: proposal #%s merged into node #%s", pid, body.target_id)
    return {"ok": True, "message": "Merged"}


@app.post("/api/proposals/{pid}/reject")
def proposal_reject(pid: int, conn=Depends(get_conn)):
    proposals.reject(conn, pid)
    log.info("approval: proposal #%s rejected (with its children)", pid)
    return {"ok": True, "message": "Rejected with its children"}


class BulkBody(BaseModel):
    ids: list[int]
    branch: bool = False


@app.post("/api/proposals/bulk-approve")
def proposal_bulk(body: BulkBody, conn=Depends(get_conn)):
    levels = dict(conn.execute(f"SELECT id, proposed_level FROM proposals WHERE id IN "
                               f"({','.join('?' * len(body.ids))})", body.ids).fetchall()
                  ) if body.ids else {}
    done, failed = [], []
    for pid in sorted(body.ids, key=lambda i: levels.get(i, 9)):
        try:
            status = conn.execute("SELECT status FROM proposals WHERE id = ?", (pid,)).fetchone()
            if status is None or status[0] != "pending":
                continue
            (proposals.approve_branch if body.branch else proposals.approve)(conn, pid)
            done.append(pid)
        except (ProposalError, TreeError, ValueError) as e:
            failed.append(f"#{pid}: {e}")
    log.info("approval: bulk approved %d%s", len(done), f"; failed: {failed}" if failed else "")
    return {"ok": not failed, "approved": len(done), "failed": failed,
            "message": f"Approved {len(done)}" + (f"; failed {len(failed)}" if failed else "")}


# ------------------------------------------------------------------ holds
@app.get("/api/holds")
def hold_list(status: str | None = None, conn=Depends(get_conn)):   # hold_stuck() may write
    if not jobs.running("fetch"):   # a fetch stopped or crashed earlier: hold its leftovers
        stuck = holds.hold_stuck(conn, min_age_minutes=10)
        if stuck:
            log.warning("hold: %d downloads did not finish -> on hold (download_interrupted): %s",
                        len(stuck), ", ".join(stuck[:15]))
    return clean(ui_data.holds(conn, status))


class HoldNote(BaseModel):
    note: str = ""


@app.post("/api/holds/{hold_id}/note")
def hold_note(hold_id: int, body: HoldNote, conn=Depends(get_conn)):
    holds.add_note(conn, hold_id, body.note)
    conn.commit()
    log.info("hold #%s: note saved", hold_id)
    return {"ok": True, "message": "Note saved"}


class HoldAction(BaseModel):
    symbol: str
    fy: str
    force: bool = False
    note: str | None = None


@app.post("/api/holds/resume")
def hold_resume(body: HoldAction, conn=Depends(get_conn)):
    log.info("hold: resume %s %s%s ...", body.symbol, body.fy, " (force)" if body.force else "")
    with locks.symbol_lock(body.symbol):
        r = holds.resume(conn, body.symbol, body.fy, force=body.force, note=body.note or None)
    log.log(30 if r.stage == "on_hold" else 20, "hold: %s %s -> %s: %s", r.symbol, r.fy, r.stage, r.message)
    if r.stage != "on_hold":
        jobs.mark_fixed(r.symbol, r.fy, f"resumed -> {r.stage}")
    return {"ok": r.stage != "on_hold", "stage": r.stage,
            "message": (f"{r.symbol} {r.fy} is still on hold: {r.message}" if r.stage == "on_hold"
                        else f"{r.symbol} {r.fy}: {r.stage}. {r.message}")}


@app.post("/api/holds/skip")
def hold_skip(body: HoldAction, conn=Depends(get_conn)):
    holds.skip(conn, body.symbol, body.fy, body.note or None)
    log.info("hold: %s %s skipped (left out)", body.symbol, body.fy)
    jobs.mark_fixed(body.symbol, body.fy, "skipped by you")
    return {"ok": True, "message": f"{body.symbol} {body.fy} left out"}


class SectorsBody(BaseModel):
    symbol: str
    fy: str
    data: dict


@app.post("/api/holds/set-sectors")
def hold_set_sectors(body: SectorsBody, conn=Depends(get_conn)):
    with locks.symbol_lock(body.symbol):
        r = holds.set_sectors(conn, body.symbol, body.fy, body.data)
    log.info("hold: own sectors for %s %s: %s", body.symbol, body.fy, r.summary())
    if r.status == "imported":
        jobs.mark_fixed(body.symbol, body.fy, "your own sectors imported")
    return {"ok": r.status == "imported", "message": r.summary()}


# ------------------------------------------------------------------ waiting tab
class MoveToWaiting(BaseModel):
    reason: str = ""
    expected_by: str | None = None
    note: str = ""


class BulkMoveToWaiting(MoveToWaiting):
    ids: list[int]


class WaitingNote(BaseModel):
    note: str = ""


class BulkWaitingNote(WaitingNote):
    ids: list[int]


class WaitingEdit(BaseModel):
    reason: str | None = None
    expected_by: str | None = None
    note: str | None = None


def _moved_to_waiting(rows) -> dict:
    for w in rows:
        jobs.mark_fixed(w["symbol"], w["fy"], f"moved to Waiting ({w['reason']})")
    names = ", ".join(f"{w['symbol']} {w['fy']}" for w in rows)
    return {"ok": True, "ids": [w["id"] for w in rows],
            "message": f"{names} moved to Waiting"}


def _moved_to_holds(rows) -> dict:
    for h in rows:
        jobs.mark_held_again(h["symbol"], h["fy"])
    names = ", ".join(f"{h['symbol']} {h['fy']}" for h in rows)
    return {"ok": True, "hold_ids": [h["id"] for h in rows],
            "message": f"{names} moved back to Holds & uploads"}


@app.get("/api/waiting")
def waiting_list(status: str = "waiting", conn=Depends(get_read_conn)):
    if status not in ("waiting", "moved_back", "removed"):
        raise HTTPException(400, "status must be waiting, moved_back or removed")
    return clean(waiting.list_waiting(conn, status))


@app.post("/api/holds/move-to-waiting")
def holds_to_waiting(body: BulkMoveToWaiting, conn=Depends(get_conn)):
    rows = waiting.move_holds_to_waiting(conn, body.ids, body.reason, body.expected_by, body.note)
    return _moved_to_waiting(rows)


@app.post("/api/holds/{hold_id}/move-to-waiting")
def hold_to_waiting(hold_id: int, body: MoveToWaiting, conn=Depends(get_conn)):
    rows = waiting.move_holds_to_waiting(conn, [hold_id], body.reason, body.expected_by, body.note)
    return _moved_to_waiting(rows)


@app.post("/api/waiting/move-to-hold")
def waitings_to_hold(body: BulkWaitingNote, conn=Depends(get_conn)):
    return _moved_to_holds(waiting.move_waitings_to_hold(conn, body.ids, body.note))


@app.post("/api/waiting/{waiting_id}/move-to-hold")
def waiting_to_hold(waiting_id: int, body: WaitingNote, conn=Depends(get_conn)):
    return _moved_to_holds(waiting.move_waitings_to_hold(conn, [waiting_id], body.note))


@app.post("/api/waiting/{waiting_id}/remove")
def waiting_remove(waiting_id: int, body: WaitingNote, conn=Depends(get_conn)):
    waiting.remove(conn, waiting_id, body.note)
    return {"ok": True, "message": "Removed from Waiting"}


@app.patch("/api/waiting/{waiting_id}")
def waiting_edit(waiting_id: int, body: WaitingEdit, conn=Depends(get_conn)):
    fields = body.model_dump(exclude_unset=True)
    w = waiting.edit(conn, waiting_id, reason=fields.get("reason"),
                     expected_by=fields["expected_by"] if "expected_by" in fields else ...,
                     note=fields.get("note"))
    return {"ok": True, "message": f"{w['symbol']} {w['fy']} updated"}


# ------------------------------------------------------------------ pipeline
@app.get("/api/pipeline")
def pipeline_list(fy: str | None = None, stages: str = "", search: str = "", page: int = 1,
                  page_size: int = 50, conn=Depends(get_read_conn)):
    fy = _fy(fy) if fy else None          # no fy = both years
    st = tuple(s for s in stages.split(",") if s)
    rows, total = ui_data.pipeline_rows(conn, st, fy, search, page, page_size)
    return clean({"rows": rows, "total": total,
                  "counts": ui_data.pipeline_stage_counts(conn, st, fy, search)})


@app.get("/api/needs-input")
def needs_input(fy: str | None = None, conn=Depends(get_read_conn)):
    return clean(manual.needs_input(conn, _fy(fy) if fy else None))


YEAR_PATTERNS = (r"{s}\s*[-\u2013/]\s*(?:20)?{e2}\b", r"31(?:st)?\s+march,?\s+{e}",
                 r"march\s+31,?\s+{e}", r"year\s+ended\s+.{{0,20}}{e}")


def detect_fy(data: bytes | Path) -> str | None:
    """The configured year a report covers, from the text of its first pages
    ('2025-26', '31 March 2026' ... -> FY26); None when unclear."""
    import re

    import pymupdf
    try:
        with manual._open_pdf(data) as doc:
            text = " ".join(doc[i].get_text("text") for i in range(min(15, doc.page_count)))
    except Exception:
        return None
    text = text.lower()
    scores = {}
    for fy in get_config().years:
        end = 2000 + int(fy[2:])
        pats = [p.format(s=end - 1, e=end, e2=str(end)[2:]) for p in YEAR_PATTERNS]
        scores[fy] = sum(len(re.findall(p, text)) for p in pats)
    best = sorted(scores.items(), key=lambda kv: -kv[1])
    if not best or best[0][1] == 0 or (len(best) > 1 and best[0][1] == best[1][1]):
        return None
    return best[0][0]


def _upload_result(r, names: str, detected: str | None, ok: bool, stage: str, tail: str) -> dict:
    saved = ", ".join(get_config().rel(f) for f in r.files)
    year = f" (year detected from the PDF: {detected})" if detected else ""
    return {"ok": ok, "stage": stage, "pages": r.pages, "fy": r.fy, "saved_as": saved,
            "message": f"{r.symbol} {r.fy}{year}: {names} checked ({r.pages} pages) and saved as "
                       f"{saved}; {tail}"}


class WrongFile(Exception):
    """The uploaded PDF looks like another company's report."""


def _wrong_company(conn, sym: str, name: str, data: bytes | Path) -> str | None:
    """Catch the easy mix-up of picking another company's PDF from Downloads: the file is
    byte-for-byte another stock's report, or the company is not named on its first pages."""
    data_dir = get_config().paths.data
    size = data.stat().st_size if isinstance(data, Path) else len(data)

    def same(f: Path) -> bool:
        if isinstance(data, Path):
            return filecmp.cmp(f, data, shallow=False)
        return f.read_bytes() == data
    for f in data_dir.glob("*/annual_report_FY*.pdf"):
        if f.parent.name != sym and f.stat().st_size == size and same(f):
            other = conn.execute("SELECT name FROM companies WHERE symbol = ?",
                                 (f.parent.name,)).fetchone()
            return (f"This is not {sym}'s report: it is the same file as "
                    f"data/{f.parent.name}/{f.name}"
                    f"{' (' + other[0] + ')' if other else ''}. Choose the right PDF.")
    try:
        with manual._open_pdf(data) as doc:
            texts = [doc[i].get_text() for i in range(min(validate.NAME_PAGES, doc.page_count))]
    except Exception:
        return None   # damaged files are reported by the page check
    if not any(t.strip() for t in texts) or validate.name_on_pages(name, sym, texts):
        return None   # scanned cover (no text) is left to the later checks
    first = " ".join(" ".join(t.split()) for t in texts)[:160]
    return (f"'{name}' / {sym} is not named on the first {validate.NAME_PAGES} pages, so this "
            f"looks like another company's report. Its first page reads: \"{first}…\". "
            f"If it really is {sym}'s report, tick \"Upload anyway\".")


UPLOAD_CHUNK = 1 << 20


def _upload_limits() -> tuple[int, int]:
    up = get_config().upload
    return int(up.max_files), int(up.max_mb) * 1024 * 1024


async def _save_upload(f: UploadFile, folder: Path, max_bytes: int) -> Path:
    """Copy one uploaded file to a temp file in chunks (never all in memory), refusing it
    past max_bytes (413) or when it does not start with %PDF (400)."""
    name = f.filename or "report.pdf"
    fd, tmp = tempfile.mkstemp(suffix=".pdf", dir=folder)
    path = Path(tmp)
    size = 0
    try:
        with os.fdopen(fd, "wb") as out:
            first = True
            while chunk := await f.read(UPLOAD_CHUNK):
                if first and not chunk.startswith(b"%PDF"):
                    raise HTTPException(400, f"{name}: not a PDF file.")
                first = False
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(413, f"{name} is larger than "
                                             f"{max_bytes // (1024 * 1024)} MB "
                                             f"(upload.max_mb in config.yaml).")
                out.write(chunk)
        if size == 0:
            raise HTTPException(400, f"{name}: the file is empty.")
    except BaseException:
        _remove_temp(path)
        raise
    return path


@app.post("/api/reports/upload")
async def upload_report(request: Request, symbol: str = Form(...), fy: str = Form(...),
                        files: list[UploadFile] = File(...), anyway: bool = Form(False)):
    """Add an annual report by hand (replaces a damaged / failed download).

    Every page is read before it is accepted; the old file is kept as *.bak; the pages are
    extracted right away. An open hold for that year is resumed with the new file.
    """
    max_files, max_bytes = _upload_limits()
    if len(files) > max_files:
        raise HTTPException(400, f"At most {max_files} files per upload (upload.max_files in "
                                 f"config.yaml); {len(files)} were sent.")
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > max_files * max_bytes + (1 << 20):
        raise HTTPException(413, "The upload is too large.")
    folder = get_config().paths.data / ".uploads"
    folder.mkdir(parents=True, exist_ok=True)
    _sweep_uploads(folder)
    temps: list[Path] = []
    try:
        for f in files:
            temps.append(await _save_upload(f, folder, max_bytes))
        payload = [(f.filename or "report.pdf", t) for f, t in zip(files, temps)]
        return await _attach_upload(symbol, fy, payload, anyway)
    finally:
        for t in temps:
            _remove_temp(t)


def _remove_temp(path: Path) -> None:
    """Delete an upload temp file. On Windows a PDF that failed to open can stay locked
    until the library object is collected: collect and retry; leftovers are swept later."""
    for attempt in range(2):
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError:
            if attempt == 0:
                import gc
                gc.collect()
    log.warning("upload: could not delete temp file %s now; it is removed on a later upload",
                path)


def _sweep_uploads(folder: Path, max_age_s: int = 3600) -> None:
    """Remove upload temp files left behind (locked at the time, or a crash)."""
    cutoff = datetime.now().timestamp() - max_age_s
    for f in folder.glob("tmp*.pdf"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass   # still locked: try again next time


async def _attach_upload(symbol: str, fy: str, payload: list[tuple[str, Path]],
                         anyway: bool) -> dict:
    log.info("upload: %s %s received %s", symbol.upper(), fy,
             ", ".join(f"{n} ({p.stat().st_size / 1e6:.1f} MB)" for n, p in payload))
    detected = None
    if fy == "auto":
        detected = await asyncio.to_thread(detect_fy, payload[0][1])
        if detected is None:
            raise HTTPException(400, "Could not tell the year from the PDF (no '2025-26' / "
                                     "'31 March 2026' on the first pages). Choose the year.")
        fy = detected
        log.info("upload: year read from the PDF: %s", fy)
    fy = _fy(fy)
    names = ", ".join(n for n, _ in payload)

    def work() -> dict:
        with locks.symbol_lock(symbol):   # not at the same time as a resume / delete (B9)
            conn = db.connect(get_config().db_path, check_same_thread=False)
            try:
                row = _symbol_row(conn, symbol)
                sym = row["symbol"]
                if not anyway:
                    problem = _wrong_company(conn, sym, row["name"], payload[0][1])
                    if problem:
                        raise WrongFile(problem)
                h = holds.open_hold(conn, sym, fy)
                if h is not None and h["step"] != "classify":
                    r = manual.attach_report(conn, sym, fy, payload, run_extract=False)
                    res = holds.resume(conn, sym, fy)
                    return _upload_result(r, names, detected, res.stage not in ("on_hold",),
                                          res.stage, f"hold resumed -> {res.stage}. {res.message}")
                r = manual.attach_report(conn, sym, fy, payload)
                ok = r.stage == "extracted"
                return _upload_result(r, names, detected, ok, r.stage,
                                      f"pages extracted ({r.message}). Re-queue it for the AI step."
                                      if ok else f"but {r.stage}: {r.message}")
            finally:
                conn.close()

    try:
        out = await asyncio.to_thread(work)
    except WrongFile as e:
        log.warning("upload: %s %s refused (wrong company?): %s", symbol.upper(), fy, e)
        raise HTTPException(422, str(e))
    except manual.ManualReportError as e:
        log.warning("upload: %s %s refused: %s", symbol.upper(), fy, e)
        raise
    log.log(20 if out["ok"] else 30, "upload: %s", out["message"])
    if out["ok"]:
        jobs.mark_fixed(symbol, fy, f"PDF uploaded and saved as {out['saved_as']}")
    return out


class Item(BaseModel):
    company_id: int
    fy: str


class ItemsBody(BaseModel):
    items: list[Item]


@app.post("/api/pipeline/requeue")
def pipeline_requeue(body: ItemsBody, conn=Depends(get_conn)):
    lines, errors = [], []
    for it in body.items:
        try:
            lines.append(pipeline.requeue(conn, it.company_id, _fy(it.fy)))
        except ValueError as e:
            errors.append(str(e))
    log.info("pipeline: re-queued %s%s", ", ".join(lines) or "nothing", f"; errors: {errors}" if errors else "")
    return {"ok": not errors, "message": f"Re-queued {len(lines)}: {', '.join(lines)}. Tell "
            f"Claude in VS Code: {pipeline.VSCODE_INSTRUCTION}" + (
                f" Errors: {'; '.join(errors)}" if errors else "")}


@app.post("/api/pipeline/delete-reports")
def pipeline_delete(body: ItemsBody, conn=Depends(get_conn)):
    r = cleanup.cleanup(conn, dry_run=False, pairs=[(it.company_id, _fy(it.fy)) for it in body.items])
    kept = f"; kept: {'; '.join(r.skipped)}" if r.skipped else ""
    log.info("pipeline: deleted %d report files (%s MB)%s", len(r.files), r.mb, kept)
    return {"ok": True, "message": f"Deleted {len(r.files)} files, freed {r.mb} MB{kept}"}


class QueueBody(BaseModel):
    limit: int = 10


@app.post("/api/queue")
def build_queue(body: QueueBody, conn=Depends(get_conn)):
    taxonomy.export_taxonomy(conn)
    added = pipeline.build_queue(conn, body.limit)
    log.info("queue: added %s; queue.txt has %d lines. Next: tell Claude '%s'",
             ", ".join(added) or "nothing", len(pipeline.read_queue()), pipeline.VSCODE_INSTRUCTION)
    return {"ok": True, "added": added, "queue_lines": len(pipeline.read_queue()),
            "instruction": pipeline.VSCODE_INSTRUCTION,
            "message": f"Queued {len(added)} symbol-years ({len(pipeline.read_queue())} in queue.txt)"}


class CleanupBody(BaseModel):
    dry_run: bool = True


@app.post("/api/cleanup")
def run_cleanup(body: CleanupBody, conn=Depends(get_conn)):
    r = cleanup.cleanup(conn, dry_run=body.dry_run)
    log.info("cleanup%s: %d files, %s MB", " preview" if body.dry_run else "", len(r.files), r.mb)
    return {"ok": True, "files": len(r.files), "mb": r.mb, "skipped": r.skipped[:50],
            "message": f"{'Would delete' if body.dry_run else 'Deleted'} {len(r.files)} files, {r.mb} MB"}


# ------------------------------------------------------------------ watchlist
@app.get("/api/watchlist")
def watchlist(conn=Depends(get_read_conn)):
    older, newer = sorted(get_config().years)
    return clean({"older": older, "newer": newer, "rows": ui_data.watchlist_rows(conn)})


# ------------------------------------------------------------------ jobs (live progress)
class FetchBody(BaseModel):
    symbols: list[str] = []
    series: list[str] = []
    limit: int | None = None
    recheck: bool = False
    ask: bool = False         # ignored: a fetch never waits for you (failures go on hold)


def _fetch_work(body: FetchBody):
    def work(job: Job, conn) -> str:
        syms = {s.strip().upper() for s in body.symbols if s.strip()} or None
        r = download.fetch_reports(
            conn, symbols=syms, series=body.series or None, limit=body.limit,
            recheck=body.recheck, log=job.log,   # never asks: NSE -> Screener -> hold, next company
            on_event=lambda e: _fetch_event(job, e), should_stop=lambda: job.stop_requested)
        parts = ", ".join(f"{k} {v}" for k, v in r.counts.items()) or "nothing to download"
        # the held items are kept as data; the UI lists the ones still on hold live
        job.held = list(r.held)
        return ("Stopped. " if r.stopped else "") + parts
    return work


def _fetch_event(job: Job, e: dict) -> None:
    e = dict(e)
    kind = e.pop("type")
    if kind == "company":
        job.progress = {"i": e["i"], "n": e["n"], "symbol": e["symbol"]}
        for fy in e.get("years", []):
            job.emit("downloading", symbol=e["symbol"], fy=fy)
        return
    job.emit(kind, **e)


@app.post("/api/jobs/fetch")
def start_fetch(body: FetchBody):
    label = ", ".join(body.symbols) if body.symbols else (
        f"first {body.limit}" if body.limit else "all companies")
    job = jobs.start("fetch", f"Fetch reports ({label})", body.model_dump(), _fetch_work(body))
    return job.public()


class RetryDownload(BaseModel):
    symbol: str
    fy: str


@app.post("/api/jobs/retry-download")
def retry_download(body: RetryDownload, conn=Depends(get_conn)):
    """Close a download hold and fetch that company again, live."""
    row = _symbol_row(conn, body.symbol)
    sym = row["symbol"]
    busy = jobs.running("fetch")
    if busy:   # refuse before touching the hold or the manifest
        raise HTTPException(409, f"A fetch job is already running (job #{busy[0].id}). Wait "
                                 f"for it to finish, then click Retry download on {sym} {body.fy} again.")
    h = holds.open_hold(conn, sym, body.fy)
    if h is not None:
        if h["step"] != "download":
            raise HTTPException(400, f"{sym} {body.fy}: the hold is at step {h['step']}, not "
                                     "download. Use Resume or upload a report.")
        holds.resolve(conn, sym, body.fy, "retry download from the web UI")
        log.info("hold: %s %s closed for a new download try", sym, body.fy)
        db.set_stage(conn, row["id"], body.fy, "pending", "Retrying download (web UI)")
    elif db.get_stage(conn, row["id"], body.fy) and \
            db.get_stage(conn, row["id"], body.fy)["stage"] in ("not_filed", "pending"):
        db.set_stage(conn, row["id"], body.fy, "pending", "Retrying download (web UI)")
    if download.forget_manifest(sym, body.fy):   # else an old manifest row skips the year
        log.info("retry: %s %s removed from data/manifest.csv so it is fetched again",
                 sym, body.fy)
    fb = FetchBody(symbols=[sym])
    job = jobs.start("fetch", f"Retry download {sym} {body.fy}", fb.model_dump(), _fetch_work(fb))
    return job.public()


class ExtractBody(BaseModel):
    symbols: list[str] = []
    fy: str | None = None
    force: bool = False


@app.post("/api/jobs/ocr-recheck")
def ocr_recheck():
    from stocksectors import ocr
    if not ocr.available():
        raise HTTPException(400, ocr.unavailable_reason())
    job = start_ocr_recheck()
    if job is None:
        raise HTTPException(409, "An extract job is already running. Wait for it or stop it.")
    return job.public()


@app.get("/api/ocr/status")
def ocr_status(conn=Depends(get_read_conn)):
    """Remote OCR progress: tasks per status, pages, workers, reports waiting. With the
    local backend only the backend name and the reports waiting (none) are given."""
    from stocksectors import ocr
    if not ocr.remote():
        return {"backend": "local", "available": ocr.available(),
                "reason": None if ocr.available() else ocr.unavailable_reason()}
    if not ocr.available():
        return {"backend": "azure", "available": False, "reason": ocr.unavailable_reason()}
    from stocksectors.azure_cloud import coordinator
    return clean({**coordinator.get().status(), "available": True})


class OcrRetryBody(BaseModel):
    symbol: str | None = None
    fy: str | None = None


@app.post("/api/ocr/retry-failed")
def ocr_retry_failed(body: OcrRetryBody, conn=Depends(get_conn)):
    """Send dead-lettered OCR tasks again (after fixing workers / storage)."""
    from stocksectors import ocr
    if not ocr.remote():
        raise HTTPException(400, "remote OCR is not in use (config.yaml ocr.backend: local)")
    from stocksectors.azure_cloud import coordinator
    cid = None
    if body.symbol:
        company = db.company_by_symbol(conn, body.symbol)
        if company is None:
            raise HTTPException(404, f"{body.symbol} not found")
        cid = company["id"]
    n = coordinator.get().retry_failed(cid, _fy(body.fy) if body.fy else None)
    return {"reset": n}


@app.post("/api/jobs/ocr-drain")
def ocr_drain():
    """Finish reports waiting for remote OCR (also started at API startup)."""
    job = start_ocr_drain()
    if job is None:
        raise HTTPException(409, "Nothing is waiting for OCR, or an extract job is running.")
    return job.public()


@app.post("/api/jobs/extract")
def start_extract(body: ExtractBody, conn=Depends(get_conn)):
    if body.symbols:
        fys = [_fy(body.fy)] if body.fy else list(get_config().years)
        targets = [(s.upper(), fy, "downloaded") for s in body.symbols for fy in fys]
    else:
        targets = ui_data.downloaded_targets(conn)

    def work(job: Job, conn) -> str:
        from stocksectors import ocr
        counts: dict[str, int] = {}
        remote = ocr.remote()
        # remote OCR, phase 1: submit each report's OCR and move straight on to the next,
        # so all workers stay busy; phase 2 (_drain) finishes reports as results come in
        for i, (sym, fy, *rest) in enumerate(targets, 1):
            if job.stop_requested:
                break
            job.progress = {"i": i, "n": len(targets), "symbol": sym}
            job.emit("working", symbol=sym, fy=fy)
            try:
                with locks.symbol_lock(sym):
                    if remote:
                        with ocr.remote_wait(0):
                            stage = holds.extract_one(conn, sym, fy,
                                                      rest[0] if rest else "downloaded",
                                                      force=body.force)
                    else:
                        stage = holds.extract_one(conn, sym, fy, rest[0] if rest else "downloaded",
                                                  force=body.force)
                _emit_stage(job, conn, sym, fy, stage)
            except Exception as e:
                stage = "error"
                job.emit("error", symbol=sym, fy=fy, detail=str(e))
            stage = "ocr_pending" if stage in pipeline.OCR_WAIT_STAGES else stage
            counts[stage] = counts.get(stage, 0) + 1
        if remote and not job.stop_requested:
            _drain(job, conn, counts)
        return f"Extracted {len(targets)}: " + (", ".join(f"{k} {v}" for k, v in counts.items()
                                                          if v) or "nothing to do")

    job = jobs.start("extract", f"Extract {len(targets)} reports", body.model_dump(), work)
    return job.public()


class ImportBody(BaseModel):
    symbols: list[str] = []
    fy: str | None = None
    replace_manual: bool = False


@app.post("/api/jobs/import")
def start_import(body: ImportBody, conn=Depends(get_conn)):
    if body.symbols:
        data = get_config().paths.data
        fys = [_fy(body.fy)] if body.fy else list(get_config().years)
        paths = [data / s.upper() / f"businesses_{fy}.json" for s in body.symbols for fy in fys]
        paths = [p for p in paths if p.exists()]
    else:
        paths = importer.files_to_import(conn)

    def work(job: Job, conn) -> str:
        pipeline.mark_ai_done(conn)
        ok = failed = 0
        confirm = []
        for i, path in enumerate(paths, 1):
            if job.stop_requested:
                break
            sym, fy = path.parent.name, path.stem.split("_")[-1]
            job.progress = {"i": i, "n": len(paths), "symbol": sym}
            with locks.symbol_lock(sym):
                r = importer.import_file(conn, path, replace_manual=body.replace_manual)
            state = {"imported": "done_item", "needs_confirmation": "needs_confirmation",
                     "on_hold": "on_hold"}.get(r.status, "error")
            job.emit(state, symbol=sym, fy=fy, detail=r.summary())
            if r.status == "imported":
                ok += 1
            elif r.status == "needs_confirmation":
                confirm.append(f"{sym} {fy}")
            else:
                failed += 1
        return (f"Imported {ok}, failed/held {failed}, waiting for confirmation {len(confirm)}"
                + (f" ({', '.join(confirm)}: import again with 'replace manual edits')"
                   if confirm else ""))

    job = jobs.start("import", f"Import {len(paths)} files", body.model_dump(), work)
    return job.public()


@app.get("/api/jobs")
def job_list():
    return jobs.list()


@app.get("/api/jobs/{job_id}")
def job_get(job_id: int):
    try:
        return jobs.get(job_id).public(with_events=True)
    except KeyError:
        raise HTTPException(404, "job not found")


class AnswerBody(BaseModel):
    choice: str


@app.post("/api/jobs/{job_id}/answer")
def job_answer(job_id: int, body: AnswerBody):
    try:
        jobs.get(job_id).answer(body.choice)
    except KeyError:
        raise HTTPException(404, "job not found")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/stop")
def job_stop(job_id: int):
    try:
        jobs.get(job_id).request_stop()
    except KeyError:
        raise HTTPException(404, "job not found")
    return {"ok": True}


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: int, request: Request, after: int = 0):
    """Server-Sent Events: every job event as it happens, then 'finished'."""
    try:
        job = jobs.get(job_id)
    except KeyError:
        raise HTTPException(404, "job not found")
    last_id = request.headers.get("last-event-id")
    start = int(last_id) if last_id and last_id.isdigit() else after

    async def stream():
        sent = start
        idle = 0.0
        yield "retry: 2000\n\n"
        while True:
            if await request.is_disconnected():
                return
            new = job.events_after(sent)
            for ev in new:
                sent = ev["seq"]
                yield f"id: {ev['seq']}\nevent: job\ndata: {json.dumps(clean(ev))}\n\n"
            if new:
                idle = 0.0
            if job.status != "running" and sent >= job.last_seq:
                yield "event: end\ndata: {}\n\n"
                return
            await asyncio.sleep(0.25)
            idle += 0.25
            if idle >= 15:
                idle = 0.0
                yield ": keep-alive\n\n"

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/health")
def health():
    return {"ok": True}


# ------------------------------------------------------------------ delete a stock
class DeleteStockBody(BaseModel):
    confirm: str
    block: bool = False
    prune_empty_nodes: bool = False
    record: bool = True


def _job_on(symbol: str) -> Job | None:
    """A running job whose items or params name the symbol."""
    word = purge.word_re(symbol)
    for job in jobs.running():
        if any(key.split(" ")[0] == symbol for key in list(job.items)) or \
                word.search(json.dumps(job.params, default=str)):
            return job
    return None


@app.get("/api/stocks/{symbol}/delete-preview")
def delete_preview(symbol: str, conn=Depends(get_read_conn)):
    """What deleting the stock would remove (changes nothing)."""
    try:
        p = purge.plan(conn, symbol)
    except purge.PurgeError as e:
        raise HTTPException(404, str(e))
    return clean({"plan": p, "text": purge.format_plan(p)})


@app.post("/api/stocks/{symbol}/delete")
def delete_stock(symbol: str, body: DeleteStockBody, conn=Depends(get_conn)):
    """Delete every trace of the stock. body.confirm must equal the symbol."""
    symbol = symbol.strip().upper()
    if body.confirm.strip() != symbol:
        raise HTTPException(400, f"Type {symbol} exactly to confirm. Nothing was deleted.")
    job = _job_on(symbol)
    if job:
        raise HTTPException(409, f"{symbol} is being processed by job #{job.id}. "
                                 "Stop it or wait.")
    from .jobs import store as run_store
    run_store.flush()   # job history still queued for the database is written first
    try:
        with locks.symbol_lock(symbol):
            result = purge.purge(conn, symbol, block_it=body.block,
                                 prune_empty_nodes=body.prune_empty_nodes, record=body.record)
    except purge.PurgeError as e:
        raise HTTPException(404, str(e))
    drop = purge.job_items_to_drop(symbol)
    for j in list(jobs.jobs.values()):   # the Jobs page stops showing the stock
        for key in [k for k in list(j.items) if drop.match(k)]:
            j.items.pop(key, None)
    # the symbol is not logged: logs/purge.log is the only record that it existed
    log.warning("a stock was deleted (%d database rows, %d files); see logs/purge.log",
                result["rows"], result["files"])
    return clean(result)
