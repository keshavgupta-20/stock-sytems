"""
Parse an NSE Ind-AS financial results XBRL file into segment revenue and PBIT.

Works with both NSE formats (checked on INDOFARM filings, Dec 2026):
  - old "Financial Results" files   (namespace in-bse-fin,  e.g. INDAS_120383_..._.xml)
  - new "Integrated Filing" files    (namespace in-capmkt,   e.g. INTEGRATED_FILING_INDAS_..._WEB.xml)

Usage:
    python segment_parser.py FILE.xml [FILE2.xml ...]       # prints a table per file
    python segment_parser.py FILE.xml --json                # machine-readable output

    from segment_parser import parse_xbrl
    result = parse_xbrl("INTEGRATED_FILING_INDAS_1670920_21052026080714_WEB.xml")
    for s in result.segments: print(s.column, s.segment, s.revenue_cr, s.pbit_cr)

How the XBRL is laid out:
  - Segment names are DescriptionOfReportableSegment facts. Each one shares its
    contextRef with the SegmentRevenue (or SegmentProfitLossBeforeTaxAndFinanceCosts)
    fact of the same segment, so the context id links name and number.
  - The context id prefix gives the column: One = current quarter, Four = year to
    date (the full year in a Q4 filing), Six = previous full year. Two, Three and
    Five are mapped by the same NSE naming pattern if a filing uses them.
  - Each column's period comes from the DateOfStart/EndOfReportingPeriod facts,
    not from the context dates: some old filings give the year-to-date context the
    quarter's start date.
  - Values are absolute rupees even when LevelOfRounding says Lakhs; we divide by
    1e7 to get Rs crore.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path

RUPEES_PER_CRORE = 1e7

COLUMNS = {
    "One": "current_quarter",
    "Two": "previous_quarter",
    "Three": "corresponding_quarter_previous_year",
    "Four": "ytd_current",
    "Five": "ytd_previous",
    "Six": "previous_year",
}
PREFIX_RE = re.compile(r"^(One|Two|Three|Four|Five|Six)")

REVENUE_TAG = "SegmentRevenue"
PBIT_TAG = "SegmentProfitLossBeforeTaxAndFinanceCosts"
NAME_TAG = "DescriptionOfReportableSegment"
TOTAL_TAGS = ("SegmentRevenueFromOperations", "RevenueFromOperations")


class XBRLParseError(Exception):
    """The file is not a readable NSE results XBRL file."""


@dataclass
class Segment:
    """One segment in one column."""
    column: str               # current_quarter | ytd_current | previous_year ...
    period_start: str | None  # ISO date
    period_end: str | None
    segment: str
    revenue_cr: float | None
    pbit_cr: float | None


@dataclass
class ColumnCheck:
    """Do the segments add up to the reported total for one column?"""
    column: str
    segments_sum_cr: float
    total_cr: float | None
    difference_cr: float | None
    ok: bool


@dataclass
class ParsedResults:
    """Everything parse_xbrl extracts from one filing."""
    source_file: str
    consolidated: bool | None
    audited: bool | None
    reporting_quarter: str | None
    fy_start: str | None
    fy_end: str | None
    multi_segment: bool | None
    rounding_label: str | None            # what the filing says (values are still in rupees)
    columns: dict[str, dict] = field(default_factory=dict)   # column -> {start, end}
    totals: dict[str, dict] = field(default_factory=dict)    # column -> {revenue_cr, pbit_cr}
    segments: list[Segment] = field(default_factory=list)
    checks: list[ColumnCheck] = field(default_factory=list)

    def column_segments(self, column: str) -> list[Segment]:
        """Segments of one column, in filing order."""
        return [s for s in self.segments if s.column == column]

    def full_year_column(self) -> str | None:
        """Column holding the full fiscal year, if the filing has one."""
        for col, period in self.columns.items():
            if period.get("start") == self.fy_start and period.get("end") == self.fy_end \
                    and self.fy_start and self.fy_end:
                return col
        return None

    def to_dict(self) -> dict:
        return asdict(self)


# ------------------------------------------------------------------ reading
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _load_root(source: str | Path | bytes) -> tuple[ET.Element, str]:
    if isinstance(source, bytes):
        data, name = source, "<bytes>"
    else:
        path = Path(source)
        data, name = path.read_bytes(), path.name
    if b"<!DOCTYPE" in data[:4096] or b"<!ENTITY" in data[:4096]:
        raise XBRLParseError(f"{name}: DOCTYPE/ENTITY declarations are not allowed in XBRL input")
    try:
        root = ET.fromstring(data)
    except ET.ParseError as e:
        raise XBRLParseError(f"{name}: not valid XML ({e})") from e
    if _local(root.tag) != "xbrl":
        raise XBRLParseError(f"{name}: root element is <{_local(root.tag)}>, expected <xbrl>")
    return root, name


def _contexts(root: ET.Element) -> dict[str, dict]:
    """context id -> {start, end, instant, dimensional}."""
    out = {}
    for c in root:
        if _local(c.tag) != "context":
            continue
        info = {"start": None, "end": None, "instant": None, "dimensional": False}
        for el in c.iter():
            name = _local(el.tag)
            if name == "startDate":
                info["start"] = (el.text or "").strip()
            elif name == "endDate":
                info["end"] = (el.text or "").strip()
            elif name == "instant":
                info["instant"] = (el.text or "").strip()
            elif name in ("explicitMember", "typedMember"):
                info["dimensional"] = True
        out[c.get("id")] = info
    return out


def _facts(root: ET.Element) -> list[tuple[str, str, str | None, str]]:
    """(local name, contextRef, unitRef, text) for every fact."""
    out = []
    for el in root:
        ctx = el.get("contextRef")
        if ctx is not None:
            out.append((_local(el.tag), ctx, el.get("unitRef"), (el.text or "").strip()))
    return out


def _column_of(context_id: str) -> str | None:
    m = PREFIX_RE.match(context_id)
    return COLUMNS[m.group(1)] if m else None


def _crore(text: str) -> float | None:
    try:
        return round(float(text) / RUPEES_PER_CRORE, 4)
    except ValueError:
        return None


def _yes(text: str | None, word: str) -> bool | None:
    if not text:
        return None
    return text.strip().lower().startswith(word)


# ------------------------------------------------------------------ parsing
def parse_xbrl(source: str | Path | bytes, tolerance_cr: float = 0.05) -> ParsedResults:
    """Parse one NSE results XBRL file (path or raw bytes).

    tolerance_cr: allowed gap (Rs crore) between the sum of segments and the total.
    """
    root, name = _load_root(source)
    contexts = _contexts(root)
    facts = _facts(root)

    # plain (non-dimensional) facts per column: dates, flags, totals
    plain: dict[str, dict[str, str]] = {}
    general: dict[str, str] = {}
    for tag, ctx, unit, text in facts:
        col = _column_of(ctx)
        if col and not contexts.get(ctx, {}).get("dimensional"):
            plain.setdefault(col, {}).setdefault(tag, text)
            if col == "current_quarter":
                general.setdefault(tag, text)

    result = ParsedResults(
        source_file=name,
        consolidated=_yes(general.get("NatureOfReportStandaloneConsolidated"), "consolidated"),
        audited=_yes(general.get("WhetherResultsAreAuditedOrUnaudited"), "audited"),
        reporting_quarter=general.get("ReportingQuarter"),
        fy_start=general.get("DateOfStartOfFinancialYear"),
        fy_end=general.get("DateOfEndOfFinancialYear"),
        multi_segment=_yes(general.get("IsCompanyReportingMultisegmentOrSingleSegment"), "multi"),
        rounding_label=general.get("LevelOfRoundingUsedInFinancialStatements")
        or general.get("LevelOfRounding"),
    )

    # column periods (prefer the reporting-period facts over context dates)
    for col, values in plain.items():
        start = values.get("DateOfStartOfReportingPeriod")
        end = values.get("DateOfEndOfReportingPeriod")
        if not (start and end):
            base = next((c for c, info in contexts.items() if _column_of(c) == col
                         and not info["dimensional"] and info["start"]), None)
            if base:
                start, end = contexts[base]["start"], contexts[base]["end"]
        result.columns[col] = {"start": start, "end": end}
        total = next((values[t] for t in TOTAL_TAGS if t in values), None)
        result.totals[col] = {"revenue_cr": _crore(total) if total else None,
                              "pbit_cr": _crore(values[PBIT_TAG]) if PBIT_TAG in values else None}

    # segment names by context, then numbers by the same context
    names = {ctx: text for tag, ctx, _, text in facts if tag == NAME_TAG and text}
    by_key: dict[tuple[str, str], Segment] = {}
    order: list[tuple[str, str]] = []
    for tag, ctx, unit, text in facts:
        if tag not in (REVENUE_TAG, PBIT_TAG) or ctx not in names or unit != "INR":
            continue
        col = _column_of(ctx)
        if col is None:
            continue
        key = (col, names[ctx])
        if key not in by_key:
            period = result.columns.get(col, {})
            by_key[key] = Segment(col, period.get("start"), period.get("end"), names[ctx],
                                  None, None)
            order.append(key)
        if tag == REVENUE_TAG:
            by_key[key].revenue_cr = _crore(text)
        else:
            by_key[key].pbit_cr = _crore(text)
    result.segments = [by_key[k] for k in order]

    # do the segments add up to the total?
    for col in result.columns:
        segs = result.column_segments(col)
        if not segs:
            continue
        seg_sum = round(sum(s.revenue_cr or 0 for s in segs), 4)
        total = result.totals[col]["revenue_cr"]
        diff = None if total is None else round(seg_sum - total, 4)
        result.checks.append(ColumnCheck(col, seg_sum, total, diff,
                                         diff is not None and abs(diff) <= tolerance_cr))
    return result


# ------------------------------------------------------------------ CLI
def _print(result: ParsedResults) -> None:
    kind = {True: "Consolidated", False: "Standalone", None: "?"}[result.consolidated]
    print(f"{result.source_file}: {kind}, {result.reporting_quarter or '?'}, "
          f"FY {result.fy_start} to {result.fy_end}")
    if not result.segments:
        print("  no reportable segments (single-segment company or segment note missing)")
    for col, period in result.columns.items():
        segs = result.column_segments(col)
        if not segs:
            continue
        print(f"  {col} ({period['start']} to {period['end']})")
        for s in segs:
            rev = "-" if s.revenue_cr is None else f"{s.revenue_cr:,.2f}"
            pbit = "-" if s.pbit_cr is None else f"{s.pbit_cr:,.2f}"
            print(f"    {s.segment:<30} revenue Rs {rev:>12} Cr   PBIT Rs {pbit:>10} Cr")
    for c in result.checks:
        status = "OK" if c.ok else "MISMATCH"
        print(f"  check {c.column}: segments {c.segments_sum_cr:,.2f} vs total "
              f"{'-' if c.total_cr is None else f'{c.total_cr:,.2f}'} Cr -> {status}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Parse NSE results XBRL segment data")
    p.add_argument("files", nargs="+")
    p.add_argument("--json", action="store_true", help="print JSON instead of a table")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    code = 0
    out = []
    for f in args.files:
        try:
            r = parse_xbrl(f)
        except (XBRLParseError, OSError) as e:
            print(f"ERROR {e}", file=sys.stderr)
            code = 1
            continue
        if args.json:
            out.append(r.to_dict())
        else:
            _print(r)
    if args.json:
        print(json.dumps(out, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
