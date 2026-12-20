# remote-worker Guardrails

- Never push or merge into protected branches (`main`, `master`, `develop`, `prod`, `production`, `release/*`, `hotfix/*`). Always work on `agent/*` or `wip/*`.
- Never store or request production keys or signing certificates. Load only mock `.env.dev` / `.env.debug` values.
- Always label Linux Flutter UI runs `uat_mode: "simulated-linux"` and flag `needs_native_validation` when changes touch `ios/`, `android/`, `macos/`, `pubspec.lock`, or `signing/`.
