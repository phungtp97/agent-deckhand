"""Shared local task execution layer for serve, discord_bot, and cli."""
from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import threading
import time
import uuid
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import psutil

from worker.android import (
    boot_android_emulator,
    launch_flutter_android,
    list_android_devices,
    record_android_steps,
    resolve_android_sdk,
    resolve_flutter_bin,
)
from worker.annotate import annotate_bug_screenshot
from worker.compute import COMPUTE_PRESETS, run_compute_preset
from worker.connector import McpStdio, compact_mcp_result
from worker.delegate import ALLOWED_AGENTS, detect_coding_agents, run_coding_agent
from worker.guards import is_protected_branch, redact_secrets
from worker.sdlc import prepare_branch, push_non_protected, run_pipeline


def normalize_repo(raw: str) -> str:
    """Normalize a repo slug, org/repo, HTTPS URL, or SSH URL to canonical lowercase form."""
    s = (raw or "").strip()
    if not s:
        return ""

    if "://" in s:
        path = urlparse(s).path
    elif "@" in s and ":" in s.split("@", 1)[1]:
        path = s.split(":", 1)[1]
    else:
        path = s

    path = path.strip().strip("/")
    for marker in ("/-/", "/tree/", "/blob/", "/issues", "/pull/", "/merge_requests"):
        idx = path.find(marker)
        if idx != -1:
            path = path[:idx]
            break
    if path.endswith(".git"):
        path = path[:-4]
    return re.sub(r"/+", "/", path.strip("/")).lower()


def _is_within(root: str, target: str) -> bool:
    real_root = os.path.realpath(root)
    real_target = os.path.realpath(target)
    try:
        return os.path.commonpath([real_root, real_target]) == real_root
    except ValueError:
        return False


_SKIP_DISCOVER_DIRS = frozenset({"artifacts", "logs", "__pycache__", "node_modules", ".venv"})
_REPO_MARKERS = (".git", "pubspec.yaml", "Cargo.toml", "package.json", "pyproject.toml")


def _probe_repo_meta(path: str) -> tuple[bool, str | None]:
    is_git = os.path.isdir(os.path.join(path, ".git")) or os.path.isfile(os.path.join(path, ".git"))
    branch: str | None = None
    if is_git:
        try:
            proc = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=path,
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                branch = proc.stdout.strip()
        except Exception:
            pass
    return is_git, branch


def _looks_like_repo(path: str) -> bool:
    return any(os.path.exists(os.path.join(path, marker)) for marker in _REPO_MARKERS)


