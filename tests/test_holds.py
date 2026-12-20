"""Module 11: failures and owner approvals (holds)."""
import json

import pymupdf
import pytest

from conftest import FILLER, add_company, make_indofarm_pdf
from stocksectors import cleanup, db, download, holds, importer, pipeline, validate

PNL = ("Consolidated Statement of Profit and Loss for the year ended 31 March 2026\n"
       "Revenue from operations 388.11 348.70\nOther income 4.20 3.10\n"
       "Finance costs 6.00 5.00\nDepreciation 9.00 8.00\nProfit before tax 40.10 35.00\n"
       "Earnings per equity share (Rs) 8.50 7.40")


def make_report(path, name="Indo Farm Equipment Limited", year="2025-26", pages=64,
                pnl=True):
    """A report that passes every check: name and year on page 1, a P&L, enough pages."""
    doc = pymupdf.open()
    for i in range(pages):
        text = FILLER
        if i == 0:
            text = f"{name}\nAnnual Report {year}\n" + FILLER
        elif i == pages // 2 and pnl:
            text = PNL
        page = doc.new_page()
        page.insert_textbox(pymupdf.Rect(50, 50, 550, 800), text, fontsize=9)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(path))
    return path


def report_path(cfg, symbol="INDOFARM", fy="FY26"):
    return cfg.paths.data / symbol / f"annual_report_{fy}.pdf"


def hold_row(conn, symbol="INDOFARM", fy="FY26"):
    return conn.execute("SELECT * FROM holds WHERE symbol = ? AND fy = ? ORDER BY id DESC",
                        (symbol, fy)).fetchone()


def stage(conn, cid, fy="FY26"):
    return db.get_stage(conn, cid, fy)["stage"]


# ------------------------------------------------------------------ step 1: download
class FakeResponse:
    def __init__(self, status=200, body=b"", length=None, data=None):
        self.status_code, self.body, self.data = status, body, data
        self.headers = {"Content-Length": str(len(body) if length is None else length)}

    def json(self):
        if self.data is None:
            raise ValueError("not JSON")
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, n):
        yield self.body


class FakeSession:
    """File downloads pop `responses`; report-list calls pop `api_responses`, then answer
    with `reports`."""

    def __init__(self, responses, reports, api_responses):
        self.responses, self.calls = list(responses), 0
        self.reports, self.api_responses, self.api_calls = reports, list(api_responses), 0

    def get(self, url, **kw):
        if "/api/annual-reports" in url:
            self.api_calls += 1
            if self.api_responses:
                return self.api_responses.pop(0)
            return FakeResponse(200, data={"data": self.reports})
        self.calls += 1
        return self.responses.pop(0) if self.responses else FakeResponse(500)


class FakeNSE:
    base = "https://nse.test"

    def __init__(self, responses, reports, api_responses=()):
        self.s = FakeSession(responses, reports, api_responses)
        self.refreshes = 0

    def refresh(self):
        self.refreshes += 1


REPORT_ROW = [{"fromYr": "2025", "toYr": "2026", "fileName": "https://nse.test/AR_INDOFARM.pdf",
               "broadcast_dttm": "28-AUG-2026 19:59:57", "attFileSize": ""}]


@pytest.fixture
def equity_list(cfg):
    cfg.paths.equity_list.write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER,"
        "FACE VALUE\nINDOFARM,Indo Farm Equipment Limited,EQ,07-JAN-2025,10,1,INE622H01018,10\n",
        encoding="utf-8")


def test_download_three_tries_then_hold(conn, cfg, equity_list):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    nse = FakeNSE([FakeResponse(500)] * 10, REPORT_ROW)
    waits = []
    r = download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=waits.append, log=lambda m: None)
    assert nse.s.calls == 3                       # no fourth request
    assert waits == [10, 60] and nse.refreshes == 2
    h = conn.execute("SELECT * FROM holds WHERE fy = 'FY26'").fetchone()
    assert h["step"] == "download" and h["reason"] == "download_failed"
    assert "https://nse.test/AR_INDOFARM.pdf" in h["action_needed"]
    assert "data/INDOFARM/annual_report_FY26.pdf" in h["action_needed"]
    # FY25 is not on NSE: it waits on hold too, for an upload or a skip
    h25 = conn.execute("SELECT * FROM holds WHERE fy = 'FY25'").fetchone()
    assert h25["reason"] == "not_on_nse" and "skip INDOFARM --fy FY25" in h25["action_needed"]
    assert stage(conn, cid) == "on_hold" and stage(conn, cid, "FY25") == "on_hold"
    assert sorted(r.held) == ["INDOFARM FY25", "INDOFARM FY26"]
    # a second run does not download the held year again
    download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=waits.append, log=lambda m: None)
    assert nse.s.calls == 3


