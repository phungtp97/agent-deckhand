"""Discord control panel: `@bot control` posts a message with buttons; clicks re-render it in place.

Everything here works without the coordinator. Views: home, workers, one worker (info, repos,
doctor, Android, drain/resume, update, cleanup), tasks, one task (log, cancel, re-run, unblock),
blocked, hub (health, update, artifact cleanup) and the worker install guide.

🚀 Run (home, or "Run here" on a worker) picks a repo and an agent with select menus, then opens a
modal (Discord's only text input) for the prompt; submitting starts an agent.run like `@bot run`.

Clicks arrive as gateway INTERACTION_CREATE events, so the hub needs no public endpoint. Each click
is checked against the allowed Discord user ids. Fast views answer with UPDATE_MESSAGE (type 7);
slow ones (anything that asks a worker) first show "⏳ …", then edit the message when done.
Destructive actions (cancel, update) ask for confirmation first.

`AlertWatch` posts on its own: a worker offline for 30 min (one message, edited when it is back), low disk on the hub or a
worker, and a new hub version.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

from hub.config import is_protected_branch
from hub.core import TERMINAL, HubState, NoWorker, PolicyError

PREFIX = "dh:"
UPDATE_MESSAGE, CHANNEL_MESSAGE, DEFERRED_UPDATE, MODAL = 7, 4, 6, 9
EPHEMERAL = 64
PRIMARY, SECONDARY, SUCCESS, DANGER = 1, 2, 3, 4
STATUS_ICON = {"queued": "⏳", "dispatched": "📤", "running": "⚙️", "resuming": "🔌", "succeeded": "✅", "failed": "❌",
               "cancelled": "🛑", "blocked_quota": "🪫"}
SLOW_TIMEOUT_S = {"doctor": 90, "repos": 60, "cleanup": 60, "update": 420, "screenshot": 90, "push": 200}


# ---- small helpers -------------------------------------------------------------------------------
def _dur_s(s: float) -> str:
    s = max(0, int(s))
    if s < 5400:
        return f"{max(1, s // 60)} min"
    if s < 172800:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} d"


def ago(ts: float | None) -> str:
    if not ts:
        return "never"
    s = max(0, int(time.time() - float(ts)))
    if s < 90:
        return f"{s}s ago"
    if s < 5400:
        return f"{s // 60} min ago"
    if s < 172800:
        return f"{s // 3600} h ago"
    return f"{s // 86400} d ago"


def dur(s: float) -> str:
    s = int(s)
    return f"{s // 86400}d {s % 86400 // 3600}h" if s >= 86400 else f"{s // 3600}h {s % 3600 // 60}m" if s >= 3600 else f"{s // 60}m"


def button(label: str, cid: str, emoji: str = "", style: int = SECONDARY, disabled: bool = False) -> dict[str, Any]:
    b: dict[str, Any] = {"type": 2, "style": style, "label": label[:80], "custom_id": (PREFIX + cid)[:100]}
    if emoji:
        b["emoji"] = {"name": emoji}
    if disabled:
        b["disabled"] = True
    return b


def link_button(label: str, url: str, emoji: str = "") -> dict[str, Any]:
    b: dict[str, Any] = {"type": 2, "style": 5, "label": label[:80], "url": url}
    if emoji:
        b["emoji"] = {"name": emoji}
    return b


def rows(*buttons: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Pack buttons into action rows of 5 (Discord allows 5 rows)."""
    bs = [b for b in buttons if b]
    return [{"type": 1, "components": bs[i:i + 5]} for i in range(0, min(len(bs), 25), 5)]


def select(cid: str, placeholder: str, options: list[dict[str, Any]]) -> dict[str, Any]:
    return {"type": 1, "components": [{"type": 3, "custom_id": PREFIX + cid, "placeholder": placeholder,
                                       "options": options[:25], "min_values": 1, "max_values": 1}]}


def back(to: str = "home") -> dict[str, Any]:
    return button("Back", to, "⬅️")


def view(content: str, components: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"content": content[:1990], "components": components or [], "allowed_mentions": {"parse": []}}


def _short_os(os_str: str | None) -> str:
    s = (os_str or "").lower()
    return "🍎 macOS" if "mac" in s or "darwin" in s else "🐧 Linux" if "linux" in s else "💻 " + (os_str or "?")[:20]


def tailnet_name() -> str:
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5)
        return str(json.loads(r.stdout)["Self"]["DNSName"]).rstrip(".")
    except Exception:
        return ""


def _dir_size(path: str) -> int:
    total = 0
    for root, _, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(root, n))
            except OSError:
                pass
    return total


def budget(st) -> dict[str, Any]:
    try:
        return json.loads(st.meta_get("coordinator_budget", "") or "{}")
    except ValueError:
        return {}


def coordinator_line(st) -> str:
    """🧭 who coordinates, when it last checked in, and its spend when it reports one (coordinator_report)."""
    last = float(st.meta_get("coordinator_last_poll", "0") or 0)
    name = st.meta_get("coordinator_name", "") or ""
    s = f"🧭 Coordinator{(' ' + name) if name else ''}: {('last check ' + ago(last)) if last else 'not connected'}"
    b = budget(st)
    if b.get("spent_usd") is not None:
        cap = f" / ${b['limit_usd']:.2f}" if b.get("limit_usd") else ""
        s += f"\n💸 Spend: ${b['spent_usd']:.2f}{cap} ({b.get('period', 'month')})"
        if b.get("today_usd") is not None:
            s += f" · today ${b['today_usd']:.2f}"
        if b.get("credits_left_usd") is not None:
            s += f" · credits left ${b['credits_left_usd']:.2f}"
        s += f" · {ago(b.get('at'))}"
    return s


def pushable(t: dict[str, Any]) -> bool:
    res = t.get("result") or {}
    b = str((res.get("branch") if isinstance(res, dict) else "") or "")
    return t["kind"] == "agent.run" and t["status"] in TERMINAL and bool(b) and not is_protected_branch(b)


def task_components(t: dict[str, Any]) -> list[dict[str, Any]]:
    """Buttons under a task's live progress message."""
    tid = t["task_id"]
    live = t["status"] not in TERMINAL
    return rows(
        button("Log", f"tlog:{tid}", "📜"),
        button("Cancel", f"tcancel:{tid}", "🛑", DANGER) if live else None,
        button("Re-run", f"trerun:{tid}", "🔁", SUCCESS) if (not live and t["kind"] == "agent.run") else None,
        button("Other agent", f"tother:{tid}", "🔀") if (not live and t["kind"] == "agent.run") else None,
        button("Push", f"tpush:{tid}", "📤") if pushable(t) else None,
        button("Unblock", f"tunblock:{tid}", "✅", SUCCESS) if t.get("blocked_reason") else None,
        button("Ask", f"task_ask:{tid}", "💬"),
    )


