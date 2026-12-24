"""Discord slash commands: /run (repo autocomplete), /status, /control, /preset, /schedule, /setup.

Registered for the bot's application when it connects (global commands; Discord may take a moment
to show changes). They arrive as gateway INTERACTION_CREATE events like button clicks, so the
hub still needs no public endpoint. Only the allowed Discord users may use them.
"""
from __future__ import annotations

import hashlib
import json
import sys
from typing import Any

from hub.control import EPHEMERAL, STATUS_ICON, ago, view
from hub.core import NoWorker, PolicyError

APP_COMMAND, AUTOCOMPLETE = 2, 4
CHANNEL_MESSAGE, AUTOCOMPLETE_RESULT = 4, 8
STR, INT = 3, 4
AGENT_CHOICES = [{"name": a, "value": a} for a in ("agy", "codex", "claude")]

COMMANDS: list[dict[str, Any]] = [
    {"name": "run", "description": "Start a coding agent on a repo", "options": [
        {"type": STR, "name": "repo", "description": "Repo on an online worker", "required": True, "autocomplete": True},
        {"type": STR, "name": "prompt", "description": "What the agent should do", "required": True},
        {"type": STR, "name": "agent", "description": "Coding agent (default agy)", "choices": AGENT_CHOICES},
        {"type": STR, "name": "mode", "description": "auto (default), edits or ask",
         "choices": [{"name": m, "value": m} for m in ("auto", "edits", "ask")]},
        {"type": INT, "name": "minutes", "description": "Time limit (default 30, up to 240)", "min_value": 1, "max_value": 240},
        {"type": STR, "name": "review_with", "description": "Another agent reviews the result (no edits)", "choices": AGENT_CHOICES},
    ]},
    {"name": "status", "description": "Recent tasks, or one task", "options": [
        {"type": STR, "name": "task", "description": "Task id", "autocomplete": True}]},
    {"name": "control", "description": "The control panel (workers, tasks, hub)"},
    {"name": "setup", "description": "A one-use link to the hub's setup page, shown only to you"},
    {"name": "help", "description": "All commands and how to use them (only you see it)"},
    {"name": "pool", "description": "agent-pool's Work and Quota pages (tailnet only)"},
    {"name": "dashboard", "description": "A one-use link to the dashboard (stays signed in 30 days), shown only to you"},
    {"name": "preset", "description": "Start a saved run", "options": [
        {"type": STR, "name": "name", "description": "Preset", "required": True, "autocomplete": True},
        {"type": STR, "name": "more", "description": "Extra details for this time"}]},
    {"name": "schedule", "description": "A recurring prompt for the coordinator (cron, hub timezone)", "options": [
        {"type": STR, "name": "name", "description": "Short name", "required": True},
        {"type": STR, "name": "cron", "description": "5 fields, e.g. 0 8 * * 1-5", "required": True},
        {"type": STR, "name": "prompt", "description": "What the coordinator should do each time", "required": True}]},
]


def _opts(d: dict[str, Any]) -> dict[str, Any]:
    return {o.get("name"): o.get("value") for o in (d.get("data") or {}).get("options") or []}


