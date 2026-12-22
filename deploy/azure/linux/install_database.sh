#!/usr/bin/env bash
# Database VM setup (and update): SQLite + API + report files on the data disk.
#
#   sudo ./install_database.sh --repo https://github.com/<owner>/<repo>.git --ref <commit-sha> \
#        --storage-url https://<account>.blob.core.windows.net \
#        --servicebus <namespace>.servicebus.windows.net --leader-ips 10.40.0.4
#
# - mounts the data disk (LUN 0) at /srv/stocksectors; formats it ONLY if it has no
#   filesystem yet (a disk with data is never formatted);
# - checks out the reviewed commit at /srv/stocksectors/app, so db/, data/, logs/ and
#   backups/ all live on the data disk;
# - venv with requirements.txt + requirements-azure.txt;
# - /etc/stocksectors/database.env (no secrets: the VM's managed identity is used);
# - systemd: stocksectors-api (uvicorn on this VM's private IP, port 8000; the network
#   security group lets only the leader VM in) and a daily backup timer.
# The API is not started when --no-start is given (e.g. before the data is copied).
set -euo pipefail

REPO="" REF="" STORAGE_URL="" SERVICEBUS="" LEADER_IPS="" PORT=8000 START=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --storage-url) STORAGE_URL="${2%/}"; shift 2 ;;
    --servicebus) SERVICEBUS="$2"; shift 2 ;;
    --leader-ips) LEADER_IPS="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --no-start) START=0; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
[[ -n "$REPO" && -n "$REF" && -n "$STORAGE_URL" && -n "$SERVICEBUS" && -n "$LEADER_IPS" ]] || {
  echo "--repo, --ref, --storage-url, --servicebus and --leader-ips are required" >&2; exit 2; }
