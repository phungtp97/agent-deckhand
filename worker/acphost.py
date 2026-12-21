"""Drive a coding agent over ACP (Agent Client Protocol) and hand its permission requests to deckhand.

    python acphost.py --cmd '["agy", "acp", "--sandbox"]' --cwd REPO --mode auto \
        --prompt-file P --perm-base LOGS/<task>

Runs inside the task's tmux session, so it outlives worker restarts. It prints one readable line
per step (that output is tee'd to the task log). When the agent asks for permission it writes
`<perm-base>.perm.json` and waits for `<perm-base>.perm.answer.json` (written by the worker when
someone answers in Discord); after the time limit it denies. The outcome goes to
`<perm-base>.perm.result.json` for the worker to report. Exit code: 0 when the turn ended
normally, 1 otherwise.

Stdlib only and runnable as a plain script.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from typing import Any

# deckhand mode → ACP mode id, per agent (unknown ids fall back to the agent's default)
MODE_IDS = {
    "agy": {"auto": "auto", "edits": "accept-edits", "ask": "default"},
    "claude": {"auto": "acceptEdits", "edits": "acceptEdits", "ask": "default"},
    "codex": {"auto": "auto", "edits": "read-only", "ask": "read-only"},
}


def _short(v: Any, n: int = 200) -> str:
    s = " ".join(str(v).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _write_json(path: str, obj: dict[str, Any]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def _read_json(path: str) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _rm(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def describe(tool_call: dict[str, Any]) -> tuple[str, str]:
    """(title, detail) for a permission request's tool call."""
    raw = tool_call.get("rawInput") or tool_call.get("args") or {}
    title = str(tool_call.get("title") or tool_call.get("name") or tool_call.get("kind") or "tool")
    bits = []
    if isinstance(raw, dict):
        if raw.get("BypassSandbox"):
            bits.append("runs OUTSIDE the sandbox (network, files outside the repo)")
        for k in ("toolSummary", "description", "explanation"):
            if raw.get(k):
                bits.append(str(raw[k]))
                break
        for k in ("CommandLine", "command", "TargetFile", "file_path", "path", "Url", "url"):
            if raw.get(k) and str(raw[k]) not in title:
                bits.append(f"{k}: {raw[k]}")
                break
    return _short(title, 300), _short(" · ".join(bits), 600)


