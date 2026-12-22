#!/usr/bin/env bash
# Automatic update of one VM (run every 5 minutes by stocksectors-update.timer, as root).
#
# 1. git fetch main; nothing new -> exit.
# 2. The new commit must have passed its GitHub checks (CI: python tests + web build),
#    read from the public GitHub API (no token: the repository is public).
# 3. Order: the database VM updates as soon as the checks pass; the leader waits
#    DELAY_SECONDS (10 min) and the workers 15 min, so the database's schema and internal
#    API are new first.
# 4. Database VM: waits while a job (fetch, extract, import ...) is running, up to
#    MAX_JOB_WAIT_SECONDS; does nothing while the API is stopped (maintenance, migration).
# 5. Runs the commit's own install_<role>.sh with this VM's saved options and --ref <commit>
#    (code, dependencies, UI build, settings, systemd units, health check, restart).
# 6. If that fails: installs the previous commit again (rollback) and does not try the
#    failed commit again; the next commit on main is tried normally.
#
# Pause: sudo touch /etc/stocksectors/update.paused   (resume: sudo rm it)
# Now:   sudo systemctl start stocksectors-update      Log: journalctl -u stocksectors-update
set -euo pipefail

ETC=/etc/stocksectors
STATE=/var/lib/stocksectors-update
# an install replaces this very file (enable_auto_update.sh): run from a private copy
if [[ "${STOCKSECTORS_UPDATE_COPY:-}" != 1 ]]; then
  mkdir -p $STATE
  cp "$0" $STATE/run.sh
  STOCKSECTORS_UPDATE_COPY=1 exec bash $STATE/run.sh "$@"
fi
# shellcheck disable=SC1091
source $ETC/update.env
mkdir -p $STATE
exec 9>$STATE/lock
flock -n 9 || { echo "another update is running"; exit 0; }

say() { echo "$*"; }
status() {  # status.json: what this VM runs and what the updater last did
  python3 - "$STATE/status.json" "$ROLE" "$(git -C "$APP" rev-parse HEAD)" "$1" "$2" <<'PY'
import json, sys, datetime
path, role, head, state, detail = sys.argv[1:]
json.dump({"role": role, "commit": head, "state": state, "detail": detail,
           "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")},
          open(path, "w"), indent=1)
PY
}

if [[ -f $ETC/update.paused ]]; then
  say "paused ($ETC/update.paused exists)"; exit 0
fi

git config --system --get-all safe.directory 2>/dev/null | grep -qx "$APP" || \
  git config --system --add safe.directory "$APP"
if ! git -C "$APP" fetch --quiet origin "$BRANCH"; then
  say "GitHub not reachable; trying again later"; exit 0
fi
TARGET=$(git -C "$APP" rev-parse "origin/$BRANCH")
CURRENT=$(git -C "$APP" rev-parse HEAD)
if [[ "$TARGET" == "$CURRENT" ]]; then
  exit 0                                   # up to date: stay quiet
fi
if [[ -f $STATE/failed && "$(cat $STATE/failed)" == "$TARGET" ]]; then
  exit 0                                   # this commit failed here before; wait for a newer one
fi
SHORT=${TARGET:0:12}

# ---- 2. GitHub checks of the commit
verdict="pass 0"
if [[ "${REQUIRE_CHECKS:-1}" == 1 ]]; then
  if ! json=$(curl -fsS -m 20 -H "Accept: application/vnd.github+json" \
      "https://api.github.com/repos/$REPO_SLUG/commits/$TARGET/check-runs?per_page=100"); then
    say "$SHORT: GitHub API not reachable; trying again later"; exit 0
  fi
  verdict=$(python3 -c '
import json, sys, datetime
runs = json.loads(sys.stdin.read()).get("check_runs", [])
if not runs:
    print("none"); raise SystemExit
if any(r["status"] != "completed" for r in runs):
    print("pending"); raise SystemExit
bad = [r["name"] for r in runs if r["conclusion"] not in ("success", "skipped", "neutral")]
if bad:
    print("fail " + ",".join(bad)); raise SystemExit
done = max(datetime.datetime.fromisoformat(r["completed_at"].replace("Z", "+00:00"))
           for r in runs)
print("pass %d" % done.timestamp())' <<<"$json")
fi
case "$verdict" in
  none|pending) say "$SHORT: GitHub checks not finished yet"; status waiting "checks $verdict"; exit 0 ;;
  fail*) say "$SHORT: GitHub checks failed (${verdict#fail }); not installed"
         status skipped "checks failed: ${verdict#fail }"; exit 0 ;;
esac
passed_at=${verdict#pass }
wait_left=$(( passed_at + ${DELAY_SECONDS:-0} - $(date +%s) ))
if (( wait_left > 0 )); then
  say "$SHORT: checks passed; $ROLE updates in ${wait_left}s (database goes first)"
  status waiting "order: ${wait_left}s left"; exit 0
fi

# ---- 4. database VM: never in the middle of a job or a maintenance stop
if [[ "$ROLE" == database ]]; then
  if ! systemctl is-active --quiet stocksectors-api; then
    say "$SHORT: the API is stopped (maintenance?); not updating"; status waiting "API stopped"; exit 0
  fi
  running=$(sqlite3 -readonly "$APP/db/sectors.db" \
    "SELECT COUNT(*) FROM processing_runs WHERE status = 'running'" 2>/dev/null || echo 0)
  if (( running > 0 )); then
    first=$STATE/jobs-since-$SHORT
    [[ -f $first ]] || date +%s > "$first"
    waited=$(( $(date +%s) - $(cat "$first") ))
    if (( waited < ${MAX_JOB_WAIT_SECONDS:-7200} )); then
      say "$SHORT: $running job(s) running; waiting (${waited}s so far)"
      status waiting "$running job(s) running"; exit 0
    fi
    say "$SHORT: jobs still running after ${waited}s; updating anyway (they resume as interrupted)"
  fi
fi

# ---- 5. install the commit with its own install script
run_install() {  # $1 = commit
  local script
  script=$(mktemp /tmp/stocksectors-install-XXXX.sh)
  git -C "$APP" show "$1:deploy/azure/linux/install_$ROLE.sh" > "$script"
  bash "$script" "${INSTALL_ARGS[@]}" --ref "$1"
  local rc=$?
  rm -f "$script"
  return $rc
}

say "$SHORT: installing (was ${CURRENT:0:12})"
status updating "${CURRENT:0:12} -> $SHORT"
if run_install "$TARGET"; then
  rm -f "$STATE"/jobs-since-* "$STATE/failed"
  say "$SHORT: installed"
  status ok "installed $SHORT"
  exit 0
fi

# ---- 6. rollback
say "$SHORT: install FAILED; going back to ${CURRENT:0:12}"
echo "$TARGET" > $STATE/failed
if run_install "$CURRENT"; then
  status rolled_back "$SHORT failed; back on ${CURRENT:0:12}"
else
  status broken "$SHORT failed and the rollback to ${CURRENT:0:12} failed too"
  say "ROLLBACK FAILED: log in and run install_$ROLE.sh by hand"
fi
exit 1
