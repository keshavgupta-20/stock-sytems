"""Module 11: failures go to the owner as holds; nothing guesses past a failure.

A hold stops one company-year at the step that failed (download, validate, extract or
classify) with the reason and the exact action needed. While a hold is open
(waiting_owner, blocked or retrying) the company-year's stage is ``on_hold`` and the
normal pipeline leaves it alone. It moves again only through:

    resume(...)        run again from the failed step with the file now on disk
    resume(..., force) continue past a failed check (recorded in owner_note)
    skip(...)          leave the company-year out
    set_sectors(...)   the owner's own classification (classify holds, way B)

Retry rule: the first failure is attempt 1 (waiting_owner). A failure while a hold is
already open (after the owner's replacement) raises the attempt and sets ``blocked``.
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from . import db, extract, pipeline, validate
from .config import get_config

OPEN = ("waiting_owner", "blocked", "retrying")
# closed: resolved (step succeeded), skipped (left out), moved (set aside on the Waiting tab)
CLOSED = ("resolved", "skipped", "moved")
STEPS = ("download", "validate", "extract", "classify")
STOPPED = "Failed again after replacement; stopped. "


class HoldError(Exception):
    """An owner action is not possible (message is shown to the user as is)."""


@dataclass
class ResumeResult:
    """What resume did for one company-year."""
    symbol: str
    fy: str
    stage: str
    message: str


# ------------------------------------------------------------------ queries
def open_hold(conn: sqlite3.Connection, symbol: str, fy: str) -> sqlite3.Row | None:
    """The open hold of a company-year, or None."""
    return conn.execute(
        f"SELECT * FROM holds WHERE symbol = ? AND fy = ? AND status IN "
        f"({','.join('?' * len(OPEN))}) ORDER BY id DESC LIMIT 1",
        (symbol.upper(), fy, *OPEN)).fetchone()


def list_holds(conn: sqlite3.Connection, status: str | list[str] | None = None,
               symbol: str | None = None) -> list[sqlite3.Row]:
    """Holds, newest first; default = open ones (waiting_owner, blocked, retrying)."""
    statuses = [status] if isinstance(status, str) else list(status or OPEN)
    sql = f"SELECT * FROM holds WHERE status IN ({','.join('?' * len(statuses))})"
    params: list = list(statuses)
    if symbol:
        sql += " AND symbol = ?"
        params.append(symbol.upper())
    return conn.execute(sql + " ORDER BY id DESC", params).fetchall()


def has_open_hold(conn: sqlite3.Connection, symbol: str, fy: str | None = None) -> bool:
    """True when the company (optionally one year) has an open hold."""
    sql = f"SELECT 1 FROM holds WHERE symbol = ? AND status IN ({','.join('?' * len(OPEN))})"
    params: list = [symbol.upper(), *OPEN]
    if fy:
        sql += " AND fy = ?"
        params.append(fy)
    return conn.execute(sql, params).fetchone() is not None


def summary_line(conn: sqlite3.Connection) -> str | None:
    """'N company-years on hold (reason n, ...)' for the end of a run, or None."""
    rows = conn.execute(f"SELECT reason, COUNT(*) n FROM holds WHERE status IN "
                        f"({','.join('?' * len(OPEN))}) GROUP BY reason ORDER BY n DESC",
                        OPEN).fetchall()
    if not rows:
        return None
    total = sum(r["n"] for r in rows)
    parts = ", ".join(f"{r['reason']} {r['n']}" for r in rows)
    return f"{total} company-years on hold ({parts}). List them: python cli.py holds"


# ------------------------------------------------------------------ create / close
def _set_stage(conn: sqlite3.Connection, symbol: str, fy: str, stage: str, message: str) -> None:
    company = db.company_by_symbol(conn, symbol)
    if company is not None:
        db.set_stage(conn, company["id"], fy, stage, message, commit=False)


def hold(conn: sqlite3.Connection, symbol: str, fy: str, step: str, reason: str,
         detail: str, action_needed: str) -> sqlite3.Row:
    """Record a failure. First failure: new hold, attempt 1, waiting_owner. Failure while a
    hold is open: same hold, attempt + 1, blocked. Sets the stage to on_hold. Commits."""
    if step not in STEPS:
        raise ValueError(f"unknown hold step {step}")
    symbol = symbol.upper()
    current = open_hold(conn, symbol, fy)
    if current is None:
        hold_id = conn.execute(
            "INSERT INTO holds (symbol, fy, step, attempt, reason, detail, action_needed, "
            "status, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (symbol, fy, step, 1, reason, detail, action_needed, "waiting_owner",
             db.now())).lastrowid
    else:
        hold_id = current["id"]
        action = (f"Choose one: place another file and run: python cli.py resume {symbol} "
                  f"--fy {fy} | continue anyway: python cli.py resume {symbol} --fy {fy} "
                  f"--force | leave it out: python cli.py skip {symbol} --fy {fy}")
        if step == "classify":
            action += (f" | give the sectors yourself: python cli.py set-sectors {symbol} "
                       f"--fy {fy} --file my_sectors.json")
        conn.execute("UPDATE holds SET step = ?, attempt = attempt + 1, reason = ?, detail = ?, "
                     "action_needed = ?, status = 'blocked' WHERE id = ?",
                     (step, reason, STOPPED + detail, action, hold_id))
    row = conn.execute("SELECT * FROM holds WHERE id = ?", (hold_id,)).fetchone()
    _set_stage(conn, symbol, fy, "on_hold",
               f"HOLD #{hold_id} {step}/{reason} ({row['status']}): {row['detail']}. "
               f"Next: {row['action_needed']}")
    conn.commit()
    write_report(conn)
    return row


def resolve(conn: sqlite3.Connection, symbol: str, fy: str, note: str | None = None,
            commit: bool = True, status: str = "resolved") -> int:
    """Close the open hold of a company-year after its step succeeded (or, with
    status='moved', when the owner sets it aside on the Waiting tab). Returns count."""
    if status not in CLOSED:
        raise ValueError(f"not a closed hold status: {status}")
    current = open_hold(conn, symbol, fy)
    if current is None:
        return 0
    conn.execute("UPDATE holds SET status = ?, resolved_at = ?, owner_note = CASE "
                 "WHEN ? IS NULL THEN owner_note WHEN owner_note IS NULL THEN ? "
                 "ELSE owner_note || '; ' || ? END WHERE id = ?",
                 (status, db.now(), note, note, note, current["id"]))
    if commit:
        conn.commit()
    write_report(conn)
    return 1


def skip(conn: sqlite3.Connection, symbol: str, fy: str, note: str | None = None) -> sqlite3.Row:
    """Close the hold and leave the company-year out (stage skipped)."""
    current = open_hold(conn, symbol, fy)
    if current is None:
        raise HoldError(f"{symbol.upper()} {fy}: no open hold. See: python cli.py holds")
    conn.execute("UPDATE holds SET status = 'skipped', resolved_at = ?, owner_note = ? "
                 "WHERE id = ?", (db.now(), note or "skipped by owner", current["id"]))
    _set_stage(conn, symbol, fy, "skipped", f"Left out by the owner (hold #{current['id']}, "
                                            f"{current['reason']})")
    conn.commit()
    write_report(conn)
    return current


def add_note(conn: sqlite3.Connection, hold_id: int, note: str) -> None:
    """Store the owner's note on a hold."""
    conn.execute("UPDATE holds SET owner_note = ? WHERE id = ?", (note.strip() or None, hold_id))
    conn.commit()
    write_report(conn)


