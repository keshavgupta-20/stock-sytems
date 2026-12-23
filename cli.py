"""Stock sectors: single command-line entry point.

    python cli.py init-db
    python cli.py run --symbols INDOFARM      # fetch -> extract -> queue
    # in VS Code: "Process the queue"
    python cli.py import --all
    python cli.py ui

Failures stop one company-year and go to the owner as holds:
    python cli.py holds                       # what needs you, and what to do
    python cli.py resume SYMBOL --fy FY26     # after placing a file / fixing the extract
    python cli.py skip SYMBOL --fy FY26
    python cli.py set-sectors SYMBOL --fy FY26 --file my_sectors.json

Delete a stock completely (cannot be undone; a dry run is always shown first):
    python cli.py delete-stock SYMBOL [--dry-run] [--yes] [--block] [--prune-empty-nodes]
    python cli.py vacuum                      # compact the database file
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from stocksectors import (cleanup, companies, db, download, extract, holds,  # noqa: E402
                          importer, pipeline, proposals, taxonomy)
from stocksectors.config import get_config  # noqa: E402


def _conn():
    return db.connect(get_config().db_path)


def _symbols(args) -> set[str] | None:
    return {s.upper() for s in args.symbols} if getattr(args, "symbols", None) else None


def _years(args) -> list[str]:
    return [args.fy] if getattr(args, "fy", None) else list(get_config().years)


def _print_holds_summary(conn) -> None:
    report = holds.write_report(conn)
    line = holds.summary_line(conn)
    if line:
        print(f"{line}. Details and fixes: {get_config().rel(report)}")


# ------------------------------------------------------------------ commands
def cmd_init_db(args) -> int:
    cfg = get_config()
    conn = _conn()
    db.ensure_unclassified(conn)
    if not cfg.paths.equity_list.exists():
        print(f"ERROR: {cfg.rel(cfg.paths.equity_list)} not found. Download EQUITY_L.csv from NSE "
              "and put it in the project folder.")
        return 1
    print(f"Loading {cfg.rel(cfg.paths.equity_list)} ...")
    counts = companies.load_companies(conn, cfg.paths.equity_list, _symbols(args))
    total = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    print(f"Database {cfg.rel(cfg.db_path)} ready: {total} companies "
          f"({counts['inserted']} new, {counts['updated']} updated, {counts['skipped']} skipped).")
    return 0


def cmd_fetch(args) -> int:
    conn = _conn()
    try:
        # never waits for you: NSE fails -> Screener; both fail -> on hold, next company
        r = download.fetch_reports(conn, _symbols(args), args.series, args.limit, args.recheck,
                                   args.delay or 1.5)
    except Exception as e:  # NSE unreachable before the first company
        print(f"ERROR: could not reach NSE ({e}). Check your internet connection and run the "
              "same command again (finished downloads are skipped).")
        return 1
    print("Fetch done: " + (", ".join(f"{k} {v}" for k, v in sorted(r.counts.items()))
                            or "nothing to download"))
    _print_holds_summary(conn)
    return 1 if r.stopped else 0


def _extract_targets(conn, args) -> list[tuple[str, str, str]]:
    """(symbol, fy, why): downloaded years plus report files you added or replaced by hand;
    with --force also every year already extracted."""
    if args.force:
        rows = conn.execute(
            "SELECT c.symbol, p.fiscal_year FROM pipeline_status p JOIN companies c ON "
            "c.id = p.company_id WHERE p.stage IN ('downloaded', 'extracted', 'needs_ocr', "
            "'queued_ai', 'ai_done', 'imported', 'import_failed') "
            "ORDER BY c.symbol, p.fiscal_year DESC").fetchall()
        syms, years = _symbols(args), _years(args)
        out = [(r["symbol"], r["fiscal_year"], "downloaded") for r in rows
               if (not syms or r["symbol"] in syms) and r["fiscal_year"] in years]
        have = {(s, f) for s, f, _ in out}
        out += [t for t in holds.new_report_files(conn, syms, years) if t[:2] not in have]
    else:
        out = holds.extract_targets(conn, _symbols(args), _years(args))
    return out[: args.limit] if args.limit else out


WHY_LABEL = {"downloaded": "", "added": " [your file]", "replaced": " [your new file]",
             "resume": " [your file, hold resumed]"}


def cmd_extract(args) -> int:
    import contextlib
    from stocksectors import ocr
    conn = _conn()
    targets = _extract_targets(conn, args)
    counts: dict[str, int] = {}
    # remote OCR: submit every report's OCR first (no waiting), then finish them below
    for i, (sym, fy, why) in enumerate(targets, 1):
        try:
            with ocr.remote_wait(0) if ocr.remote() else contextlib.nullcontext():
                stage = holds.extract_one(conn, sym, fy, why, force=args.force)
            row = db.get_stage(conn, db.company_by_symbol(conn, sym)["id"], fy)
            print(f"[{i}/{len(targets)}] {sym} {fy}{WHY_LABEL.get(why, '')}: {stage} "
                  f"({row['message'] or ''})")
        except (extract.ExtractError, holds.HoldError) as e:
            stage = "error"
            print(f"[{i}/{len(targets)}] ERROR {e}")
        except Exception as e:  # corrupt PDFs etc.
            stage = "error"
            print(f"[{i}/{len(targets)}] ERROR {sym} {fy}: {e}. Re-download with: "
                  f"python cli.py fetch --symbols {sym} --recheck")
        counts[stage] = counts.get(stage, 0) + 1
        if stage == "on_hold" and holds.pause_all():
            print("Stopping at the first hold (holds.pause_all is true).")
            break
    if ocr.remote() and holds.ocr_waiting_reports(conn):
        print(f"Waiting for the OCR workers ({len(holds.ocr_waiting_reports(conn))} reports); "
              "Ctrl+C leaves them waiting (python cli.py ocr drain finishes them later)")
        try:
            for sym, fy, stage in holds.drain_ocr_pending(conn):
                print(f"  {sym} {fy}: {stage}")
                counts[stage] = counts.get(stage, 0) + 1
        except KeyboardInterrupt:
            print("Stopped; the rest stay ocr_pending.")
    print(f"Extracted {len(targets)} symbol-years: " +
          (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to do "
           "(run python cli.py fetch first, or put a report in data/<SYMBOL>/"
           "annual_report_<FY>.pdf)"))
    _print_holds_summary(conn)
    return 0


def cmd_export_taxonomy(args) -> int:
    conn = _conn()
    data = taxonomy.export_taxonomy(conn)
    print(f"Wrote {get_config().rel(get_config().paths.taxonomy_export)}: {len(data['nodes'])} "
          f"nodes, {len(data['pending_proposals'])} pending proposals.")
    return 0


def cmd_add_node(args) -> int:
    """Create a sector (no --parent) or a node under --parent (node id)."""
    conn = _conn()
    try:
        node_id = taxonomy.create_node(conn, args.parent, args.name, args.description,
                                       args.alias or [])
    except taxonomy.TreeError as e:
        print(f"ERROR: {e}")
        return 1
    print(f"Created node #{node_id}: {' > '.join(db.node_path(conn, node_id))}")
    taxonomy.export_taxonomy(conn)
    return 0


def cmd_queue(args) -> int:
    conn = _conn()
    cmd_export_taxonomy(args)
    added = pipeline.build_queue(conn, args.limit or 10, _symbols(args), args.fy)
    for line in added:
        print(f"  queued {line}")
    total = len(pipeline.read_queue())
    if total:
        print(f"\nNow tell Claude in VS Code:\n\n    {pipeline.VSCODE_INSTRUCTION}\n\n"
              f"then run: python cli.py import --all")
    print(f"Queue: {len(added)} added, {total} lines in {get_config().rel(get_config().paths.queue)}.")
    return 0


def cmd_import(args) -> int:
    conn = _conn()
    pipeline.mark_ai_done(conn)
    syms = None if args.all else _symbols(args)
    files = importer.files_to_import(conn, syms, args.fy, include_imported=bool(syms))
    if args.limit:
        files = files[: args.limit]
    ok = failed = 0
    for i, path in enumerate(files, 1):
        r = importer.import_file(conn, path, replace_manual=args.replace_manual)
        print(f"[{i}/{len(files)}] {r.summary()}")
        for msg in r.alerts + r.warnings:
            print(f"      - {msg}")
        if r.status == "imported":
            ok += 1
        else:
            failed += 1
            if r.status == "on_hold" and holds.pause_all():
                print("Stopping at the first hold (holds.pause_all is true).")
                break
    pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE status='pending'").fetchone()[0]
    print(f"Imported {ok} files, {failed} not imported, {pending} proposals pending "
          f"(review: python cli.py proposals or python cli.py ui).")
    _print_holds_summary(conn)
    return 1 if failed else 0


def cmd_proposals(args) -> int:
    conn = _conn()
    rows = conn.execute("SELECT p.*, c.symbol FROM proposals p LEFT JOIN companies c ON "
                        "c.id = p.company_id WHERE p.status = 'pending' ORDER BY "
                        "p.proposed_level, p.id").fetchall()
    for p in rows:
        path = " > ".join(taxonomy.proposal_path(conn, p["id"]))
        ready = "ready" if p["parent_proposal_id"] is None else \
            f"waiting for #{p['parent_proposal_id']}"
        closest = ", ".join(f"{c['path']} ({c['score']})"
                            for c in json.loads(p["closest_matches"] or "[]"))
        print(f"#{p['id']:<5} L{p['proposed_level']} {path}  [{ready}]")
        print(f"       {p['description'] or ''} | from {p['symbol']} {p['fiscal_year']} "
              f"p.{p['evidence_page']} | closest: {closest or '-'}")
    print(f"{len(rows)} pending proposals. Decide with: approve ID | reject ID | "
          f"rename ID \"Name\" | merge ID NODE_ID")
    return 0


def _decide(fn, label: str, *fn_args) -> int:
    conn = _conn()
    try:
        result = fn(conn, *fn_args)
    except proposals.ProposalError as e:
        print(f"ERROR: {e}")
        return 1
    print(f"Proposal #{fn_args[0]} {label} (result: {result}).")
    return 0


def cmd_approve(args) -> int:
    return _decide(proposals.approve, "approved, node", args.id)


def cmd_reject(args) -> int:
    return _decide(proposals.reject, "rejected, proposals rejected", args.id)


def cmd_rename(args) -> int:
    return _decide(proposals.rename, "approved with new name, node", args.id, args.name)


def cmd_merge(args) -> int:
    return _decide(proposals.merge, "merged into node", args.id, args.node_id)


def cmd_status(args) -> int:
    conn = _conn()
    for fy in _years(args):
        counts = pipeline.stage_counts(conn, fy)
        print(f"{fy}: " + ", ".join(f"{k} {v}" for k, v in counts.items() if v))
    pending = conn.execute("SELECT COUNT(*) FROM proposals WHERE status='pending'").fetchone()[0]
    errors = conn.execute(
        "SELECT c.symbol, p.fiscal_year, p.stage, p.message FROM pipeline_status p JOIN "
        "companies c ON c.id = p.company_id WHERE p.stage IN ('import_failed', 'needs_ocr') "
        "OR p.message LIKE 'Download error%' ORDER BY p.updated_at DESC LIMIT 10").fetchall()
    if errors:
        print("Last errors:")
        for e in errors:
            print(f"  {e['symbol']} {e['fiscal_year']} {e['stage']}: {e['message']}")
    companies_n = conn.execute("SELECT COUNT(*) FROM companies").fetchone()[0]
    print(f"{companies_n} companies, {pending} pending proposals, {len(pipeline.read_queue())} "
          f"lines in queue.")
    _print_holds_summary(conn)
    return 0


def cmd_run(args) -> int:
    if not args.symbols:
        print("ERROR: run needs --symbols, e.g. python cli.py run --symbols INDOFARM")
        return 1
    args.series, args.recheck, args.delay, args.force = None, False, None, False
    args.no_ask = getattr(args, "no_ask", False)
    cmd_fetch(args)
    cmd_extract(args)
    return cmd_queue(args)


def cmd_cleanup(args) -> int:
    conn = _conn()
    result = cleanup.cleanup(conn, _symbols(args), dry_run=args.dry_run)
    for path in result.files:
        print(f"  {'would delete' if args.dry_run else 'deleted'} {get_config().rel(path)}")
    for reason in result.skipped:
        print(f"  kept: {reason}")
    verb = "Would delete" if args.dry_run else "Deleted"
    print(f"{verb} {len(result.files)} files, {'would free' if args.dry_run else 'freed'} "
          f"{result.mb} MB.")
    return 0


def cmd_ui(args) -> int:
    """Web UI: React (web/) served by Express (server/), backend FastAPI (api/).

    Installs the npm packages and builds the React app the first time (or with --build).
    --streamlit starts the old Streamlit UI instead.
    """
    if args.streamlit:
        return subprocess.call([sys.executable, "-m", "streamlit", "run", str(ROOT / "app.py")],
                               cwd=str(ROOT))
    import shutil
    npm = shutil.which("npm")
    node = shutil.which("node")
    if not npm or not node:
        print("Node.js 18+ is needed for the web UI (https://nodejs.org). "
              "Or run the old UI: python cli.py ui --streamlit")
        return 1
    for folder in (ROOT / "server", ROOT / "web"):
        if not (folder / "node_modules").exists():
            print(f"Installing npm packages in {folder.name}/ (once)...")
            if subprocess.call([npm, "install", "--no-audit", "--no-fund"], cwd=str(folder)):
                return 1
    if args.build or not (ROOT / "web" / "dist" / "index.html").exists():
        print("Building the React app...")
        if subprocess.call([npm, "run", "build"], cwd=str(ROOT / "web")):
            return 1
    env = dict(os.environ, PORT=str(args.port), PYTHON=sys.executable)
    print(f"Open http://localhost:{args.port}  (Ctrl+C to stop)")
    try:
        return subprocess.call([node, str(ROOT / "server" / "index.js")], cwd=str(ROOT), env=env)
    except KeyboardInterrupt:
        return 0


def cmd_attach_report(args) -> int:
    from stocksectors import manual
    conn = _conn()
    files = []
    for f in args.files:
        path = Path(f)
        if not path.is_file():
            print(f"ERROR: {f} not found.")
            return 1
        files.append((path.name, path.read_bytes()))
    try:
        r = manual.attach_report(conn, args.symbol, args.fy_pos, files,
                                 run_extract=not args.no_extract)
    except manual.ManualReportError as e:
        print(f"ERROR: {e}")
        return 1
    cfg = get_config()
    print(f"{r.symbol} {r.fy}: saved {', '.join(cfg.rel(t) for t in r.files)} ({r.pages} pages)")
    for old in r.replaced:
        print(f"  previous file kept as {cfg.rel(old)}")
    print(f"  stage: {r.stage} ({r.message})")
    if r.stage == "extracted":
        print(f"  next: python cli.py queue --symbols {r.symbol} --fy {r.fy}, then tell Claude: "
              f"{pipeline.VSCODE_INSTRUCTION}")
    return 0 if r.stage in ("extracted", "downloaded") else 1


def cmd_needs_input(args) -> int:
    from stocksectors import manual
    rows = manual.needs_input(_conn(), getattr(args, "fy", None))
    if not rows:
        print("Nothing needs your input.")
        return 0
    for r in rows:
        print(f"  {r['symbol']:<12} {r['fy']}  {r['problem']:<22} {r['message'] or ''}")
    print(f"{len(rows)} company-years need a report from you. Download the PDF yourself, then: "
          "python cli.py attach-report SYMBOL FY FILE.pdf")
    return 0


def cmd_report(args) -> int:
    from stocksectors import report
    cfg = get_config()
    fy = args.fy or cfg.years[0]
    conn = _conn()
    out = Path(args.out or f"sector_report_{fy}.{'csv' if args.csv else 'xlsx'}")
    if args.csv:
        report.businesses(conn, fy).to_csv(out, index=False, encoding="utf-8-sig")
    else:
        out.write_bytes(report.to_excel(conn, fy))
    biz = report.businesses(conn, fy)
    print(f"Wrote {out}: {biz['Symbol'].nunique() if not biz.empty else 0} companies, "
          f"{len(biz)} businesses ({fy}).")
    return 0


def cmd_pages(args) -> int:
    """Search the full report PDF, and add pages to pages_<FY>.txt."""
    try:
        if args.find:
            hits = extract.find_pages(args.symbol, args.fy_pos, args.find)
            included = extract.pages_included(
                get_config().paths.data / args.symbol.upper() / f"pages_{args.fy_pos}.txt")
            for n, snippet in hits:
                mark = "  (already included)" if n in included else ""
                print(f"PAGE {n}{mark}: ...{snippet}...")
            if not hits:
                print("No page matches.")
        if args.add:
            added = extract.add_pages(args.symbol, args.fy_pos, args.add)
            print(f"Added pages {added or 'none (already included or out of range)'} to "
                  f"pages_{args.fy_pos}.txt")
    except extract.ExtractError as e:
        print(f"ERROR: {e}")
        return 1
    return 0


def cmd_holds(args) -> int:
    conn = _conn()
    for item in holds.hold_stuck(conn, min_age_minutes=10):   # fetch stopped or crashed earlier
        print(f"{item}: download did not finish -> on hold (download_interrupted)")
    rows = holds.list_holds(conn, args.status, args.symbol)
    for h in rows:
        print(f"#{h['id']:<4} {h['symbol']:<12} {h['fy']}  {h['step']:<9} attempt {h['attempt']}  "
              f"{h['status']:<13} {h['reason']}")
        if h["detail"]:
            print(f"      {h['detail']}")
        if h["status"] in holds.OPEN:
            print(f"      action: {h['action_needed']}")
        if h["owner_note"]:
            print(f"      note: {h['owner_note']}")
    label = args.status or "open"
    report = holds.write_report(conn)
    print(f"{len(rows)} {label} holds." + ("" if rows else " Nothing needs you.") +
          f" Report with fixes: {get_config().rel(report)}")
    return 0


def _hold_years(conn, symbol: str, fy: str | None) -> list[str]:
    if fy:
        return [fy]
    return sorted({h["fy"] for h in holds.list_holds(conn, symbol=symbol)}, reverse=True)


def cmd_resume(args) -> int:
    conn = _conn()
    years = _hold_years(conn, args.symbol, args.fy)
    if not years:
        print(f"ERROR: {args.symbol.upper()} has no open hold. See: python cli.py holds")
        return 1
    code = 0
    for fy in years:
        try:
            r = holds.resume(conn, args.symbol, fy, force=args.force, note=args.note)
        except (holds.HoldError, extract.ExtractError) as e:
            print(f"ERROR: {e}")
            code = 1
            continue
        print(f"{r.symbol} {r.fy}: {r.stage}. {r.message}")
        if r.stage == "on_hold":
            code = 1
    _print_holds_summary(conn)
    return code


def cmd_recheck(args) -> int:
    from stocksectors import ocr
    if not ocr.available():
        print(f"ERROR: {ocr.unavailable_reason()}")
        return 1
    conn = _conn()
    symbols = {s.upper() for s in args.symbols} if args.symbols else None
    print("Re-checking held reports with OCR (only reports with scanned pages not read yet)...")
    done = holds.recheck_with_ocr(
        conn, symbols, on_item=lambda s, f, st: print(f"  {s} {f}: {st}", flush=True))
    if not done:
        print("Nothing to re-check: no held report has unread scanned pages.")
    _print_holds_summary(conn)
    return 0


def cmd_skip(args) -> int:
    conn = _conn()
    try:
        h = holds.skip(conn, args.symbol, args.fy, args.note)
    except holds.HoldError as e:
        print(f"ERROR: {e}")
        return 1
    print(f"{args.symbol.upper()} {args.fy}: hold #{h['id']} closed; this company-year is "
          "left out (stage skipped).")
    return 0


def cmd_set_sectors(args) -> int:
    conn = _conn()
    try:
        r = holds.set_sectors(conn, args.symbol, args.fy, Path(args.file))
    except holds.HoldError as e:
        print(f"ERROR: {e}")
        return 1
    print(r.summary())
    for msg in r.alerts + r.warnings:
        print(f"      - {msg}")
    return 0 if r.status == "imported" else 1


def _api_base() -> str:
    return os.environ.get("API_URL") or f"http://127.0.0.1:{os.environ.get('API_PORT', '8000')}"


def _api_alive(base: str) -> bool:
    """Is the UI's API running? Then delete-stock goes through it, so the same "a job is
    working on it" check applies and its open log file is rewritten safely."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"{base}/api/health", timeout=1.5) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def _api_call(base: str, method: str, path: str, body: dict | None = None) -> dict:
    import urllib.error
    import urllib.request
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("detail")
        except Exception:  # noqa: BLE001
            detail = str(e)
        raise RuntimeError(detail) from None


