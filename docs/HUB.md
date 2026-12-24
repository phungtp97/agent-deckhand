# Hub: setup and operation

The hub is one always-on process that every worker connects to. It keeps the coordinator
inbox, routes tasks to the worker that fits, notices blocked work, runs schedules, and
talks to Discord. It is a package inside deckhand (`hub/`), switched on by
`"enabled": true` in `~/.config/deckhand/hub.json`.

New here? Follow [GETTING-STARTED.md](GETTING-STARTED.md) first: Discord bot, hub, setup page, workers, coordinator. This page is the reference.

Design and trade-offs: [hub-mcp-brief.md](hub-mcp-brief.md) and [hub-flow.html](hub-flow.html).

## Profiles

| | personal | xfarm |
|---|---|---|
| Where | Small always-on VM (Tencent Cloud Singapore) | A local machine |
| Listens on | The VM's Tailscale IP | 127.0.0.1 |
| Public `/mcp` for a coordinator outside the tailnet | Yes, through Tailscale Funnel | No |
| Discord bot | Yes | No |
| Coordinator | Muse | A local or approved AI (any MCP client) |

## Network

```
Discord ◀──── bot (outbound) ──┐
Muse ── HTTPS /mcp ── Funnel ──┤  hub VM: no inbound ports in the security group
                               │    tailnet :8700  /worker (WSS)  ◀── workers dial out
You (tailnet) ── :8701 /ui ────┘    tailnet :8701  /ui /api /artifacts /mcp
                                    loopback :8702 /mcp only  ◀── Funnel
```

- Only `/mcp` is public, and it needs a bearer token whose repo scope you set.
- Workers, the UI and artifacts are reachable on the tailnet only.
- The hub never connects to the Macs. Workers dial out to it.

Tailnet ACL (Tailscale admin → Access controls), tagging the VM `tag:hub` and the Macs `tag:worker`:

```json
{
  "tagOwners": {"tag:hub": ["autogroup:admin"], "tag:worker": ["autogroup:admin"]},
  "acls": [
    {"action": "accept", "src": ["tag:worker"], "dst": ["tag:hub:8700,8701"]},
    {"action": "accept", "src": ["autogroup:member"], "dst": ["tag:hub:8701"]}
  ]
}
```

Merge these rules into your existing policy; this is not the whole file. Without a rule
that lets `tag:hub` reach `tag:worker`, the hub cannot open connections to the Macs.

## Install (personal, Tencent Cloud Singapore)

1. **VM.** Create a Lighthouse or CVM instance in Singapore (1 vCPU / 1–2 GB is enough). Close all inbound ports in the security group except SSH from your IP, or none if you use Tailscale SSH.
2. **Tailscale.** Install it, run `sudo tailscale up --advertise-tags=tag:hub`, and enable Funnel for the tailnet in the admin console.
3. **Hub.** Run `git clone … && cd agent-deckhand`, then:
   ```bash
   scripts/hub-install.sh personal --discord-channel <channel id> --discord-users <your user id> \
     --timezone Asia/Ho_Chi_Minh --sensitive <work repos, comma-separated>
   ```
   It asks once for the Discord bot token (hidden input) and installs a systemd service.
4. **Funnel, `/mcp` only.** Run `sudo tailscale funnel --bg --set-path /mcp http://127.0.0.1:8702/mcp`.
   Check it from outside the tailnet:
   - `curl -i -X POST https://<vm>.<tailnet>.ts.net/mcp` returns 401 (a plain GET gets 404: only POST is served);
   - `curl -i https://<vm>.<tailnet>.ts.net/ui` must not show the hub UI.
