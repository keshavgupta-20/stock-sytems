# First deployment

Precondition: the code is pushed to GitHub at a reviewed commit, and the owner approved
and ran `terraform apply` for a reviewed plan ([infra/terraform/README.md](../../infra/terraform/README.md)).

Names used below (from `terraform output vms` / `terraform output app_environment`):

| | Azure VM name | private IP |
|---|---|---|
| leader | `stocksectors-batch-cin-leader` | 10.40.0.4 |
| database | `stocksectors-batch-cin-database` | 10.40.0.36 |
| ocrvm-01 | `stocksectors-batch-sin-ocrvm-01` | dynamic |
| ocrvm-02 | `stocksectors-batch-eas-ocrvm-02` | dynamic |

Resource group `rg-stocksectors-batch-cin`, Bastion `stocksectors-batch-cin-bastion`,
storage `https://ststocksectorscin01.blob.core.windows.net`, Service Bus
`sb-stocksectors-cin-01.servicebus.windows.net`.

## 0. Laptop: tools and a helper

```powershell
az extension add -n bastion ; az extension add -n ssh
$RG = "rg-stocksectors-batch-cin" ; $BASTION = "stocksectors-batch-cin-bastion"
$KEY = "$HOME\.ssh\stocksectors_azure"
function Connect-Vm($name) {
  $id = az vm show -g $RG -n $name --query id -o tsv
  az network bastion ssh --name $BASTION -g $RG --target-resource-id $id `
    --auth-type ssh-key --username stockadmin --ssh-key $KEY
}
```

`Connect-Vm stocksectors-batch-cin-database` opens a shell on that VM.

## 1. Database VM (first: everything else depends on it)

```bash
git clone https://github.com/keshavgupta-20/stock-sytems.git /tmp/ss
sudo /tmp/ss/deploy/azure/linux/install_database.sh \
  --repo https://github.com/keshavgupta-20/stock-sytems.git --ref <commit-sha> \
  --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net \
  --leader-ips 10.40.0.4 --no-start
```

It formats and mounts the empty data disk at `/srv/stocksectors`, checks the code out at
`/srv/stocksectors/app`, installs everything and registers the services, but does not
start the API yet (`--no-start`).

Now copy the database and the data folder from the laptop: [MIGRATION.md](MIGRATION.md).
Then:

```bash
sudo systemctl start stocksectors-api
stocksectors ocr status          # the CLI wrapper, as the service account
```

## 2. Leader VM

```bash
git clone https://github.com/keshavgupta-20/stock-sytems.git /tmp/ss
sudo /tmp/ss/deploy/azure/linux/install_leader.sh \
  --repo https://github.com/keshavgupta-20/stock-sytems.git --ref <commit-sha> \
  --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net \
  --database-api http://10.40.0.36:8000
```

It stops if its health check fails (database API not reachable, or role assignments still
propagating: wait a few minutes and run it again).

## 3. OCR workers (each of ocrvm-01 and ocrvm-02)

```bash
git clone https://github.com/keshavgupta-20/stock-sytems.git /tmp/ss
sudo /tmp/ss/deploy/azure/linux/install_worker.sh \
  --repo https://github.com/keshavgupta-20/stock-sytems.git --ref <commit-sha> \
  --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net --concurrency 3
journalctl -u stocksectors-ocr-worker -f
```

(4 vCPU: 3 concurrent tasks leaves one core for the OS and downloads.)

## 4. Open the UI from the laptop

The UI listens on the leader's 127.0.0.1 only. Two PowerShell windows:

```powershell
# window 1: Bastion tunnel to the leader's SSH port (leave it open)
$id = az vm show -g $RG -n stocksectors-batch-cin-leader --query id -o tsv
az network bastion tunnel --name $BASTION -g $RG --target-resource-id $id --resource-port 22 --port 2222

# window 2: forward the UI through it (leave it open)
ssh -i $KEY -p 2222 -N -L 3000:127.0.0.1:3000 stockadmin@127.0.0.1
```

Open **http://localhost:3000**. The Jobs page shows the "Remote OCR" panel: Leader ok and
2/2 workers ok.

## 5. Check

On the database VM, `stocksectors ocr status` must show the leader reporting and both
workers with a fresh heartbeat. Then run the pilot in [BENCHMARK_PLAN.md](BENCHMARK_PLAN.md).

## Deliberately manual

- `terraform apply` (owner approval for each plan) and pushing the code.
- The business classification step (Claude, `queue.txt`) stays as it is; OCR never uses
  `queue.txt`. Run it against the database VM's `data/` folder (copy files back and forth,
  or run Claude Code on the laptop after [RETURN_TO_LAPTOP.md](RETURN_TO_LAPTOP.md)).
- Exposing the UI beyond the SSH tunnel: not supported (the app has no login).
