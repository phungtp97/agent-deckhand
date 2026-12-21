# agent-deckhand

Remote worker for coding agents: runs builds, tests and apps on any machine, driven by MCP, Discord or agent-pool. Flutter first (full app runs with screenshots and UI interaction); other stacks run through the same compute presets. No LLM runs on the worker. Three deployment modes:

1. **Mode 1 — Standalone Discord Bot (`./deckhand discord`)**: outbound-only Discord Gateway v10 bot. Works behind NAT (including Antigravity Remote VMs) and lets you trigger tests from any laptop or phone (`!rw run`, `!rw sdlc`, `!rw status`, `!rw cancel`) with live progress edits and bug-annotated screenshots.
2. **Mode 2 — Standalone HTTP + Remote MCP (`./deckhand serve`)**: loopback/Tailscale HTTP REST API and Streamable HTTP MCP server (`POST /mcp`). Connects directly to Claude Code, Cursor, Codex, or Antigravity over Tailscale or SSH tunnel (`ssh -L 8701:127.0.0.1:8701 vm`).
3. **Mode 3 — Attached to `agent-pool` (`./deckhand connect`)**: outbound `PROTOCOL v1.1` WebSocket client (`wss://` with HMAC-SHA256 mutual auth + 5000-event replay buffer), letting `agent-pool` own orchestration, Canvas streaming, and cross-repo delegation.

---

## Mode 1: Standalone Discord (5 Steps, Works Behind NAT)

1. **Create a Discord Bot** in the Discord Developer Portal (enable `MESSAGE CONTENT` intent), invite it to your private server, and note `DISCORD_BOT_TOKEN`, `DISCORD_CHANNEL_ID`, and your user ID (`DISCORD_ALLOWED_USER_IDS` — fail-closed allowlist).
2. **Install dependencies on the VM** (idempotent; ends with a `doctor` readiness report):
   ```sh
   bash scripts/install.sh
   ```
3. **Bootstrap ephemeral SSH Deploy Key:**
   ```sh
   ./deckhand bootstrap --worker-id vm-01 --repo-url git@github.com:org/app.git --probe
   ```
   Outputs **only** `ssh_public_key` + `fingerprint`. Add it as a Deploy Key on your repository.
4. **Configure `~/.config/remote-worker/worker.env` (`chmod 600`) & start:**
   ```sh
   DISCORD_BOT_TOKEN=...
   DISCORD_CHANNEL_ID=...
   DISCORD_ALLOWED_USER_IDS=123456789012345678
   ALLOWED_REPOS=org/app
   WORKSPACE_ROOT=/workspace
   ```
   ```sh
   ./deckhand discord
   ```
5. **Trigger tests from anywhere:** send `!rw run flutter_test org/app feat/login` or `!rw sdlc org/app login-fix` in your Discord channel.

---

## Mode 2: Standalone HTTP + Remote MCP (4 Steps, VPS / Tailscale / SSH Tunnel)

1. **Install on the VPS / VM:** `bash scripts/install.sh`
2. **Bootstrap SSH key:** `./deckhand bootstrap --worker-id vps-01 --repo-url git@gitlab.com:org/app.git --probe`
3. **Start the authenticated server (default-deny repo allowlist, loopback/Tailscale bind guard):**
   ```sh
   ./deckhand serve --host 127.0.0.1 --port 8701 --generate-token \
     --allow-repo org/app --workspace-root /workspace
   ```
   *(Token is written to `~/.local/share/remote-worker/serve_token` with `0600` permissions.)*
4. **Connect from your local laptop:**
   - Open an SSH tunnel (skip if both hosts share a Tailnet and you bound `--host 100.x.y.z`):
     ```sh
     ssh -N -L 8701:127.0.0.1:8701 user@your-vps
     ```
   - Point your local coding agent (`.mcp.json`) at `http://127.0.0.1:8701/mcp` using `skills/remote-worker/SKILL.md`.

---

## Mode 3: Attached to `agent-pool`

```sh
WORKER_SECRET_FILE=/run/secrets/worker_secret \
  ./deckhand connect --url wss://control.example/worker --worker-id agy-01 --mode attached
```

Adding a worker machine (macOS or Ubuntu), keeping it running, and the gateway side: [`docs/INSTALL-WORKER.md`](docs/INSTALL-WORKER.md).
End-to-end test against agent-pool's gateway: `.venv/bin/python -m unittest tests.test_gateway_e2e` (finds `../agent-pool`, or set `AGENT_POOL_BRIDGES`).

## Mode 4: Hub (always-on coordinator hub)

One always-on hub that every worker dials out to. It routes tasks to the worker that fits, keeps the coordinator inbox, flags blocked work, runs schedules, and runs a Discord bot (instant ack, `@bot run <repo> <prompt>`, live progress, videos). Any MCP client can coordinate (Muse, or a local AI).

