# Stock sector classifier

A local Python app that downloads NSE annual reports, finds each company's businesses,
files them into a growing sector tree with revenue shares, and lets you approve new tree
nodes in a browser UI. Everything is local: one SQLite file (`db/sectors.db`) and files
under `data/`. No cloud services, no API keys.

## Setup (once)

```
pip install -r requirements.txt
python cli.py init-db          # creates db/sectors.db and loads 2,651 companies from EQUITY_L.csv
```

Python 3.11+ on Windows, macOS or Linux.

## Example session

```
python cli.py init-db
python cli.py run --symbols INDOFARM     # fetch -> extract -> queue
# in VS Code, tell Claude: "Process the queue"
python cli.py import --all
python cli.py ui                         # opens http://localhost:3000
```

The AI step is done by you asking Claude in VS Code. Claude follows `CLAUDE.md`, reads
`data/<SYMBOL>/pages_<FY>.txt` and `taxonomy.json`, and writes
`data/<SYMBOL>/businesses_<FY>.json` (format: `schemas/businesses.schema.json`).
The code never calls an LLM API.

## Commands

| Command | Does |
| --- | --- |
| `python cli.py init-db` | Create the database and the Unclassified node; load EQUITY_L.csv (upsert by ISIN) |
| `python cli.py fetch [--symbols A B] [--series EQ] [--limit N] [--recheck]` | Download reports from NSE, falling back to Screener (`screener_reports.py`) when NSE fails; both failed = on hold, next company (never asks). Same file checks and 3 tries on each, then sync `data/manifest.csv` into the pipeline. `--limit N` = the next N companies not yet fetched (reports already downloaded, uploaded or in the database are skipped) |
| `python cli.py extract [--force]` | Check each downloaded PDF (V1-V6), then write `pages_<FY>.txt` |
| `python cli.py export-taxonomy` | Write `taxonomy.json` |
| `python cli.py queue [--limit 10]` | Export the taxonomy, add the next extracted symbol-years to `queue.txt` |
| `python cli.py import [--all \| --symbols ...] [--replace-manual]` | Import every `businesses_<FY>.json` newer than its last import |
| `python cli.py proposals` | List pending proposals |
| `python cli.py approve ID` / `reject ID` / `rename ID "Name"` / `merge ID NODE_ID` | Decide a proposal |
| `python cli.py status` | Count per stage, pending proposals, last errors |
| `python cli.py run --symbols INDOFARM` | fetch -> extract -> queue, then print the VS Code instruction |
| `python cli.py cleanup [--symbols A B] [--dry-run]` | Delete report PDFs that are safely imported |
| `python cli.py report [--fy FY26] [--out file.xlsx] [--csv]` | Sector report: Companies and Businesses sheets with sector, sub-sector, category, revenue and share |
| `python cli.py needs-input` / `attach-report SYM FY FILE.pdf` | List reports that need you; add a PDF by hand |
| `python cli.py holds [--status blocked]` | Company-years stopped by a failure, with the action needed |
| `python cli.py resume SYM --fy FY [--force]` | Run a held company-year again from the failed step (`--force`: continue past the failed check) |
| `python cli.py skip SYM --fy FY` | Close a hold and leave that company-year out |
| `python cli.py set-sectors SYM --fy FY --file F.json` | Your own classification for a held company-year (new sectors created without approval) |
| `python cli.py ui [--build] [--port 3000] [--streamlit]` | Web UI (React + Express + FastAPI); `--streamlit` = old UI |

Most commands also accept `--symbols`, `--limit` and `--fy FY26`. All are safe to re-run.

## How the pipeline works

1. **fetch**: downloads FY26 and FY25 reports to `data/<SYMBOL>/annual_report_<FY>.pdf`.
2. **extract**: scores every page for segment and business keywords and keeps the best
   10-25 pages (under 15,000 tokens) in `pages_<FY>.txt`. Table rows are kept on one line
   with cells separated by ` | `. Scanned PDFs are marked `needs_ocr` (OCR is out of scope).
