import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from plugins.discord.adapter import (
    ActionSigner,
    DiscordStandalonePlugin,
    build_alert_card,
    build_approval_card,
    build_progress_card,
    build_qr_stream_card,
    build_task_card,
    build_uat_evidence_card,
    validate_genui_tree,
)
from worker.annotate import annotate_bug_screenshot
from worker.bootstrap import bootstrap_ssh, choose_ssh_port, parse_repo_host
from worker.compute import COMPUTE_PRESETS, clamp_timeout, run_compute_preset
from worker.guards import is_protected_branch, load_dev_env, needs_native_validation, redact_secrets
from worker.scheduler import CronJob, OneTimeJob, SchedulerStore
from worker.sdlc import push_non_protected, sanitize_branch_name

HAS_PIL = importlib.util.find_spec("PIL") is not None
HAS_WS = importlib.util.find_spec("websockets") is not None
HAS_PSUTIL = importlib.util.find_spec("psutil") is not None


class TestGuards(unittest.TestCase):
    def test_protected_branches(self):
        for b in ("main", "refs/heads/main", "master", "develop", "release/1.0", "hotfix/x", ""):
            self.assertTrue(is_protected_branch(b), b)
        for b in ("agent/mobile-5", "wip/ui", "feat/home"):
            self.assertFalse(is_protected_branch(b), b)

    def test_native_validation_paths(self):
        self.assertTrue(needs_native_validation(["ios/Runner/AppDelegate.swift"]))
        self.assertTrue(needs_native_validation(["android/app/build.gradle"]))
        self.assertTrue(needs_native_validation(["pubspec.lock"]))
        self.assertTrue(needs_native_validation(["signing/key.jks"]))
        self.assertFalse(needs_native_validation(["lib/ui/home.dart", "test/home_test.dart"]))

    def test_redaction(self):
        raw = (
            "Authorization: Bearer topsecret99\n"
            "GITLAB=glpat-abcdef123\n"
            "DEV_KEY=devValue888\n"
            "-----BEGIN OPENSSH PRIVATE KEY-----\nabcdef\n-----END OPENSSH PRIVATE KEY-----\n"
        )
        clean = redact_secrets(raw, extra_values=["devValue888"])
        self.assertNotIn("topsecret99", clean)
        self.assertNotIn("glpat-abcdef123", clean)
        self.assertNotIn("devValue888", clean)
        self.assertNotIn("abcdef", clean)
        self.assertIn("[REDACTED_PRIVATE_KEY]", clean)

    def test_load_dev_env_blocks_prod_and_unignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = os.path.join(tmp, ".env.dev")
            with open(env_file, "w", encoding="utf-8") as f:
                f.write("API_BASE=https://dev.example.test\nDEV_TOKEN=devtok1234\n")
            with self.assertRaises(ValueError):
                load_dev_env(env_file, repo_dir=tmp)

            with open(os.path.join(tmp, ".gitignore"), "w", encoding="utf-8") as f:
                f.write(".env.*\n")
            loaded, vals = load_dev_env(env_file, repo_dir=tmp)
            self.assertEqual(loaded["API_BASE"], "https://dev.example.test")
            self.assertIn("devtok1234", vals)

            prod_env = os.path.join(tmp, ".env.bad")
            with open(prod_env, "w", encoding="utf-8") as f:
                f.write("PROD_DB_URL=postgres://prod\n")
            with self.assertRaises(ValueError):
                load_dev_env(prod_env)


class TestBootstrap(unittest.TestCase):
    def test_parse_host_and_port_fallback(self):
        self.assertEqual(parse_repo_host("git@gitlab.com:org/app.git"), "gitlab.com")
        self.assertEqual(parse_repo_host("https://github.com/org/app.git"), "github.com")
        host, port = choose_ssh_port("gitlab.com", probe_fn=lambda h, p: p == 443 and h == "altssh.gitlab.com")
        self.assertEqual((host, port), ("altssh.gitlab.com", 443))

    def test_bootstrap_ssh_never_exposes_private_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            info = bootstrap_ssh(tmp, "worker-01", "git@gitlab.com:org/repo.git", probe_port=False)
            self.assertIn("ssh-ed25519 ", info["ssh_public_key"])
            self.assertNotIn("PRIVATE KEY", str(info))
            self.assertTrue(os.path.isfile(info["ssh_config_path"]))


class TestSdlc(unittest.TestCase):
    def test_sanitize_and_refuse_protected_push(self):
        self.assertEqual(sanitize_branch_name("mobile#5 fix"), "agent/mobile-5-fix")
        with self.assertRaises(ValueError):
            push_non_protected("/tmp", "main")


