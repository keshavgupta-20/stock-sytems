"""Module 2: cut an annual report PDF down to the pages the AI needs (pages_<FY>.txt).

Each PDF line is cleaned first (broken glyphs, letter-spaced words, rupee signs
rendered as letters, page-edge tab numbers). The written text is rebuilt from line
positions: spreads are split into halves, text columns are detected and read one
after the other, table rows stay on one line (cells joined by " | ") and prose keeps
its reading order. Pages are scored with the keyword groups in keywords.yaml, then
chosen by the rules in :func:`plan_pages`; data/<SYMBOL>/selection_<FY>.csv says why
each page was or was not chosen.
"""
from __future__ import annotations

import csv
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pymupdf
import yaml

from . import db
from .config import PROJECT_ROOT, get_config

KEYWORDS_FILE = PROJECT_ROOT / "keywords.yaml"

# In-code copy of keywords.yaml, used when the file is missing or cannot be read.
DEFAULT_GROUPS: list[dict] = [
    {"role": "segment", "weight": 10, "words": [
        "segment information", "operating segments", "reportable segment", "segment revenue",
        "segment wise", "segment performance", "segment results"]},
    {"role": "single_segment", "weight": 10, "words": [
        "ind as 108", "single segment", "single reportable segment", "one reportable segment",
        "single operating segment", "entity wide disclosures",
        "information about products and services"]},
    {"role": "brsr", "weight": 10, "words": [
        "details of business activities", "products/services sold by the entity", "nic code"]},
    {"role": "breakdown", "weight": 8, "words": [
        "revenue mix", "revenue break up", "revenue breakup", "revenue contribution",
        "contribution to revenue", "share in total revenue", "line of business",
        "lines of business", "vertical wise", "division wise", "divisional performance",
        "divisional revenue"]},
    {"role": "revenue_note", "weight": 6, "words": [
        "revenue from operations", "disaggregation of revenue",
        "revenue from contracts with customers", "product wise"]},
    {"role": "mdna", "weight": 6, "words": [
        "management discussion and analysis", "business overview", "company overview",
        "our businesses", "business segments", "business verticals", "business divisions",
        "business review", "product portfolio", "products and services", "what we do",
        "at a glance", "corporate snapshot"]},
    {"weight": 6, "words": ["principal products", "principal business activities",
                            "nature of business"]},
    {"weight": 4, "words": ["sale of products", "sale of services"]},
    {"weight": 4, "words": ["subsidiaries", "joint venture", "form aoc 1"]},
    {"weight": 2, "words": ["associates"]},
    {"weight": 1, "words": ["manufactur", "products", "brands", "plants", "capacity"]},
    {"role": "penalty", "weight": -8, "words": [
        "key audit matter", "report on the audit of", "annexure b to the independent auditor",
        "reporting under clause 3", "struck off", "related party disclosures",
        "key managerial personnel", "key management personnel", "secretarial",
        "vigil mechanism", "whistle blower", "scope 1", "air emissions",
        "investor education and protection fund", "employee stock option",
        "statement of net assets and profit or loss attributable", "forensic audit",
        "material accounting policies", "significant accounting policies",
        "notice is hereby given", "remuneration policy"]},
]


def load_keywords(path: Path = KEYWORDS_FILE) -> list[dict]:
    """Keyword groups from keywords.yaml ({role?, weight, words}); the in-code copy if the
    file is missing or malformed."""
    try:
        groups = yaml.safe_load(path.read_text(encoding="utf-8"))["groups"]
        out = []
        for g in groups:
            words = [str(w).lower() for w in g["words"]]
            if not words or not isinstance(g["weight"], int):
                raise ValueError(g)
            out.append({"role": g.get("role"), "weight": g["weight"], "words": words})
        return out
    except Exception:  # noqa: BLE001 - any problem with the file means: use the fallback
        return [dict(g, role=g.get("role")) for g in DEFAULT_GROUPS]


GROUPS: list[dict] = load_keywords()
KEYWORDS: list[tuple[list[str], int]] = [(g["words"], g["weight"]) for g in GROUPS]

MUST_SCORE = 8
TABLE_BONUS = 4
TRIM_TOKENS = 1500          # chosen pages above this are trimmed (D5)
TRIM_CONTEXT = 8            # lines kept before and after each keyword hit
MIN_TRIMMED_TOKENS = 100    # a trimmed page smaller than this is not worth including
NUMERIC = re.compile(r"^(?:Rs\.?\s?)?[\s\(\)\-–—\d,.%₹$]+$")
PAGE_NUMBER_LINE = re.compile(r"^\s*\d{1,4}\s*$")
MARGIN_TAB = re.compile(r"^\d{1,2}$")
MARGIN_PT = 30
# narrowest gap between text columns; real reports use ~13pt (Tata Power FY26 p121)
MIN_COLUMN_GAP = 10
# a plain-text row: label followed by two or more numbers ("Cranes  225.05  198.10")
SPACED_ROW = re.compile(r"^\s*[^\d\s|].*?(?:\s+\(?-?[\d,]*\d(?:\.\d+)?\)?%?){2,}\s*$")
BUSINESS_WORDS = ("business", "division", "segment", "vertical")
# headings that make a page an MD&A / business-review page for the neighbour rule (D3)
MDNA_MARKERS = ("management discussion and analysis", "business review", "business overview",
                "our businesses", "business segments", "business verticals",
                "business divisions")


class ExtractError(Exception):
    """Extraction cannot run for a company-year (message says what to do)."""


# ------------------------------------------------------------------ text cleaning (A)
_GLYPHS = {"Ɵ": "ti", "Ʃ": "tt", "Ō": "ft", "ƞ": "tf", "ǥ": "", "Ǧ": ""}
_GLYPH_RX = re.compile("|".join(map(re.escape, _GLYPHS)))


def normalise_glyphs(text: str) -> str:
    """Fix ligatures (NFKC) and the glyphs some PDFs use for 'ti', 'tt', 'ft', 'tf'."""
    return _GLYPH_RX.sub(lambda m: _GLYPHS[m.group(0)], unicodedata.normalize("NFKC", text))


# 5+ single letters separated by spaces ("f o l l o w i n g"); 2+ spaces mark a word gap
_SPACED = re.compile(r"(?<!\S)(?:[A-Za-z] {1,3}){4,}[A-Za-z](?=[\s.,;:!?)]|$)")


def _join_spaced(m: re.Match) -> str:
    words = ["".join(w.split()) for w in re.split(r" {2,}", m.group(0))]
    if len(words) == 1:   # no word gaps: split "LNGplayer" -> "LNG player", "someThing"
        w = re.sub(r"(?<=[A-Z]{2})(?=[a-z])", " ", words[0])
        words = [re.sub(r"(?<=[a-z])(?=[A-Z])", " ", w)]
    return " ".join(words)


def join_letter_spaced(text: str) -> str:
    """'L N G p l a y e r' -> 'LNG player'; normal text and '1 2 3' are left alone."""
    return _SPACED.sub(_join_spaced, text)


_MONEY = r"\d[\d,]*(?:\.\d+)?"
_UNIT = r"(?i:crores?|lakhs?|cr\b|mn\b)"
# rupee sign rendered as I, H, C or ` : before a number with a unit, or before the unit
_RS_UNIT = re.compile(rf"(?<![A-Za-z0-9])[IHC`] ?(?=(?:{_MONEY} ?{_UNIT})|(?i:crores?|lakhs?)\b)")
# ... or directly before an amount with thousands separators or decimals ("I5,554", "H0.40")
_RS_AMOUNT = re.compile(r"(?<![A-Za-z0-9])[IHC`](?=\d{1,3}(?:,\d{2,3})+(?:\.\d+)?\b|\d+\.\d+)")