class Host:
    def __init__(self, a: argparse.Namespace):
        self.a = a
        self.agent = os.path.basename(json.loads(a.cmd)[0])
        self.proc = subprocess.Popen(json.loads(a.cmd), cwd=a.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=sys.stderr, text=True, bufsize=1)
        self.lock = threading.Lock()
        self.next_id = 0
        self.results: dict[Any, dict[str, Any]] = {}
        self.cv = threading.Condition()
        self.sid = ""
        self.text = ""          # agent message being streamed
        self.final = []         # every agent message of the turn, for the final answer
        self.seen_tools: set[str] = set()
        self.perm_seq = 0
        self.perm_lock = threading.Lock()  # one question at a time
        self.closed = False

    # ---- output ---------------------------------------------------------------------------
    def say(self, s: str) -> None:
        print(s, flush=True)

    def flush_text(self) -> None:
        t = self.text.strip()
        if t:
            self.say(f"💬 {_short(t, 400)}")
            self.final.append(t)
        self.text = ""

    # ---- JSON-RPC ---------------------------------------------------------------------------
    def send(self, obj: dict[str, Any]) -> None:
        with self.lock:
            self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", **obj}) + "\n")
            self.proc.stdin.flush()

    def call(self, method: str, params: dict[str, Any], timeout: float | None = 120) -> dict[str, Any]:
        with self.cv:
            self.next_id += 1
            rid = self.next_id
        self.send({"id": rid, "method": method, "params": params})
        end = None if timeout is None else time.time() + timeout
        with self.cv:
            while rid not in self.results:
                if self.closed:
                    raise RuntimeError(f"agent exited during {method}")
                left = None if end is None else end - time.time()
                if left is not None and left <= 0:
                    raise TimeoutError(f"{method} timed out")
                self.cv.wait(left if left is not None else 1.0)
            msg = self.results.pop(rid)
        if "error" in msg:
            raise RuntimeError(f"{method}: {_short(msg['error'], 300)}")
        return msg.get("result") or {}

    def reader(self) -> None:
        for line in self.proc.stdout:
            try:
                m = json.loads(line)
            except ValueError:
                if line.strip():
                    self.say(line.rstrip())
                continue
            if "method" in m and "id" in m:
                threading.Thread(target=self.on_request, args=(m,), daemon=True).start()
            elif "method" in m:
                try:
                    self.on_notification(m)
                except Exception as e:  # never lose the stream over one odd update
                    self.say(f"(deckhand acp host: {e!r})")
            else:
                with self.cv:
                    self.results[m.get("id")] = m
                    self.cv.notify_all()
        with self.cv:
            self.closed = True
            self.cv.notify_all()

    # ---- agent → us ---------------------------------------------------------------------------
    def on_notification(self, m: dict[str, Any]) -> None:
        if m.get("method") != "session/update":
            return
        u = (m.get("params") or {}).get("update") or {}
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            c = u.get("content") or {}
            if c.get("type") == "text":
                self.text += str(c.get("text") or "")
        elif kind == "tool_call":
            self.flush_text()
            tid = str(u.get("toolCallId") or "")
            if tid not in self.seen_tools:
                self.seen_tools.add(tid)
                raw = u.get("rawInput") or u.get("args") or {}
                tag = " (outside sandbox)" if isinstance(raw, dict) and raw.get("BypassSandbox") else ""
                self.say(f"🔧 {_short(u.get('title') or u.get('name') or u.get('kind') or 'tool', 200)}{tag}")
        elif kind == "tool_call_update" and u.get("status") == "failed":
            self.say(f"⚠️ failed: {_short(u.get('title') or u.get('name') or 'tool', 200)}")
        elif kind == "plan":
            steps = [e.get("content") for e in u.get("entries") or [] if e.get("content")]
            if steps:
                self.flush_text()
                self.say("📋 plan: " + " → ".join(_short(s, 60) for s in steps[:8]))

    def on_request(self, m: dict[str, Any]) -> None:
        if m.get("method") != "session/request_permission":
            self.send({"id": m["id"], "error": {"code": -32601, "message": f"{m.get('method')} is not supported by this client"}})
            return
        p = m.get("params") or {}
        opts = [o for o in p.get("options") or [] if o.get("optionId")]
        with self.perm_lock:
            outcome = self.ask(p.get("toolCall") or {}, opts)
        self.send({"id": m["id"], "result": {"outcome": outcome}})

    def ask(self, tool_call: dict[str, Any], opts: list[dict[str, Any]]) -> dict[str, Any]:
        self.flush_text()
        self.perm_seq += 1
        rid = self.perm_seq
        title, detail = describe(tool_call)
        base = self.a.perm_base
        req_path, ans_path, res_path = f"{base}.perm.json", f"{base}.perm.answer.json", f"{base}.perm.result.json"
        _rm(ans_path)
        _write_json(req_path, {"request_id": rid, "title": title, "detail": detail, "kind": tool_call.get("kind") or "",
                               "options": [{"id": o["optionId"], "name": o.get("name") or o["optionId"], "kind": o.get("kind") or ""}
                                           for o in opts][:5],
                               "at": time.time(), "timeout_s": self.a.perm_timeout})
        self.say(f"🔐 waiting for approval in Discord: {title}" + (f" — {detail}" if detail else ""))
        end = time.time() + self.a.perm_timeout
        chosen, by = None, ""
        while time.time() < end and not self.closed:
            ans = _read_json(ans_path)
            if ans and ans.get("request_id") == rid:
                chosen = next((o for o in opts if o["optionId"] == ans.get("option_id")), None)
                by = str(ans.get("by") or "")
                break
            time.sleep(1.0)
        _rm(ans_path)
        if chosen is None:
            reject = next((o for o in opts if str(o.get("kind", "")).startswith("reject")), None)
            outcome = {"outcome": "selected", "optionId": reject["optionId"]} if reject else {"outcome": "cancelled"}
            result = "timeout"
            self.say(f"⏰ no answer in {int(self.a.perm_timeout // 60)} min: denied {title}")
        else:
            outcome = {"outcome": "selected", "optionId": chosen["optionId"]}
            result = "allowed" if str(chosen.get("kind", "")).startswith("allow") else "denied"
            self.say(f"{'✅' if result == 'allowed' else '⛔'} {chosen.get('name') or chosen['optionId']}"
                     + (f" by {by}" if by else "") + f": {title}")
        _write_json(res_path, {"request_id": rid, "outcome": result, "option": (chosen or {}).get("name", ""), "by": by})
        _rm(req_path)
        return outcome

    # ---- the run ------------------------------------------------------------------------------
    def run(self) -> int:
        threading.Thread(target=self.reader, daemon=True).start()
        self.call("initialize", {"protocolVersion": 1,
                                 "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}})
        params: dict[str, Any] = {"cwd": self.a.cwd, "mcpServers": []}
        if self.a.add_dir:
            params["additionalDirectories"] = self.a.add_dir
        res = self.call("session/new", params)
        self.sid = res["sessionId"]
        modes = [m.get("id") for m in ((res.get("modes") or {}).get("availableModes") or [])]
        want = MODE_IDS.get(self.agent, {}).get(self.a.mode, self.a.mode)
        if want in modes:
            self.call("session/set_mode", {"sessionId": self.sid, "modeId": want})
        if self.a.model:
            try:
                self.call("session/set_config_option", {"sessionId": self.sid, "configId": "model", "value": self.a.model})
            except Exception as e:
                self.say(f"⚠️ model {self.a.model} not set: {e}")
        self.say(f"🧭 {self.agent} over ACP · mode {want if want in modes else 'default'} · approvals go to Discord")
        with open(self.a.prompt_file, encoding="utf-8") as f:
            prompt = f.read()
        out = self.call("session/prompt", {"sessionId": self.sid, "prompt": [{"type": "text", "text": prompt}]}, timeout=None)
        self.flush_text()
        stop = out.get("stopReason") or "?"
        if self.final:
            self.say("── final answer ──")
            self.say(self.final[-1])
        if stop != "end_turn":
            self.say(f"result: {stop}")
            return 1
        return 0

    def cancel(self) -> None:
        if self.sid:
            try:
                self.send({"method": "session/cancel", "params": {"sessionId": self.sid}})
            except Exception:
                pass


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cmd", required=True, help="JSON list: the agent's ACP command")
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--mode", default="auto")
    ap.add_argument("--model", default="")
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--perm-base", required=True)
    ap.add_argument("--perm-timeout", type=float, default=900)
    ap.add_argument("--add-dir", action="append", default=[])
    a = ap.parse_args()
    h = Host(a)

    def stop(*_):
        h.cancel()
        time.sleep(1)
        h.proc.terminate()
        sys.exit(130)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, stop)
    try:
        rc = h.run()
    except Exception as e:
        h.say(f"⚠️ {e}")
        rc = 1
    finally:
        try:
            h.proc.stdin.close()
            h.proc.wait(timeout=10)
        except Exception:
            h.proc.kill()
    return rc


if __name__ == "__main__":
    sys.exit(main())
