"""The coordinator's instructions ("brief"), served by the hub so every coordinator follows one copy.

brief = base + your additions:
* base: docs/coordinator-prompt.md (the part after the first line that is only "---"), so repo
  updates keep reaching every coordinator; or, rarely, a full replacement saved on the setup page;
* additions: your own rules, written on the setup page, appended under their own heading.
Both are stored in the hub's database with the last versions kept for undo; the repo file is never
changed. Coordinators read the brief with `coordinator_brief`, and every inbox message carries
`brief_version` so a long session notices an edit.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPT_MD = os.path.join(ROOT, "docs", "coordinator-prompt.md")
KEY, HISTORY_KEY, KEEP, MAX_CHARS = "brief:saved", "brief:history", 10, 30_000
ADDITIONS_HEADING = "**My additions** (they win over the instructions above when the two disagree)"

BOOTSTRAP = ("Your instructions for the deckhand hub live on the hub. At the start of every session, call the deckhand tool "
             "`coordinator_brief` and follow the instructions it returns as your standing instructions. Inbox messages carry "
             "`brief_version`: when it differs from the version you follow, call `coordinator_brief` again.")


class BriefError(ValueError):
    pass


def default_text() -> str:
    try:
        with open(PROMPT_MD, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return ""
    return text.split("\n---\n", 1)[-1].strip()


def version(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:8]


def _clean(text: Any) -> str:
    text = str(text or "").replace("\r\n", "\n").strip()
    if len(text) > MAX_CHARS:
        raise BriefError(f"too long: {len(text)} characters, at most {MAX_CHARS}")
    return text


def saved(store) -> dict[str, str]:
    """{additions, replace}: what was saved on the setup page ('' when nothing)."""
    try:
        d = json.loads(store.meta_get(KEY) or "{}")
    except ValueError:
        d = {}
    d = d if isinstance(d, dict) else {}
    return {"additions": str(d.get("additions") or ""), "replace": str(d.get("replace") or "")}


def compose(s: dict[str, str]) -> str:
    base = s["replace"] or default_text()
    return f"{base}\n\n{ADDITIONS_HEADING}\n\n{s['additions']}" if s["additions"] else base


def current(store) -> dict[str, Any]:
    s = saved(store)
    text = compose(s)
    try:
        at = json.loads(store.meta_get(KEY) or "{}").get("saved_at")
    except (ValueError, AttributeError):
        at = None
    return {"text": text, "version": version(text), **s, "custom": bool(s["additions"] or s["replace"]),
            "default": default_text(), "saved_at": at}


def history(store) -> list[dict[str, Any]]:
    try:
        h = json.loads(store.meta_get(HISTORY_KEY) or "[]")
    except ValueError:
        h = []
    return [x for x in h if isinstance(x, dict)]


def save(store, additions: Any = None, replace: Any = None) -> dict[str, Any]:
    """Save the additions and/or the full replacement (None keeps that part as it is, '' clears it)."""
    old = saved(store)
    new = {"additions": old["additions"] if additions is None else _clean(additions),
           "replace": old["replace"] if replace is None else _clean(replace)}
    if new["replace"] == default_text():
        new["replace"] = ""
    if new == old:
        return current(store)
    h = [{**old, "version": version(compose(old)), "until": time.time()}] + history(store)
    store.meta_set(HISTORY_KEY, json.dumps(h[:KEEP]))
    if new["additions"] or new["replace"]:
        store.meta_set(KEY, json.dumps({**new, "saved_at": time.time()}))
    else:
        store.meta_del(KEY)
    return current(store)


def restore(store, index: int) -> dict[str, Any]:
    h = history(store)
    if not 0 <= index < len(h):
        raise BriefError("no such earlier version")
    return save(store, h[index].get("additions") or "", h[index].get("replace") or "")
