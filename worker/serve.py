"""Standalone HTTP API + Streamable HTTP MCP server for remote-worker (VPS / Tailscale / SSH tunnel)."""
from __future__ import annotations

import gzip
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import subprocess
import threading
import time
import uuid
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Iterable
from urllib.parse import parse_qs, unquote, urlencode, urlparse

from plugins.discord.adapter import (
    DiscordRestClient,
    build_ssl_context,
    build_v2_live_dashboard,
    build_v2_slow_task_report,
)
from worker.android import (
    ALLOWED_INTERACT_ACTIONS,
    android_interact,
    capture_android_screenshot,
    dump_android_ui_tree,
    list_active_recordings,
    list_android_devices,
    record_android_steps,
    start_android_screenrecord,
    stop_android_screenrecord,
)
from worker.compute import COMPUTE_PRESETS
from worker.delegate import ALLOWED_AGENTS
from worker.executor import LocalTaskManager
from worker.guards import redact_secrets
from worker.repo_ops import (
    ALLOWED_GIT_ACTIONS,
    repo_apply_patch,
    repo_git_op,
    repo_list_files,
    repo_read_file,
    repo_write_file,
)

VERSION = "0.2.0"
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")
SUPPORTED_MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
_DASHBOARD_HTML_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "viewer", "dashboard.html"
)
_DISCORD_SDK_JS_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "viewer", "discord-sdk.mjs"
)
_ARTIFACT_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".mp4"})
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def exchange_discord_activity_code(
    code: str,
    client_id: str,
    client_secret: str,
    allowed_user_ids: Iterable[str],
    api_base: str = "https://discord.com/api",
    timeout_s: float = 15.0,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Exchange a Discord Activity OAuth2 code and enforce fail-closed user ID allowlist."""
    c = (code or "").strip()
    cid = (client_id or "").strip()
    sec = (client_secret or "").strip()
    allowed = {str(u).strip() for u in allowed_user_ids if str(u).strip()}
    if not c:
        raise ValueError("missing OAuth2 'code'")
    if not cid or not sec:
        raise ValueError("DISCORD_CLIENT_ID and DISCORD_CLIENT_SECRET are required")
    if not allowed:
        raise PermissionError("DISCORD_ALLOWED_USER_IDS must be configured for Activity login")

    secrets_tuple = tuple(dict.fromkeys((*extra_secrets, sec)))
    base = api_base.rstrip("/")
    ctx = build_ssl_context() if base.startswith("https://") else None

    form = urlencode(
        {
            "client_id": cid,
            "client_secret": sec,
            "grant_type": "authorization_code",
            "code": c,
        }
    ).encode("utf-8")
    tok_req = urllib.request.Request(
        f"{base}/oauth2/token",
        data=form,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": f"remote-worker (https://github.com/remote-worker, {VERSION})",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(tok_req, timeout=timeout_s, context=ctx) as resp:
            tok_data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace").strip()
        e.close()
        raise RuntimeError(
            f"Discord token exchange HTTP {e.code}: {redact_secrets(err_body[:300], secrets_tuple)}"
        ) from None

    access_token = str(tok_data.get("access_token") or "").strip()
    if not access_token:
        raise RuntimeError("Discord OAuth2 response missing access_token")

    me_req = urllib.request.Request(
        f"{base}/v10/users/@me",
        headers={
            "Authorization": f"Bearer {access_token}",
            "User-Agent": f"remote-worker (https://github.com/remote-worker, {VERSION})",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(me_req, timeout=timeout_s, context=ctx) as resp:
            user = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace").strip()
        e.close()
        raise RuntimeError(
            f"Discord users/@me HTTP {e.code}: {redact_secrets(err_body[:300], (*secrets_tuple, access_token))}"
        ) from None

    uid = str(user.get("id") or "").strip()
    if not uid or uid not in allowed:
        raise PermissionError("Discord user is not authorized for this worker")

    return {
        "access_token": access_token,
        "user": {
            "id": uid,
            "username": str(user.get("username") or ""),
            "global_name": str(user.get("global_name") or ""),
        },
    }


def mint_ui_ticket(secret: str, ttl_s: int = 14400, now: float | None = None) -> tuple[str, int]:
    """Mint an expiring HMAC-signed ticket for the Mini Web Dashboard (never embeds serve_token)."""
    base_ts = time.time() if now is None else float(now)
    exp = int(base_ts + max(60, int(ttl_s)))
    sig = hmac.new(secret.encode("utf-8"), f"ui|{exp}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return f"ui.{exp}.{sig}", exp


def verify_ui_ticket(secret: str, ticket: str, now: float | None = None) -> bool:
    """Verify an expiring HMAC-signed UI ticket using constant-time comparison."""
    if not secret or not ticket:
        return False
    parts = ticket.strip().split(".")
    if len(parts) != 3 or parts[0] != "ui":
        return False
    exp_s, sig = parts[1], parts[2]
    if not exp_s.isdigit():
        return False
    cur_ts = time.time() if now is None else float(now)
    if cur_ts > int(exp_s):
        return False
    want = hmac.new(secret.encode("utf-8"), f"ui|{exp_s}".encode("utf-8"), hashlib.sha256).hexdigest()[:24]
    return hmac.compare_digest(sig, want)


def list_artifacts(artifacts_dir: str, limit: int = 40) -> list[dict[str, Any]]:
    """List recent image/video artifacts inside artifacts_dir sorted newest-first."""
    if not artifacts_dir or not os.path.isdir(artifacts_dir):
        return []
    entries: list[tuple[float, dict[str, Any]]] = []
    for fname in os.listdir(artifacts_dir):
        if fname.startswith("."):
            continue
        ext = os.path.splitext(fname)[1].lower()
        if ext not in _ARTIFACT_EXTS:
            continue
        full = os.path.join(artifacts_dir, fname)
        if not os.path.isfile(full):
            continue
        try:
            st = os.stat(full)
        except OSError:
            continue
        mime, _ = mimetypes.guess_type(fname)
        entries.append(
            (
                st.st_mtime,
                {
                    "name": fname,
                    "size_bytes": st.st_size,
                    "mtime": int(st.st_mtime),
                    "kind": "video" if ext == ".mp4" else "image",
                    "mime": mime or ("video/mp4" if ext == ".mp4" else "application/octet-stream"),
                },
            )
        )
    entries.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in entries[: max(1, min(200, int(limit)))]]


def is_safe_bind_host(host: str) -> bool:
    """Allow only loopback or Tailscale CGNAT addresses unless explicitly overridden."""
    h = (host or "").strip().lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    return isinstance(ip, ipaddress.IPv4Address) and (ip in TAILSCALE_NET)


def load_or_create_token(
    token: str | None = None,
    token_file: str | None = None,
    generate: bool = False,
    state_dir: str = "~/.local/share/remote-worker",
) -> tuple[str, str | None]:
    """Resolve Bearer token from args/env/file or generate a new 0600 file in state_dir."""
    resolved_state = os.path.realpath(os.path.expanduser(state_dir))
    explicit = (token or os.environ.get("WORKER_TOKEN") or "").strip()
    if explicit:
        return explicit, None

    tf = token_file or os.environ.get("WORKER_TOKEN_FILE")
    default_tf = os.path.join(resolved_state, "serve_token")
    candidate = tf or (default_tf if os.path.isfile(default_tf) else None)
    if candidate and os.path.isfile(candidate):
        with open(candidate, encoding="utf-8") as f:
            val = f.read().strip()
        if val:
            return val, candidate

    if generate:
        os.makedirs(resolved_state, exist_ok=True)
        tok = secrets.token_hex(32)
        fd = os.open(default_tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, (tok + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(default_tf, 0o600)
        return tok, default_tf

    raise ValueError("Bearer token required: pass --token, WORKER_TOKEN, --token-file, or --generate-token")


MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "worker_health",
        "description": "Return remote worker host, CPU/RAM usage, full capacity (SDKs, coding agents, online Android devices, discovered repos), workspace mode, and compute presets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_compute",
        "description": "Run an allowlisted compute/build/test preset on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Allowlisted repository slug or URL"},
                "branch": {"type": "string", "description": "Non-protected git branch (never main/master/develop)"},
                "preset": {"type": "string", "enum": sorted(COMPUTE_PRESETS)},
                "timeout_s": {"type": "integer", "default": 300},
                "repo_dir": {"type": "string", "description": "Optional explicit repo path within workspace_root"},
                "wait": {"type": "boolean", "default": False, "description": "Wait synchronously if true; defaults to async task_id for fast response (<1s)."},
            },
            "required": ["repo", "branch", "preset"],
        },
    },
    {
        "name": "run_sdlc",
        "description": "Run structured Flutter/Dart SDLC verification (pub get, build_runner, analyze, test) on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "issue_slug": {"type": "string"},
                "run_integration": {"type": "boolean", "default": False},
                "push": {"type": "boolean", "default": False},
                "create_mr": {"type": "boolean", "default": False},
                "title": {"type": "string"},
                "repo_dir": {"type": "string"},
                "wait": {"type": "boolean", "default": False, "description": "Wait synchronously if true; defaults to async task_id for fast response (<1s)."},
            },
            "required": ["repo", "issue_slug"],
        },
    },
    {
        "name": "annotate_bug",
        "description": "Draw visual red callout markers & metadata strip on a screenshot for bug reporting.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_png": {"type": "string"},
                "bug_id": {"type": "string"},
                "label": {"type": "string"},
                "bbox": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                "tap_xy": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                "exception_text": {"type": "string"},
                "profile": {"type": "string", "default": "iphone15"},
            },
            "required": ["raw_png", "bug_id", "label"],
        },
    },
    {
        "name": "task_status",
        "description": "Inspect one task by task_id (includes elapsed_s and live_log_tail from disk for slow tasks), or omit task_id to list recent tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
        },
    },
    {
        "name": "dashboard_view",
        "description": "Switch the active worker tab or task page on the pinned Discord live status dashboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker_id": {"type": "string", "description": "Optional worker tab ID to display."},
                "page": {"type": "integer", "minimum": 1, "description": "Optional task list page number (1-indexed)."},
            },
        },
    },
    {
        "name": "flutter_mcp_tools",
        "description": "List all 16 Flutter Mobile MCP tools available on this worker.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "flutter_mcp_call",
        "description": "Call one of the 16 Flutter Mobile MCP tools (launch_app, tap, screenshot, find_element, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object", "default": {}},
            },
            "required": ["tool"],
        },
    },
    {
        "name": "android_devices",
        "description": "List installed Android AVDs, online emulator/device IDs, and resolved Flutter/Android SDK paths.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "android_boot",
        "description": "Boot an Android emulator (returns immediately if already running; async task_id by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "avd": {"type": "string", "description": "Optional AVD name (defaults to first installed AVD)."},
                "headless": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 180},
                "wait": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "android_launch_flutter",
        "description": "Build debug APK, install, and launch a Flutter repo on an Android emulator (non-protected branch only; async task_id by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "branch": {"type": "string"},
                "device_id": {"type": "string"},
                "repo_dir": {"type": "string"},
                "timeout_s": {"type": "integer", "default": 300},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["repo", "branch"],
        },
    },
    {
        "name": "android_ui_tree",
        "description": "Dump live Android UI widget tree (text, content_desc, resource_id, bounds, center_x, center_y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "max_nodes": {"type": "integer", "default": 80},
            },
        },
    },
    {
        "name": "android_interact",
        "description": "Send an allowlisted input gesture (tap, swipe, text, keyevent) to an online Android device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": sorted(ALLOWED_INTERACT_ACTIONS)},
                "device_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "text": {"type": "string"},
                "keycode": {"type": "string"},
                "duration_ms": {"type": "integer", "default": 250},
            },
            "required": ["action"],
        },
    },
    {
        "name": "android_screenshot",
        "description": "Capture a live screenshot from the Android device/emulator and return metadata + JPEG image block. Optionally post straight to Discord.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "name": {"type": "string", "default": "android_screen"},
                "max_width": {"type": "integer", "default": 540},
                "post_to_discord": {"type": "boolean", "default": False},
                "caption": {"type": "string"},
            },
        },
    },
    {
        "name": "repo_list",
        "description": "List discovered repositories (when 'repo' is omitted) or list files inside a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Optional repository name; omit to list available repos."},
                "subdir": {"type": "string", "default": ""},
                "max_entries": {"type": "integer", "default": 200},
                "repo_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "repo_read",
        "description": "Read a UTF-8 file inside a repository with optional line range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "path": {"type": "string"},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "path"],
        },
    },
    {
        "name": "repo_write",
        "description": "Atomically write a file inside a repository on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
                "branch": {"type": "string"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "path", "content"],
        },
    },
    {
        "name": "repo_patch",
        "description": "Validate (`git apply --check`) and apply a unified diff patch inside a repository on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "patch": {"type": "string"},
                "branch": {"type": "string"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "patch"],
        },
    },
    {
        "name": "repo_git",
        "description": "Run an allowlisted git operation (status, diff, log, checkout, commit) in a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "action": {"type": "string", "enum": sorted(ALLOWED_GIT_ACTIONS)},
                "branch": {"type": "string"},
                "message": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "action"],
        },
    },
    {
        "name": "delegate_agent",
        "description": "Delegate a complex coding/debugging task to an installed CLI agent (agy/Gemini, codex, or claude) on a non-protected branch. Async task_id by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "prompt": {"type": "string"},
                "agent": {"type": "string", "enum": sorted(ALLOWED_AGENTS), "default": "agy"},
                "branch": {"type": "string"},
                "model": {"type": "string"},
                "timeout_s": {"type": "integer", "default": 300},
                "repo_dir": {"type": "string"},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["repo", "prompt"],
        },
    },
    {
        "name": "android_screenrecord",
        "description": "Record MP4 video from an Android device/emulator (start, stop, or record_steps) and optionally upload directly to Discord.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "record_steps"]},
                "recording_id": {"type": "string"},
                "device_id": {"type": "string"},
                "max_duration_s": {"type": "integer", "default": 45},
                "bit_rate": {"type": "integer", "default": 1500000},
                "size": {"type": "string"},
                "name": {"type": "string", "default": "android_rec"},
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "For action='record_steps': list of android_interact dicts (optional delay_ms).",
                },
                "post_to_discord": {"type": "boolean", "default": True},
                "caption": {"type": "string"},
                "wait": {"type": "boolean", "default": True},
            },
            "required": ["action"],
        },
    },
]


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class StandaloneHttpServer:
    """Loopback/Tailscale HTTP + Streamable HTTP MCP server backed by LocalTaskManager."""

    def __init__(
        self,
        manager: LocalTaskManager,
        token: str,
        host: str = "127.0.0.1",
        port: int = 8701,
        unsafe_bind_all: bool = False,
        discord_client_id: str | None = None,
        discord_client_secret: str | None = None,
        discord_allowed_user_ids: Iterable[str] = (),
    ):
        if not token:
            raise ValueError("non-empty Bearer token is required")
        if not is_safe_bind_host(host) and not unsafe_bind_all:
            raise ValueError(
                f"refusing to bind '{host}' without unsafe_bind_all=True (use 127.0.0.1, ::1, or 100.64.0.0/10 Tailscale IP)"
            )
        self.manager = manager
        self.manager.add_secret(token)
        self.token = token
        self.host = host
        self.port = port
        self.discord_client_id = (discord_client_id or "").strip() or None
        self.discord_client_secret = (discord_client_secret or "").strip() or None
        self.discord_allowed_user_ids: tuple[str, ...] = tuple(
            dict.fromkeys(str(u).strip() for u in discord_allowed_user_ids if str(u).strip())
        )
        if self.discord_client_secret:
            self.manager.add_secret(self.discord_client_secret)
        self.dashboard: LiveDiscordDashboard | None = None
        self._thread: threading.Thread | None = None
        self._cache_lock = threading.Lock()
        self._probe_cache: dict[str, Any] = {"ts": 0.0, "android_info": {}, "capacity": {}, "remote_workers": [], "allowed_repos": []}
        self._sdk_raw: bytes | None = None
        self._sdk_gz: bytes | None = None
        self.httpd = _ReuseThreadingHTTPServer((host, port), self._make_handler())
        self.server_address = self.httpd.server_address

    def discord_activity_enabled(self) -> bool:
        return bool(self.discord_client_id and self.discord_client_secret and self.discord_allowed_user_ids)

    def _public_config(self) -> dict[str, Any]:
        return {
            "activity_enabled": self.discord_activity_enabled(),
            "discord_client_id": self.discord_client_id or "",
        }

    def _build_ui_state(self, probe_ttl_s: float = 6.0) -> dict[str, Any]:
        """Build fast /api/state payload, caching slow subprocess probes for probe_ttl_s seconds."""
        import psutil as _ps

        now_mono = time.monotonic()
        with self._cache_lock:
            cache_fresh = (now_mono - self._probe_cache["ts"]) < probe_ttl_s and self._probe_cache["ts"] > 0.0
            cached_android = self._probe_cache["android_info"]
            cached_cap = self._probe_cache["capacity"]
            cached_remote = self._probe_cache["remote_workers"]
            cached_repos = self._probe_cache["allowed_repos"]

        if not cache_fresh:
            health = self.manager.health()
            android_info = list_android_devices()
            cap = health.get("capacity") or {}
            repos = health.get("allowed_repos") or []
            remote_workers = _discover_agent_pool_workers()
            with self._cache_lock:
                self._probe_cache = {
                    "ts": time.monotonic(),
                    "android_info": android_info,
                    "capacity": cap,
                    "remote_workers": remote_workers,
                    "allowed_repos": repos,
                }
            cached_android, cached_cap, cached_remote, cached_repos = android_info, cap, remote_workers, repos

        vm = _ps.virtual_memory()
        tasks = self.manager.list_tasks(limit=50)
        for t in tasks[:25]:
            t["live_log_tail"] = self.manager.read_task_log_tail(t["task_id"], max_lines=40)
        active_cnt = sum(1 for t in tasks if t.get("status") in ("queued", "running"))
        local_worker = {
            "worker_id": self.manager.worker_id,
            "host": os.uname().nodename,
            "provider": "local-mcp",
            "status": "busy" if active_cnt > 0 else "online",
            "mem_used_mib": round(vm.used / (1024 * 1024), 1),
            "mem_total_mib": round(vm.total / (1024 * 1024), 1),
            "cpu_pct": _ps.cpu_percent(interval=None),
            "active_tasks": active_cnt,
            "allowed_repos": cached_repos,
            "android_info": cached_android,
            "capacity": cached_cap,
            "tasks": tasks,
        }
        workers = [local_worker]
        seen = {local_worker["worker_id"]}
        for rw in cached_remote:
            if rw["worker_id"] not in seen:
                workers.append(rw)
                seen.add(rw["worker_id"])

        return {
            "server_time": int(time.time()),
            "workers": workers,
            "artifacts": list_artifacts(self.manager.artifacts_dir, limit=40),
            "active_recordings": list_active_recordings(),
            "discord_connected": self.dashboard is not None,
        }

    def _get_sdk_bytes(self, accept_gzip: bool) -> tuple[bytes, bool]:
        if self._sdk_raw is None:
            with open(_DISCORD_SDK_JS_PATH, "rb") as f:
                raw = f.read()
            gz = gzip.compress(raw, compresslevel=6)
            self._sdk_raw = raw
            self._sdk_gz = gz
        if accept_gzip and self._sdk_gz is not None:
            return self._sdk_gz, True
        return self._sdk_raw, False

    def _call_mcp_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            if name == "worker_health":
                data: Any = self.manager.health()
                is_err = False
            elif name == "run_compute":
                params = {
                    "repo": args["repo"],
                    "branch": args["branch"],
                    "preset": args["preset"],
                    "timeout_s": int(args.get("timeout_s", 300)),
                    "repo_dir": args.get("repo_dir"),
                }
                if bool(args.get("wait", False)):
                    data = self.manager.run_compute(**params)
                    is_err = data.get("status") != "succeeded"
                else:
                    queued = self.manager.submit_async("compute.run", params)
                    data = {
                        "task_id": queued["task_id"],
                        "kind": queued["kind"],
                        "status": queued["status"],
                        "poll_tool": "task_status",
                    }
                    is_err = False
            elif name == "run_sdlc":
                params = {
                    "repo": args["repo"],
                    "issue_slug": args["issue_slug"],
                    "run_integration": bool(args.get("run_integration", False)),
                    "push": bool(args.get("push", False)),
                    "create_mr": bool(args.get("create_mr", False)),
                    "title": args.get("title"),
                    "repo_dir": args.get("repo_dir"),
                }
                if bool(args.get("wait", False)):
                    data = self.manager.run_sdlc(**params)
                    is_err = data.get("status") != "succeeded"
                else:
                    queued = self.manager.submit_async("sdlc.run", params)
                    data = {
                        "task_id": queued["task_id"],
                        "kind": queued["kind"],
                        "status": queued["status"],
                        "poll_tool": "task_status",
                    }
                    is_err = False
            elif name == "annotate_bug":
                data = self.manager.annotate_bug(
                    raw_png=args["raw_png"],
                    bug_id=args["bug_id"],
                    label=args["label"],
                    bbox=args.get("bbox"),
                    tap_xy=args.get("tap_xy"),
                    exception_text=args.get("exception_text", ""),
                    profile=args.get("profile", "iphone15"),
                )
                is_err = data.get("status") != "succeeded"
            elif name == "task_status":
                tid = args.get("task_id")
                if tid:
                    found = self.manager.get_task(tid)
                    if found is None:
                        data, is_err = {"error": f"task '{tid}' not found"}, True
                    else:
                        data, is_err = found, False
                else:
                    data, is_err = {"tasks": self.manager.list_tasks()}, False
            elif name == "flutter_mcp_tools":
                data, is_err = {"tools": self.manager.mcp_list_tools()}, False
            elif name == "flutter_mcp_call":
                data = self.manager.mcp_call(args["tool"], args.get("arguments"))
                is_err = bool(data.get("isError"))
            elif name == "android_devices":
                data, is_err = list_android_devices(), False
            elif name == "android_boot":
                params = {
                    "avd": args.get("avd"),
                    "headless": bool(args.get("headless", False)),
                    "timeout_s": int(args.get("timeout_s", 180)),
                }
                if bool(args.get("wait", False)):
                    data = self.manager.execute_sync("android.boot", params)
                    is_err = data.get("status") != "succeeded"
                else:
                    queued = self.manager.submit_async("android.boot", params)
                    data = {"task_id": queued["task_id"], "kind": queued["kind"], "status": queued["status"], "poll_tool": "task_status"}
                    is_err = False
            elif name == "android_launch_flutter":
                params = {
                    "repo": args["repo"],
                    "branch": args["branch"],
                    "device_id": args.get("device_id"),
                    "repo_dir": args.get("repo_dir"),
                    "timeout_s": int(args.get("timeout_s", 300)),
                }
                if bool(args.get("wait", False)):
                    data = self.manager.execute_sync("android.launch_flutter", params)
                    is_err = data.get("status") != "succeeded"
                else:
                    queued = self.manager.submit_async("android.launch_flutter", params)
                    data = {"task_id": queued["task_id"], "kind": queued["kind"], "status": queued["status"], "poll_tool": "task_status"}
                    is_err = False
            elif name == "android_ui_tree":
                data = dump_android_ui_tree(device_id=args.get("device_id"), max_nodes=int(args.get("max_nodes", 80)))
                is_err = False
            elif name == "android_interact":
                data = android_interact(
                    action=args["action"],
                    device_id=args.get("device_id"),
                    x=args.get("x"),
                    y=args.get("y"),
                    x2=args.get("x2"),
                    y2=args.get("y2"),
                    text=args.get("text"),
                    keycode=args.get("keycode"),
                    duration_ms=int(args.get("duration_ms", 250)),
                )
                is_err = False
            elif name == "android_screenshot":
                shot = capture_android_screenshot(
                    out_dir=self.manager.artifacts_dir,
                    device_id=args.get("device_id"),
                    name=args.get("name", "android_screen"),
                    max_width=int(args.get("max_width", 540)),
                )
                if bool(args.get("post_to_discord", False)) and self.dashboard is not None:
                    cap = redact_secrets(
                        str(args.get("caption") or f"Android screenshot (`{shot['artifact_name']}`)"),
                        self.manager.extra_secrets,
                    )
                    sent = self.dashboard.rest.send_raw_payload(
                        self.dashboard.channel_id,
                        {"content": cap},
                        files=[shot["path"]],
                        timeout_s=30.0,
                    )
                    shot["discord_message_id"] = str(sent.get("id") or "")
                b64 = shot.pop("base64_data")
                meta_txt = redact_secrets(json.dumps(shot, ensure_ascii=False), self.manager.extra_secrets)
                return {
                    "content": [
                        {"type": "text", "text": meta_txt},
                        {"type": "image", "data": b64, "mimeType": shot["mime"]},
                    ],
                    "isError": False,
                }
            elif name == "repo_list":
                repo = (args.get("repo") or "").strip()
                if not repo:
                    data = {
                        "workspace_mode": "open_workspace" if self.manager.allowlist.open_workspace else "allowlist",
                        "repos": self.manager.allowlist.discover_repos(),
                    }
                else:
                    rdir = self.manager.allowlist.resolve_repo_dir(repo, args.get("repo_dir"))
                    data = repo_list_files(
                        rdir,
                        subdir=args.get("subdir", ""),
                        max_entries=int(args.get("max_entries", 200)),
                    )
                is_err = False
            elif name == "repo_read":
                rdir = self.manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
                data = repo_read_file(
                    rdir,
                    path=args["path"],
                    start_line=int(args.get("start_line", 1)),
                    end_line=int(args["end_line"]) if args.get("end_line") is not None else None,
                    extra_secrets=self.manager.extra_secrets,
                )
                is_err = False
            elif name == "repo_write":
                rdir = self.manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
                data = repo_write_file(
                    rdir,
                    path=args["path"],
                    content=args["content"],
                    branch=args.get("branch"),
                )
                is_err = False
            elif name == "repo_patch":
                rdir = self.manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
                data = repo_apply_patch(
                    rdir,
                    patch=args["patch"],
                    branch=args.get("branch"),
                    extra_secrets=self.manager.extra_secrets,
                )
                is_err = False
            elif name == "repo_git":
                rdir = self.manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
                data = repo_git_op(
                    rdir,
                    action=args["action"],
                    branch=args.get("branch"),
                    message=args.get("message"),
                    paths=args.get("paths"),
                    extra_secrets=self.manager.extra_secrets,
                )
                is_err = False
            elif name == "delegate_agent":
                params = {
                    "repo": args["repo"],
                    "prompt": args["prompt"],
                    "agent": args.get("agent", "agy"),
                    "branch": args.get("branch"),
                    "model": args.get("model"),
                    "timeout_s": int(args.get("timeout_s", 300)),
                    "repo_dir": args.get("repo_dir"),
                }
                if bool(args.get("wait", False)):
                    data = self.manager.execute_sync("agent.delegate", params)
                    is_err = data.get("status") != "succeeded"
                else:
                    queued = self.manager.submit_async("agent.delegate", params)
                    data = {
                        "task_id": queued["task_id"],
                        "kind": queued["kind"],
                        "status": queued["status"],
                        "poll_tool": "task_status",
                    }
                    is_err = False
            elif name == "android_screenrecord":
                act = (args.get("action") or "").strip().lower()
                post_dc = bool(args.get("post_to_discord", True))
                caption = args.get("caption")
                if act == "start":
                    data = start_android_screenrecord(
                        device_id=args.get("device_id"),
                        max_duration_s=int(args.get("max_duration_s", 45)),
                        bit_rate=int(args.get("bit_rate", 1_500_000)),
                        size=args.get("size"),
                        name=args.get("name", "android_rec"),
                    )
                    is_err = False
                elif act == "stop":
                    res = stop_android_screenrecord(
                        out_dir=self.manager.artifacts_dir,
                        recording_id=args.get("recording_id"),
                    )
                    if post_dc and self.dashboard is not None:
                        cap = redact_secrets(
                            str(caption or f"Android screen recording (`{res['artifact_name']}`, {res['duration_s']}s)"),
                            self.manager.extra_secrets,
                        )
                        sent = self.dashboard.rest.send_raw_payload(
                            self.dashboard.channel_id,
                            {"content": cap},
                            files=[res["path"]],
                            timeout_s=60.0,
                        )
                        res["discord_message_id"] = str(sent.get("id") or "")
                    data, is_err = res, False
                elif act == "record_steps":
                    steps = args.get("steps") or []
                    want_wait = bool(args.get("wait", True))
                    if want_wait and isinstance(steps, list) and len(steps) <= 20:
                        res = record_android_steps(
                            out_dir=self.manager.artifacts_dir,
                            steps=steps,
                            device_id=args.get("device_id"),
                            max_duration_s=int(args.get("max_duration_s", 60)),
                            bit_rate=int(args.get("bit_rate", 1_500_000)),
                            name=args.get("name", "android_demo"),
                        )
                        if post_dc and self.dashboard is not None:
                            cap = redact_secrets(
                                str(caption or f"Android demo recording (`{res['artifact_name']}`, {res['steps_executed']} steps, {res['duration_s']}s)"),
                                self.manager.extra_secrets,
                            )
                            sent = self.dashboard.rest.send_raw_payload(
                                self.dashboard.channel_id,
                                {"content": cap},
                                files=[res["path"]],
                                timeout_s=60.0,
                            )
                            res["discord_message_id"] = str(sent.get("id") or "")
                        data, is_err = res, False
                    else:
                        queued = self.manager.submit_async(
                            "android.record_steps",
                            {
                                "steps": steps,
                                "device_id": args.get("device_id"),
                                "max_duration_s": int(args.get("max_duration_s", 60)),
                                "bit_rate": int(args.get("bit_rate", 1_500_000)),
                                "name": args.get("name", "android_demo"),
                            },
                        )
                        data = {
                            "task_id": queued["task_id"],
                            "kind": queued["kind"],
                            "status": queued["status"],
                            "poll_tool": "task_status",
                        }
                        is_err = False
                else:
                    raise ValueError(f"unsupported screenrecord action '{act}' (allowed: start, stop, record_steps)")
            elif name == "dashboard_view":
                if self.dashboard is None:
                    data, is_err = {"error": "Discord live dashboard is not enabled on this server"}, True
                else:
                    data = self.dashboard.set_view(
                        worker_id=args.get("worker_id"),
                        page=int(args["page"]) if args.get("page") is not None else None,
                    )
                    is_err = False
            else:
                data, is_err = {"error": f"unknown MCP tool '{name}'"}, True
        except Exception as e:
            msg = redact_secrets(f"{type(e).__name__}: {e}", self.manager.extra_secrets)
            data, is_err = {"error": msg}, True

        txt = redact_secrets(json.dumps(data, ensure_ascii=False), self.manager.extra_secrets)
        return {"content": [{"type": "text", "text": txt}], "isError": is_err}

    def _make_handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _send_json(self, code: int, obj: Any, extra_headers: dict[str, str] | None = None):
                raw = redact_secrets(
                    json.dumps(obj, ensure_ascii=False), parent.manager.extra_secrets
                ).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                n = int(self.headers.get("Content-Length", "0") or 0)
                if n <= 0:
                    return {}
                raw = self.rfile.read(n).decode("utf-8")
                obj = json.loads(raw)
                if not isinstance(obj, dict):
                    raise ValueError("JSON body must be an object")
                return obj

            def _extract_auth_token(self, allow_query: bool = False) -> str:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer "):
                    return auth[len("Bearer ") :].strip()
                hdr = self.headers.get("X-API-Key", "").strip()
                if hdr:
                    return hdr
                if allow_query:
                    qs = parse_qs(urlparse(self.path).query)
                    vals = qs.get("t") or []
                    if vals:
                        return str(vals[0]).strip()
                return ""

            def _authorized(self) -> bool:
                got = self._extract_auth_token(allow_query=False)
                if not got or not hmac.compare_digest(got, parent.token):
                    self.close_connection = True
                    self._send_json(401, {"error": "unauthorized"}, {"Connection": "close"})
                    return False
                return True

            def _ui_authorized(self) -> bool:
                # Headers may carry the serve token or a UI ticket; the ?t= query (which ends up in
                # browser history, proxy logs and Referer) only ever accepts a short-lived UI ticket.
                hdr = self._extract_auth_token(allow_query=False)
                if hdr:
                    ok = hmac.compare_digest(hdr, parent.token) or verify_ui_ticket(parent.token, hdr)
                else:
                    q = self._extract_auth_token(allow_query=True)
                    ok = bool(q) and verify_ui_ticket(parent.token, q)
                if not ok:
                    self.close_connection = True
                    self._send_json(401, {"error": "unauthorized"}, {"Connection": "close"})
                    return False
                return True

            def _serve_artifact_file(self, name: str):
                if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
                    return self._send_json(400, {"error": "invalid artifact name"})
                real_dir = os.path.realpath(parent.manager.artifacts_dir)
                target = os.path.realpath(os.path.join(real_dir, name))
                if os.path.dirname(target) != real_dir:
                    return self._send_json(400, {"error": "invalid artifact path"})
                if not os.path.isfile(target):
                    return self._send_json(404, {"error": "artifact not found"})
                mime, _ = mimetypes.guess_type(target)
                total = os.path.getsize(target)
                range_hdr = (self.headers.get("Range") or "").strip()
                if range_hdr:
                    m = _RANGE_RE.match(range_hdr)
                    if not m:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    s_str, e_str = m.group(1), m.group(2)
                    if not s_str and not e_str:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if not s_str:
                        suffix = int(e_str)
                        start = max(0, total - suffix)
                        end = total - 1
                    else:
                        start = int(s_str)
                        end = int(e_str) if e_str else total - 1
                        if end >= total:
                            end = total - 1
                    if start >= total or start > end or start < 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    length = end - start + 1
                    with open(target, "rb") as f:
                        f.seek(start)
                        chunk = f.read(length)
                    self.send_response(206)
                    self.send_header("Content-Type", mime or "application/octet-stream")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.end_headers()
                    self.wfile.write(chunk)
                    return

                with open(target, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", mime or "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _accepts_gzip(self) -> bool:
                return "gzip" in (self.headers.get("Accept-Encoding") or "").lower()

            def _serve_dashboard_html(self):
                if not os.path.isfile(_DASHBOARD_HTML_PATH):
                    return self._send_json(500, {"error": "dashboard.html not found"})
                with open(_DASHBOARD_HTML_PATH, encoding="utf-8") as f:
                    html = f.read()
                cfg_json = json.dumps(parent._public_config(), ensure_ascii=False).replace("</", "<\\/")
                html = html.replace("<!--RW_CONFIG-->", f"<script>window.__RW_CONFIG__={cfg_json};</script>", 1)
                raw = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                if self._accepts_gzip():
                    raw = gzip.compress(raw, compresslevel=6)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _serve_discord_sdk(self):
                if not os.path.isfile(_DISCORD_SDK_JS_PATH):
                    return self._send_json(404, {"error": "discord-sdk.mjs not found"})
                raw, is_gz = parent._get_sdk_bytes(self._accepts_gzip())
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Cache-Control", "public, max-age=86400, immutable")
                if is_gz:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _norm_ui_path(self, path: str) -> str:
                if path.startswith("/ui/"):
                    return path[3:]
                return path

            def do_GET(self):
                path = urlparse(self.path).path
                if path in ("/", "/ui", "/ui/"):
                    return self._serve_dashboard_html()
                if path in ("/discord-sdk.mjs", "/ui/discord-sdk.mjs"):
                    return self._serve_discord_sdk()

                ui_path = self._norm_ui_path(path)
                if ui_path == "/api/config":
                    return self._send_json(200, parent._public_config(), {"Cache-Control": "no-store"})
                if ui_path == "/api/state":
                    if not self._ui_authorized():
                        return
                    return self._send_json(200, parent._build_ui_state(), {"Cache-Control": "no-store"})
                if ui_path.startswith("/api/tasks/") and ui_path.endswith("/logs"):
                    if not self._ui_authorized():
                        return
                    tid = unquote(ui_path[len("/api/tasks/") : -len("/logs")])
                    if parent.manager.get_task(tid) is None:
                        return self._send_json(404, {"error": "task not found"})
                    return self._send_json(
                        200,
                        {"task_id": tid, "lines": parent.manager.read_task_log_tail(tid, max_lines=100)},
                        {"Cache-Control": "no-store"},
                    )
                if ui_path.startswith("/artifacts/"):
                    if not self._ui_authorized():
                        return
                    name = unquote(ui_path[len("/artifacts/") :])
                    return self._serve_artifact_file(name)

                if not self._authorized():
                    return
                if path in ("/mcp", "/mcp/"):
                    return self._send_json(405, {"error": "method not allowed"}, {"Allow": "POST, DELETE"})
                if path == "/health":
                    return self._send_json(200, parent.manager.health())
                if path == "/tasks":
                    return self._send_json(200, {"tasks": parent.manager.list_tasks()})
                if path.startswith("/tasks/"):
                    tid = unquote(path[len("/tasks/") :])
                    t = parent.manager.get_task(tid)
                    if t is None:
                        return self._send_json(404, {"error": "task not found"})
                    return self._send_json(200, t)
                self._send_json(404, {"error": "not found"})

            def do_DELETE(self):
                if not self._authorized():
                    return
                path = urlparse(self.path).path
                if path in ("/mcp", "/mcp/"):
                    self.send_response(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._send_json(404, {"error": "not found"})

            def do_POST(self):
                path = urlparse(self.path).path
                ui_path = self._norm_ui_path(path)
                if ui_path == "/api/discord/token":
                    if not parent.discord_activity_enabled():
                        return self._send_json(
                            503,
                            {
                                "error": (
                                    "Discord Activity OAuth2 not configured "
                                    "(set DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, DISCORD_ALLOWED_USER_IDS)"
                                )
                            },
                        )
                    try:
                        body = self._read_json()
                        ex = exchange_discord_activity_code(
                            code=str(body.get("code") or ""),
                            client_id=parent.discord_client_id or "",
                            client_secret=parent.discord_client_secret or "",
                            allowed_user_ids=parent.discord_allowed_user_ids,
                            extra_secrets=parent.manager.extra_secrets,
                        )
                    except PermissionError as e:
                        return self._send_json(403, {"error": str(e)})
                    except ValueError as e:
                        return self._send_json(400, {"error": str(e)})
                    except Exception as e:
                        return self._send_json(502, {"error": f"{type(e).__name__}: {e}"})
                    ui_ticket, exp = mint_ui_ticket(parent.token, ttl_s=14400)
                    return self._send_json(
                        200,
                        {
                            "access_token": ex["access_token"],
                            "ui_ticket": ui_ticket,
                            "expires_at": exp,
                            "user": ex["user"],
                            "initial_state": parent._build_ui_state(),
                        },
                        {"Cache-Control": "no-store"},
                    )
                if ui_path.startswith("/api/"):
                    if not self._ui_authorized():
                        return
                    try:
                        body = self._read_json()
                    except Exception as e:
                        return self._send_json(400, {"error": str(e)})
                    try:
                        if ui_path == "/api/ui-ticket":
                            ui_ticket, exp = mint_ui_ticket(parent.token, ttl_s=14400)
                            return self._send_json(
                                200, {"ui_ticket": ui_ticket, "expires_at": exp}, {"Cache-Control": "no-store"}
                            )
                        if ui_path.startswith("/api/tasks/") and ui_path.endswith("/cancel"):
                            tid = unquote(ui_path[len("/api/tasks/") : -len("/cancel")])
                            t = parent.manager.cancel_task(tid)
                            if t is None:
                                return self._send_json(404, {"error": "task not found"})
                            return self._send_json(200, t)
                        if ui_path == "/api/screenshot":
                            shot = capture_android_screenshot(
                                out_dir=parent.manager.artifacts_dir,
                                device_id=body.get("device_id"),
                                name=body.get("name", f"ui_shot_{int(time.time())}"),
                                max_width=int(body.get("max_width", 720)),
                            )
                            shot.pop("base64_data", None)
                            if bool(body.get("post_to_discord", False)) and parent.dashboard is not None:
                                cap = redact_secrets(
                                    str(body.get("caption") or f"Android screenshot (`{shot['artifact_name']}`)"),
                                    parent.manager.extra_secrets,
                                )
                                sent = parent.dashboard.rest.send_raw_payload(
                                    parent.dashboard.channel_id,
                                    {"content": cap},
                                    files=[shot["path"]],
                                    timeout_s=30.0,
                                )
                                shot["discord_message_id"] = str(sent.get("id") or "")
                            return self._send_json(200, shot)
                        if ui_path == "/api/screenrecord/start":
                            res = start_android_screenrecord(
                                device_id=body.get("device_id"),
                                max_duration_s=int(body.get("max_duration_s", 45)),
                                bit_rate=int(body.get("bit_rate", 1_500_000)),
                                size=body.get("size"),
                                name=body.get("name", f"ui_rec_{int(time.time())}"),
                            )
                            return self._send_json(200, res)
                        if ui_path == "/api/screenrecord/stop":
                            res = stop_android_screenrecord(
                                out_dir=parent.manager.artifacts_dir,
                                recording_id=body.get("recording_id"),
                            )
                            if bool(body.get("post_to_discord", False)) and parent.dashboard is not None:
                                cap = redact_secrets(
                                    str(body.get("caption") or f"Android screen recording (`{res['artifact_name']}`, {res['duration_s']}s)"),
                                    parent.manager.extra_secrets,
                                )
                                sent = parent.dashboard.rest.send_raw_payload(
                                    parent.dashboard.channel_id,
                                    {"content": cap},
                                    files=[res["path"]],
                                    timeout_s=60.0,
                                )
                                res["discord_message_id"] = str(sent.get("id") or "")
                            return self._send_json(200, res)
                        return self._send_json(404, {"error": "not found"})
                    except ValueError as e:
                        return self._send_json(400, {"error": str(e)})
                    except Exception as e:
                        return self._send_json(500, {"error": f"{type(e).__name__}: {e}"})

                if not self._authorized():
                    return
                if path == "/tasks":
                    try:
                        body = self._read_json()
                        kind = body.get("kind") or "compute.run"
                        params = body.get("params") if isinstance(body.get("params"), dict) else body
                        if body.get("wait", False):
                            res = parent.manager.execute_sync(kind, params)
                            return self._send_json(200, res)
                        queued = parent.manager.submit_async(kind, params)
                        return self._send_json(202, queued)
                    except PermissionError as e:
                        return self._send_json(403, {"error": str(e)})
                    except (ValueError, FileNotFoundError, json.JSONDecodeError, KeyError) as e:
                        return self._send_json(400, {"error": str(e)})
                    except Exception as e:
                        return self._send_json(500, {"error": f"{type(e).__name__}: {e}"})

                if path.startswith("/tasks/") and path.endswith("/cancel"):
                    tid = unquote(path[len("/tasks/") : -len("/cancel")])
                    t = parent.manager.cancel_task(tid)
                    if t is None:
                        return self._send_json(404, {"error": "task not found"})
                    return self._send_json(200, t)

                if path in ("/mcp", "/mcp/"):
                    return self._handle_mcp()

                if path == "/":
                    try:
                        body = self._read_json()
                    except Exception as e:
                        return self._send_json(
                            400,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}},
                        )
                    if body.get("jsonrpc") == "2.0":
                        return self._handle_mcp(body)

                self._send_json(404, {"error": "not found"})

            def _handle_mcp(self, req: dict[str, Any] | None = None):
                if req is None:
                    try:
                        req = self._read_json()
                    except Exception as e:
                        return self._send_json(
                            400,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}},
                        )
                has_id = "id" in req and req.get("id") is not None
                rid = req.get("id")
                method = req.get("method", "")
                params = req.get("params") or {}

                if not has_id or method.startswith("notifications/"):
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if method == "ping":
                    print(json.dumps({"event": "mcp_rpc", "method": "ping", "is_error": False}), flush=True)
                    return self._send_json(200, {"jsonrpc": "2.0", "id": rid, "result": {}})

                if method == "initialize":
                    requested = str(params.get("protocolVersion") or "")
                    negotiated = requested if requested in SUPPORTED_MCP_VERSIONS else "2025-06-18"
                    session_id = uuid.uuid4().hex
                    print(
                        json.dumps({"event": "mcp_rpc", "method": "initialize", "protocol": negotiated, "is_error": False}),
                        flush=True,
                    )
                    return self._send_json(
                        200,
                        {
                            "jsonrpc": "2.0",
                            "id": rid,
                            "result": {
                                "protocolVersion": negotiated,
                                "capabilities": {"tools": {}},
                                "serverInfo": {"name": "remote-worker", "version": VERSION},
                            },
                        },
                        extra_headers={"Mcp-Session-Id": session_id},
                    )

                if method == "tools/list":
                    print(json.dumps({"event": "mcp_rpc", "method": "tools/list", "is_error": False}), flush=True)
                    return self._send_json(
                        200,
                        {"jsonrpc": "2.0", "id": rid, "result": {"tools": MCP_TOOLS}},
                    )

                if method == "tools/call":
                    tool_name = params.get("name", "")
                    tool_args = params.get("arguments") or {}
                    result = parent._call_mcp_tool(tool_name, tool_args)
                    print(
                        json.dumps(
                            {
                                "event": "mcp_rpc",
                                "method": "tools/call",
                                "tool": redact_secrets(str(tool_name), parent.manager.extra_secrets),
                                "is_error": bool(result.get("isError")),
                            }
                        ),
                        flush=True,
                    )
                    return self._send_json(200, {"jsonrpc": "2.0", "id": rid, "result": result})

                return self._send_json(
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "error": {"code": -32601, "message": f"Method not found: {method}"},
                    },
                )

        return Handler

    def serve_forever(self):
        self.httpd.serve_forever()

    def start_background(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
            self._thread.start()

    def shutdown(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _discover_agent_pool_workers() -> list[dict[str, Any]]:
    """Best-effort discovery of sibling agent-pool remote workers (zero failure if absent)."""
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates = [
        os.environ.get("AGENT_POOL_BIN") or "",
        os.path.join(os.path.dirname(repo_root), "agent-pool", "dist", "agent-pool"),
    ]
    bin_path = next((c for c in candidates if c and os.path.isfile(c)), None)
    if not bin_path:
        return []
    try:
        proc = subprocess.run([bin_path, "remote", "status", "--json"], capture_output=True, text=True, timeout=3)
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    allowed = raw.get("allowed_repos") or []
    for w in raw.get("workers") or []:
        wid = str(w.get("worker_id") or w.get("id") or "")
        if not wid:
            continue
        freshness = str(w.get("freshness") or "offline").lower()
        active_cnt = int(w.get("active_runs") or 0)
        tasks_mapped = []
        for r in w.get("runs") or []:
            tasks_mapped.append(
                {
                    "task_id": r.get("run_id") or r.get("id") or "-",
                    "kind": r.get("kind") or "remote.run",
                    "status": r.get("state") or r.get("status") or "unknown",
                    "progress": int(r.get("progress") or 0),
                    "step_label": r.get("step_label") or "",
                    "elapsed_s": int(r.get("elapsed_s") or 0),
                }
            )
        out.append(
            {
                "worker_id": wid,
                "host": w.get("host") or wid,
                "provider": w.get("provider") or "remote",
                "status": "busy" if active_cnt > 0 and freshness == "online" else freshness,
                "mem_used_mib": float(w.get("mem_used_mib") or 0.0),
                "mem_total_mib": float(w.get("mem_total_mib") or 0.0),
                "cpu_pct": float(w.get("cpu_pct") or 0.0),
                "active_tasks": active_cnt,
                "allowed_repos": allowed,
                "android_info": {},
                "tasks": tasks_mapped,
            }
        )
    return out


def collect_dashboard_workers(manager: LocalTaskManager, include_agent_pool: bool = True) -> list[dict[str, Any]]:
    """Collect local worker snapshot plus any discovered agent-pool remote workers."""
    health = manager.health()
    android_info = list_android_devices()
    tasks = manager.list_tasks(limit=50)
    active_cnt = int(health.get("active_tasks") or 0)
    workers = [
        {
            "worker_id": health["worker_id"],
            "host": health["host"],
            "provider": "local-mcp",
            "status": "busy" if active_cnt > 0 else "online",
            "mem_used_mib": health["mem_used_mib"],
            "mem_total_mib": health["mem_total_mib"],
            "cpu_pct": health["cpu_pct"],
            "active_tasks": active_cnt,
            "allowed_repos": health["allowed_repos"],
            "android_info": android_info,
            "tasks": tasks,
        }
    ]
    if include_agent_pool:
        seen = {health["worker_id"]}
        for rw in _discover_agent_pool_workers():
            if rw["worker_id"] not in seen:
                workers.append(rw)
                seen.add(rw["worker_id"])
    return workers


class LiveDiscordDashboard:
    """REST-only pinned Discord Components V2 dashboard + 90s slow-task live log watchdog."""

    def __init__(
        self,
        manager: LocalTaskManager,
        bot_token: str,
        channel_id: str,
        interval_s: float = 8.0,
        slow_task_report_s: float = 90.0,
        page_size: int = 5,
        include_agent_pool: bool = True,
        rest_client: DiscordRestClient | None = None,
        public_ui_url: str | None = None,
        ui_ticket_secret: str | None = None,
        ui_ticket_ttl_s: int = 14400,
    ):
        tok = (bot_token or "").strip()
        chan = str(channel_id or "").strip()
        if not tok or not chan:
            raise ValueError("LiveDiscordDashboard requires bot_token and channel_id")
        self.manager = manager
        self.manager.add_secret(tok)
        self.channel_id = chan
        self.interval_s = max(3.0, float(interval_s))
        self.slow_task_report_s = max(0.05, float(slow_task_report_s))
        self.page_size = max(1, min(10, int(page_size)))
        self.include_agent_pool = include_agent_pool
        self.public_ui_url = (public_ui_url or "").strip().rstrip("/") or None
        self.ui_ticket_secret = ui_ticket_secret
        self.ui_ticket_ttl_s = max(60, int(ui_ticket_ttl_s))
        self._ui_ticket: str | None = None
        self._ui_ticket_exp: int = 0
        self.active_worker_id: str = manager.worker_id
        self.page: int = 1
        self.rest = rest_client or DiscordRestClient(tok, extra_secrets=manager.extra_secrets)
        self.state_path = os.path.join(manager.state_dir, "dashboard.json")
        self.message_id: str | None = None
        self._last_sig: str | None = None
        self._last_edit_ts: float = 0.0
        self._reported_at: dict[str, float] = {}
        self._saw_slow: set[str] = set()
        self._notified_done: set[str] = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._load_state()

    def _current_dashboard_url(self) -> str | None:
        if not self.public_ui_url:
            return None
        if not self.ui_ticket_secret:
            return self.public_ui_url
        now = time.time()
        rotate_margin = max(30.0, 0.3 * self.ui_ticket_ttl_s)
        if not self._ui_ticket or (self._ui_ticket_exp - now) < rotate_margin:
            self._ui_ticket, self._ui_ticket_exp = mint_ui_ticket(
                self.ui_ticket_secret, ttl_s=self.ui_ticket_ttl_s, now=now
            )
        sep = "&" if "?" in self.public_ui_url else "?"
        return f"{self.public_ui_url}{sep}t={self._ui_ticket}"

    def set_view(self, worker_id: str | None = None, page: int | None = None) -> dict[str, Any]:
        if worker_id:
            if worker_id != self.active_worker_id:
                self.active_worker_id = worker_id
                self.page = 1
        if page is not None:
            self.page = max(1, int(page))
        res = self.sync_once(force=True)
        return {
            "active_worker_id": self.active_worker_id,
            "page": self.page,
            "message_id": self.message_id,
            "dashboard_url": self._current_dashboard_url(),
            **res,
        }

    def _load_state(self):
        if os.path.isfile(self.state_path):
            try:
                with open(self.state_path, encoding="utf-8") as f:
                    st = json.load(f)
                if str(st.get("channel_id")) == self.channel_id and st.get("message_id"):
                    self.message_id = str(st["message_id"])
            except Exception:
                pass

    def _save_state(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"channel_id": self.channel_id, "message_id": self.message_id}, f)
        os.replace(tmp, self.state_path)

    def _check_slow_tasks(self, tasks: list[dict[str, Any]], now_mono: float) -> int:
        sent_count = 0
        for t in tasks:
            tid = str(t.get("task_id") or "")
            if not tid:
                continue
            status = str(t.get("status") or "")
            elapsed = int(t.get("elapsed_s") or 0)
            if status in ("queued", "running"):
                if elapsed >= self.slow_task_report_s:
                    last_rep = self._reported_at.get(tid, 0.0)
                    if last_rep == 0.0 or (now_mono - last_rep) >= self.slow_task_report_s:
                        tail = self.manager.read_task_log_tail(tid, max_lines=15)
                        card = build_v2_slow_task_report(
                            t,
                            elapsed_s=elapsed,
                            log_tail=tail,
                            next_check_s=int(max(1, round(self.slow_task_report_s))),
                            extra_secrets=self.manager.extra_secrets,
                        )
                        self.rest.send_raw_payload(self.channel_id, card)
                        self._reported_at[tid] = now_mono
                        self._saw_slow.add(tid)
                        sent_count += 1
            elif status in ("succeeded", "failed", "cancelled"):
                if tid not in self._notified_done and (tid in self._saw_slow or elapsed >= self.slow_task_report_s):
                    tail = self.manager.read_task_log_tail(tid, max_lines=15)
                    card = build_v2_slow_task_report(
                        t,
                        elapsed_s=elapsed,
                        log_tail=tail,
                        next_check_s=None,
                        extra_secrets=self.manager.extra_secrets,
                    )
                    self.rest.send_raw_payload(self.channel_id, card)
                    self._notified_done.add(tid)
                    sent_count += 1
        return sent_count

    def sync_once(self, force: bool = False) -> dict[str, Any]:
        workers = collect_dashboard_workers(self.manager, include_agent_pool=self.include_agent_pool)
        local_tasks = workers[0]["tasks"]
        now = time.monotonic()
        watchdog_sent = self._check_slow_tasks(local_tasks, now)

        dash_url = self._current_dashboard_url()
        sig_obj = {
            "active_wid": self.active_worker_id,
            "page": self.page,
            "ui_exp": self._ui_ticket_exp,
            "workers": [
                (
                    w["worker_id"],
                    w["status"],
                    round(w["mem_used_mib"] / 1024.0, 1),
                    [(d.get("id"), d.get("state")) for d in ((w.get("android_info") or {}).get("devices") or [])],
                    [(t.get("task_id"), t.get("status"), t.get("progress")) for t in w["tasks"][:10]],
                )
                for w in workers
            ],
        }
        sig = json.dumps(sig_obj, sort_keys=True)
        if not force and self.message_id and sig == self._last_sig and (now - self._last_edit_ts) < 30.0:
            return {"action": "skipped", "message_id": self.message_id, "watchdog_sent": watchdog_sent}

        payload = build_v2_live_dashboard(
            workers=workers,
            active_worker_id=self.active_worker_id,
            page=self.page,
            page_size=self.page_size,
            extra_secrets=self.manager.extra_secrets,
            dashboard_url=dash_url,
        )
        if self.message_id:
            try:
                self.rest.edit_raw_payload(self.channel_id, self.message_id, payload)
                self._last_sig = sig
                self._last_edit_ts = now
                return {"action": "edited", "message_id": self.message_id, "watchdog_sent": watchdog_sent}
            except Exception as e:
                # Only recreate if Discord explicitly reports the message was deleted (HTTP 404).
                # Never clear message_id on transient network/DNS/5xx/429 errors to avoid spamming.
                if "Discord HTTP 404" in str(e):
                    self.message_id = None
                else:
                    raise

        sent = self.rest.send_raw_payload(self.channel_id, payload)
        self.message_id = str(sent.get("id") or "")
        if not self.message_id:
            raise RuntimeError("Discord did not return message_id for live dashboard")
        self._save_state()
        pinned = False
        try:
            self.rest.pin_message(self.channel_id, self.message_id)
            pinned = True
        except Exception as e:
            err = redact_secrets(str(e), self.manager.extra_secrets)[:200]
            print(json.dumps({"event": "discord_dashboard_pin_failed", "error": err}), flush=True)
        self._last_sig = sig
        self._last_edit_ts = now
        print(
            json.dumps(
                {
                    "event": "discord_dashboard_pinned",
                    "channel_id": self.channel_id,
                    "message_id": self.message_id,
                    "pinned": pinned,
                    "workers": [w["worker_id"] for w in workers],
                }
            ),
            flush=True,
        )
        return {"action": "created", "message_id": self.message_id, "pinned": pinned, "watchdog_sent": watchdog_sent}

    def _loop(self):
        while not self._stop.is_set():
            wait_s = self.interval_s
            try:
                self.sync_once()
            except Exception as e:
                err = redact_secrets(str(e), self.manager.extra_secrets)[:200]
                print(json.dumps({"event": "discord_dashboard_error", "error": err}), flush=True)
                wait_s = max(self.interval_s, 30.0)
            self._stop.wait(wait_s)

    def start(self):
        if self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._loop, name="discord-dashboard", daemon=True)
            self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
