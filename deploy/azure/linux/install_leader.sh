#!/usr/bin/env bash
# Leader VM setup (and update): the web UI gateway and the OCR leader. No database here.
#
#   sudo ./install_leader.sh --repo https://github.com/<owner>/<repo>.git --ref <commit-sha> \
#        --storage-url https://<account>.blob.core.windows.net \
#        --servicebus <namespace>.servicebus.windows.net \
#        --database-api http://10.40.0.36:8000
#
# - checks out the reviewed commit at /opt/stocksectors/app (read-only for the service);
# - builds the React UI and installs the Express gateway (Node.js from Ubuntu);
# - venv with requirements-ocr-worker.txt (the leader shares the worker's dependencies);
# - /etc/stocksectors/leader.env (no secrets: the VM's managed identity is used);
# - systemd: stocksectors-ui (Express on 127.0.0.1:3000, proxying /api to the database
#   VM) and stocksectors-leader (python -m stocksectors.ocr_leader).
# Open the UI from the laptop through Bastion + an SSH tunnel (docs/azure/DEPLOYMENT.md).
set -euo pipefail

REPO="" REF="" STORAGE_URL="" SERVICEBUS="" DB_API="" START=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --storage-url) STORAGE_URL="${2%/}"; shift 2 ;;
    --servicebus) SERVICEBUS="$2"; shift 2 ;;
    --database-api) DB_API="${2%/}"; shift 2 ;;
    --no-start) START=0; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
[[ -n "$REPO" && -n "$REF" && -n "$STORAGE_URL" && -n "$SERVICEBUS" && -n "$DB_API" ]] || {
  echo "--repo, --ref, --storage-url, --servicebus and --database-api are required" >&2; exit 2; }
[[ "$STORAGE_URL" =~ ^https://[a-z0-9]+\.blob\.core\.windows\.net$ ]] || {
  echo "--storage-url must be https://<account>.blob.core.windows.net" >&2; exit 2; }
[[ "$SERVICEBUS" =~ ^[A-Za-z0-9-]+\.servicebus\.windows\.net$ ]] || {
  echo "--servicebus must be <namespace>.servicebus.windows.net" >&2; exit 2; }
[[ "$DB_API" =~ ^http://[0-9.]+:[0-9]+$ ]] || {
  echo "--database-api must be http://<database VM private IP>:<port>" >&2; exit 2; }

BASE=/opt/stocksectors
APP=$BASE/app
VENV=$BASE/venv
ETC=/etc/stocksectors
SVC_USER=stocksectors

echo "==> packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip git jq nodejs npm
node --version
id -u "$SVC_USER" >/dev/null 2>&1 || useradd --system --home-dir /var/lib/$SVC_USER --create-home \
  --shell /usr/sbin/nologin "$SVC_USER"
install -d -m 0755 "$BASE" "$ETC"

echo "==> code at $REF"
if [[ ! -d "$APP/.git" ]]; then
  git clone --quiet "$REPO" "$APP"
fi
git -C "$APP" fetch --quiet --all --tags
git -C "$APP" checkout --quiet --detach "$REF"
BUILD=$(git -C "$APP" rev-parse --short=12 HEAD)

echo "==> web UI build"
(cd "$APP/server" && npm ci --omit=dev --no-audit --no-fund)
(cd "$APP/web" && npm ci --no-audit --no-fund && npm run build)
chown -R root:root "$APP"
chmod -R go-w "$APP"

echo "==> venv"
[[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r "$APP/requirements-ocr-worker.txt"

echo "==> settings"
LEADER_ID=$(hostname)
[[ -f $ETC/vm-id.env ]] && LEADER_ID=$(sed -n 's/^OCR_LEADER_ID=//p' $ETC/vm-id.env)
cat > $ETC/leader.env <<ENV
# Stock Sectors leader VM. No secrets: the VM's managed identity authenticates.
STOCKSECTORS_ROLE=leader
STOCKSECTORS_AZURE_ENABLED=1
STOCKSECTORS_DATABASE_API=$DB_API
AZURE_STORAGE_ACCOUNT_URL=$STORAGE_URL
AZURE_SERVICEBUS_NAMESPACE=$SERVICEBUS
AZURE_REPORTS_CONTAINER=annual-reports
AZURE_OCR_RESULTS_CONTAINER=ocr-results
AZURE_OCR_TASK_QUEUE=ocr-tasks
AZURE_OCR_RESULT_QUEUE=ocr-results
OCR_LEADER_ID=$LEADER_ID
STOCKSECTORS_BUILD=$BUILD
PYTHONPATH=$APP/src
LOG_LEVEL=INFO
# Express gateway: this VM only; /api goes to the database VM
HOST=127.0.0.1
PORT=3000
API_URL=$DB_API
ENV
chmod 0644 $ETC/leader.env

echo "==> systemd"
install -m 0644 "$APP/deploy/azure/linux/stocksectors-ui.service" /etc/systemd/system/
install -m 0644 "$APP/deploy/azure/linux/stocksectors-leader.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable stocksectors-ui.service stocksectors-leader.service

echo "==> health check (database API, Blob, Service Bus with the managed identity)"
if ! sudo -u "$SVC_USER" env $(grep -v '^#' $ETC/leader.env | xargs) \
     "$VENV/bin/python" -m stocksectors.ocr_leader --health; then
  echo "health check failed: fix it before starting (is the database VM's API running? role" >&2
  echo "assignments can take a few minutes after terraform apply)" >&2
  exit 1
fi

if [[ $START -eq 1 ]]; then
  systemctl restart stocksectors-ui.service stocksectors-leader.service
  sleep 3
  systemctl --no-pager status stocksectors-ui.service stocksectors-leader.service | grep -E "●|Active"
fi
echo "==> automatic updates"
bash "$APP/deploy/azure/linux/enable_auto_update.sh" leader "$APP" --repo "$REPO" \
  --storage-url "$STORAGE_URL" --servicebus "$SERVICEBUS" --database-api "$DB_API"
echo "done: leader $LEADER_ID at build $BUILD"
