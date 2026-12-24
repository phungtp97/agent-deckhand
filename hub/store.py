"""SQLite state for the hub: workers, tasks, outbox, events, inbox, schedules.

Everything the hub knows lives here, so a restart loses nothing: sessions keep their
`last_seq` (workers resume and replay), queued commands stay in the outbox, and the
coordinator inbox survives.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS workers (
    worker_id   TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL DEFAULT '',
    last_seq    INTEGER NOT NULL DEFAULT 0,
    caps        TEXT NOT NULL DEFAULT '{}',
    resources   TEXT NOT NULL DEFAULT '{}',
    running     TEXT NOT NULL DEFAULT '[]',
    online      INTEGER NOT NULL DEFAULT 0,
    last_seen   REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id        TEXT PRIMARY KEY,
    worker_id      TEXT,
    kind           TEXT NOT NULL,
    params         TEXT NOT NULL DEFAULT '{}',
    repo           TEXT NOT NULL DEFAULT '',
    branch         TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL,
    progress       TEXT,
    result         TEXT,
    artifacts      TEXT NOT NULL DEFAULT '[]',
    flags          TEXT NOT NULL DEFAULT '[]',
    blocked_reason TEXT,
    blocked_at     REAL,
    origin         TEXT NOT NULL DEFAULT '{}',
    principal      TEXT NOT NULL DEFAULT '',
    created_at     REAL NOT NULL,
    updated_at     REAL NOT NULL,
    last_event_at  REAL NOT NULL,
    finished_at    REAL,
    hidden         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS outbox (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id TEXT NOT NULL,
    cmd       TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id   TEXT,
    worker_id TEXT,
    ts        REAL NOT NULL,
    type      TEXT NOT NULL,
    body      TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS events_task ON events(task_id, id);
CREATE TABLE IF NOT EXISTS inbox (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    source       TEXT NOT NULL,
    channel_id   TEXT NOT NULL DEFAULT '',
    message_id   TEXT NOT NULL DEFAULT '',
    author_id    TEXT NOT NULL DEFAULT '',
    author_name  TEXT NOT NULL DEFAULT '',
    content      TEXT NOT NULL,
    created_at   REAL NOT NULL,
    claimed_at   REAL,
    claimed_by   TEXT,
    replied_at   REAL,
    nudged_at    REAL
);
CREATE TABLE IF NOT EXISTS schedules (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    cron       TEXT NOT NULL,
    action     TEXT NOT NULL,
    enabled    INTEGER NOT NULL DEFAULT 1,
    last_fired REAL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chat_context (
    channel_id TEXT PRIMARY KEY,
    summary    TEXT NOT NULL,
    updated_at REAL NOT NULL,
    updated_by TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS worker_keys (
    worker_id  TEXT PRIMARY KEY,
    secret     TEXT NOT NULL,
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS onetime (
    sha        TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    data       TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    used_at    REAL
);
"""

TERMINAL = ("succeeded", "failed", "cancelled", "blocked_quota")
_JSON_COLS = {"params", "progress", "result", "artifacts", "flags", "origin", "caps", "resources", "running", "action", "body"}


