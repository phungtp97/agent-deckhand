"""Worker MCP tools: schemas and one dispatcher shared by `deckhand serve` and the hub connector."""
from __future__ import annotations

import json
from typing import Any

from worker.android import (
    ALLOWED_INTERACT_ACTIONS,
    android_interact,
    capture_android_screenshot,
    dump_android_ui_tree,
    list_android_devices,
    record_android_steps,
    start_android_screenrecord,
    stop_android_screenrecord,
)
from worker.compute import COMPUTE_PRESETS
from worker.delegate import ALLOWED_AGENTS
from worker.executor import LocalTaskManager
from worker.guards import redact_secrets
from worker.repo_ops import (
    ALLOWED_GIT_ACTIONS,
    repo_apply_patch,
    repo_git_op,
    repo_list_files,
    repo_read_file,
    repo_write_file,
)

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "worker_health",
        "description": "Return remote worker host, CPU/RAM usage, full capacity (SDKs, coding agents, online Android devices, discovered repos), workspace mode, and compute presets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "run_compute",
        "description": "Run an allowlisted compute/build/test preset on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Allowlisted repository slug or URL"},
                "branch": {"type": "string", "description": "Non-protected git branch (never main/master/develop)"},
                "preset": {"type": "string", "enum": sorted(COMPUTE_PRESETS)},
                "timeout_s": {"type": "integer", "default": 300},
                "repo_dir": {"type": "string", "description": "Optional explicit repo path within workspace_root"},
                "wait": {"type": "boolean", "default": False, "description": "Wait synchronously if true; defaults to async task_id for fast response (<1s)."},
            },
            "required": ["repo", "branch", "preset"],
        },
    },
    {
        "name": "run_sdlc",
        "description": "Run structured Flutter/Dart SDLC verification (pub get, build_runner, analyze, test) on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "issue_slug": {"type": "string"},
                "run_integration": {"type": "boolean", "default": False},
                "push": {"type": "boolean", "default": False},
                "create_mr": {"type": "boolean", "default": False},
                "title": {"type": "string"},
                "repo_dir": {"type": "string"},
                "wait": {"type": "boolean", "default": False, "description": "Wait synchronously if true; defaults to async task_id for fast response (<1s)."},
            },
            "required": ["repo", "issue_slug"],
        },
    },
    {
        "name": "annotate_bug",
        "description": "Draw visual red callout markers & metadata strip on a screenshot for bug reporting.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_png": {"type": "string"},
                "bug_id": {"type": "string"},
                "label": {"type": "string"},
                "bbox": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                "tap_xy": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                "exception_text": {"type": "string"},
                "profile": {"type": "string", "default": "iphone15"},
            },
            "required": ["raw_png", "bug_id", "label"],
        },
    },
    {
        "name": "task_status",
        "description": "Inspect one task by task_id (includes elapsed_s and live_log_tail from disk for slow tasks), or omit task_id to list recent tasks.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
        },
    },
    {
        "name": "dashboard_view",
        "description": "Switch the active worker tab or task page on the pinned Discord live status dashboard.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker_id": {"type": "string", "description": "Optional worker tab ID to display."},
                "page": {"type": "integer", "minimum": 1, "description": "Optional task list page number (1-indexed)."},
            },
        },
    },
    {
        "name": "flutter_mcp_tools",
        "description": "List all 16 Flutter Mobile MCP tools available on this worker.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "flutter_mcp_call",
        "description": "Call one of the 16 Flutter Mobile MCP tools (launch_app, tap, screenshot, find_element, etc.).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {"type": "string"},
                "arguments": {"type": "object", "default": {}},
            },
            "required": ["tool"],
        },
    },
    {
        "name": "android_devices",
        "description": "List installed Android AVDs, online emulator/device IDs, and resolved Flutter/Android SDK paths.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "android_boot",
        "description": "Boot an Android emulator (returns immediately if already running; async task_id by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "avd": {"type": "string", "description": "Optional AVD name (defaults to first installed AVD)."},
                "headless": {"type": "boolean", "default": False},
                "timeout_s": {"type": "integer", "default": 180},
                "wait": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "android_launch_flutter",
        "description": "Build debug APK, install, and launch a Flutter repo on an Android emulator (non-protected branch only; async task_id by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "branch": {"type": "string"},
                "device_id": {"type": "string"},
                "repo_dir": {"type": "string"},
                "timeout_s": {"type": "integer", "default": 300},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["repo", "branch"],
        },
    },
    {
        "name": "android_ui_tree",
        "description": "Dump live Android UI widget tree (text, content_desc, resource_id, bounds, center_x, center_y).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "max_nodes": {"type": "integer", "default": 80},
            },
        },
    },
    {
        "name": "android_interact",
        "description": "Send an allowlisted input gesture (tap, swipe, text, keyevent) to an online Android device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": sorted(ALLOWED_INTERACT_ACTIONS)},
                "device_id": {"type": "string"},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
                "x2": {"type": "integer"},
                "y2": {"type": "integer"},
                "text": {"type": "string"},
                "keycode": {"type": "string"},
                "duration_ms": {"type": "integer", "default": 250},
            },
            "required": ["action"],
        },
    },
    {
        "name": "android_screenshot",
        "description": "Capture a live screenshot from the Android device/emulator and return metadata + JPEG image block. Optionally post straight to Discord.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device_id": {"type": "string"},
                "name": {"type": "string", "default": "android_screen"},
                "max_width": {"type": "integer", "default": 540},
                "post_to_discord": {"type": "boolean", "default": False},
                "caption": {"type": "string"},
            },
        },
    },
    {
        "name": "repo_list",
        "description": "List discovered repositories (when 'repo' is omitted) or list files inside a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Optional repository name; omit to list available repos."},
                "subdir": {"type": "string", "default": ""},
                "max_entries": {"type": "integer", "default": 200},
                "repo_dir": {"type": "string"},
            },
        },
    },
    {
        "name": "repo_read",
        "description": "Read a UTF-8 file inside a repository with optional line range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "path": {"type": "string"},
                "start_line": {"type": "integer", "default": 1},
                "end_line": {"type": "integer"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "path"],
        },
    },
    {
        "name": "repo_write",
        "description": "Atomically write a file inside a repository on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "path": {"type": "string"},
                "content": {"type": "string"},
                "branch": {"type": "string"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "path", "content"],
        },
    },
    {
        "name": "repo_patch",
        "description": "Validate (`git apply --check`) and apply a unified diff patch inside a repository on a non-protected branch.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "patch": {"type": "string"},
                "branch": {"type": "string"},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "patch"],
        },
    },
    {
        "name": "repo_git",
        "description": "Run an allowlisted git operation (status, diff, log, checkout, commit) in a repository.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "action": {"type": "string", "enum": sorted(ALLOWED_GIT_ACTIONS)},
                "branch": {"type": "string"},
                "message": {"type": "string"},
                "paths": {"type": "array", "items": {"type": "string"}},
                "repo_dir": {"type": "string"},
            },
            "required": ["repo", "action"],
        },
    },
    {
        "name": "delegate_agent",
        "description": "Delegate a complex coding/debugging task to an installed CLI agent (agy/Gemini, codex, or claude) on a non-protected branch. Async task_id by default.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "prompt": {"type": "string"},
                "agent": {"type": "string", "enum": sorted(ALLOWED_AGENTS), "default": "agy"},
                "branch": {"type": "string"},
                "model": {"type": "string"},
                "timeout_s": {"type": "integer", "default": 300},
                "repo_dir": {"type": "string"},
                "wait": {"type": "boolean", "default": False},
            },
            "required": ["repo", "prompt"],
        },
    },
    {
        "name": "android_screenrecord",
        "description": "Record MP4 video from an Android device/emulator (start, stop, or record_steps) and optionally upload directly to Discord.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["start", "stop", "record_steps"]},
                "recording_id": {"type": "string"},
                "device_id": {"type": "string"},
                "max_duration_s": {"type": "integer", "default": 45},
                "bit_rate": {"type": "integer", "default": 1500000},
                "size": {"type": "string"},
                "name": {"type": "string", "default": "android_rec"},
                "steps": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "For action='record_steps': list of android_interact dicts (optional delay_ms).",
                },
                "post_to_discord": {"type": "boolean", "default": True},
                "caption": {"type": "string"},
                "wait": {"type": "boolean", "default": True},
            },
            "required": ["action"],
        },
    },
]


