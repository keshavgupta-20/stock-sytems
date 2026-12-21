# Operations

Shell access: `Connect-Vm <azure vm name>` from [DEPLOYMENT.md](DEPLOYMENT.md) step 0.
On the database VM, `stocksectors <args>` runs `python cli.py <args>` as the service
account with the right settings (e.g. `stocksectors ocr status`, `stocksectors holds`).

## Start a batch

1. Start the VMs, database first (it holds the data), then leader, then workers:

   ```powershell
   $RG = "rg-stocksectors-batch-cin"
   foreach ($vm in "stocksectors-batch-cin-database", "stocksectors-batch-cin-leader",
                   "stocksectors-batch-sin-ocrvm-01", "stocksectors-batch-eas-ocrvm-02") {
     az vm start -g $RG -n $vm }
   ```

   Every service starts by itself at boot.
2. Open the UI (DEPLOYMENT.md step 4). The Remote OCR panel: Leader ok, workers 2/2.
3. Run the pipeline as usual from the UI. Reports that need OCR show `ocr_pending` /
   `ocr_processing` while the workers read them; the job continues with other reports and
   finishes them in its drain phase.

## Watch

- UI: Jobs page → "Remote OCR" panel; Dashboard panel.
- Database VM: `stocksectors ocr status`; `journalctl -u stocksectors-api -f`;
  `/srv/stocksectors/app/logs/api.log`.
- Leader VM: `journalctl -u stocksectors-leader -f`, `journalctl -u stocksectors-ui -f`.
- Workers: `journalctl -u stocksectors-ocr-worker -f`.
- Log Analytics workspace: syslog and performance counters of all four VMs, Service Bus
  and Blob logs. Alerts: tasks dead-lettered, backlog high, database CPU, storage, budget.

## When something goes wrong

| Symptom | What to do |
|---|---|
| UI shows "Backend not reachable" | database VM stopped or `stocksectors-api` down: `systemctl status stocksectors-api` on it |
| Leader "stale" / "none" | `systemctl status stocksectors-leader` on the leader; tasks wait as `pending`, nothing is lost |
| Reports stay `ocr_pending`, no worker heartbeat | start/restart the workers; `systemctl status stocksectors-ocr-worker` |
| Health check fails with 403 | role assignments missing or still propagating: `terraform output role_assignments` |
| Tasks `dead_letter` / `failed` | `stocksectors ocr status` shows the error; fix the cause, then `stocksectors ocr retry-failed [--symbol S --fy FY]` |
| Report gets a `needs_ocr` hold | same as on the laptop: the OCR failed for good; read the hold reason |
| Service Bus or Blob outage | nothing to do: tasks stay `pending` and are published when it is back |
| Database VM restarted mid-batch | the API resumes; the interrupted run shows as `interrupted`; start the job again, finished OCR is reused |
| Waiting OCR left after a job | UI "Finish waiting reports" or `stocksectors ocr drain` |
| NSE refuses downloads from Azure | its site may block cloud addresses; the Screener fallback still applies; otherwise download on the laptop and upload the PDF in the UI |

## Safe shutdown (end of a batch)

1. Wait until `stocksectors ocr status` shows nothing pending/processing (or accept that
   they continue next time; they are durable).
2. Backup: `sudo systemctl start stocksectors-backup` on the database VM.
3. Deallocate, workers first, database last:

   ```powershell
   foreach ($vm in "stocksectors-batch-sin-ocrvm-01", "stocksectors-batch-eas-ocrvm-02",
                   "stocksectors-batch-cin-leader", "stocksectors-batch-cin-database") {
     az vm deallocate -g $RG -n $vm }
   ```

   A worker stopped mid-task abandons it; Service Bus redelivers it later. Shutting down
   from inside Linux does **not** stop billing; deallocate does.

## Cost (free trial: $200 credit, 30 days)

Billed even while the VMs are deallocated: Bastion Standard (about $0.29/hour, the
largest item), three NAT gateways (about $0.045/hour each), Service Bus Standard, disks,
storage, Log Analytics. The VMs add about $0.6/hour while all four run. Between batches,
to save credit, set `enable_bastion = false` and `enable_nat_gateway = false` and
plan/apply (approval needed); switch them back on before the next batch.

## Backups

- `stocksectors-backup.timer`, daily 23:30 IST: consistent SQLite copy + JSON check report
  to `/srv/stocksectors/backups` (14 days kept) and to the `processing-backups` container.
- On demand: `sudo systemctl start stocksectors-backup`.
- Restore test: download a backup and run `scripts/verify_migration.py db <file> --expect <its .json>`.

## Updating the code

Run the same install script again on each VM with the new `--ref <sha>` (database first;
it refuses to run over local changes to tracked files), then `sudo systemctl restart` the
VM's services. Keep all VMs on one commit (the worker and leader builds show in
`stocksectors ocr status`). Bump `ocr.remote.profile_version` only when OCR output changes
on purpose: that invalidates cached pages.

## Cleanup

`cleanup.auto_after_import` stays `false`. PDF parts and OCR results in Blob expire by
lifecycle rules (30 days by default); the database VM keeps its own OCR cache.
