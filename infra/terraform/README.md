# Stock Sectors on Azure: Terraform

Infrastructure for the batch environment: four Ubuntu 24.04 VMs in three regions (the
free-trial limit is 4 vCPU per region), Blob Storage, Service Bus, monitoring.
Application code and runbooks: [`docs/azure/`](../../docs/azure/README.md).

> **Nothing here has been applied.** `terraform apply` creates billable resources and
> needs the owner's explicit approval for that specific plan. `terraform destroy` is
> never part of routine work.

## Layout

```
infra/terraform/
  modules/
    networking/      hub VNet (primary region): leader + database subnets, NSGs, NAT, Bastion, private DNS
    network-spoke/   one per worker region: VNet, worker subnet, NSG, NAT, peering with the hub, DNS links
    linux-vm/        one Ubuntu VM (role leader / database / worker), optional protected data disk
    storage/         StorageV2 (Entra ID only, no shared keys), 3 containers, lifecycle, private endpoint
    service-bus/     namespace (local auth off), queues ocr-tasks / ocr-results
    identity/        least-privilege RBAC for the VMs' managed identities
    monitoring/      Log Analytics, diagnostics, Azure Monitor Agent + DCR, alerts, budget
  environments/
    batch/           the root module: versions, providers, variables, wiring, outputs
```

| Resource | Region | Default | Notes |
|---|---|---|---|
| leader VM | Central India | `Standard_D2s_v5`, fixed IP 10.40.0.4 | Express UI on 127.0.0.1 + OCR leader; no database |
| database VM | Central India | `Standard_D2s_v5`, fixed IP 10.40.0.36 | API :8000 (leader only), SQLite, report files |
| data disk | Central India | 128 GiB Premium SSD, LUN 0, `prevent_destroy` | `/srv/stocksectors` on the database VM |
| ocrvm-01 | South India | `Standard_D4s_v5` | spoke VNet 10.41.0.0/24 |
| ocrvm-02 | East Asia | `Standard_D4s_v5` | spoke VNet 10.42.0.0/24 |
| Storage | Central India | StorageV2 LRS, no shared keys, versioning, soft delete, private endpoint | `annual-reports`, `ocr-results`, `processing-backups` |
| Service Bus | Central India | Standard, `local_auth_enabled = false` | `ocr-tasks` (lock PT5M, 6 deliveries), `ocr-results` |
| Access | Central India | Azure Bastion Standard | SSH only from the Bastion subnet; reaches the peered worker VNets |
| Outbound | each region | NAT gateway | subnets have default outbound access off |

Inbound rules: SSH from the Bastion subnet; the database API port from the leader's IP
only; everything else denied. No VM has a public IP.

RBAC (identity module), all `principal_type = ServicePrincipal`:

| Identity | Role | Scope |
|---|---|---|
| database | Storage Blob Data Reader | `ocr-results` |
| database | Storage Blob Data Contributor | `processing-backups` |
| leader | Storage Blob Data Contributor | `annual-reports` |
| leader | Storage Blob Data Reader | `ocr-results` |
| leader | Service Bus Data Sender | `ocr-tasks` |
| leader | Service Bus Data Receiver | `ocr-results`; `ocr-tasks` (dead-letter reconciliation only) |
| each worker | Storage Blob Data Reader | `annual-reports` |
| each worker | Storage Blob Data Contributor | `ocr-results` |
| each worker | Service Bus Data Receiver | `ocr-tasks` |
| each worker | Service Bus Data Sender | `ocr-results` |

## Prerequisites

- Terraform >= 1.9 (tested with 1.15.1), Azure CLI, `az login` as someone allowed to
  create resources **and role assignments** (Owner, or Contributor + User Access
  Administrator).
- Quota, per region: `az vm list-usage -l <region> -o table`. This subscription has 4
  vCPU per region; the default layout uses exactly 4 in each of Central India, South
  India and East Asia. Central India allows these sizes only without a zone (`zone = null`).
  West India, Southeast Asia and UAE North do not offer them to this subscription.
- SKU availability: `az vm list-skus -l <region> --size Standard_D4s_v5 -o table`.
- Resource providers registered: Microsoft.Compute, Network, Storage, ServiceBus,
  OperationalInsights, Insights, Consumption.

## Bootstrap remote state (once, by hand)

The state account is **not** managed by this configuration (so a mistake here cannot
delete the state):

```powershell
az group create -n rg-stocksectors-tfstate -l centralindia
az storage account create -n <sttfstate...> -g rg-stocksectors-tfstate -l centralindia `
  --sku Standard_LRS --min-tls-version TLS1_2 --allow-blob-public-access false `
  --allow-shared-key-access false
az storage account blob-service-properties update -n <sttfstate...> -g rg-stocksectors-tfstate `
  --enable-versioning true --enable-delete-retention true --delete-retention-days 30
az storage container create -n tfstate --account-name <sttfstate...> --auth-mode login
az role assignment create --assignee <your-object-id> --role "Storage Blob Data Contributor" `
  --scope $(az storage account show -n <sttfstate...> --query id -o tsv)
```

## Workflow

```powershell
cd infra/terraform/environments/batch
copy terraform.tfvars.example terraform.tfvars   # fill in; git-ignored
copy backend.hcl.example backend.hcl             # fill in; git-ignored

terraform fmt -check -recursive ..\..
terraform init -backend-config=backend.hcl
terraform validate
terraform plan -out tfplan
terraform show -no-color tfplan > plan.txt       # git-ignored; review it
```

Offline check without Azure access: `terraform init -backend=false; terraform validate`.

### Plan review checklist (before asking for apply approval)

- [ ] Only `create` actions on the first run; on later runs, no `destroy`/`replace` of
      the data disk, storage account or VMs (`prevent_destroy` would stop it anyway).
- [ ] No public IP except the NAT gateways and Bastion.
- [ ] NSG rules: inbound SSH 22 only from the Bastion subnet; 8000 only from 10.40.0.4 to
      10.40.0.36; nothing for 3000.
- [ ] Each region's VMs add up to at most its vCPU quota.
- [ ] Storage: `shared_access_key_enabled = false`, `public_network_access_enabled = false`
      when private endpoints are on; no container with public access.
- [ ] Service Bus: `local_auth_enabled = false`.
- [ ] Role assignments match the table above and nothing broader (no subscription scope).
- [ ] VM sizes, worker regions, disk sizes and Bastion SKU are what was budgeted.
- [ ] No output contains a password, key, connection string or SAS.

### Apply (only with explicit approval of that plan)

```powershell
terraform apply tfplan
```

Then follow [docs/azure/DEPLOYMENT.md](../../docs/azure/DEPLOYMENT.md).

## Day-to-day cost control

VMs cost money only while running: deallocate them between batches (safe shutdown in
[docs/azure/OPERATIONS.md](../../docs/azure/OPERATIONS.md)). Bastion Standard, the three
NAT gateways, Service Bus, storage and the data disk are billed while they exist. On the
free-trial credit, set `enable_bastion = false` and `enable_nat_gateway = false` between
batches and plan/apply (approval needed); keep the data disk.

## Removing protected resources

The data disk and the storage account have `lifecycle { prevent_destroy = true }`. To
retire them deliberately: take and verify a backup (scripts/backup_sqlite.py,
scripts/verify_migration.py), get approval, remove the `prevent_destroy` line in a
reviewed commit, plan, review that the destroy is exactly what was approved, apply.
