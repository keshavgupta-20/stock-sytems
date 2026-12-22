"""OCR worker for the Ubuntu VMs: page OCR, and whole-report extraction.

    python -m stocksectors.ocr_worker            # run until SIGTERM (systemd)
    python -m stocksectors.ocr_worker --once     # handle what is queued now, then exit
    python -m stocksectors.ocr_worker --health   # check Tesseract, Blob and Service Bus access

Settings come from the environment (/etc/stocksectors/worker.env), see
azure_cloud/settings.py: AZURE_STORAGE_ACCOUNT_URL, AZURE_SERVICEBUS_NAMESPACE, queue and
container names, OCR_WORKER_ID, OCR_WORKER_CONCURRENCY, OCR_SCRATCH_DIR. Authentication is
the VM's managed identity. The worker never opens SQLite and never decides anything about
a report: it reads pages and returns text.

An ``extract`` task (ocr.remote.extract_on_worker on the database VM) is a whole report:
the worker downloads every PDF part (and the OCR cache sent along), checks each SHA-256,
and runs the checks, OCR, page selection and the pages file in a separate process
(python -m stocksectors.remote_extract, its own throw-away SQLite file, never the real
database). Its result holds the outcome and the files it wrote; the database VM applies
them. OCR_EXTRACT_CONCURRENCY (default 1) extractions run at a time per VM, each reading
pages with OCR_EXTRACT_PROCESSES Tesseract processes (default: all vCPUs).

Per task (Peek-Lock, idempotent):
 1. receive; 2. validate the task; 3. if a valid result blob already exists, notify and
 complete without OCR; 4. download the PDF part to scratch; 5. verify its SHA-256;
 6-8. OCR each page (full page or pictures) giving plain + layout text, exactly like the
 local backend (ocr.ocr_page); 9. page errors are recorded, never hidden: the task is
 retried while deliveries remain, then returned as "partial"; 10. write the result JSON;
 11. send the result notification; 12. complete the task message; 13. clean scratch.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import platform
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .azure_cloud import contracts as c
from .azure_cloud import settings as settings_mod
from .azure_cloud.blob_storage import BlobNotFound, make_blob_store
from .azure_cloud.service_bus import LockLost, Message, make_bus

log = logging.getLogger("stocksectors.ocr_worker")
HEARTBEAT_SECONDS = 30
# whole-report extractions running at once on this VM (each uses every vCPU for OCR)
EXTRACT_SLOTS = threading.BoundedSemaphore(max(1, int(os.environ.get(
    "OCR_EXTRACT_CONCURRENCY", "1"))))


class ExtractJobFailed(RuntimeError):
    """The extraction process failed (retried while deliveries remain)."""


def build_id() -> str:
    """Identifies the deployed code: git commit (STOCKSECTORS_BUILD or .git) + package."""
    env = os.environ.get("STOCKSECTORS_BUILD")
    if env:
        return env
    root = Path(__file__).resolve().parents[2]
    try:
        head = (root / ".git" / "HEAD").read_text().strip()
        if head.startswith("ref: "):
            return (root / ".git" / head[5:]).read_text().strip()[:12]
        return head[:12]
    except OSError:
        return "unknown"


@dataclass
class WorkerConfig:
    worker_id: str
    concurrency: int = 2
    scratch: Path = Path(tempfile.gettempdir()) / "stocksectors-ocr"
    max_page_attempts: int = 3        # deliveries before failed pages are returned as such
    lock_renewal_seconds: float = 3600.0
    receive_wait: float = 10.0
    extract_timeout_seconds: float = 5400.0   # one whole-report extraction at most

    @classmethod
    def from_env(cls) -> "WorkerConfig":
        return cls(worker_id=os.environ.get("OCR_WORKER_ID") or socket.gethostname(),
                   concurrency=max(1, int(os.environ.get("OCR_WORKER_CONCURRENCY", "2"))),
                   scratch=Path(os.environ.get("OCR_SCRATCH_DIR")
                                or Path(tempfile.gettempdir()) / "stocksectors-ocr"),
                   max_page_attempts=max(1, int(os.environ.get("OCR_MAX_PAGE_ATTEMPTS", "3"))),
                   extract_timeout_seconds=float(os.environ.get("OCR_EXTRACT_TIMEOUT_SECONDS",
                                                                "5400")))


def _tesseract_dir(language: str) -> str:
    from . import ocr
    for cand in (os.environ.get("TESSDATA_PREFIX"), *ocr.COMMON_TESSDATA):
        if cand and (Path(cand) / f"{language}.traineddata").exists():
            return str(cand)
    raise RuntimeError(f"Tesseract trained data for {language!r} not found "
                       "(apt-get install tesseract-ocr tesseract-ocr-eng, or set TESSDATA_PREFIX)")


def _sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def ocr_task_pages(pdf: Path, task: c.OcrTask) -> list[c.PageResult]:
    """OCR the task's pages of one PDF part (same code path as the local backend)."""
    import pymupdf
    from . import ocr
    tessdata = _tesseract_dir(task.language)
    out = []
    with pymupdf.open(str(pdf)) as doc:
        for ref in task.pages:
            try:
                if ref.local_page_index >= doc.page_count:
                    raise IndexError(f"page {ref.local_page_index} of {doc.page_count}")
                plain, ai = ocr.ocr_page(doc[ref.local_page_index], task.full, tessdata,
                                         task.language, task.dpi)
                out.append(c.PageResult(ref.local_page_index, ref.global_page_index, plain, ai))
            except Exception as e:      # recorded per page, never reported as success
                log.warning("task %s page %d failed: %s", task.task_id, ref.global_page_index + 1, e)
                out.append(c.PageResult(ref.local_page_index, ref.global_page_index, "", "",
                                        f"{type(e).__name__}: {e}"[:500]))
    return out


