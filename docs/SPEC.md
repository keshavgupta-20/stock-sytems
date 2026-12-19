# Stock sector classifier – build spec

Dec 16, 2026 · @Keshav

This spec is complete enough for Claude in VS Code to build the whole application in one pass: a local Python app that downloads NSE annual reports, finds each company's businesses, files them into a growing sector tree with revenue shares, and lets the owner approve new tree nodes in a browser UI.

## How to use this spec

Export this doc as Markdown, save it as `SPEC.md` in an empty project folder, copy in the two existing files, and tell Claude in VS Code: "Build the application described in SPEC.md, following the build order in section 12."

**Instructions for the AI coder**

1. Build modules in the order of the Build order section. After each step, run its tests and fix failures before moving on.
2. Two files already exist and work. Do not rewrite them; import from them: `fetch_annual_reports.py` (downloads reports, tested on live NSE) and `segment_parser.py` (parses NSE results XBRL).
3. Use only the libraries listed in `requirements.txt`. Python 3.11+. Must run on Windows, macOS and Linux (use `pathlib`, no shell-specific commands).
4. Everything is local: one SQLite file, files under `data/`. No cloud services, no API keys.
5. The AI step is done by a human asking Claude in VS Code. The code never calls an LLM API in v1. Design the AI step as a file contract (`pages.txt` + `taxonomy.json` in, `businesses.json` out) so an API-based classifier can be added later without changing other modules.
6. Never invent financial numbers. Revenue figures come from printed pages (with page number) or from XBRL.
7. Every script prints clear progress and ends with a one-line summary. Every error message names the company symbol and what to do next.
8. Write type hints and docstrings. Keep functions small. Put shared logic in `src/stocksectors/`, not in scripts.
9. Create the CLAUDE.md file exactly as given in the AI step section; it is used at run time, not build time.

**Glossary**

| Term | Meaning |
| --- | --- |
| Node | One entry in the sector tree. Level 1 = sector, 2 = sub-sector, 3 = category, deeper levels allowed |
| Business | One distinct line of business of a company (a reported segment, a product line, or a subsidiary) |
| Link | One row connecting a company's business to a node, with revenue share, for one fiscal year |
| Proposal | A new node suggested by the AI, waiting for the owner's decision |
| Alias | Another name for an existing node, e.g. "Auto Loans" for "New Car Finance" |
| FY26 | Fiscal year April 2025 to March 2026 (annual report 2025-2026) |

## Stack, project structure and config

Python 3.11+, SQLite, PyMuPDF for PDF text, Streamlit for the UI, pytest for tests.

**requirements.txt**

```
requests>=2.31
PyMuPDF>=1.24
streamlit>=1.38
pandas>=2.2
plotly>=5.22
rapidfuzz>=3.9
jsonschema>=4.22
PyYAML>=6.0
pytest>=8.0
```

**Folder layout**

```
stock-sectors/
├── SPEC.md                         # this document
├── CLAUDE.md                       # rules for the AI step (run time)
├── config.yaml
├── requirements.txt
├── EQUITY_L.csv                    # NSE equity list (given)
├── fetch_annual_reports.py         # EXISTING - keep as is
├── segment_parser.py               # EXISTING - keep as is
├── cli.py                          # single entry point for all commands
├── app.py                          # Streamlit UI
├── schemas/
│   └── businesses.schema.json
├── src/stocksectors/
│   ├── __init__.py
│   ├── config.py                   # loads config.yaml
│   ├── db.py                       # connection, migrations, queries
│   ├── companies.py                # load EQUITY_L.csv into companies table
│   ├── extract.py                  # PDF -> pages.txt
│   ├── taxonomy.py                 # tree queries, export, matching helpers
│   ├── importer.py                 # businesses.json -> database
│   ├── proposals.py                # approve / rename / merge / reject
│   └── shares.py                   # share and role calculation
├── tests/
│   ├── fixtures/INDOFARM/          # sample pages.txt + businesses.json
│   └── test_*.py
├── db/sectors.db                   # created by init-db
├── taxonomy.json                   # exported before each AI run
├── queue.txt                       # symbols waiting for the AI step
└── data/
    ├── manifest.csv                # written by fetch_annual_reports.py
    └── INDOFARM/
        ├── annual_report_FY26.pdf
        ├── annual_report_FY25.pdf
        ├── pages_FY26.txt
        ├── pages_FY25.txt
        ├── businesses_FY26.json
        └── businesses_FY25.json
```

**config.yaml** (all modules read settings from here; defaults shown)

```yaml
paths:
  db: db/sectors.db
  data: data
  equity_list: EQUITY_L.csv
  taxonomy_export: taxonomy.json
  queue: queue.txt
years: [FY26, FY25]            # FY26 = annual report 2025-2026
extract:
  max_tokens: 15000            # budget for one pages_FYxx.txt (1 token ~ 4 characters)
  max_pages: 25
  min_chars_per_page: 200      # below this on most pages -> scanned PDF, flag needs_ocr
shares:
  primary_min: 40              # share >= 40 or largest -> Primary
  secondary_min: 10            # 10 to <40 -> Secondary, below 10 -> Minor
  sum_tolerance: 5             # shares must total 100 +/- 5 when all revenues known
matching:
  similar_threshold: 85        # rapidfuzz score: warn that a proposal looks like an existing node
  closest_count: 3
alerts:
  share_move_points: 15        # flag if a share moves more than this between years
growth:
  basis_preference: consolidated
cleanup:
  auto_after_import: true      # delete the annual report once its import succeeds
  wait_for_approvals: false    # true = keep the PDF until all its proposals are decided
xbrl:
  enabled: false
```

## Database schema and db.py

One SQLite file with ten tables. `db.py` creates them with `CREATE TABLE IF NOT EXISTS`, turns on `PRAGMA foreign_keys = ON`, and keeps a `schema_version` table for future migrations.

```sql
CREATE TABLE schema_version (version INTEGER NOT NULL);

CREATE TABLE companies (
  id           INTEGER PRIMARY KEY,
  symbol       TEXT UNIQUE NOT NULL,          -- NSE symbol, e.g. INDOFARM
  name         TEXT NOT NULL,
  isin         TEXT UNIQUE NOT NULL,
  series       TEXT,                          -- EQ, BE, BZ ...
  listing_date TEXT,                          -- ISO date
  watchlist    INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- pipeline state per company and year
CREATE TABLE pipeline_status (
  company_id   INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year  TEXT NOT NULL,                 -- FY26, FY25
  report_path  TEXT,
  stage        TEXT NOT NULL DEFAULT 'pending',
      -- pending | downloaded | not_filed | extracted | needs_ocr | queued_ai
      -- | ai_done | imported | import_failed
  message      TEXT,
  report_deleted_at  TEXT,              -- set by cleanup (Module 10)
  report_bytes_freed INTEGER,
  updated_at   TEXT DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (company_id, fiscal_year)
);

CREATE TABLE taxonomy_nodes (
  id          INTEGER PRIMARY KEY,
  parent_id   INTEGER REFERENCES taxonomy_nodes(id),   -- NULL = sector
  name        TEXT NOT NULL,
  level       INTEGER NOT NULL,                        -- parent.level + 1
  description TEXT,
  status      TEXT NOT NULL DEFAULT 'approved',        -- approved | retired
  created_at  TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (parent_id, name)
);
CREATE UNIQUE INDEX ux_root_name ON taxonomy_nodes(name) WHERE parent_id IS NULL;

CREATE TABLE node_aliases (
  id      INTEGER PRIMARY KEY,
  node_id INTEGER NOT NULL REFERENCES taxonomy_nodes(id),
  alias   TEXT NOT NULL,
  UNIQUE (node_id, alias)
);

CREATE TABLE proposals (
  id              INTEGER PRIMARY KEY,
  company_id      INTEGER REFERENCES companies(id),
  fiscal_year     TEXT,
  proposed_name   TEXT NOT NULL,
  parent_node_id  INTEGER REFERENCES taxonomy_nodes(id),  -- NULL = new sector
  parent_proposal_id INTEGER REFERENCES proposals(id),    -- chained: new sub-sector under a new sector
  proposed_level  INTEGER NOT NULL,
  description     TEXT,
  reason          TEXT,
  evidence_page   INTEGER,
  closest_matches TEXT,          -- JSON [{node_id, path, score}]
  status          TEXT NOT NULL DEFAULT 'pending',
      -- pending | approved | renamed | merged | rejected
  decided_node_id INTEGER REFERENCES taxonomy_nodes(id),
  decided_at      TEXT,
  created_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE company_links (
  id             INTEGER PRIMARY KEY,
  company_id     INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year    TEXT NOT NULL,
  business_name  TEXT NOT NULL,      -- as found in the report, e.g. 'Cranes'
  description    TEXT,
  node_id        INTEGER NOT NULL REFERENCES taxonomy_nodes(id),  -- deepest approved node
  proposal_id    INTEGER REFERENCES proposals(id),  -- set while parked waiting for a proposal
  revenue_cr     REAL,               -- NULL = unknown
  revenue_prev_cr REAL,              -- previous-year figure from the same report
  growth_pct     REAL,               -- (revenue_cr - revenue_prev_cr) / revenue_prev_cr * 100
  revenue_share  REAL,               -- 0-100, NULL = unknown
  profit_cr      REAL,
  role           TEXT,               -- Primary | Secondary | Minor | Unknown
  revenue_source TEXT,               -- annual_report | xbrl | manual
  evidence_page  INTEGER,
  confidence     REAL,
  created_at     TEXT DEFAULT CURRENT_TIMESTAMP,
  UNIQUE (company_id, fiscal_year, business_name)
);

-- company revenue per year, per source report (Module 9)
CREATE TABLE company_financials (
  company_id       INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year      TEXT NOT NULL,      -- year the figure belongs to: FY24, FY25, FY26
  source_report_fy TEXT NOT NULL,      -- report it was read from: FY25 or FY26
  basis            TEXT NOT NULL,      -- consolidated | standalone
  total_revenue_cr REAL NOT NULL,
  page             INTEGER,
  revenue_source   TEXT NOT NULL,      -- annual_report | xbrl | manual
  PRIMARY KEY (company_id, fiscal_year, source_report_fy)
);

CREATE TABLE notes (
  id         INTEGER PRIMARY KEY,
  company_id INTEGER NOT NULL REFERENCES companies(id),
  body       TEXT NOT NULL,
  created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE segment_facts (       -- optional XBRL module
  id           INTEGER PRIMARY KEY,
  company_id   INTEGER NOT NULL REFERENCES companies(id),
  period_end   TEXT NOT NULL,
  column_type  TEXT NOT NULL,       -- current_quarter | ytd_current | previous_year ...
  consolidated INTEGER NOT NULL,
  segment_name TEXT NOT NULL,
  revenue_cr   REAL,
  pbit_cr      REAL,
  source_file  TEXT,
  UNIQUE (company_id, period_end, column_type, consolidated, segment_name)
);
```

