# Extraction v2 – structure-first extractor and table pipeline

Dec 17, 2026 · @Keshav

This spec replaces keyword page scoring (Module 2 of the build spec) with an extractor that maps each annual report’s structure, picks the sections that always hold business and revenue data, reads tables as data with built-in checks, and reports what it could not find.

## Goal and accuracy targets

The target is 95–98% accuracy on every output, measured per company and fiscal year against a human-reviewed answer key, with zero silent failures: anything the extractor cannot find or verify must be flagged.

| Output | How it is scored | Target |
| --- | --- | --- |
| Total revenue from operations (consolidated, current and previous year) | Exact match within 0.5% | 99% |
| Segment list | Every reported segment found, none invented | 98% |
| Segment revenue, external (after inter-segment elimination) | Within 0.5% of the printed figure | 98% |
| Previous-year figures | Present wherever the report prints them | 98% |
| Business list (segments + MD&A divisions + BRSR lines + subsidiaries with their own business) | Recall: share of answer-key businesses found | 95% |
| Business list precision | Share of found businesses that are real | 98% |
| Business revenue (where printed) | Within 0.5% | 97% |
| Main business (Primary) | Same as answer key | 98% |
| Sector, level 1 | Same as answer key | 97% |
| Sub-sector, level 2 | Same as answer key | 95% |
| Shares add up | Known shares sum to 100% ± 2 when all revenues are known | 98% |
| Failure honesty | Every wrong or missing item above is flagged in the coverage report | 100% |

**Rules for scoring**

- Numbers come from code-parsed tables wherever possible; the AI only classifies and describes. Number targets are therefore code targets.
- Sector targets depend on the taxonomy: disagreements are reviewed by the owner and either the answer key or the rule is fixed, so the same disagreement never repeats.
- A metric only counts as met when it holds on the held-out reports (see Accuracy programme), not only on the reports used for tuning.

## Pipeline at a glance

Six steps turn a PDF into a checked evidence pack; each step writes a file so it can be tested and re-run alone.

*Diagram: Only checked, labelled evidence reaches the AI (extraction pipeline · 6 steps and their outputs)*

Steps 1–3 fix every miss found in the test files; steps 4–6 make the numbers exact and make failures visible.

## Step 1: clean text layer

Every PDF is read once into a cleaned, cached file of all pages; no later step opens the PDF again.

**Cleaning rules** (each one comes from a real failure in the test files)

| Problem | Example | Rule |
| --- | --- | --- |
| Broken glyphs | `operaƟons`, `ﬁnancial`, `aŌer`, `hƩps`, `porƞolio` (PETRONET FY25: 166, VOLTAS FY26: 154) | NFKC normalisation, then `Ɵ`→ti, `Ʃ`→tt, `Ō`→ft, `ƞ`→tf; drop `ǥǦ` |
| Letter-spaced words | `L N G p l a y e r` | Join runs of 5+ single letters |
| Rupee sign as a letter | `I5,554 crores`, `H0.40`, `C 5 crores`, ``  ` crore `` | Replace with `Rs` only before a digit or before crore/lakh |
| Page-edge tab numbers | `  \| 3 `, `  \| 5 ` at line ends (LAURUSLABS FY25: 28) | Drop 1–2 digit text within 30pt of the left or right edge |
| Two-page spreads | Landscape page with two printed pages | Split at the middle when width > 1.2 × height |
| Two text columns merged | TATAPOWER FY26 p121: Hydros figures glued to the TP Solar paragraph | Detect columns by clustering line x-positions; lay out each column separately; keep only full-width rows that contain numbers as one row |
| Prose read as a table | `The \| Company \| has \| complied` | Word-only rows count as table rows only next to a numeric row |
| Words split across lines | `manufac-` / `turing` | Rejoin before matching |
| Running headers and footers | “Notes to the Consolidated Financial Statements” on every page | Detected in Step 2; removed from page text but kept as the page’s section label |

**Scanned pages**: a page with under 200 characters but with images is marked `image_page`. If more than 70% of pages are image pages the report is `needs_ocr`. OCR (Tesseract) is optional and only for business-overview pages in a later phase.

**Output**: `data/<SYMBOL>/pages_all_<FY>.jsonl`, one line per PDF page:

```json
{"page": 121, "printed_page": 235, "width": 1190, "height": 842, "spread": false,
 "columns": 2, "header": "Management Discussion and Analysis",
 "footer": "Integrated Annual Report 2025-26 | 235", "image_page": false,
 "text": "...cleaned text in reading order...",
 "tables": ["t121_1", "t121_2"], "chars": 8976}
