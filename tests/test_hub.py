#!/usr/bin/env python3
"""Hub tests: unit (policy, routing, blocked detection, cross-check, scheduler, Discord bot)
and end-to-end against real `deckhand connect` workers (agent.run with a fake agent,
tool.call with worker guards, hub restart mid-task, artifact upload, MCP over HTTP).

No Discord, Muse, Flutter or real coding agent needed.
"""
import asyncio
import hashlib
import json
import re
import threading
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import websockets  # noqa: E402

from hub.config import HubConfig, Principal  # noqa: E402
from hub.core import HubState, NoWorker, PolicyError, cross_check  # noqa: E402
from hub.discord import DiscordHubBot, parse_command  # noqa: E402
from hub.mcp import HubMcp  # noqa: E402
from hub.scheduler import Scheduler, add_schedule, cron_matches  # noqa: E402
from hub.server import Hub  # noqa: E402
from hub.store import Store  # noqa: E402

SECRET = secrets.token_hex(24)
ALL = Principal("test")
CAPS = {
    "task_kinds": ["tool.call", "agent.run", "sleep", "worker.control"],
    "worker_tools": ["repo_read", "android_screenshot", "android_boot", "delegate_agent"],
    "coding_agents": ["agy"],
    "android": {"devices": 0, "avds": 0},
    "repos": ["demo"],
}


def cfg_for(tmp: str, **kw) -> HubConfig:
    c = HubConfig(enabled=True, data_dir=tmp, bind="127.0.0.1", worker_port=0, api_port=0, allow_test_kinds=True,
                  stall_after_s=600, sync_wait_s=5.0)
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def online(state: HubState, wid: str, caps: dict | None = None) -> None:
    state.store.upsert_worker(wid, online=1, caps=caps or CAPS, session_id="s", last_seen=time.time())


# ------------------------------------------------------------------------------------------------
class HubUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_for(self.tmp, sensitive_repos=["work-repo"])
        self.state = HubState(self.cfg, Store(":memory:"), SECRET)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_auto_update_only_for_same_branch_other_commit_once(self):
        self.state.version = "feat/hub@bbb"
        caps = {"deckhand_version": "feat/hub@aaa", "task_kinds": ["agent.run", "worker.control"]}
        self.assertTrue(self.state.needs_update("w1", caps))
        self.assertFalse(self.state.needs_update("w1", {**caps, "deckhand_version": "feat/hub@bbb"}))
        self.assertFalse(self.state.needs_update("w1", {**caps, "deckhand_version": "main@aaa"}))
        self.assertFalse(self.state.needs_update("w1", {**caps, "task_kinds": ["agent.run"]}))
        self.state.store.meta_set("autoupdate:w1", "feat/hub@bbb")
        self.assertFalse(self.state.needs_update("w1", caps))
        self.cfg.auto_update_workers = False
        self.state.store.meta_set("autoupdate:w1", "")
        self.assertFalse(self.state.needs_update("w1", caps))

    def test_policy_refuses_protected_branch_and_sensitive_repo(self):
        online(self.state, "w1")
        with self.assertRaises(PolicyError):
            self.state.submit("agent.run", {"repo": "demo", "prompt": "x", "branch": "main"}, ALL)
        with self.assertRaises(PolicyError):
            self.state.submit("agent.run", {"repo": "work-repo", "prompt": "x"}, ALL)
        scoped = Principal("muse", repos=["demo"])
        with self.assertRaises(PolicyError):
            self.state.submit("agent.run", {"repo": "other", "prompt": "x"}, scoped)
        with self.assertRaises(PolicyError):
            self.state.submit("rm.rf", {}, ALL)

    def test_routing_by_capability_and_clear_error(self):
        online(self.state, "mac-b", {**CAPS, "coding_agents": ["agy", "codex"]})
        online(self.state, "hack", {**CAPS, "coding_agents": [], "android": {"devices": 1}})
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x", "agent": "codex"}, ALL)
        self.assertEqual(t["worker_id"], "mac-b")
        t = self.state.submit("tool.call", {"name": "android_screenshot", "arguments": {}}, ALL)
        self.assertEqual(t["worker_id"], "hack")
        with self.assertRaises(NoWorker) as e:
            self.state.submit("agent.run", {"repo": "demo", "prompt": "x", "agent": "claude"}, ALL)
        self.assertIn("mac-b", str(e.exception))
        self.assertIn("no claude", str(e.exception))
        # outbox holds the commands for the chosen workers
        self.assertEqual(len(self.state.store.pending("mac-b")), 1)

    def test_queue_until_worker_appears(self):
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL, queue=True)
        self.assertEqual(t["status"], "queued")
        self.assertIsNone(t["worker_id"])
        self.state.handle_event("w9", {"type": "register", "seq": 1, "capabilities": CAPS})
        self.assertEqual(self.state.store.task(t["task_id"])["worker_id"], "w9")

    def _run_task(self, wid="w1", kind="agent.run"):
        online(self.state, wid)
        params = {"repo": "demo", "prompt": "x"} if kind == "agent.run" else {"name": "repo_read", "arguments": {"repo": "demo"}}
        return self.state.submit(kind, params, ALL)["task_id"]

    def test_needs_input_and_stall(self):
        tid = self._run_task()
        self.state.handle_event("w1", {"type": "task.started", "seq": 1, "task_id": tid})
        self.state.handle_event("w1", {"type": "log", "seq": 2, "task_id": tid, "message": "Overwrite file? (y/n)"})
        self.assertTrue(self.state.store.task(tid)["blocked_reason"].startswith("needs input"))
        self.state.unblock(tid, "answered")
        self.assertEqual(self.state.sweep(now=time.time() + 30), [])
        stalled = self.state.sweep(now=time.time() + 700)
        self.assertEqual([t["task_id"] for t in stalled], [tid])
        self.assertIn("stalled", self.state.store.task(tid)["blocked_reason"])
        # a new event clears a stall
        self.state.handle_event("w1", {"type": "task.progress", "seq": 3, "task_id": tid, "message": "back"})
        self.assertIsNone(self.state.store.task(tid)["blocked_reason"])

    def test_repeated_failure_and_guard_refusal(self):
        seq = 0
        reasons = []
        for _ in range(2):
            tid = self._run_task()
            seq += 1
            self.state.handle_event("w1", {"type": "task.result", "seq": seq, "task_id": tid, "status": "failed",
                                           "result": {"error": "FileNotFoundError: /tmp/x/123 missing"}})
            reasons.append(self.state.store.task(tid)["blocked_reason"])
        self.assertIsNone(reasons[0])
        self.assertTrue(reasons[1].startswith("repeated failure (2x)"))
        tid = self._run_task()
        self.state.handle_event("w1", {"type": "task.result", "seq": seq + 1, "task_id": tid, "status": "failed",
                                       "result": {"error": "ValueError: current branch 'main' is protected"}})
        self.assertTrue(self.state.store.task(tid)["blocked_reason"].startswith("guard refusal"))

    def test_cross_check(self):
        self.assertIn("exit_code=1", cross_check("agent.run", {"output_tail": "Done. All tests passed!", "exit_code": 1}))
        self.assertIn("no test run", cross_check("agent.run", {"output_tail": "All tests pass", "exit_code": 0}))
        self.assertEqual(cross_check("agent.run", {"output_tail": "flutter test\n12 tests passed", "exit_code": 0}), "")
        self.assertEqual(cross_check("agent.run", {"output_tail": "refactored", "exit_code": 0}), "")
        tid = self._run_task()
        self.state.handle_event("w1", {"type": "task.result", "seq": 1, "task_id": tid, "status": "succeeded",
                                       "result": {"output_tail": "Build succeeded", "exit_code": 2, "ok": False}})
        t = self.state.store.task(tid)
        self.assertIn("claim mismatch", t["blocked_reason"])
        self.assertTrue(any(f["type"] == "claim_mismatch" for f in t["flags"]))

    def test_seq_dedup_and_ack(self):
        tid = self._run_task()
        self.assertEqual(self.state.handle_event("w1", {"type": "task.started", "seq": 5, "task_id": tid}), {"type": "ack", "seq": 5})
        self.assertEqual(self.state.handle_event("w1", {"type": "task.started", "seq": 4, "task_id": tid}), {"type": "ack", "seq": 5})

    def test_inbox_lease(self):
        st = self.state.store
        st.inbox_add("discord", "hello", author_name="me")
        a = st.inbox_claim("muse", 900)
        self.assertEqual(a["content"], "hello")
        self.assertIsNone(st.inbox_claim("muse", 900))
        self.assertIsNotNone(st.inbox_claim("muse", 0))  # lease expired, unreplied -> comes back
        lat = st.latency_summary()
        self.assertEqual(lat["coordinator_pickup_s"]["n"], 1)  # only the first claim counts

    def test_coordinator_brief_edited_on_the_hub(self):
        from hub import brief
        st, m = self.state.store, HubMcp(self.state)
        get = lambda: json.loads(m.call("coordinator_brief", {}, ALL)["content"][0]["text"])  # noqa: E731
        default = get()
        self.assertEqual(default["instructions"], brief.default_text())
        self.assertIn("inbox_next", default["instructions"])
        init = m.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, ALL)[1]
        self.assertIn("coordinator_brief", init["result"]["instructions"])
        st.inbox_add("discord", "hi")
        self.assertEqual(json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])["brief_version"], default["version"])
        # additions go after the default, which keeps following the repo
        b = brief.save(st, additions="  - Answer in Vietnamese.\r\n  ")
        self.assertTrue(b["text"].startswith(brief.default_text()))
        self.assertTrue(b["text"].endswith(brief.ADDITIONS_HEADING + "\n\n- Answer in Vietnamese."))
        self.assertEqual(get()["version"], b["version"])
        st.inbox_add("discord", "again")
        self.assertEqual(json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])["brief_version"], b["version"])
        # a full replacement keeps the additions; clearing it goes back to the default
        r = brief.save(st, replace="Be brief.")
        self.assertEqual(r["text"], "Be brief.\n\n" + brief.ADDITIONS_HEADING + "\n\n- Answer in Vietnamese.")
        self.assertEqual(brief.save(st, replace=brief.default_text())["replace"], "")  # saving the default stores nothing
        self.assertEqual(brief.save(st, additions="")["version"], default["version"])
        self.assertFalse(brief.current(st)["custom"])
        self.assertEqual(brief.restore(st, 0)["additions"], "- Answer in Vietnamese.")  # undo
        with self.assertRaises(brief.BriefError):
            brief.restore(st, 99)
        with self.assertRaises(brief.BriefError):
            brief.save(st, additions="x" * (brief.MAX_CHARS + 1))

    def test_mcp_contract(self):
        online(self.state, "w1")
        m = HubMcp(self.state)
        code, body, hdr = m.handle_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, ALL)
        self.assertEqual(body["result"]["serverInfo"]["name"], "deckhand-hub")
        names = {t["name"] for t in m.handle_rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, ALL)[1]["result"]["tools"]}
        for n in ("inbox_next", "reply", "run", "blocked_list", "task_log", "schedule_add", "repo_read", "delegate_agent"):
            self.assertIn(n, names)
        self.assertNotIn("dashboard_view", names)
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "hi"}, ALL)["content"][0]["text"])
        self.assertEqual(r["worker_id"], "w1")
        r = m.call("run", {"repo": "work-repo", "prompt": "hi"}, ALL)
        self.assertTrue(r["isError"])
        self.assertEqual(json.loads(r["content"][0]["text"])["code"], 403)
        self.assertEqual(json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"]), {"empty": True})
        self.state.store.inbox_add("discord", "hi")
        peek = json.loads(m.call("inbox_peek", {}, ALL)["content"][0]["text"])
        self.assertEqual(peek["waiting"], 1)
        self.assertEqual(json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])["text"], "hi")  # peek claimed nothing
        # delegate_agent maps to agent.run
        r = json.loads(m.call("delegate_agent", {"repo": "demo", "prompt": "x"}, ALL)["content"][0]["text"])
        self.assertEqual(self.state.store.task(r["task_id"])["kind"], "agent.run")
        # mode passes through; a task waiting for a human approval says so and is not "stalled"
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "x", "mode": "ask"}, ALL)["content"][0]["text"])
        tid = r["task_id"]
        self.assertEqual(self.state.store.task(tid)["params"]["mode"], "ask")
        self.state.store.update_task(tid, status="running", last_event_at=time.time() - 3600)
        self.state.store.meta_set(f"perm:{tid}", json.dumps({"request_id": 1, "title": "Run flutter pub get", "detail": "network"}))
        st = json.loads(m.call("task_status", {"task_id": tid}, ALL)["content"][0]["text"])
        self.assertEqual(st["waiting_for_human_approval"]["title"], "Run flutter pub get")
        self.assertNotIn(tid, [t["task_id"] for t in self.state.sweep()])
        self.state.store.meta_del(f"perm:{tid}")
        self.assertIn(tid, [t["task_id"] for t in self.state.sweep()])

    def test_scheduler(self):
        self.assertTrue(cron_matches("0 9 * * *", 1766282400, "Asia/Ho_Chi_Minh"))  # 2025-12-21 02:00 UTC = 09:00 ICT
        self.assertFalse(cron_matches("0 9 * * *", 1766282400, "UTC"))
        posted = []
        self.cfg.tokens = [{"name": "muse", "sha256": "x", "repos": ["demo"]}]
        sch = Scheduler(self.state, "UTC", posted.append)
        add_schedule(self.state.store, "digest", "* * * * *", {"type": "digest", "hours": 24}, "muse")
        add_schedule(self.state.store, "ask", "* * * * *", {"type": "inbox", "text": "report blockers"}, "muse")
        now = time.time()
        self.assertEqual(len(sch.tick(now)), 2)
        self.assertEqual(sch.tick(now + 1), [])  # once per minute
        self.assertTrue(posted and posted[0].startswith("**Digest"))
        self.assertIn("report blockers", self.state.store.inbox_waiting()[0]["content"])
        # a scheduled run uses its owner's scope: out-of-scope repo -> error posted, nothing submitted
        add_schedule(self.state.store, "bad", "* * * * *", {"type": "run", "repo": "other", "prompt": "x"}, "muse")
        sch.tick(now + 61)
        self.assertTrue(any("bad" in p for p in posted))


