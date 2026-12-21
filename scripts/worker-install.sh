#!/usr/bin/env bash
# Keep `deckhand connect` running on this machine (launchd on macOS, systemd --user on Linux). Idempotent.
#
#   scripts/worker-install.sh --hub deckhand-hub.tail9bbaab.ts.net --worker-id mac-b \
#     --allow-repo deckhand-sandbox [--allow-repo other] [--repos-root ~/code]
#
# Easiest: `./deckhand join <hub> <code>` (code from the hub's setup page) saves this worker's own key
# and runs this script for you. Otherwise the key is read from ~/.config/deckhand/worker.secret; if it
# is missing the script copies the shared one from the hub over SSH (--hub-ssh, default ubuntu@<hub>).
# PATH and Android/Flutter/Java variables are taken from the shell you run this in, so the
# service sees the same tools (agy, codex, claude, tmux, adb, flutter) as your terminal.
#
#   scripts/worker-install.sh --uninstall      stop and remove the service
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HUB="" ; WID="" ; HUB_SSH="" ; ROOT="" ; ALLOW=() ; UNINSTALL=0
while [ $# -gt 0 ]; do
  case "$1" in
    --hub) HUB="$2"; shift 2 ;;
    --worker-id) WID="$2"; shift 2 ;;
    --hub-ssh) HUB_SSH="$2"; shift 2 ;;
    --repos-root) ROOT="$2"; shift 2 ;;
    --allow-repo) ALLOW+=("$2"); shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
done
log(){ echo "[worker-install] $*"; }
LABEL=dev.deckhand.worker
PL="$HOME/Library/LaunchAgents/$LABEL.plist"
UNIT="$HOME/.config/systemd/user/deckhand-worker.service"

# launchd answers "Bootstrap failed: 5" while a just-removed job is still going away: wait, then retry.
launchd_reload(){
  local label="$1" plist="$2" dom="gui/$(id -u)" i
  launchctl bootout "$dom/$label" 2>/dev/null || true
  for i in $(seq 1 20); do launchctl print "$dom/$label" >/dev/null 2>&1 || break; sleep 0.5; done
  for i in 1 2 3 4 5; do
    launchctl bootstrap "$dom" "$plist" 2>/dev/null && return 0
    sleep 1
  done
  launchctl bootstrap "$dom" "$plist"
}

if [ "$UNINSTALL" = 1 ]; then
  if [ "$(uname -s)" = Darwin ]; then
    launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true; rm -f "$PL"
  else
    systemctl --user disable --now deckhand-worker 2>/dev/null || true; rm -f "$UNIT"
  fi
  log "removed"; exit 0
fi

[ -n "$HUB" ] && [ -n "$WID" ] || { echo "usage: $0 --hub <hub tailnet name> --worker-id <id> (--allow-repo <name>...|--repos-root <dir>)"; exit 2; }
[ ${#ALLOW[@]} -gt 0 ] || [ -n "$ROOT" ] || { echo "give --allow-repo and/or --repos-root (only personal repos!)"; exit 2; }
command -v tmux >/dev/null || log "WARN tmux not found: agents run without a session you can attach to (brew install tmux)"

[ -x "$HERE/.venv/bin/python" ] || "$HERE/scripts/install.sh"

SECRET="$HOME/.config/deckhand/worker.secret"
if [ ! -s "$SECRET" ]; then
  HUB_SSH="${HUB_SSH:-ubuntu@${HUB%%.*}}"
  log "copying the worker secret from $HUB_SSH"
  mkdir -p "$(dirname "$SECRET")"
  scp -q "$HUB_SSH:.local/share/deckhand-hub/worker.secret" "$SECRET"
fi
chmod 600 "$SECRET"

ARGS=(connect --url "ws://$HUB:8700/worker" --worker-id "$WID")
for r in "${ALLOW[@]+"${ALLOW[@]}"}"; do ARGS+=(--allow-repo "$r"); done
[ -n "$ROOT" ] && ARGS+=(--repos-root "${ROOT/#\~/$HOME}")
LOGF="$HOME/.local/share/remote-worker/worker.log"
mkdir -p "$(dirname "$LOGF")"
ENV_KEYS=(PATH ANDROID_HOME ANDROID_SDK_ROOT JAVA_HOME FLUTTER_ROOT)

if [ "$(uname -s)" = Darwin ]; then
  mkdir -p "$(dirname "$PL")"
  xml(){ printf '%s' "$1" | sed -e 's/&/\&amp;/g' -e 's/</\&lt;/g' -e 's/>/\&gt;/g'; }
  {
    echo '<?xml version="1.0" encoding="UTF-8"?>'
    echo '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    echo '<plist version="1.0"><dict>'
    echo "  <key>Label</key><string>$LABEL</string>"
    echo "  <key>WorkingDirectory</key><string>$(xml "$HERE")</string>"
    echo '  <key>ProgramArguments</key><array>'
    echo "    <string>$(xml "$HERE/deckhand")</string>"
    for a in "${ARGS[@]}"; do echo "    <string>$(xml "$a")</string>"; done
    echo '  </array>'
    echo '  <key>EnvironmentVariables</key><dict>'
    echo "    <key>WORKER_SECRET_FILE</key><string>$(xml "$SECRET")</string>"
    for k in "${ENV_KEYS[@]}"; do [ -n "${!k:-}" ] && echo "    <key>$k</key><string>$(xml "${!k}")</string>"; done
    echo '  </dict>'
    echo '  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>'
    echo "  <key>StandardOutPath</key><string>$(xml "$LOGF")</string>"
    echo "  <key>StandardErrorPath</key><string>$(xml "$LOGF")</string>"
    echo '</dict></plist>'
  } > "$PL.tmp"
  plutil -lint "$PL.tmp" >/dev/null || { echo "generated plist is invalid: $PL.tmp"; exit 1; }
  mv "$PL.tmp" "$PL"
  launchd_reload "$LABEL" "$PL"
  log "launchd service $LABEL running; log: $LOGF"
  log "restart: launchctl kickstart -k gui/$(id -u)/$LABEL"
else
  mkdir -p "$(dirname "$UNIT")"
  {
    echo "[Unit]"; echo "Description=deckhand worker"; echo "After=network-online.target"
    echo "[Service]"
    echo "WorkingDirectory=$HERE"
    echo "Environment=WORKER_SECRET_FILE=$SECRET"
    for k in "${ENV_KEYS[@]}"; do [ -n "${!k:-}" ] && echo "Environment=\"$k=${!k}\""; done
    printf 'ExecStart=%q' "$HERE/deckhand"; printf ' %q' "${ARGS[@]}"; echo
    echo "Restart=always"; echo "RestartSec=3"
    echo "StandardOutput=append:$LOGF"; echo "StandardError=append:$LOGF"
    echo "[Install]"; echo "WantedBy=default.target"
  } > "$UNIT"
  systemctl --user daemon-reload
  systemctl --user enable --now deckhand-worker
  systemctl --user restart deckhand-worker
  loginctl enable-linger "$(id -un)" 2>/dev/null || log "run 'sudo loginctl enable-linger $(id -un)' so it survives logout"
  log "systemd user service deckhand-worker running; log: $LOGF"
fi
log "check in Discord: @bot workers"
