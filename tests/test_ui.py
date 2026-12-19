"""Module 8: Streamlit AppTest tests against the demo database."""
from __future__ import annotations

import sqlite3

import pytest
from streamlit.testing.v1 import AppTest

from conftest import ROOT
from scripts.seed_demo import seed
from stocksectors import config, db

PAGES = ["Dashboard", "Company", "Sector tree", "Approval queue", "Pipeline", "Watchlist"]


@pytest.fixture
def demo(tmp_path, monkeypatch):
    config.set_config(None)
    path = seed(tmp_path / "demo.db")
    monkeypatch.setenv("STOCKSECTORS_DB", str(path))
    yield path
    config.set_config(None)


def app() -> AppTest:
    at = AppTest.from_file(str(ROOT / "app.py"), default_timeout=60)
    at.run()
    assert not at.exception, at.exception
    return at


def ids(path) -> dict[str, int]:
    conn = sqlite3.connect(path)
    out = {r[0]: r[1] for r in conn.execute("SELECT symbol, id FROM companies")}
    out |= {f"p:{r[0]}": r[1] for r in conn.execute("SELECT proposed_name, id FROM proposals")}
    out |= {f"n:{r[0]}": r[1] for r in conn.execute("SELECT name, id FROM taxonomy_nodes")}
    conn.close()
    return out


def goto(at: AppTest, page: str) -> AppTest:
    at.sidebar.radio(key="nav").set_value(page).run()
    assert not at.exception, at.exception
    return at


def test_each_page_renders(demo):
    i = ids(demo)
    at = app()
    for fy in ("FY26", "FY25"):
        at.sidebar.radio(key="fy").set_value(fy).run()
        at.session_state["company_id"] = i["INDOFARM"]
        at.session_state["node_id"] = i["n:Automobiles"]
        for page in PAGES:
            goto(at, page)
        at.session_state["node_id"] = i["n:Unclassified"]
        goto(at, "Sector tree")


def test_search_opens_company(demo):
    i = ids(demo)
    at = app()
    at.sidebar.selectbox(key="search").set_value(i["INDOFARM"]).run()
    assert not at.exception
    assert at.session_state["page"] == "Company"
    assert "Indo Farm Equipment Limited" in at.title[0].value


def test_approve_from_queue(demo):
    i = ids(demo)
    at = goto(app(), "Approval queue")
    pid = i["p:Two-Wheeler Finance"]
    at.button(key=f"ap_ok_{pid}").click().run()
    assert not at.exception, at.exception
    assert not [b for b in at.button if b.key == f"ap_ok_{pid}"]
    goto(at, "Sector tree")
    assert any("Two-Wheeler Finance" in b.label for b in at.button)


def test_not_ready_proposal_disabled(demo):
    i = ids(demo)
    at = goto(app(), "Approval queue")
    spin, textiles = i["p:Spinning"], i["p:Textiles"]
    assert at.button(key=f"ap_ok_{spin}").disabled
    assert not at.button(key=f"ap_ok_{textiles}").disabled
    at.button(key=f"ap_ok_{textiles}").click().run()
    assert not at.exception, at.exception
    assert not at.button(key=f"ap_ok_{spin}").disabled


def test_stays_on_queue_after_approvals(demo):
    """The pending count in the nav label changes on each approval; the page must not
    fall back to Dashboard."""
    i = ids(demo)
    at = goto(app(), "Approval queue")
    for name in ("p:Two-Wheeler Finance", "p:Textiles"):
        at.button(key=f"ap_ok_{i[name]}").click().run()
        assert not at.exception, at.exception
        assert at.session_state["page"] == "Approval queue"
        assert at.header[0].value.startswith("Approval queue")


def test_approve_with_sub_levels(demo):
    i = ids(demo)
    at = goto(app(), "Approval queue")
    textiles, spin = i["p:Textiles"], i["p:Spinning"]
    at.button(key=f"ap_br_{textiles}").click().run()
    assert not at.exception, at.exception
    con = sqlite3.connect(demo)
    st = lambda pid: con.execute("SELECT status FROM proposals WHERE id = ?",  # noqa: E731
                                 (pid,)).fetchone()[0]
    assert st(textiles) == "approved" and st(spin) == "approved"
    assert at.session_state["page"] == "Approval queue"


def test_merge_needs_confirm(demo):
    i = ids(demo)
    at = goto(app(), "Approval queue")
    pid, target = i["p:Two-Wheeler Finance"], i["n:New Car Finance"]
    at.selectbox(key=f"ap_mg_{pid}").set_value(target).run()
    at.button(key=f"ap_mg_go_{pid}").click().run()
    assert not at.exception, at.exception
    status = lambda: sqlite3.connect(demo).execute(  # noqa: E731
        "SELECT status FROM proposals WHERE id = ?", (pid,)).fetchone()[0]
    assert status() == "pending"
    at.button(key=f"ap_mg_go_{pid}").click().run()
    assert not at.exception, at.exception
    assert status() == "merged"


def test_watchlist_toggle(demo):
    i = ids(demo)
    cid = i["INDOFARM"]
    at = app()
    goto(at, "Watchlist")
    assert [b for b in at.button if b.key == f"wl_open_{cid}"]
    at.session_state["company_id"] = cid
    goto(at, "Company")
    at.toggle(key=f"wl_{cid}").set_value(False).run()
    assert not at.exception, at.exception
    goto(at, "Watchlist")
    assert not [b for b in at.button if b.key == f"wl_open_{cid}"]


def test_empty_database(tmp_path, monkeypatch):
    config.set_config(None)
    path = tmp_path / "empty.db"
    db.connect(path).close()
    monkeypatch.setenv("STOCKSECTORS_DB", str(path))
    at = app()
    at.session_state["company_id"] = None
    for page in PAGES:
        goto(at, page)
        assert at.info or at.success, f"{page} shows no empty state"


def test_holds_tab_skip(demo):
    """Module 11: an open hold shows in the Approval queue's Holds tab; Skip closes it."""
    conn = db.connect(demo)
    from stocksectors import holds
    holds.hold_download(conn, "ARVIND", "FY25", "https://nse.test/ar.pdf", "3 attempts failed")
    conn.close()
    at = goto(app(), "Approval queue")
    assert any("ARVIND FY25" in m.value for m in at.markdown)
    assert any("download_failed" in m.value for m in at.markdown)
    at.button(key="hd_skip_1").click().run()      # arm
    at.button(key="hd_skip_1").click().run()      # confirm
    assert not at.exception, at.exception
    conn = sqlite3.connect(demo)
    assert conn.execute("SELECT status FROM holds").fetchone()[0] == "skipped"
    conn.close()
