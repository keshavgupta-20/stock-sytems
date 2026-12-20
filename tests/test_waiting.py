"""Waiting tab: holds set aside by hand until the report is out."""
import json

import pytest

from conftest import add_company, copy_fixture, make_indofarm_pdf
from stocksectors import cleanup, db, download, extract, holds, importer, purge, ui_data, waiting
from stocksectors.errors import UserError

REASON = "Year ends in December; due Apr 2027"


def _hold(conn, sym="ABB", fy="FY26"):
    if db.company_by_symbol(conn, sym) is None:
        add_company(conn, sym, f"{sym} Ltd")
    return holds.hold(conn, sym, fy, "download", "not_on_nse", "NSE lists no report",
                      "Upload the report")


def _stage(conn, sym="ABB", fy="FY26"):
    return db.get_stage(conn, db.company_by_symbol(conn, sym)["id"], fy)["stage"]


def test_move_hold_to_waiting(conn):
    h = _hold(conn)
    w = waiting.move_hold_to_waiting(conn, h["id"], REASON, "2027-05-09", "note")
    closed = conn.execute("SELECT * FROM holds WHERE id = ?", (h["id"],)).fetchone()
    assert closed["status"] == "moved" and "moved to Waiting: " + REASON in closed["owner_note"]
    copy = json.loads(w["from_hold"])
    assert (copy["step"], copy["reason"], copy["prev_stage"]) == ("download", "not_on_nse", "on_hold")
    assert w["status"] == "waiting" and w["expected_by"] == "2027-05-09"
    assert _stage(conn) == "waiting"


def test_move_back_restores_hold(conn):
    h = _hold(conn)
    w = waiting.move_hold_to_waiting(conn, h["id"], REASON)
    new = waiting.move_waiting_to_hold(conn, w["id"], "report is out")
    assert new["status"] == "waiting_owner" and new["id"] != h["id"]
    assert (new["step"], new["reason"], new["detail"], new["action_needed"]) == \
        (h["step"], h["reason"], h["detail"], h["action_needed"])
    assert "back from Waiting: report is out" in new["owner_note"]
    assert conn.execute("SELECT status FROM waiting WHERE id = ?", (w["id"],)).fetchone()[0] == "moved_back"
    assert _stage(conn) == "on_hold"


def test_one_open_entry_per_year(conn):
    h = _hold(conn)
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    h2 = conn.execute("INSERT INTO holds (symbol, fy, step, attempt, reason, action_needed, status, created_at) "
                      "VALUES ('ABB','FY26','download',1,'x','a','waiting_owner','now')").lastrowid
    conn.commit()
    with pytest.raises(UserError, match="already on the Waiting tab"):
        waiting.move_hold_to_waiting(conn, h2, REASON)


def test_closed_hold_cannot_move(conn):
    h = _hold(conn)
    holds.skip(conn, "ABB", "FY26")
    with pytest.raises(UserError, match="already closed"):
        waiting.move_hold_to_waiting(conn, h["id"], REASON)


def test_reason_required(conn):
    h = _hold(conn)
    with pytest.raises(UserError, match="reason"):
        waiting.move_hold_to_waiting(conn, h["id"], " x ")


def test_bulk_move_all_or_none(conn):
    a, b = _hold(conn, "ABB"), _hold(conn, "XYZ")
    holds.skip(conn, "XYZ", "FY26")
    with pytest.raises(UserError):
        waiting.move_holds_to_waiting(conn, [a["id"], b["id"]], REASON)
    assert conn.execute("SELECT status FROM holds WHERE id = ?", (a["id"],)).fetchone()[0] == "waiting_owner"
    assert conn.execute("SELECT COUNT(*) FROM waiting").fetchone()[0] == 0
    assert _stage(conn) == "on_hold"


def test_remove_restores_prev_stage(conn):
    add_company(conn, "ABB", "ABB Ltd")
    cid = db.company_by_symbol(conn, "ABB")["id"]
    db.set_stage(conn, cid, "FY26", "not_filed")
    h = _hold(conn)          # hold() sets on_hold
    w = waiting.move_hold_to_waiting(conn, h["id"], REASON)
    waiting.remove(conn, w["id"], "uploaded by hand")
    assert conn.execute("SELECT status FROM waiting").fetchone()[0] == "removed"
    assert holds.open_hold(conn, "ABB", "FY26") is None
    assert _stage(conn) == "pending"     # was on_hold, but that hold is closed


def test_remove_keeps_stage_changed_since(conn):
    h = _hold(conn)
    w = waiting.move_hold_to_waiting(conn, h["id"], REASON)
    db.set_stage(conn, db.company_by_symbol(conn, "ABB")["id"], "FY26", "downloaded")  # upload
    waiting.remove(conn, w["id"])
    assert _stage(conn) == "downloaded"


def test_waiting_not_counted_as_open_hold(conn):
    h = _hold(conn)
    assert ui_data.open_holds_count(conn) == 1 and holds.has_open_hold(conn, "ABB", "FY26")
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    assert ui_data.open_holds_count(conn) == 0 and not holds.has_open_hold(conn, "ABB", "FY26")
    assert holds.list_holds(conn) == []
    assert waiting.counts(conn) == {"waiting": 1, "waiting_overdue": 0}


def test_fetch_and_resume_skip_waiting(conn, cfg):
    h = _hold(conn)
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    assert holds.blocks_fetch(conn, "ABB", "FY26")
    with pytest.raises(holds.HoldError):
        holds.resume(conn, "ABB", "FY26")
    # a report file placed meanwhile is not picked up by extract
    (cfg.paths.data / "ABB").mkdir(parents=True, exist_ok=True)
    make_indofarm_pdf(cfg.paths.data / "ABB" / "annual_report_FY26.pdf")
    assert holds.new_report_file(conn, "ABB", "FY26") is None
    assert holds.check_and_extract(conn, "ABB", "FY26") == "waiting"


def test_hold_stuck_ignores_waiting(conn):
    h = _hold(conn)
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    assert holds.hold_stuck(conn) == []
    assert _stage(conn) == "waiting"


def test_cleanup_keeps_pdf_while_waiting(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    pdf = make_indofarm_pdf(cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf")
    extract.extract_company(conn, "INDOFARM", "FY26")
    importer.import_file(conn, copy_fixture(cfg, "INDOFARM", "businesses_FY26.json"))
    h = holds.hold(conn, "INDOFARM", "FY25", "download", "not_on_nse", "d", "a")
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    r = cleanup.cleanup(conn)
    assert pdf.exists() and r.files == []
    assert db.get_stage(conn, cid, "FY25")["stage"] == "waiting"


def test_purge_cleans_waiting(conn, cfg):
    h = _hold(conn)
    waiting.move_hold_to_waiting(conn, h["id"], REASON)
    assert ("waiting", "symbol") in purge.company_tables(conn)
    purge.purge(conn, "ABB", record=False)
    assert conn.execute("SELECT COUNT(*) FROM waiting").fetchone()[0] == 0


def test_list_waiting_overdue(conn):
    h = _hold(conn)
    w = waiting.move_hold_to_waiting(conn, h["id"], REASON, "2020-01-01")
    [row] = waiting.list_waiting(conn)
    assert row["overdue"] and row["hold_reason"] == "not_on_nse" and row["name"] == "ABB Ltd"
    assert waiting.counts(conn)["waiting_overdue"] == 1
    waiting.edit(conn, w["id"], expected_by="2099-01-01")
    assert not waiting.list_waiting(conn)[0]["overdue"]
