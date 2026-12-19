"""Display formatting: money, %, growth, dates, paths."""
from __future__ import annotations

from datetime import datetime

import pandas as pd

DASH = "—"


def missing(v) -> bool:
    return v is None or (isinstance(v, float) and pd.isna(v)) or v is pd.NA


def money(v) -> str:
    """Rs crore, 1 decimal, thousands separators: 'Rs 1,166.0 Cr'."""
    return DASH if missing(v) else f"Rs {float(v):,.1f} Cr"


def pct(v) -> str:
    """'58.0%'."""
    return DASH if missing(v) else f"{float(v):.1f}%"


def growth(v) -> str:
    """'+9.0%' (sign always shown)."""
    return DASH if missing(v) else f"{float(v):+.1f}%"


def growth_color(v) -> str:
    """green / red / gray per the formatting rules."""
    if missing(v):
        return "gray"
    return "green" if v > 0 else "red" if v < 0 else "gray"


def date(v) -> str:
    """'28 Aug 2026' from an ISO date or datetime string."""
    if missing(v) or not v:
        return DASH
    try:
        return datetime.fromisoformat(str(v)).strftime("%d %b %Y")
    except ValueError:
        return str(v)


def datetime_short(v) -> str:
    """'16 Dec 10:12'."""
    if missing(v) or not v:
        return DASH
    try:
        return datetime.fromisoformat(str(v)).strftime("%d %b %H:%M")
    except ValueError:
        return str(v)


def path(v) -> str:
    """'Sector › Sub-sector › Category' from a list or a ' > ' string."""
    if isinstance(v, (list, tuple)):
        return " › ".join(v)
    return DASH if missing(v) or not v else str(v).replace(" > ", " › ")
