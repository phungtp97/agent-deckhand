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
from hub.store import Store

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
UI_HTML = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui.html")


class _Server(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def artifact_proof(secret: str, wid: str, tid: str, name: str, sha: str) -> str:
    return proof(secret, "artifact", wid, tid, name, sha)


class Hub:
    def __init__(self, cfg: HubConfig, secret: str, store: Store | None = None, notifier: Notifier | None = None):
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
                return self._json(404, {"error": "not found"})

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
                    body = open(UI_HTML, "rb").read()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    return self.wfile.write(body)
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
                want = artifact_proof(hub.secret, wid, tid, name, sha)
                if not (tid and name and wid and sha) or not hmac.compare_digest(self.headers.get("X-Proof", ""), want):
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
        cutoff = time.time() - self.cfg.artifact_ttl_days * 86400
        removed = 0
        for d in os.listdir(self.art_dir):
            p = os.path.join(self.art_dir, d)
            if os.path.isdir(p) and os.path.getmtime(p) < cutoff:
                shutil.rmtree(p, ignore_errors=True)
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
