"""B1: GET requests read without the write lock and never write."""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from scripts.seed_demo import seed
from stocksectors import config, db


@pytest.fixture
def client(tmp_path, monkeypatch):
    config.set_config(None)
    path = seed(tmp_path / "demo.db")
    monkeypatch.setenv("STOCKSECTORS_DB", str(path))
    cfg = config.get_config()
    monkeypatch.setattr(cfg.paths, "data", tmp_path / "data")
    (tmp_path / "data").mkdir()
    from api.jobs import jobs
    from api.main import app
    jobs.jobs.clear()
    yield TestClient(app, headers={"X-Requested-With": "stocksectors"}), path
    jobs.jobs.clear()
    config.set_config(None)


def test_reads_not_blocked_by_writer(client):
    tc, path = client
    db.init(path)   # WAL, as at API startup
    started, release = threading.Event(), threading.Event()

    def writer():
        w = sqlite3.connect(str(path))
        w.execute("BEGIN IMMEDIATE")
        w.execute("INSERT INTO notes (company_id, body) SELECT id, 'x' FROM companies LIMIT 1")
        started.set()
        release.wait(10)
        w.rollback()
        w.close()

    t = threading.Thread(target=writer)
    t.start()
    try:
        assert started.wait(5)
        for url in ("/api/stocks", "/api/tree", "/api/meta"):
            t0 = time.perf_counter()
            r = tc.get(url)
            assert r.status_code == 200, (url, r.text)
            assert time.perf_counter() - t0 < 1.0, url
    finally:
        release.set()
        t.join()


def test_get_routes_do_not_write(client, monkeypatch):
    tc, path = client
    from api.main import app
    tc.get("/api/meta")   # first connection may create the schema
    node = tc.get("/api/tree").json()["nodes"][0]["node_id"]
    first = tc.get("/api/stocks").json()["rows"][0]
    cid, sym = first["company_id"], first["symbol"]
    opened = []
    real = db.connect
    current = {"url": ""}
    # GET /api/holds may put downloads that never finished on hold (hold_stuck): it writes
    writes_on_purpose = {"/api/holds"}

    def spy(p, *a, **k):
        if current["url"] not in writes_on_purpose:
            opened.append(k.get("readonly", False))
        return real(p, *a, **k)
    monkeypatch.setattr(db, "connect", spy)
    skip = {"/api/jobs/{job_id}/events", "/api/files/{symbol}/{name}"}
    for route in app.routes:
        if "GET" not in getattr(route, "methods", ()) or route.path in skip or \
                not route.path.startswith("/api"):
            continue
        url = (route.path.replace("{node_id}", str(node)).replace("{company_id}", str(cid))
               .replace("{symbol}", sym).replace("{fy}", "FY26").replace("{job_id}", "1"))
        current["url"] = url
        r = tc.get(url)
        assert r.status_code < 500, (url, r.status_code, r.text)
    raw = sqlite3.connect(str(path))
    try:
        assert raw.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        raw.close()
    assert opened and all(opened), "every connection a GET opens must be read-only"



def test_job_public_thread_safe():
    """B2: public() while the worker emits must never raise 'changed size during iteration'."""
    from api.jobs import Job
    job = Job(999, "fetch", "t", {})
    stop = threading.Event()

    def worker():
        i = 0
        while not stop.is_set():
            job.emit("done_item", symbol=f"S{i}", fy="FY26")
            i += 1
            if i % 500 == 0:   # keep memory small: start over now and then
                with job._cond:
                    job.items.clear()
                    job.events.clear()
    t = threading.Thread(target=worker)
    t.start()
    errors = 0
    end = time.time() + 1.5
    try:
        while time.time() < end:
            try:
                job.public(with_events=True)
                from api.jobs import jobs
                jobs.running(), jobs.list()
            except RuntimeError:
                errors += 1
    finally:
        stop.set()
        t.join()
    assert errors == 0


def test_runtime_error_is_500(client, monkeypatch):
    """B2/B10: only a job conflict is 409; any other RuntimeError is a 500 with an error id."""
    import api.main as main
    from api.jobs import JobConflict
    _, _ = client
    tc = TestClient(main.app, raise_server_exceptions=False,
                    headers={"X-Requested-With": "stocksectors"})

    def boom(*a, **k):
        raise RuntimeError("internal bug")
    monkeypatch.setattr(main.ui_data, "all_stocks", boom)
    r = tc.get("/api/stocks")
    assert r.status_code == 500 and "error id" in r.json()["detail"]
    assert "internal bug" not in r.json()["detail"]

    handlers = main.app.exception_handlers
    assert handlers[JobConflict] is main._conflict and RuntimeError not in handlers


def test_post_without_header_is_403(client):
    """B3: a write without the app's header (e.g. a form posted by another site) is refused."""
    from api.main import app
    bare = TestClient(app)
    r = bare.post("/api/holds/skip", json={"symbol": "ACE", "fy": "FY26"})
    assert r.status_code == 403
    r = bare.post("/api/reports/upload", files={"files": ("a.pdf", b"%PDF-1.4", "application/pdf")},
                  data={"symbol": "ACE", "fy": "FY26"})
    assert r.status_code == 403
    assert bare.get("/api/meta").status_code == 200   # reads need no header


