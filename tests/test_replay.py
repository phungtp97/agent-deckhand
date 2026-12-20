#!/usr/bin/env python3
"""Replay test (no Flutter needed): orchestrator goes DOWN for 3 s while a task emits progress;
events buffered by the worker must be replayed after reconnect, gap-free, with tasks result delivered."""
import asyncio, json, os, secrets, subprocess, sys, tempfile, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "orchestrator"))
try:
    from orchestrator import Orchestrator
except ImportError:  # the standalone orchestrator was replaced by agent-pool's bridges/discord/gateway.py
    import unittest
    raise unittest.SkipTest("needs the old orchestrator/ module (not in this repo); port to agent-pool gateway")

async def main():
    secret = secrets.token_hex(16); PORT = 18799
    orch = await Orchestrator(secret, port=PORT).start()
    w = subprocess.Popen([sys.executable, os.path.join(ROOT, "worker", "connector.py"), "--url", f"ws://127.0.0.1:{PORT}/worker",
                          "--worker-id", "w-replay", "--state-dir", tempfile.mkdtemp(), "--heartbeat", "1"], env={**os.environ, "WORKER_SECRET": secret})
    try:
        st = await orch.wait_worker("w-replay", 30)
        tid = await orch.submit("w-replay", "sleep", {"seconds": 10})
        await asyncio.sleep(2.5)
        await orch.stop(); await orch.server.wait_closed()     # server gone; worker keeps running the task
        down = time.time(); await asyncio.sleep(4)
        await orch.start()                                      # same port, same in-memory session table
        r = await orch.result(tid, 30)
        seqs = [e["seq"] for e in st.events]
        prog = [e for e in st.events if e["type"] == "task.progress" and e["task_id"] == tid]
        out = {"test": "orchestrator outage 4s mid-task", "task_status": r["status"], "progress_events": len(prog), "expected": 10,
               "gap_free": seqs == list(range(seqs[0], seqs[0] + len(seqs))), "replayed_events": sum(1 for e in st.events if e.get("replayed")),
               "dup_suppressed": st.dup_events, "worker_connects": st.connects}
        print(json.dumps(out)); json.dump(out, open(os.path.join(ROOT, "results", "worker_replay_results.json"), "w"), indent=2)
        assert out["gap_free"] and out["progress_events"] == 10 and out["replayed_events"] > 0
        print("PASS")
    finally:
        w.terminate(); w.wait(10)
if __name__ == "__main__":
    asyncio.run(main())