def test_report_list_three_tries_then_hold(conn, cfg, equity_list):
    """NSE's report list failing is treated like a failed download: 3 tries, then holds."""
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    blocked = [FakeResponse(403), FakeResponse(200, b"<html>"), FakeResponse(503),
               FakeResponse(503)]
    nse = FakeNSE([], REPORT_ROW, api_responses=blocked)
    waits = []
    r = download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=waits.append, log=lambda m: None)
    assert nse.s.api_calls == 3 and nse.s.calls == 0      # no fourth request, no file request
    assert waits == [10, 60] and nse.refreshes == 2
    for fy in ("FY26", "FY25"):
        h = hold_row(conn, fy=fy)
        assert (h["step"], h["reason"], h["status"]) == ("download", "download_failed",
                                                         "waiting_owner")
        assert "report list" in h["detail"] and f"annual_report_{fy}.pdf" in h["action_needed"]
        assert stage(conn, cid, fy) == "on_hold"
    assert sorted(r.held) == ["INDOFARM FY25", "INDOFARM FY26"]
    # held years are not asked again
    download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=waits.append, log=lambda m: None)
    assert nse.s.api_calls == 3


def test_report_list_recovers_on_retry(conn, cfg, equity_list):
    add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    good = make_report(cfg.root / "src.pdf").read_bytes()
    nse = FakeNSE([FakeResponse(200, good)], REPORT_ROW, api_responses=[FakeResponse(403)])
    r = download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=lambda s: None,
                               log=lambda m: None)
    assert nse.s.api_calls == 2 and r.counts.get("downloaded") == 1
    assert r.held == ["INDOFARM FY25"]                  # only the year not on NSE
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE reason != 'not_on_nse'").fetchone()[0] == 0


def test_download_verifies_size_and_type(conn, cfg, tmp_path):
    good = make_indofarm_pdf(tmp_path / "ok.pdf").read_bytes()
    dest = tmp_path / "out.pdf"
    cut = FakeResponse(200, good[:1000], length=len(good))            # cut off
    html = FakeResponse(200, b"<html>login</html>")                    # not a PDF
    nse = FakeNSE([cut, html, FakeResponse(200, good)], [])
    size = download.download_verified(nse, "u", dest, sleep=lambda s: None, log=lambda m: None)
    assert size == len(good) and dest.read_bytes() == good and nse.s.calls == 3
    with pytest.raises(download.DownloadFailed, match="attFileSize"):
        download.download_verified(FakeNSE([FakeResponse(200, good)] * 3, []), "u", dest,
                                   announced=10 * len(good), sleep=lambda s: None,
                                   log=lambda m: None)


def test_parse_size():
    assert download.parse_size("9.83 MB") == 9_830_000
    assert download.parse_size("512 KB") == 512_000
    assert download.parse_size("-") is None and download.parse_size("") is None
    assert download.size_matches(10_307_000, download.parse_size("9.83 MB"))  # MiB listing


def test_resume_uses_owner_file(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    holds.hold_download(conn, "INDOFARM", "FY26", "https://nse.test/x.pdf", "3 attempts failed")
    r = holds.resume(conn, "INDOFARM", "FY26")
    assert r.stage == "on_hold" and "No report file" in r.message   # nothing placed yet
    assert hold_row(conn)["status"] == "waiting_owner"
    make_report(report_path(cfg))
    r = holds.resume(conn, "INDOFARM", "FY26")
    assert r.stage == "extracted" and stage(conn, cid) == "extracted"
    assert hold_row(conn)["status"] == "resolved"
    assert (cfg.paths.data / "INDOFARM" / "pages_FY26.txt").exists()


# ------------------------------------------------------------------ step 2: validate
def test_valid_report_passes(conn, cfg):
    add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg))
    assert validate.validate_report(conn, "INDOFARM", "FY26").ok


