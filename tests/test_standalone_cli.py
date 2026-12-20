import asyncio
import io
import json
import os
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from PIL import Image

from plugins.discord.adapter import (
    IS_COMPONENTS_V2,
    build_alert_card,
    build_approval_card,
    build_multipart_payload,
    build_progress_card,
    build_qr_stream_card,
    build_ssl_context,
    build_task_card,
    build_uat_evidence_card,
    build_v2_live_dashboard,
    build_v2_slow_task_report,
    build_v2_stream_card,
    build_v2_uat_dashboard,
    card_to_discord_payload,
    generate_demo_ui_assets,
)
from worker import cli
from worker.android import (
    android_interact,
    detect_android_package,
    launch_flutter_android,
    parse_ui_tree_xml,
)
from worker.discord_bot import DiscordBotRunner, load_env_file, parse_discord_command
from worker.executor import LocalTaskManager, RepoAllowlist, normalize_repo
from worker.serve import (
    LiveDiscordDashboard,
    StandaloneHttpServer,
    is_safe_bind_host,
    load_or_create_token,
    mint_ui_ticket,
    verify_ui_ticket,
)


def _http_json(url: str, method: str = "GET", body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        e.close()
        return e.code, json.loads(raw) if raw else {}


class TestAllowlistAndExecutor(unittest.TestCase):
    def test_repo_allowlist_default_deny_url_normalization_and_traversal(self):
        deny = RepoAllowlist()
        self.assertFalse(deny.is_allowed("demo-app"))

        self.assertEqual(normalize_repo("git@gitlab.com:Org/Demo-App.git"), "org/demo-app")
        self.assertEqual(normalize_repo("https://github.com/org/demo-app/tree/main"), "org/demo-app")
        self.assertEqual(normalize_repo("https://gitlab.com/org/demo-app/-/merge_requests/12"), "org/demo-app")

        with tempfile.TemporaryDirectory() as ws:
            app_dir = os.path.join(ws, "org", "demo-app")
            outside = os.path.join(os.path.dirname(ws), "outside-repo")
            os.makedirs(app_dir, exist_ok=True)
            os.makedirs(outside, exist_ok=True)

            al = RepoAllowlist(["org/demo-app"], workspace_root=ws)
            self.assertTrue(al.is_allowed("https://github.com/org/demo-app"))
            self.assertTrue(al.is_allowed("demo-app"))
            self.assertFalse(al.is_allowed("other-repo"))
            self.assertEqual(al.resolve_repo_dir("demo-app"), os.path.realpath(app_dir))

            with self.assertRaises(PermissionError):
                al.resolve_repo_dir("other-repo")
            with self.assertRaises(ValueError):
                al.resolve_repo_dir("demo-app", explicit_dir=outside)
            with self.assertRaises(ValueError):
                al.resolve_repo_dir("../demo-app")

    def test_task_manager_guards_redaction_and_async_cancel(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "repo")
            os.makedirs(repo_dir)
            al = RepoAllowlist(["demo-app"], workspace_root=tmp, repo_map={"demo-app": repo_dir})
            mgr = LocalTaskManager(worker_id="w-test", state_dir=tmp, allowlist=al, extra_secrets=("super-secret-val",))

            with self.assertRaises(ValueError):
                mgr.run_compute("demo-app", "main", "flutter_test")
            with self.assertRaises(ValueError):
                mgr.run_compute("demo-app", "feat/x", "bad_preset")

            def fake_compute(rdir, branch, preset, timeout_s=300, extra_secrets=()):
                return {
                    "ok": True,
                    "preset": preset,
                    "branch": branch,
                    "exit_code": 0,
                    "stdout_tail": "Bearer super-secret-val passed",
                    "stderr_tail": "",
                    "uat_mode": "simulated-linux",
                    "needs_native_validation": False,
                }

            done = mgr.run_compute("demo-app", "feat/x", "flutter_test", compute_fn=fake_compute)
            self.assertEqual(done["status"], "succeeded")
            self.assertEqual(done["progress"], 100)
            self.assertNotIn("super-secret-val", json.dumps(done))

            with mock.patch(
                "worker.executor.run_compute_preset",
                side_effect=lambda *a, **k: (time.sleep(0.05) or {"ok": True, "exit_code": 0}),
            ):
                queued = mgr.submit_async("compute.run", {"repo": "demo-app", "branch": "feat/y", "preset": "pytest"})
                self.assertEqual(queued["status"], "queued")
                cancelled = mgr.cancel_task(queued["task_id"])
                self.assertIsNotNone(cancelled)
                self.assertTrue(cancelled["cancel_requested"])
                time.sleep(0.08)
                self.assertGreaterEqual(len(mgr.list_tasks()), 2)
            mgr.close()


class TestStandaloneHttpAndMcpServer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_dir = os.path.join(self.tmp.name, "demo-app")
        os.makedirs(self.repo_dir)
        self.token = "tok-synthetic-test-0123456789abcdef"
        al = RepoAllowlist(["org/demo-app"], workspace_root=self.tmp.name, repo_map={"org/demo-app": self.repo_dir})
        self.mgr = LocalTaskManager(worker_id="srv-test", state_dir=self.tmp.name, allowlist=al)
        self.srv = StandaloneHttpServer(self.mgr, token=self.token, host="127.0.0.1", port=0)
        self.srv.start_background()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.mgr.close()
        self.tmp.cleanup()

    def test_bind_host_guard_and_token_file_permissions(self):
        self.assertTrue(is_safe_bind_host("127.0.0.1"))
        self.assertTrue(is_safe_bind_host("localhost"))
        self.assertTrue(is_safe_bind_host("100.64.1.2"))
        self.assertFalse(is_safe_bind_host("0.0.0.0"))
        with self.assertRaises(ValueError):
            StandaloneHttpServer(self.mgr, token=self.token, host="0.0.0.0", port=0)

        with tempfile.TemporaryDirectory() as tdir:
            tok, tf = load_or_create_token(generate=True, state_dir=tdir)
            self.assertTrue(len(tok) >= 32)
            self.assertIsNotNone(tf)
            self.assertEqual(os.stat(tf).st_mode & 0o777, 0o600)

    def test_rest_auth_health_tasks_and_artifacts(self):
        code, _ = _http_json(f"{self.base}/health")
        self.assertEqual(code, 401)
        code, _ = _http_json(f"{self.base}/health", token="wrong")
        self.assertEqual(code, 401)

        code, body = _http_json(f"{self.base}/health", token=self.token)
        self.assertEqual(code, 200)
        self.assertEqual(body["worker_id"], "srv-test")

        code, _ = _http_json(
            f"{self.base}/tasks",
            method="POST",
            token=self.token,
            body={"kind": "compute.run", "params": {"repo": "evil-repo", "branch": "feat/x", "preset": "pytest"}},
        )
        self.assertEqual(code, 403)

        code, _ = _http_json(
            f"{self.base}/tasks",
            method="POST",
            token=self.token,
            body={"kind": "compute.run", "params": {"repo": "demo-app", "branch": "main", "preset": "pytest"}},
        )
        self.assertEqual(code, 400)

        with mock.patch(
            "worker.executor.run_compute_preset",
            return_value={
                "ok": True,
                "preset": "pytest",
                "branch": "feat/ok",
                "exit_code": 0,
                "stdout_tail": "1 passed",
                "stderr_tail": "",
                "uat_mode": "simulated-linux",
                "needs_native_validation": False,
            },
        ):
            code, task = _http_json(
                f"{self.base}/tasks",
                method="POST",
                token=self.token,
                body={
                    "kind": "compute.run",
                    "wait": True,
                    "params": {"repo": "org/demo-app", "branch": "feat/ok", "preset": "pytest"},
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(task["status"], "succeeded")

        # Artifact path traversal is blocked
        code, _ = _http_json(f"{self.base}/artifacts/%2e%2e%2fserve_token", token=self.token)
        self.assertEqual(code, 400)

    def test_mcp_initialize_tools_list_and_calls(self):
        # Negotiate 2025-06-18 + verify Mcp-Session-Id header + X-API-Key auth
        req = urllib.request.Request(
            f"{self.base}/mcp",
            data=json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
            ).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-API-Key": self.token},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            self.assertTrue(bool(resp.headers.get("Mcp-Session-Id")))
            init = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(init["result"]["serverInfo"]["name"], "remote-worker")
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")

        # Notification returns 202 empty
        code, _ = _http_json(
            f"{self.base}/mcp",
            method="POST",
            token=self.token,
            body={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        self.assertEqual(code, 202)

        # Ping returns empty result
        code, ping = _http_json(
            f"{self.base}/mcp",
            method="POST",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 99, "method": "ping"},
        )
        self.assertEqual(code, 200)
        self.assertEqual(ping["result"], {})

        # GET /mcp -> 405, DELETE /mcp -> 204
        code, _ = _http_json(f"{self.base}/mcp", method="GET", token=self.token)
        self.assertEqual(code, 405)
        code, _ = _http_json(f"{self.base}/mcp", method="DELETE", token=self.token)
        self.assertEqual(code, 204)

        code, listed = _http_json(
            f"{self.base}/mcp",
            method="POST",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        self.assertEqual(code, 200)
        names = {t["name"] for t in listed["result"]["tools"]}
        self.assertEqual(
            names,
            {
                "worker_health",
                "run_compute",
                "run_sdlc",
                "annotate_bug",
                "task_status",
                "flutter_mcp_tools",
                "flutter_mcp_call",
                "android_devices",
                "android_boot",
                "android_launch_flutter",
                "android_ui_tree",
                "android_interact",
                "android_screenshot",
                "android_screenrecord",
                "dashboard_view",
                "repo_list",
                "repo_read",
                "repo_write",
                "repo_patch",
                "repo_git",
                "delegate_agent",
            },
        )

        code, health_res = _http_json(
            f"{self.base}/mcp",
            method="POST",
            token=self.token,
            body={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "worker_health", "arguments": {}}},
        )
        self.assertEqual(code, 200)
        self.assertFalse(health_res["result"]["isError"])

        code, guard_err = _http_json(
            f"{self.base}/mcp",
            method="POST",
            token=self.token,
            body={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "run_compute", "arguments": {"repo": "org/demo-app", "branch": "main", "preset": "pytest"}},
            },
        )
        self.assertEqual(code, 200)
        self.assertTrue(guard_err["result"]["isError"])

        with mock.patch(
            "worker.executor.run_compute_preset",
            return_value={
                "ok": True,
                "preset": "pytest",
                "branch": "feat/mcp",
                "exit_code": 0,
                "stdout_tail": "ok",
                "stderr_tail": "",
                "uat_mode": "simulated-linux",
                "needs_native_validation": False,
            },
        ):
            # Default async returns queued task_id immediately (safe under Muse 45s timeout)
            code, async_res = _http_json(
                f"{self.base}/mcp",
                method="POST",
                token=self.token,
                body={
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "run_compute", "arguments": {"repo": "demo-app", "branch": "feat/mcp", "preset": "pytest"}},
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(async_res["result"]["isError"])
            queued = json.loads(async_res["result"]["content"][0]["text"])
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(queued["poll_tool"], "task_status")
            time.sleep(0.1)
            code, polled = _http_json(
                f"{self.base}/mcp",
                method="POST",
                token=self.token,
                body={
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "task_status", "arguments": {"task_id": queued["task_id"]}},
                },
            )
            self.assertEqual(code, 200)
            polled_data = json.loads(polled["result"]["content"][0]["text"])
            self.assertEqual(polled_data["status"], "succeeded")

            # Explicit wait=True runs synchronously
            code, sync_res = _http_json(
                f"{self.base}/mcp",
                method="POST",
                token=self.token,
                body={
                    "jsonrpc": "2.0",
                    "id": 7,
                    "method": "tools/call",
                    "params": {
                        "name": "run_compute",
                        "arguments": {"repo": "demo-app", "branch": "feat/mcp", "preset": "pytest", "wait": True},
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertFalse(sync_res["result"]["isError"])
            sync_data = json.loads(sync_res["result"]["content"][0]["text"])
            self.assertEqual(sync_data["status"], "succeeded")


class FakeDiscordRest:
    def __init__(self):
        self.sent: list[tuple[str, dict, list[str] | None]] = []
        self.raw_sent: list[tuple[str, dict, list[str] | None]] = []
        self.edited: list[tuple[str, str, dict]] = []
        self.pinned: list[tuple[str, str]] = []
        self.interactions: list[tuple[str, str, int, dict | None]] = []
        self._seq = 0

    def send_message(self, channel_id: str, card: dict, files=None) -> dict:
        self._seq += 1
        self.sent.append((channel_id, card, files))
        return {"id": f"msg-{self._seq}"}

    def send_raw_payload(self, channel_id: str, payload: dict, files=None, timeout_s=None) -> dict:
        self._seq += 1
        self.raw_sent.append((channel_id, payload, files))
        return {"id": f"raw-{self._seq}"}

    def edit_message(self, channel_id: str, message_id: str, card: dict) -> dict:
        self.edited.append((channel_id, message_id, card))
        return {"id": message_id}

    def edit_raw_payload(self, channel_id: str, message_id: str, payload: dict) -> dict:
        self.edited.append((channel_id, message_id, payload))
        return {"id": message_id}

    def respond_interaction(self, interaction_id: str, interaction_token: str, response_type: int, data=None) -> dict:
        self.interactions.append((interaction_id, interaction_token, response_type, data))
        return {"ok": True}

    def pin_message(self, channel_id: str, message_id: str) -> dict:
        self.pinned.append((channel_id, message_id))
        return {"ok": True}


class TestDiscordAdapterAndBot(unittest.TestCase):
    def test_all_6_cards_to_discord_payload_and_multipart(self):
        self.assertEqual(build_ssl_context().verify_mode, ssl.CERT_REQUIRED)
        cards = [
            build_task_card("t1", "org/app", "feat/x", "running", extra_secrets=("secret999",)),
            build_progress_card("t1", 2, 4, "Bearer secret999", extra_secrets=("secret999",)),
            build_approval_card("t1", "Push PR?", "app:1", "rej:1"),
            build_qr_stream_card("t1", "https://viewer.example/watch?t=1", 900),
            build_uat_evidence_card("t1", "simulated-linux", False, ["/tmp/a.png"]),
            build_alert_card("t1", "failed with secret999", extra_secrets=("secret999",)),
        ]
        for c in cards:
            p = card_to_discord_payload(c, extra_secrets=("secret999",))
            self.assertIn("embeds", p)
            self.assertNotIn("secret999", json.dumps(p))

        with tempfile.TemporaryDirectory() as tmp:
            png = os.path.join(tmp, "shot.png")
            Image.new("RGB", (16, 16), (10, 20, 30)).save(png, "PNG")
            body, ctype = build_multipart_payload(cards[5], [png])
            self.assertIn("multipart/form-data; boundary=", ctype)
            self.assertIn(b'name="payload_json"', body)
            self.assertIn(b'filename="shot.png"', body)

    def test_parse_discord_commands(self):
        self.assertIsNone(parse_discord_command("hello team"))
        self.assertEqual(parse_discord_command("!rw")["cmd"], "help")
        self.assertEqual(parse_discord_command("!rw help")["cmd"], "help")
        self.assertEqual(parse_discord_command("!rw status")["cmd"], "status")
        self.assertEqual(
            parse_discord_command("!rw run flutter_test org/app feat/login"),
            {"cmd": "run", "preset": "flutter_test", "repo": "org/app", "branch": "feat/login"},
        )
        self.assertEqual(
            parse_discord_command("!rw sdlc org/app login-bug --integration"),
            {
                "cmd": "sdlc",
                "repo": "org/app",
                "issue_slug": "login-bug",
                "run_integration": True,
                "push": False,
                "create_mr": False,
            },
        )
        self.assertEqual(parse_discord_command("!rw cancel tsk-123"), {"cmd": "cancel", "task_id": "tsk-123"})
        self.assertEqual(parse_discord_command("!rw unknown")["cmd"], "error")

    def test_bot_runner_fail_closed_and_progress_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "app")
            os.makedirs(repo_dir)
            al = RepoAllowlist(["org/app"], workspace_root=tmp, repo_map={"org/app": repo_dir})
            mgr = LocalTaskManager(worker_id="dc-test", state_dir=tmp, allowlist=al)
            fake_rest = FakeDiscordRest()

            with self.assertRaises(ValueError):
                DiscordBotRunner(mgr, "bot-tok", "chan-1", [])

            bot = DiscordBotRunner(mgr, "bot-tok", "chan-1", ["user-1"], rest_client=fake_rest)

            async def _run_cases():
                # Bot author, wrong channel, unauthorized user ignored
                self.assertIsNone(await bot.handle_message({"channel_id": "chan-1", "author": {"id": "user-1", "bot": True}, "content": "!rw status"}))
                self.assertIsNone(await bot.handle_message({"channel_id": "chan-other", "author": {"id": "user-1"}, "content": "!rw status"}))
                self.assertIsNone(await bot.handle_message({"channel_id": "chan-1", "author": {"id": "stranger"}, "content": "!rw status"}))

                # Authorized status
                await bot.handle_message({"channel_id": "chan-1", "author": {"id": "user-1"}, "content": "!rw status"})
                self.assertEqual(len(fake_rest.sent), 1)

                # Authorized run emits initial progress card, edits in-place, and posts final card
                with mock.patch(
                    "worker.executor.run_compute_preset",
                    return_value={
                        "ok": True,
                        "preset": "pytest",
                        "branch": "feat/dc",
                        "exit_code": 0,
                        "stdout_tail": "ok",
                        "stderr_tail": "",
                        "uat_mode": "simulated-linux",
                        "needs_native_validation": False,
                    },
                ):
                    await bot.handle_message(
                        {"channel_id": "chan-1", "author": {"id": "user-1"}, "content": "!rw run pytest org/app feat/dc"}
                    )
                self.assertEqual(fake_rest.sent[1][1]["card_type"], "progress")
                self.assertGreaterEqual(len(fake_rest.edited), 2)
                self.assertEqual(fake_rest.sent[-1][1]["card_type"], "uat_evidence")

            asyncio.run(_run_cases())
            mgr.close()

    def test_v2_showcase_and_interactions(self):
        self.assertEqual(parse_discord_command("!rw demo"), {"cmd": "demo"})
        with tempfile.TemporaryDirectory() as tmp:
            assets = generate_demo_ui_assets(tmp)
            for k in ("raw_path", "ann_path", "qr_path"):
                self.assertTrue(os.path.isfile(assets[k]))

            uat = build_v2_uat_dashboard("a.png", "b.png", "app-id", "rej-id")
            self.assertEqual(uat["flags"], IS_COMPONENTS_V2)
            container = uat["components"][0]
            self.assertEqual(container["type"], 17)
            types = [c["type"] for c in container["components"]]
            self.assertIn(12, types)  # MediaGallery
            gallery = next(c for c in container["components"] if c["type"] == 12)
            self.assertEqual(len(gallery["items"]), 2)
            select_rows = [c for c in container["components"] if c["type"] == 1 and c["components"][0]["type"] == 3]
            self.assertEqual(len(select_rows), 1)

            stream_card = build_v2_stream_card("qr.png", "demo-01")
            self.assertEqual(stream_card["flags"], IS_COMPONENTS_V2)
            self.assertEqual(stream_card["components"][0]["components"][0]["accessory"]["type"], 11)

            mgr = LocalTaskManager(worker_id="v2-test", state_dir=tmp, allowlist=RepoAllowlist(["org/app"], workspace_root=tmp))
            fake = FakeDiscordRest()
            bot = DiscordBotRunner(mgr, "bot-tok", "chan-1", ["user-1"], rest_client=fake)

            async def _run():
                out = await bot.send_ui_showcase("user-1", step_delay_s=0)
                self.assertEqual(len(out), 3)
                self.assertEqual(len(fake.raw_sent), 2)
                self.assertEqual(len(fake.edited), 3)

                # Extract signed approve custom_id from UAT dashboard
                uat_sent = fake.raw_sent[0][1]["components"][0]["components"]
                btn_row = uat_sent[-1]["components"]
                approve_cid = btn_row[0]["custom_id"]

                # Unauthorized user rejected
                await bot.handle_interaction({"id": "i1", "token": "t1", "type": 3, "user": {"id": "evil"}, "data": {"custom_id": approve_cid}})
                self.assertEqual(fake.interactions[-1][2], 4)
                self.assertIn("Unauthorized", fake.interactions[-1][3]["content"])

                # Modal trigger returns type 9
                await bot.handle_interaction({"id": "i2", "token": "t2", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": "demo:modal"}})
                self.assertEqual(fake.interactions[-1][2], 9)

                # Select dropdown returns ephemeral confirmation
                await bot.handle_interaction({"id": "i3", "token": "t3", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": "demo:preset_select", "values": ["flutter_analyze"]}})
                self.assertIn("flutter_analyze", fake.interactions[-1][3]["content"])

                # Signed approve succeeds once and rejects replay on 2nd click
                await bot.handle_interaction({"id": "i4", "token": "t4", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": approve_cid}})
                self.assertIn("Verified signed action", fake.interactions[-1][3]["content"])
                await bot.handle_interaction({"id": "i5", "token": "t5", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": approve_cid}})
                self.assertIn("rejected", fake.interactions[-1][3]["content"])

                # Modal submit extracts text inputs
                await bot.handle_interaction({
                    "id": "i6",
                    "token": "t6",
                    "type": 5,
                    "user": {"id": "user-1"},
                    "data": {
                        "custom_id": "demo:note_modal",
                        "components": [
                            {"type": 1, "components": [{"type": 4, "custom_id": "branch", "value": "feat/login-ui"}]},
                            {"type": 1, "components": [{"type": 4, "custom_id": "note", "value": "Overflow on right"}]},
                        ],
                    },
                })
                self.assertIn("feat/login-ui", fake.interactions[-1][3]["content"])
                self.assertIn("Overflow on right", fake.interactions[-1][3]["content"])

            asyncio.run(_run())
            mgr.close()


class TestCliAndLocalSkill(unittest.TestCase):
    def test_doctor_wrapper_and_bootstrap_cli(self):
        out = subprocess.check_output([os.path.join(ROOT, "remote-worker"), "doctor", "--json"], text=True)
        rep = json.loads(out)
        self.assertIn("core_ready", rep)
        self.assertIn("flutter_test", rep["presets"])

        with tempfile.TemporaryDirectory() as tmp:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli.main(
                    [
                        "bootstrap",
                        "--state-dir",
                        tmp,
                        "--worker-id",
                        "cli-w1",
                        "--repo-url",
                        "git@github.com:org/app.git",
                    ]
                )
            self.assertEqual(rc, 0)
            info = json.loads(buf.getvalue())
            self.assertIn("ssh-ed25519 ", info["ssh_public_key"])
            self.assertNotIn("PRIVATE KEY", buf.getvalue())

            env_p = os.path.join(tmp, "worker.env")
            with open(env_p, "w", encoding="utf-8") as f:
                f.write("# comment\nALLOWED_REPOS=\"org/app\"\nDISCORD_CHANNEL_ID=123\n")
            parsed = load_env_file(env_p)
            self.assertEqual(parsed, {"ALLOWED_REPOS": "org/app", "DISCORD_CHANNEL_ID": "123"})

    def test_local_skill_frontmatter_and_no_model(self):
        skill_path = os.path.join(ROOT, "skills", "remote-worker", "SKILL.md")
        self.assertTrue(os.path.isfile(skill_path))
        with open(skill_path, encoding="utf-8") as f:
            txt = f.read()
        self.assertTrue(txt.startswith("---\n"))
        self.assertIn("name: remote-worker", txt)
        self.assertNotIn("\nmodel:", txt.lower())


class TestAndroidPrimitives(unittest.TestCase):
    def test_detect_package_xml_parse_and_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            g_dir = os.path.join(tmp, "android", "app")
            os.makedirs(g_dir)
            with open(os.path.join(g_dir, "build.gradle.kts"), "w", encoding="utf-8") as f:
                f.write('defaultConfig {\n    applicationId = "dev.example.demo"\n}\n')
            self.assertEqual(detect_android_package(tmp), "dev.example.demo")

        xml_sample = (
            '<hierarchy rotation="0">'
            '<node text="" content-desc="" resource-id="" class="android.widget.FrameLayout" clickable="false" bounds="[0,0][1080,2400]">'
            '<node text="0" content-desc="" resource-id="" class="android.view.View" clickable="false" bounds="[500,1000][580,1100]" />'
            '<node text="" content-desc="Increment" resource-id="" class="android.widget.Button" clickable="true" bounds="[880,2100][1020,2240]" />'
            '</node></hierarchy>'
        )
        nodes = parse_ui_tree_xml(xml_sample)
        self.assertEqual(len(nodes), 2)
        self.assertEqual(nodes[0]["text"], "0")
        self.assertEqual((nodes[0]["center_x"], nodes[0]["center_y"]), (540, 1050))
        self.assertEqual(nodes[1]["content_desc"], "Increment")
        self.assertEqual((nodes[1]["center_x"], nodes[1]["center_y"]), (950, 2170))
        self.assertTrue(nodes[1]["clickable"])

        with self.assertRaises(ValueError):
            android_interact("rm_rf")
        with self.assertRaises(ValueError):
            launch_flutter_android("/tmp", "main")

    def test_pinned_live_dashboard_create_pin_and_edit_in_place(self):
        dash = build_v2_live_dashboard(
            health={
                "worker_id": "mac-test",
                "host": "test-host",
                "mem_used_mib": 8192,
                "mem_total_mib": 16384,
                "cpu_pct": 12.5,
                "active_tasks": 1,
                "allowed_repos": ["flutter-demo"],
            },
            android_info={
                "flutter_bin": "/opt/flutter/bin/flutter",
                "avds": ["Medium_Phone"],
                "devices": [{"id": "emulator-5554", "state": "device"}],
            },
            tasks=[{"task_id": "tsk-1", "kind": "android.launch_flutter", "status": "running", "progress": 40, "step_label": "Building APK"}],
            updated_at=1700000000,
        )
        self.assertEqual(dash["flags"], IS_COMPONENTS_V2)
        self.assertEqual(dash["components"][0]["accent_color"], 0x0070F3)
        joined = json.dumps(dash)
        self.assertIn("<t:1700000000:R>", joined)
        self.assertIn("emulator-5554", joined)
        self.assertIn("tsk-1", joined)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = LocalTaskManager(worker_id="dash-test", state_dir=tmp)
            fake = FakeDiscordRest()
            live = LiveDiscordDashboard(
                mgr, "bot-tok", "chan-1", interval_s=5.0, include_agent_pool=False, rest_client=fake
            )
            with mock.patch("worker.serve.list_android_devices", return_value={"flutter_bin": "/bin/flutter", "avds": ["Medium_Phone"], "devices": []}):
                r1 = live.sync_once()
                self.assertEqual(r1["action"], "created")
                self.assertTrue(r1["pinned"])
                self.assertEqual(len(fake.raw_sent), 1)
                self.assertEqual(len(fake.pinned), 1)

                r2 = live.sync_once()
                self.assertEqual(r2["action"], "skipped")

                r3 = live.sync_once(force=True)
                self.assertEqual(r3["action"], "edited")
                self.assertEqual(len(fake.pinned), 1)
                self.assertEqual(len(fake.edited), 1)

                # Transient network error MUST preserve message_id and never send duplicate messages
                orig_mid = live.message_id
                with mock.patch.object(fake, "edit_raw_payload", side_effect=OSError("Network is unreachable")):
                    with self.assertRaises(OSError):
                        live.sync_once(force=True)
                self.assertEqual(live.message_id, orig_mid)
                self.assertEqual(len(fake.raw_sent), 1)

                r4 = live.sync_once(force=True)
                self.assertEqual(r4["action"], "edited")
                self.assertEqual(len(fake.raw_sent), 1)

                # Explicit Discord HTTP 404 (deleted message) DOES recreate the dashboard
                with mock.patch.object(
                    fake, "edit_raw_payload", side_effect=RuntimeError("Discord HTTP 404: Unknown Message")
                ):
                    r5 = live.sync_once(force=True)
                self.assertEqual(r5["action"], "created")
                self.assertEqual(len(fake.raw_sent), 2)
            mgr.close()

    def test_multi_worker_tabs_pagination_and_bot_update(self):
        tasks_12 = [
            {"task_id": f"tsk-{i}", "kind": "compute.run", "status": "succeeded", "progress": 100, "step_label": f"Step {i}"}
            for i in range(1, 13)
        ]
        two_workers = [
            {"worker_id": "mac-local", "host": "h1", "status": "online", "mem_used_mib": 1024, "mem_total_mib": 8192, "tasks": tasks_12},
            {"worker_id": "agy-devbox-01", "host": "devbox", "status": "busy", "active_tasks": 1, "mem_used_mib": 2048, "mem_total_mib": 8192, "tasks": []},
        ]
        p1 = build_v2_live_dashboard(workers=two_workers, active_worker_id="mac-local", page=1, page_size=5)
        kids = p1["components"][0]["components"]
        tab_row = kids[0]["components"]
        self.assertEqual([b["style"] for b in tab_row], [1, 2])
        pg_row = next(c for c in kids if c["type"] == 1 and any(x["custom_id"] == "dash:page_info" for x in c["components"]))["components"]
        self.assertTrue(pg_row[0]["disabled"])  # Prev disabled on page 1
        self.assertEqual(pg_row[1]["label"], "Page 1/3")
        self.assertFalse(pg_row[2]["disabled"])

        p3 = build_v2_live_dashboard(workers=two_workers, active_worker_id="mac-local", page=3, page_size=5)
        pg_row3 = next(c for c in p3["components"][0]["components"] if c["type"] == 1 and any(x["custom_id"] == "dash:page_info" for x in c["components"]))["components"]
        self.assertFalse(pg_row3[0]["disabled"])
        self.assertEqual(pg_row3[1]["label"], "Page 3/3")
        self.assertTrue(pg_row3[2]["disabled"])  # Next disabled on page 3

        # >5 workers falls back to StringSelect dropdown
        six_workers = [{"worker_id": f"w-{i}", "tasks": []} for i in range(6)]
        d6 = build_v2_live_dashboard(workers=six_workers, active_worker_id="w-2")
        self.assertEqual(d6["components"][0]["components"][0]["components"][0]["type"], 3)

        # Bot handles dash:page and dash:tab via type 7 UPDATE_MESSAGE
        with tempfile.TemporaryDirectory() as tmp:
            mgr = LocalTaskManager(worker_id="w-bot", state_dir=tmp)
            fake = FakeDiscordRest()
            bot = DiscordBotRunner(mgr, "bot-tok", "chan-1", ["user-1"], rest_client=fake)

            async def _go():
                with mock.patch("worker.serve.collect_dashboard_workers", return_value=two_workers):
                    await bot.handle_interaction(
                        {"id": "i1", "token": "t1", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": "dash:page:mac-local:2"}}
                    )
                    self.assertEqual(fake.interactions[-1][2], 7)
                    self.assertIn("Page 2/3", json.dumps(fake.interactions[-1][3]))

                    await bot.handle_interaction(
                        {"id": "i2", "token": "t2", "type": 3, "user": {"id": "user-1"}, "data": {"custom_id": "dash:tab:agy-devbox-01"}}
                    )
                    self.assertEqual(fake.interactions[-1][2], 7)
                    self.assertIn("agy-devbox-01", json.dumps(fake.interactions[-1][3]))

            asyncio.run(_go())
            mgr.close()

    def test_slow_task_live_log_tail_and_watchdog_cards(self):
        c_run = build_v2_slow_task_report(
            {"task_id": "tsk-s1", "kind": "android.boot", "status": "running", "progress": 25, "step_label": "Booting"},
            elapsed_s=95,
            log_tail=["line 1", "Bearer topsecret123"],
            extra_secrets=("topsecret123",),
        )
        self.assertEqual(c_run["components"][0]["accent_color"], 0xF5A623)
        self.assertNotIn("topsecret123", json.dumps(c_run))
        c_ok = build_v2_slow_task_report({"task_id": "tsk-s1", "kind": "android.boot", "status": "succeeded", "progress": 100}, 120, ["done"], next_check_s=None)
        self.assertEqual(c_ok["components"][0]["accent_color"], 0x30A46C)
        c_fail = build_v2_slow_task_report({"task_id": "tsk-s1", "kind": "android.boot", "status": "failed", "progress": 100}, 120, ["boom"], next_check_s=None)
        self.assertEqual(c_fail["components"][0]["accent_color"], 0xE5484D)

        with tempfile.TemporaryDirectory() as tmp:
            mgr = LocalTaskManager(worker_id="wd-test", state_dir=tmp, extra_secrets=("secret-xyz",))
            log_f = os.path.join(mgr.logs_dir, "slow.log")
            with open(log_f, "w", encoding="utf-8") as f:
                f.write("boot line A\nsecret-xyz line B\n")
            rec = mgr._create_task("android.boot", {"avd": "Medium_Phone"})
            tid = rec["task_id"]
            with mgr._lock:
                mgr.tasks[tid]["log_file"] = log_f
                mgr.tasks[tid]["created_at"] = int(time.time()) - 120

            snap = mgr.get_task(tid)
            self.assertGreaterEqual(snap["elapsed_s"], 119)
            self.assertIn("boot line A", "\n".join(snap["live_log_tail"]))
            self.assertNotIn("secret-xyz", "\n".join(snap["live_log_tail"]))

            fake = FakeDiscordRest()
            live = LiveDiscordDashboard(
                mgr, "bot-tok", "chan-1", slow_task_report_s=90.0, include_agent_pool=False, rest_client=fake
            )
            with mock.patch("worker.serve.list_android_devices", return_value={"flutter_bin": "/bin/flutter", "avds": [], "devices": []}):
                r1 = live.sync_once()
                self.assertEqual(r1["watchdog_sent"], 1)  # Check-in card sent while running
                self.assertEqual(len(fake.raw_sent), 2)  # Dashboard + slow check-in

                r2 = live.sync_once()
                self.assertEqual(r2["watchdog_sent"], 0)  # Throttled — no duplicate

                mgr._update_task(tid, status="succeeded", progress=100, step_label="Ready")
                r3 = live.sync_once()
                self.assertEqual(r3["watchdog_sent"], 1)  # Final completion card sent once

                r4 = live.sync_once()
                self.assertEqual(r4["watchdog_sent"], 0)  # No duplicate completion card
            mgr.close()


class TestOpenWorkspaceRepoOpsDelegateAndRecording(unittest.TestCase):
    def _init_git_repo(self, path: str, branch: str = "main"):
        os.makedirs(path, exist_ok=True)
        subprocess.run(["git", "init", "-b", branch], cwd=path, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.invalid"], cwd=path, check=True)
        with open(os.path.join(path, "hello.txt"), "w", encoding="utf-8") as f:
            f.write("line1\nline2\n")
        subprocess.run(["git", "add", "hello.txt"], cwd=path, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)

    def test_open_workspace_discovery_and_capacity_health(self):
        with tempfile.TemporaryDirectory() as ws:
            self._init_git_repo(os.path.join(ws, "alpha-app"), branch="feat/a")
            os.makedirs(os.path.join(ws, "org", "beta-lib"))
            with open(os.path.join(ws, "org", "beta-lib", "pubspec.yaml"), "w", encoding="utf-8") as f:
                f.write("name: beta_lib\n")
            os.makedirs(os.path.join(ws, "artifacts"))
            os.makedirs(os.path.join(ws, ".hidden"))

            al = RepoAllowlist(workspace_root=ws, open_workspace=True)
            discovered = al.discover_repos()
            names = [r["name"] for r in discovered]
            self.assertEqual(names, ["alpha-app", "org/beta-lib"])
            self.assertTrue(al.is_allowed("alpha-app"))
            self.assertTrue(al.is_allowed("beta-lib"))
            self.assertFalse(al.is_allowed("../escape"))
            self.assertEqual(al.resolve_repo_dir("alpha-app"), os.path.realpath(os.path.join(ws, "alpha-app")))
            with self.assertRaises(ValueError):
                al.resolve_repo_dir("../escape")

            mgr = LocalTaskManager(worker_id="cap-test", state_dir=ws, allowlist=al)
            health = mgr.health()
            self.assertIn("capacity", health)
            cap = health["capacity"]
            self.assertEqual(cap["workspace_mode"], "open_workspace")
            self.assertIn("sdks", cap)
            self.assertIn("coding_agents", cap)
            self.assertEqual([r["name"] for r in cap["repos"]], ["alpha-app", "org/beta-lib"])
            self.assertEqual(health["allowed_repos"], ["alpha-app", "org/beta-lib"])
            mgr.close()

    def test_repo_ops_mcp_and_guards(self):
        with tempfile.TemporaryDirectory() as ws:
            rpath = os.path.join(ws, "demo")
            self._init_git_repo(rpath, branch="main")
            al = RepoAllowlist(workspace_root=ws, open_workspace=True)
            mgr = LocalTaskManager(worker_id="ops-test", state_dir=ws, allowlist=al)
            srv = StandaloneHttpServer(mgr, token="tok-ops-0123456789abcdef", host="127.0.0.1", port=0)
            srv.start_background()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            tok = "tok-ops-0123456789abcdef"

            def _call(name, arguments):
                code, resp = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    token=tok,
                    body={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
                )
                self.assertEqual(code, 200)
                return resp["result"]["isError"], json.loads(resp["result"]["content"][0]["text"])

            try:
                # Omit repo -> list discovered repos
                err, repos_data = _call("repo_list", {})
                self.assertFalse(err)
                self.assertEqual([r["name"] for r in repos_data["repos"]], ["demo"])

                # Writing on protected branch `main` refused
                err, _ = _call("repo_write", {"repo": "demo", "path": "hello.txt", "content": "nope"})
                self.assertTrue(err)

                # Traversal & .git writes refused
                err, _ = _call("repo_write", {"repo": "demo", "path": "../evil.txt", "content": "x", "branch": "feat/demo"})
                self.assertTrue(err)
                err, _ = _call("repo_write", {"repo": "demo", "path": ".git/config", "content": "x", "branch": "feat/demo"})
                self.assertTrue(err)

                # Write on non-protected branch succeeds and checks out feat/demo
                err, wres = _call("repo_write", {"repo": "demo", "path": "sub/new.txt", "content": "alpha\nbeta\n", "branch": "feat/demo"})
                self.assertFalse(err)
                self.assertEqual(wres["branch"], "feat/demo")

                err, lres = _call("repo_list", {"repo": "demo"})
                self.assertFalse(err)
                self.assertIn("sub/new.txt", lres["files"])

                err, rres = _call("repo_read", {"repo": "demo", "path": "sub/new.txt", "start_line": 2, "end_line": 2})
                self.assertFalse(err)
                self.assertEqual(rres["content"], "beta\n")

                # Apply unified diff patch cleanly
                patch = (
                    "--- a/hello.txt\n"
                    "+++ b/hello.txt\n"
                    "@@ -1,2 +1,2 @@\n"
                    " line1\n"
                    "-line2\n"
                    "+line2-updated\n"
                )
                err, pres = _call("repo_patch", {"repo": "demo", "patch": patch})
                self.assertFalse(err)
                self.assertTrue(pres["ok"])

                err, gres = _call("repo_git", {"repo": "demo", "action": "commit", "message": "update demo"})
                self.assertFalse(err)
                self.assertTrue(gres["ok"])

                err, logres = _call("repo_git", {"repo": "demo", "action": "log"})
                self.assertFalse(err)
                self.assertIn("update demo", logres["output"])
            finally:
                srv.shutdown()
                mgr.close()

    def test_delegate_agent_async_and_guards(self):
        with tempfile.TemporaryDirectory() as ws:
            rpath = os.path.join(ws, "game")
            self._init_git_repo(rpath, branch="feat/2048")
            al = RepoAllowlist(workspace_root=ws, open_workspace=True)
            mgr = LocalTaskManager(worker_id="del-test", state_dir=ws, allowlist=al)
            srv = StandaloneHttpServer(mgr, token="tok-del-0123456789abcdef", host="127.0.0.1", port=0)
            srv.start_background()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            tok = "tok-del-0123456789abcdef"

            class FakeProc:
                def __init__(self):
                    self.pid = 4242
                    self.stdout = io.StringIO("planning changes\nedited lib/main.dart\n")
                    self.returncode = 0

                def wait(self, timeout=None):
                    return 0

            try:
                # Protected branch refused immediately
                code, bad = _http_json(
                    f"{base}/mcp",
                    method="POST",
                    token=tok,
                    body={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {"name": "delegate_agent", "arguments": {"repo": "game", "prompt": "hi", "branch": "main"}},
                    },
                )
                self.assertEqual(code, 200)
                self.assertTrue(bad["result"]["isError"])

                orig_popen = subprocess.Popen

                def fake_popen(cmd, *a, **k):
                    if cmd and cmd[0] == "/bin/agy":
                        return FakeProc()
                    return orig_popen(cmd, *a, **k)

                with mock.patch("worker.delegate.detect_coding_agents", return_value={"agy": "/bin/agy"}), mock.patch(
                    "worker.delegate.subprocess.Popen", side_effect=fake_popen
                ):
                    code, q = _http_json(
                        f"{base}/mcp",
                        method="POST",
                        token=tok,
                        body={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "delegate_agent",
                                "arguments": {"repo": "game", "prompt": "build 2048", "agent": "agy", "branch": "feat/2048"},
                            },
                        },
                    )
                    self.assertEqual(code, 200)
                    self.assertFalse(q["result"]["isError"])
                    tid = json.loads(q["result"]["content"][0]["text"])["task_id"]
                    deadline = time.monotonic() + 5.0
                    task = mgr.get_task(tid)
                    while task["status"] in ("queued", "running") and time.monotonic() < deadline:
                        time.sleep(0.05)
                        task = mgr.get_task(tid)
                    self.assertEqual(task["status"], "succeeded")
                    self.assertIn("edited lib/main.dart", "\n".join(task["live_log_tail"]))
            finally:
                srv.shutdown()
                mgr.close()

    def test_android_screenrecord_sigint_pull_and_discord_upload(self):
        from worker import android as android_mod

        with tempfile.TemporaryDirectory() as ws:
            mgr = LocalTaskManager(worker_id="rec-test", state_dir=ws)
            fake_rest = FakeDiscordRest()
            srv = StandaloneHttpServer(mgr, token="tok-rec-0123456789abcdef", host="127.0.0.1", port=0)
            srv.dashboard = LiveDiscordDashboard(
                mgr, "bot-tok", "chan-9", include_agent_pool=False, rest_client=fake_rest
            )
            srv.start_background()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            tok = "tok-rec-0123456789abcdef"

            calls: list[list[str]] = []

            class FakeRecProc:
                def __init__(self):
                    self.stdout = io.StringIO("12345\n")
                    self.stderr = io.StringIO("")
                    self.returncode = None

                def poll(self):
                    return self.returncode

                def wait(self, timeout=None):
                    self.returncode = 0
                    return 0

            def fake_run(cmd, **kwargs):
                calls.append(list(cmd))
                if "pull" in cmd:
                    dst = cmd[-1]
                    with open(dst, "wb") as f:
                        f.write(b"\x00\x00\x00\x18ftypmp42" + b"0" * 2048)
                return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

            try:
                with mock.patch.object(
                    android_mod, "_pick_online_device", return_value=("/usr/bin/adb", "dev-123")
                ), mock.patch.object(android_mod.subprocess, "Popen", return_value=FakeRecProc()), mock.patch.object(
                    android_mod.subprocess, "run", side_effect=fake_run
                ), mock.patch.object(android_mod.time, "sleep", return_value=None):
                    # start -> stop -> uploads MP4 to Discord
                    _, s1 = _http_json(
                        f"{base}/mcp",
                        method="POST",
                        token=tok,
                        body={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "method": "tools/call",
                            "params": {"name": "android_screenrecord", "arguments": {"action": "start", "name": "g2048"}},
                        },
                    )
                    started = json.loads(s1["result"]["content"][0]["text"])
                    self.assertTrue(started["ok"])
                    self.assertEqual(started["remote_pid"], "12345")

                    _, s2 = _http_json(
                        f"{base}/mcp",
                        method="POST",
                        token=tok,
                        body={
                            "jsonrpc": "2.0",
                            "id": 2,
                            "method": "tools/call",
                            "params": {
                                "name": "android_screenrecord",
                                "arguments": {"action": "stop", "recording_id": started["recording_id"], "post_to_discord": True},
                            },
                        },
                    )
                    stopped = json.loads(s2["result"]["content"][0]["text"])
                    self.assertTrue(stopped["ok"])
                    self.assertTrue(stopped["discord_message_id"].startswith("raw-"))
                    self.assertTrue(any("kill -2 12345" in " ".join(c) for c in calls))
                    self.assertEqual(len(fake_rest.raw_sent), 1)
                    self.assertTrue(fake_rest.raw_sent[0][2][0].endswith(".mp4"))

                    # record_steps executes steps & uploads MP4
                    with mock.patch.object(android_mod, "android_interact", return_value={"ok": True}) as m_act:
                        _, s3 = _http_json(
                            f"{base}/mcp",
                            method="POST",
                            token=tok,
                            body={
                                "jsonrpc": "2.0",
                                "id": 3,
                                "method": "tools/call",
                                "params": {
                                    "name": "android_screenrecord",
                                    "arguments": {
                                        "action": "record_steps",
                                        "steps": [
                                            {"action": "swipe", "x": 800, "y": 1000, "x2": 200, "y2": 1000},
                                            {"action": "swipe", "x": 500, "y": 1400, "x2": 500, "y2": 600},
                                        ],
                                        "post_to_discord": True,
                                    },
                                },
                            },
                        )
                        rec3 = json.loads(s3["result"]["content"][0]["text"])
                        self.assertTrue(rec3["ok"])
                        self.assertEqual(rec3["steps_executed"], 2)
                        self.assertEqual(m_act.call_count, 2)
                        self.assertEqual(len(fake_rest.raw_sent), 2)
            finally:
                srv.shutdown()
                mgr.close()


class TestMiniWebDashboard(unittest.TestCase):
    def test_ui_tickets_and_discord_link_button(self):
        secret = "tok-ui-ticket-test-0123456789"
        ticket, exp = mint_ui_ticket(secret, ttl_s=600, now=1000)
        self.assertEqual(exp, 1600)
        self.assertTrue(verify_ui_ticket(secret, ticket, now=1200))
        self.assertFalse(verify_ui_ticket(secret, ticket, now=1601))
        self.assertFalse(verify_ui_ticket(secret, ticket[:-1] + ("0" if ticket[-1] != "0" else "1"), now=1200))
        self.assertFalse(verify_ui_ticket("other", ticket, now=1200))

        card = build_v2_live_dashboard(
            workers=[{"worker_id": "w1", "tasks": []}],
            active_worker_id="w1",
            dashboard_url=f"https://example.ts.net/ui?t={ticket}",
        )
        pg_row = next(
            c for c in card["components"][0]["components"]
            if c["type"] == 1 and any(x.get("custom_id") == "dash:page_info" for x in c["components"])
        )["components"]
        self.assertEqual(len(pg_row), 5)
        self.assertEqual(pg_row[4]["style"], 5)
        self.assertEqual(pg_row[4]["label"], "Open Dashboard")
        self.assertIn(f"?t={ticket}", pg_row[4]["url"])

        with tempfile.TemporaryDirectory() as ws:
            mgr = LocalTaskManager(worker_id="ui-dash", state_dir=ws)
            fake = FakeDiscordRest()
            live = LiveDiscordDashboard(
                mgr,
                "bot-tok",
                "chan-1",
                include_agent_pool=False,
                rest_client=fake,
                public_ui_url="https://example.ts.net/ui",
                ui_ticket_secret=secret,
            )
            with mock.patch("worker.serve.list_android_devices", return_value={"flutter_bin": None, "avds": [], "devices": []}):
                live.sync_once(force=True)
            sent_json = json.dumps(fake.raw_sent[0][1])
            self.assertIn("https://example.ts.net/ui?t=ui.", sent_json)
            self.assertNotIn(secret, sent_json)
            mgr.close()

    def test_ui_html_api_state_range_artifacts_and_controls(self):
        from worker import android as android_mod

        with tempfile.TemporaryDirectory() as ws:
            secret = "tok-web-ui-0123456789abcdef"
            mgr = LocalTaskManager(worker_id="ui-srv", state_dir=ws)
            mp4_path = os.path.join(mgr.artifacts_dir, "demo_clip.mp4")
            mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"ABCDEFGHIJKLMNOPQRST" * 100
            with open(mp4_path, "wb") as f:
                f.write(mp4_bytes)

            fake_rest = FakeDiscordRest()
            srv = StandaloneHttpServer(mgr, token=secret, host="127.0.0.1", port=0)
            srv.dashboard = LiveDiscordDashboard(
                mgr, "bot-tok", "chan-ui", include_agent_pool=False, rest_client=fake_rest
            )
            srv.start_background()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            ticket, _ = mint_ui_ticket(secret, ttl_s=600)

            try:
                # 1. GET /ui returns HTML without auth and never leaks serve_token
                with urllib.request.urlopen(f"{base}/ui", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                    html = resp.read().decode("utf-8")
                self.assertIn("Remote Worker", html)
                self.assertNotIn(secret, html)

                # 2. /ui/api/state rejects unauth, accepts ?t= and Bearer ticket
                code, _ = _http_json(f"{base}/ui/api/state")
                self.assertEqual(code, 401)
                code, st = _http_json(f"{base}/ui/api/state?t={ticket}")
                self.assertEqual(code, 200)
                self.assertTrue(st["discord_connected"])
                self.assertIn("capacity", st["workers"][0])
                self.assertEqual(st["artifacts"][0]["name"], "demo_clip.mp4")
                self.assertEqual(st["artifacts"][0]["kind"], "video")

                code, _ = _http_json(f"{base}/ui/api/state", token=ticket)
                self.assertEqual(code, 200)

                # 2b. The long-lived serve token is accepted in headers but never via ?t=
                code, _ = _http_json(f"{base}/ui/api/state", token=secret)
                self.assertEqual(code, 200)
                code, _ = _http_json(f"{base}/ui/api/state?t={secret}")
                self.assertEqual(code, 401)
                code, _ = _http_json(f"{base}/ui/artifacts/demo_clip.mp4?t={secret}")
                self.assertEqual(code, 401)

                # 2c. A pasted serve token is exchanged for a short-lived ticket usable in URLs
                code, minted = _http_json(f"{base}/ui/api/ui-ticket", method="POST", body={}, token=secret)
                self.assertEqual(code, 200)
                self.assertTrue(minted["ui_ticket"].startswith("ui."))
                self.assertNotIn(secret, minted["ui_ticket"])
                code, _ = _http_json(f"{base}/ui/api/state?t={minted['ui_ticket']}")
                self.assertEqual(code, 200)
                code, _ = _http_json(f"{base}/ui/api/ui-ticket", method="POST", body={})
                self.assertEqual(code, 401)

                # 3. HTTP Range 206 Partial Content for iOS Safari MP4 playback
                req = urllib.request.Request(
                    f"{base}/ui/artifacts/demo_clip.mp4?t={ticket}",
                    headers={"Range": "bytes=0-15"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.headers.get("Accept-Ranges"), "bytes")
                    self.assertEqual(resp.headers.get("Content-Range"), f"bytes 0-15/{len(mp4_bytes)}")
                    self.assertEqual(resp.read(), mp4_bytes[:16])

                # Traversal blocked & unauth rejected
                code, _ = _http_json(f"{base}/ui/artifacts/demo_clip.mp4")
                self.assertEqual(code, 401)
                code, _ = _http_json(f"{base}/ui/artifacts/%2e%2e%2fserve_token?t={ticket}")
                self.assertEqual(code, 400)

                # 4. Cancel task & screenshot & screenrecord controls via UI ticket
                rec = mgr._create_task("sleep", {"seconds": 30}, status="running")
                code, logs = _http_json(f"{base}/ui/api/tasks/{rec['task_id']}/logs", token=ticket)
                self.assertEqual(code, 200)
                self.assertEqual(logs["task_id"], rec["task_id"])
                code, cancelled = _http_json(
                    f"{base}/ui/api/tasks/{rec['task_id']}/cancel", method="POST", body={}, token=ticket
                )
                self.assertEqual(code, 200)
                self.assertEqual(cancelled["status"], "cancelled")

                shot_png = os.path.join(mgr.artifacts_dir, "ui_shot.png")
                Image.new("RGB", (8, 8), (1, 2, 3)).save(shot_png, "PNG")
                with mock.patch(
                    "worker.serve.capture_android_screenshot",
                    return_value={
                        "device_id": "dev-1",
                        "path": shot_png,
                        "artifact_name": "ui_shot.png",
                        "mime": "image/jpeg",
                        "base64_data": "AAAA",
                    },
                ):
                    code, sres = _http_json(
                        f"{base}/ui/api/screenshot",
                        method="POST",
                        body={"post_to_discord": True},
                        token=ticket,
                    )
                    self.assertEqual(code, 200)
                    self.assertNotIn("base64_data", sres)
                    self.assertTrue(sres["discord_message_id"].startswith("raw-"))

                class FakeRecProc:
                    def __init__(self):
                        self.stdout = io.StringIO("7777\n")
                        self.stderr = io.StringIO("")
                        self.returncode = None

                    def poll(self):
                        return self.returncode

                    def wait(self, timeout=None):
                        self.returncode = 0
                        return 0

                def fake_run(cmd, **kwargs):
                    if "pull" in cmd:
                        with open(cmd[-1], "wb") as f:
                            f.write(mp4_bytes)
                    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

                with mock.patch.object(
                    android_mod, "_pick_online_device", return_value=("/usr/bin/adb", "dev-1")
                ), mock.patch.object(android_mod.subprocess, "Popen", return_value=FakeRecProc()), mock.patch.object(
                    android_mod.subprocess, "run", side_effect=fake_run
                ), mock.patch.object(android_mod.time, "sleep", return_value=None):
                    code, sr1 = _http_json(
                        f"{base}/ui/api/screenrecord/start", method="POST", body={}, token=ticket
                    )
                    self.assertEqual(code, 200)
                    code, sr2 = _http_json(
                        f"{base}/ui/api/screenrecord/stop",
                        method="POST",
                        body={"recording_id": sr1["recording_id"], "post_to_discord": True},
                        token=ticket,
                    )
                    self.assertEqual(code, 200)
                    self.assertTrue(sr2["ok"])
                    self.assertTrue(sr2["discord_message_id"].startswith("raw-"))
            finally:
                srv.shutdown()
                mgr.close()

    def test_discord_activity_oauth_sdk_and_root_routes(self):
        with tempfile.TemporaryDirectory() as ws:
            secret = "tok-act-0123456789abcdef"
            dc_secret = "dc-client-secret-synth-999"
            mgr = LocalTaskManager(worker_id="act-srv", state_dir=ws)
            mp4_path = os.path.join(mgr.artifacts_dir, "act_clip.mp4")
            mp4_bytes = b"\x00\x00\x00\x18ftypmp42" + b"Z" * 2048
            with open(mp4_path, "wb") as f:
                f.write(mp4_bytes)

            # First verify 503 when Activity OAuth2 is NOT configured
            srv_off = StandaloneHttpServer(mgr, token=secret, host="127.0.0.1", port=0)
            srv_off.start_background()
            base_off = f"http://127.0.0.1:{srv_off.server_address[1]}"
            try:
                code, cfg_off = _http_json(f"{base_off}/api/config")
                self.assertEqual(code, 200)
                self.assertFalse(cfg_off["activity_enabled"])
                code, _ = _http_json(f"{base_off}/api/discord/token", method="POST", body={"code": "abc"})
                self.assertEqual(code, 503)
            finally:
                srv_off.shutdown()

            # Now with Activity OAuth2 configured
            srv = StandaloneHttpServer(
                mgr,
                token=secret,
                host="127.0.0.1",
                port=0,
                discord_client_id="1234567890",
                discord_client_secret=dc_secret,
                discord_allowed_user_ids=["owner-42"],
            )
            srv.start_background()
            base = f"http://127.0.0.1:{srv.server_address[1]}"

            try:
                # 1. GET / serves dashboard.html and /discord-sdk.mjs serves vendored ESM SDK
                with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/html", resp.headers.get("Content-Type", ""))
                    html = resp.read().decode("utf-8")
                self.assertIn("bootstrapDiscordActivity", html)
                self.assertNotIn(dc_secret, html)

                with urllib.request.urlopen(f"{base}/discord-sdk.mjs", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("javascript", resp.headers.get("Content-Type", ""))
                    sdk_js = resp.read().decode("utf-8")
                self.assertIn("DiscordSDK", sdk_js)
                self.assertNotIn("cdn.jsdelivr.net/npm/@discord", sdk_js)

                # 2. /api/config exposes only public fields (no secrets)
                code, cfg = _http_json(f"{base}/api/config")
                self.assertEqual(code, 200)
                self.assertTrue(cfg["activity_enabled"])
                self.assertEqual(cfg["discord_client_id"], "1234567890")
                self.assertNotIn(dc_secret, json.dumps(cfg))
                self.assertNotIn(secret, json.dumps(cfg))

                # 3. POST /api/discord/token -> 200 for allowed user, 403 for unauthorized user
                with mock.patch(
                    "worker.serve.exchange_discord_activity_code",
                    return_value={"access_token": "dc-at-1", "user": {"id": "owner-42", "username": "josh", "global_name": "Josh"}},
                ):
                    code, tok_res = _http_json(f"{base}/api/discord/token", method="POST", body={"code": "good-code"})
                self.assertEqual(code, 200)
                self.assertEqual(tok_res["access_token"], "dc-at-1")
                self.assertEqual(tok_res["user"]["username"], "josh")
                ticket = tok_res["ui_ticket"]
                self.assertTrue(verify_ui_ticket(secret, ticket))

                with mock.patch(
                    "worker.serve.exchange_discord_activity_code",
                    side_effect=PermissionError("Discord user is not authorized for this worker"),
                ):
                    code, _ = _http_json(f"{base}/api/discord/token", method="POST", body={"code": "stranger-code"})
                self.assertEqual(code, 403)

                # 4. Root /api/state, /artifacts Range 206, and /api/tasks/<id>/cancel work with ui_ticket
                code, _ = _http_json(f"{base}/api/state")
                self.assertEqual(code, 401)
                code, st = _http_json(f"{base}/api/state", token=ticket)
                self.assertEqual(code, 200)
                self.assertEqual(st["artifacts"][0]["name"], "act_clip.mp4")

                req = urllib.request.Request(
                    f"{base}/artifacts/act_clip.mp4?t={ticket}",
                    headers={"Range": "bytes=0-15"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.read(), mp4_bytes[:16])

                rec = mgr._create_task("sleep", {"seconds": 10}, status="running")
                code, cancelled = _http_json(
                    f"{base}/api/tasks/{rec['task_id']}/cancel", method="POST", body={}, token=ticket
                )
                self.assertEqual(code, 200)
                self.assertEqual(cancelled["status"], "cancelled")
            finally:
                srv.shutdown()
                mgr.close()


if __name__ == "__main__":
    unittest.main()
