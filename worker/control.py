"""Worker-side control actions for the hub's Discord control panel (task kind `worker.control`).

* `doctor`  — what is installed and working: git, tmux, coding agents, adb, Flutter, service mode.
* `repos`   — each allowed repo: branch, uncommitted changes, last commit, ahead/behind, deckhand/* branches.
* `update`  — fast-forward this deckhand checkout, check it imports, then restart (when supervised).
* `cleanup` — close finished tmux sessions, delete old agent logs and artifacts.

Nothing here reads file contents or secrets; repo info is limited to the allowlist.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import time
from typing import Any

from worker.delegate import detect_coding_agents

TMUX_SOCKET = "deckhand"
WORKER_IMPORT_CHECK = "import worker.connector, worker.hubtasks, worker.control, worker.tools"


def _run(cmd: list[str], cwd: str | None = None, timeout: float = 15) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, (r.stdout or r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__


def doctor(allowlist, logs_dir: str) -> dict[str, Any]:
    from hub import selfupdate

    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool | None, detail: str = "") -> None:
        checks.append({"name": name, "ok": ok, "detail": detail[:160]})

    add("deckhand", True, selfupdate.version())
    add("service", selfupdate.supervised(), "launchd/systemd keeps it running" if selfupdate.supervised()
        else "running in a terminal; scripts/worker-install.sh makes it a service")
    for b in ("git", "tmux"):
        p = shutil.which(b)
        add(b, bool(p), _run([p, "-V" if b == "tmux" else "--version"])[1] if p else "not on PATH")
    agents = detect_coding_agents()
    for a in ("agy", "codex", "claude"):
        if a in agents:
            rc, out = _run([agents[a], "--version"], timeout=20)
            add(f"agent {a}", rc == 0, out.splitlines()[0] if out else f"exit {rc}")
        else:
            add(f"agent {a}", None, "not installed")
    adb = shutil.which("adb")
    if adb:
        rc, out = _run([adb, "devices"])
        devs = [ln for ln in out.splitlines()[1:] if ln.strip()]
        add("adb", rc == 0, f"{len(devs)} device(s)")
    else:
        add("adb", None, "not installed (Android tools off)")
    fl = shutil.which("flutter")
    add("flutter", None if not fl else True, "installed" if fl else "not installed (Flutter tools off)")
    try:
        repos = [r["name"] for r in allowlist.discover_repos()]
    except Exception as e:
        repos = []
        add("repos", False, str(e))
    else:
        add("repos", bool(repos), ", ".join(repos[:10]) if repos else "no allowed repo found on disk")
    du = shutil.disk_usage(os.path.expanduser("~"))
    free = du.free / 2**30
    add("disk", free > 5, f"{free:.1f} GiB free")
    return {"checks": checks, "ok": all(c["ok"] is not False for c in checks)}


def repos(allowlist, limit: int = 15) -> dict[str, Any]:
    out = []
    for r in allowlist.discover_repos()[:limit]:
        name = r["name"]
        try:
            path = allowlist.resolve_repo_dir(name, None)
        except Exception as e:
            out.append({"name": name, "error": str(e)[:120]})
            continue
        if not os.path.isdir(os.path.join(path, ".git")):
            out.append({"name": name, "git": False})
            continue
        g = lambda *a: _run(["git", *a], cwd=path)[1]  # noqa: E731
        dirty = [ln for ln in g("status", "--porcelain").splitlines() if ln.strip()]
        ab = g("rev-list", "--left-right", "--count", "@{u}...HEAD")
        behind, ahead = (ab.split() + ["", ""])[:2] if ab and ab.split()[0].isdigit() else ("", "")
        out.append({
            "name": name,
            "branch": g("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": len(dirty),
            "last": g("log", "-1", "--format=%h %s (%cr)")[:120],
            "ahead": ahead, "behind": behind,
            "deckhand_branches": [b.strip("* ").strip() for b in g("branch", "--list", "deckhand/*").splitlines()][:8],
        })
    return {"repos": out}


def update() -> dict[str, Any]:
    from hub import selfupdate

    r = selfupdate.apply(import_check=WORKER_IMPORT_CHECK)
    r["supervised"] = selfupdate.supervised()
    r["restart"] = bool(r.get("updated") and r["supervised"])
    return r


def cleanup(logs_dir: str, artifacts_dir: str | None, log_days: float = 7, artifact_days: float = 14) -> dict[str, Any]:
    closed, files, freed = 0, 0, 0
    tmux = shutil.which("tmux")
    if tmux:
        rc, out = _run([tmux, "-L", TMUX_SOCKET, "list-sessions", "-F", "#{session_name}"])
        for s in out.splitlines() if rc == 0 else []:
            tid = s[3:] if s.startswith("dh-") else ""
            if tid and os.path.exists(os.path.join(logs_dir, f"{tid}.rc")):
                if _run([tmux, "-L", TMUX_SOCKET, "kill-session", "-t", f"={s}"])[0] == 0:
                    closed += 1
    now = time.time()
    for d, days in ((logs_dir, log_days), (artifacts_dir, artifact_days)):
        if not d or not os.path.isdir(d):
            continue
        for root, _, names in os.walk(d):
            for n in names:
                p = os.path.join(root, n)
                try:
                    st = os.stat(p)
                    if now - st.st_mtime > days * 86400:
                        os.unlink(p)
                        files += 1
                        freed += st.st_size
                except OSError:
                    pass
    return {"tmux_closed": closed, "files_deleted": files, "freed_mib": round(freed / 2**20, 1)}