# ------------------------------------------------------------------ holds_report.md
STEP_TITLES = {"download": "1. Download (fetching the report from NSE)",
               "validate": "2. PDF checks (before extracting)",
               "extract": "3. Extract (pages for the AI step)",
               "classify": "4. Classify and import (sectors and revenue)"}

REASON_HELP = {
    "download_failed": "The report could not be fetched: NSE failed after all tries, and so "
                       "did Screener (when the Screener fallback is on).",
    "not_filed_anywhere": "Neither NSE nor Screener lists an annual report for this year.",
    "not_on_nse": "NSE lists no annual report for this year.",
    "pdf_corrupt": "The PDF is damaged or cut off; it cannot be read properly.",
    "pdf_incomplete": "The file on disk is not the size NSE announced (cut off or replaced).",
    "pages_too_few": "The PDF has too few pages for an annual report (maybe only a part or a "
                     "notice).",
    "wrong_report": "The company name or the year was not found on the first pages: another "
                    "company's or another year's report.",
    "no_financials": "No statement of profit and loss was found (maybe only the AGM notice or "
                     "a part of the report).",
    "needs_ocr": "The PDF is scanned images with almost no text; it cannot be read without OCR.",
    "extract_failed": "Extracting pages from the PDF failed.",
    "needs_review": "The extract's coverage check found missing items.",
    "needs_owner": "The AI could not place a business in the sector tree with confidence.",
    "revenue_not_reconciled": "The business revenues do not add up to the company's total "
                              "revenue.",
    "other_too_large": "Too much of the company's revenue would go to Other businesses (not "
                       "split into named businesses).",
    "import_rejected": "The importer refused businesses_<FY>.json (format or tree error).",
}


