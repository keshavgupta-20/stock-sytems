"""One check for every downloaded annual report, whether it came from NSE or Screener.

`report_file_problem(path, expected_bytes)` is used by both downloaders
(download.py for NSE, screener_reports.py for Screener links) so a file is accepted on the same
rules wherever it came from:

- not empty, and the size equals the server's Content-Length when it gave one;
- it starts with ``%PDF-`` (a PDF) or ``PK`` (a ZIP); an HTML page is a failure;
- a PDF has its end marker ``%%EOF`` in the last 64 KB (a cut-off file does not) and
  opens with at least one page;
- a ZIP passes ``testzip()``, holds at least one PDF, and every PDF inside passes the
  same PDF checks.

It returns None when the file is good, else the reason in plain words.
"""
from __future__ import annotations

import io
import zipfile
from pathlib import Path

TAIL = 65536   # %%EOF must be in the last 64 KB of a PDF


def pdf_bytes_problem(data: bytes, name: str = "PDF") -> str | None:
    """None if `data` is a complete PDF that opens, else what is wrong with it."""
    if not data:
        return f"{name} is empty"
    if not data.startswith(b"%PDF-"):
        return f"{name} is {_kind(data[:16])}"
    if b"%%EOF" not in data[-TAIL:]:
        return f"{name} is cut off (no %%EOF end marker)"
    return _opens(data, name)


def report_file_problem(path: Path, expected_bytes: int | None = None) -> str | None:
    """None if the downloaded report at `path` is complete and readable, else why not."""
    path = Path(path)
    if not path.exists() or path.stat().st_size == 0:
        return "empty file"
    size = path.stat().st_size
    if expected_bytes and size != expected_bytes:
        return f"incomplete: received {size:,} of {expected_bytes:,} bytes (Content-Length)"
    with open(path, "rb") as f:
        head = f.read(8)
    if head.startswith(b"PK"):
        return _zip_problem(path)
    if not head.startswith(b"%PDF-"):
        return f"server sent {_kind(head)} instead of the report"
    with open(path, "rb") as f:
        f.seek(max(0, size - TAIL))
        if b"%%EOF" not in f.read():
            return "PDF is cut off (no %%EOF end marker)"
    return _opens(path, "PDF")


def is_incomplete(problem: str | None) -> bool:
    """True when the problem is a short transfer (fewer bytes than Content-Length)."""
    return bool(problem) and problem.startswith(("incomplete", "empty file"))


def _zip_problem(path: Path) -> str | None:
    try:
        with zipfile.ZipFile(path) as z:
            bad = z.testzip()
            if bad:
                return f"ZIP member {bad} is damaged"
            pdfs = [n for n in z.namelist() if n.lower().endswith(".pdf")]
            if not pdfs:
                return "ZIP has no PDF inside"
            for name in pdfs:
                problem = pdf_bytes_problem(z.read(name), f"{name} inside the ZIP")
                if problem:
                    return problem
    except (zipfile.BadZipFile, OSError) as e:
        return f"ZIP does not open ({e})"
    return None


def _kind(head: bytes) -> str:
    text = head.lstrip().lower()
    if text.startswith((b"<!do", b"<htm", b"<?xm", b"<hea", b"<bod")):
        return "an HTML page"
    return f"not a PDF or ZIP (starts with {head[:8]!r})"


def _opens(source, name: str) -> str | None:
    """None if PyMuPDF opens the PDF (a path or bytes) with at least one page."""
    try:
        import pymupdf
    except ImportError:   # screener_reports.py run without PyMuPDF: byte checks only
        return None
    try:
        if isinstance(source, (bytes, bytearray)):
            doc = pymupdf.open(stream=io.BytesIO(source), filetype="pdf")
        else:
            doc = pymupdf.open(str(source))
        with doc:
            return None if doc.page_count > 0 else f"{name} has no pages"
    except Exception as e:
        return f"{name} does not open ({e})"
