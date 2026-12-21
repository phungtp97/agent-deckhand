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

from hub.config import HubConfig, repo_matches

LINK_TTL_S = 600
SESSION_TTL_S = 3600
JOIN_TTL_S = 900
COOKIE = "dh_setup"
CSRF_HEADER = "X-Deckhand"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPT_MD = os.path.join(ROOT, "docs", "coordinator-prompt.md")
POLL_SCRIPT = os.path.join(ROOT, "scripts", "coordinator-poll.py")
_WID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._/:@-]{1,200}$")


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
                "prompt": coordinator_prompt(), "hook": f"HUB_MCP_URL={self.mcp_url()} python3 coordinator-poll.py"}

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


def coordinator_prompt() -> str:
    try:
        with open(PROMPT_MD, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    return text.split("\n---\n", 1)[-1].strip()


def poll_script() -> bytes:
    with open(POLL_SCRIPT, "rb") as f:
        return f.read()