def write_report(conn: sqlite3.Connection, path: Path | None = None,
                 closed_limit: int = 20) -> Path:
    """Rewrite holds_report.md: open holds grouped by step, each with what failed, why
    and the fix, plus the most recently closed holds. Returns the path."""
    cfg = get_config()
    path = Path(path or cfg.paths.holds_report)
    rows = list_holds(conn)
    by_step = {s: [h for h in rows if h["step"] == s] for s in STEPS}
    counts = ", ".join(f"{s} {len(v)}" for s, v in by_step.items() if v)
    out = ["# Holds report: what is failing and how to fix it", "",
           f"Updated {db.now()} · **{len(rows)} open holds**" + (f" ({counts})" if counts else ""),
           "",
           "Each item stopped at one step. Do the fix, then run the command in it. This file is "
           "rewritten after every fetch, extract, import, resume, skip and set-sectors "
           "(also: `python cli.py holds`).", ""]
    if not rows:
        out += ["Nothing is on hold. ✔", ""]
    for step in STEPS:
        items = by_step[step]
        if not items:
            continue
        out += [f"## {STEP_TITLES[step]} ({len(items)})", ""]
        for h in sorted(items, key=lambda r: (r["symbol"], r["fy"])):
            state = {"blocked": "**BLOCKED** (failed again after your replacement)",
                     "waiting_owner": "waiting for you",
                     "retrying": "retrying (sent back to the AI step)"}.get(h["status"],
                                                                            h["status"])
            out += [f"### {h['symbol']} {h['fy']} — `{h['reason']}`", "",
                    f"- **Status:** {state} · attempt {h['attempt']} · hold #{h['id']} since "
                    f"{h['created_at']}",
                    f"- **Meaning:** {REASON_HELP.get(h['reason'], h['reason'])}",
                    f"- **What failed:** {h['detail'] or '-'}",
                    f"- **Fix:** {h['action_needed']}"]
            if h["status"] in ("waiting_owner", "blocked"):
                out.append(f"- **Other choices:** continue anyway: `python cli.py resume "
                           f"{h['symbol']} --fy {h['fy']} --force` · leave it out: "
                           f"`python cli.py skip {h['symbol']} --fy {h['fy']}`")
            if h["owner_note"]:
                out.append(f"- **Your note:** {h['owner_note']}")
            out.append("")
    closed = conn.execute("SELECT * FROM holds WHERE status IN ('resolved', 'skipped', 'moved') "
                          "ORDER BY resolved_at DESC, id DESC LIMIT ?",
                          (closed_limit,)).fetchall()
    if closed:
        out += [f"## Recently closed (last {len(closed)})", "",
                "| # | Company | FY | Step | Reason | Closed as | When | Note |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        out += [f"| {h['id']} | {h['symbol']} | {h['fy']} | {h['step']} | {h['reason']} | "
                f"{h['status']} | {h['resolved_at'] or ''} | "
                f"{(h['owner_note'] or '').replace('|', '/')} |" for h in closed]
        out.append("")
    path.write_text("\n".join(out), encoding="utf-8")
    return path


def pause_all() -> bool:
    """True when the whole run must stop at the first hold (config holds.pause_all)."""
    return bool(get_config().holds.pause_all)


# ------------------------------------------------------------------ actions per step
def report_path_hint(symbol: str, fy: str) -> str:
    return f"data/{symbol.upper()}/annual_report_{fy}.pdf"


def _replace_action(symbol: str, fy: str, url: str | None = None) -> str:
    where = f"Download {url} yourself" if url else \
        "Download the annual report yourself (NSE or the company website)"
    return (f"{where} and save it as {report_path_hint(symbol, fy)}, then run: "
            f"python cli.py resume {symbol.upper()} --fy {fy}")


def hold_download(conn: sqlite3.Connection, symbol: str, fy: str, url: str | None,
                  detail: str) -> sqlite3.Row:
    """Step 1: the download failed after all retries."""
    if "NSE's file is damaged" in detail:  # same broken file on every try
        sym = symbol.upper()
        action = (f"NSE's copy is broken (the same on every try), so downloading it again "
                  f"will not help. Get the {fy} annual report from the company's website "
                  f"(Investors > Annual Reports) or from bseindia.com, save it as "
                  f"{report_path_hint(sym, fy)}, then run: python cli.py resume {sym} --fy {fy}")
        return hold(conn, symbol, fy, "download", "download_failed", detail, action)
    return hold(conn, symbol, fy, "download", "download_failed", detail,
                _replace_action(symbol, fy, url))


def hold_fetch_failed(conn: sqlite3.Connection, symbol: str, fy: str, reason: str,
                      detail: str) -> sqlite3.Row:
    """Step 1 with the Screener fallback: NSE and Screener both failed (download_failed), or neither
    lists the report (not_filed_anywhere). `detail` says what each site returned."""
    sym = symbol.upper()
    action = (f"Download the report yourself, save it as {report_path_hint(sym, fy)}, "
              f"then run: python cli.py resume {sym} --fy {fy}")
    return hold(conn, sym, fy, "download", reason, detail, action)


NOT_ON_NSE = "Not on NSE: NSE lists no annual report for this year"


def hold_not_filed(conn: sqlite3.Connection, symbol: str, fy: str) -> sqlite3.Row:
    """Step 1: NSE has no report for this year. It waits on hold like a failed download:
    the owner uploads the report or skips the year."""
    sym = symbol.upper()
    action = (f"Get the {fy} annual report from the company's website (Investors > Annual "
              f"Reports) or bseindia.com and upload it (saved as {report_path_hint(sym, fy)}, "
              f"then: python cli.py resume {sym} --fy {fy}). If the company published none "
              f"(e.g. listed later), skip it: python cli.py skip {sym} --fy {fy}")
    return hold(conn, sym, fy, "download", "not_on_nse", NOT_ON_NSE, action)


