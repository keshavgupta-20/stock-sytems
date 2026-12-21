"""Native text of one report, read once and shared by validation and extraction.

``holds.check_and_extract`` makes one :class:`ReportContext` per report and passes it to
``validate.validate_report`` and ``extract.extract_company``. The PDF's text layer is
read once (plain text for the checks), the layout text once (only when extraction runs),
and each caller gets its own copy, because OCR replaces page texts in place. OCR results
are shared through the OCR cache (ocr_<FY>.json): validation's full-page OCR is merged
and cached before extraction plans its picture OCR, so no page is sent to OCR twice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pymupdf


class Damaged(Exception):
    """The PDF opens only after PyMuPDF repaired it (typically a cut-off download)."""


@dataclass
class ReportContext:
    symbol: str
    fy: str
    paths: list[Path]
    _plain: list[str] | None = field(default=None, repr=False)
    _ai: list[str] | None = field(default=None, repr=False)
    _labels: list[str] | None = field(default=None, repr=False)
    # facts validation would otherwise read from the data folder, given by the database
    # VM to an OCR worker that extracts the report (remote_extract.py): other_year_pages,
    # nse_listed
    precomputed: dict = field(default_factory=dict)

    @property
    def report(self) -> tuple[str, str]:
        return self.symbol.upper(), self.fy

    def native_plain(self) -> list[str]:
        """Plain text of every page of every part (a copy). Raises on a damaged file."""
        if self._plain is None:
            out = []
            for path in self.paths:
                with pymupdf.open(str(path)) as doc:
                    if doc.is_repaired:
                        raise Damaged(f"{path.name} is damaged (cut off?); PyMuPDF had to "
                                      "repair it")
                    for page in doc:
                        out.append(page.get_text("text"))
            self._plain = out
        return list(self._plain)

    def native_pages(self) -> tuple[list[str], list[str], list[str]]:
        """(plain texts, layout texts, labels) like extract.read_pages (copies)."""
        if self._ai is None:
            from . import extract
            if self._plain is None:
                self._plain, self._ai, self._labels = extract.read_pages(self.paths)
            else:
                ai, labels = [], []
                for n, path in enumerate(self.paths, 1):
                    with pymupdf.open(str(path)) as doc:
                        for i, page in enumerate(doc, 1):
                            ai.append(extract.page_text_for_ai(page))
                            labels.append(f"part {n}, page {i}" if len(self.paths) > 1 else "")
                self._ai, self._labels = ai, labels
        return list(self._plain), list(self._ai), list(self._labels)

    def matches(self, paths: list[Path]) -> bool:
        return [Path(p) for p in paths] == [Path(p) for p in self.paths]
