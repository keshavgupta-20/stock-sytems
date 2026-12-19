"""Background jobs (fetch, extract, import, cleanup) with a live event stream.

Each job runs in its own thread with its own SQLite connection. Everything it does is
appended to ``job.events``; the web UI reads them through Server-Sent Events
(/api/jobs/{id}/events) while the job is still running, so a failed download shows up
the moment it fails, not when the whole run ends.

A fetch that keeps failing asks the owner (download.py's ``ask``): the question becomes
an ``ask`` event, the worker thread waits for POST /api/jobs/{id}/answer, and the answer
(retry / hold / stop) goes back to the downloader. With no answer within
ASK_TIMEOUT_SECONDS the item is put on hold, like ``fetch --no-ask``.
"""
from __future__ import annotations

import itertools
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from stocksectors import db
from stocksectors.config import get_config

from .logs import log

ASK_TIMEOUT_SECONDS = 15 * 60
_ids = itertools.count(1)


@dataclass
class Job:
    id: int
    kind: str
    title: str
    params: dict
    status: str = "running"            # running | done | failed | stopped
    started_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    finished_at: str | None = None
    summary: str | None = None
    events: list[dict] = field(default_factory=list)
    items: dict[str, dict] = field(default_factory=dict)   # "SYM FY" -> latest state
    progress: dict = field(default_factory=dict)
    question: dict | None = None
    stop_requested: bool = False
    _answer: str | None = None
    _cond: threading.Condition = field(default_factory=threading.Condition)

    # ---------------------------------------------------------------- events
    def emit(self, type_: str, **data: Any) -> None:
        with self._cond:
            ev = {"seq": len(self.events) + 1, "type": type_,
                  "ts": datetime.now().isoformat(timespec="seconds"), **data}
            self.events.append(ev)
            _log_event(self, ev)
            if "symbol" in data and "fy" in data and data.get("fy"):
                key = f"{data['symbol']} {data['fy']}"
                self.items[key] = {"symbol": data["symbol"], "fy": data["fy"], "state": type_,
                                   **{k: v for k, v in data.items()
                                      if k not in ("symbol", "fy")}, "ts": ev["ts"]}
            self._cond.notify_all()

    def log(self, text: str) -> None:
        self.emit("log", text=str(text))

    # ---------------------------------------------------------------- ask the owner
    def ask(self, what: str, problem: str) -> str:
        """download.Ask: block until the UI answers (retry / hold / stop)."""
        if self.stop_requested:
            return "stop"
        with self._cond:
            self._answer = None
            self.question = {"what": what, "problem": problem,
                             "asked_at": datetime.now().isoformat(timespec="seconds")}
        self.emit("ask", what=what, problem=problem)
        deadline = time.monotonic() + ASK_TIMEOUT_SECONDS
        with self._cond:
            while self._answer is None and not self.stop_requested:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._cond.wait(timeout=min(left, 1.0))
            answer = "stop" if self.stop_requested else (self._answer or "hold")
            self.question = None
        self.emit("answered", what=what, choice=answer,
                  timed_out=self._answer is None and not self.stop_requested)
        return answer

    def answer(self, choice: str) -> None:
        if choice not in ("retry", "hold", "stop"):
            raise ValueError("choice must be retry, hold or stop")
        with self._cond:
            if self.question is None:
                raise ValueError("this job is not waiting for an answer")
            self._answer = choice
            self._cond.notify_all()

    def request_stop(self) -> None:
        with self._cond:
            self.stop_requested = True
            self._cond.notify_all()
        self.emit("log", text="Stop requested: the run ends after the current company.")

    def public(self, with_events: bool = False) -> dict:
        out = {"id": self.id, "kind": self.kind, "title": self.title, "params": self.params,
               "status": self.status, "started_at": self.started_at,
               "finished_at": self.finished_at, "summary": self.summary,
               "progress": self.progress, "question": self.question,
               "stop_requested": self.stop_requested, "event_count": len(self.events),
               "failed_items": [v for v in self.items.values() if v["state"] in
                                ("failed", "error", "on_hold")],
               "fixed_items": [v for v in self.items.values() if v["state"] == "fixed"]}
        if with_events:
            out["events"] = list(self.events)
            out["items"] = list(self.items.values())
        return out