def hold_unfiled(conn: sqlite3.Connection) -> list[str]:
    """Put every 'not_filed' company-year that has no hold yet on hold (older runs)."""
    rows = conn.execute("SELECT c.symbol, p.fiscal_year FROM pipeline_status p JOIN companies c "
                        "ON c.id = p.company_id WHERE p.stage = 'not_filed'").fetchall()
    done = []
    for sym, fy in rows:
        if not has_open_hold(conn, sym, fy):
            hold_not_filed(conn, sym, fy)
            done.append(f"{sym} {fy}")
    return done


STUCK = "download_interrupted"


def hold_stuck(conn: sqlite3.Connection, symbols: set[str] | None = None,
               min_age_minutes: float = 0) -> list[str]:
    """Put on hold every company-year whose download started but never finished: stage
    'pending' with a message (a try was made), no report on disk and no open hold. Such a
    year is left behind when a fetch is stopped, crashes, or ends at its --limit after
    reopening years for Screener; without a hold it would show nowhere. `symbols` limits
    the check; `min_age_minutes` skips rows a fetch in another process may still be on.
    The hold (download_interrupted) does not block fetching: the next fetch retries it."""
    from datetime import datetime, timedelta
    rows = conn.execute(
        "SELECT c.symbol, p.fiscal_year, p.message, p.updated_at FROM pipeline_status p "
        "JOIN companies c ON c.id = p.company_id WHERE p.stage = 'pending' "
        "AND p.message IS NOT NULL AND p.message != '' AND p.report_path IS NULL "
        "ORDER BY c.symbol, p.fiscal_year").fetchall()
    cutoff = datetime.now() - timedelta(minutes=min_age_minutes)
    done = []
    for sym, fy, message, updated in rows:
        if symbols is not None and sym not in symbols:
            continue
        if min_age_minutes and updated and datetime.fromisoformat(updated) > cutoff:
            continue
        if has_open_hold(conn, sym, fy):
            continue
        if any(f.stat().st_size > 0 for f in
               (get_config().paths.data / sym).glob(f"annual_report_{fy}.*")
               if f.suffix.lower() in (".pdf", ".zip")):
            continue   # the file arrived (e.g. an upload): not stuck
        detail = (f"The download did not finish (last step: {message}, at {updated}); "
                  f"no report is on disk. The run was stopped, ended at its limit, or crashed")
        action = (f"Nothing to do: the next fetch tries it again. To try now: click Retry "
                  f"download, or run: python cli.py fetch --symbols {sym}. Or upload the report "
                  f"yourself (saved as {report_path_hint(sym, fy)}, then: python cli.py resume "
                  f"{sym} --fy {fy})")
        hold(conn, sym, fy, "download", STUCK, detail, action)
        done.append(f"{sym} {fy}")
    return done


def release_stuck(conn: sqlite3.Connection, pairs: list[tuple[str, str]]) -> list[str]:
    """A fetch is about to try these company-years: close their download_interrupted holds."""
    done = []
    for sym, fy in pairs:
        h = open_hold(conn, sym, fy)
        if h is not None and h["reason"] == STUCK:
            resolve(conn, sym, fy, "tried again by the next fetch", commit=False)
            _set_stage(conn, sym, fy, "pending", "Retrying download (last try did not finish)")
            done.append(f"{sym} {fy}")
    if done:
        conn.commit()
    return done


def blocks_fetch(conn: sqlite3.Connection, symbol: str, fy: str) -> bool:
    """An open hold stops the fetch, except download_interrupted (retried automatically);
    so does a year the owner put on the Waiting tab."""
    h = open_hold(conn, symbol, fy)
    if h is not None:
        return h["reason"] != STUCK
    return is_waiting(conn, symbol, fy)


def is_waiting(conn: sqlite3.Connection, symbol: str, fy: str) -> bool:
    """The owner set this company-year aside on the Waiting tab: nothing runs for it."""
    return conn.execute(
        "SELECT 1 FROM pipeline_status p JOIN companies c ON c.id = p.company_id "
        "WHERE c.symbol = ? AND p.fiscal_year = ? AND p.stage = 'waiting'",
        (symbol.upper(), fy)).fetchone() is not None


def _classify_action(symbol: str, fy: str) -> str:
    return (f"A: fix data/{symbol}/pages_{fy}.txt (or businesses_{fy}.json), then run: "
            f"python cli.py resume {symbol} --fy {fy}. B: give the sectors yourself: "
            f"python cli.py set-sectors {symbol} --fy {fy} --file my_sectors.json")


def hold_classify(conn: sqlite3.Connection, symbol: str, fy: str, reason: str,
                  detail: str) -> sqlite3.Row:
    """Step 4: the AI asked for the owner, revenues do not reconcile, or import refused."""
    return hold(conn, symbol, fy, "classify", reason, detail,
                _classify_action(symbol.upper(), fy))


