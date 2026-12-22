"""Remote OCR (ocr.backend: azure): contracts, coordinator, worker and the report flow.

Everything runs offline: Blob Storage and Service Bus are emulated on disk
(azure_cloud.blob_storage.LocalBlobStore, azure_cloud.service_bus.DirectoryBus), the
coordinator and the worker are the production classes, and the worker's Tesseract call is
replaced by a fake unless a test says otherwise. Local Tesseract on the "coordinator" is
made to fail loudly, so a test passes only if no local OCR ran.
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest

from conftest import FILLER, add_company, make_scanned_pdf
from stocksectors import db, extract, holds, ocr, pipeline, validate
from stocksectors.azure_cloud import contracts as c
from stocksectors.azure_cloud import coordinator as coord_mod
from stocksectors.azure_cloud import settings as settings_mod
from stocksectors.azure_cloud.blob_storage import LocalBlobStore
from stocksectors.azure_cloud.coordinator import Coordinator
from stocksectors.azure_cloud.service_bus import DirectoryBus
from stocksectors.ocr_worker import Worker, WorkerConfig

SHA = "a" * 64
OCR_TEXT = "Revenue from operations 1,234.56 Statement of profit and loss " + FILLER


def fake_ocr(calls=None, fail_pages=()):
    """Worker OCR stand-in: text naming the page, or an error for fail_pages."""
    def run(pdf: Path, task: c.OcrTask) -> list[c.PageResult]:
        out = []
        for p in task.pages:
            if calls is not None:
                calls.append((task.mode, p.global_page_index))
            if p.global_page_index in fail_pages:
                out.append(c.PageResult(p.local_page_index, p.global_page_index, "", "",
                                        "RuntimeError: tesseract crashed"))
            else:
                text = f"{OCR_TEXT} page {p.global_page_index + 1} {task.mode}"
                out.append(c.PageResult(p.local_page_index, p.global_page_index, text, text))
        return out
    return run


def _no_local_tesseract(*_a, **_k):
    raise AssertionError("local Tesseract must not run in azure mode")


@pytest.fixture
def az(cfg, conn, tmp_path, monkeypatch):
    """Azure backend with emulated Blob Storage + Service Bus, one worker."""
    cfg.ocr.enabled = True
    cfg.ocr.backend = "azure"
    cfg.azure.emulator_dir = str(tmp_path / "emu")
    cfg.ocr.remote.result_poll_interval_seconds = 0.02
    cfg.ocr.remote.task_wait_timeout_seconds = 0
    cfg.ocr.remote.extract_on_worker = False     # page OCR tasks (test_remote_extract.py: jobs)
    cfg.validate.min_pages_main = 1
    monkeypatch.setattr(ocr, "tessdata_dir", _no_local_tesseract)
    monkeypatch.setattr(ocr, "execute_ocr_local", _no_local_tesseract)
    monkeypatch.setattr(ocr, "_run", _no_local_tesseract)
    monkeypatch.setattr(validate, "has_pnl", lambda *a, **k: True)
    monkeypatch.setattr(validate, "name_on_pages", lambda *a, **k: True)
    monkeypatch.setattr(validate, "year_pattern", lambda fy: __import__("re").compile(""))
    settings = settings_mod.load()
    bus = DirectoryBus(tmp_path / "emu" / "queues", lock_seconds=30, max_delivery_count=5)
    blobs = LocalBlobStore(tmp_path / "emu" / "blobs")
    coord = Coordinator(settings, blobs=blobs, bus=bus)
    coord_mod.set_instance(coord)
    calls: list = []
    worker = Worker(WorkerConfig("ocrvm-test", concurrency=1, scratch=tmp_path / "scratch",
                                 max_page_attempts=3), settings, blobs=blobs, bus=bus,
                    ocr_fn=fake_ocr(calls))
    yield SimpleNamespace(cfg=cfg, conn=conn, coord=coord, worker=worker, bus=bus, blobs=blobs,
                          settings=settings, calls=calls, tmp=tmp_path)
    coord_mod.set_instance(None)


def _tasks(conn, status=None):
    sql = "SELECT * FROM ocr_tasks"
    rows = conn.execute(sql + (" WHERE status = ?" if status else ""),
                        (status,) if status else ()).fetchall()
    return rows


def _scanned(az, symbol="SCANCO", pages=5):
    add_company(az.conn, symbol)
    path = az.cfg.paths.data / symbol / "annual_report_FY26.pdf"
    make_scanned_pdf(path)
    if pages != 5:
        doc = pymupdf.open(str(path))
        while doc.page_count < pages:
            doc.insert_pdf(pymupdf.open(str(path)), from_page=0, to_page=0)
        doc.save(str(path) + ".tmp")
        doc.close()
        Path(str(path) + ".tmp").replace(path)
    return path


# ------------------------------------------------------------------ contracts
def _task(**kw) -> c.OcrTask:
    pages = kw.pop("pages", [c.PageRef(1, 11), c.PageRef(2, 12)])
    base = dict(task_id="t1", symbol="ABC", fiscal_year="FY26", report_fingerprint=SHA,
                source_sha256="b" * 64, source_blob="annual-reports/ABC/FY26/x/part-001.pdf",
                part_index=1, mode="full_page", language="eng", dpi=400, pages=pages,
                ocr_profile_version="1")
    base.update(kw)
    key = c.idempotency_key(source_sha256=base["source_sha256"], report_fingerprint=SHA,
                            part_index=base["part_index"], pages=pages, mode=base["mode"],
                            dpi=base["dpi"], language=base["language"], profile="1")
    return c.OcrTask(idempotency_key=key, **base)


def test_task_round_trip_and_schema_version():
    t = _task()
    back = c.OcrTask.from_json(t.to_json())
    assert back == t and back.report_key == "ABC:FY26"
    d = json.loads(t.to_json())
    d["schema_version"] = 2
    with pytest.raises(c.ContractError, match="schema_version"):
        c.OcrTask.from_dict(d)
    for bad in ({"mode": "both"}, {"dpi": True}, {"pages": []}, {"source_sha256": "zz"},
                {"source_blob": "noslash"}, {"idempotency_key": SHA}):
        d = json.loads(t.to_json())
        d.update(bad)
        with pytest.raises(c.ContractError):
            c.OcrTask.from_dict(d)
    with pytest.raises(c.ContractError):
        c.OcrTask.from_json("not json")


def test_idempotency_key_is_deterministic_and_sensitive():
    k = _task().idempotency_key
    assert k == _task(task_id="other").idempotency_key           # task id is not identity
    assert k == _task(pages=[c.PageRef(2, 12), c.PageRef(1, 11)]).idempotency_key   # order
    for change in ({"mode": "pictures"}, {"dpi": 300}, {"language": "hin"},
                   {"source_sha256": "c" * 64}, {"part_index": 0},
                   {"pages": [c.PageRef(1, 11)]}):
        assert _task(**change).idempotency_key != k, change


def test_result_mismatch_detects_stale_and_wrong_pages():
    t = _task()
    r = c.OcrResult(task_id=t.task_id, idempotency_key=t.idempotency_key, symbol="ABC",
                    fiscal_year="FY26", report_fingerprint=SHA, source_sha256=t.source_sha256,
                    part_index=1, mode="full_page", language="eng", dpi=400,
                    ocr_profile_version="1", worker_id="w", status="completed",
                    pages=[c.PageResult(1, 11, "a", "a"), c.PageResult(2, 12, "b", "b")])
    assert c.OcrResult.from_json(r.to_json()).mismatches(t) == []
    stale = c.OcrResult.from_json(r.to_json())
    stale.source_sha256 = "d" * 64
    assert any("source_sha256" in m for m in stale.mismatches(t))
    short = c.OcrResult.from_json(r.to_json())
    short.pages = short.pages[:1]
    assert any("pages" in m for m in short.mismatches(t))
    bad = json.loads(r.to_json())
    bad["pages"][0]["global_page_index"] = True
    with pytest.raises(c.ContractError):
        c.OcrResult.from_json(json.dumps(bad))


# ------------------------------------------------------------------ planning
def test_multi_part_pages_map_local_and_global(az):
    add_company(az.conn, "TWOPART")
    folder = az.cfg.paths.data / "TWOPART"
    make_scanned_pdf(folder / "annual_report_FY26_part1.pdf")   # 5 pages: global 0-4
    make_scanned_pdf(folder / "annual_report_FY26_part2.pdf")   # 5 pages: global 5-9
    paths = extract.report_parts(folder, "FY26")
    plan = ocr.plan_ocr(paths, [""] * 10, {}, can_read=True)
    tasks = az.coord.build_tasks("TWOPART", "FY26", paths, plan)
    assert [t.part_index for t in tasks] == [0, 0, 1, 1]
    assert all(t.mode == "full_page" for t in tasks)
    refs = [(t.part_index, p.local_page_index, p.global_page_index) for t in tasks for p in t.pages]
    assert refs == [(0, i, i) for i in range(5)] + [(1, i, i + 5) for i in range(5)]
    assert tasks[2].source_sha256 == ocr.file_sha256(paths[1])
    assert tasks[2].source_blob.endswith("part-001.pdf")
    assert plan.locate(7) == (1, 2)
    again = az.coord.build_tasks("TWOPART", "FY26", paths, plan)
    assert [t.idempotency_key for t in again] == [t.idempotency_key for t in tasks]


def test_worker_uses_full_page_or_picture_mode(az, monkeypatch, tmp_path):
    from stocksectors import ocr_worker
    seen = []
    monkeypatch.setattr(ocr, "ocr_page", lambda page, full, *a: (seen.append(full), ("t", "t"))[1])
    monkeypatch.setattr(ocr_worker, "_tesseract_dir", lambda lang: "x")
    pdf = make_scanned_pdf(tmp_path / "p.pdf")
    ocr_worker.ocr_task_pages(pdf, _task(pages=[c.PageRef(0, 0)], part_index=0))
    ocr_worker.ocr_task_pages(pdf, _task(pages=[c.PageRef(0, 0)], part_index=0, mode="pictures"))
    assert seen == [True, False]


# ------------------------------------------------------------------ the report flow
def test_scanned_report_flows_through_remote_ocr(az):
    _scanned(az)
    # validation needs full-page OCR: tasks are published, the report waits (no hold)
    stage = holds.check_and_extract(az.conn, "SCANCO", "FY26")
    assert stage == "ocr_pending"
    assert holds.open_hold(az.conn, "SCANCO", "FY26") is None
    assert stage not in pipeline.OWNER_STAGES
    rows = _tasks(az.conn)
    assert len(rows) == 2 and {r["status"] for r in rows} == {"published"}   # 3 + 2 pages
    assert sorted(r["page_count"] for r in rows) == [2, 3]
    # the PDF went to Blob Storage once, under its fingerprint
    assert len(az.blobs.list_names("annual-reports")) == 1

    az.worker.run(once=True)
    assert len(az.calls) == 5 and all(m == "full_page" for m, _ in az.calls)
    done = holds.drain_ocr_pending(az.conn, max_seconds=10)
    assert done == [("SCANCO", "FY26", "extracted")]
    text = (az.cfg.paths.data / "SCANCO" / "pages_FY26.txt").read_text(encoding="utf-8")
    assert "(OCR) =====" in text and "1,234.56" in text
    # merged into the cache in schema 2, keyed by the PDF's SHA-256
    cache = json.loads(ocr.cache_file("SCANCO", "FY26").read_text(encoding="utf-8"))
    assert cache["schema"] == 2 and cache["parts"][0]["sha256"] == ocr.file_sha256(
        extract.report_parts(az.cfg.paths.data / "SCANCO", "FY26")[0])
    assert len(cache["pages"]) == 5
    # validation and extraction shared the OCR: no second set of tasks
    assert len(_tasks(az.conn)) == 2 and len(az.calls) == 5
    assert all(r["status"] == "completed" and r["worker_id"] == "ocrvm-test"
               for r in _tasks(az.conn))
    # running everything again creates nothing new
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26", force=True) == "extracted"
    assert len(_tasks(az.conn)) == 2


def test_picture_ocr_is_planned_after_validation_and_filtered(az, tmp_path):
    add_company(az.conn, "PICCO")
    path = az.cfg.paths.data / "PICCO" / "annual_report_FY26.pdf"
    path.parent.mkdir(parents=True)
    src = pymupdf.open()
    tab = src.new_page(width=400, height=200)
    tab.insert_text((20, 40), "Segment revenue", fontsize=16)
    pix = tab.get_pixmap(dpi=100)
    doc = pymupdf.open()
    base = "Segment information. Segment revenue by reportable segment. " * 6
    for _ in range(3):
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 300), base, fontsize=9)
        page.insert_image(pymupdf.Rect(50, 320, 550, 570), pixmap=pix)
    doc.save(str(path))
    native = pymupdf.open(str(path))[0].get_text()
    # validation needs no OCR (pages have text); extraction plans picture OCR
    assert holds.check_and_extract(az.conn, "PICCO", "FY26") == "ocr_pending"
    rows = _tasks(az.conn)
    assert rows and {r["mode"] for r in rows} == {"pictures"}

    def pictures(pdf, task):   # page 1: a real table; pages 2-3: photo noise
        out = []
        for p in task.pages:
            add = ("\nSegment revenue FY26 FY25\nRice 22,658.10 20,100.00\nFMCG 156.16 140.20\n"
                   "Exports 1,203.40 1,100.90\nTotal revenue from operations 24,017.66 21,341.10"
                   if p.global_page_index == 0 else "\nee Se eee|| =. _ eo oe <p os =) Tt")
            out.append(c.PageResult(p.local_page_index, p.global_page_index,
                                    native + add, native + add))
        return out

    az.worker.ocr_fn = pictures
    az.worker.run(once=True)
    assert holds.drain_ocr_pending(az.conn, max_seconds=10) == [("PICCO", "FY26", "extracted")]
    text = (az.cfg.paths.data / "PICCO" / "pages_FY26.txt").read_text(encoding="utf-8")
    assert "(OCR of pictures)" in text and "22,658.10" in text
    assert "eo oe" not in text                                    # useful_addition() kept
    cache = json.loads(ocr.cache_file("PICCO", "FY26").read_text(encoding="utf-8"))
    keep = {k: v["keep"] for k, v in cache["pages"].items()}
    assert keep == {"0": True, "1": False, "2": False}


def test_duplicate_task_delivery_does_not_ocr_twice(az):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    row = _tasks(az.conn)[0]
    az.bus.send(az.settings.ocr_tasks_queue,
                az.coord.task_from_row(az.conn.execute(
                    "SELECT t.*, 'SCANCO' symbol FROM ocr_tasks t WHERE task_id = ?",
                    (row["task_id"],)).fetchone()).to_json(), message_id=row["task_id"])
    az.worker.run(once=True)
    assert len(az.calls) == 5                    # 3 + 2 pages, the duplicate found the blob
    az.coord.pump()
    assert {r["status"] for r in _tasks(az.conn)} == {"completed"}


def test_duplicate_and_unknown_notifications(az):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    az.worker.run(once=True)
    az.coord.pump()
    row = _tasks(az.conn, "completed")[0]
    dup = c.Notification(kind="result", task_id=row["task_id"],
                         idempotency_key=row["idempotency_key"], worker_id="w",
                         status="completed", result_blob=row["result_blob"])
    az.bus.send(az.settings.ocr_results_queue, dup.to_json())
    az.bus.send(az.settings.ocr_results_queue, c.Notification(
        kind="result", task_id="nope", idempotency_key=SHA, worker_id="w", status="completed",
        result_blob="ocr-results/x.json").to_json())
    az.bus.send(az.settings.ocr_results_queue, "{broken")
    assert az.coord.dispatch_results() == 3
    assert az.conn.execute("SELECT status FROM ocr_tasks WHERE task_id = ?",
                           (row["task_id"],)).fetchone()[0] == "completed"
    # an unknown task (applied and forgotten, or a dropped copy) is acknowledged quietly;
    # only the malformed message is dead-lettered
    assert az.bus.depth(az.settings.ocr_results_queue)["dead"] == 1


def test_invalid_result_is_rejected_then_dead_lettered(az):
    az.cfg.ocr.remote.max_application_attempts = 2
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    row = _tasks(az.conn)[0]
    task = az.coord.task_from_row(az.conn.execute(
        "SELECT t.*, 'SCANCO' symbol FROM ocr_tasks t WHERE task_id = ?",
        (row["task_id"],)).fetchone())
    name = c.result_blob_name("SCANCO", "FY26", task.report_fingerprint, 0, task.task_id)

    def bad_result():
        az.blobs.upload_bytes("ocr-results", name, b'{"schema_version": 1, "status": "odd"}')
        az.bus.send(az.settings.ocr_results_queue, c.Notification(
            kind="result", task_id=task.task_id, idempotency_key=task.idempotency_key,
            worker_id="w", status="completed",
            result_blob=f"ocr-results/{name}").to_json())
        az.coord.dispatch_results()
        return az.conn.execute("SELECT status, attempt_count, last_error FROM ocr_tasks WHERE "
                               "task_id = ?", (task.task_id,)).fetchone()

    first = bad_result()
    assert first["status"] == "pending" and "rejected result" in first["last_error"]
    assert bad_result()["status"] == "dead_letter"


def test_stale_result_from_an_older_pdf_is_not_merged(az):
    path = _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    old_keys = {r["idempotency_key"] for r in _tasks(az.conn)}
    az.worker.run(once=True)
    az.coord.pump()
    # the owner replaces the PDF before the report was finished
    make_scanned_pdf(path)
    doc = pymupdf.open(str(path))
    doc.new_page().insert_text((72, 72), "x")          # different bytes, 6 pages
    doc.save(str(path) + ".new")
    doc.close()
    Path(str(path) + ".new").replace(path)
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26") == "ocr_pending"
    new = [r for r in _tasks(az.conn) if r["idempotency_key"] not in old_keys]
    assert new and all(r["source_sha256"] == ocr.file_sha256(path) for r in new)
    assert not ocr.cache_file("SCANCO", "FY26").exists()       # nothing merged for the old file
    az.worker.run(once=True)
    assert holds.drain_ocr_pending(az.conn, max_seconds=10)[0][2] == "extracted"
    cache = json.loads(ocr.cache_file("SCANCO", "FY26").read_text(encoding="utf-8"))
    assert cache["parts"][0]["sha256"] == ocr.file_sha256(path)


def test_partial_result_after_page_retries(az):
    az.worker.cfg.max_page_attempts = 2
    az.worker.ocr_fn = fake_ocr(az.calls, fail_pages={1})
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    az.worker.run(once=True)               # delivery 1: page 2 failed -> abandoned, retried
    az.worker.run(once=True)               # delivery 2: returned as partial
    assert sum(1 for _, g in az.calls if g == 1) == 2
    az.coord.pump()
    rows = {r["page_count"]: r for r in _tasks(az.conn)}
    assert rows[3]["status"] == "completed" and "page 2" in rows[3]["last_error"]
    assert holds.drain_ocr_pending(az.conn, max_seconds=10)[0][2] == "extracted"
    cache = json.loads(ocr.cache_file("SCANCO", "FY26").read_text(encoding="utf-8"))
    assert cache["pages"]["1"]["keep"] is False and cache["pages"]["0"]["keep"] is True


def test_source_checksum_mismatch_is_a_failure(az):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    name = az.blobs.list_names("annual-reports")[0]
    az.blobs.upload_bytes("annual-reports", name, b"%PDF-1.4 tampered")
    az.worker.run(once=True)
    az.coord.pump()
    rows = _tasks(az.conn)
    assert {r["status"] for r in rows} == {"dead_letter"}
    assert "checksum mismatch" in rows[0]["last_error"] and not az.calls


def test_exhausted_retries_become_a_genuine_ocr_hold(az, monkeypatch):
    az.bus.max_delivery_count = 2
    _scanned(az)
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26") == "ocr_pending"

    def broken(*a, **k):
        raise ConnectionError("storage unreachable")
    monkeypatch.setattr(az.blobs, "download_to", broken)
    for _ in range(3):
        az.worker.run(once=True)              # abandoned each time, then dead-lettered
    az.coord.pump()
    rows = _tasks(az.conn)
    assert {r["status"] for r in rows} == {"dead_letter"}
    assert "MaxDeliveryCountExceeded" in rows[0]["last_error"]
    assert holds.drain_ocr_pending(az.conn, max_seconds=10) == [("SCANCO", "FY26", "on_hold")]
    h = holds.open_hold(az.conn, "SCANCO", "FY26")
    assert h["reason"] == "needs_ocr"
    # failed pages are not cached, so the owner can retry once workers are fixed
    assert not ocr.cache_file("SCANCO", "FY26").exists() or not json.loads(
        ocr.cache_file("SCANCO", "FY26").read_text(encoding="utf-8"))["pages"]
    monkeypatch.undo()
    assert az.coord.retry_failed() == 2


def test_api_restart_recovers_pending_tasks(az):
    _scanned(az)
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26") == "ocr_pending"
    # the API process dies; a new process makes a new coordinator from SQLite + queues
    coord_mod.set_instance(None)
    fresh = Coordinator(az.settings, blobs=LocalBlobStore(az.tmp / "emu" / "blobs"),
                        bus=DirectoryBus(az.tmp / "emu" / "queues"))
    coord_mod.set_instance(fresh)
    az.worker.run(once=True)
    assert holds.ocr_waiting_reports(az.conn) == [("SCANCO", "FY26", "ocr_pending")]
    assert holds.drain_ocr_pending(az.conn, max_seconds=10) == [("SCANCO", "FY26", "extracted")]


def test_queue_outage_keeps_the_report_pending(az, monkeypatch):
    _scanned(az)

    def down(*a, **k):
        raise ConnectionError("service bus unreachable")
    monkeypatch.setattr(az.bus, "send", down)
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26") == "ocr_pending"
    assert holds.open_hold(az.conn, "SCANCO", "FY26") is None
    assert {r["status"] for r in _tasks(az.conn)} == {"pending"}
    msg = db.get_stage(az.conn, az.conn.execute(
        "SELECT id FROM companies WHERE symbol='SCANCO'").fetchone()[0], "FY26")["message"]
    assert "service bus unreachable" in msg
    monkeypatch.undo()
    az.coord.pump()                                   # republished once the queue is back
    assert {r["status"] for r in _tasks(az.conn)} == {"published"}


def test_worker_never_touches_sqlite(az, monkeypatch):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")

    def forbidden(*a, **k):
        raise AssertionError("the OCR worker opened SQLite")
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    az.worker.run(once=True)
    monkeypatch.undo()
    assert len(az.calls) == 5


def test_status_reports_tasks_pages_and_workers(az):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    s = az.coord.status()
    assert s["tasks"]["published"] == 2 and s["pages_planned"] == 5
    assert s["reports_waiting"][0]["symbol"] == "SCANCO"
    assert s["oldest_pending_seconds"] is not None
    az.worker.run(once=True)
    az.coord.pump()
    s = az.coord.status()
    assert s["tasks"]["completed"] == 2 and s["pages_completed"] == 5
    assert s["workers"][0]["worker_id"] == "ocrvm-test" and s["workers"][0]["healthy"] is False
    assert s["workers"][0]["status"] == "stopped"


def test_dead_letter_reconciliation_of_invalid_task(az):
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    az.bus.send(az.settings.ocr_tasks_queue, '{"schema_version": 9, "task_id": "x"}')
    az.worker.run(once=True)
    assert az.bus.depth(az.settings.ocr_tasks_queue)["dead"] == 1
    az.coord.pump()                      # unknown task id: removed from the DLQ, no row changed
    assert az.bus.depth(az.settings.ocr_tasks_queue)["dead"] == 0
    assert {r["status"] for r in _tasks(az.conn)} == {"completed"}


# ------------------------------------------------------------------ cache, settings, schema
def test_cache_identity_uses_sha256_profile_and_is_atomic(cfg, tmp_path, monkeypatch):
    pdf = make_scanned_pdf(tmp_path / "r.pdf")
    cache = tmp_path / "ocr.json"
    pages = {0: ocr.OcrPage("text", "text")}
    ocr._save_cache(cache, [pdf], pages)
    assert ocr._read_cache(cache, [pdf])[0].plain == "text"
    assert not list(tmp_path.glob("*.tmp"))
    cfg.ocr.remote.profile_version = "2"                     # new OCR profile: re-read
    assert ocr._read_cache(cache, [pdf]) == {}
    cfg.ocr.remote.profile_version = "1"
    cfg.ocr.dpi = 300                                        # new DPI: re-read
    assert ocr._read_cache(cache, [pdf]) == {}
    cfg.ocr.dpi = 400
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["parts"][0]["sha256"] = "0" * 64                    # same size, other content
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert ocr._read_cache(cache, [pdf]) == {}
    # a schema-1 cache (sizes only, from before) is still used
    cache.write_text(json.dumps({"sizes": [pdf.stat().st_size], "language": "eng", "dpi": 400,
                                 "pages": {"0": {"plain": "old", "ai": "old"}}}), encoding="utf-8")
    assert ocr._read_cache(cache, [pdf])[0].plain == "old"


def test_azure_settings_validation(cfg, monkeypatch):
    s = settings_mod.load()
    assert s.problem() == "azure.enabled is false"
    cfg.azure.enabled = True
    cfg.azure.storage_account_url = "https://<storage-account>.blob.core.windows.net"
    cfg.azure.service_bus_namespace = "ns.servicebus.windows.net"
    assert "placeholder" in settings_mod.load().problem()
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_URL", "https://acct.blob.core.windows.net")
    assert settings_mod.load().problem() is None
    cfg.ocr.backend = "azure"
    cfg.ocr.enabled = True
    assert ocr.available()
    cfg.ocr.backend = "bogus"
    with pytest.raises(ValueError):
        ocr.backend()


def test_new_tables_are_added_to_an_old_database(tmp_path):
    path = tmp_path / "old.db"
    raw = sqlite3.connect(path)
    raw.executescript("CREATE TABLE schema_version (version INTEGER NOT NULL);"
                      "INSERT INTO schema_version VALUES (4);")
    raw.close()
    conn = db.connect(path)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"ocr_tasks", "processing_runs", "processing_run_events"} <= names
    assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == db.SCHEMA_VERSION
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_transient_stages_are_not_owner_stages():
    assert pipeline.OCR_WAIT_STAGES <= set(pipeline.STAGES)
    assert not pipeline.OCR_WAIT_STAGES & pipeline.OWNER_STAGES
    assert pipeline.OCR_WAIT_STAGES <= set(extract.REPROCESS_STAGES)


# ------------------------------------------------------------------ run history
def test_delete_stock_scrubs_run_history(conn):
    from stocksectors import purge
    conn.execute("INSERT INTO processing_runs (id, kind, title, status, params_json, started_at, "
                 "updated_at) VALUES (1, 'extract', 'Extract ABC', 'done', "
                 "'{\"symbols\": [\"ABC\", \"ABCD\"]}', 'x', 'x')")
    conn.executemany("INSERT INTO processing_run_events VALUES (1, ?, 'done_item', 'x', ?)",
                     [(1, '{"symbol": "ABC", "fy": "FY26"}'), (2, '{"symbol": "ABCD"}')])
    assert purge._scrub_run_history(conn, "ABC") == {"processing_run_events": 1,
                                                     "processing_runs": 1}
    row = conn.execute("SELECT title, params_json FROM processing_runs").fetchone()
    assert "ABC" not in row["title"] and '"ABCD"' in row["params_json"]
    assert [r[0] for r in conn.execute("SELECT seq FROM processing_run_events")] == [2]



def test_runs_survive_a_restart(cfg, conn):
    import importlib
    jobs_mod = importlib.import_module("api.jobs")
    mgr = jobs_mod.JobManager()
    job = mgr.start("import", "Import 0 files", {"x": 1},
                    lambda job, conn: (job.emit("done_item", symbol="ABC", fy="FY26"), "ok")[1])
    for _ in range(200):
        if job.status != "running":
            break
        time.sleep(0.02)
    jobs_mod.store.flush()
    row = conn.execute("SELECT * FROM processing_runs WHERE id = ?", (job.run_id,)).fetchone()
    assert row["status"] == "done" and row["summary"] == "ok" and row["finished_at"]
    assert conn.execute("SELECT COUNT(*) FROM processing_run_events WHERE run_id = ?",
                        (job.run_id,)).fetchone()[0] == job.last_seq
    # a run the previous process never finished
    conn.execute("INSERT INTO processing_runs (kind, title, status, started_at, updated_at) "
                 "VALUES ('extract', 'Extract 9 reports', 'running', 'x', 'x')")
    conn.commit()
    fresh = jobs_mod.JobManager()
    assert fresh.recover() == 1
    restored = {j.title: j for j in fresh.jobs.values()}
    assert restored["Extract 9 reports"].status == "interrupted"
    assert restored["Import 0 files"].items["ABC FY26"]["state"] == "done_item"
    nxt = fresh.start("import", "next", {}, lambda job, conn: "ok")
    assert nxt.id > max(j.id for j in restored.values())
    for _ in range(200):
        if nxt.status != "running":
            break
        time.sleep(0.02)
    jobs_mod.store.flush()
    assert nxt.db_path == str(cfg.db_path)
