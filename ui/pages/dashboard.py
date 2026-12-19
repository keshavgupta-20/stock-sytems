"""Page 1: Dashboard."""
from __future__ import annotations

import plotly.express as px
import streamlit as st

from stocksectors import importer, pipeline
from ui import actions
from ui import format as fmt
from ui.components import empty_state
from ui.state import flash, goto, q


def _metrics(fy: str) -> None:
    m = q("dashboard_metrics", fy)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Companies", f"{m['companies']:,}")
    c2.metric("Classified", f"{m['classified']:,}")
    c3.metric("Pending approvals", f"{m['pending_proposals']:,}")
    if c3.button("Open approval queue", key="dash_open_queue"):
        goto("Approval queue")
    c4.metric("Alerts", f"{m['alerts']:,}")


def _pipeline_chart(fy: str) -> None:
    counts = q("stage_counts", fy)
    fig = px.bar(counts, x="count", y="stage", orientation="h", text="count")
    fig.update_layout(yaxis={"categoryorder": "array", "categoryarray": counts["stage"][::-1]},
                      height=320, margin={"l": 0, "r": 0, "t": 10, "b": 0},
                      xaxis_title=None, yaxis_title=None)
    st.plotly_chart(fig, key="dash_pipeline_chart")


def _latest_imports() -> None:
    rows = q("latest_imports", 10)
    if rows.empty:
        st.caption("No imports yet.")
    for r in rows.itertuples():
        c1, c2, c3 = st.columns([2, 1, 2])
        if c1.button(r.symbol, key=f"dash_imp_{r.company_id}_{r.fy}", type="tertiary"):
            goto("Company", company_id=int(r.company_id))
        c2.write(r.fy)
        c3.write(fmt.datetime_short(r.updated_at))


def _alerts() -> None:
    st.subheader("Alerts")
    rows = q("alerts", 20)
    if rows.empty:
        st.caption("No alerts.")
    for i, r in enumerate(rows.itertuples()):
        c1, c2 = st.columns([6, 1])
        c1.markdown(f"**{r.symbol}** {r.fy} · {r.message.split('; ALERT:')[0].removeprefix('ALERT: ')}")
        if c2.button("Open", key=f"dash_alert_{i}"):
            goto("Company", company_id=int(r.company_id))


def _actions(conn) -> None:
    c1, c2, c3, c4 = st.columns(4)
    if c1.button("Extract new reports", key="dash_extract", help="Downloaded reports and PDFs you added or replaced in data/<SYMBOL>/"):
        targets = q("downloaded_targets")
        flash("success", actions.run_extract(conn, targets))
    if c2.button("Build queue (10)", key="dash_queue"):
        summary, added = actions.run_queue(conn, 10)
        st.session_state["queue_text"] = added
        flash("success", summary)
    if c3.button("Import all", key="dash_import"):
        summary, confirm = actions.run_import(conn, importer.files_to_import(conn))
        st.session_state["manual_confirm"] = [str(p) for p in confirm]
        flash("success", summary)
    if c4.button("Cleanup", key="dash_cleanup"):
        preview = actions.run_cleanup(conn, dry_run=True)
        st.session_state["cleanup_preview"] = (len(preview.files), preview.mb,
                                               preview.skipped[:20])
    _queue_instruction()
    _manual_confirm(conn)
    _cleanup_preview(conn)


def _queue_instruction() -> None:
    added = st.session_state.get("queue_text")
    if added is None:
        return
    lines = pipeline.read_queue()
    st.success(f"queue.txt has {len(lines)} lines. Now tell Claude in VS Code:")
    st.code(pipeline.VSCODE_INSTRUCTION, language=None)
    st.caption("Then click Import all (or run: python cli.py import --all).")
    if st.button("Hide", key="dash_hide_queue"):
        st.session_state.pop("queue_text")
        st.rerun()


def _manual_confirm(conn) -> None:
    from pathlib import Path
    paths = st.session_state.get("manual_confirm") or []
    if not paths:
        return
    st.warning("These files would replace businesses you edited by hand: " +
               ", ".join(f"{Path(p).parent.name} {Path(p).stem[-4:]}" for p in paths))
    c1, c2 = st.columns(2)
    if c1.button("Replace manual edits", key="dash_replace_manual"):
        summary, _ = actions.run_import(conn, [Path(p) for p in paths], replace_manual=True)
        st.session_state.pop("manual_confirm")
        flash("success", summary)
    if c2.button("Keep manual edits", key="dash_keep_manual"):
        st.session_state.pop("manual_confirm")
        st.rerun()


def _cleanup_preview(conn) -> None:
    preview = st.session_state.get("cleanup_preview")
    if not preview:
        return
    n, mb, skipped = preview
    st.info(f"Cleanup preview: {n} report files, {mb} MB can be deleted.")
    if skipped:
        with st.expander(f"{len(skipped)} kept"):
            st.write("\n".join(f"- {s}" for s in skipped))
    c1, c2 = st.columns(2)
    if c1.button(f"Delete {n} files", key="dash_cleanup_go", disabled=n == 0):
        result = actions.run_cleanup(conn, dry_run=False)
        st.session_state.pop("cleanup_preview")
        flash("success", f"Deleted {len(result.files)} files, freed {result.mb} MB")
    if c2.button("Cancel", key="dash_cleanup_cancel"):
        st.session_state.pop("cleanup_preview")
        st.rerun()


def render(conn) -> None:
    fy = st.session_state.fy
    st.header(f"Dashboard · {fy}")
    if q("dashboard_metrics", fy)["companies"] == 0:
        empty_state("No companies yet", "python cli.py init-db")
        return
    _metrics(fy)
    st.download_button(f"⬇ Download sector report ({fy}, Excel)",
                       q("classification_report", fy), file_name=f"sector_report_{fy}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                       key="dash_report",
                       help="Every company's businesses with sector, sub-sector and category")
    left, right = st.columns([3, 2])
    with left:
        st.subheader(f"Pipeline ({fy})")
        _pipeline_chart(fy)
    with right:
        st.subheader("Latest imports")
        _latest_imports()
    _alerts()
    st.divider()
    _actions(conn)
