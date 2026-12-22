"""
Find annual reports through screener.in and download them.

Stand-alone: needs `requests` and the shared file check in src/stocksectors/filecheck.py.
`cli.py fetch` also uses this file as its automatic fallback when NSE fails. Meant as a pass after the NSE run (and BSE, if used):

    python fetch_annual_reports.py        # your NSE script  -> data/manifest.csv
    python screener_reports.py            # Screener for every report NSE (or BSE) did not deliver

Why it works: a Screener company page (https://www.screener.in/company/<SYMBOL>/) lists
"Annual Report 2026", "Annual Report 2025", ... under Documents, in plain HTML, without
logging in. The links point to the exchanges' own PDF files (checked Dec 2026):
    RELIANCE  Annual Report 2026 -> https://www.bseindia.com/xml-data/corpfiling/AttachHis/<id>.pdf
    ZTECH     Annual Report 2026 -> https://archives.nseindia.com/annual_reports/SME_AR_..._2025_2026_....pdf
"Annual Report 2026" is the report for the year ending in 2026 = FY2025-26.

Be polite: Screener allows company pages in robots.txt and its terms allow personal,
non-commercial use. This script reads one page per company, waits --delay seconds
(default 4) between pages, and never retries a company automatically after a failure.

Every download is checked before it is kept: size equals Content-Length, starts with
%PDF- (or PK for a ZIP), a PDF has %%EOF in its last 64 KB, a ZIP passes testzip and its
PDFs pass the same checks. An HTML page or a cut-off file is a failure.

Files go where the NSE script puts them: data/<SYMBOL>/annual_report_<FY>.pdf.
Results: data/manifest_screener.csv, status:
    downloaded   saved and checked (source = screener, or manual for a file you placed)
    not_found    Screener has no page for the company, or no report for that year
    failed       page or download failed after 3 tries; column action says what to do
Options: --symbols A B, --all (ignore other manifests), --recheck, --limit N, --delay S.
"""
from __future__ import annotations

import argparse
import csv
import random
import re
import sys
import time
import zipfile
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin

import requests

_SRC = Path(__file__).resolve().parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
from stocksectors.filecheck import report_file_problem  # noqa: E402  (shared with NSE)

SCREENER = "https://www.screener.in"
YEARS = {"2026": "FY26", "2025": "FY25"}
FIELDS = ["symbol", "company", "fy", "status", "source", "page", "url", "path", "size_mb",
          "checked_at", "error", "action"]
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


class DownloadError(RuntimeError):
    """A file could not be downloaded completely (message says why)."""


# ---------------------------------------------------------------- file checks
def verify_file(path: Path, expected_bytes: int | None = None) -> str | None:
    """None if the file looks complete, else the reason it does not.

    The same check as the NSE download (stocksectors.filecheck.report_file_problem): not
    empty; size equals Content-Length when known; starts with %PDF- or PK; a PDF has
    %%EOF in its last 64 KB and opens; a ZIP passes testzip(), holds at least one PDF and
    every PDF inside passes the same checks.
    """
    return report_file_problem(path, expected_bytes)


def unzip_pdfs(zip_path: Path, folder: Path, fy: str) -> list[Path]:
    out = []
    with zipfile.ZipFile(zip_path) as z:
        if z.testzip():
            raise DownloadError("zip is damaged")
        pdfs = [n for n in z.namelist() if n.lower().endswith(".pdf")]
        if not pdfs:
            raise DownloadError("zip has no PDF inside")
        for i, name in enumerate(pdfs, 1):
            target = folder / (f"annual_report_{fy}.pdf" if len(pdfs) == 1 else f"annual_report_{fy}_part{i}.pdf")
            target.write_bytes(z.read(name))
            problem = verify_file(target)
            if problem:
                raise DownloadError(f"{name} inside zip: {problem}")
            out.append(target)
    return out


def existing_report(folder: Path, fy: str) -> Path | None:
    for p in (folder / f"annual_report_{fy}.pdf", folder / f"annual_report_{fy}_part1.pdf"):
        if p.exists() and verify_file(p) is None:
            return p
    return None