def normalise_rupee(text: str) -> str:
    """'I5,554 crores' -> 'Rs 5,554 crores', '(in I crore)' -> '(in Rs crore)'."""
    return _RS_AMOUNT.sub("Rs ", _RS_UNIT.sub("Rs ", text))


def clean_chars(text: str) -> str:
    """A1-A3: glyphs, letter-spaced words and rupee signs."""
    return normalise_rupee(join_letter_spaced(normalise_glyphs(text)))


# ------------------------------------------------------------------ scoring (C)
def _norm_text(text: str) -> str:
    """Lower-case matching text: cleaned characters, hyphenated line ends rejoined,
    dashes as spaces, '&' as 'and', whitespace collapsed."""
    t = clean_chars(text)
    t = re.sub(r"(\w)-[ \t]*\n\s*(\w)", r"\1\2", t)
    t = t.lower().replace("&", " and ")
    t = re.sub(r"[-–—‐‑]", " ", t)
    t = re.sub(r"\s*/\s*", "/", t)
    return " ".join(t.split())


def is_numeric_row(line: str) -> bool:
    """A table row with numbers: 'Cranes | 225.05 | 198.10' or 'Cranes  225.05  198.10'."""
    if " | " in line:
        cells = [c.strip() for c in line.split(" | ") if c.strip() != EMPTY_CELL]
        nums = sum(1 for c in cells[1:] if NUMERIC.match(c) and any(ch.isdigit() for ch in c))
        return nums >= max(1, (len(cells) - 1) / 2)
    return bool(SPACED_ROW.match(line))


@dataclass
class PageInfo:
    """What the scorer found on one page."""
    score: int
    hits: dict[str | None, list[str]] = field(default_factory=dict)  # role -> phrases
    numeric_rows: int = 0
    starts_numeric: bool = False   # a numeric row among the first 8 lines
    ends_numeric: bool = False     # the last line is a numeric row
    segment_counted: bool = False  # segment phrases scored (C3)

    def has(self, *roles: str) -> bool:
        return any(self.hits.get(r) for r in roles)

    @property
    def breakdown(self) -> bool:
        """Scored because of a segment or revenue-breakdown phrase."""
        return (self.segment_counted and self.has("segment")) or \
            self.has("single_segment", "breakdown")

    @property
    def keywords(self) -> list[str]:
        return [w for words in self.hits.values() for w in words]


def analyse_page(text: str) -> PageInfo:
    """Score one page and collect the facts the selection rules need."""
    t = _norm_text(text)
    hits: dict[str | None, list[str]] = {}
    for g in GROUPS:
        found = [w for w in g["words"] if w in t]
        if found:
            hits.setdefault(g["role"], []).extend(found)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    flags = [is_numeric_row(ln) for ln in lines]
    rows = sum(flags)
    info = PageInfo(0, hits, rows, any(flags[:8]), bool(flags and flags[-1]))
    info.segment_counted = rows >= 3 or info.has("single_segment")
    score = 0
    for g in GROUPS:
        if g["role"] == "segment" and not info.segment_counted:
            continue
        score += g["weight"] * sum(1 for w in g["words"] if w in t)
    if rows >= 3 and info.has("segment", "single_segment", "breakdown"):
        score += TABLE_BONUS
    info.score = score
    return info


def score_page(text: str) -> int:
    """Keyword score of one page (each keyword counted once per page)."""
    return analyse_page(text).score


def estimate_tokens(text: str) -> int:
    """Rough token count (1 token ~ 4 characters)."""
    return len(text) // 4 + 1


def trim_page(text: str, max_tokens: int = TRIM_TOKENS) -> tuple[str, bool]:
    """D5: for a page over max_tokens keep numeric rows plus TRIM_CONTEXT lines around
    each keyword hit; removed stretches become '[...]'. Returns (text, trimmed?)."""
    if estimate_tokens(text) <= max_tokens:
        return text, False
    words = [w for g in GROUPS if g["weight"] >= 4 for w in g["words"]]
    lines = text.splitlines()
    keep: set[int] = set()
    for k, line in enumerate(lines):
        if is_numeric_row(line):
            keep.add(k)
        if any(w in _norm_text(line) for w in words):
            keep.update(range(k - TRIM_CONTEXT, k + TRIM_CONTEXT + 1))
    out: list[str] = []
    for k, line in enumerate(lines):
        if k in keep:
            out.append(line)
        elif not out or out[-1] != "[...]":
            out.append("[...]")
    return "\n".join(out), True


# ------------------------------------------------------------------ selection (D)
_STATEMENT = r"(?:balance sheet|statement of profit and loss)\b"
_CONS_TITLE = re.compile(rf"^consolidated {_STATEMENT}")
_STD_TITLE = re.compile(rf"^(?:standalone )?{_STATEMENT}")
_REVENUE_BREAKDOWN_EXTRA = ("disaggregation of revenue", "product wise")
# the revenue note of the financial statements: "28 Revenue from operations"
_REVENUE_NOTE_TITLE = re.compile(
    r"^(?:note\s*)?\d{1,3}[.)]?\s*(?:\(?[a-z]\)\s*)?revenue from operations\b")


def _has_revenue_note_title(text: str) -> bool:
    """A numbered note heading line such as '28. Revenue from operations' (not a table row)."""
    return any(" | " not in ln and _REVENUE_NOTE_TITLE.match(_norm_text(ln))
               for ln in text.splitlines())


def _top(text: str, n: int = 8) -> str:
    return _norm_text("\n".join(text.splitlines()[:n]))


def _title_lines(text: str) -> list[str]:
    """Short lines (<= 10 words) among the first 8 and last 6 lines, normalised: where
    statement titles end up after layout."""
    lines = text.splitlines()
    return [_norm_text(ln) for ln in lines[:8] + lines[8:][-6:] if len(ln.split()) <= 10]


def _is_statement(text: str, title: re.Pattern) -> bool:
    """A statement page: a line starting with the statement title, and 'as at' or
    'year ended' on the page."""
    page = _norm_text(text)
    return any(title.match(t) for t in _title_lines(text)) and \
        ("as at" in page or "year ended" in page)


def fs_sections(texts: list[str], infos: list[PageInfo]) -> tuple[range | None, range | None]:
    """(consolidated, standalone) financial-statement page ranges (0-based), or None.

    A section starts at its first balance sheet / statement of profit and loss page and
    runs to the start of the other section, or to the AOC-1 / end of the report.
    """
    cons = std = None
    tops = [_top(t) for t in texts]
    for i, text in enumerate(texts):
        if infos[i].numeric_rows < 5:
            continue
        if cons is None and _is_statement(text, _CONS_TITLE):
            cons = i
        elif std is None and _is_statement(text, _STD_TITLE):
            std = i
    n = len(texts)

    def end_after(start: int) -> int:
        aoc = next((i for i in range(start + 1, n) if "form aoc 1" in tops[i]), None)
        return aoc if aoc is not None else n

    if cons is None:
        return None, (range(std, end_after(std)) if std is not None else None)
    if std is None:
        return range(cons, end_after(cons)), None
    if std < cons:
        return range(cons, end_after(cons)), range(std, cons)
    return range(cons, std), range(std, end_after(std))


