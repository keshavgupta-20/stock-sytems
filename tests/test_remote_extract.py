"""Whole-report extraction on an OCR worker (ocr.remote.extract_on_worker).

Offline like test_azure_ocr.py: Blob Storage and Service Bus are emulated on disk, the
coordinator and the worker are the production classes, and the worker really starts
``python -m stocksectors.remote_extract`` in a separate process. The reports have a text
layer, so no Tesseract is needed. A worker-extracted report must give exactly what the
same report gives when extracted on the machine itself.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from fastapi.testclient import TestClient

from conftest import FILLER, add_company
from stocksectors import db, holds, ocr
from stocksectors.azure_cloud import contracts as c
from stocksectors.azure_cloud import coordinator as coord_mod
from stocksectors.azure_cloud import settings as settings_mod
from stocksectors.azure_cloud.blob_storage import LocalBlobStore
from stocksectors.azure_cloud.coordinator import Coordinator
from stocksectors.azure_cloud.service_bus import DirectoryBus
from stocksectors.azure_cloud.task_store import HttpTaskStore
from stocksectors.ocr_worker import ExtractJobFailed, Worker, WorkerConfig

# the worker refuses OCR work without Tesseract's English data, as on a real worker VM
needs_tesseract = pytest.mark.skipif(not ocr.tessdata_dir(), reason="Tesseract is not installed")

SYMBOL, FY = "INDOFARM", "FY26"
NAME = "Indo Farm Equipment Limited"
PAGES = [
    f"{NAME}\nAnnual Report 2025-26\n" + FILLER,
    ("Business Overview. Indo Farm Equipment Limited manufactures hydraulic pick and carry "
     "cranes and tractors at its plants in Baddi. " * 3),
    FILLER,
    ("Statement of Profit and Loss for the year ended 31st March 2026\n"
     "Revenue from operations 388.11 348.70\nProfit before tax 40.12 35.10\n"
     "Earnings per equity share (Rs) Basic 8.10 7.20\n" + FILLER),
    ("Note 38: Segment Information (Ind AS 108)\nThe operating segments are Cranes, "
     "Tractor and NBFC.\nSegment revenue (Rs crore)  FY26  FY25\nCranes  225.05  198.10\n"
     "Tractor  141.70  133.20\nNBFC  21.36  17.40\nTotal revenue from operations  388.11  "
     "348.70"),
    FILLER,
]


def _no_ocr_here(*_a, **_k):
    raise AssertionError("the database VM must not read pages itself")


def make_report(path: Path, pages=PAGES) -> Path:
    doc = pymupdf.open()
    for t in pages:
        doc.new_page().insert_textbox(pymupdf.Rect(50, 50, 550, 800), t, fontsize=9)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


@pytest.fixture
def rx(cfg, conn, tmp_path, monkeypatch):
    """azure backend, extraction on the worker, emulated Azure, one worker."""
    cfg.ocr.enabled = True
    cfg.ocr.backend = "azure"
    cfg.ocr.remote.extract_on_worker = True
    cfg.azure.emulator_dir = str(tmp_path / "emu")
    cfg.ocr.remote.result_poll_interval_seconds = 0.02
    cfg.ocr.remote.task_wait_timeout_seconds = 0
    cfg.validate.min_pages_main = 1
    monkeypatch.setattr(ocr, "execute_ocr_local", _no_ocr_here)
    monkeypatch.setattr(ocr, "execute_ocr_remote", _no_ocr_here)
    settings = settings_mod.load()
    bus = DirectoryBus(tmp_path / "emu" / "queues", lock_seconds=30, max_delivery_count=5)
    blobs = LocalBlobStore(tmp_path / "emu" / "blobs")
    coord = Coordinator(settings, blobs=blobs, bus=bus)
    coord_mod.set_instance(coord)
    worker = Worker(WorkerConfig("ocrvm-test", concurrency=1, scratch=tmp_path / "scratch",
                                 max_page_attempts=2), settings, blobs=blobs, bus=bus)
    add_company(conn, SYMBOL, NAME)
    yield SimpleNamespace(cfg=cfg, conn=conn, coord=coord, worker=worker, bus=bus,
                          blobs=blobs, settings=settings, tmp=tmp_path)
    coord_mod.set_instance(None)


def _rows(conn):
    return conn.execute("SELECT * FROM ocr_tasks").fetchall()


def _outputs(cfg) -> dict[str, str]:
    folder = cfg.paths.data / SYMBOL
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(folder.iterdir())
            if p.suffix != ".pdf"}


def _stage(conn):
    cid = db.company_by_symbol(conn, SYMBOL)["id"]
    row = db.get_stage(conn, cid, FY)
    return row["stage"], row["message"], row["report_path"]


@needs_tesseract
def test_worker_extraction_matches_local_extraction(rx):
    make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf")
    # database VM: one job for the whole report, a machine stage (never a hold)
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    rows = _rows(rx.conn)
    assert [r["mode"] for r in rows] == ["extract"] and rows[0]["page_count"] == len(PAGES)
    assert holds.open_hold(rx.conn, SYMBOL, FY) is None
    assert not (rx.cfg.paths.data / SYMBOL / f"pages_{FY}.txt").exists()

    rx.worker.run(once=True)                      # a separate extraction process
    rx.coord.pump()
    assert {r["status"] for r in _rows(rx.conn)} == {"completed"}
    assert holds.drain_ocr_pending(rx.conn, max_seconds=30) == [(SYMBOL, FY, "extracted")]
    remote_files, remote_stage = _outputs(rx.cfg), _stage(rx.conn)
    assert f"pages_{FY}.txt" in remote_files and f"selection_{FY}.csv" in remote_files
    assert "Segment Information" in remote_files[f"pages_{FY}.txt"]
    assert _rows(rx.conn) == []                   # applied: the job row is cleared

    # the same report extracted on this machine gives the same files and stage
    for name in remote_files:
        (rx.cfg.paths.data / SYMBOL / name).unlink()
    rx.cfg.ocr.backend = "local"                  # OCR stays on: nothing needs reading
    cid = db.company_by_symbol(rx.conn, SYMBOL)["id"]
    db.set_stage(rx.conn, cid, FY, "downloaded", None)
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "extracted"
    assert _outputs(rx.cfg) == remote_files
    assert _stage(rx.conn) == remote_stage


@needs_tesseract
def test_failed_checks_become_the_same_hold(rx):
    pages = [FILLER] * 3                          # no company name, no year, no P&L
    make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf", pages)
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    rx.worker.run(once=True)
    rx.coord.pump()
    assert holds.drain_ocr_pending(rx.conn, max_seconds=30) == [(SYMBOL, FY, "on_hold")]
    remote = dict(holds.open_hold(rx.conn, SYMBOL, FY))

    holds.resolve(rx.conn, SYMBOL, FY, "test")
    rx.cfg.ocr.backend = "local"
    cid = db.company_by_symbol(rx.conn, SYMBOL)["id"]
    db.set_stage(rx.conn, cid, FY, "downloaded", None)
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "on_hold"
    local = dict(holds.open_hold(rx.conn, SYMBOL, FY))
    for key in ("step", "reason", "detail", "action_needed"):
        assert remote[key] == local[key], key


@needs_tesseract
def test_extraction_that_keeps_failing_becomes_an_owner_hold(rx):
    make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf")

    def crash(jobdir, timeout):
        raise ExtractJobFailed("extraction process exited with 1: MemoryError")
    rx.worker.extract_fn = crash
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    calls = []
    rx.worker.extract_fn = lambda jobdir, timeout: calls.append(1) or crash(jobdir, timeout)
    rx.worker.run(once=True)          # delivery 1 retried, delivery 2 given up: failed result
    rx.coord.pump()
    assert len(calls) == 2
    assert {r["status"] for r in _rows(rx.conn)} == {"dead_letter"}
    assert holds.drain_ocr_pending(rx.conn, max_seconds=30) == [(SYMBOL, FY, "on_hold")]
    h = holds.open_hold(rx.conn, SYMBOL, FY)
    assert h["reason"] == "extract_failed" and "MemoryError" in h["detail"]
    assert _rows(rx.conn) == []                   # resume plans a fresh job
    holds.resolve(rx.conn, SYMBOL, FY, "test")
    cid = db.company_by_symbol(rx.conn, SYMBOL)["id"]
    db.set_stage(rx.conn, cid, FY, "downloaded", None)
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    assert [r["status"] for r in _rows(rx.conn)] == ["published"]   # a fresh job


@needs_tesseract
def test_split_roles_multi_part_report_and_ocr_cache(rx):
    """Database VM + leader VM over the internal API: every part and the OCR cache go to
    Blob Storage through the leader; the worker's files land on the database VM."""
    import api.main as api_main
    folder = rx.cfg.paths.data / SYMBOL
    make_report(folder / f"annual_report_{FY}_part1.pdf", PAGES[:3])
    make_report(folder / f"annual_report_{FY}_part2.pdf", PAGES[3:])
    paths = [folder / f"annual_report_{FY}_part1.pdf", folder / f"annual_report_{FY}_part2.pdf"]
    # an OCR cache from earlier work on this machine (valid for these files, no pages)
    ocr._save_cache(ocr.cache_file(SYMBOL, FY), paths, {})

    rx.cfg.azure.role = "database"
    db_coord = Coordinator(settings_mod.load(), blobs=rx.blobs, bus=None, role="database")
    coord_mod.set_instance(db_coord)
    client = TestClient(api_main.app)
    url = "http://10.40.0.36:8000"

    def transport(method, u, body):
        r = client.request(method, u[len(url):], json=body,
                           headers={"X-Requested-With": "stocksectors"})
        return r.status_code, r.content
    leader_settings = settings_mod.load()
    leader_settings.role, leader_settings.database_api_url = "leader", url
    leader = Coordinator(leader_settings, blobs=rx.blobs, bus=rx.bus, role="leader",
                         store=HttpTaskStore(url, transport))

    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    assert rx.blobs.list_names("annual-reports") == []      # the database VM uploads nothing
    leader.pump()
    names = sorted(rx.blobs.list_names("annual-reports"))
    assert len(names) == 3 and sum(n.endswith(".pdf") for n in names) == 2
    assert any("ocr-cache-" in n for n in names)
    job = json.loads(_rows(rx.conn)[0]["job_json"])
    assert [p["name"] for p in job["parts"]] == [p.name for p in paths]

    rx.worker.run(once=True)
    leader.pump()
    assert holds.drain_ocr_pending(rx.conn, max_seconds=30) == [(SYMBOL, FY, "extracted")]
    text = (folder / f"pages_{FY}.txt").read_text(encoding="utf-8")
    assert "part 2, page 2" in text and "Segment Information" in text


