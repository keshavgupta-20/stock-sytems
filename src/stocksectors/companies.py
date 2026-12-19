"""Load EQUITY_L.csv (NSE equity list) into the companies table."""
from __future__ import annotations

import csv
import sqlite3
from datetime import datetime
from pathlib import Path

from .errors import UserError


def parse_listing_date(text: str) -> str | None:
    """'06-OCT-2008' -> '2008-10-06'; None when blank or unparseable."""
    try:
        return datetime.strptime(text.strip(), "%d-%b-%Y").date().isoformat()
    except (ValueError, AttributeError):
        return None


def read_equity_list(path: Path) -> list[dict[str, str]]:
    """Rows of EQUITY_L.csv with header names and values trimmed."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{(k or "").strip(): (v or "").strip() for k, v in row.items()}
                for row in csv.DictReader(f)]


def excluded_symbols() -> set[str]:
    """Symbols left out everywhere (config.yaml exclude_symbols), e.g. suspended by NSE."""
    from .config import get_config
    return {str(s).upper() for s in (getattr(get_config(), "exclude_symbols", None) or [])}


def load_companies(conn: sqlite3.Connection, path: Path,
                   symbols: set[str] | None = None) -> dict[str, int]:
    """Upsert companies by ISIN (updates symbol, name, series, listing date).

    Returns counts: {'inserted', 'updated', 'skipped'}.
    """
    counts = {"inserted": 0, "updated": 0, "skipped": 0}
    rows = read_equity_list(path)
    excluded = excluded_symbols()
    for r in rows:
        symbol, isin = r.get("SYMBOL", "").upper(), r.get("ISIN NUMBER", "")
        if not symbol or not isin or (symbols and symbol not in symbols):
            continue
        if symbol in excluded:   # config.yaml exclude_symbols
            counts["skipped"] += 1
            continue
        existing = conn.execute("SELECT id FROM companies WHERE isin = ?", (isin,)).fetchone()
        values = (symbol, r.get("NAME OF COMPANY", symbol), r.get("SERIES"),
                  parse_listing_date(r.get("DATE OF LISTING", "")))
        try:
            if existing:
                conn.execute("UPDATE companies SET symbol=?, name=?, series=?, listing_date=? "
                             "WHERE id=?", (*values, existing["id"]))
                counts["updated"] += 1
            else:
                conn.execute("INSERT INTO companies (symbol, name, series, listing_date, isin) "
                             "VALUES (?, ?, ?, ?, ?)", (*values, isin))
                counts["inserted"] += 1
        except sqlite3.IntegrityError as e:
            print(f"  {symbol}: skipped ({e}). Check EQUITY_L.csv for a duplicate symbol.")
            counts["skipped"] += 1
    conn.commit()
    return counts


def set_watchlist(conn: sqlite3.Connection, company_id: int, on: bool) -> None:
    """Add or remove a company from the watchlist."""
    conn.execute("UPDATE companies SET watchlist = ? WHERE id = ?", (1 if on else 0, company_id))
    conn.commit()


def add_note(conn: sqlite3.Connection, company_id: int, body: str) -> None:
    """Store a free-text note for a company."""
    body = (body or "").strip()
    if not body:
        raise UserError("Note is empty. Type some text first.")
    from .db import now
    conn.execute("INSERT INTO notes (company_id, body, created_at) VALUES (?, ?, ?)",
                 (company_id, body, now()))
    conn.commit()
