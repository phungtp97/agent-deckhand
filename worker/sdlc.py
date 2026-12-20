"""Structured SDLC runner: non-protected branch isolation, 5-stage build/test, and MR/PR push."""
from __future__ import annotations

import os
import re
import subprocess
import time

from worker.guards import is_protected_branch, needs_native_validation


def _run(cmd: list[str], cwd: str, env: dict[str, str] | None = None, timeout: int = 600) -> dict:
    t0 = time.monotonic()
    merged_env = {**os.environ, **(env or {})}
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return {
        "cmd": " ".join(cmd),
        "exit_code": proc.returncode,
        "duration_s": round(time.monotonic() - t0, 2),
        "stdout_tail": "\n".join(proc.stdout.splitlines()[-40:]),
        "stderr_tail": "\n".join(proc.stderr.splitlines()[-40:]),
    }


def sanitize_branch_name(issue_slug: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9/_-]+", "-", issue_slug.strip()).strip("-/")
    branch = slug if slug.startswith(("agent/", "wip/", "feat/")) else f"agent/{slug or 'task'}"
    if is_protected_branch(branch):
        raise ValueError(f"refusing protected branch '{branch}'")
    return branch


def prepare_branch(repo_dir: str, issue_slug: str) -> str:
    branch = sanitize_branch_name(issue_slug)
    res = _run(["git", "checkout", "-B", branch], cwd=repo_dir, timeout=30)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git checkout -B {branch} failed: {res['stderr_tail']}")
    return branch


def changed_files(repo_dir: str, base_ref: str = "HEAD~1") -> list[str]:
    res = _run(["git", "diff", "--name-only", base_ref], cwd=repo_dir, timeout=30)
    if res["exit_code"] != 0:
        res = _run(["git", "status", "--porcelain"], cwd=repo_dir, timeout=30)
        return [ln[3:].strip() for ln in res["stdout_tail"].splitlines() if len(ln) > 3]
    return [ln.strip() for ln in res["stdout_tail"].splitlines() if ln.strip()]


def run_pipeline(
    repo_dir: str,
    flutter_bin: str = "flutter",
    dart_bin: str = "dart",
    run_integration: bool = False,
    env: dict[str, str] | None = None,
) -> dict:
    """Run structured 5-stage Flutter/Dart verification; success requires real exit_code == 0."""
    stages = [
        ("pub_get", [flutter_bin, "pub", "get"]),
        ("analyze", [dart_bin, "analyze"]),
        ("unit_test", [flutter_bin, "test"]),
    ]
    pubspec = os.path.join(repo_dir, "pubspec.yaml")
    if os.path.isfile(pubspec) and "build_runner" in open(pubspec, encoding="utf-8", errors="ignore").read():
        stages.insert(1, ("build_runner", [dart_bin, "run", "build_runner", "build", "--delete-conflicting-outputs"]))
    if run_integration:
        stages.append(("integration_linux", [flutter_bin, "test", "integration_test", "-d", "linux"]))

    results = []
    ok = True
    for name, cmd in stages:
        r = _run(cmd, cwd=repo_dir, env=env)
        r["stage"] = name
        results.append(r)
        if r["exit_code"] != 0:
            ok = False
            break

    paths = changed_files(repo_dir)
    return {
        "ok": ok,
        "uat_mode": "simulated-linux",
        "needs_native_validation": needs_native_validation(paths),
        "changed_paths": paths,
        "stages": results,
    }


def push_non_protected(
    repo_dir: str,
    branch: str,
    remote: str = "origin",
    create_mr: bool = False,
    title: str | None = None,
    ssh_config_path: str | None = None,
) -> dict:
    """Push `branch` to `remote`, strictly refusing protected branches (D2/D3)."""
    if is_protected_branch(branch):
        raise ValueError(f"refusing to push protected branch '{branch}' from satellite worker")

    cmd = ["git", "push", "-u", remote, branch]
    if create_mr:
        cmd.extend(["-o", "merge_request.create"])
        if title:
            cmd.extend(["-o", f"merge_request.title={title}"])

    env = {}
    if ssh_config_path:
        env["GIT_SSH_COMMAND"] = f"ssh -F {ssh_config_path}"
    res = _run(cmd, cwd=repo_dir, env=env, timeout=120)
    if res["exit_code"] != 0:
        raise RuntimeError(f"git push failed: {res['stderr_tail']}")
    return res