def _read_symbols(args) -> list[str]:
    out = [args.symbol] if args.symbol else []
    if args.file:
        for line in Path(args.file).read_text(encoding="utf-8").splitlines():
            line = line.split("#")[0].strip()
            if line:
                out.append(line.split()[0])
    seen: list[str] = []
    for s in out:
        if s.upper() not in seen:
            seen.append(s.upper())
    return seen


def cmd_delete_stock(args) -> int:
    from stocksectors import purge
    symbols = _read_symbols(args)
    if not symbols:
        print("ERROR: give a SYMBOL or --file stocks.txt")
        return 1
    base = _api_base()
    remote = _api_alive(base)
    if remote:
        print(f"(the UI's API is running at {base}: deleting through it)")
    conn = None if remote else _conn()
    plans: list[str] = []
    for sym in symbols:
        try:
            if remote:
                text = _api_call(base, "GET", f"/api/stocks/{sym}/delete-preview")["text"]
            else:
                text = purge.format_plan(purge.plan(conn, sym))
        except (purge.PurgeError, RuntimeError) as e:
            print(f"ERROR: {e}")
            continue
        print(text, end="\n\n")
        plans.append(sym)
    if not plans or args.dry_run:
        return 0 if plans or args.dry_run else 1
    if not args.yes:
        prompt = (f"Type {plans[0]} to confirm: " if len(plans) == 1
                  else f"Type DELETE to delete these {len(plans)} stocks: ")
        want = plans[0] if len(plans) == 1 else "DELETE"
        try:
            answer = input(prompt).strip()
        except EOFError:
            answer = ""
        if answer != want:
            print("Not confirmed; nothing deleted.")
            return 1
    failed = 0
    for sym in plans:
        try:
            if remote:
                r = _api_call(base, "POST", f"/api/stocks/{sym}/delete",
                              {"confirm": sym, "block": args.block,
                               "prune_empty_nodes": args.prune_empty_nodes,
                               "record": not args.no_record})
            else:
                r = purge.purge(conn, sym, block_it=args.block,
                                prune_empty_nodes=args.prune_empty_nodes,
                                record=not args.no_record)
        except (purge.PurgeError, RuntimeError) as e:
            print(f"ERROR {sym}: {e}")
            failed += 1
            continue
        print(r["message"])
        for x in r.get("retired_nodes") or []:
            print(f"  sector retired (no companies left): {x}")
        if r.get("blocked"):
            print(f"  {sym} added to exclude_symbols in config.yaml: it will not come back")
        for x in r.get("problems") or []:
            print(f"  WARNING: {x}")
        for x in r.get("left") or []:
            print(f"  still there: {x}")
        for x in r.get("elsewhere") or []:
            print(f"  not touched (your call): {x}")
        failed += 0 if r.get("ok") else 1
    return 1 if failed else 0


