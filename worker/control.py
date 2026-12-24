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


def compare_url(remote: str, branch: str) -> str:
    """Web link to open a PR/MR for `branch` on GitHub or GitLab remotes ('' when unknown)."""
    import re
    from urllib.parse import quote

    m = re.match(r"^(?:git@|ssh://git@)([^:/]+)[:/](.+?)(?:\.git)?/?$", remote) or \
        re.match(r"^https?://(?:[^@/]+@)?([^/]+)/(.+?)(?:\.git)?/?$", remote)
    if not m:
        return ""
    host, path = m.group(1), m.group(2)
    if "github" in host:
        return f"https://{host}/{path}/compare/{quote(branch, safe='')}?expand=1"
    if "gitlab" in host:
        return f"https://{host}/{path}/-/merge_requests/new?merge_request%5Bsource_branch%5D={quote(branch, safe='')}"
    return ""


def open_pr(repo_dir: str, branch: str, title: str, body: str, extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    """A draft pull request for a pushed branch, with the GitHub CLI when it is installed and signed in here."""
    import shutil

    from worker.guards import redact_secrets

    if not shutil.which("gh"):
        return {"pr_error": "the GitHub CLI (gh) is not installed on this worker"}
    try:
        r = subprocess.run(["gh", "pr", "create", "--draft", "--head", branch, "--title", title[:120] or branch,
                            "--body", body[:6000] or "Opened by deckhand."], cwd=repo_dir, capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL, env={**os.environ, "GH_PROMPT_DISABLED": "1"})
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"pr_error": type(e).__name__}
    out = redact_secrets(f"{r.stdout}\n{r.stderr}".strip(), extra_secrets)
    if r.returncode != 0:
        return {"pr_error": out[-500:]}
    urls = [ln for ln in out.split() if ln.startswith("https://")]
    return {"pr_url": urls[-1] if urls else out[-200:]}


def push(repo_dir: str, branch: str, extra_secrets: tuple[str, ...] = ()) -> dict[str, Any]:
    """Push a task branch to origin. Never a protected branch; never --force."""
    from worker.guards import is_protected_branch, redact_secrets

    branch = branch.strip()
    if not branch or branch.startswith("-") or is_protected_branch(branch):
        return {"error": f"refusing to push branch '{branch}'"}
    rc, _ = _run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo_dir)
    if rc != 0:
        return {"error": f"branch '{branch}' does not exist in {os.path.basename(repo_dir)}"}
    rc, remote = _run(["git", "remote", "get-url", "origin"], cwd=repo_dir)
    if rc != 0:
        return {"error": "this repo has no 'origin' remote"}
    import re

    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}  # fail instead of waiting for a password nobody can type
    try:
        r = subprocess.run(["git", "push", "-u", "origin", f"refs/heads/{branch}:refs/heads/{branch}"], cwd=repo_dir,
                           env=env, capture_output=True, text=True, timeout=180, stdin=subprocess.DEVNULL)
        rc, out = r.returncode, f"{r.stdout}\n{r.stderr}".strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        rc, out = 1, type(e).__name__
    remote = re.sub(r"//[^@/]+@", "//", remote.strip())  # drop any user:token@ in https remotes
    out = re.sub(r"//[^@/\s]+@", "//", redact_secrets(out, extra_secrets))[-1500:]
    if rc != 0:
        return {"error": f"git push failed: {out}"}
    remote = redact_secrets(remote, extra_secrets)
    return {"pushed": True, "branch": branch, "remote": remote, "url": compare_url(remote, branch), "output": out}
