# Worker ⇄ Orchestrator Protocol v1.1

Transport: one outbound-only WebSocket (text frames, JSON). **The worker always dials out**; it opens no listening ports to the internet.

## 1. Handshake (mutual HMAC-SHA256, secret never on the wire)
```
O→W  {type:"challenge", nonce}
W→O  {type:"hello", worker_id, session_id, cnonce, proof=HMAC(secret, nonce|worker_id|session_id),
      running_tasks:[…], finished_tasks:[…], reconnects}
O→W  {type:"welcome", resumed:bool, worker_acked_seq:N, proof=HMAC(secret, "orch"|cnonce)}
W→O  {type:"register", worker_id, capabilities:{worker_version, hostname, os, python, mode,
      ssh_public_key, ssh_fingerprint, task_kinds, rpc_methods, mcp_tools:[16 names],
      features:{display,gpu,kvm,streaming}, resources:{…}}}
```
Bad proof → close `4401`. Secret comes from `WORKER_SECRET` / `WORKER_SECRET_FILE` only.

## 2. Worker → Orchestrator
| type | fields | delivery |
|---|---|---|
| `heartbeat` | ts, seq, running_tasks, resources{cpu_percent, load1, ncpu, mem_cgroup_current_mib, mem_limit_mib, subtree_rss_mib, disk_free_gib} | best effort |
| `log` | seq, level, message (redacted), fields{} | sequenced, replayable |
| `task.started` / `task.progress{percent,message}` / `task.result{status,result}` | seq, task_id | sequenced, replayable |
| `checkpoint` | seq, task_id, branch (non-protected), head_sha, summary, completed_steps, pending_steps, needs_native_validation | sequenced, replayable |
| `artifact` | seq, task_id, kind, path, sha256, profile, uat_mode, width, height | sequenced, replayable |
| `rpc.result` | id, result \| error, latency_ms | best effort |

Normalized `status`: `succeeded | failed | cancelled | blocked_quota | checkpointed`.

## 3. Orchestrator → Worker
| type | fields |
|---|---|
| `task.submit` | task_id, kind, params |
| `task.cancel` | task_id |
| `rpc` | id, method ∈ `mcp.list_tools`, `mcp.call{name,arguments}`, `worker.status`; params |
| `ack` | seq (worker may drop buffered events ≤ seq) |
| `shutdown` | – |

Task kinds: `sleep{seconds}`, `mcp.call{tool,arguments}`, `mcp.sequence{steps[],stop_on_error}`, `sdlc.run{repo_dir,issue_slug,create_mr,title,run_integration}`, `compute.run{repo_dir,branch,preset,timeout_s}`, `bug.annotate{raw_png,out_dir,bug_id,label,bbox,tap_xy,exception_text,profile}`, `stream.start{display,port,fps,scale,relay_url,token}`, `stream.stop{stream_id}`, `control.lease{action:"acquire"|"release",stream_id}`.

Allowlisted `compute.run` presets (fixed commands, no shell strings; they still run the repo's own test/build code, see README "Trust model"): `flutter_test`, `flutter_analyze`, `flutter_build_linux`, `flutter_integration_linux`, `cargo_test`, `cargo_clippy`, `pytest`, `npm_test`.

## 4. Session recovery & Redaction rules
* `session_id` and last `seq` persist in `STATE_DIR/<worker_id>.session.json`.
* Every sequenced event stays in a ring buffer (5000) until acked. After reconnect, `welcome.worker_acked_seq` trims it and the rest is re-sent with `replayed:true`.
* All outbound logs, task results, and checkpoints pass through `guards.redact_secrets` before emission.
* Satellite workers are blocked from pushing/merging into protected branches (`main`, `master`, `develop`, `prod`, `production`, `release/*`, `hotfix/*`).

## 5. Outbound / Local Media Streaming & Control Lease (`stream/streamer.py`)
* Binary frame: `u8 type=1 | u32 id | f64 capture_ts | f64 encode_ms | u16 w | u16 h | u8 quality | JPEG` (26-byte header, big-endian).
* Client JSON: `config{fps,scale,quality,adaptive,mode,suppress_dups}`, `ack{id}`, `lease.acquire`, `lease.release`, `tap{nx,ny}`, `swipe{nx1,ny1,nx2,ny2,ms}`, `scroll{nx,ny,dy}`, `text{s}`, `key{k}`, `snap`, `ping`.
* Server JSON: `hello`, `stats` (1 Hz), `lease{owner,by}`, `progress{step,total,label,status}`, `input_done{id,kind,ms}`, `input_rejected{reason,owner}`, `pong`.
* **Read-Only default:** `lease_owner = "agent"`. Remote input is rejected unless a viewer holds the active `human` lease (auto-released on disconnect or idle timeout).
* Supports `--relay-url wss://...` outbound media streaming (zero inbound ports) as well as local `127.0.0.1` loopback mode.
