"""Setup page backend: one-time links, join codes for new workers, coordinator tokens.

Everything here is served on the private (tailnet) listener only, never on the Funnel one.

* `deckhand hub setup-link` prints a link with a one-time code (10 min). Opening it trades the
  code for a session cookie (1 h). Every setup call needs that cookie plus a custom header, so
  another site cannot drive it from your browser.
* "Add a worker" makes a join code (one use, 15 min). `deckhand join <hub> <code>` on the new
  machine trades it for that worker's own key and installs the service. No scp, no shared secret.
* Coordinator tokens are written to the hub config, shown once, and can be revoked.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import subprocess
from typing import Any, Callable

from hub import brief
from hub.config import HubConfig, repo_matches

LINK_TTL_S = 600
SESSION_TTL_S = 3600
JOIN_TTL_S = 900
COOKIE = "dh_setup"
UI_COOKIE, UI_SESSION_TTL_S = "dh_ui", 30 * 86400  # the read-only dashboard (/ui, /api/state…) stays open a month
CSRF_HEADER = "X-Deckhand"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
POLL_SCRIPT = os.path.join(ROOT, "scripts", "coordinator-poll.py")
_WID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._/:@-]{1,200}$")
# Add Reactions, View Channel, Send Messages, Embed Links, Attach Files, Read Message History, Create Public Threads,
# Send Messages in Threads, Pin Messages: all the hub bot uses.
DISCORD_PERMISSIONS = 64 | 1024 | 2048 | 16384 | 32768 | 65536 | (1 << 35) | (1 << 38) | (1 << 51)


class SetupError(ValueError):
    pass


def sha(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def _git(*args: str) -> str:
    try:
        return subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return ""


def tailscale_dns_name() -> str:
    """This machine's MagicDNS name (e.g. deckhand-hub.tail1234.ts.net), or ''."""
    try:
        out = subprocess.run(["tailscale", "status", "--json", "--peers=false"], capture_output=True, text=True, timeout=5).stdout
        return str((json.loads(out).get("Self") or {}).get("DNSName") or "").rstrip(".")
    except Exception:
        return ""


def make_setup_link(store, cfg: HubConfig, host: str = "") -> dict[str, Any]:
    code = "dhs_" + secrets.token_urlsafe(24)
    exp = store.onetime_add(sha(code), "setup_link", LINK_TTL_S)
    host = host or tailscale_dns_name().split(".")[0] or cfg.bind
    return {"url": f"http://{host}:{cfg.api_port}/setup?t={code}", "expires_at": exp}


def make_ui_link(store, cfg: HubConfig, host: str = "") -> dict[str, Any]:
    """A one-use link that opens the read-only dashboard on this device for UI_SESSION_TTL_S."""
    code = "dhu_" + secrets.token_urlsafe(24)
    exp = store.onetime_add(sha(code), "ui_link", LINK_TTL_S)
    host = host or tailscale_dns_name().split(".")[0] or cfg.bind
    return {"url": f"http://{host}:{cfg.api_port}/ui?t={code}", "expires_at": exp}


def _cookie(header: str, name: str) -> str:
    for part in (header or "").split(";"):
        k, _, v = part.strip().partition("=")
        if k == name and v:
            return v
    return ""


