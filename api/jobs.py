"""Background jobs (fetch, extract, import, cleanup) with a live event stream.

Each job runs in its own thread with its own SQLite connection. Everything it does is
appended to ``job.events``; the web UI reads them through Server-Sent Events
(/api/jobs/{id}/events) while the job is still running, so a failed download shows up
the moment it fails, not when the whole run ends.

A fetch that keeps failing asks the owner (download.py's ``ask``): the question becomes
an ``ask`` event, the worker thread waits for POST /api/jobs/{id}/answer, and the answer
(retry / hold / stop) goes back to the downloader. With no answer within
ASK_TIMEOUT_SECONDS the item is put on hold, like ``fetch --no-ask``.

Runs and their events are also written to SQLite (processing_runs,
processing_run_events) by one background writer thread, so the history survives an API
restart: on startup, runs still marked running are marked ``interrupted`` (never "done")
and recent runs are loaded back for the UI. Remote OCR progress is not tracked here:
ocr_tasks and pipeline_status are its source of truth.
"""
from __future__ import annotations

import itertools
import json
import queue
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


PROGRESS_SAVE_SECONDS = 2.0


class RunStore:
    """Writes runs and events to SQLite from one daemon thread (never blocks a job, and
    never deadlocks against a job thread's own open write transaction). A write that
    fails is logged and dropped: the live job never fails because of its history."""

    def __init__(self) -> None:
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()

    @staticmethod
    def _db():
        return db.connect(get_config().db_path, check_same_thread=False)

    def create(self, kind: str, title: str, params: dict) -> int | None:
        """Insert the run now (its id is the job id); None if the database refuses."""
        try:
            conn = self._db()
            try:
                now = datetime.now().isoformat(timespec="seconds")
                cur = conn.execute(
                    "INSERT INTO processing_runs (kind, title, status, params_json, started_at, "
                    "updated_at) VALUES (?, ?, 'running', ?, ?, ?)",
                    (kind, title, json.dumps(params, default=str), now, now))
                conn.commit()
                return cur.lastrowid
            finally:
                conn.close()
        except Exception as e:
            log.warning("run history: could not record a new %s run: %s", kind, e)
            return None

    def put(self, op: tuple, path: str | None = None) -> None:
        """Queue a write for ``path`` (the job's own database, fixed when the job started)."""
        with self._start_lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._writer, name="run-store",
                                                daemon=True)
                self._thread.start()
        self._q.put((path or str(get_config().db_path), op))

    def flush(self, timeout: float = 10.0) -> None:
        """Wait until everything queued so far is written (tests, shutdown)."""
        done = threading.Event()
        self.put(("flush", done))
        done.wait(timeout)

    def _writer(self) -> None:
        while True:
            items = [self._q.get()]
            while len(items) < 500:
                try:
                    items.append(self._q.get_nowait())
                except queue.Empty:
                    break
            by_db: dict[str, list] = {}
            flushes = []
            for path, op in items:
                if op[0] == "flush":
                    flushes.append(op[1])
                else:
                    by_db.setdefault(path, []).append(op)
            for path, writes in by_db.items():
                try:
                    conn = db.connect(path, check_same_thread=False)
                    try:
                        for op in writes:
                            if op[0] == "event":
                                conn.execute("INSERT OR IGNORE INTO processing_run_events "
                                             "(run_id, seq, type, ts, event_json) VALUES "
                                             "(?, ?, ?, ?, ?)", op[1:])
                            elif op[0] == "run":
                                run_id, cols = op[1], op[2]
                                conn.execute(f"UPDATE processing_runs SET "
                                             f"{', '.join(f'{k} = ?' for k in cols)} WHERE id = ?",
                                             (*cols.values(), run_id))
                        conn.commit()
                    finally:
                        conn.close()
                except Exception as e:
                    log.warning("run history: %d writes lost: %s", len(writes), e)
            for ev in flushes:
                ev.set()

    # ---------------------------------------------------------------- restart
    def recover(self, keep: int) -> list[dict]:
        """Mark runs left 'running' by the last process as interrupted; return the last
        ``keep`` runs with their events (oldest first) to show again."""
        conn = self._db()
        try:
            now = datetime.now().isoformat(timespec="seconds")
            conn.execute("UPDATE processing_runs SET status = 'interrupted', finished_at = ?, "
                         "updated_at = ?, summary = COALESCE(summary || ' ', '') || "
                         "'(interrupted: the API stopped while it ran; work that was "
                         "waiting for OCR resumes by itself)' WHERE status = 'running'",
                         (now, now))
            conn.commit()
            runs = [dict(r) for r in conn.execute(
                "SELECT * FROM processing_runs ORDER BY id DESC LIMIT ?", (keep,))]
            for r in runs:
                r["events"] = [json.loads(e["event_json"]) for e in conn.execute(
                    "SELECT event_json FROM (SELECT seq, event_json FROM processing_run_events "
                    "WHERE run_id = ? ORDER BY seq DESC LIMIT ?) ORDER BY seq",
                    (r["id"], MAX_EVENTS))]
            return list(reversed(runs))
        finally:
            conn.close()

    def max_id(self) -> int:
        conn = self._db()
        try:
            return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM processing_runs")
                       .fetchone()[0])
        finally:
            conn.close()