def test_validate_pages_too_few(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), pages=20)
    db.set_stage(conn, cid, "FY26", "downloaded")
    assert holds.check_and_extract(conn, "INDOFARM", "FY26") == "on_hold"
    h = hold_row(conn)
    assert (h["step"], h["reason"], h["attempt"], h["status"]) == \
        ("validate", "pages_too_few", 1, "waiting_owner")
    assert not (cfg.paths.data / "INDOFARM" / "pages_FY26.txt").exists()
    # an SME company needs 30 pages, so 40 pages is fine
    sme = add_company(conn, "SMECO", "Sme Company Limited")
    conn.execute("UPDATE companies SET series = 'SM' WHERE id = ?", (sme,))
    make_report(report_path(cfg, "SMECO"), name="Sme Company Limited", pages=40)
    assert validate.validate_report(conn, "SMECO", "FY26").ok


def test_validate_wrong_report(conn, cfg):
    add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), name="Escorts Kubota Limited")
    codes = [f.code for f in validate.validate_report(conn, "INDOFARM", "FY26").failures]
    assert codes == ["wrong_report"]
    make_report(report_path(cfg), year="2024-25")             # last year's report
    r = validate.validate_report(conn, "INDOFARM", "FY26")
    assert [f.code for f in r.failures] == ["wrong_report"] and "FY25 report" in r.detail()


def test_validate_no_financials_and_corrupt(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), pnl=False)
    assert [f.code for f in validate.validate_report(conn, "INDOFARM", "FY26").failures] == \
        ["no_financials"]
    data = make_report(report_path(cfg)).read_bytes()
    report_path(cfg).write_bytes(data[: len(data) // 3])
    assert validate.validate_report(conn, "INDOFARM", "FY26").failures[0].code == "pdf_corrupt"
    make_report(report_path(cfg))
    conn.execute("UPDATE pipeline_status SET expected_bytes = 1 WHERE company_id = ?", (cid,))
    db.set_stage(conn, cid, "FY26", "downloaded")
    conn.execute("UPDATE pipeline_status SET expected_bytes = 1 WHERE company_id = ?", (cid,))
    assert validate.validate_report(conn, "INDOFARM", "FY26").failures[0].code == \
        "pdf_incomplete"


def test_second_failure_blocks(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), pages=20)
    db.set_stage(conn, cid, "FY26", "downloaded")
    holds.check_and_extract(conn, "INDOFARM", "FY26")
    make_report(report_path(cfg), name="Escorts Kubota Limited")      # bad replacement
    r = holds.resume(conn, "INDOFARM", "FY26")
    h = hold_row(conn)
    assert r.stage == "on_hold" and h["status"] == "blocked" and h["attempt"] == 2
    assert h["detail"].startswith(holds.STOPPED) and "--force" in h["action_needed"]
    # a normal run leaves it alone
    assert holds.check_and_extract(conn, "INDOFARM", "FY26") == "on_hold"
    assert hold_row(conn)["attempt"] == 2 and stage(conn, cid) == "on_hold"
    assert conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 1
    r = holds.resume(conn, "INDOFARM", "FY26", force=True)
    h = hold_row(conn)
    assert r.stage == "extracted" and h["status"] == "resolved" and "forced" in h["owner_note"]


def test_skip_closes_hold(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    holds.hold_download(conn, "INDOFARM", "FY26", None, "failed")
    holds.skip(conn, "INDOFARM", "FY26", "not needed")
    assert hold_row(conn)["status"] == "skipped" and stage(conn, cid) == "skipped"
    with pytest.raises(holds.HoldError):
        holds.resume(conn, "INDOFARM", "FY26")


def test_pages_too_few_vs_other_year(conn, cfg):
    add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg, fy="FY25"), year="2024-25", pages=200)
    make_report(report_path(cfg), pages=70, pnl=False)
    r = validate.validate_report(conn, "INDOFARM", "FY26")
    assert "pages_too_few" in [f.code for f in r.failures] and "200" in r.detail()
    # a shorter report than last year's is fine when it has the statements
    make_report(report_path(cfg), pages=70)
    assert validate.validate_report(conn, "INDOFARM", "FY26").ok