def cmd_vacuum(args) -> int:
    from stocksectors import purge
    path = get_config().db_path
    before = Path(path).stat().st_size if Path(path).exists() else 0
    conn = _conn()
    err = purge.vacuum(conn)
    conn.close()
    if err:
        print(f"ERROR: {err}")
        return 1
    after = Path(path).stat().st_size
    print(f"Database compacted: {before / 1e6:.1f} MB -> {after / 1e6:.1f} MB")
    return 0


def cmd_repair_status(args) -> int:
    """List (or with --apply restore) reports that were already extracted or imported but
    were set back to 'downloaded' by the manifest path mix-up and maybe sent to OCR again."""
    from collections import Counter
    from stocksectors import db, pipeline
    from stocksectors.config import get_config
    conn = db.connect(get_config().db_path)
    try:
        items = pipeline.find_resent(conn)
        print(f"{len(items)} report(s) to put back: "
              + ", ".join(f"{k} {v}" for k, v in Counter(
                  f"{i['stage']} -> {i['to']}" for i in items).items()))
        for i in items[:20]:
            print(f"  {i['symbol']} {i['fy']}: {i['stage']} -> {i['to']}")
        if len(items) > 20:
            print(f"  ... and {len(items) - 20} more")
        if not args.apply:
            if items:
                print("Nothing changed. Run again with --apply to restore them.")
            return 0
        if items and jobs_running(conn):
            print("A job is running: stop it first (Jobs page), then run this again.")
            return 1
        pipeline.repair_resent(conn, items)
        print(f"Restored {len(items)}; their duplicate OCR jobs were dropped.")
        return 0
    finally:
        conn.close()