# ---------------------------------------------------------------- page parsing
class _AnnualReportLinks(HTMLParser):
    """Collects (text, href) of links between the 'Annual reports' heading and the next heading."""

    def __init__(self):
        super().__init__()
        self.inside = False          # after the "Annual reports" heading
        self.heading = None          # tag of the heading being read
        self.heading_text = ""
        self.href = None
        self.text = ""
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3", "h4"):
            if self.inside and self.links:
                self.inside = False                  # next section starts
            self.heading, self.heading_text = tag, ""
        elif tag == "a" and self.inside:
            self.href, self.text = dict(attrs).get("href"), ""

    def handle_endtag(self, tag):
        if tag == self.heading:
            if re.search(r"annual\s+reports?", self.heading_text, re.I):
                self.inside = True
            self.heading = None
        elif tag == "a" and self.href is not None:
            self.links.append((" ".join(self.text.split()), self.href))
            self.href = None

    def handle_data(self, data):
        if self.heading:
            self.heading_text += data
        if self.href is not None:
            self.text += data


def annual_report_links(html: str, base: str = SCREENER) -> dict[str, str]:
    """{'FY26': url, 'FY25': url} from a Screener company page."""
    p = _AnnualReportLinks()
    p.feed(html)
    out = {}
    for text, href in p.links:
        m = re.search(r"(?:annual\s+report|financial\s+year)\D{0,15}(20\d\d)", text, re.I)
        fy = YEARS.get(m.group(1)) if m else None
        if fy and href and fy not in out:              # first listed = most recent filing
            out[fy] = urljoin(base, href)
    return out


# ---------------------------------------------------------------- client
class Screener:
    def __init__(self, delay: float = 4, base: str = SCREENER, backoff: float = 15):
        self.delay, self.base, self.backoff = delay, base.rstrip("/"), backoff
        self.s = requests.Session()
        self.s.headers.update(HEADERS)

    def _pause(self):
        time.sleep(self.delay + random.uniform(0, self.delay / 2))

    def company_page(self, symbol: str) -> str | None:
        """HTML of the company page, None if Screener has no such company."""
        return self.page(f"/company/{symbol}/")

    def page(self, path: str) -> str | None:
        """HTML of a Screener page (path like /company/TCS/consolidated/), None on 404."""
        last = None
        for attempt in range(1, 4):
            self._pause()
            try:
                r = self.s.get(f"{self.base}{path}", timeout=60)
                if r.status_code == 404:
                    return None
                if r.status_code == 200 and "<html" in r.text[:2000].lower():
                    return r.text
                last = f"HTTP {r.status_code}"
                if r.status_code == 429:
                    last = "Screener asked us to slow down (HTTP 429)"
            except requests.RequestException as e:
                last = f"network error: {e.__class__.__name__}"
            time.sleep(self.backoff * attempt)
        raise RuntimeError(f"Screener page: {last} (after 3 tries)")

    def download(self, url: str, dest: Path, tries: int = 3) -> int:
        tmp = dest.with_suffix(dest.suffix + ".part")
        host = re.match(r"https?://[^/]+", url).group(0)
        last = "unknown error"
        for attempt in range(1, tries + 1):
            self._pause()
            try:
                with self.s.get(url, stream=True, timeout=180, headers={"Referer": host + "/"}) as r:
                    if r.status_code == 404:
                        raise DownloadError("file not found on server (HTTP 404)")
                    if r.status_code >= 400:
                        last = f"HTTP {r.status_code}"
                    else:
                        expected = int(r.headers.get("Content-Length") or 0) or None
                        with open(tmp, "wb") as f:
                            for chunk in r.iter_content(1 << 16):
                                f.write(chunk)
                        problem = verify_file(tmp, expected)
                        if problem is None:
                            tmp.replace(dest)
                            return dest.stat().st_size
                        last = problem
            except DownloadError:
                tmp.unlink(missing_ok=True)
                raise
            except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError):
                last = "download cut off before the end"
            except requests.RequestException as e:
                last = f"network error: {e.__class__.__name__}"
            tmp.unlink(missing_ok=True)
            time.sleep(self.backoff / 2 * attempt)
        raise DownloadError(f"{last} (after {tries} tries)")


# ---------------------------------------------------------------- manifests
def read_csv(path: Path) -> dict:
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {(r["symbol"], r["fy"]): r for r in csv.DictReader(f)}


def write_csv(path: Path, rows: dict):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, restval="", extrasaction="ignore")
        w.writeheader()
        for key in sorted(rows):
            w.writerow(rows[key])
    tmp.replace(path)


def read_equity_list(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{k.strip(): (v or "").strip() for k, v in row.items()} for row in csv.DictReader(f)]


