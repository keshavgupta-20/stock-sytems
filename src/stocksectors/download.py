"""Module 11, step 1: verified downloads with retries, then a hold.

`fetch_reports` replaces running fetch_annual_reports.py as a subprocess. It reuses
that file's NSE session, report picking, ZIP unpacking and manifest format (the file
itself is unchanged), but downloads each report with `download_verified`:

- up to `download.retries` attempts; before attempt 2, 3, ... it waits
  `download.backoff_seconds[n]` and opens a fresh NSE session;
- a download counts only if HTTP 200, the bytes received equal Content-Length and
  NSE's attFileSize when given, and the file opens as a PDF or ZIP;
- after the last failure the company-year goes on hold (download_failed) at once
  (holds_report.md is rewritten, so it can be fixed in another terminal while the run goes
  on) and is not downloaded automatically again.

Asking the owner: when one item (a report list or a file) has been failing for more
than `download.ask_after_seconds` (70 s), or its tries are used up, and an ``ask``
function is given (the terminal, see `terminal_ask`), the run pauses and asks: retry now,
hold and continue, or stop the run. Without ``ask`` (``--no-ask``, tests, no terminal)
the item goes on hold after its last try.

The report list (NSE's annual-reports API) is asked the same way: up to
`download.retries` attempts with the same waits and fresh sessions; a reply counts only
if it is HTTP 200 with JSON. After the last failure every year still to fetch for that
company goes on hold (download_failed), exactly like a failed file download.
"""
from __future__ import annotations

import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import db, filecheck, holds, locks, pipeline
from .config import PROJECT_ROOT, get_config


# NSE refused to open a session (e.g. a cloud VM): Screener only, NSE tried again after
NSE_RETRY_SECONDS = 600


class DownloadFailed(Exception):
    """All attempts failed (message says why)."""


DAMAGED_AT_NSE = "NSE's file is damaged"


class StopRun(Exception):
    """The owner chose to stop the run at a failing item."""


Ask = Callable[[str, str], str]     # (what, problem) -> "retry" | "hold" | "stop"


def terminal_ask(what: str, problem: str) -> str:
    """Ask the owner in the terminal what to do with an item that keeps failing."""
    print(f"\n  !! {what} keeps failing: {problem}")
    print("     [r] retry now (fresh NSE session)   [h] put it on hold and continue   "
          "[s] stop the run (it is tried again next fetch)")
    while True:
        try:
            answer = input("     Your choice [r/h/s]: ").strip().lower()
        except EOFError:
            return "hold"
        if answer[:1] in ("r", "h", "s"):
            return {"r": "retry", "h": "hold", "s": "stop"}[answer[:1]]


def _fetcher():
    """The existing fetch_annual_reports module (project root)."""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    import fetch_annual_reports
    return fetch_annual_reports


def parse_size(text: str | None) -> int | None:
    """NSE attFileSize ('9.83 MB', '512 KB') in bytes; None when blank or '-'."""
    m = re.match(r"\s*([\d.]+)\s*(KB|MB|GB|B)?\s*$", str(text or ""), re.I)
    if not m:
        return None
    mult = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9}[(m.group(2) or "B").upper()]
    return int(float(m.group(1)) * mult)


def size_matches(actual: int, announced: int) -> bool:
    """attFileSize is rounded to 2 decimals and may use 1000 or 1024 multiples."""
    return any(abs(actual - announced * f) <= max(0.01 * announced * f, 10_000)
               for f in (1.0, 1.024, 1.048576))


def file_problem(path: Path, expected_bytes: int | None = None) -> str | None:
    """None if the file is a complete PDF or ZIP report, else what is wrong.

    The one shared check (filecheck.report_file_problem), also used for Screener downloads."""
    return filecheck.report_file_problem(path, expected_bytes)


def _one_try(nse, url: str, dest: Path, announced: int | None) -> int:
    """Download once and verify; returns the size or raises with the reason."""
    tmp = dest.with_suffix(dest.suffix + ".part")
    with nse.s.get(url, stream=True, timeout=120, headers={"Referer": nse.base + "/"}) as r:
        if r.status_code != 200:
            raise DownloadFailed(f"HTTP {r.status_code}")
        length = r.headers.get("Content-Length")
        got = 0
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
                got += len(chunk)
    try:
        expected = int(length) if length and length.isdigit() else None
        problem = file_problem(tmp, expected)
        if filecheck.is_incomplete(problem):
            raise DownloadFailed(problem)
        if announced and not size_matches(got, announced):
            raise DownloadFailed(f"received {got:,} bytes, NSE lists {announced:,} (attFileSize)")
        if problem:  # complete transfer, but broken: NSE's own copy is damaged
            raise DownloadFailed(f"{DAMAGED_AT_NSE}: {problem}")
    except DownloadFailed:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(dest)
    return got


