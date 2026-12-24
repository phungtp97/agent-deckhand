"""Hub transport: worker WebSocket, private HTTP (API, UI, MCP, artifacts), public MCP-only listener.

Listeners (all refuse non-loopback, non-Tailscale binds):

* ``bind:worker_port``   WSS for workers (`/worker`) and `/healthz`.
* ``bind:api_port``      `/mcp`, `/api/*`, `/ui`, artifact upload and download (tailnet only).
* ``127.0.0.1:public_mcp_port`` (optional) serves `/mcp` and nothing else; Tailscale Funnel
  points here so a coordinator outside the tailnet (Muse) can reach the contract and no more.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from hub.config import HubConfig, Principal, is_private_bind
from hub.core import HubState, proof, public_task
from hub.mcp import HubMcp, Notifier
from hub.scheduler import Scheduler, digest
from hub.setup import COOKIE, CSRF_HEADER, SESSION_TTL_S, UI_COOKIE, UI_SESSION_TTL_S, Setup, SetupError, poll_script
from hub.store import Store

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
UI_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")
SETUP_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "setup.html")
SETUP_LOCKED = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>Hub setup</title><body style='font:16px system-ui;max-width:560px;margin:40px auto;padding:0 16px'>"
    "<h1>🔒 Hub setup</h1><p>{msg}</p><p>On the hub, run:</p><pre>./deckhand hub setup-link</pre>"
    "<p>and open the link it prints (one use, valid 10 minutes).</p>"
)

UI_LOCKED = (
    "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
    "<title>deckhand</title><body style='font:16px system-ui;max-width:560px;margin:40px auto;padding:0 16px'>"
    "<h1>🔒 deckhand dashboard</h1><p>{msg}</p><p>In Discord, press 🎛️ <b>control</b> → 🏠 <b>Hub</b> → 📊 <b>Dashboard</b> "
    "(or send <code>@bot ui</code>) and open the link it shows you. It works once and keeps this device signed in for 30 days.</p>"
)

PWA_MANIFEST = {
    "name": "deckhand hub", "short_name": "deckhand", "start_url": "/ui", "display": "standalone",
    "background_color": "#171614", "theme_color": "#1f1d1a",
    "icons": [{"src": "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Crect width='100' "
               "height='100' rx='20' fill='%231f1d1a'/%3E%3Ctext x='50' y='68' font-size='56' text-anchor='middle'%3E⚓%3C/text%3E%3C/svg%3E",
               "sizes": "any", "type": "image/svg+xml"}],
}


def local_token(data_dir: str) -> str:
    """A secret only processes on the hub machine can read (a 0600 file in the data dir): the CLI sends it
    to read /api/state without a browser session."""
    path = os.path.join(data_dir, ".cli-token")
    try:
        with open(path, encoding="utf-8") as f:
            tok = f.read().strip()
            if tok:
                return tok
    except OSError:
        pass
    import secrets as _secrets

    tok = _secrets.token_urlsafe(32)
    os.makedirs(data_dir, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    return tok


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def artifact_proof(secret: str, wid: str, tid: str, name: str, sha: str) -> str:
    return proof(secret, "artifact", wid, tid, name, sha)


class Hub:
    def __init__(self, cfg: HubConfig, secret: str, store: Store | None = None, notifier: Notifier | None = None,
                 config_path: str = "", restart=None):
        for h in (cfg.bind,):
            if not is_private_bind(h):
                raise ValueError(f"refusing to bind '{h}': use 127.0.0.1 or this machine's Tailscale IP")
        self.cfg = cfg
        self.secret = secret
        self.store = store or Store(os.path.join(cfg.data_dir, "hub.sqlite3"))
        self.state = HubState(cfg, self.store, secret)
        self.notifier = notifier or Notifier()
        self.mcp = HubMcp(self.state, self.notifier, digest_fn=lambda h: digest(self.state, h))
        self.art_dir = os.path.join(cfg.data_dir, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)
        self.loop: asyncio.AbstractEventLoop | None = None
        self.sockets: dict[str, Any] = {}
        self._send_locks: dict[str, asyncio.Lock] = {}
        self.http: list[_Server] = []
        self.ws_server = None
        self.state.listeners.append(self._on_event)
        self.scheduler = Scheduler(self.state, cfg.timezone, self._post_default)
        self.config_path = config_path
        self._cfg_mtime = self._mtime()
        self.setup = Setup(self, config_path, restart)

    def _mtime(self) -> float:
        try:
            return os.path.getmtime(self.config_path) if self.config_path else 0.0
        except OSError:
            return 0.0

    # ---- outbox push -------------------------------------------------------------------------
    def _on_event(self, event: str, task: dict[str, Any], extra: dict[str, Any]) -> None:
        if event in ("task.created", "task.dispatched", "task.cancelled", "permission.answered") and task.get("worker_id"):
            self.push(task["worker_id"])

    def push(self, wid: str) -> None:
        loop = self.loop
        if not loop or loop.is_closed():
            return
        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._flush(wid)))

    async def _flush(self, wid: str) -> None:
        ws = self.sockets.get(wid)
        if not ws:
            return
        lock = self._send_locks.setdefault(wid, asyncio.Lock())
        async with lock:
            for oid, cmd in await asyncio.to_thread(self.store.pending, wid):
                try:
                    await ws.send(json.dumps(cmd))
                except Exception:
                    return
                await asyncio.to_thread(self.store.delivered, oid)

    def _post_default(self, text: str) -> None:
        try:
            self.notifier.reply(None, text, [])
        except Exception:
            pass

    # ---- worker websocket --------------------------------------------------------------------
    async def handle_ws(self, ws) -> None:
        nonce = secrets.token_hex(16)
        await ws.send(json.dumps({"type": "challenge", "nonce": nonce}))
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 15))
            welcome = await asyncio.to_thread(self.state.verify_hello, nonce, hello)
        except (PermissionError, KeyError, ValueError, asyncio.TimeoutError):
            await ws.close(4401, "unauthorized")
            return
        wid = hello["worker_id"]
        old = self.sockets.get(wid)
        await ws.send(json.dumps(welcome))
        self.sockets[wid] = ws
        if old is not None and old is not ws:
            try:
                await old.close(4409, "replaced by a newer connection")
            except Exception:
                pass
        await self._flush(wid)
        try:
            async for raw in ws:
                msg = json.loads(raw)
                resp = await asyncio.to_thread(self.state.handle_event, wid, msg)
                if resp:
                    await ws.send(json.dumps(resp))
                if msg.get("type") == "register":
                    await self._flush(wid)
        except Exception:
            pass
        finally:
            if self.sockets.get(wid) is ws:
                self.sockets.pop(wid, None)
                await asyncio.to_thread(self.state.worker_gone, wid)

    def ws_http(self, conn, req):
        u = urlparse(req.path)
        if u.path == "/worker":
            return None
        if u.path == "/healthz":
            return conn.respond(200, "ok\n")
        return conn.respond(404, "not found\n")

    # ---- HTTP --------------------------------------------------------------------------------
    def principal(self, auth: str) -> Principal | None:
        tok = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        m = self._mtime()
        if m != self._cfg_mtime:  # `deckhand hub token add/remove` ran while the hub was up
            self._cfg_mtime = m
            self.cfg.reload_tokens(self.config_path)
        return self.cfg.principal_for_token(tok)

    def make_handler(self, public: bool):
        hub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def _json(self, code: int, obj: Any, headers: dict[str, str] | None = None):
                raw = json.dumps(obj, default=str).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _body(self, limit: int = 4 * 2**20) -> bytes:
                n = int(self.headers.get("Content-Length") or 0)
                if n > limit:
                    raise ValueError("body too large")
                return self.rfile.read(n) if n else b""

            def do_POST(self):
                u = urlparse(self.path)
                if u.path.rstrip("/") == "/mcp":
                    return self._mcp()
                if public:
                    return self._json(404, {"error": "not found"})
                if u.path == "/api/join":
                    return self._setup_call(lambda b: hub.setup.redeem_join(str(b.get("code") or "")), need_session=False)
                if u.path.startswith("/api/setup/"):
                    action = u.path[len("/api/setup/"):]
                    host = self.headers.get("Host", "")
                    calls = {
                        "join": lambda b: hub.setup.new_join(b, host),
                        "revoke": lambda b: hub.setup.revoke_worker(str(b.get("worker_id") or "")),
                        "shared": lambda b: hub.setup.set_shared(bool(b.get("allow"))),
                        "token": lambda b: hub.setup.add_token(b),
                        "token_repos": lambda b: hub.setup.set_token_repos(b),
                        "instructions": lambda b: hub.setup.instructions(str(b.get("name") or "")),
                        "token_remove": lambda b: hub.setup.remove_token(str(b.get("name") or "")),
                        "brief": lambda b: hub.setup.brief(b),
                        "coordinator_test": lambda b: hub.setup.coordinator_test(b),
                        "funnel": lambda b: hub.setup.funnel(),
                        "discord_invite": lambda b: hub.setup.discord_invite(),
                        "update": lambda b: hub.setup.update(bool(b.get("check"))),
                    }
                    if action in calls:
                        return self._setup_call(calls[action])
                return self._json(404, {"error": "not found"})

            def _setup_call(self, fn, need_session: bool = True):
                if need_session:
                    # the cookie proves who you are; the custom header proves the call comes from the page itself
                    if not hub.setup.session_ok(self.headers.get("Cookie", "")) or self.headers.get(CSRF_HEADER) != "1":
                        return self._json(401, {"error": "setup session missing or expired: run `deckhand hub setup-link`"})
                try:
                    body = json.loads(self._body(64 * 1024) or b"{}")
                    if not isinstance(body, dict):
                        raise ValueError("expected a JSON object")
                    return self._json(200, fn(body))
                except (SetupError, ValueError) as e:
                    return self._json(400, {"error": str(e)})

            def _html(self, code: int, body: bytes, headers: dict[str, str] | None = None):
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Referrer-Policy", "no-referrer")
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(body)

            def _setup_page(self, u):
                link = parse_qs(u.query).get("t", [""])[0]
                if link:
                    sess = hub.setup.open_session(link)
                    if not sess:
                        return self._html(403, SETUP_LOCKED.format(msg="This link was already used or has expired.").encode())
                    # Serve the page right here (no redirect): a link clicked in another app is a
                    # cross-site navigation, and browsers drop SameSite cookies on its redirect.
                    with open(SETUP_HTML, "rb") as f:
                        return self._html(200, f.read(), {
                            "Set-Cookie": f"{COOKIE}={sess}; Max-Age={SESSION_TTL_S}; Path=/; HttpOnly; SameSite=Lax"})
                if not hub.setup.session_ok(self.headers.get("Cookie", "")):
                    return self._html(401, SETUP_LOCKED.format(msg="You need a fresh setup link.").encode())
                if u.path == "/setup/coordinator-poll.py":
                    body = poll_script()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/x-python; charset=utf-8")
                    self.send_header("Content-Disposition", "attachment; filename=coordinator-poll.py")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
                with open(SETUP_HTML, "rb") as f:
                    return self._html(200, f.read())

            def _mcp(self):
                p = hub.principal(self.headers.get("Authorization", ""))
                if not p:
                    return self._json(401, {"error": "missing or invalid bearer token"}, {"WWW-Authenticate": "Bearer"})
                try:
                    req = json.loads(self._body() or b"{}")
                except Exception as e:
                    return self._json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}})
                if isinstance(req, list):
                    return self._json(400, {"error": "batch requests are not supported"})
                code, body, headers = hub.mcp.handle_rpc(req, p)
                if body is None:
                    self.send_response(code)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                return self._json(code, body, headers)

            def do_GET(self):
                if public:
                    return self._json(404, {"error": "not found"})
                u = urlparse(self.path)
                if u.path in ("/", "/ui"):
                    extra = {}
                    link = parse_qs(u.query).get("t", [""])[0]
                    if link:
                        sess = hub.setup.open_ui_session(link)
                        if not sess:
                            return self._html(403, UI_LOCKED.format(msg="This link was already used or has expired.").encode())
                        extra["Set-Cookie"] = f"{UI_COOKIE}={sess}; Max-Age={UI_SESSION_TTL_S}; Path=/; HttpOnly; SameSite=Lax"
                    elif not hub.setup.ui_ok(self.headers.get("Cookie", "")):
                        return self._html(401, UI_LOCKED.format(msg="This device isn't signed in.").encode())
                    with open(UI_HTML, "rb") as f:
                        return self._html(200, f.read(), extra)
                if u.path == "/manifest.webmanifest":
                    raw = json.dumps(PWA_MANIFEST).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/manifest+json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    return self.wfile.write(raw)
                cli = hmac.compare_digest(self.headers.get("X-Deckhand-Local", ""), local_token(hub.cfg.data_dir))  # `deckhand hub status`
                if u.path.startswith(("/api/latency", "/api/state", "/api/task/", "/api/audit")) and not cli and \
                        not hub.setup.ui_ok(self.headers.get("Cookie", "")):
                    return self._json(401, {"error": "sign in: open a dashboard link from Discord (@bot ui)"})
                if u.path == "/api/audit":
                    return self._json(200, hub.audit(int(parse_qs(u.query).get("limit", ["200"])[0])))
                if u.path in ("/setup", "/setup/coordinator-poll.py"):
                    return self._setup_page(u)
                if u.path == "/api/setup/state":
                    if not hub.setup.session_ok(self.headers.get("Cookie", "")):
                        return self._json(401, {"error": "setup session missing or expired"})
                    return self._json(200, hub.setup.state())
                if u.path == "/api/latency":
                    days = float(parse_qs(u.query).get("days", ["7"])[0])
                    return self._json(200, hub.store.latency_summary(days))
                if u.path == "/api/state":
                    return self._json(200, hub.ui_state())
                if u.path.startswith("/api/task/"):
                    try:
                        return self._json(200, hub.state.task_log(u.path.split("/")[-1], 200))
                    except KeyError:
                        return self._json(404, {"error": "unknown task"})
                if u.path.startswith("/artifacts/"):
                    return self._artifact(u.path)
                if u.path == "/healthz":
                    return self._json(200, {"ok": True})
                return self._json(404, {"error": "not found"})

            def do_PUT(self):
                if public:
                    return self._json(404, {"error": "not found"})
                u = urlparse(self.path)
                if u.path != "/artifacts":
                    return self._json(404, {"error": "not found"})
                q = parse_qs(u.query)
                tid, name = q.get("task_id", [""])[0], _SAFE_NAME.sub("_", q.get("name", [""])[0])[:120]
                wid, sha = self.headers.get("X-Worker-Id", ""), self.headers.get("X-Sha256", "").lower()
                key = hub.state.secret_for(wid) if wid else None
                want = artifact_proof(key, wid, tid, name, sha) if key else ""
                if not (tid and name and wid and sha and want) or not hmac.compare_digest(self.headers.get("X-Proof", ""), want):
                    return self._json(401, {"error": "bad artifact proof"})
                t = hub.store.task(tid)
                if not t or t["worker_id"] != wid:
                    return self._json(403, {"error": "task does not belong to this worker"})
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > hub.cfg.artifact_max_mb * 2**20:
                    return self._json(413, {"error": "empty or too large"})
                d = os.path.join(hub.art_dir, tid)
                os.makedirs(d, exist_ok=True)
                h = hashlib.sha256()
                fd, tmp = tempfile.mkstemp(dir=d)
                with os.fdopen(fd, "wb") as f:
                    left = n
                    while left:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        h.update(chunk)
                        f.write(chunk)
                        left -= len(chunk)
                if h.hexdigest() != sha:
                    os.unlink(tmp)
                    return self._json(400, {"error": "sha256 mismatch"})
                dst = os.path.join(d, name)
                os.replace(tmp, dst)
                art = {
                    "name": name,
                    "kind": self.headers.get("X-Kind") or _kind(name),
                    "size": n,
                    "sha256": sha,
                    "path": dst,
                    "url": f"{hub.cfg.private_base_url.rstrip('/')}/artifacts/{quote(tid)}/{quote(name)}",
                }
                hub.state.add_artifact(tid, wid, art)
                return self._json(200, {"ok": True, "url": art["url"]})

            def _artifact(self, path: str):
                parts = [unquote(x) for x in path.split("/")[2:]]
                if len(parts) != 2 or any(_SAFE_NAME.sub("_", x) != x or x in ("", ".", "..") for x in parts):
                    return self._json(404, {"error": "not found"})
                fp = os.path.join(hub.art_dir, *parts)
                if not os.path.isfile(fp):
                    return self._json(404, {"error": "not found"})
                size = os.path.getsize(fp)
                start, end, code = 0, size - 1, 200
                m = _RANGE_RE.match(self.headers.get("Range", "") or "")
                if m and size:
                    a, b = m.groups()
                    if a == "" and b:
                        start, end = max(0, size - int(b)), size - 1
                    else:
                        start, end = int(a or 0), min(size - 1, int(b) if b else size - 1)
                    if start > end:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    code = 206
                self.send_response(code)
                self.send_header("Content-Type", _mime(fp))
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(end - start + 1))
                if code == 206:
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                self.end_headers()
                with open(fp, "rb") as f:
                    f.seek(start)
                    left = end - start + 1
                    while left:
                        chunk = f.read(min(1 << 20, left))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        left -= len(chunk)

        return H

    def audit(self, limit: int = 200) -> list[dict[str, Any]]:
        """Who did what: tasks started (by whom, from where), approvals, pushes, coordinator replies, chain steps."""
        st, limit = self.store, max(1, min(limit, 1000))
        out: list[dict[str, Any]] = []
        for t in st.q("SELECT task_id, kind, repo, principal, origin, params, created_at FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,)):
            o, p = t["origin"] or {}, t["params"] or {}
            what = (f"started {p.get('agent', 'agy')} on {t['repo']}: {str(p.get('prompt') or '')[:120]}" if t["kind"] == "agent.run"
                    else f"{t['kind']} {p.get('name') or p.get('action') or ''}".strip())
            out.append({"at": t["created_at"], "who": f"{t['principal']} via {o.get('via', '?')}", "task_id": t["task_id"], "what": what})
        labels = {"reply": "replied", "ack": "acknowledged", "task.permission_done": "approval", "chain": "next step started",
                  "unblocked": "unblocked"}
        for e in st.q(f"SELECT task_id, type, body, ts FROM events WHERE type IN ({','.join('?' * len(labels))}) "
                      "ORDER BY id DESC LIMIT ?", (*labels, limit)):
            b = e["body"] if isinstance(e["body"], dict) else {}
            detail = {"reply": str(b.get("text") or "")[:120], "ack": str(b.get("emoji") or ""),
                      "task.permission_done": str(b.get("outcome") or ""), "chain": str(b.get("next") or ""),
                      "unblocked": str(b.get("note") or "")}.get(e["type"], "")
            out.append({"at": e["ts"], "who": str(b.get("by") or ("coordinator" if e["type"] in ("reply", "ack") else "hub")),
                        "task_id": e["task_id"] or "", "what": f"{labels[e['type']]}: {detail}".rstrip(": ")})
        out.sort(key=lambda x: x["at"], reverse=True)
        return out[:limit]

    def ui_state(self) -> dict[str, Any]:
        st = self.store
        last = float(st.meta_get("coordinator_last_poll", "0") or 0)
        return {
            "now": time.time(),
            "workers": self.state.workers_view(),
            "tasks": [public_task(t) for t in st.tasks(limit=40)],
            "blocked": [public_task(t) for t in self.state.blocked()],
            "inbox_waiting": [{"id": r["id"], "from": r["author_name"], "text": r["content"][:200], "created_at": r["created_at"]}
                              for r in st.inbox_waiting()],
            "coordinator": {"name": st.meta_get("coordinator_name", ""), "last_poll": last},
            "schedules": st.q("SELECT id,name,cron,enabled,last_fired FROM schedules"),
        }

    # ---- lifecycle ---------------------------------------------------------------------------
    def start_http(self) -> None:
        srv = _Server((self.cfg.bind, self.cfg.api_port), self.make_handler(public=False))
        self.http.append(srv)
        if self.cfg.public_mcp:
            self.http.append(_Server(("127.0.0.1", self.cfg.public_mcp_port), self.make_handler(public=True)))
        for s in self.http:
            threading.Thread(target=s.serve_forever, daemon=True).start()

    @property
    def api_port(self) -> int:
        return self.http[0].server_address[1] if self.http else self.cfg.api_port

    async def background(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(15)
            n += 1
            try:
                await asyncio.to_thread(self.state.sweep)
                await asyncio.to_thread(self.scheduler.tick)
                if n % 240 == 0:
                    await asyncio.to_thread(self.cleanup_artifacts)
            except Exception as e:
                print(json.dumps({"event": "hub_background_error", "error": repr(e)}), flush=True)

    def cleanup_artifacts(self) -> int:
        """Folders older than artifact_ttl_days go; then, while all of them take more than artifact_total_mb,
        the oldest go first (the hub's disk is small)."""
        cutoff = time.time() - self.cfg.artifact_ttl_days * 86400
        removed = 0
        dirs = []
        for d in os.listdir(self.art_dir):
            p = os.path.join(self.art_dir, d)
            if not os.path.isdir(p):
                continue
            if os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
                removed += 1
            else:
                size = sum(os.path.getsize(os.path.join(r, f)) for r, _, fs in os.walk(p) for f in fs
                           if os.path.isfile(os.path.join(r, f)))
                dirs.append((os.path.getmtime(p), size, p))
        cap = int(self.cfg.artifact_total_mb or 0) * 2**20
        total = sum(x[1] for x in dirs)
        for _, size, p in sorted(dirs):
            if not cap or total <= cap:
                break
            shutil.rmtree(p, ignore_errors=True)
            total -= size
            removed += 1
        return removed

    async def serve(self, ready: asyncio.Event | None = None, extra: list | None = None) -> None:
        import websockets

        self.loop = asyncio.get_running_loop()
        self.start_http()
        async with websockets.serve(self.handle_ws, self.cfg.bind, self.cfg.worker_port, process_request=self.ws_http,
                                    max_size=16 * 2**20, ping_interval=20, ping_timeout=20) as srv:
            self.ws_server = srv
            print(json.dumps({
                "event": "hub_listening",
                "worker_url": f"ws://{self.cfg.bind}:{srv.sockets[0].getsockname()[1]}/worker",
                "api": f"http://{self.cfg.bind}:{self.api_port}",
                "public_mcp": f"http://127.0.0.1:{self.cfg.public_mcp_port}/mcp" if self.cfg.public_mcp else None,
            }), flush=True)
            tasks = [asyncio.create_task(self.background())] + [asyncio.create_task(c) for c in (extra or [])]
            if ready:
                ready.set()
            try:
                await asyncio.Future()
            finally:
                for t in tasks:
                    t.cancel()

    def shutdown(self) -> None:
        for s in self.http:
            s.shutdown()
            s.server_close()
        self.http = []


def _kind(name: str) -> str:
    n = name.lower()
    if n.endswith((".mp4", ".webm", ".mov")):
        return "video"
    if n.endswith((".png", ".jpg", ".jpeg", ".webp")):
        return "screenshot"
    return "file"


def _mime(path: str) -> str:
    import mimetypes

    return mimetypes.guess_type(path)[0] or "application/octet-stream"
