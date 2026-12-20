# Brief: coordinator hub (Muse + Cloudflare + agent-pool)

Status: approved direction, 2026-12-21.
- Supersedes the worker-registry part of `PROPOSAL_ALWAYS_ON_HUB.md` (section 4.1).
- Visual walkthrough: [`hub-flow.html`](hub-flow.html).

Repos: `agent-deckhand` (this repo) and `agent-pool` (sibling).

## Goal

From Discord you ask the coordinator (Muse) for work. It reaches **every** worker through **one** fixed HTTPS domain,
approved once in Muse. The user sees progress and videos without waiting on Muse. Muse stays reachable even when the
Macs are off: it can still talk and plan, though nothing can run.

## Decisions

- **Coordinator: Muse.** It runs on muse.ai's free tier with about 31B referral tokens, and training on user data is
  turned off. Keep it provider-independent, so Hermes or a self-hosted agent can replace it.
- **Deep engineering: Gemini/agy on the workers**, reached through `delegate_agent`. Delegated work must show up as a
  live agy session on that Mac's canvas, not a headless run.
- **Work (GitLab) repos never go through Muse.** The Muse-facing token is scoped to personal repos only.
- **One worker registry: agent-pool's gateway** (PROTOCOL v1.1, Mode 3). Don't build a second one in deckhand.
- **Hub on always-on Mac A** under launchd: agent-pool CLI state, gateway, delegate API, app and canvas.
  It moves off the Hackintosh, which is on only when used.
- **Cloudflare as the outer layer:**
  - Tunnel replaces Tailscale Funnel and gives a fixed domain.
  - Pages hosts the web UI.
  - R2 stores artifacts.
