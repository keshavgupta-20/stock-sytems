"""Page 4: Approval queue."""
from __future__ import annotations

import streamlit as st

import json

from stocksectors import holds, proposals
from stocksectors.extract import ExtractError
from stocksectors.holds import HoldError
from stocksectors.proposals import ProposalError
from stocksectors.taxonomy import TreeError
from ui.components import confirm_button, empty_state, evidence_link
from ui.state import flash, q

ERRORS = (ProposalError, TreeError, ValueError)
HOLD_ERRORS = (HoldError, ExtractError, ValueError)
HOLD_COLORS = {"waiting_owner": "orange", "blocked": "red", "retrying": "blue"}


def _filters() -> tuple[int | None, int | None]:
    comps = q("proposal_companies")
    labels = dict(zip(comps["id"].astype(int), comps["symbol"]))
    current = st.session_state.get("approvals_company")
    if current is not None and current not in labels:
        labels[int(current)] = f"company #{current}"
    c1, c2 = st.columns(2)
    company = c1.selectbox("Company", list(labels), index=None, placeholder="All companies",
                           format_func=lambda i: labels[i], key="approvals_company")
    level = c2.selectbox("Level", [1, 2, 3, 4, 5], index=None, placeholder="All levels",
                         key="approvals_level")
    return company, level


def _merge_options(level: int, closest: list[dict]) -> tuple[list[int], dict[int, str]]:
    opts = q("node_options", level)
    labels = dict(zip(opts["id"].astype(int), opts["path"]))
    first = [int(c["node_id"]) for c in closest if int(c["node_id"]) in labels]
    return first + [i for i in labels if i not in first], labels


def _card(conn, p) -> None:
    pid = int(p.id)
    ready = bool(p.ready)
    with st.container(border=True):
        c1, c2 = st.columns([5, 2])
        if ready:
            c1.checkbox(f"**NEW LEVEL {p.level}: {p.name}**", key=f"sel_{pid}")
            c2.markdown(":green[ready ✔]")
        else:
            c1.markdown(f"**NEW LEVEL {p.level}: {p.name}**")
            c2.markdown(f":orange[Waiting for parent #{p.parent_proposal_id}]")
        st.markdown(f"Under: {p.parent_path}")
        src = f" · from {p.symbol} {p.fy}" if p.symbol else ""
        page = f" · page {int(p.page)}" if p.page == p.page and p.page is not None else ""
        st.markdown(f"\"{p.description or ''}\"{src}{page}")
        if p.reason:
            st.caption(f"Reason: {p.reason}")
        if p.closest:
            st.caption("Closest: " + " · ".join(f"{c['path'].split(' > ')[-1]} ({c['score']})"
                                                for c in p.closest))
        comps = list(p.companies) if isinstance(p.companies, list) else []
        used = f" · used by {len(comps)} companies: {', '.join(comps)}" if comps else ""
        st.caption(f"{p.waiting_links} businesses waiting{used}")
        evidence_link(p.report_path, p.nse_url, p.page, key=f"ap_ev_{pid}")
        a, b, c, d = st.columns([1, 2, 2, 1])
        if a.button("Approve", key=f"ap_ok_{pid}", disabled=not ready):
            _do(lambda: proposals.approve(conn, pid), f"Approved '{p.name}'")
        below = int(p.below or 0)
        if below and a.button(f"Approve + {below} below", key=f"ap_br_{pid}", disabled=not ready,
                              help="Also approves every proposed sub-level under this one, "
                                   "with the proposed names"):
            _do(lambda: proposals.approve_branch(conn, pid),
                f"Approved '{p.name}' and {below} sub-levels")
        with b:
            new = st.text_input("Rename", value=p.name, key=f"ap_rn_{pid}", disabled=not ready,
                                label_visibility="collapsed")
            if st.button("Save name", key=f"ap_rn_save_{pid}", disabled=not ready):
                _do(lambda: proposals.rename(conn, pid, new), f"Approved as '{new}'")
        with c:
            ids, labels = _merge_options(int(p.level), p.closest)
            target = st.selectbox("Merge into", ids, format_func=lambda i: labels[i], index=None,
                                  placeholder="Merge into…", key=f"ap_mg_{pid}",
                                  disabled=not ready or not ids, label_visibility="collapsed")
            if confirm_button("Merge", key=f"ap_mg_go_{pid}", disabled=not ready or target is None):
                _do(lambda: proposals.merge(conn, pid, int(target)),
                    f"Merged '{p.name}' into {labels[target]}")
        with d:
            if confirm_button("Reject", key=f"ap_rj_{pid}", disabled=not ready,
                              help="Child proposals are rejected too"):
                _do(lambda: proposals.reject(conn, pid), f"Rejected '{p.name}' and its children")


def _do(fn, message: str) -> None:
    try:
        fn()
    except ERRORS as e:
        flash("error", str(e))
    flash("success", message)


def _bulk(conn, props) -> None:
    ready = props[props["ready"]]
    selected = [int(i) for i in ready["id"] if st.session_state.get(f"sel_{int(i)}")]
    c1, c2, c3 = st.columns([1, 1, 2])
    branch = c3.checkbox("Include all sub-levels", key="ap_bulk_branch",
                         help="Approve each selected proposal together with everything below it")
    if c1.button("Select all ready", key="ap_select_all"):
        for i in ready["id"]:
            st.session_state[f"sel_{int(i)}"] = True
        st.rerun()
    if c2.button(f"Approve selected ({len(selected)})", key="ap_bulk", disabled=not selected):
        order = props[props["id"].isin(selected)].sort_values("level")
        done, failed = [], []
        for r in order.itertuples():
            try:
                if branch:
                    if conn.execute("SELECT status FROM proposals WHERE id = ?",
                                    (int(r.id),)).fetchone()[0] != "pending":
                        continue  # already approved as part of an earlier branch
                    proposals.approve_branch(conn, int(r.id))
                else:
                    proposals.approve(conn, int(r.id))
                done.append(r.name)
            except ERRORS as e:
                failed.append(f"{r.name}: {e}")
            st.session_state.pop(f"sel_{int(r.id)}", None)
        msg = f"Approved {len(done)}" + (f"; failed {len(failed)}: " + "; ".join(failed)
                                         if failed else "")
        flash("error" if failed else "success", msg)


