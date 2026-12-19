"""Stock Sectors - Streamlit UI (python cli.py ui, or: streamlit run app.py)."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
for p in (str(ROOT / "src"), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import streamlit as st  # noqa: E402

from stocksectors.config import get_config  # noqa: E402
from ui import format as fmt  # noqa: E402
from ui import state  # noqa: E402
from ui.pages import approvals, company, dashboard, pipeline, sector_tree, watchlist  # noqa: E402

ROUTES = {"Dashboard": dashboard, "Company": company, "Sector tree": sector_tree,
          "Approval queue": approvals, "Pipeline": pipeline, "Watchlist": watchlist}


def _on_search() -> None:
    cid = st.session_state.get("search")
    if cid is not None:
        st.session_state.company_id = cid
        st.session_state.page = "Company"


def _on_nav() -> None:
    st.session_state.page = st.session_state.nav


def sidebar(conn) -> None:
    """Title, company search, FY selector, navigation and footer."""
    cfg = get_config()
    with st.sidebar:
        st.title("Stock Sectors")
        opts = state.q("company_options")
        labels = {int(r.id): f"{r.symbol} — {r.name}" for r in opts.itertuples()}
        st.selectbox("Search company", list(labels), index=None, placeholder="Search company",
                     format_func=lambda i: labels.get(i, str(i)), key="search",
                     on_change=_on_search, label_visibility="collapsed")
        years = list(cfg.years)
        if st.session_state.fy not in years:
            st.session_state.fy = years[0]
        st.radio("Fiscal year", years, horizontal=True, key="fy")
        pending = state.q("dashboard_metrics", st.session_state.fy)["pending_proposals"]
        # The radio has its own key ("nav"); "page" is the source of truth. The count in
        # the label changes after every approval, which makes Streamlit treat the radio as
        # a new widget; seeding "nav" from "page" keeps the current page instead of
        # falling back to the first option (Dashboard).
        st.session_state.nav = st.session_state.page
        held = state.q("open_holds_count")
        queue_label = f"Approval queue ({pending})" + (f" · {held} on hold" if held else "")
        st.radio("Navigation", state.PAGES, key="nav", on_change=_on_nav,
                 format_func=lambda p: queue_label if p == "Approval queue" else p)
        foot = state.q("footer")
        st.caption(f"Database: {cfg.rel(cfg.db_path)}  \n{foot['companies']:,} companies  \n"
                   f"Last import: {fmt.datetime_short(foot['last_import'])}")


def main() -> None:
    st.set_page_config(page_title="Stock Sectors", page_icon="📊", layout="wide")
    state.init_state()
    db_path = str(get_config().db_path)
    st.session_state["_db_path"] = db_path
    conn = state.get_conn(db_path)
    sidebar(conn)
    state.show_flash()
    ROUTES[st.session_state.page].render(conn)


main()
