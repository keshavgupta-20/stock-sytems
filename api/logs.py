"""Logging for the web backend.

- ``log`` ("stocksectors"): what the backend does (uploads, job steps, holds, approvals,
  imports, errors), printed in the terminal and kept in logs/api.log (rotated, 5 x 2 MB).
- uvicorn's access log: successful GET requests (the UI polls /api/meta and /api/jobs
  every few seconds) are not printed one by one; one summary line is printed every
  ACCESS_SUMMARY_SECONDS instead. POST/PUT/DELETE and every error are still printed.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import Counter
from logging.handlers import RotatingFileHandler
from pathlib import Path

ACCESS_SUMMARY_SECONDS = 30
LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

log = logging.getLogger("stocksectors")


class QuietAccess(logging.Filter):
    """Drop successful GETs from uvicorn.access; summarise them every 30 s."""

    def __init__(self) -> None:
        super().__init__()
        self.counts: Counter = Counter()
        self.since = time.monotonic()
        self.lock = threading.Lock()

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            _, method, path, _, status = record.args  # type: ignore[misc]
        except (TypeError, ValueError):
            return True
        if method != "GET" or int(status) >= 400:
            return True
        with self.lock:
            self.counts[path.split("?")[0]] += 1
            if time.monotonic() - self.since >= ACCESS_SUMMARY_SECONDS:
                total = sum(self.counts.values())
                top = ", ".join(f"{p} x{n}" for p, n in self.counts.most_common(4))
                log.info("UI connected: %d GET requests in the last %ds, all OK (%s)",
                         total, int(time.monotonic() - self.since), top)
                self.counts.clear()
                self.since = time.monotonic()
        return False


def setup() -> None:
    if getattr(setup, "done", False):
        return
    setup.done = True  # type: ignore[attr-defined]
    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%H:%M:%S")
    log.setLevel(logging.INFO)
    log.propagate = False
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    log.addHandler(console)
    try:
        LOG_DIR.mkdir(exist_ok=True)
        f = RotatingFileHandler(LOG_DIR / "api.log", maxBytes=2_000_000, backupCount=5,
                                encoding="utf-8")
        f.setFormatter(logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s"))
        log.addHandler(f)
    except OSError as e:  # read-only folder: console only
        log.warning("cannot write logs/api.log: %s", e)
    logging.getLogger("uvicorn.access").addFilter(QuietAccess())


setup()
