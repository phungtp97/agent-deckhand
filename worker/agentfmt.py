"""Turn a coding agent's stream-json output into readable lines, one per step, as it happens.

    agy --output-format stream-json --print=... | python agentfmt.py agy

Stdlib only and runnable as a plain script (the tmux runner calls it by path). Lines that
aren't JSON pass through unchanged. The final answer is printed in full at the end, so the
log tail still ends with what the agent said. Exits 1 when the agent reports a failed result.
"""
from __future__ import annotations

import json
import sys

_PARAM_KEYS = ("CommandLine", "command", "TargetFile", "AbsolutePath", "file_path", "path", "Path",
               "Url", "url", "Query", "query", "pattern", "SearchPath", "DirectoryPath")


def _short(v: object, n: int = 160) -> str:
    s = " ".join(str(v).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _tool_line(name: str, params: dict | None) -> str:
    params = params or {}
    for k in _PARAM_KEYS:
        if params.get(k):
            return f"🔧 {name}: {_short(params[k])}"
    return f"🔧 {name}"


class Formatter:
    def __init__(self, out=sys.stdout):
        self.out = out
        self.text: dict[object, str] = {}
        self.failed = False
        self.final_printed = False

    def emit(self, s: str) -> None:
        if s:
            self.out.write(s.rstrip("\n") + "\n")
            self.out.flush()

    def line(self, raw: str) -> None:
        raw = raw.rstrip("\n")
        try:
            ev = json.loads(raw)
        except ValueError:
            return self.emit(raw)
        if not isinstance(ev, dict):
            return self.emit(raw)
        if "event" in ev:
            self._agy(ev)
        elif "type" in ev:
            self._claude(ev)
        else:
            self.emit(raw)

    # agy: {"event": "step_update" | "result" | "init", ...}
    def _agy(self, ev: dict) -> None:
        kind = ev.get("event")
        if kind == "step_update":
            st = ev.get("step_update") or {}
            idx, typ, state = st.get("step_index"), st.get("step_type"), st.get("state")
            if typ == "tool":
                if state == "ACTIVE":
                    info = st.get("tool_info") or {}
                    self.emit(_tool_line(st.get("tool_name") or info.get("name") or "tool", info.get("parameters")))
                elif state not in ("DONE", "ACTIVE"):
                    self.emit(f"⚠️ {st.get('tool_name') or 'tool'}: {state}" + (f" {_short(st.get('error'))}" if st.get("error") else ""))
            elif typ == "agent_response":
                self.text[idx] = self.text.get(idx, "") + str(st.get("text_delta") or "")
                if state == "DONE":
                    t = self.text.pop(idx, "").strip()
                    if t:
                        self.emit(f"💬 {_short(t, 400)}")
            if st.get("error") and typ != "tool":
                self.emit(f"⚠️ {_short(st['error'], 300)}")
        elif kind == "result":
            r = ev.get("result") or {}
            status = str(r.get("status") or "")
            if r.get("response"):
                self.emit("── final answer ──")
                self.emit(str(r["response"]).strip())
                self.final_printed = True
            if status and status.upper() != "SUCCESS":
                self.failed = True
                self.emit(f"result: {status}" + (f" {_short(r.get('error'), 300)}" if r.get("error") else ""))
        elif kind == "error":
            self.failed = True
            self.emit(f"⚠️ {_short(ev.get('error') or ev, 400)}")

    # claude -p --output-format stream-json --verbose: {"type": "assistant" | "user" | "result" | "system", ...}
    def _claude(self, ev: dict) -> None:
        typ = ev.get("type")
        if typ == "assistant":
            for c in (ev.get("message") or {}).get("content") or []:
                if c.get("type") == "tool_use":
                    self.emit(_tool_line(c.get("name") or "tool", c.get("input")))
                elif c.get("type") == "text" and str(c.get("text") or "").strip():
                    self.emit(f"💬 {_short(c['text'], 400)}")
        elif typ == "result":
            if ev.get("result"):
                self.emit("── final answer ──")
                self.emit(str(ev["result"]).strip())
                self.final_printed = True
            if ev.get("is_error"):
                self.failed = True
                self.emit(f"result: error ({ev.get('subtype', '')})")


def main() -> int:
    f = Formatter()
    for raw in sys.stdin:
        try:
            f.line(raw)
        except Exception as e:  # never lose the stream over one odd line
            f.emit(raw.rstrip("\n"))
            f.emit(f"(deckhand formatter: {e!r})")
    return 1 if f.failed else 0


if __name__ == "__main__":
    sys.exit(main())
