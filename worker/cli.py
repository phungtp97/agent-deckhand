"""Unified CLI entrypoint for agent-deckhand (`./deckhand`; `./remote-worker` is an alias) (bootstrap, connect, serve, discord, run, stream, doctor)."""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import platform
import shutil
import signal
import subprocess
import sys

from plugins.discord.adapter import build_alert_card, build_uat_evidence_card, send_webhook
from worker import connector as connector_mod
from worker.bootstrap import bootstrap_ssh
from worker.compute import COMPUTE_PRESETS
from worker.discord_bot import DiscordBotRunner, load_env_file
from worker.executor import LocalTaskManager, RepoAllowlist
from worker.serve import LiveDiscordDashboard, StandaloneHttpServer, load_or_create_token

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STREAMER_PY = os.path.join(ROOT, "stream", "streamer.py")
DEFAULT_STATE_DIR = os.path.expanduser("~/.local/share/remote-worker")


def _parse_repo_map(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in items or ():
        if "=" not in raw:
            raise ValueError(f"invalid --repo-map '{raw}' (expected name=/path/to/repo)")
        k, v = raw.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def _split_csv(val: str | None) -> list[str]:
    return [x.strip() for x in (val or "").split(",") if x.strip()]


def collect_doctor_report() -> dict:
    bins = {
        t: shutil.which(t) is not None
        for t in ("python3", "git", "ssh", "ssh-keygen", "flutter", "dart", "xvfb-run")
    }
    mods = {m: importlib.util.find_spec(m) is not None for m in ("PIL", "psutil", "websockets")}
    return {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "root": ROOT,
        "binaries": bins,
        "python_modules": mods,
        "presets": sorted(COMPUTE_PRESETS),
        "core_ready": bins["python3"] and bins["git"] and bins["ssh"] and all(mods.values()),
        "flutter_ready": bins["flutter"] and bins["dart"] and bins["xvfb-run"],
    }


def _cmd_bootstrap(args: argparse.Namespace) -> int:
    info = bootstrap_ssh(
        args.state_dir,
        args.worker_id,
        args.repo_url,
        rotate=args.rotate,
        probe_port=args.probe,
    )
    print(json.dumps(info, indent=2))
    return 0


def _cmd_connect(args: argparse.Namespace) -> int:
    argv = [
        "worker.connector",
        "--url",
        args.url,
        "--worker-id",
        args.worker_id,
        "--state-dir",
        args.state_dir,
        "--mode",
        args.mode,
        "--heartbeat",
        str(args.heartbeat),
    ]
    for r in args.allow_repo or ():
        argv += ["--allow-repo", r]
    if args.repos_root:
        argv += ["--repos-root", args.repos_root]
    old = sys.argv
    sys.argv = argv
    try:
        connector_mod.main()
    finally:
        sys.argv = old
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    allowed = list(args.allow_repo or ()) + _split_csv(os.environ.get("ALLOWED_REPOS"))
    repo_map = _parse_repo_map(args.repo_map)
    repos_root = args.repos_root or os.environ.get("REPOS_ROOT")
    ws_root = args.workspace_root or os.environ.get("WORKSPACE_ROOT") or repos_root
    open_ws = bool(repos_root) and not allowed
    allowlist = RepoAllowlist(
        allowed_repos=allowed,
        workspace_root=ws_root,
        repo_map=repo_map,
        open_workspace=open_ws,
    )

    token, token_path = load_or_create_token(
        token=args.token,
        token_file=args.token_file,
        generate=args.generate_token,
        state_dir=args.state_dir,
    )
    discord_env_path = args.discord_env or args.discord_dashboard_env
    file_dc_env: dict[str, str] = {}
    if discord_env_path and os.path.isfile(discord_env_path):
        file_dc_env = load_env_file(discord_env_path)
    dc_cfg = {**file_dc_env, **os.environ}
    dc_client_id = dc_cfg.get("DISCORD_CLIENT_ID") or ""
    dc_client_secret = dc_cfg.get("DISCORD_CLIENT_SECRET") or ""
    dc_allowed_users = _split_csv(dc_cfg.get("DISCORD_ALLOWED_USER_IDS"))

    extra_secrets = tuple(s for s in (token, dc_client_secret) if s)
    manager = LocalTaskManager(
        worker_id=args.worker_id,
        state_dir=args.state_dir,
        allowlist=allowlist,
        extra_secrets=extra_secrets,
    )
    srv = StandaloneHttpServer(
        manager,
        token=token,
        host=args.host,
        port=args.port,
        unsafe_bind_all=args.unsafe_bind_all,
        discord_client_id=dc_client_id,
        discord_client_secret=dc_client_secret,
        discord_allowed_user_ids=dc_allowed_users,
    )
    host, port = srv.server_address[0], srv.server_address[1]
    public_ui_url = args.public_ui_url or os.environ.get("PUBLIC_UI_URL")
    discovered = allowlist.discover_repos()
    ready = {
        "event": "serve_listening",
        "host": host,
        "port": port,
        "mcp_url": f"http://{host}:{port}/mcp",
        "ui_url": f"http://{host}:{port}/ui",
        "public_ui_url": public_ui_url,
        "discord_activity_ready": srv.discord_activity_enabled(),
        "token_file": token_path,
        "workspace_mode": "open_workspace" if open_ws else "allowlist",
        "discovered_repos": [r["name"] for r in discovered],
        "allowed_repos": list(allowlist.allowed),
        "mcp_config_snippet": {
            "mcpServers": {
                "remote-worker": {
                    "type": "http",
                    "url": f"http://{host}:{port}/mcp",
                    "headers": {"Authorization": "Bearer <WORKER_TOKEN>"},
                }
            }
        },
    }
    print(json.dumps(ready, indent=2), flush=True)

    dashboard: LiveDiscordDashboard | None = None
    if args.discord_dashboard_env:
        env_vals = load_env_file(args.discord_dashboard_env)
        bot_tok = env_vals.get("DISCORD_BOT_TOKEN", "")
        chan_id = env_vals.get("DISCORD_CHANNEL_ID", "")
        if not bot_tok or not chan_id:
            raise ValueError("--discord-dashboard-env requires DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID")
        dashboard = LiveDiscordDashboard(
            manager,
            bot_token=bot_tok,
            channel_id=chan_id,
            interval_s=args.discord_dashboard_interval,
            slow_task_report_s=args.slow_task_report_s,
            page_size=args.dashboard_page_size,
            public_ui_url=public_ui_url,
            ui_ticket_secret=token,
        )
        srv.dashboard = dashboard
        dashboard.start()

    def _handle_sig(signum, frame):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _handle_sig)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if dashboard is not None:
            dashboard.stop()
        srv.shutdown()
        manager.close()
    return 0