def test_post_from_foreign_origin_is_403(client):
    tc, _ = client
    r = tc.post("/api/holds/skip", json={"symbol": "ACE", "fy": "FY26"},
                headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = tc.post("/api/holds/skip", json={"symbol": "ACE", "fy": "FY26"},
                headers={"Origin": "http://localhost:3000"})
    assert r.status_code != 403


def test_tree_companies_matches_per_node(client):
    """B5: the batch result equals the per-node result for every leaf."""
    tc, _ = client
    nodes = tc.get("/api/tree").json()["nodes"]
    batch = tc.get("/api/tree/companies").json()
    leaves = [n for n in nodes if not n["has_children"]]
    assert leaves
    for n in leaves:
        one = tc.get(f"/api/tree/nodes/{n['node_id']}/companies").json()
        assert batch.get(str(n["node_id"]), []) == one, n["name"]
    assert any(batch.values())


def test_value_error_is_500_user_error_is_400(client, monkeypatch):
    """B10: a stray ValueError is a bug (500 with an id); UserError is the user's (400)."""
    import api.main as main
    from stocksectors.errors import UserError
    tc = TestClient(main.app, raise_server_exceptions=False)

    def bug(*a, **k):
        raise ValueError("int() of junk")
    monkeypatch.setattr(main.ui_data, "all_stocks", bug)
    r = tc.get("/api/stocks")
    assert r.status_code == 500 and "junk" not in r.text and r.json()["error_id"]

    def user(*a, **k):
        raise UserError("Note is empty. Type some text first.")
    monkeypatch.setattr(main.ui_data, "all_stocks", user)
    r = tc.get("/api/stocks")
    assert r.status_code == 400 and r.json()["detail"].startswith("Note is empty")


def test_upload_too_large_413(client, monkeypatch):
    """B12: a file over upload.max_mb is refused while it streams; no temp file is left."""
    tc, _ = client
    cfg = config.get_config()
    monkeypatch.setattr(cfg.upload, "max_mb", 1)
    big = b"%PDF-1.4\n" + b"0" * (1024 * 1024 + 10)
    r = tc.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                files={"files": ("big.pdf", big, "application/pdf")})
    assert r.status_code == 413
    assert not list((cfg.paths.data / ".uploads").glob("*.pdf"))


def test_upload_too_many_files_400(client, monkeypatch):
    tc, _ = client
    cfg = config.get_config()
    monkeypatch.setattr(cfg.upload, "max_files", 2)
    files = [("files", (f"p{i}.pdf", b"%PDF-1.4 x", "application/pdf")) for i in range(3)]
    r = tc.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"}, files=files)
    assert r.status_code == 400 and "At most 2 files" in r.json()["detail"]


def test_upload_not_pdf_400(client):
    tc, _ = client
    r = tc.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                files={"files": ("x.pdf", b"<html>login</html>", "application/pdf")})
    assert r.status_code == 400 and "not a PDF" in r.json()["detail"]


def test_job_events_capped_by_seq(monkeypatch):
    """B8: events are capped per job; reads after a seq keep working past the cap."""
    import api.jobs as J
    monkeypatch.setattr(J, "MAX_EVENTS", 100)
    job = J.Job(1, "fetch", "t", {})
    for i in range(250):
        job.emit("done_item", symbol=f"S{i}", fy="FY26")
    assert len(job.events) <= 100 and job.last_seq == 250
    assert sum(job.dropped.values()) + len(job.events) == 250
    assert [e["seq"] for e in job.events_after(240)] == list(range(241, 251))
    assert job.events_after(5)[0]["seq"] == job.first_seq   # evicted range: what is kept
    assert job.public()["event_count"] == 250


def test_finished_jobs_pruned(monkeypatch):
    import api.jobs as J
    monkeypatch.setattr(J, "KEEP_FINISHED", 3)
    m = J.JobManager()
    for i in range(6):
        j = J.Job(100 + i, "x", "t", {}, status="done")
        j.finished_mono = time.monotonic()
        m.jobs[j.id] = j
    old = J.Job(50, "x", "t", {}, status="done")
    old.finished_mono = time.monotonic() - 2 * J.FINISHED_MAX_AGE_S
    m.jobs[50] = old
    m.jobs[200] = J.Job(200, "x", "t", {})            # running: always kept
    m.prune()
    assert sorted(m.jobs) == [103, 104, 105, 200]


def test_fetch_and_extract_run_at_the_same_time(client):
    """Owner's rule (2026-12-20): different kinds of jobs run together; approvals and
    deletes are not blocked by running jobs."""
    tc, _ = client
    from api.jobs import jobs
    release = threading.Event()

    def slow(job, conn):
        release.wait(5)
        return "ok"
    try:
        a = jobs.start("fetch", "t1", {}, slow)
        b = jobs.start("extract", "t2", {}, slow)
        assert {j.id for j in jobs.running()} >= {a.id, b.id}
        t0 = time.perf_counter()
        assert tc.get("/api/proposals").status_code == 200
        r = tc.post("/api/stocks/NOSUCH/delete", json={"confirm": "NOSUCH"})
        assert r.status_code == 404                      # answered, not blocked
        assert time.perf_counter() - t0 < 2
    finally:
        release.set()