def _row(cur: sqlite3.Cursor, row: tuple) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for (name, *_), val in zip(cur.description, row):
        if name in _JSON_COLS and isinstance(val, str):
            try:
                val = json.loads(val)
            except ValueError:
                pass
        out[name] = val
    return out


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._depth = 0  # transaction nesting on this connection (guarded by _lock)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = _row
        with self._lock:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            cols = {r["name"] for r in self.db.execute("PRAGMA table_info(tasks)").fetchall()}
            if "hidden" not in cols:  # databases created before the control panel's "Clear failed"
                self.db.execute("ALTER TABLE tasks ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
            icols = {r["name"] for r in self.db.execute("PRAGMA table_info(inbox)").fetchall()}
            if "reply_to" not in icols:  # the Discord message a user replied to (JSON), for the coordinator's context
                self.db.execute("ALTER TABLE inbox ADD COLUMN reply_to TEXT NOT NULL DEFAULT ''")
            if "attachments" not in icols:  # files sent with the message, saved by the hub (JSON list)
                self.db.execute("ALTER TABLE inbox ADD COLUMN attachments TEXT NOT NULL DEFAULT ''")

    # ---- low level ---------------------------------------------------------------------------
    def q(self, sql: str, args: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return self.db.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> dict[str, Any] | None:
        rows = self.q(sql, args)
        return rows[0] if rows else None

    def x(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._lock:
            cur = self.db.execute(sql, tuple(args))
            return cur.lastrowid or cur.rowcount

    def tx(self):
        """`with store.tx():` groups writes atomically. Nested calls join the outer transaction.

        The lock is held for the whole transaction, so other threads (sharing this
        connection) never see or join a half-done one.
        """
        store = self

        class _Tx:
            def __enter__(self):
                store._lock.acquire()
                if store._depth == 0:
                    store.db.execute("BEGIN IMMEDIATE")
                store._depth += 1
                return store

            def __exit__(self, et, ev, tb):
                try:
                    store._depth -= 1
                    if store._depth == 0:
                        store.db.execute("ROLLBACK" if et else "COMMIT")
                finally:
                    store._lock.release()
                return False

        return _Tx()

    def close(self):
        with self._lock:
            self.db.close()

    # ---- meta --------------------------------------------------------------------------------
    def meta_get(self, key: str, default: str | None = None) -> str | None:
        r = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return r["value"] if r else default

    def meta_set(self, key: str, value: str) -> None:
        self.x("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def meta_del(self, key: str) -> None:
        self.x("DELETE FROM meta WHERE key=?", (key,))

    # ---- one-time codes (setup links, join codes) and setup sessions ---------------------------
    def onetime_add(self, sha: str, kind: str, ttl_s: float, data: dict[str, Any] | None = None) -> float:
        now = time.time()
        self.x("DELETE FROM onetime WHERE expires_at < ?", (now - 86400,))
        self.x("INSERT INTO onetime(sha,kind,data,created_at,expires_at) VALUES(?,?,?,?,?)",
               (sha, kind, json.dumps(data or {}), now, now + ttl_s))
        return now + ttl_s

    def onetime_use(self, sha: str, kind: str) -> dict[str, Any] | None:
        """Consume a code: returns its data once, None when unknown, used, expired or of another kind."""
        with self._lock:
            now = time.time()
            n = self.db.execute("UPDATE onetime SET used_at=? WHERE sha=? AND kind=? AND used_at IS NULL AND expires_at>=?",
                                (now, sha, kind, now)).rowcount
            if not n:
                return None
            r = self.db.execute("SELECT data FROM onetime WHERE sha=?", (sha,)).fetchone()
        return json.loads(r["data"]) if r else {}

    def onetime_valid(self, sha: str, kind: str) -> dict[str, Any] | None:
        """A reusable code (a setup session) that has not expired; None otherwise."""
        r = self.one("SELECT data FROM onetime WHERE sha=? AND kind=? AND used_at IS NULL AND expires_at>=?", (sha, kind, time.time()))
        return json.loads(r["data"]) if r else None

    # ---- conversation context for the coordinator ---------------------------------------------
    def context_get(self, channel_id: str) -> dict[str, Any] | None:
        return self.one("SELECT summary, updated_at, updated_by FROM chat_context WHERE channel_id=?", (channel_id or "",))

    def context_set(self, channel_id: str, summary: str, by: str) -> None:
        if not summary.strip():
            self.x("DELETE FROM chat_context WHERE channel_id=?", (channel_id or "",))
            return
        self.x("INSERT INTO chat_context(channel_id,summary,updated_at,updated_by) VALUES(?,?,?,?) ON CONFLICT(channel_id) "
               "DO UPDATE SET summary=excluded.summary, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
               (channel_id or "", summary, time.time(), by))

    def recent_turns(self, channel_id: str, before_id: int, n: int = 3, within_s: float = 6 * 3600) -> list[dict[str, Any]]:
        """The last `n` messages in this channel before `before_id`, oldest first, each with the coordinator's reply."""
        rows = self.q("SELECT id, author_name, content, created_at FROM inbox WHERE channel_id=? AND id<? AND created_at>? "
                      "ORDER BY id DESC LIMIT ?", (channel_id or "", before_id, time.time() - within_s, n))
        out = []
        for r in reversed(rows):
            ev = self.one("SELECT body FROM events WHERE type='reply' AND json_extract(body,'$.inbox_id')=? ORDER BY id DESC LIMIT 1",
                          (r["id"],))
            body = (ev or {}).get("body") or {}  # JSON columns come back parsed
            reply = str(body.get("text", "")) if isinstance(body, dict) else ""
            if not reply:
                ack = self.one("SELECT body FROM events WHERE type='ack' AND json_extract(body,'$.inbox_id')=? LIMIT 1", (r["id"],))
                if ack:
                    reply = f"(no answer, reacted {(ack.get('body') or {}).get('emoji', '👍')})"
            out.append({"inbox_id": r["id"], "from": r["author_name"], "text": r["content"][:800], "at": r["created_at"],
                        "your_reply": reply[:800]})
        return out

    # ---- per-worker keys ---------------------------------------------------------------------
    def worker_key(self, wid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM worker_keys WHERE worker_id=?", (wid,))

    def worker_key_set(self, wid: str, secret: str) -> None:
        self.x("INSERT INTO worker_keys(worker_id,secret,created_at,revoked_at) VALUES(?,?,?,NULL) "
               "ON CONFLICT(worker_id) DO UPDATE SET secret=excluded.secret, created_at=excluded.created_at, revoked_at=NULL",
               (wid, secret, time.time()))

    def worker_key_revoke(self, wid: str) -> bool:
        with self._lock:
            return self.db.execute("UPDATE worker_keys SET revoked_at=? WHERE worker_id=? AND revoked_at IS NULL",
                                   (time.time(), wid)).rowcount > 0

    # ---- workers -----------------------------------------------------------------------------
    def worker(self, wid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM workers WHERE worker_id=?", (wid,))

    def workers(self, online_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM workers" + (" WHERE online=1" if online_only else "") + " ORDER BY worker_id"
        return self.q(sql)

    def upsert_worker(self, wid: str, **fields: Any) -> None:
        cur = self.worker(wid)
        enc = {k: (json.dumps(v) if k in _JSON_COLS else v) for k, v in fields.items()}
        if cur is None:
            cols = ["worker_id", *enc]
            self.x(f"INSERT INTO workers({','.join(cols)}) VALUES({','.join('?' * len(cols))})", (wid, *enc.values()))
        elif enc:
            sets = ",".join(f"{k}=?" for k in enc)
            self.x(f"UPDATE workers SET {sets} WHERE worker_id=?", (*enc.values(), wid))

    # ---- tasks -------------------------------------------------------------------------------
    def task(self, tid: str) -> dict[str, Any] | None:
        return self.one("SELECT * FROM tasks WHERE task_id=?", (tid,))

    def insert_task(self, rec: dict[str, Any]) -> None:
        enc = {k: (json.dumps(v) if k in _JSON_COLS else v) for k, v in rec.items()}
        cols = list(enc)
        self.x(f"INSERT INTO tasks({','.join(cols)}) VALUES({','.join('?' * len(cols))})", enc.values())

    def update_task(self, tid: str, **fields: Any) -> None:
        if not fields:
            return
        fields.setdefault("updated_at", time.time())
        enc = {k: (json.dumps(v) if k in _JSON_COLS else v) for k, v in fields.items()}
        sets = ",".join(f"{k}=?" for k in enc)
        self.x(f"UPDATE tasks SET {sets} WHERE task_id=?", (*enc.values(), tid))

    def tasks(self, status: Iterable[str] | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if status:
            st = list(status)
            return self.q(
                f"SELECT * FROM tasks WHERE status IN ({','.join('?' * len(st))}) ORDER BY created_at DESC LIMIT ?",
                (*st, limit),
            )
        return self.q("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))

    def visible_tasks(self, limit: int = 12) -> list[dict[str, Any]]:
        """Recent tasks minus the ones cleared from the control panel."""
        return self.q("SELECT * FROM tasks WHERE hidden=0 ORDER BY created_at DESC LIMIT ?", (limit,))

    def clearable_count(self) -> int:
        return self.one("SELECT COUNT(*) AS n FROM tasks WHERE hidden=0 AND status IN ('failed','cancelled')")["n"]

    def clear_failed(self) -> int:
        """Hide failed/cancelled tasks from the lists (history stays for digests) and drop their blocked flag."""
        with self.tx():
            n = self.clearable_count()
            self.x("UPDATE tasks SET hidden=1, blocked_reason=NULL, blocked_at=NULL "
                   "WHERE hidden=0 AND status IN ('failed','cancelled')")
        return n

    def active_tasks(self) -> list[dict[str, Any]]:
        return self.q(
            f"SELECT * FROM tasks WHERE status NOT IN ({','.join('?' * len(TERMINAL))}) ORDER BY created_at",
            TERMINAL,
        )

    # ---- outbox ------------------------------------------------------------------------------
    def enqueue(self, wid: str, cmd: dict[str, Any]) -> None:
        self.x("INSERT INTO outbox(worker_id, cmd) VALUES(?,?)", (wid, json.dumps(cmd)))

    def pending(self, wid: str) -> list[tuple[int, dict[str, Any]]]:
        rows = self.q("SELECT id, cmd FROM outbox WHERE worker_id=? ORDER BY id", (wid,))
        return [(r["id"], json.loads(r["cmd"])) for r in rows]

    def delivered(self, outbox_id: int) -> None:
        self.x("DELETE FROM outbox WHERE id=?", (outbox_id,))

    # ---- events ------------------------------------------------------------------------------
    def add_event(self, task_id: str | None, wid: str | None, typ: str, body: dict[str, Any], ts: float | None = None) -> None:
        self.x(
            "INSERT INTO events(task_id, worker_id, ts, type, body) VALUES(?,?,?,?,?)",
            (task_id, wid, ts or time.time(), typ, json.dumps(body)),
        )

    def events(self, task_id: str, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.q("SELECT * FROM events WHERE task_id=? ORDER BY id DESC LIMIT ?", (task_id, limit))
        return list(reversed(rows))

    # ---- inbox -------------------------------------------------------------------------------
    def inbox_add(self, source: str, content: str, **fields: Any) -> int:
        cols = ["source", "content", "created_at", *fields]
        return self.x(
            f"INSERT INTO inbox({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
            (source, content, time.time(), *fields.values()),
        )

    def inbox_get(self, iid: int) -> dict[str, Any] | None:
        return self.one("SELECT * FROM inbox WHERE id=?", (iid,))

    def inbox_claim(self, who: str, lease_s: float) -> dict[str, Any] | None:
        """Oldest message nobody holds a live lease on; unreplied claims expire after `lease_s`."""
        now = time.time()
        with self.tx():
            row = self.one(
                "SELECT * FROM inbox WHERE replied_at IS NULL AND (claimed_at IS NULL OR claimed_at < ?) ORDER BY id LIMIT 1",
                (now - lease_s,),
            )
            if row:
                if row["claimed_at"] is None:
                    self.latency("coordinator_pickup_s", now - row["created_at"], f"inbox:{row['id']}")
                self.db.execute("UPDATE inbox SET claimed_at=?, claimed_by=? WHERE id=?", (now, who, row["id"]))
                row["claimed_before"] = row["claimed_at"] is not None  # a lease that expired and came back
                row["claimed_at"], row["claimed_by"] = now, who
            return row

    def latency(self, metric: str, seconds: float, ref: str = "") -> None:
        self.add_event(None, None, "latency", {"metric": metric, "s": round(float(seconds), 3), "ref": ref})

    def latency_summary(self, days: float = 7) -> dict[str, dict[str, float]]:
        rows = self.q("SELECT body FROM events WHERE type='latency' AND ts>?", (time.time() - days * 86400,))
        by: dict[str, list[float]] = {}
        for r in rows:
            b = r["body"] or {}
            by.setdefault(b.get("metric", "?"), []).append(float(b.get("s", 0)))
        out = {}
        for k, v in sorted(by.items()):
            v.sort()
            pick = lambda q: v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))]  # noqa: E731
            out[k] = {"n": len(v), "p50": pick(0.5), "p90": pick(0.9), "max": v[-1]}
        return out

    def inbox_waiting(self) -> list[dict[str, Any]]:
        return self.q("SELECT * FROM inbox WHERE replied_at IS NULL ORDER BY id")
