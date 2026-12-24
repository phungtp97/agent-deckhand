#!/usr/bin/env python3
"""Report a self-hosted coordinator's model spend to the hub (`coordinator_report`). Stdlib only.

Run it on the coordinator's machine, where its provider key already is; the key never leaves it,
only the dollar amounts go to the hub. coordinator-wake.sh runs it after a session when
BUDGET_CMD points here (at most every BUDGET_EVERY_S, default 600 s).

Supported provider: OpenRouter (OPENROUTER_API_KEY): the key's own cap and usage this month, and
the account's credits left. For another provider, print JSON with the same fields from your own
script and pipe it in: `my-spend | coordinator-budget.py -`.

Env: HUB_MCP_URL, HUB_TOKEN (as for coordinator-poll.py).
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request


def _get(url: str, key: str) -> dict:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "User-Agent": "deckhand-coordinator"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read()).get("data") or {}


def openrouter(key: str) -> dict:
    k = _get("https://openrouter.ai/api/v1/key", key)
    out = {"provider": "openrouter", "period": "month"}
    if k.get("usage_monthly") is not None:
        out["spent_usd"] = float(k["usage_monthly"])
    elif k.get("usage") is not None:
        out["spent_usd"], out["period"] = float(k["usage"]), "total"
    if k.get("limit") is not None:
        out["limit_usd"] = float(k["limit"])
    if k.get("usage_daily") is not None:
        out["today_usd"] = float(k["usage_daily"])
    try:
        c = _get("https://openrouter.ai/api/v1/credits", key)
        if c.get("total_credits") is not None:
            out["credits_left_usd"] = float(c["total_credits"]) - float(c.get("total_usage") or 0)
    except Exception:
        pass  # a key without access to /credits: the key's own numbers are enough
    return out


def report(rep: dict) -> dict:
    url = os.environ["HUB_MCP_URL"]
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if os.environ.get("HUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['HUB_TOKEN']}"
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "coordinator_report", "arguments": rep}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())["result"]


def main() -> int:
    try:
        if sys.argv[1:] == ["-"]:
            rep = json.load(sys.stdin)
        elif os.environ.get("OPENROUTER_API_KEY"):
            rep = openrouter(os.environ["OPENROUTER_API_KEY"])
        else:
            print("coordinator-budget: no provider key found (OPENROUTER_API_KEY), or pipe JSON with '-'", file=sys.stderr)
            return 1
        res = report(rep)
    except Exception as e:
        print(f"coordinator-budget: {str(e)[:200]}", file=sys.stderr)
        return 2
    print(json.dumps(rep))
    return 1 if res.get("isError") else 0


if __name__ == "__main__":
    sys.exit(main())
