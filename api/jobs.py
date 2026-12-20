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
from stocksectors.errors import UserError

from .logs import log

ASK_TIMEOUT_SECONDS = 15 * 60
MAX_EVENTS = 5000            # per job; older events are summarised in counters (B8)
KEEP_FINISHED = 30           # finished jobs kept in memory
FINISHED_MAX_AGE_S = 24 * 3600
_ids = itertools.count(1)


class JobConflict(RuntimeError):
    """A job of that kind is already running (the API answers 409)."""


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
    held: list[str] = field(default_factory=list)    # "SYM FY" on hold when the run ended
    question: dict | None = None
    stop_requested: bool = False
    first_seq: int = 1                                      # seq of events[0]
    dropped: dict[str, int] = field(default_factory=dict)   # type -> events dropped (cap)
    finished_mono: float | None = None
    _answer: str | None = None
    _seq: int = 0
    _cond: threading.Condition = field(default_factory=threading.Condition)

    # ---------------------------------------------------------------- events
    def emit(self, type_: str, **data: Any) -> None:
        with self._cond:
            self._seq += 1
            ev = {"seq": self._seq, "type": type_,
                  "ts": datetime.now().isoformat(timespec="seconds"), **data}
            self.events.append(ev)
            if len(self.events) > MAX_EVENTS:
                # drop the oldest 10% at once (cheap), counting them per type
                cut = max(1, MAX_EVENTS // 10)
                for old in self.events[:cut]:
                    self.dropped[old["type"]] = self.dropped.get(old["type"], 0) + 1
                del self.events[:cut]
                self.first_seq = self.events[0]["seq"]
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
            raise UserError("choice must be retry, hold or stop")
        with self._cond:
            if self.question is None:
                raise UserError("this job is not waiting for an answer")
            self._answer = choice
            self._cond.notify_all()

    def request_stop(self) -> None:
        with self._cond:
            self.stop_requested = True
            self._cond.notify_all()
        self.emit("log", text="Stop requested: the run ends after the current company.")

    @property
    def last_seq(self) -> int:
        return self._seq

    def events_after(self, seq: int) -> list[dict]:
        """Events with a sequence number above seq (snapshot taken under the lock). Events
        dropped by the cap are gone: a client asking for them gets what is still kept."""
        with self._cond:
            start = max(0, seq - self.first_seq + 1)
            return self.events[start:]

    def public(self, with_events: bool = False) -> dict:
        # snapshot under the lock: the worker thread adds to items/events meanwhile
        with self._cond:
            items = list(self.items.values())
            events = list(self.events) if with_events else None
            event_count = self._seq
            dropped = dict(self.dropped)
            first_seq = self.first_seq
            progress = dict(self.progress)
            question = self.question
        out = {"id": self.id, "kind": self.kind, "title": self.title, "params": self.params,
               "status": self.status, "started_at": self.started_at,
               "finished_at": self.finished_at, "summary": self.summary,
               "progress": progress, "question": question,
               "stop_requested": self.stop_requested, "event_count": event_count,
               "first_seq": first_seq, "dropped_events": dropped,
               "failed_items": [v for v in items if v["state"] in FAILED_STATES],
               # live, not frozen in the summary text: what is still on hold right now
               "on_hold_now": [f"{v['symbol']} {v['fy']}" for v in items
                               if v["state"] in FAILED_STATES],
               "fixed_later": sum(1 for v in items if v["state"] == "fixed"
                                  and f"{v['symbol']} {v['fy']}" in self.held),
               "fixed_items": [v for v in items if v["state"] == "fixed"]}
        if with_events:
            out["events"] = events
            out["items"] = items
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
        self._lock = threading.RLock()

    def _all(self) -> list[Job]:
        with self._lock:
            return list(self.jobs.values())

    def mark_fixed(self, symbol: str, fy: str, how: str) -> int:
        """A held stock was fixed (upload, resume, skip...): every job that showed it as
        failed records that, so the UI stops listing it as failed. Returns jobs touched."""
        key = f"{symbol.upper()} {fy}"
        n = 0
        for job in self._all():
            with job._cond:
                item = job.items.get(key)
            if item and item["state"] in FAILED_STATES:
                job.emit("fixed", symbol=symbol.upper(), fy=fy, how=how)
                n += 1
        return n

    def mark_held_again(self, symbol: str, fy: str, how: str = "moved back from Waiting") -> int:
        """Mirror of mark_fixed for a stock moved back from Waiting: every job that shows it
        as fixed by a move to Waiting lists it as on hold again. Returns jobs touched."""
        key = f"{symbol.upper()} {fy}"
        n = 0
        for job in self._all():
            with job._cond:
                item = job.items.get(key)
            if item and item["state"] == "fixed" and \
                    str(item.get("how", "")).startswith("moved to Waiting"):
                job.emit("on_hold", symbol=symbol.upper(), fy=fy, detail=how)
                n += 1
        return n

    def running(self, kind: str | None = None) -> list[Job]:
        return [j for j in self._all() if j.status == "running"
                and (kind is None or j.kind == kind)]

    def get(self, job_id: int) -> Job:
        with self._lock:
            job = self.jobs.get(job_id)
        if job is None:
            raise KeyError(job_id)
        return job

    def prune(self) -> None:
        """Forget finished jobs older than a day, and all but the last KEEP_FINISHED."""
        now = time.monotonic()
        with self._lock:
            done = sorted((j for j in self.jobs.values() if j.status != "running"),
                          key=lambda j: -j.id)
            for i, j in enumerate(done):
                old = j.finished_mono is not None and now - j.finished_mono > FINISHED_MAX_AGE_S
                if i >= KEEP_FINISHED or old:
                    del self.jobs[j.id]

    def list(self) -> list[dict]:
        return [j.public() for j in sorted(self._all(), key=lambda j: -j.id)[:30]]

    def start(self, kind: str, title: str, params: dict,
              work: Callable[[Job, Any], str], exclusive: bool = True) -> Job:
        """Run work(job, conn) -> summary in a thread. exclusive: one job of this kind."""
        with self._lock:
            if exclusive and self.running(kind):
                raise JobConflict(f"A {kind} job is already running (job "
                                   f"#{self.running(kind)[0].id}). Wait for it or stop it.")
            self.prune()
            job = Job(next(_ids), kind, title, params)
            self.jobs[job.id] = job

        def run() -> None:
            conn = None
            try:
                conn = db.connect(get_config().db_path, check_same_thread=False)
                job.emit("started", title=title)
                job.summary = work(job, conn)
                job.status = "stopped" if job.stop_requested else "done"
            except Exception as e:  # shown in the UI, never swallowed
                job.status = "failed"
                job.summary = f"{type(e).__name__}: {e}"
                job.emit("error", text=job.summary, trace=traceback.format_exc()[-2000:])
            finally:
                if conn is not None:
                    conn.close()
                job.finished_at = datetime.now().isoformat(timespec="seconds")
                job.finished_mono = time.monotonic()
                job.emit("finished", status=job.status, summary=job.summary)

        threading.Thread(target=run, name=f"job-{job.id}-{kind}", daemon=True).start()
        return job


jobs = JobManager()
