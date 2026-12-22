#!/usr/bin/env bash
# One-time setup (and update) of a Stock Sectors OCR worker on Ubuntu 24.04.
#
#   sudo ./install_worker.sh --repo https://github.com/<owner>/<repo>.git --ref <commit-sha> \
#        --storage-url https://<account>.blob.core.windows.net \
#        --servicebus <namespace>.servicebus.windows.net [--concurrency 2]
#
# Installs Tesseract + Python, checks out the reviewed commit at /opt/stocksectors/app,
# creates a venv with requirements-ocr-worker.txt only, writes /etc/stocksectors/worker.env
# (no secrets: the VM's managed identity is used) and enables the systemd service.
# The worker has no database and no access to the coordinator's disk.
set -euo pipefail

REPO="" REF="" STORAGE_URL="" SERVICEBUS="" CONCURRENCY=2 START=1
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) REPO="$2"; shift 2 ;;
    --ref) REF="$2"; shift 2 ;;
    --storage-url) STORAGE_URL="${2%/}"; shift 2 ;;
    --servicebus) SERVICEBUS="$2"; shift 2 ;;
    --concurrency) CONCURRENCY="$2"; shift 2 ;;
    --no-start) START=0; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
[[ -n "$REPO" && -n "$REF" && -n "$STORAGE_URL" && -n "$SERVICEBUS" ]] || {
  echo "--repo, --ref, --storage-url and --servicebus are required" >&2; exit 2; }
[[ "$STORAGE_URL" =~ ^https://[a-z0-9]+\.blob\.core\.windows\.net$ ]] || {
  echo "--storage-url must be https://<account>.blob.core.windows.net" >&2; exit 2; }
[[ "$SERVICEBUS" =~ ^[A-Za-z0-9-]+\.servicebus\.windows\.net$ ]] || {
  echo "--servicebus must be <namespace>.servicebus.windows.net" >&2; exit 2; }
[[ "$CONCURRENCY" =~ ^[1-8]$ ]] || { echo "--concurrency must be 1-8" >&2; exit 2; }

BASE=/opt/stocksectors
APP=$BASE/app
VENV=$BASE/venv
ETC=/etc/stocksectors
SCRATCH=/var/lib/stocksectors-ocr
USER_NAME=stockocr

echo "==> packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q tesseract-ocr tesseract-ocr-eng python3 python3-venv python3-pip git
tesseract --version | head -1

echo "==> service account"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd --system --home-dir /var/lib/$USER_NAME --create-home \
  --shell /usr/sbin/nologin "$USER_NAME"
install -d -o "$USER_NAME" -g "$USER_NAME" -m 0750 "$SCRATCH"
install -d -m 0755 "$BASE" "$ETC"

echo "==> code at $REF"
if [[ ! -d "$APP/.git" ]]; then
  git clone --quiet "$REPO" "$APP"
fi
git -C "$APP" fetch --quiet --all --tags
git -C "$APP" checkout --quiet --detach "$REF"
BUILD=$(git -C "$APP" rev-parse --short=12 HEAD)
chown -R root:root "$APP"
chmod -R go-w "$APP"

echo "==> venv"
[[ -x "$VENV/bin/python" ]] || python3 -m venv "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r "$APP/requirements-ocr-worker.txt"

echo "==> settings"
WORKER_ID=$(hostname)
if [[ -f $ETC/vm-id.env ]]; then
  # written by cloud-init from Terraform (ocrvm-01 ...)
  WORKER_ID=$(sed -n 's/^OCR_WORKER_ID=//p' $ETC/vm-id.env)
fi
cat > $ETC/worker.env <<ENV
# Stock Sectors OCR worker. No secrets: the VM's managed identity authenticates.
STOCKSECTORS_AZURE_ENABLED=1
AZURE_STORAGE_ACCOUNT_URL=$STORAGE_URL
AZURE_SERVICEBUS_NAMESPACE=$SERVICEBUS
AZURE_REPORTS_CONTAINER=annual-reports
AZURE_OCR_RESULTS_CONTAINER=ocr-results
AZURE_OCR_TASK_QUEUE=ocr-tasks
AZURE_OCR_RESULT_QUEUE=ocr-results
OCR_WORKER_ID=$WORKER_ID
OCR_WORKER_CONCURRENCY=$CONCURRENCY
OCR_SCRATCH_DIR=$SCRATCH
OCR_MAX_PAGE_ATTEMPTS=3
# whole-report extraction (ocr.remote.extract_on_worker on the database VM)
OCR_EXTRACT_CONCURRENCY=1
OCR_EXTRACT_TIMEOUT_SECONDS=5400
STOCKSECTORS_BUILD=$BUILD
PYTHONPATH=$APP/src
# one Tesseract thread per page: concurrency is set above, not by OpenMP
OMP_THREAD_LIMIT=1
LOG_LEVEL=INFO
ENV
chmod 0644 $ETC/worker.env

echo "==> systemd"
install -m 0644 "$APP/deploy/azure/linux/stocksectors-ocr-worker.service" \
  /etc/systemd/system/stocksectors-ocr-worker.service
systemctl daemon-reload

echo "==> health check (Tesseract, Blob, Service Bus with the managed identity)"
if ! sudo -u "$USER_NAME" env $(grep -v '^#' $ETC/worker.env | xargs) \
     "$VENV/bin/python" -m stocksectors.ocr_worker --health; then
  echo "health check failed: fix it before starting the worker (role assignments may take minutes)" >&2
  exit 1
fi

if [[ $START -eq 1 ]]; then
  systemctl enable stocksectors-ocr-worker.service
  systemctl restart stocksectors-ocr-worker.service      # an update must load the new code
  systemctl --no-pager status stocksectors-ocr-worker.service | head -5
else
  systemctl enable stocksectors-ocr-worker.service
fi
echo "==> automatic updates"
bash "$APP/deploy/azure/linux/enable_auto_update.sh" worker "$APP" --repo "$REPO" \
  --storage-url "$STORAGE_URL" --servicebus "$SERVICEBUS" --concurrency "$CONCURRENCY"
echo "done: worker $WORKER_ID at build $BUILD"
