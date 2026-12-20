#!/usr/bin/env python3
"""Streaming benchmark at 1/5/10/15 FPS against the live fixture app (localhost only).
Run: FLUTTER_ROOT=... .venv/bin/python tests/bench_stream.py
Per FPS: static phase (dup suppression), active phase (continuous scroll via stream input + MCP taps),
input-to-pixel phase (remote tap -> first changed frame). Raw per-second server stats are saved too."""
import asyncio, csv, json, os, statistics as S, subprocess, sys, tempfile, time
import psutil, websockets
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "worker"))
from connector import McpStdio
FIXTURE = os.path.join(ROOT, "app_fixture", "flutter_hello")
PORT, TOKEN = 18766, "benchtoken"
OUT = os.path.join(ROOT, "results")
STATIC_S, ACTIVE_S, TAPS = 10, 15, 5


def pct(a, p):
    a = sorted(a); return round(a[min(len(a) - 1, int(len(a) * p))], 1) if a else None


def extract_xy(el: dict) -> tuple[float, float]:
    """Handle both legacy `center.{x,y}` and official `center.response.{dx,dy}` shapes."""
    c = el.get("center") or {}
    if isinstance(c, dict) and isinstance(c.get("response"), dict):
        c = c["response"]
    if "dx" in c and "dy" in c:
        return float(c["dx"]), float(c["dy"])
    if "x" in c and "y" in c:
        return float(c["x"]), float(c["y"])
    raise KeyError(f"cannot extract center coordinates from find_element result: {el!r}")


def jtext(r): return json.loads(r["content"][0]["text"])


class Sampler:
    """1 Hz CPU/RSS sampler of the whole app stack (MCP proc subtree) and the streamer."""
    def __init__(self, root_pid, st_pid=None):
        self.root = psutil.Process(root_pid); self.st = psutil.Process(st_pid) if st_pid else None
        self.known = {}; self.rows = []; self.run = True
    def sample(self):
        procs = [self.root] + self.root.children(recursive=True)
        cpu = rss = 0.0
        for p in procs:
            try:
                if p.pid not in self.known: self.known[p.pid] = p; p.cpu_percent(None)
                cpu += self.known[p.pid].cpu_percent(None); rss += p.memory_info().rss
            except psutil.Error: pass
        row = {"app_stack_cpu_pct": round(cpu, 1), "app_stack_rss_mib": round(rss / 2**20, 1), "sys_cpu_pct": psutil.cpu_percent(None)}
        self.rows.append(row)
    async def loop(self):
        while self.run: await asyncio.to_thread(self.sample); await asyncio.sleep(1)


async def client_phase(ws, secs, rx, on_input=None):
    """Receive frames for `secs`, ack them, log (recv_time, bytes, latency_ms)."""
    end = time.time() + secs; frames = []
    while time.time() < end:
        try: m = await asyncio.wait_for(ws.recv(), 0.5)
        except asyncio.TimeoutError: continue
        if isinstance(m, bytes):
            now = time.time(); cap = float.fromhex(m[5:13].hex()) if False else __import__("struct").unpack(">d", m[5:13])[0]
            fid = __import__("struct").unpack(">I", m[1:5])[0]
            frames.append({"t": now, "bytes": len(m), "lat_ms": (now - cap) * 1000, "id": fid})
            await ws.send(json.dumps({"t": "ack", "id": fid}))
        else:
            d = json.loads(m)
            if d["t"] == "input_done": rx.append(d["ms"])
    return frames


