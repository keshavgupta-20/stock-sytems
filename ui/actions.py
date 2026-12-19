"""Long-running actions shared by the Dashboard and Pipeline pages.

Each runs inside st.status with a progress line per company and returns a summary.
They call the same backend functions as the CLI commands.
"""
from __future__ import annotations

from pathlib import Path

import streamlit as st

from stocksectors import cleanup, holds, importer, pipeline, taxonomy


def run_extract(conn, targets: list[tuple], force: bool = False) -> str:
    """Extract pages for (symbol, fy) or (symbol, fy, why) targets (see holds.extract_targets)."""
    counts: dict[str, int] = {}
    with st.status(f"Extracting {len(targets)} reports...", expanded=True) as status:
        for i, (sym, fy, *rest) in enumerate(targets, 1):
            try:
                stage = holds.extract_one(conn, sym, fy, rest[0] if rest else "downloaded",
                                          force=force)
                st.write(f"[{i}/{len(targets)}] {sym} {fy}: {stage}")
            except Exception as e:
                stage = "error"
                st.write(f"[{i}/{len(targets)}] {e}")
            counts[stage] = counts.get(stage, 0) + 1
        status.update(label="Extraction finished", state="complete")
    return f"Extracted {len(targets)}: " + (", ".join(f"{k} {v}" for k, v in counts.items())
                                            or "nothing to do")


def run_queue(conn, limit: int = 10) -> tuple[str, list[str]]:
    """Export the taxonomy and add the next symbol-years to queue.txt."""
    taxonomy.export_taxonomy(conn)
    added = pipeline.build_queue(conn, limit)
    return f"Queued {len(added)} symbol-years ({len(pipeline.read_queue())} in queue.txt)", added


def run_import(conn, paths: list[Path], replace_manual: bool = False) -> tuple[str, list[Path]]:
    """Import files; returns (summary, files that need confirmation for manual edits)."""
    ok, failed, confirm = 0, 0, []
    pipeline.mark_ai_done(conn)
    with st.status(f"Importing {len(paths)} files...", expanded=True) as status:
        for i, path in enumerate(paths, 1):
            r = importer.import_file(conn, path, replace_manual=replace_manual)
            st.write(f"[{i}/{len(paths)}] {r.summary()}")
            if r.status == "imported":
                ok += 1
            elif r.status == "needs_confirmation":
                confirm.append(path)
            else:
                failed += 1
        status.update(label="Import finished", state="complete")
    return (f"Imported {ok}, failed {failed}, waiting for confirmation {len(confirm)}", confirm)


def run_cleanup(conn, dry_run: bool, pairs: list[tuple[int, str]] | None = None
                ) -> cleanup.CleanupResult:
    """Delete (or preview) reports that are safely imported."""
    with st.status("Cleaning up reports..." if not dry_run else "Previewing cleanup...",
                   expanded=False) as status:
        result = cleanup.cleanup(conn, dry_run=dry_run, pairs=pairs)
        status.update(label=f"{'Would delete' if dry_run else 'Deleted'} {len(result.files)} files, "
                            f"{result.mb} MB", state="complete")
    return result
