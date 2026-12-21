"""Recurring jobs (cron in the hub's timezone) and the digest."""
from __future__ import annotations

import datetime
import json
import time
import uuid
from typing import Any, Callable
from zoneinfo import ZoneInfo

from hub.config import Principal
from hub.core import HubState, public_task
from hub.store import Store
from worker.scheduler import _match_field

ACTION_TYPES = ("run", "delegate", "inbox", "digest")


def cron_matches(expr: str, ts: float, tz: str = "UTC") -> bool:
    f = expr.strip().split()
    if len(f) != 5:
        raise ValueError(f"invalid 5-field cron expression: {expr!r}")
    dt = datetime.datetime.fromtimestamp(ts, tz=ZoneInfo(tz))
    wday = (dt.weekday() + 1) % 7
    return (
        _match_field(f[0], dt.minute)
        and _match_field(f[1], dt.hour)
        and _match_field(f[2], dt.day)
        and _match_field(f[3], dt.month)
        and _match_field(f[4], wday)
    )


def add_schedule(store: Store, name: str, cron: str, action: dict[str, Any], owner: str) -> dict[str, Any]:
    cron_matches(cron, time.time())  # validates
    if action.get("type") not in ACTION_TYPES:
        raise ValueError(f"action.type must be one of {ACTION_TYPES}")
    sid = f"s-{uuid.uuid4().hex[:8]}"
    action = {**action, "owner": owner}

    store.x(
        "INSERT INTO schedules(id,name,cron,action,enabled,created_at) VALUES(?,?,?,?,1,?)",
        (sid, name, cron, json.dumps(action), time.time()),
    )
    return store.one("SELECT * FROM schedules WHERE id=?", (sid,)) or {}


def digest(hub: HubState, hours: float = 24) -> dict[str, Any]:
    st = hub.store
    since = time.time() - hours * 3600
    recent = st.q("SELECT * FROM tasks WHERE created_at>? OR finished_at>? ORDER BY created_at", (since, since))
    by = lambda s: [public_task(t) for t in recent if t["status"] == s]  # noqa: E731
    ws = hub.workers_view()
    return {
        "hours": hours,
        "succeeded": len(by("succeeded")),
        "failed": [{"task_id": t["task_id"], "repo": t["repo"], "kind": t["kind"]} for t in by("failed")],
        "running": [{"task_id": t["task_id"], "repo": t["repo"], "progress": t["progress"]} for t in by("running")],
        "blocked": [{"task_id": t["task_id"], "reason": t["blocked_reason"]} for t in hub.blocked()],
        "workers_online": [w["worker_id"] for w in ws if w["online"]],
        "workers_offline": [w["worker_id"] for w in ws if not w["online"]],
        "inbox_waiting": len(st.inbox_waiting()),
    }


def digest_text(d: dict[str, Any]) -> str:
    lines = [f"**Digest, last {d['hours']:g} h**: {d['succeeded']} done, {len(d['failed'])} failed, "
             f"{len(d['running'])} running, {len(d['blocked'])} blocked"]
    for b in d["blocked"][:10]:
        lines.append(f"⚠️ `{b['task_id']}` {b['reason']}")
    for f in d["failed"][:10]:
        lines.append(f"❌ `{f['task_id']}` {f['kind']} {f['repo']}")
    lines.append("Workers online: " + (", ".join(d["workers_online"]) or "none (machines are off)"))
    if d["inbox_waiting"]:
        lines.append(f"📨 {d['inbox_waiting']} message(s) waiting for the coordinator")
    return "\n".join(lines)


class Scheduler:
    def __init__(self, hub: HubState, tz: str, post: Callable[[str], None]):
        self.hub = hub
        self.tz = tz
        self.post = post

    def tick(self, now: float | None = None) -> list[str]:
        """Fire every enabled schedule matching this minute once. Returns fired ids."""
        now = now or time.time()
        minute = now - (now % 60)
        fired = []
        for s in self.hub.store.q("SELECT * FROM schedules WHERE enabled=1"):
            if s["last_fired"] and s["last_fired"] >= minute:
                continue
            try:
                if not cron_matches(s["cron"], now, self.tz):
                    continue
            except ValueError:
                continue
            self.hub.store.x("UPDATE schedules SET last_fired=? WHERE id=?", (now, s["id"]))
            fired.append(s["id"])
            self._fire(s)
        return fired

    def _fire(self, s: dict[str, Any]) -> None:
        a = s["action"] or {}
        # A schedule runs with the scope of whoever created it; an unknown owner gets no repos.
        who = self.hub.cfg.principal_for_name(str(a.get("owner") or "")) or Principal("schedule", repos=[])
        origin = {"via": "schedule", "schedule_id": s["id"], "name": s["name"]}
        try:
            t = a.get("type")
            if t == "run":
                params = {k: a[k] for k in ("repo", "prompt", "agent", "branch", "model", "timeout_s") if a.get(k) is not None}
                params.setdefault("agent", "agy")
                self.hub.submit("agent.run", params, who, a.get("worker_id"), origin=origin, queue=True)
            elif t == "delegate":
                self.hub.submit("tool.call", {"name": a["tool"], "arguments": a.get("arguments") or {}}, who,
                                a.get("worker_id"), origin=origin, queue=True)
            elif t == "inbox":
                self.hub.store.inbox_add("schedule", f"[scheduled: {s['name']}] {a.get('text', '')}", author_name="scheduler")
            elif t == "digest":
                self.post(digest_text(digest(self.hub, float(a.get("hours", 24)))))
        except Exception as e:  # a bad schedule must not stop the others
            self.hub.store.add_event(None, None, "schedule.error", {"id": s["id"], "error": f"{type(e).__name__}: {e}"})
            self.post(f"⚠️ Schedule `{s['name']}` failed: {e}")