class FakeRest:
    def __init__(self):
        self.sent, self.edits, self.responses, self.n = [], [], [], 0

    def send_raw_payload(self, ch, payload, files=None, timeout_s=None):
        self.n += 1
        self.sent.append((ch, payload, files))
        return {"id": str(self.n)}

    def edit_raw_payload(self, ch, mid, payload):
        self.edits.append((ch, mid, payload))
        return {"id": mid}

    def respond_interaction(self, iid, itok, rtype, data=None):
        self.responses.append((rtype, data or {}))
        return {}

    def delete_message(self, ch, mid):
        self.deleted = getattr(self, "deleted", [])
        self.deleted.append((ch, mid))
        return {"ok": True}

    def react(self, ch, mid, emoji, add=True):
        self.reactions = getattr(self, "reactions", [])
        self.reactions.append((ch, mid, emoji, add))
        if getattr(self, "no_react", False):
            raise RuntimeError("Discord HTTP 403: Missing Permissions")
        return {"ok": True}


class BotUnit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_for(self.tmp, sensitive_repos=["work-repo"])
        self.state = HubState(self.cfg, Store(":memory:"), SECRET)
        self.rest = FakeRest()
        self.bot = DiscordHubBot(self.state, self.rest, "C1", ["U1"], nudge_after_s=600)
        self.bot.me = "BOT"

    def msg(self, text, author="U1"):
        return {"id": "M1", "channel_id": "C1", "guild_id": "G", "content": f"<@BOT> {text}",
                "author": {"id": author, "username": "me"}, "mentions": [{"id": "BOT"}]}

    def test_reply_with_cards(self):
        online(self.state, "w1")
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        m = HubMcp(self.state, self.bot)
        inbox = self.state.store.inbox_add("discord", "status?", channel_id="C1", message_id="M9")
        r = m.call("reply", {"text": "t failed, see below", "inbox_id": inbox, "show": [f"task:{t['task_id']}", "workers"]}, ALL)
        self.assertFalse(r.get("isError"), r)
        texts = [p.get("content", "") for _, p, _ in self.rest.sent]
        self.assertEqual(texts[0], "t failed, see below")
        cids = [c["custom_id"] for _, p, _ in self.rest.sent[1:] for row in p.get("components", []) for c in row.get("components", [])
                if c.get("custom_id")]
        self.assertTrue(any(c.endswith(f"tlog:{t['task_id']}") for c in cids), cids)
        self.assertTrue(any(":w:w1" in c for c in cids), cids)
        n = len(self.rest.sent)
        for bad in (["task:nope"], ["rm -rf"], ["a", "b", "c", "d"]):  # only the panel's own, existing views
            self.assertTrue(m.call("reply", {"text": "x", "show": bad}, ALL).get("isError"), bad)
        self.assertEqual(len(self.rest.sent), n)  # nothing posted for a refused reply

    def test_no_card_for_a_task_waiting_for_approval(self):
        online(self.state, "w1")
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        self.state.store.meta_set(f"perm:{t['task_id']}", json.dumps({"request_id": 1, "title": "Run flutter test?"}))
        r = HubMcp(self.state, self.bot).call("reply", {"text": "t waits for you", "show": [f"task:{t['task_id']}", "workers"]}, ALL)
        self.assertFalse(r.get("isError"), r)
        self.assertIn("cards_dropped", r["content"][0]["text"])
        cids = [c["custom_id"] for _, p, _ in self.rest.sent for row in p.get("components", []) for c in row.get("components", [])
                if c.get("custom_id")]
        self.assertFalse(any(t["task_id"] in c for c in cids), cids)  # its Approve/Deny message is the only one
        self.assertTrue(any(":w:w1" in c for c in cids), cids)

    def test_attachments_reach_the_coordinator(self):
        import base64
        from hub import attachments
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")

        def fake_fetch(url, dest, limit):
            data = png if url.endswith(".png") else b"line 1\nError: boom\n"
            with open(dest, "wb") as f:
                f.write(data)
            return len(data)
        orig = attachments._download
        attachments.save_discord.__defaults__ = (fake_fetch,)
        try:
            out = self.bot.handle_message({**self.msg("bữa tui thử 3 lần fail vì lỗi này"), "id": "M77", "attachments": [
                {"filename": "shot.png", "content_type": "image/png", "size": len(png), "url": "https://cdn/x/shot.png"},
                {"filename": "../../etc/passwd log.txt", "content_type": "text/plain", "size": 20, "url": "https://cdn/x/log.txt"},
                {"filename": "huge.mp4", "content_type": "video/mp4", "size": 900 * 2**20, "url": "https://cdn/x/huge.mp4"}]})
        finally:
            attachments.save_discord.__defaults__ = (orig,)
        self.assertEqual(out["__react"], "🔜")
        m = HubMcp(self.state, self.bot)
        msg = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        files = {f["name"]: f for f in msg["attachments"]}
        self.assertEqual(set(files), {"shot.png", "etc_passwd_log.txt", "huge.mp4"})
        self.assertIn("error", files["huge.mp4"])
        self.assertTrue(files["shot.png"]["url"].endswith("/artifacts/in-M77/shot.png"))
        img = m.call("attachment_get", {"id": files["shot.png"]["id"]}, ALL)
        self.assertEqual(img["content"][1]["type"], "image")
        self.assertEqual(base64.b64decode(img["content"][1]["data"]), png)
        txt = m.call("attachment_get", {"id": files["etc_passwd_log.txt"]["id"]}, ALL)
        self.assertIn("Error: boom", txt["content"][1]["text"])
        self.assertTrue(m.call("attachment_get", {"id": "in-M77/../../hub.json"}, ALL)["isError"])
        self.assertTrue(m.call("attachment_get", {"id": "t-1/report.md"}, ALL)["isError"])  # only files sent to the bot

    def test_run_passes_attachments_and_the_worker_fetches_them(self):
        import functools
        import http.server
        import threading as th
        from worker.hubtasks import HubToolbox
        from worker.executor import RepoAllowlist
        art = os.path.join(self.tmp, "artifacts", "in-M9")
        os.makedirs(art)
        with open(os.path.join(art, "bug.png"), "wb") as f:
            f.write(b"PNGDATA")
        online(self.state, "w1")
        m = HubMcp(self.state, self.bot)
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "fix", "attachments": ["in-M9/bug.png"]}, ALL)["content"][0]["text"])
        params = self.state.store.task(r["task_id"])["params"]
        params = json.loads(params) if isinstance(params, str) else params
        self.assertEqual(params["inputs"], [{"path": "artifacts/in-M9/bug.png", "name": "bug.png"}])
        self.assertTrue(m.call("run", {"repo": "demo", "prompt": "x", "attachments": ["in-M9/nope.png"]}, ALL)["isError"])
        # the worker side: download into .deckhand/in/<tid>/
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=self.tmp))
        th.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            repo = os.path.join(self.tmp, "repo")
            os.makedirs(repo)
            tb = HubToolbox("w1", os.path.join(self.tmp, "state"), RepoAllowlist([repo]))
            tb.api_base = f"http://127.0.0.1:{srv.server_port}"
            got = tb._fetch_inputs("t-1", repo, params["inputs"] + [{"path": "../hub.json", "name": "x"}, {"path": "artifacts/in-M9/bug.png", "name": ".bashrc"}])
            self.assertEqual(got, ["bug.png"])
            with open(os.path.join(repo, ".deckhand", "in", "t-1", "bug.png"), "rb") as f:
                self.assertEqual(f.read(), b"PNGDATA")
        finally:
            srv.shutdown()

    def test_markdown_tables_become_aligned_text(self):
        from hub.discord import discord_tables
        md = "Tasks:\n| id | repo |\n|---|:---:|\n| **t-1** | todo-app |\n| `t-22` | sb |\nDone."
        self.assertEqual(discord_tables(md), "Tasks:\n```\nid    repo\n----  --------\nt-1   todo-app\nt-22  sb\n```\nDone.")
        kept = "```\n| a | b |\n|---|---|\n```\nx | y"  # already in a code block, or no separator row
        self.assertEqual(discord_tables(kept), kept)
        wide = ("| Mức dùng | Tokens/tháng | Chi phí ước tính |\n|---|---|---|\n"
                "| Nhẹ (~20 lượt tin/ngày) | ~10M | ~$0.4 |\n| Vừa | | ~$0.8 |")
        self.assertEqual(discord_tables(wide), "• **Nhẹ (~20 lượt tin/ngày)** · Tokens/tháng: ~10M · Chi phí ước tính: ~$0.4\n"
                                               "• **Vừa** · Chi phí ước tính: ~$0.8")
        online(self.state, "w1")
        HubMcp(self.state, self.bot).call("reply", {"text": md}, ALL)
        self.assertIn("```\nid    repo", self.rest.sent[-1][1]["content"])

    def test_parse(self):
        self.assertEqual(parse_command("run demo codex 2h build the app"),
                         {"cmd": "run", "repo": "demo", "agent": "codex", "timeout_s": 7200, "prompt": "build the app"})
        self.assertEqual(parse_command("run demo 45m fix it")["timeout_s"], 2700)
        self.assertEqual(parse_command("run demo edits 45m fix it")["mode"], "edits")
        self.assertEqual(parse_command("run demo 45m")["cmd"], "error")
        self.assertEqual(parse_command("run demo codex fix it"), {"cmd": "run", "repo": "demo", "agent": "codex", "prompt": "fix it"})
        self.assertEqual(parse_command("run demo fix it")["agent"], "agy")
        self.assertEqual(parse_command("what's blocked?")["cmd"], "inbox")

    def test_inbox_ack_and_nudge(self):
        out = self.bot.handle_message(self.msg("please make the 2048 demo"))
        self.assertEqual(out["__react"], "🔜")
        self.assertIn("No coordinator has connected yet", out["__note"])
        self.assertIn("queued for the coordinator", out["__fallback"])
        self.assertIsNone(self.bot.handle_message(self.msg("hi", author="stranger")))
        self.state.store.x("UPDATE inbox SET created_at=?", (time.time() - 700,))
        n = len(self.rest.sent)
        self.assertEqual(self.bot.nudge_check(), 1)
        self.assertEqual(self.bot.nudge_check(), 0)
        self.assertEqual(len(self.rest.sent), n, "long waits go to the log, not to Discord")

    def test_coordinator_gap_logged(self):
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time() - 1900))
        n = len(self.rest.sent)
        m.call("inbox_peek", {}, ALL)
        gaps = json.loads(self.state.store.meta_get("coordinator_gaps"))
        self.assertGreaterEqual(gaps[-1]["gap_s"], 1900)
        m.call("inbox_peek", {}, ALL)
        self.assertEqual(len(json.loads(self.state.store.meta_get("coordinator_gaps"))), 1, "a 5 s poll is no gap")
        self.assertEqual(len(self.rest.sent), n)

    def test_conversation_context(self):
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time()))
        self.bot.handle_message(self.msg("build the todo app"))
        first = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.assertEqual((first["summary"], first["recent"], first["replying_to"]), ("", [], None))
        r = m.call("reply", {"text": "started t-0123abcd45", "inbox_id": first["inbox_id"],
                             "summary": "- Goal: todo app\n- Open: t-0123abcd45 (demo)"}, ALL)
        self.assertFalse(r.get("isError"), r)
        # the user answers the bot's report in Discord
        ref = {"id": "R1", "author": {"id": "BOT"}, "content": "📝 Report t-0123abcd45: 2 tests failed"}
        self.bot.handle_message({**self.msg("fix this"), "id": "M2", "referenced_message": ref})
        nxt = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.assertIn("Goal: todo app", nxt["summary"])
        self.assertEqual(nxt["recent"][0]["text"], "build the todo app")
        self.assertEqual(nxt["recent"][0]["your_reply"], "started t-0123abcd45")
        self.assertEqual(nxt["replying_to"]["task_id"], "t-0123abcd45")
        self.assertEqual(nxt["replying_to"]["from"], "hub bot")
        # secrets and walls of text are refused, an empty summary clears it
        self.assertTrue(m.call("reply", {"text": "x", "inbox_id": nxt["inbox_id"], "summary": "token dhk_" + "a" * 30}, ALL).get("isError"))
        self.assertTrue(m.call("reply", {"text": "x", "inbox_id": nxt["inbox_id"], "summary": "a" * 1600}, ALL).get("isError"))
        m.call("reply", {"text": "ok", "inbox_id": nxt["inbox_id"], "summary": ""}, ALL)
        self.assertIsNone(self.state.store.context_get("C1"))

    def test_coordinator_run_gets_progress_under_the_message(self):
        online(self.state, "w1")
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time()))
        self.bot.handle_message({**self.msg("write read.me then report"), "id": "M7"})
        m.call("inbox_next", {}, ALL)
        n = len(self.rest.sent)
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "x"}, ALL)["content"][0]["text"])
        t = self.state.store.task(r["task_id"])
        self.assertEqual(t["origin"]["message_id"], "M7")
        self.bot.task_update("task.created", r["task_id"])
        new = self.rest.sent[n:]
        self.assertTrue(new, "a progress message is posted for a coordinator run")
        self.assertEqual(new[0][1]["message_reference"]["message_id"], "M7")
        # worker tool calls from the coordinator stay quiet
        tc = self.state.submit("tool.call", {"name": "repo_read", "arguments": {}}, ALL, origin={"via": "mcp", "by": "muse"})
        k = len(self.rest.sent)
        self.bot.task_update("task.created", tc["task_id"])
        self.assertEqual(len(self.rest.sent), k)

    def test_channel_chat_and_acknowledge(self):
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time()))
        plain = {"id": "P1", "channel_id": "C1", "guild_id": "G", "content": "note: try riverpod later",
                 "author": {"id": "U1", "username": "me"}, "mentions": []}
        out = self.bot.handle_message(plain)
        self.assertEqual(out["__react"], "🔜")  # no mention needed in the bot's channel
        # a command word without the mention is just chat, it never runs
        self.bot.handle_message({**plain, "id": "P2", "content": "run demo delete everything"})
        self.assertEqual(self.state.store.q("SELECT COUNT(*) n FROM tasks")[0]["n"], 0)
        # other channels and other people still need the mention / the allowlist
        self.assertIsNone(self.bot.handle_message({**plain, "channel_id": "C2"}))
        self.assertIsNone(self.bot.handle_message({**plain, "author": {"id": "stranger"}}))
        first = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.rest.reactions = []
        r = json.loads(m.call("acknowledge", {"inbox_id": first["inbox_id"], "summary": "- Note: try riverpod"}, ALL)["content"][0]["text"])
        self.assertEqual(r["emoji"], "👍")
        for _ in range(50):
            if len(self.rest.reactions) >= 3:
                break
            time.sleep(0.02)
        self.assertIn(("C1", "P1", "👍", True), self.rest.reactions)
        self.assertIn(("C1", "P1", "👀", False), self.rest.reactions)
        self.assertTrue(m.call("acknowledge", {"inbox_id": first["inbox_id"], "emoji": "💩"}, ALL).get("isError"))
        nxt = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.assertEqual(nxt["text"], "run demo delete everything")
        self.assertIn("reacted 👍", nxt["recent"][-1]["your_reply"])
        self.assertIn("riverpod", nxt["summary"])
        self.cfg.discord["listen_all"] = False
        self.assertIsNone(self.bot.handle_message({**plain, "id": "P3"}))

    def test_working_message_then_reply_replaces_it(self):
        online(self.state, "w1")
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time()))
        self.bot.handle_message({**self.msg("what is w1 doing?"), "id": "M9"})
        m.call("inbox_next", {}, ALL)
        time.sleep(0.3)  # the status message shows up as soon as the message is taken
        n = len(self.rest.sent)
        status = self.rest.sent[n - 1]
        self.assertIn("Working on it", status[1]["content"])
        self.assertIn("👀 reading the message", status[1]["content"])
        self.assertEqual(status[1]["message_reference"]["message_id"], "M9")
        sid = str(n)
        m.call("inbox_peek", {}, ALL)  # the wake-up hook polls with the same token: not shown
        self.assertEqual(len(self.rest.sent), n)
        m.call("workers", {}, ALL)
        self.assertIn("🖥️ workers", self.rest.edits[-1][2]["content"])
        m.call("progress", {"text": "checking its last run"}, ALL)
        self.assertIn("💬 checking its last run", self.rest.edits[-1][2]["content"])
        self.assertEqual(self.rest.edits[-1][1], sid)
        iid = json.loads(self.state.store.meta_get("handling:" + ALL.name))["inbox_id"]
        k = len(self.rest.sent)
        m.call("reply", {"text": "w1 is idle", "inbox_id": iid}, ALL)
        self.assertEqual(self.rest.edits[-1][1:], (sid, {"content": "w1 is idle", "allowed_mentions": {"parse": []}}))
        self.assertEqual(len(self.rest.sent), k, "the answer edits the status message, no new message")
        m.call("workers", {}, ALL)  # after the reply nothing more is logged
        self.assertEqual(len(self.rest.sent), k)

    def test_working_message_removed_on_acknowledge(self):
        m = HubMcp(self.state, self.bot)
        self.state.store.meta_set("coordinator_last_poll", str(time.time()))
        self.bot.handle_message({**self.msg("note: x"), "id": "M10"})
        row = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        m.call("progress", {"text": "saving the note"}, ALL)
        m.call("acknowledge", {"inbox_id": row["inbox_id"]}, ALL)
        self.assertEqual(len(getattr(self.rest, "deleted", [])), 1)

    def test_snapshot_and_inbox_wait(self):
        online(self.state, "w1")
        m = HubMcp(self.state, self.bot)
        self.state.submit("agent.run", {"repo": "demo", "prompt": "x", "agent": "agy"}, ALL, "w1")
        hidden = self.state.submit("agent.run", {"repo": "demo", "prompt": "y", "agent": "agy"}, ALL, "w1")
        self.state.store.update_task(hidden["task_id"], repo="work-repo")
        self.bot.handle_message(self.msg("status?"))
        got = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.assertEqual(got["now"]["workers"][0]["worker_id"], "w1")
        self.assertEqual([t["repo"] for t in got["now"]["tasks"]], ["demo"], "sensitive repos stay out of the snapshot")
        # inbox_wait returns as soon as a message arrives, and holds the wake-up hook meanwhile
        threading.Timer(0.6, lambda: self.bot.handle_message({**self.msg("hi"), "id": "W1"})).start()
        t0 = time.time()
        got = json.loads(m.call("inbox_wait", {"wait_s": 5}, ALL)["content"][0]["text"])
        self.assertEqual(got["text"], "hi")
        self.assertLess(time.time() - t0, 2.5)
        self.bot.handle_message({**self.msg("later"), "id": "W2"})
        peek = json.loads(m.call("inbox_peek", {}, ALL)["content"][0]["text"])
        self.assertEqual((peek["waiting"], peek["held"], peek["listener"]), (0, 1, True))
        m.call("inbox_next", {}, ALL)
        t0 = time.time()
        got = json.loads(m.call("inbox_wait", {"wait_s": 1}, ALL)["content"][0]["text"])
        self.assertTrue(got["empty"])
        self.assertGreaterEqual(time.time() - t0, 0.9)

    def test_inbox_reactions(self):
        import asyncio as aio

        self.state.store.meta_set("coordinator_last_poll", str(time.time()))  # a coordinator is around: no words, only 🔜
        aio.run(self.bot._on_message(self.msg("make the 2048 demo")))
        self.assertEqual(self.rest.reactions[-1], ("C1", "M1", "🔜", True))
        self.assertEqual(self.rest.sent, [])
        m = HubMcp(self.state, self.bot)
        m.call("inbox_next", {}, ALL)
        for _ in range(50):  # the swap runs in a thread
            if len(self.rest.reactions) >= 3:
                break
            time.sleep(0.02)
        self.assertEqual(self.rest.reactions[1:], [("C1", "M1", "👀", True), ("C1", "M1", "🔜", False)])
        # no Add Reactions permission: the old words instead
        self.rest.no_react = True
        aio.run(self.bot._on_message({**self.msg("again"), "id": "M2"}))
        self.assertIn("Got it", self.rest.sent[-1][1]["content"])

    def test_run_direct_and_progress(self):
        online(self.state, "w1")
        self.assertIsNone(self.bot.handle_message(self.msg("run demo add a README")))
        t = self.state.store.tasks(limit=1)[0]
        self.bot.task_update("task.created", t["task_id"])
        self.assertIn(t["task_id"], self.rest.sent[-1][1]["content"])
        self.state.handle_event("w1", {"type": "task.result", "seq": 1, "task_id": t["task_id"], "status": "succeeded",
                                       "result": {"ok": True, "exit_code": 0, "diff_stat": " README.md | 3 +++"}})
        self.bot.task_update("task.result", t["task_id"])
        self.assertIn("README.md", self.rest.edits[-1][2]["content"])
        self.assertIn("⛔", self.bot.handle_message(self.msg("run work-repo do it")))
        self.assertIn("🔌", self.bot.handle_message(self.msg("run demo claude do it")))