# ------------------------------------------------------------------ must-have pages (R2)
# an amount as printed in a statement: 1,27,624.66 / 625,928 / 2,653.38 / 943.70 / 1557935184
_AMOUNT = re.compile(r"(?<![\w.,])\(?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?\)?(?![\d,])|"
                     r"(?<![\w.,])\(?\d+\.\d{2}\)?(?![\d.])|(?<![\w.,])\d{4,}(?![\d,.])")
# a Notes-column reference: 30, 2.28, 32(a)(b), 4 (i), 26.1
_NOTE_REF = re.compile(r"^\d{1,2}(?:\.\d{1,2})?[a-z]?(?:\s*\([a-z0-9]{1,4}\))*$")
# 'Profit', also with the fi ligature dropped ('Prot') or left as a private-use glyph (GMDCLTD)
_PROFIT = r"pro(?:fi|f|[\ue000-\uf8ff])?t"
_PL_ROWS = {
    "revenue": r"revenue from operations|income from operations",
    "other": r"other income",
    "finance": r"finance (?:cost|charge)|interest expense|borrowing cost",
    "depreciation": r"depreciation",
    # 'Profit before tax', 'Profit/(Loss) before tax', or 'Loss before tax' (RENUKA, SUTLEJTEX)
    "pbt": rf"(?:{_PROFIT}|\bloss)\b[^|]{{0,90}}\bbefore\b",
}
_BANK_ROWS = {
    "revenue": r"interest earned",
    "other": r"other income",
    "finance": r"interest expended",
    "depreciation": r"operating expenses",
    "pbt": rf"net {_PROFIT}|{_PROFIT} for the (?:year|period)",
}
_SEGMENT_HEADINGS = ("segment information", "segment reporting", "segment report",
                     "operating segment", "reportable segment", "segment revenue",
                     "segmental", "segment wise", "business segment")
_SEG_REVENUE_ROW = re.compile(r"revenue|sales|turnover|income|external")


def _rows_with_amounts(text: str) -> list[tuple[str, list[str], int]]:
    """(normalised line, cells, amount count) for every line holding an amount."""
    out = []
    for ln in text.splitlines():
        n = len(_AMOUNT.findall(ln))
        if n:
            out.append((_norm_text(ln), [c.strip() for c in ln.split(" | ")], n))
    return out


def _pl_match(text: str) -> tuple[str, str | None] | None:
    """('normal' | 'bank', note number of the revenue row) when the page is a statement of
    profit and loss judged by its rows, else None."""
    rows = _rows_with_amounts(text)
    lines = [_norm_text(ln) for ln in text.splitlines()]
    for kind, pats in (("normal", _PL_ROWS), ("bank", _BANK_ROWS)):
        found = {k: next((r for r in rows if re.search(p, r[0])), None) for k, p in pats.items()}
        if not found["other"]:   # 'Other Income | 26 | - | -' (PAISALO): no amount needed
            found["other"] = next((ln for ln in lines if re.search(pats["other"], ln)), None)
        if all(found.values()):
            cells = found["revenue"][1]
            note = next((c for c in cells[1:] if _NOTE_REF.match(c.lower())), None)
            return kind, note
    return None


def _has_notes_column(text: str, note: str | None) -> bool:
    """A Notes column: a note reference in the revenue row, or 'Note(s)' as a short header
    line near the top (board's-report summary tables have neither)."""
    if note:
        return True
    return any(re.search(r"\bnotes?\b", _norm_text(ln)) and len(ln.split()) <= 12
               for ln in text.splitlines()[:25])


def _consolidated_above_revenue(text: str) -> bool:
    lines = text.splitlines()
    k = next((i for i, ln in enumerate(lines)
              if re.search(_PL_ROWS["revenue"] + "|" + _BANK_ROWS["revenue"], _norm_text(ln))), 0)
    return "consolidated" in _norm_text("\n".join(lines[max(0, k - 40): k + 1]))


def find_pnl(texts: list[str], norm: list[str]) -> tuple[int, str | None] | None:
    """R2a: (page index, revenue note number) of the statement of profit and loss.

    The page comes after the first auditor's report, has revenue, other income, finance
    costs, depreciation and profit-before-tax rows (bank: interest earned, other income,
    interest expended, operating expenses, net profit), EPS on it or the next page and a
    Notes column. A consolidated one is preferred; 'previously reported' pages never count.
    """
    n = len(texts)
    audit = next((i for i in range(n) if "independent auditor" in norm[i] and
                  "opinion" in norm[i]), -1)
    found = []
    for i in range(audit + 1, n):
        if "previously reported" in norm[i]:
            continue
        m = _pl_match(texts[i])
        if m is None:
            continue
        eps = "earning" in norm[i] and "per" in norm[i] or \
            i + 1 < n and "earning" in norm[i + 1] and "per" in norm[i + 1]
        if m[0] == "normal" and not (eps and _has_notes_column(texts[i], m[1])):
            continue
        report = next((j for j in range(i - 1, -1, -1) if "independent auditor" in norm[j]), None)
        after_cons_report = report is not None and \
            "consolidated financial statements" in norm[report]
        found.append((i, m[1], _consolidated_above_revenue(texts[i]) or after_cons_report))
    if not found:
        return None
    best = next((f for f in found if f[2]), found[0])
    return best[0], best[1]


def _pnl_revenue(text: str) -> str | None:
    """The current-year revenue figure as printed in the P&L revenue row."""
    for t, cells, _ in _rows_with_amounts(text):
        if re.search(_PL_ROWS["revenue"] + "|" + _BANK_ROWS["revenue"], t):
            return next((c for c in cells[1:] if _AMOUNT.fullmatch(c)), None)
    return None


def find_revenue_note(texts: list[str], norm: list[str], pnl: int,
                      note: str | None) -> list[int]:
    """R2b: the page with the heading of the revenue note named in the P&L revenue row
    ('30 Revenue from operations', '2.28 Revenue from Operations'), plus the next page
    when the heading is near the bottom or repeated there ('(Contd.)'). When the note
    number is not printed in the row or by the heading (SHUKRAPHAR: it sits in the page
    margin), the first page with a 'Revenue from operations' heading that also prints the
    P&L revenue figure."""
    if not note:
        return _revenue_note_by_figure(texts, pnl)
    head = re.compile(rf"^(?:note\s*(?:no\.?\s*)?)?{re.escape(note.lower())}(?![\d]|\.\d)[.):]?\s")
    for j in range(pnl + 1, min(len(texts), pnl + 200)):
        lines = texts[j].splitlines()
        for k, ln in enumerate(lines):
            t = _norm_text(ln)
            if head.match(t) and ("revenue" in t or "income from operations" in t) and \
                    not _AMOUNT.search(ln.replace(note, "", 1)):
                after = sum(1 for x in lines[k + 1:] if is_numeric_row(x))
                nxt = j + 1 < len(texts) and any(
                    head.match(_norm_text(x)) for x in texts[j + 1].splitlines()[:12])
                return [j] + ([j + 1] if (after < 3 or nxt) and j + 1 < len(texts) else [])
    return _revenue_note_by_figure(texts, pnl)


