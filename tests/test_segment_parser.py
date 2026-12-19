"""segment_parser.py on real INDOFARM results XBRL files (old and integrated-filing formats)."""
import pytest

from conftest import FIXTURES
from segment_parser import XBRLParseError, parse_xbrl

OLD = FIXTURES / "xbrl" / "INDOFARM_Q3FY25_consolidated.xml"   # in-bse-fin namespace
NEW = FIXTURES / "xbrl" / "INDOFARM_Q4FY26_consolidated.xml"   # in-capmkt (integrated filing)


def revenues(result, column):
    return {s.segment: s.revenue_cr for s in result.column_segments(column)}


def test_old_format_q3fy25():
    r = parse_xbrl(OLD)
    assert r.consolidated is True and r.reporting_quarter == "Third quarter"
    assert revenues(r, "current_quarter") == {"Cranes": 65.4254, "NBFC": 5.3455, "Others": 0.0,
                                              "Tractor": 25.3974}
    pbit = {s.segment: s.pbit_cr for s in r.column_segments("current_quarter")}
    assert pbit["Cranes"] == 7.1297
    assert all(c.ok for c in r.checks)


def test_ytd_period_comes_from_facts_not_context():
    # the filing's FourD context wrongly starts on 2024-10-01
    r = parse_xbrl(OLD)
    assert r.columns["ytd_current"] == {"start": "2024-04-01", "end": "2024-12-31"}
    assert r.full_year_column() is None          # Q3: no full-year column


def test_new_format_q4fy26_full_year():
    r = parse_xbrl(NEW)
    assert r.audited is True and r.fy_end == "2026-03-31"
    assert r.full_year_column() == "ytd_current"
    full = revenues(r, "ytd_current")
    # same figures as the FY26 annual report segment note (lakhs / 100)
    assert full["Cranes"] == 218.0919 and full["Tractor"] == 201.4465 and full["NBFC"] == 20.4821
    check = next(c for c in r.checks if c.column == "ytd_current")
    assert check.ok and check.total_cr == 440.0205


def test_rejects_non_xbrl(tmp_path):
    bad = tmp_path / "bad.xml"
    bad.write_text("<html><body>blocked</body></html>")
    with pytest.raises(XBRLParseError):
        parse_xbrl(bad)
    with pytest.raises(XBRLParseError):
        parse_xbrl(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><xbrl/>')