# ------------------------------------------------------------------------------------------------
def git_repo(path: str) -> None:
    os.makedirs(path)
    run = lambda *a: subprocess.run(a, cwd=path, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    run("git", "config", "user.email", "t@example.com")
    run("git", "config", "user.name", "t")
    with open(os.path.join(path, "README.md"), "w") as f:
        f.write("hello demo\n")
    run("git", "add", ".")
    run("git", "commit", "-qm", "init")


FAKE_AGY = """#!/bin/bash
if [ "$1" = "--version" ]; then echo "fake agy 1.0"; exit 0; fi
if [ "$1" = "acp" ]; then exec "$FAKE_PY" "$(dirname "$0")/fake_acp.py" "$@"; fi
echo "fake agy: $*"
if [ -n "$FAKE_AUTH" ]; then echo "Error: not logged in. Run agy login first."; exit 1; fi
for i in 1 2 3; do echo "step $i"; sleep 0.3; done
sleep ${FAKE_SLEEP:-0}
echo "edit" >> NOTES.md
mkdir -p .deckhand/out && echo "fake report: built it" > .deckhand/out/REPORT.md
echo "All tests passed"
exit ${FAKE_EXIT:-0}
"""


# A minimal ACP agent: asks permission for one command, does it only when allowed.
FAKE_ACP = r"""
import json, sys
def send(o):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **o}) + "\n"); sys.stdout.flush()
def note(u):
    send({"method": "session/update", "params": {"sessionId": "s1", "update": u}})
for line in sys.stdin:
    m = json.loads(line)
    meth, mid = m.get("method"), m.get("id")
    if meth == "initialize":
        send({"id": mid, "result": {"protocolVersion": 1}})
    elif meth == "session/new":
        send({"id": mid, "result": {"sessionId": "s1", "modes": {"currentModeId": "default", "availableModes": [
            {"id": "default"}, {"id": "accept-edits"}, {"id": "auto"}]}}})
    elif meth == "session/set_mode":
        send({"id": mid, "result": {}})
    elif meth == "session/prompt":
        note({"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "flutter pub get", "kind": "execute",
              "rawInput": {"BypassSandbox": True, "CommandLine": "flutter pub get", "toolSummary": "Fetch packages"}})
        send({"id": "p1", "method": "session/request_permission", "params": {"sessionId": "s1",
              "toolCall": {"toolCallId": "c1", "title": "flutter pub get", "kind": "execute",
                           "rawInput": {"BypassSandbox": True, "CommandLine": "flutter pub get", "toolSummary": "Fetch packages"}},
              "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                          {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}})
        ans = json.loads(sys.stdin.readline())
        allowed = ans["result"]["outcome"].get("optionId") == "allow"
        if allowed:
            open("NOTES.md", "a").write("packages\n")
        note({"sessionUpdate": "agent_message_chunk", "content": {"type": "text",
              "text": "Fetched packages. All tests passed" if allowed else "I was not allowed to fetch packages."}})
        send({"id": mid, "result": {"stopReason": "end_turn"}})
"""


class HubE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repos = os.path.join(self.tmp, "repos")
        git_repo(os.path.join(self.repos, "demo"))
        git_repo(os.path.join(self.repos, "demo2"))
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)
        with open(os.path.join(self.bin, "agy"), "w") as f:
            f.write(FAKE_AGY)
        os.chmod(os.path.join(self.bin, "agy"), 0o755)
        with open(os.path.join(self.bin, "fake_acp.py"), "w") as f:
            f.write(FAKE_ACP)
        self.cfg = cfg_for(os.path.join(self.tmp, "hub"), sensitive_repos=["work-repo"])
        self.token = self.cfg.add_token("muse", ["demo", "demo2"])
        self.procs = []
        self.ws_port = 0
        await self.start_hub()

    async def start_hub(self):
        self.hub = Hub(self.cfg, SECRET)
        self.hub.loop = asyncio.get_running_loop()
        self.hub.start_http()
        self.ws = await websockets.serve(self.hub.handle_ws, "127.0.0.1", self.ws_port, process_request=self.hub.ws_http)
        self.ws_port = self.ws.sockets[0].getsockname()[1]

    async def stop_hub(self):
        self.ws.close()
        await self.ws.wait_closed()
        for w in list(self.hub.sockets.values()):
            await w.close()
        await asyncio.to_thread(self.hub.shutdown)
        self.hub.store.close()

    async def asyncTearDown(self):
        for p in self.procs:
            p.terminate()
        for p in self.procs:
            await asyncio.to_thread(p.wait, 10)
        await self.stop_hub()
        subprocess.run(["tmux", "-L", "deckhand", "kill-server"], capture_output=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def spawn(self, wid, tmux=False, extra_env=None):
        env = {**os.environ, "WORKER_SECRET": SECRET, "PATH": self.bin + os.pathsep + os.environ["PATH"], "FAKE_PY": sys.executable,
               "DECKHAND_ACP": "0",  # print mode unless a test turns ACP on
               "HUB_API_URL": f"http://127.0.0.1:{self.hub.api_port}", "DECKHAND_NO_TMUX": "0" if tmux else "1",
               **(extra_env or {})}
        p = subprocess.Popen([sys.executable, "-m", "worker.cli", "connect", "--url", f"ws://127.0.0.1:{self.ws_port}/worker",
                              "--worker-id", wid, "--state-dir", os.path.join(self.tmp, wid), "--heartbeat", "0.5",
                              "--repos-root", self.repos],
                             cwd=ROOT, env=env, stdout=subprocess.DEVNULL,
                             stderr=None if os.environ.get("E2E_VERBOSE") else subprocess.DEVNULL)
        self.procs.append(p)
        return p

    async def until(self, pred, timeout=40):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            v = await asyncio.to_thread(pred)
            if v:
                return v
            await asyncio.sleep(0.2)
        self.fail("timed out")

    def task(self, tid):
        return self.hub.store.task(tid)

    def done(self, tid):
        t = self.task(tid)
        return t if t and t["status"] in ("succeeded", "failed", "cancelled") else None

    async def registered(self, wid):
        return await self.until(lambda: (self.hub.store.worker(wid) or {}).get("caps", {}).get("task_kinds"))

    async def test_worker_control_actions(self):
        self.spawn("mac-b")
        kinds = await self.registered("mac-b")
        self.assertIn("worker.control", kinds)
        git_repo_dirty = os.path.join(self.repos, "demo", "WIP.txt")
        with open(git_repo_dirty, "w") as f:
            f.write("wip")
        subprocess.run(["git", "-C", os.path.join(self.repos, "demo"), "add", "WIP.txt"], check=True)
        out = {}
        for action in ("doctor", "repos", "cleanup"):
            t = await asyncio.to_thread(self.hub.state.submit, "worker.control", {"action": action}, ALL,
                                        worker_id="mac-b", control=True)
            t = await self.until(lambda: self.done(t["task_id"]))
            self.assertEqual(t["status"], "succeeded", (action, t["result"]))
            out[action] = t["result"]
        names = {c["name"]: c for c in out["doctor"]["checks"]}
        self.assertTrue(names["git"]["ok"])
        self.assertTrue(names["agent agy"]["ok"], names["agent agy"])
        repos = {r["name"]: r for r in out["repos"]["repos"]}
        self.assertEqual(repos["demo"]["branch"], "main")
        self.assertEqual(repos["demo"]["dirty"], 1)
        self.assertIn("init", repos["demo"]["last"])
        self.assertIn("freed_mib", out["cleanup"])
        from hub.control import ControlPanel

        p = ControlPanel(self.hub.state, None, lambda: ALL, lambda: None)
        self.assertIn("✏️ **demo**", p.render_result("mac-b", "repos", out["repos"])["content"])

    async def test_agent_auth_alert(self):
        self.spawn("mac-b", extra_env={"FAKE_AUTH": "1"})
        await self.registered("mac-b")
        seen = []
        self.hub.state.listeners.append(lambda ev, t, extra: seen.append(extra.get("alert")) if ev == "worker.alert" else None)
        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        t = await self.until(lambda: self.done(t["task_id"]))
        self.assertEqual(t["status"], "failed")
        self.assertIn("not logged in", t["result"]["auth_problem"])
        a = await self.until(lambda: next((x for x in seen if x and str(x.get("key")).startswith("agent_auth")), None))
        self.assertIn("not signed in", a["message"])

    async def test_agent_run_tool_call_and_guards(self):
        self.spawn("mac-b")
        kinds = await self.registered("mac-b")
        self.assertIn("agent.run", kinds)
        w = self.hub.store.worker("mac-b")
        self.assertIn("agy", w["caps"]["coding_agents"])
        self.assertIn("demo", w["caps"]["repos"])

        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "make notes"}, ALL)
        t = await self.until(lambda: self.done(t["task_id"]))
        self.assertEqual(t["status"], "succeeded", t["result"])
        self.assertTrue(t["result"]["branch"].startswith("deckhand/"))  # main was protected -> own branch
        self.assertIn("NOTES.md", t["result"]["git_status"])
        self.assertNotIn(".deckhand", t["result"]["git_status"])
        self.assertEqual(t["result"]["report"], "fake report: built it")
        self.assertEqual([os.path.basename(f) for f in t["result"]["out_files"]], ["REPORT.md", "changes.diff"])
        self.assertEqual([a["name"] for a in t["artifacts"] or []], ["REPORT.md", "changes.diff"])
        log = self.hub.state.task_log(t["task_id"])["log_tail"]
        self.assertTrue(any("step 3" in ln for ln in log), log)
        # claimed tests pass, no test command in the log -> flagged
        self.assertIn("no test run", t["blocked_reason"] or "")

        # tool.call through the hub; the worker's own guard refuses writing to main
        t = await asyncio.to_thread(self.hub.state.submit, "tool.call",
                                    {"name": "repo_read", "arguments": {"repo": "demo", "path": "README.md"}}, ALL)
        t = await self.until(lambda: self.done(t["task_id"]))
        self.assertEqual(t["status"], "succeeded")
        self.assertIn("hello demo", json.dumps(t["result"]))
        t = await asyncio.to_thread(self.hub.state.submit, "tool.call",
                                    {"name": "repo_write", "arguments": {"repo": "demo2", "path": "x.txt", "content": "x"}}, ALL)
        t = await self.until(lambda: self.done(t["task_id"]))
        self.assertEqual(t["status"], "failed")
        self.assertTrue((t["blocked_reason"] or "").startswith("guard refusal"), t)

    @unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
    async def test_agent_run_in_tmux_fails_with_exit_code(self):
        self.spawn("mac-t", tmux=True, extra_env={"FAKE_EXIT": "3"})
        await self.registered("mac-t")
        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "x", "branch": "feat/t"}, ALL)
        t = await self.until(lambda: self.done(t["task_id"]))
        self.assertEqual(t["status"], "failed")
        self.assertEqual(t["result"]["exit_code"], 3)
        self.assertEqual(t["result"]["tmux_session"], f"dh-{t['task_id']}")
        self.assertIn("exit_code=3", t["blocked_reason"])  # "All tests passed" but exit 3

    @unittest.skipUnless(shutil.which("tmux"), "tmux not installed")
    async def test_worker_restart_mid_agent_run_reattaches(self):
        p = self.spawn("mac-b", tmux=True, extra_env={"FAKE_SLEEP": "6"})
        await self.registered("mac-b")
        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "slow"}, ALL)
        tid = t["task_id"]
        await self.until(lambda: any("step 3" in ln for ln in self.hub.state.task_log(tid)["log_tail"]))
        p.terminate()
        await asyncio.to_thread(p.wait, 10)
        await self.until(lambda: self.task(tid)["status"] == "resuming")
        self.spawn("mac-b", tmux=True, extra_env={"FAKE_SLEEP": "6"})
        t = await self.until(lambda: self.done(tid), timeout=60)
        self.assertEqual(t["status"], "succeeded", t["result"])
        self.assertTrue(t["result"].get("adopted"))
        self.assertIn("All tests passed", t["result"]["output_tail"])

    async def test_permission_request_answered_from_the_hub(self):
        self.spawn("mac-b", extra_env={"DECKHAND_ACP": "1"})
        await self.registered("mac-b")
        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "get packages"}, ALL)
        tid = t["task_id"]
        req = await self.until(lambda: self.hub.state.pending_permission(tid))
        self.assertEqual(req["title"], "flutter pub get")
        self.assertIn("OUTSIDE the sandbox", req["detail"])
        self.assertEqual([o["name"] for o in req["options"]], ["Allow", "Deny"])
        self.assertIn("waiting for your approval", self.task(tid)["progress"]["message"])
        with self.assertRaises(ValueError):
            self.hub.state.answer_permission(tid, req["request_id"] + 1, 0)
        await asyncio.to_thread(self.hub.state.answer_permission, tid, req["request_id"], 0, "tester")
        with self.assertRaises(ValueError):  # one answer per question
            self.hub.state.answer_permission(tid, req["request_id"], 1)
        t = await self.until(lambda: self.done(tid), timeout=60)
        self.assertEqual(t["status"], "succeeded", t["result"])
        self.assertTrue(t["result"]["acp"])
        self.assertIn("NOTES.md", t["result"]["git_status"])
        log = "\n".join(self.hub.state.task_log(tid)["log_tail"])
        self.assertIn("✅ Allow by tester", log)
        self.assertIn("All tests passed", t["result"]["output_tail"])
        done = [e["body"] for e in self.hub.store.events(tid) if e["type"] == "task.permission_done"]
        self.assertEqual(done[0]["outcome"], "allowed")
        self.assertIsNone(self.hub.state.pending_permission(tid))

    async def test_permission_denied_from_the_hub(self):
        self.spawn("mac-b", extra_env={"DECKHAND_ACP": "1"})
        await self.registered("mac-b")
        t = await asyncio.to_thread(self.hub.state.submit, "agent.run", {"repo": "demo", "prompt": "get packages"}, ALL)
        req = await self.until(lambda: self.hub.state.pending_permission(t["task_id"]))
        await asyncio.to_thread(self.hub.state.answer_permission, t["task_id"], req["request_id"], "deny", "tester")
        t = await self.until(lambda: self.done(t["task_id"]), timeout=60)
        self.assertNotIn("NOTES.md", t["result"]["git_status"])
        self.assertIn("not allowed", t["result"]["output_tail"])

    async def test_hub_restart_mid_task_loses_nothing(self):
        self.spawn("w1")
        await self.registered("w1")
        t = await asyncio.to_thread(self.hub.state.submit, "sleep", {"seconds": 5}, ALL)
        tid = t["task_id"]
        await self.until(lambda: (self.task(tid)["progress"] or {}).get("percent"))
        await self.stop_hub()
        await asyncio.sleep(1.5)  # the worker keeps running and buffers events
        await self.start_hub()
        t = await self.until(lambda: self.done(tid), timeout=60)
        self.assertEqual(t["status"], "succeeded")
        pcts = [e["body"].get("percent") for e in self.hub.store.events(tid) if e["type"] == "task.progress"]
        self.assertEqual(sorted(set(pcts)), [20, 40, 60, 80, 100], pcts)  # every step arrived exactly once
        self.assertEqual(len(pcts), len(set(pcts)))

    async def test_artifact_upload_and_range(self):
        from worker.hubtasks import upload_artifact

        self.spawn("w1")
        await self.registered("w1")
        t = await asyncio.to_thread(self.hub.state.submit, "sleep", {"seconds": 3}, ALL)
        f = os.path.join(self.tmp, "demo.mp4")
        data = os.urandom(5000)
        with open(f, "wb") as fh:
            fh.write(data)
        base = f"http://127.0.0.1:{self.hub.api_port}"
        out = await asyncio.to_thread(upload_artifact, base, SECRET, "w1", t["task_id"], f)
        self.assertTrue(out["ok"])
        art = self.task(t["task_id"])["artifacts"][0]
        self.assertEqual(art["kind"], "video")
        self.assertEqual(art["sha256"], hashlib.sha256(data).hexdigest())
        req = urllib.request.Request(f"{base}/artifacts/{t['task_id']}/demo.mp4", headers={"Range": "bytes=100-199"})
        with urllib.request.urlopen(req) as r:
            self.assertEqual(r.status, 206)
            self.assertEqual(r.read(), data[100:200])
        with self.assertRaises(urllib.error.HTTPError) as e:  # wrong secret
            await asyncio.to_thread(upload_artifact, base, "nope", "w1", t["task_id"], f)
        self.assertEqual(e.exception.code, 401)

    async def test_mcp_over_http_with_token_scope(self):
        base = f"http://127.0.0.1:{self.hub.api_port}/mcp"

        def rpc(method, params=None, token=self.token):
            req = urllib.request.Request(base, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                return json.loads(r.read())

        with self.assertRaises(urllib.error.HTTPError) as e:
            await asyncio.to_thread(rpc, "tools/list", None, "wrong")
        self.assertEqual(e.exception.code, 401)
        tools = (await asyncio.to_thread(rpc, "tools/list"))["result"]["tools"]
        self.assertIn("inbox_next", {t["name"] for t in tools})
        r = await asyncio.to_thread(rpc, "tools/call", {"name": "run", "arguments": {"repo": "work-repo", "prompt": "x"}})
        self.assertIn("403", r["result"]["content"][0]["text"])
        r = await asyncio.to_thread(rpc, "tools/call", {"name": "workers", "arguments": {}})
        self.assertIn("machines are off", r["result"]["content"][0]["text"])
        self.spawn("w1")
        await self.registered("w1")
        r = await asyncio.to_thread(rpc, "tools/call", {"name": "repo_read", "arguments": {"repo": "demo", "path": "README.md"}})
        body = json.loads(r["result"]["content"][0]["text"])
        self.assertEqual(body["status"], "succeeded", body)
        self.assertIn("hello demo", json.dumps(body["result"]))

    async def test_setup_page_join_tokens_and_revoke(self):
        import http.client

        from hub.config import HubConfig
        from hub.setup import make_setup_link
        from worker.join import install_args, redeem

        cfg_path = os.path.join(self.tmp, "hub.json")
        self.cfg.save(cfg_path)
        self.hub.config_path = self.hub.setup.config_path = cfg_path
        self.hub._cfg_mtime = self.hub._mtime()
        port = self.hub.api_port

        def call(method, path, body=None, cookie="", csrf=True):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            h = {"Content-Type": "application/json"}
            if cookie:
                h["Cookie"] = cookie
            if csrf:
                h["X-Deckhand"] = "1"
            c.request(method, path, json.dumps(body).encode() if body is not None else None, h)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, dict(r.getheaders()), data

        # the page is locked without a session; a setup link opens it once
        self.assertEqual((await asyncio.to_thread(call, "GET", "/setup"))[0], 401)
        link = make_setup_link(self.hub.store, self.cfg, "127.0.0.1")
        path = "/setup?" + link["url"].split("/setup?", 1)[1]
        st, hdr, _ = await asyncio.to_thread(call, "GET", path)
        self.assertEqual(st, 200)  # the page itself, no redirect (cookies survive a link opened from another app)
        cookie = hdr["Set-Cookie"].split(";")[0]
        self.assertIn("SameSite=Lax", hdr["Set-Cookie"])
        self.assertIn("HttpOnly", hdr["Set-Cookie"])
        self.assertEqual((await asyncio.to_thread(call, "GET", path))[0], 403)  # one use
        self.assertEqual((await asyncio.to_thread(call, "GET", "/setup", None, cookie))[0], 200)
        # the dashboard and its API: locked for anyone on the tailnet (the coordinator's VM too) until a ui link is used
        from hub.setup import make_ui_link
        for pth in ("/ui", "/api/state", "/api/audit", "/api/latency"):
            self.assertEqual((await asyncio.to_thread(call, "GET", pth))[0], 401, pth)
        self.assertEqual((await asyncio.to_thread(call, "GET", "/api/state", None, cookie))[0], 200)  # a setup session also works
        ui = make_ui_link(self.hub.store, self.cfg, "127.0.0.1")
        st, hdr, _ = await asyncio.to_thread(call, "GET", "/ui?" + ui["url"].split("/ui?", 1)[1])
        self.assertEqual(st, 200)
        self.assertIn("Max-Age=2592000", hdr["Set-Cookie"])
        uic = hdr["Set-Cookie"].split(";")[0]
        st, _, raw = await asyncio.to_thread(call, "GET", "/api/audit", None, uic)
        self.assertEqual(st, 200)
        self.assertIsInstance(json.loads(raw), list)
        self.assertEqual((await asyncio.to_thread(call, "GET", "/manifest.webmanifest"))[0], 200)
        from hub.server import local_token  # the CLI on the hub machine reads the state without a browser session

        def local(path):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request("GET", path, headers={"X-Deckhand-Local": local_token(self.cfg.data_dir)})
            r = c.getresponse()
            r.read()
            c.close()
            return r.status
        self.assertEqual(await asyncio.to_thread(local, "/api/state"), 200)
        # calls need the cookie and the custom header
        self.assertEqual((await asyncio.to_thread(call, "POST", "/api/setup/join", {"worker_id": "mac-c", "allow": ["demo"]}, cookie, False))[0], 401)
        self.assertEqual((await asyncio.to_thread(call, "POST", "/api/setup/join", {"worker_id": "Bad Id", "allow": ["demo"]}, cookie))[0], 400)
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/join", {"worker_id": "mac-c", "allow": ["demo"]}, cookie)
        self.assertEqual(st, 200, raw)
        j = json.loads(raw)
        code = j["command"].split()[-1]
        self.assertIn("./deckhand join http://127.0.0.1:", j["command"])

        # the new machine trades the code for its own key, once
        out = await asyncio.to_thread(redeem, f"http://127.0.0.1:{port}", code)
        self.assertEqual(out["worker_id"], "mac-c")
        self.assertIn("--allow-repo", install_args(out))
        with self.assertRaises(SystemExit):
            await asyncio.to_thread(redeem, f"http://127.0.0.1:{port}", code)
        self.assertEqual(self.hub.state.secret_for("mac-c"), out["secret"])

        # it connects with its own key; the shared secret no longer works for that id
        self.spawn("mac-c", extra_env={"WORKER_SECRET": out["secret"]})
        await self.registered("mac-c")
        from hub.core import proof
        with self.assertRaises(PermissionError):
            self.hub.state.verify_hello("n", {"worker_id": "mac-c", "session_id": "s", "cnonce": "c", "proof": proof(SECRET, "n", "mac-c", "s")})
        st, _, raw = await asyncio.to_thread(call, "GET", "/api/setup/state", None, cookie)
        auth = {w["worker_id"]: w["auth"] for w in json.loads(raw)["workers"]}
        self.assertEqual(auth["mac-c"], "own key")

        # revoke: disconnected now, refused afterwards
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/revoke", {"worker_id": "mac-c"}, cookie)
        self.assertEqual(st, 200, raw)
        await self.until(lambda: not (self.hub.store.worker("mac-c") or {}).get("online"))
        self.assertIsNone(self.hub.state.secret_for("mac-c"))

        # coordinator token from the page works at once; revoking it gives 401
        def rpc(token):
            req = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=10) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code

        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/token", {"name": "coord", "repos": ["work-repo"]}, cookie)
        self.assertEqual(st, 400)  # sensitive repo refused
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/token", {"name": "coord", "repos": ["demo"]}, cookie)
        tok = json.loads(raw)
        self.assertTrue(tok["token"].startswith("dhk_"))
        self.assertIn("inbox_next", tok["prompt"])
        self.assertEqual([x["title"] for x in tok["steps"]][:5], ["Start clean", "Connect to the hub", "Give it its instructions",
                                                                 "Remember the conversation (optional)", "Wake it up when there is work"])
        self.assertIn(tok["mcp_url"], tok["steps"][1]["text"])
        self.assertNotIn(tok["token"], json.dumps(tok["steps"]))  # the token never goes into a chat message
        st, _, raw = await asyncio.to_thread(call, "GET", "/api/setup/state", None, cookie)
        self.assertFalse(json.loads(raw)["discord"]["token_set"])
        self.assertEqual(await asyncio.to_thread(rpc, tok["token"]), 200)
        self.assertEqual(await asyncio.to_thread(rpc, self.token), 200)  # existing tokens kept
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/instructions", {"name": "coord"}, cookie)
        ins = json.loads(raw)
        self.assertIn("coordinator_brief", ins["update_message"])
        self.assertIn("inbox_next", ins["prompt"])
        # the instructions are edited on this page and kept in the hub
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/brief", {}, cookie)
        b0 = json.loads(raw)
        self.assertFalse(b0["custom"])
        self.assertEqual(b0["text"], b0["default"])
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/brief", {"op": "save", "additions": "Reply in one line."}, cookie)
        b1 = json.loads(raw)
        self.assertEqual((st, b1["additions"], b1["history"][0]["version"]), (200, "Reply in one line.", b0["version"]))
        self.assertIn("Reply in one line.", b1["text"])
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/brief", {"op": "restore", "index": 0}, cookie)
        self.assertEqual(json.loads(raw)["version"], b0["version"])
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/brief", {"op": "restore", "index": 9}, cookie)
        self.assertEqual(st, 400)
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/brief", {"op": "save", "additions": "x"}, None)
        self.assertEqual(st, 401)  # needs the setup session
        self.assertNotIn("dhk_", raw.decode())  # no token on this screen
        # changing its repos keeps the token; creating it again is refused
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/token", {"name": "coord", "repos": ["demo2"]}, cookie)
        self.assertEqual(st, 400)
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/token_repos", {"name": "coord", "repos": ["demo", "demo2"]}, cookie)
        self.assertEqual(json.loads(raw)["repos"], ["demo", "demo2"])
        self.assertEqual(self.hub.cfg.principal_for_token(tok["token"]).repos, ["demo", "demo2"])
        st, _, raw = await asyncio.to_thread(call, "POST", "/api/setup/token_repos", {"name": "coord", "repos": ["work-repo"]}, cookie)
        self.assertEqual(st, 400)
        await asyncio.to_thread(call, "POST", "/api/setup/token_remove", {"name": "coord"}, cookie)
        self.assertEqual(await asyncio.to_thread(rpc, tok["token"]), 401)

        # a token added by the CLI while the hub runs works without a restart
        c2 = HubConfig.load(cfg_path)
        cli_tok = c2.add_token("cli", ["demo"])
        time.sleep(0.01)
        c2.save(cfg_path)
        os.utime(cfg_path, None)
        self.assertEqual(await asyncio.to_thread(rpc, cli_tok), 200)

        # shared secret off: a worker without its own key is refused
        await asyncio.to_thread(call, "POST", "/api/setup/shared", {"allow": False}, cookie)
        self.assertFalse(self.hub.cfg.allow_shared_secret)
        self.assertIsNone(self.hub.state.secret_for("mac-z"))
        self.assertFalse(HubConfig.load(cfg_path).allow_shared_secret)