def jobs_running(conn) -> bool:
    """A job of the API (fetch, extract...) is running: it may be using these reports."""
    return conn.execute("SELECT 1 FROM processing_runs WHERE status = 'running' "
                        "LIMIT 1").fetchone() is not None


def cmd_ocr(args) -> int:
    """Remote OCR (ocr.backend: azure): status, finish waiting reports, retry failures."""
    import json as _json
    from stocksectors import ocr
    if not ocr.remote():
        print("OCR backend is local (Tesseract on this machine): "
              + ("available" if ocr.available() else ocr.unavailable_reason()))
        return 0
    if not ocr.available():
        print(f"ERROR: {ocr.unavailable_reason()}")
        return 1
    from stocksectors.azure_cloud import coordinator
    coord = coordinator.get()
    conn = _conn()
    if args.action == "drain":
        for sym, fy, stage in holds.drain_ocr_pending(
                conn, max_seconds=args.max_seconds,
                on_item=lambda s, f, st: print(f"  {s} {f}: {st}")):
            pass
    elif args.action == "retry-failed":
        cid = None
        if args.symbol:
            company = db.company_by_symbol(conn, args.symbol)
            if company is None:
                print(f"ERROR: {args.symbol} not found")
                return 1
            cid = company["id"]
        print(f"{coord.retry_failed(cid, args.fy)} failed task(s) sent again")
        coord.pump()
    coord.pump()
    s = coord.status()
    if args.json:
        print(_json.dumps(s, indent=2, default=str))
        return 0
    t = s["tasks"]
    print(f"OCR tasks: {t['pending'] + t['published']} queued, "
          f"{t['processing'] + t['retrying']} being read, {t['completed']} done, "
          f"{t['dead_letter']} failed, {t['cancelled']} cancelled")
    print(f"Pages: {s['pages_completed']} of {s['pages_planned']} read; avg "
          f"{s['avg_seconds_per_page'] or '-'} s/page; oldest queued "
          f"{s['oldest_pending_seconds'] or '-'} s")
    for w in s["workers"]:
        print(f"  worker {w.get('worker_id')}: {'ok' if w['healthy'] else 'STALE'} "
              f"(seen {w['age_seconds']} s ago, {w.get('in_flight', '?')} in flight, "
              f"build {w.get('build')})")
    if not s["workers"]:
        print("  no worker heartbeat yet")
    print(f"Reports waiting for OCR: {len(s['reports_waiting'])}")
    for f in s["failed"][:10]:
        print(f"  FAILED {f['symbol']} {f['fiscal_year']} task {f['task_id'][:8]}: {f['last_error']}")
    if s["last_error"]:
        print(f"Last error: {s['last_error']}")
    return 0


