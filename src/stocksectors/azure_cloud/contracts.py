"""Versioned documents exchanged with the OCR workers (schema_version 1).

- :class:`OcrTask`       Service Bus ``ocr-tasks`` message body (a reference, never PDF bytes)
- :class:`OcrResult`     JSON written by the worker to Blob Storage ``ocr-results``

Mode ``extract`` is a whole-report job (remote_extract.py): the worker downloads every PDF
part, runs the checks, OCR and page selection, and returns the outcome and the files it
wrote (pages_<FY>.txt, selection_<FY>.csv, ocr_<FY>.json ...) in ``OcrResult.outcome``.
Its task has no page list; ``job`` lists the parts and the report's context.
- :class:`Notification`  Service Bus ``ocr-results`` message body (a reference, never text)

Page indexes are explicit: ``part_index`` (0-based position in report_parts()),
``local_page_index`` (0-based within that PDF part) and ``global_page_index`` (0-based over
all parts, the index used by the OCR cache and the page-text lists). Plain Python, no
Azure SDK: imported by the coordinator, the workers and the tests.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

SCHEMA_VERSION = 1
MODES = ("full_page", "pictures", "extract")
EXTRACT = "extract"
RESULT_STATUSES = ("completed", "partial", "failed")
NOTIFICATION_KINDS = ("started", "result")
_SHA = re.compile(r"[0-9a-f]{64}")
_SYMBOL = re.compile(r"[A-Z0-9&_.-]{1,30}")
_FY = re.compile(r"FY\d{2}")


class ContractError(ValueError):
    """A task, result or notification document is malformed or of another version."""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class PageRef:
    local_page_index: int
    global_page_index: int


# left out of an extract job's identity: the OCR cache sent along to save work, and the
# app build that planned it (an update of the VMs must not send every queued or finished
# report to the workers again; re-extract a report by hand to use newer code)
JOB_NOT_IDENTITY = ("cache", "build")


def job_digest(job: dict | None) -> str:
    """sha256 of an extract job's inputs (without JOB_NOT_IDENTITY)."""
    if not job:
        return ""
    ident = {k: v for k, v in job.items() if k not in JOB_NOT_IDENTITY}
    return hashlib.sha256(json.dumps(ident, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def idempotency_key(*, source_sha256: str, report_fingerprint: str, part_index: int,
                    pages: list[PageRef], mode: str, dpi: int, language: str,
                    profile: str, job: dict | None = None) -> str:
    """Deterministic identity of one unit of OCR work: same inputs -> same key."""
    ident = {"source_sha256": source_sha256, "report_fingerprint": report_fingerprint,
             "part_index": int(part_index), "mode": mode, "dpi": int(dpi), "language": language,
             "ocr_profile_version": str(profile),
             "pages": sorted([int(p.local_page_index), int(p.global_page_index)] for p in pages)}
    if job:
        ident["job"] = job_digest(job)
    return hashlib.sha256(json.dumps(ident, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def blob_ref(container: str, name: str) -> str:
    return f"{container}/{name}"


def split_blob_ref(ref: str) -> tuple[str, str]:
    """'container/path/name' -> ('container', 'path/name')."""
    container, _, name = (ref or "").partition("/")
    if not container or not name or ".." in name.split("/"):
        raise ContractError(f"bad blob reference {ref!r}")
    return container, name


def source_blob_name(symbol: str, fy: str, fingerprint: str, part_index: int) -> str:
    return f"{symbol}/{fy}/{fingerprint}/part-{part_index:03d}.pdf"


def result_blob_name(symbol: str, fy: str, fingerprint: str, part_index: int,
                     task_id: str) -> str:
    return f"{symbol}/{fy}/{fingerprint}/part-{part_index:03d}/{task_id}.json"


# ------------------------------------------------------------------ helpers
def _need(d: dict, key: str, kind: type | tuple, what: str) -> Any:
    if key not in d:
        raise ContractError(f"{what}: missing {key}")
    v = d[key]
    kinds = kind if isinstance(kind, tuple) else (kind,)
    if isinstance(v, bool) and bool not in kinds:   # JSON true is not a page index
        raise ContractError(f"{what}: {key} has the wrong type (bool)")
    if not isinstance(v, kinds):
        raise ContractError(f"{what}: {key} has the wrong type ({type(v).__name__})")
    return v


def _check_version(d: Any, what: str) -> dict:
    if not isinstance(d, dict):
        raise ContractError(f"{what}: not a JSON object")
    v = d.get("schema_version")
    if v != SCHEMA_VERSION:
        raise ContractError(f"{what}: unsupported schema_version {v!r} (this build reads "
                            f"{SCHEMA_VERSION})")
    return d


def _loads(text: str | bytes, what: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError) as e:
        raise ContractError(f"{what}: not JSON ({e})") from e


def _pages(raw: Any, what: str) -> list[PageRef]:
    if not isinstance(raw, list) or not raw:
        raise ContractError(f"{what}: pages must be a non-empty list")
    out, seen = [], set()
    for p in raw:
        if not isinstance(p, dict):
            raise ContractError(f"{what}: a page is not an object")
        loc = _need(p, "local_page_index", int, what)
        glob = _need(p, "global_page_index", int, what)
        if loc < 0 or glob < 0 or glob < loc:
            raise ContractError(f"{what}: bad page index {loc}/{glob}")
        if glob in seen:
            raise ContractError(f"{what}: page {glob} listed twice")
        seen.add(glob)
        out.append(PageRef(loc, glob))
    return out


# ------------------------------------------------------------------ task
@dataclass
class OcrTask:
    task_id: str
    idempotency_key: str
    symbol: str
    fiscal_year: str
    report_fingerprint: str
    source_sha256: str
    source_blob: str
    part_index: int
    mode: str
    language: str
    dpi: int
    pages: list[PageRef]
    ocr_profile_version: str
    created_at: str = field(default_factory=utc_now)
    job: dict | None = None           # mode extract only: parts and report context
    schema_version: int = SCHEMA_VERSION

    @property
    def report_key(self) -> str:
        return f"{self.symbol}:{self.fiscal_year}"

    @property
    def full(self) -> bool:
        return self.mode == "full_page"

    def expected_key(self) -> str:
        return idempotency_key(source_sha256=self.source_sha256,
                               report_fingerprint=self.report_fingerprint,
                               part_index=self.part_index, pages=self.pages, mode=self.mode,
                               dpi=self.dpi, language=self.language,
                               profile=self.ocr_profile_version,
                               job=self.job if self.mode == EXTRACT else None)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["report_key"] = self.report_key
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"))

    @classmethod
    def from_dict(cls, d: Any) -> "OcrTask":
        what = "OCR task"
        d = _check_version(d, what)
        extract = d.get("mode") == EXTRACT
        job = d.get("job")
        if extract and not isinstance(job, dict):
            raise ContractError(f"{what}: an extract task needs a job object")
        task = cls(
            task_id=_need(d, "task_id", str, what),
            idempotency_key=_need(d, "idempotency_key", str, what),
            symbol=_need(d, "symbol", str, what),
            fiscal_year=_need(d, "fiscal_year", str, what),
            report_fingerprint=_need(d, "report_fingerprint", str, what),
            source_sha256=_need(d, "source_sha256", str, what),
            source_blob=_need(d, "source_blob", str, what),
            part_index=_need(d, "part_index", int, what),
            mode=_need(d, "mode", str, what),
            language=_need(d, "language", str, what),
            dpi=_need(d, "dpi", int, what),
            pages=[] if extract else _pages(d.get("pages"), what),
            ocr_profile_version=str(_need(d, "ocr_profile_version", (str, int), what)),
            created_at=str(d.get("created_at") or ""),
            job=job if extract else None,
        )
        task.validate()
        return task

    @classmethod
    def from_json(cls, text: str | bytes) -> "OcrTask":
        return cls.from_dict(_loads(text, "OCR task"))

    def validate(self) -> None:
        what = "OCR task"
        if not _SYMBOL.fullmatch(self.symbol) or not _FY.fullmatch(self.fiscal_year):
            raise ContractError(f"{what}: bad symbol / fiscal_year {self.symbol} {self.fiscal_year}")
        for name in ("source_sha256", "report_fingerprint", "idempotency_key"):
            if not _SHA.fullmatch(getattr(self, name)):
                raise ContractError(f"{what}: {name} is not a sha256 hex digest")
        if self.mode not in MODES:
            raise ContractError(f"{what}: mode must be one of {MODES}")
        if self.part_index < 0 or not (50 <= self.dpi <= 1200):
            raise ContractError(f"{what}: bad part_index or dpi")
        if not re.fullmatch(r"[a-z_+]{3,40}", self.language):
            raise ContractError(f"{what}: bad language {self.language!r}")
        split_blob_ref(self.source_blob)
        if self.mode == EXTRACT:
            _check_job(self.job, what)
        if self.idempotency_key != self.expected_key():
            raise ContractError(f"{what}: idempotency_key does not match the task's inputs")


_PART_NAME = re.compile(r"[A-Za-z0-9 _().&-]{1,150}\.pdf", re.IGNORECASE)


def _check_job(job: Any, what: str) -> None:
    """An extract job: its parts (file name, SHA-256, blob) and the report context."""
    if not isinstance(job, dict):
        raise ContractError(f"{what}: an extract task needs a job object")
    parts = job.get("parts")
    if not isinstance(parts, list) or not parts:
        raise ContractError(f"{what}: job.parts must be a non-empty list")
    for i, p in enumerate(parts):
        if not isinstance(p, dict) or p.get("part_index") != i:
            raise ContractError(f"{what}: job.parts[{i}] is not part {i}")
        if not _SHA.fullmatch(str(p.get("sha256") or "")):
            raise ContractError(f"{what}: job.parts[{i}].sha256 is not a sha256 hex digest")
        if not _PART_NAME.fullmatch(str(p.get("name") or "")):
            raise ContractError(f"{what}: job.parts[{i}].name is not a plain PDF file name")
        split_blob_ref(str(p.get("blob") or ""))
    cache = job.get("cache")
    if cache is not None and (not isinstance(cache, dict) or not _SHA.fullmatch(
            str(cache.get("sha256") or ""))):
        raise ContractError(f"{what}: job.cache is malformed")
    if cache is not None:
        split_blob_ref(str(cache.get("blob") or ""))
    for key in ("company", "config"):
        if not isinstance(job.get(key), dict):
            raise ContractError(f"{what}: job.{key} must be an object")


# ------------------------------------------------------------------ result
@dataclass
class PageResult:
    local_page_index: int
    global_page_index: int
    plain: str = ""
    ai: str = ""
    error: str | None = None


@dataclass
class OcrResult:
    task_id: str
    idempotency_key: str
    symbol: str
    fiscal_year: str
    report_fingerprint: str
    source_sha256: str
    part_index: int
    mode: str
    language: str
    dpi: int
    ocr_profile_version: str
    worker_id: str
    status: str                       # completed | partial (some pages failed) | failed
    pages: list[PageResult] = field(default_factory=list)
    error: str | None = None          # task-level failure (e.g. source checksum mismatch)
    worker_build: str = ""
    started_at: str = ""
    completed_at: str = ""
    outcome: dict | None = None       # mode extract: what the checks and extraction gave
    schema_version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False)

    @classmethod
    def from_json(cls, text: str | bytes) -> "OcrResult":
        what = "OCR result"
        d = _check_version(_loads(text, what), what)
        status = _need(d, "status", str, what)
        if status not in RESULT_STATUSES:
            raise ContractError(f"{what}: status must be one of {RESULT_STATUSES}")
        raw_pages = d.get("pages") or []
        if not isinstance(raw_pages, list):
            raise ContractError(f"{what}: pages must be a list")
        pages = []
        for p in raw_pages:
            if not isinstance(p, dict):
                raise ContractError(f"{what}: a page is not an object")
            ref = _pages([p], what)[0]
            plain, ai, err = p.get("plain", ""), p.get("ai", ""), p.get("error")
            if not isinstance(plain, str) or not isinstance(ai, str) or \
                    (err is not None and not isinstance(err, str)):
                raise ContractError(f"{what}: page text / error has the wrong type")
            pages.append(PageResult(ref.local_page_index, ref.global_page_index, plain, ai, err))
        extract = d.get("mode") == EXTRACT
        outcome = d.get("outcome")
        if extract:
            if status != "failed" and not isinstance(outcome, dict):
                raise ContractError(f"{what}: a {status} extract result has no outcome")
            if isinstance(outcome, dict):
                _check_outcome(outcome, what)
        elif status != "failed" and not pages:
            raise ContractError(f"{what}: a {status} result has no pages")
        return cls(
            task_id=_need(d, "task_id", str, what),
            idempotency_key=_need(d, "idempotency_key", str, what),
            symbol=_need(d, "symbol", str, what),
            fiscal_year=_need(d, "fiscal_year", str, what),
            report_fingerprint=_need(d, "report_fingerprint", str, what),
            source_sha256=_need(d, "source_sha256", str, what),
            part_index=_need(d, "part_index", int, what),
            mode=_need(d, "mode", str, what),
            language=_need(d, "language", str, what),
            dpi=_need(d, "dpi", int, what),
            ocr_profile_version=str(_need(d, "ocr_profile_version", (str, int), what)),
            worker_id=_need(d, "worker_id", str, what),
            status=status, pages=pages, error=d.get("error"),
            worker_build=str(d.get("worker_build") or ""),
            started_at=str(d.get("started_at") or ""),
            completed_at=str(d.get("completed_at") or ""),
            outcome=outcome if extract and isinstance(outcome, dict) else None)

    def mismatches(self, task: OcrTask) -> list[str]:
        """Why this result cannot be merged for ``task`` (empty: it can). A result of
        another PDF revision, OCR setting or page set is stale and is never merged."""
        out = []
        for name in ("task_id", "idempotency_key", "symbol", "fiscal_year", "report_fingerprint",
                     "source_sha256", "part_index", "mode", "language", "dpi",
                     "ocr_profile_version"):
            if str(getattr(self, name)) != str(getattr(task, name)):
                out.append(f"{name} {getattr(self, name)!r} != task {getattr(task, name)!r}")
        if self.status != "failed" and self.mode != EXTRACT:
            want = {(p.local_page_index, p.global_page_index) for p in task.pages}
            got = {(p.local_page_index, p.global_page_index) for p in self.pages}
            if want != got:
                out.append(f"pages {sorted(got)} != task {sorted(want)}")
        return out


OUTCOME_KINDS = ("validate_failed", "extract_error", "stage")
_FILE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,120}")


def _check_outcome(o: dict, what: str) -> None:
    """The outcome of an extract job (applied by the database VM, so checked strictly)."""
    kind = o.get("kind")
    if kind not in OUTCOME_KINDS:
        raise ContractError(f"{what}: outcome.kind must be one of {OUTCOME_KINDS}")
    need = {"validate_failed": ("code", "detail"), "extract_error": ("message",),
            "stage": ("stage",)}[kind]
    for key in need:
        if not isinstance(o.get(key), str) or not o[key]:
            raise ContractError(f"{what}: outcome.{key} is missing")
    row = o.get("stage_row")
    if row is not None and (not isinstance(row, dict) or not isinstance(row.get("stage"), str)):
        raise ContractError(f"{what}: outcome.stage_row is malformed")
    files = o.get("files") or {}
    if not isinstance(files, dict):
        raise ContractError(f"{what}: outcome.files must be an object")
    for name, text in files.items():
        if not _FILE_NAME.fullmatch(name) or name.lower().endswith(".pdf") or \
                name.startswith(".") or not isinstance(text, str):
            raise ContractError(f"{what}: outcome file {name!r} is not allowed")


# ------------------------------------------------------------------ notification
@dataclass
class Notification:
    kind: str                       # started (a worker took the task) | result (blob written)
    task_id: str
    idempotency_key: str
    worker_id: str
    status: str = ""                # result: completed | partial | failed
    result_blob: str = ""
    delivery_count: int = 0
    worker_build: str = ""
    error: str | None = None
    schema_version: int = SCHEMA_VERSION

    def to_json(self) -> str:
        return json.dumps(asdict(self), separators=(",", ":"))

    @classmethod
    def from_json(cls, text: str | bytes) -> "Notification":
        what = "OCR notification"
        d = _check_version(_loads(text, what), what)
        kind = _need(d, "kind", str, what)
        if kind not in NOTIFICATION_KINDS:
            raise ContractError(f"{what}: kind must be one of {NOTIFICATION_KINDS}")
        n = cls(kind=kind, task_id=_need(d, "task_id", str, what),
                idempotency_key=_need(d, "idempotency_key", str, what),
                worker_id=str(d.get("worker_id") or ""), status=str(d.get("status") or ""),
                result_blob=str(d.get("result_blob") or ""),
                delivery_count=int(d.get("delivery_count") or 0),
                worker_build=str(d.get("worker_build") or ""), error=d.get("error"))
        if kind == "result":
            if n.status not in RESULT_STATUSES:
                raise ContractError(f"{what}: status must be one of {RESULT_STATUSES}")
            split_blob_ref(n.result_blob)
        return n
