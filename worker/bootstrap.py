"""Ephemeral Ed25519 SSH key bootstrap & multi-port (22 -> 443) GitHub/GitLab setup."""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import time
from urllib.parse import urlparse

ALT_443_HOSTS = {
    "gitlab.com": "altssh.gitlab.com",
    "github.com": "ssh.github.com",
}


def parse_repo_host(repo_url: str | None) -> str | None:
    if not repo_url:
        return None
    u = repo_url.strip()
    m = re.match(r"^(?:ssh://)?(?:[^@]+@)?([^:/]+)[:/]", u)
    if "://" in u:
        parsed = urlparse(u)
        return parsed.hostname
    if m:
        return m.group(1)
    return None


def probe_tcp(host: str, port: int, timeout_s: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def choose_ssh_port(host: str, probe_fn=probe_tcp) -> tuple[str, int]:
    """Try standard TCP port 22 first, falling back to port 443 for GitLab/GitHub."""
    if probe_fn(host, 22):
        return host, 22
    alt = ALT_443_HOSTS.get(host.lower())
    if alt and probe_fn(alt, 443):
        return alt, 443
    return host, 22


def bootstrap_ssh(
    state_dir: str,
    worker_id: str,
    repo_url: str | None = None,
    rotate: bool = False,
    probe_port: bool = False,
) -> dict:
    """Generate/reuse worker Ed25519 keypair and return ONLY public metadata (never private key)."""
    ssh_dir = os.path.join(state_dir, "ssh")
    os.makedirs(ssh_dir, exist_ok=True)
    os.chmod(ssh_dir, 0o700)

    key_path = os.path.join(ssh_dir, f"{worker_id}_ed25519")
    pub_path = f"{key_path}.pub"

    if rotate:
        for p in (key_path, pub_path):
            if os.path.exists(p):
                os.remove(p)

    if not os.path.exists(key_path) or not os.path.exists(pub_path):
        subprocess.run(
            [
                "ssh-keygen",
                "-t",
                "ed25519",
                "-N",
                "",
                "-C",
                f"remote-worker:{worker_id}",
                "-f",
                key_path,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    os.chmod(key_path, 0o600)

    with open(pub_path, encoding="utf-8") as f:
        pub_key = f.read().strip()
    fp_out = subprocess.check_output(
        ["ssh-keygen", "-lf", pub_path], text=True, stderr=subprocess.PIPE
    ).strip()
    fingerprint = fp_out.split()[1] if len(fp_out.split()) >= 2 else fp_out

    host = parse_repo_host(repo_url)
    target_host, port = (choose_ssh_port(host) if (host and probe_port) else (host, 22))

    cfg_path = os.path.join(ssh_dir, "config")
    known_hosts = os.path.join(ssh_dir, "known_hosts")
    if host:
        lines = [
            f"Host {host}",
            f"  HostName {target_host}",
            f"  Port {port}",
            "  User git",
            f"  IdentityFile {key_path}",
            "  IdentitiesOnly yes",
            f"  UserKnownHostsFile {known_hosts}",
            "  StrictHostKeyChecking accept-new",
        ]
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        os.chmod(cfg_path, 0o600)

    return {
        "worker_id": worker_id,
        "ssh_public_key": pub_key,
        "fingerprint": fingerprint,
        "repo_host": host,
        "ssh_hostname": target_host,
        "ssh_port": port if host else None,
        "ssh_config_path": cfg_path if host else None,
        "created_at": int(time.time()),
    }


def main():
    ap = argparse.ArgumentParser(description="Bootstrap ephemeral Ed25519 SSH key for remote-worker")
    ap.add_argument("--state-dir", default=os.path.expanduser("~/.local/share/remote-worker"))
    ap.add_argument("--worker-id", required=True)
    ap.add_argument("--repo-url")
    ap.add_argument("--rotate", action="store_true")
    ap.add_argument("--probe", action="store_true")
    a = ap.parse_args()
    info = bootstrap_ssh(a.state_dir, a.worker_id, a.repo_url, rotate=a.rotate, probe_port=a.probe)
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
