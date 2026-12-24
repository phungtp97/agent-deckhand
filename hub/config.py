"""Hub configuration (JSON) and access policy.

The hub is a package inside deckhand that is switched on by `"enabled": true` in its
config. Profiles only change defaults:

* ``personal``: Discord bot on, public MCP listener on loopback for Tailscale Funnel.
* ``xfarm``: everything on loopback, no Discord, no Funnel.

Workers stay authoritative (their own allowlist, protected branches, no prod keys);
the hub policy is a second fence, never the only one.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import secrets
from dataclasses import dataclass, field
from typing import Any

DEFAULT_CONFIG_PATH = os.path.expanduser("~/.config/deckhand/hub.json")
DEFAULT_DATA_DIR = os.path.expanduser("~/.local/share/deckhand-hub")
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_NET6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")

PROTECTED_EXACT = {"", "main", "master", "develop", "prod", "production"}
PROTECTED_PREFIXES = ("release/", "hotfix/")

PROFILES: dict[str, dict[str, Any]] = {
    "personal": {"bind": "tailscale", "public_mcp": True, "discord": True},
    "xfarm": {"bind": "127.0.0.1", "public_mcp": False, "discord": False},
}


def is_protected_branch(branch: str | None) -> bool:
    b = (branch or "").strip()
    if b.startswith("refs/heads/"):
        b = b[len("refs/heads/"):]
    b = b.lower()
    return bool(b) and (b in PROTECTED_EXACT or any(b.startswith(p) for p in PROTECTED_PREFIXES))


def is_private_bind(host: str) -> bool:
    """Loopback or Tailscale addresses only: the hub never listens on a public interface."""
    if host in ("localhost",):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip in TAILSCALE_NET or ip in TAILSCALE_NET6


def norm_repo(r: str) -> str:
    r = (r or "").strip().lower()
    for pre in ("https://", "http://", "git@", "ssh://"):
        if r.startswith(pre):
            r = r[len(pre):]
    r = r.replace(":", "/")
    if r.endswith(".git"):
        r = r[:-4]
    return r.strip("/")


def repo_matches(repo: str, pattern: str) -> bool:
    """`*` matches all; otherwise exact, or by last path segment (`2048` matches `github.com/me/2048`)."""
    if pattern == "*":
        return True
    r, p = norm_repo(repo), norm_repo(pattern)
    return r == p or r.split("/")[-1] == p or p.split("/")[-1] == r


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class Principal:
    name: str
    repos: list[str] = field(default_factory=lambda: ["*"])
    deny_repos: list[str] = field(default_factory=list)
    allow_sensitive: bool = False

    def may_use_repo(self, repo: str, sensitive: list[str]) -> tuple[bool, str]:
        if not repo:
            return True, ""
        if any(repo_matches(repo, s) for s in sensitive) and not self.allow_sensitive:
            return False, f"repo '{repo}' is sensitive and not reachable by '{self.name}'"
        if any(repo_matches(repo, d) for d in self.deny_repos):
            return False, f"repo '{repo}' is denied for '{self.name}'"
        if not any(repo_matches(repo, a) for a in self.repos):
            return False, f"repo '{repo}' is not in the scope of '{self.name}'"
        return True, ""


@dataclass
class HubConfig:
    enabled: bool = False
    profile: str = "personal"
    data_dir: str = DEFAULT_DATA_DIR
    bind: str = "127.0.0.1"          # private listeners: /worker (WSS) and /api, /ui, /artifacts, /mcp
    worker_port: int = 8700
    api_port: int = 8701
    public_mcp: bool = False          # a second loopback-only listener that serves /mcp alone (for Funnel)
    public_mcp_port: int = 8702
    public_base_url: str = ""         # e.g. https://hub.tailnet.ts.net (shown in docs and links)
    private_base_url: str = ""        # e.g. http://hub:8701 (artifact links for the tailnet)
    worker_secret_file: str = ""
    tokens: list[dict[str, Any]] = field(default_factory=list)   # {name, sha256, repos, deny_repos, allow_sensitive}
    sensitive_repos: list[str] = field(default_factory=list)
    discord: dict[str, Any] = field(default_factory=dict)        # {enabled, token_file, channel_id, allowed_user_ids, repos}
    stall_after_s: int = 600
    inbox_lease_s: int = 900
    coordinator_nudge_after_s: int = 600
    sync_wait_s: float = 30.0         # MCP tool calls wait this long before returning a task_id (Muse: 45 s limit)
    artifact_ttl_days: int = 14
    artifact_max_mb: int = 300
    artifact_total_mb: int = 3000     # when artifacts take more than this, the oldest folders go first (0 = no cap)
    allow_test_kinds: bool = False
    auto_update_workers: bool = True  # a worker on the hub's branch but another commit is told to update when it connects
    timezone: str = "UTC"             # cron schedules are written in this timezone, e.g. Asia/Ho_Chi_Minh
    allow_shared_secret: bool = True  # workers without their own key (from `deckhand join`) may use worker.secret
    limits: dict[str, Any] = field(default_factory=dict)  # {runs_per_hour: 20} for coordinator tokens (Discord users are not limited)

    @classmethod
    def load(cls, path: str = DEFAULT_CONFIG_PATH) -> "HubConfig":
        raw: dict[str, Any] = {}
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        prof = PROFILES.get(raw.get("profile", "personal"), PROFILES["personal"])
        cfg = cls(**{k: v for k, v in raw.items() if k in cls.__dataclass_fields__})
        if "public_mcp" not in raw:
            cfg.public_mcp = bool(prof["public_mcp"])
        if "discord" not in raw:
            cfg.discord = {"enabled": bool(prof["discord"])}
        cfg.data_dir = os.path.expanduser(cfg.data_dir)
        return cfg

    def save(self, path: str = DEFAULT_CONFIG_PATH) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.__dict__, f, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)

    def reload_tokens(self, path: str) -> bool:
        """Pick up tokens added or removed by the CLI while the hub runs. True when they changed."""
        try:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
        except (OSError, ValueError):
            return False
        toks = list(raw.get("tokens") or [])
        changed = toks != self.tokens or bool(raw.get("allow_shared_secret", True)) != self.allow_shared_secret
        self.tokens = toks
        self.allow_shared_secret = bool(raw.get("allow_shared_secret", True))
        return changed

    # ---- secrets -----------------------------------------------------------------------------
    def worker_secret(self) -> str:
        env = os.environ.get("WORKER_SECRET")
        if env:
            return env
        path = self.worker_secret_file or os.path.join(self.data_dir, "worker.secret")
        if not os.path.isfile(path):
            raise SystemExit(f"worker secret missing: {path} (run `deckhand hub init`)")
        return open(path, encoding="utf-8").read().strip()

    def add_token(self, name: str, repos: list[str], deny_repos: list[str] | None = None, allow_sensitive: bool = False) -> str:
        tok = "dhk_" + secrets.token_urlsafe(32)
        self.tokens = [t for t in self.tokens if t.get("name") != name]
        self.tokens.append(
            {"name": name, "sha256": token_hash(tok), "repos": repos or ["*"], "deny_repos": deny_repos or [], "allow_sensitive": allow_sensitive}
        )
        return tok

    def principal_for_token(self, token: str) -> Principal | None:
        if not token:
            return None
        h = token_hash(token)
        for t in self.tokens:
            if hmac.compare_digest(t.get("sha256", ""), h):
                return Principal(t["name"], list(t.get("repos") or ["*"]), list(t.get("deny_repos") or []), bool(t.get("allow_sensitive")))
        return None

    def principal_for_name(self, name: str) -> Principal | None:
        if name == "discord":
            return self.discord_principal()
        for t in self.tokens:
            if t.get("name") == name:
                return Principal(t["name"], list(t.get("repos") or ["*"]), list(t.get("deny_repos") or []), bool(t.get("allow_sensitive")))
        return None

    def discord_principal(self) -> Principal:
        d = self.discord or {}
        return Principal("discord", list(d.get("repos") or ["*"]), list(d.get("deny_repos") or []), False)