class Slash:
    def __init__(self, bot):
        self.bot = bot
        self.hub = bot.hub
        self.rest = bot.rest

    def register(self, app_id: str) -> None:
        """Put the command list (only when it changed since the last time, to spare Discord's rate limit)."""
        sig = f"{app_id}:{hashlib.sha256(json.dumps(COMMANDS, sort_keys=True).encode()).hexdigest()[:16]}"
        if not app_id or self.hub.store.meta_get("slash_sig", "") == sig:
            return
        try:
            from plugins.discord.adapter import _http_json_request

            _http_json_request(f"{self.rest.api_base}/applications/{app_id}/commands", "PUT", COMMANDS,  # type: ignore[arg-type]
                               headers=self.rest._auth_headers(), timeout_s=30.0, extra_secrets=self.rest.extra_secrets)
            self.hub.store.meta_set("slash_sig", sig)
        except Exception as e:
            print(json.dumps({"event": "slash_register_error", "error": repr(e)[:300]}), file=sys.stderr, flush=True)

    # ---- interactions ------------------------------------------------------------------------
    def handle(self, d: dict[str, Any]) -> None:
        iid, itok = str(d.get("id")), str(d.get("token"))
        user = (d.get("member") or {}).get("user") or d.get("user") or {}
        if str(user.get("id")) not in self.bot.allowed:
            if d.get("type") == APP_COMMAND:
                self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": "⛔ You can't use this bot.", "flags": EPHEMERAL})
            return
        try:
            if d.get("type") == AUTOCOMPLETE:
                return self.rest.respond_interaction(iid, itok, AUTOCOMPLETE_RESULT, {"choices": self.complete(d)[:25]})
            self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, self.command(d))
        except Exception as e:
            try:
                self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": f"⚠️ {str(e)[:300]}", "flags": EPHEMERAL})
            except Exception:
                pass

    def complete(self, d: dict[str, Any]) -> list[dict[str, str]]:
        data = d.get("data") or {}
        focused = next((o for o in data.get("options") or [] if o.get("focused")), {})
        typed = str(focused.get("value") or "").lower()
        name = focused.get("name")
        if name == "repo":
            repos: dict[str, list[str]] = {}
            for w in self.hub.workers_view():
                if w["online"] and not w["drained"] and not isinstance(w["repos"], str):
                    for r in w["repos"]:
                        repos.setdefault(r, []).append(w["worker_id"])
            return [{"name": f"{r} · {', '.join(v)}"[:100], "value": r[:100]} for r, v in sorted(repos.items()) if typed in r.lower()]
        if name == "task":
            return [{"name": f"{STATUS_ICON.get(t['status'], '•')} {t['task_id']} · {t.get('repo') or t['kind']} · {t['status']} · "
                             f"{ago(t['created_at'])}"[:100], "value": t["task_id"]}
                    for t in self.hub.store.visible_tasks(25) if typed in (t["task_id"] + str(t.get("repo") or "")).lower()]
        if name == "name" and data.get("name") == "preset":
            return [{"name": f"{n} · {r.get('repo')} · {r.get('prompt', '')[:60]}"[:100], "value": n}
                    for n, r in self.bot.presets().items() if typed in n]
        return []

    def command(self, d: dict[str, Any]) -> dict[str, Any]:
        from hub.discord import progress_line

        name = (d.get("data") or {}).get("name")
        o = _opts(d)
        ch = str(d.get("channel_id") or self.bot.channel_id)
        eph = lambda text: {"content": text[:1990], "flags": EPHEMERAL, "allowed_mentions": {"parse": []}}  # noqa: E731
        if name == "control":
            return self.bot.panel.home()
        if name == "setup":
            return self.bot.panel.setup_link()
        if name == "help":
            from hub.discord import HELP

            return eph(HELP)
        if name == "pool":
            return self.bot.panel.pool()
        if name == "dashboard":
            return self.bot.panel.ui_link()
        if name == "status":
            if o.get("task"):
                t = self.hub.store.task(str(o["task"]))
                return eph(progress_line(t) if t else f"unknown task `{o['task']}`")
            ts = self.hub.store.visible_tasks(10)
            return eph("\n".join(progress_line(t).split("\n")[0] for t in ts) or "no tasks yet")
        if name == "schedule":
            from hub.scheduler import add_schedule

            s = add_schedule(self.hub.store, str(o["name"]), str(o["cron"]), {"type": "inbox", "text": str(o["prompt"])}, "discord")
            return eph(f"⏰ **{o['name']}** at `{o['cron']}` ({self.hub.cfg.timezone}): {str(o['prompt'])[:300]}\nid `{s.get('id')}`")
        if name in ("run", "preset"):
            if name == "preset":
                r = self.bot.presets().get(str(o.get("name") or "").lower())
                if not r:
                    return eph(f"no preset **{o.get('name')}**")
                params = {k: r[k] for k in ("repo", "agent", "prompt", "mode", "timeout_s") if r.get(k)}
                if o.get("more"):
                    params["prompt"] += f"\n\n{o['more']}"
            else:
                params = {"repo": str(o["repo"]), "prompt": str(o["prompt"]), "agent": str(o.get("agent") or "agy")}
                if o.get("mode"):
                    params["mode"] = str(o["mode"])
                if o.get("minutes"):
                    params["timeout_s"] = int(o["minutes"]) * 60
                if o.get("review_with"):
                    params["then"] = [{"agent": str(o["review_with"]), "review": True, "mode": "edits"}]
            try:
                t = self.hub.submit("agent.run", params, self.hub.cfg.discord_principal(), origin={"via": "discord", "channel_id": ch})
            except (PolicyError, PermissionError, ValueError) as e:
                return eph(f"⛔ {e}")
            except NoWorker as e:
                return eph(f"🔌 {e}")
            return eph(f"🚀 `{t['task_id']}` started: {params['agent']} on `{params['repo']}`. Live progress is posted in the channel.")
        return view(f"❓ unknown command `{name}`")


def app_id_from_ready(d: dict[str, Any]) -> str:
    return str((d.get("application") or {}).get("id") or (d.get("user") or {}).get("id") or "")

