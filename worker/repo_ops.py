"""Composable repository read/write/patch/git primitives for remote-worker."""
from __future__ import annotations

import os
import subprocess
import tempfile
from typing import Any, Iterable

from worker.guards import is_protected_branch, redact_secrets

SKIP_DIRS = frozenset(
    {
        ".git",
        "build",
        ".dart_tool",
        "node_modules",
        ".venv",
        "target",
        "__pycache__",
        ".gradle",
    }
)
ALLOWED_GIT_ACTIONS = frozenset({"status", "diff", "log", "checkout", "commit"})


def _safe_path(repo_dir: str, rel_path: str, allow_dotgit: bool = False) -> str:
    """Resolve a relative path strictly inside repo_dir, blocking traversal and .git writes."""
    if not isinstance(rel_path, str):
        raise ValueError("path must be a string")
    if "\x00" in rel_path:
        raise ValueError("invalid null byte in path")
    raw = rel_path.strip()
    if not raw:
        raise ValueError("path must not be empty")
    if os.path.isabs(raw):
        raise ValueError(f"absolute paths are not allowed: '{raw}'")
    norm_parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in norm_parts):
        raise ValueError(f"path traversal is not allowed: '{raw}'")
    if not allow_dotgit and ".git" in norm_parts:
        raise ValueError(f"access to .git is not allowed: '{raw}'")

    real_root = os.path.realpath(repo_dir)
    cand = os.path.realpath(os.path.join(real_root, *norm_parts)) if norm_parts else real_root
    try:
        if os.path.commonpath([real_root, cand]) != real_root:
            raise ValueError(f"path escapes repository root: '{raw}'")
    except ValueError as e:
        raise ValueError(f"path escapes repository root: '{raw}'") from e
    return cand


def _is_git_repo(repo_dir: str) -> bool:
    return os.path.isdir(os.path.join(repo_dir, ".git")) or os.path.isfile(os.path.join(repo_dir, ".git"))


def _git_current_branch(repo_dir: str) -> str | None:
    if not _is_git_repo(repo_dir):
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_dir,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            return val or None
    except Exception:
        pass
    return None


def _git_branch_exists(repo_dir: str, branch: str) -> bool:
    proc = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=5,
    )
    return proc.returncode == 0


def _ensure_writable_branch(repo_dir: str, branch: str | None = None) -> str | None:
    """Ensure writes happen on a non-protected branch (checking out or creating if requested)."""
    req_branch = (branch or "").strip() or None
    if req_branch:
        if is_protected_branch(req_branch):
            raise ValueError(f"refusing protected branch '{req_branch}'")
        if _is_git_repo(repo_dir):
            cur = _git_current_branch(repo_dir)
            if cur != req_branch:
                cmd = (
                    ["git", "checkout", req_branch]
                    if _git_branch_exists(repo_dir, req_branch)
                    else ["git", "checkout", "-b", req_branch]
                )
                proc = subprocess.run(cmd, cwd=repo_dir, capture_output=True, text=True, timeout=15)
                if proc.returncode != 0:
                    raise RuntimeError(f"git checkout '{req_branch}' failed: {proc.stderr.strip() or proc.stdout.strip()}")
            return req_branch
        return req_branch

    if _is_git_repo(repo_dir):
        cur = _git_current_branch(repo_dir)
        if cur and is_protected_branch(cur):
            raise ValueError(f"current branch '{cur}' is protected; pass a non-protected branch (e.g. feat/...)")
        return cur
    return None


def repo_list_files(repo_dir: str, subdir: str = "", max_entries: int = 200) -> dict[str, Any]:
    """List relative files inside a repository, skipping heavy build/cache directories."""
    real_root = os.path.realpath(repo_dir)
    base = _safe_path(real_root, subdir) if (subdir or "").strip() else real_root
    if not os.path.isdir(base):
        raise FileNotFoundError(f"directory not found: '{subdir or '.'}'")

    limit = max(1, min(1000, int(max_entries)))
    files: list[str] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fname in sorted(filenames):
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, real_root).replace(os.sep, "/")
            files.append(rel)
            if len(files) >= limit:
                truncated = True
                break
        if truncated:
            break

    return {
        "branch": _git_current_branch(real_root),
        "count": len(files),
        "truncated": truncated,
        "files": files,
    }


