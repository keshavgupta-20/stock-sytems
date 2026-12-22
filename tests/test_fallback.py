"""NSE first, Screener second, hold when both fail; one shared file check for both."""
import io
import zipfile

import pytest

import screener_reports
from conftest import add_company, make_indofarm_pdf
from stocksectors import db, download, filecheck, holds
from test_holds import FakeNSE, FakeResponse, REPORT_ROW, equity_list  # noqa: F401 (fixture)


# ------------------------------------------------------------------ shared file check
@pytest.fixture
def good_pdf(tmp_path):
    return make_indofarm_pdf(tmp_path / "good.pdf").read_bytes()


def write(tmp_path, name, data):
    p = tmp_path / name
    p.write_bytes(data)
    return p


def zip_of(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_file_check_accepts_good_pdf_and_zip(tmp_path, good_pdf):
    assert filecheck.report_file_problem(write(tmp_path, "a.pdf", good_pdf), len(good_pdf)) is None
    assert filecheck.report_file_problem(write(tmp_path, "a.zip", zip_of({"ar.pdf": good_pdf}))) is None


@pytest.mark.parametrize("data, words", [
    (b"", "empty"),
    (b"<!DOCTYPE html><html>blocked</html>", "HTML page"),
    (b"GIF89a....", "not a PDF or ZIP"),
    (b"%PDF-1.7\n" + b"x" * 1000, "cut off"),                  # no %%EOF
])
def test_file_check_refuses_bad_files(tmp_path, data, words):
    assert words in filecheck.report_file_problem(write(tmp_path, "x.pdf", data))


def test_file_check_size_must_match_content_length(tmp_path, good_pdf):
    problem = filecheck.report_file_problem(write(tmp_path, "x.pdf", good_pdf), len(good_pdf) + 5)
    assert problem.startswith("incomplete") and filecheck.is_incomplete(problem)


def test_file_check_zip_rules(tmp_path, good_pdf):
    assert "no PDF inside" in filecheck.report_file_problem(
        write(tmp_path, "a.zip", zip_of({"readme.txt": b"hi"})))
    assert "inside the ZIP" in filecheck.report_file_problem(
        write(tmp_path, "b.zip", zip_of({"ar.pdf": good_pdf[:300]})))      # cut-off PDF inside


def test_nse_and_screener_use_the_same_check(tmp_path, good_pdf):
    for data in (good_pdf, b"<html>", good_pdf[:300], zip_of({"x.txt": b""})):
        p = write(tmp_path, "f.pdf", data)
        assert screener_reports.verify_file(p) == download.file_problem(p) \
            == filecheck.report_file_problem(p)


# ------------------------------------------------------------------ Screener page parsing
PAGE = """<html><body><h2>Documents</h2>
<h3>Announcements</h3><a href="/x">Board meeting</a>
<h3>Annual reports</h3>
<ul><li><a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/new.pdf">Financial Year 2026
from bse</a></li>
<li><a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/old.pdf">Financial Year 2025
from bse</a></li>
<li><a href="https://archives.nseindia.com/annual_reports/AR_2024.pdf">Financial Year 2024</a></li></ul>
<h3>Credit ratings</h3><a href="/r">Rating 2026</a></body></html>"""


def test_screener_page_links():
    links = screener_reports.annual_report_links(PAGE)
    assert links == {"FY26": "https://www.bseindia.com/xml-data/corpfiling/AttachHis/new.pdf",
                     "FY25": "https://www.bseindia.com/xml-data/corpfiling/AttachHis/old.pdf"}


# ------------------------------------------------------------------ fallback in the run
class ScrResponse(FakeResponse):
    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeScreener:
    """screener_reports.Screener's interface; downloads go through the real
    Screener.download (and so the shared file check), without waiting."""

    def __init__(self, links=None, files=(), page_error=None, no_page=False):
        self.links, self.page_error, self.no_page = links or {}, page_error, no_page
        self.real = screener_reports.Screener(delay=0, backoff=0)
        self.real.s = type("S", (), {})()
        self.files, self.downloads, self.pages = list(files), 0, []
        self.real.s.get = self._get

    def _get(self, url, **kw):
        self.downloads += 1
        return self.files.pop(0) if self.files else ScrResponse(500)

    def company_page(self, symbol):
        self.pages.append(symbol)
        if self.page_error:
            raise RuntimeError(self.page_error)
        if self.no_page:
            return None
        items = "".join(f'<li><a href="{u}">Financial Year 20{fy[2:]}</a></li>'
                        for fy, u in self.links.items())
        return f"<html><h3>Annual reports</h3><ul>{items}</ul><h3>Ratings</h3></html>"

    def download(self, url, dest):
        return self.real.download(url, dest)


URL26 = "https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar26.pdf"
URL25 = "https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar25.pdf"


@pytest.fixture
def two(cfg):
    cfg.paths.equity_list.write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER,"
        "FACE VALUE\nAAA,Aaa Limited,EQ,01-JAN-2020,10,1,INE000A01011,10\n"
        "BBB,Bbb Limited,EQ,01-JAN-2020,10,1,INE000B01011,10\n", encoding="utf-8")


