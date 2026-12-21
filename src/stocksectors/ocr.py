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

The work is split in three steps so the Tesseract runs can happen elsewhere:

1. :func:`plan_ocr` (always on this machine): which pages need OCR, and how;
2. :func:`execute_ocr_local` (Tesseract here, ``ocr.backend: local``) or
   :func:`execute_ocr_remote` (Ubuntu OCR workers through Azure Service Bus and Blob
   Storage, ``ocr.backend: azure``; raises :class:`OcrPending` while workers are busy);
3. :func:`merge_ocr_results` (always on this machine): the quality rules that decide
   which OCR text is kept.

:func:`fill` runs all three. Results are cached in ``data/<SYMBOL>/ocr_<FY>.json``, keyed
by the SHA-256 of each PDF part, the language, DPI and OCR profile version, so a page is
read once; validation, extraction and ``cli.py pages --find/--add`` share it.
Install Tesseract once (Windows: ``winget install UB-Mannheim.TesseractOCR``).
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import tempfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, NamedTuple

import pymupdf

from .config import get_config

log = logging.getLogger(__name__)

MARK = "OCR"                       # page label of a scanned page: "===== PAGE 96 (OCR) ====="
PICTURES_MARK = "OCR of pictures"  # page label when text from its pictures was added
CACHE_SCHEMA = 2                   # 1 = keyed by part sizes only (still read, see _cache_matches)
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


class OcrPending(Exception):
    """Remote OCR of this report is not finished yet (workers busy, queue or network down).

    A transient machine state, never an owner hold: the caller sets the report's stage to
    ``stage`` (``ocr_pending`` or ``ocr_processing``) and comes back later."""

    def __init__(self, message: str, stage: str = "ocr_pending", pending: int = 0,
                 processing: int = 0, done: int = 0) -> None:
        super().__init__(message)
        self.stage = stage
        self.pending = pending
        self.processing = processing
        self.done = done


# ------------------------------------------------------------------ settings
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


def backend() -> str:
    """'local' (Tesseract on this machine) or 'azure' (remote OCR workers).
    STOCKSECTORS_OCR_BACKEND overrides config.yaml (set by the Azure VM install scripts)."""
    name = str(os.environ.get("STOCKSECTORS_OCR_BACKEND")
               or getattr(get_config().ocr, "backend", "local") or "local").lower()
    if name not in ("local", "azure"):
        raise ValueError(f"config.yaml ocr.backend must be local or azure, not {name!r}")
    return name


def remote() -> bool:
    return backend() == "azure"


def profile_version() -> str:
    remote_cfg = getattr(get_config().ocr, "remote", None)
    return str(getattr(remote_cfg, "profile_version", "1") or "1")


def available() -> bool:
    """OCR is switched on and can run: Tesseract installed (local backend), or the Azure
    endpoints configured (azure backend; the workers themselves may still be busy)."""
    if not enabled():
        return False
    if remote():
        from .azure_cloud import settings
        return settings.load().problem() is None
    return tessdata_dir() is not None


def unavailable_reason() -> str:
    if not enabled():
        return "OCR is switched off (config.yaml ocr.enabled: false)"
    if remote():
        from .azure_cloud import settings
        return (f"remote OCR is not configured ({settings.load().problem()}); see "
                "config.yaml azure: and docs/azure/README.md")
    return ("Tesseract OCR is not installed (Windows: winget install UB-Mannheim.TesseractOCR, "
            "or set ocr.tessdata in config.yaml)")


# remote OCR: how long fill() waits for the workers before raising OcrPending
_remote_wait: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "ocr_remote_wait", default=None)


@contextlib.contextmanager
def remote_wait(seconds: float) -> Iterator[None]:
    """Within this block remote OCR waits at most ``seconds`` (0 = submit and move on)."""
    token = _remote_wait.set(seconds)
    try:
        yield
    finally:
        _remote_wait.reset(token)


def remote_wait_seconds() -> float:
    v = _remote_wait.get()
    if v is not None:
        return float(v)
    return float(get_config().ocr.remote.task_wait_timeout_seconds)


# ------------------------------------------------------------------ page tests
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


# ------------------------------------------------------------------ source identity
_sha_memo: dict[tuple[str, int, int], str] = {}