**db.py functions** (all take an open `sqlite3.Connection`; rows returned as `sqlite3.Row`)

| Function | Purpose |
| --- | --- |
| `connect(path) -> Connection` | Open, set `row_factory`, foreign keys on, create tables if missing |
| `node_path(conn, node_id) -> list[str]` | Names from sector down to this node |
| `children(conn, parent_id) -> list[Row]` | Approved children; `None` = sectors |
| `find_node_by_path(conn, names) -> int or None` | Walk the tree by exact name or alias, case-insensitive |
| `set_stage(conn, company_id, fy, stage, message=None)` | Update `pipeline_status` |
| `subtree_ids(conn, node_id) -> list[int]` | Node and all descendants (recursive CTE) |

All writes in one company import happen inside a single transaction.

## Modules 1–2: fetch reports and extract pages

### Module 1: fetch\_annual\_reports.py (existing, tested on live NSE)

Keep this file unchanged. It reads `EQUITY_L.csv`, calls NSE's API `GET {base}/api/annual-reports?index=equities&symbol=SYMBOL` (base is whatever `https://www.nseindia.com` redirects to, currently `https://www.nseindia.in`), picks the latest filing for FY26 (2025-2026) and FY25 (2024-2025), downloads to `data/<SYMBOL>/annual_report_FY26.pdf`, unpacks ZIPs, and writes `data/manifest.csv` with columns `symbol, company, fy, status, url, path, size_mb, broadcast, checked_at, error` (status = downloaded | not\_filed | error).

Integration: `cli.py fetch` runs it with `subprocess` (passing through `--symbols`, `--limit`, `--series`), then calls `sync_manifest()` which reads `manifest.csv` and sets `pipeline_status.stage` to `downloaded` or `not_filed` with `report_path`.

**BSE second pass** (`bse_reports.py`, supplied; keep as is; it does not import or change the NSE script). After the NSE run, `python bse_reports.py` reads `data/manifest.csv` and tries BSE for every symbol-year NSE did not deliver. Companies are matched by ISIN through BSE’s scrip list (`ListofScripData`), reports come from `AnnualReport_New?scripcode=` (BSE `Year` 2026 = FY26), and a `Revised` filing wins. A download is kept only if it matches Content-Length, starts with `%PDF-` or `PK`, and ends with `%%EOF`; otherwise it is retried, up to 3 tries. Files go to the same `data/<SYMBOL>/annual_report_<FY>.pdf`, and results to `data/manifest_bse.csv` (`downloaded | not_filed | not_listed | failed`, plus `action`). `cli.py fetch` runs the NSE script, then `bse_reports.py`. `sync_manifest()` reads both manifests: a report is downloaded if either says so, and `source` is `nse`, `bse` or `manual`. A `failed` row in `manifest_bse.csv`, when NSE also failed, starts the Module 11 hold `download_failed`. A valid file the owner places at the path is accepted on `python bse_reports.py --symbols <SYMBOL>`.

**Screener pass** (`screener_reports.py`, supplied; keep as is). BSE’s report-list API is behind Akamai and refuses scripts (HTTP 403), so `download.bse_fallback` stays `false`. Screener’s public company page (`https://www.screener.in/company/<SYMBOL>/`, no login needed) lists “Annual Report 2026 / 2025” under Documents, linking to the exchanges’ own PDF files. After NSE, `python screener_reports.py` looks up only symbol-years not yet downloaded, one page per company, waiting 4 s between requests. It applies the same file checks and writes the same `data/<SYMBOL>/annual_report_<FY>.pdf`; results go to `data/manifest_screener.csv` (`downloaded | not_found | failed`). Order in `cli.py fetch`: NSE, then Screener, then an automatic Module 11 hold for anything still missing (`not_found` gives reason `not_filed_anywhere`; `failed` gives `download_failed`). The run never stops to wait for the owner. Screener’s terms allow personal, non-commercial use only; keep the delay and do not run it in parallel.

### Module 2: extract.py (PDF to pages\_FYxx.txt)

Purpose: cut a 200–400 page annual report down to the 10–25 pages the AI needs, under `max_tokens`.

**Steps**

1. Open the PDF with PyMuPDF (`fitz`). For each page, get text with `page.get_text("text")`.
2. Scanned check: if more than 70% of pages have fewer than `min_chars_per_page` characters, set stage `needs_ocr`, write nothing, continue with the next file.
3. Score every page with the keyword table below (case-insensitive; count each keyword once per page; add the weight).
4. Always include pages with a score of at least 8. Then add the highest-scoring remaining pages until `max_pages` or `max_tokens` is reached. Add the page right after any page that contains "segment information" or "operating segments" (segment tables often continue).
5. Write pages in original page order to `data/<SYMBOL>/pages_<FY>.txt` using the format below. Clean the text: collapse runs of spaces, drop lines that are only page numbers, keep table rows on one line where possible.
6. Set stage `extracted`.

| Keyword or phrase | Weight |
| --- | --- |
| segment information, operating segments, reportable segment, segment revenue | 10 |
| Ind AS 108 | 10 |
| revenue from operations, disaggregation of revenue, product-wise, product wise | 6 |
| management discussion and analysis, business overview, company overview, our businesses, business segments | 6 |
| principal products, principal business activities, nature of business | 6 |
| subsidiaries, joint ventures, associates, Form AOC-1 | 4 |
| manufactur, products, brands, plants, capacity | 1 |

**pages\_FYxx.txt format**

```
# SYMBOL: INDOFARM
# COMPANY: Indo Farm Equipment Limited
# FISCAL_YEAR: FY26
# SOURCE: data/INDOFARM/annual_report_FY26.pdf (total pages: 212)
# PAGES_INCLUDED: 5, 6, 18, 19, 20, 112, 113, 140, 141, 160

===== PAGE 5 =====
...page text...

===== PAGE 6 =====
...
```

Page numbers are 1-based PDF page indexes (not the printed page numbers), so evidence can be opened in any PDF viewer.

**Function signatures**

```python
def score_page(text: str) -> int: ...
def select_pages(page_texts: list[str], max_pages: int, max_tokens: int) -> list[int]: ...
def extract_company(conn, symbol: str, fy: str, force: bool = False) -> str:  # returns stage
```

## Modules 3–4: taxonomy export and the AI step

### Module 3: taxonomy export

`cli.py export-taxonomy` writes `taxonomy.json` with every approved node, its aliases and the names of pending proposals (so the AI does not propose the same thing twice). Run it automatically before `cli.py queue`.

