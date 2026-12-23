# Getting started: hub, workers, Discord and a coordinator

From nothing to "`@bot` runs a coding agent on my Mac and reports back". About 30 minutes.

You need:

- a small always-on machine for the **hub**: a 1 vCPU / 1–2 GB Linux VM is enough (a Mac works too);
- one or more **worker** machines (Macs or Linux) with the coding agent CLIs you use (agy, codex, claude);
- a free **Tailscale** account (all machines join one tailnet);
- a **Discord** server where you can add a bot;
- optional: a **coordinator**, an AI that plans and follows up for you over MCP (Muse, or any MCP client).

Nothing is exposed to the internet except the coordinator endpoint `/mcp`, and only if you use an outside coordinator.

---

## 1. Make the Discord bot

1. Open the [Developer Portal](https://discord.com/developers/applications) → **New Application** (any name).
2. **Bot** tab → turn on **Message Content Intent** → **Reset Token** → copy the token. Keep it for step 3; it is a password.
3. In Discord: **Settings → Advanced → Developer Mode** on. Then right-click the channel the bot should use → **Copy Channel ID**, and right-click your own name → **Copy User ID**.

You invite the bot to your server in step 4, from the setup page (it builds the link with the right permissions).

## 2. Tailscale on every machine

Tailscale is the private network between your machines. The hub listens only on it, and workers dial the hub through it.

1. **Create a tailnet.** Sign up at [tailscale.com](https://tailscale.com) (free plan is enough).
2. **Admin console → DNS.** Check that **MagicDNS** is on, so machines reach each other by name (`deckhand-hub`). If you will use an outside coordinator, turn on **HTTPS Certificates** as well (Funnel needs it).
3. **Admin console → Access controls.** Add these entries to the policy file, merging them with what is already there:
   ```json
   {
     "tagOwners": { "tag:hub": ["autogroup:admin"] },
     "acls": [
       { "action": "accept", "src": ["autogroup:member"], "dst": ["tag:hub:8700,8701"] }
     ],
     "nodeAttrs": [
       { "target": ["tag:hub"], "attr": ["funnel"] }
     ]
   }
   ```
   - `tagOwners` must be saved **before** step 4, or tagging the hub fails.
   - The `acls` rule lets your machines reach the hub's worker port (8700) and setup page (8701). A brand-new tailnet allows everything by default; that works too, and you can tighten it later.
   - `nodeAttrs` allows Funnel on the hub. Leave it out if you don't use an outside coordinator.
4. **Hub machine** (Linux):
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up --advertise-tags=tag:hub --hostname=deckhand-hub
   ```
   Open the login link it prints. A tagged machine doesn't expire, so the hub stays reachable. On a Mac hub, install the app instead and run the same `tailscale up` in its CLI.
5. **Each worker and your own computer or phone:** install the [Tailscale app](https://tailscale.com/download) and log in with the same account. No tag needed.
6. **Check** from a worker:
   ```bash
   tailscale ping deckhand-hub
   ```
   It must answer `pong`. After step 3, `curl http://deckhand-hub:8701/healthz` must answer `{"ok": true}`.

Stricter setups (tagging workers, workers allowed only to 8700) are in [HUB.md → Network](HUB.md#network).

## 3. Install the hub

On the hub machine:

```bash
git clone -b feat/hub https://github.com/phungtp97/agent-deckhand.git ~/agent-deckhand
cd ~/agent-deckhand
scripts/hub-install.sh personal --discord-channel <channel id> --discord-users <your user id> \
  --timezone <e.g. Europe/Rome> --sensitive <work repos no coordinator may touch, comma-separated>
```

- It asks for the **bot token** once (input hidden) and installs a service (systemd, or launchd on macOS).
- Changing Discord later: `./deckhand hub discord --token` (asks again, hidden), `./deckhand hub discord --channel <id> --users <id>`, then restart the hub.
- Outside coordinator only: publish `/mcp` and nothing else:
  ```bash
  sudo tailscale funnel --bg --set-path /mcp http://127.0.0.1:8702/mcp
  ```

Everything else is done from the setup page.

## 4. Open the setup page

```bash
./deckhand hub setup-link
```

Open the link it prints on any device in your tailnet. The link works once and for 10 minutes; the page then stays open for an hour. Run the command again whenever you need the page.

- **💬 Discord** → **Invite link** → add the bot to your server and check it can see the channel. The page warns if Message Content Intent is off.
- **🩺 Hub** → **Check Funnel**: it must say that only `/mcp` is public (or that Funnel is off, if you don't use an outside coordinator).

## 5. Add workers

On the setup page, **➕ Add a worker**:

1. Type an id (`mac-a`) and the repos it may use. Prefer a list of repos; use a whole folder only on a machine that has no work or sensitive code in it.
2. Press **Make join code** and paste the command it shows on that machine. It clones deckhand if needed, gets the worker's own key with the one-time code (valid 15 minutes) and installs the worker service.
3. The worker shows up 🟢 on the page. In Discord: `@bot workers`.

Remove a machine: **Revoke** on the page. It is disconnected at once and comes back only with a new join code.

## 6. Use it from Discord

- `@bot control`: buttons for everything (🚀 Run, workers, tasks, logs).
- `@bot run <repo> <what to do>`: starts an agent now. A progress message updates live; the agent's report and files (screenshots, APK…) are posted when it ends.
- When an agent wants to do something risky (network, a command outside its sandbox), the bot asks you with **Allow / Deny** buttons.

You can stop here: everything above works without a coordinator.

## 7. Optional: a coordinator

A coordinator reads your plain-language messages (`@bot build X on whichever Mac is free and check it`), splits them into tasks, follows them up and reports.

1. Setup page → **🤖 Coordinators** → a name, the repos it may reach (sensitive repos are never offered) → **Create token**.
2. The page now shows numbered steps with your hub's address already filled in. For an agent-style coordinator such as Muse, send each message in order:
   1. **Connect to the hub.** When it asks for the token (Secure Entry or its secret vault), paste the token there. Never paste it in a chat or in Discord.
   2. **Give it its instructions.** After this you can close the page.
   3. **Wake it up when there is work** (a hook that checks the hub every 5 seconds).
   4. **Try it:** `@bot which workers are online?`. The bot reacts 🔜 at once (queued); it turns into 👀 when the coordinator picks it up, and the reply comes under your message.
3. Other MCP clients (Claude Code, Cursor, a local agent): use the URL and token as a bearer header, and as system prompt the one-line *Give it its instructions* message (it reads the rest from the hub with `coordinator_brief`). Add your own rules on the setup page (📝 *Coordinator instructions*).

Later: **✏️ Repos** changes what it may reach and keeps the token. **Revoke** cuts it off at once.

Never give a coordinator on a free or consumer plan access to work or customer code. Those plans may keep or train on what they see.

---

## When something is off

| What you see | What to do |
|---|---|
| The setup link says "You need a fresh setup link" | Links work once. Run `./deckhand hub setup-link` again. |
| The bot is online but ignores you | Message Content Intent is off, or your user id isn't in `--users`. The 💬 Discord section shows both. |
| The bot doesn't come online | Wrong token: `./deckhand hub discord --token`, then restart the hub. |
| A join command says it cannot reach the hub | Tailscale is off on that machine (`tailscale ping deckhand-hub`), or the access controls don't allow ports 8700–8701. |
| `tailscale up --advertise-tags` fails | `tag:hub` isn't in `tagOwners` yet (step 2.3). |
| The Funnel command fails | HTTPS Certificates or the `funnel` attribute for `tag:hub` is missing (step 2.2–2.3). |
| A worker stays offline after joining | Its log: `~/.local/share/remote-worker/worker.log`. |
| The coordinator gets 401 | Wrong token in its vault, or the vault doesn't add the header for the hub's host. Create a new one (Revoke, then Create). |
| The coordinator works when you open it but never answers in Discord | Its wake-up hook (step 7.2.3) isn't running. |
| **Check Funnel** shows more than `/mcp` | Reset Funnel and publish only `/mcp`: `sudo tailscale funnel reset`, then the command from step 3. |

More detail (profiles, network, every Discord command, approvals, updates): [HUB.md](HUB.md).
