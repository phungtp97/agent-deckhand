#!/usr/bin/env python3
"""Adaptive JPEG-over-WebSocket streamer + Control Lease Lock + remote input for Xvfb.

Supports:
  1) Local loopback HTTP+WS mode (`--host 127.0.0.1` only, default).
  2) Outbound Media Relay mode (`--relay-url wss://... --token ...`), opening 0 listening ports.

Control Lease Lock:
  - Read-Only by default (`lease_owner = "agent"`).
  - Incoming input (tap/swipe/scroll/text/key) is rejected unless the caller holds
    the `human` lease via `lease.acquire` (auto-released on disconnect or idle timeout).
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import struct
import sys
import time
from http import HTTPStatus
from io import BytesIO
from urllib.parse import parse_qs, urlparse

import psutil
import websockets
from PIL import Image, ImageGrab
from websockets.datastructures import Headers
from websockets.http11 import Response

HERE = os.path.dirname(os.path.abspath(__file__))
VIEWER = os.path.join(os.path.dirname(HERE), "viewer", "index.html")
HDR = struct.Struct(">BIddHHB")


class Streamer:
    def __init__(self, a):
        self.display, self.token = a.display, a.token
        self.cfg = {
            "fps": a.fps,
            "scale": a.scale,
            "quality": a.quality,
            "adaptive": not a.no_adaptive,
            "mode": a.mode,
            "suppress_dups": not a.no_dedup,
            "idle_hz": 1.0,
            "active_s": 1.5,
        }
        self.clients = {}  # ws -> dict(inflight, rtt, sent_ts)
        self.dirty = asyncio.Event()
        self.active_until = 0.0
        self.fid = 0
        self.last_hash = None
        self.size = (0, 0)
        self.st = dict(captured=0, sent=0, dup=0, dropped=0, bytes=0, grab_ms=0.0, enc_ms=0.0)
        self.proc = psutil.Process()
        self.proc.cpu_percent(None)
        self.env = {**os.environ, "DISPLAY": self.display}
        self.stats_file = open(a.stats_file, "a", encoding="utf-8") if a.stats_file else None
        self.force = False
        self.q_cur = a.quality
        self.scale_cur = a.scale

        # Control Lease Lock (Read-Only by default)
        self.lease_owner = "agent"
        self.lease_ws = None
        self.lease_until = 0.0
        self.lease_timeout_s = getattr(a, "lease_timeout", 120.0)
        self.progress = {"step": 0, "total": 0, "label": "Idle", "status": "running", "steps": []}

    def _lease_payload(self):
        return {"t": "lease", "owner": self.lease_owner, "expires_in": max(0, round(self.lease_until - time.monotonic())) if self.lease_owner == "human" else 0}

    async def _broadcast_json(self, msg: dict):
        raw = json.dumps(msg)
        for ws in list(self.clients):
            try:
                await ws.send(raw)
            except Exception:
                pass

    # ---------------- capture ----------------
    def _grab_encode(self):
        t0 = time.perf_counter()
        im = ImageGrab.grab(xdisplay=self.display)
        t1 = time.perf_counter()
        self.size = im.size
        h = hashlib.blake2b(im.tobytes(), digest_size=8).digest()
        return im, h, (t1 - t0) * 1000, (time.perf_counter() - t1) * 1000

    def _encode(self, im):
        t = time.perf_counter()
        s = self.scale_cur
        if s < 0.999:
            im = im.resize((max(8, int(im.width * s)), max(8, int(im.height * s))), Image.BILINEAR)
        buf = BytesIO()
        im.save(buf, "JPEG", quality=int(self.q_cur), optimize=False)
        return buf.getvalue(), im.size, (time.perf_counter() - t) * 1000

    async def capture_loop(self):
        while True:
            c = self.cfg
            period = 1.0 / max(0.2, c["fps"])
            t_start = time.perf_counter()
            if c["mode"] == "event" and not self.force:
                now = time.monotonic()
                wait = period if now < self.active_until else 1.0 / c["idle_hz"]
                try:
                    await asyncio.wait_for(self.dirty.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    pass
                self.dirty.clear()
            if not self.clients:
                await asyncio.sleep(0.1)
                continue
            im, h, grab_ms, hash_ms = await asyncio.to_thread(self._grab_encode)
            self.st["captured"] += 1
            self.st["grab_ms"] += grab_ms
            dup = h == self.last_hash
            if dup and c["suppress_dups"] and not self.force:
                self.st["dup"] += 1
            else:
                self.last_hash = h
                self.force = False
                data, size, enc_ms = await asyncio.to_thread(self._encode, im)
                self.st["enc_ms"] += enc_ms
                self.fid += 1
                cap_ts = time.time() - (grab_ms + hash_ms + enc_ms) / 1000
                frame = HDR.pack(1, self.fid, cap_ts, enc_ms, size[0], size[1], int(self.q_cur)) + data
                for ws, cs in list(self.clients.items()):
                    if cs["inflight"] >= 2:
                        self.st["dropped"] += 1
                        continue
                    cs["inflight"] += 1
                    cs["sent_ts"][self.fid] = time.monotonic()
                    self.st["sent"] += 1
                    self.st["bytes"] += len(frame)
                    try:
                        await ws.send(frame)
                    except Exception:
                        pass
            left = period - (time.perf_counter() - t_start)
            if left > 0:
                await asyncio.sleep(left)

    # ---------------- adaptive ----------------
    def adapt(self, rtt: float):
        if not self.cfg["adaptive"]:
            return
        period = 1.0 / self.cfg["fps"]
        if rtt > max(0.15, 1.5 * period):
            if self.q_cur > 40:
                self.q_cur = max(40, self.q_cur - 10)
            elif self.scale_cur > 0.5:
                self.scale_cur = max(0.5, self.scale_cur - 0.125)
        elif rtt < 0.5 * max(0.05, period):
            if self.scale_cur < self.cfg["scale"]:
                self.scale_cur = min(self.cfg["scale"], self.scale_cur + 0.125)
            elif self.q_cur < self.cfg["quality"]:
                self.q_cur = min(self.cfg["quality"], self.q_cur + 5)

    # ---------------- input & lease ----------------
    async def xdo(self, *args):
        p = await asyncio.create_subprocess_exec(
            "xdotool",
            *map(str, args),
            env=self.env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await p.wait()

    def _has_lease(self, ws) -> bool:
        if self.lease_owner != "human" or self.lease_ws != ws:
            return False
        if time.monotonic() > self.lease_until:
            self.lease_owner = "agent"
            self.lease_ws = None
            return False
        return True

    async def handle_input(self, ws, m: dict):
        if not self._has_lease(ws):
            await ws.send(json.dumps({"t": "input_rejected", "reason": "read_only", "owner": self.lease_owner}))
            return
        self.lease_until = time.monotonic() + self.lease_timeout_s
        t0 = time.perf_counter()
        W, H = self.size if self.size[0] else (480, 960)
        px = lambda nx, ny: (int(nx * (W - 1)), int(ny * (H - 1)))
        t = m["t"]
        if t == "tap":
            x, y = px(m["nx"], m["ny"])
            await self.xdo("mousemove", x, y, "sleep", "0.03", "mousedown", 1, "sleep", "0.05", "mouseup", 1)
        elif t == "swipe":
            x1, y1 = px(m["nx1"], m["ny1"])
            x2, y2 = px(m["nx2"], m["ny2"])
            n = 12
            seq = ["mousemove", x1, y1, "mousedown", 1]
            for i in range(1, n + 1):
                seq += [
                    "mousemove",
                    x1 + (x2 - x1) * i // n,
                    y1 + (y2 - y1) * i // n,
                    "sleep",
                    f"{m.get('ms', 300) / 1000 / n:.3f}",
                ]
            await self.xdo(*seq, "mouseup", 1)
        elif t == "scroll":
            x, y = px(m["nx"], m["ny"])
            dy = int(m.get("dy", 3))
            await self.xdo("mousemove", x, y, "click", "--repeat", abs(dy), "--delay", 20, 5 if dy > 0 else 4)
        elif t == "text":
            await self.xdo("type", "--delay", 8, "--", m["s"])
        elif t == "key":
            await self.xdo("key", m["k"])
        self.active_until = time.monotonic() + self.cfg["active_s"]
        self.dirty.set()
        await ws.send(
            json.dumps(
                {
                    "t": "input_done",
                    "id": m.get("id"),
                    "kind": t,
                    "ms": round((time.perf_counter() - t0) * 1000, 1),
                }
            )
        )

    async def _handle_msg(self, ws, cs: dict, raw: str):
        m = json.loads(raw)
        t = m.get("t")
        if t == "ack":
            st = cs["sent_ts"].pop(m["id"], None)
            cs["inflight"] = max(0, cs["inflight"] - 1)
            if st is not None:
                rtt = time.monotonic() - st
                cs["rtt"] = rtt if cs["rtt"] is None else 0.7 * cs["rtt"] + 0.3 * rtt
                self.adapt(cs["rtt"])
        elif t == "config":
            for k in ("fps", "scale", "quality", "adaptive", "mode", "suppress_dups"):
                if k in m:
                    self.cfg[k] = m[k]
            self.q_cur, self.scale_cur = self.cfg["quality"], self.cfg["scale"]
            self.dirty.set()
        elif t == "snap":
            self.force = True
            self.dirty.set()
        elif t == "ping":
            await ws.send(json.dumps({"t": "pong", "c": m.get("c"), "s": time.time()}))
        elif t == "lease.acquire":
            if self.lease_owner == "agent" or time.monotonic() > self.lease_until or self.lease_ws == ws:
                self.lease_owner = "human"
                self.lease_ws = ws
                self.lease_until = time.monotonic() + self.lease_timeout_s
                await self._broadcast_json(self._lease_payload())
            else:
                await ws.send(json.dumps({"t": "input_rejected", "reason": "lease_busy", "owner": self.lease_owner}))
        elif t == "lease.release":
            if self.lease_ws == ws or self.lease_owner == "agent":
                self.lease_owner = "agent"
                self.lease_ws = None
                self.lease_until = 0.0
                await self._broadcast_json(self._lease_payload())
        elif t == "progress":
            self.progress = {
                "step": m.get("step", self.progress["step"]),
                "total": m.get("total", self.progress["total"]),
                "label": m.get("label", self.progress["label"]),
                "status": m.get("status", "running"),
                "steps": m.get("steps", self.progress.get("steps", [])),
            }
            await self._broadcast_json({"t": "progress", **self.progress})
        elif t in ("tap", "swipe", "scroll", "text", "key"):
            asyncio.create_task(self.handle_input(ws, m))

    # ---------------- server / relay ----------------
    async def ws_handler(self, ws):
        cs = {"inflight": 0, "rtt": None, "sent_ts": {}}
        self.clients[ws] = cs
        self.force = True
        self.dirty.set()
        await ws.send(json.dumps({"t": "hello", "w": self.size[0], "h": self.size[1], "config": self.cfg}))
        await ws.send(json.dumps(self._lease_payload()))
        await ws.send(json.dumps({"t": "progress", **self.progress}))
        try:
            async for raw in ws:
                await self._handle_msg(ws, cs, raw)
        finally:
            self.clients.pop(ws, None)
            if self.lease_ws == ws:
                self.lease_owner = "agent"
                self.lease_ws = None
                self.lease_until = 0.0
                await self._broadcast_json(self._lease_payload())

    def http(self, conn, req):
        u = urlparse(req.path)
        q = parse_qs(u.query)
        if q.get("token", [""])[0] != self.token:
            return conn.respond(HTTPStatus.FORBIDDEN, "forbidden\n")
        if u.path == "/ws":
            return None
        if u.path == "/":
            body = open(VIEWER, "rb").read()
            return Response(
                200,
                "OK",
                Headers([("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body)))]),
                body,
            )
        return conn.respond(HTTPStatus.NOT_FOUND, "not found\n")

    async def stats_loop(self):
        last = dict(self.st)
        t_last = time.time()
        while True:
            await asyncio.sleep(1.0)
            if self.lease_owner == "human" and time.monotonic() > self.lease_until:
                self.lease_owner = "agent"
                self.lease_ws = None
                await self._broadcast_json(self._lease_payload())
            now = time.time()
            dt = now - t_last
            t_last = now
            d = {k: self.st[k] - last[k] for k in self.st}
            last = dict(self.st)
            row = {
                "ts": round(now, 3),
                "captured_ps": round(d["captured"] / dt, 2),
                "sent_ps": round(d["sent"] / dt, 2),
                "dup_ps": round(d["dup"] / dt, 2),
                "dropped_ps": round(d["dropped"] / dt, 2),
                "kbps": round(d["bytes"] * 8 / 1000 / dt, 1),
                "grab_ms": round(d["grab_ms"] / d["captured"], 1) if d["captured"] else None,
                "enc_ms": round(d["enc_ms"] / d["sent"], 1) if d["sent"] else None,
                "quality": int(self.q_cur),
                "scale": round(self.scale_cur, 3),
                "cpu_pct": self.proc.cpu_percent(None),
                "rss_mib": round(self.proc.memory_info().rss / 2**20, 1),
                "clients": len(self.clients),
                "lease_owner": self.lease_owner,
            }
            if self.stats_file:
                self.stats_file.write(json.dumps(row) + "\n")
                self.stats_file.flush()
            await self._broadcast_json({"t": "stats", **row})

    async def run_local(self, host: str, port: int):
        async with websockets.serve(
            self.ws_handler,
            host,
            port,
            process_request=self.http,
            max_size=2**20,
            compression=None,
        ):
            print(json.dumps({"event": "listening", "host": host, "port": port}), flush=True)
            await asyncio.gather(self.capture_loop(), self.stats_loop())

    async def run_relay(self, relay_url: str):
        """Outbound media publisher: dial out to authenticated WSS relay (0 listening ports)."""
        sep = "&" if "?" in relay_url else "?"
        target = f"{relay_url}{sep}role=publisher&token={self.token}"
        backoff = 0.5
        while True:
            try:
                async with websockets.connect(target, max_size=2**22, compression=None) as ws:
                    backoff = 0.5
                    await self.ws_handler(ws)
            except Exception as e:
                print(f"[streamer] relay disconnected: {e}; retry in {backoff:.1f}s", file=sys.stderr, flush=True)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--display", required=True)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=18765)
    ap.add_argument("--token", default=os.environ.get("STREAM_TOKEN") or secrets.token_urlsafe(12))
    ap.add_argument("--relay-url", help="Optional outbound wss:// media relay URL (0 inbound ports)")
    ap.add_argument("--fps", type=float, default=5)
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--quality", type=int, default=70)
    ap.add_argument("--mode", choices=["event", "continuous"], default="event")
    ap.add_argument("--lease-timeout", type=float, default=120.0)
    ap.add_argument("--no-adaptive", action="store_true")
    ap.add_argument("--no-dedup", action="store_true")
    ap.add_argument("--stats-file")
    a = ap.parse_args()

    s = Streamer(a)
    if a.relay_url:
        async def go_relay():
            await asyncio.gather(s.run_relay(a.relay_url), s.capture_loop(), s.stats_loop())
        asyncio.run(go_relay())
        return

    if a.host not in ("127.0.0.1", "localhost", "::1"):
        sys.exit("refusing to bind a non-loopback address (use --relay-url for remote streaming)")
    print(f"viewer: http://127.0.0.1:{a.port}/?token={a.token}", flush=True)
    asyncio.run(s.run_local(a.host, a.port))


if __name__ == "__main__":
    main()
