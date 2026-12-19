"""Page 2: Company."""
from __future__ import annotations

import pandas as pd
import plotly.express as px
import streamlit as st

from stocksectors import companies, taxonomy
from stocksectors.config import get_config
from stocksectors.taxonomy import TreeError
from ui import format as fmt
from ui.components import empty_state, evidence_link, growth_text, node_picker, stage_badge
from ui.state import flash, goto, q


def _header(conn, cid: int, head: dict, fy: str) -> None:
    c1, c2 = st.columns([5, 1])
    c1.title(f"{head['symbol']} · {head['name']}")
    c1.caption(f"ISIN {head['isin']} · Listed {fmt.date(head['listing_date'])} · "
               f"Primary: {head['primary_path'] or fmt.DASH} · {fy}")
    on = c2.toggle("☆ Watchlist", value=head["watchlist"], key=f"wl_{cid}")
    if on != head["watchlist"]:
        companies.set_watchlist(conn, cid, on)
        flash("success", f"{head['symbol']} {'added to' if on else 'removed from'} watchlist")


def _revenue(cid: int) -> None:
    st.subheader("Revenue (Rs Cr)")
    rev = q("company_revenue", cid)
    cols = st.columns(len(rev) + 1)
    cols[0].markdown("**Revenue**  \n**Growth**")
    for col, r in zip(cols[1:], rev.itertuples()):
        mixed = " ᵐ" if r.mixed_source else ""
        col.markdown(f"**{r.fy}**  \n{fmt.money(r.revenue_cr)}  \n{growth_text(r.growth_pct)}{mixed}")
    notes = [f"{r.fy} figure from {r.source_report_fy} report, p. {int(r.page)}"
             for r in rev.itertuples() if r.source_report_fy and not fmt.missing(r.page)]
    if notes:
        st.caption("; ".join(notes) + (" · ᵐ = growth uses figures from two reports"
                                       if rev["mixed_source"].any() else ""))
    if rev["revenue_cr"].notna().any():
        fig = px.bar(rev, x="fy", y="revenue_cr", text_auto=".1f",
                     labels={"fy": "", "revenue_cr": "Rs Cr"})
        fig.update_layout(height=260, margin={"l": 0, "r": 0, "t": 10, "b": 0})
        st.plotly_chart(fig, key=f"rev_chart_{cid}")


def _exposure(cid: int, fy: str) -> None:
    st.subheader(f"Sector exposure ({fy})")
    exp = q("company_exposure", cid, fy)
    if exp.empty:
        st.caption("No revenue shares for this year.")
        return
    colors = {s: ("#9e9e9e" if s == "Unclassified" else "#4c78a8") for s in exp["sector"]}
    fig = px.bar(exp, x="share", y="sector", orientation="h", text_auto=".1f", color="sector",
                 color_discrete_map=colors)
    fig.update_layout(showlegend=False, height=60 + 40 * len(exp), xaxis_title="Share %",
                      yaxis_title=None, yaxis={"categoryorder": "total ascending"},
                      margin={"l": 0, "r": 0, "t": 10, "b": 0})
    st.plotly_chart(fig, key=f"exp_chart_{cid}_{fy}")


def _businesses(conn, cid: int, fy: str) -> None:
    st.subheader("Businesses")
    biz = q("company_businesses", cid, fy)
    if biz.empty:
        empty_state(f"No businesses imported for {fy}.", "python cli.py import --all")
        return
    prev = get_config().years[-1] if fy == get_config().years[0] else "previous FY"
    view = pd.DataFrame({
        "Business": biz["business"],
        "Path": [p + (f"  ⏳ waiting: {w}" if isinstance(w, str) and w else "")
                 for p, w in zip(biz["path"], biz["waiting_proposal"])],
        f"Revenue {prev}": biz["revenue_prev_cr"], f"Revenue {fy}": biz["revenue_cr"],
        "Growth %": biz["growth_pct"], "Share %": biz["share"], "Role": biz["role"],
        "Source": biz["source"], "Confidence": biz["confidence"], "Page": biz["page"]})
    num = st.column_config.NumberColumn
    st.dataframe(view, hide_index=True, column_config={
        f"Revenue {prev}": num(format="%.1f"), f"Revenue {fy}": num(format="%.1f"),
        "Growth %": num(format="%+.1f"), "Share %": num(format="%.1f"),
        "Confidence": num(format="%.2f"), "Page": num(format="%d")})
    if biz["waiting_proposal"].notna().any():
        if st.button("Open approval queue for this company", key=f"co_open_q_{cid}"):
            goto("Approval queue", approvals_company=cid)
    _row_actions(conn, biz, cid, fy)