class TestCompute(unittest.TestCase):
    def test_rejects_unknown_preset_and_protected_branch_and_clamps_timeout(self):
        self.assertEqual(clamp_timeout(1), 5)
        self.assertEqual(clamp_timeout(9999), 1800)
        with self.assertRaises(ValueError):
            run_compute_preset("/tmp", "main", "flutter_test")
        with self.assertRaises(ValueError):
            run_compute_preset("/tmp", "agent/x", "rm_rf_everything")

    def test_compute_preset_runs_and_redacts_output(self):
        # Temporarily register a pure-python preset via a copy? Instead test against a synthetic
        # git repo using pytest or a python subprocess? Use COMPUTE_PRESETS check + real git dir.
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            # Use cargo_test? Not present in empty dir; verify error redaction when command runs
            # or use python -m unittest? Wait: COMPUTE_PRESETS is allowlisted; test with mocked subprocess.
            orig = COMPUTE_PRESETS["pytest"]
            try:
                COMPUTE_PRESETS["pytest"] = [
                    sys.executable,
                    "-c",
                    "print('ok devSecret77 glpat-leak123')",
                ]
                res = run_compute_preset(tmp, "agent/demo", "pytest", timeout_s=30, extra_secrets=("devSecret77",))
                self.assertTrue(res["ok"])
                self.assertEqual(res["uat_mode"], "simulated-linux")
                self.assertFalse(res["needs_native_validation"])
                self.assertNotIn("devSecret77", res["stdout_tail"])
                self.assertNotIn("glpat-leak123", res["stdout_tail"])
                self.assertIn("[REDACTED]", res["stdout_tail"])
            finally:
                COMPUTE_PRESETS["pytest"] = orig


class TestScheduler(unittest.TestCase):
    def test_one_time_cancel_and_cron_overlap_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = SchedulerStore(os.path.join(tmp, "sched.json"))
            st.add_one_time(OneTimeJob("j1", fire_at=1000.0, kind="message", payload={"text": "hi"}, cancel_on="done"))
            self.assertEqual(st.cancel_by_event("done"), 1)
            self.assertEqual(st.tick(now=2000.0), [])

            st.add_one_time(OneTimeJob("j2", fire_at=1000.0, kind="message", payload={"text": "fire"}))
            st.add_cron(CronJob("c1", cron_expr="* * * * *", kind="task", payload={"cmd": "uat"}))
            due1 = st.tick(now=1020.0)
            self.assertEqual({d["job_id"] for d in due1}, {"j2", "c1"})
            # Next minute while c1 still running -> overlap guard skips c1, j2 already deleted.
            self.assertEqual(st.tick(now=1080.0), [])
            st.mark_cron_finished("c1")
            due2 = st.tick(now=1080.0)
            self.assertEqual([d["job_id"] for d in due2], ["c1"])


class TestDiscordGenUI(unittest.TestCase):
    def test_six_cards_allowlist_and_signed_action_anti_replay(self):
        signer = ActionSigner("test-secret-only")
        approve_id = signer.sign("t1", "owner-1", "approve")
        reject_id = signer.sign("t1", "owner-1", "reject")
        cards = [
            build_task_card("t1", "demo-app", "agent/t1", "running"),
            build_progress_card("t1", 2, 5, "Analyzing"),
            build_approval_card("t1", "Patch ready", approve_id, reject_id),
            build_qr_stream_card("r1", "https://viewer.test/?ticket=abc", 240),
            build_uat_evidence_card("r1", "simulated-linux", True, ["shot1.png"]),
            build_alert_card("r1", "Tap failed with glpat-secret", "bug_annotated.png"),
        ]
        self.assertEqual(len(cards), 6)
        self.assertNotIn("glpat-secret", str(cards[-1]))

        with self.assertRaises(ValueError):
            validate_genui_tree([{"component": "RawHTML", "html": "<script>alert(1)</script>"}])

        verified = signer.verify(approve_id, expected_actor="owner-1")
        self.assertEqual(verified["action"], "approve")
        with self.assertRaises(PermissionError):
            signer.verify(approve_id, expected_actor="owner-1")  # replay blocked
        with self.assertRaises(PermissionError):
            signer.verify(reject_id, expected_actor="attacker")

        self.assertIsNone(DiscordStandalonePlugin(mode="attached", webhook_url="https://x").format_payload(cards[0]))
        self.assertIsNotNone(DiscordStandalonePlugin(mode="standalone", webhook_url="https://x").format_payload(cards[0]))


