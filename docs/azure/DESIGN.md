# Remote OCR design

## Whole-report extraction on the workers (default)

With `ocr.remote.extract_on_worker: true` (the default), an OCR worker extracts a whole
report, not just pages. The database VM keeps only the bookkeeping:

| Step | Where |
|---|---|
| fetch (NSE, then Screener fallback) | database VM (it owns `data/` and the database; outbound through the Central India NAT) |
| checks V1-V6, OCR of scanned pages and pictures, page selection, `pages_<FY>.txt`, `selection_<FY>.csv`, `ocr_<FY>.json` | **OCR worker** (`python -m stocksectors.remote_extract`, a separate process per report) |
| holds, stages, import, classification files | database VM |

How one report goes (`remote_extract.py`):

1. `holds.check_and_extract` on the database VM builds one `extract` task: every PDF part
   (file name, SHA-256, blob), the company name and series, the size NSE announced, the
   other year's page count, the NSE link, and the settings that change the outcome. The
   existing OCR cache is sent along, so pages read before are not read again.
2. The task goes through `ocr_tasks` and the queues like a page task (the leader uploads
   the parts through `/internal/ocr/tasks/{id}/part?part=N` and the cache with
   `?part=cache`). The report waits in `ocr_pending` / `ocr_processing`, never a hold.
3. The worker downloads the parts, checks each SHA-256 (a changed file is a failed
   result, never extracted), and runs the same `run_steps` as the laptop against a
   throw-away SQLite file holding only this company. It returns the outcome (checks
   failed, extraction error, or the stage reached) and the files it wrote.
4. `drain_ocr_pending` on the database VM writes those files into `data/<SYMBOL>/` (only
   plain file names of that year, never a PDF), sets the stage, and makes the holds
   exactly as a local run would. A job that fails on every delivery becomes an
   `extract_failed` hold; `cli.py resume` plans a fresh job.

The job key covers the PDFs, the context, the settings and the code version, so a job is
never sent twice and a result from other inputs is never applied. `test_remote_extract.py`
checks that a worker-extracted report gives byte-for-byte the files, stage and holds of
a local run.

Per worker VM, `OCR_EXTRACT_CONCURRENCY` (default 1) extractions run at a time, each
reading pages with `OCR_EXTRACT_PROCESSES` Tesseract processes (default: every vCPU);
`OCR_EXTRACT_TIMEOUT_SECONDS` (default 5400) stops a stuck one. Set
`extract_on_worker: false` to go back to page-only OCR tasks (below), where the database
VM extracts.

## Split of the OCR step (page OCR tasks)

`ocr.fill()` used to run Tesseract inline. It is now three steps:

1. **plan** (`ocr.plan_ocr`): from the native text, decide which pages need OCR and in
   which mode (`full` page for scanned pages, `pictures` for pages whose text is in
   images), skipping pages already in the cache for the same PDF (SHA-256), language,
   DPI and OCR profile version.
2. **execute**: `ocr.backend: local` runs Tesseract here (`execute_ocr_local`, as before);
   `ocr.backend: azure` hands the plan to the coordinator (`execute_ocr_remote`).
3. **merge** (`merge_ocr_results`): always on the coordinator, same rules as before
   (OCR text replaces a page only when it adds enough; picture text is appended).

The worker never decides anything about a report; it returns text for pages.

`ReportContext` (src/stocksectors/report_context.py) reads the native text once per
report and gives validation and extraction their own copies, so one report is opened once.

## Tasks

The coordinator splits a report's OCR plan into tasks of `ocr.remote.task_batch_pages`
pages, uploads one PDF part per source part to
`annual-reports/{symbol}/{fy}/{fingerprint}/part-NNN.pdf` and publishes a task message:
ids, blob reference, SHA-256, page numbers, mode, DPI, language, profile version. **No
PDF bytes and no OCR text ever go through Service Bus.**

`ocr_tasks` (SQLite, coordinator only) is the source of truth: one row per task with an
idempotency key = SHA-256 of (source SHA-256, report fingerprint, part, pages, mode, DPI,
language, profile). Re-planning the same work finds the existing row instead of making a
new task. Statuses: `pending → published → processing → completed | failed | dead_letter
| cancelled`.

## Worker

`python -m stocksectors.ocr_worker` (systemd on Ubuntu), Peek-Lock with lock renewal:

1. receive; validate the task contract;
2. if a valid result blob already exists → notify and complete (no second OCR);
3. send a `started` notification; download the part; verify SHA-256 (mismatch → `failed`
   result, never OCR of the wrong file);
4. OCR each page with the same `ocr.ocr_page` code as local mode;
5. page errors: abandon (redelivery) while deliveries remain, then return `partial` with
   the error per page;
6. write the result JSON to `ocr-results/...`, then send the notification, then complete
   the message. A crash anywhere before "complete" only causes a redelivery, and step 2
   makes that cheap.

Workers send a heartbeat blob every 30 s (`ocr-results/_heartbeats/<worker>.json`).