3. **queue + AI step**: Claude classifies each business into the tree, or proposes new nodes.
4. **import**: validates the JSON, reuses matching nodes, aliases and pending proposals,
   creates proposals for the rest, computes revenue shares and roles (Primary >= 40% or
   largest, Secondary 10-40%, Minor < 10%), and records revenue for growth. Revenue is kept
   only when its page is one of the extracted pages. A link waiting for a proposal is parked
   on its nearest approved node (or Unclassified).
   Tree hygiene (config `taxonomy:`):
   - A business of any size gets its sector / sub-sector. Only a business no sector
     fits, and the "Others" rest, go to the company's **Other Businesses** bucket
     (shown on the stock page, never in the sector tree). If that bucket is
     `other_bucket_max_pct` (5%) of revenue or more, the company goes on hold.
   - No node is created for a business without a revenue figure: it uses an existing
     node or goes to Other Businesses.
   - A NEW node must list the closest existing nodes (`closest`, 3) and say why none fits
     (`why_not_closest`); the import is refused otherwise. New levels deeper than
     `max_depth` (3: Sector > Industry > Sub-industry) are refused.
   - Merged or removed nodes remember where they went (`merged_into`), so old
     businesses files still import. The tree page hides nodes with no revenue
     (tick "show empty" to see them).
   - `scripts/restructure_tree_2026_12.py` is the one-off clean-up of December 2026
     (database copy and old JSON files in `backups/restructure_<time>/`).
5. **approve**: in the UI's Approval queue or with the CLI. Approving a parent makes its
   children ready; links move down the tree as proposals are decided.
6. **cleanup**: once a year is imported, its PDF is deleted (config `cleanup.auto_after_import`).
   `pages_<FY>.txt` and `businesses_<FY>.json` are kept. Evidence links then open the NSE copy.

## UI (React + Express + FastAPI)

```
python cli.py ui            # http://localhost:3000  (first run: npm install + build)
python cli.py ui --build    # rebuild the React app after changing web/src
python cli.py ui --streamlit   # the old Streamlit UI (app.py), kept for now
```

Needs Node.js 18+. Three parts, one command:

| Part | Folder | Does |
| --- | --- | --- |
| React app | `web/` (Vite) | the pages; `npm run dev` in `web/` for hot reload on :5173 |
| Express | `server/index.js` | serves `web/dist`, proxies `/api` (uploads and live event streams), starts FastAPI |
| FastAPI | `api/main.py` | REST API over the same `stocksectors` functions as the CLI; background jobs in `api/jobs.py` |

There is no year switch: FY25 and FY26 are shown side by side everywhere (revenue of both
years, share of both years, growth). Year-specific files (report PDF, businesses JSON) have
one section per year on the stock page.

Pages: Dashboard (sector growth, pipeline per year), **Sector tree**, **All stocks**, Stock page,
**Holds & uploads**, Approval queue, Pipeline, **Downloads & jobs**, Watchlist.

- **Sector tree**: click a sector to open its sub-sectors, click a sub-sector to go deeper;
  at the last level its stocks open; click a stock for its page. Columns: companies,
  FY25 revenue, FY26 revenue, like-for-like growth. **Search** (press `/`) finds any sector
  or sub-sector by name or alias, filters the tree to the matches and jumps to one
  (arrow keys + Enter). `/tree?q=finance` links straight to a search.
- **All stocks**: every company in one list whatever its sector: search, sector filter,
  status chips (classified, not classified, on hold, watchlist, growing, shrinking),
  sortable columns, CSV.
- **Stock page**: status per year, open holds with their fix buttons, revenue and sector
  exposure for both years, one businesses table with both years (revenue, share, change),
  evidence links (open the PDF at the page), move a business, all files, history, notes.
- **Upload a PDF** (Holds & uploads, a failed stock in a live fetch, the stock page, or
  Pipeline › Needs your input): any file name is fine; it is saved as
  `data/<SYMBOL>/annual_report_<FY>.pdf` (the year is read from the PDF, e.g. "2025-26" or
  "31 March 2026", when not given). Every page is read before it is accepted, the old file is
  kept as `.bak`, pages are extracted at once and an open hold is resumed.
- **Create sectors and sub-sectors** (Sector tree): *+ New sector* at the top, or open a
  node and *Add an industry / sub-industry under it* (3 levels at most). Similar existing
  names are shown while you type, so you can reuse one instead of making a near-duplicate.
  CLI: `python cli.py add-node "Tractors" --parent <node id>`.
- **Edit businesses JSON** (stock page › Businesses JSON): table or raw JSON; *Validate* runs
  the importer's own checks (schema + tree paths); *Save & import* keeps the old file as
  `.json.bak` and imports (a classify hold is resumed).
