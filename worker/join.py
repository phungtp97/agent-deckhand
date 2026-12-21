"""`deckhand join <hub api> <code>`: join a hub with a one-time code from its setup page.

The code is traded (over the tailnet) for this worker's own key, which is written to
~/.config/deckhand/worker.secret (0600). Then scripts/worker-install.sh installs the service
with the worker id and repo scope chosen on the setup page. No scp, no shared secret.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SECRET = os.path.expanduser("~/.config/deckhand/worker.secret")


def redeem(api: str, code: str, timeout: float = 15) -> dict[str, Any]:
    u = urlparse(api if "://" in api else f"http://{api}")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise SystemExit(f"bad hub address: {api} (e.g. http://deckhand-hub:8701)")
    base = f"{u.scheme}://{u.hostname}:{u.port or 8701}"
    req = urllib.request.Request(base + "/api/join", data=json.dumps({"code": code}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except ValueError:
            msg = ""
        raise SystemExit(f"the hub refused the code: {msg or e}") from None
    except (urllib.error.URLError, OSError) as e:
        raise SystemExit(f"cannot reach the hub at {base}: {e}. Is Tailscale up on this machine?") from None
    out["hub_host"] = u.hostname
    return out


def write_secret(path: str, secret: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(secret)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def install_args(j: dict[str, Any]) -> list[str]:
    args = ["--hub", j["hub_host"], "--worker-id", j["worker_id"]]
    for r in j.get("allow") or []:
        args += ["--allow-repo", r]
    if j.get("root"):
        args += ["--repos-root", j["root"]]
    return args


def join(api: str, code: str, secret_path: str = DEFAULT_SECRET, service: bool = True,
         run: Callable[..., Any] = subprocess.run) -> int:
    j = redeem(api, code)
    write_secret(secret_path, j["secret"])
    print(f"✅ joined as '{j['worker_id']}'; key saved to {secret_path}")
    args = install_args(j)
    if not service:
        conn = [os.path.join(ROOT, "deckhand"), "connect", "--url", f"ws://{j['hub_host']}:{j.get('worker_port', 8700)}/worker",
                "--worker-id", j["worker_id"]]
        conn += [a for a in args[4:]]
        print("start it with:\n  WORKER_SECRET_FILE=" + secret_path + " " + " ".join(conn))
        return 0
    return int(run([os.path.join(ROOT, "scripts", "worker-install.sh"), *args]).returncode or 0)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - thin wrapper
    import argparse

    ap = argparse.ArgumentParser(prog="deckhand join")
    ap.add_argument("hub")
    ap.add_argument("code")
    ap.add_argument("--no-service", action="store_true")
    a = ap.parse_args(argv)
    return join(a.hub, a.code, service=not a.no_service)


if __name__ == "__main__":
    sys.exit(main())