# ---------------------------------------------------------------- run
def run(args) -> int:
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    others = [read_csv(out_dir / "manifest.csv"), read_csv(out_dir / "manifest_bse.csv")]
    mine_path = out_dir / "manifest_screener.csv"
    mine = read_csv(mine_path)

    companies = read_equity_list(args.equity_list)
    if args.symbols:
        wanted = {s.upper() for s in args.symbols}
        companies = [c for c in companies if c["SYMBOL"] in wanted]

    jobs = []
    for c in companies:
        sym, todo = c["SYMBOL"], []
        for fy in YEARS.values():
            if not args.all and any(m.get((sym, fy), {}).get("status") == "downloaded" for m in others):
                continue                                          # NSE or BSE already has it
            done = mine.get((sym, fy), {}).get("status")
            if done and not (args.recheck or args.symbols):
                continue                                          # done, not found, or waiting for the owner
            todo.append(fy)
        if todo:
            jobs.append((c, todo))
    if args.limit:
        jobs = jobs[: args.limit]
    print(f"{len(jobs)} companies to look up on Screener"
          + ("" if args.all else " (only reports not downloaded yet)"))
    if not jobs:
        return 0

    sc = Screener(delay=args.delay, base=args.base, backoff=args.backoff)
    for n, (c, todo) in enumerate(jobs, 1):
        sym = c["SYMBOL"]
        folder = out_dir / sym
        page = f"{SCREENER}/company/{sym}/"
        now = datetime.now().isoformat(timespec="seconds")
        print(f"[{n}/{len(jobs)}] {sym}")
        rows = {fy: {"symbol": sym, "company": c.get("NAME OF COMPANY", ""), "fy": fy, "page": page,
                     "checked_at": now} for fy in todo}
        left = list(todo)
        if not args.recheck:
            for fy in list(left):
                p = existing_report(folder, fy)
                if p:
                    rows[fy].update(status="downloaded", source="manual", path=str(p),
                                    size_mb=round(p.stat().st_size / 1e6, 2))
                    print(f"    {fy}: valid file already on disk {p}")
                    left.remove(fy)

        links, err = {}, None
        if left:
            try:
                html = sc.company_page(sym)
                if html is None:
                    err = "not_found:Screener has no page for this symbol"
                else:
                    links = annual_report_links(html, args.base)
            except Exception as e:
                err = str(e)
        for fy in left:
            row = rows[fy]
            target = folder / f"annual_report_{fy}.pdf"
            if err and err.startswith("not_found:"):
                row.update(status="not_found", error=err.split(":", 1)[1])
                print(f"    {fy}: {row['error']}")
                continue
            if not err and fy not in links:
                row.update(status="not_found", error=f"no 'Annual Report 20{fy[2:]}' link on the page")
                print(f"    {fy}: {row['error']}")
                continue
            if not err:
                url = links[fy]
                ext = Path(url.split("?")[0]).suffix.lower()
                ext = ext if ext in (".pdf", ".zip") else ".pdf"
                row["url"] = url
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    dest = folder / f"annual_report_{fy}{ext}"
                    size = sc.download(url, dest)
                    path = unzip_pdfs(dest, folder, fy)[0] if ext == ".zip" else dest
                    row.update(status="downloaded", source="screener", path=str(path),
                               size_mb=round(size / 1e6, 2))
                    print(f"    {fy}: {size / 1e6:.1f} MB -> {path}")
                    continue
                except Exception as e:
                    err_fy = str(e)
            else:
                err_fy = err
            row.update(status="failed", error=err_fy[:300],
                       action=(f"Download the {fy} annual report of {sym} yourself"
                               + (f" ({row['url']})" if row.get("url") else f" (see {page})")
                               + f", save it as {target}, then run: python screener_reports.py --symbols {sym}"))
            print(f"    {fy}: FAILED - {row['error']}")
        for fy, row in rows.items():
            mine[(sym, fy)] = row
        write_csv(mine_path, mine)

    counts = {}
    for r in mine.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("Screener done:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    failed = [r for r in mine.values() if r["status"] == "failed"]
    if failed:
        print(f"\n{len(failed)} report(s) need you (also in {mine_path}, column action):")
        for r in failed[:50]:
            print(f"  {r['symbol']} {r['fy']}: {r['error'][:120]}\n      -> {r['action']}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--equity-list", default="EQUITY_L.csv")
    p.add_argument("--out", default="data")
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--all", action="store_true", help="look up every company, not only missing reports")
    p.add_argument("--limit", type=int)
    p.add_argument("--delay", type=float, default=4, help="seconds between requests (be polite)")
    p.add_argument("--recheck", action="store_true", help="look up again even if done before")
    p.add_argument("--base", default=SCREENER, help=argparse.SUPPRESS)
    p.add_argument("--backoff", type=float, default=15, help=argparse.SUPPRESS)
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