def call_tool(manager: LocalTaskManager, name: str, args: dict[str, Any], dashboard: Any = None) -> dict[str, Any]:
    """Run one worker MCP tool; shared by `serve` (HTTP MCP) and the hub connector (`tool.call`)."""
    try:
        if name == "worker_health":
            data: Any = manager.health()
            is_err = False
        elif name == "run_compute":
            params = {
                "repo": args["repo"],
                "branch": args["branch"],
                "preset": args["preset"],
                "timeout_s": int(args.get("timeout_s", 300)),
                "repo_dir": args.get("repo_dir"),
            }
            if bool(args.get("wait", False)):
                data = manager.run_compute(**params)
                is_err = data.get("status") != "succeeded"
            else:
                queued = manager.submit_async("compute.run", params)
                data = {
                    "task_id": queued["task_id"],
                    "kind": queued["kind"],
                    "status": queued["status"],
                    "poll_tool": "task_status",
                }
                is_err = False
        elif name == "run_sdlc":
            params = {
                "repo": args["repo"],
                "issue_slug": args["issue_slug"],
                "run_integration": bool(args.get("run_integration", False)),
                "push": bool(args.get("push", False)),
                "create_mr": bool(args.get("create_mr", False)),
                "title": args.get("title"),
                "repo_dir": args.get("repo_dir"),
            }
            if bool(args.get("wait", False)):
                data = manager.run_sdlc(**params)
                is_err = data.get("status") != "succeeded"
            else:
                queued = manager.submit_async("sdlc.run", params)
                data = {
                    "task_id": queued["task_id"],
                    "kind": queued["kind"],
                    "status": queued["status"],
                    "poll_tool": "task_status",
                }
                is_err = False
        elif name == "annotate_bug":
            data = manager.annotate_bug(
                raw_png=args["raw_png"],
                bug_id=args["bug_id"],
                label=args["label"],
                bbox=args.get("bbox"),
                tap_xy=args.get("tap_xy"),
                exception_text=args.get("exception_text", ""),
                profile=args.get("profile", "iphone15"),
            )
            is_err = data.get("status") != "succeeded"
        elif name == "task_status":
            tid = args.get("task_id")
            if tid:
                found = manager.get_task(tid)
                if found is None:
                    data, is_err = {"error": f"task '{tid}' not found"}, True
                else:
                    data, is_err = found, False
            else:
                data, is_err = {"tasks": manager.list_tasks()}, False
        elif name == "flutter_mcp_tools":
            data, is_err = {"tools": manager.mcp_list_tools()}, False
        elif name == "flutter_mcp_call":
            data = manager.mcp_call(args["tool"], args.get("arguments"))
            is_err = bool(data.get("isError"))
        elif name == "android_devices":
            data, is_err = list_android_devices(), False
        elif name == "android_boot":
            params = {
                "avd": args.get("avd"),
                "headless": bool(args.get("headless", False)),
                "timeout_s": int(args.get("timeout_s", 180)),
            }
            if bool(args.get("wait", False)):
                data = manager.execute_sync("android.boot", params)
                is_err = data.get("status") != "succeeded"
            else:
                queued = manager.submit_async("android.boot", params)
                data = {"task_id": queued["task_id"], "kind": queued["kind"], "status": queued["status"], "poll_tool": "task_status"}
                is_err = False
        elif name == "android_launch_flutter":
            params = {
                "repo": args["repo"],
                "branch": args["branch"],
                "device_id": args.get("device_id"),
                "repo_dir": args.get("repo_dir"),
                "timeout_s": int(args.get("timeout_s", 300)),
            }
            if bool(args.get("wait", False)):
                data = manager.execute_sync("android.launch_flutter", params)
                is_err = data.get("status") != "succeeded"
            else:
                queued = manager.submit_async("android.launch_flutter", params)
                data = {"task_id": queued["task_id"], "kind": queued["kind"], "status": queued["status"], "poll_tool": "task_status"}
                is_err = False
        elif name == "android_ui_tree":
            data = dump_android_ui_tree(device_id=args.get("device_id"), max_nodes=int(args.get("max_nodes", 80)))
            is_err = False
        elif name == "android_interact":
            data = android_interact(
                action=args["action"],
                device_id=args.get("device_id"),
                x=args.get("x"),
                y=args.get("y"),
                x2=args.get("x2"),
                y2=args.get("y2"),
                text=args.get("text"),
                keycode=args.get("keycode"),
                duration_ms=int(args.get("duration_ms", 250)),
            )
            is_err = False
        elif name == "android_screenshot":
            shot = capture_android_screenshot(
                out_dir=manager.artifacts_dir,
                device_id=args.get("device_id"),
                name=args.get("name", "android_screen"),
                max_width=int(args.get("max_width", 540)),
            )
            if bool(args.get("post_to_discord", False)) and dashboard is not None:
                cap = redact_secrets(
                    str(args.get("caption") or f"Android screenshot (`{shot['artifact_name']}`)"),
                    manager.extra_secrets,
                )
                sent = dashboard.rest.send_raw_payload(
                    dashboard.channel_id,
                    {"content": cap},
                    files=[shot["path"]],
                    timeout_s=30.0,
                )
                shot["discord_message_id"] = str(sent.get("id") or "")
            b64 = shot.pop("base64_data")
            meta_txt = redact_secrets(json.dumps(shot, ensure_ascii=False), manager.extra_secrets)
            return {
                "content": [
                    {"type": "text", "text": meta_txt},
                    {"type": "image", "data": b64, "mimeType": shot["mime"]},
                ],
                "isError": False,
            }
        elif name == "repo_list":
            repo = (args.get("repo") or "").strip()
            if not repo:
                data = {
                    "workspace_mode": "open_workspace" if manager.allowlist.open_workspace else "allowlist",
                    "repos": manager.allowlist.discover_repos(),
                }
            else:
                rdir = manager.allowlist.resolve_repo_dir(repo, args.get("repo_dir"))
                data = repo_list_files(
                    rdir,
                    subdir=args.get("subdir", ""),
                    max_entries=int(args.get("max_entries", 200)),
                )
            is_err = False
        elif name == "repo_read":
            rdir = manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
            data = repo_read_file(
                rdir,
                path=args["path"],
                start_line=int(args.get("start_line", 1)),
                end_line=int(args["end_line"]) if args.get("end_line") is not None else None,
                extra_secrets=manager.extra_secrets,
            )
            is_err = False
        elif name == "repo_write":
            rdir = manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
            data = repo_write_file(
                rdir,
                path=args["path"],
                content=args["content"],
                branch=args.get("branch"),
            )
            is_err = False
        elif name == "repo_patch":
            rdir = manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
            data = repo_apply_patch(
                rdir,
                patch=args["patch"],
                branch=args.get("branch"),
                extra_secrets=manager.extra_secrets,
            )
            is_err = False
        elif name == "repo_git":
            rdir = manager.allowlist.resolve_repo_dir(args["repo"], args.get("repo_dir"))
            data = repo_git_op(
                rdir,
                action=args["action"],
                branch=args.get("branch"),
                message=args.get("message"),
                paths=args.get("paths"),
                extra_secrets=manager.extra_secrets,
            )
            is_err = False
        elif name == "delegate_agent":
            params = {
                "repo": args["repo"],
                "prompt": args["prompt"],
                "agent": args.get("agent", "agy"),
                "branch": args.get("branch"),
                "model": args.get("model"),
                "timeout_s": int(args.get("timeout_s", 300)),
                "repo_dir": args.get("repo_dir"),
            }
            if bool(args.get("wait", False)):
                data = manager.execute_sync("agent.delegate", params)
                is_err = data.get("status") != "succeeded"
            else:
                queued = manager.submit_async("agent.delegate", params)
                data = {
                    "task_id": queued["task_id"],
                    "kind": queued["kind"],
                    "status": queued["status"],
                    "poll_tool": "task_status",
                }
                is_err = False
        elif name == "android_screenrecord":
            act = (args.get("action") or "").strip().lower()
            post_dc = bool(args.get("post_to_discord", True))
            caption = args.get("caption")
            if act == "start":
                data = start_android_screenrecord(
                    device_id=args.get("device_id"),
                    max_duration_s=int(args.get("max_duration_s", 45)),
                    bit_rate=int(args.get("bit_rate", 1_500_000)),
                    size=args.get("size"),
                    name=args.get("name", "android_rec"),
                )
                is_err = False
            elif act == "stop":
                res = stop_android_screenrecord(
                    out_dir=manager.artifacts_dir,
                    recording_id=args.get("recording_id"),
                )
                if post_dc and dashboard is not None:
                    cap = redact_secrets(
                        str(caption or f"Android screen recording (`{res['artifact_name']}`, {res['duration_s']}s)"),
                        manager.extra_secrets,
                    )
                    sent = dashboard.rest.send_raw_payload(
                        dashboard.channel_id,
                        {"content": cap},
                        files=[res["path"]],
                        timeout_s=60.0,
                    )
                    res["discord_message_id"] = str(sent.get("id") or "")
                data, is_err = res, False
            elif act == "record_steps":
                steps = args.get("steps") or []
                want_wait = bool(args.get("wait", True))
                if want_wait and isinstance(steps, list) and len(steps) <= 20:
                    res = record_android_steps(
                        out_dir=manager.artifacts_dir,
                        steps=steps,
                        device_id=args.get("device_id"),
                        max_duration_s=int(args.get("max_duration_s", 60)),
                        bit_rate=int(args.get("bit_rate", 1_500_000)),
                        name=args.get("name", "android_demo"),
                    )
                    if post_dc and dashboard is not None:
                        cap = redact_secrets(
                            str(caption or f"Android demo recording (`{res['artifact_name']}`, {res['steps_executed']} steps, {res['duration_s']}s)"),
                            manager.extra_secrets,
                        )
                        sent = dashboard.rest.send_raw_payload(
                            dashboard.channel_id,
                            {"content": cap},
                            files=[res["path"]],
                            timeout_s=60.0,
                        )
                        res["discord_message_id"] = str(sent.get("id") or "")
                    data, is_err = res, False
                else:
                    queued = manager.submit_async(
                        "android.record_steps",
                        {
                            "steps": steps,
                            "device_id": args.get("device_id"),
                            "max_duration_s": int(args.get("max_duration_s", 60)),
                            "bit_rate": int(args.get("bit_rate", 1_500_000)),
                            "name": args.get("name", "android_demo"),
                        },
                    )
                    data = {
                        "task_id": queued["task_id"],
                        "kind": queued["kind"],
                        "status": queued["status"],
                        "poll_tool": "task_status",
                    }
                    is_err = False
            else:
                raise ValueError(f"unsupported screenrecord action '{act}' (allowed: start, stop, record_steps)")
        elif name == "dashboard_view":
            if dashboard is None:
                data, is_err = {"error": "Discord live dashboard is not enabled on this server"}, True
            else:
                data = dashboard.set_view(
                    worker_id=args.get("worker_id"),
                    page=int(args["page"]) if args.get("page") is not None else None,
                )
                is_err = False
        else:
            data, is_err = {"error": f"unknown MCP tool '{name}'"}, True
    except Exception as e:
        msg = redact_secrets(f"{type(e).__name__}: {e}", manager.extra_secrets)
        data, is_err = {"error": msg}, True

    txt = redact_secrets(json.dumps(data, ensure_ascii=False), manager.extra_secrets)
    return {"content": [{"type": "text", "text": txt}], "isError": is_err}
