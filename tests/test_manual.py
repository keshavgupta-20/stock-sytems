"""Reports added by hand: attach-report and the needs-input list."""
import pytest

from conftest import add_company, make_indofarm_pdf, make_scanned_pdf
from stocksectors import db, manual, validate
from stocksectors.manual import ManualReportError

_real_validate = validate.validate_report


@pytest.fixture(autouse=True)
def toy_pdfs_pass_validation(monkeypatch):
    """The generated 6-page PDFs are not real reports: keep only the checks V1 (opens)
    and V6 (has text) here; the full checks are tested in test_holds.py."""
    def checks(*args, **kwargs):
        r = _real_validate(*args, **kwargs)
        r.failures = [f for f in r.failures if f.code in ("pdf_corrupt", "needs_ocr")]
        return r
    monkeypatch.setattr(validate, "validate_report", checks)


def pdf_bytes(tmp_path, name="r.pdf"):
    return make_indofarm_pdf(tmp_path / "src" / name).read_bytes()


def stage(conn, symbol, fy="FY26"):
    return db.get_stage(conn, db.company_by_symbol(conn, symbol)["id"], fy)


def test_attach_saves_and_extracts(conn, cfg, tmp_path):
    add_company(conn, "INDOFARM")
    r = manual.attach_report(conn, "indofarm", "FY26", [("ar.pdf", pdf_bytes(tmp_path))])
    assert r.stage == "extracted" and r.pages == 6
    assert (cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf").exists()
    assert (cfg.paths.data / "INDOFARM" / "pages_FY26.txt").exists()
    assert stage(conn, "INDOFARM")["stage"] == "extracted"


def test_attach_replaces_damaged_and_keeps_old(conn, cfg, tmp_path):
    cid = add_company(conn, "EXIDEIND")
    folder = cfg.paths.data / "EXIDEIND"
    folder.mkdir(parents=True)
    good = pdf_bytes(tmp_path)
    (folder / "annual_report_FY26.pdf").write_bytes(good[: len(good) // 2])  # cut off
    db.set_stage(conn, cid, "FY26", "downloaded",
                 "EXIDEIND FY26: the PDF is damaged or incomplete (download cut off?).")
    assert [r["symbol"] for r in manual.needs_input(conn, "FY26")] == ["EXIDEIND"]

    r = manual.attach_report(conn, "EXIDEIND", "FY26", [("full.pdf", good)])
    assert r.stage == "extracted"
    assert len(r.replaced) == 1 and r.replaced[0].exists()
    assert manual.needs_input(conn, "FY26") == []


def test_attach_parts_in_order(conn, cfg, tmp_path):
    add_company(conn, "TATAPOWER")
    files = [("a.pdf", pdf_bytes(tmp_path, "a.pdf")), ("b.pdf", pdf_bytes(tmp_path, "b.pdf"))]
    r = manual.attach_report(conn, "TATAPOWER", "FY26", files)
    assert [p.name for p in r.files] == ["annual_report_FY26_part1.pdf",
                                         "annual_report_FY26_part2.pdf"]
    assert r.pages == 12 and r.stage == "extracted"


def test_refuses_bad_files_without_touching_anything(conn, cfg, tmp_path):
    add_company(conn, "SONACOMS")
    good = pdf_bytes(tmp_path)
    with pytest.raises(ManualReportError, match="not a PDF"):
        manual.attach_report(conn, "SONACOMS", "FY26", [("x.pdf", b"<html>login</html>")])
    with pytest.raises(ManualReportError, match="damaged or incomplete"):
        manual.attach_report(conn, "SONACOMS", "FY26", [("x.pdf", good[: len(good) // 2])])
    with pytest.raises(ManualReportError, match="not in the companies"):
        manual.attach_report(conn, "NOSUCH", "FY26", [("x.pdf", good)])
    with pytest.raises(ManualReportError, match="fiscal year"):
        manual.attach_report(conn, "SONACOMS", "FY19", [("x.pdf", good)])
    assert not (cfg.paths.data / "SONACOMS").exists()
    assert stage(conn, "SONACOMS") is None


def test_needs_input_lists_problems(conn, cfg, tmp_path):
    a, b = add_company(conn, "AAA"), add_company(conn, "BBB")
    db.set_stage(conn, a, "FY26", "not_filed", "No annual report on NSE for this year")
    db.set_stage(conn, b, "FY26", "pending", "Download error: timeout. Retry: ...")
    probs = {r["symbol"]: r["problem"] for r in manual.needs_input(conn)}
    assert probs == {"AAA": "Not on NSE", "BBB": "Download failed"}


def test_scanned_upload_reports_needs_ocr(conn, cfg, tmp_path):
    add_company(conn, "SCAN")
    data = make_scanned_pdf(tmp_path / "s.pdf").read_bytes()
    r = manual.attach_report(conn, "SCAN", "FY26", [("s.pdf", data)])
    assert r.stage == "on_hold"  # check V6 puts it on hold (Module 11)
    assert [x["problem"] for x in manual.needs_input(conn)] == ["On hold: needs ocr"]