def run_extract_process(jobdir: Path, timeout: float) -> dict:
    """Extract the report in ``jobdir`` in a fresh Python process (remote_extract.py):
    its own config and throw-away database, so nothing leaks between jobs or threads."""
    from .remote_extract import OUTCOME_FILE
    env = dict(os.environ)
    src = str(Path(__file__).resolve().parents[1])
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    env["STOCKSECTORS_OCR_BACKEND"] = "local"
    try:
        proc = subprocess.run([sys.executable, "-m", "stocksectors.remote_extract", str(jobdir)],
                              env=env, cwd=str(jobdir), capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise ExtractJobFailed(f"extraction took longer than {timeout:.0f} s") from e
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-8:]
        raise ExtractJobFailed(f"extraction process exited with {proc.returncode}: "
                               + " | ".join(tail)[-1500:])
    try:
        return json.loads((jobdir / OUTCOME_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ExtractJobFailed(f"extraction wrote no readable outcome ({e})") from e


class Worker:
    def __init__(self, cfg: WorkerConfig, settings: settings_mod.AzureSettings,
                 blobs=None, bus=None, ocr_fn=ocr_task_pages,
                 extract_fn=run_extract_process) -> None:
        self.cfg = cfg
        self.settings = settings
        self.blobs = blobs if blobs is not None else make_blob_store(settings)
        self.bus = bus if bus is not None else make_bus(settings)
        self.ocr_fn = ocr_fn
        self.extract_fn = extract_fn
        self.build = build_id()
        self.stop = threading.Event()
        self.started = time.time()
        self.in_flight = 0
        self.done = 0
        self.last_success: str | None = None
        self._lock = threading.Lock()

    # ---------------------------------------------------------------- messages
    def _notify(self, task: c.OcrTask, kind: str, msg: Message, status: str = "",
                result_blob: str = "", error: str | None = None) -> None:
        n = c.Notification(kind=kind, task_id=task.task_id, idempotency_key=task.idempotency_key,
                           worker_id=self.cfg.worker_id, status=status, result_blob=result_blob,
                           delivery_count=msg.delivery_count, worker_build=self.build, error=error)
        self.bus.send(self.settings.ocr_results_queue, n.to_json(),
                      message_id=f"{task.task_id}-{kind}-{msg.delivery_count}")

    def _existing_result(self, container: str, name: str, task: c.OcrTask) -> c.OcrResult | None:
        try:
            if not self.blobs.exists(container, name):
                return None
            result = c.OcrResult.from_json(self.blobs.download_bytes(container, name))
        except (BlobNotFound, c.ContractError):
            return None
        return result if not result.mismatches(task) else None

    def handle(self, msg: Message) -> str:
        """Process one task message and settle it. Returns what happened (for logs/tests)."""
        try:
            task = c.OcrTask.from_json(msg.body)
            src_container, src_name = c.split_blob_ref(task.source_blob)
            if src_container != self.settings.reports_container:
                raise c.ContractError(f"source blob {task.source_blob} is outside "
                                      f"{self.settings.reports_container}")
        except c.ContractError as e:
            log.error("invalid task message %s: %s", msg.message_id, e)
            self.bus.dead_letter(msg, "invalid_task", str(e))
            return "dead_lettered"
        res_container = self.settings.ocr_results_container
        res_name = c.result_blob_name(task.symbol, task.fiscal_year, task.report_fingerprint,
                                      task.part_index, task.task_id)
        ref = c.blob_ref(res_container, res_name)

        # 3. already done (duplicate delivery, or the notification failed last time)
        existing = self._existing_result(res_container, res_name, task)
        if existing is not None:
            self._notify(task, "result", msg, existing.status, ref)
            self.bus.complete(msg)
            return "duplicate"

        with contextlib.suppress(Exception):      # progress only; the result is what counts
            self._notify(task, "started", msg)
        self.cfg.scratch.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="task-", dir=str(self.cfg.scratch)))
        started = c.utc_now()
        lock_for = self.cfg.lock_renewal_seconds
        if task.mode == c.EXTRACT:      # may wait for the extraction slot, then run long
            lock_for = max(lock_for, 2 * self.cfg.extract_timeout_seconds + 600)
        try:
            with self.bus.keep_lock(msg, lock_for):
                result = c.OcrResult(
                    task_id=task.task_id, idempotency_key=task.idempotency_key,
                    symbol=task.symbol, fiscal_year=task.fiscal_year,
                    report_fingerprint=task.report_fingerprint,
                    source_sha256=task.source_sha256, part_index=task.part_index,
                    mode=task.mode, language=task.language, dpi=task.dpi,
                    ocr_profile_version=task.ocr_profile_version,
                    worker_id=self.cfg.worker_id, worker_build=self.build,
                    status="completed", started_at=started)
                if task.mode == c.EXTRACT:
                    try:
                        self._extract(task, workdir, result)
                    except ExtractJobFailed as e:
                        if msg.delivery_count < self.cfg.max_page_attempts:
                            log.warning("task %s: %s; retrying (delivery %d)", task.task_id, e,
                                        msg.delivery_count)
                            self.bus.abandon(msg)
                            return "retry_extract"
                        result.status, result.error = "failed", str(e)[:2000]
                        log.error("task %s: %s", task.task_id, result.error)
                    result.completed_at = c.utc_now()
                    self.blobs.upload_bytes(res_container, res_name,
                                            result.to_json().encode("utf-8"), overwrite=True)
                    self._notify(task, "result", msg, result.status, ref, result.error)
                    self.bus.complete(msg)
                    return result.status
                pdf = workdir / "part.pdf"
                self.blobs.download_to(src_container, src_name, pdf)          # 4
                actual = _sha256(pdf)                                         # 5
                if actual != task.source_sha256:
                    result.status = "failed"
                    result.error = (f"source checksum mismatch: blob has {actual}, task "
                                    f"expects {task.source_sha256}")
                    log.error("task %s: %s", task.task_id, result.error)
                else:
                    result.pages = self.ocr_fn(pdf, task)                     # 6-8
                    bad = [p for p in result.pages if p.error]
                    if bad and msg.delivery_count < self.cfg.max_page_attempts:  # 9
                        log.warning("task %s: %d page(s) failed, retrying (delivery %d)",
                                    task.task_id, len(bad), msg.delivery_count)
                        self.bus.abandon(msg)
                        return "retry_pages"
                    if bad:
                        result.status = "partial"
                result.completed_at = c.utc_now()
                self.blobs.upload_bytes(res_container, res_name,                  # 10
                                        result.to_json().encode("utf-8"), overwrite=True)
                self._notify(task, "result", msg, result.status, ref, result.error)  # 11
                self.bus.complete(msg)                                        # 12
                return result.status
        except LockLost:
            log.warning("task %s: lock lost; another worker will take it", task.task_id)
            return "lock_lost"
        except Exception as e:          # storage / queue trouble: let it be delivered again
            log.exception("task %s failed: %s", task.task_id, e)
            with contextlib.suppress(Exception):
                self.bus.abandon(msg)
            return "abandoned"
        finally:
            shutil.rmtree(workdir, ignore_errors=True)                        # 13

    def _extract(self, task: c.OcrTask, workdir: Path, result: c.OcrResult) -> None:
        """Whole-report extraction: download and check every part, run the extraction
        process, put its outcome in ``result``. A changed file is a failed result (never
        retried); a crashed or timed-out process raises ExtractJobFailed."""
        job = task.job or {}
        folder = workdir / "data" / task.symbol
        folder.mkdir(parents=True)
        for p in job["parts"]:
            container, name = c.split_blob_ref(p["blob"])
            if container != self.settings.reports_container:
                result.status, result.error = "failed", f"part blob {p['blob']} is outside " \
                                                        f"{self.settings.reports_container}"
                return
            dest = folder / p["name"]
            self.blobs.download_to(container, name, dest)
            actual = _sha256(dest)
            if actual != p["sha256"]:
                result.status = "failed"
                result.error = (f"source checksum mismatch: {p['name']} blob has {actual}, "
                                f"task expects {p['sha256']}")
                log.error("task %s: %s", task.task_id, result.error)
                return
        cache = job.get("cache")
        if cache:                     # saves OCR work; without it the pages are read again
            dest = folder / f"ocr_{task.fiscal_year}.json"
            try:
                container, name = c.split_blob_ref(cache["blob"])
                self.blobs.download_to(container, name, dest)
                if _sha256(dest) != cache["sha256"]:
                    dest.unlink()
            except Exception as e:
                log.info("task %s: OCR cache not used (%s)", task.task_id, e)
                with contextlib.suppress(OSError):
                    dest.unlink()
        ocr_on = bool((job.get("config") or {}).get("ocr", {}).get("enabled", True))
        try:
            tessdata = _tesseract_dir(task.language) if ocr_on else ""
        except RuntimeError as e:
            raise ExtractJobFailed(str(e)) from e
        run = dict(job, tessdata=tessdata, ocr_processes=int(
            os.environ.get("OCR_EXTRACT_PROCESSES") or os.cpu_count() or 1))
        from .remote_extract import JOB_FILE
        (workdir / JOB_FILE).write_text(json.dumps(run), encoding="utf-8")
        with EXTRACT_SLOTS:
            outcome = self.extract_fn(workdir, self.cfg.extract_timeout_seconds)
        try:
            c._check_outcome(outcome, "extraction outcome")
        except c.ContractError as e:
            raise ExtractJobFailed(str(e)) from e
        result.outcome = outcome

    # ---------------------------------------------------------------- loop
    def heartbeat(self, status: str = "running") -> None:
        free = shutil.disk_usage(self.cfg.scratch).free if self.cfg.scratch.exists() else None
        hb = {"worker_id": self.cfg.worker_id, "ts": c.utc_now(), "status": status,
              "build": self.build, "uptime_seconds": round(time.time() - self.started),
              "in_flight": self.in_flight, "tasks_done": self.done,
              "last_success": self.last_success, "concurrency": self.cfg.concurrency,
              "scratch_free_bytes": free, "host": platform.node(),
              "tesseract": _tesseract_version(), "pymupdf": _pymupdf_version()}
        self.blobs.upload_bytes(self.settings.ocr_results_container,
                                f"_heartbeats/{self.cfg.worker_id}.json",
                                json.dumps(hb).encode(), overwrite=True)

    def _loop(self, once: bool) -> None:
        while not self.stop.is_set():
            try:
                msgs = self.bus.receive(self.settings.ocr_tasks_queue, max_count=1,
                                        max_wait=0.5 if once else self.cfg.receive_wait)
            except Exception as e:
                log.warning("receive failed: %s", e)
                if once:
                    return
                self.stop.wait(10)
                continue
            if not msgs:
                if once:
                    return
                continue
            for m in msgs:
                with self._lock:
                    self.in_flight += 1
                try:
                    outcome = self.handle(m)
                    log.info("message %s: %s", m.message_id, outcome)
                    if outcome in ("completed", "partial", "duplicate", "failed"):
                        with self._lock:
                            self.done += 1
                            self.last_success = c.utc_now()
                finally:
                    with self._lock:
                        self.in_flight -= 1

    def run(self, once: bool = False) -> None:
        self.cfg.scratch.mkdir(parents=True, exist_ok=True)
        for old in self.cfg.scratch.glob("task-*"):        # left by a crash
            shutil.rmtree(old, ignore_errors=True)
        hb_stop = threading.Event()

        def beat() -> None:
            while not hb_stop.is_set():
                with contextlib.suppress(Exception):
                    self.heartbeat()
                hb_stop.wait(HEARTBEAT_SECONDS)

        hb = threading.Thread(target=beat, name="heartbeat", daemon=True)
        hb.start()
        threads = [threading.Thread(target=self._loop, args=(once,), name=f"ocr-{i}")
                   for i in range(self.cfg.concurrency)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        hb_stop.set()
        with contextlib.suppress(Exception):
            self.heartbeat("stopped")


def _tesseract_version() -> str:
    exe = shutil.which("tesseract")
    if not exe:
        return "not found"
    import subprocess
    try:
        out = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=10)
        return (out.stdout or out.stderr).splitlines()[0].strip()
    except Exception:
        return "unknown"