```json
{
  "exported_at": "2026-12-16T10:00:00",
  "nodes": [
    {"id": 1, "parent_id": null, "level": 1, "name": "Automobiles",
     "path": "Automobiles", "description": "Vehicles and vehicle-like machinery",
     "aliases": ["Auto", "Vehicles"]},
    {"id": 2, "parent_id": 1, "level": 2, "name": "Transport manufacturing",
     "path": "Automobiles > Transport manufacturing", "description": null, "aliases": []}
  ],
  "pending_proposals": [
    {"proposal_id": 7, "path": "NBFC > Finance > Two-Wheeler Finance"}
  ]
}
```

The tree starts empty. The first company creates the first proposals.

### Module 4: the AI step (Claude in VS Code)

**Workflow**

1. `python cli.py queue --limit 10` exports the taxonomy and writes the next 10 extracted, not yet classified symbol-years to `queue.txt` (one per line, e.g. `INDOFARM FY26`). It sets stage `queued_ai`.
2. The owner tells Claude in VS Code: **"Process the queue"** (or "Process INDOFARM FY26").
3. Claude follows `CLAUDE.md`, writes `data/<SYMBOL>/businesses_<FY>.json` for each line, and removes finished lines from `queue.txt`.
4. `python cli.py import --all` imports every new JSON file.

**CLAUDE.md** (create this file at the project root exactly as written)

```markdown
# Runtime task: classify company businesses

This file instructs you when the user says "Process the queue" or
"Process <SYMBOL> <FY>". Do not modify code while doing this task.

## Inputs
- queue.txt: one "<SYMBOL> <FY>" per line.
- data/<SYMBOL>/pages_<FY>.txt: extracted annual report pages, each starting
  with "===== PAGE n =====".
- taxonomy.json: the approved sector tree (nodes with id, parent_id, level,
  name, path, aliases) and pending_proposals.
- schemas/businesses.schema.json: the exact output format.

## Steps for each queue line
1. Read the pages file completely.
2. List every distinct business the company earns revenue from:
   reported segments, distinct product lines inside a segment when the
   report describes them separately, and subsidiaries with a different
   business. Ignore "Unallocated", "Eliminations", "Others" with no
   description, and treasury/investment income.
3. For each business, walk the tree from level 1 down:
   - At each level, look at the children of the node chosen above
     (level 1: nodes with parent_id null).
   - Choose an existing node when the meaning matches, even if the words
     differ. Check aliases. Prefer an existing node over a new one.
   - If none fits, create a NEW entry for this level, and every level
     below it must also be NEW. Check pending_proposals first and reuse the
     same name if one fits.
   - Stop at the level that describes the business well; 3 levels is
     normal; go deeper only when the tree already has deeper nodes there.
4. Copy revenue only if the figure is printed in the pages file. Give it in
   Rs crore (convert from lakhs: divide by 100; from millions: divide by 10)
   and give the page number. Otherwise use null.
5. Prefer consolidated figures. Use the fiscal year in the queue line
   (FY26 = year ended 31 March 2026).
   Also copy the PREVIOUS-year figure printed next to it (the comparative
   column): total revenue from operations -> total_revenue_prev_cr and
   total_revenue_prev_page; each business -> revenue_prev_cr and
   revenue_prev_page. Current-year total goes in total_revenue_cr and
   total_revenue_page. Revenue only; never profit for these fields.
6. Write data/<SYMBOL>/businesses_<FY>.json, valid against the schema.
7. Remove the line from queue.txt. Continue with the next line.

## Naming rules for new nodes
- Title Case, plural nouns for product categories ("Tractors", "Cranes").
- No company names, brand names or the word "Segment".
- Level 1 names are broad industries (e.g. Automobiles, NBFC, Textiles,
  Pharmaceuticals, Capital Goods). Keep under 30 sectors overall.
- Give every new node a one-line description and list the 2-3 closest
  existing node ids in "closest".

## Never
- Never invent a revenue number or page number.
- Never use a node id that is not in taxonomy.json.
- Never edit taxonomy.json, the database or any code.
```

**schemas/businesses.schema.json** (JSON Schema draft 2020-12)

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "type": "object",
  "required": ["symbol", "fiscal_year", "businesses"],
  "additionalProperties": false,
  "properties": {
    "symbol": {"type": "string"},
    "fiscal_year": {"type": "string", "pattern": "^FY[0-9]{2}$"},
    "company_summary": {"type": "string"},
    "total_revenue_cr": {"type": ["number", "null"]},
    "total_revenue_page": {"type": ["integer", "null"]},
    "total_revenue_prev_cr": {"type": ["number", "null"]},
    "total_revenue_prev_page": {"type": ["integer", "null"]},
    "basis": {"enum": ["consolidated", "standalone"]},
    "businesses": {
      "type": "array", "minItems": 1,
      "items": {
        "type": "object",
        "required": ["business_name", "evidence_page", "path", "confidence"],
        "additionalProperties": false,
        "properties": {
          "business_name": {"type": "string"},
          "description": {"type": "string"},
          "reported_segment": {"type": ["string", "null"]},
          "revenue_cr": {"type": ["number", "null"]},
          "revenue_page": {"type": ["integer", "null"]},
          "revenue_prev_cr": {"type": ["number", "null"]},
          "revenue_prev_page": {"type": ["integer", "null"]},
          "profit_cr": {"type": ["number", "null"]},
          "evidence_page": {"type": "integer"},
          "confidence": {"type": "number", "minimum": 0, "maximum": 1},
          "reason": {"type": "string"},
          "path": {
            "type": "array", "minItems": 1,
            "items": {
              "type": "object",
              "required": ["level", "name"],
              "additionalProperties": false,
              "properties": {
                "level": {"type": "integer", "minimum": 1},
                "node_id": {"type": ["integer", "null"]},
                "name": {"type": "string"},
                "new": {"type": "boolean"},
                "description": {"type": "string"},
                "closest": {"type": "array", "items": {"type": "integer"}}
              }
            }
          }
        }
      }
    }
  }
}
```

**Example output: data/INDOFARM/businesses\_FY26.json** (first company, empty tree, so every level is new)

```json
{
  "symbol": "INDOFARM",
  "fiscal_year": "FY26",
  "basis": "consolidated",
  "company_summary": "Maker of pick and carry cranes and tractors, with an NBFC subsidiary.",
  "total_revenue_cr": null,
  "total_revenue_page": null,
  "businesses": [
    {
      "business_name": "Cranes",
      "description": "Hydraulic pick and carry cranes, 9-30 tonnes",
      "reported_segment": "Cranes",
      "revenue_cr": null, "revenue_page": null, "profit_cr": null,
      "evidence_page": 18, "confidence": 0.9,
      "reason": "Largest reportable segment",
      "path": [
        {"level": 1, "node_id": null, "name": "Capital Goods", "new": true,
         "description": "Machinery and equipment for industry and construction", "closest": []},
        {"level": 2, "node_id": null, "name": "Construction & Material Handling Equipment", "new": true,
         "description": "Cranes, loaders and similar machines", "closest": []},
        {"level": 3, "node_id": null, "name": "Cranes", "new": true,
         "description": "Mobile and pick and carry cranes", "closest": []}
      ]
    }
  ]
}
```

(The real file also lists Tractors and NBFC. Revenue figures are filled when printed in the pages file.)

## Module 5: import (importer.py and shares.py)

`import_file(conn, path) -> ImportResult` turns one `businesses_<FY>.json` into database rows. It is all-or-nothing: any hard error rolls back and sets stage `import_failed` with the reason; warnings are stored in `pipeline_status.message` and the import goes ahead.

**Step 1: validate (hard errors)**

- JSON parses and passes `businesses.schema.json`.
- `symbol` and `fiscal_year` match the folder and file name, and the company exists.
- In each path, levels run 1, 2, 3 … with no gaps.
- Every non-null `node_id` exists and is approved, and its parent is the node chosen at the level above (level 1 must have `parent_id` NULL).
- Once an entry is new (`new: true` or `node_id: null`), every deeper entry is also new.
- `business_name` values are unique within the file.

**Step 2: resolve each path entry**

For each entry in order, with `parent` = the node or proposal chosen at the level above:

1. Existing `node_id` → use it. If `name` differs from the node's name, add a warning only.
2. New entry → first look for an approved child of `parent` whose name or alias equals `name` (case-insensitive, trimmed, `&` = `and`). Found → use that node, no proposal.
3. Still new → look for a pending proposal with the same parent (node or proposal) and the same normalised name. Found → reuse it.
4. Still new → create a proposal: `proposed_name`, `proposed_level`, `description`, `reason`, `evidence_page`, `parent_node_id` or `parent_proposal_id`, and `closest_matches` = top `closest_count` approved nodes at the same level scored with `rapidfuzz.fuzz.token_set_ratio` on name and aliases (store node\_id, full path, score). If the best score is at least `similar_threshold`, add a warning "looks like \<path>".

**Step 3: revenue numbers**

- Keep `revenue_cr` only if `revenue_page` is one of the pages listed in `PAGES_INCLUDED` of the pages file; otherwise drop it and warn.
- If `segment_facts` has rows for the same company and fiscal year (optional XBRL module, `column_type = previous_year` or full-year), and a segment name matches `reported_segment` (rapidfuzz ratio of at least 90), use the XBRL revenue and set `revenue_source = xbrl`.

**Step 4: shares and roles (shares.py)**

```python
def compute_shares(revenues: list[float | None], total: float | None) -> list[float | None]:
    """denominator = total if given, else sum of known revenues.
    Share = revenue / denominator * 100, rounded to 1 decimal.
    If any revenue is unknown and total is not given, shares of known
    businesses are still computed against the known sum, and a warning
    'partial revenue' is recorded."""

