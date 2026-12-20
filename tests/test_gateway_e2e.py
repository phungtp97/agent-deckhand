#!/usr/bin/env python3
"""Mode 3 end-to-end: agent-pool's real gateway (bridges/discord/gateway.py) <-> this repo's worker connector.

Covers what the old orchestrator tests did, against the gateway that replaced it:
HMAC mutual auth, register, delegate HTTP API validation, task run + progress, cancel,
gateway outage mid-task (replay, gap-free, no duplicates reach agent-pool), and a full
gateway restart (state lost).

Isolation: the agent-pool CLI is replaced by a recorder, so nothing touches agent-pool state.
Gateway source is located via AGENT_POOL_BRIDGES (path to bridges/discord) or the sibling
../agent-pool checkout; no bytecode is written there. Skips when neither is available.
No Flutter needed (uses the worker's built-in `sleep` task kind).
"""
import asyncio
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGES = os.environ.get("AGENT_POOL_BRIDGES") or os.path.join(os.path.dirname(ROOT), "agent-pool", "bridges", "discord")

try:
    import websockets
except ImportError:  # pragma: no cover
    raise unittest.SkipTest("websockets not installed (run scripts/install.sh)")
if not os.path.isfile(os.path.join(BRIDGES, "gateway.py")):
    raise unittest.SkipTest(f"agent-pool gateway not found at {BRIDGES}; set AGENT_POOL_BRIDGES")

sys.dont_write_bytecode = True  # never write __pycache__ into the agent-pool checkout
sys.path.insert(0, BRIDGES)
import gateway as gw  # noqa: E402

SECRET = secrets.token_hex(24)


