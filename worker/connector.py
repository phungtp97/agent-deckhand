#!/usr/bin/env python3
"""Worker connector v1.1: outbound-only WebSocket client linking remote-worker to agent-pool."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import platform
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from urllib.parse import urlparse

import psutil
import websockets

from worker.annotate import annotate_bug_screenshot
from worker.compute import COMPUTE_PRESETS, run_compute_preset
from worker.guards import redact_secrets
from worker.sdlc import prepare_branch, push_non_protected, run_pipeline

VERSION = "0.2.0"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PY = os.path.join(ROOT, "mcp", "server.py")
STREAMER_PY = os.path.join(ROOT, "stream", "streamer.py")
MAX_RESULT_BYTES = 256 * 1024


def proof(secret: str, *parts: str) -> str:
    return hmac.new(secret.encode(), "|".join(parts).encode(), hashlib.sha256).hexdigest()


def cg_read(path: str):
    try:
        v = open(path, encoding="utf-8").read().strip()
        return None if v == "max" else int(v)
    except Exception:
        return None


def _resolve_connect_targets(url: str) -> list[str | None]:
    """Resolve multi-IP DNS candidates for wss:// endpoints so Funnel TLS failover cycles cleanly."""
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if parsed.scheme != "wss" or not host or host.lower() == "localhost":
        return [None]
    try:
        ipaddress.ip_address(host)
        return [None]
    except ValueError:
        pass
    port = parsed.port or 443
    ips: list[str] = []
    try:
        for _, _, _, _, sa in socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM):
            ip = sa[0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips if ips else [None]



def lan_interfaces() -> list[dict[str, str]]:
    """This machine's LAN interfaces (MAC, IPv4, netmask) so another worker on the same network can wake it (Wake-on-LAN)."""
    import socket

    out = []
    try:
        for name, addrs in psutil.net_if_addrs().items():
            if name.startswith(("lo", "utun", "tailscale", "awdl", "llw", "bridge", "docker", "veth", "gif", "stf", "anpi", "ap")):
                continue
            mac = next((a.address for a in addrs if a.family == psutil.AF_LINK), "")
            v4 = next((a for a in addrs if a.family == socket.AF_INET), None)
            if mac and v4 and not v4.address.startswith(("100.", "169.254.")) and mac != "00:00:00:00:00:00":
                out.append({"if": name, "mac": mac.lower().replace("-", ":"), "ip": v4.address, "netmask": v4.netmask or "255.255.255.0"})
    except Exception:
        pass
    return out[:4]

class McpStdio:
    """Local MCP server (mcp/server.py) driven over stdio. Calls are serialized."""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.next_id = 1

    def _ensure(self):
        if self.proc is None or self.proc.poll() is not None:
            self.proc = subprocess.Popen(
                [sys.executable, SERVER_PY],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
            self.proc.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 0,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {},
                            "clientInfo": {"name": "remote-worker", "version": VERSION},
                        },
                    }
                )
                + "\n"
            )
            self.proc.stdin.flush()
            self.proc.stdout.readline()
            self.proc.stdin.write(
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
            )
            self.proc.stdin.flush()

    def rpc(self, method: str, params=None):
        with self.lock:
            self._ensure()
            rid = self.next_id
            self.next_id += 1
            req = {"jsonrpc": "2.0", "id": rid, "method": method}
            if params is not None:
                req["params"] = params
            self.proc.stdin.write(json.dumps(req) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("MCP server closed stdout")
            resp = json.loads(line)
            if "error" in resp:
                raise RuntimeError(f"MCP error: {resp['error']}")
            return resp["result"]

    def list_tools(self):
        return self.rpc("tools/list")["tools"]

    def call(self, name: str, arguments):
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()


def compact_mcp_result(res, extra_secrets: tuple[str, ...] = ()):
    """Drop inline base64 images / oversize payloads and redact secrets."""
    out = json.loads(json.dumps(res))
    for c in out.get("content", []):
        if c.get("type") == "image" and len(c.get("data", "")) > 1024:
            c["data"] = f"<{len(c['data'])} base64 chars omitted; use output_path>"
        if c.get("type") == "text":
            txt = redact_secrets(c.get("text", ""), extra_secrets)
            if len(txt) > MAX_RESULT_BYTES:
                txt = txt[:MAX_RESULT_BYTES] + "...<truncated>"
            c["text"] = txt
    return out


class Worker:
    def __init__(
        self,
        url: str,
        worker_id: str,
        secret: str,
        state_dir: str,
        hb_interval: float = 2.0,
        mode: str = "attached",
        extra_secrets: list[str] | None = None,
        allow_repos: list[str] | None = None,
        repos_root: str | None = None,
    ):
        self.url, self.worker_id, self.secret = url, worker_id, secret
        self.hb_interval = hb_interval
        self.mode = mode  # "attached" disables internal Discord/scheduler plugins
        self.extra_secrets = tuple(extra_secrets or ())
        self.state_dir = state_dir
        os.makedirs(state_dir, exist_ok=True)
        self.state_path = os.path.join(state_dir, f"{worker_id}.session.json")
        from worker.watch import WorkerWatch

        self.watch = WorkerWatch(state_dir, worker_id)
        self.alerts_on = False
        self.approvals_on = False  # the hub relays ACP permission questions (welcome feature "permission")
        st = {}
        try:
            st = json.load(open(self.state_path, encoding="utf-8"))
        except Exception:
            pass
        self.session_id = st.get("session_id") or uuid.uuid4().hex
        self.seq = st.get("seq", 0)
        self.unacked = deque()
        self.tasks = {}
        self.finished = {}
        self.mcp = McpStdio()
        self.streamers = {}
        self.ws = None
        self.reconnects = 0
        self.stop = asyncio.Event()
        # Lazy: worker.executor imports this module, and hubtasks imports worker.executor.
        from worker.hubtasks import HubToolbox, allowlist_from_env, hub_api_base

        self.toolbox = HubToolbox(
            worker_id, state_dir, allowlist_from_env(allow_repos, repos_root), (*self.extra_secrets, secret)
        )
        self.api_base = hub_api_base(url)
        self.toolbox.api_base = self.api_base  # files the user sent with a task are fetched from the hub
        self._save()

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"session_id": self.session_id, "seq": self.seq}, f)
        os.replace(tmp, self.state_path)

    def _redact_obj(self, obj):
        if isinstance(obj, str):
            return redact_secrets(obj, self.extra_secrets)
        if isinstance(obj, list):
            return [self._redact_obj(x) for x in obj]
        if isinstance(obj, dict):
            return {k: self._redact_obj(v) for k, v in obj.items()}
        return obj

    def _ssh_public_metadata(self) -> tuple[str | None, str | None]:
        pub_path = os.path.join(self.state_dir, "ssh", f"{self.worker_id}_ed25519.pub")
        if not os.path.isfile(pub_path):
            return None, None
        pub = open(pub_path, encoding="utf-8").read().strip()
        try:
            fp = subprocess.check_output(["ssh-keygen", "-lf", pub_path], text=True).strip()
            fp = fp.split()[1] if len(fp.split()) >= 2 else fp
        except Exception:
            fp = None
        return pub, fp

    # ---- events -----------------------------------------------------------------------------
    async def emit(self, typ: str, **body):
        self.seq += 1
        safe_body = self._redact_obj(body)
        msg = {"type": typ, "seq": self.seq, "ts": time.time(), "worker_id": self.worker_id, **safe_body}
        self.unacked.append((self.seq, msg))
        if len(self.unacked) > 5000:
            self.unacked.popleft()
        self._save()
        await self._send(msg)

    async def log(self, level: str, message: str, **fields):
        await self.emit("log", level=level, message=message, fields=fields)

    async def _send(self, msg):
        ws = self.ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps(msg))
        except Exception:
            pass

    # ---- resource monitor -----------------------------------------------------------------------
    def resources(self):
        vm = psutil.virtual_memory()
        cur = cg_read("/sys/fs/cgroup/memory.current")
        mem_used = cur if cur is not None else vm.used
        mx = cg_read("/sys/fs/cgroup/memory.max") or vm.total
        me = psutil.Process()
        rss = 0
        try:
            for p in [me] + me.children(recursive=True):
                try:
                    rss += p.memory_info().rss
                except psutil.Error:
                    pass
        except psutil.Error:
            pass
        du = psutil.disk_usage("/")
        return {
            "cpu_percent": psutil.cpu_percent(interval=None),
            "load1": os.getloadavg()[0],
            "ncpu": os.cpu_count(),
            "mem_cgroup_current_mib": round(mem_used / 2**20, 1),
            "mem_limit_mib": round(mx / 2**20, 1),
            "subtree_rss_mib": round(rss / 2**20, 1),
            "disk_free_gib": round(du.free / 2**30, 1),
        }

    def capabilities(self):
        try:
            tools = [t["name"] for t in self.mcp.list_tools()]
        except Exception:
            tools = []
        ssh_pub, ssh_fp = self._ssh_public_metadata()
        return {
            "worker_version": VERSION,
            "mode": self.mode,
            "hostname": platform.node(),
            "os": platform.platform(),
            "python": platform.python_version(),
            "ssh_public_key": ssh_pub,
            "ssh_fingerprint": ssh_fp,
            "task_kinds": [
                "mcp.call",
                "mcp.sequence",
                "sdlc.run",
                "compute.run",
                "bug.annotate",
                "sleep",
                "stream.start",
                "stream.stop",
                "tool.call",
                "agent.run",
                "worker.control",
            ],
            "compute_presets": sorted(COMPUTE_PRESETS),
            "rpc_methods": ["mcp.list_tools", "mcp.call", "worker.status"],
            "mcp_tools": tools,
            "features": {
                "display": "xvfb+software-gl",
                "gpu": False,
                "kvm": os.path.exists("/dev/kvm"),
                "streaming": os.path.exists(STREAMER_PY),
                "discord_plugin_enabled": self.mode == "standalone",
            },
            "resources": self.resources(),
            "lan": lan_interfaces(),
            **self._hub_caps(),
        }

    def _hub_caps(self) -> dict:
        try:
            return self.toolbox.capabilities()
        except Exception as e:
            return {"hub_caps_error": redact_secrets(str(e), self.extra_secrets)}

    async def _upload(self, tid: str, path: str):
        try:
            from worker.hubtasks import upload_artifact

            out = await asyncio.to_thread(upload_artifact, self.api_base, self.secret, self.worker_id, tid, path)
            await self.log("info", f"artifact uploaded: {os.path.basename(path)}", url=out.get("url"))
        except Exception as e:
            await self.log("warn", f"artifact upload failed for {os.path.basename(path)}: {redact_secrets(str(e), self.extra_secrets)}")

    # ---- connection loop ------------------------------------------------------------------------
    async def run(self):
        asyncio.create_task(self._watch_loop())
        backoff = 0.5
        ip_idx = 0
        while not self.stop.is_set():
            targets = await asyncio.to_thread(_resolve_connect_targets, self.url)
            target_ip = targets[ip_idx % len(targets)]
            ip_idx += 1
            connect_kwargs = {
                "max_size": 16 * 2**20,
                "open_timeout": 10,
                "ping_interval": 10,
                "ping_timeout": 10,
            }
            if target_ip is not None:
                connect_kwargs["host"] = target_ip
            try:
                async with websockets.connect(self.url, **connect_kwargs) as ws:
                    await self._session(ws)
                    backoff = 0.5
            except (OSError, websockets.WebSocketException, asyncio.TimeoutError) as e:
                self.ws = None
                via = f" via {target_ip}" if target_ip else ""
                print(
                    f"[worker] disconnected{via}: {type(e).__name__}: {e}; retry in {backoff:.1f}s",
                    file=sys.stderr,
                    flush=True,
                )
            except Exception as e:
                self.ws = None
                print(f"[worker] error {e!r}", file=sys.stderr, flush=True)
            self.ws = None
            if self.stop.is_set():
                break
            self.reconnects += 1
            if len(targets) > 1 and backoff == 0.5:
                # Immediately try next Funnel ingress IP once before backing off
                await asyncio.sleep(0.1)
                backoff = 1.0
            else:
                await asyncio.sleep(backoff * (0.8 + 0.4 * secrets.randbelow(100) / 100))
                backoff = min(backoff * 2, 15)

    async def _session(self, ws):
        ch = json.loads(await ws.recv())
        assert ch["type"] == "challenge"
        cnonce = secrets.token_hex(16)
        await ws.send(
            json.dumps(
                {
                    "type": "hello",
                    "worker_id": self.worker_id,
                    "session_id": self.session_id,
                    "cnonce": cnonce,
                    "proof": proof(self.secret, ch["nonce"], self.worker_id, self.session_id),
                    "running_tasks": list(self.tasks),
                    "finished_tasks": list(self.finished),
                    "reconnects": self.reconnects,
                }
            )
        )
        wl = json.loads(await ws.recv())
        self.alerts_on = "worker.alert" in (wl.get("features") or [])
        self.approvals_on = "permission" in (wl.get("features") or [])
        if wl.get("type") != "welcome" or not hmac.compare_digest(
            wl.get("proof", ""), proof(self.secret, "orch", cnonce)
        ):
            raise websockets.WebSocketException("orchestrator authentication failed")
        acked = wl["worker_acked_seq"]
        while self.unacked and self.unacked[0][0] <= acked:
            self.unacked.popleft()
        # Live events must not overtake the replay: until every buffered event is sent in
        # order, self.ws stays None so new events only queue in self.unacked.
        caps = await asyncio.to_thread(self.capabilities)
        await ws.send(json.dumps({"type": "register", "worker_id": self.worker_id, "capabilities": caps}))
        sent = acked
        while True:
            pending = [m for s, m in list(self.unacked) if s > sent]
            if not pending:
                break
            for m in pending:
                await ws.send(json.dumps({**m, "replayed": True}))
                sent = m["seq"]
        self.ws = ws  # no await between the empty check and this line
        # Agent runs an earlier process started (update, restart, crash) keep going in tmux:
        # watch them again so their logs and results still reach the hub.
        for a in wl.get("adopt") or []:
            tid = a.get("task_id")
            if tid and tid not in self.tasks and tid not in self.finished and a.get("kind") == "agent.run":
                self.tasks[tid] = asyncio.create_task(self._run_task(tid, "agent.run", a.get("params") or {}, adopt=True))
        await self.emit(
            "status.sync",
            state="running" if self.tasks else "idle",
            running_tasks=list(self.tasks),
            resumed=bool(wl.get("resumed")),
            resumed_from_pause=bool(wl.get("resumed") or self.reconnects > 0),
            reconnects=self.reconnects,
            resources=await asyncio.to_thread(self.resources),
        )
        await self.log(
            "info",
            "session established",
            resumed=wl.get("resumed"),
            replayed=len(self.unacked),
            reconnects=self.reconnects,
        )
        hb = asyncio.create_task(self._heartbeat())
        try:
            async for raw in ws:
                await self._handle(json.loads(raw))
        finally:
            hb.cancel()
            self.ws = None

    async def _watch_loop(self, every_s: float = 30.0):
        """Startup + periodic WorkerWatch checks; alerts go out as `worker.alert` (only to a hub that wants them)."""
        first = True
        while not self.stop.is_set():
            if self.alerts_on:
                try:
                    found = await asyncio.to_thread(self.watch.started if first else self.watch.check)
                    first = False
                    for a in found:
                        await self.emit("worker.alert", **a)
                except Exception as e:
                    await self.log("warn", f"watch check failed: {type(e).__name__}")
            await asyncio.sleep(every_s if not first else 2.0)

    async def _heartbeat(self):
        last_wall = time.time()
        last_mono = time.monotonic()
        sync_interval = max(self.hb_interval * 5, 10.0)
        last_sync_mono = last_mono
        while True:
            now_wall = time.time()
            now_mono = time.monotonic()
            wall_drift = (now_wall - last_wall) - (now_mono - last_mono)
            resumed_from_pause = wall_drift > 10.0
            last_wall, last_mono = now_wall, now_mono
            res = self.resources()
            if resumed_from_pause or (now_mono - last_sync_mono) >= sync_interval:
                last_sync_mono = now_mono
                await self.emit(
                    "status.sync",
                    state="running" if self.tasks else "idle",
                    running_tasks=list(self.tasks),
                    resumed_from_pause=resumed_from_pause,
                    reconnects=self.reconnects,
                    resources=res,
                )
            await self._send(
                {
                    "type": "heartbeat",
                    "ts": now_wall,
                    "worker_id": self.worker_id,
                    "seq": self.seq,
                    "running_tasks": list(self.tasks),
                    "resources": res,
                }
            )
            await asyncio.sleep(self.hb_interval)

    # ---- command handling ---------------------------------------------------------------------
    async def _handle(self, m):
        t = m.get("type")
        if t == "ack":
            while self.unacked and self.unacked[0][0] <= m["seq"]:
                self.unacked.popleft()
        elif t == "task.submit":
            tid = m["task_id"]
            if tid in self.tasks or tid in self.finished:
                return
            self.tasks[tid] = asyncio.create_task(self._run_task(tid, m["kind"], m.get("params", {})))
        elif t == "permission.answer":
            ok = await asyncio.to_thread(self.toolbox.answer_permission, m.get("task_id", ""), m.get("request_id"),
                                         str(m.get("option_id") or ""), str(m.get("by") or ""))
            if not ok:
                await self.log("warn", f"permission answer for {m.get('task_id')} #{m.get('request_id')} arrived too late")
        elif t == "task.cancel":
            tk = self.tasks.get(m["task_id"])
            if tk:
                tk.cancel()
        elif t == "rpc":
            asyncio.create_task(self._rpc(m))
        elif t == "shutdown":
            self.stop.set()
            if self.ws:
                await self.ws.close()

    async def _rpc(self, m):
        rid, method, p = m["id"], m["method"], m.get("params", {})
        t0 = time.monotonic()
        try:
            if method == "mcp.list_tools":
                res = await asyncio.to_thread(self.mcp.list_tools)
            elif method == "mcp.call":
                res = compact_mcp_result(
                    await asyncio.to_thread(self.mcp.call, p["name"], p.get("arguments")),
                    self.extra_secrets,
                )
            elif method == "worker.status":
                res = {
                    "mode": self.mode,
                    "resources": self.resources(),
                    "tasks": list(self.tasks),
                    "finished": self.finished,
                    "session_id": self.session_id,
                }
            else:
                raise ValueError(f"unknown method {method}")
            out = {"type": "rpc.result", "id": rid, "result": self._redact_obj(res)}
        except Exception as e:
            out = {"type": "rpc.result", "id": rid, "error": redact_secrets(str(e), self.extra_secrets)}
        out["latency_ms"] = round((time.monotonic() - t0) * 1000, 1)
        await self._send(out)

    def _awake(self) -> None:
        """Keep a Mac from sleeping while it has tasks (caffeinate -i: idle sleep only; the lid and the
        user's own sleep still win). Started with the first task, stopped when the last one ends."""
        if sys.platform != "darwin" or os.environ.get("DECKHAND_NO_CAFFEINATE") == "1":
            return
        proc = getattr(self, "_caffeinate", None)
        busy = bool(self.tasks)
        if busy and (proc is None or proc.poll() is not None):
            try:
                self._caffeinate = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self._caffeinate = None
        elif not busy and proc is not None and proc.poll() is None:
            proc.terminate()
            self._caffeinate = None

    async def _run_task(self, tid: str, kind: str, params: dict, adopt: bool = False):
        self._awake()
        if not adopt:
            await self.emit("task.started", task_id=tid, kind=kind)
        status, result = "succeeded", None
        try:
            if kind == "sleep":
                n = int(params.get("seconds", 1))
                for i in range(n):
                    await asyncio.sleep(1)
                    await self.emit(
                        "task.progress",
                        task_id=tid,
                        percent=round(100 * (i + 1) / n),
                        message=f"slept {i + 1}/{n}s",
                    )
                result = {"slept": n}
            elif kind == "mcp.call":
                r = await asyncio.to_thread(self.mcp.call, params["tool"], params.get("arguments"))
                result = compact_mcp_result(r, self.extra_secrets)
                if r.get("isError"):
                    status = "failed"
            elif kind == "mcp.sequence":
                steps, results = params["steps"], []
                for i, s in enumerate(steps):
                    await self.emit(
                        "task.progress",
                        task_id=tid,
                        percent=round(100 * i / len(steps)),
                        message=f"step {i + 1}/{len(steps)}: {s['tool']}",
                    )
                    r = await asyncio.to_thread(self.mcp.call, s["tool"], s.get("arguments"))
                    results.append(
                        {
                            "tool": s["tool"],
                            "isError": bool(r.get("isError")),
                            "result": compact_mcp_result(r, self.extra_secrets),
                        }
                    )
                    if r.get("isError") and params.get("stop_on_error", True):
                        status = "failed"
                        break
                result = {"steps": results}
            elif kind == "sdlc.run":
                repo_dir = params["repo_dir"]
                branch = await asyncio.to_thread(prepare_branch, repo_dir, params["issue_slug"])
                result = await asyncio.to_thread(
                    run_pipeline,
                    repo_dir,
                    params.get("flutter_bin", "flutter"),
                    params.get("dart_bin", "dart"),
                    bool(params.get("run_integration", False)),
                )
                result["branch"] = branch
                await self.emit(
                    "checkpoint",
                    task_id=tid,
                    branch=branch,
                    summary=f"sdlc pipeline ok={result['ok']}",
                    needs_native_validation=result["needs_native_validation"],
                )
                if not result["ok"]:
                    status = "failed"
                elif params.get("push", False):
                    await asyncio.to_thread(
                        push_non_protected,
                        repo_dir,
                        branch,
                        params.get("remote", "origin"),
                        bool(params.get("create_mr", False)),
                        params.get("title"),
                        params.get("ssh_config_path"),
                    )
            elif kind == "compute.run":
                res = self.resources()
                lim = res.get("mem_limit_mib") or 0.0
                cur = res.get("mem_cgroup_current_mib") or 0.0
                if lim > 0 and (cur / lim) >= 0.90:
                    raise RuntimeError(f"OOM guard: cgroup memory at {cur}/{lim} MiB (>= 90%)")
                result = await asyncio.to_thread(
                    run_compute_preset,
                    params["repo_dir"],
                    params["branch"],
                    params["preset"],
                    int(params.get("timeout_s", 300)),
                    self.extra_secrets,
                )
                await self.emit(
                    "checkpoint",
                    task_id=tid,
                    branch=params["branch"],
                    summary=f"compute preset={params['preset']} ok={result['ok']}",
                    needs_native_validation=result["needs_native_validation"],
                )
                if not result["ok"]:
                    status = "failed"
            elif kind == "bug.annotate":
                report = await asyncio.to_thread(
                    annotate_bug_screenshot,
                    params["raw_png"],
                    params.get("out_dir", os.path.join(self.state_dir, "artifacts")),
                    params.get("bug_id", tid),
                    params.get("label", "Test failure"),
                    tuple(params["bbox"]) if params.get("bbox") else None,
                    tuple(params["tap_xy"]) if params.get("tap_xy") else None,
                    params.get("exception_text", ""),
                    params.get("profile", "iphone15"),
                    params.get("uat_mode", "simulated-linux"),
                    self.extra_secrets,
                )
                for art in report["artifacts"]:
                    await self.emit("artifact", task_id=tid, **art)
                result = report
            elif kind == "tool.call":
                await self.emit("task.progress", task_id=tid, percent=None, message=f"running {params.get('name')}")
                ok, result, arts = await asyncio.to_thread(
                    self.toolbox.run_tool, params["name"], params.get("arguments") or {}
                )
                if not ok:
                    status = "failed"
                for pth in arts:
                    await self._upload(tid, pth)
            elif kind == "agent.run":
                if getattr(self, "approvals_on", False):
                    params = {**params, "_acp": True}
                result = await self.toolbox.run_agent(tid, params, self.emit, asyncio.sleep, adopt=adopt)
                files = result.pop("out_files", None) or []
                for pth in files:
                    await self._upload(tid, pth)
                result["out_files"] = [os.path.basename(x) for x in files]
                if not result.get("ok"):
                    status = "failed"
                if result.get("auth_problem") and self.alerts_on:
                    await self.emit("worker.alert", key=f"agent_auth:{result.get('agent')}", level="warn",
                                    message=f"🔑 `{result.get('agent')}` is not signed in on this machine: "
                                            f"{result['auth_problem']}. Sign in there, then 🔁 Re-run `{tid}`.")
            elif kind == "worker.control":
                result = await asyncio.to_thread(self.toolbox.control, params.get("action", ""), params)
                if result.get("error"):
                    status = "failed"
            elif kind == "stream.start":
                result = await self._stream_start(params)
            elif kind == "stream.stop":
                result = self._stream_stop(params.get("stream_id"))
            else:
                raise ValueError(f"unknown task kind {kind}")
        except asyncio.CancelledError:
            if getattr(self.toolbox, "detaching", False):
                raise  # shutting down: report nothing, the next process picks the run back up
            status = "cancelled"
            result = {"note": "in-flight MCP call (if any) cannot be interrupted; its result is discarded"}
        except Exception as e:
            status = "failed"
            result = {"error": redact_secrets(f"{type(e).__name__}: {e}", self.extra_secrets)}
        self.tasks.pop(tid, None)
        self._awake()
        self.finished[tid] = status
        await self.emit("task.result", task_id=tid, status=status, result=result)
        if kind == "worker.control" and isinstance(result, dict) and result.get("restart"):
            if self.tasks:
                await self.log("info", f"updated; restart waits for {len(self.tasks)} running task(s) to finish")
                while self.tasks:
                    await asyncio.sleep(5)
            await self.log("info", "restarting to load the updated code")
            self.watch.clean_exit()
            await asyncio.sleep(3)  # let the result reach the hub; the service manager starts us again
            os._exit(0)

    async def _stream_start(self, p: dict):
        display = p["display"]
        tok = p.get("token") or secrets.token_urlsafe(16)
        port = int(p.get("port", 0)) or 18765
        args = [
            sys.executable,
            STREAMER_PY,
            "--display",
            display,
            "--port",
            str(port),
            "--token",
            tok,
            "--fps",
            str(p.get("fps", 5)),
            "--scale",
            str(p.get("scale", 1.0)),
        ]
        if p.get("relay_url"):
            args.extend(["--relay-url", p["relay_url"]])
        pr = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        sid = f"stream-{pr.pid}"
        self.streamers[sid] = pr
        await asyncio.sleep(0.8)
        if pr.poll() is not None:
            raise RuntimeError("streamer exited immediately")
        out = {"stream_id": sid}
        if p.get("relay_url"):
            out["relay_url"] = p["relay_url"]
        else:
            out["url"] = f"http://127.0.0.1:{port}/?token={tok}"
            out["bind"] = "127.0.0.1"
        return out

    def _stream_stop(self, sid: str | None):
        pr = self.streamers.pop(sid, None)
        if pr and pr.poll() is None:
            pr.terminate()
        return {"stopped": bool(pr)}

    def shutdown(self):
        # Stopping the worker is not cancelling its tasks: agents keep running in tmux and the
        # next worker process re-attaches to them (see "adopt" in the hub's welcome).
        self.toolbox.detaching = True
        self.watch.clean_exit()
        for sid in list(self.streamers):
            self._stream_stop(sid)
        self.mcp.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=os.environ.get("ORCH_URL", "ws://127.0.0.1:8700/worker"))
    ap.add_argument("--worker-id", default=os.environ.get("WORKER_ID", platform.node()))
    ap.add_argument(
        "--state-dir",
        default=os.environ.get("STATE_DIR", os.path.expanduser("~/.local/share/remote-worker")),
    )
    ap.add_argument("--mode", choices=["attached", "standalone"], default="attached")
    ap.add_argument("--heartbeat", type=float, default=2.0)
    ap.add_argument("--allow-repo", action="append", help="Repo this worker may touch (repeatable; or ALLOWED_REPOS)")
    ap.add_argument("--repos-root", default=os.environ.get("REPOS_ROOT"), help="Open workspace: every repo under this folder")
    a = ap.parse_args()
    secret = os.environ.get("WORKER_SECRET") or (
        open(os.environ["WORKER_SECRET_FILE"], encoding="utf-8").read().strip()
        if os.environ.get("WORKER_SECRET_FILE")
        else None
    )
    if not secret:
        sys.exit("WORKER_SECRET or WORKER_SECRET_FILE required")
    w = Worker(a.url, a.worker_id, secret, a.state_dir, a.heartbeat, mode=a.mode,
               allow_repos=a.allow_repo, repos_root=a.repos_root)

    async def go():
        loop = asyncio.get_running_loop()
        for s in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(s, w.stop.set)
        runner = asyncio.create_task(w.run())
        await w.stop.wait()
        w.toolbox.detaching = True
        runner.cancel()
        w.shutdown()

    asyncio.run(go())


if __name__ == "__main__":
    main()