- **The web UI of the hub is agent-pool web** (Codex's `feat/web-ui`, TailAdmin). There is no separate hub UI, and the
  dashboard/Activity currently in `deckhand serve` moves there. `deckhand serve` stays for standalone single-machine use.
- **No keep-warm pings, and no paid Muse API.**

## Verified facts (2026-12-19 PoC report, 2026-12-20 tests)

**Muse**
- Muse receives Discord messages through `cszach/muse-discord` running inside Muse's VM:
  - `monitor.py` holds the gateway connection;
  - the `mention-watch` hook polls every 5 s;
  - a side-chat worker then wakes up.
- Latency:
  - about 1 min when warm and about 4 min when cold;
  - after a VM recycle, about 14 min: `monitor.py` dies, the watchdog runs every 10 min, and the lease lasts 10 min.
- Muse's vault only injects secrets into HTTPS requests to registered hosts. The Discord gateway therefore needs the raw
  token on disk in the VM.
- One Discord app and token is shared by muse-discord, the Activity and the stopped `!rw` bot.
  A second gateway connection on the same token conflicts.
- Muse's MCP timeout is 45 s **per tool call**. Heavy tools already return a `task_id`.
- Muse's "Always allow this site" approval is per hostname.

**Machines**
- `agy-devbox-01` auto-pauses (no heartbeat for 140 h), so it can't host anything always-on.
- Funnel, `serve` and the Android phone (ADB Wi-Fi) are all on the Hackintosh. `serve` runs as a background task of an
  agent session, with no launchd.

**Gateway and connector**
- Gateway ↔ worker works: auth, delegate, progress, cancel, and replay after an outage (`tests/test_gateway_e2e.py`, 7/7).
- Restarting the gateway loses in-flight tasks, because its state is in memory (`test_gateway_restart_loses_state`).
- With no `worker_id`, the delegate API picks an arbitrary worker (`next(iter(sessions))`).
- Delegate kinds don't cover serve's 21 tools: `mcp.call` reaches the 16-tool Flutter MCP only.
- `delegate_mcp.py` is stdio-only, and `delegate_agent` has never run live.

## Target architecture

```
Cloudflare (always on)                                   Mac A (hub, launchd)
  Pages  : web UI + Activity                              agent-pool CLI state · app · canvas
  Worker : /interactions · /mcp · inbox   ──Tunnel──▶     deckhand hub-mcp → delegate API → gateway
  R2     : screenshots, MP4                                        ▲ WSS (tailnet)
Muse VM  ──/mcp (bearer from vault)──▶ Worker             workers: Mac B · Hackintosh (phone) · agy VM (on demand)
You      ──Discord / Activity / browser──▶ Cloudflare
```

**Auth: one method per route.**

| Route | Who uses it | Auth |
|---|---|---|
| `/ui` | Browser | Cloudflare Access (Google) |
| Activity | Inside Discord | Discord OAuth plus the user-ID allowlist. Access would break the Activity iframe |
| `/mcp` | Muse | Bearer token, per-token repo scope |
| `/interactions` | Discord | ed25519 signature |
| `/worker` | Workers | Tailnet only |
| Delegate API | Hub | Loopback only |

**Failure behaviour (target).**
- *Mac A off:* the inbox, the instant acknowledgement, the UI and old videos all still work. Tool calls answer
  "control plane offline" right away.
- *Mac A off, Mac B on:* Mac B can't take remote work, because the gateway is on Mac A. agy can still be used directly
  on Mac B's canvas.
- *Both Macs off:* Muse can still talk and plan.

## Work items

**Phase 1 · deckhand** (start now; doesn't touch agent-pool)
1. Add a connector task kind `tool.call {name, arguments}` that runs serve's `_call_mcp_tool` dispatcher on the worker,
   so all 21 tools work over Mode 3.
   - Move the dispatcher into a shared module; don't copy it.
   - Worker-side guards stay authoritative.
2. Include `worker_health` (SDKs, Android devices, coding agents, free RAM) in the `register` capabilities.
3. Add `deckhand hub-mcp`: a Streamable HTTP MCP with the same 21 tool schemas.
   - Each tool takes an optional `worker_id`.
   - Calls are forwarded to the delegate API, and slow work returns a `task_id` with `task_status`.
   - Per-token repo scope.
   - Add `discord_inbox` and `discord_reply` tools for Phase 4.
4. Tests: run `tool.call repo_read` through the gateway; `repo_write` on `main` must be refused end to end.

**Phase 2 · agent-pool** (after Codex finishes TailAdmin on `feat/web-ui`)
1. Add `tool.call` to `ALLOWED_DELEGATE_KINDS`, keeping the `remote.allowed_repos` check.
2. Persist gateway state: sessions with `last_seq`, delegate tasks and the outbox. Then invert
   `test_gateway_restart_loses_state`.
3. Pick workers by capability, and return a clear error listing who is online when nothing fits.
4. Route `delegate_agent` to `agent-pool start --agent gemini`, so delegated work is a live, visible agy session.
5. Add web UI pages: **Workers** (online state, capability), **Tasks** (progress, live log, cancel), **Artifacts**,
   **Coordinator** (inbox, whether Muse is awake). Canvas stays app-only.

**Phase 3 · Cloudflare, Python only**
1. Move the hub from the Hackintosh to Mac A, with a launchd plist and one start command.
2. Set up a Cloudflare Tunnel and fixed domain; re-approve the new hostname in Muse once.
3. Pages hosts the web UI, with Access on `/ui` and Discord OAuth for the Activity.
4. R2 for artifacts:
   - the hub issues presigned PUT URLs (R2 is S3-compatible, so Python works);
   - workers upload directly;
   - set a TTL and serve with Range.
5. **Hybrid meanwhile:** keep `muse-discord`, and add a second Discord app for the hub. The hub bot posts progress and
   videos, gives fast commands, and watches Muse's presence: it says when Muse is asleep and re-pings queued messages
   when Muse comes back.

**Phase 4 · thin Worker (optional; decide after measuring Mac A downtime)**
1. Write a few hundred lines of TS:
   - Discord `/interactions`: slash commands such as `/ask`, `/status` and `/cancel`, with an instant acknowledgement;
   - an inbox (D1 or a Durable Object) for Muse;
   - `/mcp` forwarded to Mac A through the Tunnel.
2. Muse polls `discord_inbox` and replies with `discord_reply`. Retire `muse-discord` and the extra bot: one app,
   and no Discord token in Muse's VM.

**Hardening**
- Put Muse's coordinator prompt (now only in Muse's `MEMORY.md`) and the muse-discord patches in the repo, without
  secrets.
- Add a Muse rule: if the hub is unreachable, say "machines are off". No retry loops.
- Set an explicit `ALLOWED_REPOS`: the Muse-facing serve currently runs in open workspace mode
  (only demo repos today).
- Token rotation: the owner accepted the shared Discord token risk, so it is not required.

## Acceptance

Run the 2048 scenario from Discord through the hub with two workers: Mac B, and the Hackintosh with the phone.
1. One domain.
2. Android steps go to the Hackintosh automatically.
3. `delegate_agent` runs live as a visible agy session.
4. Turn the Hackintosh off: the UI shows it offline, and the Mac B jobs continue.
5. Restart the gateway mid-task: nothing is lost.
6. A sensitive repo requested with the Muse token gets 403.

## Open decisions

1. `/ask` slash command instead of @mention. Needed for Phase 4.
2. A small TypeScript Worker, or stay hybrid?
3. Measure Mac A downtime for a few weeks before deciding Phase 4.
