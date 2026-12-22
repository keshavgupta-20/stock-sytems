#!/usr/bin/env bash
# Turn on automatic updates for this VM (called at the end of every install_<role>.sh).
#
#   enable_auto_update.sh <role> <app dir> <install options without --ref / --no-start ...>
#
# Writes /etc/stocksectors/update.env (the role and the options its install script needs)
# and installs stocksectors-update.timer, which runs /usr/local/sbin/stocksectors-auto-update
# every 5 minutes: a new commit on main whose GitHub checks passed is installed with the
# same install script, in order (database, then leader, then workers). See
# docs/azure/AUTO_UPDATE.md. Pause it with: sudo touch /etc/stocksectors/update.paused
set -euo pipefail

ROLE="$1"; APP="$2"; shift 2
case "$ROLE" in database|leader|worker) ;; *) echo "unknown role $ROLE" >&2; exit 2 ;; esac
ETC=/etc/stocksectors
REPO=""
args=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --ref|--no-start) [[ "$1" == --ref ]] && shift; shift ;;       # decided per update
    --repo) REPO="$2"; args+=("$1" "$2"); shift 2 ;;
    *) args+=("$1"); shift ;;
  esac
done
SLUG=$(sed -E 's#^https://github\.com/([^/]+/[^/.]+)(\.git)?/?$#\1#' <<<"$REPO")
[[ "$SLUG" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || {
  echo "automatic updates need a https://github.com/<owner>/<repo> --repo (got $REPO)" >&2; exit 2; }

# seconds after the commit's checks passed before this VM updates: the database first,
# so its schema and internal API are new before the leader and the workers use them
case "$ROLE" in database) DELAY=0 ;; leader) DELAY=600 ;; worker) DELAY=900 ;; esac

{
  echo "# written by install_$ROLE.sh; read by stocksectors-auto-update (every 5 minutes)"
  echo "ROLE=$ROLE"
  echo "APP=$APP"
  echo "REPO_SLUG=$SLUG"
  echo "BRANCH=main"
  echo "DELAY_SECONDS=$DELAY"
  echo "REQUIRE_CHECKS=1          # 0: also install commits without passing GitHub checks"
  echo "MAX_JOB_WAIT_SECONDS=7200 # database: wait this long for running jobs to finish"
  printf 'INSTALL_ARGS=('; printf '%q ' "${args[@]}"; echo ')'
} > $ETC/update.env
chmod 0644 $ETC/update.env

install -m 0755 "$APP/deploy/azure/linux/auto_update.sh" /usr/local/sbin/stocksectors-auto-update
install -m 0644 "$APP/deploy/azure/linux/stocksectors-update.service" /etc/systemd/system/
install -m 0644 "$APP/deploy/azure/linux/stocksectors-update.timer" /etc/systemd/system/
install -d -m 0755 /var/lib/stocksectors-update
systemctl daemon-reload
systemctl enable --now stocksectors-update.timer >/dev/null
echo "automatic updates: on (role $ROLE, $SLUG main, ${DELAY}s after checks pass);" \
     "log: journalctl -u stocksectors-update"
