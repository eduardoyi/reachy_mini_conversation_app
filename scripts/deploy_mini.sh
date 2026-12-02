#!/usr/bin/env bash
# Put origin/main live on the Mac mini that runs Reachy, and put back what ran before if he doesn't come up.
#
# Pulls main into the live copy, syncs packages when uv.lock changed, restarts Reachy (his LaunchAgent opens
# ~/Coding/start-reachy.command) and waits for his startup line in the app log, then checks he is still running
# a minute later. If he isn't, it resets the live copy to the commit that ran before, restarts that, and exits 1:
# the caller should then revert the change on main so the next deploy doesn't bring it back.
# Run it from anywhere on the mini; the claude_code tool's threads run it from their worktree.
#
#   scripts/deploy_mini.sh
set -euo pipefail

LIVE_DIR="${REACHY_LIVE_DIR:-$HOME/Coding/johnny}"
APP_LOG="$HOME/Library/Logs/reachy-app.log"
UV="${UV:-$HOME/.local/bin/uv}"
# Printed at startup once the tools have loaded, and whenever he goes back to sleep (moves.py).
READY_LINE="Going to sleep until someone says my name"
READY_TIMEOUT_S="${READY_TIMEOUT_S:-300}"
STAY_UP_S="${STAY_UP_S:-60}"
APP_PATTERN="^[^ ]*/python[0-9.]* [^ ]*bin/reachy-mini-conversation-app"

running() { pgrep -f "$APP_PATTERN" >/dev/null; }

sync_if_lock_changed() {
  if ! git -C "$LIVE_DIR" diff --quiet "$1" "$2" -- uv.lock; then
    echo "uv.lock changed; syncing packages"
    (cd "$LIVE_DIR" && "$UV" sync --frozen --group dev --group sim --group wake-runtime --group wake-benchmark)
  fi
}

# Stop the app the safe way (sleep pose first), start it again, and wait until it has started and stays up.
restart_and_check() {
  pkill -INT -f "[b]in/reachy-mini-conversation-app" || true
  for _ in $(seq 1 60); do running || break; sleep 1; done
  if running; then
    echo "app did not stop within 60 s; terminating it"
    pkill -TERM -f "[b]in/reachy-mini-conversation-app" || true
    sleep 5
  fi
  local started_at
  started_at="$(date '+%Y-%m-%d %H:%M:%S')"
  launchctl kickstart "gui/$(id -u)/com.eduardo.reachy"
  echo "restarted at $started_at; waiting for Reachy to start"
  for _ in $(seq 1 "$READY_TIMEOUT_S"); do
    # Log lines start with their time, so a plain string comparison keeps only this start's lines.
    if [[ -f "$APP_LOG" ]] && awk -v since="$started_at" -v line="$READY_LINE" \
      'substr($0, 1, 19) >= since && index($0, line) { found = 1 } END { exit !found }' "$APP_LOG"; then
      sleep "$STAY_UP_S"
      if running; then
        echo "Reachy is up"
        return 0
      fi
      echo "Reachy started but stopped within $STAY_UP_S s"
      return 1
    fi
    sleep 1
  done
  echo "Reachy did not start within $READY_TIMEOUT_S s"
  return 1
}

cd "$LIVE_DIR"
if [[ -n "$(git status --porcelain --untracked-files=no)" ]]; then
  echo "The live copy has local changes; not deploying over them:" >&2
  git status --short --untracked-files=no >&2
  exit 1
fi
before="$(git rev-parse HEAD)"
git pull --ff-only origin main
after="$(git rev-parse HEAD)"
echo "live copy: ${before:0:7} -> ${after:0:7}"
sync_if_lock_changed "$before" "$after"

if restart_and_check; then
  exit 0
fi

echo "Rolling the live copy back to ${before:0:7}" >&2
git reset --hard "$before"
sync_if_lock_changed "$after" "$before"
if restart_and_check; then
  echo "Rolled back: Reachy runs ${before:0:7} again. Revert the change on main." >&2
else
  echo "Rolled back to ${before:0:7}, but Reachy did not come up either; look at $APP_LOG." >&2
fi
exit 1