def _revenue_note_by_figure(texts: list[str], pnl: int) -> list[int]:
    figure = _pnl_revenue(texts[pnl])
    if not figure:
        return []
    rx = re.compile(r"(?<![\d,.])" + re.escape(figure.strip("()")) + r"(?![\d])")
    for j in range(pnl + 1, min(len(texts), pnl + 120)):
        heads = [ln for ln in texts[j].splitlines() if not _AMOUNT.search(ln) and
                 re.search(_PL_ROWS["revenue"], _norm_text(ln)) and len(ln.split()) <= 8]
        if heads and rx.search(texts[j]):
            return [j]
    return []


def find_segment_pages(texts: list[str], norm: list[str], infos: list[PageInfo],
                       pnl: int) -> list[int]:
    """R2c: the first page after the P&L with a segment heading and a revenue row with 3+
    figures (or 'segment revenue' and 4+ table rows, for one-business-per-row tables), plus
    the next page when the note continues there."""
    n = len(texts)
    for j in range(pnl + 1, n):
        if not any(h in norm[j] for h in _SEGMENT_HEADINGS):
            continue
        strict = any(c >= 3 and _SEG_REVENUE_ROW.search(t) for t, _, c in _rows_with_amounts(texts[j]))
        loose = "segment revenue" in norm[j] and infos[j].numeric_rows >= 4
        if not (strict or loose):
            continue
        out = [j]
        if j + 1 < n and not infos[j + 1].has("penalty") and infos[j + 1].numeric_rows and \
                ("segment" in norm[j + 1] or infos[j + 1].starts_numeric):
            out.append(j + 1)
        return out
    return []


def must_have_pages(texts: list[str], norm: list[str],
                    infos: list[PageInfo]) -> list[tuple[int, str]]:
    """R2: the P&L, its revenue note and the segment note, in that order."""
    pl = find_pnl(texts, norm)
    if pl is None:
        return []
    out = [(pl[0], "pnl")]
    out += [(j, "revenue_note") for j in find_revenue_note(texts, norm, pl[0], pl[1])]
    out += [(j, "segment_note") for j in find_segment_pages(texts, norm, infos, pl[0])]
    return out


def _breakdown_phrases(info: PageInfo) -> set[str]:
    out = set(info.hits.get("single_segment", []) + info.hits.get("breakdown", []))
    if info.segment_counted:
        out |= set(info.hits.get("segment", []))
    return out | {w for w in info.hits.get("revenue_note", []) if w in _REVENUE_BREAKDOWN_EXTRA}


@dataclass
class Plan:
    """Result of :func:`plan_pages`."""
    chosen: list[int]               # 0-based, sorted
    texts: list[str]                # text to write per page (trimmed when chosen and long)
    log: list[dict]                 # one row per page for selection_<FY>.csv
    infos: list[PageInfo]


def plan_pages(page_texts: list[str], max_pages: int, max_tokens: int) -> Plan:
    """Choose pages within the page and token budget.

    Priority: BRSR Section A pages (D4); the revenue note ("Revenue from operations"
    table) of the consolidated statements, else the standalone ones; pages scoring >= 8, highest first, each followed
    by its continuation page (D1); the neighbours of MD&A revenue pages (D3); then the
    remaining pages with a positive score. Standalone statement pages are skipped
    when a consolidated section exists (D2). Long pages are trimmed (D5).
    """
    n = len(page_texts)
    infos = [analyse_page(t) for t in page_texts]
    norm = [_norm_text(t) for t in page_texts]
    cons, std = fs_sections(page_texts, infos)
    cons_phrases: set[str] = set()
    if cons is not None:
        for i in cons:
            cons_phrases |= _breakdown_phrases(infos[i])

    def section(i: int) -> str:
        return "cons" if cons is not None and i in cons else \
            "std" if std is not None and i in std else "other"

    skipped = set()
    if cons is not None and std is not None:
        for i in std:
            own = _breakdown_phrases(infos[i])
            if not (infos[i].score >= MUST_SCORE and own - cons_phrases):
                skipped.add(i)

    def follows(i: int) -> bool:
        a = infos[i]
        if i + 1 >= n or a.score < MUST_SCORE or not a.breakdown:
            return False
        b = infos[i + 1]
        if b.has("penalty") or i + 1 in skipped:
            return False
        return b.starts_numeric or b.has("segment", "single_segment", "breakdown") or \
            a.ends_numeric

    def neighbours(i: int) -> list[int]:
        if section(i) != "other" or not (
                any(m in norm[i] for m in MDNA_MARKERS) and "revenue" in norm[i] and
                any(w in norm[i] for w in BUSINESS_WORDS)):
            return []
        out = []
        for j in (i - 1, i + 1):
            if 0 <= j < n and j not in skipped and section(j) == section(i) and \
                    not infos[j].has("penalty") and \
                    (infos[j].numeric_rows or any(w in norm[j] for w in BUSINESS_WORDS)):
                out.append(j)
        return out

    order: list[tuple[int, str]] = must_have_pages(page_texts, norm, infos)   # R2
    order += [(i, "brsr") for i in range(n)
              if "nic code" in norm[i] or "details of business activities" in norm[i]]
    # the revenue note of the preferred statements (consolidated, else standalone)
    preferred = cons if cons is not None else std
    if preferred is not None:
        note = next((i for i in preferred if infos[i].numeric_rows >= 3 and
                     _has_revenue_note_title(page_texts[i])), None)
        if note is not None:
            order.append((note, "revenue_note"))
    must = sorted((i for i in range(n) if infos[i].score >= MUST_SCORE and i not in skipped),
                  key=lambda i: -infos[i].score)
    for i in must:
        order.append((i, "must"))
        if follows(i):
            order.append((i + 1, "follow"))
    order += [(j, "neighbour") for i in must for j in neighbours(i)]
    order += [(i, "fill") for i in sorted(
        (i for i in range(n) if 0 < infos[i].score < MUST_SCORE and i not in skipped),
        key=lambda i: -infos[i].score)]

    texts = list(page_texts)
    reason: dict[int, str] = {}
    trimmed: dict[int, bool] = {}
    chosen: list[int] = []
    used = 0
    for i, why in order:
        if i in chosen:
            continue
        text, cut = trim_page(page_texts[i])
        if cut and estimate_tokens(text) < MIN_TRIMMED_TOKENS:
            reason.setdefault(i, "trimmed_empty")    # nothing useful left after trimming
            continue
        cost = estimate_tokens(text) + 10
        if len(chosen) >= max_pages or used + cost > max_tokens:
            reason.setdefault(i, "budget_skip")
            continue
        chosen.append(i)
        texts[i], trimmed[i] = text, cut
        reason[i] = why
        used += cost
    log = []
    for i, info in enumerate(infos):
        why = reason.get(i) or ("standalone_skip" if i in skipped else
                                "penalty" if info.has("penalty") else "")
        log.append({"page": i + 1, "score": info.score, "chosen": "yes" if i in chosen else "no",
                    "reason": why, "keywords_found": "; ".join(info.keywords),
                    "numeric_rows": info.numeric_rows,
                    "tokens": estimate_tokens(texts[i]), "trimmed":
                    "yes" if trimmed.get(i) else "no"})
    return Plan(sorted(chosen), texts, log, infos)


def select_pages(page_texts: list[str], max_pages: int, max_tokens: int) -> list[int]:
    """Chosen page indexes (0-based, sorted); see :func:`plan_pages`."""
    return plan_pages(page_texts, max_pages, max_tokens).chosen


LOG_COLUMNS = ["page", "score", "chosen", "reason", "keywords_found", "numeric_rows",
               "tokens", "trimmed"]


