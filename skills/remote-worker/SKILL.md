---
name: remote-worker
description: Offload heavy builds, test suites, Flutter UI/UAT checks, and bug screenshot annotation from a local AI coding agent to a remote-worker over MCP while keeping your primary coding loop on your local machine.
---

# Remote Worker Delegation

Use this skill whenever the user asks to run builds, tests, lints, SDLC checks, or Flutter UI interactions on a remote Linux VM (`remote-worker`), or when local compute/display tools (Xvfb, Flutter Linux, Docker, multi-core builds) are heavier than needed locally.

## Capability-First Principles

1. **Inspect capacity first.** Call `worker_health` (Standalone) or `list_remote_workers` (Attached to `agent-pool`) to see host CPU/RAM, installed SDKs (`flutter`, `adb`, `emulator`, `cargo`, `git`), installed coding agents (`agy`, `codex`, `claude`), online Android devices, `workspace_mode` (`open_workspace` or `allowlist`), and discovered repos.
2. **Non-protected branches only.** Always work on a feature/agent branch (`feat/...`, `agent/...`, `wip/...`). **Never** write, commit, push, or run compute presets on `main`, `master`, `develop`, `prod`, `production`, `release/*`, or `hotfix/*`.
3. **Never copy production secrets.** Workers may only hold `.env.dev` / `.env.debug` values. Do not pass live keys, tokens, or signing certs to the worker.
4. **Respect native validation boundaries.** Simulated Linux UI tests report `uat_mode: "simulated-linux"`. When `needs_native_validation` is `true` (changes in `ios/`, `android/`, `macos/`, `signing/`, `pubspec.lock`, `Podfile.lock`, keystores), explicitly tell the user that real macOS / device verification is still required before release.

## Composable Primitives

1. **Workspace & capacity:**
   - Run `remote-worker serve --repos-root <dir>` (or `REPOS_ROOT=<dir>`) for auto-discovery without manually listing `--allow-repo` entries.
   - Call `worker_health` or `repo_list` (without `repo`) to inspect available repositories and tools.
2. **Direct code editing (fast, great for small/medium changes):**
   - `repo_list` (with `repo`), `repo_read`, `repo_write`, `repo_patch` (`git apply`), and `repo_git` (`status`, `diff`, `log`, `checkout`, `commit`).
3. **Delegate complex reasoning / multi-file edits:**
   - `delegate_agent` invokes an installed coding CLI (`agy`, `codex`, or `claude`) asynchronously on a non-protected branch and streams live logs to `task_status`.
4. **Build, test, and mobile UAT:**
   - **Build / Test preset:** call `run_compute` with `repo`, `branch`, and a preset (`flutter_test`, `flutter_analyze`, `flutter_build_linux`, `flutter_integration_linux`, `cargo_test`, `cargo_clippy`, `pytest`, `npm_test`).
   - **Structured 5-stage Flutter/Dart SDLC:** call `run_sdlc` with `repo` and `issue_slug` (optional `run_integration=true`).
   - **Interactive Flutter UI:** call `flutter_mcp_tools` once, then drive the running app via `flutter_mcp_call`.
   - **Android real device / emulator:** `android_devices`, `android_boot`, `android_launch_flutter`, `android_ui_tree`, `android_interact`, `android_screenshot` (supports `post_to_discord=true`), and `android_screenrecord` (`start`, `stop`, or `record_steps` with MP4 upload to Discord).
   - **Failure annotation:** if a visual assertion fails, call `annotate_bug` with `raw_png`, `bug_id`, `label`, and `bbox`/`tap_xy`.
5. **Async check-ins:**
   - Long-running tools (`run_compute`, `run_sdlc`, `android_boot`, `android_launch_flutter`, `delegate_agent`) return a `task_id` immediately; poll `task_status` (includes `elapsed_s` and `live_log_tail`).

## Local `.mcp.json` Setup Templates

### Option A — Standalone Worker (`remote-worker serve` over Tailscale or SSH tunnel)

```json
{
  "mcpServers": {
    "remote-worker": {
      "type": "http",
      "url": "http://127.0.0.1:8701/mcp",
      "headers": {
        "Authorization": "Bearer <YOUR_WORKER_TOKEN>"
      }
    }
  }
}
```

### Option B — Attached via `agent-pool` Control Plane (`delegate_mcp.py`)

```json
{
  "mcpServers": {
    "agent-pool-delegate": {
      "command": "python3",
      "args": ["/path/to/agent-pool/bridges/discord/delegate_mcp.py"],
      "env": {
        "DELEGATE_URL": "http://127.0.0.1:8701"
      }
    }
  }
}
```