class ProgressLineUnit(unittest.TestCase):
    def test_running_shows_live_tail_and_elapsed(self):
        from hub.discord import progress_line

        t = {"task_id": "t-1", "kind": "agent.run", "repo": "r", "status": "running", "worker_id": "w",
             "params": {"agent": "agy"}, "created_at": time.time() - 42}
        s = progress_line(t, ["step 1", "step 2"])
        self.assertIn("⏱️ 4", s)
        self.assertIn("step 2", s)
        done = progress_line({**t, "status": "succeeded", "result": {}}, ["step 2"])
        self.assertNotIn("step 2", done)

    def test_report_text_prefers_report_md(self):
        from hub.discord import report_text

        t = {"task_id": "t-1", "kind": "agent.run", "repo": "r", "status": "succeeded",
             "result": {"report": "## Done\nbuilt it", "output_tail": "noise"}}
        self.assertIn("built it", report_text(t))
        self.assertIn("last output", report_text({**t, "result": {"output_tail": "a\nb"}}))
        self.assertEqual(report_text({**t, "status": "running"}), "")
        long = report_text({**t, "result": {"report": "x" * 3000}})
        self.assertIn("full report attached", long)

    def test_failed_agent_shows_exit_and_tail(self):
        from hub.discord import progress_line

        t = {"task_id": "t-1", "kind": "agent.run", "repo": "r", "status": "failed", "worker_id": "w",
             "params": {"agent": "agy"}, "result": {"ok": False, "exit_code": 2, "output_tail": "a\nnot logged in"}}
        line = progress_line(t)
        self.assertIn("exit 2", line)
        self.assertIn("not logged in", line)



