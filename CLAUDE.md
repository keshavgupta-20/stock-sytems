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
   business. Ignore "Unallocated", "Eliminations" and treasury/investment
   income.
   - "Others" / "Other operating revenue" / the part of total revenue no
     named business explains: list it ONCE as business_name "Others" with
     "revenue_basis": "residual", "revenue_table": "residual",
     "as_printed": null, revenue_page = total_revenue_page and path
     [{"level": 1, "name": "Other Businesses", "new": true}]. The importer
     computes it as total revenue minus the other businesses (both years)
     and puts it in the company's Other Businesses bucket: shown on the
     stock page, never a sector or sub-sector. Never invent a split of it.
   - Other businesses (the "Others" rest plus any business placed there
     because no sector fits it) must
     stay UNDER 5% of total revenue. At 5% or more the importer puts the
     company on hold. Before writing, split the rest into named businesses:
     first from the report (step 6), then from an external source (step 4).
   - When the report gives separate revenue for parts of a business (e.g.
     API and FDF, Small molecules and Bio), list each part as its own
     business, not one combined business.
   - Set "is_main_business": true on exactly one business: the one the
     report presents as the company's main business (largest, or described
     first as its core), even when its revenue is not printed.
   - Size does not matter: a small business (even under 2%) is classified
     like any other, into an existing node or a NEW one (step 3). Only a
     business whose sector cannot be found goes to "Other businesses";
     give it the path [{"level": 1, "name": "Other Businesses", "new": true}]
     and say why in needs_owner if it is a real business.
   - A business with no printed revenue: give it an EXISTING node only. If
     no existing node fits, still give the nearest existing path; the
     importer puts it in "Other businesses". Never create a node for it.