class TestBenchAndAnnotate(unittest.TestCase):
    @unittest.skipUnless(HAS_WS and HAS_PSUTIL, "websockets/psutil not installed in system python")
    def test_extract_xy_handles_both_shapes(self):
        from tests.bench_stream import extract_xy

        self.assertEqual(extract_xy({"center": {"response": {"dx": 120.5, "dy": 340.0}}}), (120.5, 340.0))
        self.assertEqual(extract_xy({"center": {"x": 10, "y": 20}}), (10.0, 20.0))

    @unittest.skipUnless(HAS_PIL, "Pillow not installed in system python")
    def test_annotate_bug_screenshot_creates_raw_and_annotated(self):
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, "raw_src.png")
            Image.new("RGB", (300, 600), (240, 240, 245)).save(raw)
            report = annotate_bug_screenshot(
                raw,
                os.path.join(tmp, "out"),
                "bug-1",
                "Tap Confirm failed glpat-secret",
                bbox=(40, 200, 260, 260),
                exception_text="Exception with devSecret77",
                extra_secrets=("devSecret77",),
            )
            self.assertEqual(len(report["artifacts"]), 2)
            self.assertNotIn("glpat-secret", report["label"])
            self.assertNotIn("devSecret77", report["exception"])
            for art in report["artifacts"]:
                self.assertTrue(os.path.isfile(art["path"]))
                self.assertEqual(len(art["sha256"]), 64)


class TestConnectorSyncAndFailover(unittest.TestCase):
    @unittest.skipUnless(HAS_WS and HAS_PSUTIL, "websockets/psutil not installed in system python")
    def test_resolve_targets_and_microvm_memory_fallback(self):
        from unittest.mock import patch
        from worker.connector import Worker, _resolve_connect_targets

        self.assertEqual(_resolve_connect_targets("ws://127.0.0.1:8700/worker"), [None])
        self.assertEqual(_resolve_connect_targets("wss://127.0.0.1:8700/worker"), [None])
        with patch(
            "worker.connector.socket.getaddrinfo",
            return_value=[
                (2, 1, 6, "", ("103.84.155.153", 443)),
                (2, 1, 6, "", ("103.84.155.217", 443)),
                (2, 1, 6, "", ("103.84.155.153", 443)),
            ],
        ):
            self.assertEqual(
                _resolve_connect_targets("wss://edge.example.ts.net/worker"),
                ["103.84.155.153", "103.84.155.217"],
            )

        with tempfile.TemporaryDirectory() as tmp:
            w = Worker("ws://127.0.0.1:8700/worker", "w-sync", "sec", tmp, mode="attached")
            try:
                res = w.resources()
                self.assertGreater(res["mem_cgroup_current_mib"], 0.0)
                self.assertGreater(res["mem_limit_mib"], 0.0)
            finally:
                w.shutdown()


class AgentCommandUnit(unittest.TestCase):
    def test_agy_prompt_attached_to_print(self):
        from worker.delegate import build_agent_command
        cmd = build_agent_command("agy", "/bin/agy", "--do things", model="m1")
        self.assertEqual(cmd, ["/bin/agy", "--mode", "accept-edits", "--model", "m1", "--print=--do things"])
        self.assertEqual(build_agent_command("agy", "agy", "p", mode="auto"), ["agy", "--mode", "auto", "--print=p"])
        self.assertEqual(build_agent_command("agy", "agy", "p", mode="auto", stream=True),
                         ["agy", "--mode", "auto", "--output-format", "stream-json", "--print=p"])
        self.assertEqual(build_agent_command("claude", "claude", "p", mode="auto")[1:4], ["-p", "--permission-mode", "auto"])
        self.assertIn("sandbox_workspace_write.network_access=true", build_agent_command("codex", "codex", "p", mode="auto"))

    def test_agent_mode_cap_and_denied_detection(self):
        from worker.delegate import agent_mode
        from worker.hubtasks import permission_denied

        old = os.environ.pop("DECKHAND_AGENT_MODE", None)
        try:
            self.assertEqual(agent_mode(None), "auto")
            self.assertEqual(agent_mode("edits"), "edits")
            with self.assertRaises(ValueError):
                agent_mode("yolo")
            os.environ["DECKHAND_AGENT_MODE"] = "edits"
            self.assertEqual(agent_mode("auto"), "edits")
        finally:
            os.environ.pop("DECKHAND_AGENT_MODE", None)
            if old is not None:
                os.environ["DECKHAND_AGENT_MODE"] = old
        out = ('jetski: no output produced — a tool required the "command" permission that headless mode '
               'cannot prompt for, so it was auto-denied.')
        self.assertTrue(permission_denied("ok\n" + out))
        self.assertEqual(permission_denied("All tests passed\nI created README.md"), "")