def assign_roles(shares: list[float | None], primary_min=40, secondary_min=10) -> list[str]:
    """Largest known share, or any share >= primary_min -> Primary.
    secondary_min <= share < primary_min -> Secondary. Below -> Minor.
    Unknown share -> Unknown. If no share is known at all, the first
    business in the file is Primary and the rest Unknown."""
```

When all revenues are known, warn if shares sum outside 100 ± `sum_tolerance`.

**Step 5: write links**

- Delete existing `company_links` for this company and fiscal year, then insert one row per business.
- `node_id` = deepest approved node on the path. `proposal_id` = the deepest proposal on the path (NULL if the whole path is approved). A link with a proposal is "parked" on its nearest approved ancestor.
- If the path is new from level 1 (no approved node at all), park the link on a system node `Unclassified` (level 1, created by `init-db`, hidden from tree totals).
- Set stage `imported`. Print: businesses imported, proposals created or reused, warnings.

**Step 6: change alerts**

After import, compare with the other fiscal year of the same company. Record an alert in `pipeline_status.message` when the Primary sector changes or any node's share moves more than `share_move_points`.

## Module 6: approval queue (proposals.py)

Every new tree node comes from an owner decision; these four functions are the only code that creates nodes (besides `init-db` creating `Unclassified`). Each runs in one transaction and ends by calling `reresolve_links()`.

| Function | Allowed when | Effect |
| --- | --- | --- |
| `approve(conn, proposal_id)` | Proposal pending, and its parent is an approved node (parent proposal already decided) | Create node under `parent_node_id` with the proposed name and description. Set status `approved`, `decided_node_id`. Child proposals that pointed at this proposal get `parent_node_id` = new node, `parent_proposal_id` = NULL |
| `rename(conn, proposal_id, new_name)` | Same as approve | Same as approve but with `new_name`; the proposed name is saved as an alias of the new node. Status `renamed` |
| `merge(conn, proposal_id, target_node_id)` | Target is approved and at the same level as the proposal | No new node. Proposed name becomes an alias of the target. Status `merged`, `decided_node_id` = target. Child proposals move under the target |
| `reject(conn, proposal_id)` | Proposal pending | Status `rejected`. All child proposals are rejected too. Links parked on it stay on the nearest approved ancestor with `proposal_id` NULL |

**reresolve\_links(conn)**: for every `company_links` row with `proposal_id` not NULL, walk from that proposal up through `parent_proposal_id`. The deepest proposal in the chain with status approved, renamed or merged gives the link's `node_id` (its `decided_node_id`). If the deepest proposal itself is decided, set `proposal_id` NULL. If it is rejected, set `proposal_id` NULL and keep the current node. Links parked on `Unclassified` move to the decided node as soon as a level-1 proposal in their chain is decided.

**Other tree edits** (UI "Sector tree" screen, all in `taxonomy.py`):

- `rename_node(node_id, new_name)`: old name becomes an alias.
- `move_node(node_id, new_parent_id)`: allowed only if the new parent is not inside the node's own subtree; levels of the whole subtree are recalculated.
- `merge_nodes(source_id, target_id)`: same level only; links, children and aliases move to the target; source name becomes an alias; source status `retired`.
- `edit_link(link_id, node_id)`: owner moves one business to another node.

After any tree edit, the next `export-taxonomy` reflects it, so the AI always sees the current tree.

## Module 7: CLI (cli.py)

One entry point built with `argparse` subcommands. Every command accepts `--symbols A B`, `--limit N` and `--fy FY26` where it makes sense, and is safe to re-run.

| Command | Does |
| --- | --- |
| `python cli.py init-db` | Create the database and the `Unclassified` node; load `EQUITY_L.csv` into `companies` (upsert by ISIN; update name and series) |
| `python cli.py fetch [--series EQ] [--limit N]` | Run `fetch_annual_reports.py`, then sync `data/manifest.csv` into `pipeline_status` |
| `python cli.py extract [--force]` | Extract pages for every `downloaded` symbol-year |
| `python cli.py export-taxonomy` | Write `taxonomy.json` |
| `python cli.py queue [--limit 10]` | Export taxonomy, write next symbol-years with stage `extracted` to `queue.txt`, set `queued_ai`, print the text to paste into VS Code |
| `python cli.py import [--all \| --symbols ...]` | Import every `businesses_<FY>.json` newer than its last import |
| `python cli.py proposals` | List pending proposals in the terminal |
| `python cli.py approve ID` / `reject ID` / `rename ID "Name"` / `merge ID NODE_ID` | Decide a proposal from the terminal |
| `python cli.py status` | Count of symbol-years per stage, pending proposals, last errors |
| `python cli.py run --symbols INDOFARM` | fetch → extract → queue for these symbols, then stop and print the VS Code instruction |
| `python cli.py ui` | `streamlit run app.py` |

Example session:

```
python cli.py init-db
python cli.py run --symbols INDOFARM
# in VS Code: "Process the queue"
python cli.py import --all
python cli.py ui
```

## Module 8: Streamlit UI (app.py)

The frontend is a local Streamlit web app (`streamlit run app.py`, opens at http://localhost:8501) with six pages. It reads data only through `src/stocksectors/ui_data.py` and changes data only through the backend modules (`proposals.py`, `taxonomy.py`, `importer.py`, `cleanup.py`). No SQL inside page files.

### Frontend files

```
app.py                          # page config, sidebar, router
ui/
├── __init__.py
├── state.py                    # session_state keys and helpers
├── format.py                   # money, %, growth, dates
├── components.py               # shared widgets (see below)
└── pages/
    ├── dashboard.py
    ├── company.py
    ├── sector_tree.py
    ├── approvals.py
    ├── pipeline.py
    └── watchlist.py
src/stocksectors/ui_data.py     # all read queries for the UI
scripts/seed_demo.py            # demo database for UI development
tests/test_ui.py                # streamlit AppTest tests
```

Each page module exposes one function `render(conn) -> None`. `app.py` picks the page from `st.session_state.page` and calls it.

### Global layout (app.py)

- `st.set_page_config(page_title="Stock Sectors", page_icon="📊", layout="wide")`.
- Database connection: one connection from `db.connect(config.paths.db)` held with `@st.cache_resource`.
- Sidebar, top to bottom:
  1. App title "Stock Sectors".
  2. Global search: a `st.selectbox` with placeholder "Search company", options "SYMBOL — Company name" for all companies, sorted by symbol; choosing one sets `company_id` and opens the Company page.
  3. Fiscal year selector: `st.radio` FY26 / FY25, horizontal, default FY26, stored in `st.session_state.fy` and used by every page.
  4. Navigation: `st.radio` with labels Dashboard, Company, Sector tree, "Approval queue (N)" where N = pending proposals, Pipeline, Watchlist.
  5. Footer caption: database path, number of companies, time of last import.
- Flash messages: after any action, store `("success" | "error", text)` in `st.session_state.flash`, call `st.cache_data.clear()` and `st.rerun()`; on the next run show it with `st.toast` (success) or `st.error` (error) at the top of the page and clear it.

**Session state keys** (`ui/state.py` initialises all of them)

| Key | Type | Default |
| --- | --- | --- |
| `page` | str | "Dashboard" |
| `fy` | str | "FY26" |
| `company_id` | int or None | None |
| `node_id` | int or None | None (Sector tree selection) |
| `min_share` | float | 0.0 |
| `flash` | tuple or None | None |

### Formatting rules (ui/format.py)

| Value | Format | Example |
| --- | --- | --- |
| Revenue | Rs crore, 1 decimal, thousands separators | Rs 1,166.0 Cr |
| Share | 1 decimal and % | 58.0% |
| Growth | sign, 1 decimal, %; green if above 0, red if below, grey if 0 | +9.0% |
| Missing value | em dash | — |
| Dates | DD Mon YYYY | 28 Aug 2026 |

Numbers are right-aligned in tables (`st.dataframe` with `column_config.NumberColumn`). Paths are shown as "Sector › Sub-sector › Category".

### Shared components (ui/components.py)

| Component | Behaviour |
| --- | --- |
| `node_picker(conn, key, level=None) -> int or None` | Selectbox of all approved nodes shown as full paths, sorted by path; optional filter by level; excludes Unclassified |
| `stage_badge(stage)` | Coloured text: imported green, extracted or queued\_ai blue, needs\_ocr or import\_failed red, not\_filed grey |
| `growth_text(value)` | Markdown with colour per the formatting rules |
| `evidence_link(report_path, nse_url, page)` | If the local PDF exists: button "Open PDF (page N)" that opens the file with the OS default app (`os.startfile` on Windows, `open` on macOS, `xdg-open` on Linux). If the PDF was deleted by cleanup: `st.link_button` to the NSE URL with `#page=N` |
| `confirm_button(label, key)` | First click shows "Click again to confirm"; second click returns True. Used for reject, merge, delete actions |
| `empty_state(text, hint)` | `st.info` with the text and a hint of the CLI command to run |

