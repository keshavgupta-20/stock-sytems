"""FastAPI backend of the React UI: reads, live jobs, uploads, businesses editor."""
from __future__ import annotations

import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from scripts.seed_demo import seed
from stocksectors import config, download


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
    yield TestClient(app, headers={"X-Requested-With": "stocksectors"})
    for j in list(jobs.jobs.values()):
        j.request_stop()
    jobs.jobs.clear()
    config.set_config(None)


def _wait(client, job_id, cond, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/api/jobs/{job_id}").json()
        if cond(j):
            return j
        time.sleep(0.05)
    raise AssertionError(f"timeout: {j}")


def test_reads(client):
    assert client.get("/api/meta").json()["companies"] == 7
    tree = client.get("/api/tree").json()
    assert (tree["older"], tree["newer"]) == ("FY25", "FY26")
    cranes = next(n for n in tree["nodes"] if n["name"] == "Cranes")
    assert not cranes["has_children"] and cranes["revenue_new"] and cranes["revenue_old"]
    comps = client.get(f"/api/tree/nodes/{cranes['node_id']}/companies").json()
    assert comps and {"symbol", "share_new", "revenue_new", "revenue_old", "growth_pct"} <= set(comps[0])
    d = client.get(f"/api/company/{comps[0]['company_id']}").json()
    assert set(d["businesses"]) == {"FY25", "FY26"}
    dash = client.get("/api/dashboard").json()
    assert dash["sectors"] and {"FY25", "FY26"} <= set(dash["stage_counts"][0])
    for key in ("header", "revenue", "exposure", "businesses", "pipeline", "holds", "files", "years"):
        assert key in d
    assert client.get("/api/report.xlsx?fy=FY26").status_code == 200


def test_fetch_failure_is_shown_before_the_run_ends(client, monkeypatch):
    """A failed stock appears as an event while the fetch is still running; the run never
    asks the owner anything (no ask function is passed), it goes on to the next stock."""
    release = threading.Event()
    seen_kw = {}

    def fake_fetch(conn, *, log, on_event, should_stop, **kw):
        seen_kw.update(kw)
        on_event({"type": "company", "symbol": "AAA", "i": 1, "n": 2, "years": ["FY26"]})
        on_event({"type": "failed", "symbol": "AAA", "fy": "FY26", "step": "NSE and BSE",
                  "detail": "NSE: HTTP 503. BSE: not listed"})
        release.wait(5)                        # the run is still going
        on_event({"type": "company", "symbol": "CCC", "i": 2, "n": 2, "years": ["FY26"]})
        on_event({"type": "downloaded", "symbol": "CCC", "fy": "FY26", "mb": 4.2, "path": "x",
                  "source": "BSE"})
        return download.FetchResult(counts={"downloaded_from_bse": 1, "on_hold": 1},
                                    held=["AAA FY26"])

    monkeypatch.setattr(download, "fetch_reports", fake_fetch)
    job = client.post("/api/jobs/fetch", json={"symbols": ["AAA"], "ask": True}).json()
    j = _wait(client, job["id"], lambda j: j["failed_items"])
    assert j["status"] == "running"
    assert j["failed_items"][0]["symbol"] == "AAA"
    assert client.post("/api/jobs/fetch", json={}).status_code == 409   # one fetch at a time
    release.set()
    j = _wait(client, job["id"], lambda j: j["status"] != "running")
    assert j["status"] == "done" and j["question"] is None
    assert seen_kw.get("ask") is None                  # never waits for the owner
    types = [e["type"] for e in client.get(f"/api/jobs/{job['id']}").json()["events"]]
    assert "ask" not in types
    assert types.index("failed") < types.index("downloaded") < types.index("finished")


def test_event_stream(client, monkeypatch):
    monkeypatch.setattr(download, "fetch_reports", lambda conn, **kw: (
        kw["on_event"]({"type": "failed", "symbol": "AAA", "fy": "FY26", "detail": "x"}),
        download.FetchResult())[1])
    job = client.post("/api/jobs/fetch", json={}).json()
    _wait(client, job["id"], lambda j: j["status"] != "running")
    with client.stream("GET", f"/api/jobs/{job['id']}/events") as r:
        body = "".join(r.iter_text())
    data = [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: {\"")]
    assert [e["type"] for e in data] == ["started", "failed", "finished"]
    assert "event: end" in body


def test_upload_rejects_corrupt_pdf(client):
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                    files=[("files", ("bad.pdf", b"%PDF-1.4 cut off here", "application/pdf"))])
    assert r.status_code == 400 and "damaged" in r.json()["detail"]
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                    files=[("files", ("x.pdf", b"hello", "application/pdf"))])
    assert r.status_code == 400 and "not a PDF" in r.json()["detail"]


