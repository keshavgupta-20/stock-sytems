"""Read text that is only in pictures in an annual report, with Tesseract OCR (through PyMuPDF).

Two kinds of pages are read:

- **scanned pages** (``kind = "page"``): the whole page is OCR'd when its text layer is
  missing or unusable: fewer characters than ``extract.min_chars_per_page``, a font with
  no text map (letters decode as garbage), or a statement of profit and loss whose row
  names are pictures (only the numbers are text);
- **pictures on text pages** (``kind = "pictures"``, extraction only): pages whose images
  cover at least ``ocr.picture_min_share`` of the page (charts, segment tables or revenue
  mixes pasted as images) get their images OCR'd and merged with the page text. Text read
  from photos is mostly noise, so it is kept only when the added words look like real
  words and figures.

Results are cached in ``data/<SYMBOL>/ocr_<FY>.json``, keyed by the size of each PDF part,
so a page is read once; validation, extraction and ``cli.py pages --find/--add`` share it.
Install Tesseract once (Windows: ``winget install UB-Mannheim.TesseractOCR``).
"""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import NamedTuple

import pymupdf

from .config import get_config

log = logging.getLogger(__name__)

MARK = "OCR"                       # page label of a scanned page: "===== PAGE 96 (OCR) ====="
PICTURES_MARK = "OCR of pictures"  # page label when text from its pictures was added
COMMON_TESSDATA = (
    r"C:/Program Files/Tesseract-OCR/tessdata",
    r"C:/Program Files (x86)/Tesseract-OCR/tessdata",
    "/usr/share/tesseract-ocr/5/tessdata",
    "/usr/share/tesseract-ocr/4.00/tessdata",
    "/usr/share/tessdata",
    "/opt/homebrew/share/tessdata",
    "/usr/local/share/tessdata",
)


class OcrPage(NamedTuple):
    plain: str          # plain text (page text plus OCR text)
    ai: str             # layout text for the pages file
    kind: str = "page"  # "page" (whole page OCR'd) or "pictures" (its images OCR'd)
    keep: bool = True   # False: OCR found nothing useful (cached so it is not read again)

    @property
    def mark(self) -> str:
        return MARK if self.kind == "page" else PICTURES_MARK


def tessdata_dir() -> str | None:
    """The Tesseract language-data folder, or None when Tesseract is not installed."""
    cfg = get_config().ocr
    for cand in (cfg.tessdata, os.environ.get("TESSDATA_PREFIX"), *COMMON_TESSDATA):
        if cand and (Path(cand) / f"{cfg.language}.traineddata").exists():
            return str(cand)
    return None


def enabled() -> bool:
    """OCR is switched on in config.yaml (it may still be unavailable)."""
    return bool(get_config().ocr.enabled)


def available() -> bool:
    """OCR is switched on and Tesseract is installed."""
    return enabled() and tessdata_dir() is not None


def unavailable_reason() -> str:
    if not enabled():
        return "OCR is switched off (config.yaml ocr.enabled: false)"
    return ("Tesseract OCR is not installed (Windows: winget install UB-Mannheim.TesseractOCR, "
            "or set ocr.tessdata in config.yaml)")


def needs_ocr(text: str, min_chars: int | None = None) -> bool:
    """True when a page's text layer is missing or unusable (the whole page is OCR'd)."""
    if min_chars is None:
        min_chars = get_config().extract.min_chars_per_page
    t = text.strip()
    if len(t) < min_chars:
        return True
    letters = [c for c in t if c.isalpha()]
    odd = sum(1 for c in letters if ord(c) > 0x24F or 0x100 <= ord(c) <= 0x24F)
    if len(letters) > 200 and odd / len(letters) > 0.3:      # font without a text map
        return True
    if re.search(r"statement\s+of\s+profit", t, re.I):
        flat = re.sub(r"\s+", "", t)
        if flat and sum(c.isalpha() for c in flat) / len(flat) < 0.35:   # row names are pictures
            return True
    return False


def picture_share(page: pymupdf.Page) -> float:
    """Share of the page area covered by images (overlaps counted once per image)."""
    area = page.rect.width * page.rect.height
    if not area:
        return 0.0
    covered = 0.0
    for info in page.get_image_info():
        r = pymupdf.Rect(info["bbox"]) & page.rect
        if not r.is_empty:
            covered += r.width * r.height
    return min(1.0, covered / area)


WORD = re.compile(r"[(\"'“]?[a-z][a-z'’&-]{2,}[.,:;)%”\"]*")
NUMBER = re.compile(r"[(₹$]?\d[\d,.]*%?\)?[.,;:]?")


def useful_addition(before: str, after: str) -> bool:
    """True when OCR of the pictures added real words or figures, not photo noise:
    at least 5 new tokens, and 75% of them words (with a vowel) or numbers (photo noise
    scores up to about 0.65; a table or chart scores 0.85 or more)."""
    old = set(re.findall(r"\S+", before.lower()))
    new = [w for w in re.findall(r"\S+", after.lower()) if w not in old]
    if len(new) < 5:
        return False
    good = sum(1 for w in new if (WORD.fullmatch(w) and re.search(r"[aeiouy]", w))
               or NUMBER.fullmatch(w))
    return good / len(new) >= 0.75


