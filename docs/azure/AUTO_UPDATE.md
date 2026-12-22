# Automatic updates of the 4 VMs

Merge to `main` → GitHub Actions runs the tests → each VM installs the commit by itself.
No VM is reachable from the internet and no Azure or GitHub credential is stored: every
VM *pulls* from the public repository.

```
you merge to main
   │
GitHub Actions (CI): python tests + web build
   │  all checks passed
   ▼
database VM   at once            ┐  every 5 min each VM runs stocksectors-update:
leader VM     10 min later       │  git fetch → checks passed? → its turn? →
ocrvm-01/02   15 min later       ┘  install_<role>.sh --ref <commit> → restart
```

| Rule | Why |
|---|---|
| Only commits whose GitHub checks **all passed** are installed | a red CI never reaches the VMs |
| Database first, leader +10 min, workers +15 min | the database's schema and internal API are new before the others use them |
| Database waits while a job runs (up to 2 h) and never updates while the API is stopped | a fetch or extract is not cut off; a migration or repair is not disturbed |
| An install that fails is rolled back to the previous commit, and that commit is not tried again | the VM keeps working; the next commit on main is tried normally |

Each update runs the commit's own install script (code, Python packages, UI build on the
leader, settings, systemd units, health check, restart), so a change to any of those
reaches the VMs too.

## Switch it on (once per VM)

The VMs installed before this feature need one manual install of a commit that has it.
Afterwards everything is automatic. Use the latest commit of main:

```bash
cd /tmp/ss && git pull && cd /
# database VM
sudo bash /tmp/ss/deploy/azure/linux/install_database.sh --repo https://github.com/keshavgupta-20/stock-sytems.git \
  --ref <commit> --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net --leader-ips 10.40.0.4
# leader VM
sudo bash /tmp/ss/deploy/azure/linux/install_leader.sh --repo https://github.com/keshavgupta-20/stock-sytems.git \
  --ref <commit> --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net --database-api http://10.40.0.36:8000
# each worker
sudo bash /tmp/ss/deploy/azure/linux/install_worker.sh --repo https://github.com/keshavgupta-20/stock-sytems.git \
  --ref <commit> --storage-url https://ststocksectorscin01.blob.core.windows.net \
  --servicebus sb-stocksectors-cin-01.servicebus.windows.net --concurrency 3
```

Each ends with `automatic updates: on (...)`.

## Day to day

| What | Command (on the VM) |
|---|---|
| What happened | `journalctl -u stocksectors-update -n 30 --no-pager` |
| Current state | `cat /var/lib/stocksectors-update/status.json` |
| Which commit runs | `git -C /srv/stocksectors/app rev-parse --short HEAD` (database) or `/opt/stocksectors/app` |
| Update now | `sudo systemctl start stocksectors-update` |
| Pause | `sudo touch /etc/stocksectors/update.paused` (resume: `sudo rm` it) |
| Also install without passing checks | set `REQUIRE_CHECKS=0` in `/etc/stocksectors/update.env` (not recommended) |

`stocksectors ocr status` on the database VM shows each worker's build, so you can see
when all of them run the new commit.

## Things to keep in mind

- **The repository must stay public** (the VMs read it and its check results without a
  token). If you make it private, tell me: the VMs then need a read-only deploy key.
- **A database schema change** is applied by the API when it restarts; the database VM
  takes a backup every night (stocksectors-backup.timer). For a risky change, pause the
  database VM's updates, take a backup (`stocksectors` CLI), then resume.
- Terraform changes are **not** applied by this pipeline: `terraform plan` / `apply` stay
  manual.
