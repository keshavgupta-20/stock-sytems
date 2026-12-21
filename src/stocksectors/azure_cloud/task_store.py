"""Where the OCR leader reads and writes task state.

The ``ocr_tasks`` table lives in SQLite on the database VM. The queue side of the
coordinator (publish tasks, apply result notifications, dead-letter reconciliation,
republishing) only needs a handful of operations on it, defined here twice:

- ``LocalTaskStore``: SQLite directly (role ``single``, the tests, the database VM itself);
- ``HttpTaskStore``: the database VM's internal API (role ``leader``; api/internal.py).
  The leader VM has no database and no report files: it gets a PDF part through the API
  and uploads it to Blob Storage.

An extract task (mode ``extract``) has several parts: the row passed to ``part_ok`` /
``open_part`` then carries ``part`` (the part index) with that part's ``part_index``,
``source_sha256`` and ``source_blob``. ``open_cache`` gives the OCR cache it sends along.

Rows are plain dicts with every ``ocr_tasks`` column plus ``symbol``.
"""
from __future__ import annotations

import contextlib
import json
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Iterator

from .. import db
from ..config import get_config

# columns the leader may change; everything else is fixed when the task is planned
UPDATABLE = ("status", "attempt_count", "worker_id", "worker_build", "started_at",
             "completed_at", "result_blob", "last_error", "published_at")
STATUSES = ("pending", "published", "processing", "retrying", "completed", "dead_letter",
            "cancelled")
ROW_SQL = ("SELECT t.*, co.symbol FROM ocr_tasks t JOIN companies co ON co.id = t.company_id ")


class StoreUnavailable(RuntimeError):
    """The database VM could not be reached (the leader retries on its next round)."""


def _ts(text: str | None) -> float | None:
    from datetime import datetime
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def check_update(cols: dict) -> dict:
    bad = set(cols) - set(UPDATABLE)
    if bad:
        raise ValueError(f"ocr_tasks columns that cannot be changed: {', '.join(sorted(bad))}")
    if "status" in cols and cols["status"] not in STATUSES:
        raise ValueError(f"unknown task status {cols['status']!r}")
    return cols


