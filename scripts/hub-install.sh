#!/usr/bin/env bash
# One-command hub install (Linux VM with systemd, or macOS with launchd). Idempotent.
#
#   scripts/hub-install.sh [personal|xfarm] [extra `deckhand hub init` flags...]
#
# Examples:
#   scripts/hub-install.sh personal --discord-channel 123 --discord-users 456 --timezone Asia/Ho_Chi_Minh
#   scripts/hub-install.sh xfarm
#
# It creates .venv (Python deps only: the hub needs no Flutter/Android), writes the hub
# config and worker secret (`deckhand hub init`), installs a service that runs
# `deckhand hub start` and restarts it on failure, and prints what is left to do.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PROFILE="${1:-personal}"; shift || true
CONFIG="${DECKHAND_HUB_CONFIG:-$HOME/.config/deckhand/hub.json}"
log(){ echo "[hub-install] $*"; }

command -v python3 >/dev/null || { echo "python3 is required (3.11+)"; exit 1; }
python3 - <<'EOF' || { echo "Python 3.11+ is required"; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)
EOF

if [ "$PROFILE" = personal ] && ! command -v tailscale >/dev/null; then
  echo "Tailscale is required for the personal profile: https://tailscale.com/download, then 'sudo tailscale up'"; exit 1
fi

# 0. Debian/Ubuntu ship python3 without venv/pip; tzdata is needed for schedule timezones
if command -v apt-get >/dev/null 2>&1; then
  need=()
  python3 -c "import ensurepip" 2>/dev/null || need+=("python3-venv")
  [ -d /usr/share/zoneinfo ] || need+=("tzdata")
  command -v git >/dev/null || need+=("git")
  if [ ${#need[@]} -gt 0 ]; then
    log "apt installing: ${need[*]}"; sudo apt-get update -qq && sudo apt-get install -y --no-install-recommends "${need[@]}"
  fi
fi

# 1. venv + Python deps
if [ ! -x "$HERE/.venv/bin/python" ]; then
  log "creating .venv"; python3 -m venv "$HERE/.venv"
fi
if ! "$HERE/.venv/bin/python" -c "import websockets, psutil, PIL" 2>/dev/null; then
  log "installing Python deps"; "$HERE/.venv/bin/pip" install -q -r "$HERE/requirements.txt"
else log "Python deps present"; fi

# 2. config + secret (re-running keeps tokens and the secret)
"$HERE/deckhand" hub --config "$CONFIG" init --profile "$PROFILE" "$@" >/tmp/deckhand-hub-init.json
DATA_DIR="$("$HERE/.venv/bin/python" -c "import json,sys;print(json.load(open(sys.argv[1]))['data_dir'])" "$CONFIG")"
if [ "$PROFILE" = personal ] && grep -q '"enabled": true' <(python3 -c "import json,sys;print(json.dumps(json.load(open(sys.argv[1])).get('discord',{})))" "$CONFIG"); then
  if [ ! -s "$DATA_DIR/discord.token" ]; then
    log "Discord bot token not found. Paste it now (input hidden), or Ctrl-C and write it to $DATA_DIR/discord.token:"
    read -rs TOK; echo
    umask 077; printf '%s' "$TOK" > "$DATA_DIR/discord.token"; unset TOK
  fi
fi

# 3. service
CMD="$HERE/deckhand hub --config $CONFIG start"
if [ "$(uname -s)" = Darwin ]; then
  PL="$HOME/Library/LaunchAgents/dev.deckhand.hub.plist"
  mkdir -p "$(dirname "$PL")" "$DATA_DIR"
  cat >"$PL" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.deckhand.hub</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>-lc</string><string>exec $CMD</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$DATA_DIR/hub.log</string>
  <key>StandardErrorPath</key><string>$DATA_DIR/hub.log</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/dev.deckhand.hub" 2>/dev/null || true
  for i in $(seq 1 20); do launchctl print "gui/$(id -u)/dev.deckhand.hub" >/dev/null 2>&1 || break; sleep 0.5; done
  for i in 1 2 3 4 5; do launchctl bootstrap "gui/$(id -u)" "$PL" 2>/dev/null && break; sleep 1; done
  launchctl print "gui/$(id -u)/dev.deckhand.hub" >/dev/null 2>&1 || launchctl bootstrap "gui/$(id -u)" "$PL"
  log "launchd service dev.deckhand.hub started (log: $DATA_DIR/hub.log)"
else
  UNIT=/etc/systemd/system/deckhand-hub.service
  sudo tee "$UNIT" >/dev/null <<EOF
[Unit]
Description=deckhand hub
Wants=network-online.target tailscaled.service
After=network-online.target tailscaled.service

[Service]
User=$(id -un)
ExecStart=$CMD
Restart=always
RestartSec=3
NoNewPrivileges=true

[Install]
WantedBy=multi-user.target
EOF
  sudo systemctl daemon-reload
  sudo systemctl enable --now deckhand-hub
  sudo systemctl restart deckhand-hub
  log "systemd service deckhand-hub running (journalctl -u deckhand-hub -f)"
fi

cat /tmp/deckhand-hub-init.json
cat <<EOF

Next steps
1. Coordinator token:   $HERE/deckhand hub token add --name muse --repos <repo1,repo2>
2. Each worker Mac:     copy $DATA_DIR/worker.secret to the Mac (scp, mode 600), then
                        WORKER_SECRET_FILE=~/.config/deckhand/worker.secret ./deckhand connect \\
                          --url ws://<this hub's tailnet name>:8700/worker --repos-root ~/code
EOF
if [ "$PROFILE" = personal ]; then cat <<EOF
3. Public /mcp only:    sudo tailscale funnel --bg --set-path /mcp http://127.0.0.1:8702/mcp
                        (only /mcp is public; workers, UI and artifacts stay on the tailnet)
4. Tailnet ACL:         see docs/HUB.md (workers may reach hub:8700-8701 only)
5. Status:              $HERE/deckhand hub status ; UI at http://<hub tailnet name>:8701/ui
EOF
fi
