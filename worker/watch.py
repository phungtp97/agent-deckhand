"""Things only the worker can see, reported to the hub as `worker.alert` events.

The hub turns them into Discord messages (deduplicated, with a cooldown; see hub/control.py).
Each check compares with the previous run, so an alert fires once per change, not on every tick.

* android     — a device connected or disconnected
* adb_unauth  — a device waits for "Allow USB debugging"
* battery     — unplugged, low (< 20 % on battery), plugged back in
* sleep       — the machine was asleep (detected on wake: wall clock jumped past the monotonic clock)
* thermal     — CPU speed limited by heat (macOS pmset) or a sensor above 90 °C (Linux)
* crash       — the previous run ended without a clean shutdown
* agent_auth  — a coding agent failed because it is not signed in (sent by the agent runner)
"""
from __future__ import annotations

import os
import platform
import re
import subprocess
import time
from typing import Any

import psutil

AUTH_RE = re.compile(
    r"not (logged|signed) in|please (log|sign) ?in|log ?in required|login required|authentication (failed|required)|"
    r"unauthori[sz]ed|invalid (api[ _-]?key|credentials)|expired (token|session|credentials)|run `?\w+ (auth )?login",
    re.I,
)
LOW_BATTERY = 20
HOT_C = 90.0


def alert(key: str, level: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"key": key, "level": level, "message": message, **extra}