class LocalTaskStore:
    """ocr_tasks in the local SQLite database (config db_path)."""

    @staticmethod
    def _conn():
        return db.connect(get_config().db_path, check_same_thread=False)

    def due(self, republish_after_seconds: float, limit: int = 500) -> list[dict]:
        """Tasks to publish: pending ones, and active ones quiet for longer than
        republish_after_seconds (message lost or expired)."""
        cutoff = time.time() - float(republish_after_seconds)
        conn = self._conn()
        try:
            rows = conn.execute(
                ROW_SQL + "WHERE t.status IN ('pending', 'published', 'processing', 'retrying') "
                "ORDER BY t.created_at LIMIT ?", (int(limit),)).fetchall()
        finally:
            conn.close()
        return [dict(r) for r in rows
                if r["status"] == "pending" or (_ts(r["updated_at"]) or 0) < cutoff]

    def get(self, task_id: str) -> dict | None:
        conn = self._conn()
        try:
            row = conn.execute(ROW_SQL + "WHERE t.task_id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    def update(self, task_id: str, **cols) -> None:
        cols = dict(check_update(cols))
        cols["updated_at"] = db.now()
        conn = self._conn()
        try:
            conn.execute(f"UPDATE ocr_tasks SET {', '.join(f'{k} = ?' for k in cols)} "
                         f"WHERE task_id = ?", (*cols.values(), task_id))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def part_path(row: dict, paths: list[Path] | None = None) -> Path | None:
        """The report's PDF part of this task, if it still has the task's SHA-256."""
        from .. import extract, ocr
        parts = paths or extract.report_parts(get_config().paths.data / row["symbol"],
                                              row["fiscal_year"])
        if row["part_index"] >= len(parts):
            return None
        p = Path(parts[row["part_index"]])
        return p if p.exists() and ocr.file_sha256(p) == row["source_sha256"] else None

    def part_ok(self, row: dict, paths: list[Path] | None = None) -> bool:
        return self.part_path(row, paths) is not None

    @contextlib.contextmanager
    def open_part(self, row: dict, paths: list[Path] | None = None) -> Iterator[Path | None]:
        yield self.part_path(row, paths)

    @staticmethod
    def extract_part_row(row: dict, part: int) -> dict | None:
        """``row`` as the row of one PDF part of its extract job (None: no such part)."""
        if row.get("mode") != "extract" or not row.get("job_json"):
            return None
        parts = json.loads(row["job_json"]).get("parts") or []
        if not 0 <= part < len(parts):
            return None
        p = parts[part]
        return dict(row, part_index=p["part_index"], source_sha256=p["sha256"],
                    source_blob=p["blob"], part=part)

    @staticmethod
    def cache_path(row: dict) -> Path | None:
        """The report's OCR cache an extract job sends along, if it is still the same."""
        from .. import ocr
        if row.get("mode") != "extract" or not row.get("job_json"):
            return None
        cache = json.loads(row["job_json"]).get("cache")
        if not cache:
            return None
        path = ocr.cache_file(row["symbol"], row["fiscal_year"])
        return path if path.exists() and ocr.file_sha256(path) == cache["sha256"] else None

    @contextlib.contextmanager
    def open_cache(self, row: dict) -> Iterator[Path | None]:
        yield self.cache_path(row)


# (method, url, json body or None) -> (HTTP status, response bytes)
Transport = Callable[[str, str, dict | None], tuple[int, bytes]]


def urllib_transport(timeout: float = 30.0) -> Transport:
    def send(method: str, url: str, body: dict | None) -> tuple[int, bytes]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "Content-Type": "application/json", "X-Requested-With": "stocksectors"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise StoreUnavailable(f"database VM not reachable at {url}: {e}") from e
    return send


class HttpTaskStore:
    """ocr_tasks through the database VM's internal API (the leader VM)."""

    def __init__(self, base_url: str, transport: Transport | None = None) -> None:
        self.base = base_url.rstrip("/") + "/internal/ocr"
        self.send = transport or urllib_transport()

    def _call(self, method: str, path: str, body: dict | None = None,
              ok: tuple[int, ...] = (200,)) -> tuple[int, bytes]:
        status, data = self.send(method, self.base + path, body)
        if status not in ok:
            detail = data[:300].decode("utf-8", "replace")
            raise StoreUnavailable(f"database VM answered {status} to {method} {path}: {detail}")
        return status, data

    def ping(self) -> dict:
        return json.loads(self._call("GET", "/ping")[1])

    def due(self, republish_after_seconds: float, limit: int = 500) -> list[dict]:
        q = urllib.parse.urlencode({"republish_after": republish_after_seconds, "limit": limit})
        return json.loads(self._call("GET", f"/due?{q}")[1])

    def get(self, task_id: str) -> dict | None:
        status, data = self._call("GET", f"/tasks/{urllib.parse.quote(task_id)}", ok=(200, 410))
        return None if status == 410 else json.loads(data)

    def update(self, task_id: str, **cols) -> None:
        self._call("POST", f"/tasks/{urllib.parse.quote(task_id)}", check_update(dict(cols)))

    @staticmethod
    def _part_url(row: dict, check: bool = False, which: str | None = None) -> str:
        q = {}
        if which is not None:
            q["part"] = which
        elif row.get("part") is not None:
            q["part"] = str(int(row["part"]))
        if check:
            q["check"] = "1"
        url = f"/tasks/{urllib.parse.quote(row['task_id'])}/part"
        return url + (f"?{urllib.parse.urlencode(q)}" if q else "")

    def part_ok(self, row: dict, paths=None) -> bool:
        status, _ = self._call("GET", self._part_url(row, check=True), ok=(204, 410))
        return status == 204

    @contextlib.contextmanager
    def _download(self, url: str, filename: str) -> Iterator[Path | None]:
        status, data = self._call("GET", url, ok=(200, 410))
        if status == 410:
            yield None
            return
        with tempfile.TemporaryDirectory(prefix="ocr-part-") as tmp:
            path = Path(tmp) / filename
            path.write_bytes(data)
            yield path

    @contextlib.contextmanager
    def open_part(self, row: dict, paths=None) -> Iterator[Path | None]:
        """Download the PDF part to a temporary file (None: it changed or is gone)."""
        with self._download(self._part_url(row), "part.pdf") as path:
            yield path

    @contextlib.contextmanager
    def open_cache(self, row: dict) -> Iterator[Path | None]:
        """Download the OCR cache an extract job sends along (None: changed or gone)."""
        with self._download(self._part_url(row, which="cache"), "ocr-cache.json") as path:
            yield path

    def report_leader(self, state: dict) -> None:
        self._call("POST", "/leader", state)
