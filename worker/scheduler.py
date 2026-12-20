"""Persisted one-time and recurring cron scheduler with overlap guard (Standalone mode)."""
from __future__ import annotations

import datetime
import json
import os
import time
from dataclasses import asdict, dataclass, field


def _match_field(expr: str, value: int) -> bool:
    if expr == "*":
        return True
    for part in expr.split(","):
        if part.startswith("*/"):
            step = int(part[2:])
            if step > 0 and value % step == 0:
                return True
        elif "-" in part:
            lo, hi = [int(x) for x in part.split("-", 1)]
            if lo <= value <= hi:
                return True
        elif int(part) == value:
            return True
    return False


def cron_matches(expr: str, ts: float) -> bool:
    """Evaluate a 5-field UTC cron expression against `ts`."""
    fields = expr.strip().split()
    if len(fields) != 5:
        raise ValueError(f"invalid 5-field cron expression: {expr!r}")
    dt = datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc)
    # Cron weekday: 0=Sunday .. 6=Saturday
    wday = (dt.weekday() + 1) % 7
    return (
        _match_field(fields[0], dt.minute)
        and _match_field(fields[1], dt.hour)
        and _match_field(fields[2], dt.day)
        and _match_field(fields[3], dt.month)
        and _match_field(fields[4], wday)
    )


@dataclass
class OneTimeJob:
    job_id: str
    fire_at: float
    kind: str  # message | task
    payload: dict = field(default_factory=dict)
    cancel_on: str | None = None


@dataclass
class CronJob:
    job_id: str
    cron_expr: str
    kind: str
    payload: dict = field(default_factory=dict)
    max_concurrency: int = 1
    running: bool = False
    last_fired_minute: int = -1


class SchedulerStore:
    """JSON-backed scheduler handling one-shot reminders/tasks and overlap-guarded crons."""

    def __init__(self, state_path: str):
        self.state_path = state_path
        self.one_time: dict[str, OneTimeJob] = {}
        self.crons: dict[str, CronJob] = {}
        self._load()

    def _load(self):
        if not os.path.isfile(self.state_path):
            return
        data = json.load(open(self.state_path, encoding="utf-8"))
        for j in data.get("one_time", []):
            self.one_time[j["job_id"]] = OneTimeJob(**j)
        for j in data.get("crons", []):
            self.crons[j["job_id"]] = CronJob(**j)

    def save(self):
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        tmp = self.state_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "one_time": [asdict(j) for j in self.one_time.values()],
                    "crons": [asdict(j) for j in self.crons.values()],
                },
                f,
                indent=2,
            )
        os.replace(tmp, self.state_path)

    def add_one_time(self, job: OneTimeJob):
        self.one_time[job.job_id] = job
        self.save()

    def add_cron(self, job: CronJob):
        self.crons[job.job_id] = job
        self.save()

    def cancel_by_event(self, event_name: str) -> int:
        doomed = [jid for jid, j in self.one_time.items() if j.cancel_on == event_name]
        for jid in doomed:
            del self.one_time[jid]
        if doomed:
            self.save()
        return len(doomed)

    def mark_cron_finished(self, job_id: str):
        if job_id in self.crons:
            self.crons[job_id].running = False
            self.save()

    def tick(self, now: float | None = None) -> list[dict]:
        """Return due jobs and persist state updates (deletes fired one-time jobs)."""
        now = time.time() if now is None else now
        due: list[dict] = []
        changed = False

        for jid in [jid for jid, j in self.one_time.items() if now >= j.fire_at]:
            job = self.one_time.pop(jid)
            due.append({"mode": "one_time", "job_id": job.job_id, "kind": job.kind, "payload": job.payload})
            changed = True

        cur_minute = int(now // 60)
        for job in self.crons.values():
            if job.running and job.max_concurrency <= 1:
                continue
            if job.last_fired_minute == cur_minute:
                continue
            if cron_matches(job.cron_expr, now):
                job.last_fired_minute = cur_minute
                job.running = True
                due.append({"mode": "cron", "job_id": job.job_id, "kind": job.kind, "payload": job.payload})
                changed = True

        if changed:
            self.save()
        return due