# ------------------------------------------------------------------ step 4: classify
def pages_file(cfg, symbol="INDOFARM", fy="FY26"):
    folder = cfg.paths.data / symbol
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"pages_{fy}.txt").write_text(
        f"# SYMBOL: {symbol}\n# PAGES_INCLUDED: 4\n\n===== PAGE 4 =====\nCranes 225.05\n",
        encoding="utf-8")


def ai_file(cfg, symbol="INDOFARM", fy="FY26", **top):
    data = {"symbol": symbol, "fiscal_year": fy, "businesses": [
        {"business_name": "Cranes", "evidence_page": 4, "confidence": 0.5,
         "path": [{"level": 1, "name": "Capital Goods", "new": True}]}], **top}
    path = cfg.paths.data / symbol / f"businesses_{fy}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_classify_hold_owner_sectors(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    pages_file(cfg)
    r = importer.import_file(conn, ai_file(cfg, needs_owner="Cranes or tractors unclear"))
    assert r.status == "on_hold" and stage(conn, cid) == "on_hold"
    h = hold_row(conn)
    assert (h["step"], h["reason"]) == ("classify", "needs_owner")
    assert "set-sectors" in h["action_needed"]
    assert conn.execute("SELECT COUNT(*) FROM company_links").fetchone()[0] == 0
    # held files are not picked up by import --all
    assert importer.files_to_import(conn) == []

    mine = {"businesses": [
        {"business_name": "Cranes", "revenue_cr": 225.05,
         "path": [{"level": 1, "name": "Capital Goods"},
                  {"level": 2, "name": "Construction Equipment"},
                  {"level": 3, "name": "Cranes"}]}]}
    r = holds.set_sectors(conn, "INDOFARM", "FY26", mine)
    assert r.status == "imported", r.error
    link = conn.execute("SELECT * FROM company_links").fetchone()
    assert link["revenue_source"] == "owner" and link["revenue_cr"] == 225.05
    assert db.node_path(conn, link["node_id"]) == ["Capital Goods", "Construction Equipment",
                                                   "Cranes"]
    assert link["proposal_id"] is None and link["evidence_page"] is None
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0
    assert hold_row(conn)["status"] == "resolved" and stage(conn, cid) == "imported"
    saved = json.loads((cfg.paths.data / "INDOFARM" / "businesses_FY26.json").read_text())
    assert saved["source"] == "owner"


