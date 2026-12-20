"""Security and SDLC safety guards for remote-worker."""
from __future__ import annotations

import os
import re
from typing import Iterable

PROTECTED_EXACT = {"", "main", "master", "develop", "prod", "production"}
PROTECTED_PREFIXES = ("release/", "hotfix/")

NATIVE_MARKERS = (
    "pubspec.lock",
    "podfile.lock",
    ".mobileprovision",
    ".jks",
    ".p12",
    ".keystore",
)
NATIVE_DIRS = ("ios/", "android/", "macos/", "signing/", "release/")

PROD_KEY_BLOCK_PATTERNS = (
    re.compile(r"(^|_)PROD(_|$)", re.IGNORECASE),
    re.compile(r"^LIVE_STRIPE", re.IGNORECASE),
    re.compile(r"PRIVATE_KEY", re.IGNORECASE),
    re.compile(r"^PRODUCTION_", re.IGNORECASE),
)

TOKEN_PREFIXES = ("glpat-", "ghp_", "gho_", "ghu_", "ghs_", "github_pat_", "sk-")


def is_protected_branch(branch: str) -> bool:
    """Return True if `branch` is protected and must never be pushed/merged by workers."""
    b = branch.strip()
    if b.startswith("refs/heads/"):
        b = b[len("refs/heads/") :]
    b = b.lower()
    return b in PROTECTED_EXACT or any(b.startswith(p) for p in PROTECTED_PREFIXES)


def needs_native_validation(paths: Iterable[str]) -> bool:
    """Return True if changed paths require real macOS/device validation (D9A)."""
    for raw in paths:
        p = raw.strip().lower()
        if not p:
            continue
        if any(p.startswith(d) or f"/{d}" in p for d in NATIVE_DIRS):
            return True
        if any(p.endswith(m) for m in NATIVE_MARKERS):
            return True
    return False


def redact_secrets(text: str, extra_values: Iterable[str] = ()) -> str:
    """Mask runtime `.env.dev` values, PEM private key blocks, Bearer headers, and known token prefixes."""
    if not text:
        return text
    out = text

    for raw_val in extra_values:
        val = raw_val.strip()
        if len(val) >= 4:
            out = out.replace(val, "[REDACTED]")

    # Mask PEM private key blocks.
    while "-----BEGIN " in out:
        start = out.find("-----BEGIN ")
        end_hdr = out.find("-----END ", start)
        if end_hdr == -1:
            out = out[:start] + "[REDACTED_PRIVATE_KEY]"
            break
        first_dash = out.find("-----", end_hdr)
        second_dash = out.find("-----", first_dash + 5) if first_dash != -1 else -1
        tail = second_dash + 5 if second_dash != -1 else len(out)
        out = out[:start] + "[REDACTED_PRIVATE_KEY]" + out[tail:]

    # Mask token prefixes and Bearer <token> word-by-word per line.
    redacted_lines: list[str] = []
    for line in out.splitlines():
        words: list[str] = []
        mask_next = False
        for word in line.split(" "):
            if mask_next:
                if word:
                    words.append("[REDACTED]")
                    mask_next = False
                else:
                    words.append(word)
                continue
            if word.lower() == "bearer":
                words.append(word)
                mask_next = True
                continue
            if "=" in word:
                k, v = word.split("=", 1)
                if any(v.startswith(p) for p in TOKEN_PREFIXES):
                    words.append(f"{k}=[REDACTED]")
                    continue
            if any(word.startswith(p) for p in TOKEN_PREFIXES):
                words.append("[REDACTED]")
            else:
                words.append(word)
        redacted_lines.append(" ".join(words))
    res = "\n".join(redacted_lines)
    if out.endswith("\n"):
        res += "\n"
    return res


def load_dev_env(env_path: str, repo_dir: str | None = None) -> tuple[dict[str, str], list[str]]:
    """Load a `.env.dev`/`.env.debug` file safely, rejecting prod-like secrets and unignored files."""
    if not os.path.isfile(env_path):
        raise FileNotFoundError(f"env file not found: {env_path}")

    if repo_dir:
        gi_path = os.path.join(repo_dir, ".gitignore")
        env_name = os.path.basename(env_path)
        ignored = False
        if os.path.isfile(gi_path):
            with open(gi_path, encoding="utf-8", errors="ignore") as gf:
                rules = [
                    ln.strip()
                    for ln in gf
                    if ln.strip() and not ln.strip().startswith("#")
                ]
            ignored = any(
                r in (".env", ".env*", ".env.*", "*.env", env_name)
                for r in rules
            )
        if not ignored:
            raise ValueError(f"{env_name} must be covered by .gitignore in {repo_dir}")

    env_dict: dict[str, str] = {}
    redact_vals: list[str] = []
    with open(env_path, encoding="utf-8") as f:
        for lineno, raw in enumerate(f, 1):
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                raise ValueError(f"invalid .env line {lineno}")
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if any(pat.search(key) for pat in PROD_KEY_BLOCK_PATTERNS):
                raise ValueError(f"refusing prod-scoped key '{key}' in worker .env.dev")
            if "-----BEGIN " in val or any(val.startswith(p) for p in ("glpat-", "github_pat_", "sk-live-")):
                raise ValueError(f"refusing live credential value for '{key}' in worker .env.dev")
            env_dict[key] = val
            if len(val) >= 4:
                redact_vals.append(val)
    return env_dict, redact_vals
