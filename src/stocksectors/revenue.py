"""R5: each business's revenue, found by code in the segment table (never by the AI).

:func:`resolve_business_revenue` takes the text of the segment page and the page after it
(as written by ``extract.page_text_for_ai``: cells joined by " | ", "·" for an empty cell)
and the printed totals (revenue from operations, and total income or the segment total
when the table adds up to that instead). The rule:

1. Find a row labelled revenue, sales, turnover, income or external (not inter-segment,
   result, assets, ...) that holds one of the totals. Rows labelled 'external' are tried
   first, then 'segment ...' rows, then the rest; a row labelled only with a year
   ('2024-25', years printed as rows) takes the label of the row above.
2. The figures just before that total on the same row are the business revenues if they
   add up to it (to 0.01%). When the table repeats each business for two years
   (business 1 FY26, business 1 FY25, business 2 FY26, ...), every second figure is used.
3. Failing that, for tables with one business per row, the figures in the total's column
   in the rows above the total row are used, if they add up to it.
4. Nothing adds up: None. No figure is guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

EMPTY = {"·", "-", "–", "—", "nil", ""}
_NUMBER = re.compile(r"\(?-?\d[\d,]*(?:\.\d+)?\)?")
_YEAR_LABEL = re.compile(r"^(?:fy\s*)?\d{4}\s*[-–]\s*\d{2,4}$")
_REVENUE_LABEL = re.compile(r"revenue|sales|turnover|income|external")
_EXCLUDED_LABEL = re.compile(r"inter[\s-]*segment|intersegment|elimination|result|asset|"
                             r"liabilit|profit|expense|capital|depreciation|tax|less\b")
_STOP_ROWS = re.compile(r"\btotal\b|inter[\s-]*segment|elimination|result|less\b")
_ELIMINATION_ROW = re.compile(r"inter[\s-]*segment|intersegment|elimination")
# geography, not business: 'Within India / Outside India' tables also add up to the total
_GEO_LABEL = re.compile(r"\bindia\b|outside|domestic|export|overseas|abroad|rest of the world|"
                        r"foreign|geograph")
MAX_GAP_ROWS = 3       # rows without a figure allowed between business rows (wrapped labels)


@dataclass
class Resolved:
    """Business revenues that reconcile with a printed total."""
    values: list[float]          # one per business, in table order (0 for an empty cell)
    total: float                 # the printed total they add up to
    total_index: int             # which of the given totals matched
    basis: str                   # revenue_from_operations (first total) | total_income
    method: str                  # row | row_every_second | rows_above
    page: int                    # index into the given pages
    row: str                     # label of the row the figures come from
    labels: list[str] | None = None   # business labels (rows_above only)


def parse_number(token: str) -> float | None:
    """'1,27,624.66' -> 127624.66, '625,928' -> 625928.0, '(16.91)' -> -16.91,
    '-' / '·' / 'Nil' -> 0.0; None when the token is not a number."""
    t = token.strip().rstrip("*#@^")
    if t.lower() in EMPTY:
        return 0.0
    if not _NUMBER.fullmatch(t) or _YEAR_LABEL.match(t):
        return None
    neg = t.startswith("(") and t.endswith(")") or t.startswith("-")
    digits = t.strip("()").lstrip("-").replace(",", "")
    try:
        v = float(digits)
    except ValueError:
        return None
    return -v if neg else v


@dataclass
class _Row:
    label: str
    figures: list[float]


def _rows(text: str) -> list[_Row]:
    """Table rows of a page: label (text before the first figure) and figures in order."""
    out: list[_Row] = []
    for line in text.splitlines():
        cells = [c.strip() for c in line.split(" | ")] if " | " in line else [line.strip()]
        label_parts, figures = [], []
        for cell in cells:
            tokens = cell.split() or [cell]
            parsed = [parse_number(t) for t in tokens]
            if all(p is not None for p in parsed):
                figures += parsed
            elif not figures:
                label_parts.append(cell)
        label = " ".join(label_parts).lower()
        if _YEAR_LABEL.match(label) and out:        # years as rows: '2024-25 | ...'
            label = out[-1].label
        elif label_parts and _YEAR_LABEL.match(label_parts[-1].lower()):
            label = " ".join(label_parts[:-1]).lower()
        out.append(_Row(label, figures))
    return out


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= max(0.02, abs(b) * 1e-4)


def _same(a: float, b: float) -> bool:
    return abs(a - b) <= 0.006


def _rank(label: str) -> int | None:
    if not _REVENUE_LABEL.search(label) or _EXCLUDED_LABEL.search(label):
        return None
    return 0 if "external" in label else 1 if "segment" in label else 2


def _from_row(figures: list[float], t: int, total: float) -> tuple[list[float], str] | None:
    """Figures just before position t that add up to total (every figure, or every
    second one for tables that interleave the two years)."""
    before = figures[:t]
    for stride, method in ((1, "row"), (2, "row_every_second")):
        seq = before[-stride::-stride]          # nearest first
        acc = 0.0
        for k, v in enumerate(seq, 1):
            acc += v
            picked = seq[:k]
            if sum(1 for x in picked if x) >= 2 and _close(acc, total):
                return list(reversed(picked)), method
    return None


def _from_rows_above(rows: list[_Row], r: int, total: float) -> tuple[list[float], list[str]] | None:
    """One business per row: the figures in the total's column (counted from the right)
    in the rows above row r."""
    t = next(k for k, v in enumerate(rows[r].figures) if _same(v, total))
    col = len(rows[r].figures) - t          # position from the right
    values, labels, gap = [], [], 0
    for row in reversed(rows[:r]):
        if not values and _ELIMINATION_ROW.search(row.label) and \
                (len(row.figures) < col or not row.figures[-col]):
            continue    # 'Less: Inter segment revenue | - | -' just above the total (ADVAIT)
        if _STOP_ROWS.search(row.label):
            break
        if len(row.figures) < col:
            gap += 1
            if gap > MAX_GAP_ROWS or values and not row.label:
                break
            continue
        gap = 0
        values.append(row.figures[-col])
        labels.append(row.label)
        if sum(1 for x in values if x) >= 2 and _close(sum(values), total):
            if all(_GEO_LABEL.search(lb) for lb in labels if lb):
                return None     # a geographic split, not businesses
            return list(reversed(values)), list(reversed(labels))
    return None


def resolve_business_revenue(pages: list[str], totals: list[float]) -> Resolved | None:
    """Business revenues from the segment page (and the page after it) that add up to one
    of the printed totals; None when no row reconciles."""
    totals = [t for t in totals if t]
    page_rows = [_rows(text or "") for text in pages]
    candidates = []        # (rank, page, row index, total index, position of total)
    for p, rows in enumerate(page_rows):
        for r, row in enumerate(rows):
            for ti, total in enumerate(totals):
                for pos, v in enumerate(row.figures):
                    if _same(v, total):
                        candidates.append((_rank(row.label), p, r, ti, pos))
    basis = ("revenue_from_operations", "total_income")
    ranked = sorted((c for c in candidates if c[0] is not None), key=lambda c: c[:2])
    for _, p, r, ti, pos in ranked:
        row = page_rows[p][r]
        got = _from_row(row.figures, pos, totals[ti])
        if got:
            return Resolved(got[0], totals[ti], ti, basis[min(ti, 1)], got[1], p, row.label)
    for _, p, r, ti, _ in sorted(candidates, key=lambda c: (c[1], c[2])):
        label = page_rows[p][r].label
        if _EXCLUDED_LABEL.search(label) and "total" not in label:
            continue
        got = _from_rows_above(page_rows[p], r, totals[ti])
        if got:
            return Resolved(got[0], totals[ti], ti, basis[min(ti, 1)], "rows_above", p, label,
                            got[1])
    return None
