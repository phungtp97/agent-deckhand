#!/usr/bin/env bash
# Start a CLI coordinator (Hermes Agent, or any agent with a one-shot mode) only when the hub has
# work. Waiting costs no model tokens: it polls inbox_peek through coordinator-poll.py (claims
# nothing), and runs the command given as arguments when a message waits or a task got blocked.
#
#   HUB_MCP_URL=http://127.0.0.1:8702/mcp HUB_TOKEN=dhk_... \
#     scripts/coordinator-wake.sh hermes -z "Handle the deckhand hub inbox."
#
# Env: WAKE_EVERY_S (default 5) seconds between peeks; BRIEF_FILE (e.g. AGENTS.md in the agent's
# working directory) gets the hub's current coordinator instructions before each run; BUDGET_CMD
# (e.g. scripts/coordinator-budget.py) reports the model spend to the hub after a run, at most
# every BUDGET_EVERY_S (default 600) seconds.
set -u
here=$(cd "$(dirname "$0")" && pwd)
py=$(command -v python3)
every=${WAKE_EVERY_S:-5}
budget_every=${BUDGET_EVERY_S:-600}
last_budget=0
budget() {
  [ -n "${BUDGET_CMD:-}" ] || return 0
  now=$(date +%s)
  [ $((now - last_budget)) -ge "$budget_every" ] || return 0
  last_budget=$now
  $BUDGET_CMD >/dev/null || true
}
budget
while true; do
  "$py" "$here/coordinator-poll.py" >/dev/null
  rc=$?
  if [ "$rc" -eq 0 ]; then
    "$@" || echo "coordinator-wake: '$1' exited $?" >&2
    budget
  elif [ "$rc" -eq 2 ]; then
    echo "coordinator-wake: hub unreachable, retrying in 30 s" >&2
    sleep 30
  fi
  sleep "$every"
done