### Page 1: Dashboard

```
+-----------------------------------------------------------------------+
| Dashboard                                              FY26          |
| [Companies 2,651] [Classified 412] [Pending approvals 12] [Alerts 5] |
|                                                                       |
| Pipeline (FY26)                        | Latest imports               |
| downloaded  #####  1,980               | INDOFARM  FY26  16 Dec 10:12 |
| extracted   ###      640              | ESCORTS   FY26  16 Dec 10:09 |
| imported    ##       412              | ...                          |
| needs_ocr   .         18              |                              |
|                                        |                              |
| Alerts                                                                |
| INDOFARM  Primary sector changed: Tractors -> Cranes        [Open]   |
| ...                                                                   |
| [Extract all downloaded]  [Build queue (10)]  [Import all]  [Cleanup]|
+-----------------------------------------------------------------------+
```

- Four `st.metric` cards: total companies, companies with at least one imported year, pending proposals (clicking the button under it opens Approval queue), alerts count.
- Pipeline: horizontal bar chart (Plotly) of symbol-year counts per stage for the selected FY, in pipeline order: pending, downloaded, not\_filed, extracted, needs\_ocr, queued\_ai, ai\_done, imported, import\_failed.
- Latest imports: 10 rows (symbol, FY, time), each symbol clickable to Company.
- Alerts: last 20 rows of `pipeline_status.message` that start with "ALERT:", with an Open button to the company.
- Action buttons call the same functions as the CLI commands (extract all, build queue of 10 and show the VS Code instruction text in a `st.code` block, import all, cleanup with a dry-run preview first). Each shows a spinner while running and a summary when done.
- Empty state (no companies): "No companies yet" with hint `python cli.py init-db`.

### Page 2: Company

```
+-----------------------------------------------------------------------+
| INDOFARM · Indo Farm Equipment Limited       [☆ Watchlist] FY26     |
| ISIN INE622H01018 · Listed 07 Jan 2025 · Primary: Cranes              |
|                                                                       |
| Revenue (Rs Cr)        FY24      FY25        FY26                     |
|                       350.0    388.1       423.0                      |
| Growth                   —      +10.9%      +9.0%                     |
| [bar chart FY24 FY25 FY26]                                            |
|                                                                       |
| Sector exposure (FY26)                                                |
| Automobiles   ################################  94.0%                 |
| NBFC          ##                                 6.0%                 |
|                                                                       |
| Businesses                                                            |
| Business | Path | Rev FY25 | Rev FY26 | Growth | Share | Role | Src | Pg|
| Cranes   | Automobiles > Transport mfg > Cranes | ... | 58.0% | Primary |
| Tractors | ... waiting for approval: "Farm Tractors" (badge)            |
|                                                                       |
| FY25 vs FY26 share change          | Notes                            |
| Cranes  55.1% -> 58.0%  +2.9 pts   | [text area] [Add note]           |
+-----------------------------------------------------------------------+
```

- No company selected: `empty_state` asking to use the sidebar search.
- Header: symbol and name as title; caption with ISIN, listing date, primary node name; watchlist toggle (`st.toggle`) calls `set_watchlist`.
- Revenue block (Module 9): a 3-column table FY24, FY25, FY26 with revenue and growth (`growth_text`), plus a Plotly bar chart of the three years. Missing years show —. A caption names the source report for each figure ("FY25 figure from FY26 report, p. 112").
- Sector exposure: horizontal Plotly bar chart, one bar per level-1 sector, value = sum of shares of the company's links in that sector for the selected FY, sorted descending. Unclassified shown in grey if present.
- Businesses: `st.dataframe` with columns Business, Path, Revenue prev FY, Revenue FY, Growth %, Share %, Role, Source, Confidence, Page. Rows waiting for a proposal show the path of the parked node plus "⏳ waiting: \<proposed name>" and a button to open the Approval queue filtered to this company.
- Row actions (below the table): select a business with a selectbox, then "Move to node" with `node_picker` and a Save button (calls `taxonomy.edit_link`), and `evidence_link` for that business's page.
- FY comparison: table of businesses present in either year with FY25 share, FY26 share and change in points; changes above `alerts.share_move_points` highlighted.
- Notes: list of notes newest first with dates; text area and "Add note" button.
- Pipeline status for this company: small table FY, stage badge, message, report deleted date if any.

### Page 3: Sector tree

```
+--------------------------------+--------------------------------------+
| Search node [________]         | Automobiles › Transport mfg › Cranes |
| ▾ Automobiles   (38)  +7.2%    | 14 companies · Rev Rs 5,210 Cr ·     |
|   ▾ Transport mfg (20) +8.1%   | Growth +8.4%                          |
|       Cranes    (14)  +8.4%  < | Min share [====o-----] 10%            |
|       Tractors  (9)   +5.0%    | Symbol | Company | Share | Rev | Gr.  |
| ▸ NBFC          (61)  +18.0%   | ACE    | Action Constr. | 92.0% | ..  |
| ▸ Textiles      (44)  -1.2%    | INDOFARM | Indo Farm    | 58.0% | ..  |
|                                | [Download CSV]                        |
|                                | Edit node: [Rename] [Move] [Merge]    |
+--------------------------------+--------------------------------------+
```

- Two columns (`st.columns([1, 2])`).
- Left: text filter for node names; the tree drawn with nested `st.expander` per level-1 and level-2 node and buttons for deeper nodes. Each label shows the name, number of companies in the subtree and FY growth (`node_growth`). Clicking a node sets `node_id`. Unclassified appears last, in grey, only if it has links.
- Right, when a node is selected: path as heading; metrics for company count, total linked revenue and weighted growth for the FY; slider "Minimum share %" (0–100, step 5); table of companies with Symbol, Company, Share in this subtree, Revenue in this subtree, Growth, Role, sorted by share descending; clicking a row (selectbox + Open button) goes to Company. "Download CSV" with `st.download_button`.
- Edit node panel inside an expander "Edit this node": Rename (text input + Save), Move (node\_picker for new parent, with "Make it a sector" option), Merge into (node\_picker limited to the same level, confirm\_button). Errors from `TreeError` are shown with `st.error`.
- Aliases of the node listed as small tags under the heading.

### Page 4: Approval queue

```
+-----------------------------------------------------------------------+
| Approval queue (12 pending)   Filter: [company ▾] [level ▾]        |
| [Select all ready]  [Approve selected (3)]                            |
|                                                                       |
| ☐ NEW LEVEL 3: Two-Wheeler Finance                     ready ✔      |
|   Under: NBFC › Finance                                               |
|   "Loans for two-wheelers" · from BAJFINANCE FY26 · page 87           |
|   Reason: Company reports a two-wheeler loan book                     |
|   Closest: New Car Finance (72) · Used Vehicle Finance (64)           |
|   2 businesses waiting                                                |
|   [Approve] [Rename: ______ Save] [Merge into: ▾ Merge] [Reject]     |
|                                                                       |
| ☐ NEW LEVEL 2: Fabrics            waiting for parent "Textiles" #14   |
|   (buttons disabled)                                                  |
+-----------------------------------------------------------------------+
```