def _pymupdf_version() -> str:
    try:
        import pymupdf
        return str(pymupdf.VersionBind)
    except Exception:
        return "unknown"


def health(settings: settings_mod.AzureSettings, cfg: WorkerConfig) -> int:
    """Readiness check: prints one line per check; exit code 0 when all pass."""
    ok = True

    def check(name, fn):
        nonlocal ok
        try:
            print(f"OK   {name}: {fn()}")
        except Exception as e:
            ok = False
            print(f"FAIL {name}: {type(e).__name__}: {e}")

    check("settings", lambda: settings.problem() or "complete")
    check("tesseract", _tesseract_version)
    check("eng trained data", lambda: _tesseract_dir("eng"))
    check("pymupdf", _pymupdf_version)
    check("scratch", lambda: (cfg.scratch.mkdir(parents=True, exist_ok=True),
                              f"{shutil.disk_usage(cfg.scratch).free // 2**20} MiB free")[1])
    blobs = make_blob_store(settings)
    check("blob read (annual-reports list)",
          lambda: f"{len(blobs.list_names(settings.reports_container, '_none_'))} probe ok")
    check("blob write (heartbeat)", lambda: (Worker(cfg, settings, blobs=blobs,
                                                    bus=make_bus(settings)).heartbeat("health"),
                                             "written")[1])
    check("service bus (peek-lock receive, nothing settled)",
          lambda: _probe_bus(settings))
    return 0 if ok else 1


