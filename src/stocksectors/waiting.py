"""Waiting tab: company-years the owner set aside by hand until their report is out.

A typical case is a company whose year ends in December: its FY26 report is not out yet,
so the download hold would only sit on Holds & uploads. The owner moves the hold here;
nothing runs for a waiting company-year (stage ``waiting``) until it is moved back.
Nothing is ever moved here automatically.

    move_hold_to_waiting(...)   hold -> Waiting (the hold is closed as 'moved')
    move_waiting_to_hold(...)   Waiting -> a new open hold with the same step and reason
    remove(...)                 close the entry; the stage goes back to what it was
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import date

from . import db, holds
from .errors import UserError

log = logging.getLogger(__name__)

HOLD_FIELDS = ("id", "step", "reason", "detail", "action_needed", "attempt", "status")


def _company_id(conn: sqlite3.Connection, symbol: str) -> int | None:
    row = db.company_by_symbol(conn, symbol)
    return row["id"] if row is not None else None


def _set_stage(conn: sqlite3.Connection, symbol: str, fy: str, stage: str, message: str) -> None:
    cid = _company_id(conn, symbol)
    if cid is not None:
        db.set_stage(conn, cid, fy, stage, message, commit=False)


def _clean_date(value: str | None) -> str | None:
    if value is None or not str(value).strip():
        return None
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise UserError(f"Expected by must be a date like 2027-05-09, not '{value}'.") from None


def _get(conn: sqlite3.Connection, waiting_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM waiting WHERE id = ?", (waiting_id,)).fetchone()
    if row is None:
        raise UserError(f"Waiting entry #{waiting_id} does not exist.")
    return row


def _open(conn: sqlite3.Connection, waiting_id: int) -> sqlite3.Row:
    row = _get(conn, waiting_id)
    if row["status"] != "waiting":
        raise UserError(f"{row['symbol']} {row['fy']} is no longer waiting ({row['status']}).")
    return row


# ------------------------------------------------------------------ hold -> Waiting
def _move_one(conn: sqlite3.Connection, hold_id: int, reason: str, expected_by: str | None,
              note: str | None) -> sqlite3.Row:
    """Move one hold without committing (callers commit or roll back)."""
    h = conn.execute("SELECT * FROM holds WHERE id = ?", (hold_id,)).fetchone()
    if h is None:
        raise UserError(f"Hold #{hold_id} does not exist.")
    if h["status"] not in holds.OPEN:
        raise UserError(f"{h['symbol']} {h['fy']}: this hold is already closed.")
    sym, fy = h["symbol"], h["fy"]
    if conn.execute("SELECT 1 FROM waiting WHERE symbol = ? AND fy = ? AND status = 'waiting'",
                    (sym, fy)).fetchone():
        raise UserError(f"{sym} {fy} is already on the Waiting tab.")
    cid = _company_id(conn, sym)
    stage = db.get_stage(conn, cid, fy) if cid is not None else None
    copy = {k: h[k] for k in HOLD_FIELDS}
    copy["prev_stage"] = stage["stage"] if stage else None
    wid = conn.execute(
        "INSERT INTO waiting (symbol, fy, reason, expected_by, from_hold, status, owner_note, "
        "created_at) VALUES (?,?,?,?,?,'waiting',?,?)",
        (sym, fy, reason, expected_by, json.dumps(copy), note, db.now())).lastrowid
    holds.resolve(conn, sym, fy, f"moved to Waiting: {reason}", commit=False, status="moved")
    _set_stage(conn, sym, fy, "waiting", f"Waiting: {reason}"
               + (f" (expected by {expected_by})" if expected_by else ""))
    return conn.execute("SELECT * FROM waiting WHERE id = ?", (wid,)).fetchone()


def _check_reason(reason: str | None) -> str:
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise UserError("Give a reason (at least 3 characters), e.g. 'Year ends in December, "
                        "report not out yet'.")
    return reason


def move_holds_to_waiting(conn: sqlite3.Connection, hold_ids: list[int], reason: str,
                          expected_by: str | None = None,
                          note: str | None = None) -> list[sqlite3.Row]:
    """Move several holds in one transaction: all of them, or none when one fails."""
    reason = _check_reason(reason)
    expected_by = _clean_date(expected_by)
    note = (note or "").strip() or None
    if not hold_ids:
        raise UserError("Choose at least one hold.")
    try:
        rows = [_move_one(conn, int(i), reason, expected_by, note) for i in dict.fromkeys(hold_ids)]
        conn.commit()
    except BaseException:
        conn.rollback()
        holds.write_report(conn)    # resolve() rewrote it inside the rolled-back transaction
        raise
    holds.write_report(conn)
    for r in rows:
        log.info('%s %s: Holds -> Waiting by owner ("%s")', r["symbol"], r["fy"], reason)
    return rows


def move_hold_to_waiting(conn: sqlite3.Connection, hold_id: int, reason: str,
                         expected_by: str | None = None, note: str | None = None) -> sqlite3.Row:
    """Close the hold as 'moved', create the Waiting entry, set the stage to 'waiting'."""
    return move_holds_to_waiting(conn, [hold_id], reason, expected_by, note)[0]


# ------------------------------------------------------------------ Waiting -> hold
def _back_one(conn: sqlite3.Connection, waiting_id: int, note: str | None) -> sqlite3.Row:
    w = _open(conn, waiting_id)
    sym, fy = w["symbol"], w["fy"]
    if holds.open_hold(conn, sym, fy) is not None:
        raise UserError(f"{sym} {fy} already has an open hold.")
    old = json.loads(w["from_hold"] or "{}")
    owner_note = "back from Waiting" + (f": {note}" if note else "")
    hid = conn.execute(
        "INSERT INTO holds (symbol, fy, step, attempt, reason, detail, action_needed, status, "
        "owner_note, created_at) VALUES (?,?,?,?,?,?,?,'waiting_owner',?,?)",
        (sym, fy, old.get("step") or "download", old.get("attempt") or 1,
         old.get("reason") or "waiting", old.get("detail") or w["reason"],
         old.get("action_needed") or "Upload the report or retry the download.", owner_note,
         db.now())).lastrowid
    conn.execute("UPDATE waiting SET status = 'moved_back', closed_at = ?, owner_note = "
                 "COALESCE(?, owner_note) WHERE id = ?", (db.now(), note, waiting_id))
    h = conn.execute("SELECT * FROM holds WHERE id = ?", (hid,)).fetchone()
    _set_stage(conn, sym, fy, "on_hold", f"HOLD #{hid} {h['step']}/{h['reason']} "
               f"(waiting_owner, back from Waiting): {h['detail']}. Next: {h['action_needed']}")
    return h


def move_waitings_to_hold(conn: sqlite3.Connection, waiting_ids: list[int],
                          note: str | None = None) -> list[sqlite3.Row]:
    """Move several entries back in one transaction (all or none). Returns the new holds."""
    note = (note or "").strip() or None
    if not waiting_ids:
        raise UserError("Choose at least one waiting stock.")
    try:
        rows = [_back_one(conn, int(i), note) for i in dict.fromkeys(waiting_ids)]
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    holds.write_report(conn)
    for h in rows:
        log.info('%s %s: Waiting -> Holds by owner ("%s")', h["symbol"], h["fy"], note or "")
    return rows


def move_waiting_to_hold(conn: sqlite3.Connection, waiting_id: int,
                         note: str | None = None) -> sqlite3.Row:
    """Re-open a hold like the one it came from; the entry becomes 'moved_back'."""
    return move_waitings_to_hold(conn, [waiting_id], note)[0]


# ------------------------------------------------------------------ remove / edit / list
def remove(conn: sqlite3.Connection, waiting_id: int, note: str | None = None) -> None:
    """Close the entry (dealt with another way); no hold. The stage goes back to the one
    it had before the move, unless something else changed it since."""
    w = _open(conn, waiting_id)
    note = (note or "").strip() or None
    prev = json.loads(w["from_hold"] or "{}").get("prev_stage") or "pending"
    conn.execute("UPDATE waiting SET status = 'removed', closed_at = ?, owner_note = "
                 "COALESCE(?, owner_note) WHERE id = ?", (db.now(), note, waiting_id))
    if holds.is_waiting(conn, w["symbol"], w["fy"]):
        if prev == "on_hold":     # the hold was closed by the move: do not claim it is open
            prev = "pending"
        _set_stage(conn, w["symbol"], w["fy"], prev,
                   f"Removed from Waiting by owner{': ' + note if note else ''}")
    conn.commit()
    log.info('%s %s: removed from Waiting by owner ("%s")', w["symbol"], w["fy"], note or "")


def edit(conn: sqlite3.Connection, waiting_id: int, reason: str | None = None,
         expected_by: str | None = ..., note: str | None = None) -> sqlite3.Row:
    """Change reason, expected date or note of an open entry (None / ... = keep)."""
    w = _open(conn, waiting_id)
    sets, params = [], []
    if reason is not None:
        sets.append("reason = ?")
        params.append(_check_reason(reason))
    if expected_by is not ...:
        sets.append("expected_by = ?")
        params.append(_clean_date(expected_by))
    if note is not None:
        sets.append("owner_note = ?")
        params.append(note.strip() or None)
    if sets:
        conn.execute(f"UPDATE waiting SET {', '.join(sets)} WHERE id = ?", (*params, w["id"]))
        conn.commit()
    return _get(conn, waiting_id)


def list_waiting(conn: sqlite3.Connection, status: str = "waiting") -> list[dict]:
    """Entries with company name, days waiting, overdue flag and the original hold reason."""
    today = date.today()
    rows = conn.execute(
        "SELECT w.*, c.id AS company_id, c.name FROM waiting w LEFT JOIN companies c "
        "ON c.symbol = w.symbol WHERE w.status = ? ORDER BY w.symbol, w.fy", (status,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        old = json.loads(r["from_hold"] or "{}")
        d["hold_reason"] = old.get("reason")
        d["hold_step"] = old.get("step")
        d["hold_detail"] = old.get("detail")
        d.pop("from_hold", None)
        created = date.fromisoformat(r["created_at"][:10])
        d["days_waiting"] = (today - created).days
        d["overdue"] = bool(r["expected_by"]) and date.fromisoformat(r["expected_by"]) < today \
            and r["status"] == "waiting"
        out.append(d)
    return out


def counts(conn: sqlite3.Connection) -> dict[str, int]:
    """{'waiting': open entries, 'waiting_overdue': those past their expected date}."""
    today = date.today().isoformat()
    n, late = conn.execute(
        "SELECT COUNT(*), SUM(CASE WHEN expected_by IS NOT NULL AND expected_by < ? THEN 1 "
        "ELSE 0 END) FROM waiting WHERE status = 'waiting'", (today,)).fetchone()
    return {"waiting": n or 0, "waiting_overdue": late or 0}