def file_sha256(path: Path | str) -> str:
    """SHA-256 of a file (memoised by path, size and modification time)."""
    p = Path(path)
    st = p.stat()
    key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
    if key not in _sha_memo:
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                h.update(block)
        _sha_memo[key] = h.hexdigest()
    return _sha_memo[key]


def report_fingerprint(paths: list[Path]) -> str:
    """One hash for a (multi-part) report: SHA-256 of its parts' SHA-256 values, in order."""
    return hashlib.sha256("\n".join(file_sha256(p) for p in paths).encode()).hexdigest()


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


def _cache_matches(data: dict, paths: list[Path]) -> bool:
    """The cache was made from exactly these PDF parts with the current OCR settings."""
    cfg = get_config().ocr
    if data.get("sizes") != _signature(paths):      # cheap first test, both schemas
        return False
    if data.get("schema") == CACHE_SCHEMA:
        return ([p.get("sha256") for p in data.get("parts", [])] ==
                [file_sha256(p) for p in paths]
                and data.get("language") == cfg.language
                and int(data.get("dpi") or 0) == int(cfg.dpi)
                and str(data.get("profile")) == profile_version())
    # schema 1 (before SHA-256 identity): trusted when the sizes match and the settings
    # it records (if any) are today's, so existing caches are not read again by OCR.
    # It is rewritten in schema 2 the next time anything is added to it.
    for key, want in (("language", cfg.language), ("dpi", int(cfg.dpi))):
        if key in data and data[key] != want:
            return False
    return True


def _read_cache(path: Path | None, paths: list[Path]) -> dict[int, OcrPage]:
    """Every cached page (also the ones without useful text), if the cache is for these files."""
    if not path or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or not _cache_matches(data, paths):
        return {}
    return {int(k): OcrPage(v.get("plain", ""), v.get("ai", ""), v.get("kind", "page"),
                            v.get("keep", True))
            for k, v in data.get("pages", {}).items()}


def load_cache(path: Path, paths: list[Path]) -> dict[int, OcrPage]:
    """{0-based page index: OcrPage} of cached pages with useful OCR text."""
    return {i: p for i, p in _read_cache(path, paths).items() if p.keep and p.plain.strip()}


def _save_cache(path: Path, paths: list[Path], pages: dict[int, OcrPage]) -> None:
    """Write the cache atomically (temporary file, then replace)."""
    cfg = get_config().ocr
    data = {"schema": CACHE_SCHEMA, "sizes": _signature(paths),
            "parts": [{"sha256": file_sha256(p), "size": Path(p).stat().st_size} for p in paths],
            "language": cfg.language, "dpi": int(cfg.dpi), "profile": profile_version(),
            "pages": {str(k): {"plain": p.plain, "ai": p.ai, "kind": p.kind, "keep": p.keep}
                      for k, p in sorted(pages.items())}}
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


# ------------------------------------------------------------------ Tesseract (local)
def ocr_page(page: pymupdf.Page, full: bool, tessdata: str, language: str,
             dpi: int) -> tuple[str, str]:
    """OCR one page: (plain text, layout text). ``full`` = whole page, else its images
    merged with the page text. Raises on failure (callers decide what a failure means).
    Used by the local backend and by the OCR worker, so both return the same text."""
    from . import extract
    tp = page.get_textpage_ocr(language=language, dpi=dpi, full=full, tessdata=tessdata)
    return page.get_text("text", textpage=tp), extract.page_text_for_ai(page, tp)


def _ocr_pages(path: str, items: list[tuple[int, bool]], tessdata: str, language: str,
               dpi: int) -> dict[int, tuple[str, str]]:
    """Worker: OCR some pages of one PDF. items: (local page index, whole page?).
    Returns {local page index: (plain, AI text)}; a picture page returns page + picture text."""
    out: dict[int, tuple[str, str]] = {}
    with pymupdf.open(path) as doc:
        for i, full in items:
            try:
                out[i] = ocr_page(doc[i], full, tessdata, language, dpi)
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