def with_retries(nse, attempt_fn: Callable[[], object], retries: int | None = None,
                 backoff: list[float] | None = None, sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print, ask: Ask | None = None, what: str = "",
                 clock: Callable[[], float] = time.monotonic):
    """Run attempt_fn up to `download.retries` times; before attempt 2, 3, ... wait
    `download.backoff_seconds[n]` and open a fresh NSE session.

    When it has been failing for more than `download.ask_after_seconds`, or the tries are
    used up, ``ask(what, problem)`` decides: "retry" starts a new round at once, "stop"
    raises StopRun, "hold" raises DownloadFailed. Without ``ask``, DownloadFailed is
    raised after the last try. Returns attempt_fn's result.
    """
    cfg = get_config().download
    retries = retries or cfg.retries
    backoff = list(backoff if backoff is not None else cfg.backoff_seconds) or [0]
    limit = cfg.ask_after_seconds
    last = "no attempt made"
    started, attempt, refresh = clock(), 0, False
    while True:
        attempt += 1
        ready = True
        if attempt > 1 or refresh:
            if attempt > 1:
                wait = backoff[min(attempt - 2, len(backoff) - 1)]
                log(f"      retry {attempt}/{retries} in {wait:g}s with a fresh NSE session")
                sleep(wait)
            try:
                nse.refresh()
            except Exception as e:  # the try still counts
                last, ready = f"session refresh failed: {e}", False
            refresh = False
        if ready:
            try:
                return attempt_fn()
            except Exception as e:
                last = str(e)
                log(f"      attempt {attempt}/{retries} failed: {last}")
        elapsed = clock() - started
        out_of_tries, too_long = attempt >= retries, elapsed > limit
        if not (out_of_tries or too_long):
            continue
        problem = f"{attempt} attempts in {elapsed:.0f}s failed; last: {last}"
        if ask is None:
            if out_of_tries:
                raise DownloadFailed(problem)
            continue
        choice = ask(what, problem)
        if choice == "retry":
            log(f"      retrying {what} (your choice)")
            started, attempt, refresh = clock(), 0, True
            continue
        if choice == "stop":
            raise StopRun(f"{what}: stopped by you after {problem}")
        raise DownloadFailed(problem)


def download_verified(nse, url: str, dest: Path, announced: int | None = None,
                      retries: int | None = None, backoff: list[float] | None = None,
                      sleep: Callable[[float], None] = time.sleep,
                      log: Callable[[str], None] = print, ask: Ask | None = None,
                      what: str = "", clock: Callable[[], float] = time.monotonic) -> int:
    """Download url to dest with verification and retries; returns the size in bytes.

    ``nse`` needs ``.s`` (a requests session), ``.base`` and ``.refresh()``. Raises
    DownloadFailed after the last attempt.
    """
    return with_retries(nse, lambda: _one_try(nse, url, dest, announced), retries, backoff,
                        sleep, log, ask, what or url, clock)


def _list_once(nse, symbol: str) -> list[dict]:
    """Ask NSE's annual-reports API once; the reply must be HTTP 200 with JSON."""
    pause = getattr(nse, "_pause", None)
    if pause:
        pause()
    r = nse.s.get(f"{nse.base}/api/annual-reports",
                  params={"index": "equities", "symbol": symbol}, timeout=30,
                  headers={"Referer": f"{nse.base}/companies-listing/"
                                      "corporate-filings-annual-reports"})
    if r.status_code != 200:
        raise DownloadFailed(f"report list: HTTP {r.status_code}")
    try:
        data = r.json()
    except ValueError:
        raise DownloadFailed("report list: NSE sent a page that is not JSON (blocked?)")
    return (data or {}).get("data", []) if isinstance(data, dict) else []


