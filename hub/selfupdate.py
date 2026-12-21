"""Self-update for the hub: fast-forward the deckhand checkout, check the new code imports, restart.

Used by `@bot update` and `deckhand hub update`. Fast-forward only, from the branch the checkout
already tracks; a dirty tree or diverged history is refused. If the new code fails to import, the
checkout is reset to the previous commit and nothing restarts. The restart itself is left to the
service manager (systemd `Restart=always`, launchd `KeepAlive`), so it only happens when supervised.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IMPORT_CHECK = "import hub.server, hub.discord, hub.cli, hub.mcp, hub.scheduler"


def _git(*args: str, timeout: float = 60) -> str:
    r = subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {(r.stderr or r.stdout).strip()[:300]}")
    return r.stdout.strip()


def supervised() -> bool:
    """True when a service manager will start us again after we exit."""
    return bool(os.environ.get("INVOCATION_ID")) or os.environ.get("XPC_SERVICE_NAME", "").startswith("dev.deckhand")


def version() -> str:
    try:
        return f"{_git('rev-parse', '--abbrev-ref', 'HEAD')}@{_git('rev-parse', '--short', 'HEAD')}"
    except Exception:
        return "unknown"


def check() -> dict[str, Any]:
    _git("fetch", "--quiet", timeout=120)
    head = _git("rev-parse", "HEAD")
    up = _git("rev-parse", "@{u}")
    pending = _git("log", "--oneline", "--no-decorate", f"{head}..{up}")
    return {"version": version(), "head": head, "upstream": up,
            "pending": [ln for ln in pending.splitlines() if ln.strip()],
            "dirty": bool(_git("status", "--porcelain", "--untracked-files=no"))}


def apply(import_check: str = IMPORT_CHECK) -> dict[str, Any]:
    """Fast-forward and verify. Returns {updated, old, new, commits, deps, error?}."""
    c = check()
    if not c["pending"]:
        return {"updated": False, "version": c["version"], "commits": []}
    if c["dirty"]:
        return {"updated": False, "error": "the deckhand checkout has local changes; refusing to update"}
    old = c["head"]
    try:
        _git("merge", "--ff-only", "--quiet", "@{u}")
    except RuntimeError as e:
        return {"updated": False, "error": f"cannot fast-forward ({e})"}
    new = _git("rev-parse", "HEAD")
    deps = bool(_git("diff", "--name-only", old, new, "--", "requirements.txt"))
    py = sys.executable
    try:
        if deps:
            r = subprocess.run([py, "-m", "pip", "install", "-q", "-r", os.path.join(ROOT, "requirements.txt")],
                               capture_output=True, text=True, timeout=600)
            if r.returncode != 0:
                raise RuntimeError(f"pip install failed: {r.stderr.strip()[-300:]}")
        r = subprocess.run([py, "-c", import_check], cwd=ROOT, capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"new code does not import: {r.stderr.strip()[-400:]}")
    except Exception as e:
        _git("reset", "--hard", "--quiet", old)
        return {"updated": False, "error": f"{e}; rolled back to {old[:7]}"}
    return {"updated": True, "old": old[:7], "new": new[:7], "commits": c["pending"], "deps": deps,
            "version": version()}