def test_classify_resume_requeues_then_import_resolves(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    pages_file(cfg)
    path = ai_file(cfg, needs_owner="unclear")
    importer.import_file(conn, path)
    import os
    old = hold_row(conn)["created_at"]
    ts = __import__("datetime").datetime.fromisoformat(old).timestamp() - 60
    os.utime(path, (ts, ts))                     # file not edited since the hold
    r = holds.resume(conn, "INDOFARM", "FY26")
    assert r.stage == "queued_ai" and "INDOFARM FY26" in pipeline.read_queue()
    assert hold_row(conn)["status"] == "retrying"
    ai_file(cfg)                                 # the AI writes a confident answer
    pipeline.mark_ai_done(conn)
    assert importer.files_to_import(conn) == [path]
    assert importer.import_file(conn, path).status == "imported"
    assert hold_row(conn)["status"] == "resolved" and stage(conn, cid) == "imported"


def test_classify_second_failure_blocks(conn, cfg):
    add_company(conn, "INDOFARM")
    pages_file(cfg)
    importer.import_file(conn, ai_file(cfg, needs_owner="unclear"))
    ai_file(cfg, needs_owner="still unclear")    # edited, but still not confident
    r = holds.resume(conn, "INDOFARM", "FY26")
    h = hold_row(conn)
    assert r.stage == "on_hold" and h["status"] == "blocked" and h["attempt"] == 2
    r = holds.resume(conn, "INDOFARM", "FY26", force=True)
    assert r.stage == "imported" and hold_row(conn)["status"] == "resolved"


# ------------------------------------------------------------------ cleanup
def test_no_delete_while_on_hold(conn, cfg):
    cid = add_company(conn, "INDOFARM")
    cfg.cleanup.auto_after_import = True
    pdf26 = make_indofarm_pdf(report_path(cfg))
    pdf25 = make_indofarm_pdf(report_path(cfg, fy="FY25"))
    pages_file(cfg)
    holds.hold_download(conn, "INDOFARM", "FY25", None, "failed")
    assert importer.import_file(conn, ai_file(cfg)).status == "imported"
    assert pdf26.exists() and pdf25.exists()
    r = cleanup.cleanup_company(conn, cid, "FY26")
    assert r.files == [] and "hold" in r.skipped[0]
    # FY25 hold resolved and imported -> both reports go together
    holds.resolve(conn, "INDOFARM", "FY25")
    pages_file(cfg, fy="FY25")
    assert importer.import_file(conn, ai_file(cfg, fy="FY25")).status == "imported"
    assert not pdf26.exists() and not pdf25.exists()


def test_summary_line(conn, cfg):
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    assert holds.summary_line(conn) is None
    holds.hold_download(conn, "AAA", "FY26", None, "x")
    holds.hold_download(conn, "BBB", "FY26", None, "x")
    assert holds.summary_line(conn).startswith("2 company-years on hold (download_failed 2)")


# ------------------------------------------------------------------ asking the owner
class Clock:
    """Fake time: sleeping and every request move it forward."""

    def __init__(self, per_request=0.0):
        self.t, self.per_request = 0.0, per_request

    def sleep(self, s):
        self.t += s

    def now(self):
        return self.t


class SlowSession(FakeSession):
    def __init__(self, clock, *a):
        super().__init__(*a)
        self.clock = clock

    def get(self, url, **kw):
        self.clock.t += self.clock.per_request
        return super().get(url, **kw)


def two_companies(cfg):
    cfg.paths.equity_list.write_text(
        "SYMBOL,NAME OF COMPANY,SERIES,DATE OF LISTING,PAID UP VALUE,MARKET LOT,ISIN NUMBER,"
        "FACE VALUE\nAAA,Aaa Limited,EQ,01-JAN-2020,10,1,INE000A01011,10\n"
        "BBB,Bbb Limited,EQ,01-JAN-2020,10,1,INE000B01011,10\n", encoding="utf-8")


def fetch(conn, nse, clock, answers):
    asked = []

    def ask(what, problem):
        asked.append((what, problem))
        return answers.pop(0)
    r = download.fetch_reports(conn, None, nse=nse, sleep=clock.sleep, clock=clock.now,
                               log=lambda m: None, ask=ask)
    return r, asked


def test_ask_after_70s_hold(conn, cfg):
    two_companies(cfg)
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    clock = Clock()
    nse = FakeNSE([], [], api_responses=[FakeResponse(503)] * 3)
    r, asked = fetch(conn, nse, clock, ["hold"])
    assert len(asked) == 1 and asked[0][0] == "AAA report list"
    assert "3 attempts in 70s" in asked[0][1]            # 10 s + 60 s of waiting
    assert hold_row(conn, "AAA")["reason"] == "download_failed"
    assert nse.s.api_calls == 4 and not r.stopped        # BBB was asked too (and is fine)


def test_ask_retry_then_success(conn, cfg):
    two_companies(cfg)
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    clock = Clock()
    nse = FakeNSE([], [], api_responses=[FakeResponse(503)] * 3)
    r, asked = fetch(conn, nse, clock, ["retry"])
    assert len(asked) == 1 and nse.refreshes == 3       # 2 retries + 1 for your retry
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE reason != 'not_on_nse'").fetchone()[0] == 0
    assert r.counts.get("not_filed") == 4               # both companies, both years (held)


def test_ask_stop_leaves_no_hold(conn, cfg):
    two_companies(cfg)
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    clock = Clock()
    nse = FakeNSE([], [], api_responses=[FakeResponse(503)] * 3)
    r, asked = fetch(conn, nse, clock, ["stop"])
    assert r.stopped and nse.s.api_calls == 3            # BBB not reached
    # no failure hold; AAA (tried, not finished) shows as download_interrupted, which does
    # not block: the next fetch tries it again. BBB was never tried: nothing.
    rows = conn.execute("SELECT symbol, reason FROM holds").fetchall()
    assert {r["symbol"] for r in rows} <= {"AAA"}
    assert all(r["reason"] == holds.STUCK for r in rows)
    assert not holds.blocks_fetch(conn, "AAA", "FY26")
    manifest = download._fetcher().load_manifest(cfg.paths.data / "manifest.csv")
    assert manifest[("AAA", "FY26")]["status"] == "error"   # tried again next fetch


def test_ask_early_when_requests_are_slow(conn, cfg):
    """Slow failing requests pass 70 s before the tries are used up: ask at once."""
    clock = Clock(per_request=40)
    nse = FakeNSE([], [])
    nse.s = SlowSession(clock, [FakeResponse(503)] * 3, [], [])
    asked = []
    with pytest.raises(download.DownloadFailed):
        download.download_verified(nse, "u", cfg.root / "x.pdf", sleep=clock.sleep,
                                   clock=clock.now, log=lambda m: None,
                                   ask=lambda w, p: asked.append(p) or "hold")
    assert nse.s.calls == 2 and "2 attempts in 90s" in asked[0]


def test_no_ask_keeps_old_behaviour(conn, cfg):
    clock = Clock(per_request=40)
    nse = FakeNSE([], [])
    nse.s = SlowSession(clock, [FakeResponse(503)] * 3, [], [])
    with pytest.raises(download.DownloadFailed):
        download.download_verified(nse, "u", cfg.root / "x.pdf", sleep=clock.sleep,
                                   clock=clock.now, log=lambda m: None)
    assert nse.s.calls == 3


# ------------------------------------------------------------------ holds_report.md
def test_report_file_lists_fixes(conn, cfg):
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    report = cfg.paths.holds_report
    holds.hold_download(conn, "AAA", "FY25", "https://nse.test/a.pdf",
                        "3 attempts in 76s failed; last: NSE's file is damaged: PDF has no pages")
    text = report.read_text(encoding="utf-8")
    assert "1 open holds" in text and "## 1. Download" in text
    assert "### AAA FY25" in text and "bseindia.com" in text    # damaged at NSE: other source
    assert "python cli.py resume AAA --fy FY25" in text
    holds.hold_classify(conn, "BBB", "FY26", "needs_owner", "unclear")
    text = report.read_text(encoding="utf-8")
    assert "## 4. Classify" in text and "set-sectors BBB" in text
    holds.skip(conn, "AAA", "FY25", "not needed")
    text = report.read_text(encoding="utf-8")
    assert "### AAA FY25" not in text and "Recently closed" in text and "not needed" in text


def test_damaged_at_nse_message(conn, cfg, tmp_path):
    good = make_indofarm_pdf(tmp_path / "ok.pdf").read_bytes()
    broken = good[:200] + b"\x00" * 50                      # complete transfer, broken PDF
    nse = FakeNSE([FakeResponse(200, broken)] * 3, [])
    with pytest.raises(download.DownloadFailed, match="NSE's file is damaged"):
        download.download_verified(nse, "u", tmp_path / "x.pdf", sleep=lambda s: None,
                                   log=lambda m: None)


def test_hold_is_created_during_the_run(conn, cfg):
    """The first stock's hold exists (and is in holds_report.md) before the next stock is
    fetched, so it can be fixed from a second terminal."""
    two_companies(cfg)
    add_company(conn, "AAA")
    add_company(conn, "BBB")
    seen = []

    class Watching(FakeSession):
        def get(self, url, **kw):
            if "BBB" in str(kw.get("params", {})):
                seen.append(holds.has_open_hold(conn, "AAA"))
                seen.append("AAA" in cfg.paths.holds_report.read_text(encoding="utf-8"))
            return super().get(url, **kw)
    nse = FakeNSE([], [])
    nse.s = Watching([], [], [FakeResponse(503)] * 3)
    download.fetch_reports(conn, None, nse=nse, sleep=lambda s: None, log=lambda m: None)
    assert seen[:2] == [True, True]


def test_sync_keeps_fixed_rows(conn, cfg):
    """A year fixed by the owner while the fetch ran is not reset by the manifest's error."""
    cid = add_company(conn, "AAA")
    db.set_stage(conn, cid, "FY25", "extracted", "18 pages")
    (cfg.paths.data / "manifest.csv").write_text(
        "symbol,company,fy,status,url,path,size_mb,broadcast,checked_at,error\n"
        "AAA,Aaa,FY25,error,u,,,,now,damaged\n", encoding="utf-8")
    pipeline.sync_manifest(conn)
    row = db.get_stage(conn, cid, "FY25")
    assert row["stage"] == "extracted" and row["message"] == "18 pages"


# ------------------------------------------------------------------ files added by hand
def back_date(conn, table_sql, seconds=120):
    old = (__import__("datetime").datetime.now() -
           __import__("datetime").timedelta(seconds=seconds)).isoformat(sep=" ",
                                                                         timespec="seconds")
    conn.execute(table_sql, (old,))
    conn.commit()


def targets(conn):
    return [(s, f, w) for s, f, w in holds.extract_targets(conn)]


def test_extract_picks_up_file_for_download_hold(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    holds.hold_download(conn, "INDOFARM", "FY25", None, "NSE's file is damaged: no pages")
    assert targets(conn) == []                       # nothing placed yet
    make_report(report_path(cfg, fy="FY25"), year="2024-25")
    assert targets(conn) == [("INDOFARM", "FY25", "resume")]
    assert holds.extract_one(conn, "INDOFARM", "FY25", "resume") == "extracted"
    assert stage(conn, cid, "FY25") == "extracted" and hold_row(conn, fy="FY25")["status"] == \
        "resolved"
    assert targets(conn) == []                       # done once, not again


def test_extract_picks_up_file_when_not_on_nse(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    db.set_stage(conn, cid, "FY26", "not_filed", "No annual report on NSE for this year")
    make_report(report_path(cfg))
    assert targets(conn) == [("INDOFARM", "FY26", "added")]
    assert holds.extract_one(conn, "INDOFARM", "FY26", "added") == "extracted"
    assert "by hand" in db.get_stage(conn, cid, "FY26")["message"] or \
        stage(conn, cid) == "extracted"


def test_extract_picks_up_replaced_file(conn, cfg):
    import os
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg))
    db.set_stage(conn, cid, "FY26", "downloaded")
    assert targets(conn) == [("INDOFARM", "FY26", "downloaded")]
    holds.extract_one(conn, "INDOFARM", "FY26")
    assert targets(conn) == []                       # extracted file is not redone
    pages = cfg.paths.data / "INDOFARM" / "pages_FY26.txt"
    old = pages.stat().st_mtime - 120
    os.utime(pages, (old, old))                      # owner puts a newer PDF afterwards
    assert targets(conn) == [("INDOFARM", "FY26", "replaced")]
    assert holds.extract_one(conn, "INDOFARM", "FY26", "replaced") == "extracted"
    assert targets(conn) == []


def test_extract_does_not_repeat_failed_file(conn, cfg):
    """A validate hold with the same file is left alone; a newer file resumes it."""
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), pages=20)
    db.set_stage(conn, cid, "FY26", "downloaded")
    holds.extract_one(conn, "INDOFARM", "FY26")
    assert stage(conn, cid) == "on_hold" and targets(conn) == []
    back_date(conn, "UPDATE holds SET created_at = ?")
    make_report(report_path(cfg))                    # the owner's better file
    assert targets(conn) == [("INDOFARM", "FY26", "resume")]
    assert holds.extract_one(conn, "INDOFARM", "FY26", "resume") == "extracted"
    assert hold_row(conn)["status"] == "resolved"