def test_a_pdf_changed_before_publishing_cancels_the_job(rx):
    path = make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf")
    rx.cfg.azure.role = "database"            # recorded, not published yet
    rx.coord.role = "database"
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    make_report(path, PAGES[:2])              # owner placed another file
    rx.coord.role = "single"
    rx.coord.pump()
    assert [r["status"] for r in _rows(rx.conn)] == ["cancelled"]


def test_outcome_contract_refuses_unsafe_files():
    ok = {"kind": "stage", "stage": "extracted", "files": {"pages_FY26.txt": "x"}}
    c._check_outcome(ok, "t")
    for bad in ("../pages_FY26.txt", "annual_report_FY26.pdf", ".hidden_FY26", "a/b_FY26.txt"):
        with pytest.raises(c.ContractError):
            c._check_outcome(dict(ok, files={bad: "x"}), "t")
    with pytest.raises(c.ContractError):
        c._check_outcome({"kind": "hold"}, "t")


def test_apply_writes_only_this_years_plain_files(rx):
    from stocksectors import remote_extract
    company = db.company_by_symbol(rx.conn, SYMBOL)
    written = remote_extract.apply(rx.conn, company, FY, {
        "kind": "stage", "stage": "extracted",
        "stage_row": {"stage": "on_hold", "message": "x"},          # not a worker stage
        "files": {f"pages_{FY}.txt": "ok", "pages_FY25.txt": "other year"}})
    assert written == [f"pages_{FY}.txt"]
    assert not (rx.cfg.paths.data / SYMBOL / "pages_FY25.txt").exists()
    assert db.get_stage(rx.conn, company["id"], FY) is None


