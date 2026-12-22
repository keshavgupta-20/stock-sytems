# Stock Sectors on Azure

Four Ubuntu 24.04 VMs in three regions (the free-trial limit is 4 vCPU per region):

```
 Laptop ──(Bastion SSH tunnel)──► http://localhost:3000

 Central India (hub VNet 10.40.0.0/22)
 ├─ leader   10.40.0.4   D2s_v5  Express UI 127.0.0.1:3000 ─┐  OCR leader (python)
 │                                                          │   ├─ Blob annual-reports (PDF parts)
 │                                       /api + /internal   │   ├─ Service Bus ocr-tasks  ─────────┐
 ├─ database 10.40.0.36  D2s_v5  FastAPI :8000 ◄────────────┘   └─ Service Bus ocr-results ◄─────┐ │
 │     SQLite, data/, fetch, holds, import; applies worker results (data disk /srv)         │ │
 ├─ Blob Storage (private endpoint), Service Bus, Bastion, Log Analytics                        │ │
 │                                                                                              │ │
 South India (spoke 10.41.0.0/24, peered)   ocrvm-01 D4s_v5  checks + OCR + extraction ─────────┤ │
 East Asia   (spoke 10.42.0.0/24, peered)   ocrvm-02 D4s_v5  checks + OCR + extraction ─────────┘◄┘
```

| VM | Runs | Has |
|---|---|---|
| leader | Express UI gateway (proxies `/api` to the database VM) and the OCR leader (publishes tasks, checks results) | no database, no report files |
| database | FastAPI, the jobs (fetch, import), SQLite, report files; sends each report to a worker and records the outcome (stages, holds, pages files) | the only copy of the data (data disk) |
| ocrvm-01 / 02 | the whole extraction of a report: checks V1-V6, Tesseract OCR, page selection, pages file (DESIGN.md) | nothing but scratch files |

| Document | Use it for |
|---|---|
| [DESIGN.md](DESIGN.md) | how remote OCR and the leader/database split work |
| [DEPLOYMENT.md](DEPLOYMENT.md) | first deployment after an approved `terraform apply` |
| [AUTO_UPDATE.md](AUTO_UPDATE.md) | merge to main and the 4 VMs update themselves (CI-gated, database first, rollback) |
| [MIGRATION.md](MIGRATION.md) | moving the database and data from the laptop to the database VM |
| [OPERATIONS.md](OPERATIONS.md) | daily batch, monitoring, failures, safe shutdown, backups, cost |
| [RETURN_TO_LAPTOP.md](RETURN_TO_LAPTOP.md) | bringing everything back to the laptop |
| [BENCHMARK_PLAN.md](BENCHMARK_PLAN.md) | the pilot and benchmark before the full batch |
| [../../infra/terraform/README.md](../../infra/terraform/README.md) | infrastructure, plan review, approval |

Local mode is unchanged: `ocr.backend: local` (the default) runs Tesseract on the laptop
exactly as before, and `azure.role: single` (the default) keeps everything in one process.

**Free trial:** the subscription stops when the trial ends (30 days or the credit used,
whichever comes first). Keep the laptop copy of the data until you have brought the data
back ([RETURN_TO_LAPTOP.md](RETURN_TO_LAPTOP.md)).