def test_fetch_events_for_the_web_ui(conn, cfg, equity_list):
    """on_event reports each outcome as it happens (failed -> held), should_stop ends the run."""
    add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    nse = FakeNSE([FakeResponse(500)] * 10, REPORT_ROW)
    events = []
    download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=lambda s: None, log=lambda m: None,
                           on_event=events.append)
    kinds = [(e["type"], e.get("fy")) for e in events]
    assert kinds == [("company", None), ("on_hold", "FY25"), ("failed", "FY26")] or \
        kinds == [("company", None), ("failed", "FY26"), ("on_hold", "FY25")]
    failed = next(e for e in events if e["type"] == "failed")
    assert failed["symbol"] == "INDOFARM" and failed["step"] == "report file"
    assert hold_row(conn)["reason"] == "download_failed"   # the hold exists when the event fires

    conn.execute("DELETE FROM holds")
    conn.commit()
    events.clear()
    r = download.fetch_reports(conn, {"INDOFARM"}, nse=FakeNSE([], REPORT_ROW), recheck=True,
                               sleep=lambda s: None, log=lambda m: None, on_event=events.append,
                               should_stop=lambda: True)
    assert r.stopped and [e["type"] for e in events] == ["stopped"]


# ------------------------------------------------------------------ unfinished downloads
def test_unfinished_download_goes_on_hold(conn, cfg):
    """A year left at 'pending' after a try started (run stopped, crashed, or ended at its
    limit) gets a download_interrupted hold, which the next fetch tries again."""
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    db.set_stage(conn, cid, "FY26", "pending", "Trying Screener (not on NSE)")
    add_company(conn, "NEWCO")   # never tried: no row, nothing to hold
    assert holds.hold_stuck(conn, min_age_minutes=10) == []      # may still be running
    assert holds.hold_stuck(conn, {"OTHER"}) == []               # not in the checked set
    assert holds.hold_stuck(conn) == ["INDOFARM FY26"]
    h = hold_row(conn)
    assert h["reason"] == holds.STUCK and h["step"] == "download"
    assert "Trying Screener" in h["detail"] and "Retry" in h["action_needed"]
    assert stage(conn, cid) == "on_hold"
    assert not holds.blocks_fetch(conn, "INDOFARM", "FY26")      # retried automatically
    assert holds.hold_stuck(conn) == []                          # no second hold
    assert holds.release_stuck(conn, [("INDOFARM", "FY26")]) == ["INDOFARM FY26"]
    assert hold_row(conn)["status"] == "resolved" and stage(conn, cid) == "pending"


