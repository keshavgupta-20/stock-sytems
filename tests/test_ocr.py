"""OCR of scanned pages (ocr.py): page detection, the cache, and the real Tesseract run."""
import json

import pymupdf
import pytest

from stocksectors import extract, ocr, validate
from conftest import FILLER, add_company, make_scanned_pdf


def test_needs_ocr_page_kinds():
    assert ocr.needs_ocr("", 200)                                   # scanned image
    assert ocr.needs_ocr("12 34", 200)
    assert not ocr.needs_ocr(FILLER, 200)                           # normal text
    garbled = "".join(chr(0x4E00 + i % 50) for i in range(400))     # font without text map
    assert ocr.needs_ocr(garbled, 200)
    numbers_only = "Statement of Profit and Loss\n" + "\n".join(
        f"{i},234.56 {i},876.54" for i in range(40))                 # row names are pictures
    assert ocr.needs_ocr(numbers_only, 200)


def _cache(cfg, symbol, fy, pdf, texts):
    cache = ocr.cache_file(symbol, fy)
    cache.write_text(json.dumps({"sizes": [pdf.stat().st_size], "pages": {
        str(i): {"plain": t, "ai": t} for i, t in enumerate(texts)}}), encoding="utf-8")
    return cache


def test_cached_ocr_text_is_used_and_marked(conn, cfg, monkeypatch):
    cfg.ocr.enabled = True
    monkeypatch.setattr(ocr, "tessdata_dir", lambda: None)       # no Tesseract: cache only
    add_company(conn, "SCANCO")
    pdf = make_scanned_pdf(cfg.paths.data / "SCANCO" / "annual_report_FY26.pdf")
    page_text = ("Revenue from operations 1,234.56 Segment information " + FILLER)
    _cache(cfg, "SCANCO", "FY26", pdf, [page_text] * 5)
    assert extract.extract_company(conn, "SCANCO", "FY26") == "extracted"
    text = (cfg.paths.data / "SCANCO" / "pages_FY26.txt").read_text(encoding="utf-8")
    assert "(OCR) =====" in text and "1,234.56" in text
    assert "1,234.56" in extract.find_pages("SCANCO", "FY26", r"1,234\.56")[0][1]


def test_cache_of_another_file_is_ignored(conn, cfg, monkeypatch):
    cfg.ocr.enabled = True
    monkeypatch.setattr(ocr, "tessdata_dir", lambda: None)
    add_company(conn, "SCANCO")
    pdf = make_scanned_pdf(cfg.paths.data / "SCANCO" / "annual_report_FY26.pdf")
    cache = _cache(cfg, "SCANCO", "FY26", pdf, [FILLER] * 5)
    data = json.loads(cache.read_text(encoding="utf-8")); data["sizes"] = [1]
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert extract.extract_company(conn, "SCANCO", "FY26") == "needs_ocr"


def test_without_tesseract_the_hold_says_how_to_install(conn, cfg, monkeypatch):
    cfg.ocr.enabled = True
    monkeypatch.setattr(ocr, "tessdata_dir", lambda: None)
    add_company(conn, "SCANCO")
    make_scanned_pdf(cfg.paths.data / "SCANCO" / "annual_report_FY26.pdf")
    r = validate.validate_report(conn, "SCANCO", "FY26")
    assert r.failures[0].code == "needs_ocr" and "Tesseract" in r.failures[0].detail


@pytest.mark.skipif(not ocr.tessdata_dir(), reason="Tesseract is not installed")
def test_tesseract_reads_a_scanned_page(cfg, tmp_path):
    cfg.ocr.enabled = True
    cfg.ocr.workers = 1
    src = pymupdf.open()
    page = src.new_page()
    page.insert_text((72, 100), "Revenue from operations 13,269.06", fontsize=16)
    pix = page.get_pixmap(dpi=200)
    scan = pymupdf.open()
    scan.new_page(width=page.rect.width, height=page.rect.height).insert_image(page.rect, pixmap=pix)
    pdf = tmp_path / "scan.pdf"
    scan.save(str(pdf))
    texts = [""]
    done = ocr.fill([pdf], texts, cache=tmp_path / "ocr.json")
    assert 0 in done and "Revenue from operations" in texts[0] and "13,269.06" in texts[0]
    assert ocr.load_cache(tmp_path / "ocr.json", [pdf])[0][0] == texts[0]


def _picture_pdf(path, picture_text, noise=False):
    """One text page with a picture: a table rendered as an image, or random noise."""
    src = pymupdf.open()
    tab = src.new_page(width=400, height=200)
    if noise:
        import random
        random.seed(1)
        for _ in range(300):
            x, y = random.uniform(0, 400), random.uniform(0, 200)
            tab.draw_rect(pymupdf.Rect(x, y, x + random.uniform(2, 40), y + random.uniform(2, 30)),
                          color=None, fill=(random.random(),) * 3)
    else:
        for k, line in enumerate(picture_text):
            tab.insert_text((20, 40 + 30 * k), line, fontsize=16)
    pix = tab.get_pixmap(dpi=200)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_textbox(pymupdf.Rect(50, 50, 550, 300), FILLER, fontsize=9)
    page.insert_image(pymupdf.Rect(50, 320, 550, 570), pixmap=pix)
    doc.save(str(path))
    return path


