"""Page 5: Pipeline."""
from __future__ import annotations

import math

import pandas as pd
import streamlit as st

from stocksectors import importer, manual, pipeline
from stocksectors.config import get_config
from ui import actions
from ui import format as fmt
from ui.components import STAGE_COLORS, confirm_button, empty_state
from ui.state import flash, q

PAGE_SIZE = 50
STAGE_ICONS = {"green": "🟢", "blue": "🔵", "red": "🔴", "gray": "⚪", "orange": "🟠"}


def _badge_text(stage: str) -> str:
    return f"{STAGE_ICONS[STAGE_COLORS.get(stage, 'gray')]} {stage}"


def _report_text(r) -> str:
    if r["report_deleted_at"]:
        return f"deleted on {fmt.date(r['report_deleted_at'])}"
    return r["report_path"] or fmt.DASH


def _buttons(conn, chosen: pd.DataFrame, fy: str) -> None:
    pairs = [(int(r.company_id), r.symbol) for r in chosen.itertuples()]
    all_imported = not chosen.empty and (chosen["stage"] == "imported").all()
    c1, c2, c3, c4 = st.columns(4)
    none = chosen.empty
    if c1.button("Retry extract", key="pl_extract", disabled=none):
        flash("success", actions.run_extract(conn, [(s, fy) for _, s in pairs], force=True))
    if c2.button("Re-queue for AI", key="pl_requeue", disabled=none):
        msgs = []
        for cid, sym in pairs:
            try:
                msgs.append(pipeline.requeue(conn, cid, fy))
            except ValueError as e:
                flash("error", str(e))
        flash("success", f"Re-queued {len(msgs)}: {', '.join(msgs)}. Tell Claude in VS Code: "
                         f"{pipeline.VSCODE_INSTRUCTION}")
    if c3.button("Re-import", key="pl_reimport", disabled=none):
        data = get_config().paths.data
        paths = [data / s / f"businesses_{fy}.json" for _, s in pairs]
        missing = [p.parent.name for p in paths if not p.exists()]
        if missing:
            flash("error", f"No businesses_{fy}.json for {', '.join(missing)}. Re-queue them for "
                           "the AI step first.")
        summary, confirm = actions.run_import(conn, paths)
        st.session_state["manual_confirm"] = [str(p) for p in confirm]
        flash("success", summary + (" (confirm manual edits on the Dashboard)" if confirm else ""))
    with c4:
        if confirm_button("Delete report now", key="pl_delete", disabled=not all_imported,
                          help="Only for imported rows"):
            result = actions.run_cleanup(conn, dry_run=False, pairs=[(c, fy) for c, _ in pairs])
            kept = f"; kept: {'; '.join(result.skipped)}" if result.skipped else ""
            flash("success", f"Deleted {len(result.files)} files, freed {result.mb} MB{kept}")


def _needs_input(conn, fy: str) -> None:
    """Rows the automatic pipeline cannot finish, and a form to add the PDF by hand."""
    rows = manual.needs_input(conn, fy)
    label = f"⚠️ Needs your input ({len(rows)})" if rows else "Add a report by hand"
    with st.expander(label, expanded=bool(rows)):
        if rows:
            st.dataframe(pd.DataFrame({
                "Symbol": [r["symbol"] for r in rows], "Company": [r["name"] for r in rows],
                "FY": [r["fy"] for r in rows], "Problem": [r["problem"] for r in rows]}),
                hide_index=True)
            st.caption("Download each report yourself (company website › Investors › Annual "
                       "Report, or NSE › Company › Annual Reports), then upload it below. "
                       "For a scanned PDF, upload a text version if the company has one.")
        opts = q("company_options")
        labels = {int(r.id): f"{r.symbol} — {r.name}" for r in opts.itertuples()}
        ids = [int(r["company_id"]) for r in rows]
        ids += [i for i in labels if i not in ids]
        c1, c2 = st.columns([3, 1])
        cid = c1.selectbox("Company", ids, index=0 if rows else None,
                           format_func=lambda i: labels.get(i, str(i)),
                           placeholder="Choose a company", key="mr_company")
        years = list(get_config().years)
        default_fy = rows[0]["fy"] if rows and cid == rows[0]["company_id"] else fy
        c2.selectbox("Fiscal year", years, index=years.index(default_fy)
                     if default_fy in years else 0, key="mr_fy")
        files = st.file_uploader("Annual report PDF (several files = parts, in order)",
                                 type=["pdf"], accept_multiple_files=True, key="mr_files")
        if st.button("Save and extract", key="mr_save", disabled=cid is None or not files):
            sym = labels[cid].split(" — ")[0]
            try:
                r = manual.attach_report(conn, sym, st.session_state.mr_fy,
                                         [(f.name, f.getvalue()) for f in files])
            except manual.ManualReportError as e:
                flash("error", str(e))
            if r.stage == "extracted":
                flash("success", f"{r.symbol} {r.fy}: {r.pages} pages saved and extracted "
                                 f"({r.message}). Select it below and click Re-queue for AI.")
            flash("error", f"{r.symbol} {r.fy}: saved, but {r.stage}: {r.message}")


def render(conn) -> None:
    fy = st.session_state.fy
    st.header(f"Pipeline · {fy}")
    _needs_input(conn, fy)
    c1, c2 = st.columns([2, 1])
    stages = tuple(c1.multiselect("Stage", pipeline.STAGES, key="pl_stages"))
    search = c2.text_input("Symbol", key="pl_search", placeholder="Search symbol or name")
    counts = q("pipeline_stage_counts", stages, fy, search)
    total = sum(counts.values())
    if total == 0:
        empty_state("No pipeline rows for this filter.",
                    "python cli.py run --symbols INDOFARM")
        return
    st.caption(" · ".join(f"{_badge_text(s)} {counts[s]}" for s in pipeline.STAGES if s in counts))
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = st.number_input(f"Page (of {pages})", 1, pages, 1, key="pl_page")
    rows, _ = q("pipeline_rows", stages, fy, search, int(page), PAGE_SIZE)
    view = pd.DataFrame({
        "Select": False, "Symbol": rows["symbol"], "Company": rows["company"], "FY": rows["fy"],
        "Stage": rows["stage"].map(_badge_text), "Message": rows["message"],
        "Report": [_report_text(r) for r in rows.to_dict("records")],
        "Updated at": rows["updated_at"]})
    edited = st.data_editor(view, hide_index=True, key=f"pl_editor_{fy}_{page}",
                            disabled=[c for c in view.columns if c != "Select"],
                            column_config={"Select": st.column_config.CheckboxColumn(width="small")})
    chosen = rows[edited["Select"].values]
    _buttons(conn, chosen, fy)