def test_businesses_editor_validates_before_saving(client):
    bad = json.dumps({"symbol": "ACE", "fiscal_year": "FY26", "businesses": []})
    v = client.post("/api/businesses/ACE/FY26/validate", json={"text": bad}).json()
    assert not v["ok"] and "schema" in v["errors"][0]
    assert client.put("/api/businesses/ACE/FY26", json={"text": bad}).status_code == 400
    assert client.post("/api/businesses/ACE/FY26/validate", json={"text": "{"}).json()["errors"]

    tree = client.get("/api/tree").json()["nodes"]
    leaf = next(n for n in tree if n["name"] == "Cranes")
    names = leaf["path"].split(" › ")
    good = {"symbol": "ACE", "fiscal_year": "FY26", "source": "owner", "total_revenue_cr": 100.0,
            "businesses": [{"business_name": "Cranes", "evidence_page": 0, "confidence": 1.0,
                            "is_main_business": True, "revenue_cr": 100.0,
                            "path": [{"level": i + 1, "name": n} for i, n in enumerate(names)]}]}
    text = json.dumps(good, indent=2)
    v = client.post("/api/businesses/ACE/FY26/validate", json={"text": text}).json()
    assert v["ok"], v
    r = client.put("/api/businesses/ACE/FY26", json={"text": text}).json()
    assert r["status"] == "imported", r
    got = client.get("/api/businesses/ACE/FY26").json()
    assert got["exists"] and json.loads(got["text"]) == good
    client.put("/api/businesses/ACE/FY26", json={"text": text, "run_import": False})
    assert client.get("/api/businesses/ACE/FY26").json()["backup_exists"]


def _pdf(text: str, pages: int = 3) -> bytes:
    import pymupdf
    doc = pymupdf.open()
    for i in range(pages):
        doc.new_page().insert_text((72, 72), f"{text} page {i + 1}")
    return doc.tobytes()


def test_detect_year_from_pdf(client):
    from api.main import detect_fy
    assert detect_fy(_pdf("Annual Report 2025-26 for the year ended 31 March 2026")) == "FY26"
    assert detect_fy(_pdf("Annual Report 2024-2025, year ended March 31, 2025")) == "FY25"
    assert detect_fy(_pdf("Some brochure without a year")) is None


def test_upload_renames_to_the_standard_path(client, tmp_path):
    """Any file name -> data/<SYMBOL>/annual_report_<FY>.pdf, year read from the PDF."""
    data = _pdf("Action Construction Equipment Annual Report 2025-26", pages=2)
    r = client.post("/api/reports/upload", data={"symbol": "ace", "fy": "auto"},
                    files=[("files", ("ACE AR final (1).pdf", data, "application/pdf"))]).json()
    assert r["fy"] == "FY26" and r["saved_as"].endswith("ACE/annual_report_FY26.pdf")
    assert "detected" in r["message"]
    saved = config.get_config().paths.data / "ACE" / "annual_report_FY26.pdf"
    assert saved.read_bytes() == data
    files = client.get("/api/company/1").json()["files"]
    assert "annual_report_FY26.pdf" in [f["name"] for f in files]
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "auto"},
                    files=[("files", ("x.pdf", _pdf("no year here"), "application/pdf"))])
    assert r.status_code == 400 and "Choose the year" in r.json()["detail"]


def test_upload_refuses_another_companys_report(client):
    """Picking the wrong PDF from Downloads is caught before it replaces anything."""
    other = _pdf("Some Other Industries Limited Annual Report 2025-26", pages=2)
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                    files=[("files", ("ar.pdf", other, "application/pdf"))])
    assert r.status_code == 422 and "Upload anyway" in r.json()["detail"]
    assert not (config.get_config().paths.data / "ACE" / "annual_report_FY26.pdf").exists()
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26", "anyway": "true"},
                    files=[("files", ("ar.pdf", other, "application/pdf"))])
    assert r.status_code == 200

    # byte-for-byte another stock's report: refused, naming that file
    ours = _pdf("Action Construction Equipment Annual Report 2025-26", pages=2)
    theirs = config.get_config().paths.data / "OTHERCO" / "annual_report_FY26.pdf"
    theirs.parent.mkdir(parents=True, exist_ok=True)
    theirs.write_bytes(ours)
    r = client.post("/api/reports/upload", data={"symbol": "ACE", "fy": "FY26"},
                    files=[("files", ("ar.pdf", ours, "application/pdf"))])
    assert r.status_code == 422 and "OTHERCO/annual_report_FY26.pdf" in r.json()["detail"]