def write_selection_log(path: Path, log: list[dict]) -> None:
    """D6: data/<SYMBOL>/selection_<FY>.csv."""
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=LOG_COLUMNS)
        w.writeheader()
        w.writerows(log)


# ------------------------------------------------------------------ layout (A4, B)
def _sideways(raw: list[tuple[str, tuple, tuple]]) -> str | None:
    """'up' (text runs bottom to top) or 'down' (top to bottom) when most characters on
    the page are in vertical lines, else None."""
    count = {"h": 0, "up": 0, "down": 0}
    for text, _, (dx, dy) in raw:
        count["h" if abs(dx) >= abs(dy) else "up" if dy < 0 else "down"] += len(text)
    vertical = count["up"] + count["down"]
    if vertical <= count["h"]:
        return None
    return "up" if count["up"] >= count["down"] else "down"


def _page_lines(page: pymupdf.Page, textpage=None) -> tuple[list[dict], str | None]:
    """Cleaned text lines with bbox, in content-stream order, and the page's sideways
    direction (R1). On a sideways page every box is rotated into a normal reading frame
    (bottom-to-top text: x = page height - y1, y = x0). Page-edge tab numbers (1-2 digits
    within 30pt of the left or right edge of the reading frame) are dropped."""
    raw = []
    for block in page.get_text("dict", textpage=textpage)["blocks"]:
        for line in block.get("lines", []):
            text = clean_chars("".join(span["text"] for span in line["spans"])).strip()
            if text:
                raw.append((text, line["bbox"], line["dir"]))
    side = _sideways(raw)
    r = page.rect
    lo, hi = (r.x0, r.x1) if side is None else (0, r.height)
    left, right = lo + MARGIN_PT, hi - MARGIN_PT
    out = []
    for text, (x0, y0, x1, y1), _ in raw:
        if side == "up":
            x0, y0, x1, y1 = r.y1 - y1, x0 - r.x0, r.y1 - y0, x1 - r.x0
        elif side == "down":
            x0, y0, x1, y1 = y0 - r.y0, r.x1 - x1, y1 - r.y0, r.x1 - x0
        if MARGIN_TAB.match(text) and (x1 < left or x0 > right):
            continue
        out.append({"text": text, "x0": x0, "x1": x1, "y0": y0, "y1": y1,
                    "yc": (y0 + y1) / 2})
    return out, side


def _row_groups(lines: list[dict]) -> list[list[int]]:
    """Indexes of lines on the same row (centres within 3pt), top to bottom, cells
    left to right."""
    by_y = sorted(range(len(lines)), key=lambda i: (lines[i]["yc"], lines[i]["x0"]))
    groups: list[list[int]] = []
    for i in by_y:
        if groups and abs(lines[i]["yc"] - lines[groups[-1][0]]["yc"]) <= 3:
            groups[-1].append(i)
        else:
            groups.append([i])
    return [sorted(g, key=lambda k: lines[k]["x0"]) for g in groups]


def _row_kind(cells: list[str]) -> str | None:
    """'num' (numeric table row), 'table' (short cells with a digit), 'words' (short
    cells, no digit at all) or None (not a row)."""
    if len(cells) < 2:
        return None
    numeric = sum(1 for c in cells[1:] if NUMERIC.match(c))
    if numeric >= max(1, (len(cells) - 1) / 2):
        return "num"
    if len(cells) >= 3 and all(len(c) <= 25 for c in cells):
        return "table" if any(ch.isdigit() for c in cells for ch in c) else "words"
    return None


# one number cell: 16,549.10 / 1,27,624 / (3,029.21) / -12.5 / 14.28% / - / —
_AMOUNT_TOKEN = re.compile(r"\(?-?(?:\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+\.\d+|\d+%)\)?%?")
_INT_TOKEN = re.compile(r"\(?-?\d+\)?")
_DASH_TOKEN = re.compile(r"[-–—]")


def _split_number_cells(lines: list[dict]) -> list[dict]:
    """R3: a line that holds only numbers separated by spaces ('16,549.10 30,901.86',
    NIYOGIN) becomes one cell per number; each gets its share of the box by character
    position. The numbers must look like amounts (thousands separators, decimals or %);
    plain integers, and a dash between two numbers, count only when separated by 2+
    spaces, so ranges ('1 - 5000', '2024 - 25', '1,418.30 - 1,420.35'), spaced years
    ('2 0 1 7') and phone numbers stay whole."""
    out = []
    for ln in lines:
        tokens = list(re.finditer(r"\S+", ln["text"]))
        wide = all(ln["text"][a.end():b.start()].count(" ") >= 2
                   for a, b in zip(tokens, tokens[1:]))
        ok = len(tokens) >= 2 and all(
            _AMOUNT_TOKEN.fullmatch(t.group()) or _INT_TOKEN.fullmatch(t.group()) and wide or
            # a dash between two numbers is a range ('1,418.30 - 1,420.35') unless spaced wide
            _DASH_TOKEN.fullmatch(t.group()) and (wide or k in (0, len(tokens) - 1))
            for k, t in enumerate(tokens))
        if not ok or not any(ch.isdigit() for t in tokens for ch in t.group()):
            out.append(ln)
            continue
        width = (ln["x1"] - ln["x0"]) / max(1, len(ln["text"]))
        for t in tokens:
            out.append(dict(ln, text=t.group(), x0=ln["x0"] + t.start() * width,
                            x1=ln["x0"] + t.end() * width))
    return out


def _layout_half(lines: list[dict]) -> list[str]:
    """Rebuild one column: table rows joined with ' | ', prose in stream order.

    A row of word-only cells is a table header only next to a numeric row (B2);
    otherwise its cells are joined with spaces as prose.
    """
    lines = _split_number_cells(lines)
    groups = _row_groups(lines)
    kinds = [_row_kind([lines[k]["text"] for k in g]) for g in groups]
    slotted = _table_slots(lines, groups, kinds)
    row_of: dict[int, tuple[int, str]] = {}
    for n, (members, kind) in enumerate(zip(groups, kinds)):
        if kind is None:
            continue
        sep = " | "
        if kind == "words":
            near = [kinds[m] for m in (n - 1, n + 1) if 0 <= m < len(kinds)]
            if not any(k in ("num", "table") for k in near):
                sep = " "
        for k in members:
            row_of[k] = (n, sep)
    out, done = [], set()
    for i, line in enumerate(lines):
        if i in done:
            continue
        if i in row_of:
            n, sep = row_of[i]
            done.update(groups[n])
            cells = slotted.get(n) or [lines[k]["text"] for k in groups[n]]
            out.append(sep.join(cells))
        else:
            out.append(line["text"])
    return out


ANCHOR_PT = 3        # right edges this close are one column anchor (right-aligned numbers)
CENTRED_PT = 15      # neighbouring anchors this close, never both used in one row: one column