# ------------------------------------------------------------------ parser
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Stock sector classifier",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog=__doc__)
    sub = p.add_subparsers(dest="command", required=True)

    def add(name: str, fn, help_text: str, common: bool = True) -> argparse.ArgumentParser:
        sp = sub.add_parser(name, help=help_text)
        sp.set_defaults(fn=fn)
        if common:
            sp.add_argument("--symbols", nargs="*", help="only these NSE symbols")
            sp.add_argument("--limit", type=int, help="at most N items")
            sp.add_argument("--fy", help="one fiscal year, e.g. FY26")
        return sp

    add("init-db", cmd_init_db, "create the database and load EQUITY_L.csv")
    sp = add("fetch", cmd_fetch, "download reports and sync data/manifest.csv")
    sp.add_argument("--series", nargs="*")
    sp.add_argument("--recheck", action="store_true", help="ask NSE again and re-download")
    sp.add_argument("--delay", type=float)
    sp.add_argument("--no-ask", action="store_true",
                    help="kept for old scripts; fetch never pauses to ask any more")
    add("extract", cmd_extract, "extract pages for downloaded reports").add_argument(
        "--force", action="store_true")
    add("export-taxonomy", cmd_export_taxonomy, "write taxonomy.json", common=False)
    sp = add("add-node", cmd_add_node, "create a sector, or a sub-sector with --parent",
             common=False)
    sp.add_argument("name")
    sp.add_argument("--parent", type=int, help="parent node id (none: a new sector)")
    sp.add_argument("--description")
    sp.add_argument("--alias", action="append", help="another name (repeatable)")
    add("queue", cmd_queue, "export taxonomy and fill queue.txt for the AI step")
    sp = add("import", cmd_import, "import businesses_<FY>.json files")
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--replace-manual", action="store_true",
                    help="replace links that were edited by hand")
    add("proposals", cmd_proposals, "list pending proposals", common=False)
    add("approve", cmd_approve, "approve a proposal", common=False).add_argument("id", type=int)
    add("reject", cmd_reject, "reject a proposal (and its children)", common=False).add_argument(
        "id", type=int)
    sp = add("rename", cmd_rename, "approve a proposal with another name", common=False)
    sp.add_argument("id", type=int)
    sp.add_argument("name")
    sp = add("merge", cmd_merge, "merge a proposal into an existing node", common=False)
    sp.add_argument("id", type=int)
    sp.add_argument("node_id", type=int)
    add("status", cmd_status, "pipeline counts, pending proposals, last errors")
    add("run", cmd_run, "fetch -> extract -> queue for some symbols")
    add("cleanup", cmd_cleanup, "delete reports that are safely imported").add_argument(
        "--dry-run", action="store_true")
    sp = add("attach-report", cmd_attach_report,
             "add an annual report PDF by hand (several files = parts in order)", common=False)
    sp.add_argument("symbol")
    sp.add_argument("fy_pos", metavar="FY")
    sp.add_argument("files", nargs="+", metavar="FILE")
    sp.add_argument("--no-extract", action="store_true", help="only save; extract later")
    add("needs-input", cmd_needs_input, "list company-years that need a report from you",
        common=False).add_argument("--fy")
    sp = add("report", cmd_report, "write the sector report (Excel, or --csv)", common=False)
    sp.add_argument("--fy")
    sp.add_argument("--out", help="file name (default sector_report_<FY>.xlsx)")
    sp.add_argument("--csv", action="store_true", help="Businesses sheet only, as CSV")
    sp = add("pages", cmd_pages, "search the full report PDF / add pages to pages_<FY>.txt",
             common=False)
    sp.add_argument("symbol")
    sp.add_argument("fy_pos", metavar="FY")
    sp.add_argument("--find", help="regex to search for, e.g. \"API|FDF\"")
    sp.add_argument("--add", nargs="*", type=int, help="page numbers to append")
    sp = add("holds", cmd_holds, "list company-years waiting for you (failures)", common=False)
    sp.add_argument("--status", choices=["waiting_owner", "blocked", "retrying", "resolved",
                                         "skipped"])
    sp.add_argument("--symbol")
    sp = add("resume", cmd_resume, "run a held company-year again from the failed step",
             common=False)
    sp.add_argument("symbol")
    sp.add_argument("--fy", help="fiscal year (default: every open hold of the symbol)")
    sp.add_argument("--force", action="store_true", help="continue past the failed check")
    sp.add_argument("--note", help="your note, stored on the hold")
    sp = add("recheck", cmd_recheck, "check held scanned reports again with OCR", common=False)
    sp.add_argument("--symbols", nargs="*", help="only these symbols (default: every hold)")
    sp = add("skip", cmd_skip, "close a hold and leave the company-year out", common=False)
    sp.add_argument("symbol")
    sp.add_argument("--fy", required=True)
    sp.add_argument("--note")
    sp = add("set-sectors", cmd_set_sectors,
             "import your own classification (businesses_<FY>.json format)", common=False)
    sp.add_argument("symbol")
    sp.add_argument("--fy", required=True)
    sp.add_argument("--file", required=True, help="JSON with businesses: name and path")
    sp = add("delete-stock", cmd_delete_stock,
             "delete every trace of a stock (dry run first; cannot be undone)", common=False)
    sp.add_argument("symbol", nargs="?")
    sp.add_argument("--file", help="several symbols, one per line (one confirmation)")
    sp.add_argument("--dry-run", action="store_true", help="only show what would go")
    sp.add_argument("--yes", action="store_true", help="no typing to confirm (scripts)")
    sp.add_argument("--block", action="store_true",
                    help="add it to exclude_symbols in config.yaml so it never comes back")
    sp.add_argument("--prune-empty-nodes", action="store_true",
                    help="retire sector nodes left with no companies")
    sp.add_argument("--no-record", action="store_true",
                    help="do not write the one-line record to logs/purge.log")
    add("vacuum", cmd_vacuum, "compact the database file", common=False)
    sp = add("repair-status", cmd_repair_status,
             "put back reports a path mix-up sent to extraction again", common=False)
    sp.add_argument("--apply", action="store_true", help="change them (default: only list)")
    sp = add("ocr", cmd_ocr, "remote OCR workers: status / drain / retry-failed", common=False)
    sp.add_argument("action", nargs="?", default="status",
                    choices=["status", "drain", "retry-failed"])
    sp.add_argument("--symbol")
    sp.add_argument("--fy")
    sp.add_argument("--max-seconds", type=float, help="drain: give up after this long")
    sp.add_argument("--json", action="store_true")
    sp = add("ui", cmd_ui, "start the web UI (React + Express + FastAPI)", common=False)
    sp.add_argument("--port", type=int, default=3000)
    sp.add_argument("--build", action="store_true", help="rebuild the React app first")
    sp.add_argument("--streamlit", action="store_true", help="start the old Streamlit UI")
    return p


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
