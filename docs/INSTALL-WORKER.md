# Add a worker machine (Mode 3, attached to agent-pool)

Applies to a second Mac, the Hackintosh, or an Ubuntu VM. The control plane (agent-pool and its gateway)
runs on one always-on Mac; workers connect out to it, so a worker needs no open port.

Checked on 2026-12-20:
- A clean copy on macOS installs in about 7 s with Python 3.11 and no Flutter.
- `tests/test_gateway_e2e.py` passes against agent-pool's gateway from that copy.

## Once, on the control-plane Mac

1. Create the shared worker secret, readable only by you:
   ```sh
   umask 077; openssl rand -hex 32 > ~/.config/agent-pool-worker-secret
   ```
2. Run the gateway on the Tailscale address, not on 0.0.0.0. It binds 127.0.0.1 by default:
   ```sh
   WORKER_SECRET_FILE=~/.config/agent-pool-worker-secret GATEWAY_HOST=$(tailscale ip -4) \
     python3 bridges/discord/gateway.py
   ```
   Tailscale encrypts the link, so plain `ws://` is fine inside the tailnet. Never expose port 8700 publicly.
   The delegate API (8701) always stays on loopback.
3. Allow the repos workers may touch: `agent-pool remote allow <repo>`. agent-pool denies everything by default.

## On each worker (4 steps)

```sh
git clone git@github.com:phungtp97/agent-deckhand.git ~/agent-deckhand && cd ~/agent-deckhand
scripts/install.sh                 # idempotent; ends with `deckhand doctor`
# copy the secret from the control-plane Mac (or paste it), mode 600:
(umask 077; mkdir -p ~/.config/remote-worker; printf '%s\n' '<secret>' > ~/.config/remote-worker/worker_secret)
WORKER_SECRET_FILE=~/.config/remote-worker/worker_secret \
  ./deckhand connect --url ws://<control-mac>.<tailnet>.ts.net:8700/worker --worker-id mac-b
```

What `install.sh` does on each OS:

| OS | System packages | Flutter |
|---|---|---|
| Ubuntu 24.04 | Pinned apt packages (`scripts/apt-packages.lock`) | Pinned Linux SDK, sha256-checked |
| macOS | None. Needs Python 3 and git from the Xcode command line tools | Uses `flutter` on PATH if present (`brew install --cask flutter`); otherwise Flutter presets stay off and other stacks still work |

`deckhand doctor` lists what is missing; `[missing] xvfb-run` is expected on macOS.

## Keep it running

**macOS:** save as `~/Library/LaunchAgents/dev.deckhand.worker.plist`, then run
`launchctl load ~/Library/LaunchAgents/dev.deckhand.worker.plist`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>dev.deckhand.worker</string>
  <key>ProgramArguments</key><array>
    <string>/Users/YOU/agent-deckhand/deckhand</string><string>connect</string>
    <string>--url</string><string>ws://CONTROL-MAC.TAILNET.ts.net:8700/worker</string>
    <string>--worker-id</string><string>mac-b</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>WORKER_SECRET_FILE</key><string>/Users/YOU/.config/remote-worker/worker_secret</string>
  </dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/tmp/deckhand-worker.log</string>
</dict></plist>
```

**Ubuntu:** create a `systemd --user` unit with the same command, `Restart=always`, and
`Environment=WORKER_SECRET_FILE=…`. Run `loginctl enable-linger` so it survives logout.

## Rules

- **Mac used as a worker:** run it under a separate macOS user with no personal credentials. Tasks run repo code
  and inherit the worker's environment (see "Trust model" in the README). VMs need nothing extra.
- **One worker id per machine.** The id keys the resume session in `~/.local/share/remote-worker/<id>.session.json`.
- **Never place production keys on a worker.**

## Known limitation

The gateway keeps worker sessions and delegate tasks **in memory**. Restarting the gateway process while a task is
running loses that task's record. The worker reconnects and re-registers, but the task's result never reaches
agent-pool (`test_gateway_restart_loses_state` documents this). A short network drop or a gateway socket outage is
fine: events are replayed in order, without duplicates.
