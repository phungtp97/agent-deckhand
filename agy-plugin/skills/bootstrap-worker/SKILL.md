---
name: bootstrap-worker
description: Clone/verify remote-worker, run idempotent Linux/Flutter/Xvfb install, and output the worker's ephemeral SSH public key without exposing private keys.
---

# Bootstrap `remote-worker`

1. Verify `remote-worker` is present (or clone the user-specified `remote-worker` repository URL).
2. Run `bash scripts/install.sh` (pins Flutter SDK and Python dependencies idempotently).
3. Generate the worker's ephemeral Ed25519 SSH key and SSH config (auto-probing port 22 with fallback to 443):
   ```sh
   python3 -m worker.bootstrap --worker-id "${WORKER_ID:-agy-worker}" --repo-url "<REPO_URL>" --probe
   ```
4. Return **only** `ssh_public_key`, `fingerprint`, and `ssh_port` to the user or `agent-pool`. Never read or print the private key file.