class SelfUpdateUnit(unittest.TestCase):
    """Fast-forward, import check and rollback, against throwaway clones of this repo."""

    def setUp(self):
        import subprocess as sp

        from hub import selfupdate

        self.sp, self.su = sp, selfupdate
        self.tmp = tempfile.mkdtemp()
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.bare = os.path.join(self.tmp, "remote.git")
        sp.run(["git", "clone", "-q", "--bare", here, self.bare], check=True)
        self.hub_dir = os.path.join(self.tmp, "hubcheckout")
        self.dev = os.path.join(self.tmp, "dev")
        for d in (self.hub_dir, self.dev):
            sp.run(["git", "clone", "-q", self.bare, d], check=True)
        self.old_root = selfupdate.ROOT
        selfupdate.ROOT = self.hub_dir

    def tearDown(self):
        self.su.ROOT = self.old_root
        shutil.rmtree(self.tmp, ignore_errors=True)

    def push(self, path, text):
        with open(os.path.join(self.dev, path), "a") as f:
            f.write(text)
        g = ["git", "-C", self.dev, "-c", "user.email=t@t", "-c", "user.name=t"]
        self.sp.run([*g, "commit", "-qam", f"change {path}"], check=True)
        self.sp.run([*g, "push", "-q"], check=True)

    def test_update_and_rollback(self):
        self.assertEqual(self.su.apply()["updated"], False)
        self.push("README.md", "\nupdate test\n")
        self.assertEqual(len(self.su.check()["pending"]), 1)
        r = self.su.apply()
        self.assertTrue(r["updated"], r)
        self.assertEqual(self.su.check()["pending"], [])
        good = self.sp.run(["git", "-C", self.hub_dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.push("hub/server.py", "\nthis is not python(\n")
        r = self.su.apply()
        self.assertFalse(r["updated"])
        self.assertIn("rolled back", r["error"])
        now = self.sp.run(["git", "-C", self.hub_dir, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(now, good)

    def test_bot_update_restarts_when_supervised(self):
        from hub.discord import DiscordHubBot

        st = HubState(HubConfig(data_dir=self.tmp, tokens=[]), Store(":memory:"), "s")
        rest = FakeRest()
        bot = DiscordHubBot(st, rest, "c1", ["u1"])
        bot.me = "b1"
        self.push("README.md", "\nbot update\n")
        os.environ["INVOCATION_ID"] = "test"
        try:
            out = bot.handle_message({"id": "m1", "channel_id": "c1", "guild_id": "g", "author": {"id": "u1"},
                                      "mentions": [{"id": "b1"}], "content": "<@b1> update"})
        finally:
            os.environ.pop("INVOCATION_ID", None)
        self.assertIn("updated", out)
        self.assertTrue(bot.restart_pending)
        bot.announce_restart()
        self.assertIn("back on", rest.sent[-1][1]["content"])
        self.assertEqual(st.store.meta_get("restart_notice", ""), "")


class ControlUnit(unittest.TestCase):
    """Discord control panel: views, auth, drain, confirm, slow worker actions, alerts."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_for(self.tmp)
        self.state = HubState(self.cfg, Store(":memory:"), SECRET)
        self.rest = FakeRest()
        self.bot = DiscordHubBot(self.state, self.rest, "C1", ["U1"])
        self.bot.me = "BOT"
        self.panel = self.bot.panel

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def click(self, cid, user="U1", values=None):
        d = {"id": "I1", "token": "tok", "type": 3, "channel_id": "C1", "message": {"id": "M9"},
             "member": {"user": {"id": user}}, "data": {"custom_id": "dh:" + cid, **({"values": values} if values else {})}}
        self.panel.handle_interaction(d, self.bot.allowed)
        return self.rest.responses[-1]

    def ids(self, v):
        return [c.get("custom_id") for row in v["components"] for c in row["components"]]

    def test_panel_views_and_auth(self):
        home = self.bot.handle_message({"id": "M1", "channel_id": "C1", "guild_id": "G", "content": "<@BOT> control",
                                        "author": {"id": "U1"}, "mentions": [{"id": "BOT"}]})
        self.assertIn("deckhand control", home["content"])
        self.assertTrue(all(len(r["components"]) <= 5 for r in home["components"]))
        self.assertIn("dh:workers", self.ids(home))
        rtype, data = self.click("workers", user="stranger")
        self.assertEqual((rtype, data["flags"]), (4, 64))  # ephemeral refusal
        online(self.state, "mac-b")
        rtype, data = self.click("workers")
        self.assertEqual(rtype, 7)
        self.assertIn("mac-b", data["content"])
        self.assertIn("dh:w:mac-b", self.ids(data))
        for cid in ("w:mac-b", "wand:mac-b", "tasks", "blocked", "hub", "install", "home"):
            self.assertEqual(self.click(cid)[0], 7, cid)
        self.assertNotIn(SECRET, self.click("install")[1]["content"])

    def test_setup_link_only_for_allowed_users_and_only_to_them(self):
        msg = self.bot.handle_message({"id": "M1", "channel_id": "C1", "guild_id": "G", "content": "<@BOT> setup",
                                       "author": {"id": "U1"}, "mentions": [{"id": "BOT"}]})
        self.assertIn("dh:hsetup", self.ids(msg))
        self.assertNotIn("dhs_", json.dumps(msg))  # the public message carries no link
        self.assertIn("dh:hsetup", self.ids(self.click("hub")[1]))
        rtype, data = self.click("hsetup", user="stranger")
        self.assertEqual((rtype, data["flags"]), (4, 64))
        self.assertNotIn("dhs_", data["content"])
        rtype, data = self.click("hsetup")
        self.assertEqual((rtype, data["flags"]), (4, 64))  # ephemeral: only the clicker sees it
        code = re.search(r"\?t=(dhs_[A-Za-z0-9_-]+)", data["content"]).group(1)
        from hub.setup import Setup
        s = Setup(self.state)
        self.assertIsNotNone(s.open_session(code))
        self.assertIsNone(s.open_session(code))  # one use

    def test_drain_resume_and_task_actions(self):
        online(self.state, "mac-b")
        self.assertIn("Paused", self.click("wdrain:mac-b")[1]["content"])
        with self.assertRaises(NoWorker):
            self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        self.click("wresume:mac-b")
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        tid = t["task_id"]
        self.state.store.add_event(tid, "mac-b", "log", {"message": "hello from the agent"})
        rtype, data = self.click("tlog:" + tid)
        self.assertEqual((rtype, data["flags"]), (4, 64))
        self.assertIn("hello from the agent", data["content"])
        rtype, data = self.click("task", values=[tid])
        self.assertIn("dh:tcancel:" + tid, self.ids(data))
        self.assertIn("dh:cfm:tcancel:" + tid, self.ids(self.click("tcancel:" + tid)[1]))
        self.assertEqual(self.state.store.task(tid)["status"], "dispatched")  # nothing happens before confirming
        self.click("cfm:tcancel:" + tid)
        self.assertEqual(self.state.store.task(tid)["status"], "cancelled")
        rtype, data = self.click("trerun:" + tid)
        self.assertIn("Re-run", data["content"])
        self.assertEqual(len(self.state.store.tasks(limit=10)), 2)

    def modal_submit(self, cid, fields):
        d = {"id": "I2", "token": "tok", "type": 5, "channel_id": "C1", "message": {"id": "M9"},
             "member": {"user": {"id": "U1"}},
             "data": {"custom_id": "dh:" + cid, "components": [
                 {"type": 1, "components": [{"type": 4, "custom_id": k, "value": v}]} for k, v in fields.items()]}}
        self.panel.handle_interaction(d, self.bot.allowed)
        return self.rest.responses[-1]

    def test_permission_message_buttons_and_answer(self):
        online(self.state, "mac-b")
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL, origin={"via": "discord", "channel_id": "C7"})
        tid = t["task_id"]
        self.state.store.update_task(tid, status="running")
        body = {"request_id": 3, "title": "flutter create app", "detail": "runs OUTSIDE the sandbox", "kind": "execute",
                "options": [{"id": "allow", "name": "Allow", "kind": "allow_once"},
                            {"id": "always", "name": "Always", "kind": "allow_always"},
                            {"id": "deny", "name": "Deny", "kind": "reject_once"}], "timeout_s": 600}
        self.state.handle_event("mac-b", {"type": "task.permission", "task_id": tid, **body})
        self.bot._permission("task.permission", self.state.store.task(tid), body)
        ch, payload, _ = self.rest.sent[-1]
        self.assertEqual(ch, "C7")
        self.assertIn("Approval needed", payload["content"])
        self.assertIn("<@U1>", payload["content"])
        self.assertEqual(payload["allowed_mentions"]["users"], ["U1"])
        perm_ids = [i for i in self.ids(payload) if i.startswith("dh:perm:")]
        self.assertEqual(perm_ids, [f"dh:perm:{tid}:3:{i}" for i in range(3)])
        self.bot._permission("task.permission", self.state.store.task(tid), body)  # replay: no second post
        self.assertEqual(len([s for s in self.rest.sent if "Approval needed" in s[1].get("content", "")]), 1)
        rtype, data = self.click("perm:%s:3:1" % tid, user="stranger")
        self.assertIn("can't use", data["content"])
        rtype, data = self.click("perm:%s:3:1" % tid)
        self.assertEqual(rtype, 7)
        self.assertIn("**Always** sent to mac-b", data["content"])
        out = [json.loads(r["cmd"]) for r in self.state.store.q("SELECT cmd FROM outbox WHERE worker_id='mac-b'")]
        self.assertIn({"type": "permission.answer", "task_id": tid, "request_id": 3, "option_id": "always", "by": ""},
                      [{**o, "by": ""} for o in out if o["type"] == "permission.answer"])
        rtype, data = self.click("perm:%s:3:0" % tid)  # second click
        self.assertIn("already answered", data["content"])
        done = {"request_id": 3, "outcome": "allowed", "option": "Always", "by": "U1"}
        self.state.handle_event("mac-b", {"type": "task.permission_done", "task_id": tid, **done})
        self.bot._permission("task.permission_done", self.state.store.task(tid), done)
        ch, mid, payload = self.rest.edits[-1]
        self.assertEqual((ch, mid, payload["components"]), ("C7", str(self.rest.n), []))
        self.assertIn("Allowed", payload["content"])
        self.assertIsNone(self.state.pending_permission(tid))

    def test_report_blocked_status_flags_the_task(self):
        from hub.core import reported_blocked

        self.assertEqual(reported_blocked("# Report\n**Status: blocked, nothing was built.**\n- x"), "blocked: nothing was built")
        self.assertEqual(reported_blocked("## Status: done\nok"), "")
        online(self.state, "mac-b")
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        self.state.handle_event("mac-b", {"type": "task.result", "task_id": t["task_id"], "status": "succeeded",
                                          "result": {"ok": True, "report": "Status: blocked — no SDK"}})
        self.assertIn("agent reports blocked", self.state.store.task(t["task_id"])["blocked_reason"])

    def test_run_flow_with_modal(self):
        online(self.state, "mac-b")
        rtype, data = self.click("run:")
        sel = data["components"][0]["components"][0]
        self.assertEqual((rtype, sel["type"], sel["options"][0]["value"]), (7, 3, "demo"))
        rtype, data = self.click(sel["custom_id"][3:], values=["demo"])
        self.assertIn("Repo: **demo**", data["content"])
        write = [i for i in self.ids(data) if i and i.startswith("dh:runp:")][0]
        rtype, modal = self.click(write[3:])
        self.assertEqual(rtype, 9)  # MODAL
        self.assertEqual(modal["custom_id"], "dh:runm::demo:agy")
        self.assertEqual(modal["components"][0]["components"][0]["style"], 2)
        rtype, data = self.modal_submit("runm::demo:agy", {"prompt": "add a dark mode toggle", "branch": ""})
        self.assertEqual(rtype, 7)
        self.assertIn("Started", data["content"])
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual((t["kind"], t["params"]["prompt"], t["origin"]["via"]), ("agent.run", "add a dark mode toggle", "discord"))
        self.assertNotIn("branch", t["params"])
        # a repo outside the Discord principal's scope is refused, not started
        self.state.cfg.sensitive_repos = ["demo"]
        rtype, data = self.modal_submit("runm:mac-b:demo:agy", {"prompt": "x y z"})
        self.assertIn("⛔", data["content"])
        self.assertEqual(len(self.state.store.tasks(limit=10)), 1)

    def test_modal_time_limit_and_push_confirmation(self):
        online(self.state, "mac-b")
        _, data = self.modal_submit("runm::demo:agy", {"prompt": "build it", "minutes": "abc"})
        self.assertIn("1 to 240", data["content"])
        self.modal_submit("runm::demo:agy", {"prompt": "build it", "minutes": "90"})
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual(t["params"]["timeout_s"], 5400)
        self.assertNotIn("dh:tpush:" + t["task_id"], self.ids(self.click("t:" + t["task_id"])[1]))
        self.state.store.update_task(t["task_id"], status="succeeded", result={"branch": "deckhand/x", "ok": True})
        self.assertIn("dh:tpush:" + t["task_id"], self.ids(self.click("t:" + t["task_id"])[1]))
        data = self.click("tpush:" + t["task_id"])[1]
        self.assertIn("deckhand/x", data["content"])
        self.assertEqual(len(self.state.store.tasks(limit=10)), 1)  # nothing pushed before confirming
        self.click("cfm:tpush:" + t["task_id"])
        pt = self.state.store.tasks(limit=1)[0]
        self.assertEqual((pt["kind"], pt["params"]), ("worker.control", {"action": "push", "repo": "demo", "branch": "deckhand/x"}))
        self.state.store.update_task(t["task_id"], result={"branch": "main"})
        self.assertNotIn("dh:tpush:" + t["task_id"], self.ids(self.click("t:" + t["task_id"])[1]))

    def test_clear_failed_with_confirmation(self):
        online(self.state, "mac-b")
        tids = [self.state.submit("agent.run", {"repo": "demo", "prompt": f"p{i}"}, ALL)["task_id"] for i in range(3)]
        self.state.store.update_task(tids[0], status="failed", blocked_reason="repeated failure", blocked_at=time.time())
        self.state.store.update_task(tids[1], status="cancelled")
        data = self.click("tasks")[1]
        self.assertIn("dh:tclear", self.ids(data))
        data = self.click("tclear")[1]
        self.assertIn("**2**", data["content"])
        self.assertEqual(len(self.state.store.visible_tasks()), 3)  # nothing cleared before confirming
        data = self.click("cfm:tclear")[1]
        self.assertIn("Cleared 2", data["content"])
        self.assertEqual([t["task_id"] for t in self.state.store.visible_tasks()], [tids[2]])
        self.assertEqual(self.state.blocked(), [])
        self.assertNotIn("dh:tclear", self.ids(data))
        self.assertEqual(len(self.state.store.tasks(limit=10)), 3)  # history kept

    def test_old_database_gets_hidden_column(self):
        import sqlite3

        path = os.path.join(self.tmp, "old.sqlite3")
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE tasks (task_id TEXT PRIMARY KEY, worker_id TEXT, kind TEXT NOT NULL, params TEXT NOT NULL DEFAULT '{}', "
                   "repo TEXT NOT NULL DEFAULT '', branch TEXT NOT NULL DEFAULT '', status TEXT NOT NULL, progress TEXT, result TEXT, "
                   "artifacts TEXT NOT NULL DEFAULT '[]', flags TEXT NOT NULL DEFAULT '[]', blocked_reason TEXT, blocked_at REAL, "
                   "origin TEXT NOT NULL DEFAULT '{}', principal TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, "
                   "updated_at REAL NOT NULL, last_event_at REAL NOT NULL, finished_at REAL)")
        db.execute("INSERT INTO tasks (task_id, kind, status, created_at, updated_at, last_event_at) VALUES ('t-old','agent.run','failed',1,1,1)")
        db.commit()
        db.close()
        st = Store(path)
        self.assertEqual(st.clearable_count(), 1)
        st.close()

    def test_worker_control_is_panel_only(self):
        online(self.state, "mac-b")
        with self.assertRaises(PolicyError):
            self.state.submit("worker.control", {"action": "update"}, ALL, worker_id="mac-b")

    def test_slow_action_edits_message_when_done(self):
        online(self.state, "mac-b")
        rtype, data = self.click("wdoc:mac-b")
        self.assertIn("Checking", data["content"])
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual((t["kind"], t["params"]["action"]), ("worker.control", "doctor"))
        self.state.store.update_task(t["task_id"], status="succeeded", result={
            "ok": False, "checks": [{"name": "tmux", "ok": False, "detail": "not on PATH"},
                                    {"name": "agent agy", "ok": True, "detail": "1.0"}]})
        end = time.time() + 5
        while not self.rest.edits and time.time() < end:
            time.sleep(0.1)
        content = self.rest.edits[-1][2]["content"]
        self.assertIn("❌ **tmux** not on PATH", content)
        self.assertIn("✅ **agent agy**", content)

    def test_alerts(self):
        self.state.store.meta_set("alert:update_checked", str(time.time()))  # no git fetch in tests
        aw = self.bot.alerts
        self.state.store.upsert_worker("mac-b", online=0, caps=CAPS, last_seen=time.time() - 3600)
        self.assertEqual(len(aw.tick()), 1)
        self.assertEqual(aw.tick(), [])  # once per offline period
        self.assertIn("offline since", self.rest.sent[-1][1]["content"])
        self.state.store.upsert_worker("mac-b", online=1, last_seen=time.time())
        self.assertEqual(aw.tick(), ["online mac-b"])
        self.assertIn("back online", self.rest.edits[-1][2]["content"])  # the offline message, edited
        self.assertEqual(self.rest.edits[-1][1], str(self.rest.n))
        self.assertIn("dh:home", self.ids({"components": self.rest.edits[-1][2]["components"]}))

    def test_progress_message_has_buttons(self):
        online(self.state, "mac-b")
        self.bot.handle_message({"id": "M1", "channel_id": "C1", "guild_id": "G", "content": "<@BOT> run demo fix it",
                                 "author": {"id": "U1"}, "mentions": [{"id": "BOT"}]})
        t = self.state.store.tasks(limit=1)[0]
        self.bot.task_update("task.created", t["task_id"])
        comps = self.rest.sent[-1][1]["components"]
        self.assertIn("dh:tlog:" + t["task_id"], self.ids({"components": comps}))


class WatchUnit(unittest.TestCase):
    """Worker-side alert detection (worker/watch.py) and hub-side handling."""

    def setUp(self):
        from worker import watch

        self.watch_mod = watch
        self.tmp = tempfile.mkdtemp()
        self.w = watch.WorkerWatch(self.tmp, "mac-b")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_auth_problem(self):
        f = self.watch_mod.auth_problem
        self.assertIn("not logged in", f("step 1\nError: You are not logged in.\n"))
        self.assertIn("login", f("please run `codex login` to continue"))
        self.assertEqual(f("All tests passed\nexit 1"), "")

    def test_crash_marker(self):
        self.assertEqual(self.w.started(), [])
        w2 = self.watch_mod.WorkerWatch(self.tmp, "mac-b")  # previous run never exited cleanly
        self.assertEqual(w2.started()[0]["key"], "crash")
        w2.clean_exit()
        self.assertEqual(self.watch_mod.WorkerWatch(self.tmp, "mac-b").started(), [])

    def test_android_changes(self):
        import worker.android as wa

        seq = iter([{"devices": []}, {"devices": [{"id": "R58", "state": "unauthorized"}]},
                    {"devices": [{"id": "R58", "state": "device"}]}, {"devices": []}])
        orig = wa.list_android_devices
        wa.list_android_devices = lambda: next(seq)
        try:
            self.assertEqual(self.w._android(), [])  # baseline
            self.assertEqual(self.w._android()[0]["key"], "adb_unauth")
            self.assertIn("connected", self.w._android()[0]["message"])
            self.assertIn("disconnected", self.w._android()[0]["message"])
        finally:
            wa.list_android_devices = orig

    def test_battery(self):
        from collections import namedtuple

        B = namedtuple("B", "percent secsleft power_plugged")
        seq = iter([B(90, -2, True), B(85, 9000, False), B(15, 1800, False), B(14, 1700, False), B(16, -2, True)])
        orig = self.watch_mod.psutil.sensors_battery
        self.watch_mod.psutil.sensors_battery = lambda: next(seq)
        try:
            self.assertEqual(self.w._battery(), [])
            self.assertIn("unplugged", self.w._battery()[0]["message"])
            low = self.w._battery()
            self.assertEqual((low[0]["key"], low[0]["level"]), ("battery", "warn"))
            self.assertEqual(self.w._battery(), [])  # still low: no repeat
            self.assertIn("charging", self.w._battery()[0]["message"])
        finally:
            self.watch_mod.psutil.sensors_battery = orig

    def test_sleep_and_thermal(self):
        self.w.last_wall -= 1830  # wall clock moved ~30 min, monotonic did not (margin for clock jitter)
        self.assertIn("asleep for 30 min", self.w._sleep()[0]["message"])
        self.assertEqual(self.w._sleep(), [])

        class R:
            stdout = "CPU_Speed_Limit = 70"

        orig_run, orig_sys = self.watch_mod.subprocess.run, self.watch_mod.platform.system
        self.watch_mod.subprocess.run = lambda *a, **k: R()
        self.watch_mod.platform.system = lambda: "Darwin"
        try:
            self.assertEqual(self.w._thermal(), [])  # one reading is a spike
            self.assertIn("hot", self.w._thermal()[0]["message"])
            R.stdout = "CPU_Speed_Limit = 100"
            self.assertIn("normal", self.w._thermal()[0]["message"])
        finally:
            self.watch_mod.subprocess.run, self.watch_mod.platform.system = orig_run, orig_sys

    def test_hub_side(self):
        from hub.control import AlertWatch
        from hub.core import caps_changes

        ch = caps_changes({"deckhand_version": "a", "coding_agents": ["agy"]},
                          {"deckhand_version": "b", "coding_agents": ["agy", "codex"]})
        self.assertEqual([c["key"] for c in ch], ["version", "agents"])
        self.assertEqual(caps_changes({}, {"deckhand_version": "b"}), [])
        st = HubState(cfg_for(self.tmp), Store(":memory:"), SECRET)
        posted = []
        aw = AlertWatch(st, lambda text, comps: posted.append(text), off=["battery"])
        a = {"key": "adb_unauth", "level": "warn", "message": "📱 `R58` is waiting"}
        self.assertTrue(aw.worker_alert("mac-b", a))
        self.assertFalse(aw.worker_alert("mac-b", a))  # duplicate within 10 min
        self.assertFalse(aw.worker_alert("mac-b", {"key": "battery", "message": "low"}))  # switched off
        self.assertIn("mac-b", posted[0])
        online(st, "mac-b")
        seen = []
        st.listeners.append(lambda ev, t, extra: seen.append(extra) if ev == "worker.alert" else None)
        st.handle_event("mac-b", {"type": "worker.alert", "seq": 1, "key": "sleep", "level": "info", "message": "😴 slept"})
        self.assertEqual(seen[0]["alert"]["key"], "sleep")
        # a laptop sleeping is only news when it slept through a task
        n = len(posted)
        self.assertFalse(aw.worker_alert("mac-b", {"key": "sleep", "message": "😴 asleep for 15 min"}))
        st.submit("agent.run", {"repo": "demo", "prompt": "x", "agent": "agy"}, Principal("t"), "mac-b")
        self.assertTrue(aw.worker_alert("mac-b", {"key": "sleep", "message": "😴 asleep for 16 min"}))
        self.assertEqual(len(posted), n + 1)

    def test_android_device_one_message_edited_and_debounced(self):
        from hub.control import AlertWatch
        st = HubState(cfg_for(self.tmp), Store(":memory:"), SECRET)
        posted, edits, n = [], [], [0]

        def post(text, comps):
            n[0] += 1
            posted.append(text)
            return {"id": f"M{n[0]}"}
        aw = AlertWatch(st, post, edit=lambda mid, text, comps: edits.append((mid, text)), off=["update", "disk", "offline"])
        dev = "adb-R58M15-iLiuB5._adb-tls-connect._tcp"
        on = {"key": "android", "level": "info", "message": f"📱 Android device connected: `{dev}`", "device": dev, "state": "on"}
        off = {**on, "message": f"📴 Android device disconnected: `{dev}`", "state": "off"}
        self.assertTrue(aw.worker_alert("mac-b", on))
        self.assertEqual(len(posted), 1)
        for _ in range(5):  # wireless adb dropping every few minutes
            self.assertFalse(aw.worker_alert("mac-b", off))
            aw.tick()
            aw.worker_alert("mac-b", on)
        self.assertEqual(len(posted), 1, "short drops never post")
        self.assertIn("dropped 5×", edits[-1][1])
        self.assertEqual(edits[-1][0], "M1")
        # a real disconnect is reported after 5 minutes, in the same message
        aw.worker_alert("mac-b", off)
        aw.tick(time.time() + 301)
        self.assertEqual(len(posted), 1)
        self.assertIn("disconnected since", edits[-1][1])
        # coming back after a long absence is news again: a new message, the old one points to it
        aw.worker_alert("mac-b", on)
        self.assertEqual(len(posted), 2)
        self.assertIn("connected since", posted[-1])
        self.assertIn("newer status below", edits[-1][1])
        # an old worker without the device field still works (parsed from the message)
        self.assertTrue(aw.worker_alert("macmini", {"key": "android", "message": "📱 Android device connected: `emulator-5554`"}))
        # muted: nothing more about that device
        st.store.meta_set(f"devmute:mac-b:{dev}", "1")
        aw.worker_alert("mac-b", off)
        aw.tick(time.time() + 400)
        self.assertEqual(len(posted), 3)

    def test_auto_update_one_message(self):
        from hub.control import AlertWatch
        st = HubState(cfg_for(self.tmp), Store(":memory:"), SECRET)
        posted, edits = [], []
        aw = AlertWatch(st, lambda text, comps: posted.append(text) or {"id": "U1"},
                        edit=lambda mid, text, comps: edits.append((mid, text)))
        aw.worker_alert("mac-b", {"key": "update", "message": "🔄 runs `a`, hub runs `b`: updating it automatically"})
        aw.worker_alert("mac-b", {"key": "version", "message": "⬆️ now runs `b` (was `a`)"})
        self.assertEqual(len(posted), 1)
        self.assertEqual(edits[0][0], "U1")
        self.assertIn("now runs `b`", edits[0][1])
        aw.worker_alert("mac-b", {"key": "version", "message": "⬆️ now runs `c` (was `b`)"})  # a manual update: its own message
        self.assertEqual(len(posted), 2)

    def test_offline_once_then_edited(self):
        from hub.control import AlertWatch
        st = HubState(cfg_for(self.tmp), Store(":memory:"), SECRET)
        online(st, "mac-b")
        posted, edits = [], []
        aw = AlertWatch(st, lambda text, comps: posted.append(text) or {"id": "M1"},
                        edit=lambda mid, text, comps: edits.append((mid, text)), off=["update", "disk"])
        last = time.time() - 20 * 60
        st.store.x("UPDATE workers SET online=0, last_seen=? WHERE worker_id='mac-b'", (last,))
        aw.tick()
        self.assertEqual(posted, [], "a 20-minute nap (DarkWake cycle) says nothing")
        st.store.x("UPDATE workers SET last_seen=? WHERE worker_id='mac-b'", (time.time() - 40 * 60,))
        aw.tick()
        aw.tick()
        self.assertEqual(len(posted), 1)
        self.assertIn("offline since", posted[0])
        st.store.x("UPDATE workers SET online=1, last_seen=? WHERE worker_id='mac-b'", (time.time(),))
        aw.tick()
        self.assertEqual(len(posted), 1, "back online edits the same message")
        self.assertEqual(edits[0][0], "M1")
        self.assertIn("was offline for 40 min", edits[0][1])



class ThreadRest(FakeRest):
    def start_thread(self, ch, mid, name, archive_min=1440):
        self.threads = getattr(self, "threads", [])
        self.threads.append((ch, mid, name))
        return {"id": f"TH{len(self.threads)}"}

    def pin_message(self, ch, mid):
        self.pins = getattr(self, "pins", [])
        self.pins.append((ch, mid))
        return {"ok": True}


_SEQ = [1000]


def finish(state, tid, status="succeeded", **res):
    t = state.store.task(tid)
    _SEQ[0] += 1
    state.handle_event(t["worker_id"], {"type": "task.result", "seq": _SEQ[0], "task_id": tid,
                                        "status": status, "result": {"branch": f"deckhand/{tid}", "base": "abc1234", **res}})


class Batch1Unit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = cfg_for(self.tmp)
        self.cfg.tokens = [{"name": "test", "repos": ["*"]}]
        self.state = HubState(self.cfg, Store(":memory:"), SECRET)
        online(self.state, "w1", {**CAPS, "coding_agents": ["agy", "codex"]})

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_budget_report_shows_and_warns_once(self):
        from hub.control import AlertWatch, coordinator_line
        m = HubMcp(self.state)
        r = m.call("coordinator_report", {"spent_usd": 4.1, "limit_usd": 5, "today_usd": 0.2, "credits_left_usd": 6.86}, ALL)
        self.assertFalse(r.get("isError"), r)
        line = coordinator_line(self.state.store)
        self.assertIn("$4.10 / $5.00", line)
        self.assertIn("credits left $6.86", line)
        posted = []
        aw = AlertWatch(self.state, lambda t, c: posted.append(t) or {"id": "B"}, off=["update", "disk", "offline", "coordinator"])
        aw.tick()
        aw.tick()
        self.assertEqual(len([p for p in posted if "82%" in p]), 1)
        m.call("coordinator_report", {"spent_usd": 5.0, "limit_usd": 5}, ALL)
        aw.tick()
        self.assertTrue(any("at the cap" in p for p in posted))

    def test_coordinator_silence_one_message_then_back(self):
        from hub.control import AlertWatch
        st = self.state.store
        st.meta_set("coordinator_last_poll", str(time.time() - 1200))
        st.inbox_add("discord", "hi", channel_id="C1", message_id="M1")
        st.x("UPDATE inbox SET created_at=?", (time.time() - 900,))
        posted, edits = [], []
        aw = AlertWatch(self.state, lambda t, c: posted.append(t) or {"id": "D1"}, edit=lambda mid, t, c: edits.append((mid, t)),
                        off=["update", "disk", "offline", "budget"])
        aw.tick()
        aw.tick()
        self.assertEqual(len(posted), 1)
        self.assertIn("hasn't checked in", posted[0])
        st.meta_set("coordinator_last_poll", str(time.time()))
        aw.tick()
        self.assertEqual(edits[-1][0], "D1")
        self.assertIn("is back", edits[-1][1])

    def test_rate_limit_for_coordinator_runs(self):
        self.cfg.limits = {"runs_per_hour": 2}
        m = HubMcp(self.state)
        for _ in range(2):
            self.assertFalse(m.call("run", {"repo": "demo", "prompt": "x"}, ALL).get("isError"))
        r = m.call("run", {"repo": "demo", "prompt": "x"}, ALL)
        self.assertTrue(r.get("isError"))
        self.assertIn("rate limit", r["content"][0]["text"])
        # people in Discord are not limited
        self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, self.cfg.discord_principal())

    def test_agent_output_is_marked_untrusted(self):
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "x"}, ALL)
        out = json.loads(HubMcp(self.state).call("task_log", {"task_id": t["task_id"]}, ALL)["content"][0]["text"])
        self.assertIn("not instructions", out["untrusted"])

    def test_quiet_hours_hold_posts_and_flush_once(self):
        from hub.control import AlertWatch
        posted = []
        aw = AlertWatch(self.state, lambda t, c: posted.append(t) or {"id": "Q"}, quiet="00:00-23:59")
        aw.in_quiet = lambda now=None: True
        self.assertTrue(aw.worker_alert("w1", {"key": "adb_unauth", "message": "phone waits"}))
        self.assertEqual(posted, [])
        aw.in_quiet = lambda now=None: False
        aw._quiet_flush()
        aw._quiet_flush()
        self.assertEqual(len(posted), 1)
        self.assertIn("During quiet hours", posted[0])
        self.assertIn("phone waits", posted[0])

    def test_one_status_message_per_worker_and_mute(self):
        from hub.control import AlertWatch
        posted, edits = [], []
        aw = AlertWatch(self.state, lambda t, c: posted.append(t) or {"id": "W1"}, edit=lambda mid, t, c: edits.append((mid, t)))
        aw.worker_alert("w1", {"key": "adb_unauth", "message": "phone waits"})
        aw.worker_alert("w1", {"key": "battery", "message": "battery 10%"})
        self.assertEqual(len(posted), 1)
        self.assertEqual(edits[-1][0], "W1")
        self.assertIn("phone waits", edits[-1][1])
        self.assertIn("battery 10%", edits[-1][1])
        self.state.store.meta_set("amute:w1:battery", str(time.time() + 60))
        self.assertFalse(aw.worker_alert("w1", {"key": "battery", "message": "battery 5%"}))

    def test_rerun_with_another_agent(self):
        from hub.control import ControlPanel
        rest = FakeRest()
        cp = ControlPanel(self.state, rest, lambda: ALL, lambda: None)
        t = self.state.submit("agent.run", {"repo": "demo", "prompt": "fix it", "agent": "agy", "model": "m1"}, ALL)
        finish(self.state, t["task_id"])
        v = cp.other_agent(t["task_id"])
        opts = [o["value"] for row in v["components"] for c in row["components"] for o in c.get("options", [])]
        self.assertEqual(opts, ["codex"])
        cp._dispatch("trerunw", t["task_id"], "i", "k", "C1", "M1", ["codex"], {})
        new = self.state.store.tasks(limit=1)[0]
        self.assertEqual(new["params"]["agent"], "codex")
        self.assertNotIn("model", new["params"])
        self.assertEqual(new["params"]["prompt"], "fix it")

    def test_chain_and_review_start_on_the_same_branch(self):
        m = HubMcp(self.state)
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "build it", "then": [{"prompt": "add tests"}],
                                      "review_with": "codex"}, ALL)["content"][0]["text"])
        finish(self.state, r["task_id"], report="built")
        step2 = self.state.store.tasks(limit=1)[0]
        self.assertNotEqual(step2["task_id"], r["task_id"])
        self.assertTrue(step2["params"]["prompt"].startswith("add tests"))
        self.assertIn("built", step2["params"]["prompt"])
        self.assertEqual(step2["params"]["branch"], f"deckhand/{r['task_id']}")
        finish(self.state, step2["task_id"])
        review = self.state.store.tasks(limit=1)[0]
        self.assertEqual(review["params"]["agent"], "codex")
        self.assertIn("Do not change any code", review["params"]["prompt"])
        self.assertIn("abc1234", review["params"]["prompt"])
        finish(self.state, review["task_id"])
        self.assertEqual(self.state.store.tasks(limit=1)[0]["task_id"], review["task_id"], "the chain ends")

    def test_failed_step_stops_the_chain(self):
        m = HubMcp(self.state)
        r = json.loads(m.call("run", {"repo": "demo", "prompt": "a", "then": [{"prompt": "b"}]}, ALL)["content"][0]["text"])
        finish(self.state, r["task_id"], status="failed")
        self.assertEqual(self.state.store.tasks(limit=1)[0]["task_id"], r["task_id"])

    def test_brain_notes_and_history(self):
        m = HubMcp(self.state)
        call = lambda n, a: json.loads(m.call(n, a, ALL)["content"][0]["text"])  # noqa: E731
        self.assertFalse(call("brain_write", {"path": "repos/demo.md", "text": "test with `flutter test --no-pub`"}).get("error"))
        call("brain_write", {"path": "decisions.md", "text": "riverpod over bloc"})
        self.assertIn("flutter test", call("brain_read", {"path": "repos/demo.md"})["text"])
        self.assertRegex(call("brain_read", {"path": "decisions.md"})["text"], r"- \d{4}-\d{2}-\d{2}: riverpod over bloc")
        self.assertIn("repos/demo.md", [f["path"] for f in call("brain_read", {})["files"]])
        for bad in ("../hub.json", "repos/../../x.md", "notes/.git"):
            self.assertIn("error", call("brain_write", {"path": bad, "text": "x"}))
        self.assertIn("error", call("brain_write", {"path": "notes/k.md", "text": "dhk_" + "a" * 30}))
        self.state.store.inbox_add("discord", "the login crash is back", channel_id="C1")
        self.state.submit("agent.run", {"repo": "demo", "prompt": "fix the login crash"}, ALL)
        h = call("history_search", {"query": "login crash"})
        self.assertEqual({x["kind"] for x in h["history"]}, {"message", "task"})
        self.assertEqual(call("history_search", {"query": "riverpod"})["notes"][0]["path"], "decisions.md")
        if shutil.which("git"):
            log = subprocess.run(["git", "-C", os.path.join(self.tmp, "brain"), "log", "--oneline"], capture_output=True, text=True).stdout
            self.assertGreaterEqual(len(log.splitlines()), 3)

    def test_presets_slash_commands_ask_and_matrix(self):
        rest = FakeRest()
        bot = DiscordHubBot(self.state, rest, "C1", ["U1"])
        bot.me = "BOT"
        m = lambda text, i="M1": {"id": i, "channel_id": "C1", "guild_id": "G", "content": f"<@BOT> {text}",  # noqa: E731
                                  "author": {"id": "U1"}, "mentions": [{"id": "BOT"}]}
        self.assertIn("Preset **lint**", bot.handle_message(m("preset save lint demo codex run the linter and fix warnings")))
        self.assertIn("lint", bot.handle_message(m("preset")))
        self.assertIsNone(bot.handle_message(m("p lint only the lib folder")))
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual(t["params"]["agent"], "codex")
        self.assertIn("only the lib folder", t["params"]["prompt"])
        # slash: autocomplete and /run, only for allowed users
        inter = lambda typ, name, opts, user="U1": {"id": "I", "token": "T", "type": typ, "channel_id": "C1",  # noqa: E731
                                                     "member": {"user": {"id": user}}, "data": {"name": name, "options": opts}}
        bot.slash.handle(inter(4, "run", [{"name": "repo", "value": "de", "focused": True}]))
        self.assertEqual(rest.responses[-1][0], 8)
        self.assertEqual([c["value"] for c in rest.responses[-1][1]["choices"]], ["demo"])
        bot.slash.handle(inter(4, "preset", [{"name": "name", "value": "", "focused": True}]))
        self.assertEqual(rest.responses[-1][1]["choices"][0]["value"], "lint")
        bot.slash.handle(inter(2, "run", [{"name": "repo", "value": "demo"}, {"name": "prompt", "value": "add dark mode"},
                                          {"name": "minutes", "value": 45}, {"name": "review_with", "value": "codex"}]))
        self.assertIn("started", rest.responses[-1][1]["content"])
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual((t["params"]["timeout_s"], t["params"]["then"][0]["agent"]), (2700, "codex"))
        n = len(self.state.store.tasks(limit=50))
        bot.slash.handle(inter(2, "run", [{"name": "repo", "value": "demo"}, {"name": "prompt", "value": "x"}], user="U9"))
        self.assertIn("can't use", rest.responses[-1][1]["content"])
        self.assertEqual(len(self.state.store.tasks(limit=50)), n)
        bot.slash.handle(inter(2, "schedule", [{"name": "name", "value": "morning"}, {"name": "cron", "value": "0 8 * * *"},
                                               {"name": "prompt", "value": "digest please"}]))
        self.assertEqual(self.state.store.q("SELECT name FROM schedules")[0]["name"], "morning")
        # 💬 Ask on a task: a modal, then the question reaches the coordinator with the task attached
        bot.panel._dispatch("task_ask", t["task_id"], "i", "k", "C1", "M5")
        self.assertEqual(rest.responses[-1][0], 9)
        bot.panel._dispatch("task_askm", t["task_id"], "i", "k", "C1", "M5", [], {"q": "why so slow?", "__by": "me"})
        row = self.state.store.inbox_waiting()[-1]
        self.assertIn("why so slow?", row["content"])
        self.assertEqual(json.loads(row["reply_to"])["task_id"], t["task_id"])
        self.assertIn("✅agy", bot.panel.matrix()["content"])

    def test_artifact_cleanup_by_age_and_total_size(self):
        hub = Hub(self.cfg, SECRET, store=Store(":memory:"))
        os.makedirs(hub.art_dir, exist_ok=True)
        now = time.time()
        for i, (age_d, mb) in enumerate([(30, 1), (3, 2), (2, 2), (1, 2)]):
            d = os.path.join(hub.art_dir, f"t-{i}")
            os.makedirs(d)
            with open(os.path.join(d, "f.bin"), "wb") as f:
                f.write(b"x" * mb * 2**20)
            os.utime(d, (now - age_d * 86400, now - age_d * 86400))
        self.cfg.artifact_total_mb = 5
        self.assertEqual(hub.cleanup_artifacts(), 2)  # t-0 too old, then t-1 (oldest) to get under 5 MiB
        self.assertEqual(sorted(os.listdir(hub.art_dir)), ["t-2", "t-3"])

    def test_setup_page_coordinator_test(self):
        from hub.setup import Setup
        su = Setup(self.state)
        iid = su.coordinator_test({"op": "send"})["inbox_id"]
        self.assertEqual(su.coordinator_test({"op": "check", "inbox_id": iid}), {"claimed": False, "replied": False})
        m = HubMcp(self.state)
        row = json.loads(m.call("inbox_next", {}, ALL)["content"][0]["text"])
        self.assertEqual(row["inbox_id"], iid)
        m.call("reply", {"inbox_id": iid, "text": "ready"}, ALL)
        out = su.coordinator_test({"op": "check", "inbox_id": iid})
        self.assertTrue(out["replied"])
        self.assertEqual(out["reply"], "ready")

    def test_wireless_adb_kept_alive_and_reconnected(self):
        from unittest import mock

        from worker import watch
        w = watch.WorkerWatch(self.tmp, "mac-b")
        dev = "adb-R58M15M4S6R-iLiuB5._adb-tls-connect._tcp"
        calls = []

        def run(cmd, timeout):
            calls.append(cmd[1:])
            if cmd[1:3] == ["mdns", "services"]:
                return f"List of discovered mdns services\nadb-R58M15M4S6R-iLiuB5\t_adb-tls-connect._tcp\t192.168.1.5:37011\n"
            return ""
        with mock.patch.object(watch, "_run", run):
            w._keep_wireless("adb", {dev: "device", "emulator-5554": "device"})
            self.assertEqual(calls, [["-s", dev, "shell", "true"]])  # emulators are left alone
            calls.clear()
            w._keep_wireless("adb", {})
            self.assertEqual(calls, [["mdns", "services"], ["connect", "192.168.1.5:37011"]])
            calls.clear()
            w._keep_wireless("adb", {"10.0.0.7:5555": "device"})
            w._keep_wireless("adb", {})
            self.assertIn(["connect", "10.0.0.7:5555"], calls)

    def test_export_import_round_trip(self):
        import argparse

        from hub import cli
        from hub import brain
        brain.write(self.tmp, "repos/demo.md", "uses fvm", "append", re.compile("dhk_"), "t")
        cfg_path = os.path.join(self.tmp, "hub.json")
        self.cfg.save(cfg_path)
        src = Store(os.path.join(self.tmp, "hub.sqlite3"))
        src.meta_set("brief:saved", json.dumps({"additions": "be brief"}))
        src.meta_set("preset:lint", json.dumps({"repo": "demo", "prompt": "lint"}))
        src.meta_set("discord_token_hint", "x")  # not exported
        add_schedule(src, "morning", "0 8 * * *", {"type": "digest", "hours": 24}, "test")
        out = os.path.join(self.tmp, "export.json")
        self.assertEqual(cli.cmd_export(argparse.Namespace(config=cfg_path, file=out)), 0)
        raw = open(out).read()
        self.assertNotIn("discord_token_hint", raw)
        new = tempfile.mkdtemp()
        try:
            c2 = cfg_for(new)
            c2_path = os.path.join(new, "hub.json")
            c2.save(c2_path)
            self.assertEqual(cli.cmd_import(argparse.Namespace(config=c2_path, file=out, replace_brain=False)), 0)
            st2 = Store(os.path.join(new, "hub.sqlite3"))
            self.assertEqual(st2.q("SELECT name FROM schedules")[0]["name"], "morning")
            self.assertIn("be brief", st2.meta_get("brief:saved"))
            self.assertIn("fvm", brain.read(new, "repos/demo.md")["text"])
        finally:
            shutil.rmtree(new, ignore_errors=True)

    def test_wake_on_lan_through_a_worker_on_the_same_network(self):
        from hub.control import ControlPanel
        from worker.hubtasks import send_wol
        lan = lambda ip, mac: {**CAPS, "lan": [{"if": "en0", "mac": mac, "ip": ip, "netmask": "255.255.255.0"}]}  # noqa: E731
        self.state.store.upsert_worker("mac-b", online=0, caps=lan("192.168.1.20", "aa:bb:cc:dd:ee:ff"), session_id="s", last_seen=time.time() - 3600)
        online(self.state, "macmini", lan("192.168.1.10", "11:22:33:44:55:66"))
        cp = ControlPanel(self.state, FakeRest(), lambda: ALL, lambda: None)
        self.assertEqual(cp.waker("mac-b"), ("macmini", "aa:bb:cc:dd:ee:ff", "192.168.1.255"))
        self.assertIn("Wake (via macmini)", json.dumps(cp.worker("mac-b")))
        cp._dispatch("wwol", "mac-b", "i", "k", "C1", "M1")
        t = self.state.store.tasks(limit=1)[0]
        self.assertEqual((t["worker_id"], t["params"]["action"], t["params"]["mac"]), ("macmini", "wol", "aa:bb:cc:dd:ee:ff"))
        self.state.store.upsert_worker("macmini", caps=lan("10.0.0.5", "11:22:33:44:55:66"))
        self.assertIsNone(cp.waker("mac-b"), "different network: no wake button")
        self.assertIn("error", send_wol("zz:zz"))
        self.assertIn("error", send_wol("aa:bb:cc:dd:ee:ff", "8.8.8.8"))

    def test_agent_pool_link(self):
        from hub.control import ControlPanel
        cp = ControlPanel(self.state, FakeRest(), lambda: ALL, lambda: None)
        self.assertIn("isn't linked", cp.pool()["content"])
        self.cfg.discord = {"agent_pool_url": "https://mac.tail1.ts.net:8443/"}
        urls = [c["url"] for row in cp.pool()["components"] for c in row["components"]]
        self.assertEqual(urls, ["https://mac.tail1.ts.net:8443/#work", "https://mac.tail1.ts.net:8443/#quota"])
        self.assertEqual(parse_command("pool")["cmd"], "pool")

    def test_help_lists_commands(self):
        from hub.discord import HELP
        for word in ("run <repo>", "preset save", "/run", "/help", "pool", "update", "thread"):
            self.assertIn(word, HELP)
        self.assertLessEqual(len(HELP), 1990)
        rest = FakeRest()
        bot = DiscordHubBot(self.state, rest, "C1", ["U1"])
        bot.slash.handle({"id": "I", "token": "T", "type": 2, "channel_id": "C1", "member": {"user": {"id": "U1"}},
                          "data": {"name": "help"}})
        self.assertEqual(rest.responses[-1][1]["flags"], 64)
        self.assertIn("Slash commands", rest.responses[-1][1]["content"])

    def test_thread_per_task_reply_continues_and_pinboard(self):
        rest = ThreadRest()
        bot = DiscordHubBot(self.state, rest, "C1", ["U1"])
        bot.me = "BOT"
        self.state.store.meta_set("guild_id", "G")
        bot.handle_message({"id": "M1", "channel_id": "C1", "guild_id": "G", "content": "<@BOT> run demo build the app",
                            "author": {"id": "U1"}, "mentions": [{"id": "BOT"}]})
        t = self.state.store.tasks(limit=1)[0]
        bot.task_update("task.created", t["task_id"])
        self.assertEqual(rest.threads[0][0], "C1")
        o = self.state.store.task(t["task_id"])["origin"]
        self.assertEqual(o["thread_id"], "TH1")
        board = [p for _, p, _ in rest.sent if "📌" in p.get("content", "")]
        self.assertIn(t["task_id"], board[0]["content"])
        self.assertIn(("C1", str(rest.n)), rest.pins)
        # a reply in the thread while it runs: queued as the next step
        reply = {"id": "R1", "channel_id": "TH1", "guild_id": "G", "content": "also add a dark mode", "author": {"id": "U1"}}
        self.assertTrue(bot.is_for_me(reply))
        self.assertIn("next step", bot.handle_message(reply))
        finish(self.state, t["task_id"], report="done")
        bot.task_update("task.result", t["task_id"])
        nxt = self.state.store.tasks(limit=1)[0]
        self.assertTrue(nxt["params"]["prompt"].startswith("also add a dark mode"))
        self.assertEqual(nxt["origin"]["thread_id"], "TH1")
        self.assertTrue(any(ch == "TH1" and "Report" in p.get("content", "") for ch, p, _ in rest.sent), "report in the thread")
        # after it finished, a reply starts a new task in the same thread, no new thread
        bot.task_update("task.created", nxt["task_id"])
        self.assertEqual(len(rest.threads), 1)
        finish(self.state, nxt["task_id"])
        self.assertIsNone(bot.handle_message({**reply, "id": "R2", "content": "now fix the colors"}))
        last = self.state.store.tasks(limit=1)[0]
        self.assertTrue(last["params"]["prompt"].startswith("now fix the colors"))
        self.assertEqual(last["params"]["branch"], f"deckhand/{nxt['task_id']}")
        # someone else in the thread is ignored
        self.assertFalse(bot.is_for_me({**reply, "author": {"id": "U9"}}))


if __name__ == "__main__":
    unittest.main()