def test_retry_download_forgets_old_manifest_row(client, monkeypatch):
    """Retry must really fetch again: an old 'not_filed' manifest row would make the fetch
    skip the year ("0 companies to fetch")."""
    cfg = config.get_config()
    manifest = cfg.paths.data / "manifest.csv"
    manifest.write_text("symbol,company,fy,status,url,path,size_mb,broadcast,checked_at,error\n"
                        "ACE,Action,FY25,not_filed,,,,,2026-12-18T01:00:00,\n"
                        "ACE,Action,FY26,downloaded,u,p,1,,2026-12-18T01:00:00,\n",
                        encoding="utf-8")
    seen = {}

    def fake_fetch(conn, **kw):
        seen["manifest"] = manifest.read_text(encoding="utf-8")
        seen["symbols"] = kw.get("symbols")
        return download.FetchResult()
    monkeypatch.setattr(download, "fetch_reports", fake_fetch)
    job = client.post("/api/jobs/retry-download", json={"symbol": "ACE", "fy": "FY25"}).json()
    _wait(client, job["id"], lambda j: j["status"] != "running")
    assert seen["symbols"] == {"ACE"}
    assert "ACE,Action,FY25" not in seen["manifest"]        # the retried year is forgotten
    assert "ACE,Action,FY26,downloaded" in seen["manifest"]  # other rows are kept


def test_retry_download_refused_while_fetch_runs_changes_nothing(client, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(download, "fetch_reports",
                        lambda conn, **kw: (release.wait(5), download.FetchResult())[1])
    cfg = config.get_config()
    manifest = cfg.paths.data / "manifest.csv"
    manifest.write_text("symbol,company,fy,status,url,path,size_mb,broadcast,checked_at,error\n"
                        "ACE,Action,FY25,not_filed,,,,,2026-12-18T01:00:00,\n", encoding="utf-8")
    client.post("/api/jobs/fetch", json={})
    r = client.post("/api/jobs/retry-download", json={"symbol": "ACE", "fy": "FY25"})
    release.set()
    assert r.status_code == 409 and "Retry download on ACE FY25 again" in r.json()["detail"]
    assert "ACE,Action,FY25,not_filed" in manifest.read_text(encoding="utf-8")


def test_cached_pages_show_changes_at_once(client):
    """The big pages are kept until the database changes, never longer."""
    urls = ("/api/stocks", "/api/companies", "/api/tree", "/api/tree/companies", "/api/dashboard")
    first = {u: client.get(u).json() for u in urls}
    assert {u: client.get(u).json() for u in urls} == first
    from stocksectors import db
    conn = db.connect(config.get_config().db_path)
    conn.execute("UPDATE companies SET name = 'Renamed Limited' WHERE id = "
                 "(SELECT MIN(id) FROM companies)")
    conn.execute("INSERT INTO companies (symbol, name, isin) VALUES ('NEWCO', 'New Co', 'INE000X01010')")
    conn.commit()
    conn.close()
    for u in ("/api/stocks", "/api/companies"):
        assert "Renamed Limited" in client.get(u).text and "NEWCO" in client.get(u).text
    assert client.get("/api/dashboard").json()["metrics"]["companies"] == \
        first["/api/dashboard"]["metrics"]["companies"] + 1


def test_cache_follows_the_configured_database(client, tmp_path, monkeypatch):
    before = client.get("/api/stocks").json()
    other = seed(tmp_path / "other.db")
    from stocksectors import db
    conn = db.connect(other)
    conn.execute("UPDATE companies SET name = 'Other Database Limited'")
    conn.commit()
    conn.close()
    monkeypatch.setenv("STOCKSECTORS_DB", str(other))
    config.set_config(None)
    assert client.get("/api/stocks").json() != before
    assert "Other Database Limited" in client.get("/api/stocks").text