def test_extract_job_key_ignores_the_cache_and_tracks_inputs(rx):
    from stocksectors import remote_extract
    path = make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf")
    company = db.company_by_symbol(rx.conn, SYMBOL)
    t1 = remote_extract.build_task(rx.conn, company, FY, [path], False, "annual-reports")
    ocr._save_cache(ocr.cache_file(SYMBOL, FY), [path], {})
    t2 = remote_extract.build_task(rx.conn, company, FY, [path], False, "annual-reports")
    t3 = remote_extract.build_task(rx.conn, company, FY, [path], True, "annual-reports")
    assert t1.idempotency_key == t2.idempotency_key != t3.idempotency_key
    assert "cache" in t2.job and "paths" not in t2.job["config"]
    assert c.OcrTask.from_json(t2.to_json()).job == t2.job
    shutil.rmtree(rx.cfg.paths.data / SYMBOL)


@needs_tesseract
def test_an_app_update_does_not_send_finished_reports_again(rx, monkeypatch):
    """The VMs updated while reports were queued: jobs planned by the older build are the
    same jobs. A finished one is applied (not sent again), and a copy queued by the bug
    this fixes is dropped with it."""
    from stocksectors import remote_extract
    make_report(rx.cfg.paths.data / SYMBOL / f"annual_report_{FY}.pdf")
    monkeypatch.setattr(remote_extract, "app_build", lambda: "old-build")
    assert holds.check_and_extract(rx.conn, SYMBOL, FY) == "ocr_pending"
    rx.worker.run(once=True)
    rx.coord.pump()
    assert [r["status"] for r in _rows(rx.conn)] == ["completed"]

    # the copy an older version of this code queued after the update (other key)
    old = dict(_rows(rx.conn)[0])
    job = json.loads(old["job_json"])
    job["build"] = "new-build"
    rx.conn.execute(
        "INSERT INTO ocr_tasks (task_id, idempotency_key, company_id, fiscal_year, "
        "report_fingerprint, source_sha256, source_blob, part_index, mode, language, dpi, "
        "pages_json, page_count, ocr_profile_version, status, created_at, updated_at, "
        "job_json) SELECT 'copy', 'copy-key', company_id, fiscal_year, report_fingerprint, "
        "source_sha256, source_blob, part_index, mode, language, dpi, pages_json, page_count, "
        "ocr_profile_version, 'published', created_at, updated_at, ? FROM ocr_tasks "
        "WHERE task_id = ?", (json.dumps(job, sort_keys=True), old["task_id"]))
    rx.conn.commit()

    monkeypatch.setattr(remote_extract, "app_build", lambda: "new-build")
    assert holds.drain_ocr_pending(rx.conn, max_seconds=30) == [(SYMBOL, FY, "extracted")]
    assert _rows(rx.conn) == []                   # applied, and the queued copy dropped
    assert (rx.cfg.paths.data / SYMBOL / f"pages_{FY}.txt").exists()