## Leader and database VMs (azure.role)

| role | where | what the coordinator does there |
|---|---|---|
| `single` | laptop, tests, emulator | everything below in one process |
| `database` | database VM | plans tasks and records them in `ocr_tasks` (no publishing), waits, merges results; serves `/internal/ocr` to the leader; never touches the queues |
| `leader` | leader VM | the queue side: publishes, applies notifications, reconciles dead letters, republishes; reads/writes task state through `/internal/ocr` (`task_store.HttpTaskStore`) |

`/internal/ocr` (api/internal.py) is not under `/api`, so the UI gateway never forwards
it. It answers only on the database VM, only to the addresses in `azure.leader_ips`
(`STOCKSECTORS_LEADER_IPS`), and the network security group lets only the leader's fixed
IP reach the API port. The leader may change only the status/worker/result columns of a
task. To publish a task the leader downloads its PDF part from the database VM
(`/internal/ocr/tasks/{id}/part`, refused with 410 when the PDF changed since planning:
the task is then cancelled) and uploads it to Blob Storage once.

The leader reports its state every 10 s; `/api/ocr/status` and the Jobs page show it
("Leader ok / stale / none"). If the database VM is down the leader just retries; if the
leader is down tasks stay `pending` in SQLite and are published when it is back.

## Coordinator

`azure_cloud/coordinator.py`; in role `single` it runs inside the API process (background
pump) and in `cli.py extract` / `cli.py ocr drain`; on Azure the queue side runs on the
leader (`python -m stocksectors.ocr_leader`):

- publishes `pending` rows (retries after outages; nothing is lost while Service Bus or
  Blob is down: rows stay `pending`);
- reads notifications, checks each result (contract, task id, pages, SHA-256, profile)
  and rejects invalid ones (task goes back to `pending`; after
  `max_application_attempts` it becomes `dead_letter`);
- reconciles the tasks dead-letter queue into `dead_letter` rows;
- republishes tasks stuck in `published` longer than `republish_after_seconds`.

A report waiting for workers gets the **transient** pipeline stage `ocr_pending` (tasks
not started) or `ocr_processing` (some started). These are **not holds** and need no owner
action. When all tasks of the report are finished, the drain phase re-runs
`check_and_extract` for it, which now finds every page in the cache.

If OCR finally fails (dead letter / failed), the report gets the same treatment as a
local OCR failure: the existing `needs_ocr` hold, with the reason. There is **no silent
fallback to local Tesseract** in Azure mode.

## Restart safety

Everything needed to continue is in SQLite (`ocr_tasks`, `pipeline_status`) and in Blob
(result JSON). After a coordinator restart the API resumes the pump and drain. Jobs are
now recorded in `processing_runs` / `processing_run_events`; a run that was running when
the process died is shown as `interrupted`.

## Status

- `GET /api/ocr/status`, Jobs page and Dashboard panel: task counts, workers (last
  heartbeat), reports waiting, failed tasks, "Finish waiting OCR" and "Retry failed".
- CLI: `python cli.py ocr status|drain|retry-failed [--symbol S --fy FY] [--json]`.
- `python scripts/ocr_worker_health.py coordinator|worker`.

## Settings

`config.yaml`:

```yaml
ocr:
  backend: azure                # local (default) | azure
  remote:
    task_batch_pages: 3
    max_concurrent_tasks_per_vm: 2
    task_wait_timeout_seconds: 1800
    result_poll_interval_seconds: 2
    max_application_attempts: 5
    republish_after_seconds: 7200
    heartbeat_stale_seconds: 180
azure:
  enabled: true
  storage_account_url: https://<account>.blob.core.windows.net
  service_bus_namespace: <namespace>.servicebus.windows.net
  role: database                # single | database | leader
  database_api_url: ""          # leader: http://10.40.0.36:8000
  leader_ips: 10.40.0.4         # database: who may call /internal/ocr
```

Environment variables override the file (`AZURE_STORAGE_ACCOUNT_URL`,
`AZURE_SERVICEBUS_NAMESPACE`, `AZURE_*_CONTAINER`, `AZURE_OCR_TASK_QUEUE`,
`AZURE_OCR_RESULT_QUEUE`, `STOCKSECTORS_AZURE_ENABLED`, `STOCKSECTORS_ROLE`,
`STOCKSECTORS_DATABASE_API`, `STOCKSECTORS_LEADER_IPS`, and `STOCKSECTORS_OCR_BACKEND` for
`ocr.backend`). The install scripts put them in `/etc/stocksectors/*.env`, so the
repository's config.yaml stays unchanged on the VMs. No keys: authentication is
`DefaultAzureCredential` (the VM's managed identity; `az login` on a laptop).

`STOCKSECTORS_AZURE_EMULATOR_DIR=<folder>` replaces Blob and Service Bus by a folder
(used by the tests and for local trials with `python -m stocksectors.ocr_worker --emulator`).
