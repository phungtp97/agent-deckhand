#!/usr/bin/env python3
"""Wake-up probe for a coordinator (Muse hook, cron, launchd...). Stdlib only.

Calls the hub's `inbox_peek` over MCP (claims nothing) and exits:
  0  a message waits, or a task got blocked since the last peek (prints a JSON summary)
  1  nothing to do
  2  hub unreachable (prints the error; the coordinator should say the hub is down)

Env:
  HUB_MCP_URL  e.g. https://hub.<tailnet>.ts.net/mcp
  HUB_TOKEN    bearer token from `deckhand hub token add`. Leave unset when the runtime
               injects the Authorization header itself (Muse's vault does for registered hosts).
  BRIEF_FILE   optional. On exit 0, also write the coordinator's instructions from the hub
               (`coordinator_brief`) to this file when they changed, e.g. the AGENTS.md a CLI
               agent reads from its working directory. The old file stays if the fetch fails.

Wire it into the coordinator's hook system so a 0 exit starts a session whose first step is
`inbox_next`. The exact hook format is the coordinator's (for Muse, mirror how the
muse-discord `mention-watch` hook is declared).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


def call(url: str, tool: str) -> tuple[dict, bool]:
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if os.environ.get("HUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['HUB_TOKEN']}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        res = json.loads(r.read())["result"]
    return json.loads(res["content"][0]["text"]), bool(res.get("isError"))


def write_brief(url: str, path: str) -> None:
    try:
        data, err = call(url, "coordinator_brief")
        text = str(data.get("instructions") or "").strip()
        if err or not text:
            return
        text += "\n"
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(f"coordinator-poll: brief not updated: {str(e)[:200]}", file=sys.stderr)


def main() -> int:
    url = os.environ.get("HUB_MCP_URL", "").strip()
    if not url:
        print("HUB_MCP_URL is not set", file=sys.stderr)
        return 2
    try:
        data, err = call(url, "inbox_peek")
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(json.dumps({"hub": "unreachable", "error": str(e)[:200]}))
        return 2
    if err:
        print(json.dumps({"hub": "error", "detail": data}))
        return 2
    if data.get("waiting") or data.get("new_blocked"):
        if os.environ.get("BRIEF_FILE"):
            write_brief(url, os.path.expanduser(os.environ["BRIEF_FILE"]))
        print(json.dumps(data))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