5. **Setup page.** On the VM run `./deckhand hub setup-link` and open the link it prints on a device in your tailnet (one use, 10 minutes; the page then stays open for 1 hour). From there:
   - **➕ Add a worker**: type its id (e.g. `mac-c`) and its repos, press *Make join code*, and paste the command it shows on the new Mac. `deckhand join` trades the one-time code (15 minutes) for that worker's **own key**, saves it to `~/.config/deckhand/worker.secret` and installs the launchd/systemd service. No scp.
   - **🤖 Coordinators**: pick the repos, press *Create token*. It shows the token once, the MCP URL, the prompt and the wake-up hook, and offers `coordinator-poll.py` for download. ✏️ *Repos* changes what an existing coordinator may reach and keeps its token (CLI: `./deckhand hub token repos --name muse --repos a,b`). *Revoke* gives that coordinator 401 at once.
   - **🖥️ Workers**: who is online, which key each one uses, and *Revoke* (disconnects it now; it can come back only by joining again).
   - **Shared secret**: workers set up before join codes still use `worker.secret`. Once each of them has joined again, turn it off here.
   - **🩺 Hub**: *Check Funnel* (warns if anything but `/mcp` is public), *Check for updates*, *Update and restart*.

   The page is served on the tailnet listener only, never through Funnel. The CLI still works: `./deckhand hub token add --name muse --repos repo1,repo2` (a running hub picks it up without a restart).
6. **Workers (each Mac), by hand.** Only if you don't use the setup page:
   - Copy the secret: `scp vm:~/.local/share/deckhand-hub/worker.secret ~/.config/deckhand/worker.secret && chmod 600 ~/.config/deckhand/worker.secret`.
   - Keep it running: `scripts/worker-install.sh --hub <vm tailnet name> --worker-id mac-b --allow-repo <repo>` (or `--repos-root ~/code`). Log: `~/.local/share/remote-worker/worker.log`.
   - `--repos-root` makes every repo under that folder available (open workspace). Use `--allow-repo` for a strict list instead.