class RecordingCli:
    """Stands in for `agent-pool` so the test never writes real agent-pool state."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self._lock = threading.Lock()
        self._n = 0

    def run(self, args, parse_json=False):
        with self._lock:
            self.calls.append(list(args))
            if args[:2] == ["remote", "register-run"]:
                self._n += 1
                return {"id": f"run-{self._n}"}
        return {} if parse_json else ""

    def remote_status(self):
        return {"workers": []}

    def find(self, *prefix):
        with self._lock:
            return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


class Harness:
    """Runs GatewayState behind the gateway's own WS handler and delegate HTTP server, restartable on one port."""

    def __init__(self, state):
        self.state = state
        self.server = gw.GatewayServer(state, host="127.0.0.1", port=0, delegate_port=0)
        self.ws_server = None
        self.port = 0

    async def start(self):
        self.server.loop = asyncio.get_running_loop()
        if self.server.delegate_http is None:
            self.server.delegate_http = gw.DelegateHttpServer(self.state, port=0, push_fn=self.server._push_outbox)
            self.server.delegate_http.start_background()
        self.ws_server = await websockets.serve(
            self.server.handle_ws, "127.0.0.1", self.port, process_request=self.server.http_request
        )
        self.port = self.ws_server.sockets[0].getsockname()[1]
        return self

    async def stop_ws(self):
        self.ws_server.close()
        await self.ws_server.wait_closed()
        self.server.worker_sockets.clear()

    async def close(self):
        if self.ws_server:
            await self.stop_ws()
        if self.server.delegate_http:
            await asyncio.to_thread(self.server.delegate_http.shutdown)

    @property
    def http(self):
        return f"http://127.0.0.1:{self.server.delegate_http.port}"

    def post(self, path, body):
        req = urllib.request.Request(self.http + path, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def get(self, path):
        with urllib.request.urlopen(self.http + path, timeout=5) as r:
            return json.loads(r.read())


def spawn_worker(port, wid, state_dir, secret=SECRET):
    env = {**os.environ, "WORKER_SECRET": secret}
    # same entry point as `deckhand connect`
    return subprocess.Popen(
        [sys.executable, "-m", "worker.cli", "connect", "--url", f"ws://127.0.0.1:{port}/worker",
         "--worker-id", wid, "--state-dir", state_dir, "--heartbeat", "0.5"],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
        stderr=None if os.environ.get("E2E_VERBOSE") else subprocess.DEVNULL,
    )


async def wait_for(pred, timeout=30, step=0.1):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if pred():
            return True
        await asyncio.sleep(step)
    return False


class GatewayE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._kinds = gw.ALLOWED_DELEGATE_KINDS
        gw.ALLOWED_DELEGATE_KINDS = self._kinds | {"sleep"}  # test-only kind; needs no toolchain
        self.cli = RecordingCli()
        self.state = gw.GatewayState(SECRET, self.cli)
        self.h = await Harness(self.state).start()
        self.tmp = tempfile.mkdtemp()
        self.procs = []

    async def asyncTearDown(self):
        def reap(p):
            p.terminate()
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                p.kill()

        await asyncio.gather(*(asyncio.to_thread(reap, p) for p in self.procs))
        await self.h.close()
        gw.ALLOWED_DELEGATE_KINDS = self._kinds

    async def _worker(self, wid="w1", secret=SECRET):
        p = spawn_worker(self.h.port, wid, os.path.join(self.tmp, wid), secret)
        self.procs.append(p)
        return p

    async def _connected(self, wid="w1"):
        ok = await wait_for(lambda: wid in self.h.server.worker_sockets and self.cli.find("remote", "register-worker"))
        self.assertTrue(ok, "worker did not connect and register")

    def _delegate(self, seconds, wid="w1"):
        code, rec = self.h.post("/api/delegate", {"repo": "demo", "branch": "feat/x", "kind": "sleep",
                                                 "params": {"seconds": seconds}, "worker_id": wid})
        self.assertEqual(code, 200, rec)
        return rec

    async def _done(self, tid, timeout=40):
        terminal = ("succeeded", "failed", "cancelled")
        ok = await wait_for(lambda: (self.state.get_delegate(tid) or {}).get("status") in terminal, timeout)
        self.assertTrue(ok, f"task {tid} did not finish: {self.state.get_delegate(tid)}")
        return self.state.get_delegate(tid)

    def _progress(self, run_id):
        return [c[c.index("--message") + 1] for c in self.cli.find("remote", "progress", run_id)]

    async def test_handshake_and_register(self):
        await self._worker()
        await self._connected()
        reg = self.cli.find("remote", "register-worker")[0]
        self.assertEqual(reg[reg.index("--id") + 1], "w1")
        self.assertTrue(self.state.sessions["w1"]["session_id"])

    async def test_wrong_secret_rejected(self):
        await self._worker("evil", secret="wrong")
        await asyncio.sleep(2.5)
        self.assertNotIn("evil", self.h.server.worker_sockets)
        self.assertNotIn("evil", self.state.sessions)
        self.assertEqual(self.cli.find("remote", "register-worker"), [])

    async def test_delegate_api_validation(self):
        cases = [({"repo": "demo", "branch": "main", "kind": "sleep"}, "protected"),
                 ({"repo": "demo", "branch": "release/1.0", "kind": "sleep"}, "protected"),
                 ({"repo": "demo", "branch": "feat/x", "kind": "shell"}, "disallowed"),
                 ({"repo": " ", "branch": "feat/x", "kind": "sleep"}, "repo is required"),
                 ({"branch": "feat/x", "kind": "sleep"}, "missing field")]
        for body, needle in cases:
            code, out = self.h.post("/api/delegate", body)
            self.assertEqual(code, 400, body)
            self.assertIn(needle, out["error"])
        self.assertEqual(self.cli.find("remote", "register-run"), [])

    async def test_task_runs_with_progress(self):
        await self._worker()
        await self._connected()
        rec = self._delegate(3)
        done = await self._done(rec["task_id"])
        self.assertEqual(done["status"], "succeeded")
        self.assertEqual(done["result"], {"slept": 3})
        self.assertEqual(self._progress(rec["run_id"]), ["slept 1/3s", "slept 2/3s", "slept 3/3s"])
        states = [c[c.index("--state") + 1] for c in self.cli.find("remote", "state", rec["run_id"])]
        self.assertEqual(states[0], "running")
        self.assertEqual(states[-1], "succeeded")
        self.assertEqual(self.h.get(f"/api/delegate/{rec['task_id']}")["status"], "succeeded")

    async def test_cancel(self):
        await self._worker()
        await self._connected()
        rec = self._delegate(20)
        await wait_for(lambda: self._progress(rec["run_id"]))
        code, _ = self.h.post(f"/api/delegate/{rec['task_id']}/cancel", {})
        self.assertEqual(code, 200)
        res = await wait_for(lambda: self.cli.find("remote", "state", rec["run_id"], "--state", "cancelled"))
        self.assertTrue(res)
        await asyncio.sleep(1.5)
        self.assertLess(len(self._progress(rec["run_id"])), 20, "worker kept running after cancel")

    async def test_gateway_outage_mid_task_replays_without_gaps(self):
        await self._worker()
        await self._connected()
        rec = self._delegate(8)
        await wait_for(lambda: len(self._progress(rec["run_id"])) >= 2)
        await self.h.stop_ws()  # gateway socket down; GatewayState (sessions, seq) survives
        await asyncio.sleep(3.5)  # worker keeps running and buffers events
        await self.h.start()  # same port
        done = await self._done(rec["task_id"])
        self.assertEqual(done["status"], "succeeded")
        msgs = self._progress(rec["run_id"])
        self.assertEqual(msgs, [f"slept {i}/8s" for i in range(1, 9)], "progress must be complete, ordered, no dups")
        self.assertTrue(self.cli.find("remote", "state", rec["run_id"], "--state", "resuming"),
                        "agent-pool should be told the worker is resuming")
        self.assertEqual(self.state.sessions["w1"]["last_seq"] >= 8, True)

    async def test_gateway_restart_loses_state(self):
        """Known limitation: GatewayState is in memory. Documented, not desired."""
        await self._worker()
        await self._connected()
        rec = self._delegate(6)
        await wait_for(lambda: len(self._progress(rec["run_id"])) >= 1)
        await self.h.close()
        fresh_cli = RecordingCli()
        self.state = gw.GatewayState(SECRET, fresh_cli)
        port = self.h.port
        self.h = Harness(self.state)
        self.h.port = port
        await self.h.start()
        self.cli = fresh_cli
        await self._connected()  # worker reconnects and re-registers to the new gateway
        await asyncio.sleep(7)
        self.assertIsNone(self.state.get_delegate(rec["task_id"]), "new gateway has no record of the old task")
        self.assertEqual(fresh_cli.find("remote", "state", rec["run_id"]), [],
                         "the result of the in-flight task is never reported to agent-pool")


if __name__ == "__main__":
    unittest.main(verbosity=2)