def _probe_bus(settings) -> str:
    bus = make_bus(settings)
    try:
        msgs = bus.receive(settings.ocr_tasks_queue, max_count=1, max_wait=2)
        for m in msgs:           # not ours to handle now: give it straight back
            bus.abandon(m)
        return f"receive ok ({len(msgs)} message(s) peeked and released)"
    finally:
        bus.close()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--once", action="store_true", help="handle queued tasks, then exit")
    ap.add_argument("--health", action="store_true", help="check access and tools, then exit")
    ap.add_argument("--emulator", help="folder emulating Blob Storage + Service Bus (dev)")
    args = ap.parse_args(argv)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")
    settings_mod.quiet_azure_logs()
    if args.emulator:
        os.environ["STOCKSECTORS_AZURE_EMULATOR_DIR"] = args.emulator
    settings = settings_mod.from_env()
    cfg = WorkerConfig.from_env()
    if args.health:
        return health(settings, cfg)
    problem = settings.problem()
    if problem:
        log.error("worker not configured: %s", problem)
        return 2
    worker = Worker(cfg, settings)

    def on_signal(signum, _frame):
        log.info("signal %s: finishing current tasks, taking no new ones", signum)
        worker.stop.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    log.info("OCR worker %s (build %s) starting: %d concurrent task(s)", cfg.worker_id,
             worker.build, cfg.concurrency)
    worker.run(once=args.once)
    log.info("OCR worker %s stopped", cfg.worker_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