# ------------------------------------------------------------------ plan / execute / merge
@dataclass
class OcrPlan:
    """Pages of one report that need OCR. Page indexes are global (0-based over all parts)."""
    parts: list[tuple[str, int, int]]          # (pdf path, global index of first page, pages)
    full: list[int]                            # unusable text layer: whole page OCR
    redo: set[int] = field(default_factory=set)   # poor text layer: OCR and compare
    pictures: list[int] = field(default_factory=list)  # large pictures on a text page
    todo: list[tuple[int, bool]] = field(default_factory=list)   # (global index, whole page?)
    want_pictures: bool = False
    vocab: set[str] | None = None

    def jobs(self) -> list[tuple[str, list[tuple[int, bool]], int]]:
        """todo grouped by PDF part: (path, [(local index, whole page?)], base)."""
        out = []
        for path, base, count in self.parts:
            items = [(i - base, whole) for i, whole in self.todo if base <= i < base + count]
            if items:
                out.append((path, items, base))
        return out

    def locate(self, g: int) -> tuple[int, int]:
        """Global page index -> (part index, local page index)."""
        for k, (_, base, count) in enumerate(self.parts):
            if base <= g < base + count:
                return k, g - base
        raise IndexError(f"page index {g} is outside the report ({self.parts})")


def plan_ocr(paths: list[Path], plain: list[str], pages: dict[int, OcrPage],
             pictures: bool = False, can_read: bool = True) -> OcrPlan:
    """Which pages need OCR (native text and image geometry only; no Tesseract).

    ``pages`` is the cache; cached pages are not planned again. Picture pages are planned
    only when OCR can actually run (``can_read``), as before."""
    cfg = get_config()
    min_chars = cfg.extract.min_chars_per_page
    full = [i for i, t in enumerate(plain) if needs_ocr(t, min_chars)]
    want_pictures = pictures and bool(getattr(cfg.ocr, "pictures", True))
    plan = OcrPlan(parts=[], full=full, want_pictures=want_pictures, vocab=vocabulary())
    min_share = float(getattr(cfg.ocr, "picture_min_share", 0.1))
    full_set = set(full)
    n = 0
    for p in paths:
        with pymupdf.open(str(p)) as doc:
            plan.parts.append((str(p), n, doc.page_count))
            for k, page in enumerate(doc):
                g = n + k
                if g in full_set or g >= len(plain):
                    continue
                score = vocab_score(plain[g], plan.vocab)
                share = None
                if score is not None and score < REDO_PICTURE_BELOW:
                    share = picture_share(page)
                    if score < REDO_BELOW or share >= 0.6:
                        plan.redo.add(g)
                        continue
                if want_pictures and can_read and g not in pages:
                    share = picture_share(page) if share is None else share
                    if share >= min_share:
                        plan.pictures.append(g)
            n += doc.page_count
    plan.todo = [(i, True) for i in full + sorted(plan.redo)
                 if i not in pages or pages[i].kind != "page"] \
        + [(i, False) for i in plan.pictures]
    return plan


def execute_ocr_local(plan: OcrPlan, tessdata: str) -> dict[int, tuple[str, str]]:
    """Run Tesseract here: {global page index: (plain, layout text)}."""
    return _run(plan.jobs(), tessdata)


def execute_ocr_remote(plan: OcrPlan, paths: list[Path], report: tuple[str, str]
                       ) -> tuple[dict[int, tuple[str, str]], set[int]]:
    """Send the plan to the Ubuntu OCR workers and wait for their results (see
    azure_cloud.coordinator). Returns ({global index: (plain, layout)}, pages that failed
    for good and must not be cached). Raises OcrPending when results are not all in."""
    from .azure_cloud import coordinator
    return coordinator.get().execute(report[0], report[1], paths, plan,
                                     wait_seconds=remote_wait_seconds())


def merge_ocr_results(plan: OcrPlan, got: dict[int, tuple[str, str]],
                      pages: dict[int, OcrPage], plain: list[str]) -> None:
    """Decide what OCR text is kept (updates ``pages``, the cache content)."""
    for i, whole in plan.todo:
        text, layout = got.get(i, ("", ""))
        if whole and i in plan.redo:   # keep OCR only if it reads better than the text layer
            before, after = vocab_score(plain[i], plan.vocab), vocab_score(text, plan.vocab)
            better = after is not None and (before is None or after > before + 0.05)
            pages[i] = OcrPage(text, layout, "page", better)
        elif whole:
            pages[i] = OcrPage(text, layout, "page", bool(text.strip()))
        else:
            pages[i] = OcrPage(text, layout, "pictures", useful_addition(plain[i], text))