- Header with pending count; filters: company (selectbox) and level.
- Proposals grouped by parent path (parent node path, or "New sector" for level 1); within a group sorted by number of waiting businesses, descending.
- Each proposal is a bordered `st.container(border=True)` card showing: level, proposed name, parent path (for chained proposals: "under proposed '\<parent name>' #id"), description, company symbol and FY, evidence page with `evidence_link`, reason, closest existing nodes with scores, number of businesses waiting.
- Ready state: a proposal is ready when its parent is an approved node. Not-ready cards show "Waiting for parent #id" and disabled buttons.
- Actions per card: Approve; Rename (text input pre-filled with the proposed name, Save); Merge into (selectbox of approved nodes at the same level, closest matches first, then confirm\_button); Reject (confirm\_button, warns that child proposals are rejected too).
- Bulk: checkbox per ready card; "Approve selected" approves them in order of level (parents first) and reports successes and failures.
- After approving a level-1 or level-2 proposal, its child proposals become ready on the next rerun.
- Empty state: "No pending proposals" with a check icon.

### Page 5: Pipeline

- Filters: stage (multiselect), FY (uses the sidebar FY), symbol text search.
- Table: Symbol, Company, FY, Stage (badge text), Message, Report path or "deleted on \<date>", Updated at. Sorted by updated\_at descending. 50 rows per page with a page number input.
- Row selection with checkboxes (`st.data_editor` with a boolean Select column). Buttons for selected rows: Retry extract, Re-queue for AI, Re-import, Delete report now (only enabled for imported rows; uses cleanup with confirm\_button).
- Summary line above the table: counts per stage for the filter.

### Page 6: Watchlist

- Table of watchlisted companies: Symbol, Company, Primary sector path, Revenue FY26, Growth FY26, Growth FY25, biggest share change in points, latest note (first 60 characters), alerts count.
- Each row: Open (goes to Company) and Remove (calls `set_watchlist(False)`).
- Empty state: "Your watchlist is empty. Use the ☆ Watchlist toggle on a company page."

### Data layer contract (src/stocksectors/ui\_data.py)

Every function takes `conn` (plus arguments) and returns a pandas DataFrame or a dict. Page code wraps them in `@st.cache_data(ttl=60)` helpers keyed by arguments (pass the database path, not the connection, as the cache key).

| Function | Returns |
| --- | --- |
| `company_options()` | DataFrame id, symbol, name |
| `dashboard_metrics(fy)` | dict companies, classified, pending\_proposals, alerts |
| `stage_counts(fy)` | DataFrame stage, count |
| `latest_imports(limit=10)` | DataFrame symbol, fy, updated\_at, company\_id |
| `alerts(limit=20)` | DataFrame company\_id, symbol, fy, message, updated\_at |
| `company_header(company_id)` | dict symbol, name, isin, listing\_date, watchlist, primary\_path |
| `company_revenue(company_id)` | DataFrame fy, revenue\_cr, growth\_pct, source\_report\_fy, page |
| `company_exposure(company_id, fy)` | DataFrame sector, share |
| `company_businesses(company_id, fy)` | DataFrame link\_id, business, path, revenue\_prev\_cr, revenue\_cr, growth\_pct, share, role, source, confidence, page, waiting\_proposal, report\_path, nse\_url |
| `company_share_changes(company_id)` | DataFrame business, share\_fy25, share\_fy26, change\_pts |
| `company_notes(company_id)` | DataFrame body, created\_at |
| `company_pipeline(company_id)` | DataFrame fy, stage, message, report\_deleted\_at |
| `tree(fy)` | DataFrame node\_id, parent\_id, level, name, path, companies, revenue\_cr, growth\_pct (subtree totals) |
| `node_detail(node_id, fy)` | dict path, aliases, companies, revenue\_cr, growth\_pct |
| `node_companies(node_id, fy, min_share)` | DataFrame company\_id, symbol, name, share, revenue\_cr, growth\_pct, role |
| `pending_proposals(company_id=None, level=None)` | DataFrame id, level, name, parent\_path, parent\_proposal\_id, ready, description, reason, symbol, fy, page, closest (list), waiting\_links, report\_path, nse\_url |
| `pipeline_rows(stages, fy, search, page, page_size)` | DataFrame plus total count |
| `watchlist_rows()` | DataFrame as described for Page 6 |

`nse_url` comes from `data/manifest.csv` (columns symbol, fy, url), read once and cached.

### Behaviour rules

- Every action is wrapped in try/except for `ProposalError`, `TreeError` and `ValueError`; the message is shown to the user as written by the backend.
- Long actions (extract all, import all, cleanup) run inside `st.status` with a progress line per company; they never freeze the page without feedback.
- Reads must stay fast with 2,651 companies and about 15,000 links: build `tree(fy)` with one recursive query plus pandas aggregation, not one query per node.
- The UI never deletes files except through `cleanup.py`.
- Works in light and dark Streamlit themes; charts use Plotly's default template with `use_container_width=True`.

### Demo data (scripts/seed\_demo.py)

Creates `db/demo.db` with clearly fictional data for UI development (`python scripts/seed_demo.py`, then `STOCKSECTORS_DB=db/demo.db streamlit run app.py`; config reads this environment variable if set):

- Companies: INDOFARM, ACE, ESCORTS, BAJFINANCE, CHOLAFIN, ARVIND, VTL (names from EQUITY\_L.csv), INDOFARM and BAJFINANCE on the watchlist.
- Approved tree: Automobiles › Transport manufacturing › Cranes, Tractors; NBFC › Finance › New Car Finance, Equipment / Vehicle Finance.
- Pending proposals: NBFC › Finance › Two-Wheeler Finance (ready); new sector Textiles (ready) with child Spinning and grandchild Cotton Yarn (waiting), from ARVIND and VTL.
- Links for FY25 and FY26 with revenues, shares, roles and growth for every company; one ARVIND link parked on Unclassified.
- `company_financials` for FY24–FY26 so growth shows; one pipeline row of each stage; two ALERT messages; two notes.

### UI tests (tests/test\_ui.py, using streamlit.testing.v1.AppTest)

| Test | Expected |
| --- | --- |
| Each page renders on the demo database | No exception for all six pages and both fiscal years |
| Search opens company | Selecting INDOFARM in the sidebar shows its name on the Company page |
| Approve from the queue | Clicking Approve on Two-Wheeler Finance removes the card and the node appears in the Sector tree |
| Not-ready proposal disabled | Spinning card buttons are disabled until Textiles is approved |
| Merge needs confirm | First click does not merge; second click does |
| Watchlist toggle | Turning it off removes the company from the Watchlist page |
| Empty database | Every page shows its empty state, no exception |

## Module 9: revenue growth (growth.py)

The app records revenue (not profit) for three years per company, FY24, FY25 and FY26, and shows year-on-year growth for the company and for each business. Two annual reports are enough, because every annual report also prints the previous year's figure: the FY25 report gives FY25 and FY24, the FY26 report gives FY26 and FY25.

**Where the numbers come from**

- The extractor runs on both reports (FY26 and FY25). The AI reads the **FY26 extract first**: it prints FY26 and the FY25 comparative for total revenue and for each segment, so all FY25 → FY26 figures and growth come from that one report. The AI opens the FY25 extract only when the FY26 one cannot answer: a business without a FY25 comparative, a part of the FY26 extract marked `needs_review`, or the FY24 figure needed for FY25 growth. Every figure records which report it came from (see Module 11, “Which report the AI reads”).
- Importer rule: a figure is kept only if its page is in `PAGES_INCLUDED`, as for all revenue.
- Each figure is stored with the report it came from, so FY25 can be stored twice: as reported in the FY25 report and as the comparative in the FY26 report (they can differ when a company restates).

**Growth formula**

```
growth % = (revenue this year - revenue previous year) / revenue previous year x 100
```

