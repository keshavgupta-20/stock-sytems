"""Page 6: Watchlist."""
from __future__ import annotations

import streamlit as st

from stocksectors import companies
from stocksectors.config import get_config
from ui import format as fmt
from ui.components import empty_state, growth_text
from ui.state import flash, goto, q


def render(conn) -> None:
    st.header("Watchlist")
    rows = q("watchlist_rows")
    if rows.empty:
        empty_state("Your watchlist is empty. Use the ☆ Watchlist toggle on a company page.")
        return
    older, newer = sorted(get_config().years)
    head = st.columns([1.2, 2.2, 3, 1.4, 1, 1, 1, 2.2, 0.7, 0.8, 0.9])
    for col, title in zip(head, ["Symbol", "Company", "Primary sector", f"Revenue {newer}",
                                 f"Growth {newer}", f"Growth {older}", "Max share Δ",
                                 "Latest note", "Alerts", "", ""]):
        col.markdown(f"**{title}**")
    for r in rows.to_dict("records"):
        cid = int(r["company_id"])
        cols = st.columns([1.2, 2.2, 3, 1.4, 1, 1, 1, 2.2, 0.7, 0.8, 0.9])
        cols[0].write(r["symbol"])
        cols[1].write(r["name"])
        cols[2].write(r["primary_path"] or fmt.DASH)
        cols[3].write(fmt.money(r[f"revenue_{newer.lower()}"]))
        cols[4].markdown(growth_text(r[f"growth_{newer.lower()}"]))
        cols[5].markdown(growth_text(r[f"growth_{older.lower()}"]))
        change = r["biggest_change_pts"]
        cols[6].write(fmt.DASH if fmt.missing(change) else f"{change:+.1f} pts")
        cols[7].write(r["latest_note"] or fmt.DASH)
        cols[8].write(str(r["alerts"]))
        if cols[9].button("Open", key=f"wl_open_{cid}"):
            goto("Company", company_id=cid)
        if cols[10].button("Remove", key=f"wl_remove_{cid}"):
            companies.set_watchlist(conn, cid, False)
            flash("success", f"{r['symbol']} removed from watchlist")