- **Downloads & jobs**: fetch, extract and import run in the background and stream every
  result live. A failed stock shows the moment it fails, with an **Upload PDF** button next
  to it (the run goes on and the stock is on hold). A report NSE can't deliver is taken
  through Screener ("4.2 MB from Screener"); the run never stops to ask you.
  Jobs are recorded in the database: after a restart the list is still there, and a job that
  was running when the process stopped is shown as *interrupted* (start it again).

To try the UI with fictional demo data:

```
python scripts/seed_demo.py
# Windows (PowerShell):  $env:STOCKSECTORS_DB="db/demo.db"; python cli.py ui
# macOS/Linux:           STOCKSECTORS_DB=db/demo.db python cli.py ui
```

## Running OCR on Azure (optional)

`ocr.backend: local` (default) runs Tesseract on this machine. `ocr.backend: azure` sends
OCR pages to Ubuntu worker VMs through Blob Storage and Service Bus; everything else stays
on the main machine. `python cli.py ocr status|drain|retry-failed` shows and steers it.
Design, deployment, migration and runbooks: [docs/azure/](docs/azure/README.md);
infrastructure (Terraform): [infra/terraform/](infra/terraform/README.md).

## Settings

All settings live in `config.yaml` (page budget, share thresholds, alert threshold,
cleanup behaviour). `STOCKSECTORS_DB` overrides the database path.

## Tests

```
python -m pytest
```

All tests run offline against temporary databases; none call NSE.

## Holds: failures wait for you

The software never guesses past a failure. A company-year that fails a step stops there
(stage `on_hold`) and waits in `python cli.py holds` and the UI's **Approval queue ›
Holds** tab, with the reason and the exact action. Other companies keep running; set
`holds.pause_all: true` to stop the whole run at the first failure instead.

**`fetch` never waits for you: NSE first, then Screener, then a hold.** For each company and
year:

1. **NSE** (`fetch_annual_reports.py`'s session). NSE has failed when the report is not on
   NSE, the report list is blocked or errors after 3 tries, or the file fails 3 downloads
   or the file check below.
2. **Screener** (`screener_reports.py`): the public company page
   `https://www.screener.in/company/<SYMBOL>/` lists "Annual Report 2026 / 2025" with links
   to the exchanges' own PDFs (mostly BSE's file server). One page per company, 4 s between
   requests (`download.screener_delay`), up to 3 download tries. Results also go to
   `data/manifest_screener.csv`. If a page fails after its 3 tries (blocked or rate limited),
   Screener is skipped for the rest of that run. Screener's terms allow personal,
   non-commercial use: keep the delay and don't run fetches in parallel.
   (BSE's own report-list API is behind Akamai and refuses scripts with HTTP 403, so BSE is
   not used directly.)
3. **Both failed**: a hold is created at once (step `download`, `waiting_owner`, reason
   `download_failed`, or `not_filed_anywhere` when neither site lists the report; the
   detail says what NSE and Screener each returned) and the run goes on with the next
   company.

**Years from runs before Screener** (NSE said "not filed", or an open `not_on_nse` hold)
that Screener was never asked about are reopened by the next `fetch` and tried on
Screener. **Retry download** (web UI) also clears that year's row in `data/manifest.csv`,
so the year is really fetched again.

**One file check for both sources** (`src/stocksectors/filecheck.py`): the size equals
Content-Length; the file starts with `%PDF-` (or `PK` for a ZIP); a PDF has `%%EOF` in its
last 64 KB and opens; a ZIP passes `testzip()`, holds at least one PDF and each PDF inside
passes the same checks. An HTML page, an empty file or a cut-off file is never a report.
Turn Screener off with `download.screener_fallback: false` in `config.yaml`.

| Step | Holds when | Reason codes |
| --- | --- | --- |
| download | NSE failed (not filed, report list blocked after 3 tries, or the file failed 3 tries / the file check) and Screener failed too or has no report | `download_failed`, `not_filed_anywhere` |
| validate | the PDF is damaged or cut off; size differs from the download; under 60 pages (30 for SME) or under half the other year; company name or "2025-26" missing on the first pages; no P&L; under 70% of pages have text | `pdf_corrupt`, `pdf_incomplete`, `pages_too_few`, `wrong_report`, `no_financials`, `needs_ocr` |
| extract | the extractor fails, or `coverage_<FY>.json` says `needs_review` | `extract_failed`, `needs_review` |
| classify | the AI sets `needs_owner`; business revenues don't add up to the total (100 ± 5%); the importer refuses the file | `needs_owner`, `revenue_not_reconciled`, `import_rejected` |