FAILED_STATES = ("failed", "error", "on_hold")


def _log_event(job: "Job", ev: dict) -> None:
    """Mirror every job event in the terminal / logs/api.log (what the UI shows)."""
    t = ev["type"]
    head = f"job #{job.id} {job.kind}"
    item = f"{ev.get('symbol', '')} {ev.get('fy') or ''}".strip()
    if t == "log":
        log.info("%s | %s", head, ev["text"].strip())
    elif t in ("failed", "error", "on_hold"):
        log.warning("%s | %s %s: %s", head, item, t.upper(), ev.get("detail") or ev.get("text") or "")
    elif t == "ask":
        log.warning("%s | WAITING FOR YOU in the UI: %s keeps failing: %s", head, ev["what"], ev["problem"])
    elif t == "answered":
        log.info("%s | answer: %s%s", head, ev["choice"], " (no answer in time)" if ev.get("timed_out") else "")
    elif t == "fixed":
        log.info("%s | %s fixed: %s", head, item, ev.get("how", ""))
    elif t == "started":
        log.info("%s | started: %s", head, ev.get("title", ""))
    elif t == "finished":
        log.info("%s | finished (%s): %s", head, ev.get("status"), ev.get("summary"))
    elif t in ("downloaded", "not_filed", "done_item", "needs_confirmation", "stopped"):
        extra = f"{ev['mb']} MB" if ev.get("mb") else ev.get("detail") or ev.get("stage") or ""
        log.info("%s | %s %s %s", head, item, t, extra)


class JobManager:
    def __init__(self) -> None:
        self.jobs: dict[int, Job] = {}
        self._lock = threading.Lock()

    def mark_fixed(self, symbol: str, fy: str, how: str) -> int:
        """A held stock was fixed (upload, resume, skip...): every job that showed it as
        failed records that, so the UI stops listing it as failed. Returns jobs touched."""
        key = f"{symbol.upper()} {fy}"
        n = 0
        for job in self.jobs.values():
            item = job.items.get(key)
            if item and item["state"] in FAILED_STATES:
                job.emit("fixed", symbol=symbol.upper(), fy=fy, how=how)
                n += 1
        return n

    def running(self, kind: str | None = None) -> list[Job]:
        return [j for j in self.jobs.values() if j.status == "running"
                and (kind is None or j.kind == kind)]

    def get(self, job_id: int) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def list(self) -> list[dict]:
        return [j.public() for j in sorted(self.jobs.values(), key=lambda j: -j.id)][:30]

    def start(self, kind: str, title: str, params: dict,
              work: Callable[[Job, Any], str], exclusive: bool = True) -> Job:
        """Run work(job, conn) -> summary in a thread. exclusive: one job of this kind."""
        with self._lock:
            if exclusive and self.running(kind):
                raise RuntimeError(f"A {kind} job is already running (job "
                                   f"#{self.running(kind)[0].id}). Wait for it or stop it.")
            job = Job(next(_ids), kind, title, params)
            self.jobs[job.id] = job

        def run() -> None:
            conn = db.connect(get_config().db_path, check_same_thread=False)
            try:
                job.emit("started", title=title)
                job.summary = work(job, conn)
                job.status = "stopped" if job.stop_requested else "done"
            except Exception as e:  # shown in the UI, never swallowed
                job.status = "failed"
                job.summary = f"{type(e).__name__}: {e}"
                job.emit("error", text=job.summary, trace=traceback.format_exc()[-2000:])
            finally:
                conn.close()
                job.finished_at = datetime.now().isoformat(timespec="seconds")
                job.emit("finished", status=job.status, summary=job.summary)

        threading.Thread(target=run, name=f"job-{job.id}-{kind}", daemon=True).start()
        return job


jobs = JobManager()