Rounded to 1 decimal. Both numbers come from the same report (the current year's report), so restatements and basis changes do not distort growth. If that report lacks the previous-year figure, use the previous year's own report instead and mark the growth `mixed_source`. If the previous year's revenue is zero, negative or missing, growth is NULL.

Example for a company: FY24 Rs 1,000 Cr, FY25 Rs 1,070 Cr, FY26 Rs 1,166 Cr gives FY25 growth 7.0% and FY26 growth 9.0%.

**Functions**

```python
def revenue_series(conn, company_id) -> dict[str, float | None]:
    """{'FY24': ..., 'FY25': ..., 'FY26': ...}; each year's value from its own
    report, falling back to the next year's comparative."""

def company_growth(conn, company_id) -> dict[str, float | None]:
    """{'FY25': 7.0, 'FY26': 9.0} using same-report pairs."""

def business_growth(conn, company_id, fiscal_year) -> list[dict]:
    """Per business: revenue_prev_cr, revenue_cr, growth_pct."""

def node_growth(conn, node_id, fiscal_year) -> float | None:
    """Revenue-weighted growth of all businesses in the subtree that have both
    years: sum(current) / sum(previous) - 1, in %."""
```

**UI additions**

- Company page, top: a small table Revenue (Rs Cr) for FY24, FY25, FY26 with growth % under FY25 and FY26 (green above 0, red below), and a bar chart of the three years.
- Company page, businesses table: columns Revenue FY25, Revenue FY26, Growth %.
- Sector tree: each node shows weighted revenue growth for FY26 next to the company count; company list in a node can be sorted by growth.

**Tests**

- `test_company_growth`: revenues 1000, 1070, 1166 give 7.0 and 9.0.
- `test_growth_same_report`: FY26 report comparative FY25 = 1080 (restated) and FY25 report = 1070; FY26 growth uses 1080 from the FY26 report.
- `test_growth_null_on_zero`: previous year 0 gives NULL.

## Module 10: delete annual reports after import (cleanup.py)

Annual report PDFs take 25–50 GB for the full list. Once a report's data is safely in the database, the PDF is deleted; the small extracted files stay for audit.

**When a report may be deleted** (all must be true for that company and fiscal year)

1. `pipeline_status.stage` is `imported` (import finished with no hard errors).
2. `data/<SYMBOL>/pages_<FY>.txt` and `businesses_<FY>.json` exist.
3. No pending proposal from this company-year is still waiting (`proposals.status = 'pending'`); configurable with `cleanup.wait_for_approvals`.
4. The file is inside the configured `data` folder (safety check against deleting anything else).
5. Classification is finished for **both** years: FY26 and FY25 are `imported`, and no hold (Module 11) is open for this company in either year. Both PDFs are then deleted together.

Reports with stage `needs_ocr`, `import_failed` or anything earlier are never deleted.

**What is deleted and what is kept**

| Deleted | Kept |
| --- | --- |
| `annual_report_<FY>.pdf`, `annual_report_<FY>.zip`, `annual_report_<FY>_partN.pdf` | `pages_<FY>.txt`, `businesses_<FY>.json`, `data/manifest.csv`, all database rows |

**How it runs**

- Automatically after each successful import when `cleanup.auto_after_import: true`.
- On demand: `python cli.py cleanup [--symbols A B] [--dry-run]`. `--dry-run` lists files and total MB without deleting.
- Each deletion sets `pipeline_status.report_deleted_at` and `report_bytes_freed`; the command ends with "Deleted N files, freed X MB".

**Re-download stays possible**

- `fetch_annual_reports.py` skips symbol-years already marked `downloaded` in `manifest.csv`, so deleted reports are not downloaded again by a normal run.
- If a report is needed again (for example `extract --force`), the extractor stops with: "Report deleted on \<date>. Run: python cli.py fetch --symbols \<SYMBOL> --recheck".
- Evidence links in the UI use the NSE URL from `manifest.csv` with `#page=N` once the local PDF is gone.

**Tests**

- `test_cleanup_only_after_import`: a report at stage `extracted` is not deleted.
- `test_cleanup_dry_run`: nothing is deleted, sizes are reported.
- `test_cleanup_keeps_text`: pages and businesses files remain.
- `test_cleanup_waits_for_approvals`: with a pending proposal and `wait_for_approvals: true`, the report stays.

## Module 11: failures and owner approvals (holds.py)

Rule: the software never guesses past a failure. When a step fails, that company-year stops at that step and goes into the owner’s queue (a **hold**) with the reason and the exact action needed. It moves again only when the owner says so with a command or a button. Other companies keep running so a 3,500-stock run is not stuck behind one bad file. To stop the whole run at the first failure instead, set `holds.pause_all: true`.

**New table**

```sql
CREATE TABLE holds (
  id INTEGER PRIMARY KEY,
  symbol TEXT NOT NULL,
  fy TEXT NOT NULL,                 -- FY26 / FY25
  step TEXT NOT NULL,               -- download | validate | extract | classify
  attempt INTEGER NOT NULL,         -- 1 = first hold at this step, 2 = after owner's replacement
  reason TEXT NOT NULL,             -- code, e.g. download_failed, pages_too_few, revenue_not_reconciled
  detail TEXT,                      -- plain-English explanation with numbers
  action_needed TEXT NOT NULL,      -- what the owner must do, incl. the exact file path
  status TEXT NOT NULL,             -- waiting_owner | blocked | resolved | skipped
  owner_note TEXT,
  created_at TEXT NOT NULL,
  resolved_at TEXT
);
```

While a hold is `waiting_owner` or `blocked`, `pipeline_status.stage` for that company-year is `on_hold` and no module touches it.

### Step 1: download (fetch)

- Try up to **3 times**, waiting 10 s, 60 s and 300 s, with a fresh NSE session each time.
- A download counts only if: HTTP 200; bytes received = `Content-Length`, and = `attFileSize` when NSE gives it; the file opens as a PDF or ZIP.
- After 3 failures: hold `download_failed`. `action_needed` says: “Download \<NSE URL> yourself and save it as data/\<SYMBOL>/annual\_report\_\<FY>.pdf, then run: python cli.py resume \<SYMBOL> --fy \<FY>”.
- No more automatic downloads for that company-year after a hold. `resume` starts at Step 2 with the owner’s file.

### Step 2: check the PDF before extracting (validate.py)

| Check | Fails when | Reason code |
| --- | --- | --- |
| V1 Opens | PyMuPDF raises, or a page cannot be read | `pdf_corrupt` |
| V2 Complete | file size differs from the expected size | `pdf_incomplete` |
| V3 Enough pages | fewer than `validate.min_pages` (60 main board, 30 SME), or under half the other year’s report | `pages_too_few` |
| V4 Right report | company name or symbol not on the first 5 pages, or no “2025-26” / “2024-25” for the year expected | `wrong_report` |
| V5 Has financial statements | no P&L found (Extraction v2, rule R2): e.g. only the AGM notice | `no_financials` |
| V6 Has text | fewer than 70% of pages have text | `needs_ocr` |

Any failure creates a hold at step `validate`.

### Step 3: extract

Extraction errors, or a coverage report (Extraction v2, Step 6) that ends `needs_review`, create a hold at step `extract` with the coverage report attached.

### Retry rule for Steps 2 and 3

1. First failure → hold, attempt 1, `waiting_owner`. The owner downloads the report by hand, places it at the path shown and runs `resume`.
2. `resume` checks and extracts again.
3. Second failure → hold attempt 2, status `blocked`: “Failed again after replacement; stopped.” Nothing runs until the owner chooses one of:
   - `resume --force`: extract anyway, ignoring the failed check.
   - Place another file and run `resume`.
   - `skip`: leave this company-year out.

### Step 4: AI classification

A hold at step `classify` when any of these happen:

- the AI marks the result `needs_owner` (it cannot place a business in the sector tree with confidence);
- business revenues do not add up to total revenue (Extraction v2, rule R5);
- the importer rejects the file.

The owner chooses one of two ways out:

- **A. Fix the extract.** Edit `data/<SYMBOL>/evidence_<FY>.md` (or `pages_<FY>.txt`), then `resume`. The AI step runs again on the edited file. If it fails again, the hold becomes `blocked`.
- **B. Give the answer.** Enter the sectors directly, in the UI form (Approvals page → Holds) or with `python cli.py set-sectors <SYMBOL> --fy <FY> --file my_sectors.json`. The file uses the same format as `businesses_<FY>.json`; only business name and sector path are required, revenue is optional. It is imported with `source = owner`, and new sector nodes it names are created without a further approval.

After import, Module 10 deletes both annual reports.

### Which report the AI reads

- The extractor runs on both PDFs and writes `evidence_FY26.md` and `evidence_FY25.md`.
- The AI step reads `evidence_FY26.md` first. It has the FY26 figures and the FY25 comparatives for total revenue and for each segment, so the businesses, sectors, FY26 revenue, FY25 revenue and growth all come from it.
- The AI opens `evidence_FY25.md` only for:
  - a business with no FY25 comparative in the FY26 report;
  - a FY26 section marked `needs_review`;
  - FY24 figures, needed for FY25 growth. Each figure taken from it is marked `source_report = FY25`.
- If the two reports disagree on FY25 (a restatement), the FY26 report wins for growth and the difference is shown on the company page.

### How failures reach the owner

- At the end of every run: “N companies on hold”, grouped by reason, with the command to list them.
- `python cli.py holds [--status waiting_owner|blocked]` prints one line per hold: company, FY, step, attempt, reason, action needed.
- In the UI, Approvals page → **Holds** tab: the same list, each with buttons Resume, Force, Skip and Enter sectors, plus a field for the owner’s note.

**CLI additions**

| Command | Does |
| --- | --- |
| `cli.py holds` | list open holds |
| `cli.py resume SYMBOL --fy FY26` | run again from the step that failed, using the file now on disk |
| `cli.py resume SYMBOL --fy FY26 --force` | continue past a failed check (recorded in `owner_note`) |
| `cli.py skip SYMBOL --fy FY26` | close the hold; the company-year is left out |
| `cli.py set-sectors SYMBOL --fy FY26 --file F.json` | owner’s own classification (way B) |

**config.yaml additions**

```yaml
download:
  retries: 3
  backoff_seconds: [10, 60, 300]
validate:
  min_pages_main: 60
  min_pages_sme: 30
  min_ratio_vs_other_year: 0.5
  min_text_pages_share: 0.7
holds:
  pause_all: false
```

**Tests**

- `test_download_three_tries_then_hold`: a server failing 3 times gives one hold `download_failed`; no fourth request.
- `test_resume_uses_owner_file`: a valid file placed by hand and `resume` → validated and extracted, hold `resolved`.
- `test_validate_pages_too_few`: a 20-page PDF for a main-board company → hold `pages_too_few`.
- `test_validate_wrong_report`: another company’s report → `wrong_report`.
- `test_second_failure_blocks`: a bad replacement after a hold → status `blocked`; a further run does nothing until `resume --force` or `skip`.
- `test_classify_hold_owner_sectors`: `set-sectors` imports with `source = owner` and closes the hold.
- `test_ai_reads_fy26_first`: when the FY26 extract has FY25 comparatives, nothing is taken from the FY25 extract.
- `test_no_delete_while_on_hold`: a hold open for FY25 keeps both PDFs.

## Optional module: quarterly XBRL segment numbers

Build this last, behind a config flag `xbrl.enabled: false`. It gives exact segment revenue from exchange filings and overrides AI-copied figures during import.

**What is known**

- `segment_parser.py` (existing) parses an NSE Ind-AS results XBRL file and returns segments per column with revenue and PBIT in Rs crore, plus a check that segments add up to the total. Tested on Indo Farm Q3 FY25.
- XBRL facts: segment names in `DescriptionOfReportableSegment`; numbers in `SegmentRevenue` and `SegmentProfitLossBeforeTaxAndFinanceCosts`; context id prefix gives the column (One = current quarter, Four = year-to-date, Six = previous full year). Values are absolute rupees even when the filing says Lakhs.
- NSE's Financial Results page lists XBRL links per filing on `nsearchives.nseindia.in/corporate/xbrl/...xml`. For Indo Farm the list stopped at the Dec 2024 quarter; newer results appear to be under "Integrated Filing – Financials".

**What must be confirmed before coding the fetcher**

The API endpoint behind the Financial Results and Integrated Filing pages has not been verified. Confirm it the same way the annual-reports API was found: open the page in Chrome, open DevTools › Network, search a symbol, and note the `/api/...` request and its JSON fields. Then write `fetch_results_xbrl.py` following the same session, cookie, delay and manifest pattern as `fetch_annual_reports.py`.

**Use in import**: store parsed rows in `segment_facts`; prefer the Q4 filing's full-year column (`previous_year` in the next year's filing or the annual figure in Q4) for FY totals; match segments to businesses by `reported_segment` (rapidfuzz ratio of at least 90).

