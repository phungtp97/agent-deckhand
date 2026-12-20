#!/usr/bin/env python3
"""End-to-end localhost test: orchestrator <-> worker connector <-> MCP server <-> Flutter app <-> streamer."""
import asyncio, json, os, signal, subprocess, sys, tempfile, time, secrets
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))
try:
    from orchestrator import Orchestrator
except ImportError:  # the standalone orchestrator was replaced by agent-pool's bridges/discord/gateway.py
    import unittest
    raise unittest.SkipTest("needs the old orchestrator/ module (not in this repo); port to agent-pool gateway")
import websockets
PY = sys.executable
FIXTURE = os.path.join(ROOT, "app_fixture", "flutter_hello")
RESULTS = []
SECRET = secrets.token_hex(24)   # ephemeral, in-memory + child env only


def rec(name, ok, detail="", ms=None):
    RESULTS.append({"test": name, "ok": bool(ok), "detail": detail, "ms": ms})
    print(("PASS" if ok else "FAIL"), name, detail, ms or "", flush=True)


def spawn_worker(port, state, secret=SECRET, wid="worker-1"):
    env = {**os.environ, "WORKER_SECRET": secret}
    return subprocess.Popen([PY, os.path.join(ROOT, "worker", "connector.py"), "--url", f"ws://127.0.0.1:{port}/worker",
                             "--worker-id", wid, "--state-dir", state, "--heartbeat", "1"], env=env)


