"""The coordinator's long-term memory: a folder of Markdown files on the hub ("brain").

    <data_dir>/brain/
      README.md          what goes where (written once)
      repos/<repo>.md    notes about one repo: how to build and test it, gotchas, conventions
      decisions.md       decisions with date and why (appended)
      notes/<topic>.md   anything else worth keeping

It is a local git repository when git is installed, so every write is a commit and nothing is
lost to a bad edit. No remote: it stays on the hub. Secrets are refused (the same check as the
conversation summary). `history_search` looks through past messages, replies and task prompts.
"""
from __future__ import annotations

import os
import re
import subprocess
import time
from typing import Any

MAX_FILE = 64 * 1024
NAME_RE = re.compile(r"^(repos|notes)/[A-Za-z0-9][A-Za-z0-9._-]{0,80}\.md$|^(decisions|README)\.md$")
README = """# Brain

The coordinator's notes, kept on the hub. One fact per line or short section; date what can go stale.

- `repos/<repo>.md`: how to build, test and run a repo; conventions; traps an agent fell into.
- `decisions.md`: what was decided, when and why (newest last).
- `notes/<topic>.md`: anything else worth remembering.

Never put tokens, passwords or keys here.
"""


def root(data_dir: str) -> str:
    d = os.path.join(data_dir, "brain")
    if not os.path.isdir(d):
        os.makedirs(os.path.join(d, "repos"), exist_ok=True)
        os.makedirs(os.path.join(d, "notes"), exist_ok=True)
        with open(os.path.join(d, "README.md"), "w", encoding="utf-8") as f:
            f.write(README)
        _git(d, "init", "-q")
        _commit(d, "start the brain")
    return d


def _git(d: str, *args: str) -> bool:
    try:
        return subprocess.run(["git", "-C", d, *args], capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _commit(d: str, msg: str) -> None:
    if os.path.isdir(os.path.join(d, ".git")):
        _git(d, "add", "-A")
        _git(d, "-c", "user.name=deckhand", "-c", "user.email=deckhand@localhost", "commit", "-q", "-m", msg[:200])


def _path(d: str, name: str) -> str:
    name = str(name or "").strip().lstrip("/")
    if not NAME_RE.match(name):
        raise ValueError("path: repos/<repo>.md, notes/<topic>.md, decisions.md or README.md")
    return os.path.join(d, name)


def listing(data_dir: str) -> dict[str, Any]:
    d = root(data_dir)
    files = []
    for sub in ("", "repos", "notes"):
        for n in sorted(os.listdir(os.path.join(d, sub) if sub else d)):
            p = os.path.join(d, sub, n)
            if n.endswith(".md") and os.path.isfile(p):
                files.append({"path": f"{sub}/{n}" if sub else n, "bytes": os.path.getsize(p),
                              "updated": time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(p)))})
    return {"files": files}


def read(data_dir: str, name: str) -> dict[str, Any]:
    p = _path(root(data_dir), name)
    if not os.path.isfile(p):
        return {"path": name, "exists": False, "text": ""}
    with open(p, encoding="utf-8", errors="replace") as f:
        return {"path": name, "exists": True, "text": f.read(MAX_FILE)}


def write(data_dir: str, name: str, text: str, mode: str, secret_re: re.Pattern[str], by: str) -> dict[str, Any]:
    d = root(data_dir)
    p = _path(d, name)
    text = str(text or "")
    if secret_re.search(text):
        raise ValueError("looks like it contains a token or key; never store secrets in the brain")
    if mode not in ("replace", "append"):
        raise ValueError("mode: replace or append")
    if name == "decisions.md" and mode == "append":
        text = f"- {time.strftime('%Y-%m-%d')}: {text.strip()}"
    old = ""
    if os.path.isfile(p):
        with open(p, encoding="utf-8", errors="replace") as f:
            old = f.read()
    new = (old.rstrip("\n") + "\n" + text.strip() + "\n").lstrip("\n") if mode == "append" else text.strip() + "\n"
    if len(new.encode()) > MAX_FILE:
        raise ValueError(f"{name} would be over {MAX_FILE // 1024} KiB: summarise it (mode=replace) first")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(new)
    _commit(d, f"{by}: {mode} {name}")
    return {"ok": True, "path": name, "bytes": len(new.encode())}


def search(data_dir: str, query: str, limit: int = 20) -> list[dict[str, Any]]:
    d = root(data_dir)
    words = [w.lower() for w in str(query or "").split() if w.strip()]
    if not words:
        return []
    hits = []
    for sub in ("", "repos", "notes"):
        for n in sorted(os.listdir(os.path.join(d, sub) if sub else d)):
            p = os.path.join(d, sub, n)
            if not (n.endswith(".md") and os.path.isfile(p)):
                continue
            with open(p, encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f, 1):
                    if all(w in line.lower() for w in words):
                        hits.append({"path": f"{sub}/{n}" if sub else n, "line": i, "text": line.strip()[:300]})
    return hits[:limit]


def history(store, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """Past messages, the coordinator's replies and task prompts that contain every word of `query`."""
    words = [w for w in str(query or "").split() if w.strip()][:6]
    if not words:
        return []
    out: list[dict[str, Any]] = []
    like = " AND ".join(["content LIKE ?"] * len(words))
    for r in store.q(f"SELECT id, author_name, content, created_at FROM inbox WHERE {like} ORDER BY id DESC LIMIT ?",
                     [*(f"%{w}%" for w in words), limit]):
        out.append({"kind": "message", "from": r["author_name"], "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"])),
                    "text": r["content"][:400], "inbox_id": r["id"]})
    likeb = " AND ".join(["body LIKE ?"] * len(words))
    for r in store.q(f"SELECT body, ts FROM events WHERE type='reply' AND {likeb} ORDER BY id DESC LIMIT ?",
                     [*(f"%{w}%" for w in words), limit]):
        body = r["body"] if isinstance(r["body"], dict) else {}
        out.append({"kind": "reply", "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["ts"])),
                    "text": str(body.get("text") or "")[:400]})
    likep = " AND ".join(["params LIKE ?"] * len(words))
    for r in store.q(f"SELECT task_id, repo, status, params, created_at FROM tasks WHERE kind='agent.run' AND {likep} "
                     "ORDER BY created_at DESC LIMIT ?", [*(f"%{w}%" for w in words), limit]):
        out.append({"kind": "task", "task_id": r["task_id"], "repo": r["repo"], "status": r["status"],
                    "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["created_at"])),
                    "prompt": str((r["params"] or {}).get("prompt") or "")[:300]})
    out.sort(key=lambda x: x["at"], reverse=True)
    return out[:limit]