def render(conn) -> None:
    all_props = q("pending_proposals")
    open_holds = q("holds")
    st.header(f"Approval queue ({len(all_props)} pending)")
    tab_props, tab_holds = st.tabs([f"Proposals ({len(all_props)})",
                                    f"Holds ({len(open_holds)})"])
    with tab_props:
        _proposals(conn, all_props)
    with tab_holds:
        _holds(conn, open_holds)


# ------------------------------------------------------------------ holds (Module 11)
def _hold_do(fn, message) -> None:
    try:
        with st.spinner("Working…"):
            out = fn()
    except HOLD_ERRORS as e:
        flash("error", str(e))
    text = message(out) if callable(message) else message
    flash("error" if text.startswith("ERROR") else "success", text)


def _resume_message(r) -> str:
    if r.stage == "on_hold":
        return f"ERROR {r.symbol} {r.fy} is still on hold: {r.message}"
    return f"{r.symbol} {r.fy}: {r.stage}. {r.message}"


def _sectors_message(r) -> str:
    return r.summary() if r.status == "imported" else f"ERROR {r.summary()}"


def _hold_card(conn, h) -> None:
    hid, sym, fy = int(h.id), h.symbol, h.fy
    with st.container(border=True):
        c1, c2 = st.columns([5, 2])
        c1.markdown(f"**{sym} {fy}** · step **{h.step}** · attempt {int(h.attempt)} · "
                    f"`{h.reason}`")
        c2.markdown(f":{HOLD_COLORS.get(h.status, 'gray')}[{h.status}]")
        if h.detail:
            st.markdown(h.detail)
        st.caption(f"Action needed: {h.action_needed}")
        st.caption(f"Since {h.created_at}")
        note = st.text_input("Your note", value=h.owner_note or "", key=f"hd_note_{hid}")
        a, b, c, d, e = st.columns(5)
        if a.button("Save note", key=f"hd_note_save_{hid}"):
            _hold_do(lambda: holds.add_note(conn, hid, note), "Note saved")
        retrying = h.status == "retrying"
        if b.button("Resume", key=f"hd_resume_{hid}", disabled=retrying,
                    help="Run again from the failed step with the file now on disk"):
            _hold_do(lambda: holds.resume(conn, sym, fy, note=note or None), _resume_message)
        with c:
            if confirm_button("Force", key=f"hd_force_{hid}", disabled=retrying,
                              help="Continue past the failed check (recorded in the note)"):
                _hold_do(lambda: holds.resume(conn, sym, fy, force=True, note=note or None),
                         _resume_message)
        with d:
            if confirm_button("Skip", key=f"hd_skip_{hid}",
                              help="Leave this company-year out"):
                _hold_do(lambda: holds.skip(conn, sym, fy, note or None),
                         f"{sym} {fy} left out")
        if h.company_id == h.company_id and h.company_id is not None and \
                e.button("Open company", key=f"hd_open_{hid}"):
            from ui.state import goto
            goto("Company", company_id=int(h.company_id))
        if h.step == "classify":
            with st.expander("Enter sectors (your own classification)"):
                st.caption("Same format as businesses_<FY>.json; only business_name and path "
                           "(level, name) are needed. New sectors are created without approval.")
                upload = st.file_uploader("JSON file", type=["json"], key=f"hd_file_{hid}")
                text = st.text_area("…or paste JSON", key=f"hd_json_{hid}", height=150,
                                    placeholder='{"businesses": [{"business_name": "Cranes", '
                                                '"path": [{"level": 1, "name": "Capital Goods"}]}]}')
                if st.button("Import my sectors", key=f"hd_set_{hid}",
                             disabled=upload is None and not text.strip()):
                    try:
                        data = json.loads(upload.getvalue() if upload else text)
                    except (json.JSONDecodeError, UnicodeDecodeError) as err:
                        flash("error", f"The JSON does not parse: {err}")
                    _hold_do(lambda: holds.set_sectors(conn, sym, fy, data), _sectors_message)


def _holds(conn, rows) -> None:
    if rows.empty:
        st.success("✔ Nothing on hold")
        return
    st.caption("Each failed company-year waits here with the reason and the action needed. "
               "Other companies keep running.")
    for status in ("blocked", "waiting_owner", "retrying"):
        part = rows[rows["status"] == status]
        if part.empty:
            continue
        st.subheader({"blocked": "Blocked (failed again after replacement)",
                      "waiting_owner": "Waiting for you",
                      "retrying": "Retrying (sent back to the AI step)"}[status])
        for h in part.itertuples():
            _hold_card(conn, h)


def _proposals(conn, all_props) -> None:
    if all_props.empty:
        st.success("✔ No pending proposals")
        return
    company, level = _filters()
    props = q("pending_proposals", company, level)
    if props.empty:
        empty_state("No pending proposals match the filter.")
        return
    _bulk(conn, props)
    props = props.assign(group=props["parent_path"].where(props["level"] > 1, "New sector"))
    for group, grp in props.groupby("group", sort=True):
        st.subheader(group)
        for p in grp.sort_values("waiting_links", ascending=False).itertuples():
            _card(conn, p)
