"""
Download NSE annual reports for FY2025-26 and FY2024-25.

Reads the NSE equity list (EQUITY_L.csv), asks NSE's annual-reports API
for each symbol, and saves the reports to data/<SYMBOL>/.

Usage (run on your own computer - NSE must be reachable):
    pip install requests
    python fetch_annual_reports.py                      # all companies
    python fetch_annual_reports.py --symbols INDOFARM RELIANCE
    python fetch_annual_reports.py --limit 20           # first 20 symbols, for a test
    python fetch_annual_reports.py --series EQ          # only EQ series

It is safe to stop and re-run: finished downloads are skipped, and every
result is recorded in data/manifest.csv.

What the API returns (checked on nseindia.in, Dec 2026):
    GET /api/annual-reports?index=equities&symbol=INDOFARM
    {"data":[{"companyName":..., "fromYr":"2025", "toYr":"2026",
              "submission_type":"New", "broadcast_dttm":"28-AUG-2026 19:59:57",
              "fileName":"https://nsearchives.nseindia.in/annual_reports/AR_..._.pdf",
              "attFileSize":"9.83 MB"}, ...]}
    - older years are sometimes .zip instead of .pdf
    - attFileSize and broadcast_dttm can be blank or "-"
"""
import argparse
import csv
import random
import sys
import time
import zipfile
from datetime import datetime
from pathlib import Path

import requests

TARGET_YEARS = {("2025", "2026"): "FY26", ("2024", "2025"): "FY25"}
START_URL = "https://www.nseindia.com"          # redirects to the current NSE domain
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}
MANIFEST_FIELDS = ["symbol", "company", "fy", "status", "url", "path",
                   "size_mb", "broadcast", "checked_at", "error"]


# ---------------------------------------------------------------- NSE session
class NSE:
    """Keeps cookies and the current NSE base URL; refreshes them when blocked."""

    def __init__(self, delay=1.5, start_url=START_URL):
        self.delay = delay
        self.start_url = start_url
        self.base = None
        self.s = None
        self.refresh()

    def refresh(self):
        self.s = requests.Session()
        self.s.headers.update(HEADERS)
        r = self.s.get(self.start_url, timeout=30, allow_redirects=True)
        r.raise_for_status()
        self.base = r.url.split("/", 3)[:3]
        self.base = "/".join(self.base)                    # e.g. https://www.nseindia.in
        # the annual reports page sets the cookies the API needs
        self.s.get(f"{self.base}/companies-listing/corporate-filings-annual-reports",
                   timeout=30)
        print(f"[session] connected to {self.base}")

    def _pause(self):
        time.sleep(self.delay + random.uniform(0, self.delay / 2))

    def annual_reports(self, symbol):
        url = f"{self.base}/api/annual-reports"
        params = {"index": "equities", "symbol": symbol}
        headers = {"Referer": f"{self.base}/companies-listing/corporate-filings-annual-reports"}
        for attempt in range(4):
            self._pause()
            r = self.s.get(url, params=params, headers=headers, timeout=30)
            if r.status_code == 200:
                try:
                    return r.json().get("data", [])
                except ValueError:
                    pass                                   # HTML error page; treat as blocked
            if r.status_code in (401, 403, 429) or r.status_code == 200:
                wait = 10 * (attempt + 1)
                print(f"  [blocked {r.status_code}] waiting {wait}s and refreshing session")
                time.sleep(wait)
                self.refresh()
                continue
            r.raise_for_status()
        raise RuntimeError("API kept refusing requests")

    def download(self, url, dest):
        tmp = dest.with_suffix(dest.suffix + ".part")
        last = "blocked by NSE"
        for attempt in range(3):
            self._pause()
            try:
                with self.s.get(url, stream=True, timeout=120,
                                headers={"Referer": self.base + "/"}) as r:
                    if r.status_code in (401, 403, 429):
                        time.sleep(10 * (attempt + 1))
                        self.refresh()
                        continue
                    r.raise_for_status()
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_content(1 << 16):
                            f.write(chunk)
                tmp.replace(dest)
                return dest.stat().st_size
            except requests.RequestException as e:
                last = e
                time.sleep(5 * (attempt + 1))
        raise RuntimeError(f"download failed: {last}")


# ---------------------------------------------------------------- helpers
def read_equity_list(path, series=None):
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [{k.strip(): (v or "").strip() for k, v in row.items()}
                for row in csv.DictReader(f)]
    if series:
        rows = [r for r in rows if r["SERIES"] in series]
    return rows


def parse_dt(text):
    try:
        return datetime.strptime(text, "%d-%b-%Y %H:%M:%S")
    except (TypeError, ValueError):
        return datetime.min