def repo_read_file(
    repo_dir: str,
    path: str,
    start_line: int = 1,
    end_line: int | None = None,
    max_bytes: int = 65536,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Read a UTF-8 file inside repo_dir with line-range and byte-size clamping."""
    real_root = os.path.realpath(repo_dir)
    target = _safe_path(real_root, path)
    if not os.path.isfile(target):
        raise FileNotFoundError(f"file not found: '{path}'")
    rel = os.path.relpath(target, real_root).replace(os.sep, "/")

    with open(target, encoding="utf-8", errors="replace") as f:
        lines = f.readlines()
    total = len(lines)
    s = max(1, int(start_line))
    e = total if end_line is None else min(total, max(s, int(end_line)))
    selected = "".join(lines[s - 1 : e]) if total > 0 and s <= total else ""

    byte_cap = max(256, min(262144, int(max_bytes)))
    truncated = False
    encoded = selected.encode("utf-8")
    if len(encoded) > byte_cap:
        selected = encoded[:byte_cap].decode("utf-8", errors="ignore")
        truncated = True
    elif end_line is not None and e < total:
        truncated = True

    return {
        "path": rel,
        "total_lines": total,
        "start_line": s,
        "end_line": e if total > 0 else 0,
        "truncated": truncated,
        "content": redact_secrets(selected, extra_secrets),
    }


def repo_write_file(
    repo_dir: str,
    path: str,
    content: str,
    branch: str | None = None,
    create_dirs: bool = True,
) -> dict[str, Any]:
    """Atomically write a file inside repo_dir on a non-protected branch."""
    real_root = os.path.realpath(repo_dir)
    target = _safe_path(real_root, path)
    active_branch = _ensure_writable_branch(real_root, branch)

    parent = os.path.dirname(target)
    if create_dirs:
        os.makedirs(parent, exist_ok=True)
    elif not os.path.isdir(parent):
        raise FileNotFoundError(f"parent directory does not exist for '{path}'")

    raw = content.encode("utf-8")
    fd, tmp_path = tempfile.mkstemp(prefix=".rw_tmp_", dir=parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        os.replace(tmp_path, target)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise

    rel = os.path.relpath(target, real_root).replace(os.sep, "/")
    return {
        "ok": True,
        "path": rel,
        "bytes_written": len(raw),
        "branch": active_branch,
    }


def repo_apply_patch(
    repo_dir: str,
    patch: str,
    branch: str | None = None,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Validate and apply a unified diff patch cleanly using `git apply`."""
    if not patch or not patch.strip():
        raise ValueError("patch must not be empty")
    real_root = os.path.realpath(repo_dir)
    active_branch = _ensure_writable_branch(real_root, branch)

    check = subprocess.run(
        ["git", "apply", "--check", "--whitespace=nowarn", "-"],
        cwd=real_root,
        input=patch,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if check.returncode != 0:
        err = redact_secrets((check.stderr or check.stdout).strip(), extra_secrets)
        raise ValueError(f"patch does not apply cleanly: {err}")

    apply_proc = subprocess.run(
        ["git", "apply", "--whitespace=nowarn", "-"],
        cwd=real_root,
        input=patch,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if apply_proc.returncode != 0:
        err = redact_secrets((apply_proc.stderr or apply_proc.stdout).strip(), extra_secrets)
        raise RuntimeError(f"git apply failed: {err}")

    st = subprocess.run(["git", "status", "--short"], cwd=real_root, capture_output=True, text=True, timeout=10)
    ds = subprocess.run(["git", "diff", "--stat"], cwd=real_root, capture_output=True, text=True, timeout=10)
    return {
        "ok": True,
        "branch": active_branch,
        "status": redact_secrets(st.stdout.strip(), extra_secrets),
        "diff_stat": redact_secrets(ds.stdout.strip(), extra_secrets),
    }


def _git_identity_args(repo_dir: str) -> list[str]:
    """Provide fallback local git author identity only if none is configured."""
    name = subprocess.run(["git", "config", "user.name"], cwd=repo_dir, capture_output=True, text=True, timeout=5)
    email = subprocess.run(["git", "config", "user.email"], cwd=repo_dir, capture_output=True, text=True, timeout=5)
    args: list[str] = []
    if name.returncode != 0 or not name.stdout.strip():
        args.extend(["-c", "user.name=remote-worker"])
    if email.returncode != 0 or not email.stdout.strip():
        args.extend(["-c", "user.email=worker@local.invalid"])
    return args


def repo_git_op(
    repo_dir: str,
    action: str,
    branch: str | None = None,
    message: str | None = None,
    paths: list[str] | None = None,
    extra_secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Run an allowlisted git operation (status, diff, log, checkout, commit) in repo_dir."""
    act = (action or "").strip().lower()
    if act not in ALLOWED_GIT_ACTIONS:
        raise ValueError(f"unsupported git action '{action}' (allowed: {sorted(ALLOWED_GIT_ACTIONS)})")
    real_root = os.path.realpath(repo_dir)
    if not _is_git_repo(real_root):
        raise ValueError("target directory is not a git repository")

    if act == "status":
        proc = subprocess.run(["git", "status", "--short", "-b"], cwd=real_root, capture_output=True, text=True, timeout=10)
        return {
            "ok": proc.returncode == 0,
            "action": act,
            "branch": _git_current_branch(real_root),
            "output": redact_secrets(proc.stdout.strip(), extra_secrets),
        }

    if act == "diff":
        stat = subprocess.run(["git", "diff", "--stat"], cwd=real_root, capture_output=True, text=True, timeout=10)
        diff = subprocess.run(["git", "diff"], cwd=real_root, capture_output=True, text=True, timeout=15)
        diff_txt = diff.stdout
        truncated = False
        if len(diff_txt.encode("utf-8")) > 16384:
            diff_txt = diff_txt.encode("utf-8")[:16384].decode("utf-8", errors="ignore")
            truncated = True
        return {
            "ok": diff.returncode == 0,
            "action": act,
            "branch": _git_current_branch(real_root),
            "diff_stat": redact_secrets(stat.stdout.strip(), extra_secrets),
            "diff": redact_secrets(diff_txt, extra_secrets),
            "truncated": truncated,
        }

    if act == "log":
        proc = subprocess.run(
            ["git", "log", "-n", "15", "--oneline"],
            cwd=real_root,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return {
            "ok": proc.returncode == 0,
            "action": act,
            "branch": _git_current_branch(real_root),
            "output": redact_secrets(proc.stdout.strip(), extra_secrets),
        }

    if act == "checkout":
        req_branch = (branch or "").strip()
        if not req_branch:
            raise ValueError("git checkout requires 'branch'")
        if is_protected_branch(req_branch):
            raise ValueError(f"refusing protected branch '{req_branch}' for checkout")
        active = _ensure_writable_branch(real_root, req_branch)
        return {"ok": True, "action": act, "branch": active}

    # commit
    msg = (message or "").strip()
    if not msg:
        raise ValueError("git commit requires non-empty 'message'")
    active = _ensure_writable_branch(real_root, branch)
    if paths:
        safe_rels = [os.path.relpath(_safe_path(real_root, p), real_root) for p in paths]
        add_cmd = ["git", "add", "--", *safe_rels]
    else:
        add_cmd = ["git", "add", "-A"]
    add_proc = subprocess.run(add_cmd, cwd=real_root, capture_output=True, text=True, timeout=15)
    if add_proc.returncode != 0:
        raise RuntimeError(f"git add failed: {redact_secrets(add_proc.stderr.strip(), extra_secrets)}")

    id_args = _git_identity_args(real_root)
    commit_proc = subprocess.run(
        ["git", *id_args, "commit", "-m", msg],
        cwd=real_root,
        capture_output=True,
        text=True,
        timeout=20,
    )
    out = redact_secrets((commit_proc.stdout + "\n" + commit_proc.stderr).strip(), extra_secrets)
    if commit_proc.returncode != 0:
        raise RuntimeError(f"git commit failed: {out}")
    return {"ok": True, "action": act, "branch": active, "output": out}
