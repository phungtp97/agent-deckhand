# Brief: coordinator hub

Status:
- 2026-12-21: approved direction; Slice 1 and the coordinator features are implemented on
  `feat/hub`.
- Setup guide: [HUB.md](HUB.md).
- Diagram and trade-offs: [hub-flow.html](hub-flow.html).
- Supersedes the earlier Cloudflare plan and the worker-registry part of `PROPOSAL_ALWAYS_ON_HUB.md`.

## Goal

From Discord, give a request and get real development work done on my own machines, without
sitting at them: one place to see progress and videos, and a coordinator that **reports, loops
and unblocks** so I never have to hunt for what's stuck. The same hub must run locally for
xFarm with a local or approved AI as coordinator.

## Decisions

**Building our own**
- We build our own orchestration. Claude Code and Paradev can't drive agents from other
  providers, and they add paid lock-in.

**The hub**
- The hub is a package inside deckhand (`hub/`), switched on by config; it is never split into its own repo.
- Mode A (dedicated hub) is what we build. Personal profile: a small Tencent Cloud VM in
  Singapore that is always on. xFarm profile: a local machine.
- Mode B (on-demand hub) is held in reserve: not built now, but the design keeps it possible.
- Everything goes through Tailscale:
  - workers and the UI over the tailnet;
  - Muse over Funnel, `/mcp` only;
  - no inbound ports on the VM.
- No Cloudflare, no R2, no TypeScript.

**The coordinator**
- The coordinator is swappable behind one MCP contract. Muse fills the role for now.
- Its job is to report, loop and unblock; it is not the only way in.
- A direct path skips it: `@bot run <repo> [agent] <prompt>`, and the coordinator can use the
  same `run` tool.

**Security**
- Workers stay authoritative: repo allowlist, no writes to `main`, no prod keys, secrets
  scrubbed from the agent environment.
- The hub adds token repo scopes and a sensitive-repo list on top of that.
- Work repos never go through Muse.

## What was built (feat/hub)

**Hub** (`hub/`)
- State lives in SQLite, so a restart loses nothing.
- It speaks the PROTOCOL v1.1 worker gateway (compatible with agent-pool's).
- It routes each task to a worker that has the capability, and when none fits it gives a clear error listing who is online.
- The coordinator inbox gives each claimed message a lease.
- It marks tasks blocked when they:
  - wait for input;
  - stall;
  - fail the same way again;
  - hit a guard refusal.
- It cross-checks what agents claim against exit codes and test evidence.
- A cron scheduler and a digest run in the hub's timezone.
- The Discord bot:
  - acknowledges every message at once;
  - offers the direct `run`;
  - keeps a live progress message per task and posts the artifacts when it ends;
  - alerts on blocked tasks;
  - tells you when the coordinator hasn't picked up a message.
- Artifacts are uploaded to the hub and served with HTTP Range.
- There is a tailnet-only status page.
- Each step's latency is measured.
- CLI: `deckhand hub init|token|start|status|latency`.

**Worker**
- `tool.call` runs any worker tool, through a dispatcher shared with `serve`.
- `agent.run` runs agy, codex or claude in a tmux session per task. Its log streams to the hub,
  and the agent gets its own branch when the repo is on a protected one.
- The worker uploads artifacts to the hub and reports its capabilities (agents, Android
  devices, Flutter, repos).
- Fixed: after a reconnect, live events could overtake the replay and get dropped.

**Ops and docs**
- `scripts/hub-install.sh` (systemd or launchd) and `scripts/coordinator-poll.py` (wake-up
  probe for Muse's hook).
- `docs/coordinator-prompt.md`.

**Tests**: `tests/test_hub.py`, unit and e2e with real workers:
- an agent run with a fake agent;
- a worker guard refusing a write;
- a hub restart mid-task that loses nothing;
- an artifact upload with Range;
- MCP over HTTP with token scope.

The full suite passes (61 tests).

## Verified facts this rests on (PoC report 2026-12-19, tests 2026-12-20)

**Muse latency.** About 1 min warm, about 4 min cold, and about 14 min after a VM recycle
(`monitor.py` dies, and the watchdog runs every 10 min).

**Muse limits**
- The MCP timeout is 45 s per call, so hub tools wait 30 s and then return a `task_id`.
- The vault only injects secrets into HTTPS calls to registered hosts.
- A second gateway connection on the same Discord token conflicts, so the hub needs **its own bot**.

**Machines**
- `agy-devbox-01` auto-pauses, so it is a worker on demand, never a host.

## Still to do

**You** (see [HUB.md](HUB.md))
- Create the Tencent VM, Tailscale, Funnel and the ACL.
- Create the second Discord app.
- Store the hub token in Muse's vault.
- Paste the prompt, and add the hook that runs `coordinator-poll.py`.
- Stop `muse-discord`.

**To verify live**
- Muse hooks survive a VM recycle. If they do, the worst case drops from about 14 min to about 4 min.
- Funnel `--set-path /mcp` forwards exactly `/mcp`.
- The 2048 scenario end to end.

**agent-pool** (after Codex finishes TailAdmin)
- Show remote runs from the hub.
- Show `agent.run` tmux sessions as canvas tiles. Today the canvas only opens sessions for
  GitLab issues, i.e. work repos.
- Drop its own gateway once the hub runs.

**Later**
- The hub wakes worker VMs on demand.
- Mode B, if it is ever needed.

## Acceptance

**Slice 1**
- `@bot run` starts an agent on Mac B within seconds.
- A hub restart mid-task loses nothing (covered by tests).
- A sensitive repo gets 403 (covered by tests).

**Slice 2**
- The 2048 scenario via Muse.
- A forced stall shows up as blocked and reaches you with a clear question.
- A false "tests pass" claim gets flagged (covered by tests).
- The daily digest arrives.