```sh
scripts/hub-install.sh personal --discord-channel <id> --discord-users <id>   # on the hub VM
./deckhand hub setup-link        # one-time link to the setup page: add workers (join codes), coordinator tokens, Discord invite
./deckhand join http://<hub>:8701 <code>                                      # on each new Mac, from the setup page
```

Start here: [`docs/GETTING-STARTED.md`](docs/GETTING-STARTED.md). Reference (network, ACL, commands): [`docs/HUB.md`](docs/HUB.md). Design: [`docs/hub-mcp-brief.md`](docs/hub-mcp-brief.md), [`docs/hub-flow.html`](docs/hub-flow.html). Tests: `.venv/bin/python -m unittest tests.test_hub`.

---

## Local AI Agent Setup (`skills/remote-worker/SKILL.md`)

Install or symlink [skills/remote-worker/SKILL.md](skills/remote-worker/SKILL.md) into your local agent's skills directory (Claude Code, Cursor, Codex, or Antigravity) alongside the `.mcp.json` snippet for Mode 2 (`serve`) or Mode 3 (`agent-pool` `delegate_mcp.py`). Your local AI stays the brain; `remote-worker` executes heavy builds, tests, 16 Flutter Mobile MCP actions, and bug screenshot annotation remotely without running a second LLM on the VM.

---

## Trust model

The guards limit *which* commands run and *where* changes may be pushed. They do not sandbox the code those commands execute. Plan for that:

- **Presets run the repository's own code.** `npm_test` runs `scripts.test` from `package.json`, `pytest` imports `conftest.py`, `cargo_test` builds and runs `build.rs`, and Flutter runs Dart code and build hooks. Dependencies run too. Anyone who can push to a branch of an allowlisted repo can run code on the worker.
- **The serve token is code execution.** With it, `repo_write`/`repo_patch` followed by `run_compute` runs arbitrary code. `delegate_agent` runs `codex --full-auto` / `claude acceptEdits` / `agy accept-edits` with any prompt, and the agent reads repo content that may contain prompt injection.
- **Subprocesses inherit the worker's environment and can read its files**, including `state_dir` (serve token, SSH deploy key). Start the worker from a clean environment (a VM with no personal credentials, or a dedicated macOS user on a Mac). Pass secrets by file (`--generate-token`, `--token-file`, `WORKER_SECRET_FILE`), not by `--token` on the command line, where `ps` exposes it.
- **The protected-branch guard covers the worker's own pushes, not a coding agent's.** Protect `main`/`release/*` on the git server as well.
- **Media URLs** (`?t=`) accept only short-lived HMAC UI tickets; the long-lived serve token is accepted only in the `Authorization` or `X-API-Key` header. `POST /api/ui-ticket` exchanges a token for a ticket.

Never place production credentials on a worker.

## Layout

- `deckhand`: executable wrapper invoking `.venv/bin/python -m worker.cli` (`remote-worker` is a symlink kept for existing configs).
- `worker/cli.py`: unified CLI (`bootstrap`, `connect`, `serve`, `discord`, `run`, `stream`, `doctor`).
- `worker/executor.py`: shared `RepoAllowlist` (default-deny, URL/slug normalization) + `LocalTaskManager`.
- `worker/serve.py`: Bearer-authenticated HTTP REST API + 21-tool Streamable HTTP `/mcp` server.
- `worker/discord_bot.py`: outbound Discord Gateway v10 bot (`!rw` commands, in-place progress edits, fail-closed user/channel allowlist).
- `worker/connector.py`: `PROTOCOL v1.1` outbound WebSocket client with 5000-event replay buffer.
- `worker/bootstrap.py`: ephemeral Ed25519 SSH key & 22→443 fallback config.
- `worker/guards.py`: protected-branch guard, native-validation detector, `.env.dev` guard, 3-layer secret redaction.
- `worker/compute.py`: 8 allowlisted compute/build/test presets.
- `worker/sdlc.py`: `agent/*` branch isolation, 5-stage Flutter/Dart runner, non-protected push/MR.
- `worker/annotate.py`: Pillow auto-annotated bug screenshots (`raw.png` + `annotated.png`).
- `worker/scheduler.py`: persisted one-shot & overlap-guarded cron scheduler.
- `mcp/server.py`: 16-tool Flutter Mobile MCP wrapping official `dart mcp-server` + Xvfb/llvmpipe.
- `stream/streamer.py` & `viewer/index.html`: on-demand JPEG streamer with Read-Only/Takeover Lock & 2-mode responsive UI (Mobile translucent HUD / Desktop right sideview).
- `plugins/discord/adapter.py`: 6 Discord Components V2 / embed card builders + GenUI allowlist + signed `action_id` + REST/webhook client.
- `skills/remote-worker/SKILL.md`: provider-independent local AI delegation skill + `.mcp.json` templates.
- `agy-plugin/`: thin 1-click Antigravity plugin bundle (`plugin.json`, `SKILL.md`, `mcp_config.json`, `rules/AGENTS.md`).