def _number_columns(cells: list[tuple[int, dict]]) -> list[tuple[float, float, float]]:
    """R4: (left, right, anchor) per number column, left to right. Anchors are clusters of
    the cells' right edges; two close anchors that no row uses together are one (centred)
    column. left/right is the x-range the column's numbers cover."""
    cols: list[dict] = []
    for n, c in sorted(cells, key=lambda t: t[1]["x1"]):
        if cols and c["x1"] - cols[-1]["edges"][-1] <= ANCHOR_PT:
            col = cols[-1]
        else:
            col = {"edges": [], "rows": set(), "x0": c["x0"], "x1": c["x1"]}
            cols.append(col)
        col["edges"].append(c["x1"])
        col["rows"].add(n)
        col["x0"], col["x1"] = min(col["x0"], c["x0"]), max(col["x1"], c["x1"])
    merged: list[dict] = []
    for col in cols:
        prev = merged[-1] if merged else None
        if prev and col["edges"][0] - prev["edges"][-1] <= CENTRED_PT and \
                not prev["rows"] & col["rows"]:
            prev["edges"] += col["edges"]
            prev["rows"] |= col["rows"]
            prev["x0"], prev["x1"] = min(prev["x0"], col["x0"]), max(prev["x1"], col["x1"])
        else:
            merged.append(col)
    return [(c["x0"], c["x1"], sum(c["edges"]) / len(c["edges"])) for c in merged]


def _col_distance(cell: dict, col: tuple[float, float, float]) -> float:
    """Distance from a cell's centre to a column's x-range (0 inside)."""
    mid = (cell["x0"] + cell["x1"]) / 2
    return max(col[0] - mid, mid - col[1], 0) + abs(mid - (col[0] + col[1]) / 2) / 1000


EMPTY_CELL = "·"            # R4: an empty table cell, written in its column
_DASHES = {"-", "–", "—"}
MAX_TABLE_GAP = 2           # non-number rows allowed inside one table block


def _is_value(text: str) -> bool:
    return bool(NUMERIC.match(text)) and any(ch.isdigit() for ch in text)


def _table_slots(lines: list[dict], groups: list[list[int]],
                 kinds: list[str | None]) -> dict[int, list[str]]:
    """R4: {row group: cells} for the number rows of each table block, one cell per
    number column with EMPTY_CELL where a row has nothing, so a blank cell never shifts
    the values after it ('Inter segment | 2.81 | · | 2.81 · ...', SUTLEJTEX).

    A block is a run of number rows with at most MAX_TABLE_GAP other rows between them.
    Columns come from the x-ranges of the number cells right of each row's label (cells
    that overlap belong to one column, so right-aligned and centred columns both work);
    each number goes to the column it overlaps most, a dash to the column its centre is
    in (else the nearest). Text cells keep their place among the columns.
    """
    blocks: list[list[int]] = []
    last = None
    for n, kind in enumerate(kinds):
        if kind != "num":
            continue
        if last is not None and n - last - 1 <= MAX_TABLE_GAP and blocks:
            blocks[-1].append(n)
        else:
            blocks.append([n])
        last = n
    out: dict[int, list[str]] = {}
    for block in blocks:
        if len(block) < 2:
            continue
        # the cells of each row that are slotted: values and dashes right of the label
        parts: dict[int, tuple[list[dict], list[dict]]] = {}
        for n in block:
            cells = [lines[k] for k in groups[n]]
            first_text = next((j for j, c in enumerate(cells)
                               if not _is_value(c["text"]) and c["text"] not in _DASHES), None)
            start = 0 if first_text is None else first_text + 1
            rest = [c for c in cells[start:] if not _is_value(c["text"]) and
                    c["text"] not in _DASHES]
            slot = [c for c in cells[start:] if _is_value(c["text"]) or c["text"] in _DASHES]
            parts[n] = (cells[:start], slot, rest)
        cols = _number_columns([(n, c) for n, (_, slot, _) in parts.items() for c in slot
                                if c["text"] not in _DASHES])
        for _, slot, _ in parts.values():          # a column of dashes only
            for c in slot:
                mid = (c["x0"] + c["x1"]) / 2
                if c["text"] in _DASHES and not any(a - 2 <= mid <= b + 2 for a, b, _ in cols):
                    cols.append((c["x0"], c["x1"], c["x1"]))
                    cols.sort(key=lambda col: col[2])
        if len(cols) < 2:
            continue
        for n in block:
            fixed, slot, rest = parts[n]
            values: list[list[str]] = [[] for _ in cols]
            for c in rest:     # text inside a number column ('32(a)(b)' in Notes) fills it
                over = [min(c["x1"], b) - max(c["x0"], a) for a, b, _ in cols]
                j = max(range(len(cols)), key=lambda j: over[j])
                if over[j] > 0:
                    values[j].append(c["text"])
                else:
                    fixed.append(c)
            for c in slot:
                if c["text"] not in _DASHES:
                    j = min(range(len(cols)), key=lambda j: abs(c["x1"] - cols[j][2]))
                    values[j].append(c["text"])
            # a dash stands for an empty cell: nearest column still empty in this row,
            # closest pairs first; failing that, the column its centre is in
            dashes = [c for c in slot if c["text"] in _DASHES]
            pairs = sorted((_col_distance(c, col), d, j) for d, c in enumerate(dashes)
                           for j, col in enumerate(cols) if not values[j])
            placed: set[int] = set()
            for _, d, j in pairs:
                if d not in placed and not values[j]:
                    values[j].append(dashes[d]["text"])
                    placed.add(d)
            for d, c in enumerate(dashes):
                if d not in placed:
                    values[min(range(len(cols)), key=lambda j: _col_distance(c, cols[j]))] \
                        .append(c["text"])
            items = [((c["x0"] + c["x1"]) / 2, c["text"]) for c in fixed]
            items += [((col[0] + col[1]) / 2, " ".join(v) or EMPTY_CELL)
                      for col, v in zip(cols, values)]
            items.sort(key=lambda t: t[0])
            out[n] = [t for _, t in items]
    return out


def _is_prose(text: str) -> bool:
    letters = sum(ch.isalpha() for ch in text)
    return len(text.split()) >= 4 and len(text) >= 20 and letters >= 0.65 * len(text)


def _value_cells(cells: list[dict]) -> bool:
    """The right-hand part of a row that spans the column gap: short table cells
    (<= 25 characters, no prose) starting with a value ('78.34 | Subsidiary'). A part
    that starts with its own label ('Revenue from Operations | 3,095') is a row of
    the right column."""
    return bool(cells) and any(ch.isdigit() for ch in cells[0]["text"]) and \
        all(len(c["text"]) <= 25 and not _is_prose(c["text"]) for c in cells)


def _column_gap(lines: list[dict]) -> tuple[float, float] | None:
    """A vertical gap (>= MIN_COLUMN_GAP pt) between two text columns, or None.

    The gap is an x-range that lines cross for at most 20% of the text height, with
    at least 5 prose lines (and 40% of the characters in prose) on each side, so tables
    are never split.
    """
    if len(lines) < 10:
        return None
    lo = int(min(ln["x0"] for ln in lines))
    hi = int(max(ln["x1"] for ln in lines)) + 1
    top = min(ln["y0"] for ln in lines)
    bottom = max(ln["y1"] for ln in lines)
    cover = np.zeros(hi - lo + 1)
    for ln in lines:
        a, b = int(ln["x0"]) - lo + 1, int(ln["x1"]) - lo
        if b > a:
            cover[a:b] += ln["y1"] - ln["y0"]
    free = cover <= 0.2 * (bottom - top)
    best = None
    x = 0
    while x < len(free):
        if not free[x]:
            x += 1
            continue
        start = x
        while x < len(free) and free[x]:
            x += 1
        g0, g1 = lo + start, lo + x - 1
        if g1 - g0 < MIN_COLUMN_GAP:
            continue
        mid = (g0 + g1) / 2
        left = [ln for ln in lines if ln["x1"] <= mid]
        right = [ln for ln in lines if ln["x0"] >= mid]
        ok = True
        for side in (left, right):
            prose = [ln["text"] for ln in side if _is_prose(ln["text"])]
            chars = sum(len(ln["text"]) for ln in side)
            if len(prose) < 5 or sum(map(len, prose)) < 0.4 * chars:
                ok = False
        if ok and (best is None or g1 - g0 > best[1] - best[0]):
            best = (g0, g1)
    return best