def list_reports(nse, symbol: str, sleep: Callable[[float], None] = time.sleep,
                 log: Callable[[str], None] = print, ask: Ask | None = None,
                 clock: Callable[[], float] = time.monotonic) -> list[dict]:
    """NSE's list of annual reports for a symbol, with the same retries as a download."""
    return with_retries(nse, lambda: _list_once(nse, symbol), sleep=sleep, log=log, ask=ask,
                        what=f"{symbol} report list", clock=clock)


NOT_ON_NSE = "not on NSE (NSE lists no annual report for this year)"


def _screener_module():
    """screener_reports.py (project root): finds the report links on screener.in."""
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    import screener_reports
    return screener_reports


@dataclass
class FallbackOutcome:
    """What Screener gave for one company-year."""
    status: str                 # downloaded | not_found | failed
    detail: str = ""
    url: str = ""
    path: Path | None = None
    size: int = 0


class ScreenerFallback:
    """Screener as the second source. Its public company page
    (https://www.screener.in/company/<SYMBOL>/) lists "Annual Report 2026 / 2025" with
    links to the exchanges' own PDF files. One page per company (read once, then cached),
    `download.screener_delay` seconds between requests, never run in parallel: Screener's
    terms allow personal, non-commercial use. If a page fails after its 3 tries (blocked or
    rate limited), Screener is skipped for the rest of the run. Results also go to
    data/manifest_screener.csv, like screener_reports.py's own run."""

    def __init__(self, out_dir: Path, delay: float = 4, client=None):
        self.out_dir, self.delay, self.client = out_dir, delay, client
        self._pages: dict[str, object] = {}
        self.down: str | None = None

    def _client(self):
        if self.client is None:
            self.client = _screener_module().Screener(delay=self.delay)
        return self.client

    def _links(self, sym: str):
        """{'FY26': url, ...}, None when Screener has no page, or an Exception."""
        if self.down:
            return RuntimeError(f"Screener skipped for the rest of this run ({self.down})")
        if sym not in self._pages:
            try:
                html = self._client().company_page(sym)
                self._pages[sym] = None if html is None else \
                    _screener_module().annual_report_links(html)
            except Exception as e:
                self.down = str(e)
                self._pages[sym] = e
        return self._pages[sym]

    def fetch(self, sym: str, fy: str, folder: Path) -> FallbackOutcome:
        links = self._links(sym)
        if isinstance(links, Exception):
            return FallbackOutcome("failed", f"page failed: {links}")
        if links is None:
            return FallbackOutcome("not_found", "Screener has no page for this symbol")
        url = links.get(fy)
        if not url:
            return FallbackOutcome("not_found", f"no 'Annual Report 20{fy[2:]}' on the Screener page")
        ext = Path(url.split("?")[0]).suffix.lower()
        ext = ext if ext in (".pdf", ".zip") else ".pdf"
        dest = folder / f"annual_report_{fy}{ext}"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            size = self._client().download(url, dest)
            path = _screener_module().unzip_pdfs(dest, folder, fy)[0] if ext == ".zip" else dest
        except Exception as e:
            return FallbackOutcome("failed", f"download failed: {e}", url)
        return FallbackOutcome("downloaded", "", url, path, size)

    def record(self, c: dict, fy: str, out: FallbackOutcome) -> None:
        """Write this result to data/manifest_screener.csv."""
        try:
            scr = _screener_module()
            path = self.out_dir / "manifest_screener.csv"
            rows = scr.read_csv(path)
            sym = c["SYMBOL"]
            rows[(sym, fy)] = {
                "symbol": sym, "company": c.get("NAME OF COMPANY", ""), "fy": fy,
                "status": out.status, "source": "screener" if out.status == "downloaded" else "",
                "page": f"{scr.SCREENER}/company/{sym}/", "url": out.url,
                "path": str(out.path or ""),
                "size_mb": round(out.size / 1e6, 2) if out.size else "",
                "checked_at": datetime.now().isoformat(timespec="seconds"),
                "error": out.detail[:300],
                "action": "" if out.status == "downloaded" else
                (f"Download the report yourself, save it as data/{sym}/annual_report_{fy}.pdf, "
                 f"then run: python cli.py resume {sym} --fy {fy}")}
            scr.write_csv(path, rows)
        except Exception as e:   # the manifest is a record only; never stop the run for it
            print(f"  (could not update manifest_screener.csv: {e})")