def _apply(plan: OcrPlan, pages: dict[int, OcrPage], plain: list[str],
           ai: list[str] | None) -> dict[int, OcrPage]:
    """Put kept OCR text in place of the page text; returns the pages changed."""
    full_set = set(plan.full)
    done: dict[int, OcrPage] = {}
    for i, page in pages.items():
        if not page.keep or not page.plain.strip() or i >= len(plain):
            continue
        if page.kind == "page" and i not in full_set and i not in plan.redo:
            continue                     # the page has its own text now (another file?)
        if page.kind == "pictures" and (not plan.want_pictures or i in full_set):
            continue
        plain[i] = page.plain
        if ai is not None:
            ai[i] = page.ai or page.plain
        done[i] = page
    return done


def _report_from_cache(cache: Path | None) -> tuple[str, str] | None:
    """data/<SYMBOL>/ocr_<FY>.json -> (SYMBOL, FY)."""
    if cache is None:
        return None
    m = re.fullmatch(r"ocr_(FY\d{2})\.json", cache.name)
    return (cache.parent.name.upper(), m.group(1)) if m else None


def fill(paths: list[Path], plain: list[str], ai: list[str] | None = None,
         cache: Path | None = None, pictures: bool = False,
         report: tuple[str, str] | None = None) -> dict[int, OcrPage]:
    """Put OCR text in place of unusable page text, and (``pictures=True``) add the text
    of large pictures on text pages.

    ``plain`` (and ``ai`` when given) are the per-page texts of all parts, in order; they
    are updated in place. Returns {0-based page index: OcrPage} of the pages changed.
    Without a working OCR backend, only cached pages are used. With the azure backend
    ``report`` (SYMBOL, FY) names the report (default: from the cache file name) and
    :class:`OcrPending` is raised while the workers have not finished; nothing is applied
    then, so the caller never works on half-read pages.
    """
    pages = _read_cache(cache, paths)
    readable = enabled() and available()
    plan = plan_ocr(paths, plain, pages, pictures, can_read=readable)
    if plan.todo and readable:
        log.info("OCR (%s): reading %d scanned or badly encoded pages and %d pages with "
                 "pictures of %s", backend(), sum(1 for _, w in plan.todo if w),
                 sum(1 for _, w in plan.todo if not w), Path(paths[0]).name)
        failed: set[int] = set()
        if remote():
            report = report or _report_from_cache(cache)
            if report is None:
                raise ValueError("remote OCR needs the report's symbol and FY")
            got, failed = execute_ocr_remote(plan, paths, report)
        else:
            got = execute_ocr_local(plan, tessdata_dir() or "")
        merge_ocr_results(plan, got, pages, plain)
        if cache:
            # pages whose remote task failed for good are not cached: a retry reads them again
            _save_cache(cache, paths, {k: v for k, v in pages.items() if k not in failed})
    return _apply(plan, pages, plain, ai)


def read_now(paths: list[Path], wanted: list[int],
             report: tuple[str, str] | None = None) -> dict[int, OcrPage]:
    """OCR whole pages now (``cli.py pages --add`` of a scanned page that is not cached):
    {global index: OcrPage}. Not cached, as before. Remote: waits like :func:`fill`."""
    if not wanted or not available():
        return {}
    plan = OcrPlan(parts=[], full=sorted(wanted))
    n = 0
    for p in paths:
        with pymupdf.open(str(p)) as doc:
            plan.parts.append((str(p), n, doc.page_count))
            n += doc.page_count
    plan.todo = [(i, True) for i in plan.full if i < n]
    if remote():
        if report is None:
            raise ValueError("remote OCR needs the report's symbol and FY")
        got, _ = execute_ocr_remote(plan, paths, report)
    else:
        got = execute_ocr_local(plan, tessdata_dir() or "")
    return {i: OcrPage(*got[i]) for i, _ in plan.todo if i in got}
