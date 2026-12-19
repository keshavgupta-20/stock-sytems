"""Module 10: cleanup of annual reports after import."""
import pytest

from conftest import add_company, copy_fixture, make_indofarm_pdf
from stocksectors import cleanup, db, extract, importer


@pytest.fixture
def ready(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    pdf = make_indofarm_pdf(cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf")
    extract.extract_company(conn, "INDOFARM", "FY26")
    # both years must be classified before reports go (Module 10 rule 5): no FY25 report
    db.set_stage(conn, cid, "FY25", "not_filed")
    return cid, pdf


def test_cleanup_only_after_import(conn, ready):
    cid, pdf = ready
    r = cleanup.cleanup(conn)
    assert pdf.exists() and r.files == []
    r = cleanup.cleanup_company(conn, cid, "FY26")
    assert pdf.exists() and "extracted" in r.skipped[0]


def test_cleanup_dry_run(conn, cfg, ready):
    cid, pdf = ready
    importer.import_file(conn, copy_fixture(cfg, "INDOFARM", "businesses_FY26.json"))
    r = cleanup.cleanup(conn, dry_run=True)
    assert pdf.exists() and r.files == [pdf] and r.bytes == pdf.stat().st_size
    assert db.get_stage(conn, cid, "FY26")["report_deleted_at"] is None


def test_cleanup_keeps_text(conn, cfg, ready):
    cid, pdf = ready
    importer.import_file(conn, copy_fixture(cfg, "INDOFARM", "businesses_FY26.json"))
    r = cleanup.cleanup(conn)
    assert not pdf.exists() and len(r.files) == 1
    folder = cfg.paths.data / "INDOFARM"
    assert (folder / "pages_FY26.txt").exists() and (folder / "businesses_FY26.json").exists()
    row = db.get_stage(conn, cid, "FY26")
    assert row["report_deleted_at"] and row["report_bytes_freed"] > 0
    with pytest.raises(extract.ExtractError, match="Report deleted on"):
        extract.extract_company(conn, "INDOFARM", "FY26", force=True)


def test_cleanup_waits_for_approvals(conn, cfg, ready):
    cid, pdf = ready
    cfg.cleanup.wait_for_approvals = True
    importer.import_file(conn, copy_fixture(cfg, "INDOFARM", "businesses_FY26.json"))
    r = cleanup.cleanup(conn)
    assert pdf.exists() and "pending" in r.skipped[0]


def test_auto_cleanup_after_import(conn, cfg, ready):
    cid, pdf = ready
    cfg.cleanup.auto_after_import = True
    importer.import_file(conn, copy_fixture(cfg, "INDOFARM", "businesses_FY26.json"))
    assert not pdf.exists()