What to do:

1. Download/validate/extract holds: save the report yourself at the path shown
   (`data/SYM/annual_report_FY.pdf`, or use `attach-report`), then
   `python cli.py resume SYM --fy FY`.
2. Classify holds: either fix `pages_<FY>.txt` and `resume` (the line goes back on
   `queue.txt` for the AI), or fix `businesses_<FY>.json` and `resume` (re-imported at
   once), or give the answer: `python cli.py set-sectors SYM --fy FY --file my.json` with
   `{"businesses": [{"business_name": "Cranes", "path": [{"level": 1, "name": "Capital Goods"}, ...]}]}`.
3. If it fails again after your replacement the hold becomes **blocked**: place another
   file and `resume`, or `resume --force`, or `skip`.

Reports are deleted (cleanup) only when both years are imported and no hold is open.

## When a report can't be downloaded (SOP)

Some company-years can't be finished automatically. `python cli.py needs-input` lists
them; the Pipeline page shows the same list under **Needs your input**.

| Problem | Meaning | What to do |
|---|---|---|
| Download damaged | NSE's file is cut off, so the PDF can't be read | 1. Retry once: `python cli.py fetch --symbols SYM --recheck`, then `python cli.py extract --symbols SYM --fy FY`. 2. Still damaged? Get the PDF yourself (below). |
| Download failed | Network error or NSE blocked the request | Run the same `fetch` again later; finished downloads are skipped. |
| Not on NSE | NSE has no annual report for that year | Get the PDF from the company website › Investors › Annual Reports. |
| Scanned PDF | The PDF is images only, with no text | Look for a text version (company website, BSE); OCR is not supported. |

**Adding the PDF yourself**

1. Download the annual report for the right year (FY26 = year ended 31 March 2026).
   Open it once to check it is complete.
2. Add it, either way:
   - UI: **Pipeline › Needs your input**: pick the company and year, upload the PDF, click
     **Save and extract**.
   - Terminal: `python cli.py attach-report SYM FY path\to\report.pdf`
     (several files = parts of one report, in order).
3. The file is checked page by page before it is accepted. A previous file for that year
   is kept as `*.bak`, not deleted. Then the pages are extracted.
4. Queue it for the AI step (`python cli.py queue --symbols SYM --fy FY`, or select it on
   the Pipeline page and click **Re-queue for AI**), then tell Claude "Process the queue".

## Downloading reports (fetch_annual_reports.py)

`cli.py fetch` reuses this script's NSE session, report picking and manifest (the file is
unchanged and can still run on its own), but downloads each file with checks and retries
and puts failures on hold.

- **Disk space**: annual reports are usually 3-15 MB each. 2,651 companies x 2 years is
  roughly 25-50 GB before cleanup. Start with `--series EQ` or `--limit`.
- **Time**: the script waits about 1.5-2 seconds between requests so NSE does not block it.
  A full run is about 3 requests per company, so expect 4-6 hours. `--delay 3` is slower
  but safer.
- You can stop it any time (Ctrl+C) and run the same command again: finished downloads are
  skipped, rows marked `error` are retried. Every result is recorded in `data/manifest.csv`.
- **Recent listings**: companies listed in 2026 may not have an FY25 report; when Screener
  has none either they go on hold as `not_filed_anywhere` (upload the report, or skip the year).
- A report deleted by cleanup is not downloaded again by a normal run. To get it back:
  `python cli.py fetch --symbols <SYMBOL> --recheck`.

## Quarterly XBRL segment numbers (optional, partly built)

`segment_parser.py` reads an NSE results XBRL file and prints exact segment revenue and
PBIT in Rs crore, per column (current quarter, year to date), with a check that the
segments add up to the total. It handles both the old "Financial Results" files and the
newer "Integrated Filing - Financials" files.

```
python segment_parser.py INTEGRATED_FILING_INDAS_..._WEB.xml
python segment_parser.py FILE.xml --json
```

NSE endpoints (confirmed Dec 2026, same session/cookies as the annual-reports API):
- `/api/corporates-financial-results?index=equities&symbol=X&period=Quarterly` (filings to Dec 2024)
- `/api/integrated-filing-results?index=equities&symbol=X` (newer filings); the `xbrl` field
  is the file URL.

Not built yet: `fetch_results_xbrl.py` (download these files) and storing parsed rows in
`segment_facts`. The importer already prefers `segment_facts` revenue when rows exist;
`xbrl.enabled` stays `false`.