def _row_actions(conn, biz: pd.DataFrame, cid: int, fy: str) -> None:
    with st.expander("Move a business / open evidence"):
        names = dict(zip(biz["link_id"], biz["business"]))
        link_id = st.selectbox("Business", list(names), format_func=lambda i: names[i],
                               key=f"co_biz_{cid}_{fy}")
        row = biz[biz["link_id"] == link_id].iloc[0]
        c1, c2 = st.columns([3, 1])
        with c1:
            target = node_picker(conn, key=f"co_move_{cid}_{fy}", label="Move to node")
        with c2:
            st.write("")
            if st.button("Save", key=f"co_move_save_{cid}_{fy}", disabled=target is None):
                try:
                    taxonomy.edit_link(conn, int(link_id), int(target))
                    flash("success", f"Moved {names[link_id]}")
                except (TreeError, ValueError) as e:
                    flash("error", str(e))
        evidence_link(row["report_path"], row["nse_url"], row["page"], key=f"co_ev_{link_id}")


def _share_changes(cid: int) -> None:
    older, newer = sorted(get_config().years)
    st.subheader(f"{older} vs {newer} share change")
    ch = q("company_share_changes", cid)
    if ch.empty:
        st.caption("No shares to compare.")
        return
    limit = get_config().alerts.share_move_points
    view = ch.rename(columns={"business": "Business", f"share_{older.lower()}": f"{older} share",
                              f"share_{newer.lower()}": f"{newer} share", "change_pts": "Change pts"})
    styled = view.style.format({f"{older} share": "{:.1f}%", f"{newer} share": "{:.1f}%",
                                "Change pts": "{:+.1f}"}, na_rep=fmt.DASH).map(
        lambda v: "background-color: rgba(255,165,0,0.35)" if isinstance(v, float)
        and not pd.isna(v) and abs(v) > limit else "", subset=["Change pts"])
    st.dataframe(styled, hide_index=True)


def _notes(conn, cid: int) -> None:
    st.subheader("Notes")
    text = st.text_area("New note", key=f"note_text_{cid}", label_visibility="collapsed",
                        placeholder="Write a note")
    if st.button("Add note", key=f"note_add_{cid}"):
        try:
            companies.add_note(conn, cid, text)
            flash("success", "Note added")
        except ValueError as e:
            flash("error", str(e))
    for n in q("company_notes", cid).itertuples():
        st.markdown(f"**{fmt.date(n.created_at)}** — {n.body}")


def _pipeline(cid: int) -> None:
    st.subheader("Pipeline status")
    rows = q("company_pipeline", cid)
    if rows.empty:
        st.caption("Not fetched yet.")
    for r in rows.itertuples():
        deleted = f" · report deleted {fmt.date(r.report_deleted_at)}" if r.report_deleted_at else ""
        st.markdown(f"**{r.fy}** {stage_badge(r.stage)} {r.message or ''}{deleted}")


def render(conn) -> None:
    cid = st.session_state.company_id
    if cid is None:
        empty_state("No company selected. Use the search box in the sidebar.")
        return
    head = q("company_header", cid)
    if not head:
        empty_state("Company not found. Pick another one in the sidebar.")
        return
    fy = st.session_state.fy
    _header(conn, cid, head, fy)
    left, right = st.columns(2)
    with left:
        _revenue(cid)
    with right:
        _exposure(cid, fy)
    _businesses(conn, cid, fy)
    left, right = st.columns(2)
    with left:
        _share_changes(cid)
        _pipeline(cid)
    with right:
        _notes(conn, cid)
