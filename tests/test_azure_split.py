"""Remote OCR split over two VMs: database VM (SQLite + API) and OCR leader VM.

The database side is the real FastAPI app (api.main) with azure.role: database; the leader
is a Coordinator with role leader whose task store calls that app's /internal/ocr routes
through FastAPI's TestClient. Blob Storage and Service Bus are emulated on disk, as in
test_azure_ocr.py, and the worker is the production Worker with a fake Tesseract.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from test_azure_ocr import _scanned, _tasks, az  # noqa: F401  (fixture)
from stocksectors import holds
from stocksectors.azure_cloud import coordinator as coord_mod
from stocksectors.azure_cloud import settings as settings_mod
from stocksectors.azure_cloud.coordinator import Coordinator
from stocksectors.azure_cloud.task_store import HttpTaskStore, StoreUnavailable
from stocksectors.ocr_leader import Leader

DB_URL = "http://10.40.0.36:8000"


@pytest.fixture
def split(az):  # noqa: F811
    import api.main as api_main
    az.cfg.azure.role = "database"
    db_coord = Coordinator(settings_mod.load(), blobs=az.blobs, bus=None, role="database")
    assert db_coord.role == "database" and db_coord.bus is None
    coord_mod.set_instance(db_coord)
    client = TestClient(api_main.app)      # no startup events: nothing runs in background

    def transport(method, url, body):
        assert url.startswith(DB_URL)
        r = client.request(method, url[len(DB_URL):], json=body,
                           headers={"X-Requested-With": "stocksectors"})
        return r.status_code, r.content

    leader_settings = settings_mod.load()
    leader_settings.role = "leader"
    leader_settings.database_api_url = DB_URL
    leader = Coordinator(leader_settings, blobs=az.blobs, bus=az.bus, role="leader",
                         store=HttpTaskStore(DB_URL, transport))
    az.db_coord, az.leader, az.client = db_coord, leader, client
    yield az


def test_database_records_tasks_and_leader_runs_the_queues(split):
    az = split
    _scanned(az)
    # database VM: plans and records the tasks, publishes nothing, touches no queue
    assert holds.check_and_extract(az.conn, "SCANCO", "FY26") == "ocr_pending"
    assert {r["status"] for r in _tasks(az.conn)} == {"pending"}
    assert az.blobs.list_names("annual-reports") == []
    az.db_coord.pump()                                   # a no-op on the database VM
    assert {r["status"] for r in _tasks(az.conn)} == {"pending"}

    # leader VM: fetches the PDF part over the internal API, uploads once, publishes
    az.leader.pump()
    assert {r["status"] for r in _tasks(az.conn)} == {"published"}
    assert len(az.blobs.list_names("annual-reports")) == 1

    az.worker.run(once=True)
    az.leader.pump()                                     # notifications -> completed
    assert {r["status"] for r in _tasks(az.conn)} == {"completed"}

    # database VM: merges the results and finishes the report
    assert holds.drain_ocr_pending(az.conn, max_seconds=10) == [("SCANCO", "FY26", "extracted")]
    assert len(az.calls) == 5

    # the leader's status shows on the database VM's /api/ocr/status
    Leader(az.leader, leader_id="leader-test").report()
    st = az.db_coord.status()
    assert st["role"] == "database" and st["leader"]["leader_id"] == "leader-test"
    assert st["leader"]["healthy"] and st["last_pump"] == az.leader.last_pump
    # `stocksectors ocr status` is a separate process: a fresh coordinator sees it too
    fresh = Coordinator(az.db_coord.settings, blobs=az.blobs, bus=None, role="database")
    assert fresh.status()["leader"]["leader_id"] == "leader-test"


def test_leader_cancels_a_task_whose_pdf_changed(split):
    az = split
    path = _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    path.write_bytes(path.read_bytes() + b"\n% changed\n")   # replaced after planning
    az.leader.pump()
    assert {r["status"] for r in _tasks(az.conn)} == {"cancelled"}
    assert az.blobs.list_names("annual-reports") == []


def test_internal_api_is_guarded(split):
    az = split
    store = az.leader.store
    assert store.ping()["role"] == "database"
    # only the listed leader addresses (TestClient's address is "testclient")
    az.cfg.azure.leader_ips = "10.40.0.4"
    with pytest.raises(StoreUnavailable, match="403"):
        store.ping()
    az.cfg.azure.leader_ips = "10.40.0.4, testclient"
    assert store.ping()["role"] == "database"
    # changes need the header, and only task columns the leader owns
    r = az.client.post("/internal/ocr/leader", json={})
    assert r.status_code == 403
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")
    tid = _tasks(az.conn)[0]["task_id"]
    with pytest.raises(ValueError):
        store.update(tid, company_id=7)
    r = az.client.post(f"/internal/ocr/tasks/{tid}", json={"status": "weird"},
                       headers={"X-Requested-With": "stocksectors"})
    assert r.status_code == 400
    assert store.get("no-such-task") is None
    # not under /api: the UI gateway never forwards it; and gone on a non-database VM
    az.cfg.azure.role = "single"
    with pytest.raises(StoreUnavailable, match="404"):
        store.ping()


def test_database_vm_down_loses_nothing(split, monkeypatch):
    az = split
    _scanned(az)
    holds.check_and_extract(az.conn, "SCANCO", "FY26")

    def down(*_a):
        raise StoreUnavailable("database VM not reachable")
    good = az.leader.store.send
    az.leader.store.send = down
    az.leader.pump()                                   # never raises
    assert "not reachable" in (az.leader.last_error or "")
    assert {r["status"] for r in _tasks(az.conn)} == {"pending"}
    az.leader.store.send = good
    az.leader.pump()
    assert {r["status"] for r in _tasks(az.conn)} == {"published"}


def test_role_settings_validation(cfg, monkeypatch):
    s = settings_mod.AzureSettings(enabled=True, emulator_dir="x", role="leader")
    assert "database_api_url" in s.problem()
    s.database_api_url = DB_URL
    assert s.problem() is None
    s.role = "boss"
    assert "azure.role" in s.problem()
    monkeypatch.setenv("STOCKSECTORS_ROLE", "database")
    monkeypatch.setenv("STOCKSECTORS_LEADER_IPS", "10.40.0.4,10.40.0.5")
    loaded = settings_mod.load()
    assert loaded.role == "database" and loaded.allowed_leader_ips == {"10.40.0.4", "10.40.0.5"}
    with pytest.raises(RuntimeError, match="no reports"):
        Coordinator(settings_mod.AzureSettings(emulator_dir="x", role="leader",
                                               database_api_url=DB_URL),
                    blobs=object(), bus=object(), role="leader").execute("A", "FY26", [], None, 0)