[[ "$STORAGE_URL" =~ ^https://[a-z0-9]+\.blob\.core\.windows\.net$ ]] || {
  echo "--storage-url must be https://<account>.blob.core.windows.net" >&2; exit 2; }
[[ "$SERVICEBUS" =~ ^[A-Za-z0-9-]+\.servicebus\.windows\.net$ ]] || {
  echo "--servicebus must be <namespace>.servicebus.windows.net" >&2; exit 2; }

SRV=/srv/stocksectors
APP=$SRV/app
VENV=$SRV/venv
ETC=/etc/stocksectors
SVC_USER=stocksectors
DISK=/dev/disk/azure/scsi1/lun0

echo "==> packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip python3-dev build-essential git jq sqlite3 \
  tesseract-ocr tesseract-ocr-eng
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir /var/lib/$SVC_USER --create-home \
  --shell /usr/sbin/nologin "$SVC_USER"

echo "==> data disk"
if ! mountpoint -q "$SRV"; then
  [[ -e "$DISK" ]] || { echo "no data disk at $DISK (LUN 0): check the disk attachment" >&2; exit 1; }
  DEV=$(readlink -f "$DISK")
  if [[ -z "$(blkid -o value -s TYPE "$DEV" 2>/dev/null || true)" ]]; then
    if lsblk -no NAME "$DEV" | tail -n +2 | grep -q .; then
      echo "$DEV has partitions but no filesystem on the disk itself; refusing to guess" >&2; exit 1
    fi
    echo "formatting the empty data disk $DEV"
    mkfs.ext4 -q -L stocksectors-data "$DEV"
  fi
  UUID=$(blkid -o value -s UUID "$DEV")
  mkdir -p "$SRV"
  grep -q "$UUID" /etc/fstab || echo "UUID=$UUID $SRV ext4 defaults,nofail,discard 0 2" >> /etc/fstab
  mount "$SRV"
fi
df -h "$SRV" | tail -1
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$SRV/backups"

echo "==> code at $REF"
git config --system --get-all safe.directory | grep -qx "$APP" || git config --system --add safe.directory "$APP"
if [[ ! -d "$APP/.git" ]]; then
  if [[ -d "$APP" && -n "$(ls -A "$APP")" ]]; then
    echo "$APP exists, is not empty and is not a git checkout; refusing to clone over it" >&2; exit 1
  fi
  git clone --quiet "$REPO" "$APP"
fi
git -C "$APP" fetch --quiet --all --tags
if [[ -n "$(git -C "$APP" status --porcelain --untracked-files=no)" ]]; then
  echo "tracked files in $APP have local changes; commit or stash them first" >&2; exit 1
fi
git -C "$APP" checkout --quiet --detach "$REF"
BUILD=$(git -C "$APP" rev-parse --short=12 HEAD)
mkdir -p "$APP/db" "$APP/data" "$APP/logs" "$APP/backups"
chown -R "$SVC_USER:$SVC_USER" "$APP"

echo "==> venv"
[[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r "$APP/requirements.txt" -r "$APP/requirements-azure.txt"

echo "==> settings"
PRIVATE_IP=$(hostname -I | awk '{print $1}')
cat > $ETC/database.env <<ENV
# Stock Sectors database VM. No secrets: the VM's managed identity authenticates.
STOCKSECTORS_ROLE=database
STOCKSECTORS_OCR_BACKEND=azure
STOCKSECTORS_AZURE_ENABLED=1
AZURE_STORAGE_ACCOUNT_URL=$STORAGE_URL
AZURE_SERVICEBUS_NAMESPACE=$SERVICEBUS
AZURE_REPORTS_CONTAINER=annual-reports
AZURE_OCR_RESULTS_CONTAINER=ocr-results
AZURE_BACKUP_CONTAINER=processing-backups
AZURE_OCR_TASK_QUEUE=ocr-tasks
AZURE_OCR_RESULT_QUEUE=ocr-results
STOCKSECTORS_LEADER_IPS=$LEADER_IPS
STOCKSECTORS_DB=$APP/db/sectors.db
STOCKSECTORS_API_HOST=$PRIVATE_IP
STOCKSECTORS_API_PORT=$PORT
# the UI arrives through the leader's gateway, opened as http://localhost:3000
STOCKSECTORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
STOCKSECTORS_BUILD=$BUILD
PYTHONPATH=$APP/src
ENV
chmod 0644 $ETC/database.env

# `stocksectors <cli.py arguments>`: the CLI as the service account with these settings,
# e.g. `stocksectors ocr status`, `stocksectors holds`
cat > /usr/local/bin/stocksectors <<WRAP
#!/bin/sh
cd $APP && exec sudo -u $SVC_USER env \$(grep -v '^#' $ETC/database.env | xargs) $VENV/bin/python cli.py "\$@"
WRAP
chmod 0755 /usr/local/bin/stocksectors

echo "==> systemd"
install -m 0644 "$APP/deploy/azure/linux/stocksectors-api.service" /etc/systemd/system/
install -m 0644 "$APP/deploy/azure/linux/stocksectors-backup.service" /etc/systemd/system/
install -m 0644 "$APP/deploy/azure/linux/stocksectors-backup.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable stocksectors-api.service stocksectors-backup.timer
systemctl start stocksectors-backup.timer

echo "==> checks"
sudo -u "$SVC_USER" env $(grep -v '^#' $ETC/database.env | xargs) "$VENV/bin/python" -c \
  "import stocksectors.azure_cloud.settings as s; p = s.load().problem(); print('settings', p or 'complete'); raise SystemExit(1 if p else 0)"
if [[ -f "$APP/db/sectors.db" ]]; then
  sqlite3 "$APP/db/sectors.db" "PRAGMA integrity_check;" | head -1
else
  echo "no database yet at $APP/db/sectors.db: copy it from the laptop (docs/azure/MIGRATION.md)"
fi

if [[ $START -eq 1 ]]; then
  systemctl restart stocksectors-api.service
  sleep 3
  systemctl --no-pager status stocksectors-api.service | head -5
fi
echo "==> automatic updates"
bash "$APP/deploy/azure/linux/enable_auto_update.sh" database "$APP" --repo "$REPO" \
  --storage-url "$STORAGE_URL" --servicebus "$SERVICEBUS" --leader-ips "$LEADER_IPS" --port "$PORT"
echo "done: database VM at build $BUILD, API on $PRIVATE_IP:$PORT (leader only)"