def pick_reports(rows):
    """One report per target year; if a year was filed more than once, keep the latest."""
    best = {}
    for r in rows:
        fy = TARGET_YEARS.get((str(r.get("fromYr")), str(r.get("toYr"))))
        if not fy or not r.get("fileName"):
            continue
        if fy not in best or parse_dt(r.get("broadcast_dttm")) > parse_dt(best[fy].get("broadcast_dttm")):
            best[fy] = r
    return best


def unzip_pdfs(zip_path, folder, fy):
    """Extract PDFs from a zip; returns the extracted paths."""
    out = []
    with zipfile.ZipFile(zip_path) as z:
        pdfs = [n for n in z.namelist() if n.lower().endswith(".pdf")]
        for i, name in enumerate(pdfs, 1):
            target = folder / (f"annual_report_{fy}.pdf" if len(pdfs) == 1
                               else f"annual_report_{fy}_part{i}.pdf")
            target.write_bytes(z.read(name))
            out.append(target)
    return out


def load_manifest(path):
    done = {}
    if path.exists():
        with open(path, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                done[(r["symbol"], r["fy"])] = r
    return done


def save_manifest(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MANIFEST_FIELDS)
        w.writeheader()
        for key in sorted(rows):
            w.writerow(rows[key])


# ---------------------------------------------------------------- main
def run(args):
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.csv"
    manifest = load_manifest(manifest_path)

    companies = read_equity_list(args.equity_list, args.series)
    if args.symbols:
        wanted = {s.upper() for s in args.symbols}
        companies = [c for c in companies if c["SYMBOL"] in wanted]
    if args.limit:
        companies = companies[: args.limit]
    print(f"{len(companies)} companies to check, years: {', '.join(TARGET_YEARS.values())}")

    nse = NSE(delay=args.delay, start_url=args.start_url)
    for i, c in enumerate(companies, 1):
        sym = c["SYMBOL"]
        if all(manifest.get((sym, fy), {}).get("status") in ("downloaded", "not_filed")
               and not args.recheck for fy in TARGET_YEARS.values()):
            continue
        print(f"[{i}/{len(companies)}] {sym}")
        now = datetime.now().isoformat(timespec="seconds")
        try:
            reports = pick_reports(nse.annual_reports(sym))
        except Exception as e:
            for fy in TARGET_YEARS.values():
                manifest[(sym, fy)] = {"symbol": sym, "company": c["NAME OF COMPANY"], "fy": fy,
                                       "status": "error", "checked_at": now, "error": str(e)[:200]}
            save_manifest(manifest_path, manifest)
            continue

        folder = out_dir / sym
        for fy in TARGET_YEARS.values():
            row = {"symbol": sym, "company": c["NAME OF COMPANY"], "fy": fy, "checked_at": now}
            rep = reports.get(fy)
            if not rep:
                row["status"] = "not_filed"
                manifest[(sym, fy)] = row
                print(f"    {fy}: not on NSE")
                continue
            url = rep["fileName"]
            ext = Path(url.split("?")[0]).suffix.lower() or ".pdf"
            dest = folder / f"annual_report_{fy}{ext}"
            row.update(url=url, broadcast=rep.get("broadcast_dttm", ""))
            try:
                folder.mkdir(parents=True, exist_ok=True)
                if dest.exists() and dest.stat().st_size > 0 and not args.recheck:
                    size = dest.stat().st_size
                else:
                    size = nse.download(url, dest)
                path = dest
                if ext == ".zip":
                    pdfs = unzip_pdfs(dest, folder, fy)
                    path = pdfs[0] if pdfs else dest
                row.update(status="downloaded", path=str(path), size_mb=round(size / 1e6, 2))
                print(f"    {fy}: {round(size / 1e6, 1)} MB -> {path}")
            except Exception as e:
                row.update(status="error", error=str(e)[:200])
                print(f"    {fy}: ERROR {e}")
            manifest[(sym, fy)] = row
        save_manifest(manifest_path, manifest)

    counts = {}
    for r in manifest.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    print("done:", ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--equity-list", default="EQUITY_L.csv")
    p.add_argument("--out", default="data")
    p.add_argument("--symbols", nargs="*")
    p.add_argument("--series", nargs="*", help="e.g. EQ BE (default: all)")
    p.add_argument("--limit", type=int)
    p.add_argument("--delay", type=float, default=1.5, help="seconds between requests")
    p.add_argument("--start-url", default=START_URL, help=argparse.SUPPRESS)
    p.add_argument("--recheck", action="store_true", help="re-query and re-download everything")
    run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