def quality(text: str) -> float:
    """OCR score of a page, 0-1: the share of its tokens that are real words (with a vowel)
    or numbers. A clean scan of a statement scores 0.8-0.95; photo noise under 0.5."""
    tokens = re.findall(r"\S+", text.lower())
    if not tokens:
        return 0.0
    good = sum(1 for w in tokens if (WORD.fullmatch(w) and re.search(r"[aeiouy]", w))
               or NUMBER.fullmatch(w) or w in ("-", "–", "|", "&", "(", ")"))
    return good / len(tokens)


QUALITY_MIN = 0.5   # an OCR'd page scoring less does not count as a page with text

# ---- vocabulary score: is a page's text layer real words, or a bad scan / broken font?
VOCAB_MIN_WORDS = 2000      # fewer known words: no vocabulary score (e.g. a new install)
REDO_BELOW = 0.80           # a page whose text layer scores less is read again by OCR
REDO_PICTURE_BELOW = 0.85   # ... or less, when the page is mostly one picture (a scan)
_vocab: set[str] | None = None


def vocabulary() -> set[str] | None:
    """Words (3+ letters) found in at least 3 of the extracted reports (pages_*.txt),
    built once per process. None when there are too few reports to trust it."""
    global _vocab
    if _vocab is None:
        from collections import Counter
        docs: Counter = Counter()
        for f in get_config().paths.data.glob("*/pages_*.txt"):
            try:
                docs.update(set(re.findall(r"[a-z]{3,}", f.read_text(encoding="utf-8").lower())))
            except OSError:
                pass
        _vocab = {w for w, n in docs.items() if n >= 3}
    return _vocab if len(_vocab) >= VOCAB_MIN_WORDS else None


def vocab_score(text: str, vocab: set[str] | None = None) -> float | None:
    """Share of a page's words (3+ letters) that are known words; None without a
    vocabulary or with under 30 words. Clean text scores 0.9+, a bad scanner text layer
    or a broken font 0.5-0.8."""
    vocab = vocab if vocab is not None else vocabulary()
    words = re.findall(r"[a-z]{3,}", text.lower())
    if vocab is None or len(words) < 30:
        return None
    return sum(w in vocab for w in words) / len(words)


def pending_pages(paths: list[Path], cache: Path) -> int:
    """Pages that need OCR and are not in the cache yet (0: OCR cannot add anything)."""
    min_chars = get_config().extract.min_chars_per_page
    cached = _read_cache(cache, paths)
    n, todo = 0, 0
    for p in paths:
        with pymupdf.open(str(p)) as doc:
            for k, page in enumerate(doc):
                if n + k not in cached and needs_ocr(page.get_text("text"), min_chars):
                    todo += 1
            n += doc.page_count
    return todo


def cache_file(symbol: str, fy: str) -> Path:
    return get_config().paths.data / symbol.upper() / f"ocr_{fy}.json"


def _signature(paths: list[Path]) -> list[int]:
    return [Path(p).stat().st_size for p in paths]


def _read_cache(path: Path | None, paths: list[Path]) -> dict[int, OcrPage]:
    """Every cached page (also the ones without useful text), if the cache is for these files."""
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if data.get("sizes") != _signature(paths):
        return {}
    return {int(k): OcrPage(v.get("plain", ""), v.get("ai", ""), v.get("kind", "page"),
                            v.get("keep", True))
            for k, v in data.get("pages", {}).items()}


def load_cache(path: Path, paths: list[Path]) -> dict[int, OcrPage]:
    """{0-based page index: OcrPage} of cached pages with useful OCR text."""
    return {i: p for i, p in _read_cache(path, paths).items() if p.keep and p.plain.strip()}


def _save_cache(path: Path, paths: list[Path], pages: dict[int, OcrPage]) -> None:
    cfg = get_config().ocr
    data = {"sizes": _signature(paths), "language": cfg.language, "dpi": cfg.dpi,
            "pages": {str(k): {"plain": p.plain, "ai": p.ai, "kind": p.kind, "keep": p.keep}
                      for k, p in sorted(pages.items())}}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _ocr_pages(path: str, items: list[tuple[int, bool]], tessdata: str, language: str,
               dpi: int) -> dict[int, tuple[str, str]]:
    """Worker: OCR some pages of one PDF. items: (local page index, whole page?).
    Returns {local page index: (plain, AI text)}; a picture page returns page + picture text."""
    from . import extract
    out: dict[int, tuple[str, str]] = {}
    with pymupdf.open(path) as doc:
        for i, full in items:
            page = doc[i]
            try:
                tp = page.get_textpage_ocr(language=language, dpi=dpi, full=full,
                                           tessdata=tessdata)
                out[i] = (page.get_text("text", textpage=tp), extract.page_text_for_ai(page, tp))
            except Exception as e:  # one bad page must not stop the rest
                log.warning("OCR failed on %s page %d: %s", path, i + 1, e)
                out[i] = ("", "")
    return out