def test_picture_detection():
    doc = pymupdf.open()
    page = doc.new_page()
    assert ocr.picture_share(page) == 0
    assert ocr.useful_addition("old text", "old text Revenue from operations 22,658.10 Rice segment")
    assert not ocr.useful_addition("old text", "old text ee Se eee|| =. _ eo oe <p os =) Tt")


@pytest.mark.skipif(not ocr.tessdata_dir(), reason="Tesseract is not installed")
def test_text_in_a_picture_is_added_and_marked(cfg, tmp_path):
    cfg.ocr.enabled = True
    cfg.ocr.workers = 1
    pdf = _picture_pdf(tmp_path / "pic.pdf", ["Segment revenue", "Rice 22,658.10", "FMCG 156.16"])
    plain = [pymupdf.open(str(pdf))[0].get_text()]
    assert not ocr.needs_ocr(plain[0])
    assert ocr.fill([pdf], list(plain), cache=tmp_path / "o.json") == {}   # validation: no pictures
    done = ocr.fill([pdf], plain, cache=tmp_path / "o.json", pictures=True)
    assert done[0].kind == "pictures" and done[0].mark == ocr.PICTURES_MARK
    assert "22,658.10" in plain[0] and "governance" in plain[0]            # page text kept too


@pytest.mark.skipif(not ocr.tessdata_dir(), reason="Tesseract is not installed")
def test_photo_noise_is_not_added(cfg, tmp_path):
    cfg.ocr.enabled = True
    cfg.ocr.workers = 1
    pdf = _picture_pdf(tmp_path / "photo.pdf", [], noise=True)
    plain = [pymupdf.open(str(pdf))[0].get_text()]
    before = plain[0]
    assert ocr.fill([pdf], plain, cache=tmp_path / "o.json", pictures=True) == {}
    assert plain[0] == before
    assert ocr._read_cache(tmp_path / "o.json", [pdf])[0].keep is False     # not read again


def test_ocr_quality_score():
    assert ocr.quality("Revenue from operations 13,269.06 18,359.28 Other income 28.42") > 0.9
    assert ocr.quality("ee Se eee|| =. _ eo oe <p os =) Tt �� ~~ ^") < ocr.QUALITY_MIN
    assert ocr.quality("") == 0


def test_recheck_reopens_old_scanned_holds(conn, cfg, monkeypatch):
    from stocksectors import holds
    cfg.ocr.enabled = True
    add_company(conn, "SCANCO")
    pdf = make_scanned_pdf(cfg.paths.data / "SCANCO" / "annual_report_FY26.pdf")
    # a hold made while OCR was off
    holds.hold(conn, "SCANCO", "FY26", "validate", "needs_ocr", "only 0 of 5 pages", "upload")
    monkeypatch.setattr(ocr, "tessdata_dir", lambda: "x")          # "installed"
    page_text = "Revenue from operations 1,234.56 " + FILLER
    monkeypatch.setattr(ocr, "_run", lambda jobs, td: {i: (page_text, page_text) for i in range(5)})
    monkeypatch.setattr(validate, "has_pnl", lambda *a, **k: True)
    monkeypatch.setattr(validate, "name_on_pages", lambda *a, **k: True)
    monkeypatch.setattr(validate, "year_pattern", lambda fy: __import__("re").compile(""))
    cfg.validate.min_pages_main = 1
    done = holds.recheck_with_ocr(conn)
    assert done == [("SCANCO", "FY26", "extracted")]
    assert holds.open_hold(conn, "SCANCO", "FY26") is None
    assert holds.recheck_with_ocr(conn) == []                      # nothing new to try


def test_year_label_variants():
    rx = validate.year_pattern("FY26")
    for s in ("Annual Report 2025-26", "2025\u201026", "2025 – 2026", "for the year ended 31st March, 2026",
              "March 31, 2026", "31.03.2026"):
        assert rx.search(s), s
    for s in ("Annual Report 2024-25", "31st March, 2025", "2026-27"):
        assert not rx.search(s), s


def test_pnl_found_despite_ocr_slips():
    page = ("Statement of Profit and Loss for the year ended 31 March 2026\n"
            "Revenue trom operations 23 13,269.06 18,359.28\n"
            "Profit before tax 106.59 197.55\nEarnings per equity share 2.70 4.82")
    assert validate.has_pnl([page], [])


def test_bad_text_layer_is_read_again(cfg, tmp_path, monkeypatch):
    cfg.ocr.enabled = True
    vocab = {w for w in ("revenue", "from", "operations", "profit", "before", "tax", "the", "and",
                         "statement", "loss", "year", "ended", "march", "company", "limited")}
    monkeypatch.setattr(ocr, "vocabulary", lambda: vocab)
    good = " ".join(["revenue from operations profit before tax the statement"] * 6)
    bad = " ".join(["3ur wehiruh hhfhswlrqdo lwhpv dqg wd revenue"] * 6)
    doc = pymupdf.open(); doc.new_page(); doc.new_page()
    pdf = tmp_path / "r.pdf"; doc.save(str(pdf))
    monkeypatch.setattr(ocr, "tessdata_dir", lambda: "x")
    seen = []
    def fake_run(jobs, td):
        seen.extend(i + base for _, items, base in jobs for i, _ in items)
        return {1: (good, good)}
    monkeypatch.setattr(ocr, "_run", fake_run)
    plain = [good, bad]
    done = ocr.fill([pdf], plain, cache=tmp_path / "o.json")
    assert seen == [1] and plain[1] == good and 1 in done      # page 2 re-read, page 1 left
