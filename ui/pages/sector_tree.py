"""Page 3: Sector tree.

Streamlit does not allow nested expanders, so each sector is an expander and the
nodes below it are indented buttons.
"""
from __future__ import annotations

import pandas as pd
import streamlit as st

from stocksectors import taxonomy
from stocksectors.taxonomy import TreeError
from ui import format as fmt
from ui.components import confirm_button, empty_state, node_picker
from ui.state import flash, goto, q

INDENT = " "


def _label(r) -> str:
    g = "" if fmt.missing(r.growth_pct) else f" {fmt.growth(r.growth_pct)}"
    return f"{r.name} ({r.companies}){g}"


def _select(node_id: int) -> None:
    st.session_state.node_id = int(node_id)


def _node_button(r, selected: int | None, indent: int) -> None:
    mark = " ◀" if selected == r.node_id else ""
    st.button(INDENT * indent + _label(r) + mark, key=f"tree_btn_{r.node_id}", type="tertiary",
              on_click=_select, args=(r.node_id,))


def _tree(tree: pd.DataFrame) -> None:
    selected = st.session_state.node_id
    text = st.text_input("Search node", key="tree_filter", placeholder="Search node")
    normal = tree[~tree["system"]]
    if text:
        hits = normal[normal["path"].str.contains(text, case=False, regex=False)]
        if hits.empty:
            st.caption("No node matches.")
        for r in hits.itertuples():
            st.button(f"{r.path} ({r.companies})", key=f"tree_hit_{r.node_id}", type="tertiary",
                      on_click=_select, args=(r.node_id,))
        return
    by_parent = {pid: grp for pid, grp in normal.groupby(normal["parent_id"].fillna(-1))}
    ancestors_of_selected = set()
    if selected is not None and selected in set(tree["node_id"]):
        sel_path = tree.loc[tree["node_id"] == selected, "path"].iloc[0]
        ancestors_of_selected = set(normal[normal["path"].apply(
            lambda p: sel_path == p or sel_path.startswith(p + " › "))]["node_id"])

    def walk(parent_id: int, depth: int) -> None:
        for r in by_parent.get(parent_id, pd.DataFrame()).itertuples():
            _node_button(r, selected, depth)
            walk(r.node_id, depth + 1)

    for r in by_parent.get(-1, pd.DataFrame()).itertuples():
        with st.expander(_label(r), expanded=r.node_id in ancestors_of_selected):
            _node_button(r, selected, 0)
            walk(r.node_id, 1)
    for r in tree[tree["system"]].itertuples():
        if r.companies > 0:
            st.button(f":gray[{_label(r)}]", key=f"tree_btn_{r.node_id}", type="tertiary",
                      on_click=_select, args=(r.node_id,))


def _detail(conn, node_id: int, fy: str) -> None:
    d = q("node_detail", node_id, fy)
    if not d:
        st.session_state.node_id = None
        empty_state("Choose a node on the left.")
        return
    st.subheader(d["path"])
    if d["aliases"]:
        st.caption("Aliases: " + " ".join(f"`{a}`" for a in d["aliases"]))
    c1, c2, c3 = st.columns(3)
    c1.metric("Companies", d["companies"])
    c2.metric(f"Revenue {fy}", fmt.money(d["revenue_cr"]))
    c3.metric("Weighted growth", fmt.growth(d["growth_pct"]))
    min_share = st.slider("Minimum share %", 0, 100, int(st.session_state.min_share), step=5,
                          key="tree_min_share")
    st.session_state.min_share = float(min_share)
    sort = st.radio("Sort by", ["Share", "Growth"], horizontal=True, key="tree_sort")
    comp = q("node_companies", node_id, fy, float(min_share))
    if comp.empty:
        st.caption("No companies at this share.")
    else:
        comp = comp.sort_values("share" if sort == "Share" else "growth_pct", ascending=False,
                                na_position="last")
        view = comp.rename(columns={"symbol": "Symbol", "name": "Company", "share": "Share %",
                                    "revenue_cr": "Revenue (Rs Cr)", "growth_pct": "Growth %",
                                    "role": "Role"}).drop(columns=["company_id"])
        num = st.column_config.NumberColumn
        st.dataframe(view, hide_index=True, column_config={
            "Share %": num(format="%.1f"), "Revenue (Rs Cr)": num(format="%.1f"),
            "Growth %": num(format="%+.1f")})
        labels = dict(zip(comp["company_id"], comp["symbol"] + " — " + comp["name"]))
        c1, c2, c3 = st.columns([3, 1, 2])
        pick = c1.selectbox("Company", list(labels), format_func=lambda i: labels[i],
                            key=f"tree_pick_{node_id}", label_visibility="collapsed")
        if c2.button("Open", key=f"tree_open_{node_id}"):
            goto("Company", company_id=int(pick))
        c3.download_button("Download CSV", view.to_csv(index=False).encode("utf-8"),
                           file_name=f"{d['name']}_{fy}.csv", mime="text/csv")
    if not d["system"]:
        _edit(conn, node_id, d)


def _edit(conn, node_id: int, d: dict) -> None:
    with st.expander("Edit this node"):
        name = st.text_input("Rename", value=d["name"], key=f"tree_rename_{node_id}")
        if st.button("Save name", key=f"tree_rename_save_{node_id}"):
            _try(lambda: taxonomy.rename_node(conn, node_id, name), f"Renamed to {name}")
        st.divider()
        make_sector = st.checkbox("Make it a sector", key=f"tree_mksector_{node_id}")
        parent = node_picker(conn, key=f"tree_move_{node_id}", label="Move under",
                             exclude={node_id}, disabled=make_sector)
        if st.button("Move", key=f"tree_move_save_{node_id}",
                     disabled=not make_sector and parent is None):
            _try(lambda: taxonomy.move_node(conn, node_id, None if make_sector else int(parent)),
                 "Node moved")
        st.divider()
        target = node_picker(conn, key=f"tree_merge_{node_id}", level=d["level"],
                             label="Merge into", exclude={node_id})
        if confirm_button("Merge", key=f"tree_merge_go_{node_id}", disabled=target is None):
            _try(lambda: taxonomy.merge_nodes(conn, node_id, int(target)), "Nodes merged",
                 select=int(target))


def _try(fn, message: str, select: int | None = None) -> None:
    try:
        fn()
    except (TreeError, ValueError) as e:
        flash("error", str(e))
    if select is not None:
        st.session_state.node_id = select
    flash("success", message)


def render(conn) -> None:
    fy = st.session_state.fy
    st.header(f"Sector tree · {fy}")
    tree = q("tree", fy)
    if tree.empty or (tree["system"].all() and tree["companies"].sum() == 0):
        empty_state("The sector tree is empty. Approve proposals to create the first sectors.",
                    "python cli.py import --all")
        return
    left, right = st.columns([1, 2])
    with left:
        _tree(tree)
    with right:
        if st.session_state.node_id is None:
            st.info("Choose a node on the left.")
        else:
            _detail(conn, st.session_state.node_id, fy)
