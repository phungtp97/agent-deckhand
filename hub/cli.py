"""`deckhand hub ...`: init, start, token, status."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import os
import secrets
import signal
import subprocess
import sys

from hub.config import DEFAULT_CONFIG_PATH, PROFILES, HubConfig, is_private_bind


def _tailscale_ip() -> str | None:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5).stdout.strip()
        return out.splitlines()[0] if out else None
    except Exception:
        return None


def cmd_init(a: argparse.Namespace) -> int:
    cfg = HubConfig.load(a.config)
    cfg.enabled = True
    cfg.profile = a.profile
    prof = PROFILES[a.profile]
    if a.bind:
        cfg.bind = a.bind
    elif prof["bind"] == "tailscale":
        ip = _tailscale_ip()
        if not ip:
            print("Tailscale IP not found: install Tailscale and run `tailscale up`, or pass --bind.", file=sys.stderr)
            return 2
        cfg.bind = ip
    else:
        cfg.bind = prof["bind"]
    if not is_private_bind(cfg.bind):
        print(f"refusing bind {cfg.bind}: use 127.0.0.1 or a Tailscale IP", file=sys.stderr)
        return 2
    cfg.public_mcp = bool(prof["public_mcp"])
    cfg.discord = dict(cfg.discord or {})
    if a.discord_channel:
        cfg.discord.update(channel_id=a.discord_channel, token_file=a.discord_token_file or os.path.join(cfg.data_dir, "discord.token"),
                           allowed_user_ids=[u for u in (a.discord_users or "").split(",") if u.strip()])
    elif a.discord_users:
        cfg.discord["allowed_user_ids"] = [u for u in a.discord_users.split(",") if u.strip()]
    # re-running init keeps an existing Discord setup
    cfg.discord["enabled"] = bool(prof["discord"]) and bool(cfg.discord.get("channel_id"))
    if a.timezone:
        cfg.timezone = a.timezone
    if a.public_url:
        cfg.public_base_url = a.public_url
    cfg.private_base_url = f"http://{cfg.bind}:{cfg.api_port}"
    if a.sensitive:
        cfg.sensitive_repos = [r.strip() for r in a.sensitive.split(",") if r.strip()]
    os.makedirs(cfg.data_dir, mode=0o700, exist_ok=True)
    sec_path = cfg.worker_secret_file or os.path.join(cfg.data_dir, "worker.secret")
    if not os.path.isfile(sec_path):
        with open(sec_path, "w", encoding="utf-8") as f:
            f.write(secrets.token_urlsafe(48))
        os.chmod(sec_path, 0o600)
    cfg.worker_secret_file = sec_path
    cfg.save(a.config)
    print(json.dumps({
        "config": a.config,
        "profile": cfg.profile,
        "worker_url": f"ws://{cfg.bind}:{cfg.worker_port}/worker",
        "api": cfg.private_base_url,
        "public_mcp_local": f"http://127.0.0.1:{cfg.public_mcp_port}/mcp" if cfg.public_mcp else None,
        "worker_secret_file": sec_path,
        "next": [
            "deckhand hub token add --name muse --repos <personal repos>",
            "deckhand hub setup-link   (add workers and coordinator tokens from a web page)",
            f"tailscale funnel --bg --set-path /mcp http://127.0.0.1:{cfg.public_mcp_port}/mcp" if cfg.public_mcp else "",
            "deckhand hub start",
        ],
    }, indent=2))
    return 0


def cmd_token(a: argparse.Namespace) -> int:
    cfg = HubConfig.load(a.config)
    if a.action == "add":
        repos = [r.strip() for r in (a.repos or "*").split(",") if r.strip()]
        deny = [r.strip() for r in (a.deny or "").split(",") if r.strip()]
        tok = cfg.add_token(a.name, repos, deny, a.allow_sensitive)
        cfg.save(a.config)
        print(json.dumps({"name": a.name, "token": tok, "repos": repos, "note": "Shown once. Store it in the coordinator's secret vault."}, indent=2))
    elif a.action == "repos":  # change the scope, keep the token
        repos = [r.strip() for r in (a.repos or "").split(",") if r.strip()]
        hit = [t for t in cfg.tokens if t.get("name") == a.name]
        if not hit or not repos:
            print(f"usage: deckhand hub token repos --name <existing> --repos a,b (known: {[t.get('name') for t in cfg.tokens]})", file=sys.stderr)
            return 2
        hit[0]["repos"] = repos
        cfg.save(a.config)
        print(json.dumps({"name": a.name, "repos": repos, "note": "Token unchanged; a running hub picks this up."}, indent=2))
    elif a.action == "list":
        print(json.dumps([{k: v for k, v in t.items() if k != "sha256"} for t in cfg.tokens], indent=2))
    elif a.action == "remove":
        cfg.tokens = [t for t in cfg.tokens if t.get("name") != a.name]
        cfg.save(a.config)
        print(json.dumps({"removed": a.name}))
    return 0


def cmd_start(a: argparse.Namespace) -> int:
    cfg = HubConfig.load(a.config)
    if not cfg.enabled:
        print(f"hub is disabled in {a.config}; run `deckhand hub init` first", file=sys.stderr)
        return 2
    from hub.server import Hub

    secret = cfg.worker_secret()
    bot = None
    hub = Hub(cfg, secret, config_path=a.config, restart=lambda: os.kill(os.getpid(), signal.SIGTERM))
    d = cfg.discord or {}
    if d.get("enabled"):
        from hub.discord import DiscordHubBot
        from plugins.discord.adapter import DiscordRestClient

        tok_path = d.get("token_file") or os.path.join(cfg.data_dir, "discord.token")
        token = os.environ.get("DISCORD_BOT_TOKEN") or (open(tok_path).read().strip() if os.path.isfile(tok_path) else "")
        if not token:
            print(f"Discord is enabled but no token at {tok_path}", file=sys.stderr)
            return 2
        bot = DiscordHubBot(hub.state, DiscordRestClient(token, extra_secrets=(secret,)), d["channel_id"],
                            d.get("allowed_user_ids") or [], token, cfg.coordinator_nudge_after_s)
        hub.notifier = bot
        hub.mcp.notifier = bot
        bot.panel.cleanup_artifacts = hub.cleanup_artifacts

    async def main():
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, stop.set)
        extra = [bot.run()] if bot else []
        if bot:
            bot.loop = loop
        runner = asyncio.create_task(hub.serve(extra=extra))
        await stop.wait()
        runner.cancel()
        hub.shutdown()

    asyncio.run(main())
    return 0


def cmd_discord(a: argparse.Namespace) -> int:
    """Set or replace the Discord bot token (hidden input), channel and allowed users."""
    import getpass

    cfg = HubConfig.load(a.config)
    d = dict(cfg.discord or {})
    tok_path = d.get("token_file") or os.path.join(cfg.data_dir, "discord.token")
    if a.token:
        tok = getpass.getpass("Discord bot token (input hidden): ").strip()
        if len(tok) < 50 or " " in tok:
            print("that does not look like a bot token (Developer Portal → your app → Bot → Reset Token)", file=sys.stderr)
            return 2
        os.makedirs(os.path.dirname(tok_path), mode=0o700, exist_ok=True)
        fd = os.open(tok_path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tok)
        os.replace(tok_path + ".tmp", tok_path)
        d["token_file"] = tok_path
    if a.channel:
        d["channel_id"] = a.channel.strip()
    if a.users is not None:
        d["allowed_user_ids"] = [u.strip() for u in a.users.split(",") if u.strip()]
    d["enabled"] = bool(PROFILES[cfg.profile]["discord"] or a.channel) and bool(d.get("channel_id")) and os.path.isfile(tok_path)
    cfg.discord = d
    cfg.save(a.config)
    print(json.dumps({"enabled": d["enabled"], "channel_id": d.get("channel_id"), "allowed_user_ids": d.get("allowed_user_ids"),
                      "token_saved": os.path.isfile(tok_path),
                      "next": "restart the hub: sudo systemctl restart deckhand-hub  (macOS: launchctl kickstart -k gui/$(id -u)/dev.deckhand.hub)"},
                     indent=2))
    return 0


def cmd_setup_link(a: argparse.Namespace) -> int:
    from hub.setup import make_setup_link
    from hub.store import Store

    cfg = HubConfig.load(a.config)
    if not cfg.enabled:
        print(f"hub is disabled in {a.config}; run `deckhand hub init` first", file=sys.stderr)
        return 2
    link = make_setup_link(Store(os.path.join(cfg.data_dir, "hub.sqlite3")), cfg, a.host or "")
    print(f"Open on a device in your tailnet (one use, valid 10 minutes):\n\n  {link['url']}\n")
    return 0


def cmd_status(a: argparse.Namespace) -> int:
    import urllib.request

    from hub.server import local_token

    cfg = HubConfig.load(a.config)
    url = f"http://{cfg.bind}:{cfg.api_port}/api/state"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"X-Deckhand-Local": local_token(cfg.data_dir)}), timeout=5) as r:
        st = json.loads(r.read())
    print(json.dumps({"workers": [(w["worker_id"], w["online"]) for w in st["workers"]],
                      "active": [(t["task_id"], t["status"]) for t in st["tasks"] if t["status"] not in ("succeeded", "failed", "cancelled")],
                      "blocked": [(t["task_id"], t["blocked_reason"]) for t in st["blocked"]],
                      "inbox_waiting": len(st["inbox_waiting"]), "coordinator": st["coordinator"]}, indent=2))
    return 0


def cmd_latency(a: argparse.Namespace) -> int:
    import urllib.request

    from hub.server import local_token

    cfg = HubConfig.load(a.config)
    req = urllib.request.Request(f"http://{cfg.bind}:{cfg.api_port}/api/latency?days={a.days}",
                                 headers={"X-Deckhand-Local": local_token(cfg.data_dir)})
    with urllib.request.urlopen(req, timeout=5) as r:
        data = json.loads(r.read())
    if not data:
        print("no measurements yet")
    for k, v in data.items():
        print(f"{k:28} n={v['n']:<4} p50={v['p50']:>8.1f}s  p90={v['p90']:>8.1f}s  max={v['max']:>8.1f}s")
    return 0


def cmd_update(a: argparse.Namespace) -> int:
    from hub import selfupdate

    if a.check:
        c = selfupdate.check()
        print(json.dumps(c, indent=2))
        return 0
    r = selfupdate.apply()
    print(json.dumps(r, indent=2))
    if r.get("updated"):
        print("restart to load it: sudo systemctl restart deckhand-hub  (macOS: launchctl kickstart -k gui/$(id -u)/dev.deckhand.hub)")
    return 1 if r.get("error") else 0


EXPORT_META = ("brief:saved", "brief:history", "preset:")


def cmd_export(a: argparse.Namespace) -> int:
    """Settings worth keeping when the hub moves: schedules, coordinator instructions, presets, conversation
    summaries and the brain folder. Not tokens or secrets (they stay in hub.json / worker.secret)."""
    import base64
    import io
    import tarfile

    from hub.store import Store

    cfg = HubConfig.load(a.config)
    st = Store(os.path.join(cfg.data_dir, "hub.sqlite3"))
    meta = [r for r in st.q("SELECT key, value FROM meta") if r["key"].startswith(EXPORT_META)]
    out = {"version": 1, "exported_at": time.time(), "schedules": st.q("SELECT * FROM schedules"), "meta": meta,
           "chat_context": st.q("SELECT * FROM chat_context")}
    brain = os.path.join(cfg.data_dir, "brain")
    if os.path.isdir(brain):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            tar.add(brain, arcname="brain")
        out["brain_tgz_b64"] = base64.b64encode(buf.getvalue()).decode()
    with open(a.file, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, default=str)
    print(f"exported {len(out['schedules'])} schedule(s), {len(meta)} setting(s), "
          f"{len(out['chat_context'])} summary(ies){', the brain' if 'brain_tgz_b64' in out else ''} to {a.file}")
    return 0


def cmd_import(a: argparse.Namespace) -> int:
    import base64
    import io
    import tarfile

    from hub.store import Store

    cfg = HubConfig.load(a.config)
    st = Store(os.path.join(cfg.data_dir, "hub.sqlite3"))
    with open(a.file, encoding="utf-8") as f:
        data = json.load(f)
    if data.get("version") != 1:
        print("not a deckhand hub export (version 1)", file=sys.stderr)
        return 2
    enc = lambda v: json.dumps(v) if isinstance(v, (dict, list)) else v  # noqa: E731
    for r in data.get("schedules") or []:
        cols = list(r)
        st.x(f"INSERT OR REPLACE INTO schedules({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [enc(r[c]) for c in cols])
    for r in data.get("meta") or []:
        if str(r.get("key", "")).startswith(EXPORT_META):
            st.meta_set(r["key"], r["value"])
    for r in data.get("chat_context") or []:
        cols = list(r)
        st.x(f"INSERT OR REPLACE INTO chat_context({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [enc(r[c]) for c in cols])
    if data.get("brain_tgz_b64"):
        brain = os.path.join(cfg.data_dir, "brain")
        if os.path.isdir(brain) and not a.replace_brain:
            print("brain folder exists: kept (pass --replace-brain to overwrite it)")
        else:
            import shutil

            shutil.rmtree(brain, ignore_errors=True)
            with tarfile.open(fileobj=io.BytesIO(base64.b64decode(data["brain_tgz_b64"])), mode="r:gz") as tar:
                for m in tar.getmembers():  # only regular files and folders under brain/
                    if not (m.isfile() or m.isdir()) or not m.name.startswith("brain") or ".." in m.name.split("/"):
                        raise ValueError(f"unexpected entry in the export: {m.name}")
                tar.extractall(cfg.data_dir)
    print(f"imported {len(data.get('schedules') or [])} schedule(s), {len(data.get('meta') or [])} setting(s)"
          f"{', the brain' if data.get('brain_tgz_b64') else ''}; restart the hub to pick up schedules")
    return 0


def add_parser(sub) -> None:
    p = sub.add_parser("hub", help="Run the hub: workers, tasks, coordinator inbox, Discord bot, schedules")
    p.add_argument("--config", default=os.environ.get("DECKHAND_HUB_CONFIG", DEFAULT_CONFIG_PATH))
    hs = p.add_subparsers(dest="hub_cmd", required=True)
    i = hs.add_parser("init", help="Create or update the hub config and worker secret, and switch the hub on")
    i.add_argument("--profile", choices=sorted(PROFILES), default="personal")
    i.add_argument("--bind", help="Default: Tailscale IP (personal) or 127.0.0.1 (xfarm)")
    i.add_argument("--discord-channel")
    i.add_argument("--discord-users", help="Comma-separated Discord user IDs allowed to use the bot")
    i.add_argument("--discord-token-file")
    i.add_argument("--timezone", help="e.g. Asia/Ho_Chi_Minh (for schedules)")
    i.add_argument("--public-url", help="Funnel URL, e.g. https://hub.<tailnet>.ts.net")
    i.add_argument("--sensitive", help="Comma-separated repos no coordinator token may reach")
    i.set_defaults(func=cmd_init)
    t = hs.add_parser("token", help="Coordinator tokens (MCP bearer) with repo scope")
    t.add_argument("action", choices=["add", "repos", "list", "remove"])
    t.add_argument("--name", default="muse")
    t.add_argument("--repos", help="Comma-separated repos in scope ('*' = all non-sensitive)")
    t.add_argument("--deny", help="Comma-separated repos to exclude")
    t.add_argument("--allow-sensitive", action="store_true")
    t.set_defaults(func=cmd_token)
    s = hs.add_parser("start", help="Run the hub in the foreground (systemd/launchd run this)")
    s.set_defaults(func=cmd_start)
    dc = hs.add_parser("discord", help="Set the Discord bot token (hidden input), channel and allowed users")
    dc.add_argument("--token", action="store_true", help="Ask for the bot token (input hidden) and save it (0600)")
    dc.add_argument("--channel", help="Channel id the bot posts in")
    dc.add_argument("--users", help="Comma-separated Discord user ids allowed to use the bot")
    dc.set_defaults(func=cmd_discord)
    sl = hs.add_parser("setup-link", help="Print a one-time link to the setup page (add workers and coordinators)")
    sl.add_argument("--host", help="Host name to put in the link (default: this machine's tailnet name)")
    sl.set_defaults(func=cmd_setup_link)
    st = hs.add_parser("status", help="Workers, active and blocked tasks")
    st.set_defaults(func=cmd_status)
    lt = hs.add_parser("latency", help="Per-step latency (Discord ack, coordinator pickup/reply, task start/total)")
    lt.add_argument("--days", type=float, default=7)
    lt.set_defaults(func=cmd_latency)
    ex = hs.add_parser("export", help="Save schedules, coordinator instructions, presets, summaries and the brain to a file")
    ex.add_argument("file")
    ex.set_defaults(func=cmd_export)
    im = hs.add_parser("import", help="Load a file from `hub export` (on a new hub)")
    im.add_argument("file")
    im.add_argument("--replace-brain", action="store_true")
    im.set_defaults(func=cmd_import)
    up = hs.add_parser("update", help="Fast-forward the hub's checkout and verify it imports (then restart the service)")
    up.add_argument("--check", action="store_true", help="only show pending commits")
    up.set_defaults(func=cmd_update)
