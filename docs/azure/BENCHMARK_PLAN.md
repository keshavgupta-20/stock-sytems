# Pilot and benchmark plan

**Not run yet.** It needs the approved infrastructure. Record results in a copy of the
table at the end.

## Pilot

1. 5 reports: 2 fully scanned, 2 with picture tables, 1 born-digital (no OCR expected).
2. Run them on the laptop with `ocr.backend: local`, keep the pages files and
   `businesses` results, then move each report's OCR cache aside (`data\<SYMBOL>\ocr_<FY>.json`, otherwise
   the cached pages are reused and no task is sent) and re-extract them
   (`python cli.py extract --force`) with `ocr.backend: azure`.
3. Pass when:
   - pages files are identical or differ only where Tesseract itself is
     non-deterministic (compare with `fc`), and the selected pages are the same;
   - no hold other than those the local run also produced;
   - `cli.py ocr status`: no failed/dead-letter tasks; each task ran once (no duplicate
     OCR: `attempt_count` 1);
   - killing the worker mid-task (`systemctl kill`) and restarting the database VM or the leader
     mid-batch both end with the same result.

## Benchmark (2 workers, South India + East Asia)

- 50 reports with OCR, `task_batch_pages` 3, `OCR_WORKER_CONCURRENCY` 3 (then try 2 and
  `task_batch_pages` 5).
- Measure: wall time of the batch, pages/minute per worker, worker CPU (Log Analytics
  Perf), task wait time (published → started), cost per 100 reports (VM hours × price).
- Compare with the laptop's pages/minute on the same reports.

| Run | Workers | Concurrency | Batch pages | Reports | OCR pages | Wall time | Pages/min | Failed tasks | Notes |
|---|---|---|---|---|---|---|---|---|---|
| | | | | | | | | | |
