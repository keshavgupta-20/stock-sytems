"""Shared widgets."""
from __future__ import annotations

import os
import subprocess
import sys

import streamlit as st

from stocksectors.config import get_config
from ui import format as fmt
from ui.state import q

STAGE_COLORS = {"imported": "green", "extracted": "blue", "queued_ai": "blue", "ai_done": "blue",
                "needs_ocr": "red", "import_failed": "red", "not_filed": "gray",
                "downloaded": "orange", "pending": "gray", "on_hold": "red", "skipped": "gray",
                "ocr_pending": "orange", "ocr_processing": "blue"}


def node_picker(conn, key: str, level: int | None = None, label: str = "Node",
                exclude: set[int] | None = None, disabled: bool = False) -> int | None:
    """Selectbox of approved nodes as full paths (Unclassified excluded)."""
    opts = q("node_options", level)
    if exclude:
        opts = opts[~opts["id"].isin(exclude)]
    labels = dict(zip(opts["id"], opts["path"]))
    return st.selectbox(label, list(labels), format_func=lambda i: labels[i], index=None,
                        placeholder="Choose a node", key=key, disabled=disabled or not labels)


def stage_badge(stage: str) -> str:
    """Markdown coloured stage text."""
    return f":{STAGE_COLORS.get(stage, 'gray')}[{stage}]"


def growth_text(value) -> str:
    """Markdown growth with colour."""
    if fmt.missing(value):
        return fmt.DASH
    return f":{fmt.growth_color(value)}[{fmt.growth(value)}]"


def _open_file(path) -> None:
    if sys.platform.startswith("win"):
        os.startfile(str(path))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def evidence_link(report_path: str | None, nse_url: str | None, page, key: str) -> None:
    """Open the local PDF, or link to the NSE copy (#page=N) after cleanup."""
    if fmt.missing(page) or page is None:
        st.caption("No evidence page.")
        return
    page = int(page)
    local = get_config().abs(report_path) if report_path else None
    if local is not None and local.exists():
        if st.button(f"Open PDF (page {page})", key=key):
            _open_file(local)
            st.caption(f"Opened {local.name}; go to page {page}.")
    elif nse_url:
        st.link_button(f"Open on NSE (page {page})", f"{nse_url}#page={page}")
    else:
        st.caption(f"Page {page} (report not available locally or on NSE).")


def confirm_button(label: str, key: str, disabled: bool = False, help: str | None = None) -> bool:
    """First click arms the button and shows 'Click again to confirm'; second returns True."""
    armed_key = f"_armed_{key}"
    clicked = st.button(label, key=key, disabled=disabled, help=help)
    if clicked and st.session_state.get(armed_key):
        st.session_state[armed_key] = False
        return True
    if clicked:
        st.session_state[armed_key] = True
    if st.session_state.get(armed_key):
        st.caption(":orange[Click again to confirm]")
    return False


def empty_state(text: str, hint: str | None = None) -> None:
    """st.info with a hint of the CLI command to run."""
    st.info(f"{text}\n\n`{hint}`" if hint else text)