class AgentOutUnit(unittest.TestCase):
    def test_out_dir_report_files_and_exclude(self):
        from worker.hubtasks import _collect_out, _fresh_out_dir

        repo = tempfile.mkdtemp()
        subprocess.run(["git", "init", "-q", repo], check=True)
        out = _fresh_out_dir(repo)
        with open(os.path.join(out, "REPORT.md"), "w") as f:
            f.write("did it")
        os.makedirs(os.path.join(out, "shots"))
        with open(os.path.join(out, "shots", "a.png"), "wb") as f:
            f.write(b"png")
        os.symlink("/etc/hosts", os.path.join(out, "link"))
        report, files = _collect_out(out)
        self.assertEqual(report, "did it")
        self.assertEqual(sorted(os.path.basename(x) for x in files), ["REPORT.md", "a.png"])
        with open(os.path.join(repo, ".git", "info", "exclude")) as f:
            self.assertIn(".deckhand/", f.read())
        st = subprocess.run(["git", "status", "--short"], cwd=repo, capture_output=True, text=True).stdout
        self.assertEqual(st.strip(), "")
        _fresh_out_dir(repo)  # a new run starts empty and doesn't add the exclude line twice
        self.assertEqual(os.listdir(out), [])
        with open(os.path.join(repo, ".git", "info", "exclude")) as f:
            self.assertEqual(f.read().count(".deckhand/"), 1)

    def test_compare_url(self):
        from worker.control import compare_url

        self.assertEqual(compare_url("git@github.com:me/app.git", "deckhand/t-1"),
                         "https://github.com/me/app/compare/deckhand%2Ft-1?expand=1")
        self.assertIn("/-/merge_requests/new", compare_url("https://gitlab.com/g/p.git", "b"))
        self.assertEqual(compare_url("/srv/repo.git", "b"), "")

    def test_push_refuses_protected_and_pushes_to_origin(self):
        from worker.control import push

        base = tempfile.mkdtemp()
        remote, repo = os.path.join(base, "remote.git"), os.path.join(base, "repo")
        subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", repo], check=True)
        g = lambda *a: subprocess.run(["git", "-C", repo, "-c", "user.email=t@t", "-c", "user.name=t", *a], check=True, capture_output=True)
        with open(os.path.join(repo, "f"), "w") as f:
            f.write("x")
        g("add", "f"); g("commit", "-qm", "c"); g("checkout", "-qb", "deckhand/t-1"); g("remote", "add", "origin", remote)
        self.assertIn("refusing", push(repo, "main")["error"])
        self.assertIn("does not exist", push(repo, "nope")["error"])
        r = push(repo, "deckhand/t-1")
        self.assertTrue(r.get("pushed"), r)
        heads = subprocess.run(["git", "-C", remote, "branch"], capture_output=True, text=True).stdout
        self.assertIn("deckhand/t-1", heads)


class AgentFmtUnit(unittest.TestCase):
    def test_agy_stream_json_lines(self):
        import io
        import json as _j

        from worker.agentfmt import Formatter

        evs = [
            {"event": "init", "init": {"cwd": "/x"}},
            {"event": "step_update", "step_update": {"step_index": 2, "state": "ACTIVE", "step_type": "tool",
                                                     "tool_name": "run_command",
                                                     "tool_info": {"parameters": {"CommandLine": "flutter create app"}}}},
            {"event": "step_update", "step_update": {"step_index": 3, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "Do"}},
            {"event": "step_update", "step_update": {"step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": "ne."}},
            {"event": "result", "result": {"status": "SUCCESS", "response": "All done.\nBye"}},
        ]
        out = io.StringIO()
        f = Formatter(out)
        for e in evs:
            f.line(_j.dumps(e))
        f.line("plain text line")
        lines = out.getvalue().splitlines()
        self.assertEqual(lines, ["🔧 run_command: flutter create app", "💬 Done.", "── final answer ──", "All done.", "Bye",
                                 "plain text line"])
        self.assertFalse(f.failed)
        f.line(_j.dumps({"event": "result", "result": {"status": "ERROR", "error": "quota"}}))
        self.assertTrue(f.failed)

    def test_claude_stream_json(self):
        import io
        import json as _j

        from worker.agentfmt import Formatter

        out = io.StringIO()
        f = Formatter(out)
        f.line(_j.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}]}}))
        f.line(_j.dumps({"type": "result", "result": "ok", "is_error": False}))
        self.assertEqual(out.getvalue().splitlines(), ["🔧 Bash: ls", "── final answer ──", "ok"])

    def test_shell_line_keeps_agent_exit_code(self):
        from worker.hubtasks import _shell_line

        line = _shell_line({"cmd": ["bash", "-c", 'echo \'{"event":"result","result":{"status":"SUCCESS","response":"hi"}}\'; exit 3'],
                            "stream": True})
        r = subprocess.run(["bash", "-c", line], capture_output=True, text=True)
        self.assertEqual(r.returncode, 3)
        self.assertIn("hi", r.stdout)


if __name__ == "__main__":
    unittest.main()