class WorkerWatch:
    def __init__(self, state_dir: str, worker_id: str):
        self.marker = os.path.join(state_dir, f"{worker_id}.running")
        self.prev_devices: dict[str, str] | None = None
        self.prev_power: bool | None = None
        self.battery_low = False
        self.hot = 0
        self.hot_alerted = False
        self.last_wall = time.time()
        self.last_mono = time.monotonic()
        self.wireless: dict[str, float] = {}  # wireless adb devices seen here → when they were last connected

    # ---- lifecycle -------------------------------------------------------------------------
    def started(self) -> list[dict[str, Any]]:
        """Call once at start. Reports an unclean previous exit, then marks this run as live."""
        out = []
        if os.path.exists(self.marker):
            try:
                with open(self.marker) as f:
                    since = float(f.read().strip() or 0)
            except (OSError, ValueError):
                since = 0
            out.append(alert("crash", "warn", "💥 restarted after an unexpected exit (crash, kill or power loss)"
                             + (f"; previous run started {time.strftime('%d/%m %H:%M', time.localtime(since))}" if since else "")))
        self.mark_running()
        return out

    def mark_running(self) -> None:
        try:
            with open(self.marker, "w") as f:
                f.write(str(time.time()))
        except OSError:
            pass

    def clean_exit(self) -> None:
        try:
            os.unlink(self.marker)
        except OSError:
            pass

    # ---- periodic --------------------------------------------------------------------------
    def check(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for fn in (self._sleep, self._android, self._battery, self._thermal):
            try:
                out += fn()
            except Exception:
                pass
        return out

    def _sleep(self) -> list[dict[str, Any]]:
        now_w, now_m = time.time(), time.monotonic()
        gap = (now_w - self.last_wall) - (now_m - self.last_mono)
        self.last_wall, self.last_mono = now_w, now_m
        if gap > 60:
            return [alert("sleep", "info", f"😴 was asleep for {_dur(gap)}; awake again")]
        return []

    def _android(self) -> list[dict[str, Any]]:
        from worker.android import list_android_devices

        info = list_android_devices()
        devs = {d["id"]: d["state"] for d in info.get("devices") or []}
        out = []
        if self.prev_devices is not None:
            for d, st in devs.items():
                was = self.prev_devices.get(d)
                if st == "device" and was != "device":
                    out.append(alert("android", "info", f"📱 Android device connected: `{d}`", device=d, state="on"))
                if st == "unauthorized" and was != "unauthorized":
                    out.append(alert("adb_unauth", "warn", f"📱 `{d}` is waiting: tap **Allow USB debugging** on the phone"))
            for d, st in self.prev_devices.items():
                if st == "device" and devs.get(d) != "device":
                    out.append(alert("android", "info", f"📴 Android device disconnected: `{d}`", device=d, state="off"))
        self.prev_devices = devs
        self._keep_wireless(info.get("adb"), devs)
        return out

    WIRELESS_FORGET_S = 12 * 3600

    def _keep_wireless(self, adb: str | None, devs: dict[str, str]) -> None:
        """Wireless debugging drops when the phone's Wi-Fi naps. Every check: a no-op shell command keeps a live
        link busy, and a device that went away is reconnected (ip:port directly, an mDNS name through
        `adb mdns services`) for up to WIRELESS_FORGET_S. DECKHAND_NO_ADB_KEEPALIVE=1 turns it off."""
        if not adb or os.environ.get("DECKHAND_NO_ADB_KEEPALIVE") == "1":
            return
        now = time.time()
        for d, st in devs.items():
            if is_wireless(d) and st == "device":
                self.wireless[d] = now
                _run([adb, "-s", d, "shell", "true"], 8)
        gone = [d for d, seen in self.wireless.items() if devs.get(d) != "device" and now - seen < self.WIRELESS_FORGET_S]
        self.wireless = {d: t for d, t in self.wireless.items() if now - t < self.WIRELESS_FORGET_S}
        if not gone:
            return
        mdns = {}
        if any("._adb-tls-connect._tcp" in d for d in gone):
            for ln in (_run([adb, "mdns", "services"], 8) or "").splitlines():
                toks = ln.split()
                if len(toks) >= 3 and "_adb-tls-connect" in toks[1]:
                    mdns[toks[0]] = toks[-1]
        for d in gone:
            name = d.split("._adb-tls-connect._tcp")[0]
            target = d if re.fullmatch(r"[0-9.]+:\d+", d) else mdns.get(name) or mdns.get(d)
            if target:
                _run([adb, "connect", target], 10)

    def _battery(self) -> list[dict[str, Any]]:
        b = psutil.sensors_battery()
        if b is None:
            return []
        out = []
        pct = int(b.percent)
        if self.prev_power is True and not b.power_plugged:
            out.append(alert("battery", "info", f"🔌 unplugged; on battery ({pct}%)"))
        if not b.power_plugged and pct < LOW_BATTERY and not self.battery_low:
            self.battery_low = True
            left = f", about {_dur(b.secsleft)} left" if isinstance(b.secsleft, int) and b.secsleft > 0 else ""
            out.append(alert("battery", "warn", f"🪫 battery low: {pct}%{left}. Plug it in or running agents stop when it sleeps"))
        if b.power_plugged and self.prev_power is False:
            if self.battery_low:
                out.append(alert("battery", "info", f"🔋 charging again ({pct}%)"))
            self.battery_low = False
        self.prev_power = bool(b.power_plugged)
        return out

    def _thermal(self) -> list[dict[str, Any]]:
        limited, detail = False, ""
        if platform.system() == "Darwin":
            r = subprocess.run(["pmset", "-g", "therm"], capture_output=True, text=True, timeout=5)
            m = re.search(r"CPU_Speed_Limit\s*=\s*(\d+)", r.stdout)
            if m and int(m.group(1)) < 100:
                limited, detail = True, f"CPU limited to {m.group(1)}% by heat"
        else:
            temps = getattr(psutil, "sensors_temperatures", lambda: {})() or {}
            hottest = max((t.current for ts in temps.values() for t in ts if t.current), default=0)
            if hottest >= HOT_C:
                limited, detail = True, f"{hottest:.0f} °C"
        self.hot = self.hot + 1 if limited else 0
        if self.hot >= 2 and not self.hot_alerted:  # two checks in a row, not a spike
            self.hot_alerted = True
            return [alert("thermal", "warn", f"🔥 running hot: {detail}. Builds and agents will be slower")]
        if not limited and self.hot_alerted:
            self.hot_alerted = False
            return [alert("thermal", "info", "🧊 back to normal temperature")]
        return []


def is_wireless(dev: str) -> bool:
    return "._adb-tls-connect._tcp" in dev or bool(re.fullmatch(r"[0-9.]+:\d+", dev))


def _run(cmd: list[str], timeout: float) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except Exception:
        return ""


def auth_problem(output: str) -> str:
    """The matching line when an agent's output says it is not signed in, else ''."""
    for line in reversed((output or "").splitlines()[-80:]):
        if AUTH_RE.search(line):
            return line.strip()[:200]
    return ""


def _dur(s: float) -> str:
    s = int(s)
    return f"{s // 3600} h {s % 3600 // 60} min" if s >= 3600 else f"{max(1, s // 60)} min"