def test_unfinished_download_skips_file_on_disk(conn, cfg):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    db.set_stage(conn, cid, "FY26", "pending", "Retrying download (web UI)")
    make_report(report_path(cfg))
    assert holds.hold_stuck(conn) == []


def test_stopped_fetch_holds_reset_years_and_next_fetch_retries(conn, cfg, equity_list):
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    db.set_stage(conn, cid, "FY26", "pending", "Trying Screener (not on NSE)")
    nse = FakeNSE([FakeResponse(500)] * 10, REPORT_ROW)
    download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=lambda s: None,
                           log=lambda m: None, should_stop=lambda: True)
    assert nse.s.calls == 0
    assert hold_row(conn)["reason"] == holds.STUCK          # visible, not lost at 'pending'
    download.fetch_reports(conn, {"INDOFARM"}, nse=nse, sleep=lambda s: None, log=lambda m: None)
    assert nse.s.calls == 3                                  # the next fetch tried it again
    reasons = [r["reason"] for r in conn.execute(
        "SELECT reason FROM holds WHERE fy = 'FY26' ORDER BY id")]
    assert reasons == [holds.STUCK, "download_failed"]
    assert hold_row(conn)["status"] == "waiting_owner"


def test_excluded_symbol_is_never_loaded_or_fetched(conn, cfg):
    """config exclude_symbols (e.g. suspended by NSE): init-db skips it, fetch never tries it."""
    from stocksectors import companies
    cfg.exclude_symbols = ["BBB"]
    two_companies(cfg)
    counts = companies.load_companies(conn, cfg.paths.equity_list)
    assert counts["inserted"] == 1 and counts["skipped"] == 1
    assert db.company_by_symbol(conn, "BBB") is None
    nse = FakeNSE([], [], api_responses=[FakeResponse(503)] * 3)
    logs = []
    download.fetch_reports(conn, {"BBB"}, nse=nse, sleep=lambda s: None, log=logs.append)
    assert nse.s.api_calls == 0 and any("exclude_symbols" in m and "BBB" in m for m in logs)
    assert conn.execute("SELECT COUNT(*) FROM holds WHERE symbol = 'BBB'").fetchone()[0] == 0


def test_imported_year_without_pages_file_is_left_alone(conn, cfg):
    """A year imported from the owner's own data (set-sectors) has no pages_<FY>.txt;
    a bulk extract must not re-check its report and put it back on hold."""
    cid = add_company(conn, "INDOFARM", "Indo Farm Equipment Limited")
    make_report(report_path(cfg), pages=20)        # would fail pages_too_few
    db.set_stage(conn, cid, "FY26", "imported")
    assert holds.check_and_extract(conn, "INDOFARM", "FY26") == "imported"
    assert conn.execute("SELECT COUNT(*) FROM holds").fetchone()[0] == 0
    assert db.get_stage(conn, cid, "FY26")["stage"] == "imported"