@dataclass
class FetchResult:
    """Counts of one fetch run."""
    counts: dict[str, int] = field(default_factory=dict)
    held: list[str] = field(default_factory=list)
    stopped: bool = False

    def add(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1


class Manifest(dict):
    """data/manifest.csv rows of one run, remembering which keys this run changed, so a
    save merges them into the file as it is now instead of overwriting rows another run
    (the CLI in a second window, a delete-stock) wrote meanwhile (B9)."""

    def __init__(self, rows: dict) -> None:
        super().__init__(rows)
        self.changed: set = set()

    def __setitem__(self, key, value) -> None:
        self.changed.add(key)
        super().__setitem__(key, value)

    def pop(self, key, *default):
        self.changed.add(key)
        return super().pop(key, *default)


def update_manifest(path: Path, changes: dict) -> dict:
    """Under a file lock: reload path, apply changes ({key: row, or None = drop}), save.
    Returns the rows now in the file."""
    far = _fetcher()
    with locks.file_lock(path):
        rows = far.load_manifest(path)
        for key, row in changes.items():
            if row is None:
                rows.pop(key, None)
            else:
                rows[key] = row
        far.save_manifest(path, rows)
    return rows


def save_manifest(path: Path, manifest: "Manifest") -> None:
    """Write this run's changes into data/manifest.csv (merged, see Manifest)."""
    changes = {k: manifest.get(k) for k in manifest.changed}
    fresh = update_manifest(path, changes)
    manifest.changed.clear()
    for k, row in fresh.items():          # pick up rows other runs added meanwhile
        if k not in manifest:
            dict.__setitem__(manifest, k, row)


def forget_manifest(symbol: str, fy: str) -> bool:
    """Drop one year from data/manifest.csv so the next fetch tries it again (NSE, then
    Screener). Used by "Retry download": without it an old `not_filed` or `downloaded`
    row makes the fetch skip the year. Returns True when a row was removed."""
    path = get_config().paths.data / "manifest.csv"
    key = (symbol.upper(), fy)
    if key not in _fetcher().load_manifest(path):
        return False
    update_manifest(path, {key: None})
    return True


def _reopen_for_screener(conn: sqlite3.Connection, manifest: dict, companies: list[dict],
                         years: list[str]) -> list[str]:
    """Years NSE had no report for in a run before the Screener fallback existed (manifest
    `not_filed`, stage `not_filed`, or an open `not_on_nse` hold) and that Screener was never
    asked about: close that hold, set the stage back to pending and drop the manifest row,
    so this fetch tries NSE and then Screener. Returns "SYM FY" items."""
    asked = set(_screener_module().read_csv(get_config().paths.data / "manifest_screener.csv"))
    again = []
    for c in companies:
        sym = c["SYMBOL"]
        for fy in years:
            if (sym, fy) in asked:
                continue
            h = holds.open_hold(conn, sym, fy)
            company = db.company_by_symbol(conn, sym)
            st = db.get_stage(conn, company["id"], fy) if company is not None else None
            old_nse_only = (h is not None and h["reason"] == "not_on_nse") or (
                h is None and (manifest.get((sym, fy), {}).get("status") == "not_filed"
                               or (st is not None and st["stage"] == "not_filed")))
            if not old_nse_only:
                continue
            if h is not None:
                holds.resolve(conn, sym, fy, "reopened: trying Screener")
            if company is not None:
                db.set_stage(conn, company["id"], fy, "pending", "Trying Screener (not on NSE)")
            manifest.pop((sym, fy), None)
            again.append(f"{sym} {fy}")
    return again


def _already_have(conn: sqlite3.Connection, data_dir: Path) -> set[tuple[str, str]]:
    """(symbol, fy) pairs that need no download: the database is past 'pending', or a
    non-empty annual_report_<FY> file is already in data/<SYMBOL>/."""
    have = {(r[0], r[1]) for r in conn.execute(
        "SELECT c.symbol, p.fiscal_year FROM pipeline_status p JOIN companies c "
        "ON c.id = p.company_id WHERE p.stage NOT IN ('pending', 'on_hold')")}
    for f in data_dir.glob("*/annual_report_FY*.*"):
        if f.suffix.lower() in (".pdf", ".zip") and f.stat().st_size > 0:
            fy = f.stem.split("_")[2] if f.stem.count("_") >= 2 else ""
            if fy.startswith("FY"):
                have.add((f.parent.name, fy))
    return have


def fetch_reports(conn: sqlite3.Connection, symbols: set[str] | None = None,
                  series: list[str] | None = None, limit: int | None = None,
                  recheck: bool = False, delay: float = 1.5, nse=None,
                  sleep: Callable[[float], None] = time.sleep,
                  log: Callable[[str], None] = print, ask: Ask | None = None,
                  clock: Callable[[], float] = time.monotonic,
                  on_event: Callable[[dict], None] | None = None,
                  should_stop: Callable[[], bool] | None = None,
                  screener_client=None) -> FetchResult:
    """Download the FY26 and FY25 reports, record them in data/manifest.csv, sync the
    manifest into pipeline_status, and put failed downloads on hold.

    For each company-year NSE is tried first. NSE fails when the report is not on NSE,
    the report list is blocked or errors after all tries, or the file fails 3 downloads
    or the shared file check (filecheck.py). Then Screener is tried (screener_reports.py:
    the company page's "Annual Report 20xx" link, same file check; config
    download.screener_fallback). If Screener fails too, the year goes on hold at once
    (download_failed, or not_filed_anywhere when neither lists it) and the run goes on.

    ``ask`` is only for callers that want to be asked; cli.py and the web UI pass none,
    so the run never waits for the owner. ``on_event`` (web UI) gets one dict per outcome
    as it happens: company (start), downloaded (source NSE or Screener), on_hold, failed,
    stopped. ``should_stop`` is checked before each company. ``screener_client``
    replaces the real Screener client (tests)."""
    emit = on_event or (lambda e: None)
    cfg = get_config()
    far = _fetcher()
    out_dir = cfg.paths.data
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.csv"
    manifest = Manifest(far.load_manifest(manifest_path))
    companies = far.read_equity_list(cfg.paths.equity_list, series)
    if symbols:
        companies = [c for c in companies if c["SYMBOL"] in symbols]
    from .companies import excluded_symbols
    excluded = excluded_symbols()
    if excluded:   # config.yaml exclude_symbols (e.g. suspended by NSE): never fetched
        left_out = sorted({c["SYMBOL"] for c in companies} & excluded)
        companies = [c for c in companies if c["SYMBOL"] not in excluded]
        if left_out:
            log(f"left out (config.yaml exclude_symbols): {', '.join(left_out)}")
    years = list(far.TARGET_YEARS.values())
    use_screener = screener_client is not None or cfg.download.screener_fallback
    if use_screener:   # years NSE didn't have, from runs before Screener: try them again
        again = _reopen_for_screener(conn, manifest, companies, years)
        if again:
            save_manifest(manifest_path, manifest)
            log(f"{len(again)} years NSE did not have are tried on Screener: "
                f"{', '.join(again[:10])}{' ...' if len(again) > 10 else ''}")
    else:
        for item in holds.hold_unfiled(conn):   # 'not on NSE' from older runs -> on hold
            log(f"{item}: not on NSE -> on hold")
    have = _already_have(conn, out_dir)

    def needs(sym: str) -> list[str]:
        """Years of this company still to fetch. A year is done when the manifest says so,
        the database is past 'pending' (downloaded, uploaded, extracted, imported...), or
        the report file is on disk; an open hold waits for the owner (except a download that
        did not finish last time: that is tried again)."""
        return [fy for fy in years if not holds.blocks_fetch(conn, sym, fy) and
                (recheck or (manifest.get((sym, fy), {}).get("status")
                             not in ("downloaded", "not_filed")
                             and (sym, fy) not in have))]

    plan = [(c, todo) for c in companies if (todo := needs(c["SYMBOL"]))]
    skipped = len(companies) - len(plan)
    if limit:   # the next N companies that still need a report, not the first N of the list
        plan = plan[:limit]
    considered = {c["SYMBOL"] for c in companies}
    for item in holds.release_stuck(conn, [(c["SYMBOL"], fy) for c, todo in plan for fy in todo]):
        log(f"{item}: last download did not finish -> trying again")
    log(f"{len(plan)} companies to fetch ({skipped} already done, skipped), "
        f"years: {', '.join(years)}")
    result = FetchResult()
    expected: dict[tuple[str, str], int] = {}
    failures: list[tuple[str, str, str, str]] = []   # symbol, fy, url, detail
    companies = [c for c, _ in plan]
    second = None
    if use_screener:
        second = ScreenerFallback(out_dir, cfg.download.screener_delay, screener_client)

    def nse_failed(c: dict, fy: str, row: dict, nse_problem: str,
                   not_filed: bool, url: str | None) -> None:
        """NSE could not deliver this year: try Screener; if it fails too, put it on hold at
        once and go on (the run never waits for the owner). Fills `row` (manifest)."""
        sym = c["SYMBOL"]
        if second is None:   # fallback switched off: NSE result decides alone
            if not_filed:
                row["status"] = "not_filed"
                result.add("not_filed")
                holds.hold_not_filed(conn, sym, fy)
                result.held.append(f"{sym} {fy}")
                emit({"type": "on_hold", "symbol": sym, "fy": fy, "step": "not on NSE",
                      "detail": "Not on NSE - upload the report yourself, or skip the year"})
                log(f"    {fy}: not on NSE -> on hold")
            else:
                row.update(status="error", error=nse_problem[:200])
                failures.append((sym, fy, url, nse_problem))
                _hold_now(conn, result, sym, fy, url, nse_problem)
                emit({"type": "failed", "symbol": sym, "fy": fy,
                      "step": "report list" if url is None else "report file",
                      "detail": nse_problem, "url": url})
                log(f"    {fy}: ERROR {nse_problem}")
            return
        log(f"    {fy}: NSE: {nse_problem} -> trying Screener")
        out = second.fetch(sym, fy, out_dir / sym)
        second.record(c, fy, out)
        if out.status == "downloaded":
            mb = round(out.size / 1e6, 1)
            row.update(status="downloaded", url=out.url, path=str(out.path),
                       size_mb=round(out.size / 1e6, 2),
                       error=f"from Screener (NSE: {nse_problem})"[:200])
            if out.path.suffix.lower() == ".pdf" and out.path.exists():
                expected[(sym, fy)] = out.path.stat().st_size
            result.add("downloaded_from_screener")
            emit({"type": "downloaded", "symbol": sym, "fy": fy, "source": "Screener", "mb": mb,
                  "path": cfg.rel(out.path)})
            log(f"    {fy}: {mb} MB via Screener -> {out.path}")
            return
        nowhere = not_filed and out.status == "not_found"
        reason = "not_filed_anywhere" if nowhere else "download_failed"
        detail = f"NSE: {nse_problem}. Screener: {out.detail}"
        holds.hold_fetch_failed(conn, sym, fy, reason, detail)
        result.held.append(f"{sym} {fy}")
        result.add("on_hold")
        row.update(status="not_filed" if nowhere else "error", error=detail[:200])
        if out.url:
            row["url"] = row.get("url") or out.url
        failures.append((sym, fy, url, detail))
        emit({"type": "on_hold" if nowhere else "failed", "symbol": sym, "fy": fy,
              "step": "not on NSE or Screener" if nowhere else "NSE and Screener", "detail": detail,
              "url": url or out.url or None})
        log(f"    {fy}: ON HOLD ({reason}) {detail}")

    nse_down: str | None = None
    nse_retry_at = 0.0
    for i, (c, todo) in enumerate(plan, 1):
        sym = c["SYMBOL"]
        if should_stop is not None and should_stop():
            result.stopped = True
            emit({"type": "stopped", "symbol": sym})
            log(f"Run stopped by you before {sym}; it is tried again by the next fetch.")
            break
        if nse is None and clock() >= nse_retry_at:
            try:
                nse = far.NSE(delay=delay)
                nse_down = None
            except Exception as e:   # NSE refuses this network (cloud IPs get 403)
                nse_down = f"NSE not reachable from this machine ({e})"
                nse_retry_at = clock() + NSE_RETRY_SECONDS
                log(f"{nse_down}; Screener only, NSE tried again in "
                    f"{NSE_RETRY_SECONDS // 60} min")
        log(f"[{i}/{len(companies)}] {sym}")
        emit({"type": "company", "symbol": sym, "i": i, "n": len(companies), "years": todo})
        now = datetime.now().isoformat(timespec="seconds")
        rows = {fy: {"symbol": sym, "company": c["NAME OF COMPANY"], "fy": fy,
                     "checked_at": now} for fy in todo}
        if nse is None:   # no NSE session: straight to Screener (never stops the run)
            for fy in todo:
                nse_failed(c, fy, rows[fy], nse_down or "NSE not reachable", False, None)
                manifest[(sym, fy)] = rows[fy]
            save_manifest(manifest_path, manifest)
            if failures and holds.pause_all():
                result.stopped = True
                log("Stopping at the first failure (holds.pause_all is true).")
                break
            continue
        try:
            reports = far.pick_reports(list_reports(nse, sym, sleep=sleep, log=log, ask=ask,
                                                    clock=clock))
        except StopRun as e:
            for fy in todo:
                rows[fy].update(status="error", error=str(e)[:200])
                manifest[(sym, fy)] = rows[fy]
            save_manifest(manifest_path, manifest)
            result.stopped = True
            emit({"type": "stopped", "symbol": sym})
            log(f"Run stopped by you at {sym}; it is tried again by the next fetch.")
            break
        except Exception as e:  # report list failed after all tries: Screener, else hold
            for fy in todo:
                nse_failed(c, fy, rows[fy], f"NSE report list failed: {e}", False, None)
                manifest[(sym, fy)] = rows[fy]
            save_manifest(manifest_path, manifest)
            if failures and holds.pause_all():
                result.stopped = True
                log("Stopping at the first failure (holds.pause_all is true).")
                break
            continue
        folder = out_dir / sym
        for fy in todo:
            row = rows[fy]
            rep = reports.get(fy)
            if not rep:
                nse_failed(c, fy, row, NOT_ON_NSE, True, None)
                manifest[(sym, fy)] = row
                continue
            url = rep["fileName"]
            ext = Path(url.split("?")[0]).suffix.lower() or ".pdf"
            dest = folder / f"annual_report_{fy}{ext}"
            row.update(url=url, broadcast=rep.get("broadcast_dttm", ""))
            announced = parse_size(rep.get("attFileSize"))
            try:
                folder.mkdir(parents=True, exist_ok=True)
                if dest.exists() and dest.stat().st_size > 0 and not recheck:
                    size = dest.stat().st_size
                else:
                    size = download_verified(nse, url, dest, announced, sleep=sleep, log=log,
                                             ask=ask, what=f"{sym} {fy} report file",
                                             clock=clock)
                    if ext == ".pdf":
                        expected[(sym, fy)] = size
                path = dest
                if ext == ".zip":
                    pdfs = far.unzip_pdfs(dest, folder, fy)
                    path = pdfs[0] if pdfs else dest
                row.update(status="downloaded", path=str(path), size_mb=round(size / 1e6, 2))
                result.add("downloaded")
                emit({"type": "downloaded", "symbol": sym, "fy": fy, "source": "NSE",
                      "mb": round(size / 1e6, 1), "path": cfg.rel(path)})
                log(f"    {fy}: {round(size / 1e6, 1)} MB from NSE -> {path}")
            except StopRun as e:
                row.update(status="error", error=str(e)[:200])
                manifest[(sym, fy)] = row
                result.stopped = True
                break
            except Exception as e:
                nse_failed(c, fy, row, f"download failed: {e}", False, url)
            manifest[(sym, fy)] = row
        save_manifest(manifest_path, manifest)
        if result.stopped:
            emit({"type": "stopped", "symbol": sym})
            log(f"Run stopped by you at {sym}; it is tried again by the next fetch.")
            break
        if failures and holds.pause_all():
            result.stopped = True
            log("Stopping at the first failure (holds.pause_all is true).")
            break
    pipeline.sync_manifest(conn, manifest_path, symbols)
    # A year this run reset or started but did not finish (stopped, limit reached after the
    # Screener reopen, crash in one company) must not sit at 'pending' unseen: hold it.
    for item in holds.hold_stuck(conn, considered):
        log(f"{item}: download did not finish -> on hold (download_interrupted); "
            f"the next fetch tries it again")
        emit({"type": "on_hold", "symbol": item.split()[0], "fy": item.split()[1],
              "step": "download did not finish", "detail": "tried again by the next fetch"})
    for (sym, fy), size in expected.items():
        company = db.company_by_symbol(conn, sym)
        if company is not None:
            conn.execute("UPDATE pipeline_status SET expected_bytes = ? WHERE company_id = ? "
                         "AND fiscal_year = ?", (size, company["id"], fy))
    conn.commit()
    return result


def _hold_now(conn: sqlite3.Connection, result: FetchResult, sym: str, fy: str,
              url: str | None, detail: str) -> None:
    """Put a failed company-year on hold at once (not at the end of the run), so the owner
    can fix it from another terminal while the fetch goes on; holds_report.md is updated."""
    holds.hold_download(conn, sym, fy, url, detail)
    result.held.append(f"{sym} {fy}")
    result.add("on_hold")
