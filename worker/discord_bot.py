"""Outbound-only Discord Gateway v10 bot runner for standalone mode (works behind NAT)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import sys
from typing import Any, Iterable

import websockets

from plugins.discord.adapter import (
    ActionSigner,
    DiscordRestClient,
    build_alert_card,
    build_progress_card,
    build_progress_stage_card,
    build_ssl_context,
    build_task_card,
    build_uat_evidence_card,
    build_v2_live_dashboard,
    build_v2_stream_card,
    build_v2_uat_dashboard,
    generate_demo_ui_assets,
    validate_genui_tree,
)
from worker.compute import COMPUTE_PRESETS
from worker.executor import LocalTaskManager
from worker.guards import redact_secrets

# Gateway intents: GUILDS (1) | GUILD_MESSAGES (512) | MESSAGE_CONTENT (32768)
GATEWAY_INTENTS = (1 << 0) | (1 << 9) | (1 << 15)


def load_env_file(path: str) -> dict[str, str]:
    """Load simple KEY=VALUE lines from an env file (~/.config/remote-worker/worker.env)."""
    expanded = os.path.realpath(os.path.expanduser(path))
    if not os.path.isfile(expanded):
        raise FileNotFoundError(f"env file not found: {path}")
    out: dict[str, str] = {}
    with open(expanded, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k:
                out[k] = v
    return out


def parse_discord_command(content: str, prefix: str = "!rw") -> dict[str, Any] | None:
    """Parse `!rw <subcommand> ...` text commands. Returns None for normal non-command chat."""
    text = (content or "").strip()
    if not text:
        return None
    if text != prefix and not text.startswith(prefix + " "):
        return None

    rest = text[len(prefix) :].strip()
    if not rest:
        return {"cmd": "help"}

    try:
        tokens = shlex.split(rest)
    except ValueError as e:
        return {"cmd": "error", "message": f"invalid command syntax: {e}"}

    if not tokens:
        return {"cmd": "help"}

    sub = tokens[0].lower()
    args = tokens[1:]

    if sub == "help":
        return {"cmd": "help"}
    if sub == "status":
        return {"cmd": "status"}
    if sub == "demo":
        return {"cmd": "demo"}
    if sub == "cancel":
        if len(args) != 1:
            return {"cmd": "error", "message": f"usage: {prefix} cancel <task_id>"}
        return {"cmd": "cancel", "task_id": args[0]}
    if sub == "run":
        if len(args) != 3:
            return {"cmd": "error", "message": f"usage: {prefix} run <preset> <repo> <branch>"}
        return {"cmd": "run", "preset": args[0], "repo": args[1], "branch": args[2]}
    if sub == "sdlc":
        positional = [a for a in args if not a.startswith("--")]
        flags = {a.lower() for a in args if a.startswith("--")}
        unknown = flags - {"--integration", "--push", "--mr"}
        if unknown or len(positional) != 2:
            return {
                "cmd": "error",
                "message": f"usage: {prefix} sdlc <repo> <issue_slug> [--integration] [--push] [--mr]",
            }
        return {
            "cmd": "sdlc",
            "repo": positional[0],
            "issue_slug": positional[1],
            "run_integration": "--integration" in flags,
            "push": "--push" in flags or "--mr" in flags,
            "create_mr": "--mr" in flags,
        }

    return {"cmd": "error", "message": f"unknown subcommand '{sub}'. Send `{prefix} help` for usage."}


def _help_card(prefix: str) -> dict[str, Any]:
    return {
        "card_type": "task",
        "genui": validate_genui_tree(
            [
                {"component": "Header", "title": "remote-worker Commands", "status": "ready"},
                {
                    "component": "Metrics",
                    "items": [
                        {"label": "Status", "value": f"`{prefix} status`"},
                        {"label": "UI Showcase", "value": f"`{prefix} demo`"},
                        {"label": "Compute Run", "value": f"`{prefix} run <preset> <repo> <branch>`"},
                        {"label": "SDLC Run", "value": f"`{prefix} sdlc <repo> <issue_slug> [--integration] [--push]`"},
                        {"label": "Cancel", "value": f"`{prefix} cancel <task_id>`"},
                        {"label": "Presets", "value": ", ".join(sorted(COMPUTE_PRESETS))},
                    ],
                },
            ]
        ),
    }


def _status_card(manager: LocalTaskManager) -> dict[str, Any]:
    h = manager.health()
    recent = manager.list_tasks(limit=3)
    recent_str = ", ".join(f"{t['task_id']}({t['status']})" for t in recent) or "none"
    return {
        "card_type": "task",
        "genui": validate_genui_tree(
            [
                {
                    "component": "Header",
                    "title": f"Worker Online · {h['worker_id']}",
                    "subtitle": f"Host: {h['host']}",
                    "status": "online",
                },
                {
                    "component": "Metrics",
                    "items": [
                        {"label": "RAM", "value": f"{h['mem_used_mib']}/{h['mem_total_mib']} MiB"},
                        {"label": "CPU", "value": f"{h['cpu_pct']}%"},
                        {"label": "Active Tasks", "value": str(h["active_tasks"])},
                        {"label": "Allowed Repos", "value": ", ".join(h["allowed_repos"]) or "none (default-deny)"},
                        {"label": "Recent", "value": recent_str},
                    ],
                },
            ]
        ),
    }


class DiscordBotRunner:
    """Outbound Discord Gateway v10 bot dispatching commands strictly for allowlisted users/channel."""

    def __init__(
        self,
        manager: LocalTaskManager,
        bot_token: str,
        channel_id: str,
        allowed_user_ids: Iterable[str],
        rest_client: DiscordRestClient | None = None,
        prefix: str = "!rw",
    ):
        tok = (bot_token or "").strip()
        chan = str(channel_id or "").strip()
        users = frozenset(str(u).strip() for u in allowed_user_ids if str(u).strip())
        if not tok:
            raise ValueError("DISCORD_BOT_TOKEN is required")
        if not chan:
            raise ValueError("DISCORD_CHANNEL_ID is required")
        if not users:
            raise ValueError("DISCORD_ALLOWED_USER_IDS must contain at least one Discord user ID (fail-closed)")

        self.manager = manager
        self.manager.add_secret(tok)
        self.bot_token = tok
        self.channel_id = chan
        self.allowed_user_ids = users
        self.prefix = prefix
        self.rest = rest_client or DiscordRestClient(tok, extra_secrets=manager.extra_secrets)
        self.signer = ActionSigner(hashlib.sha256(tok.encode("utf-8")).hexdigest())
        self.stop_event = asyncio.Event()
        self.seq: int | None = None

    def is_authorized_message(self, msg: dict[str, Any]) -> bool:
        author = msg.get("author") or {}
        if author.get("bot"):
            return False
        if str(msg.get("channel_id", "")) != self.channel_id:
            return False
        return str(author.get("id", "")) in self.allowed_user_ids

    async def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not self.is_authorized_message(msg):
            return None

        parsed = parse_discord_command(msg.get("content", ""), prefix=self.prefix)
        if parsed is None:
            return None

        cmd = parsed["cmd"]
        if cmd == "help":
            return await asyncio.to_thread(self.rest.send_message, self.channel_id, _help_card(self.prefix))
        if cmd == "status":
            return await asyncio.to_thread(
                self.rest.send_message, self.channel_id, _status_card(self.manager)
            )
        if cmd == "demo":
            actor_id = str((msg.get("author") or {}).get("id", ""))
            results = await self.send_ui_showcase(actor_id)
            return results[-1] if results else None
        if cmd == "error":
            card = build_alert_card("cmd", parsed["message"], extra_secrets=self.manager.extra_secrets)
            return await asyncio.to_thread(self.rest.send_message, self.channel_id, card)
        if cmd == "cancel":
            t = self.manager.cancel_task(parsed["task_id"])
            if t is None:
                card = build_alert_card("cancel", f"Task '{parsed['task_id']}' not found")
            else:
                card = build_task_card(t["task_id"], "-", "-", t["status"], extra_secrets=self.manager.extra_secrets)
            return await asyncio.to_thread(self.rest.send_message, self.channel_id, card)

        if cmd in ("run", "sdlc"):
            return await self._execute_command_with_progress(parsed)
        return None

    async def send_ui_showcase(self, actor_id: str, step_delay_s: float = 0.8) -> list[dict[str, Any]]:
        """Send 3 complex interactive Discord UI showcases (live progress, V2 UAT dashboard, V2 QR stream)."""
        assets = await asyncio.to_thread(generate_demo_ui_assets, self.manager.artifacts_dir)
        out: list[dict[str, Any]] = []

        # 1) Live edit-in-place progress card with Unicode bar + 4-stage checklist
        prog_msg = await asyncio.to_thread(
            self.rest.send_message,
            self.channel_id,
            build_progress_stage_card("demo-ui-01", 10, 0),
        )
        out.append(prog_msg)
        prog_id = str(prog_msg.get("id") or "")
        for pct, idx in ((25, 1), (60, 2), (100, 3)):
            if step_delay_s > 0:
                await asyncio.sleep(step_delay_s)
            if prog_id:
                await asyncio.to_thread(
                    self.rest.edit_message,
                    self.channel_id,
                    prog_id,
                    build_progress_stage_card("demo-ui-01", pct, idx),
                )

        # 2) Components V2 UAT Dashboard (MediaGallery + Select dropdown + signed Buttons + Modal trigger)
        approve_id = self.signer.sign("demo-ui-01", actor_id, "approve", ttl_s=3600)
        reject_id = self.signer.sign("demo-ui-01", actor_id, "reject", ttl_s=3600)
        raw_path, ann_path, qr_path = assets["raw_path"], assets["ann_path"], assets["qr_path"]
        uat_payload = build_v2_uat_dashboard(
            os.path.basename(raw_path),
            os.path.basename(ann_path),
            approve_id,
            reject_id,
        )
        out.append(
            await asyncio.to_thread(
                self.rest.send_raw_payload,
                self.channel_id,
                uat_payload,
                [raw_path, ann_path],
            )
        )

        # 3) Components V2 Live Stream card with Thumbnail QR preview and Lease Lock controls
        stream_payload = build_v2_stream_card(os.path.basename(qr_path), "demo-ui-01", ttl_s=900)
        out.append(
            await asyncio.to_thread(
                self.rest.send_raw_payload,
                self.channel_id,
                stream_payload,
                [qr_path],
            )
        )
        return out

    async def handle_interaction(self, interaction: dict[str, Any]) -> dict[str, Any] | None:
        iid = str(interaction.get("id") or "")
        itok = str(interaction.get("token") or "")
        itype = int(interaction.get("type") or 0)
        if not iid or not itok:
            return None

        user_obj = (interaction.get("member") or {}).get("user") or interaction.get("user") or {}
        uid = str(user_obj.get("id") or "")
        data = interaction.get("data") or {}

        def _ephemeral(text: str):
            safe = redact_secrets(text, self.manager.extra_secrets)[:1900]
            return asyncio.to_thread(
                self.rest.respond_interaction,
                iid,
                itok,
                4,
                {"content": safe, "flags": 64},
            )

        if uid not in self.allowed_user_ids:
            return await _ephemeral("Unauthorized user ID. Action rejected (fail-closed).")

        if itype == 3:  # MESSAGE_COMPONENT
            cid = str(data.get("custom_id") or "")
            if cid == "demo:modal":
                modal_data = {
                    "custom_id": "demo:note_modal",
                    "title": "Remote Worker Task Note",
                    "components": [
                        {
                            "type": 1,
                            "components": [
                                {
                                    "type": 4,
                                    "custom_id": "branch",
                                    "label": "Target Branch (non-protected)",
                                    "style": 1,
                                    "required": True,
                                    "placeholder": "feat/login-ui",
                                }
                            ],
                        },
                        {
                            "type": 1,
                            "components": [
                                {
                                    "type": 4,
                                    "custom_id": "note",
                                    "label": "UAT Note / Bug Summary",
                                    "style": 2,
                                    "required": False,
                                    "placeholder": "Describe what failed or needs review...",
                                }
                            ],
                        },
                    ],
                }
                return await asyncio.to_thread(self.rest.respond_interaction, iid, itok, 9, modal_data)

            if cid == "demo:preset_select":
                vals = data.get("values") or []
                picked = vals[0] if vals else "(none)"
                return await _ephemeral(f"Selected preset `{picked}` (demo only — no remote task started).")

            if cid.startswith("dash:"):
                from worker.serve import collect_dashboard_workers

                wid: str | None = None
                page = 1
                if cid == "dash:tab_select":
                    vals = data.get("values") or []
                    wid = str(vals[0]) if vals else None
                elif cid.startswith("dash:tab:"):
                    wid = cid[len("dash:tab:") :]
                elif cid.startswith("dash:page:") or cid.startswith("dash:refresh:"):
                    prefix = "dash:page:" if cid.startswith("dash:page:") else "dash:refresh:"
                    tail = cid[len(prefix) :]
                    if ":" in tail:
                        wid, p_str = tail.rsplit(":", 1)
                        try:
                            page = max(1, int(p_str))
                        except ValueError:
                            page = 1
                    else:
                        wid = tail
                workers = await asyncio.to_thread(collect_dashboard_workers, self.manager, True)
                updated = build_v2_live_dashboard(
                    workers=workers,
                    active_worker_id=wid,
                    page=page,
                    page_size=5,
                    extra_secrets=self.manager.extra_secrets,
                )
                return await asyncio.to_thread(self.rest.respond_interaction, iid, itok, 7, updated)

            if "|" in cid:
                try:
                    info = self.signer.verify(cid, expected_actor=uid)
                    return await _ephemeral(
                        f"Verified signed action `{info['action']}` for `{info['task_id']}` "
                        f"(single-use nonce consumed — click again to see anti-replay rejection)."
                    )
                except (PermissionError, ValueError) as e:
                    return await _ephemeral(f"Signed action rejected: {e}")

            sim_messages = {
                "demo:native": "Native validation required: changes touched `ios/` or `pubspec.lock` (simulated Linux cannot replace real macOS/device verification).",
                "demo:refresh": "Stream ticket refreshed (+900s sliding TTL, demo mode).",
                "demo:lease": "Control Lease toggled: `agent (Read-Only)` <-> `human (Interactive)` (demo mode).",
                "demo:revoke": "Hard revoke triggered (`WS 4410`): viewer session invalidated immediately (demo mode).",
            }
            if cid in sim_messages:
                return await _ephemeral(sim_messages[cid])
            return await _ephemeral(f"Unhandled component `{cid}`.")

        if itype == 5:  # MODAL_SUBMIT
            submitted: dict[str, str] = {}
            for row in data.get("components") or []:
                for comp in row.get("components") or []:
                    key = str(comp.get("custom_id") or "")
                    if key:
                        submitted[key] = str(comp.get("value") or "")
            branch = submitted.get("branch", "-")
            note = submitted.get("note", "") or "(empty)"
            return await _ephemeral(f"Modal received!\n- **Branch:** `{branch}`\n- **Note:** {note}")

        return None

    async def _execute_command_with_progress(self, parsed: dict[str, Any]) -> dict[str, Any]:
        repo = parsed["repo"]
        branch_or_slug = parsed.get("branch") or parsed.get("issue_slug") or "-"
        label = parsed.get("preset") or "sdlc"

        progress_card = build_progress_card(
            "pending", 0, 100, f"Starting {label} on {repo} ({branch_or_slug})", extra_secrets=self.manager.extra_secrets
        )
        sent = await asyncio.to_thread(self.rest.send_message, self.channel_id, progress_card)
        msg_id = str(sent.get("id") or "")
        last_pct = {"val": -1}

        def on_progress(snap: dict[str, Any]):
            if not msg_id:
                return
            pct = int(snap.get("progress", 0))
            if pct == last_pct["val"]:
                return
            last_pct["val"] = pct
            card = build_progress_card(
                snap["task_id"],
                pct,
                100,
                snap.get("step_label", snap["status"]),
                extra_secrets=self.manager.extra_secrets,
            )
            try:
                self.rest.edit_message(self.channel_id, msg_id, card)
            except Exception:
                pass

        try:
            if parsed["cmd"] == "run":
                task = await asyncio.to_thread(
                    self.manager.run_compute,
                    repo=repo,
                    branch=parsed["branch"],
                    preset=parsed["preset"],
                    on_progress=on_progress,
                )
            else:
                task = await asyncio.to_thread(
                    self.manager.run_sdlc,
                    repo=repo,
                    issue_slug=parsed["issue_slug"],
                    run_integration=bool(parsed.get("run_integration")),
                    push=bool(parsed.get("push")),
                    create_mr=bool(parsed.get("create_mr")),
                    on_progress=on_progress,
                )
        except Exception as e:
            err_card = build_alert_card(
                label, f"{type(e).__name__}: {e}", extra_secrets=self.manager.extra_secrets
            )
            if msg_id:
                try:
                    await asyncio.to_thread(self.rest.edit_message, self.channel_id, msg_id, err_card)
                except Exception:
                    pass
            return await asyncio.to_thread(self.rest.send_message, self.channel_id, err_card)

        res = task.get("result") or {}
        files = [
            art["path"]
            for art in task.get("artifacts", [])
            if art.get("path") and os.path.isfile(art["path"])
        ]
        if task["status"] == "succeeded":
            final_card = build_uat_evidence_card(
                task["task_id"],
                res.get("uat_mode", "simulated-linux"),
                bool(res.get("needs_native_validation", False)),
                files,
                extra_secrets=self.manager.extra_secrets,
            )
        else:
            reason = task.get("error") or res.get("stderr_tail") or res.get("stdout_tail") or "Task failed"
            final_card = build_alert_card(
                task["task_id"],
                reason[-1000:],
                annotated_png=files[0] if files else None,
                extra_secrets=self.manager.extra_secrets,
            )
        return await asyncio.to_thread(
            self.rest.send_message,
            self.channel_id,
            final_card,
            files if files else None,
        )

    async def _heartbeat_loop(self, ws, interval_s: float):
        while not self.stop_event.is_set():
            await asyncio.sleep(interval_s)
            await ws.send(json.dumps({"op": 1, "d": self.seq}))

    async def run(self):
        backoff = 1.0
        while not self.stop_event.is_set():
            hb_task: asyncio.Task | None = None
            try:
                gw_url = await asyncio.to_thread(self.rest.get_gateway_url)
                ssl_ctx = build_ssl_context() if gw_url.startswith("wss://") else None
                async with websockets.connect(gw_url, ssl=ssl_ctx, max_size=2**22) as ws:
                    hello = json.loads(await ws.recv())
                    if hello.get("op") != 10:
                        raise RuntimeError(f"expected HELLO op 10, got {hello.get('op')}")
                    hb_ms = int((hello.get("d") or {}).get("heartbeat_interval", 41250))
                    hb_task = asyncio.create_task(self._heartbeat_loop(ws, max(5.0, hb_ms / 1000.0)))

                    await ws.send(
                        json.dumps(
                            {
                                "op": 2,
                                "d": {
                                    "token": self.bot_token,
                                    "intents": GATEWAY_INTENTS,
                                    "properties": {
                                        "os": sys.platform,
                                        "browser": "remote-worker",
                                        "device": "remote-worker",
                                    },
                                },
                            }
                        )
                    )
                    backoff = 1.0

                    async for raw in ws:
                        if self.stop_event.is_set():
                            break
                        pkt = json.loads(raw)
                        if pkt.get("s") is not None:
                            self.seq = pkt["s"]
                        op = pkt.get("op")
                        if op == 1:
                            await ws.send(json.dumps({"op": 1, "d": self.seq}))
                        elif op in (7, 9):
                            break
                        elif op == 0:
                            ev = pkt.get("t")
                            if ev == "READY":
                                await asyncio.to_thread(
                                    self.rest.send_message, self.channel_id, _status_card(self.manager)
                                )
                                print(
                                    json.dumps(
                                        {
                                            "event": "discord_ready",
                                            "worker_id": self.manager.worker_id,
                                            "channel_id": self.channel_id,
                                        }
                                    ),
                                    flush=True,
                                )
                            elif ev == "MESSAGE_CREATE":
                                asyncio.create_task(self.handle_message(pkt.get("d") or {}))
                            elif ev == "INTERACTION_CREATE":
                                asyncio.create_task(self.handle_interaction(pkt.get("d") or {}))
            except asyncio.CancelledError:
                break
            except Exception as e:
                detail = redact_secrets(str(e), self.manager.extra_secrets)[:200]
                print(
                    json.dumps(
                        {
                            "event": "discord_gateway_retry",
                            "error": type(e).__name__,
                            "detail": detail,
                            "backoff_s": backoff,
                        }
                    ),
                    file=sys.stderr,
                    flush=True,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
            finally:
                if hb_task is not None:
                    hb_task.cancel()
                    try:
                        await hb_task
                    except asyncio.CancelledError:
                        pass
