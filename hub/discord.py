"""The hub's Discord bot: always-on ingress, instant ack, direct `run`, live progress, alerts.

* `@bot run <repo> [agy|codex|claude] [auto|edits|ask] [30m|2h] <prompt>` starts work directly (no coordinator).
* `@bot status [task]`, `cancel <task>`, `workers`, `blocked`, `digest`, `help`.
* `@bot control` posts the control panel (buttons; see hub/control.py).
* `@bot update [check]` pulls the hub's new code (fast-forward only) and restarts the service.
* Anything else goes to the coordinator inbox and is acknowledged at once.

The bot also edits a progress message per task, posts screenshots and videos when a task
ends, alerts on blocked tasks, and says so when the coordinator hasn't picked up a message.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import threading
import time
from typing import Any

from hub.attachments import save_discord
from hub.control import PRIMARY, AlertWatch, ControlPanel, button, rows, task_components, view
from hub.core import HubState, NoWorker, PolicyError
from hub.mcp import Notifier
from hub.scheduler import digest, digest_text

TASK_ID_RE = re.compile(r"\bt-[0-9a-f]{6,16}\b")


def _reply_to(ref: dict[str, Any] | None, me: str) -> str:
    """The message a user replied to, as JSON for the coordinator: who wrote it, its text, the task it is about."""
    if not isinstance(ref, dict):
        return ""
    a = ref.get("author") or {}
    text = str(ref.get("content") or "")
    for e in ref.get("embeds") or []:
        text += "\n" + str(e.get("title") or "") + "\n" + str(e.get("description") or "")
    m = TASK_ID_RE.search(text) or TASK_ID_RE.search(json.dumps(ref.get("components") or []))
    return json.dumps({"from": "hub bot" if str(a.get("id")) == me else str(a.get("global_name") or a.get("username") or ""),
                       "text": text.strip()[:800], "task_id": m.group(0) if m else ""}, ensure_ascii=False)


QUEUED, SEEN = "🔜", "👀"
WORKING_LINES = 6


def working_text(w: dict[str, Any]) -> str:
    secs = max(0, round(time.time() - w["start"]))
    lines = "\n".join(f"-# {x}" for x in w["lines"])
    return f"💭 Working on it… {secs}s\n{lines}"[:1990]  # reactions on a message for the coordinator: queued, then picked up
GATEWAY_INTENTS = (1 << 0) | (1 << 9) | (1 << 12) | (1 << 15)  # GUILDS, GUILD_MESSAGES, DIRECT_MESSAGES, MESSAGE_CONTENT
AGENTS = ("agy", "codex", "claude")
MAX_ATTACH = 10 * 2**20  # Discord's default upload limit
EDIT_EVERY_S = 3.0
LIVE_LINES = 8  # agent output lines shown in the progress message while a task runs
HELP = (
    "📖 **deckhand bot: commands**  (mention me: `@bot <command>`; in my channel, plain text goes to the coordinator)\n"
    "\n**🚀 Work**\n"
    "`run <repo> [agy|codex|claude] [auto|edits|ask] [30m|2h] <prompt>`: start a coding agent now\n"
    "-# e.g. `run demo codex 1h add a dark mode toggle with a test`. Default: agy, auto, 30m (max 4h)\n"
    "`status [task]` · `cancel <task>` · `blocked` · `digest`: follow work\n"
    "Reply in a task's **thread** to carry on with it (files you attach go to the agent)\n"
    "\n**💾 Presets**\n"
    "`preset save <name> <repo> [agent] [mode] [30m] <prompt>` · `p <name> [more details]` · `preset` · `preset rm <name>`\n"
    "\n**🎛️ Panels and links** (only you see the links)\n"
    "`control`: buttons for workers, tasks, hub, Android, add worker\n"
    "`workers`: who is online · `pool`: agent-pool Work and Quota · `ui`: dashboard (30-day sign-in) · `setup`: setup page\n"
    "\n**⬆️ Hub**\n"
    "`update check` · `update`: pull the hub's new code and restart (workers follow)\n"
    "\n**⌨️ Slash commands** (type `/` and pick)\n"
    "`/run` (repo autocomplete, agent, mode, minutes, review_with) · `/status` · `/preset` · `/schedule name cron prompt` · "
    "`/control` · `/pool` · `/dashboard` · `/setup` · `/help`\n"
    "\n**💬 Coordinator**\n"
    "Anything else goes to the coordinator: 🔜 queued, 👀 working, then it answers here. Send screenshots, logs, PDFs "
    "or voice notes with your message. It can chain steps, ask another agent to review, and remember notes per repo.\n"
    "\n**🔘 Buttons on tasks**: 📜 Log · 🛑 Cancel · 🔁 Re-run · 🔀 Other agent · 📤 Push (+ draft PR) · 💬 Ask · ✅ Unblock"
)


def parse_command(text: str) -> dict[str, Any]:
    t = text.strip()
    if not t:
        return {"cmd": "help"}
    head, _, rest = t.partition(" ")
    h = head.lower()
    if h == "run":
        toks = rest.split()
        if len(toks) < 2:
            return {"cmd": "error", "error": "usage: run <repo> [agy|codex|claude] [auto|edits|ask] [30m|2h] <prompt>"}
        out: dict[str, Any] = {"cmd": "run", "repo": toks[0], "agent": "agy"}
        body = rest.strip()[len(toks[0]):].strip()
        for _ in range(3):  # optional agent, mode and time limit, in any order
            first = body.split(None, 1)[0] if body else ""
            if first.lower() in AGENTS and "agent_set" not in out:
                out["agent"], out["agent_set"] = first.lower(), True
            elif first.lower() in ("auto", "edits", "ask") and "mode" not in out:
                out["mode"] = first.lower()
            elif re.fullmatch(r"\d{1,3}[mh]", first.lower()) and "timeout_s" not in out:
                n = int(first[:-1])
                out["timeout_s"] = n * (3600 if first.lower().endswith("h") else 60)
            else:
                break
            body = body[len(first):].strip()
        out.pop("agent_set", None)
        if not body:
            return {"cmd": "error", "error": "missing prompt"}
        out["prompt"] = body
        return out
    if h == "preset":
        sub, _, more = rest.strip().partition(" ")
        if sub.lower() == "save":
            name, _, spec = more.strip().partition(" ")
            run = parse_command("run " + spec)
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) or run["cmd"] != "run":
                return {"cmd": "error", "error": "usage: preset save <name> <repo> [agent] [mode] [30m] <prompt>"}
            return {"cmd": "preset_save", "name": name.lower(), "run": {k: v for k, v in run.items() if k != "cmd"}}
        if sub.lower() in ("rm", "remove", "delete"):
            return {"cmd": "preset_rm", "name": more.strip().lower()}
        return {"cmd": "preset_list"}
    if h in ("p", "go"):
        name, _, extra = rest.strip().partition(" ")
        return {"cmd": "preset_run", "name": name.lower(), "extra": extra.strip()}
    if h in ("control", "panel", "menu"):
        return {"cmd": "control", "arg": ""}
    if h == "setup":
        return {"cmd": "setup", "arg": ""}
    if h in ("ui", "dashboard"):
        return {"cmd": "ui", "arg": ""}
    if h in ("pool", "agent-pool", "agentpool"):
        return {"cmd": "pool", "arg": ""}
    if h in ("commands", "?", "h"):
        return {"cmd": "help", "arg": ""}
    if h in ("status", "cancel", "workers", "blocked", "digest", "help", "update"):
        return {"cmd": h, "arg": rest.strip()}
    return {"cmd": "inbox", "text": t}


_TABLE_SEP = re.compile(r"^\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?$")


def _cells(line: str) -> list[str]:
    s = line.strip()
    s = s[1:] if s.startswith("|") else s
    s = s[:-1] if s.endswith("|") else s
    return [re.sub(r"\*\*|__|`", "", c).strip() for c in s.split("|")]


TABLE_MAX_W = 34  # characters a code block shows on a phone before it wraps


def discord_tables(text: str) -> str:
    """Discord shows Markdown tables as raw pipes. A narrow table becomes an aligned block in a code fence;
    a wider one becomes a list, one line per row ("• **first cell** · header: cell · …"), which reads well on a phone."""
    lines, out, i, fence = text.split("\n"), [], 0, False
    while i < len(lines):
        ln = lines[i]
        if ln.strip().startswith("```"):
            fence = not fence
        if (not fence and "|" in ln and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1].strip())
                and len(_cells(ln)) >= 2):
            rows = [_cells(ln)]
            j = i + 2
            while j < len(lines) and lines[j].strip().startswith("|") or (j < len(lines) and lines[j].count("|") >= len(rows[0]) - 1 > 0 and lines[j].strip()):
                rows.append(_cells(lines[j]))
                j += 1
            width = max(len(r) for r in rows)
            rows = [r + [""] * (width - len(r)) for r in rows]
            w = [max(len(r[k]) for r in rows) for k in range(width)]
            if sum(w) + 2 * (width - 1) <= TABLE_MAX_W:
                fmt = lambda r: "  ".join(c.ljust(w[k]) for k, c in enumerate(r)).rstrip()  # noqa: E731
                out += ["```", fmt(rows[0]), "  ".join("-" * x for x in w), *[fmt(r) for r in rows[1:]], "```"]
            else:  # too wide for a phone, where a code block wraps and the columns fall apart: one card per row
                head = rows[0]
                for r in rows[1:]:
                    rest = [f"{head[k]}: {c}" if head[k] else c for k, c in enumerate(r[1:], 1) if c]
                    out.append(f"• **{r[0]}**" + (" · " + " · ".join(rest) if rest else ""))
            i = j
            continue
        out.append(ln)
        i += 1
    return "\n".join(out)


def _chunks(text: str, n: int = 1900) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > n:
            out.append(line[:n])
            line = line[n:]
        if len(cur) + len(line) + 1 > n:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out or [""]


def _ago(ts: float) -> str:
    s = max(0, int(time.time() - ts))
    return f"{s}s" if s < 90 else f"{s // 60} min" if s < 5400 else f"{s // 3600} h"


def _discord_ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        from datetime import datetime

        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def progress_line(t: dict[str, Any], live: list[str] | None = None) -> str:
    icon = {"queued": "⏳", "dispatched": "📤", "running": "⚙️", "resuming": "🔌", "succeeded": "✅", "failed": "❌",
            "cancelled": "🛑"}.get(t["status"], "•")
    p = t.get("params") or {}
    what = f"{p.get('agent', 'agy')} on `{t['repo']}`" if t["kind"] == "agent.run" else f"`{p.get('name', t['kind'])}`"
    s = f"{icon} `{t['task_id']}` {what} · {t['status']}"
    if t.get("worker_id"):
        s += f" · {t['worker_id']}"
    prog = t.get("progress") or {}
    active = t["status"] not in ("succeeded", "failed", "cancelled")
    if active and t["status"] == "running":
        s += f" · ⏱️ {int(time.time() - (t.get('created_at') or time.time()))}s"
    if prog.get("message") and active:
        s += f"\n> {str(prog['message'])[:300]}"
    if live and active:
        body = "\n".join(x[:160] for x in live)[-700:].replace("```", "ˋˋˋ")
        s += f"\n```\n{body}\n```"
    if t.get("blocked_reason"):
        s += f"\n⚠️ {t['blocked_reason'][:300]}"
    res = t.get("result") or {}
    if not active and t.get("finished_at"):
        took = float(t["finished_at"]) - float(t.get("created_at") or t["finished_at"])
        s += f" · ⏱️ {int(took // 60)}m{int(took % 60):02d}s"
        cost = res.get("cost_usd") if isinstance(res, dict) else None
        if cost is not None:
            s += f" · 💸 ${float(cost):.2f}"
    if t["status"] in ("succeeded", "failed") and isinstance(res, dict):
        if res.get("diff_stat"):
            s += f"\n```\n{str(res['diff_stat'])[-600:]}\n```"
        elif res.get("error"):
            s += f"\n```\n{str(res['error'])[:600]}\n```"
        elif t["status"] == "failed" and (res.get("output_tail") or res.get("exit_code") is not None):
            tail = "\n".join(str(res.get("output_tail") or "").splitlines()[-12:])[-900:]
            code = "timed out" if res.get("timed_out") else f"exit {res.get('exit_code')}"
            s += f"\n{code}" + (f"\n```\n{tail}\n```" if tail.strip() else " (no output)")
        if t["status"] == "failed" and res.get("permission_denied"):
            s += (f"\n🔒 the agent was refused a tool ({res.get('mode', '?')} mode): {str(res['permission_denied'])[:200]}"
                  + ("\nThis worker caps agents at edits-only (DECKHAND_AGENT_MODE=edits)." if res.get("mode") == "edits" else ""))
        if t["status"] == "failed" and res.get("worker_version"):
            s += f"\n🏷️ worker runs `{res['worker_version']}`"
        if res.get("tmux_session"):
            s += f"\nWatch: `tmux -L deckhand attach -t {res['tmux_session']}` on {t.get('worker_id')}"
    return s


REPORT_LIMIT = 1500


def report_text(t: dict[str, Any], limit: int = REPORT_LIMIT) -> str:
    """The agent's report for Discord: REPORT.md, or the end of its output when it wrote none."""
    res = t.get("result") or {}
    if not isinstance(res, dict) or t["status"] not in ("succeeded", "failed"):
        return ""
    body = str(res.get("report") or "").strip()
    src = "REPORT.md"
    if not body and t["status"] == "succeeded":
        body = "\n".join(str(res.get("output_tail") or "").splitlines()[-15:]).strip()
        src = "last output"
    if not body:
        return ""
    cut = len(body) > limit
    body = body[:limit].rstrip() + ("\n… (full report attached)" if cut and res.get("report") else "\n…" if cut else "")
    icon = "📝" if t["status"] == "succeeded" else "📝❌"
    return f"{icon} **Report** `{t['task_id']}` · {t.get('repo')} · {src}\n{body}"