def permission_view(t: dict[str, Any], req: dict[str, Any], mention: str = "") -> dict[str, Any]:
    """The 🔐 question with one button per option the agent offered."""
    icon = {"allow_once": "✅", "allow_always": "♾️", "reject_once": "⛔", "reject_always": "🚫"}
    style = lambda k: SUCCESS if str(k).startswith("allow") else DANGER  # noqa: E731
    mins = int((req.get("timeout_s") or 900) // 60)
    text = (f"🔐 **Approval needed** {mention}\n`{t['task_id']}` · {t.get('repo') or t['kind']} · {t.get('worker_id')}\n"
            f"**{str(req.get('title') or '?')[:300]}**"
            + (f"\n> {str(req['detail'])[:500]}" if req.get("detail") else "")
            + f"\n⏳ No answer in {mins} min = denied.")
    btns = [button(str(o.get("name") or o.get("id"))[:60], f"perm:{t['task_id']}:{req['request_id']}:{i}",
                   icon.get(str(o.get("kind")), "🔘"), style(o.get("kind")))
            for i, o in enumerate((req.get("options") or [])[:5])]
    v = view(text, rows(*btns, button("Log", f"tlog:{t['task_id']}", "📜")))
    if mention:
        v["allowed_mentions"] = {"parse": [], "users": [m.strip("<@>") for m in mention.split()]}
    return v


def permission_done_text(t: dict[str, Any], req: dict[str, Any] | None, body: dict[str, Any]) -> str:
    title = str((req or {}).get("title") or "?")[:300]
    out = body.get("outcome")
    who = f" by {body['by']}" if body.get("by") else ""
    head = {"allowed": f"✅ **Allowed**{who}", "denied": f"⛔ **Denied**{who}",
            "timeout": "⏰ **No answer in time: denied**"}.get(str(out), f"🔐 {out}")
    return f"{head} · `{t['task_id']}` · {t.get('repo') or t['kind']}\n{title}"


# ---- the panel -----------------------------------------------------------------------------------
class ControlPanel:
    def __init__(self, hub: HubState, rest, principal_fn: Callable[[], Any], restart_fn: Callable[[], None],
                 cleanup_artifacts: Callable[[], int] | None = None):
        self.hub = hub
        self.rest = rest
        self.principal = principal_fn
        self.restart = restart_fn
        self.cleanup_artifacts = cleanup_artifacts
        self._busy: set[str] = set()
        self._busy_lock = threading.Lock()

    # ---- views ---------------------------------------------------------------------------
    def home(self) -> dict[str, Any]:
        ws = self.hub.workers_view()
        on = sum(1 for w in ws if w["online"])
        active = self.hub.store.active_tasks()
        blocked = self.hub.blocked()
        inbox = len(self.hub.store.inbox_waiting())
        text = (
            "🎛️ **deckhand control**\n"
            f"🖥️ Workers: **{on}** online / {len(ws)}\n"
            f"⚙️ Running: **{len(active)}** · ⚠️ Blocked: **{len(blocked)}**\n"
            f"{coordinator_line(self.hub.store)}\n📨 Inbox: {inbox}\n"
            f"🕒 Updated {time.strftime('%H:%M:%S')}"
        )
        return view(text, rows(
            button("Run", "run:", "🚀", SUCCESS, disabled=not on),
            button("Workers", "workers", "🖥️", PRIMARY), button("Tasks", "tasks", "📋", PRIMARY),
            button(f"Blocked ({len(blocked)})", "blocked", "⚠️", DANGER if blocked else SECONDARY),
            button("Hub", "hub", "🏠"), button("Add worker", "install", "📦"),
            button("Refresh", "home", "🔄"),
        ))

    def workers(self) -> dict[str, Any]:
        ws = self.hub.workers_view()
        if not ws:
            return view("🖥️ **Workers**\nNo worker has connected yet. Use 📦 **Add worker**.",
                        rows(button("Add worker", "install", "📦", PRIMARY), back()))
        lines = ["🖥️ **Workers**"]
        for w in ws:
            dot = "🟢" if w["online"] else "⚫"
            extra = " · ⏸️ paused" if w["drained"] else ""
            dev = (w["android"] or {}).get("devices", 0)
            lines.append(f"{dot} **{w['worker_id']}** · {_short_os(w.get('os'))} · 🤖 {','.join(w['coding_agents']) or '—'}"
                         f" · 📱 {dev} · ⚙️ {len(w['active_tasks'])}{extra}"
                         + ("" if w["online"] else f" · seen {ago(w['last_seen'])}"))
        btns = [button(w["worker_id"], f"w:{w['worker_id']}", "🟢" if w["online"] else "⚫") for w in ws[:18]]
        return view("\n".join(lines), rows(*btns, button("What can run where", "matrix", "🧩"), back()))

    def matrix(self) -> dict[str, Any]:
        """🧩 which worker can do what: agents, Android, Flutter, tmux, repos."""
        ws = self.hub.workers_view()
        agents = sorted({a for w in ws for a in w["coding_agents"]})
        lines = ["🧩 **What can run where**"]
        for w in ws:
            a = w["android"] or {}
            have = " ".join(f"{'✅' if x in w['coding_agents'] else '▫️'}{x}" for x in agents)
            repos = w["repos"] if isinstance(w["repos"], str) else f"{len(w['repos'])} repos"
            lines.append(f"{'🟢' if w['online'] else '⚫'} **{w['worker_id']}** · {have} · 📱{a.get('devices', 0)}"
                         f"{'/SDK' if a.get('sdk') else ''} · 🐦{'✅' if w['flutter'] else '▫️'} · 🪟{'✅' if w.get('tmux') else '▫️'} · 📁 {repos}")
        repo_map: dict[str, list[str]] = {}
        for w in ws:
            for r in ([] if isinstance(w["repos"], str) else w["repos"]):
                repo_map.setdefault(r, []).append(w["worker_id"])
        if repo_map:
            lines.append("\n📁 **Repos**")
            lines += [f"• **{r}**: {', '.join(v)}" for r, v in sorted(repo_map.items())[:25]]
        return view("\n".join(lines), rows(button("Refresh", "matrix", "🔄"), back("workers")))

    def worker(self, wid: str, note: str = "") -> dict[str, Any]:
        w = next((x for x in self.hub.workers_view() if x["worker_id"] == wid), None)
        if not w:
            return view(f"❓ unknown worker `{wid}`", rows(back("workers")))
        r = w["resources"] or {}
        a = w["android"] or {}
        mem = f"{r.get('mem_cgroup_current_mib', 0) / 1024:.1f}/{r.get('mem_limit_mib', 0) / 1024:.1f} GiB" if r.get("mem_limit_mib") else "?"
        repos = w["repos"] if isinstance(w["repos"], str) else (", ".join(w["repos"][:12]) or "none")
        text = (
            f"{'🟢' if w['online'] else '⚫'} **{wid}**{' · ⏸️ paused (no new tasks)' if w['drained'] else ''}\n"
            f"💻 {w.get('hostname') or '?'} · {_short_os(w.get('os'))}\n"
            f"📊 CPU {r.get('cpu_percent', '?')}% · load {round(float(r.get('load1') or 0), 1)} · 🧠 RAM {mem} · 💾 {r.get('disk_free_gib', '?')} GiB free\n"
            f"🤖 Agents: {', '.join(w['coding_agents']) or 'none'} · 🪟 tmux {'✅' if w.get('tmux') else '❌'}\n"
            f"📱 Android: {'SDK ✅' if a.get('sdk') else 'SDK ❌'} · {a.get('devices', 0)} device(s) · {a.get('avds', 0)} AVD(s) · 🐦 Flutter {'✅' if w['flutter'] else '❌'}\n"
            f"📁 Repos: {repos}\n"
            f"⚙️ Running: {', '.join(f'`{t}`' for t in w['active_tasks']) or 'nothing'}\n"
            f"👀 Last seen {ago(w['last_seen'])}"
        )
        if note:
            text += f"\n\n{note}"
        on = w["online"]
        waker = None if on else self.waker(wid)
        return view(text, rows(
            button(f"Wake (via {waker[0]})", f"wwol:{wid}", "⏰", PRIMARY) if waker else None,
            button("Run here", f"run:{wid}", "🚀", SUCCESS, disabled=not on or w["drained"]),
            button("Repos", f"wrepos:{wid}", "📁", disabled=not on), button("Doctor", f"wdoc:{wid}", "🩺", disabled=not on),
            button("Android", f"wand:{wid}", "📱"),
            button("Resume" if w["drained"] else "Pause", f"{'wresume' if w['drained'] else 'wdrain'}:{wid}",
                   "▶️" if w["drained"] else "⏸️"),
            button("Update", f"wupd:{wid}", "⬆️", disabled=not on), button("Cleanup", f"wclean:{wid}", "🧹", disabled=not on),
            button("Refresh", f"w:{wid}", "🔄"), back("workers"),
        ))

    def waker(self, wid: str) -> tuple[str, str, str] | None:
        """(online worker on the same LAN, MAC to wake, broadcast address) for an offline worker, else None."""
        import ipaddress

        target = ((self.hub.store.worker(wid) or {}).get("caps") or {}).get("lan") or []
        for w in self.hub.workers_view():
            if not w["online"] or w["worker_id"] == wid:
                continue
            for mine in ((self.hub.store.worker(w["worker_id"]) or {}).get("caps") or {}).get("lan") or []:
                try:
                    net = ipaddress.IPv4Network(f"{mine['ip']}/{mine['netmask']}", strict=False)
                except (ValueError, KeyError):
                    continue
                for t in target:
                    try:
                        if ipaddress.IPv4Address(t["ip"]) in net:
                            return w["worker_id"], t["mac"], str(net.broadcast_address)
                    except (ValueError, KeyError):
                        continue
        return None

    def android(self, wid: str) -> dict[str, Any]:
        w = next((x for x in self.hub.workers_view() if x["worker_id"] == wid), None)
        if not w:
            return view(f"❓ unknown worker `{wid}`", rows(back("workers")))
        a = w["android"] or {}
        text = (f"📱 **Android on {wid}**\n"
                f"SDK: {'✅' if a.get('sdk') else '❌ not found'}\n"
                f"🔌 Devices online: **{a.get('devices', 0)}** · 🧪 AVDs: {a.get('avds', 0)}")
        can = bool(w["online"] and a.get("devices"))
        on = bool(w["online"] and a.get("sdk"))
        return view(text + ("" if can else "\n_Screenshot needs a connected device or a running emulator._"),
                    rows(button("Screenshot", f"wshot:{wid}", "📸", PRIMARY, disabled=not can),
                         button("Devices", f"wadb:{wid}", "📋", disabled=not on),
                         button("Wake screens", f"wwake:{wid}", "☀️", disabled=not can),
                         button("Reconnect Wi-Fi", f"wrecon:{wid}", "🔌", disabled=not on), back(f"w:{wid}")))

    def tasks(self, note: str = "") -> dict[str, Any]:
        ts = self.hub.store.visible_tasks(12)
        if not ts:
            return view("📋 **Tasks**\nNo tasks yet." + (f"\n\n{note}" if note else ""), rows(back()))
        lines = ["📋 **Recent tasks**"]
        opts = []
        for t in ts:
            what = (t.get("repo") or (t.get("params") or {}).get("name") or (t.get("params") or {}).get("action") or t["kind"])
            icon = STATUS_ICON.get(t["status"], "•")
            lines.append(f"{icon} `{t['task_id']}` {what} · {t['status']} · {t.get('worker_id') or '—'} · {ago(t['created_at'])}")
            opts.append({"label": f"{t['task_id']} · {what}"[:100], "value": t["task_id"],
                         "description": f"{t['status']} · {ago(t['created_at'])}"[:100], "emoji": {"name": icon}})
        if note:
            lines.append(f"\n{note}")
        n = self.hub.store.clearable_count()
        return view("\n".join(lines), [select("task", "🔎 Open a task…", opts), *rows(
            button(f"Clear failed ({n})", "tclear", "🧹", DANGER) if n else None,
            button("Refresh", "tasks", "🔄"), back())])

    # ---- 🚀 run: repo → agent → prompt (modal) ----------------------------------------------
    def _run_targets(self, wid: str) -> list[dict[str, Any]]:
        ws = [w for w in self.hub.workers_view() if w["online"] and not w["drained"]]
        if wid:
            ws = [w for w in ws if w["worker_id"] == wid]
        return ws

    def run_start(self, wid: str = "", note: str = "") -> dict[str, Any]:
        ws = self._run_targets(wid)
        where = f"on **{wid}**" if wid else "on the least busy worker that has the repo"
        repos: dict[str, list[str]] = {}
        for w in ws:
            for r in (self.hub.store.worker(w["worker_id"]) or {}).get("caps", {}).get("repos") or []:
                repos.setdefault(r, []).append(w["worker_id"])
        if not repos:
            msg = "no worker is online" if not ws else "no repo is available (check `--allow-repo` / `--repos-root`)"
            return view(f"🚀 **New task** {where}\n⚠️ {msg}" + (f"\n\n{note}" if note else ""), rows(back(f"w:{wid}" if wid else "home")))
        opts = [{"label": r[:100], "value": r[:100], "description": ("on " + ", ".join(v))[:100], "emoji": {"name": "📁"}}
                for r, v in sorted(repos.items())]
        text = f"🚀 **New task** {where}\n1️⃣ Pick a repo" + (f"\n\n{note}" if note else "")
        return view(text, [select(f"runrepo:{wid}", "📁 Repo…", opts), *rows(back(f"w:{wid}" if wid else "home"))])

    def run_agent(self, wid: str, repo: str, agent: str = "", note: str = "") -> dict[str, Any]:
        ws = [w for w in self._run_targets(wid)
              if repo in ((self.hub.store.worker(w["worker_id"]) or {}).get("caps", {}).get("repos") or [])]
        agents = sorted({a for w in ws for a in w["coding_agents"]})
        if not agents:
            return self.run_start(wid, f"⚠️ no online worker has `{repo}` with a coding agent")
        agent = agent if agent in agents else ("agy" if "agy" in agents else agents[0])
        opts = [{"label": a, "value": a, "emoji": {"name": "🤖"}, "default": a == agent} for a in agents]
        text = (f"🚀 **New task**\n📁 Repo: **{repo}**\n🤖 Agent: **{agent}**\n"
                f"🖥️ Worker: **{wid or 'auto (least busy)'}**\n2️⃣ Change the agent if you like, then ✏️ write the prompt"
                + (f"\n\n{note}" if note else ""))
        return view(text, [select(f"runagent:{wid}:{repo}", "🤖 Agent…", opts), *rows(
            button("Write prompt", f"runp:{wid}:{repo}:{agent}", "✏️", SUCCESS), back(f"run:{wid}"))])

    @staticmethod
    def run_modal(wid: str, repo: str, agent: str) -> dict[str, Any]:
        return {
            "custom_id": f"{PREFIX}runm:{wid}:{repo}:{agent}"[:100],
            "title": f"🚀 {agent} on {repo}"[:45],
            "components": [
                {"type": 1, "components": [{"type": 4, "custom_id": "prompt", "label": "What should the agent do?", "style": 2,
                                            "min_length": 3, "max_length": 4000, "required": True,
                                            "placeholder": "e.g. Add a dark mode toggle to settings, with a widget test"}]},
                {"type": 1, "components": [{"type": 4, "custom_id": "branch", "label": "Branch (optional)", "style": 1,
                                            "max_length": 100, "required": False,
                                            "placeholder": "empty = its own deckhand/<task> branch"}]},
                {"type": 1, "components": [{"type": 4, "custom_id": "minutes", "label": "Time limit in minutes (optional)", "style": 1,
                                            "max_length": 3, "required": False, "placeholder": "30 (up to 240)"}]},
                {"type": 1, "components": [{"type": 4, "custom_id": "mode", "label": "Mode: auto, edits or ask (optional)", "style": 1,
                                            "max_length": 5, "required": False,
                                            "placeholder": "auto = safe steps run, risky ones ask you here"}]},
            ],
        }

    def run_submit(self, wid: str, repo: str, agent: str, fields: dict[str, str], ch: str) -> dict[str, Any]:
        prompt = (fields.get("prompt") or "").strip()
        params: dict[str, Any] = {"repo": repo, "agent": agent, "prompt": prompt}
        if (fields.get("branch") or "").strip():
            params["branch"] = fields["branch"].strip()
        mode = (fields.get("mode") or "").strip().lower()
        if mode:
            if mode not in ("auto", "edits", "ask"):
                return self.run_agent(wid, repo, agent, "⛔ Mode must be auto, edits or ask.")
            params["mode"] = mode
        mins = (fields.get("minutes") or "").strip()
        if mins:
            if not mins.isdigit() or not 1 <= int(mins) <= 240:
                return self.run_agent(wid, repo, agent, "⛔ Time limit must be a number of minutes from 1 to 240.")
            params["timeout_s"] = int(mins) * 60
        try:
            t = self.hub.submit("agent.run", params, self.principal(), worker_id=wid or None,
                                origin={"via": "discord", "channel_id": ch})
        except (PolicyError, PermissionError, NoWorker, ValueError) as e:
            return self.run_agent(wid, repo, agent, f"⛔ {e}")
        return self.task(t["task_id"], "🚀 Started. Live progress is posted below in the channel.")

    def task(self, tid: str, note: str = "") -> dict[str, Any]:
        from hub.discord import progress_line

        t = self.hub.store.task(tid)
        if not t:
            return view(f"❓ unknown task `{tid}`", rows(back("tasks")))
        p = t.get("params") or {}
        text = progress_line(t)
        if t["kind"] == "agent.run":
            text += f"\n📝 {str(p.get('prompt', ''))[:300]}"
        text += f"\n🕒 created {ago(t['created_at'])}" + (f" · finished {ago(t['finished_at'])}" if t.get("finished_at") else "")
        if note:
            text += f"\n\n{note}"
        live = t["status"] not in TERMINAL
        return view(text, rows(
            button("Log", f"tlog:{tid}", "📜", PRIMARY),
            button("Cancel", f"tcancel:{tid}", "🛑", DANGER) if live else None,
            button("Re-run", f"trerun:{tid}", "🔁", SUCCESS) if (not live and t["kind"] == "agent.run") else None,
            button("Other agent", f"tother:{tid}", "🔀") if (not live and t["kind"] == "agent.run") else None,
            button("Push", f"tpush:{tid}", "📤") if pushable(t) else None,
            button("Unblock", f"tunblock:{tid}", "✅", SUCCESS) if t.get("blocked_reason") else None,
            button("Ask", f"task_ask:{tid}", "💬"), button("Refresh", f"t:{tid}", "🔄"), back("tasks"),
        ))

    def other_agent(self, tid: str) -> dict[str, Any]:
        """🔀 the same prompt again with another coding agent (one an online worker with the repo has)."""
        t = self.hub.store.task(tid)
        if not t:
            return view(f"❓ unknown task `{tid}`", rows(back("tasks")))
        was = (t.get("params") or {}).get("agent")
        agents = sorted({a for w in self._run_targets("")
                         if t.get("repo") in ((self.hub.store.worker(w["worker_id"]) or {}).get("caps", {}).get("repos") or [])
                         for a in w["coding_agents"]} - {was})
        if not agents:
            return self.task(tid, f"⚠️ No other coding agent is online for `{t.get('repo')}`.")
        opts = [{"label": a, "value": a, "emoji": {"name": "🤖"}} for a in agents]
        return view(f"🔀 Run `{tid}` again with another agent (was **{was}**): same repo and prompt.",
                    [select(f"trerunw:{tid}", "🤖 Agent…", opts), *rows(back(f"t:{tid}"))])

    def blocked(self) -> dict[str, Any]:
        b = self.hub.blocked()
        if not b:
            return view("⚠️ **Blocked**\n🎉 Nothing is blocked.", rows(back()))
        lines = ["⚠️ **Needs attention**"]
        opts = []
        for t in b[:15]:
            lines.append(f"• `{t['task_id']}` {t.get('repo') or t['kind']}: {str(t['blocked_reason'])[:160]} ({ago(t['blocked_at'])})")
            opts.append({"label": f"{t['task_id']} · {t.get('repo') or t['kind']}"[:100], "value": t["task_id"],
                         "description": str(t["blocked_reason"])[:100], "emoji": {"name": "⚠️"}})
        return view("\n".join(lines), [select("task", "🔎 Open a task…", opts), *rows(button("Refresh", "blocked", "🔄"), back())])

    # ---- views a coordinator may attach to a reply (`reply(show=[...])`) ------------------
    SHOWABLE = ("task:<task_id>", "worker:<worker_id>", "workers", "tasks", "blocked", "run", "control")

    def showable(self, spec: str) -> dict[str, Any] | None:
        """One of the panel's own views, by name. Unknown names give None: a coordinator can pick
        a view, never define buttons or actions of its own."""
        kind, _, arg = str(spec).strip().partition(":")
        if kind == "task" and arg and self.hub.store.task(arg):
            return self.task(arg)
        if kind == "worker" and arg and self.hub.store.worker(arg):
            return self.worker(arg)
        if not arg:
            return {"workers": self.workers, "tasks": self.tasks, "blocked": self.blocked,
                    "run": self.run_start, "control": self.home}.get(kind, lambda: None)()
        return None

    def hub_view(self, note: str = "") -> dict[str, Any]:
        from hub import selfupdate

        st = self.hub.store
        ws = self.hub.workers_view()
        data = self.hub.cfg.data_dir
        du = shutil.disk_usage(data)
        art = _dir_size(os.path.join(data, "artifacts")) / 2**20
        lat = st.latency_summary(7)
        latl = " · ".join(f"{k.split(':')[0].replace('_s', '')} {v['p50']:.0f}s" for k, v in list(lat.items())[:4]) or "no data yet"
        scheds = st.q("SELECT COUNT(*) AS n FROM schedules WHERE enabled=1")[0]["n"]
        text = (
            "🏠 **Hub**\n"
            f"🏷️ Version: `{selfupdate.version()}` · ⏱️ up {dur(time.time() - self.hub.started_at)}\n"
            f"🖥️ Workers {sum(1 for w in ws if w['online'])}/{len(ws)} · ⚙️ running {len(st.active_tasks())} · ⚠️ blocked {len(self.hub.blocked())}\n"
            f"{coordinator_line(st)} · 📨 inbox {len(st.inbox_waiting())}\n"
            f"🌐 Public /mcp: {'on' if self.hub.cfg.public_mcp else 'off'} · ⏰ schedules {scheds}\n"
            f"💾 Disk {du.free / 2**30:.1f} GiB free ({du.free * 100 // max(du.total, 1)}%) · 📎 artifacts {art:.0f} MiB\n"
            f"📈 p50: {latl}"
        )
        if note:
            text += f"\n\n{note}"
        return view(text, rows(
            button("Check update", "hcheck", "🔍"), button("Update hub", "hupd", "⬆️", PRIMARY),
            button("Clean artifacts", "hclean", "🧹"), button("Setup link", "hsetup", "🛠️"), button("Dashboard", "hui", "📊"),
            button("agent-pool", "pool", "🏊"),
            button("Refresh", "hub", "🔄"), back(),
        ))

    def setup_link(self) -> dict[str, Any]:
        """A one-use setup page link, shown only to the person who clicked (ephemeral). The page is served
        on the tailnet only, so the link is useless outside it; the coordinator has no way to make one."""
        from hub.setup import LINK_TTL_S, make_setup_link

        link = make_setup_link(self.hub.store, self.hub.cfg)
        return {"content": f"🛠️ Hub setup: <{link['url']}>\nOne use, valid {LINK_TTL_S // 60} min, opens only on the tailnet. "
                           "Only you can see this message.", "flags": EPHEMERAL, "allowed_mentions": {"parse": []}}

    def pool(self) -> dict[str, Any]:
        """🏊 agent-pool's read-only web dashboard (Work, Quota), served from the Mac it runs on to your own
        tailnet devices (`scripts/web-tailnet.sh install` in agent-pool). The URL is `discord.agent_pool_url`."""
        url = str((self.hub.cfg.discord or {}).get("agent_pool_url") or "").strip()
        if not url.startswith("https://"):
            return view("🏊 **agent-pool** isn't linked yet. On the Mac that runs it: `scripts/web-tailnet.sh install`, then put "
                        "the URL it prints in hub.json → `discord.agent_pool_url`.", rows(back("hub")))
        base = url.rstrip("/").split("#")[0]
        return view("🏊 **agent-pool** (tailnet only, your Tailscale login; read-only)",
                    rows(link_button("Work", base + "/#work", "🧑‍💻"), link_button("Quota", base + "/#quota", "📊")))

    def ui_link(self) -> dict[str, Any]:
        """📊 a one-use link to the read-only dashboard (tailnet only), shown only to the clicker; it keeps that
        browser signed in for 30 days. Add it to the home screen to use it like an app."""
        from hub.setup import make_ui_link

        link = make_ui_link(self.hub.store, self.hub.cfg)
        return {"content": f"📊 Dashboard: <{link['url']}>\nOne use, valid 10 min, tailnet only; that browser then stays signed in "
                           "for 30 days. On a phone: Share → Add to Home Screen. Only you can see this message.",
                "flags": EPHEMERAL, "allowed_mentions": {"parse": []}}

    def install(self) -> dict[str, Any]:
        from hub import selfupdate

        host = tailnet_name() or self.hub.cfg.bind
        try:
            remote = subprocess.run(["git", "-C", selfupdate.ROOT, "remote", "get-url", "origin"],
                                    capture_output=True, text=True, timeout=5).stdout.strip()
        except Exception:
            remote = ""
        remote = remote or "<agent-deckhand repo url>"
        text = (
            "📦 **Add a worker** (Mac or Linux)\n"
            "1️⃣ Install Tailscale and sign in to the same tailnet\n"
            "2️⃣ Get the code:\n"
            f"```\ngit clone {remote} ~/agent-deckhand && cd ~/agent-deckhand\n```"
            "3️⃣ Install as a service (copies the worker secret from the hub over Tailscale SSH):\n"
            f"```\nscripts/worker-install.sh --hub {host} --worker-id <name> --allow-repo ~/code/<repo>\n```"
            "4️⃣ Come back and press 🖥️ **Workers**\n\n"
            "🔐 The secret is never posted here.\n"
            "⚠️ Personal repos only; never point it at work repos.\n"
            "🛠️ Agents (agy/codex/claude) must be installed and signed in on that machine; 🩺 **Doctor** checks it."
        )
        return view(text, rows(button("Workers", "workers", "🖥️", PRIMARY), back()))

    def confirm(self, what: str, yes: str, no: str) -> dict[str, Any]:
        return view(f"❓ {what}", rows(button("Yes", yes, "✅", DANGER), button("No", no, "❌")))

    # ---- interactions --------------------------------------------------------------------
    def handle_interaction(self, d: dict[str, Any], allowed: set[str]) -> None:
        """Answer one component click (runs in a worker thread; must answer within 3 s)."""
        iid, itok = str(d.get("id")), str(d.get("token"))
        cid = str((d.get("data") or {}).get("custom_id") or "")
        if not cid.startswith(PREFIX):
            return
        user = (d.get("member") or {}).get("user") or d.get("user") or {}
        if str(user.get("id")) not in allowed:
            self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": "⛔ You can't use this panel.", "flags": EPHEMERAL})
            return
        vals = (d.get("data") or {}).get("values") or []
        vals = [str(v) for v in vals]
        fields = {c.get("custom_id"): c.get("value") for row in (d.get("data") or {}).get("components") or []
                        for c in ([row.get("component")] if row.get("component") else row.get("components") or []) if c}
        fields["__by"] = str(user.get("global_name") or user.get("username") or user.get("id") or "")
        action, _, arg = cid[len(PREFIX):].partition(":")
        if action == "task" and vals:
            action, arg = "t", str(vals[0])
        ch = str(d.get("channel_id") or "")
        mid = str((d.get("message") or {}).get("id") or "")
        try:
            self._dispatch(action, arg, iid, itok, ch, mid, vals, fields)
        except Exception as e:  # never leave the click spinning
            try:
                self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": f"⚠️ {str(e)[:300]}", "flags": EPHEMERAL})
            except Exception:
                pass

    def _update(self, iid: str, itok: str, v: dict[str, Any]) -> None:
        self.rest.respond_interaction(iid, itok, UPDATE_MESSAGE, v)

    def _dispatch(self, action: str, arg: str, iid: str, itok: str, ch: str, mid: str,
                  vals: list[str] | None = None, fields: dict[str, Any] | None = None) -> None:
        vals, fields = vals or [], fields or {}
        fast = {
            "home": lambda: self.home(), "workers": lambda: self.workers(), "w": lambda: self.worker(arg),
            "wand": lambda: self.android(arg), "tasks": lambda: self.tasks(), "t": lambda: self.task(arg),
            "blocked": lambda: self.blocked(), "hub": lambda: self.hub_view(), "install": lambda: self.install(),
            "matrix": lambda: self.matrix(), "pool": lambda: self.pool(),
        }
        if action in fast:
            return self._update(iid, itok, fast[action]())
        if action == "run":
            return self._update(iid, itok, self.run_start(arg))
        if action == "runrepo":
            return self._update(iid, itok, self.run_agent(arg, vals[0] if vals else ""))
        if action == "runagent":
            wid, _, repo = arg.partition(":")
            return self._update(iid, itok, self.run_agent(wid, repo, vals[0] if vals else ""))
        if action in ("runp", "runm"):
            wid, _, rest = arg.partition(":")
            repo, _, agent = rest.rpartition(":")
            if action == "runp":
                return self.rest.respond_interaction(iid, itok, MODAL, self.run_modal(wid, repo, agent))
            return self._update(iid, itok, self.run_submit(wid, repo, agent, fields, ch))
        if action == "tclear":
            n = self.hub.store.clearable_count()
            return self._update(iid, itok, self.confirm(f"Clear **{n}** failed/cancelled task(s) from the lists? "
                                                        "History stays for digests; their ⚠️ blocked flag is dropped.",
                                                        "cfm:tclear", "tasks"))
        if action in ("wdrain", "wresume"):
            self.hub.set_drained(arg, action == "wdrain")
            note = "⏸️ Paused: no new tasks go to this worker; running ones continue." if action == "wdrain" else "▶️ Resumed: it takes new tasks again."
            return self._update(iid, itok, self.worker(arg, note))
        if action == "dmute":
            wid, _, dev = arg.partition(":")
            self.hub.store.meta_set(f"devmute:{wid}:{dev}", "1")
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {
                "content": f"🔕 No more messages about `{dev}` on {wid}.", "flags": EPHEMERAL, "allowed_mentions": {"parse": []}})
        if action == "wwol":
            wk = self.waker(arg)
            if not wk:
                return self._update(iid, itok, self.worker(arg, "⚠️ No online worker shares its network."))
            try:
                self.hub.submit("worker.control", {"action": "wol", "mac": wk[1], "broadcast": wk[2]}, self.principal(),
                                worker_id=wk[0], control=True)
            except (NoWorker, PolicyError, PermissionError, ValueError) as e:
                return self._update(iid, itok, self.worker(arg, f"⛔ {e}"))
            return self._update(iid, itok, self.worker(arg, f"⏰ Wake-on-LAN sent from **{wk[0]}**. A sleeping Mac wakes if "
                                                            "\"Wake for network access\" is on (and on Wi-Fi only with a sleep proxy "
                                                            "such as an Apple TV or HomePod); it reconnects within a minute."))
        if action == "amute":
            wid, _, key = arg.partition(":")
            self.hub.store.meta_set(f"amute:{wid}:{key}", str(time.time() + 86400))
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {
                "content": f"🔕 No `{key}` alerts from {wid} for 24 h.", "flags": EPHEMERAL, "allowed_mentions": {"parse": []}})
        if action == "hui":
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, self.ui_link())
        if action == "hsetup":
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, self.setup_link())
        if action == "tlog":
            log = self.hub.task_log(arg, tail=25)["log_tail"]
            body = "\n".join(log)[-1800:] or "(no log lines yet)"
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {
                "content": f"📜 `{arg}` (last {len(log)} lines)\n```\n{body}\n```", "flags": EPHEMERAL, "allowed_mentions": {"parse": []}})
        if action == "tcancel":
            return self._update(iid, itok, self.confirm(f"Cancel task `{arg}`?", f"cfm:tcancel:{arg}", f"t:{arg}"))
        if action == "tunblock":
            self.hub.unblock(arg, "cleared from the control panel")
            return self._update(iid, itok, self.task(arg, "✅ Unblocked."))
        if action == "task_ask":
            return self.rest.respond_interaction(iid, itok, MODAL, {
                "custom_id": f"{PREFIX}task_askm:{arg}", "title": f"💬 Ask about {arg}"[:45],
                "components": [{"type": 1, "components": [{"type": 4, "custom_id": "q", "label": "Your question for the coordinator",
                                                           "style": 2, "min_length": 2, "max_length": 2000, "required": True,
                                                           "placeholder": "e.g. why did it fail? is it safe to push?"}]}]})
        if action == "task_askm":
            from hub.discord import progress_line

            t = self.hub.store.task(arg)
            q = str(fields.get("q") or "").strip()
            if not t or not q:
                return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": "⚠️ unknown task", "flags": EPHEMERAL})
            ref = json.dumps({"from": "hub bot", "text": progress_line(t)[:800], "task_id": arg}, ensure_ascii=False)
            iid2 = self.hub.store.inbox_add("discord", f"About task {arg}: {q}", channel_id=ch, author_name=str(fields.get("__by") or ""),
                                            reply_to=ref)
            return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {
                "content": f"💬 Asked the coordinator about `{arg}` (#{iid2}): {q[:300]}", "allowed_mentions": {"parse": []}})
        if action == "tother":
            return self._update(iid, itok, self.other_agent(arg))
        if action in ("trerun", "trerunw"):
            t = self.hub.store.task(arg)
            p = dict((t or {}).get("params") or {})
            if action == "trerunw" and vals:
                p["agent"] = vals[0]
                p.pop("model", None)  # a model name belongs to the agent it was written for
            p.pop("branch", None) if (p.get("branch") or "").startswith("deckhand/") else None
            try:
                new = self.hub.submit("agent.run", p, self.principal(), origin={"via": "discord", "channel_id": ch})
            except (PolicyError, PermissionError, NoWorker, ValueError) as e:
                return self._update(iid, itok, self.task(arg, f"⛔ {e}"))
            how = f" with **{p.get('agent')}**" if action == "trerunw" else ""
            return self._update(iid, itok, self.task(new["task_id"], f"🔁 Re-run of `{arg}`{how} started."))
        if action == "perm":
            tid, rid, idx = (arg.split(":") + ["", "", ""])[:3]
            try:
                opt = self.hub.answer_permission(tid, int(rid), int(idx), by=str(fields.get("__by") or ""))
            except (ValueError, TypeError) as e:
                return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": f"⚠️ {e}", "flags": EPHEMERAL})
            t = self.hub.store.task(tid) or {"task_id": tid, "kind": ""}
            req = self.hub.pending_permission(tid) or {}
            return self._update(iid, itok, view(f"⏳ **{opt.get('name')}** sent to {t.get('worker_id')} · `{tid}`\n"
                                                f"{str(req.get('title') or '')[:300]}"))
        if action == "tpush":
            t = self.hub.store.task(arg) or {}
            b = (t.get("result") or {}).get("branch", "")
            return self._update(iid, itok, view(
                f"❓ Push branch `{b}` of **{t.get('repo')}** from **{t.get('worker_id')}** to its `origin` remote? "
                "Never force; protected branches are refused. A draft PR needs `gh` signed in on that worker.",
                rows(button("Push", f"cfm:tpush:{arg}", "📤", DANGER), button("Push + draft PR", f"cfm:tpushpr:{arg}", "🔀", DANGER),
                     button("No", f"t:{arg}", "❌"))))
        if action == "wupd":
            return self._update(iid, itok, self.confirm(f"Update and restart worker **{arg}**? Running agents keep going in tmux.",
                                                         f"cfm:wupd:{arg}", f"w:{arg}"))
        if action == "hupd":
            return self._update(iid, itok, self.confirm("Update and restart the **hub**? Workers reconnect on their own.",
                                                        "cfm:hupd", "hub"))
        if action == "hclean":
            n = self.cleanup_artifacts() if self.cleanup_artifacts else 0
            return self._update(iid, itok, self.hub_view(f"🧹 Removed {n} artifact folder(s): older than {self.hub.cfg.artifact_ttl_days} days, "
                                                     f"or the oldest beyond {self.hub.cfg.artifact_total_mb} MiB in all."))
        if action == "cfm":
            what, _, rest = arg.partition(":")
            if what == "tclear":
                n = self.hub.store.clear_failed()
                return self._update(iid, itok, self.tasks(f"🧹 Cleared {n} task(s)."))
            if what == "tcancel":
                self.hub.cancel(rest)
                return self._update(iid, itok, self.task(rest, "🛑 Cancelled."))
            if what == "wupd":
                return self._slow(iid, itok, ch, mid, rest, "update", f"⬆️ Updating **{rest}**…")
            if what == "hupd":
                return self._hub_update(iid, itok, ch, mid)
            if what in ("tpush", "tpushpr"):
                return self._push(iid, itok, ch, mid, rest, pr=what == "tpushpr")
        if action == "hcheck":
            self._update(iid, itok, view("🔍 Checking for a hub update…"))
            return self._bg(lambda: self._hub_check(ch, mid))
        slow = {"wadb": ("adb_devices", "📋 Listing devices on **{}**…"), "wwake": ("adb_wake", "☀️ Waking screens on **{}**…"),
                "wrecon": ("adb_reconnect", "🔌 Reconnecting wireless devices on **{}**…"),
                "wrepos": ("repos", "📁 Reading repos on **{}**…"), "wdoc": ("doctor", "🩺 Checking **{}**…"),
                "wclean": ("cleanup", "🧹 Cleaning up on **{}**…"), "wshot": ("screenshot", "📸 Taking a screenshot on **{}**…")}
        if action in slow:
            what, msg = slow[action]
            return self._slow(iid, itok, ch, mid, arg, what, msg.format(arg))
        self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": f"❓ unknown action `{action}`", "flags": EPHEMERAL})

    # ---- slow actions: show ⏳, ask the worker, edit the message ---------------------------
    def _bg(self, fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _edit(self, ch: str, mid: str, v: dict[str, Any]) -> None:
        if ch and mid:
            self.rest.edit_raw_payload(ch, mid, v)

    def _slow(self, iid: str, itok: str, ch: str, mid: str, wid: str, what: str, msg: str) -> None:
        key = f"{wid}:{what}"
        with self._busy_lock:
            if key in self._busy:
                return self.rest.respond_interaction(iid, itok, CHANNEL_MESSAGE, {"content": "⏳ Already running…", "flags": EPHEMERAL})
            self._busy.add(key)
        try:
            if what == "screenshot":
                t = self.hub.submit("tool.call", {"name": "android_screenshot", "arguments": {}}, self.principal(),
                                    worker_id=wid, origin={"via": "discord", "channel_id": ch})
            else:
                t = self.hub.submit("worker.control", {"action": what}, self.principal(), worker_id=wid, control=True)
        except (NoWorker, PolicyError, PermissionError, ValueError) as e:
            with self._busy_lock:
                self._busy.discard(key)
            return self._update(iid, itok, self.worker(wid, f"⛔ {e}"))
        self._update(iid, itok, view(f"{msg}\n⏳ task `{t['task_id']}`", rows(back(f"w:{wid}"))))
        self._bg(lambda: self._finish(ch, mid, wid, what, t["task_id"], key))

    def _wait(self, tid: str, timeout: float) -> dict[str, Any] | None:
        end = time.time() + timeout
        while time.time() < end:
            t = self.hub.store.task(tid)
            if t and t["status"] in TERMINAL:
                return t
            time.sleep(1)
        return None

    def _push(self, iid: str, itok: str, ch: str, mid: str, tid: str, pr: bool = False) -> None:
        t = self.hub.store.task(tid) or {}
        if not t or not pushable(t):
            return self._update(iid, itok, self.task(tid, "⛔ Nothing to push for this task."))
        params: dict[str, Any] = {"action": "push", "repo": t["repo"], "branch": t["result"]["branch"]}
        if pr:
            prompt = str((t.get("params") or {}).get("prompt") or "").strip()
            params.update(pr=True, title=prompt.split("\n")[0][:100] or t["result"]["branch"],
                          body=(str(t["result"].get("report") or "").strip() or prompt)[:5000]
                          + f"\n\n---\nTask `{tid}` · {(t.get('params') or {}).get('agent')} on {t.get('worker_id')} · opened by deckhand")
        try:
            pt = self.hub.submit("worker.control", params, self.principal(), worker_id=t["worker_id"], control=True)
        except (NoWorker, PolicyError, PermissionError, ValueError) as e:
            return self._update(iid, itok, self.task(tid, f"⛔ {e}"))
        self._update(iid, itok, self.task(tid, f"📤 Pushing `{params['branch']}`… ⏳ `{pt['task_id']}`"))

        def go():
            done = self._wait(pt["task_id"], SLOW_TIMEOUT_S["push"])
            res = (done or {}).get("result") or {}
            if not done:
                note = f"⏳ push `{pt['task_id']}` is still running; press 🔄 later."
            elif res.get("pushed"):
                note = f"📤 Pushed `{res['branch']}` to `{res.get('remote', 'origin')}`"
                if res.get("pr_url"):
                    note += f"\n🔀 Draft PR: {res['pr_url']}"
                elif res.get("url"):
                    note += f"\n🔗 Open a PR/MR: {res['url']}" + (f"\n⚠️ PR not opened: {str(res['pr_error'])[:300]}" if res.get("pr_error") else "")
            else:
                note = f"❌ Push failed: {str(res.get('error') or done['status'])[:600]}"
            self._edit(ch, mid, self.task(tid, note))
        self._bg(go)

    def _finish(self, ch: str, mid: str, wid: str, what: str, tid: str, key: str) -> None:
        try:
            t = self._wait(tid, SLOW_TIMEOUT_S.get(what, 90))
            if not t:
                return self._edit(ch, mid, self.worker(wid, f"⏳ `{tid}` is still running; press 🔄 later."))
            res = t.get("result") or {}
            if t["status"] != "succeeded" and not res.get("updated"):
                err = res.get("error") or (res.get("content") or [{}])[0].get("text") or t["status"]
                return self._edit(ch, mid, self.worker(wid, f"❌ {what} failed: {str(err)[:400]}"))
            self._edit(ch, mid, self.render_result(wid, what, res))
        except Exception as e:
            self._edit(ch, mid, self.worker(wid, f"⚠️ {str(e)[:300]}"))
        finally:
            with self._busy_lock:
                self._busy.discard(key)

    def render_result(self, wid: str, what: str, res: dict[str, Any]) -> dict[str, Any]:
        if what == "doctor":
            icon = {True: "✅", False: "❌", None: "➖"}
            lines = [f"🩺 **Doctor · {wid}** {'✅ all good' if res.get('ok') else '⚠️ needs attention'}"]
            lines += [f"{icon[c['ok']]} **{c['name']}** {c['detail']}" for c in res.get("checks") or []]
            return view("\n".join(lines), rows(button("Again", f"wdoc:{wid}", "🔄"), back(f"w:{wid}")))
        if what == "repos":
            lines = [f"📁 **Repos · {wid}**"]
            for r in res.get("repos") or []:
                if r.get("error") or r.get("git") is False:
                    lines.append(f"❔ **{r['name']}** {r.get('error') or 'not a git repo'}")
                    continue
                sync = " ".join(x for x in (f"⬆️{r['ahead']}" if r.get("ahead") not in ("", "0") else "",
                                            f"⬇️{r['behind']}" if r.get("behind") not in ("", "0") else "") if x)
                changed = f" · {r['dirty']} changed" if r["dirty"] else ""
                lines.append(f"{'✏️' if r['dirty'] else '🧼'} **{r['name']}** 🌿 `{r['branch']}`{changed}"
                             f"{(' · ' + sync) if sync else ''}\n   └ {r['last']}"
                             + (f"\n   └ 🤖 {', '.join(r['deckhand_branches'])}" if r.get("deckhand_branches") else ""))
            if len(lines) == 1:
                lines.append("No allowed repo found on this worker.")
            return view("\n".join(lines), rows(button("Again", f"wrepos:{wid}", "🔄"), back(f"w:{wid}")))
        if what == "cleanup":
            return self.worker(wid, f"🧹 Closed {res.get('tmux_closed', 0)} finished tmux session(s), "
                                    f"deleted {res.get('files_deleted', 0)} old file(s), freed {res.get('freed_mib', 0)} MiB.")
        if what == "update":
            if not res.get("updated"):
                return self.worker(wid, f"✅ Already up to date ({res.get('version', '?')}).")
            commits = "\n".join(res.get("commits", [])[:10])
            tail = "🔄 Restarting; it reconnects in a few seconds." if res.get("restart") else \
                "⚠️ Not running as a service: restart `deckhand connect` yourself."
            return self.worker(wid, f"⬆️ Updated {res['old']} → {res['new']}\n```\n{commits}\n```{tail}")
        if what == "screenshot":
            return self.android(wid)
        if what.startswith("adb_"):
            icon = {"device": "🟢", "offline": "⚫", "unauthorized": "🔐"}
            lines = [f"📱 **Devices · {wid}**"]
            lines += [f"{icon.get(d['state'], '•')} `{d['id']}`{(' · ' + d['model']) if d.get('model') else ''} · {d['state']}"
                      f"{' · 📶 wireless' if d.get('wireless') else ''}" for d in res.get("devices") or []] or ["No device connected."]
            if res.get("avds"):
                lines.append(f"🧪 AVDs: {', '.join(res['avds'][:10])}")
            if res.get("done"):
                lines.append(("☀️ Woke: " if what == "adb_wake" else "🔌 ") + "; ".join(res["done"])[:600])
            return view("\n".join(lines), rows(button("Again", f"wadb:{wid}", "🔄"), back(f"wand:{wid}")))
        return self.worker(wid)

    # ---- hub update ------------------------------------------------------------------------
    def _hub_check(self, ch: str, mid: str) -> None:
        from hub import selfupdate

        try:
            c = selfupdate.check()
            if not c["pending"]:
                note = f"✅ Up to date (`{c['version']}`)."
            else:
                note = f"⬆️ {len(c['pending'])} new commit(s):\n```\n" + "\n".join(c["pending"][:10]) + "\n```Press ⬆️ **Update hub**."
        except Exception as e:
            note = f"⚠️ {str(e)[:300]}"
        self._edit(ch, mid, self.hub_view(note))

    def _hub_update(self, iid: str, itok: str, ch: str, mid: str) -> None:
        from hub import selfupdate

        self._update(iid, itok, view("⬆️ Updating the hub…"))

        def go():
            try:
                r = selfupdate.apply()
            except Exception as e:
                r = {"error": str(e)}
            if r.get("error"):
                return self._edit(ch, mid, self.hub_view(f"⛔ Update failed: {r['error'][:400]}"))
            if not r.get("updated"):
                return self._edit(ch, mid, self.hub_view(f"✅ Already up to date (`{r.get('version')}`)."))
            commits = "\n".join(r["commits"][:10])
            if not selfupdate.supervised():
                return self._edit(ch, mid, self.hub_view(f"⬆️ Updated {r['old']} → {r['new']}\n```\n{commits}\n```"
                                                         "⚠️ Not running as a service: restart the hub yourself."))
            self.hub.store.meta_set("restart_notice", json.dumps({"channel_id": ch, "message_id": mid, "version": r["version"]}))
            self._edit(ch, mid, view(f"⬆️ Updated {r['old']} → {r['new']}\n```\n{commits}\n```🔄 Restarting…"))
            time.sleep(1)
            self.restart()

        self._bg(go)


# ---- alerts --------------------------------------------------------------------------------------
class AlertWatch:
    """Posts by itself: worker offline > 30 min (one message, edited when it is back), low disk, new hub version."""

    def __init__(self, hub: HubState, post: Callable[[str, list[dict[str, Any]] | None], Any],
                 offline_after_s: int = 1800, update_every_s: int = 6 * 3600, off: list[str] | None = None,
                 repeat_after_s: int = 600, edit: Callable[[str, str, list[dict[str, Any]] | None], Any] | None = None,
                 quiet: str = ""):
        self.hub = hub
        self._post = post
        self.edit = edit
        self.quiet = quiet  # "23:00-07:00" in the hub's timezone: alerts wait and come as one message after
        self.off = set(off or [])
        self.repeat_after_s = repeat_after_s
        self.offline_after_s = offline_after_s
        self.update_every_s = update_every_s

    # ---- quiet hours: posts wait, edits go through (they don't notify) -----------------------
    def in_quiet(self, now: float | None = None) -> bool:
        if not self.quiet or "-" not in self.quiet:
            return False
        try:
            from datetime import datetime
            from zoneinfo import ZoneInfo

            t = datetime.fromtimestamp(now or time.time(), ZoneInfo(self.hub.cfg.timezone or "UTC"))
            a, b = (int(x.split(":")[0]) * 60 + int((x.split(":") + ["0"])[1]) for x in self.quiet.split("-", 1))
        except Exception:
            return False
        m = t.hour * 60 + t.minute
        return a <= m < b if a <= b else (m >= a or m < b)

    def post(self, text: str, comps: list[dict[str, Any]] | None = None) -> Any:
        if self.in_quiet():
            st = self.hub.store
            try:
                q = json.loads(st.meta_get("quietq", "") or "[]")
            except ValueError:
                q = []
            st.meta_set("quietq", json.dumps((q + [f"{time.strftime('%H:%M')} {text.splitlines()[0][:200]}"])[-30:]))
            return {}
        return self._post(text, comps)

    def _quiet_flush(self) -> None:
        st = self.hub.store
        if self.in_quiet() or not st.meta_get("quietq", ""):
            return
        try:
            q = json.loads(st.meta_get("quietq", "") or "[]")
        except ValueError:
            q = []
        st.meta_set("quietq", "")
        if q:
            self._post("🌙 **During quiet hours**\n" + "\n".join(f"• {x}" for x in q), rows(button("Control panel", "home", "🎛️")))

    def worker_alert(self, wid: str, a: dict[str, Any]) -> bool:
        """An alert a worker sent (or the hub derived from its capabilities). Returns True when posted."""
        key = str(a.get("key") or "other")
        if key.split(":")[0] in self.off:
            return False
        if float(self.hub.store.meta_get(f"amute:{wid}:{key.split(':')[0]}", "0") or 0) > time.time():
            return False
        if key == "sleep" and not any(t["worker_id"] == wid for t in self.hub.store.active_tasks()):
            return False  # a laptop sleeping is normal; it only matters when it slept through a task
        if key == "android":
            return self._device(wid, a)
        msg = str(a.get("message") or "")
        st = self.hub.store
        mk = f"alertmsg:{wid}:{key}"
        prev = st.meta_get(mk, "") or ""
        last_msg, _, last_ts = prev.rpartition("|")
        if last_msg == msg and time.time() - float(last_ts or 0) < self.repeat_after_s:
            return False  # same thing again too soon
        st.meta_set(mk, f"{msg}|{time.time()}")
        text = f"{'⚠️' if a.get('level') == 'warn' else 'ℹ️'} **{wid}** · {msg}"[:1990]
        comps = rows(button("Worker", f"w:{wid}", "🖥️", PRIMARY), button("Control panel", "home", "🎛️"),
                     button("Mute 24 h", f"amute:{wid}:{key.split(':')[0]}", "🔕"))
        if key == "version" and self.edit:  # "updating it automatically" → the same message says it's done
            try:
                um = json.loads(st.meta_get(f"upmsg:{wid}", "") or "{}")
            except ValueError:
                um = {}
            st.meta_set(f"upmsg:{wid}", "")
            if um.get("mid") and time.time() - float(um.get("at") or 0) < 3600:
                try:
                    self.edit(um["mid"], text, comps)
                    return True
                except Exception:
                    pass
        if key not in ("update", "version") and self._worker_msg(wid, text, comps):
            return True
        r = self.post(text, comps)
        mid = str((r or {}).get("id") or "") if isinstance(r, dict) else ""
        if key == "update":
            st.meta_set(f"upmsg:{wid}", json.dumps({"mid": mid, "at": time.time()}))
        elif mid:
            st.meta_set(f"wmsg:{wid}", json.dumps({"mid": mid, "at": time.time(), "lines": [text]}))
        return True

    WORKER_MSG_S, WORKER_MSG_LINES = 6 * 3600, 8

    def _worker_msg(self, wid: str, text: str, comps: list[dict[str, Any]]) -> bool:
        """One status message per worker: a new alert within WORKER_MSG_S is added to it (edited) instead of
        posted on its own. Returns False when there is none to add to."""
        st = self.hub.store
        try:
            w = json.loads(st.meta_get(f"wmsg:{wid}", "") or "{}")
        except ValueError:
            w = {}
        if not self.edit or not w.get("mid") or time.time() - float(w.get("at") or 0) > self.WORKER_MSG_S:
            return False
        line = f"{text} · {time.strftime('%H:%M')}"
        w["lines"] = (list(w.get("lines") or []) + [line])[-self.WORKER_MSG_LINES:]
        try:
            self.edit(w["mid"], "\n".join(w["lines"])[-1990:], comps)
        except Exception:
            return False
        st.meta_set(f"wmsg:{wid}", json.dumps(w))
        return True

    # ---- Android devices: one message per (worker, device), edited in place ------------------
    DEVICE_OFF_AFTER_S, FLAP_WINDOW_S = 300, 7200

    def _device(self, wid: str, a: dict[str, Any]) -> bool:
        """A device connecting or disconnecting. A disconnect is only reported after DEVICE_OFF_AFTER_S, so a
        flapping wireless adb link edits one message ("reconnected, dropped 6× in 2 h") instead of posting each time."""
        import re as _re

        dev = str(a.get("device") or "")
        if not dev:
            m = _re.search(r"`([^`]+)`", str(a.get("message") or ""))
            dev = m.group(1) if m else ""
        on = a.get("state") == "on" if a.get("state") else "disconnected" not in str(a.get("message") or "")
        if not dev:
            return False
        st, now = self.hub.store, time.time()
        k = f"dev:{wid}:{dev}"
        try:
            d = json.loads(st.meta_get(k, "") or "{}")
        except ValueError:
            d = {}
        d["flaps"] = [t for t in d.get("flaps") or [] if now - t < self.FLAP_WINDOW_S]
        if not on:
            if d.get("state") != "off" and not d.get("pending_off"):
                d["pending_off"] = now  # reported by tick() if it stays away
            st.meta_set(k, json.dumps(d))
            return False
        was_pending, was_off = d.pop("pending_off", None), d.get("state") == "off"
        if was_pending:
            d["flaps"].append(now)
        d["state"] = "on"
        if was_off:
            d["since"] = now
        d.setdefault("since", now)
        st.meta_set(k, json.dumps(d))
        if was_pending and d.get("mid"):
            return self._device_show(wid, dev, d, post=False)  # a short drop: refresh the message quietly
        return self._device_show(wid, dev, d, post=not d.get("mid") or was_off)

    def _device_show(self, wid: str, dev: str, d: dict[str, Any], post: bool) -> bool:
        st = self.hub.store
        if st.meta_get(f"devmute:{wid}:{dev}", ""):
            return False
        at = time.strftime("%H:%M", time.localtime(float(d.get("since") or time.time())))
        flaps = len(d.get("flaps") or [])
        if d.get("state") == "off":
            text = f"📴 **{wid}** · Android `{dev}` disconnected since {at}"
        else:
            text = f"📱 **{wid}** · Android `{dev}` connected since {at}"
        if flaps:
            text += f" · dropped {flaps}× in the last {self.FLAP_WINDOW_S // 3600} h (wireless adb? keep the phone awake)"
        comps = rows(button("Worker", f"w:{wid}", "🖥️", PRIMARY), button("Mute this device", f"dmute:{wid}:{dev}", "🔕"))
        if d.get("mid") and self.edit and not post:
            try:
                self.edit(d["mid"], text, comps)
                return True
            except Exception:
                pass
        r = self.post(text, comps)
        mid = str((r or {}).get("id") or "") if isinstance(r, dict) else ""
        if mid:
            if d.get("mid") and d["mid"] != mid and self.edit:
                try:  # the older message is superseded: leave a one-line pointer instead of stale state
                    self.edit(d["mid"], f"📱 **{wid}** · Android `{dev}`: newer status below.", [])
                except Exception:
                    pass
            d["mid"] = mid
            st.meta_set(f"dev:{wid}:{dev}", json.dumps(d))
        return True

    def _devices_tick(self, now: float) -> None:
        st = self.hub.store
        for row in st.q("SELECT key, value FROM meta WHERE key LIKE 'dev:%'"):
            try:
                d = json.loads(row["value"] or "{}")
            except ValueError:
                continue
            if d.get("pending_off") and now - float(d["pending_off"]) >= self.DEVICE_OFF_AFTER_S:
                _, wid, dev = row["key"].split(":", 2)
                d["since"], d["state"] = d.pop("pending_off"), "off"
                st.meta_set(row["key"], json.dumps(d))
                self._device_show(wid, dev, d, post=False)

    # ---- coordinator: spend and silence ----------------------------------------------------
    COORD_DOWN_AFTER_S = 600

    def _budget_tick(self) -> list[str]:
        b = budget(self.hub.store)
        out = []
        period = f"{b.get('period', 'month')}:{time.strftime('%Y-%m')}"
        if b.get("limit_usd") and b.get("spent_usd") is not None:
            share = float(b["spent_usd"]) / max(float(b["limit_usd"]), 0.01)
            for mark in (1.0, 0.8):
                if share >= mark:
                    if self._once(f"budget{int(mark * 100)}", period):
                        out.append(f"💸 The coordinator has used **{share * 100:.0f}%** of its budget: ${b['spent_usd']:.2f} of "
                                   f"${b['limit_usd']:.2f} ({b.get('period', 'month')})."
                                   + (" It will stop answering when the cap is hit; direct commands keep working." if mark < 1 else
                                      " It is at the cap: messages wait until you raise it or the period resets."))
                    break
        if b.get("credits_left_usd") is not None and float(b["credits_left_usd"]) < 1 and self._once("credits_low", time.strftime("%Y-%m-%d")):
            out.append(f"💸 Coordinator credits are almost gone: ${float(b['credits_left_usd']):.2f} left.")
        return out

    def _coordinator_tick(self, now: float) -> None:
        """One message when the coordinator stops checking in while a message waits for it; edited when it is back."""
        st = self.hub.store
        last = float(st.meta_get("coordinator_last_poll", "0") or 0)
        try:
            down = json.loads(st.meta_get("coorddown", "") or "{}")
        except ValueError:
            down = {}
        if down and last and now - last < 120:
            st.meta_set("coorddown", "")
            text = (f"🧭 The coordinator is back at {time.strftime('%H:%M', time.localtime(last))} after "
                    f"{_dur_s(last - float(down.get('since') or last))}.")
            if down.get("mid") and self.edit:
                try:
                    return self.edit(down["mid"], text, [])
                except Exception:
                    pass
            self.post(text, None)
            return
        if down or not last or now - last < self.COORD_DOWN_AFTER_S:
            return
        waiting = [r for r in st.inbox_waiting() if r["source"] == "discord" and now - r["created_at"] > self.COORD_DOWN_AFTER_S]
        if not waiting:
            return
        since = time.strftime("%H:%M", time.localtime(last))
        r = self.post(f"🧭 The coordinator hasn't checked in since {since}; {len(waiting)} message(s) wait for it. "
                      "Direct commands still work: `@bot run <repo> <prompt>`, `status`, `control`. Check its machine "
                      "(service, network, budget).", rows(button("Control panel", "home", "🎛️", PRIMARY)))
        mid = str((r or {}).get("id") or "") if isinstance(r, dict) else ""
        st.meta_set("coorddown", json.dumps({"mid": mid, "since": last}))

    def _once(self, key: str, value: str) -> bool:
        """True the first time `key` takes `value` (remembered across restarts)."""
        st = self.hub.store
        if st.meta_get(f"alert:{key}", "") == value:
            return False
        st.meta_set(f"alert:{key}", value)
        return True

    def tick(self, now: float | None = None) -> list[str]:
        now = now or time.time()
        sent = []
        st = self.hub.store
        for w in self.hub.workers_view():
            wid = w["worker_id"]
            off_key = f"offline:{wid}"
            if "offline" in self.off:
                pass
            elif not w["online"] and w["last_seen"] and now - float(w["last_seen"]) > self.offline_after_s:
                if self._once(off_key, str(int(float(w["last_seen"])))):
                    since = time.strftime("%H:%M", time.localtime(float(w["last_seen"])))
                    r = self.post(f"⚫ **{wid}** is offline since {since} ({ago(w['last_seen'])}). Tasks for it wait or go "
                                  "to another worker.", rows(button("Control panel", "home", "🎛️", PRIMARY)))
                    mid = str((r or {}).get("id") or "") if isinstance(r, dict) else ""
                    st.meta_set(f"offmsg:{wid}", json.dumps({"mid": mid, "since": float(w["last_seen"])}))
                    sent.append(f"offline {wid}")
            elif w["online"] and st.meta_get(f"alert:{off_key}", ""):
                st.meta_set(f"alert:{off_key}", "")
                try:
                    om = json.loads(st.meta_get(f"offmsg:{wid}", "") or "{}")
                except ValueError:
                    om = {}
                st.meta_set(f"offmsg:{wid}", "")
                gone = _dur_s(now - float(om.get("since") or now))
                text = f"🟢 **{wid}** was offline for {gone}; back online at {time.strftime('%H:%M', time.localtime(now))}."
                done = False
                if om.get("mid") and self.edit:
                    try:
                        self.edit(om["mid"], text, rows(button("Control panel", "home", "🎛️")))
                        done = True
                    except Exception:
                        done = False
                if not done:
                    self.post(text, rows(button("Control panel", "home", "🎛️", PRIMARY)))
                sent.append(f"online {wid}")
            free = (w["resources"] or {}).get("disk_free_gib")
            if "disk" not in self.off and w["online"] and free is not None and float(free) < 5 and self._once(f"wdisk:{wid}", time.strftime("%Y-%m-%d")):
                sent.append(f"💾 **{wid}** is low on disk: {free} GiB free. Try 🧹 **Cleanup** in the panel.")
        du = shutil.disk_usage(self.hub.cfg.data_dir)
        if "disk" not in self.off and (du.free < 2 * 2**30 or du.free / max(du.total, 1) < 0.1) and self._once("hubdisk", time.strftime("%Y-%m-%d")):
            sent.append(f"💾 The hub is low on disk: {du.free / 2**30:.1f} GiB free. Try 🧹 **Clean artifacts**.")
        if "android" not in self.off:
            self._devices_tick(now)
        if "budget" not in self.off:
            sent += self._budget_tick()
        if "coordinator" not in self.off:
            self._coordinator_tick(now)
        self._quiet_flush()
        last = float(st.meta_get("alert:update_checked", "0") or 0)
        if "update" not in self.off and now - last > self.update_every_s:
            st.meta_set("alert:update_checked", str(now))
            try:
                from hub import selfupdate

                c = selfupdate.check()
                if c["pending"] and self._once("update", c["upstream"]):
                    sent.append(f"⬆️ Hub update available: {len(c['pending'])} new commit(s). Open 🏠 **Hub** → ⬆️ **Update hub**.")
            except Exception:
                pass
        for text in sent:
            if text.startswith(("offline ", "online ")):
                continue  # already posted (or edited) above
            self.post(text, rows(button("Control panel", "home", "🎛️", PRIMARY)))
        return sent