```

The tables on the page are written separately by Step 4 and referenced by id.

## Step 2: structure map and note index

Every page gets a section label, and every numbered note in the financial statements gets an entry with its title and page range, so later steps ask for sections by name instead of searching for words.

**Section labels** (fixed list)

`cover`, `corporate_overview`, `chairman_ceo_message`, `business_review`, `directors_report`, `mdna`, `corporate_governance`, `brsr`, `annexures`, `standalone_auditor_report`, `standalone_fs`, `standalone_notes`, `consolidated_auditor_report`, `consolidated_fs`, `consolidated_notes`, `aoc1`, `agm_notice`, `other`.

**How labels are assigned**, strongest source first; later sources fill gaps only:

1. **PDF bookmarks** (`doc.get_toc()`): map each bookmark title to a label with a synonym table (e.g. “Management Discussion & Analysis”, “MD&A”, “Management’s Discussion” → `mdna`).
2. **Table of contents page**: find a page in the first 10 with 5+ lines ending in a page number; parse “title … page”. Compute the offset between printed and PDF page numbers from page footers (most common difference), then convert.
3. **Running headers and footers**: text that repeats in the top or bottom 8% of at least 5 pages. Map with the same synonym table (“Notes to the Consolidated Financial Statements” → `consolidated_notes`, “Statutory Reports” → a parent label resolved by nearby headings).
4. **Anchor phrases** for pages still unlabelled: “Independent Auditor’s Report” + “Consolidated” → `consolidated_auditor_report`; “Consolidated Balance Sheet” → start of `consolidated_fs`; “Form AOC-1” → `aoc1`; “Section A: General Disclosures” → `brsr`; “Notice is hereby given” → `agm_notice`.
5. **Continuity**: an unlabelled page between two pages with the same label gets that label.

**Note index** (inside `standalone_notes` and `consolidated_notes`)

- A note heading is a line matching `^\d{1,2}[A-Z]?\.?\s*(\(.\))?\s+[A-Z][A-Za-z ,&()/'-]{3,80}$` at the start of a text block, in bold or a larger font where font data is available.
- A note runs until the next heading with a higher number. “(Contd.)” lines extend the current note.
- Each note gets a **type** from its title with a synonym table: `segment` (segment reporting, segment information, operating segments), `revenue` (revenue from operations), `group_info` (group information, interest in other entities, principal activities), `pnl`, `balance_sheet`, `related_party`, `leases`, `tax`, `financial_instruments`, `ratios`, `other`.

**Output**: `data/<SYMBOL>/structure_<FY>.json`

```json
{"page_offset": 2,
 "sections": [{"label": "mdna", "start": 224, "end": 253, "source": "bookmark"},
              {"label": "consolidated_notes", "start": 492, "end": 664, "source": "header"}],
 "notes": [{"scope": "consolidated", "number": "46", "title": "Segment Reporting",
            "type": "segment", "start": 321, "end": 322}],
 "warnings": ["no bookmarks"]}
```

**Quality check**: the map must contain `consolidated_fs` or `standalone_fs`, at least one `segment` note (or a single-segment statement) and a `pnl`. Missing items go to the coverage report.

## Step 3: targeted section picking

Each information target is fetched from the place regulations put it, whole, using the structure map; sections that never hold business data are never read.

| Target | Pick rule | Fallback when not found |
| --- | --- | --- |
| Consolidated P&L | First page of `consolidated_fs` containing “statement of profit and loss” | Standalone P&L (company without subsidiaries) |
| Segment note | All pages of the consolidated note of type `segment` | Standalone segment note; then any page in notes with “single segment” / “one reportable segment” / “entity wide disclosures” |
| Revenue note | All pages of the consolidated note of type `revenue` | Standalone revenue note |
| Group structure | Consolidated `group_info` note + all `aoc1` pages | Directors’ report pages with “subsidiaries, joint ventures and associate companies” |
| BRSR Section A | `brsr` pages containing “details of business activities” or “products/services sold” (usually 1–2 pages) | None (BRSR is only for the top 1,000) |
| MD&A business review | `mdna` and `business_review` pages that contain a business, division, segment or vertical name together with revenue, volume or capacity figures; plus their neighbours inside the same section | Whole `mdna` section, trimmed (below) |
| Company overview | `corporate_overview` pages with “at a glance”, “who we are”, “our businesses”, “business overview” | First 15 pages ranked by Step 5 |
| Directors’ report – state of affairs | `directors_report` pages with “state of the company’s affairs”, “change in the nature of business” | None |

**Never picked**: `standalone_auditor_report`, `consolidated_auditor_report`, `corporate_governance`, `agm_notice`, BRSR principle-wise sections, and notes of type `related_party`, `leases`, `tax`, `financial_instruments`, `ratios`.

**Consolidated first**: when a consolidated section exists, standalone notes are used only for a target that consolidated does not cover.

**Budget**: 20,000 tokens per report, allocated in priority order: segment note, revenue note, P&L, BRSR Section A, group structure, MD&A business review, company overview, directors’ report. Tables count at their parsed size (Step 4), not their raw text size. A long prose page over 1,500 tokens is trimmed to its tables plus 8 lines around each business or revenue mention, marked `[...]`.

This fixes every miss found so far: PETRONET’s revenue note (Sale of RLNG / Regasification services), LAURUSLABS FY26 p55 (divisional revenue, MD&A neighbour), TATAPOWER’s MD&A business tables after p121, and it drops the CARO, policy, related-party and auditor pages by construction.

## Step 4: table pipeline

Tables carry most of the valuable numbers, so every table on every page is found, rebuilt into rows and columns, checked against its own total, labelled by type and linked to businesses by code; the AI never copies a number from a table.

### 4.1 Find tables (several methods, keep the best)

1. PyMuPDF `page.find_tables()` with the `lines` strategy (ruled tables).
2. PyMuPDF `page.find_tables()` with the `text` strategy (tables without lines, common in MD&A).
3. pdfplumber `extract_tables()` as a second opinion.
4. The existing line-grouping layout as the last fallback.

Run on each column region from Step 1 separately. For each candidate compute a **quality score**: share of rows with the modal column count (stable columns), share of numeric cells in value columns, presence of a header row, and +0.3 if a total row passes the self-check (4.3). Keep the best candidate per region; ties go to the method that found more numeric cells.

### 4.2 Rebuild structure

| Problem (seen in test files) | Rule |
| --- | --- |
| Header split over lines: `Year ended / 31.03.2025 \| 31.03.2024 / Year ended` | Merge header lines whose cells overlap horizontally into one header per column |
| Year columns in many styles: “31 March 2026”, “31.03.2026”, “FY26”, “FY 2025-26”, “2025-26”, “For the year ended March 31, 2026” | Map each column to a fiscal year; note “As at” (balance) vs “Year ended” (flow) |
| Extra columns: “Change”, “Change %”, “Y-o-Y”, “Notes” | Tag as `change` or `note_ref`; never treated as a year |
| Units: “(₹ in crore)”, “(`in Lakhs)", "Amount in` Crores”, “Rs. in million” | Read from the table caption, the first header row or the page header above the table; convert all values to Rs crore; store the original unit |
| Number formats: `1,27,624.66`, `(16.91)`, `-`, `Nil`, `0.01*`, `—` | Brackets = negative; `-`, `—`, `Nil` = 0; strip footnote marks `* # @ ^`; keep the printed text in `as_printed` |
| Table continues on the next page (“Segment Reporting (Contd.)”) | Join with the previous page’s last table when column count and year headers match |
| Row labels wrapped over two lines | A row with a label and no values followed by a row with values and no label are joined |
| Indented sub-rows (“- on bank deposits”) | Keep a `level` per row from indentation or a leading dash |
| Standalone vs consolidated | From the page’s section label |

### 4.3 Self-check every table

- **Total rows**: a row whose label contains total / revenue from operations / revenue from external customers / sub-total, or an unlabelled last row, must equal the sum of the rows above it at the same level (within 0.1% or ±0.02). Inter-segment and elimination rows are subtracted.
- **Cross-period sanity**: no value is 100× its other-year value unless the row is new.
- **Result**: `check = passed | failed | no_total`. A failed check tries two repairs (shift one column; join a wrapped label) and re-checks; if it still fails the table is flagged in the coverage report.
- Examples that must pass: PETRONET FY25 note 28 (47,823.62 + 2,854.15 + 117.27 + 184.52 = 50,979.56); TATAPOWER FY26 note 46 (68,434.13 − 4,047.29 − 697.65 − 73.58 = 63,615.61).

### 4.4 Label each table by type

Rules on caption, note type and row labels first; meaning search (Step 5 model) as fallback.

| Type | Keep | Typical signals |
| --- | --- | --- |
| `segment_revenue`, `segment_results` | Yes | In a `segment` note; rows are segment names; “inter segment” |
| `revenue_breakdown` | Yes | In a `revenue` note: sale of products / services, product names, domestic / exports |
| `pnl` | Yes | Revenue from operations, total income, profit before tax |
| `business_kpi` | Yes | MD&A table with a business name and rows like revenue, sales (MUs), volume, capacity, PAT |
| `subsidiary_turnover` | Yes | AOC-1: turnover / revenue row, one column per subsidiary |
| `brsr_business` | Yes | BRSR: description of business activity, NIC code, % of turnover |
| `geography` | Yes (secondary) | Domestic / overseas, India / outside India |
| `related_party`, `lease`, `tax`, `ratios`, `esop`, `caro`, `net_assets_statement`, `struck_off`, `brsr_env`, `other` | No | As named |

### 4.5 Link rows to businesses and cross-check

- Each kept row label is matched to a **business key** (normalised name: lowercase, no “segment”, “division”, “business”, “limited”); synonyms are learned from earlier approvals (`node_aliases`).
- MD&A KPI tables usually sit under a business heading (“Solar Rooftop Retail”, “EPC Division”): the nearest heading above the table names the business.
- **Cross-checks** (each result stored and shown):
  - segment external revenue total = P&L revenue from operations (±1%, allowing unallocable and regulatory items printed in the reconciliation);
  - revenue-note total = P&L revenue from operations;
  - MD&A business revenues inside a segment do not exceed that segment by more than 5% (they may include inter-company sales; flag, don’t fail);
  - AOC-1 turnover of a subsidiary that runs one business is close to that business’s MD&A figure.
- A business number confirmed by two tables gets `confidence = high`.

### 4.6 Output

`data/<SYMBOL>/tables_<FY>.jsonl`, one table per line:

```json
{"id": "t321_1", "pages": [321], "scope": "consolidated", "section": "consolidated_notes",
 "note": "46", "caption": "Segment Information", "type": "segment_revenue",
 "unit_printed": "crore", "scale_to_crore": 1, "method": "pymupdf_text", "quality": 0.94,
 "columns": [{"header": "For the year ended March 31, 2026", "fy": "FY26", "kind": "flow"},
             {"header": "For the year ended March 31, 2025", "fy": "FY25", "kind": "flow"}],
 "rows": [{"label": "Thermal & Hydro", "level": 1, "role": "item", "business_key": "thermal hydro",
           "values": [11635.93, 19739.07], "as_printed": ["11,635.93", "19,739.07"]},
          {"label": "(Less): Inter Segment Revenue - Thermal & Hydro", "role": "elimination",
           "applies_to": "thermal hydro", "values": [-4047.29, -4040.59]},
          {"label": "Total Segment Revenue / Revenue from External Customers ...", "role": "total",
           "values": [63615.61, 64445.68]}],
 "check": "passed", "cross_checks": [{"against": "pnl", "result": "passed", "diff_pct": 1.9,
   "note": "difference = regulatory deferral movement per reconciliation"}]}
```

## Step 5: meaning-search safety net

A small local embedding model ranks pages outside the picked sections by meaning, so a business described in unusual words (“our verticals: hospitality and real estate”) is still found, without growing a keyword list.

- **Model**: `sentence-transformers` with `BAAI/bge-small-en-v1.5` (about 130 MB, runs on CPU, offline after first download). Embeddings are computed once per report from `pages_all_<FY>.jsonl` and cached as `embeddings_<FY>.npy`.
- **Unit**: paragraph-sized chunks (about 200 words, split at blank lines), each mapped back to its page.
- **Queries** (averaged score per chunk, max per page):
  - “the company’s businesses, divisions, segments and verticals”
  - “revenue contribution of each business or division”
  - “products and services the company sells and their share of sales”
  - “new business started, acquired or discontinued during the year”
  - “subsidiary or joint venture engaged in a different business”
- **Search space**: only pages labelled `corporate_overview`, `business_review`, `chairman_ceo_message`, `directors_report`, `mdna`, `annexures` and `other` that were not already picked; never auditor, governance or notice pages.
- **Selection**: add up to 3 pages whose score is above the threshold (start at 0.55 cosine; tune on the test set) and that mention at least one business noun or a revenue figure.
- **Second job – table labelling fallback**: tables that rules in 4.4 cannot label are embedded by caption + first column and compared with short descriptions of each table type.
- **Third job – gap filling**: when the coverage check (Step 6) reports a missing target, run a query written for that target over the whole report and add the best page.

## Step 6: coverage check and evidence pack

Before anything goes to the AI, the extractor checks that every target was found and that the numbers agree, then writes a labelled evidence pack and a coverage report.

**Coverage checklist** (each item: `found`, `found_by_fallback`, `missing`)

| # | Item | Pass condition |
| --- | --- | --- |
| C1 | Total revenue, both years | Consolidated P&L parsed, `check = passed` or values read |
| C2 | Segment information | Segment table parsed with `check = passed`, or a single-segment statement found |
| C3 | Segments add up | External segment total = P&L revenue ±1% (reconciliation items allowed) |
| C4 | Revenue breakdown | Revenue note parsed, total = P&L revenue ±1% |
| C5 | Business descriptions | MD&A business review or company overview picked |
| C6 | Group structure | Group-info note or AOC-1 parsed |
| C7 | BRSR Section A | Found, or `not_applicable` when the report has no BRSR |
| C8 | Previous year | Every kept table has a previous-year column |
| C9 | Text quality | Broken glyphs, merged columns and prose-as-table rows = 0 in picked pages |

A missing item triggers one targeted retry (Step 5, gap filling). Still missing → status `needs_review` with the reason. The importer later refuses to mark a company complete while C1–C3 fail.

**Evidence pack**: `data/<SYMBOL>/evidence_<FY>.md`, replacing `pages_<FY>.txt`. Sections always appear in this order; parsed tables are given as Markdown tables with their check result, and prose as cleaned text with page markers.

```
# SYMBOL: TATAPOWER | FY26 | basis: consolidated | coverage: 9/9

## [CONSOLIDATED P&L] p246
| Item | FY26 | FY25 |  (Rs crore, check passed)
...
## [SEGMENT NOTE] note 46, p321-322  (external revenue, check passed, = P&L +1.9% reg. deferral)
| Segment | FY26 | FY25 |
| Thermal & Hydro | 7,588.64 | 15,698.48 |
...
## [REVENUE NOTE] note 32, p...
## [BRSR SECTION A] p...
## [GROUP STRUCTURE] AOC-1 p..., note 37
## [MD&A BUSINESS TABLES] p121-123
### Solar Rooftop Retail (p121)  | Revenue | 4,759 | 2,210 |
...
## [MD&A / OVERVIEW TEXT] p100, p121 ...
## [OTHER RELEVANT] p21 (meaning search, score 0.71)
```

**Coverage report**: `data/<SYMBOL>/coverage_<FY>.json` with the checklist, every cross-check result, the pages and tables used, token count, and `status = complete | needs_review`. The Pipeline page in the UI shows it per company.

## Business KPIs: operating figures as new data

The same MD&A tables that give business revenue also give operating figures (volume, capacity, customers, order book), so the extractor stores them per business and year as a second dataset next to revenue.

**KPI types** (fixed list; unknown ones go to `other` with the printed label)

| KPI | Typical row labels | Unit normalisation |
| --- | --- | --- |
| `revenue` | Revenue from operations, sales, turnover, income | Rs crore |
| `profit` | PAT, EBITDA, PBT, segment result | Rs crore |
| `sales_volume` | Sales (MUs), volume (tonnes, MT, units, KL), throughput | Keep unit; MU, MT, KL, units, cases |
| `capacity` | Installed capacity, MW, MMTPA, MTPA, beds, KL, reactor volume | Keep unit |
| `utilisation` | PLF, PAF, availability, occupancy | % |
| `customers` | Customers, consumers, users, outlets, dealers | Count |
| `order_book` | Order book, order inflow, backlog | Rs crore |
| `aum_loan_book` | AUM, loan book, disbursements (financial companies) | Rs crore |
| `price_kpi` | Realisation per unit, RevPAR, ARPU | Keep unit |

**Where they come from**: tables of type `business_kpi` (Step 4) and, for single figures in prose (“installed base exceeding 4,800 MWp”, “3,70,000+ consumers”, “order book of Rs 898 crore”), a pattern pass over picked MD&A text: number + unit within 6 words of a KPI word and inside a paragraph under a business heading. Prose KPIs get `confidence = medium`; table KPIs `high`.

**Example (TATAPOWER FY26, p121)**: Solar Rooftop Retail – revenue 4,759 / 2,210, installed base 4,800 MWp, customers 3,70,000+, order book 898; RE generation – revenue 4,131 / 3,808, sales 10,466 / 9,624 MUs, capacity 6,509 MW.

## File formats and database changes

The extractor writes six files per company-year and adds three tables; the AI step and importer change only where noted.

**Files in `data/<SYMBOL>/`**

| File | Written by | Purpose |
| --- | --- | --- |
| `pages_all_<FY>.jsonl` | Step 1 | Every page cleaned; the only file that reads the PDF |
| `structure_<FY>.json` | Step 2 | Section map and note index |
| `tables_<FY>.jsonl` | Step 4 | Every table, structured, checked, typed |
| `embeddings_<FY>.npy` | Step 5 | Cached chunk embeddings |
| `evidence_<FY>.md` | Step 6 | What the AI reads (replaces `pages_<FY>.txt`) |
| `coverage_<FY>.json` | Step 6 | Checklist, cross-checks, status |

All are kept after the PDF is deleted by cleanup (Module 10), so extraction can be re-run from `pages_all` without downloading again; only Step 1 needs the PDF.

**New package layout**: `src/stocksectors/extract/` with `clean.py`, `layout.py` (columns, spreads), `structure.py`, `tables.py` (find, rebuild, check, label), `numbers.py` (Indian number and unit parsing), `pick.py`, `semantic.py`, `kpis.py`, `coverage.py`, `pack.py`, and `__init__.py` exposing `extract_company(conn, symbol, fy, force=False)` with the same return values as today. The old `extract.py` stays as `legacy_extract.py` for comparison runs.

**Database additions**

```sql
CREATE TABLE extracted_tables (
  id          INTEGER PRIMARY KEY,
  company_id  INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year TEXT NOT NULL,
  table_key   TEXT NOT NULL,          -- e.g. t321_1
  type        TEXT NOT NULL,          -- segment_revenue, revenue_breakdown, pnl, business_kpi, ...
  scope       TEXT,                   -- consolidated | standalone
  pages       TEXT,                   -- JSON list
  check_result TEXT,                  -- passed | failed | no_total
  quality     REAL,
  json        TEXT NOT NULL,          -- full table as in tables_<FY>.jsonl
  UNIQUE (company_id, fiscal_year, table_key)
);

CREATE TABLE business_kpis (
  id            INTEGER PRIMARY KEY,
  company_id    INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year   TEXT NOT NULL,
  business_key  TEXT NOT NULL,
  link_id       INTEGER REFERENCES company_links(id),
  kpi           TEXT NOT NULL,        -- revenue, sales_volume, capacity, ...
  value         REAL NOT NULL,
  unit          TEXT,
  as_printed    TEXT,
  page          INTEGER,
  source        TEXT,                 -- table | prose
  confidence    TEXT,                 -- high | medium
  UNIQUE (company_id, fiscal_year, business_key, kpi, unit)
);

CREATE TABLE extraction_coverage (
  company_id  INTEGER NOT NULL REFERENCES companies(id),
  fiscal_year TEXT NOT NULL,
  status      TEXT NOT NULL,          -- complete | needs_review
  items       TEXT NOT NULL,          -- JSON checklist C1-C9
  tokens      INTEGER,
  PRIMARY KEY (company_id, fiscal_year)
);
```

**AI step and importer changes**

- CLAUDE.md: read `evidence_<FY>.md`; take numbers only from the parsed tables in it and cite the table id (`t321_1`) instead of copying values; classify and describe businesses, and map each business to a `business_key` from the tables. New JSON field per business: `table_refs` (list of table ids and row labels).
- Importer: fills revenue from `extracted_tables` by `table_refs` (code, not AI), applies inter-segment eliminations, writes `business_kpis`, and keeps the number-on-page check only for prose figures.

## Accuracy programme

Accuracy is measured on a fixed test set of 20–30 annual reports shared through Google Drive: each report gets a reviewed answer key built from its full text, the extractor is tuned on about two-thirds of them and judged only on the rest.

**Test set composition** (aim for every row; one company can cover two)

| Report style | Why it is hard | Examples |
| --- | --- | --- |
| Conglomerate, 5+ segments | Many businesses, subsidiaries, inter-segment lines | ITC, GRASIM, TATAPOWER |
| Single reportable segment | Breakdown only in revenue note or MD&A | PETRONET, LAURUSLABS, RADICO |
| Bank / NBFC / insurer | Segments are Treasury, Retail, Wholesale; revenue = interest income | CANBK, BAJFINANCE, MANAPPURAM |
| Integrated report, image-heavy front | Charts, two-column MD&A | TATAPOWER, VOLTAS |
| Figures in lakhs or millions | Unit conversion | FORTIS, INDOFARM |
| Small cap, short report | Few headings, no bookmarks | JAICORPLTD, AVANTIFEED |
| No BRSR / with BRSR | Coverage item C7 | mix |
| Recent IPO | Only one year of history | INDOFARM |

**How each answer key is built**

1. The PDF is read from the shared Drive folder and turned into `pages_all_<FY>.jsonl` (Step 1) so every page is available with exact PDF page numbers.
2. Claude builds the answer key from the full text in chunks of about 90 pages (never a partial PDF): businesses, flexible-depth paths, segment and business revenue for both years, total revenue, KPIs, page and table references.
3. Every number in the key is checked against its page; segment and revenue tables in the key must add up to their totals.
4. The owner reviews the summary of each key (about 5 minutes per company) and corrects sector choices; corrections become rules or aliases.
5. Keys are stored as `eval/keys/<SYMBOL>_<FY>.json` and never edited by the extractor.

**Split**: about 20 reports for tuning, 8–10 held out. Held-out reports are only run after a tuning round is finished.

**Scoring**: `python -m stocksectors.eval --set tune|holdout` compares extractor + importer output with the keys and prints every metric from the Goal table per company and in total, plus a list of each miss with its page. Results are saved to `eval/runs/<date>.json` so rounds can be compared.

**Improvement loop** (repeat until the held-out targets are met)

1. Run the tuning set; group misses by cause (structure map, table finding, table rebuild, picking, AI classification).
2. Fix the largest cause first; add a regression test using the failing page.
3. Re-run the tuning set; nothing that passed may start failing.
4. When tuning targets are met, run the held-out set once. If it falls more than 3 points below tuning, the fix was too specific: generalise and repeat.

**Definition of done**: every target in the Goal table met on the held-out set, every miss flagged in the coverage report, and a run over 100 random companies from `EQUITY_L.csv` with at least 90% `complete` status.

## Test set review: 21 annual reports

Twenty-one FY2025-26 reports from the owner’s Drive folder were read in full (94 to 573 pages each). For every company the answer key below was checked by code: business revenues add up to the printed total, and every figure appears on its source page. Five more reports were too large to download and are still to come. The keys are in `tests/test21.py` (file supplied with this doc); they become the first rows of the tuning set.

**Answer keys** (FY26 / FY25 consolidated revenue from operations, ₹ crore; shares are of FY26 segment revenue)

| Symbol | Printed unit | Revenue FY26 / FY25 | Businesses (FY26 share) | Source pages |
| --- | --- | --- | --- | --- |
| ADFFOODS | lakh | 683.23 / 589.58 | Processed & preserved foods 85%; Distribution 15% | P&L p230, segment p269 |
| ADVAIT | lakh | 714.52 / 397.66 | Power transmission service 63%; New & renewable energy 37% | P&L p288, segment p331 |
| ASTRAMICRO | lakh | 1,162.80 / 1,051.18 | RF & microwave defence electronics 100% (products 94%, services 6%) | P&L p282, segment p326, revenue p315 |
| EVERVIE | lakh | 89.71 / 27.20 | Health care services 63%; Real estate 37% | P&L p158, segment p222 |
| FCL | lakh | 772.23 / 533.33 | Speciality chemicals 100% | P&L p220, revenue p243 |
| GMDCLTD | crore | 2,653.38 / 2,850.84 | Mining 92%; Power 8% (BRSR: lignite 87%, bauxite 5%) | P&L p284, segment p328 |
| NIYOGIN | lakh | 286.93 / 303.98 | Technology activities 51%; Financing activities 49% | P&L p153, segment p192 |
| OSELDEVICE | lakh | 292.67 / 186.47 | Hearing aids 42%; LED displays 41%; Mobile handsets 17% | P&L p140, MD&A p90 (image) |
| PAISALO | lakh | 943.70 / 771.11 | NBFC lending 100% | P&L p144 |
| PATELENG | million | 5,102.74 / 5,093.36 | EPC 99.9%; Real estate 0.1% | P&L p71, segment p94 |
| RELIANCE | crore | 10,75,675 / 9,80,136 | O2C 56%; Retail 31%; Others 6%; Digital 5%; Oil & gas 2% | P&L p140, segment p168–169 |
| RENUKA | million | 9,168.93 / 10,914.27 | Sugar refinery 67%; Sugar milling 20%; Distillery 10%; Trading 2%; Co-gen 1%; Engineering 0.3%; Other 0.2% | P&L p194, segment p279 |
| RIRPOWER | lakh | 90.87 / 86.21 | Semiconductor devices 44%; Rectifier assemblies 29%; Other 21%; Traded 6% | P&L p126, revenue p146 |
| RTNPOWER | crore | 2,991.36 / 3,283.83 | Thermal power 100% | P&L p199, revenue p230 |
| SHUKRAPHAR | lakh | 56.71 / 32.59 | Products 70%; Commission 23%; Services 7% | P&L p141, revenue p155 |
| SMSPHARMA | lakh | 886.87 / 782.75 | APIs and intermediates 100% | P&L p182, revenue p218 |
| SOUTHBANK | crore | 11,855.27 / 11,226.29 (total income) | Other retail 38%; Corporate 29%; Treasury 22%; Digital retail 7%; Other banking 4% | P&L p468, segment p500–501 |
| SUTLEJTEX | crore | 2,575.49 / 2,676.76 | Yarn 93%; Home textiles 7% | P&L p244, segment p294–295 |
| TARIL | crore | 2,508.80 / 2,019.39 | Transformers & reactors 100% | P&L p218, revenue p248 |
| YATHARTH | million | 1,207.17 / 885.62 | Hospitals 100% | P&L p216, revenue p251 |
| ZTECH | rupee | 155.79 / 94.40 (standalone) | Theme parks 72%; Other (engineering + chemical recovery) 28% | segment p80, MD&A p9 |

**What the reports showed.** Only 12 of 21 have a multi-business segment note. For the other 9 the business split, if any, comes from the revenue note (RIRPOWER, SHUKRAPHAR), the MD&A (OSELDEVICE) or BRSR (GMDCLTD, SUTLEJTEX give finer splits than their segments). Units vary across five kinds (lakh 12, crore 6, million 3, thousands, plain rupees), so unit handling decides total revenue accuracy more than anything else.

**New failure patterns and the rule for each**

| Pattern | Seen in | Rule (step) |
| --- | --- | --- |
| Column headers come out in a different order from the numbers | GMDCLTD p328 | Assign every number to a column by x-position of the header words, never by text order (4.2) |
| Blank cell has no dash, so values shift left | SUTLEJTEX p294 (“2.81 2.81”) | Same x-position rule; a row with fewer numbers than columns is placed by position, else self-check fails (4.2, 4.3) |
| Years are rows, not columns | ADFFOODS p269 | Recognise `2025-26` / `2024-25` as a row label and pivot (4.2) |
| Two-row header: segment then year, 20 number columns | RENUKA p279 | Build header as a tree from two header rows; span each top cell over the columns under it (4.2) |
| Segment revenue sums to total income, not revenue from operations | ADVAIT, NIYOGIN, ZTECH | Self-check against both totals; if it matches total income, record `revenue_basis = total_income`, keep shares, and use the P&L line for total revenue (4.3, 4.5) |
| Several revenue rows per segment (external, gross of GST, net incl. inter-segment) | RELIANCE, RENUKA, GMDCLTD | Prefer the external row that adds to a printed total; never use rows that include inter-segment sales (4.4) |
| Indian and international digit grouping in one note | RELIANCE (6,58,991 vs 625,928) | Parser accepts both groupings everywhere (numbers.py) |
| Unit differs between P&L and segment note | SOUTHBANK (thousands vs crore) | Unit is per table, from the nearest unit line above it or the page header; cross-check P&L total vs segment total after conversion (4.5) |
| No unit printed, plain rupees | ZTECH | If no unit and values have 9+ digits, unit = rupee; flag `unit_inferred` (4.5) |
| ₹ extracted as C, H, I or backtick | ADVAIT, GMDCLTD, RELIANCE, PATELENG, TARIL | Already in Step 1; confirmed in 5 of 21 |
| fi/fl ligatures dropped or broken | TARIL (1,956), GMDCLTD (343: “identied”, “Prot”) | Normalise ligatures, then repair known dropped-ligature words from a small dictionary (Step 1) |
| Board’s report summary table looks like a P&L | ADFFOODS, ASTRAMICRO, GMDCLTD, TARIL, RTNPOWER | The P&L must have a Notes reference column next to its first lines (4.4) |
| P&L page with no title and no “Total income” line | RTNPOWER p123, p199 | Detect the P&L by its rows (revenue, other income, finance costs, depreciation, profit before tax), not by its title (Step 2) |
| Bank statements | SOUTHBANK | Bank vocabulary: interest earned, interest expended, operating expenses; total revenue = interest earned + other income (Step 2, 4.4) |
| Business split only in an image | OSELDEVICE MD&A p90, FCL pp2–31 | OCR any picked page whose text layer is empty or shorter than its images suggest; OCR numbers are `low` confidence and must reconcile (Step 1) |
| OCR misreads ₹ as 2 | OSELDEVICE (“₹49.8” → “249.8”) | Accept OCR values only if they add up to the printed total within 1%, or share × total agrees (4.3) |
| MD&A names more businesses than the segment note | ZTECH (3 vs 2), OSELDEVICE (3 vs 1) | Businesses come from segment note + MD&A + revenue note; a business with no own figure is kept with `revenue = null` under its parent (Step 3, AI step) |
| Geography split mistaken for business split | SMSPHARMA, ASTRAMICRO | Label tables with only geography row names (India / outside India / domestic / export) as `geography` (4.4) |
| MD&A quotes standalone figures | TARIL (2,395.49 vs 2,508.80) | Total revenue only from the consolidated P&L when it exists (4.5) |
| Notes heading printed after its table | TARIL p248 | Link a table to the nearest note heading above or below it on the same page (Step 2) |
| Two printed pages per PDF page | PAISALO 166/168, PATELENG 128/143, RELIANCE 145/187 | Split spreads before anything else; keep printed page numbers for both halves (Step 1) |
| Report itself does not add up | RTNPOWER (2,991.96 vs 2,991.36) | Self-check tolerance stays at 0.1%; anything outside is flagged, not silently corrected (4.3) |
| Signed cover letter or digital-signature page first | SHUKRAPHAR, most SME files | Skip pages before the first page with a section label (Step 2) |

**Measured on the 21 reports** with a small prototype of the Step 2 and Step 4 rules:

- Segment note page found: 12 of 12.
- Consolidated P&L page picked: 14 of 21 with title and keywords only, 21 of 21 after adding the Notes column test, the title check and bank vocabulary.
- GMDCLTD and SUTLEJTEX columns come out right only when numbers are placed by x-position.
- Bookmarks exist in 9 of 21 PDFs and are deep enough to use in only 3 (TARIL, OSELDEVICE, PAISALO), so running headers and note headings must carry the structure map.

**Changes to the build order**: every acceptance test in step 4 (tables) and step 6 (coverage) also runs on these 21 reports. Step 6 passes only if all 21 reach `complete`, except OSELDEVICE and FCL, which must reach `complete` after OCR.

## Current extract.py on the 21 reports, and what to change

The owner’s current `extract.py` (keyword scoring, `plan_pages`, `page_text_for_ai`) was run unchanged on the 21 reports with its own budget (25 pages, 15,000 tokens). The four changes below were then prototyped on top of it and measured the same way. `tests/test21.py` (supplied with this doc) is the test that produced these numbers.

| Measure | Current code | With R1–R4 |
| --- | --- | --- |
| Key pages kept (consolidated P&L, segment note, revenue note): 42 | 26 (62%) | 42 (100%) |
| Answer figures present in the pages file: 136 | 124 (91%) | 136 (100%) |
| Segment tables read intact (all business figures on their row): 13 | 11 | 13 |
| Business revenue resolved by code, FY26 + FY25: 22 | 17 | 22 |
| `pytest tests/test21.py` | 58 passed, 18 failed, 22 skipped | 98 passed |
| Tokens per report | \~14,700 | \~14,700 |

**Why the current code misses.** Keyword scoring ranks pages by how many phrases they contain, so the pages that hold the answer (the consolidated P&L, and sometimes the segment note) lose to wordy MD&A pages. `fs_sections` needs the exact title “statement of profit and loss” at the start of a line, which fails for “PROFIT & LOSS STATEMENT” (PAISALO), bank accounts (SOUTHBANK), untitled pages (RTNPOWER) and spreads (PATELENG). The layout code assumes all text is horizontal, but 152 pages in 20 of the 21 reports are printed sideways, including the segment tables of RENUKA and SOUTHBANK. Those come out with labels and numbers scrambled.

**How the right revenue for each business is found.** The AI should never be the one to pick or add up the numbers. The rule that worked on all 22 cases:

1. Take the total revenue from the consolidated P&L (Revenue from operations; for a bank, interest earned + other income), and also total income.
2. On the segment page and the page after it, find a row labelled revenue, sales, turnover or external (not inter-segment, result, assets) that contains one of those totals.
3. The figures just before that total on the same row are the business revenues if they add up to it (to 0.01%). If the table repeats each segment for two years, step over every second figure. If the table has one business per row, use the rows above the total row instead.
4. Record which total matched (`revenue_basis = revenue_from_operations` or `total_income`), the unit, and the page. The AI receives these figures as facts and only names and classifies the businesses.
5. If nothing adds up, the company is `needs_review` with reason “segment table does not reconcile”. No figure is guessed.

For single-segment companies the same rule runs on the revenue note (RIRPOWER, SHUKRAPHAR product rows). If that finds nothing, the business is the whole company at 100%, and BRSR product shares are kept as a secondary split.

**Recommended changes**, in priority order. Each one names the test that proves it.

| # | Change in extract.py | Why (seen in) | Proven by |
| --- | --- | --- | --- |
| R1 | In `_page_lines`, read each line’s `dir`. When most lines on a page are vertical, rotate their boxes into a normal frame (bottom-to-top text: x = page height − y1, y = x0). Never treat a sideways page as a spread. | 152 sideways pages; RENUKA p279, SOUTHBANK p500 scrambled | test\_segment\_table\_read |
| R2 | Before keyword ranking, `plan_pages` adds three must-have pages. (a) The P&L: a page after the auditor’s report with revenue + other income + finance costs + depreciation + profit before tax rows, EPS on it or the next page, and a Notes column. Prefer the one with “consolidated” in the 40 lines above the revenue row; never a page saying “previously reported”. (b) The revenue note, found by the note number in the P&L’s revenue row. (c) The first segment page after that P&L whose revenue row has 3+ figures, plus the next page if it continues. | P&L missed in 13 of 21; PAISALO, RTNPOWER, SOUTHBANK lost entirely | test\_key\_pages\_chosen |
| R3 | In `_layout_half`, split a cell that holds several numbers separated by spaces (“16,549.10 30,901.86”) into separate cells. | NIYOGIN FY25 | test\_revenue\_resolved |
| R4 | Keep empty cells in place. For each table block (a run of number rows), take the right edges of the number cells as column anchors. Write each row with one cell per anchor and `·` for an empty one. Dashes are placed by their centre. | SUTLEJTEX inter-segment “2.81 2.81” was ambiguous | test\_segment\_table\_read |
| R5 | New module `revenue.py` with `resolve_business_revenue(pages, totals)`, using the rule above. Returns values, matched total and method; `None` when nothing reconciles. | the 22 business-revenue checks | test\_revenue\_resolved |
| R6 | Write the unit at the top of every page block in the pages file (`[unit: Rs lakh]`), taken from the nearest unit line on that page or the statement it belongs to. Unit = rupee when the page has none and figures have 9+ digits. | 5 units across 21 reports; YATHARTH millions; SOUTHBANK thousands vs crore | add to test\_key\_figures\_in\_text |
| R7 | Replace the whole-document `is_scanned` with a per-page check. A picked page whose text layer is empty, or has an image covering most of it, is OCR’d. OCR’d figures are only used if they reconcile with the printed total. | OSELDEVICE MD&A p90, FCL pp2–31 | OSELDEVICE stays `needs_review` until OCR’d split reconciles |
| R8 | Extend `_GLYPHS` with dropped-ligature repairs (“identied” → identified, “Prot” → Profit, “Ofce” → Office) and match statement titles after normalisation. | GMDCLTD 343, TARIL 1,956 broken glyphs | test\_key\_pages\_chosen (TARIL, GMDCLTD) |

**Notes for the build.**

- R1–R4 change `page_text_for_ai` and `plan_pages` only, so the AI step, the pages-file format and the importer stay as they are.
- R2 replaces the job `fs_sections` does today. Keep `fs_sections` only for skipping standalone pages.
- The blank-cell marker from R4 shows up about 6,000 times across the 21 reports. Most of these are real empty cells in balance sheets and schedules, but tables outside the picked pages were not checked, so R4 must keep the test21 run green.
- The keyword groups stay as the fallback that fills the rest of the budget.

## Build order and acceptance tests

Build in eight steps; each ends with tests on the six companies already examined (PETRONET, TATAPOWER, LAURUSLABS, 3IINFOLTD, FORTIS, VOLTAS) before the next starts.

1. **Numbers and units** (`numbers.py`). Tests: `1,27,624.66` → 127624.66; `(16.91)` → −16.91; `-` and `Nil` → 0; `0.01*` → 0.01; lakh→crore ÷100, million→crore ÷10; `I5,554` → 5554 with unit Rs.
2. **Clean text and layout** (`clean.py`, `layout.py`, `pages_all`). Tests: broken glyphs, letter-spaced runs, margin numbers and prose-as-table rows = 0 on all six; TATAPOWER FY26 p121 never puts prose and the Hydros figures on one line.
3. **Structure map** (`structure.py`). Tests: for each of the six, `mdna`, `consolidated_fs` and `consolidated_notes` page ranges correct (owner checks once and freezes them as fixtures); note index contains PETRONET note 28 Revenue from operations and note 38 Segment information, TATAPOWER note 46 Segment Reporting (p321–322), LAURUSLABS FY25 note 31 Segment reporting (p289).
4. **Tables** (`tables.py`). Tests: PETRONET FY25 note 28 and TATAPOWER FY26 note 46 parse with `check = passed`; TATAPOWER external segment revenue FY26 = 7,588.64 / 14,330.17 / 41,338.59 / 358.21; VOLTAS FY26 segment table (p181) passes; FORTIS amounts in lakhs converted to crore; tables of type `related_party`, `lease`, `net_assets_statement`, `struck_off` never kept.
5. **Picking and evidence pack** (`pick.py`, `pack.py`). Tests: PETRONET evidence includes the revenue note both years; LAURUSLABS FY26 includes p55; TATAPOWER FY26 includes the MD&A business tables after p121; no evidence pack includes an auditor, CARO, governance, related-party or accounting-policy page; tokens ≤ 20,000.
6. **Coverage report** (`coverage.py`). Tests: all six reach `complete`; a test PDF with the segment note removed gives `needs_review` with reason C2.
7. **Meaning search and KPIs** (`semantic.py`, `kpis.py`). Tests: a synthetic page “Our verticals: Hospitality contributed Rs 3,200 Cr and Real Estate Rs 410 Cr” is found; TATAPOWER FY26 KPIs include Rooftop revenue 4,759 / 2,210 and RE generation sales 10,466 MUs.
8. **AI step and importer changes**, then the **Accuracy programme** on the Drive test set.

**Comparison run**: after step 6, run legacy and new extraction on the same 11 files and print pages, tokens, noise pages and coverage side by side. The new extractor must use fewer noise tokens and find every key page listed above.