def run(conn, nse, scr, symbols=None):
    events = []
    r = download.fetch_reports(conn, symbols, nse=nse, screener_client=scr,
                               sleep=lambda s: None, log=lambda m: None, on_event=events.append)
    return r, events


def test_not_on_nse_comes_from_screener(conn, cfg, equity_list, good_pdf):
    add_company(conn, "INDOFARM")
    scr = FakeScreener({"FY26": URL26, "FY25": URL25},
                       files=[ScrResponse(200, good_pdf), ScrResponse(200, good_pdf)])
    r, events = run(conn, FakeNSE([], []), scr, {"INDOFARM"})
    assert r.counts == {"downloaded_from_screener": 2} and not r.held
    assert scr.pages == ["INDOFARM"]                         # one page per company
    cid = db.company_by_symbol(conn, "INDOFARM")["id"]
    assert db.get_stage(conn, cid, "FY26")["stage"] == "downloaded"
    assert (cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf").read_bytes() == good_pdf
    assert any(e["type"] == "downloaded" and e["source"] == "Screener" for e in events)
    rows = screener_reports.read_csv(cfg.paths.data / "manifest_screener.csv")
    assert rows[("INDOFARM", "FY26")]["status"] == "downloaded"
    assert rows[("INDOFARM", "FY26")]["url"] == URL26


def test_on_neither_holds_and_moves_on(conn, cfg, two):
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    nse = FakeNSE([], [])                                  # NSE lists nothing for anyone
    r, events = run(conn, nse, FakeScreener({}))           # Screener has no report links
    assert nse.s.api_calls == 2                            # BBB was fetched after AAA failed
    assert sorted(r.held) == ["AAA FY25", "AAA FY26", "BBB FY25", "BBB FY26"]
    h = conn.execute("SELECT * FROM holds WHERE symbol = 'AAA' AND fy = 'FY26'").fetchone()
    assert (h["step"], h["status"], h["reason"]) == ("download", "waiting_owner",
                                                     "not_filed_anywhere")
    assert "NSE: not on NSE" in h["detail"] and "Screener: no 'Annual Report 2026'" in h["detail"]
    assert h["action_needed"] == ("Download the report yourself, save it as "
                                  "data/AAA/annual_report_FY26.pdf, then run: "
                                  "python cli.py resume AAA --fy FY26")
    assert all(e["type"] != "failed" for e in events)


def test_no_screener_page_counts_as_not_filed_anywhere(conn, cfg, equity_list):
    add_company(conn, "INDOFARM")
    run(conn, FakeNSE([], []), FakeScreener(no_page=True), {"INDOFARM"})
    h = conn.execute("SELECT * FROM holds WHERE fy = 'FY26'").fetchone()
    assert h["reason"] == "not_filed_anywhere" and "no page for this symbol" in h["detail"]


def test_nse_bad_file_then_screener_bad_file_holds(conn, cfg, equity_list, good_pdf):
    add_company(conn, "INDOFARM")
    html = b"<!DOCTYPE html><html>Access denied</html>"
    nse = FakeNSE([FakeResponse(200, html)] * 3, REPORT_ROW)        # FY26 on NSE, but bad
    scr = FakeScreener({"FY26": URL26}, files=[ScrResponse(200, good_pdf[:400])] * 3)  # cut off
    r, events = run(conn, nse, scr, {"INDOFARM"})
    assert nse.s.calls == 3 and scr.downloads == 3                 # 3 tries on each
    h = conn.execute("SELECT * FROM holds WHERE fy = 'FY26'").fetchone()
    assert h["reason"] == "download_failed" and h["status"] == "waiting_owner"
    assert "NSE: download failed" in h["detail"] and "HTML page" in h["detail"]
    assert "Screener: download failed" in h["detail"] and "cut off" in h["detail"]
    assert not (cfg.paths.data / "INDOFARM" / "annual_report_FY26.pdf").exists()
    assert any(e["type"] == "failed" and e["fy"] == "FY26" for e in events)
    assert conn.execute("SELECT reason FROM holds WHERE fy = 'FY25'").fetchone()[0] == \
        "not_filed_anywhere"


def test_nse_blocked_report_list_then_screener(conn, cfg, equity_list, good_pdf):
    add_company(conn, "INDOFARM")
    nse = FakeNSE([], REPORT_ROW, api_responses=[FakeResponse(403)] * 3)
    scr = FakeScreener({"FY26": URL26}, files=[ScrResponse(200, good_pdf)])
    r, _ = run(conn, nse, scr, {"INDOFARM"})
    assert nse.s.api_calls == 3 and r.counts["downloaded_from_screener"] == 1
    h = conn.execute("SELECT * FROM holds WHERE fy = 'FY25'").fetchone()
    assert h["reason"] == "download_failed"                    # NSE blocked, Screener has none
    assert "NSE report list failed" in h["detail"]


def test_blocked_screener_is_asked_once_per_run(conn, cfg, two):
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    scr = FakeScreener(page_error="Screener page: Screener asked us to slow down (HTTP 429)")
    r, _ = run(conn, FakeNSE([], []), scr)
    assert scr.pages == ["AAA"]                                # not again for BBB
    assert len(r.held) == 4
    h = conn.execute("SELECT * FROM holds WHERE symbol = 'BBB' AND fy = 'FY26'").fetchone()
    assert h["reason"] == "download_failed" and "skipped for the rest of this run" in h["detail"]
    assert holds.has_open_hold(conn, "BBB", "FY26")


def test_held_years_are_not_tried_again(conn, cfg, equity_list):
    add_company(conn, "INDOFARM")
    run(conn, FakeNSE([], []), FakeScreener({}), {"INDOFARM"})
    nse, scr = FakeNSE([], []), FakeScreener({})
    run(conn, nse, scr, {"INDOFARM"})
    assert nse.s.api_calls == 0 and scr.pages == []


def _old_not_on_nse(conn, cfg, sym="INDOFARM", fy="FY25"):
    """A year from a run before the Screener fallback: manifest not_filed + not_on_nse hold."""
    (cfg.paths.data / "manifest.csv").write_text(
        "symbol,company,fy,status,url,path,size_mb,broadcast,checked_at,error\n"
        f"{sym},x,{fy},not_filed,,,,,2026-12-18T01:00:00,\n"
        f"{sym},x,FY26,downloaded,u,data/{sym}/annual_report_FY26.pdf,1,,2026-12-18T01:00:00,\n",
        encoding="utf-8")
    holds.hold_not_filed(conn, sym, fy)
    cid = db.company_by_symbol(conn, sym)["id"]
    db.set_stage(conn, cid, "FY26", "extracted", None, f"data/{sym}/annual_report_FY26.pdf")


def test_old_not_on_nse_years_are_tried_on_screener(conn, cfg, equity_list, good_pdf):
    add_company(conn, "INDOFARM")
    _old_not_on_nse(conn, cfg)
    scr = FakeScreener({"FY25": URL25}, files=[ScrResponse(200, good_pdf)])
    r, _ = run(conn, FakeNSE([], []), scr, {"INDOFARM"})
    assert r.counts == {"downloaded_from_screener": 1}
    assert not holds.has_open_hold(conn, "INDOFARM", "FY25")
    cid = db.company_by_symbol(conn, "INDOFARM")["id"]
    assert db.get_stage(conn, cid, "FY25")["stage"] == "downloaded"
    assert db.get_stage(conn, cid, "FY26")["stage"] == "extracted"     # untouched


def test_years_already_asked_on_screener_stay_on_hold(conn, cfg, equity_list):
    add_company(conn, "INDOFARM")
    _old_not_on_nse(conn, cfg)
    screener_reports.write_csv(cfg.paths.data / "manifest_screener.csv", {
        ("INDOFARM", "FY25"): {"symbol": "INDOFARM", "fy": "FY25", "status": "not_found"}})
    nse, scr = FakeNSE([], []), FakeScreener({})
    run(conn, nse, scr, {"INDOFARM"})
    assert nse.s.api_calls == 0 and scr.pages == []
    assert holds.has_open_hold(conn, "INDOFARM", "FY25")


def test_nse_refusing_the_session_goes_to_screener_without_failing_the_run(
        conn, cfg, equity_list, good_pdf, monkeypatch):
    """A cloud VM gets 403 from www.nseindia.com before any report list (Azure): the run
    must not crash; every company goes to Screener, NSE is not retried for each one."""
    import fetch_annual_reports as far
    calls = []

    def refused(*a, **k):
        calls.append(1)
        raise RuntimeError("403 Client Error: Forbidden for url: https://www.nseindia.com/")
    monkeypatch.setattr(far, "NSE", refused)
    add_company(conn, "INDOFARM")
    scr = FakeScreener({"FY26": URL26}, files=[ScrResponse(200, good_pdf)])
    r, events = run(conn, None, scr, {"INDOFARM"})
    assert calls == [1] and r.counts["downloaded_from_screener"] == 1
    h = conn.execute("SELECT * FROM holds WHERE fy = 'FY25'").fetchone()
    assert h["reason"] == "download_failed" and "NSE not reachable" in h["detail"]