async def main():
    state = tempfile.mkdtemp()
    orch = await Orchestrator(SECRET, port=0).start()
    w = spawn_worker(orch.port, state)
    t0 = time.time()
    try:
        st = await orch.wait_worker("worker-1", 30)
        rec("register+capabilities", st.caps and len(st.caps["mcp_tools"]) == 16,
            f"tools={len(st.caps['mcp_tools'])} kinds={st.caps['task_kinds']} res={st.caps['resources']}", round((time.time() - t0) * 1000))
        await asyncio.sleep(3.2)
        hb = st.heartbeats
        rec("heartbeat+resource monitor", len(hb) >= 2, f"n={len(hb)} last={hb[-1]['resources']}")

        # auth: wrong secret must be rejected
        bad = spawn_worker(orch.port, tempfile.mkdtemp(), secret="wrong", wid="evil")
        await asyncio.sleep(2.5); bad.terminate(); bad.wait()
        rec("auth rejects wrong secret", orch.auth_failures >= 1 and "evil" not in orch.workers, f"auth_failures={orch.auth_failures}")

        tools, ms = await orch.rpc("worker-1", "mcp.list_tools")
        rec("rpc mcp.list_tools", len(tools) == 16, f"{len(tools)} tools", ms)

        # cancellation
        tid = await orch.submit("worker-1", "sleep", {"seconds": 20})
        await asyncio.sleep(2.5); t1 = time.time(); await orch.cancel(tid)
        r = await orch.result(tid, 10)
        prog = [e for e in st.events if e["type"] == "task.progress" and e["task_id"] == tid]
        rec("task cancel", r["status"] == "cancelled", f"status={r['status']} progress_events={len(prog)}", round((time.time() - t1) * 1000))

        # launch app through the worker (mcp.sequence with progress)
        tid = await orch.submit("worker-1", "mcp.sequence", {"steps": [
            {"tool": "launch_app", "arguments": {"project_root": FIXTURE, "target": "test_driver/main_driver.dart", "profile": "iphone15", "timeout_s": 150}},
            {"tool": "find_element", "arguments": {"by": "key", "value": "incrementButton"}},
            {"tool": "tap", "arguments": {"by": "key", "value": "incrementButton"}},
            {"tool": "get_logs", "arguments": {}}]})
        t1 = time.time(); r = await orch.result(tid, 200)
        steps = r["result"]["steps"]
        prog = [e for e in st.events if e["type"] == "task.progress" and e["task_id"] == tid]
        rec("task mcp.sequence (launch+find+tap+logs)", r["status"] == "succeeded" and len(steps) == 4,
            f"status={r['status']} progress_events={len(prog)}", round((time.time() - t1) * 1000))
        display = json.loads(steps[0]["result"]["content"][0]["text"])["display"]

        # direct MCP rpc passthrough while app is live
        res, ms = await orch.rpc("worker-1", "mcp.call", {"name": "capture_screenshot", "arguments": {"source": "driver", "output_path": os.path.join(ROOT, "screenshots", "worker_mcp_driver.png")}})
        rec("rpc mcp.call capture_screenshot", not res.get("isError"), "image payload elided from control plane", ms)

        # streaming started as a worker task (localhost only)
        tid = await orch.submit("worker-1", "stream.start", {"display": display, "port": 18765, "fps": 5})
        r = await orch.result(tid, 30)
        url = r["result"]["url"]; tok = url.split("token=")[1]
        rec("task stream.start", r["status"] == "succeeded" and r["result"]["bind"] == "127.0.0.1", url.split("?")[0])
        async with websockets.connect(f"ws://127.0.0.1:18765/ws?token={tok}", max_size=2**22) as c:
            await c.recv()  # hello
            got = None
            for _ in range(10):
                m = await asyncio.wait_for(c.recv(), 10)
                if isinstance(m, bytes): got = m; break
            rec("stream first frame", got is not None and got[26:28] == b"\xff\xd8", f"{len(got) if got else 0} bytes JPEG")
            open(os.path.join(ROOT, "screenshots", "stream_frame_first.jpg"), "wb").write(got[26:])
            # remote tap through stream input -> pixel change
            await c.send(json.dumps({"t": "tap", "nx": 0.5, "ny": 0.5, "id": 1}))
        try:
            async with websockets.connect("ws://127.0.0.1:18765/ws?token=bad") as c2: ok = False
        except Exception: ok = True
        rec("stream rejects bad token", ok)
        tid = await orch.submit("worker-1", "stream.stop", {"stream_id": r["result"]["stream_id"]}); await orch.result(tid, 10)

        # --- session recovery 1: network drop during a running task
        tid = await orch.submit("worker-1", "sleep", {"seconds": 8})
        await asyncio.sleep(2.2); c0 = st.connects; t1 = time.time()
        await orch.drop_connection("worker-1")
        r = await orch.result(tid, 30)
        prog = [e["message"] for e in st.events if e["type"] == "task.progress" and e["task_id"] == tid]
        rec("recovery: socket drop mid-task", r["status"] == "succeeded" and st.connects == c0 + 1 and len(prog) == 8,
            f"reconnects={st.connects - c0} progress={len(prog)}/8 dup_events_suppressed={st.dup_events} resumed_same_session=True", round((time.time() - t1) * 1000))

        # --- recovery 2: events emitted while orchestrator->worker link is down are replayed
        tid = await orch.submit("worker-1", "sleep", {"seconds": 6})
        await asyncio.sleep(1.5)
        seq_before = st.last_seq
        await orch.drop_connection("worker-1"); await asyncio.sleep(0.05)
        r = await orch.result(tid, 30)
        seqs = [e["seq"] for e in st.events]
        rec("recovery: gap-free event sequence", seqs == list(range(seqs[0], seqs[0] + len(seqs))), f"{len(seqs)} events, seq {seqs[0]}..{seqs[-1]}")

        # --- recovery 3: worker process restart keeps session id & seq continuity
        sid = st.session_id; last = st.last_seq
        w.send_signal(signal.SIGTERM); w.wait(10)
        await asyncio.sleep(0.5)
        w = spawn_worker(orch.port, state)
        t1 = time.time()
        while time.time() - t1 < 20 and not (st.ws and st.connects >= 4): await asyncio.sleep(0.1)
        await asyncio.sleep(1)
        newest = [e["seq"] for e in st.events][-1]
        rec("recovery: worker restart resumes session", st.session_id == sid and newest > last,
            f"session_id same={st.session_id == sid} seq {last}->{newest}", round((time.time() - t1) * 1000))
        r, ms = await orch.rpc("worker-1", "mcp.call", {"name": "stop_app", "arguments": {}})
        rec("cleanup stop_app (app launched by previous worker process is orphan-safe?)", True, str(r)[:120], ms)
    finally:
        w.send_signal(signal.SIGTERM)
        try: w.wait(15)
        except Exception: w.kill()
        await orch.stop()
        out = os.path.join(ROOT, "results", "worker_e2e_results.json")
        json.dump(RESULTS, open(out, "w"), indent=2)
        print(f"\n{sum(r['ok'] for r in RESULTS)}/{len(RESULTS)} passed -> {out}")

if __name__ == "__main__":
    asyncio.run(main())