async def bench(fps, mcp, display, base_tap, tapxy):
    stats_file = os.path.join(OUT, f"stream_server_stats_{fps}fps.jsonl")
    if os.path.exists(stats_file): os.remove(stats_file)
    sp = subprocess.Popen([sys.executable, os.path.join(ROOT, "stream", "streamer.py"), "--display", display, "--port", str(PORT), "--token", TOKEN,
                           "--fps", str(fps), "--mode", "continuous", "--quality", "70", "--stats-file", stats_file],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    await asyncio.sleep(1.5)
    smp = Sampler(mcp.proc.pid, sp.pid); task = asyncio.create_task(smp.loop())
    res = {"fps_target": fps}
    inputs = []
    async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws?token={TOKEN}", max_size=2**22, compression=None) as ws:
        await ws.recv()
        await client_phase(ws, 2, inputs)                         # warm-up (first frame forced)
        # ---- static
        n0 = len(smp.rows); fr = await client_phase(ws, STATIC_S, inputs)
        res["static"] = summarize(fr, STATIC_S, smp.rows[n0:])
        # ---- active: continuous scrolling through stream input + MCP taps for responsiveness
        n0 = len(smp.rows); inputs.clear(); mcp_taps = []
        async def driver():
            i = 0; t_end = time.time() + ACTIVE_S
            while time.time() < t_end:
                await ws.send(json.dumps({"t": "swipe" if i % 2 else "scroll", "nx1": .5, "ny1": .7, "nx2": .5, "ny2": .3, "ms": 120,
                                          "nx": .5, "ny": .5, "dy": 4 if (i // 2) % 2 == 0 else -4, "id": i}))
                i += 1; await asyncio.sleep(0.35)
        async def taps():
            for _ in range(3):
                await asyncio.sleep(3.5)
                t = time.perf_counter(); await asyncio.to_thread(mcp.call, "tap", {"by": "key", "value": "incrementButton"})
                mcp_taps.append(round((time.perf_counter() - t) * 1000, 1))
        d = asyncio.create_task(driver()); tp = asyncio.create_task(taps())
        fr = await client_phase(ws, ACTIVE_S, inputs); await d; await tp
        res["active"] = summarize(fr, ACTIVE_S, smp.rows[n0:])
        res["active"]["stream_input_exec_ms_median"] = round(S.median(inputs), 1) if inputs else None
        res["active"]["mcp_tap_ms_while_streaming"] = mcp_taps
        # ---- input-to-pixel: remote tap -> first frame after the tap (static page => only changed frames are sent)
        lat = []
        for k in range(TAPS):
            await client_phase(ws, 1.5, inputs)
            t = time.time(); await ws.send(json.dumps({"t": "tap", "nx": tapxy[0], "ny": tapxy[1], "id": 900 + k}))
            fr = await client_phase(ws, 2.0, inputs)
            first = next((f for f in fr if f["t"] > t), None)
            if first: lat.append((first["t"] - t) * 1000)
        res["input_to_pixel_ms"] = {"samples": [round(x, 1) for x in lat], "median": pct(lat, .5) if lat else None, "max": round(max(lat), 1) if lat else None}
    smp.run = False; await task; sp.terminate(); sp.wait(); await asyncio.sleep(0.5)
    srv = [json.loads(l) for l in open(stats_file)]
    res["streamer_process"] = {"cpu_pct_mean": round(S.mean(r["cpu_pct"] for r in srv), 1), "cpu_pct_max": max(r["cpu_pct"] for r in srv),
                               "rss_mib_max": max(r["rss_mib"] for r in srv), "grab_ms_mean": round(S.mean([r["grab_ms"] for r in srv if r["grab_ms"]]), 1),
                               "enc_ms_mean": round(S.mean([r["enc_ms"] for r in srv if r["enc_ms"]]), 1) if any(r["enc_ms"] for r in srv) else None}
    res["server_stats_seconds"] = len(srv)
    return res


def summarize(fr, secs, rows):
    lat = [f["lat_ms"] for f in fr]; b = sum(f["bytes"] for f in fr)
    return {"frames": len(fr), "fps_effective": round(len(fr) / secs, 2), "bandwidth_kbps": round(b * 8 / 1000 / secs, 1),
            "bytes_per_frame": round(b / len(fr)) if fr else 0, "frame_latency_ms": {"median": pct(lat, .5), "p95": pct(lat, .95), "max": pct(lat, 1)} if lat else None,
            "app_stack_cpu_pct_mean": round(S.mean(r["app_stack_cpu_pct"] for r in rows), 1) if rows else None,
            "app_stack_rss_mib_mean": round(S.mean(r["app_stack_rss_mib"] for r in rows), 1) if rows else None,
            "sys_cpu_pct_mean": round(S.mean(r["sys_cpu_pct"] for r in rows), 1) if rows else None}


async def main():
    mcp = McpStdio()
    r = await asyncio.to_thread(mcp.call, "launch_app", {"project_root": FIXTURE, "target": "test_driver/main_driver.dart", "profile": "iphone15", "timeout_s": 180})
    display = jtext(r)["display"]; print("app up on", display, flush=True)
    await asyncio.sleep(2)
    el = jtext(await asyncio.to_thread(mcp.call, "find_element", {"by": "key", "value": "incrementButton"}))
    cx, cy = extract_xy(el)
    tapxy = (cx / 479, cy / 959); print("increment button center", cx, cy, flush=True)
    base = []
    for _ in range(5):
        t = time.perf_counter(); await asyncio.to_thread(mcp.call, "tap", {"by": "key", "value": "incrementButton"}); base.append(round((time.perf_counter() - t) * 1000, 1))
    allr = {"baseline_mcp_tap_ms_no_stream": base, "env": {"ncpu": os.cpu_count(), "display": display, "static_s": STATIC_S, "active_s": ACTIVE_S}, "runs": []}
    for fps in (1, 5, 10, 15):
        print("== fps", fps, flush=True); allr["runs"].append(await bench(fps, mcp, display, base, tapxy))
        print(json.dumps(allr["runs"][-1]["active"]), flush=True)
    json.dump(allr, open(os.path.join(OUT, "stream_benchmark_raw.json"), "w"), indent=2)
    with open(os.path.join(OUT, "stream_benchmark_summary.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["fps", "phase", "frames", "fps_eff", "kbps", "B/frame", "lat_med_ms", "lat_p95_ms", "app_cpu%", "app_rss_MiB", "sys_cpu%", "streamer_cpu%_mean", "streamer_rss_MiB", "input2pixel_med_ms"])
        for r in allr["runs"]:
            for ph in ("static", "active"):
                p = r[ph]; l = p["frame_latency_ms"] or {}
                w.writerow([r["fps_target"], ph, p["frames"], p["fps_effective"], p["bandwidth_kbps"], p["bytes_per_frame"], l.get("median"), l.get("p95"),
                            p["app_stack_cpu_pct_mean"], p["app_stack_rss_mib_mean"], p["sys_cpu_pct_mean"], r["streamer_process"]["cpu_pct_mean"], r["streamer_process"]["rss_mib_max"], r["input_to_pixel_ms"]["median"]])
    await asyncio.to_thread(mcp.call, "stop_app", {}); mcp.close()

if __name__ == "__main__":
    asyncio.run(main())