class RepoAllowlist:
    """Repository allowlist (default-deny) or open workspace-scoped resolver."""

    def __init__(
        self,
        allowed_repos: Iterable[str] = (),
        workspace_root: str | None = None,
        repo_map: dict[str, str] | None = None,
        open_workspace: bool = False,
    ):
        cleaned = [normalize_repo(r) for r in allowed_repos]
        self.allowed: tuple[str, ...] = tuple(dict.fromkeys(r for r in cleaned if r))
        self.workspace_root = os.path.realpath(os.path.expanduser(workspace_root)) if workspace_root else None
        self.open_workspace = bool(open_workspace)
        self.repo_map: dict[str, str] = {}
        for k, v in (repo_map or {}).items():
            nk = normalize_repo(k)
            if nk and v:
                self.repo_map[nk] = os.path.realpath(os.path.expanduser(v))

    def discover_repos(self) -> list[dict[str, Any]]:
        """Discover repositories in repo_map and workspace_root (depth 1-2, no host paths leaked)."""
        found: dict[str, dict[str, Any]] = {}
        seen_real: set[str] = set()

        for name, path in self.repo_map.items():
            if os.path.isdir(path):
                real = os.path.realpath(path)
                is_git, branch = _probe_repo_meta(real)
                found[name] = {"name": name, "is_git": is_git, "branch": branch}
                seen_real.add(real)

        if self.workspace_root and os.path.isdir(self.workspace_root):
            try:
                level1 = sorted(os.listdir(self.workspace_root))
            except OSError:
                level1 = []
            for entry in level1:
                if entry.startswith(".") or entry in _SKIP_DISCOVER_DIRS:
                    continue
                p1 = os.path.join(self.workspace_root, entry)
                if not os.path.isdir(p1):
                    continue
                real1 = os.path.realpath(p1)
                if not _is_within(self.workspace_root, real1):
                    continue
                if _looks_like_repo(real1):
                    norm1 = normalize_repo(entry)
                    if real1 not in seen_real and norm1 not in found:
                        is_git, branch = _probe_repo_meta(real1)
                        found[norm1] = {"name": norm1, "is_git": is_git, "branch": branch}
                        seen_real.add(real1)
                    continue
                try:
                    level2 = sorted(os.listdir(real1))
                except OSError:
                    level2 = []
                for sub in level2:
                    if sub.startswith(".") or sub in _SKIP_DISCOVER_DIRS:
                        continue
                    p2 = os.path.join(real1, sub)
                    if not os.path.isdir(p2):
                        continue
                    real2 = os.path.realpath(p2)
                    if not _is_within(self.workspace_root, real2):
                        continue
                    if _looks_like_repo(real2):
                        norm2 = normalize_repo(f"{entry}/{sub}")
                        if real2 not in seen_real and norm2 not in found:
                            is_git, branch = _probe_repo_meta(real2)
                            found[norm2] = {"name": norm2, "is_git": is_git, "branch": branch}
                            seen_real.add(real2)

        return [found[k] for k in sorted(found)]

    def is_allowed(self, repo: str) -> bool:
        norm = normalize_repo(repo)
        if not norm or any(part == ".." for part in norm.split("/")):
            return False
        if self.allowed:
            if norm in self.allowed:
                return True
            tail = norm.split("/")[-1]
            for entry in self.allowed:
                if "/" not in entry and entry == tail:
                    return True
                if "/" not in norm and entry.split("/")[-1] == norm:
                    return True
            return False
        if self.open_workspace and (self.workspace_root or self.repo_map):
            return True
        return False

    def resolve_repo_dir(self, repo: str, explicit_dir: str | None = None) -> str:
        if "\x00" in (repo or "") or (explicit_dir and "\x00" in explicit_dir):
            raise ValueError("invalid null byte in path")
        norm = normalize_repo(repo)
        if any(part == ".." for part in norm.split("/")):
            raise ValueError(f"invalid path segment in repo '{repo}'")
        if not self.is_allowed(repo):
            raise PermissionError(f"repository '{repo}' is not in allowlist (default-deny)")

        tail = norm.split("/")[-1]

        if explicit_dir:
            cand = os.path.realpath(os.path.expanduser(explicit_dir))
            if self.workspace_root and not _is_within(self.workspace_root, cand):
                raise ValueError(f"repo_dir '{explicit_dir}' escapes workspace_root")
            if not os.path.isdir(cand):
                raise FileNotFoundError(f"repository directory not found: {cand}")
            return cand

        for key in (norm, tail):
            if key in self.repo_map:
                cand = self.repo_map[key]
                if not os.path.isdir(cand):
                    raise FileNotFoundError(f"mapped repository directory not found: {cand}")
                return cand

        if self.workspace_root:
            rel_candidates = [norm, tail]
            for entry in self.allowed:
                if entry.split("/")[-1] == tail and entry not in rel_candidates:
                    rel_candidates.append(entry)
            for rel in rel_candidates:
                cand = os.path.realpath(os.path.join(self.workspace_root, rel))
                if not _is_within(self.workspace_root, cand) or cand == self.workspace_root:
                    raise ValueError(f"repo '{repo}' resolves outside workspace_root")
                if os.path.isdir(cand):
                    return cand
            raise FileNotFoundError(f"repository '{repo}' not found under {self.workspace_root}")

        raise ValueError(f"cannot resolve directory for '{repo}': pass repo_dir or set workspace_root/repo_map")