def _layout_region(lines: list[dict], depth: int = 0) -> list[str]:
    """B1: split a region into text columns (read left to right) when it has them;
    rows that span the gap with table cells (numbers) on the right, and lines
    crossing the gap, stay whole."""
    gap = _column_gap(lines) if depth < 2 else None
    if gap is None:
        return _layout_half(lines)
    g0, g1 = gap
    mid = (g0 + g1) / 2
    bands: list[tuple[bool, list[int]]] = []
    for row in _row_groups(lines):
        cells = [lines[k] for k in row]
        cross = any(c["x0"] < g0 and c["x1"] > g1 for c in cells)
        left = [c for c in cells if (c["x0"] + c["x1"]) / 2 < mid]
        right = [c for c in cells if (c["x0"] + c["x1"]) / 2 >= mid]
        full = cross or (bool(left) and _value_cells(right))
        if bands and bands[-1][0] == full:
            bands[-1][1].extend(row)
        else:
            bands.append((full, list(row)))
    out: list[str] = []
    for full, idx in bands:
        part = [lines[k] for k in sorted(idx)]            # keep stream order
        if full:
            out += _layout_half(part)
            continue
        out += _layout_region([ln for ln in part if (ln["x0"] + ln["x1"]) / 2 < mid], depth + 1)
        out += _layout_region([ln for ln in part if (ln["x0"] + ln["x1"]) / 2 >= mid], depth + 1)
    return out


def page_text_for_ai(page: pymupdf.Page, textpage=None) -> str:
    """Cleaned page text: spreads split into halves, columns read in order, table rows
    on one line. ``textpage``: an OCR text page of this page (scanned pages)."""
    lines, side = _page_lines(page, textpage)
    width, height = page.rect.width, page.rect.height
    halves = [lines]
    if side is None and width > height * 1.2:   # a sideways page is never a spread (R1)
        mid = page.rect.x0 + width / 2
        halves = [[ln for ln in lines if (ln["x0"] + ln["x1"]) / 2 < mid],
                  [ln for ln in lines if (ln["x0"] + ln["x1"]) / 2 >= mid]]
    text_lines: list[str] = []
    for half in halves:
        text_lines += _layout_region(half)
    return clean_text("\n".join(text_lines))


def clean_text(text: str) -> str:
    """Collapse runs of spaces, drop page-number-only lines and empty lines."""
    out = []
    for line in text.replace("\t", " ").splitlines():
        line = re.sub(r" {2,}", " ", line).strip()
        if line and not PAGE_NUMBER_LINE.match(line):
            out.append(line)
    return "\n".join(out)


# ------------------------------------------------------------------ files
def report_parts(folder: Path, fy: str) -> list[Path]:
    """The PDF(s) of one year: annual_report_<FY>.pdf or its _partN files in order."""
    single = folder / f"annual_report_{fy}.pdf"
    parts = sorted(folder.glob(f"annual_report_{fy}_part*.pdf"),
                   key=lambda p: int(re.search(r"_part(\d+)", p.stem).group(1)))
    if parts:
        return parts
    return [single] if single.exists() else []


def read_pages(paths: list[Path]) -> tuple[list[str], list[str], list[str]]:
    """(plain texts, AI texts, labels) for all pages of all parts.

    Labels are '' for a single PDF, else 'part 2, page 3' (page numbers stay continuous).
    """
    plain, ai, labels = [], [], []
    for n, path in enumerate(paths, 1):
        with pymupdf.open(str(path)) as doc:
            for i, page in enumerate(doc, 1):
                plain.append(page.get_text("text"))
                ai.append(page_text_for_ai(page))
                labels.append(f"part {n}, page {i}" if len(paths) > 1 else "")
    return plain, ai, labels


def is_scanned(texts: list[str], min_chars: int) -> bool:
    """True when more than 70% of pages have fewer than min_chars characters."""
    if not texts:
        return True
    low = sum(1 for t in texts if len(t.strip()) < min_chars)
    return low / len(texts) > 0.7


def render_pages_file(symbol: str, company: str, fy: str, source: str, total: int,
                      chosen: list[int], texts: list[str], labels: list[str],
                      extra_head: list[str] | None = None) -> str:
    """The pages_<FY>.txt content (1-based page numbers). ``extra_head``: more "# ..."
    header lines (the Screener total revenue when the report has no P&L)."""
    head = [f"# SYMBOL: {symbol}", f"# COMPANY: {company}", f"# FISCAL_YEAR: {fy}",
            f"# SOURCE: {source} (total pages: {total})",
            f"# PAGES_INCLUDED: {', '.join(str(i + 1) for i in chosen)}",
            *(extra_head or []), ""]
    body = []
    for i in chosen:
        label = f" ({labels[i]})" if labels[i] else ""
        body += [f"===== PAGE {i + 1}{label} =====", texts[i], ""]
    return "\n".join(head + body)


PAGE_HEADER = re.compile(r"^===== PAGE (\d+)\b.*=====\s*$", re.M)


def page_texts(pages_file: Path) -> dict[int, str]:
    """{page number: text} of every page block in a pages file ({} if missing)."""
    if not pages_file.exists():
        return {}
    text = pages_file.read_text(encoding="utf-8")
    heads = list(PAGE_HEADER.finditer(text))
    out: dict[int, str] = {}
    for h, nxt in zip(heads, heads[1:] + [None]):
        body = text[h.end(): nxt.start() if nxt else len(text)]
        out[int(h.group(1))] = out.get(int(h.group(1)), "") + body
    return out


def pages_included(pages_file: Path) -> set[int]:
    """Page numbers listed in the PAGES_INCLUDED header of a pages file."""
    if not pages_file.exists():
        return set()
    for line in pages_file.read_text(encoding="utf-8").splitlines()[:10]:
        if line.startswith("# PAGES_INCLUDED:"):
            return {int(x) for x in re.findall(r"\d+", line.split(":", 1)[1])}
    return set()


# ------------------------------------------------------------------ search again
def _all_pages(symbol: str, fy: str):
    """Yield (page number, pymupdf page, label) over all parts of the report PDF."""
    paths = report_parts(get_config().paths.data / symbol.upper(), fy)
    if not paths:
        raise ExtractError(f"{symbol} {fy}: the report PDF is not on disk (deleted after "
                           f"import?). Run: python cli.py fetch --symbols {symbol} --recheck")
    n = 0
    for part, path in enumerate(paths, 1):
        with pymupdf.open(str(path)) as doc:
            for i, page in enumerate(doc, 1):
                n += 1
                yield n, page, (f"part {part}, page {i}" if len(paths) > 1 else "")


def _ocr_cached(symbol: str, fy: str) -> dict:
    """{1-based page: ocr.OcrPage} of pages with OCR text (ocr_<FY>.json)."""
    from . import ocr
    paths = report_parts(get_config().paths.data / symbol.upper(), fy)
    return {i + 1: v for i, v in ocr.load_cache(ocr.cache_file(symbol, fy), paths).items()}