def _coverage_needs_review(symbol: str, fy: str) -> str | None:
    """Reason from coverage_<FY>.json when its status is needs_review (Extraction v2)."""
    path = get_config().paths.data / symbol / f"coverage_{fy}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return f"{path.name} does not parse"
    if data.get("status") != "needs_review":
        return None
    return data.get("reason") or "coverage report says needs_review"


def check_and_extract(conn: sqlite3.Connection, symbol: str, fy: str, force: bool = False,
                      force_checks: bool = False) -> str:
    """Steps 2-3: validate the PDF, then extract. Failures become holds.

    Returns the new stage (extracted, needs_ocr, on_hold, ...). ``force`` re-extracts
    an already extracted year; ``force_checks`` continues past failed checks.
    Raises extract.ExtractError when the company or the PDF is missing.
    """
    cfg = get_config()
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        raise extract.ExtractError(f"{symbol}: not in companies table. Run: python cli.py init-db")
    symbol = company["symbol"]
    status = db.get_stage(conn, company["id"], fy)
    folder = cfg.paths.data / symbol
    if status and status["stage"] in ("on_hold", "skipped", "waiting"):
        return status["stage"]       # only the owner moves it: resume / skip / Waiting tab
    if status and status["stage"] == "imported" and not force:
        return "imported"            # done; may have no pages file (owner's own sectors)
    if status and status["stage"] not in extract.REPROCESS_STAGES and \
            (folder / f"pages_{fy}.txt").exists() and not force:
        return status["stage"]
    paths = extract.report_parts(folder, fy)
    if not paths:  # same message and behaviour as the extractor
        return extract.extract_company(conn, symbol, fy, force=True)
    from . import ocr, remote_extract
    from .report_context import ReportContext
    try:
        if remote_extract.enabled():
            # an OCR worker runs the checks and the extraction; the outcome is applied here
            outcome = remote_extract.run(conn, company, fy, paths, force_checks=force_checks)
        else:
            ctx = ReportContext(symbol, fy, paths)   # native text read once for both steps
            outcome = remote_extract.run_steps(conn, symbol, fy, paths, force_checks, ctx)
    except ocr.OcrPending as e:
        return _ocr_waiting(conn, company["id"], symbol, fy, e, cfg.rel(paths[0]))
    if outcome["kind"] == "validate_failed":
        hold(conn, symbol, fy, "validate", outcome["code"],
             f"{cfg.rel(paths[0])}: {outcome['detail']}", _replace_action(symbol, fy))
        return "on_hold"
    if outcome["kind"] == "extract_error":
        hold(conn, symbol, fy, "extract", "extract_failed", outcome["message"],
             _replace_action(symbol, fy))
        return "on_hold"
    stage = outcome["stage"]
    if stage == "extracted" and not force_checks:
        review = _coverage_needs_review(symbol, fy)
        if review:
            hold(conn, symbol, fy, "extract", "needs_review", review,
                 f"Check data/{symbol}/coverage_{fy}.json and pages_{fy}.txt. Then: "
                 f"python cli.py resume {symbol} --fy {fy} --force to continue, or place "
                 f"another report and run: python cli.py resume {symbol} --fy {fy}")
            return "on_hold"
    resolve(conn, symbol, fy, "continued past failed checks (--force)" if force_checks else None)
    return stage


OCR_WAIT_STAGES = ("ocr_pending", "ocr_processing")


def _ocr_waiting(conn: sqlite3.Connection, company_id: int, symbol: str, fy: str,
                 e: Exception, report_path: str | None) -> str:
    """Remote OCR of the report is not finished: a machine stage, not an owner hold.
    The report is picked up again by drain_ocr_pending (extract job, API startup)."""
    stage = getattr(e, "stage", "ocr_pending")
    db.set_stage(conn, company_id, fy, stage, f"Waiting for OCR workers: {e}", report_path)
    return stage