class DiscordHubBot(Notifier):
    def __init__(self, hub: HubState, rest, channel_id: str, allowed_user_ids: list[str], bot_token: str = "",
                 nudge_after_s: int = 600):
        self.hub = hub
        self.rest = rest
        self.channel_id = str(channel_id)
        self.allowed = {str(u) for u in allowed_user_ids if str(u).strip()}
        self._working: dict[int, dict[str, Any]] = {}
        self._working_guard = threading.Lock()
        self.bot_token = bot_token
        self.nudge_after_s = nudge_after_s
        self.me = ""
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event = asyncio.Event()
        self.seq = None
        self._last_edit: dict[str, float] = {}
        self._trailing: set[str] = set()
        self._task_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._update_lock = threading.Lock()
        self.restart_pending = False
        self.restart = lambda: os.kill(os.getpid(), signal.SIGTERM)  # the service manager starts us again
        self.panel = ControlPanel(hub, rest, hub.cfg.discord_principal, lambda: self.restart())
        acfg = (hub.cfg.discord or {}).get("alerts", True)
        adict = acfg if isinstance(acfg, dict) else {}
        # alerts (workers, devices, budget, coordinator) may go to their own channel, so chat stays readable
        self.alert_channel = str((hub.cfg.discord or {}).get("log_channel_id") or self.channel_id)
        self.alerts = (AlertWatch(hub, self._post_alert, off=adict.get("off"),
                                  offline_after_s=int(float(adict.get("offline_after_min", 30)) * 60),
                                  edit=lambda mid, text, comps: self.rest.edit_raw_payload(
                                      self.alert_channel, mid, {"content": text[:1990], "components": comps or []}),
                                  quiet=str(adict.get("quiet") or ""))
                       if acfg else None)
        hub.listeners.append(self._on_hub_event)
        from hub.slash import Slash

        self.slash = Slash(self)

    # ---- Notifier ----------------------------------------------------------------------------
    def showable(self, spec: str) -> bool:
        return self.panel.showable(spec) is not None

    # ---- live "working on it" message for the coordinator -------------------------------------
    def working(self, row: dict[str, Any], line: str) -> None:
        if row.get("source") != "discord" or not row.get("channel_id"):
            return
        iid = int(row["id"])
        with self._working_guard:
            w = self._working.setdefault(iid, {"ch": row["channel_id"], "ref": row.get("message_id"), "lines": [],
                                               "start": float(row.get("claimed_at") or time.time()), "mid": None,
                                               "lock": threading.Lock()})
            w["lines"] = (w["lines"] + [line])[-WORKING_LINES:]
        with w["lock"]:
            if w.get("done"):
                return
            payload = {"content": working_text(w), "allowed_mentions": {"parse": []}}
            if not w["mid"]:
                if w["ref"]:
                    payload["message_reference"] = {"message_id": w["ref"], "fail_if_not_exists": False}
                r = self.rest.send_raw_payload(w["ch"], payload, timeout_s=15.0)
                w["mid"] = str(r.get("id") or "") or None
            else:
                self.rest.edit_raw_payload(w["ch"], w["mid"], payload)

    def _take_working(self, inbox: dict[str, Any] | None) -> dict[str, Any] | None:
        """The live status message of this inbox message, if any; it stops updating from now on."""
        if not inbox:
            return None
        with self._working_guard:
            w = self._working.pop(int(inbox["id"]), None)
        if not w:
            return None
        with w["lock"]:
            w["done"] = True
        return w if w.get("mid") else None

    def reply(self, inbox: dict[str, Any] | None, text: str, files: list[str], show: list[str] | None = None) -> dict[str, Any]:
        ch = (inbox or {}).get("channel_id") or self.channel_id
        ref = (inbox or {}).get("message_id")
        sent = []
        if (inbox or {}).get("source") == "setup":
            text = f"🧪 Setup page test · {text}"
        parts = _chunks(discord_tables(text))
        small = [f for f in files if os.path.isfile(f) and os.path.getsize(f) <= MAX_ATTACH][:10]
        w = self._take_working(inbox)
        if w:  # the answer replaces the "working on it" message
            try:
                self.rest.edit_raw_payload(w["ch"], w["mid"], {"content": parts[0], "allowed_mentions": {"parse": []}})
                sent.append(w["mid"])
                parts = parts[1:]
                ref = None
                if not parts and small:
                    parts = ["📎"]
            except Exception as e:
                print(json.dumps({"event": "discord_update_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)
        for i, part in enumerate(parts):
            payload: dict[str, Any] = {"content": part, "allowed_mentions": {"parse": []}}
            if i == 0 and ref:
                payload["message_reference"] = {"message_id": ref, "fail_if_not_exists": False}
            last = i == len(parts) - 1
            r = self.rest.send_raw_payload(ch, payload, files=small if last and small else None, timeout_s=60.0)
            sent.append(str(r.get("id") or ""))
        for spec in show or []:  # the panel's own views, each in its own message; clicks edit them in place
            v = self.panel.showable(spec)
            if v:
                r = self.rest.send_raw_payload(ch, v, timeout_s=30.0)
                sent.append(str(r.get("id") or ""))
        return {"posted": True, "message_ids": sent}

    def _post_alert(self, text: str, components: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        return self.rest.send_raw_payload(self.alert_channel, {"content": text[:1990], "components": components or [],
                                                            "allowed_mentions": {"parse": []}}, timeout_s=30.0)

    def post(self, text: str, channel_id: str | None = None, files: list[str] | None = None) -> dict[str, Any]:
        return self.rest.send_raw_payload(channel_id or self.channel_id, {"content": text[:1990], "allowed_mentions": {"parse": []}},
                                          files=files or None, timeout_s=60.0)

    # ---- incoming messages -------------------------------------------------------------------
    def is_for_me(self, msg: dict[str, Any]) -> bool:
        a = msg.get("author") or {}
        if a.get("bot") or str(a.get("id")) == self.me:
            return False
        if str(a.get("id")) not in self.allowed:
            return False
        dm = not msg.get("guild_id")
        return dm or self.mentioned(msg) or self.channel_chat(msg) or bool(self.thread_task(msg))

    def thread_task(self, msg: dict[str, Any]) -> str:
        """The task whose thread this message is in (the latest task when the thread holds follow-ups), else ''."""
        if not msg.get("guild_id"):
            return ""
        return self.hub.store.meta_get(f"thread:{msg.get('channel_id')}", "") or ""

    def mentioned(self, msg: dict[str, Any]) -> bool:
        return any(str(m.get("id")) == self.me for m in msg.get("mentions") or [])

    def channel_chat(self, msg: dict[str, Any]) -> bool:
        """A plain message in the bot's own channel: it goes to the coordinator without an @mention
        (`"listen_all": false` in the hub's discord config turns this off)."""
        listen = (self.hub.cfg.discord or {}).get("listen_all", True)
        return bool(listen) and bool(msg.get("guild_id")) and str(msg.get("channel_id")) == str(self.channel_id) \
            and bool((msg.get("content") or "").strip() or msg.get("attachments"))

    def strip_mention(self, content: str) -> str:
        return re.sub(rf"<@!?{re.escape(self.me)}>", "", content or "").strip()

    def handle_message(self, msg: dict[str, Any]) -> str | dict[str, Any] | None:
        """Process one Discord message; returns the reply text (already posted by the caller)."""
        if not self.is_for_me(msg):
            return None
        ch, mid = str(msg.get("channel_id")), str(msg.get("id"))
        author = msg.get("author") or {}
        text = self.strip_mention(msg.get("content", ""))
        names = [str(a.get("filename") or "") for a in msg.get("attachments") or []]
        if names:
            text = (text + "\n" if text else "") + "[attached: " + ", ".join(n for n in names if n) + "]"
        if msg.get("guild_id") and msg.get("guild_id") != self.hub.store.meta_get("guild_id", ""):
            self.hub.store.meta_set("guild_id", str(msg["guild_id"]))
        p = self.hub.cfg.discord_principal()
        ttid = self.thread_task(msg)
        if ttid and not self.mentioned(msg):  # a reply in a task's thread carries on with that task
            return self._follow_up(ttid, self.strip_mention(msg.get("content", "")), msg, p)
        if msg.get("guild_id") and not self.mentioned(msg):
            c = {"cmd": "inbox", "text": text}  # channel chat: commands need an @mention, so nothing runs by accident
        else:
            c = parse_command(text)
        cmd = c["cmd"]
        if cmd == "help":
            return HELP
        if cmd == "control":
            return self.panel.home()
        if cmd == "setup":  # the link itself only goes out as an ephemeral answer to the button
            return view("🛠️ Hub setup: press the button for a one-use link that only you can see.",
                        rows(button("Setup link", "hsetup", "🛠️", PRIMARY)))
        if cmd == "pool":
            return self.panel.pool()
        if cmd == "ui":
            return view("📊 Dashboard: press the button for a one-use link that only you can see.",
                        rows(button("Dashboard", "hui", "📊", PRIMARY)))
        if cmd == "error":
            return f"⚠️ {c['error']}"
        if cmd == "preset_save":
            self.hub.store.meta_set(f"preset:{c['name']}", json.dumps(c["run"]))
            r = c["run"]
            return f"💾 Preset **{c['name']}**: {r.get('agent')} on `{r['repo']}` · {r['prompt'][:200]}\nStart it with `p {c['name']} [more details]`."
        if cmd == "preset_rm":
            n = self.hub.store.x("DELETE FROM meta WHERE key=?", (f"preset:{c['name']}",))
            return f"🗑️ Removed **{c['name']}**." if n else f"no preset **{c['name']}**"
        if cmd == "preset_list":
            ps = self.presets()
            return ("💾 **Presets**\n" + "\n".join(f"• **{n}**: {r.get('agent')} on `{r['repo']}` · {r['prompt'][:120]}" for n, r in ps.items())
                    if ps else "No presets yet: `preset save <name> <repo> [agent] <prompt>`")
        if cmd == "preset_run":
            r = self.presets().get(c["name"])
            if not r:
                return f"no preset **{c['name']}** (`preset` lists them)"
            c = {**r, "cmd": "run", "prompt": r["prompt"] + (f"\n\n{c['extra']}" if c["extra"] else "")}
            cmd = "run"
        if cmd == "run":
            if not c["prompt"]:
                return "⚠️ missing prompt"
            try:
                params = {"repo": c["repo"], "agent": c["agent"], "prompt": c["prompt"]}
                if c.get("timeout_s"):
                    params["timeout_s"] = c["timeout_s"]
                if c.get("mode"):
                    params["mode"] = c["mode"]
                t = self.hub.submit("agent.run", params, p,
                                    origin={"via": "discord", "channel_id": ch, "message_id": mid})
            except (PolicyError, PermissionError) as e:
                return f"⛔ {e}"
            except NoWorker as e:
                return f"🔌 {e}"
            return None  # the progress message is posted by the task.created event
        if cmd == "status":
            if c["arg"]:
                t = self.hub.store.task(c["arg"])
                return progress_line(t) if t else f"unknown task `{c['arg']}`"
            ts = self.hub.store.visible_tasks(8)
            return "\n".join(progress_line(t).split("\n")[0] for t in ts) or "no tasks yet"
        if cmd == "cancel":
            try:
                return progress_line(self.hub.cancel(c["arg"]))
            except KeyError:
                return f"unknown task `{c['arg']}`"
        if cmd == "workers":
            ws = self.hub.workers_view()
            if not ws:
                return "no worker has connected yet"
            return "\n".join(
                f"{'🟢' if w['online'] else '⚫'} **{w['worker_id']}** agents={','.join(w['coding_agents']) or '-'} "
                f"android={(w['android'] or {}).get('devices', 0)} tasks={len(w['active_tasks'])}"
                for w in ws
            )
        if cmd == "blocked":
            b = self.hub.blocked()
            return "\n".join(f"⚠️ `{t['task_id']}` {t['repo']}: {t['blocked_reason']}" for t in b[:15]) or "nothing is blocked"
        if cmd == "digest":
            return digest_text(digest(self.hub, 24))
        if cmd == "update":
            return self._update(c["arg"].lower() == "check", ch, mid)
        # coordinator inbox
        files = []
        if msg.get("attachments"):  # saved on the hub so the coordinator can look at them (attachment_get)
            files = save_discord(os.path.join(self.hub.cfg.data_dir, "artifacts"), mid, msg["attachments"])
        iid = self.hub.store.inbox_add("discord", c["text"], channel_id=ch, message_id=mid, author_id=str(author.get("id", "")),
                                       author_name=str(author.get("global_name") or author.get("username") or ""),
                                       reply_to=_reply_to(msg.get("referenced_message"), self.me),
                                       attachments=json.dumps(files) if files else "")
        last = float(self.hub.store.meta_get("coordinator_last_poll", "0") or 0)
        note = ""
        if not last:
            note = "No coordinator has connected yet."
        elif time.time() - last > 600:
            note = (f"🧭 The coordinator hasn't checked in for {_ago(last)}, so this may wait. Direct commands still work: "
                    "`run <repo> <prompt>`, `status`, `control`.")
        # 🔜 on your message = queued for the coordinator; it turns into 👀 when the coordinator picks it up.
        return {"__react": QUEUED, "__note": note, "__fallback": f"📨 Got it (#{iid}), queued for the coordinator. {note}".strip()}

    def presets(self) -> dict[str, dict[str, Any]]:
        out = {}
        for r in self.hub.store.q("SELECT key, value FROM meta WHERE key LIKE 'preset:%' ORDER BY key"):
            try:
                out[r["key"][7:]] = json.loads(r["value"])
            except ValueError:
                pass
        return out

    def _follow_up(self, tid: str, text: str, msg: dict[str, Any], p) -> str | None:
        ch, mid = str(msg.get("channel_id")), str(msg.get("id"))
        inputs = []
        if msg.get("attachments"):
            files = save_discord(os.path.join(self.hub.cfg.data_dir, "artifacts"), mid, msg["attachments"])
            inputs = [{"path": f"artifacts/{f['id']}", "name": f["name"]} for f in files if not f.get("error")]
        if not text.strip() and not inputs:
            return None
        if not text.strip():
            text = "Look at the attached files and carry on."
        try:
            r = self.hub.follow_up(tid, text, p, {"via": "discord", "channel_id": ch, "message_id": mid, "thread_id": ch},
                                   inputs or None)
        except (PolicyError, PermissionError, KeyError, ValueError) as e:
            return f"⛔ {e}"
        except NoWorker as e:
            return f"🔌 {e}"
        if r.get("queued"):
            return f"📝 `{tid}` is still running: this becomes its next step, on the same branch, when it finishes."
        return None  # the new task's progress message appears in this thread

    def acknowledge(self, row: dict[str, Any], emoji: str) -> None:
        """The coordinator read a message that needs no answer: 👀/🔜 → its emoji, no words."""
        ch, mid = row.get("channel_id"), row.get("message_id")
        if row.get("source") != "discord" or not ch or not mid:
            return
        w = self._take_working(row)
        if w:  # no answer: the status message goes away
            try:
                self.rest.delete_message(w["ch"], w["mid"])
            except Exception:
                try:
                    self.rest.edit_raw_payload(w["ch"], w["mid"], {"content": emoji})
                except Exception:
                    pass

        def swap():
            for e, add in ((emoji, True), (SEEN, False), (QUEUED, False)):
                try:
                    self.rest.react(ch, mid, e, add=add)
                except Exception as ex:
                    print(json.dumps({"event": "discord_react_error", "error": repr(ex)[:200]}), file=sys.stderr, flush=True)
        threading.Thread(target=swap, daemon=True).start()

    def claimed(self, row: dict[str, Any]) -> None:
        """The coordinator took an inbox message: 🔜 → 👀 on the original message."""
        ch, mid = row.get("channel_id"), row.get("message_id")
        if row.get("source") != "discord" or not ch or not mid:
            return

        def swap():
            try:  # the live status message shows up at once, before the first tool call
                self.working(row, "👀 reading the message" + (" and its attachments" if row.get("attachments") else ""))
            except Exception as e:
                print(json.dumps({"event": "working_line_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)
            try:
                self.rest.react(ch, mid, SEEN)
                self.rest.react(ch, mid, QUEUED, add=False)
            except Exception as e:
                print(json.dumps({"event": "discord_react_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)
        threading.Thread(target=swap, daemon=True).start()

    def _update(self, only_check: bool, ch: str, mid: str) -> str:
        from hub import selfupdate

        if not self._update_lock.acquire(blocking=False):
            return "an update is already running"
        try:
            if only_check:
                c = selfupdate.check()
                if not c["pending"]:
                    return f"✅ up to date ({c['version']})"
                return (f"⬆️ {len(c['pending'])} new commit(s) for {c['version']}:\n```\n" + "\n".join(c["pending"][:15])
                        + "\n```\n`update` to install" + (" ⚠️ the checkout has local changes" if c["dirty"] else ""))
            r = selfupdate.apply()
            if r.get("error"):
                return f"⛔ update failed: {r['error']}"
            if not r["updated"]:
                return f"✅ already up to date ({r['version']})"
            head = f"⬆️ updated {r['old']} → {r['new']}" + (" (dependencies installed)" if r["deps"] else "")
            body = "\n```\n" + "\n".join(r["commits"][:15]) + "\n```"
            if not selfupdate.supervised():
                return head + body + "\n⚠️ not running under systemd/launchd: restart the hub yourself to load the new code"
            self.hub.store.meta_set("restart_notice", json.dumps({"channel_id": ch, "message_id": mid, "version": r["version"]}))
            self.restart_pending = True
            return head + body + "\nrestarting… running tasks continue on the workers"
        except Exception as e:
            return f"⛔ update failed: {str(e)[:300]}"
        finally:
            self._update_lock.release()

    def announce_restart(self) -> None:
        raw = self.hub.store.meta_get("restart_notice", "")
        if not raw:
            return
        self.hub.store.meta_set("restart_notice", "")
        from hub import selfupdate

        n = json.loads(raw)
        self.rest.send_raw_payload(n.get("channel_id") or self.channel_id, {
            "content": f"✅ hub is back on {selfupdate.version()}",
            **({"message_reference": {"message_id": n["message_id"], "fail_if_not_exists": False}} if n.get("message_id") else {}),
            "allowed_mentions": {"parse": []},
        }, timeout_s=30.0)

    # ---- hub events → Discord ----------------------------------------------------------------
    def _on_hub_event(self, event: str, task: dict[str, Any], extra: dict[str, Any]) -> None:
        if event == "worker.alert" and self.alerts:
            threading.Thread(target=self._worker_alert, args=(extra.get("worker_id"), extra.get("alert") or {}), daemon=True).start()
            return
        if event in ("task.permission", "task.permission_done") and task:
            threading.Thread(target=self._permission, args=(event, task, extra.get("body") or {}), daemon=True).start()
        if not task or not self.loop:
            return
        self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._task_update(event, task)))

    def _permission(self, event: str, t: dict[str, Any], body: dict[str, Any]) -> None:
        """Post the agent's question with buttons; when it's settled, edit it to say how."""
        from hub.control import permission_done_text, permission_view

        try:
            ch = (t.get("origin") or {}).get("channel_id") or self.channel_id
            rid = body.get("request_id")
            key = f"permmsg:{t['task_id']}:{rid}"
            if event == "task.permission":
                req = self.hub.pending_permission(t["task_id"])
                if not req or req.get("request_id") != rid or self.hub.store.meta_get(key):
                    return
                quiet = bool(self.alerts and self.alerts.in_quiet())  # still asked, but without a ping at night
                mention = "" if quiet else " ".join(f"<@{u}>" for u in sorted(self.allowed))
                r = self.rest.send_raw_payload(ch, permission_view(t, req, mention), timeout_s=30.0)
                self.hub.store.meta_set(key, f"{ch}:{r.get('id', '')}")
                return
            where = self.hub.store.meta_get(key) or ""
            ch2, _, mid = where.partition(":")
            if mid:
                ev = next((e["body"] for e in reversed(self.hub.store.events(t["task_id"], 400))
                           if e["type"] == "task.permission" and (e["body"] or {}).get("request_id") == rid), None)
                self.rest.edit_raw_payload(ch2, mid, {"content": permission_done_text(t, ev, body)[:1990], "components": []})
                self.hub.store.meta_del(key)
        except Exception as e:
            print(json.dumps({"event": "permission_post_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    def _worker_alert(self, wid: str, a: dict[str, Any]) -> None:
        try:
            self.alerts.worker_alert(wid, a)
        except Exception as e:
            print(json.dumps({"event": "alert_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    async def _task_update(self, event: str, task: dict[str, Any]) -> None:
        try:
            await asyncio.to_thread(self.task_update, event, task["task_id"])
        except Exception as e:
            print(json.dumps({"event": "discord_update_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    def live_tail(self, tid: str, n: int = LIVE_LINES) -> list[str]:
        lines: list[str] = []
        for e in self.hub.store.events(tid, 60):
            if e["type"] == "log":
                lines.extend(str((e["body"] or {}).get("message", "")).splitlines())
        return [x for x in lines if x.strip()][-n:]

    def _trailing_edit(self, tid: str) -> None:
        self._trailing.discard(tid)
        try:
            self.task_update("task.progress", tid, force=True)
        except Exception as e:
            print(json.dumps({"event": "discord_update_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    def task_update(self, event: str, tid: str, force: bool = False) -> None:
        with self._locks_guard:
            lock = self._task_locks.setdefault(tid, threading.Lock())
        with lock:
            self._task_update_locked(event, tid, force)

    def _task_update_locked(self, event: str, tid: str, force: bool) -> None:
        t = self.hub.store.task(tid)
        if not t:
            return
        o = t.get("origin") or {}
        ch = o.get("thread_id") or o.get("channel_id") or self.channel_id
        terminal = t["status"] in ("succeeded", "failed", "cancelled")
        if event == "task.blocked":
            self.post(f"⚠️ Task `{tid}` ({t['repo'] or t['kind']}) needs attention: {t['blocked_reason']}",
                      o.get("channel_id") if o.get("channel_id") != o.get("thread_id") else self.channel_id)
        shown = o.get("via") == "discord" or (o.get("via") == "mcp" and t["kind"] == "agent.run")  # coordinator runs too
        if not shown and not (o.get("via") == "schedule" and terminal):
            return
        msg_id = o.get("status_message_id")
        if not msg_id:
            r = self.rest.send_raw_payload(ch, {"content": progress_line(t)[:1990], "allowed_mentions": {"parse": []},
                                                "components": task_components(t),
                                                **({"message_reference": {"message_id": o["message_id"], "fail_if_not_exists": False}}
                                                   if o.get("message_id") else {})}, timeout_s=30.0)
            o["status_message_id"] = str(r.get("id") or "")
            if t["kind"] == "agent.run":
                self._open_thread(t, o, ch)
            self.hub.store.update_task(tid, origin=o)
            self._last_edit[tid] = time.monotonic()
            self._pinboard()
        else:
            now = time.monotonic()
            if not (terminal or force) and now - self._last_edit.get(tid, 0) < EDIT_EVERY_S:
                # Throttled: make sure the latest state still lands once the window passes.
                if tid not in self._trailing:
                    self._trailing.add(tid)
                    threading.Timer(EDIT_EVERY_S, self._trailing_edit, args=(tid,)).start()
                return
            self._last_edit[tid] = now
            live = None if terminal else self.live_tail(tid)
            self.rest.edit_raw_payload(ch, msg_id, {"content": progress_line(t, live)[:1990], "components": task_components(t)})
        if terminal and not o.get("final_posted"):
            o["final_posted"] = True
            self.hub.store.update_task(tid, origin=o)
            self._pinboard()
            ch = o.get("thread_id") or ch  # the report goes into the task's thread
            arts = [a for a in t.get("artifacts") or [] if a.get("path") and os.path.isfile(a["path"])]
            res = t.get("result") if isinstance(t.get("result"), dict) else {}
            whole = len(str(res.get("report") or "")) <= REPORT_LIMIT  # the message already shows all of it
            small = [a["path"] for a in arts if os.path.getsize(a["path"]) <= MAX_ATTACH
                     and not (whole and a.get("name") == "REPORT.md")][:10]
            big = [a for a in arts if os.path.getsize(a["path"]) > MAX_ATTACH]
            report = report_text(t) if t["kind"] == "agent.run" else ""
            if report or small or big:
                text = report or f"📎 `{tid}` artifacts"
                text += "".join(f"\n📦 {a['name']} ({a.get('size', 0) / 2**20:.0f} MiB, too big for Discord): {a.get('url', '')}"
                                for a in big)
                r = self.post(text, ch, small)
                if o.get("thread_id") and report and (r or {}).get("id"):
                    try:  # easy to find again: the thread's pinned message is the report
                        self.rest.pin_message(ch, str(r["id"]))
                    except Exception:
                        pass

    # ---- threads and the 📌 board ----------------------------------------------------------
    def _threads_on(self) -> bool:
        return bool((self.hub.cfg.discord or {}).get("threads", True)) and hasattr(self.rest, "start_thread")

    def _open_thread(self, t: dict[str, Any], o: dict[str, Any], ch: str) -> None:
        """Each agent run gets a thread on its status message: the report lands there, and a reply there
        carries on with the task. A follow-up started from a thread stays in it."""
        if not self._threads_on():
            return
        if o.get("thread_id"):
            self.hub.store.meta_set(f"thread:{o['thread_id']}", t["task_id"])
            return
        if not self.hub.store.meta_get("guild_id", "") or not o.get("status_message_id"):
            return  # DMs have no threads
        try:
            name = f"{t['task_id']} · {t.get('repo')} · {str((t.get('params') or {}).get('prompt') or '')[:60]}"
            th = self.rest.start_thread(ch, o["status_message_id"], name)
            if th.get("id"):
                o["thread_id"] = str(th["id"])
                self.hub.store.meta_set(f"thread:{th['id']}", t["task_id"])
        except Exception as e:
            print(json.dumps({"event": "discord_thread_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    def _pinboard(self) -> None:
        """One pinned "📌 Running" message in the channel, edited as agent runs start and end."""
        if not (self.hub.cfg.discord or {}).get("pinboard", True) or not hasattr(self.rest, "pin_message"):
            return
        st = self.hub.store
        guild = st.meta_get("guild_id", "") or ""
        if not guild:
            return
        lines = []
        for t in st.active_tasks():
            if t["kind"] != "agent.run":
                continue
            o = t.get("origin") or {}
            where = o.get("thread_id") or ""
            link = f"https://discord.com/channels/{guild}/{where}" if where else ""
            prompt = str((t.get("params") or {}).get("prompt") or "").split("\n")[0][:70]
            lines.append(f"⚙️ `{t['task_id']}` **{t.get('repo')}** · {(t.get('params') or {}).get('agent')} · "
                         f"{t.get('worker_id') or 'waiting'} · {prompt}" + (f" · {link}" if link else ""))
        text = "📌 **Running**\n" + ("\n".join(lines[:15]) if lines else "Nothing is running.") + \
            f"\n-# updated {time.strftime('%H:%M')}"
        mid = st.meta_get("pinboard", "") or ""
        try:
            if mid:
                try:
                    self.rest.edit_raw_payload(self.channel_id, mid, {"content": text[:1990], "allowed_mentions": {"parse": []}})
                    return
                except Exception:
                    pass  # deleted: post a new one
            if not lines:
                return
            r = self.rest.send_raw_payload(self.channel_id, {"content": text[:1990], "allowed_mentions": {"parse": []}}, timeout_s=30.0)
            if r.get("id"):
                st.meta_set("pinboard", str(r["id"]))
                self.rest.pin_message(self.channel_id, str(r["id"]))
        except Exception as e:
            print(json.dumps({"event": "discord_pinboard_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    def nudge_check(self) -> int:
        """Log messages that have waited too long for the coordinator (once each). Returns how many."""
        last = float(self.hub.store.meta_get("coordinator_last_poll", "0") or 0)
        now = time.time()
        if last and now - last < self.nudge_after_s:
            return 0
        n = 0
        for r in self.hub.store.inbox_waiting():
            if r["nudged_at"] or r["source"] != "discord" or now - r["created_at"] < self.nudge_after_s:
                continue
            # Logged, not posted: the 🔜 on the message already says it waits.
            print(json.dumps({"event": "inbox_waiting_long", "inbox_id": r["id"], "waited_s": round(now - r["created_at"]),
                              "coordinator_silent_s": round(now - last) if last else None}), file=sys.stderr, flush=True)
            self.hub.store.x("UPDATE inbox SET nudged_at=? WHERE id=?", (now, r["id"]))
            n += 1
        return n

    # ---- gateway -----------------------------------------------------------------------------
    async def _on_message(self, msg: dict[str, Any]) -> None:
        try:
            out = await asyncio.to_thread(self.handle_message, msg)
            if isinstance(out, dict) and "__react" in out:
                ch, mid = str(msg.get("channel_id")), str(msg.get("id"))
                try:
                    await asyncio.to_thread(self.rest.react, ch, mid, out["__react"])
                    out = out["__note"] or None  # a reaction says it all, unless there is a warning to add
                except Exception:
                    out = out["__fallback"]  # no Add Reactions permission: answer in words
                if not out:
                    sent_at = _discord_ts(msg.get("timestamp"))
                    if sent_at:
                        await asyncio.to_thread(self.hub.store.latency, "discord_ack_s", time.time() - sent_at, mid)
            if out:
                body = dict(out) if isinstance(out, dict) else {"content": out[:1990], "allowed_mentions": {"parse": []}}
                body["message_reference"] = {"message_id": str(msg.get("id")), "fail_if_not_exists": False}
                await asyncio.to_thread(self.rest.send_raw_payload, str(msg.get("channel_id")), body, None, 30.0)
                sent_at = _discord_ts(msg.get("timestamp"))
                if sent_at:
                    await asyncio.to_thread(self.hub.store.latency, "discord_ack_s", time.time() - sent_at, str(msg.get("id")))
            if self.restart_pending:
                self.restart_pending = False
                await asyncio.sleep(1)
                self.restart()
        except Exception as e:
            print(json.dumps({"event": "discord_message_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    async def _nudge_loop(self) -> None:
        while not self.stop_event.is_set():
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(self.nudge_check)
            except Exception:
                pass
            if self.alerts:
                try:
                    await asyncio.to_thread(self.alerts.tick)
                except Exception as e:
                    print(json.dumps({"event": "alert_error", "error": repr(e)[:200]}), file=sys.stderr, flush=True)

    async def run(self) -> None:
        import websockets

        from plugins.discord.adapter import build_ssl_context

        self.loop = asyncio.get_running_loop()
        asyncio.ensure_future(self._nudge_loop())
        backoff = 1.0
        while not self.stop_event.is_set():
            hb = None
            try:
                url = await asyncio.to_thread(self.rest.get_gateway_url)
                async with websockets.connect(url, ssl=build_ssl_context(), max_size=2**22) as ws:
                    hello = json.loads(await ws.recv())
                    interval = max(5.0, int(hello["d"]["heartbeat_interval"]) / 1000.0)

                    async def beat():
                        while True:
                            await asyncio.sleep(interval)
                            await ws.send(json.dumps({"op": 1, "d": self.seq}))

                    hb = asyncio.create_task(beat())
                    await ws.send(json.dumps({"op": 2, "d": {"token": self.bot_token, "intents": GATEWAY_INTENTS,
                                                             "properties": {"os": sys.platform, "browser": "deckhand-hub",
                                                                            "device": "deckhand-hub"}}}))
                    backoff = 1.0
                    async for raw in ws:
                        pkt = json.loads(raw)
                        if pkt.get("s") is not None:
                            self.seq = pkt["s"]
                        op = pkt.get("op")
                        if op == 1:
                            await ws.send(json.dumps({"op": 1, "d": self.seq}))
                        elif op in (7, 9):
                            break
                        elif op == 0:
                            ev, d = pkt.get("t"), pkt.get("d") or {}
                            if ev == "READY":
                                self.me = str((d.get("user") or {}).get("id") or "")
                                print(json.dumps({"event": "discord_ready", "bot_user_id": self.me}), flush=True)
                                asyncio.ensure_future(asyncio.to_thread(self.announce_restart))
                                from hub.slash import app_id_from_ready

                                asyncio.ensure_future(asyncio.to_thread(self.slash.register, app_id_from_ready(d)))
                            elif ev == "MESSAGE_CREATE":
                                asyncio.ensure_future(self._on_message(d))
                            elif ev == "INTERACTION_CREATE" and d.get("type") in (3, 5):  # button/select, modal submit
                                asyncio.ensure_future(asyncio.to_thread(self.panel.handle_interaction, d, self.allowed))
                            elif ev == "INTERACTION_CREATE" and d.get("type") in (2, 4):  # slash command, autocomplete
                                asyncio.ensure_future(asyncio.to_thread(self.slash.handle, d))
            except asyncio.CancelledError:
                break
            except Exception as e:
                print(json.dumps({"event": "discord_gateway_retry", "error": type(e).__name__, "backoff_s": backoff}),
                      file=sys.stderr, flush=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)
            finally:
                if hb:
                    hb.cancel()
