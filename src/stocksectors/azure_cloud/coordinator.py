"""The coordinator's side of remote OCR.

Roles (azure.role): ``single`` = one machine does everything below; on Azure the work is
split between two VMs:

- ``database`` (the VM with SQLite, the report files and the API): plans tasks, records
  them in ``ocr_tasks`` (step 2 without publishing), waits for them (step 4) and merges
  the results. It never touches the queues;
- ``leader``: steps 2-3 for the queues. It uploads PDF parts, publishes tasks, applies
  result notifications and reconciles dead letters, reading and writing task state
  through the database VM's internal API (task_store.HttpTaskStore). It has no database.

Flow for one report (called from ocr.fill through ocr.execute_ocr_remote):

1. ``build_tasks``: the OCR plan becomes page batches (one PDF part, one mode, up to
   ``ocr.remote.task_batch_pages`` pages), each with a deterministic idempotency key;
2. ``submit``: rows are inserted in ``ocr_tasks`` (an existing key is reused, never
   duplicated), the PDF part is uploaded to Blob Storage once, and the task is published
   to the ``ocr-tasks`` queue;
3. ``pump`` (also run by a background thread in the API): consumes ``ocr-results``
   notifications, checks each result against its task row (source hash, mode, pages,
   OCR settings) and marks it completed; reconciles the task dead-letter queue;
   republishes tasks that were never published or went quiet;
4. ``execute`` waits up to ``wait_seconds`` and then either returns the page texts (the
   OCR quality rules are applied by ocr.merge_ocr_results, here on Windows) or raises
   ocr.OcrPending. SQLite is the source of truth, so a restart loses nothing.

Whole-report extraction (``ocr.remote.extract_on_worker``, remote_extract.py) uses the
same rows, queue and states with mode ``extract``: one task per report, its PDF parts and
context in ``job_json``; the result carries the outcome instead of page texts.

Write transactions are short; no SQLite transaction is held while waiting on the queue,
uploading or downloading.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .. import db
from ..config import get_config
from . import contracts as c
from . import settings as settings_mod
from .blob_storage import BlobNotFound, make_blob_store
from .service_bus import LockLost, make_bus
from .task_store import HttpTaskStore, LocalTaskStore

log = logging.getLogger(__name__)

ACTIVE = ("pending", "published", "processing", "retrying")
TERMINAL = ("completed", "dead_letter", "cancelled")
STATUSES = ACTIVE + TERMINAL
HEARTBEATS = "_heartbeats/"


def _ts(text: str | None) -> float | None:
    """db.now() text (local time) -> epoch seconds."""
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


class Coordinator:
    def __init__(self, settings: settings_mod.AzureSettings | None = None, blobs=None,
                 bus=None, store=None, role: str | None = None) -> None:
        self.settings = settings or settings_mod.load()
        self.role = role or self.settings.role or "single"
        problem = self.settings.problem()
        if problem and (blobs is None or (bus is None and self.role != "database")):
            raise RuntimeError(f"remote OCR is not configured: {problem}")
        self.blobs = blobs if blobs is not None else make_blob_store(self.settings)
        if self.role == "database":
            self.bus = bus            # the database VM never touches the queues
        else:
            self.bus = bus if bus is not None else make_bus(self.settings)
        if store is None:
            store = (HttpTaskStore(self.settings.database_api_url) if self.role == "leader"
                     else LocalTaskStore())
        self.store = store
        self.leader_state: dict | None = None
        self._pump_lock = threading.Lock()
        self.last_error: str | None = None
        self.last_pump: str | None = None
        self._bg: threading.Thread | None = None
        self._bg_stop = threading.Event()

    # ---------------------------------------------------------------- helpers
    @staticmethod
    def _conn() -> sqlite3.Connection:
        return db.connect(get_config().db_path, check_same_thread=False)

    @staticmethod
    def _remote_cfg():
        return get_config().ocr.remote

    def _rows(self, conn: sqlite3.Connection, keys: list[str]) -> list[sqlite3.Row]:
        out = []
        for k in range(0, len(keys), 500):
            chunk = keys[k:k + 500]
            out += conn.execute(
                f"SELECT t.*, co.symbol FROM ocr_tasks t JOIN companies co ON co.id = t.company_id "
                f"WHERE t.idempotency_key IN ({','.join('?' * len(chunk))})", chunk).fetchall()
        order = {key: i for i, key in enumerate(keys)}
        return sorted(out, key=lambda r: order[r["idempotency_key"]])

    @staticmethod
    def task_from_row(row: sqlite3.Row) -> c.OcrTask:
        pages = [c.PageRef(p["local_page_index"], p["global_page_index"])
                 for p in json.loads(row["pages_json"])]
        raw_job = row["job_json"] if "job_json" in row.keys() else None
        return c.OcrTask(task_id=row["task_id"], idempotency_key=row["idempotency_key"],
                         symbol=row["symbol"], fiscal_year=row["fiscal_year"],
                         report_fingerprint=row["report_fingerprint"],
                         source_sha256=row["source_sha256"], source_blob=row["source_blob"],
                         part_index=row["part_index"], mode=row["mode"],
                         language=row["language"], dpi=row["dpi"], pages=pages,
                         ocr_profile_version=row["ocr_profile_version"],
                         created_at=row["created_at"],
                         job=json.loads(raw_job) if raw_job else None)

    # ---------------------------------------------------------------- planning
    def build_tasks(self, symbol: str, fy: str, paths: list[Path], plan) -> list[c.OcrTask]:
        """The OCR plan as page batches, in a deterministic order with deterministic keys."""
        from .. import ocr
        cfg = get_config().ocr
        batch = max(1, int(self._remote_cfg().task_batch_pages))
        fingerprint = ocr.report_fingerprint(paths)
        profile = ocr.profile_version()
        tasks = []
        for part_index, (path, base, count) in enumerate(plan.parts):
            sha = ocr.file_sha256(path)
            source = c.blob_ref(self.settings.reports_container,
                                c.source_blob_name(symbol, fy, fingerprint, part_index))
            for mode, whole in (("full_page", True), ("pictures", False)):
                todo = sorted(i for i, w in plan.todo if w == whole and base <= i < base + count)
                for k in range(0, len(todo), batch):
                    pages = [c.PageRef(g - base, g) for g in todo[k:k + batch]]
                    key = c.idempotency_key(source_sha256=sha, report_fingerprint=fingerprint,
                                            part_index=part_index, pages=pages, mode=mode,
                                            dpi=int(cfg.dpi), language=cfg.language,
                                            profile=profile)
                    tasks.append(c.OcrTask(
                        task_id=str(uuid.uuid4()), idempotency_key=key, symbol=symbol,
                        fiscal_year=fy, report_fingerprint=fingerprint, source_sha256=sha,
                        source_blob=source, part_index=part_index, mode=mode,
                        language=cfg.language, dpi=int(cfg.dpi), pages=pages,
                        ocr_profile_version=profile))
        return tasks

    def submit(self, company_id: int, tasks: list[c.OcrTask],
               paths: list[Path] | None = None) -> None:
        """Record the tasks (an existing idempotency key is kept as it is) and, in role
        single, publish the ones not published yet (role database: the leader publishes
        them). A queue or storage outage leaves them pending (retried by pump)."""
        conn = self._conn()
        try:
            now = db.now()
            for t in tasks:
                conn.execute(
                    "INSERT OR IGNORE INTO ocr_tasks (task_id, idempotency_key, company_id, "
                    "fiscal_year, report_fingerprint, source_sha256, source_blob, part_index, "
                    "mode, language, dpi, pages_json, page_count, ocr_profile_version, status, "
                    "created_at, updated_at, job_json) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'pending',?,?,?)",
                    (t.task_id, t.idempotency_key, company_id, t.fiscal_year,
                     t.report_fingerprint, t.source_sha256, t.source_blob, t.part_index, t.mode,
                     t.language, t.dpi,
                     json.dumps([{"local_page_index": p.local_page_index,
                                  "global_page_index": p.global_page_index} for p in t.pages]),
                     (int(t.job.get("page_count") or 0) if t.job else len(t.pages)),
                     t.ocr_profile_version, now, now,
                     json.dumps(t.job, sort_keys=True) if t.job else None))
            conn.commit()
            rows = [dict(r) for r in self._rows(conn, [t.idempotency_key for t in tasks])
                    if r["status"] == "pending"]
        finally:
            conn.close()
        if self.role == "single":
            self._publish_rows(rows, paths)

    def _ensure_part(self, row: dict, checked: set[str], paths: list[Path] | None) -> bool:
        """The PDF part of ``row`` is in Blob Storage (uploaded now if it was not). False:
        the report's file changed or is gone since the task was planned."""
        container, name = c.split_blob_ref(row["source_blob"])
        if row["source_blob"] in checked:
            return True
        if self.blobs.exists(container, name):
            if not self.store.part_ok(row, paths):
                return False
        else:
            with self.store.open_part(row, paths) as part:
                if part is None:
                    return False
                self.blobs.upload_file(container, name, part, overwrite=False)
        checked.add(row["source_blob"])
        return True

    def _ensure_cache(self, row: dict, job: dict) -> None:
        """Upload the OCR cache sent along with an extract job (it saves the worker OCR
        work). Best effort: without it the worker reads those pages again."""
        cache = job.get("cache")
        if not cache:
            return
        try:
            container, name = c.split_blob_ref(cache["blob"])
            if self.blobs.exists(container, name):
                return
            with self.store.open_cache(row) as path:
                if path is not None:
                    self.blobs.upload_file(container, name, path, overwrite=False)
        except Exception as e:
            log.info("OCR cache of task %s not uploaded: %s", row["task_id"], e)

    def _publish_rows(self, rows: list[dict], paths: list[Path] | None = None) -> int:
        """Upload each task's PDF part(s) once and publish the task. A PDF that changed
        since the task was planned cancels it (a stale task must never run)."""
        n = 0
        checked: set[str] = set()
        gone = "source PDF part changed or missing before publishing"
        for row in rows:
            try:
                if row["mode"] == c.EXTRACT:
                    job = json.loads(row["job_json"])
                    ok = all(self._ensure_part(
                        dict(row, part_index=p["part_index"], source_sha256=p["sha256"],
                             source_blob=p["blob"], part=p["part_index"]), checked, paths)
                        for p in job["parts"])
                    if ok:
                        self._ensure_cache(row, job)
                else:
                    ok = self._ensure_part(row, checked, paths)
                if not ok:
                    self.store.update(row["task_id"], status="cancelled", last_error=gone)
                    continue
                task = self.task_from_row(row)
                self.bus.send(self.settings.ocr_tasks_queue, task.to_json(),
                              message_id=task.task_id)
            except Exception as e:   # network / permissions: stays pending, retried by pump
                self.last_error = f"publish failed: {type(e).__name__}: {e}"
                log.warning("OCR task %s not published: %s", row["task_id"], e)
                try:
                    self.store.update(row["task_id"], last_error=self.last_error[:2000])
                except Exception:
                    pass
                break
            self.store.update(row["task_id"], status="published", published_at=db.now())
            n += 1
        return n

    # ---------------------------------------------------------------- results
    def _reject(self, row, why: str) -> None:
        """A result that cannot be merged: send the task again, or give up after
        max_application_attempts."""
        attempts = int(row["attempt_count"]) + 1
        limit = int(self._remote_cfg().max_application_attempts)
        status = "dead_letter" if attempts >= limit else "pending"
        log.warning("OCR result for task %s rejected (%s); task -> %s", row["task_id"], why, status)
        self.store.update(row["task_id"], status=status, attempt_count=attempts,
                          last_error=f"rejected result: {why}"[:2000])

    def _on_notification(self, n: c.Notification) -> None:
        """Apply one notification. Raises ContractError for one that must be dead-lettered,
        other exceptions for a transient failure (the message is retried)."""
        row = self.store.get(n.task_id)
        if row is None:     # applied and forgotten, or a copy dropped after the original
            log.info("notification for task %s dropped: no such task (already settled)",
                     n.task_id)
            return
        if row["idempotency_key"] != n.idempotency_key:
            raise c.ContractError(f"task {n.task_id}: idempotency key does not match")
        if row["status"] in TERMINAL:
            return                                  # duplicate: already settled
        if n.kind == "started":
            self.store.update(row["task_id"],
                              status="retrying" if row["attempt_count"] else "processing",
                              attempt_count=int(row["attempt_count"]) + 1,
                              worker_id=n.worker_id, worker_build=n.worker_build,
                              started_at=row["started_at"] or db.now())
            return
        container, name = c.split_blob_ref(n.result_blob)
        if container != self.settings.ocr_results_container:
            raise c.ContractError(f"result blob {n.result_blob} is outside the results container")
        try:
            data = self.blobs.download_bytes(container, name)
        except BlobNotFound:
            self._reject(row, f"result blob {n.result_blob} does not exist")
            return
        try:
            result = c.OcrResult.from_json(data)
            problems = result.mismatches(self.task_from_row(row))
        except c.ContractError as e:
            problems = [str(e)]
        if problems:
            self._reject(row, "; ".join(problems))
            return
        if result.status == "failed":     # e.g. source checksum mismatch: never retried
            self.store.update(row["task_id"], status="dead_letter",
                              worker_id=result.worker_id, worker_build=result.worker_build,
                              result_blob=n.result_blob,
                              last_error=f"worker {result.worker_id}: {result.error}"[:2000])
            return
        errors = [f"page {p.global_page_index + 1}: {p.error}" for p in result.pages if p.error]
        self.store.update(row["task_id"], status="completed", result_blob=n.result_blob,
                          completed_at=db.now(), worker_id=result.worker_id,
                          worker_build=result.worker_build,
                          started_at=row["started_at"] or db.now(),
                          last_error=("; ".join(errors)[:2000] or None))

    def dispatch_results(self, max_messages: int = 200, max_wait: float = 0.0) -> int:
        """Consume result notifications (idempotent: duplicates are acknowledged)."""
        handled = 0
        while handled < max_messages:
            msgs = self.bus.receive(self.settings.ocr_results_queue,
                                    max_count=min(50, max_messages - handled),
                                    max_wait=max_wait)
            if not msgs:
                break
            for m in msgs:
                handled += 1
                try:
                    self._on_notification(c.Notification.from_json(m.body))
                except c.ContractError as e:
                    log.warning("OCR notification dead-lettered: %s", e)
                    self.bus.dead_letter(m, "invalid_notification", str(e))
                    continue
                except Exception as e:      # storage hiccup: try the message again
                    log.warning("OCR notification not handled yet: %s", e)
                    self.last_error = f"result dispatch: {type(e).__name__}: {e}"
                    self.bus.abandon(m)
                    continue
                try:
                    self.bus.complete(m)
                except LockLost:
                    pass        # handled; the redelivery is a harmless duplicate
            max_wait = 0.0
        return handled

    def reconcile_dead_letters(self, max_messages: int = 100) -> int:
        """Tasks Service Bus gave up on (max delivery count, invalid task) -> dead_letter."""
        n = 0
        msgs = self.bus.receive(self.settings.ocr_tasks_queue, max_count=max_messages,
                                max_wait=0.0, dead_letter=True)
        for m in msgs:
            try:
                task_id = json.loads(m.body).get("task_id")
            except (ValueError, AttributeError):
                task_id = None
            row = self.store.get(task_id) if task_id else None
            if row is not None and row["status"] not in TERMINAL:
                self.store.update(task_id, status="dead_letter",
                                  last_error=f"dead-lettered by Service Bus: "
                                             f"{m.dead_letter_reason}: "
                                             f"{m.dead_letter_description or ''}"[:2000])
                n += 1
            self.bus.complete(m)
        return n

    def republish(self) -> int:
        """Publish tasks still pending (outage, restart) and tasks quiet for longer than
        ocr.remote.republish_after_seconds (message lost or expired). A duplicate delivery
        is harmless: the worker finds the result blob and does not OCR again."""
        due = self.store.due(float(self._remote_cfg().republish_after_seconds))
        return self._publish_rows(due) if due else 0

    def pump(self) -> None:
        """One round of queue work. Never raises; one round at a time. Nothing to do on
        the database VM: the leader VM does it."""
        if self.role == "database" or not self._pump_lock.acquire(blocking=False):
            return
        try:
            for step in (self.republish, self.dispatch_results, self.reconcile_dead_letters):
                try:
                    step()
                except Exception as e:
                    self.last_error = f"{step.__name__}: {type(e).__name__}: {e}"
                    log.warning("remote OCR %s failed: %s", step.__name__, e)
            self.last_pump = db.now()
        finally:
            self._pump_lock.release()

    # ---------------------------------------------------------------- one report
    def report_ready(self, company_id: int, fy: str) -> bool:
        """No OCR task of this report is still queued or being read, or a queued extract
        job is only a copy of one already completed (planned again by an older build)."""
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT status, mode, job_json FROM ocr_tasks WHERE company_id = ? AND "
                f"fiscal_year = ? AND status IN ({','.join('?' * (len(ACTIVE) + 1))})",
                (company_id, fy, "completed", *ACTIVE)).fetchall()
        finally:
            conn.close()
        active = [r for r in rows if r["status"] in ACTIVE]
        if not active:
            return True
        done = {c.job_digest(json.loads(r["job_json"])) for r in rows
                if r["status"] == "completed" and r["mode"] == c.EXTRACT and r["job_json"]}
        return bool(done) and all(r["mode"] == c.EXTRACT and r["job_json"] and
                                  c.job_digest(json.loads(r["job_json"])) in done
                                  for r in active)

    def execute(self, symbol: str, fy: str, paths: list[Path], plan,
                wait_seconds: float) -> tuple[dict[int, tuple[str, str]], set[int]]:
        if self.role == "leader":
            raise RuntimeError("the leader VM has no reports: OCR is planned on the database VM")
        symbol = symbol.upper()
        conn = self._conn()
        try:
            company = db.company_by_symbol(conn, symbol)
        finally:
            conn.close()
        if company is None:
            raise ValueError(f"{symbol}: not in the companies table")
        tasks = self.build_tasks(symbol, fy, paths, plan)
        self.submit(company["id"], tasks, paths)
        rows = self.wait([t.idempotency_key for t in tasks], wait_seconds)
        return self._collect(rows)

    def wait(self, keys: list[str], wait_seconds: float,
             noun: str = "OCR tasks") -> list[sqlite3.Row]:
        """Rows of these tasks once none is active; raises ocr.OcrPending after
        ``wait_seconds`` (0: look once)."""
        from ..ocr import OcrPending
        poll = max(0.05, float(self._remote_cfg().result_poll_interval_seconds))
        deadline = time.monotonic() + max(0.0, wait_seconds)
        while True:
            self.pump()
            conn = self._conn()
            try:
                rows = self._rows(conn, keys)
            finally:
                conn.close()
            active = [r for r in rows if r["status"] in ACTIVE]
            if not active:
                return rows
            if time.monotonic() >= deadline:
                busy = sum(r["status"] in ("processing", "retrying") for r in rows)
                queued = len(active) - busy
                done = len(rows) - len(active)
                err = f"; last error: {self.last_error}" if self.last_error and queued else ""
                raise OcrPending(f"{done} of {len(rows)} {noun} done ({queued} queued, "
                                 f"{busy} being worked on){err}",
                                 stage="ocr_processing" if busy else "ocr_pending",
                                 pending=queued, processing=busy, done=done)
            time.sleep(poll)

    def read_result(self, row: sqlite3.Row) -> c.OcrResult:
        """The checked result of a completed task. Raises ocr.OcrPending (and sends the
        task again) when the result is gone or does not match its task."""
        from ..ocr import OcrPending
        try:
            container, name = c.split_blob_ref(row["result_blob"])
            result = c.OcrResult.from_json(self.blobs.download_bytes(container, name))
        except BlobNotFound as e:
            self._reject(row, f"result blob vanished ({e})")
            raise OcrPending("a worker result went missing; the task was sent again")
        except c.ContractError as e:
            self._reject(row, str(e))
            raise OcrPending("a worker result could not be read; the task was sent again")
        except Exception as e:   # storage unreachable: try again later
            raise OcrPending(f"worker results could not be read: {e}") from e
        problems = result.mismatches(self.task_from_row(row))
        if problems:
            self._reject(row, "; ".join(problems))
            raise OcrPending("a worker result did not match its task; sent again")
        return result

    def find_extract_job(self, company_id: int, fy: str, job: dict) -> sqlite3.Row | None:
        """An extract job already recorded for this report with the same inputs, whatever
        its key (rows planned by an older build have another key): a completed one first,
        else one still queued or running. None: there is none."""
        want = c.job_digest(job)
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT t.*, co.symbol FROM ocr_tasks t JOIN companies co ON co.id = t.company_id "
                "WHERE t.company_id = ? AND t.fiscal_year = ? AND t.mode = ? AND t.status IN "
                f"({','.join('?' * (len(ACTIVE) + 1))}) ORDER BY t.created_at",
                (company_id, fy, c.EXTRACT, "completed", *ACTIVE)).fetchall()
        finally:
            conn.close()
        same = [r for r in rows if r["job_json"]
                and c.job_digest(json.loads(r["job_json"])) == want]
        return next((r for r in same if r["status"] == "completed"), None) or \
            next(iter(same), None)

    def forget_extract_jobs(self, company_id: int, fy: str, job: dict | None = None) -> int:
        """Delete the report's settled extract jobs (applied, or made by older code) and,
        with ``job`` (the one just applied), its copies still queued: a worker that still
        gets one sends a result nobody waits for, which is dropped."""
        conn = self._conn()
        try:
            n = conn.execute(
                "DELETE FROM ocr_tasks WHERE company_id = ? AND fiscal_year = ? AND mode = ? "
                f"AND status IN ({','.join('?' * len(TERMINAL))})",
                (company_id, fy, c.EXTRACT, *TERMINAL)).rowcount
            if job is not None:
                want = c.job_digest(job)
                copies = [r["task_id"] for r in conn.execute(
                    "SELECT task_id, job_json FROM ocr_tasks WHERE company_id = ? AND "
                    f"fiscal_year = ? AND mode = ? AND status IN ({','.join('?' * len(ACTIVE))})",
                    (company_id, fy, c.EXTRACT, *ACTIVE))
                    if r["job_json"] and c.job_digest(json.loads(r["job_json"])) == want]
                for task_id in copies:
                    conn.execute("DELETE FROM ocr_tasks WHERE task_id = ?", (task_id,))
                n += len(copies)
            conn.commit()
            return n
        finally:
            conn.close()

    def forget(self, task_id: str | None = None, key: str | None = None,
               statuses: tuple[str, ...] = TERMINAL) -> int:
        """Delete settled task rows (by id or idempotency key), so the same work can be
        planned afresh (an extract job the owner asks to run again)."""
        conn = self._conn()
        try:
            col, value = ("task_id", task_id) if task_id else ("idempotency_key", key)
            n = conn.execute(f"DELETE FROM ocr_tasks WHERE {col} = ? AND status IN "
                             f"({','.join('?' * len(statuses))})", (value, *statuses)).rowcount
            conn.commit()
            return n
        finally:
            conn.close()

    def _collect(self, rows: list[sqlite3.Row]) -> tuple[dict[int, tuple[str, str]], set[int]]:
        got: dict[int, tuple[str, str]] = {}
        failed: set[int] = set()
        for row in rows:
            if row["status"] == "completed":
                result = self.read_result(row)
                for p in result.pages:
                    # a page the worker could not read on its last attempt: empty, like local
                    got[p.global_page_index] = ("", "") if p.error else (p.plain, p.ai)
            else:   # dead_letter / cancelled: no text, and not cached so a retry can read it
                for p in json.loads(row["pages_json"]):
                    got[p["global_page_index"]] = ("", "")
                    failed.add(p["global_page_index"])
        return got, failed

    # ---------------------------------------------------------------- owner actions
    def retry_failed(self, company_id: int | None = None, fy: str | None = None) -> int:
        """Dead-lettered / cancelled tasks -> pending again (published by the next pump)."""
        sql = ("UPDATE ocr_tasks SET status = 'pending', attempt_count = 0, last_error = NULL, "
               "updated_at = ? WHERE status IN ('dead_letter', 'cancelled')")
        params: list = [db.now()]
        if company_id is not None:
            sql += " AND company_id = ?"
            params.append(company_id)
        if fy:
            sql += " AND fiscal_year = ?"
            params.append(fy)
        conn = self._conn()
        try:
            n = conn.execute(sql, params).rowcount
            conn.commit()
            return n
        finally:
            conn.close()

    # ---------------------------------------------------------------- status
    def workers(self) -> list[dict]:
        stale = float(self._remote_cfg().heartbeat_stale_seconds)
        out = []
        cont = self.settings.ocr_results_container
        for name in self.blobs.list_names(cont, HEARTBEATS):
            try:
                hb = json.loads(self.blobs.download_bytes(cont, name))
                seen = datetime.fromisoformat(str(hb.get("ts", "")).replace("Z", "+00:00"))
                age = (datetime.now(timezone.utc) - seen).total_seconds()
            except Exception:
                continue
            hb["age_seconds"] = round(age)
            hb["healthy"] = age <= stale and hb.get("status") != "stopped"
            out.append(hb)
        return sorted(out, key=lambda h: str(h.get("worker_id")))

    def status(self) -> dict:
        conn = self._conn()
        try:
            counts = {s: 0 for s in STATUSES}
            pages = {s: 0 for s in STATUSES}
            for r in conn.execute("SELECT status, COUNT(*) n, SUM(page_count) p FROM ocr_tasks "
                                  "GROUP BY status"):
                counts[r["status"]] = r["n"]
                pages[r["status"]] = r["p"] or 0
            oldest = conn.execute("SELECT MIN(created_at) FROM ocr_tasks WHERE status IN "
                                  "('pending', 'published')").fetchone()[0]
            times = []
            for r in conn.execute("SELECT started_at, completed_at, page_count FROM ocr_tasks "
                                  "WHERE status = 'completed' AND started_at IS NOT NULL "
                                  "ORDER BY completed_at DESC LIMIT 200"):
                a, b = _ts(r["started_at"]), _ts(r["completed_at"])
                if a and b and b >= a and r["page_count"]:
                    times.append((b - a) / r["page_count"])
            current = [dict(r) for r in conn.execute(
                "SELECT co.symbol, t.fiscal_year, t.worker_id, COUNT(*) tasks FROM ocr_tasks t "
                "JOIN companies co ON co.id = t.company_id WHERE t.status IN "
                "('processing', 'retrying') GROUP BY co.symbol, t.fiscal_year, t.worker_id")]
            failed = [dict(r) for r in conn.execute(
                "SELECT co.symbol, t.fiscal_year, t.task_id, t.mode, t.pages_json, t.last_error, "
                "t.updated_at FROM ocr_tasks t JOIN companies co ON co.id = t.company_id "
                "WHERE t.status = 'dead_letter' ORDER BY t.updated_at DESC LIMIT 50")]
            waiting = [dict(r) for r in conn.execute(
                "SELECT c.symbol, p.fiscal_year, p.stage, p.message, p.updated_at FROM "
                "pipeline_status p JOIN companies c ON c.id = p.company_id WHERE p.stage IN "
                "('ocr_pending', 'ocr_processing') ORDER BY p.updated_at")]
        finally:
            conn.close()
        try:
            workers = self.workers()
        except Exception as e:
            workers, self.last_error = [], f"heartbeats: {type(e).__name__}: {e}"
        depth = None
        if hasattr(self.bus, "depth"):
            depth = {q: self.bus.depth(q) for q in (self.settings.ocr_tasks_queue,
                                                     self.settings.ocr_results_queue)}
        planned = sum(pages.values()) - pages["cancelled"]
        last_pump, last_error, leader = self.last_pump, self.last_error, None
        if self.role == "database":    # the queue side runs on the leader VM
            leader = dict(self.leader_state or self._saved_leader_state() or {})
            if leader:
                leader["age_seconds"] = round(time.time() - leader.pop("received"))
                leader["healthy"] = leader["age_seconds"] <= float(
                    self._remote_cfg().heartbeat_stale_seconds)
                last_pump = leader.get("last_pump")
                last_error = leader.get("last_error") or last_error
            else:
                last_error = last_error or "the OCR leader VM has not reported yet"
        return {
            "backend": "azure", "emulated": self.settings.emulated, "role": self.role,
            "leader": leader, "tasks": counts,
            "pages_planned": planned, "pages_completed": pages["completed"],
            "oldest_pending_seconds": round(time.time() - _ts(oldest)) if _ts(oldest) else None,
            "avg_seconds_per_page": round(sum(times) / len(times), 2) if times else None,
            "current": current, "failed": failed, "reports_waiting": waiting,
            "workers": workers, "queue_depth": depth, "last_error": last_error,
            "last_pump": last_pump,
        }

    # ---------------------------------------------------------------- background
    def start_background(self) -> None:
        """Pump every result_poll_interval_seconds in a daemon thread (API process, role
        single; the leader process runs its own loop; role database has nothing to pump)."""
        if self.role == "database" or (self._bg is not None and self._bg.is_alive()):
            return
        self._bg_stop.clear()

        def loop() -> None:
            while not self._bg_stop.is_set():
                self.pump()
                self._bg_stop.wait(max(0.5, float(self._remote_cfg()
                                                  .result_poll_interval_seconds)))

        self._bg = threading.Thread(target=loop, name="ocr-result-dispatcher", daemon=True)
        self._bg.start()

    def note_leader(self, state: dict) -> None:
        """Status sent by the leader VM every few seconds (role database)."""
        keep = ("leader_id", "build", "last_pump", "last_error", "published", "dispatched")
        self.leader_state = {**{k: state.get(k) for k in keep}, "received": time.time()}
        # also on disk: `stocksectors ocr status` runs in its own process, not the API's
        try:
            f = _leader_state_file()
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.leader_state), encoding="utf-8")
            tmp.replace(f)
        except OSError as e:
            log.debug("leader state not saved: %s", e)

    @staticmethod
    def _saved_leader_state() -> dict | None:
        try:
            state = json.loads(_leader_state_file().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return state if isinstance(state, dict) and "received" in state else None

    def stop_background(self) -> None:
        self._bg_stop.set()
        if self._bg is not None:
            self._bg.join(timeout=10)


def _leader_state_file() -> Path:
    """Last status the leader VM sent (database VM), next to the database."""
    return Path(get_config().paths.db).parent / "ocr_leader_state.json"


_instance: Coordinator | None = None
_instance_lock = threading.Lock()


def get() -> Coordinator:
    """The process-wide coordinator (made on first use from config + environment)."""
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = Coordinator()
        return _instance


def set_instance(coord: Coordinator | None) -> None:
    """Replace the process-wide coordinator (tests; None = make a new one next time)."""
    global _instance
    with _instance_lock:
        if _instance is not None and _instance is not coord:
            _instance.stop_background()
        _instance = coord