def find_pages(symbol: str, fy: str, pattern: str, limit: int = 20) -> list[tuple[int, str]]:
    """Pages of the full PDF whose text matches a regex (case-insensitive), with a snippet."""
    from . import ocr
    rx = re.compile(pattern, re.I)
    out = []
    cached = _ocr_cached(symbol, fy)
    for n, page, _ in _all_pages(symbol, fy):
        raw = page.get_text("text")
        if n in cached:          # scanned page or page with pictures: the OCR text
            raw = cached[n].plain
        text = " ".join(clean_chars(raw).split())
        m = rx.search(text)
        if m:
            out.append((n, text[max(0, m.start() - 80): m.end() + 120]))
            if len(out) >= limit:
                break
    return out


def add_pages(symbol: str, fy: str, pages: list[int]) -> list[int]:
    """Append pages of the full PDF to pages_<FY>.txt and its PAGES_INCLUDED header, so
    figures on them can be imported. Returns the pages actually added."""
    out_file = get_config().paths.data / symbol.upper() / f"pages_{fy}.txt"
    if not out_file.exists():
        raise ExtractError(f"{symbol} {fy}: no pages file. Run: python cli.py extract "
                           f"--symbols {symbol}")
    from . import ocr
    have = pages_included(out_file)
    wanted = sorted(set(pages) - have)
    cached = _ocr_cached(symbol, fy)
    if ocr.available():   # scanned pages not in the cache: read them now (local or remote OCR)
        need = [n - 1 for n, page, _ in _all_pages(symbol, fy)
                if n in wanted and n not in cached and ocr.needs_ocr(page.get_text("text"))]
        if need:
            paths = report_parts(get_config().paths.data / symbol.upper(), fy)
            for g, page_ocr in ocr.read_now(paths, need, (symbol.upper(), fy)).items():
                cached[g + 1] = page_ocr
    blocks = []
    for n, page, label in _all_pages(symbol, fy):
        if n in wanted:
            text = page_text_for_ai(page)
            if n in cached:
                text = cached[n].ai or cached[n].plain
                label = f"{label}, {cached[n].mark}" if label else cached[n].mark
            lab = f" ({label})" if label else ""
            blocks += [f"===== PAGE {n}{lab} =====", text, ""]
    found = [int(re.match(r"===== PAGE (\d+)", b).group(1)) for b in blocks
             if b.startswith("===== PAGE")]
    if not found:
        return []
    text = out_file.read_text(encoding="utf-8")
    new_list = ", ".join(str(p) for p in sorted(have | set(found)))
    text = re.sub(r"^# PAGES_INCLUDED:.*$", f"# PAGES_INCLUDED: {new_list}", text, count=1,
                  flags=re.M)
    out_file.write_text(text.rstrip("\n") + "\n\n" + "\n".join(blocks), encoding="utf-8")
    return found


# ------------------------------------------------------------------ main entry
REPROCESS_STAGES = ("downloaded", "pending", "needs_ocr", "ocr_pending", "ocr_processing")


def extract_company(conn: sqlite3.Connection, symbol: str, fy: str, force: bool = False,
                    ctx=None) -> str:
    """Write data/<SYMBOL>/pages_<FY>.txt and set the stage; returns the new stage.

    Raises ExtractError when the company or report is missing, and (remote OCR)
    ocr.OcrPending while pictures or scanned pages are still being read: the pages file
    is written only once every OCR result it needs is merged. ``ctx``: a
    report_context.ReportContext with the native text already read.
    """
    cfg = get_config()
    company = db.company_by_symbol(conn, symbol)
    if company is None:
        raise ExtractError(f"{symbol}: not in companies table. Run: python cli.py init-db")
    status = db.get_stage(conn, company["id"], fy)
    folder = cfg.paths.data / company["symbol"]
    out = folder / f"pages_{fy}.txt"
    if status and status["stage"] not in REPROCESS_STAGES and out.exists() and not force:
        return status["stage"]
    paths = report_parts(folder, fy)
    if not paths:
        if status and status["report_deleted_at"]:
            raise ExtractError(f"{symbol} {fy}: Report deleted on {status['report_deleted_at'][:10]}. "
                               f"Run: python cli.py fetch --symbols {symbol} --recheck")
        raise ExtractError(f"{symbol} {fy}: no annual report PDF in {cfg.rel(folder)}. "
                           f"Run: python cli.py fetch --symbols {symbol}")
    report_path = cfg.rel(paths[0])
    damaged = (f"{symbol} {fy}: the PDF is damaged or incomplete (download cut off?). "
               f"Re-download: python cli.py fetch --symbols {symbol} --recheck")
    from . import ocr
    try:
        if ctx is not None and ctx.matches(paths):
            plain, ai_texts, labels = ctx.native_pages()
        else:
            plain, ai_texts, labels = read_pages(paths)
        if ocr.enabled():   # scanned pages and pictures: OCR text (cached in ocr_<FY>.json)
            done = ocr.fill(paths, plain, ai_texts, cache=ocr.cache_file(company["symbol"], fy),
                            pictures=True, report=(company["symbol"], fy))
            for i, page in done.items():
                labels[i] = f"{labels[i]}, {page.mark}" if labels[i] else page.mark
    except ocr.OcrPending:   # remote OCR not finished: the caller records the waiting stage
        raise
    except Exception as e:  # PyMuPDF raises various errors on broken files
        db.set_stage(conn, company["id"], fy, "downloaded", damaged, report_path)
        raise ExtractError(f"{damaged} ({e})") from e
    if not plain:
        db.set_stage(conn, company["id"], fy, "downloaded", damaged, report_path)
        raise ExtractError(damaged)
    if is_scanned(plain, cfg.extract.min_chars_per_page):
        from . import ocr
        why = ("OCR could not read enough of it (poor scan?)" if ocr.available()
               else ocr.unavailable_reason())
        db.set_stage(conn, company["id"], fy, "needs_ocr",
                     f"Scanned PDF (no text layer); {why}", report_path)
        return "needs_ocr"
    plan = plan_pages(ai_texts, cfg.extract.max_pages, cfg.extract.max_tokens)
    chosen = plan.chosen
    source = report_path if len(paths) == 1 else ", ".join(cfg.rel(p) for p in paths)
    # check V5 found no statement of profit and loss and took total revenue from Screener
    from . import screener_pnl
    screener = screener_pnl.load(company["symbol"], fy, paths)
    extra = screener_pnl.header_lines(screener) if screener else None
    out.write_text(render_pages_file(company["symbol"], company["name"], fy, source,
                                     len(plain), chosen, plan.texts, labels, extra),
                   encoding="utf-8")
    write_selection_log(folder / f"selection_{fy}.csv", plan.log)
    tokens = sum(estimate_tokens(plan.texts[i]) for i in chosen)
    ocr_note = ""
    used = [i for i in chosen if labels[i].endswith("OCR") or "OCR" in labels[i]]
    if used:
        from . import ocr
        q = sum(ocr.quality(plain[i]) for i in used) / len(used)
        ocr_note = f"; {len(used)} read by OCR (quality {q:.0%})"
    if screener:
        ocr_note += "; no P&L in the report, total revenue from Screener"
    db.set_stage(conn, company["id"], fy, "extracted",
                 f"{len(chosen)} pages, ~{tokens} tokens{ocr_note}", report_path)
    return "extracted"
