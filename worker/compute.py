"""Allowlisted compute preset runner: fixed commands, no shell strings. Presets still run the repo's own test/build code (see README "Trust model")."""
from __future__ import annotations

import os
import subprocess
import time
from typing import Iterable

from worker.guards import is_protected_branch, needs_native_validation, redact_secrets
from worker.sdlc import changed_files

COMPUTE_PRESETS: dict[str, list[str]] = {
    "flutter_test": ["flutter", "test"],
    "flutter_analyze": ["dart", "analyze"],
    "flutter_build_linux": ["flutter", "build", "linux", "--debug"],
    "flutter_integration_linux": ["flutter", "test", "integration_test", "-d", "linux"],
    "cargo_test": ["cargo", "test"],
    "cargo_clippy": ["cargo", "clippy", "--", "-D", "warnings"],
    "pytest": ["pytest", "-q"],
    "npm_test": ["npm", "test"],
}

MIN_TIMEOUT_S = 5
MAX_TIMEOUT_S = 1800


def clamp_timeout(timeout_s: int) -> int:
    return max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, int(timeout_s)))


def run_compute_preset(
    repo_dir: str,
    branch: str,
    preset: str,
    timeout_s: int = 300,
    extra_secrets: Iterable[str] = (),
    env: dict[str, str] | None = None,
    log_file: str | None = None,
) -> dict:
    """Run an allowlisted compute/build/test preset on a non-protected branch."""
    if is_protected_branch(branch):
        raise ValueError(f"refusing protected branch '{branch}' for compute.run")
    if preset not in COMPUTE_PRESETS:
        allowed = ", ".join(sorted(COMPUTE_PRESETS))
        raise ValueError(f"unknown compute preset '{preset}' (allowed: {allowed})")

    cmd = list(COMPUTE_PRESETS[preset])
    clamped = clamp_timeout(timeout_s)
    merged_env = {**os.environ, **(env or {})}

    t0 = time.monotonic()
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        lines: list[str] = []
        with open(log_file, "a", encoding="utf-8") as lf:
            lf.write(f"$ {' '.join(cmd)} (branch={branch})\n")
            lf.flush()
            proc_p = subprocess.Popen(
                cmd,
                cwd=repo_dir,
                env=merged_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            assert proc_p.stdout is not None
            for raw in proc_p.stdout:
                clean = redact_secrets(raw.rstrip("\n"), extra_secrets)
                lf.write(clean + "\n")
                lf.flush()
                lines.append(clean)
                if len(lines) > 120:
                    lines = lines[-120:]
                if (time.monotonic() - t0) > clamped:
                    proc_p.kill()
                    proc_p.wait(timeout=5)
                    raise subprocess.TimeoutExpired(cmd, clamped)
            rc = proc_p.wait(timeout=max(1, int(clamped - (time.monotonic() - t0))))
        stdout_tail = "\n".join(lines[-60:])
        stderr_tail = ""
    else:
        proc = subprocess.run(
            cmd,
            cwd=repo_dir,
            env=merged_env,
            capture_output=True,
            text=True,
            timeout=clamped,
        )
        rc = proc.returncode
        stdout_tail = redact_secrets("\n".join(proc.stdout.splitlines()[-60:]), extra_secrets)
        stderr_tail = redact_secrets("\n".join(proc.stderr.splitlines()[-60:]), extra_secrets)
    dur = round(time.monotonic() - t0, 2)

    paths = changed_files(repo_dir)
    return {
        "ok": rc == 0,
        "preset": preset,
        "branch": branch,
        "exit_code": rc,
        "duration_s": dur,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "uat_mode": "simulated-linux",
        "needs_native_validation": needs_native_validation(paths),
    }