class LocalTaskManager:
    """Thread-safe local task execution + MCP delegation + redacted status tracking."""

    def __init__(
        self,
        worker_id: str | None = None,
        state_dir: str | None = None,
        allowlist: RepoAllowlist | None = None,
        extra_secrets: Iterable[str] = (),
        mcp_factory: Callable[[], McpStdio] = McpStdio,
    ):
        self.worker_id = worker_id or platform.node() or "remote-worker"
        self.state_dir = os.path.realpath(
            os.path.expanduser(state_dir or "~/.local/share/remote-worker")
        )
        os.makedirs(self.state_dir, exist_ok=True)
        self.artifacts_dir = os.path.join(self.state_dir, "artifacts")
        os.makedirs(self.artifacts_dir, exist_ok=True)
        self.logs_dir = os.path.join(self.state_dir, "logs")
        os.makedirs(self.logs_dir, exist_ok=True)
        self.allowlist = allowlist or RepoAllowlist()
        self.extra_secrets = tuple(s for s in extra_secrets if s)
        self._mcp_factory = mcp_factory
        self._mcp: McpStdio | None = None
        self._lock = threading.RLock()
        self.tasks: dict[str, dict[str, Any]] = {}

    def add_secret(self, secret: str | None):
        if secret and secret not in self.extra_secrets:
            self.extra_secrets = (*self.extra_secrets, secret)

    def _redact(self, value: Any) -> Any:
        if isinstance(value, str):
            return redact_secrets(value, self.extra_secrets)
        if isinstance(value, list):
            return [self._redact(v) for v in value]
        if isinstance(value, dict):
            return {k: self._redact(v) for k, v in value.items()}
        return value

    def _get_mcp(self) -> McpStdio:
        with self._lock:
            if self._mcp is None:
                self._mcp = self._mcp_factory()
            return self._mcp

    def close(self):
        with self._lock:
            if self._mcp is not None:
                self._mcp.close()
                self._mcp = None

    def health(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        with self._lock:
            active = sum(1 for t in self.tasks.values() if t["status"] in ("queued", "running"))
            total = len(self.tasks)

        sdk = resolve_android_sdk()
        repos = self.allowlist.discover_repos()
        android_online: list[dict[str, str]] = []
        try:
            android_online = [d for d in list_android_devices().get("devices", []) if d.get("state") == "device"]
        except Exception:
            android_online = []

        allowed_repos = (
            [r["name"] for r in repos]
            if self.allowlist.open_workspace and not self.allowlist.allowed
            else list(self.allowlist.allowed)
        )

        return {
            "worker_id": self.worker_id,
            "host": platform.node(),
            "cpu_pct": psutil.cpu_percent(interval=None),
            "mem_used_mib": round(vm.used / (1024 * 1024), 1),
            "mem_total_mib": round(vm.total / (1024 * 1024), 1),
            "allowed_repos": allowed_repos,
            "presets": sorted(COMPUTE_PRESETS),
            "active_tasks": active,
            "total_tasks": total,
            "capacity": {
                "os": platform.platform(),
                "cpu_cores": psutil.cpu_count(logical=True),
                "mem_available_mib": round(vm.available / (1024 * 1024), 1),
                "workspace_mode": "open_workspace" if self.allowlist.open_workspace else "allowlist",
                "sdks": {
                    "flutter": resolve_flutter_bin(),
                    "adb": sdk["adb"],
                    "emulator": sdk["emulator"],
                    "git": shutil.which("git"),
                    "cargo": shutil.which("cargo"),
                    "python3": shutil.which("python3"),
                },
                "coding_agents": detect_coding_agents(),
                "android_devices": android_online,
                "repos": repos,
            },
        }

    def _create_task(self, kind: str, params: dict[str, Any], status: str = "running") -> dict[str, Any]:
        tid = f"tsk-{uuid.uuid4().hex[:10]}"
        now = int(time.time())
        rec = {
            "task_id": tid,
            "kind": kind,
            "params": self._redact(params),
            "status": status,
            "progress": 0,
            "step_label": "Queued",
            "created_at": now,
            "updated_at": now,
            "logs": [],
            "log_file": None,
            "result": None,
            "error": None,
            "artifacts": [],
            "cancel_requested": False,
        }
        with self._lock:
            self.tasks[tid] = rec
            return {**rec, "logs": [], "artifacts": [], "elapsed_s": 0, "live_log_tail": []}

    def _update_task(
        self,
        tid: str,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        log_line: str | None = None,
        **updates: Any,
    ) -> dict[str, Any]:
        with self._lock:
            rec = self.tasks[tid]
            for k, v in updates.items():
                rec[k] = self._redact(v)
            rec["updated_at"] = int(time.time())
            if log_line:
                ts = time.strftime("%H:%M:%S")
                rec["logs"].append(f"[{ts}] {redact_secrets(log_line, self.extra_secrets)}")
                if len(rec["logs"]) > 200:
                    rec["logs"] = rec["logs"][-200:]
            snap = {**rec, "logs": list(rec["logs"]), "artifacts": list(rec["artifacts"])}
        if on_progress is not None:
            on_progress(snap)
        return snap

    def read_task_log_tail(self, task_id: str, max_lines: int = 20) -> list[str]:
        """Return redacted tail lines combining structured task logs and live log_file on disk."""
        with self._lock:
            rec = self.tasks.get(task_id)
            if not rec:
                return []
            mem_logs = list(rec["logs"])
            log_file = rec.get("log_file")

        combined: list[str] = []
        if log_file and os.path.isfile(log_file):
            try:
                with open(log_file, encoding="utf-8", errors="replace") as f:
                    file_lines = [ln.rstrip("\n") for ln in f.readlines()[-max_lines:]]
                combined.extend(file_lines)
            except OSError:
                pass
        if not combined:
            combined = mem_logs[-max_lines:]
        else:
            for ml in mem_logs[-5:]:
                if ml not in combined:
                    combined.append(ml)
        limit = max(1, min(100, int(max_lines)))
        return [redact_secrets(ln, self.extra_secrets)[:240] for ln in combined[-limit:]]

    def _snapshot(self, rec: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        end = now if rec["status"] in ("queued", "running") else int(rec.get("updated_at") or now)
        elapsed_s = max(0, end - int(rec.get("created_at") or now))
        snap = {
            **rec,
            "logs": list(rec["logs"]),
            "artifacts": list(rec["artifacts"]),
            "elapsed_s": elapsed_s,
        }
        return snap

    def list_tasks(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            items = sorted(self.tasks.values(), key=lambda t: t["created_at"], reverse=True)[:limit]
            snaps = [self._snapshot(t) for t in items]
        for s in snaps:
            s["live_log_tail"] = self.read_task_log_tail(s["task_id"], max_lines=15)
        return snaps

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self.tasks.get(task_id)
            if not rec:
                return None
            snap = self._snapshot(rec)
        snap["live_log_tail"] = self.read_task_log_tail(task_id, max_lines=15)
        return snap

    def cancel_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self.tasks.get(task_id)
            if not rec:
                return None
            rec["cancel_requested"] = True
            if rec["status"] in ("queued", "running"):
                rec["status"] = "cancelled"
                rec["step_label"] = "Cancelled by user"
                rec["updated_at"] = int(time.time())
                rec["logs"].append(f"[{time.strftime('%H:%M:%S')}] Cancel requested")
            return {**rec, "logs": list(rec["logs"]), "artifacts": list(rec["artifacts"])}

    def _validate(self, kind: str, params: dict[str, Any]) -> dict[str, Any]:
        """Validate task parameters up front so callers receive immediate 400/403/404 errors."""
        if kind == "compute.run":
            repo = params.get("repo") or ""
            branch = params.get("branch") or ""
            preset = params.get("preset") or ""
            if not repo or not preset:
                raise ValueError("compute.run requires 'repo', 'branch', and 'preset'")
            if is_protected_branch(branch):
                raise ValueError(f"refusing protected branch '{branch}' for compute.run")
            if preset not in COMPUTE_PRESETS:
                allowed = ", ".join(sorted(COMPUTE_PRESETS))
                raise ValueError(f"unknown compute preset '{preset}' (allowed: {allowed})")
            return {"resolved_dir": self.allowlist.resolve_repo_dir(repo, params.get("repo_dir"))}

        if kind == "sdlc.run":
            repo = params.get("repo") or ""
            issue_slug = params.get("issue_slug") or ""
            if not repo or not issue_slug:
                raise ValueError("sdlc.run requires 'repo' and 'issue_slug'")
            return {"resolved_dir": self.allowlist.resolve_repo_dir(repo, params.get("repo_dir"))}

        if kind == "bug.annotate":
            raw_png = params.get("raw_png") or ""
            if not raw_png:
                raise ValueError("bug.annotate requires 'raw_png'")
            if not os.path.isfile(raw_png):
                raise FileNotFoundError(f"raw_png not found: {raw_png}")
            return {}

        if kind == "mcp.call":
            if not params.get("tool"):
                raise ValueError("mcp.call requires 'tool'")
            return {}

        if kind == "mcp.sequence":
            steps = params.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError("mcp.sequence requires non-empty 'steps' list")
            return {}

        if kind == "android.boot":
            return {}

        if kind == "android.launch_flutter":
            repo = params.get("repo") or ""
            branch = params.get("branch") or ""
            if not repo:
                raise ValueError("android.launch_flutter requires 'repo' and 'branch'")
            if is_protected_branch(branch):
                raise ValueError(f"refusing protected branch '{branch}' for android.launch_flutter")
            return {"resolved_dir": self.allowlist.resolve_repo_dir(repo, params.get("repo_dir"))}

        if kind == "agent.delegate":
            repo = params.get("repo") or ""
            prompt = (params.get("prompt") or "").strip()
            agent = (params.get("agent") or "agy").strip().lower()
            branch = params.get("branch") or ""
            if not repo or not prompt:
                raise ValueError("agent.delegate requires 'repo' and non-empty 'prompt'")
            if agent not in ALLOWED_AGENTS:
                raise ValueError(f"unsupported coding agent '{agent}' (allowed: {sorted(ALLOWED_AGENTS)})")
            if branch and is_protected_branch(branch):
                raise ValueError(f"refusing protected branch '{branch}' for agent.delegate")
            return {"resolved_dir": self.allowlist.resolve_repo_dir(repo, params.get("repo_dir"))}

        if kind == "android.record_steps":
            steps = params.get("steps")
            if not isinstance(steps, list) or not steps:
                raise ValueError("android.record_steps requires non-empty 'steps' list")
            return {}

        if kind == "sleep":
            return {}

        raise ValueError(f"unsupported task kind '{kind}'")

    def _execute_into(
        self,
        tid: str,
        kind: str,
        params: dict[str, Any],
        ctx: dict[str, Any],
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        compute_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        try:
            if kind == "compute.run":
                fn = compute_fn or run_compute_preset
                preset, branch, repo = params["preset"], params["branch"], params["repo"]
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=15,
                    step_label=f"Preparing {preset} on {branch}",
                    log_line=f"Starting compute.run preset={preset} repo={repo} branch={branch}",
                )
                self._update_task(tid, on_progress=on_progress, progress=60, step_label=f"Running {preset}")
                call_kwargs: dict[str, Any] = {
                    "timeout_s": int(params.get("timeout_s", 300)),
                    "extra_secrets": self.extra_secrets,
                }
                if compute_fn is None:
                    log_path = os.path.join(self.logs_dir, f"{tid}.log")
                    self._update_task(tid, log_file=log_path)
                    call_kwargs["log_file"] = log_path
                    fl_bin = resolve_flutter_bin()
                    if fl_bin:
                        fl_dir = os.path.dirname(fl_bin)
                        cur_path = os.environ.get("PATH", "")
                        if fl_dir not in cur_path.split(os.pathsep):
                            call_kwargs["env"] = {"PATH": os.pathsep.join([fl_dir, cur_path])}
                res = fn(ctx["resolved_dir"], branch, preset, **call_kwargs)
                with self._lock:
                    cancelled = bool(self.tasks[tid]["cancel_requested"])
                if cancelled:
                    return self.get_task(tid)  # type: ignore[return-value]
                status = "succeeded" if res.get("ok") else "failed"
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"Completed {preset} ({status})",
                    result=res,
                    log_line=f"Finished {preset} exit={res.get('exit_code')} ok={res.get('ok')}",
                )

            if kind == "sdlc.run":
                resolved_dir = ctx["resolved_dir"]
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=20,
                    step_label=f"Preparing branch for {params['issue_slug']}",
                    log_line=f"Checking out non-protected branch for '{params['issue_slug']}'",
                )
                branch = prepare_branch(resolved_dir, params["issue_slug"])
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    progress=55,
                    step_label=f"Running SDLC stages on {branch}",
                    log_line=f"Branch ready: {branch}",
                )
                res = run_pipeline(resolved_dir, run_integration=bool(params.get("run_integration", False)))
                res["branch"] = branch
                if res.get("ok") and params.get("push", False):
                    self._update_task(tid, on_progress=on_progress, progress=85, step_label=f"Pushing {branch}")
                    res["push"] = push_non_protected(
                        resolved_dir,
                        branch,
                        create_mr=bool(params.get("create_mr", False)),
                        title=params.get("title"),
                    )
                status = "succeeded" if res.get("ok") else "failed"
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"SDLC {status} on {branch}",
                    result=res,
                    log_line=f"SDLC pipeline completed ok={res.get('ok')}",
                )

            if kind == "bug.annotate":
                report = annotate_bug_screenshot(
                    raw_png_path=params["raw_png"],
                    out_dir=self.artifacts_dir,
                    bug_id=params.get("bug_id", tid),
                    label=params.get("label", "Test failure"),
                    bbox=tuple(params["bbox"]) if params.get("bbox") else None,
                    tap_xy=tuple(params["tap_xy"]) if params.get("tap_xy") else None,
                    exception_text=params.get("exception_text", ""),
                    profile=params.get("profile", "iphone15"),
                    extra_secrets=self.extra_secrets,
                )
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="succeeded",
                    progress=100,
                    step_label="Annotated bug screenshot",
                    result=report,
                    artifacts=report.get("artifacts", []),
                    log_line=f"Saved annotated screenshot for bug '{report['bug_id']}'",
                )

            if kind == "mcp.call":
                res = self.mcp_call(params["tool"], params.get("arguments"))
                status = "failed" if res.get("isError") else "succeeded"
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"MCP {params['tool']} ({status})",
                    result=res,
                )

            if kind == "mcp.sequence":
                steps = params["steps"]
                results = []
                status = "succeeded"
                for i, step in enumerate(steps):
                    self._update_task(
                        tid,
                        on_progress=on_progress,
                        status="running",
                        progress=round(100 * i / len(steps)),
                        step_label=f"Step {i + 1}/{len(steps)}: {step['tool']}",
                    )
                    r = self.mcp_call(step["tool"], step.get("arguments"))
                    results.append({"tool": step["tool"], "isError": bool(r.get("isError")), "result": r})
                    if r.get("isError") and params.get("stop_on_error", True):
                        status = "failed"
                        break
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"MCP sequence ({status})",
                    result={"steps": results},
                )

            if kind == "android.boot":
                avd = params.get("avd")
                emu_log = os.path.join(self.state_dir, "emulator.log")
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=25,
                    log_file=emu_log,
                    step_label=f"Booting Android emulator ({avd or 'default'})",
                )
                res = boot_android_emulator(
                    avd=avd,
                    timeout_s=int(params.get("timeout_s", 180)),
                    headless=bool(params.get("headless", False)),
                    log_path=emu_log,
                )
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="succeeded" if res.get("ok") else "failed",
                    progress=100,
                    step_label=f"Android emulator ready ({res.get('device_id')})",
                    result=res,
                )

            if kind == "android.launch_flutter":
                repo, branch = params["repo"], params["branch"]
                log_path = os.path.join(self.logs_dir, f"{tid}.log")
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=20,
                    log_file=log_path,
                    step_label=f"Building & launching {repo} on Android ({branch})",
                )
                res = launch_flutter_android(
                    repo_dir=ctx["resolved_dir"],
                    branch=branch,
                    device_id=params.get("device_id"),
                    timeout_s=int(params.get("timeout_s", 300)),
                    extra_secrets=self.extra_secrets,
                    log_file=log_path,
                )
                status = "succeeded" if res.get("ok") else "failed"
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"Flutter Android {status} ({res.get('device_id')})",
                    result=res,
                )

            if kind == "agent.delegate":
                repo = params["repo"]
                agent = (params.get("agent") or "agy").strip().lower()
                branch = params.get("branch") or None
                log_path = os.path.join(self.logs_dir, f"{tid}.log")
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=20,
                    log_file=log_path,
                    step_label=f"Running {agent} on {repo}" + (f" ({branch})" if branch else ""),
                    log_line=f"Delegating task to agent={agent} repo={repo} branch={branch or 'current'}",
                )
                res = run_coding_agent(
                    repo_dir=ctx["resolved_dir"],
                    prompt=params["prompt"],
                    agent=agent,
                    branch=branch,
                    model=params.get("model"),
                    timeout_s=int(params.get("timeout_s", 300)),
                    extra_secrets=self.extra_secrets,
                    log_file=log_path,
                )
                status = "succeeded" if res.get("ok") else "failed"
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status=status,
                    progress=100,
                    step_label=f"{agent} finished ({status})",
                    result=res,
                    log_line=f"Completed agent={agent} exit={res.get('exit_code')} ok={res.get('ok')}",
                )

            if kind == "android.record_steps":
                steps = params["steps"]
                self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="running",
                    progress=25,
                    step_label=f"Recording {len(steps)} Android interaction steps",
                )
                res = record_android_steps(
                    out_dir=self.artifacts_dir,
                    steps=steps,
                    device_id=params.get("device_id"),
                    max_duration_s=int(params.get("max_duration_s", 60)),
                    bit_rate=int(params.get("bit_rate", 1_500_000)),
                    name=params.get("name", "android_demo"),
                )
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="succeeded" if res.get("ok") else "failed",
                    progress=100,
                    step_label=f"Recorded {res.get('steps_executed', 0)} steps ({res.get('duration_s', 0)}s)",
                    result=res,
                    artifacts=[res["path"]] if res.get("path") else [],
                )

            if kind == "sleep":
                secs = max(1, min(300, int(params.get("seconds", 10))))
                log_path = os.path.join(self.logs_dir, f"{tid}.log")
                self._update_task(tid, status="running", log_file=log_path, step_label=f"Sleeping {secs}s")
                with open(log_path, "a", encoding="utf-8") as lf:
                    elapsed = 0
                    while elapsed < secs:
                        with self._lock:
                            if self.tasks[tid]["cancel_requested"]:
                                return self.get_task(tid)  # type: ignore[return-value]
                        step = min(5, secs - elapsed)
                        time.sleep(step)
                        elapsed += step
                        lf.write(f"heartbeat {elapsed}/{secs}s\n")
                        lf.flush()
                        self._update_task(
                            tid,
                            on_progress=on_progress,
                            progress=round(100 * elapsed / secs),
                            step_label=f"Slept {elapsed}/{secs}s",
                        )
                return self._update_task(
                    tid,
                    on_progress=on_progress,
                    status="succeeded",
                    progress=100,
                    step_label=f"Finished sleep ({secs}s)",
                    result={"slept": secs},
                )

            raise ValueError(f"unsupported task kind '{kind}'")
        except Exception as e:
            return self._update_task(
                tid,
                on_progress=on_progress,
                status="failed",
                progress=100,
                step_label="Failed",
                error=f"{type(e).__name__}: {e}",
                log_line=f"Error: {type(e).__name__}: {e}",
            )

    def run_compute(
        self,
        repo: str,
        branch: str,
        preset: str,
        timeout_s: int = 300,
        repo_dir: str | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
        compute_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        params = {
            "repo": repo,
            "branch": branch,
            "preset": preset,
            "timeout_s": timeout_s,
            "repo_dir": repo_dir,
        }
        ctx = self._validate("compute.run", params)
        rec = self._create_task("compute.run", params)
        return self._execute_into(rec["task_id"], "compute.run", params, ctx, on_progress=on_progress, compute_fn=compute_fn)

    def run_sdlc(
        self,
        repo: str,
        issue_slug: str,
        run_integration: bool = False,
        push: bool = False,
        create_mr: bool = False,
        title: str | None = None,
        repo_dir: str | None = None,
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        params = {
            "repo": repo,
            "issue_slug": issue_slug,
            "run_integration": run_integration,
            "push": push,
            "create_mr": create_mr,
            "title": title,
            "repo_dir": repo_dir,
        }
        ctx = self._validate("sdlc.run", params)
        rec = self._create_task("sdlc.run", params)
        return self._execute_into(rec["task_id"], "sdlc.run", params, ctx, on_progress=on_progress)

    def annotate_bug(
        self,
        raw_png: str,
        bug_id: str,
        label: str,
        bbox: tuple[int, int, int, int] | list[int] | None = None,
        tap_xy: tuple[int, int] | list[int] | None = None,
        exception_text: str = "",
        profile: str = "iphone15",
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        params = {
            "raw_png": raw_png,
            "bug_id": bug_id,
            "label": label,
            "bbox": bbox,
            "tap_xy": tap_xy,
            "exception_text": exception_text,
            "profile": profile,
        }
        ctx = self._validate("bug.annotate", params)
        rec = self._create_task("bug.annotate", params)
        return self._execute_into(rec["task_id"], "bug.annotate", params, ctx, on_progress=on_progress)

    def mcp_list_tools(self) -> list[dict[str, Any]]:
        return self._get_mcp().list_tools()

    def mcp_call(self, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        raw = self._get_mcp().call(tool, arguments or {})
        return compact_mcp_result(raw, self.extra_secrets)

    def execute_sync(
        self,
        kind: str,
        params: dict[str, Any],
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        ctx = self._validate(kind, params)
        rec = self._create_task(kind, params)
        return self._execute_into(rec["task_id"], kind, params, ctx, on_progress=on_progress)

    def submit_async(
        self,
        kind: str,
        params: dict[str, Any],
        on_progress: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        ctx = self._validate(kind, params)
        rec = self._create_task(kind, params, status="queued")
        tid = rec["task_id"]
        snap = self.get_task(tid)  # type: ignore[return-value]
        th = threading.Thread(
            target=self._execute_into,
            args=(tid, kind, params, ctx),
            kwargs={"on_progress": on_progress},
            name=f"worker-{tid}",
            daemon=True,
        )
        th.start()
        return snap  # type: ignore[return-value]