def _cmd_discord(args: argparse.Namespace) -> int:
    file_env: dict[str, str] = {}
    env_path = args.env_file or os.path.expanduser("~/.config/remote-worker/worker.env")
    if args.env_file or os.path.isfile(env_path):
        file_env = load_env_file(env_path)
    cfg = {**file_env, **os.environ}

    allowed_repos = list(args.allow_repo or ()) + _split_csv(cfg.get("ALLOWED_REPOS"))
    repo_map = _parse_repo_map(args.repo_map)
    repos_root = args.repos_root or cfg.get("REPOS_ROOT")
    ws_root = args.workspace_root or cfg.get("WORKSPACE_ROOT") or repos_root
    open_ws = bool(repos_root) and not allowed_repos
    allowlist = RepoAllowlist(
        allowed_repos=allowed_repos,
        workspace_root=ws_root,
        repo_map=repo_map,
        open_workspace=open_ws,
    )

    bot_token = cfg.get("DISCORD_BOT_TOKEN", "")
    channel_id = cfg.get("DISCORD_CHANNEL_ID", "")
    allowed_users = _split_csv(cfg.get("DISCORD_ALLOWED_USER_IDS"))

    manager = LocalTaskManager(
        worker_id=args.worker_id,
        state_dir=args.state_dir,
        allowlist=allowlist,
        extra_secrets=(bot_token,),
    )
    runner = DiscordBotRunner(
        manager=manager,
        bot_token=bot_token,
        channel_id=channel_id,
        allowed_user_ids=allowed_users,
        prefix=args.prefix,
    )

    async def _go():
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, runner.stop_event.set)
        await runner.run()

    try:
        asyncio.run(_go())
    finally:
        manager.close()
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    repo_dir = os.path.realpath(os.path.expanduser(args.repo_dir)) if args.repo_dir else None
    allowlist = RepoAllowlist(
        allowed_repos=[args.repo],
        workspace_root=os.path.dirname(repo_dir) if repo_dir else os.environ.get("WORKSPACE_ROOT"),
        repo_map={args.repo: repo_dir} if repo_dir else None,
    )
    manager = LocalTaskManager(worker_id=args.worker_id, state_dir=args.state_dir, allowlist=allowlist)
    try:
        task = manager.run_compute(
            repo=args.repo,
            branch=args.branch,
            preset=args.preset,
            timeout_s=args.timeout,
            repo_dir=repo_dir,
        )
        if args.discord_webhook:
            res = task.get("result") or {}
            if task["status"] == "succeeded":
                card = build_uat_evidence_card(
                    task["task_id"],
                    res.get("uat_mode", "simulated-linux"),
                    bool(res.get("needs_native_validation", False)),
                    [],
                )
            else:
                card = build_alert_card(
                    task["task_id"],
                    task.get("error") or res.get("stderr_tail") or "compute.run failed",
                )
            send_webhook(args.discord_webhook, card)
        print(json.dumps(task, indent=2))
        return 0 if task.get("status") == "succeeded" else 1
    finally:
        manager.close()


