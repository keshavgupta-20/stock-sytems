"""Session state keys, the cached connection and cached read helper, navigation, flash."""
from __future__ import annotations

import sqlite3
from typing import Any

import streamlit as st

from stocksectors import db, ui_data

PAGES = ["Dashboard", "Company", "Sector tree", "Approval queue", "Pipeline", "Watchlist"]

DEFAULTS: dict[str, Any] = {
    "page": "Dashboard",
    "fy": "FY26",
    "company_id": None,
    "node_id": None,
    "min_share": 0.0,
    "flash": None,
}


def init_state() -> None:
    """Create every session_state key with its default; apply a pending goto()."""
    for key, value in DEFAULTS.items():
        st.session_state.setdefault(key, value)
    target = st.session_state.pop("_goto", None)
    if target:
        st.session_state.page = target


@st.cache_resource(show_spinner=False)
def get_conn(db_path: str) -> sqlite3.Connection:
    """One shared connection per database file."""
    conn = db.connect(db_path, check_same_thread=False)
    return conn


@st.cache_data(ttl=60, show_spinner=False)
def _cached(db_path: str, name: str, args: tuple) -> Any:
    return getattr(ui_data, name)(get_conn(db_path), *args)


def q(name: str, *args: Any) -> Any:
    """Cached call of ui_data.<name>(conn, *args), keyed by database path and arguments."""
    return _cached(st.session_state["_db_path"], name, tuple(args))


def goto(page: str, **values: Any) -> None:
    """Switch page (and set e.g. company_id) on the next run."""
    for k, v in values.items():
        st.session_state[k] = v
    st.session_state["_goto"] = page
    st.rerun()


def flash(kind: str, text: str) -> None:
    """Remember a message, clear cached reads and rerun."""
    st.session_state.flash = (kind, text)
    st.cache_data.clear()
    st.rerun()


def show_flash() -> None:
    """Show and clear the stored flash message."""
    msg = st.session_state.get("flash")
    if msg:
        kind, text = msg
        if kind == "success":
            st.toast(text, icon="✅")
        else:
            st.error(text)
        st.session_state.flash = None
