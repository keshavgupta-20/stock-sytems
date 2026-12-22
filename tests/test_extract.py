"""Build step 3: page scoring, selection and scanned detection."""
import pytest

from conftest import FILLER, add_company, make_indofarm_pdf, make_scanned_pdf
from stocksectors import db, extract


def test_score_page():
    seg = "Note 38 Segment Information (Ind AS 108): operating segments Cranes, Tractor, NBFC"
    assert extract.score_page(seg) >= 10
    assert 0 <= extract.score_page(FILLER) <= 2


@pytest.mark.xfail(reason="known since BUGFIX_PLAN B13.2: the segment_counted rule in "
                          "analyse_page, not plan_pages order; waiting for the owner's decision",
                   strict=False)
def test_select_pages_budget():
    texts = [FILLER] * 10
    texts[3] = "Segment information. Segment revenue by reportable segment. " * 20
    texts[4] = "continued table rows " * 30
    texts[7] = "Management discussion and analysis: business overview. " * 30
    for i in (0, 1, 2):
        texts[i] = "Revenue from operations, products and plants. " * 200  # big pages
    max_tokens = 1200
    chosen = extract.select_pages(texts, max_pages=25, max_tokens=max_tokens)
    assert 3 in chosen and 4 in chosen
    assert sum(extract.estimate_tokens(texts[i]) for i in chosen) < max_tokens
    assert chosen == sorted(chosen)


def test_extract_writes_pages_file(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_indofarm_pdf(cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf")
    assert extract.extract_company(conn, "INDOFARM", "FY26") == "extracted"
    out = cfg.paths.data / "INDOFARM" / "pages_FY26.txt"
    text = out.read_text(encoding="utf-8")
    assert "# PAGES_INCLUDED:" in text and "===== PAGE 4 =====" in text
    assert "Cranes 225.05 198.10" in text
    assert {2, 4, 5} <= extract.pages_included(out)
    assert db.get_stage(conn, cid, "FY26")["stage"] == "extracted"


def test_extract_scanned(conn, cfg):
    cid = add_company(conn, "SCANCO")
    make_scanned_pdf(cfg.paths.data / "SCANCO" / "annual_report_FY26.pdf")
    assert extract.extract_company(conn, "SCANCO", "FY26") == "needs_ocr"
    assert not (cfg.paths.data / "SCANCO" / "pages_FY26.txt").exists()
    assert db.get_stage(conn, cid, "FY26")["stage"] == "needs_ocr"


def test_extract_reads_parts(conn, cfg):
    add_company(conn, "PARTCO")
    folder = cfg.paths.data / "PARTCO"
    make_indofarm_pdf(folder / "annual_report_FY26_part1.pdf")
    make_indofarm_pdf(folder / "annual_report_FY26_part2.pdf")
    extract.extract_company(conn, "PARTCO", "FY26")
    text = (folder / "pages_FY26.txt").read_text(encoding="utf-8")
    assert "total pages: 12" in text and "(part 2, page 4)" in text


def test_truncated_pdf_is_not_called_scanned(conn, cfg):
    import pytest
    cid = add_company(conn, "CUTCO")
    pdf = make_indofarm_pdf(cfg.paths.data / "CUTCO" / "annual_report_FY26.pdf")
    pdf.write_bytes(pdf.read_bytes()[:400])          # simulate a download cut off
    with pytest.raises(extract.ExtractError, match="damaged or incomplete"):
        extract.extract_company(conn, "CUTCO", "FY26")
    assert db.get_stage(conn, cid, "FY26")["stage"] == "downloaded"