store = RunStore()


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
    run_id: int | None = None          # processing_runs.id (None: history not recorded)
    db_path: str | None = None         # the database the job's history goes to
    _answer: str | None = None
    _seq: int = 0
    _saved_mono: float = 0.0
    _cond: threading.Condition = field(default_factory=threading.Condition)

    # ---------------------------------------------------------------- events
    def _track(self, ev: dict) -> None:
        if "symbol" in ev and ev.get("fy"):
            key = f"{ev['symbol']} {ev['fy']}"
            self.items[key] = {"symbol": ev["symbol"], "fy": ev["fy"], "state": ev["type"],
                               **{k: v for k, v in ev.items()
                                  if k not in ("symbol", "fy", "seq", "type", "ts")},
                               "ts": ev["ts"]}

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
            self._track(ev)
            self._cond.notify_all()
        self._persist(ev)

    def _persist(self, ev: dict | None = None, final: bool = False) -> None:
        if self.run_id is None:
            return
        if ev is not None:
            store.put(("event", self.run_id, ev["seq"], ev["type"], ev["ts"],
                       json.dumps(ev, default=str)), self.db_path)
        now = time.monotonic()
        if final or now - self._saved_mono >= PROGRESS_SAVE_SECONDS:
            self._saved_mono = now
            cols = {"status": self.status, "progress_json": json.dumps(self.progress, default=str),
                    "summary": self.summary,
                    "updated_at": datetime.now().isoformat(timespec="seconds")}
            if final:
                cols["finished_at"] = self.finished_at
                if self.status == "failed":
                    cols["last_error"] = self.summary
            store.put(("run", self.run_id, cols), self.db_path)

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

    def recover(self) -> int:
        """API startup: runs the last process left running become 'interrupted'; recent
        runs are shown again. Returns how many were interrupted."""
        global _ids
        try:
            runs = store.recover(KEEP_FINISHED)
            top = store.max_id()
        except Exception as e:
            log.warning("run history not loaded: %s", e)
            return 0
        interrupted = 0
        with self._lock:
            for r in runs:
                if r["id"] in self.jobs:
                    continue
                job = Job(r["id"], r["kind"], r["title"], json.loads(r["params_json"] or "{}"),
                          status=r["status"], started_at=r["started_at"],
                          finished_at=r["finished_at"], summary=r["summary"],
                          progress=json.loads(r["progress_json"] or "{}"),
                          finished_mono=time.monotonic(), run_id=r["id"],
                          db_path=str(get_config().db_path))
                for ev in r["events"]:
                    job.events.append(ev)
                    job._track(ev)
                if job.events:
                    job._seq = job.events[-1]["seq"]
                    job.first_seq = job.events[0]["seq"]
                if r["status"] == "interrupted":
                    interrupted += 1
                self.jobs[job.id] = job
            nxt = max([top, *self.jobs.keys()]) + 1
            _ids = itertools.count(nxt)
        return interrupted

    def start(self, kind: str, title: str, params: dict,
              work: Callable[[Job, Any], str], exclusive: bool = True) -> Job:
        """Run work(job, conn) -> summary in a thread. exclusive: one job of this kind."""
        global _ids
        with self._lock:
            if exclusive and self.running(kind):
                raise JobConflict(f"A {kind} job is already running (job "
                                   f"#{self.running(kind)[0].id}). Wait for it or stop it.")
            self.prune()
            run_id = store.create(kind, title, params)
            job_id = next(_ids)
            if run_id is not None and run_id not in self.jobs and run_id >= job_id:
                job_id = run_id            # same number in the UI and in the history
            while job_id in self.jobs:
                job_id += 1
            _ids = itertools.count(job_id + 1)
            job = Job(job_id, kind, title, params, run_id=run_id,
                      db_path=str(get_config().db_path))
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
                job._persist(final=True)

        threading.Thread(target=run, name=f"job-{job.id}-{kind}", daemon=True).start()
        return job


jobs = JobManager()
