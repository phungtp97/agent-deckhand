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


def main() -> int:
    url = os.environ.get("HUB_MCP_URL", "").strip()
    if not url:
        print("HUB_MCP_URL is not set", file=sys.stderr)
        return 2
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if os.environ.get("HUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['HUB_TOKEN']}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "inbox_peek", "arguments": {}}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            res = json.loads(r.read())["result"]
        data = json.loads(res["content"][0]["text"])
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(json.dumps({"hub": "unreachable", "error": str(e)[:200]}))
        return 2
    if res.get("isError"):
        print(json.dumps({"hub": "error", "detail": data}))
        return 2
    if data.get("waiting") or data.get("new_blocked"):
        print(json.dumps(data))
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