## Tests and acceptance checklist

All tests run offline with `pytest` against a temporary database; none call NSE.

**Fixtures to create in tests/fixtures/**

- `INDOFARM/annual_report_FY26.pdf`: a 6-page PDF generated in the test setup with PyMuPDF. Page 2 has a business overview mentioning cranes, tractors and an NBFC subsidiary. Page 4 has a segment table: Cranes 225.05, Tractor 141.70, NBFC 21.36 (Rs crore). Other pages are filler text.
- `INDOFARM/businesses_FY26.json`: three businesses (Cranes, Tractors, Equipment Finance) with new paths, revenues 225.05, 141.70, 21.36, revenue\_page 4.
- `NBFCCO/businesses_FY26.json`: a second company whose path reuses the approved `NBFC > Finance` nodes and proposes `Two-Wheeler Finance`.
- `scanned.pdf`: 5 pages with images only and no text.

**Unit tests**

| Test | Expected |
| --- | --- |
| `test_score_page` | Segment page scores at least 10; filler page scores 0 to 2 |
| `test_select_pages_budget` | Selected text stays under `max_tokens`; segment page and the page after it are included |
| `test_extract_scanned` | Stage `needs_ocr`, no pages file written |
| `test_schema_rejects_bad_json` | Missing `path` or `level` gap gives a hard error and stage `import_failed` |
| `test_unknown_node_id` | node\_id not in tree gives a hard error |
| `test_compute_shares` | 225.05, 141.70, 21.36 gives 58.0, 36.5, 5.5 |
| `test_assign_roles` | 58.0 Primary, 36.5 Secondary, 5.5 Minor |
| `test_revenue_page_not_included` | Revenue with a page not in PAGES\_INCLUDED is dropped with a warning |
| `test_first_import_creates_chained_proposals` | INDOFARM creates 3 level-1, level-2 and level-3 proposal chains (shared parents reused), links parked on Unclassified |
| `test_approve_chain_moves_links` | Approving level 1, 2, 3 moves each link step by step; after level 3, `proposal_id` is NULL |
| `test_merge_creates_alias` | Merging "Auto Loans" into "New Car Finance" adds the alias; a later import naming "Auto Loans" matches without a proposal |
| `test_reject_cascades` | Rejecting a parent rejects children; links keep their ancestor node |
| `test_reuse_pending_proposal` | Two companies proposing the same new node under the same parent create one proposal |
| `test_reimport_replaces_links` | Importing the same file twice leaves the same row count |
| `test_move_node_cycle` | Moving a node under its own child is refused |

**End-to-end acceptance (manual, on the owner's computer)**

- [ ] `python cli.py init-db` loads 2,651 companies from `EQUITY_L.csv`.
- [ ] `python cli.py run --symbols INDOFARM` downloads FY26 and FY25 and writes `pages_FY26.txt` and `pages_FY25.txt`, each under 15,000 tokens and containing the segment note.
- [ ] "Process the queue" in VS Code produces two valid JSON files.
- [ ] `python cli.py import --all` imports both with no hard errors; proposals appear in the UI.
- [ ] After approving the proposals, the Company page shows Cranes, Tractors and NBFC with shares that add up to about 100% and match the segment note.
- [ ] A second company in the same industry (for example ESCORTS) reuses existing nodes with few or no new proposals.
- [ ] Sector tree page lists INDOFARM under both its sectors with the right share in each.

## Build order and edge cases

**Build order** (run the listed tests before moving on)

1. `requirements.txt`, `config.yaml`, `config.py`, `db.py`, `companies.py`, `cli.py init-db`. Test: tables created, 2,651 companies loaded.
2. `cli.py fetch` wrapper and manifest sync. Test with a sample `manifest.csv`.
3. `extract.py` and `cli.py extract`. Tests: score, select, scanned.
4. `taxonomy.py` (queries, export), `cli.py export-taxonomy`, `cli.py queue`, `schemas/businesses.schema.json`, `CLAUDE.md`.
5. `shares.py`, `importer.py`, `cli.py import`. Tests: schema, node ids, shares, roles, chained proposals, reuse, re-import. Then the growth module (Module 9) and its tests: the importer writes company financials rows for the current and previous year and fills previous-year revenue and growth on each link.
6. `proposals.py` and tree edits, CLI decision commands. Tests: approve chain, merge alias, reject cascade, move cycle.
7. `app.py` and the ui package with the six pages, ui\_data.py, the demo seed script and the UI tests (Module 8). Build the demo database first and develop every page against it.
8. `cleanup.py` and `cli.py cleanup` (Module 10) with its tests, then `cli.py status`, `cli.py run`, README with the example session.
9. Optional XBRL module (only after confirming the API).

**Edge cases to handle**

| Case | Handling |
| --- | --- |
| Company listed in 2026 has no FY25 report | Stage `not_filed`; Company page shows only FY26 |
| Report is a ZIP with several PDFs | Fetcher saves `_part1`, `_part2`; extract reads all parts of a year as one document, page numbers prefixed `p1-`, `p2-` in the pages file |
| Scanned PDF with no text | Stage `needs_ocr`; listed on Pipeline page; OCR is out of scope for v1 |
| Single-segment company | One business is fine; AI may still split product lines when the report describes them separately |
| Banks and insurers (no product segments) | Segments such as Treasury, Retail Banking, Corporate Banking map under the Banking sector like any other business |
| Segment named "Others" with revenue | Kept as business "Others" under the company's primary sub-sector, role by share; never creates a node called "Others" |
| Revenue printed in lakhs or millions | AI converts to crore (lakhs / 100, millions / 10); importer warns if a share is above 100 |
| Same symbol changes name | Upsert by ISIN in `init-db` updates the name; links stay |
| Owner edits a link by hand | `revenue_source = manual`; a later re-import of the same year asks for confirmation in the UI before replacing manual links |
| Proposal approved while its parent is still pending | Not allowed; UI disables the buttons and CLI prints the parent proposal id |