3. For each business, walk the tree from level 1 down:
   - The tree has exactly 3 levels everywhere: Sector > Industry >
     Sub-industry. Never go deeper than level 3.
   - At each level, look at the children of the node chosen above
     (level 1: nodes with parent_id null).
   - REUSE BEFORE CREATE. Choose an existing node when it covers the
     business, even if the words differ or the node is a little broader
     (e.g. a hose maker goes in "Industrial Hoses and Fittings", a
     bellows maker too). Check aliases. A near fit is a fit.
   - Create a NEW entry only when no existing node at that level covers
     the business. Then every level below it must also be NEW. Check
     pending_proposals first and reuse the same name if one fits.
   - On the first NEW entry of a path, set "closest" to the ids of the 3
     closest existing nodes at that level (all of them if there are fewer)
     and "why_not_closest" to one line saying why none of them fits. The
     importer refuses a NEW entry without both.
   - Never place a business in a catch-all ("General Trading", "Other
     Services", "Miscellaneous"). A slice with no real business behind it
     goes to "Other businesses" (see step 2).
   - If a business cannot be placed in the tree with confidence, still
     write the file, and set the top-level "needs_owner" to a one-line
     reason. The import then waits for the owner instead of guessing.
4. Revenue figures. Copy revenue only if the figure is printed in the pages
   file; otherwise use null. For every revenue_cr:
   - Use EXTERNAL revenue (after inter-segment eliminations), revenue_basis
     "external". If the table prints gross segment revenue and an
     inter-segment figure PER SEGMENT, revenue_cr = gross - inter-segment and
     as_printed shows both numbers, e.g. "11,635.93 - 4,047.29". Use
     revenue_basis "gross" only when no per-segment inter-segment figure is
     printed (none at all, or one total elimination line).
   - Take all business figures from ONE table, in this priority:
     segment note > revenue note (disaggregation of revenue) > MD&A.
     Set revenue_table to "segment_note", "revenue_note" or "mdna". Do not
     mix in a subsidiary figure or a figure from another table.
   - as_printed: the number exactly as printed on revenue_page (e.g.
     "21,809.19"); unit_printed: crore, lakh, million, billion, thousand or
     rupees. revenue_cr is the converted value (lakh / 100, million / 10).
     The importer checks that as_printed is on that page and converts to
     revenue_cr within 0.5%.
   - External source, only when the report does not split a part of revenue
     and Other businesses would otherwise be 5% or more: look it up in the
     company's investor presentation, quarterly results segment table, BSE
     filings or official website (web search / web fetch; NSE pages may be
     blocked, use BSE). Use it only for the SAME fiscal year, the same basis
     (consolidated or standalone) and revenue, never profit. For each such
     business set "revenue_table": "external", "source_url" to the https
     address of the page or PDF, as_printed exactly as written there,
     unit_printed, revenue_page null and evidence_page the report page that
     names the business (or the total revenue page). Figures printed in the
     report always win; never mix an external figure with a report figure
     for the same business, and never add external figures up to more than
     total revenue minus the report's businesses. The importer flags them as
     external_figure and links the source on the stock page. If no reliable
     source gives the split, leave the rest as "Others" (the import waits
     for the owner).
   - Pages headed "(OCR)" were read from a scan by OCR; "(OCR of pictures)"
     pages had text added from pictures (charts, tables pasted as images).
     OCR can drop a decimal point or misread a digit ("8149" for 81.49):
     check each figure against its row and the table total before using it,
     and copy as_printed exactly as it appears in the OCR text.
5. Prefer consolidated figures. Use the fiscal year in the queue line
   (FY26 = year ended 31 March 2026).
   ALWAYS copy the PREVIOUS-year figure printed in the comparative column of
   the same table: total revenue from operations -> total_revenue_prev_cr
   and total_revenue_prev_page; each business -> revenue_prev_cr and
   revenue_prev_page. If it is not printed, set revenue_prev_cr null and say
   why in revenue_prev_note. Current-year total goes in total_revenue_cr and
   total_revenue_page. Revenue only; never profit for these fields.
   - If the pages file header has "# TOTAL_REVENUE_SOURCE: screener", the report
     has no statement of profit and loss (not even after OCR). Copy the two
     figures on its "# SCREENER_PNL:" line into total_revenue_cr and
     total_revenue_prev_cr (null when it says "not on Screener"), set
     total_revenue_page and total_revenue_prev_page to null and set
     "total_revenue_source": "screener". The importer checks them against
     data/<SYMBOL>/screener_pnl_<FY>.json. Business figures still come from
     the report's pages (or an external source, step 4). Without that header
     line, never use this field.
6. Check before writing:
   - coverage = sum of business revenue / total revenue. If coverage is
     below 90%, search again: run `python cli.py pages <SYMBOL> <FY> --find
     "<regex>"` (e.g. "segment|divisional|revenue mix|product wise") to find
     pages of the full PDF that were not extracted, add the useful ones with
     `python cli.py pages <SYMBOL> <FY> --add <n>`, read them, and fill the
     missing figures.
   - Other businesses share = ("Others" rest + businesses placed in Other
     Businesses) / total.
     If it is 5% or more, search the report again the same way (e.g. "product
     wise|sale of products|revenue from operations comprises|geograph|
     disaggregat"), then an external source (step 4). Say in
     checks.brsr_mismatches what you searched when the rest stays 5% or more.
   - Fill "checks": sum_vs_total_pct_diff = (sum of business revenue - total)
     / total * 100; brsr_mismatches = differences from the BRSR business
     list or other tables; unit_issues = any unit doubts.
7. Write data/<SYMBOL>/businesses_<FY>.json, valid against the schema.
8. Remove the line from queue.txt. Continue with the next line.

## Naming rules for new nodes
- Title Case, plural nouns for product categories ("Tractors", "Cranes").
- No company names, brand names or the word "Segment".
- Generic names that many companies would share, never a description of
  one company: "Apparel Brands", not "Branded Menswear and Casualwear";
  "Hotels and Resorts", not "Luxury and Upscale Hotels"; "Processed Foods",
  not "Ready Meals and Ethnic Foods". Ask: would 10 other listed companies
  fit here? If not, use the broader existing node.
- Level 1 names are broad industries (e.g. Automobiles, NBFC, Textiles,
  Pharmaceuticals, Capital Goods). Keep under 30 sectors overall.
- Give every new node a one-line description. On the first new level, list
  the 3 closest existing node ids in "closest" and say in "why_not_closest"
  why none fits (see step 3).

## Never
- Never invent a revenue number or page number.
- Never use a node id that is not in taxonomy.json.
- Never edit taxonomy.json, the database or any code. (`cli.py pages` only
  adds report pages to the pages file; that is allowed.)
- Never add up businesses from different tables (except external figures
  for the part the report does not split, step 4), and never use gross
  segment revenue when the inter-segment figure is printed.