def _run(jobs: list[tuple[str, list[tuple[int, bool]], int]],
         tessdata: str) -> dict[int, tuple[str, str]]:
    """jobs: (pdf path, [(local page index, whole page?)], global index of its first page)."""
    cfg = get_config().ocr
    workers = max(1, int(cfg.workers))
    chunks = []
    for path, items, base in jobs:
        size = max(1, -(-len(items) // workers))
        chunks += [(path, items[k:k + size], base) for k in range(0, len(items), size)]
    results: dict[int, tuple[str, str]] = {}

    def collect(base, part):
        for i, v in part.items():
            results[base + i] = v

    if workers > 1 and len(chunks) > 1:
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                futs = [(base, pool.submit(_ocr_pages, path, items, tessdata, cfg.language,
                                           int(cfg.dpi))) for path, items, base in chunks]
                for base, f in futs:
                    collect(base, f.result())
            return results
        except Exception as e:  # e.g. processes not allowed: fall back to one process
            log.warning("parallel OCR failed (%s); reading pages one by one", e)
            results.clear()
    for path, items, base in chunks:
        collect(base, _ocr_pages(path, items, tessdata, cfg.language, int(cfg.dpi)))
    return results


def fill(paths: list[Path], plain: list[str], ai: list[str] | None = None,
         cache: Path | None = None, pictures: bool = False) -> dict[int, OcrPage]:
    """Put OCR text in place of unusable page text, and (``pictures=True``) add the text
    of large pictures on text pages.

    ``plain`` (and ``ai`` when given) are the per-page texts of all parts, in order; they
    are updated in place. Returns {0-based page index: OcrPage} of the pages changed.
    Without Tesseract, only cached pages are used.
    """
    cfg = get_config()
    min_chars = cfg.extract.min_chars_per_page
    full = [i for i, t in enumerate(plain) if needs_ocr(t, min_chars)]
    pages = _read_cache(cache, paths)
    tessdata = tessdata_dir() if enabled() else None

    parts, n = [], 0                       # (path, global index of first page, page count)
    want_pictures = pictures and bool(getattr(cfg.ocr, "pictures", True))
    pic: list[int] = []
    redo: set[int] = set()                 # text layer of poor quality: OCR and compare
    min_share = float(getattr(cfg.ocr, "picture_min_share", 0.1))
    full_set = set(full)
    vocab = vocabulary()
    for p in paths:
        with pymupdf.open(str(p)) as doc:
            parts.append((str(p), n, doc.page_count))
            for k, page in enumerate(doc):
                g = n + k
                if g in full_set or g >= len(plain):
                    continue
                score = vocab_score(plain[g], vocab)
                share = None
                if score is not None and score < REDO_PICTURE_BELOW:
                    share = picture_share(page)
                    if score < REDO_BELOW or share >= 0.6:
                        redo.add(g)
                        continue
                if want_pictures and tessdata and g not in pages:
                    share = picture_share(page) if share is None else share
                    if share >= min_share:
                        pic.append(g)
            n += doc.page_count

    todo = [(i, True) for i in full + sorted(redo) if i not in pages or pages[i].kind != "page"] \
        + [(i, False) for i in pic]
    if todo and tessdata:
        jobs = []
        for path, base, count in parts:
            items = [(i - base, whole) for i, whole in todo if base <= i < base + count]
            if items:
                jobs.append((path, items, base))
        log.info("OCR: reading %d scanned or badly encoded pages and %d pages with pictures "
                 "of %s", sum(1 for _, w in todo if w), sum(1 for _, w in todo if not w),
                 Path(paths[0]).name)
        got = _run(jobs, tessdata)
        for i, whole in todo:
            text, layout = got.get(i, ("", ""))
            if whole and i in redo:   # keep OCR only if it reads better than the text layer
                before, after = vocab_score(plain[i], vocab), vocab_score(text, vocab)
                better = after is not None and (before is None or after > before + 0.05)
                pages[i] = OcrPage(text, layout, "page", better)
            elif whole:
                pages[i] = OcrPage(text, layout, "page", bool(text.strip()))
            else:
                pages[i] = OcrPage(text, layout, "pictures", useful_addition(plain[i], text))
        if cache:
            _save_cache(cache, paths, pages)

    done: dict[int, OcrPage] = {}
    for i, page in pages.items():
        if not page.keep or not page.plain.strip() or i >= len(plain):
            continue
        if page.kind == "page" and i not in full_set and i not in redo:
            continue                     # the page has its own text now (another file?)
        if page.kind == "pictures" and (not want_pictures or i in full_set):
            continue
        plain[i] = page.plain
        if ai is not None:
            ai[i] = page.ai or page.plain
        done[i] = page
    return done