def _cmd_stream(args: argparse.Namespace) -> int:
    cmd = [
        sys.executable,
        STREAMER_PY,
        "--display",
        args.display,
        "--port",
        str(args.port),
        "--fps",
        str(args.fps),
        "--scale",
        str(args.scale),
        "--quality",
        str(args.quality),
        "--mode",
        args.mode,
    ]
    if args.token:
        cmd.extend(["--token", args.token])
    if args.relay_url:
        cmd.extend(["--relay-url", args.relay_url])
    return subprocess.run(cmd).returncode


def _cmd_doctor(args: argparse.Namespace) -> int:
    rep = collect_doctor_report()
    if args.json:
        print(json.dumps(rep, indent=2))
    else:
        print(f"agent-deckhand doctor ({rep['platform']}, Python {rep['python_version']})")
        for k, ok in rep["binaries"].items():
            print(f"  [{'ok' if ok else 'missing'}] bin:{k}")
        for k, ok in rep["python_modules"].items():
            print(f"  [{'ok' if ok else 'missing'}] py:{k}")
        print(f"  presets: {', '.join(rep['presets'])}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="deckhand", description="Remote worker for coding agents: builds, tests and apps, driven by MCP, Discord or agent-pool")
    sub = ap.add_subparsers(dest="command", required=True)

    p_boot = sub.add_parser("bootstrap", help="Generate ephemeral Ed25519 SSH key & multi-port git config")
    p_boot.add_argument("--worker-id", required=True)
    p_boot.add_argument("--repo-url")
    p_boot.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    p_boot.add_argument("--rotate", action="store_true")
    p_boot.add_argument("--probe", action="store_true")
    p_boot.set_defaults(func=_cmd_bootstrap)

    p_conn = sub.add_parser("connect", help="Connect outbound over WSS (PROTOCOL v1.1) to an orchestrator")
    p_conn.add_argument("--url", default=os.environ.get("ORCH_URL", "ws://127.0.0.1:8700/worker"))
    p_conn.add_argument("--worker-id", default=os.environ.get("WORKER_ID", platform.node()))
    p_conn.add_argument("--state-dir", default=os.environ.get("STATE_DIR", DEFAULT_STATE_DIR))
    p_conn.add_argument("--mode", choices=["attached", "standalone"], default="attached")
    p_conn.add_argument("--heartbeat", type=float, default=2.0)
    p_conn.add_argument("--allow-repo", action="append", help="Repo this worker may touch (repeatable)")
    p_conn.add_argument("--repos-root", default=os.environ.get("REPOS_ROOT"), help="Open workspace: every repo under this folder")
    p_conn.set_defaults(func=_cmd_connect)

    p_join = sub.add_parser("join", help="Join a hub with a one-time code from its setup page, and install the worker service")
    p_join.add_argument("hub", help="Hub address in the tailnet, e.g. http://deckhand-hub:8701")
    p_join.add_argument("code", help="Join code (dhj_…), one use, 15 minutes")
    p_join.add_argument("--no-service", action="store_true", help="Only save the key; print the connect command")
    p_join.set_defaults(func=lambda a: __import__("worker.join", fromlist=["join"]).join(a.hub, a.code, service=not a.no_service))

    p_srv = sub.add_parser("serve", help="Run standalone HTTP API + Streamable HTTP MCP server (VPS/Tailscale/SSH)")
    p_srv.add_argument("--host", default="127.0.0.1")
    p_srv.add_argument("--port", type=int, default=8701)
    p_srv.add_argument("--unsafe-bind-all", action="store_true")
    p_srv.add_argument("--token")
    p_srv.add_argument("--token-file")
    p_srv.add_argument("--generate-token", action="store_true")
    p_srv.add_argument("--allow-repo", action="append")
    p_srv.add_argument("--repos-root", help="Root folder for open workspace auto-discovery (no per-repo allowlist needed)")
    p_srv.add_argument("--workspace-root")
    p_srv.add_argument("--repo-map", action="append")
    p_srv.add_argument("--worker-id", default=os.environ.get("WORKER_ID", platform.node()))
    p_srv.add_argument("--state-dir", default=os.environ.get("STATE_DIR", DEFAULT_STATE_DIR))
    p_srv.add_argument("--discord-env", help="Optional worker.env to enable Discord Activity OAuth2 (does NOT auto-post messages)")
    p_srv.add_argument("--discord-dashboard-env", help="Optional worker.env to post & auto-update a pinned Discord status dashboard")
    p_srv.add_argument("--discord-dashboard-interval", type=float, default=8.0)
    p_srv.add_argument("--slow-task-report-s", type=float, default=90.0, help="Auto check-in + live log report interval for slow tasks (seconds)")
    p_srv.add_argument("--dashboard-page-size", type=int, default=5, help="Tasks per page on the pinned Discord dashboard")
    p_srv.add_argument("--public-ui-url", help="Public HTTPS base URL for the Mini Web Dashboard (e.g. https://host.example/ui)")
    p_srv.set_defaults(func=_cmd_serve)

    p_dc = sub.add_parser("discord", help="Run outbound-only Discord Gateway v10 bot (works behind NAT)")
    p_dc.add_argument("--env-file")
    p_dc.add_argument("--worker-id", default=os.environ.get("WORKER_ID", platform.node()))
    p_dc.add_argument("--state-dir", default=os.environ.get("STATE_DIR", DEFAULT_STATE_DIR))
    p_dc.add_argument("--repos-root", help="Root folder for open workspace auto-discovery (no per-repo allowlist needed)")
    p_dc.add_argument("--workspace-root")
    p_dc.add_argument("--allow-repo", action="append")
    p_dc.add_argument("--repo-map", action="append")
    p_dc.add_argument("--prefix", default="!rw")
    p_dc.set_defaults(func=_cmd_discord)

    p_run = sub.add_parser("run", help="Run a one-shot allowlisted compute preset locally")
    p_run.add_argument("--preset", required=True, choices=sorted(COMPUTE_PRESETS))
    p_run.add_argument("--repo", required=True)
    p_run.add_argument("--branch", required=True)
    p_run.add_argument("--repo-dir")
    p_run.add_argument("--timeout", type=int, default=300)
    p_run.add_argument("--discord-webhook")
    p_run.add_argument("--worker-id", default=os.environ.get("WORKER_ID", platform.node()))
    p_run.add_argument("--state-dir", default=os.environ.get("STATE_DIR", DEFAULT_STATE_DIR))
    p_run.set_defaults(func=_cmd_run)

    p_str = sub.add_parser("stream", help="Launch live screen streamer + 2-mode viewer")
    p_str.add_argument("--display", default=":99")
    p_str.add_argument("--port", type=int, default=18765)
    p_str.add_argument("--token")
    p_str.add_argument("--relay-url")
    p_str.add_argument("--fps", type=int, default=5)
    p_str.add_argument("--scale", type=float, default=0.75)
    p_str.add_argument("--quality", type=int, default=75)
    p_str.add_argument("--mode", choices=["mobile", "desktop"], default="desktop")
    p_str.set_defaults(func=_cmd_stream)

    p_doc = sub.add_parser("doctor", help="Check system binaries, Python deps, and available presets")
    p_doc.add_argument("--json", action="store_true")
    p_doc.set_defaults(func=_cmd_doctor)

    from hub.cli import add_parser as add_hub_parser

    add_hub_parser(sub)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
