"""Delegate complex coding tasks to local CLI agents (agy, codex, claude)."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from typing import Any, Iterable

from worker.android import _augmented_env, resolve_android_sdk, resolve_flutter_bin
from worker.guards import redact_secrets
from worker.repo_ops import _ensure_writable_branch

ALLOWED_AGENTS = frozenset({"agy", "codex", "claude"})

_FALLBACK_PATHS: dict[str, tuple[str, ...]] = {
    "agy": (os.path.expanduser("~/.local/bin/agy"),),
    "codex": ("/usr/local/bin/codex", "/opt/homebrew/bin/codex"),
    "claude": ("/usr/local/bin/claude", "/opt/homebrew/bin/claude"),
}


def detect_coding_agents() -> dict[str, str]:
    """Return {agent_name: binary_path} for installed coding-agent CLIs."""
    found: dict[str, str] = {}
    for name in ("agy", "codex", "claude"):
        path = shutil.which(name)
        if not path:
            for cand in _FALLBACK_PATHS.get(name, ()):
                if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
                    path = cand
                    break
        if path:
            found[name] = path
    return found


AGENT_MODES = ("auto", "edits", "ask")


def agent_mode(requested: str | None = None) -> str:
    """'auto': the CLI's own auto-approval (runs commands it judges safe). 'edits': file edits only.
    'ask': every command asks first (only meaningful when approvals reach Discord over ACP).

    DECKHAND_AGENT_MODE=edits on a worker caps every run there at 'edits'."""
    cap = (os.environ.get("DECKHAND_AGENT_MODE") or "").strip().lower()
    want = (requested or "").strip().lower() or "auto"
    if want not in AGENT_MODES:
        raise ValueError(f"unknown agent mode '{requested}' (allowed: {', '.join(AGENT_MODES)})")
    return "edits" if cap == "edits" else want


def build_agent_command(agent: str, bin_path: str, prompt: str, model: str | None = None, mode: str = "edits",
                        stream: bool = False) -> list[str]:
    """Build a non-interactive command for the selected coding agent CLI."""
    ag = (agent or "").strip().lower()
    auto = mode == "auto"  # 'ask' can't prompt in print mode: it runs like 'edits'
    if ag == "agy":
        # agy's --print takes the prompt as its value; attach it with "=" so it
        # can't swallow the next flag or be read as one.
        cmd = [bin_path, "--mode", "auto" if auto else "accept-edits"]
        if stream:
            cmd.extend(["--output-format", "stream-json"])
        if model:
            cmd.extend(["--model", model])
        cmd.append(f"--print={prompt}")
        return cmd
    if ag == "codex":
        cmd = [bin_path, "exec", "--full-auto"]  # workspace-write sandbox, approvals reviewed automatically
        if auto:
            cmd.extend(["-c", "sandbox_workspace_write.network_access=true"])  # package installs, builds
        if model:
            cmd.extend(["-m", model])
        cmd.append(prompt)
        return cmd
    if ag == "claude":
        cmd = [bin_path, "-p", "--permission-mode", "auto" if auto else "acceptEdits"]
        if stream:
            cmd.extend(["--output-format", "stream-json", "--verbose"])
        if model:
            cmd.extend(["--model", model])
        cmd.append(prompt)
        return cmd
    raise ValueError(f"unsupported coding agent '{agent}' (allowed: {sorted(ALLOWED_AGENTS)})")


def run_coding_agent(
    repo_dir: str,
    prompt: str,
    agent: str = "agy",
    branch: str | None = None,
    model: str | None = None,
    timeout_s: int = 300,
    extra_secrets: Iterable[str] = (),
    log_file: str | None = None,
) -> dict[str, Any]:
    """Run an installed coding agent CLI inside repo_dir on a non-protected branch."""
    ag = (agent or "agy").strip().lower()
    if ag not in ALLOWED_AGENTS:
        raise ValueError(f"unsupported coding agent '{agent}' (allowed: {sorted(ALLOWED_AGENTS)})")
    cleaned_prompt = (prompt or "").strip()
    if not cleaned_prompt:
        raise ValueError("delegate_agent requires a non-empty 'prompt'")

    real_root = os.path.realpath(repo_dir)
    active_branch = _ensure_writable_branch(real_root, branch)

    available = detect_coding_agents()
    bin_path = available.get(ag)
    if not bin_path:
        raise FileNotFoundError(f"coding agent '{ag}' is not installed (available: {sorted(available)})")

    cmd = build_agent_command(ag, bin_path, cleaned_prompt, model=model)
    env = _augmented_env(resolve_flutter_bin(), resolve_android_sdk())
    clamped = max(30, min(900, int(timeout_s)))

    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        lf = open(log_file, "a", encoding="utf-8")
        lf.write(f"$ {ag} ({len(cleaned_prompt)} chars prompt) branch={active_branch or '-'}\n")
        lf.flush()
    else:
        lf = None

    t0 = time.monotonic()
    tail: list[str] = []
    timed_out = False
    proc = subprocess.Popen(
        cmd,
        cwd=real_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )

    try:
        assert proc.stdout is not None
        deadline = t0 + clamped
        for line in proc.stdout:
            safe_line = redact_secrets(line.rstrip("\n"), extra_secrets)
            tail.append(safe_line)
            if len(tail) > 120:
                tail = tail[-120:]
            if lf is not None:
                lf.write(safe_line + "\n")
                lf.flush()
            if time.monotonic() > deadline:
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except OSError:
                    proc.terminate()
                break
        if timed_out:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=5)
        else:
            remaining = max(1.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except OSError:
                    proc.kill()
                proc.wait(timeout=5)
    finally:
        if lf is not None:
            lf.close()

    git_status = ""
    diff_stat = ""
    try:
        st = subprocess.run(["git", "status", "--short"], cwd=real_root, capture_output=True, text=True, timeout=10)
        ds = subprocess.run(["git", "diff", "--stat"], cwd=real_root, capture_output=True, text=True, timeout=10)
        git_status = redact_secrets(st.stdout.strip(), extra_secrets)
        diff_stat = redact_secrets(ds.stdout.strip(), extra_secrets)
    except Exception:
        pass

    rc = -1 if timed_out else int(proc.returncode or 0)
    return {
        "ok": (not timed_out) and rc == 0,
        "agent": ag,
        "branch": active_branch,
        "exit_code": rc,
        "timed_out": timed_out,
        "duration_s": round(time.monotonic() - t0, 2),
        "output_tail": "\n".join(tail[-60:]),
        "git_status": git_status,
        "diff_stat": diff_stat,
    }