class Setup:
    def __init__(self, hub, config_path: str = "", restart: Callable[[], None] | None = None):
        self.hub = hub
        self.config_path = config_path
        self.restart = restart
        self._dns: str | None = None

    @property
    def cfg(self) -> HubConfig:
        return self.hub.cfg

    @property
    def store(self):
        return self.hub.store

    # ---- sessions ----------------------------------------------------------------------------
    def open_session(self, link_code: str) -> str | None:
        if not link_code or self.store.onetime_use(sha(link_code), "setup_link") is None:
            return None
        sess = secrets.token_urlsafe(32)
        self.store.onetime_add(sha(sess), "setup_session", SESSION_TTL_S)
        return sess

    def session_ok(self, cookie_header: str) -> bool:
        for part in (cookie_header or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE and v and self.store.onetime_valid(sha(v), "setup_session") is not None:
                return True
        return False

    def open_ui_session(self, link_code: str) -> str | None:
        if not link_code or self.store.onetime_use(sha(link_code), "ui_link") is None:
            return None
        sess = secrets.token_urlsafe(32)
        self.store.onetime_add(sha(sess), "ui_session", UI_SESSION_TTL_S)
        return sess

    def ui_ok(self, cookie_header: str) -> bool:
        """The dashboard and its /api: a dashboard session, or a setup session (setup can do more)."""
        v = _cookie(cookie_header, UI_COOKIE)
        return bool(v and self.store.onetime_valid(sha(v), "ui_session") is not None) or self.session_ok(cookie_header)

    # ---- state -------------------------------------------------------------------------------
    def dns_name(self) -> str:
        if self._dns is None:
            self._dns = tailscale_dns_name()
        return self._dns

    def mcp_url(self) -> str:
        if self.cfg.public_base_url:
            return self.cfg.public_base_url.rstrip("/") + "/mcp"
        if self.cfg.public_mcp and self.dns_name():
            return f"https://{self.dns_name()}/mcp"
        return f"http://{self.cfg.bind}:{self.cfg.api_port}/mcp"

    def known_repos(self) -> list[str]:
        seen: list[str] = []
        for w in self.hub.state.workers_view():
            if isinstance(w.get("repos"), list):
                for r in w["repos"]:
                    name = r.get("name") if isinstance(r, dict) else str(r)
                    if name and name not in seen:
                        seen.append(name)
        return sorted(seen, key=str.lower)

    def sensitive(self, repo: str) -> bool:
        return any(repo_matches(repo, s) for s in self.cfg.sensitive_repos)

    def state(self) -> dict[str, Any]:
        if self.config_path:
            self.cfg.reload_tokens(self.config_path)
        workers = []
        for w in self.hub.state.workers_view():
            k = self.store.worker_key(w["worker_id"])
            auth = "revoked" if k and k.get("revoked_at") else ("own key" if k else "shared secret")
            workers.append({"worker_id": w["worker_id"], "online": w["online"], "last_seen": w["last_seen"],
                            "hostname": w.get("hostname"), "version": w.get("worker_version"), "auth": auth,
                            "repos": w.get("repos")})
        return {
            "hub": {
                "version": self.hub.state.version, "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
                "profile": self.cfg.profile, "bind": self.cfg.bind, "dns_name": self.dns_name(),
                "mcp_url": self.mcp_url(), "public_mcp": self.cfg.public_mcp,
                "discord": bool((self.cfg.discord or {}).get("enabled")),
                "allow_shared_secret": self.cfg.allow_shared_secret,
            },
            "workers": workers,
            "tokens": [{"name": t.get("name"), "repos": t.get("repos") or ["*"], "allow_sensitive": bool(t.get("allow_sensitive"))}
                       for t in self.cfg.tokens],
            "repos": [{"name": r, "sensitive": self.sensitive(r)} for r in self.known_repos()],
            "sensitive": list(self.cfg.sensitive_repos),
            "discord": self.discord_state(),
        }

    # ---- workers -----------------------------------------------------------------------------
    def new_join(self, body: dict[str, Any], host: str) -> dict[str, Any]:
        wid = str(body.get("worker_id") or "").strip().lower()
        if not _WID_RE.match(wid):
            raise SetupError("worker id: lowercase letters, digits and '-', up to 40 characters")
        allow = [r.strip() for r in body.get("allow") or [] if str(r).strip()]
        root = str(body.get("root") or "").strip()
        if not allow and not root:
            raise SetupError("give the repos this worker may use, or a folder of repos")
        for r in allow:
            if not _REPO_RE.match(r):
                raise SetupError(f"bad repo name: {r}")
        if root and (not re.match(r"^[~/][A-Za-z0-9._/ -]{0,200}$", root) or ".." in root.split("/")):
            raise SetupError("folder: an absolute path or one starting with ~/")
        code = "dhj_" + secrets.token_urlsafe(24)
        exp = self.store.onetime_add(sha(code), "join", JOIN_TTL_S, {"worker_id": wid, "allow": allow, "root": root})
        hub_host = (host or "").split(":")[0] or self.dns_name().split(".")[0] or self.cfg.bind
        api = f"http://{hub_host}:{self.cfg.api_port}"
        origin, branch = _git("remote", "get-url", "origin"), _git("rev-parse", "--abbrev-ref", "HEAD") or "main"
        m = re.match(r"^(?:git@|ssh://git@)github\.com[:/](.+?)(?:\.git)?$", origin)
        if m:  # a new machine may have no GitHub SSH key: clone over https
            origin = f"https://github.com/{m.group(1)}.git"
        clone = f"git clone -b {branch} {origin} ~/agent-deckhand && cd ~/agent-deckhand" if origin else "cd <agent-deckhand checkout>"
        return {
            "worker_id": wid, "expires_at": exp,
            "command": f"{clone} && ./deckhand join {api} {code}",
            "command_existing": f"cd <your agent-deckhand checkout> && git checkout {branch} && git pull --ff-only && ./deckhand join {api} {code}",
            "replaces": bool(self.store.worker(wid)),
        }

    def redeem_join(self, code: str) -> dict[str, Any]:
        data = self.store.onetime_use(sha(code or ""), "join")
        if data is None:
            raise SetupError("join code unknown, used or expired: make a new one on the setup page")
        wid = data["worker_id"]
        key = secrets.token_urlsafe(48)
        self.store.worker_key_set(wid, key)
        self.store.add_event(None, wid, "worker.joined", {"allow": data.get("allow"), "root": data.get("root")})
        self._kick(wid)  # an older process with the previous key reconnects and is refused
        return {"worker_id": wid, "secret": key, "allow": data.get("allow") or [], "root": data.get("root") or "",
                "worker_port": self.cfg.worker_port}

    def revoke_worker(self, wid: str) -> dict[str, Any]:
        if not self.store.worker_key(wid):
            self.store.worker_key_set(wid, secrets.token_urlsafe(48))  # shared-secret worker: lock it out too
        self.store.worker_key_revoke(wid)
        self.store.add_event(None, wid, "worker.revoked", {})
        self._kick(wid)
        return {"revoked": wid}

    def _kick(self, wid: str) -> None:
        ws, loop = self.hub.sockets.get(wid), self.hub.loop
        if ws is not None and loop and not loop.is_closed():
            import asyncio

            asyncio.run_coroutine_threadsafe(ws.close(4401, "key replaced or revoked"), loop)

    def set_shared(self, allow: bool) -> dict[str, Any]:
        self._save(lambda c: setattr(c, "allow_shared_secret", bool(allow)))
        return {"allow_shared_secret": self.cfg.allow_shared_secret}

    # ---- coordinator tokens ------------------------------------------------------------------
    def add_token(self, body: dict[str, Any]) -> dict[str, Any]:
        name = str(body.get("name") or "").strip().lower()
        if not _NAME_RE.match(name):
            raise SetupError("name: lowercase letters, digits, '-' or '_', up to 40 characters")
        repos = self._check_repos(body.get("repos"))
        if any(t.get("name") == name for t in self.cfg.tokens) and not body.get("rotate"):
            raise SetupError(f"'{name}' exists: change its repos instead, or revoke it first to get a new token")
        out: dict[str, str] = {}
        self._save(lambda c: out.update(token=c.add_token(name, repos)))
        return {"name": name, "token": out["token"], "repos": repos, "mcp_url": self.mcp_url(),
                "prompt": brief.current(self.store)["text"], "hook": f"HUB_MCP_URL={self.mcp_url()} python3 coordinator-poll.py",
                "steps": coordinator_steps(self.mcp_url(), poll_script_url())}

    def set_token_repos(self, body: dict[str, Any]) -> dict[str, Any]:
        """Change what an existing coordinator may reach. The token itself stays the same."""
        name = str(body.get("name") or "").strip().lower()
        repos = self._check_repos(body.get("repos"))
        if not any(t.get("name") == name for t in self.cfg.tokens):
            raise SetupError(f"no token named '{name}'")

        def change(c: HubConfig) -> None:
            for t in c.tokens:
                if t.get("name") == name:
                    t["repos"] = repos
        self._save(change)
        return {"name": name, "repos": repos}

    def instructions(self, name: str) -> dict[str, Any]:
        """What to send an existing coordinator so it reads its instructions from the hub (no new token)."""
        b = brief.current(self.store)
        update = ("Replace your saved deckhand hub instructions with this one standing instruction:\n\n" + brief.BOOTSTRAP +
                  "\n\nThen call coordinator_brief now and tell me in two lines what changed for you.")
        return {"name": name, "version": self.hub.state.version, "brief_version": b["version"], "update_message": update,
                "prompt": b["text"], "steps": [x for x in coordinator_steps(self.mcp_url(), poll_script_url()) if x["title"] != "Connect to the hub"]}

    # ---- coordinator instructions (brief) ---------------------------------------------------
    def brief(self, body: dict[str, Any]) -> dict[str, Any]:
        """get (default) / save {additions?, replace?} / restore {index}: what every coordinator reads from the hub."""
        op = str(body.get("op") or "get")
        try:
            if op == "save":
                brief.save(self.store, body.get("additions"), body.get("replace"))
            elif op == "restore":
                brief.restore(self.store, int(body.get("index", -1)))
            elif op != "get":
                raise SetupError(f"unknown op '{op}'")
        except brief.BriefError as e:
            raise SetupError(str(e)) from None
        return {**brief.current(self.store),
                "history": [{"version": x.get("version"), "until": x.get("until"), "additions_chars": len(x.get("additions") or ""),
                             "replaced": bool(x.get("replace"))} for x in brief.history(self.store)]}

    def coordinator_test(self, body: dict[str, Any]) -> dict[str, Any]:
        """🧪 end to end: a message goes into the inbox like a Discord one; the page watches it get taken and answered."""
        if body.get("op") == "send":
            iid = self.store.inbox_add("setup", "Test from the hub's setup page: answer with one short line saying you are ready "
                                                "(no tools needed).", author_name="setup page")
            return {"inbox_id": iid}
        row = self.store.inbox_get(int(body.get("inbox_id") or 0))
        if not row or row["source"] != "setup":
            raise SetupError("unknown test message")
        out: dict[str, Any] = {"claimed": bool(row.get("claimed_at")), "replied": bool(row.get("replied_at"))}
        if row.get("replied_at"):
            out["seconds"] = round(float(row["replied_at"]) - float(row["created_at"]))
            ev = self.store.q("SELECT body FROM events WHERE type IN ('reply','ack') ORDER BY id DESC LIMIT 20")
            for e in ev:
                b = e["body"] if isinstance(e["body"], dict) else {}
                if b.get("inbox_id") == row["id"]:
                    out["reply"] = str(b.get("text") or b.get("emoji") or "")[:200]
                    break
        return out

    def remove_token(self, name: str) -> dict[str, Any]:
        self._save(lambda c: setattr(c, "tokens", [t for t in c.tokens if t.get("name") != name]))
        return {"removed": name}

    def _check_repos(self, raw: Any) -> list[str]:
        repos: list[str] = []
        for r in raw or []:
            r = str(r).strip()
            if r and r not in repos:
                repos.append(r)
        if not repos:
            raise SetupError("pick at least one repo (or '*' for every non-sensitive repo)")
        for r in repos:
            if r != "*" and not _REPO_RE.match(r):
                raise SetupError(f"bad repo name: {r}")
            if r != "*" and self.sensitive(r):
                raise SetupError(f"'{r}' is sensitive: coordinators never get it")
        return repos

    def _save(self, change: Callable[[HubConfig], None]) -> None:
        if not self.config_path:
            raise SetupError("this hub was started without a config file, so the setup page cannot change it")
        fresh = HubConfig.load(self.config_path)  # keep whatever the CLI wrote meanwhile
        change(fresh)
        fresh.save(self.config_path)
        self.cfg.reload_tokens(self.config_path)

    # ---- discord -----------------------------------------------------------------------------
    def discord_state(self) -> dict[str, Any]:
        d = self.cfg.discord or {}
        tok_path = d.get("token_file") or os.path.join(self.cfg.data_dir, "discord.token")
        return {"enabled": bool(d.get("enabled")), "channel_id": d.get("channel_id") or "",
                "allowed_users": list(d.get("allowed_user_ids") or []), "token_set": os.path.isfile(tok_path),
                "connected": bool(getattr(self.hub.notifier, "me", ""))}  # the bot sets `me` on READY

    def discord_invite(self) -> dict[str, Any]:
        """The bot's invite link with exactly the permissions the hub needs (read from the bot token)."""
        import urllib.error
        import urllib.request

        d = self.cfg.discord or {}
        tok_path = d.get("token_file") or os.path.join(self.cfg.data_dir, "discord.token")
        try:
            with open(tok_path, encoding="utf-8") as f:
                tok = f.read().strip()
        except OSError:
            raise SetupError("no bot token yet: run `./deckhand hub discord --token` on the hub") from None
        req = urllib.request.Request("https://discord.com/api/v10/oauth2/applications/@me",
                                     headers={"Authorization": f"Bot {tok}", "User-Agent": "deckhand-hub (setup)"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                app = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise SetupError("Discord refused the bot token (401): reset it in the Developer Portal and set it again"
                             if e.code == 401 else f"Discord answered {e.code}") from None
        except (urllib.error.URLError, OSError) as e:
            raise SetupError(f"cannot reach Discord: {e}") from None
        flags = int(app.get("flags") or 0)
        content_intent = bool(flags & ((1 << 18) | (1 << 19)))  # GATEWAY_MESSAGE_CONTENT(_LIMITED)
        return {"app_id": app.get("id"), "name": app.get("name"), "message_content_intent": content_intent,
                "invite_url": invite_url(str(app.get("id")))}

    # ---- hub ---------------------------------------------------------------------------------
    def funnel(self) -> dict[str, Any]:
        try:
            p = subprocess.run(["tailscale", "funnel", "status"], capture_output=True, text=True, timeout=8)
            text = (p.stdout or p.stderr).strip()
        except Exception as e:
            return {"ok": False, "text": f"tailscale not available: {e}"}
        paths = re.findall(r"\|-- (\S+)", text)
        return {"ok": p.returncode == 0, "text": text[:2000], "paths": paths,
                "only_mcp": bool(paths) and all(x.rstrip("/") == "/mcp" for x in paths)}

    def update(self, check_only: bool) -> dict[str, Any]:
        from hub import selfupdate

        if check_only:
            return selfupdate.check()
        r = selfupdate.apply()
        if r.get("updated") and selfupdate.supervised() and self.restart:
            import threading

            threading.Timer(1.5, self.restart).start()
            r["restarting"] = True
        return r


def invite_url(app_id: str) -> str:
    return f"https://discord.com/oauth2/authorize?client_id={app_id}&scope=bot+applications.commands&permissions={DISCORD_PERMISSIONS}"


def _raw_github(path: str) -> str:
    """A raw GitHub link to `path` pinned to the last commit that changed it, when origin is on GitHub."""
    origin = _git("remote", "get-url", "origin")
    m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", origin)
    sha_ = _git("log", "-1", "--format=%H", "--", path)
    return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{sha_}/{path}" if m and sha_ else ""


def poll_script_url() -> str:
    return _raw_github("scripts/coordinator-poll.py")


CLEAN_MESSAGE = """Before we set things up again, clean out everything you have for deckhand, the deckhand hub or Discord. Nothing else.
1. List first: hooks, scheduled jobs and background processes (for example monitor.py, watchdog, mention-watch, side-chat workers, coordinator-poll.py); MCP servers whose URL contains "deckhand", "/mcp" on a *.ts.net host, or that you added for my Macs; vault secrets for those hosts; Discord bot tokens or files (for example ~/.config/muse-discord/); downloaded deckhand scripts; and saved instructions about deckhand, the hub or Discord.
2. Stop and delete all of them. Do not touch anything unrelated to deckhand or Discord.
3. Show me what you removed, then confirm nothing from that list is still running or stored, and that you hold no Discord token."""


SUMMARY_MESSAGE = """Keep our conversation context on the hub, because each wake-up may start a fresh session:
1. Every message from inbox_next comes with `summary` (what you saved last time), `recent` (the last few messages in that channel with your replies) and `replying_to` (the Discord message I answered, with its task_id when there is one). Read all three before you answer, and resolve "it", "that task" or "continue" from them.
2. When something durable changes (a new goal, a decision, a task started or finished, something waiting on me), pass `summary` in that reply: the whole updated summary, at most 1500 characters, short bullets such as "Goal: …", "Decided: …", "Open: t-xxxx (repo, what)", "Waiting on me: …".
3. Drop items that are done and older than a day. Never put tokens, keys or passwords in it. Don't update it for small talk."""


def coordinator_steps(mcp_url: str, script_url: str) -> list[dict[str, str]]:
    """Messages to send to an agent-style coordinator (Muse or similar), in order, with this hub's URL filled in."""
    host = re.sub(r"^https?://", "", mcp_url).split("/")[0]
    fetch = (f"Download {script_url} to ~/deckhand/coordinator-poll.py. It is stdlib Python; read it before using it."
             if script_url else "I will give you coordinator-poll.py (download it from this page). Save it as ~/deckhand/coordinator-poll.py and read it before using it.")
    return [
        {"title": "Start clean", "optional": "1",
         "note": "Only if this coordinator was set up for deckhand or Discord before. It removes that setup and nothing else.",
         "text": CLEAN_MESSAGE},
        {"title": "Connect to the hub", "note": "When it opens Secure Entry, paste the token above there, never in the chat. Allow the host once (\"Always allow\"). Done when it lists your workers.",
         "text": f"Add a remote MCP server:\n- URL: {mcp_url}\n- Auth: header \"Authorization: Bearer <token>\". Ask me for the token through Secure Entry "
                 f"and store it in the vault for host {host} only. Never show it in chat.\nThen call the tools \"workers\" and \"inbox_peek\" and show me the results."},
        {"title": "Give it its instructions", "note": "After this you can close this page: the token is in its vault.",
         "text": "From now on, follow this whenever you work with the deckhand hub. Save it as your standing instruction for this project:\n\n"
                 + brief.BOOTSTRAP + "\n\nThen call coordinator_brief once and tell me in two lines what it asks of you."},
        {"title": "Remember the conversation (optional)",
         "note": "Each wake-up may be a fresh session. With this it keeps a short summary per channel on the hub and reads it back with every message.",
         "text": SUMMARY_MESSAGE},
        {"title": "Wake it up when there is work", "note": "Without this it only acts when you open it yourself.",
         "text": f"Set up a wake-up hook:\n1. {fetch}\n2. Run it every 5 seconds with HUB_MCP_URL={mcp_url}. Do not set HUB_TOKEN: the vault adds the Authorization header.\n"
                 "3. Exit code 0 means work is waiting: start a session that follows my deckhand instructions, beginning with inbox_next. "
                 "Exit 1 means nothing to do. Exit 2 means the hub is unreachable: tell me once, don't loop."},
        {"title": "Try it", "discord": "1", "note": "Your message gets 🔜 at once, then 👀 when the coordinator picks it up; its reply comes under your message, usually within a minute.",
         "text": "@bot which workers are online?"},
    ]


def poll_script() -> bytes:
    with open(POLL_SCRIPT, "rb") as f:
        return f.read()