def ocr_waiting_reports(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(symbol, fy, stage) of every report waiting for remote OCR."""
    return [(r["symbol"], r["fiscal_year"], r["stage"]) for r in conn.execute(
        "SELECT c.symbol, p.fiscal_year, p.stage FROM pipeline_status p JOIN companies c "
        "ON c.id = p.company_id WHERE p.stage IN (?, ?) ORDER BY c.symbol, p.fiscal_year",
        OCR_WAIT_STAGES)]


def _forced_by_owner(conn: sqlite3.Connection, symbol: str, fy: str) -> bool:
    """The report waits for OCR after the owner resumed it past failed checks."""
    h = open_hold(conn, symbol, fy)
    return bool(h is not None and h["status"] == "retrying"
                and "forced by owner" in (h["owner_note"] or ""))


def drain_ocr_pending(conn: sqlite3.Connection, on_item=None, should_stop=None,
                      max_seconds: float | None = None) -> list[tuple[str, str, str]]:
    """Finish every report waiting for remote OCR whose OCR tasks are all done (or failed
    for good), until none is left, ``should_stop()`` or ``max_seconds``. Survives restarts:
    the state is in pipeline_status and ocr_tasks, not in memory. Returns
    [(symbol, fy, new stage)]."""
    import time
    from . import ocr
    if not ocr.remote():
        return []
    from .azure_cloud import coordinator
    coord = coordinator.get()
    poll = float(get_config().ocr.remote.result_poll_interval_seconds)
    start = time.monotonic()
    out = []
    while True:
        coord.pump()
        waiting = ocr_waiting_reports(conn)
        if not waiting:
            return out
        progressed = False
        for symbol, fy, _stage in waiting:
            if should_stop and should_stop():
                return out
            company = db.company_by_symbol(conn, symbol)
            if company is None or not coord.report_ready(company["id"], fy):
                continue
            from . import locks
            with locks.symbol_lock(symbol), ocr.remote_wait(0):
                try:
                    stage = check_and_extract(conn, symbol, fy,
                                              force_checks=_forced_by_owner(conn, symbol, fy))
                except extract.ExtractError as e:
                    hold(conn, symbol, fy, "extract", "extract_failed", str(e),
                         _replace_action(symbol, fy))
                    stage = "on_hold"
            if stage in OCR_WAIT_STAGES:
                continue          # picture OCR was planned after the checks passed
            progressed = True
            out.append((symbol, fy, stage))
            if on_item:
                on_item(symbol, fy, stage)
        if should_stop and should_stop():
            return out
        if max_seconds is not None and time.monotonic() - start >= max_seconds:
            return out
        if not progressed:
            time.sleep(poll)


OCR_REASONS = ("needs_ocr", "no_financials", "wrong_report", "pages_too_few", "pdf_corrupt")


def recheck_with_ocr(conn: sqlite3.Connection, symbols: set[str] | None = None,
                     on_item=None) -> list[tuple[str, str, str]]:
    """Check again every open report hold that OCR or newer checks may fix (holds made
    before OCR existed, or while Tesseract was missing). The checks run again (OCR'd pages
    are cached); when the result is the same, the hold is left alone. Otherwise the old
    hold is closed and the report checked as new, so a failure makes a fresh hold
    (attempt 1), not a 'failed again' one. Returns [(symbol, fy, new stage)]."""
    from . import ocr
    if not ocr.available():
        return []
    cfg = get_config()
    rows = [h for h in list_holds(conn, ["waiting_owner", "blocked"])
            if h["step"] == "validate" and h["reason"] in OCR_REASONS
            and (symbols is None or h["symbol"] in symbols)]
    out = []
    for h in rows:
        symbol, fy = h["symbol"], h["fy"]
        paths = extract.report_parts(cfg.paths.data / symbol, fy)
        if not paths:
            continue
        try:
            result = validate.validate_report(conn, symbol, fy, paths)
        except ocr.OcrPending:            # remote OCR still reading: the hold stays for now
            if on_item:
                on_item(symbol, fy, "ocr_pending")
            continue
        except Exception as e:            # unreadable file: the hold stays as it is
            import logging
            logging.getLogger(__name__).warning("OCR re-check %s %s failed: %s", symbol, fy, e)
            if on_item:
                on_item(symbol, fy, f"not re-checked ({type(e).__name__}: {e})")
            continue
        old = (h["detail"] or "").replace(STOPPED, "")
        if not result.ok and result.detail() in old:
            continue                      # same failure as before: nothing new
        company = db.company_by_symbol(conn, symbol)
        if company is None:
            continue
        resolve(conn, symbol, fy, "re-checked with OCR")
        db.set_stage(conn, company["id"], fy, "downloaded",
                     f"Re-checking with OCR (hold #{h['id']})", cfg.rel(paths[0]))
        try:
            stage = check_and_extract(conn, symbol, fy, force=True)
        except extract.ExtractError as e:
            hold(conn, symbol, fy, "extract", "extract_failed", str(e),
                 _replace_action(symbol, fy))
            stage = "on_hold"
        out.append((symbol, fy, stage))
        if on_item:
            on_item(symbol, fy, stage)
    return out


# ------------------------------------------------------------------ owner actions
def resume(conn: sqlite3.Connection, symbol: str, fy: str, force: bool = False,
           note: str | None = None) -> ResumeResult:
    """Run again from the step that failed, using the files now on disk."""
    cfg = get_config()
    symbol = symbol.upper()
    current = open_hold(conn, symbol, fy)
    if current is None:
        raise HoldError(f"{symbol} {fy}: no open hold. See: python cli.py holds")
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        raise HoldError(f"{symbol}: not in the companies table. Run: python cli.py init-db")
    owner_note = "; ".join(x for x in (note, "forced by owner" if force else None) if x) or None
    conn.execute("UPDATE holds SET owner_note = COALESCE(?, owner_note) WHERE id = ?",
                 (owner_note, current["id"]))

    if current["step"] == "classify":
        return _resume_classify(conn, company, fy, current, force)

    paths = extract.report_parts(cfg.paths.data / symbol, fy)
    if not paths:
        conn.commit()
        return ResumeResult(symbol, fy, "on_hold",
                            f"No report file at {report_path_hint(symbol, fy)} yet. "
                            f"{current['action_needed']}")
    conn.execute("UPDATE holds SET status = 'retrying' WHERE id = ?", (current["id"],))
    # the owner's file replaces the download: its size is no longer known (check V2)
    db.set_stage(conn, company["id"], fy, "downloaded", f"Resumed by owner (hold "
                 f"#{current['id']})", cfg.rel(paths[0]), commit=False)
    conn.execute("UPDATE pipeline_status SET expected_bytes = NULL, report_deleted_at = NULL "
                 "WHERE company_id = ? AND fiscal_year = ?", (company["id"], fy))
    conn.commit()
    try:
        stage = check_and_extract(conn, symbol, fy, force=True, force_checks=force)
    except extract.ExtractError as e:
        hold(conn, symbol, fy, "extract", "extract_failed", str(e), _replace_action(symbol, fy))
        stage = "on_hold"
    row = db.get_stage(conn, company["id"], fy)
    return ResumeResult(symbol, fy, stage, row["message"] or "")


def _resume_classify(conn: sqlite3.Connection, company: sqlite3.Row, fy: str,
                     current: sqlite3.Row, force: bool) -> ResumeResult:
    """Classify hold: re-import a businesses file the owner fixed, else re-queue for the AI."""
    from . import importer
    symbol = company["symbol"]
    path = get_config().paths.data / symbol / f"businesses_{fy}.json"
    conn.execute("UPDATE holds SET status = 'retrying' WHERE id = ?", (current["id"],))
    conn.commit()
    edited = path.exists() and path.stat().st_mtime > _timestamp(current["created_at"])
    if edited or force:
        if not path.exists():
            hold_classify(conn, symbol, fy, current["reason"], f"{path.name} not found")
            return ResumeResult(symbol, fy, "on_hold", f"{path.name} not found")
        r = importer.import_file(conn, path, replace_manual=True, force=force)
        row = db.get_stage(conn, company["id"], fy)
        return ResumeResult(symbol, fy, row["stage"], r.summary())
    line = pipeline.requeue(conn, company["id"], fy)
    return ResumeResult(symbol, fy, "queued_ai",
                        f"'{line}' is back in queue.txt. Tell Claude: "
                        f"{pipeline.VSCODE_INSTRUCTION}, then run: python cli.py import --all")


def _timestamp(text: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(text).timestamp()


def set_sectors(conn: sqlite3.Connection, symbol: str, fy: str, source: Path | str | dict
                ) -> "importer.ImportResult":  # noqa: F821
    """Way B: import the owner's own classification (source = owner).

    The file uses the businesses_<FY>.json format; only business_name and path (level,
    name) are required. New tree nodes it names are created without a proposal. The
    file is saved as data/<SYMBOL>/businesses_<FY>.json (previous file kept as .bak).
    """
    from . import importer
    cfg = get_config()
    symbol = symbol.upper()
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        raise HoldError(f"{symbol}: not in the companies table. Run: python cli.py init-db")
    if isinstance(source, dict):
        data = source
    else:
        try:
            data = json.loads(Path(source).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as e:
            raise HoldError(f"{symbol} {fy}: cannot read {source}: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("businesses"), list) \
            or not data["businesses"]:
        raise HoldError(f"{symbol} {fy}: the file needs a 'businesses' list with at least one "
                        "business (business_name and path).")
    data = dict(data, symbol=symbol, fiscal_year=fy, source="owner")
    data.pop("needs_owner", None)
    for b in data["businesses"]:
        if not isinstance(b, dict) or not b.get("business_name") or not b.get("path"):
            raise HoldError(f"{symbol} {fy}: every business needs business_name and path.")
    folder = cfg.paths.data / symbol
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"businesses_{fy}.json"
    if target.exists():
        target.replace(target.with_suffix(".json.bak"))
    target.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    result = importer.import_file(conn, target, replace_manual=True)
    if result.status == "imported":
        resolve(conn, symbol, fy, "sectors given by owner (set-sectors)")
    return result


# ------------------------------------------------------------------ files added by hand
LATER_STAGES = ("extracted", "needs_ocr", "queued_ai", "ai_done", "imported", "import_failed")


def file_time(path: Path | os.DirEntry) -> float:
    """When a file arrived: the later of its modified time and its creation time (a copy
    made in Explorer keeps the original modified time, but gets a new creation time)."""
    st = path.stat()
    return max(st.st_mtime, getattr(st, "st_birthtime", st.st_ctime))


def _ts(text: str | None) -> float:
    return _timestamp(text) if text else 0.0


def new_report_file(conn: sqlite3.Connection, symbol: str, fy: str) -> str | None:
    """Why a report PDF on disk still has to be processed, or None.

    "resume"   an open download/validate/extract hold and the owner's file is there
               (for validate/extract holds: a file newer than the hold)
    "added"    no usable stage yet (not filed on NSE, download error, skipped earlier)
    "replaced" the year was extracted before, but the PDF is newer than pages_<FY>.txt
    """
    cfg = get_config()
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        return None
    folder = cfg.paths.data / company["symbol"]
    parts = extract.report_parts(folder, fy)
    if not parts:
        return None
    newest = max(file_time(p) for p in parts)
    current = open_hold(conn, company["symbol"], fy)
    if current is not None:
        if current["status"] in ("waiting_owner", "blocked") and \
                current["step"] in ("download", "validate", "extract") and \
                (current["step"] == "download" or newest > _ts(current["created_at"]) + 1):
            return "resume"
        return None
    status = db.get_stage(conn, company["id"], fy)
    stage = status["stage"] if status else None
    if stage == "waiting":
        return None          # set aside by the owner: picked up after moving it back
    if stage in (None, "pending", "not_filed"):
        return "added"
    if stage == "skipped":
        return "added" if newest > _ts(status["updated_at"]) + 1 else None
    if stage in LATER_STAGES:
        pages = folder / f"pages_{fy}.txt"
        if not pages.exists() or newest > pages.stat().st_mtime:
            return "replaced"
    return None


def _nothing_new(files: dict[str, os.DirEntry], fy: str, stage: str | None, held: bool) -> bool:
    """Quick answer from one folder listing: True only when new_report_file() would surely
    return None (no report file, or extracted from this very file). Anything else is left
    to new_report_file()."""
    reports = [e for name, e in files.items() if name.startswith(f"annual_report_{fy}")]
    if not reports:
        return True
    pages = files.get(f"pages_{fy}.txt")
    return (not held and stage in LATER_STAGES and pages is not None
            and max(file_time(e) for e in reports) <= pages.stat().st_mtime)


def new_report_files(conn: sqlite3.Connection, symbols: set[str] | None = None,
                     years: list[str] | None = None) -> list[tuple[str, str, str]]:
    """(symbol, fy, why) for every report PDF in data/ that the pipeline has not used."""
    cfg = get_config()
    out = []
    if not cfg.paths.data.exists():
        return out
    stages = {(r[0], r[1]): r[2] for r in conn.execute(
        "SELECT c.symbol, p.fiscal_year, p.stage FROM pipeline_status p "
        "JOIN companies c ON c.id = p.company_id")}
    held = {(r["symbol"], r["fy"]) for r in list_holds(conn)}
    with os.scandir(cfg.paths.data) as it:
        folders = sorted((e for e in it if e.is_dir()), key=lambda e: e.name)
    for folder in folders:
        sym = folder.name.upper()
        if symbols and sym not in symbols:
            continue
        with os.scandir(folder.path) as it:
            files = {e.name: e for e in it if e.name.startswith(("annual_report_", "pages_"))}
        for fy in years or cfg.years:
            if _nothing_new(files, fy, stages.get((sym, fy)), (sym, fy) in held):
                continue
            why = new_report_file(conn, sym, fy)
            if why:
                out.append((sym, fy, why))
    return out


def use_new_file(conn: sqlite3.Connection, symbol: str, fy: str, why: str) -> str:
    """Check and extract a report the owner added; returns the new stage."""
    cfg = get_config()
    if why == "resume":
        return resume(conn, symbol, fy, note="file placed by owner (picked up by extract)").stage
    company = db.company_by_symbol(conn, symbol)
    parts = extract.report_parts(cfg.paths.data / company["symbol"], fy)
    label = "replaced by hand" if why == "replaced" else "added by hand"
    db.set_stage(conn, company["id"], fy, "downloaded", f"Report {label}", cfg.rel(parts[0]),
                 commit=False)
    conn.execute("UPDATE pipeline_status SET expected_bytes = NULL, report_deleted_at = NULL "
                 "WHERE company_id = ? AND fiscal_year = ?", (company["id"], fy))
    conn.commit()
    return check_and_extract(conn, symbol, fy, force=True)


def extract_targets(conn: sqlite3.Connection, symbols: set[str] | None = None,
                    years: list[str] | None = None) -> list[tuple[str, str, str]]:
    """Everything `extract` should do: downloaded years ("downloaded") plus report files
    added or replaced by hand (see new_report_file), sorted by symbol, FY26 first."""
    cfg = get_config()
    years = years or list(cfg.years)
    rows = conn.execute("SELECT c.symbol, p.fiscal_year FROM pipeline_status p JOIN companies c "
                        "ON c.id = p.company_id WHERE p.stage = 'downloaded'").fetchall()
    found = {(r["symbol"], r["fiscal_year"]): "downloaded" for r in rows
             if (not symbols or r["symbol"] in symbols) and r["fiscal_year"] in years}
    for sym, fy, why in new_report_files(conn, symbols, years):
        found[(sym, fy)] = why
    return sorted(((s, f, w) for (s, f), w in found.items()), key=lambda t: (t[0], -int(t[1][2:])))


def extract_one(conn: sqlite3.Connection, symbol: str, fy: str, why: str = "downloaded",
                force: bool = False) -> str:
    """Run one extract target from extract_targets; returns the new stage."""
    if why == "downloaded":
        return check_and_extract(conn, symbol, fy, force=force)
    return use_new_file(conn, symbol, fy, why)
