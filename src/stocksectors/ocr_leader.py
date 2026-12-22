"""OCR leader for the leader VM: the queue side of remote OCR, nothing else.

    python -m stocksectors.ocr_leader            # run until SIGTERM (systemd)
    python -m stocksectors.ocr_leader --once     # one round, then exit
    python -m stocksectors.ocr_leader --health   # check the database API, Blob, Service Bus

Every round (ocr.remote.result_poll_interval_seconds) it:
 - publishes tasks the database VM recorded (pending) or that went quiet: it fetches the
   PDF part from the database VM's internal API, uploads it to Blob Storage once and sends
   the task message;
 - applies worker notifications: checks each result blob against its task and records
   completed / rejected / failed through the internal API;
 - turns tasks Service Bus dead-lettered into dead_letter rows;
 - every 10 s reports its own status to the database VM (shown on the Jobs page).

Settings come from the environment (/etc/stocksectors/leader.env): the Azure names as for
the workers plus STOCKSECTORS_DATABASE_API (http://<database VM>:8000). Authentication is
the VM's managed identity. The leader has no database and no report files; if the
database VM is down it waits and tries again, nothing is lost (task state is in SQLite).
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import sys
import threading
import time

from . import db
from .azure_cloud import settings as settings_mod
from .azure_cloud.coordinator import Coordinator
from .azure_cloud.task_store import HttpTaskStore
from .config import get_config
from .ocr_worker import _probe_bus, build_id

log = logging.getLogger("stocksectors.ocr_leader")
REPORT_SECONDS = 10


def leader_settings() -> settings_mod.AzureSettings:
    settings = settings_mod.from_env()
    settings.role = "leader"
    return settings


class Leader:
    def __init__(self, coord: Coordinator, leader_id: str | None = None) -> None:
        self.coord = coord
        self.leader_id = leader_id or os.environ.get("OCR_LEADER_ID") or socket.gethostname()
        self.build = build_id()
        self.stop = threading.Event()
        self._last_report = 0.0

    def report(self, note: str | None = None) -> None:
        try:
            self.coord.store.report_leader({
                "leader_id": self.leader_id, "build": self.build,
                "last_pump": self.coord.last_pump,
                "last_error": note or self.coord.last_error})
            self._last_report = time.monotonic()
        except Exception as e:
            log.warning("status not sent to the database VM: %s", e)

    def round(self) -> None:
        self.coord.pump()
        if time.monotonic() - self._last_report >= REPORT_SECONDS:
            self.report()

    def run(self, once: bool = False) -> None:
        poll = max(0.5, float(get_config().ocr.remote.result_poll_interval_seconds))
        while not self.stop.is_set():
            self.round()
            if once:
                break
            self.stop.wait(poll)
        self.report("leader stopped" if not once else None)


def health(settings: settings_mod.AzureSettings) -> int:
    ok = True

    def check(name, fn):
        nonlocal ok
        try:
            print(f"OK   {name}: {fn()}")
        except Exception as e:
            ok = False
            print(f"FAIL {name}: {type(e).__name__}: {e}")

    check("settings", lambda: settings.problem() or "complete")
    store = HttpTaskStore(settings.database_api_url)
    check(f"database VM API ({settings.database_api_url})", lambda: store.ping())
    from .azure_cloud.blob_storage import make_blob_store
    blobs = make_blob_store(settings)
    check("blob read (annual-reports list)",
          lambda: f"{len(blobs.list_names(settings.reports_container, '_none_'))} probe ok")
    check("blob read (ocr-results list)",
          lambda: f"{len(blobs.list_names(settings.ocr_results_container, '_heartbeats/'))} "
                  f"worker heartbeat(s)")
    check("service bus (ocr-tasks peek-lock, nothing settled)", lambda: _probe_bus(settings))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true", help="one round, then exit")
    ap.add_argument("--health", action="store_true", help="check access, then exit")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    settings_mod.quiet_azure_logs()
    settings = leader_settings()
    if args.health:
        return health(settings)
    problem = settings.problem()
    if problem:
        log.error("leader not configured: %s", problem)
        return 2
    leader = Leader(Coordinator(settings, role="leader"))

    def on_signal(signum, _frame):
        log.info("signal %s: stopping after this round", signum)
        leader.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log.info("OCR leader %s (build %s) starting; database API %s", leader.leader_id,
             leader.build, settings.database_api_url)
    leader.run(once=args.once)
    log.info("OCR leader stopped at %s", db.now())
    return 0


if __name__ == "__main__":
    sys.exit(main())