7. **Discord.** Use a bot of its own, with the Message Content intent enabled. Mention it in the channel: `@bot workers`.
8. **Muse.** Replace the PoC wiring (Muse talking to Discord itself and to one Mac's `deckhand serve`) with the hub:
   1. **Remove the old parts in Muse.** Ask Muse to stop and delete the `muse-discord` setup:
      - the `monitor.py` gateway process and its hooks (`watchdog`, `mention-watch`, the side-chat worker);
      - the bot token file `~/.config/muse-discord/bot_token` in Muse's VM. The hub bot owns Discord now; two gateway connections on one token fight each other;
      - the old MCP server entry for the single Mac (`deckhand serve`) and its token in the vault.
   2. **Stop the old server on the Mac** that ran `./deckhand serve` (and whatever exposed it: Funnel path, tunnel, launchd job). Workers only need `deckhand connect` now.
   3. **Add the hub.** In Muse, add the MCP server `https://<vm>.<tailnet>.ts.net/mcp`, store the token from the setup page (step 5) in the vault for that host, and approve the host once ("Always allow").
   4. **Instructions.** Send the setup page's *Give it its instructions* message: Muse saves one standing
      instruction to read its instructions from the hub (`coordinator_brief`) at the start of each session.
   5. **Wake-up hook.** Give Muse [scripts/coordinator-poll.py](../scripts/coordinator-poll.py) and a hook that runs it every 5 s with `HUB_MCP_URL=https://<vm>.<tailnet>.ts.net/mcp` (no `HUB_TOKEN`: the vault adds the header). Exit 0 starts a session whose first step is `inbox_next`; exit 2 means the hub is down.
   6. **Check.** In Discord, mention the bot with a plain sentence (not `run`), e.g. `@bot which workers are online?`. The bot reacts 🔜 at once, it turns into 👀 when Muse picks it up, and Muse replies under it, within about a minute when warm.

xfarm profile: run `scripts/hub-install.sh xfarm`. Everything stays on 127.0.0.1. Point the local coordinator's MCP client at `http://127.0.0.1:8701/mcp` with a token from step 5.

## Using it

**Discord (mention the bot)**

- `run <repo> [agy|codex|claude] [auto|edits] [30m|2h] <prompt>`: starts now, without the coordinator. The bot answers with a live progress message. The optional time limit defaults to 30 minutes (up to 4 h); the 🚀 Run modal has the same field.
- Live steps: agy and claude run with `--output-format stream-json`, and `worker/agentfmt.py` turns the stream into one line per step (`🔧 run_command: flutter create app`, `💬 …`, then the final answer). That is what the log, the tmux session and the live tail in Discord show.
- Restarts don't lose runs: stopping or updating a worker leaves its agents running in tmux. When the worker comes back, the hub hands it the runs it no longer knows about and it re-attaches (log, time limit and result continue). An update that needs a restart waits until the worker's running tasks finish.
- **Approvals in Discord.** agy runs over ACP (`agy acp --sandbox`, driven by `worker/acphost.py` inside the task's tmux session). When the agent wants to do something its mode doesn't allow on its own (a command outside the sandbox, network, an irreversible step), the bot posts **🔐 Approval needed** in the task's channel, mentions you, and shows the agent's options as buttons (Allow, Deny, and Always when offered). The agent waits; your click goes hub → worker → agent and it carries on. No answer in 15 minutes (`DECKHAND_APPROVAL_TIMEOUT`, seconds) means deny. The message is then edited to say who answered and how. Questions survive worker restarts. Modes over ACP: `auto` (safe steps run, risky ones ask), `edits` (file edits run, every command asks), `ask` (everything asks). The Flutter and Android SDKs (and `DECKHAND_AGENT_DIRS`) are added to the agent's workspace so it can use them. Claude and Codex use ACP when their adapters (`claude-code-acp`, `codex-acp`) are installed, otherwise print mode. `DECKHAND_ACP=0` on a worker turns ACP off.
- If REPORT.md starts with `Status: blocked` (or not done / failed / incomplete), the task is flagged ⚠️ with that reason even when the agent exited cleanly.
- Agent mode: `auto` (default) uses each CLI's own auto-approval, so the agent can run commands it judges safe (`flutter create`, tests, builds): `agy --mode auto`, `claude --permission-mode auto`, `codex exec --full-auto` with network on in its workspace sandbox. `edits` only lets it change files. Put `DECKHAND_AGENT_MODE=edits` in a worker's environment to cap every run there (e.g. a machine that also holds work code). A run where the agent says a tool was refused for lack of permission counts as failed, not succeeded.
- Reports: the agent is asked to write `.deckhand/out/REPORT.md` and to put deliverables (screenshots, APK, logs) in `.deckhand/out/`. That folder is emptied at the start of each run and kept out of git (`.git/info/exclude`). When the task ends, the worker uploads up to 10 files (100 MiB each) to the hub, and the bot posts **📝 Report** with the report text (or the last output lines when there is none) and the files attached; files over 10 MiB are linked on the hub instead. Workers never hold the Discord token.
- 📤 **Push** (on a finished agent task, after a confirmation) pushes the task branch to the worker repo's `origin` with the worker's own git credentials: never `--force`, never a protected branch, no password prompt. The reply links to "open a PR/MR" on GitHub or GitLab. **Push + draft PR** also opens a draft pull request with the GitHub CLI (`gh`, signed in on that worker), titled from the prompt with the report as its body.
- **A thread per task.** Each agent run gets a thread on its progress message; the report (with `changes.diff`, everything the agent changed, new files included) lands there and is pinned in it. **Reply in the thread to carry on**: while the task runs, your reply becomes its next step; once it's done, a new task starts on the same branch with the same agent, told what came before. Files you attach go to the agent. A pinned **📌 Running** message in the channel lists what runs now, with links to the threads. Turn them off with `"threads": false` / `"pinboard": false` in the `discord` block.
- Task buttons: 🔁 **Re-run**, 🔀 **Other agent** (the same prompt with another agent), 💬 **Ask** (a question about the task goes to the coordinator with the task attached). Finished tasks show how long they took (and the cost when the agent reports it).
- **Presets**: `preset save <name> <repo> [agent] [mode] [30m] <prompt>`, then `p <name> [more details]`; `preset` lists them, `preset rm <name>` deletes one.
- **Slash commands**: `/run` (repo autocomplete, agent, mode, minutes, `review_with`), `/status` (task autocomplete), `/control`, `/preset`, `/schedule` (a recurring prompt for the coordinator), `/setup`, `/dashboard`. They are registered when the bot connects.
- **Attachments**: images, logs, PDFs and voice notes sent to the bot are kept on the hub; the coordinator looks at them with `attachment_get` and can hand them to an agent (`run(attachments=[…])`, they land in `.deckhand/in/<task>/`). Voice notes are transcribed when the hub has whisper.cpp (`whisper-cli`, `ffmpeg`, a ggml model at `DECKHAND_WHISPER_MODEL`).
- `status [task]`, `cancel <task>`, `workers`, `blocked`, `digest`.
- `update check` lists new commits for the hub's branch. `update` fast-forwards, checks that the new code imports (and rolls back if it doesn't), then restarts the service; the bot says when it is back. Over SSH: `./deckhand hub update` then `sudo systemctl restart deckhand-hub`.
- Workers follow the hub: a worker that connects on the hub's branch but another commit gets an update task (once per hub version) and restarts itself. Turn it off with `"auto_update_workers": false` in the hub config.
- While a task runs, its progress message shows elapsed time and the last 8 output lines, edited in place (at most every 3 s). Agents in print mode (agy, `claude -p`) print mostly at the end, so the tail fills in late for them.
- The coordinator can put up to 3 control-panel cards under its reply (`reply` with `show`: `task:<id>`, `worker:<id>`, `workers`, `tasks`, `blocked`, `run`, `control`), so you answer with a button. It can only pick these views, never define buttons of its own.
- Context for the coordinator: every inbox message comes with `summary` (a short per-channel summary the coordinator keeps on the hub with `reply(summary=…)`), `recent` (the last messages in that channel with its replies) and `replying_to` (the Discord message you answered, with its task id). The setup page has an optional message that tells the coordinator how to use them.
- In the bot's own channel you don't need to mention it: every message from an allowed user goes to the coordinator (commands such as `run` or `control` still need the mention, so nothing runs by accident). Set `"listen_all": false` in the hub config's `discord` block to require the mention everywhere. A message that needs no answer (a note, an unfinished thought) gets a 👍 from the coordinator instead of a reply.
- While the coordinator works on your message, a "💭 Working on it… 12s" message under it lists the tools it calls and the short notes it sends with `progress`; its answer replaces that message (a 👍 removes it).
- Speed: each inbox message carries `now` (workers and running, blocked or recent tasks) so the coordinator can answer status questions without more calls, and `inbox_wait` lets a coordinator session stay open and get new messages within about a second (the wake-up hook holds off while it listens).
- Anything else goes to the coordinator inbox. Your message gets a 🔜 reaction at once (queued); it turns into 👀 when the coordinator picks it up. If the coordinator is silent, nothing is posted: the hub logs each silence longer than 2 min (`journalctl -u deckhand-hub | grep coordinator_gap`) and each message that waited over 10 min (`inbox_waiting_long`). Without the Add Reactions permission the bot answers "Got it (#id)" instead.

**Control panel** (`@bot control`)

One message with buttons, re-rendered in place (⬅️ Back returns). It works without the coordinator:

- 🚀 **Run** (or 🚀 **Run here** on a worker):
  1. pick a repo from those the online workers have;
  2. pick the agent;
  3. ✏️ write the prompt in a Discord form (modal), with an optional branch.

  Submitting starts the task like `@bot run`, with live progress in the channel.
- 🖥️ **Workers**: online/offline, then per worker:
  - CPU, RAM and disk; agents, tmux, Android and Flutter; repos; running tasks;
  - 📁 **Repos**: branch, uncommitted changes, last commit, `deckhand/*` branches;
  - 🩺 **Doctor**: git, tmux, agents, adb and disk checks;
  - 📱 **Android**: devices, and 📸 **Screenshot**;
  - ⏸️ **Pause** / ▶️ **Resume**: stop or restart taking new tasks;
  - ⬆️ **Update**: fast-forward and restart the worker service;
  - 🧹 **Cleanup**: close finished tmux sessions, delete old logs and artifacts.
- 📋 **Tasks**: 🧹 **Clear failed** hides failed and cancelled tasks from the lists, after a confirmation. Their history stays for digests.
- 📋 **Tasks** / ⚠️ **Blocked**: open a task, then 📜 **Log** (only you see it), 🛑 **Cancel**, 🔁 **Re-run** or ✅ **Unblock**. Task progress messages carry the same buttons.
- 🏠 **Hub**: version, uptime, coordinator (last check-in and its spend), disk, artifacts and latency, plus 🔍 **Check update**, ⬆️ **Update hub**, 🧹 **Clean artifacts**, 🛠️ **Setup link** and 📊 **Dashboard**.
- 🏊 **agent-pool** (also `@bot pool`, `/pool`): buttons to agent-pool's read-only Work and Quota pages. They are served from the Mac that runs agent-pool to your own tailnet devices (`scripts/web-tailnet.sh install` there; your Tailscale login only, never Funnel). Put the URL it prints in hub.json → `discord.agent_pool_url`.
- 🖥️ **Workers** → 🧩 **What can run where**: agents, Android, Flutter, tmux and repos per worker. An offline worker shows ⏰ **Wake** when another online worker shares its network (Wake-on-LAN, sent by that worker; a Mac needs "Wake for network access").
- 📱 **Android**: 📸 **Screenshot**, 📋 **Devices** (model, state, wireless), ☀️ **Wake screens**, 🔌 **Reconnect Wi-Fi**. Workers also keep wireless-debugging links busy and reconnect a phone that dropped (`DECKHAND_NO_ADB_KEEPALIVE=1` turns it off).
- 📦 **Add worker**: the install commands with this hub's name filled in. The secret is never posted.

Cancel and updates ask for confirmation. Clicks from anyone else get an ephemeral refusal.

The bot also posts alerts by itself:
- a worker offline for more than 30 minutes (`"alerts": {"offline_after_min": 30}` in the hub's discord config), in one message that is edited when it is back; a laptop's "😴 was asleep" notice only when it slept through a task;
- low disk on the hub or on a worker;
- a new hub version, checked every 6 h;
- the coordinator silent for 10 min while a message waits for it (one message, edited when it's back); while it is silent, the 🔜 answer to a new message says direct commands still work;
- the coordinator's spend at 80 % and 100 % of its cap, and credits under $1 (when it reports them, see `coordinator_report`).

Less noise:
- one status message per worker: its alerts within 6 h are added to that message instead of posted one by one; each has 🔕 **Mute 24 h** for its kind;
- one message per Android device, edited in place; a link that drops for less than 5 minutes is only counted ("dropped 5× in 2 h");
- quiet hours: `"alerts": {"quiet": "23:00-07:00"}` (hub timezone) holds alerts and posts them as one "🌙 During quiet hours" message after; approval questions still come, without the ping;
- `"log_channel_id": "<channel>"` in the `discord` block sends alerts to their own channel.

Workers report what only they can see:
- 📱 an Android device connected or disconnected, or waiting for "Allow USB debugging";
- 🔋 unplugged, battery below 20 %, charging again;
- 😴 the machine was asleep, reported on wake;
- 🔥 CPU limited by heat, and back to normal;
- 💥 restarted after an unexpected exit;
- 🔑 a coding agent failed because it is not signed in.

The hub also reports when a worker comes back on a new version, or gains or loses an agent or tmux.

The same alert is not repeated within 10 minutes.

Turn every alert off with `"alerts": false` in the `discord` section of `hub.json`.

Turn off some kinds only with `"alerts": {"off": ["battery", "sleep"]}`. The kinds are:
- from the hub: `offline`, `disk`, `update`, `budget`, `coordinator`;
- from workers: `android`, `adb_unauth`, `battery`, `sleep`, `thermal`, `crash`, `agent_auth`, `version`, `agents`.

**A running agent**

- Each `agent.run` runs in tmux on the worker: `tmux -L deckhand attach -t dh-<task>`.
- When the agent exits, the shell stays open so you can continue by hand.
- If the repo is on a protected branch, the agent works on `deckhand/<task>`.

**Needs attention**

The hub marks a task blocked when:
- the agent waits for input;
- no events have arrived for 10 min;
- the same failure repeats;
- a guard refuses an action;
- the agent claims "tests pass" or "build succeeded" but the exit code or the log says otherwise.

You see it in Discord, in `blocked`, on the UI, and the coordinator sees it in `blocked_list`.

**Schedules**

The coordinator calls `schedule_add`, for example a daily digest:

```json
{"name": "morning digest", "cron": "0 8 * * *", "action": {"type": "digest", "hours": 24}}
```

Action types:
- `run`: start an agent;
- `delegate`: call a worker tool;
- `inbox`: send a prompt to the coordinator, e.g. "check blockers and report";
- `digest`.

A schedule runs with the repo scope of the token that created it.

**Latency**

`./deckhand hub latency` shows p50/p90 for:
- Discord ack;
- coordinator pickup and reply;
- task start and total time.

**State**

Everything is in `~/.local/share/deckhand-hub/hub.sqlite3`. A restart loses nothing: workers resume their sessions and replay missed events. Artifacts are kept for 14 days, and the oldest go first when they take more than `artifact_total_mb` (3000).

`./deckhand hub export <file>` saves schedules, coordinator instructions, presets, conversation summaries and the brain; `./deckhand hub import <file>` loads them on a new hub. Tokens and secrets are not in it.

**Dashboard** (`/ui`, tailnet only): workers, tasks, logs, what waits, and an audit list (who started, approved, pushed and answered what). It needs a sign-in: 📊 **Dashboard** in the panel (or `@bot ui`, `/dashboard`) gives you a one-use link that keeps that browser signed in for 30 days, so a coordinator's machine on the tailnet can't read it. On a phone, Add to Home Screen to use it like an app. `./deckhand hub status` on the hub still works (it reads a local token from the data folder).

## Coordinator contract (MCP)

| Tool | Purpose |
|---|---|
| `coordinator_brief` | The coordinator's instructions: the repo's [coordinator-prompt.md](coordinator-prompt.md) plus your additions from the setup page (📝), kept in the hub's database. Inbox messages carry `brief_version` |
| `inbox_peek` / `inbox_next` / `reply` | Wake-up probe; take the next message; answer it (in Discord, with a task's screenshots/videos attached) |
| `run` | Coding agent on a repo, on a worker that has it (same as `@bot run`) |
| `delegate` + every worker tool (`repo_read`, `android_*`, `flutter_mcp_call`, …) | Run on a worker; optional `worker_id`; waits up to 30 s, then returns a `task_id` |
| `task_status` / `task_log` / `task_cancel` | Follow work; `task_log` shows the log tail and flags for cross-checking |
| `blocked_list` / `task_unblock` | What needs attention; clear after handling |
| `workers` | Who is online and what they can do. When nobody is online, say the machines are off |
| `digest`, `schedule_add` / `schedule_list` / `schedule_remove` | Reports and recurring work |
| `attachment_get` | A file sent with a message: images as images, text/PDF as text, voice notes transcribed when possible |
| `run(then=[…], review_with=…)` | Chains: each step starts on the same branch when the one before succeeded; `review_with` adds a no-edit review by another agent |
| `brain_read` / `brain_write` / `history_search` | Long-term notes on the hub (`repos/<repo>.md`, `decisions.md`, `notes/`; a local git repo, no remote) and search over past messages, replies and tasks |
| `coordinator_report` | The coordinator's own spend (shown in the panel, alerts at 80 %/100 %) |
| `progress` / `acknowledge` | A line in the live status message; close a message without words |

A coordinator token may start at most 20 agent runs an hour (`"limits": {"runs_per_hour": 20}` in hub.json; people in Discord are not limited). Agent output it reads (`task_log`, results) is marked as data, not instructions.

The setup page's 🤖 section has **Test the coordinator**: a message goes into the inbox and the page shows when it is taken and answered.

Any MCP client can coordinate. Swapping Muse for another coordinator only means giving it a token.

### Self-hosted coordinator (example: Hermes Agent)

A CLI agent can run on the hub VM itself and coordinate through the loopback `/mcp`
(`127.0.0.1:8702`, the port Funnel uses): the token never leaves the VM and needs no Funnel.
[Hermes Agent](https://hermesagent.com/docs) is one such client; which model it uses is up to you.
Check each command against the Hermes docs for your version.

1. **Token.** On the setup page (🤖 Coordinators) create a token, e.g. `hermes`, for your personal
   repos only. Never give it work repos if its model provider isn't approved for them.
2. **Install** as the hub user, without the browser it doesn't need:
   `curl -fsSL https://hermesagent.com/install.sh | bash -s -- --skip-browser --no-gateway-service`
3. **Model.** `hermes model` (or `model:` in `~/.hermes/config.yaml`). Keys go in `~/.hermes/.env`
   (`hermes config set <PROVIDER>_API_KEY ...`), never in this repo or Discord.
4. **Hub tools.** In `~/.hermes/config.yaml`, with `HUB_TOKEN=dhk_...` in `~/.hermes/.env`:
   ```yaml
   mcp_servers:
     deckhand:
       url: "http://127.0.0.1:8702/mcp"
       headers:
         Authorization: "Bearer ${HUB_TOKEN}"
   agent:
     max_turns: 30
   ```
   Turn off the agent's own terminal and file tools (`--toolsets`, see `hermes tools`): it
   coordinates through the hub's tools, the work runs on workers.
5. **Instructions.** They live on the hub: the repo default plus your additions (📝 *Coordinator instructions* on the setup page).
   Hermes reads `AGENTS.md` from its working directory, and the wake script below rewrites it
   from the hub before each run (`BRIEF_FILE`), so an edit on the page reaches the next message:
   `mkdir -p ~/coordinator`.
6. **Wake on messages, not on a timer.** `scripts/coordinator-wake.sh` peeks the inbox every 5 s
   without a model and starts the agent only when something waits:
   ```ini
   # ~/.config/systemd/user/deckhand-coordinator.service
   [Service]
   WorkingDirectory=%h/coordinator
   EnvironmentFile=%h/.hermes/.env
   Environment=HUB_MCP_URL=http://127.0.0.1:8702/mcp
   Environment=BRIEF_FILE=%h/coordinator/AGENTS.md
   ExecStart=%h/agent-deckhand/scripts/coordinator-wake.sh %h/.local/bin/hermes -z "Handle the deckhand hub inbox: inbox_next until it is empty, answer each message, then stop."
   Restart=always
   [Install]
   WantedBy=default.target
   ```
   To report its spend, add `Environment=BUDGET_CMD=%h/agent-deckhand/scripts/coordinator-budget.py`: it reads
   the provider's own usage endpoint with the key already in `.env` (OpenRouter today; pipe JSON in for another)
   and sends only the dollar amounts to the hub, at most every 10 minutes.
   `systemctl --user daemon-reload && systemctl --user enable --now deckhand-coordinator`,
   and `sudo loginctl enable-linger $USER` so it keeps running after you log out.
   Logs: `journalctl --user -u deckhand-coordinator -f`.

## Mode B (on-demand hub): reserved

Mode B is not built. The design keeps it possible: state is in SQLite, workers reconnect
on their own, and nothing assumes the hub was up the whole time. Trade-offs are in
[hub-flow.html](hub-flow.html).
