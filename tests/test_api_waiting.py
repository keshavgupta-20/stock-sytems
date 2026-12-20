"""Waiting tab API, and jobs showing a moved stock as fixed (live summary)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from scripts.seed_demo import seed
from stocksectors import config, db, holds

H = {"X-Requested-With": "stocksectors"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    config.set_config(None)
    path = seed(tmp_path / "demo.db")
    monkeypatch.setenv("STOCKSECTORS_DB", str(path))
    cfg = config.get_config()
    monkeypatch.setattr(cfg.paths, "data", tmp_path / "data")
    monkeypatch.setattr(cfg.paths, "holds_report", tmp_path / "holds_report.md")
    (tmp_path / "data").mkdir()
    from api.jobs import jobs
    from api.main import app
    jobs.jobs.clear()
    yield TestClient(app, headers=H), path
    jobs.jobs.clear()
    config.set_config(None)


def _hold(path, sym="ACE", fy="FY26"):
    conn = db.connect(path)
    try:
        return holds.hold(conn, sym, fy, "download", "not_on_nse", "NSE lists no report",
                          "Upload the report")["id"]
    finally:
        conn.close()


def _finished_job_with(*items):
    """A finished fetch job that left these 'SYM FY' items on hold."""
    from api.jobs import Job, jobs
    job = Job(900 + len(jobs.jobs), "fetch", "Fetch", {}, status="done")
    for it in items:
        sym, fy = it.split()
        job.emit("on_hold", symbol=sym, fy=fy, detail="not on NSE")
    job.held = list(items)
    job.summary = "downloaded 3"
    jobs.jobs[job.id] = job
    return job


def test_routes(client):
    tc, path = client
    hid = _hold(path)
    assert tc.post(f"/api/holds/{hid}/move-to-waiting", json={"reason": ""}).status_code == 400
    r = tc.post(f"/api/holds/{hid}/move-to-waiting",
                json={"reason": "Year ends in December", "expected_by": "2020-01-01"})
    assert r.status_code == 200, r.text
    wid = r.json()["ids"][0]
    rows = tc.get("/api/waiting").json()
    assert rows[0]["symbol"] == "ACE" and rows[0]["overdue"] and rows[0]["hold_reason"] == "not_on_nse"
    meta = tc.get("/api/meta").json()
    assert meta["waiting"] == 1 and meta["waiting_overdue"] == 1
    assert all(h["symbol"] != "ACE" for h in tc.get("/api/holds").json())
    assert tc.patch(f"/api/waiting/{wid}", json={"expected_by": None}).status_code == 200
    assert tc.get("/api/meta").json()["waiting_overdue"] == 0
    r = tc.post(f"/api/waiting/{wid}/move-to-hold", json={"note": "out now"})
    assert r.status_code == 200
    assert any(h["symbol"] == "ACE" for h in tc.get("/api/holds").json())
    assert tc.post(f"/api/waiting/{wid}/remove", json={}).status_code == 400   # closed already
    assert tc.post("/api/waiting/move-to-hold", json={"ids": [9999]}).status_code == 400


def test_bulk_and_remove(client):
    tc, path = client
    a, b = _hold(path, "ACE"), _hold(path, "VTL")
    r = tc.post("/api/holds/move-to-waiting", json={"ids": [a, b], "reason": "Company files late"})
    assert r.status_code == 200 and len(r.json()["ids"]) == 2
    r = tc.post("/api/waiting/move-to-hold", json={"ids": r.json()["ids"]})
    assert r.status_code == 200 and len(r.json()["hold_ids"]) == 2
    hid = holds.open_hold(db.connect(path), "ACE", "FY26")["id"]
    wid = tc.post(f"/api/holds/{hid}/move-to-waiting", json={"reason": "late"}).json()["ids"][0]
    assert tc.post(f"/api/waiting/{wid}/remove", json={"note": "done"}).status_code == 200
    assert tc.get("/api/waiting").json() == []


def test_move_marks_job_fixed(client):
    tc, path = client
    job = _finished_job_with("ACE FY26")
    hid = _hold(path)
    tc.post(f"/api/holds/{hid}/move-to-waiting", json={"reason": "Year ends in December"})
    j = tc.get(f"/api/jobs/{job.id}").json()
    assert not any(f["symbol"] == "ACE" for f in j["failed_items"])
    assert any(f["symbol"] == "ACE" and f["how"].startswith("moved to Waiting")
               for f in j["fixed_items"])


def test_job_summary_live(client):
    tc, path = client
    job = _finished_job_with("ACE FY26", "VTL FY26")
    assert tc.get(f"/api/jobs/{job.id}").json()["on_hold_now"] == ["ACE FY26", "VTL FY26"]
    tc.post(f"/api/holds/{_hold(path)}/move-to-waiting", json={"reason": "late"})
    from api.jobs import jobs
    jobs.mark_fixed("VTL", "FY26", "PDF uploaded")          # what an upload does
    j = tc.get(f"/api/jobs/{job.id}").json()
    assert j["on_hold_now"] == [] and j["fixed_later"] == 2
    assert "on hold" not in j["summary"]


def test_move_back_marks_job_held(client):
    tc, path = client
    job = _finished_job_with("ACE FY26")
    wid = tc.post(f"/api/holds/{_hold(path)}/move-to-waiting",
                  json={"reason": "late"}).json()["ids"][0]
    tc.post(f"/api/waiting/{wid}/move-to-hold", json={})
    j = tc.get(f"/api/jobs/{job.id}").json()
    assert any(f["symbol"] == "ACE" for f in j["failed_items"])
    assert j["on_hold_now"] == ["ACE FY26"]
