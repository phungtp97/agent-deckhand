"""Provider-independent Android Emulator + Flutter UI primitives for remote-worker."""
from __future__ import annotations

import base64
import glob
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from typing import Any, Iterable

from worker.guards import is_protected_branch, redact_secrets

BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def _version_sort_key(path: str) -> tuple[int, ...]:
    name = os.path.basename(os.path.dirname(os.path.dirname(path)))
    parts = [int(p) for p in re.findall(r"\d+", name)]
    return tuple(parts)


def resolve_flutter_bin() -> str | None:
    """Resolve `flutter` from FLUTTER_BIN, PATH, FVM default, or newest FVM version."""
    env_bin = (os.environ.get("FLUTTER_BIN") or "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    on_path = shutil.which("flutter")
    if on_path:
        return on_path
    fvm_default = os.path.expanduser("~/fvm/default/bin/flutter")
    if os.path.isfile(fvm_default):
        return fvm_default
    versions = glob.glob(os.path.expanduser("~/fvm/versions/*/bin/flutter"))
    if versions:
        versions.sort(key=_version_sort_key, reverse=True)
        return versions[0]
    return None


def resolve_android_sdk() -> dict[str, str | None]:
    """Resolve Android SDK root, `adb`, and `emulator` binaries without hardcoded usernames."""
    candidates = [
        os.environ.get("ANDROID_HOME") or "",
        os.environ.get("ANDROID_SDK_ROOT") or "",
        os.path.expanduser("~/Library/Android/sdk"),
        os.path.expanduser("~/Android/Sdk"),
    ]
    sdk_root = next((c for c in candidates if c and os.path.isdir(c)), None)

    adb = shutil.which("adb")
    if not adb and sdk_root:
        cand = os.path.join(sdk_root, "platform-tools", "adb")
        if os.path.isfile(cand):
            adb = cand

    emulator = shutil.which("emulator")
    if not emulator and sdk_root:
        cand = os.path.join(sdk_root, "emulator", "emulator")
        if os.path.isfile(cand):
            emulator = cand

    return {"sdk_root": sdk_root, "adb": adb, "emulator": emulator}


def _augmented_env(flutter_bin: str | None = None, sdk: dict[str, str | None] | None = None) -> dict[str, str]:
    env = dict(os.environ)
    extra_dirs: list[str] = []
    if flutter_bin:
        extra_dirs.append(os.path.dirname(flutter_bin))
    if sdk:
        if sdk.get("sdk_root"):
            env.setdefault("ANDROID_HOME", sdk["sdk_root"] or "")
            env.setdefault("ANDROID_SDK_ROOT", sdk["sdk_root"] or "")
        for key in ("adb", "emulator"):
            val = sdk.get(key)
            if val:
                extra_dirs.append(os.path.dirname(val))
    cur_path = env.get("PATH", "")
    parts = [d for d in extra_dirs if d and d not in cur_path.split(os.pathsep)]
    if parts:
        env["PATH"] = os.pathsep.join(parts + ([cur_path] if cur_path else []))
    return env


def list_android_devices() -> dict[str, Any]:
    """List installed AVDs, connected adb devices, and resolved SDK/Flutter binaries."""
    sdk = resolve_android_sdk()
    flutter_bin = resolve_flutter_bin()
    avds: list[str] = []
    devices: list[dict[str, str]] = []

    if sdk["emulator"]:
        proc = subprocess.run([sdk["emulator"], "-list-avds"], capture_output=True, text=True, timeout=15)
        avds = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]

    if sdk["adb"]:
        proc = subprocess.run([sdk["adb"], "devices", "-l"], capture_output=True, text=True, timeout=15)
        for ln in proc.stdout.splitlines()[1:]:
            ln = ln.strip()
            if not ln:
                continue
            toks = ln.split(None, 2)
            if len(toks) >= 2:
                devices.append({"id": toks[0], "state": toks[1], "detail": toks[2] if len(toks) > 2 else ""})

    return {
        "sdk_root": sdk["sdk_root"],
        "adb": sdk["adb"],
        "emulator": sdk["emulator"],
        "flutter_bin": flutter_bin,
        "avds": avds,
        "devices": devices,
    }


def _pick_online_device(device_id: str | None = None, require_emulator: bool = False) -> tuple[str, str]:
    info = list_android_devices()
    adb = info["adb"]
    if not adb:
        raise FileNotFoundError("adb binary not found; install Android SDK platform-tools")
    online = [d for d in info["devices"] if d["state"] == "device"]
    if require_emulator:
        online = [d for d in online if d["id"].startswith("emulator-")]
    if device_id:
        match = next((d for d in online if d["id"] == device_id), None)
        if not match:
            raise RuntimeError(f"Android device '{device_id}' is not online (online: {[d['id'] for d in online]})")
        return adb, match["id"]
    if not online:
        raise RuntimeError("no online Android device/emulator found; call android_boot first")
    return adb, online[0]["id"]


def boot_android_emulator(
    avd: str | None = None,
    timeout_s: int = 180,
    headless: bool = False,
    log_path: str | None = None,
) -> dict[str, Any]:
    """Ensure an Android emulator is running and fully booted (`sys.boot_completed == 1`)."""
    info = list_android_devices()
    adb = info["adb"]
    emu = info["emulator"]
    if not adb or not emu:
        raise FileNotFoundError("Android SDK `adb` or `emulator` not found")

    online_emus = [d["id"] for d in info["devices"] if d["state"] == "device" and d["id"].startswith("emulator-")]
    if online_emus:
        dev = online_emus[0]
        booted = subprocess.run(
            [adb, "-s", dev, "shell", "getprop", "sys.boot_completed"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout.strip()
        if booted == "1":
            return {"ok": True, "already_running": True, "device_id": dev, "avd": avd or "running"}

    target_avd = avd or (info["avds"][0] if info["avds"] else None)
    if not target_avd:
        raise RuntimeError("no Android AVD found; create one in Android Studio or avdmanager")
    if info["avds"] and target_avd not in info["avds"]:
        raise ValueError(f"unknown AVD '{target_avd}' (available: {info['avds']})")

    cmd = [emu, "-avd", target_avd, "-no-audio", "-no-boot-anim", "-no-snapshot"]
    if headless:
        cmd.append("-no-window")
    env = _augmented_env(info["flutter_bin"], {"sdk_root": info["sdk_root"], "adb": adb, "emulator": emu})
    if log_path:
        os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)
    else:
        log_dir = os.path.realpath(os.path.expanduser(os.environ.get("STATE_DIR") or "~/.local/share/remote-worker"))
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "emulator.log")
    with open(log_path, "ab") as log_f:
        subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    deadline = time.monotonic() + max(30, min(300, int(timeout_s)))
    last_dev: str | None = None
    while time.monotonic() < deadline:
        cur = list_android_devices()
        for d in cur["devices"]:
            if d["state"] == "device" and d["id"].startswith("emulator-"):
                last_dev = d["id"]
                chk = subprocess.run(
                    [adb, "-s", last_dev, "shell", "getprop", "sys.boot_completed"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if chk.stdout.strip() == "1":
                    return {"ok": True, "already_running": False, "device_id": last_dev, "avd": target_avd}
        time.sleep(2.0)

    raise TimeoutError(f"Android emulator '{target_avd}' did not finish booting within {timeout_s}s (last_dev={last_dev})")


def detect_android_package(repo_dir: str) -> str | None:
    """Detect Android applicationId from Gradle build files or AndroidManifest.xml."""
    for rel in ("android/app/build.gradle.kts", "android/app/build.gradle"):
        p = os.path.join(repo_dir, rel)
        if os.path.isfile(p):
            with open(p, encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r'applicationId\s*[=]?\s*["\']([a-zA-Z0-9._-]+)["\']', txt)
            if m:
                return m.group(1)
    manifest = os.path.join(repo_dir, "android", "app", "src", "main", "AndroidManifest.xml")
    if os.path.isfile(manifest):
        with open(manifest, encoding="utf-8", errors="ignore") as f:
            txt = f.read()
        m = re.search(r'package\s*=\s*["\']([a-zA-Z0-9._-]+)["\']', txt)
        if m:
            return m.group(1)
    return None


def launch_flutter_android(
    repo_dir: str,
    branch: str,
    device_id: str | None = None,
    timeout_s: int = 300,
    extra_secrets: Iterable[str] = (),
    log_file: str | None = None,
) -> dict[str, Any]:
    """Build debug APK, install onto Android emulator/device, and launch the app."""
    if is_protected_branch(branch):
        raise ValueError(f"refusing protected branch '{branch}' for android.launch_flutter")
    flutter_bin = resolve_flutter_bin()
    if not flutter_bin:
        raise FileNotFoundError("flutter binary not found (set FLUTTER_BIN or install via FVM/PATH)")
    sdk = resolve_android_sdk()
    adb, dev = _pick_online_device(device_id)
    pkg = detect_android_package(repo_dir)
    if not pkg:
        raise ValueError(f"could not detect Android applicationId in '{repo_dir}'")

    def _log(msg: str):
        if log_file:
            os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
            with open(log_file, "a", encoding="utf-8") as lf:
                lf.write(redact_secrets(msg, extra_secrets) + "\n")

    env = _augmented_env(flutter_bin, sdk)
    t0 = time.monotonic()
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    clamped = max(60, min(900, int(timeout_s)))

    steps = [
        [flutter_bin, "pub", "get"],
        [flutter_bin, "build", "apk", "--debug"],
    ]
    for cmd in steps:
        _log(f"$ {' '.join(cmd)}")
        proc = subprocess.run(cmd, cwd=repo_dir, env=env, capture_output=True, text=True, timeout=clamped)
        stdout_parts.append(proc.stdout)
        stderr_parts.append(proc.stderr)
        if proc.stdout:
            _log(proc.stdout[-2000:])
        if proc.stderr:
            _log(proc.stderr[-2000:])
        if proc.returncode != 0:
            return {
                "ok": False,
                "stage": " ".join(cmd[:3]),
                "exit_code": proc.returncode,
                "device_id": dev,
                "package": pkg,
                "duration_s": round(time.monotonic() - t0, 2),
                "stdout_tail": redact_secrets("\n".join("\n".join(stdout_parts).splitlines()[-50:]), extra_secrets),
                "stderr_tail": redact_secrets("\n".join("\n".join(stderr_parts).splitlines()[-50:]), extra_secrets),
                "uat_mode": "android-emulator",
            }

    apk_path = os.path.join(repo_dir, "build", "app", "outputs", "flutter-apk", "app-debug.apk")
    if not os.path.isfile(apk_path):
        raise FileNotFoundError(f"built APK not found at {apk_path}")

    for cmd in (
        [adb, "-s", dev, "install", "-r", apk_path],
        [adb, "-s", dev, "shell", "monkey", "-p", pkg, "-c", "android.intent.category.LAUNCHER", "1"],
    ):
        proc = subprocess.run(cmd, cwd=repo_dir, env=env, capture_output=True, text=True, timeout=120)
        stdout_parts.append(proc.stdout)
        stderr_parts.append(proc.stderr)
        if proc.returncode != 0:
            return {
                "ok": False,
                "stage": cmd[3],
                "exit_code": proc.returncode,
                "device_id": dev,
                "package": pkg,
                "duration_s": round(time.monotonic() - t0, 2),
                "stdout_tail": redact_secrets("\n".join("\n".join(stdout_parts).splitlines()[-50:]), extra_secrets),
                "stderr_tail": redact_secrets("\n".join("\n".join(stderr_parts).splitlines()[-50:]), extra_secrets),
                "uat_mode": "android-emulator",
            }

    time.sleep(2.5)
    return {
        "ok": True,
        "device_id": dev,
        "package": pkg,
        "apk_path": apk_path,
        "duration_s": round(time.monotonic() - t0, 2),
        "stdout_tail": redact_secrets("\n".join("\n".join(stdout_parts).splitlines()[-40:]), extra_secrets),
        "stderr_tail": redact_secrets("\n".join("\n".join(stderr_parts).splitlines()[-20:]), extra_secrets),
        "uat_mode": "android-emulator",
    }


def parse_ui_tree_xml(xml_text: str, max_nodes: int = 80) -> list[dict[str, Any]]:
    """Parse Android `uiautomator` XML into compact labeled/interactive nodes with center coordinates."""
    root = ET.fromstring(xml_text)
    nodes: list[dict[str, Any]] = []
    for elem in root.iter("node"):
        text = (elem.attrib.get("text") or "").strip()
        desc = (elem.attrib.get("content-desc") or "").strip()
        res_id = (elem.attrib.get("resource-id") or "").strip()
        clickable = elem.attrib.get("clickable") == "true"
        if not (text or desc or res_id or clickable):
            continue
        bounds = elem.attrib.get("bounds") or ""
        m = BOUNDS_RE.match(bounds)
        cx = cy = None
        if m:
            x1, y1, x2, y2 = (int(m.group(i)) for i in range(1, 5))
            cx = (x1 + x2) // 2
            cy = (y1 + y2) // 2
        nodes.append(
            {
                "text": text,
                "content_desc": desc,
                "resource_id": res_id,
                "class": (elem.attrib.get("class") or "").split(".")[-1],
                "clickable": clickable,
                "bounds": bounds,
                "center_x": cx,
                "center_y": cy,
            }
        )
        if len(nodes) >= max_nodes:
            break
    return nodes


def dump_android_ui_tree(device_id: str | None = None, max_nodes: int = 80) -> dict[str, Any]:
    """Dump the live Android UI hierarchy via `uiautomator`."""
    adb, dev = _pick_online_device(device_id)
    dump_proc = subprocess.run(
        [adb, "-s", dev, "shell", "uiautomator", "dump", "/sdcard/window_dump.xml"],
        capture_output=True,
        text=True,
        timeout=20,
    )
    if dump_proc.returncode != 0:
        raise RuntimeError(f"uiautomator dump failed: {dump_proc.stderr.strip() or dump_proc.stdout.strip()}")
    cat_proc = subprocess.run(
        [adb, "-s", dev, "shell", "cat", "/sdcard/window_dump.xml"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    nodes = parse_ui_tree_xml(cat_proc.stdout, max_nodes=max(1, min(200, int(max_nodes))))
    return {"device_id": dev, "count": len(nodes), "nodes": nodes}


ALLOWED_INTERACT_ACTIONS = frozenset({"tap", "swipe", "text", "keyevent"})


def android_interact(
    action: str,
    device_id: str | None = None,
    x: int | None = None,
    y: int | None = None,
    x2: int | None = None,
    y2: int | None = None,
    text: str | None = None,
    keycode: str | None = None,
    duration_ms: int = 250,
) -> dict[str, Any]:
    """Perform an allowlisted input gesture on an Android device via `adb shell input`."""
    act = (action or "").strip().lower()
    if act not in ALLOWED_INTERACT_ACTIONS:
        raise ValueError(f"unsupported action '{action}' (allowed: {sorted(ALLOWED_INTERACT_ACTIONS)})")
    adb, dev = _pick_online_device(device_id)

    if act == "tap":
        if x is None or y is None:
            raise ValueError("tap requires x and y")
        cmd = [adb, "-s", dev, "shell", "input", "tap", str(int(x)), str(int(y))]
    elif act == "swipe":
        if None in (x, y, x2, y2):
            raise ValueError("swipe requires x, y, x2, y2")
        dur = max(50, min(5000, int(duration_ms)))
        cmd = [adb, "-s", dev, "shell", "input", "swipe", str(int(x)), str(int(y)), str(int(x2)), str(int(y2)), str(dur)]
    elif act == "text":
        if text is None:
            raise ValueError("text requires non-empty text")
        escaped = str(text).replace(" ", "%s")
        cmd = [adb, "-s", dev, "shell", "input", "text", escaped]
    else:  # keyevent
        if not keycode:
            raise ValueError("keyevent requires keycode (e.g. KEYCODE_BACK, KEYCODE_HOME, KEYCODE_ENTER)")
        cmd = [adb, "-s", dev, "shell", "input", "keyevent", str(keycode)]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        raise RuntimeError(f"adb input {act} failed: {proc.stderr.strip() or proc.stdout.strip()}")
    time.sleep(0.6)
    return {"ok": True, "device_id": dev, "action": act}


def capture_android_screenshot(
    out_dir: str,
    device_id: str | None = None,
    name: str = "android_screen",
    max_width: int = 540,
) -> dict[str, Any]:
    """Capture full PNG screenshot from Android and create a compact JPEG preview for MCP/Discord."""
    from PIL import Image

    adb, dev = _pick_online_device(device_id)
    os.makedirs(out_dir, exist_ok=True)
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in name) or "android_screen"
    png_path = os.path.join(out_dir, f"{safe_name}.png")
    jpg_path = os.path.join(out_dir, f"{safe_name}_preview.jpg")

    proc = subprocess.run([adb, "-s", dev, "exec-out", "screencap", "-p"], capture_output=True, timeout=20)
    if proc.returncode != 0 or not proc.stdout.startswith(b"\x89PNG"):
        raise RuntimeError(f"screencap failed on {dev} (exit={proc.returncode})")
    with open(png_path, "wb") as f:
        f.write(proc.stdout)

    im = Image.open(png_path).convert("RGB")
    w, h = im.size
    mw = max(240, min(1080, int(max_width)))
    if w > mw:
        nh = max(1, round(h * mw / w))
        preview = im.resize((mw, nh), Image.Resampling.LANCZOS)
    else:
        preview = im
    pw, ph = preview.size
    preview.save(jpg_path, "JPEG", quality=80, optimize=True)
    with open(jpg_path, "rb") as f:
        jpg_bytes = f.read()

    return {
        "device_id": dev,
        "path": png_path,
        "preview_path": jpg_path,
        "artifact_name": os.path.basename(png_path),
        "preview_artifact_name": os.path.basename(jpg_path),
        "width": w,
        "height": h,
        "preview_width": pw,
        "preview_height": ph,
        "mime": "image/jpeg",
        "size_bytes": len(jpg_bytes),
        "base64_data": base64.b64encode(jpg_bytes).decode("ascii"),
    }


_REC_LOCK = threading.Lock()
_ACTIVE_RECORDINGS: dict[str, dict[str, Any]] = {}


def list_active_recordings() -> list[dict[str, Any]]:
    """Return metadata for currently active Android screen recordings (safe JSON serializable)."""
    now = time.monotonic()
    with _REC_LOCK:
        items = list(_ACTIVE_RECORDINGS.values())
    out: list[dict[str, Any]] = []
    for rec in items:
        out.append(
            {
                "recording_id": rec["recording_id"],
                "device_id": rec["device_id"],
                "name": rec["name"],
                "elapsed_s": round(max(0.0, now - rec["started_at"]), 1),
                "max_duration_s": rec["max_duration_s"],
            }
        )
    return out


def start_android_screenrecord(
    device_id: str | None = None,
    max_duration_s: int = 45,
    bit_rate: int = 1_500_000,
    size: str | None = None,
    name: str = "android_rec",
) -> dict[str, Any]:
    """Start `adb shell screenrecord` on an online Android device (non-blocking)."""
    adb, dev = _pick_online_device(device_id)
    dur = max(3, min(180, int(max_duration_s)))
    br = max(500_000, min(4_000_000, int(bit_rate)))
    safe_name = "".join(c if c.isalnum() or c in "-_" else "_" for c in (name or "android_rec")) or "android_rec"
    rec_id = uuid.uuid4().hex[:8]
    remote_path = f"/sdcard/rw_rec_{rec_id}.mp4"

    sr_parts = ["screenrecord", "--bit-rate", str(br), "--time-limit", str(dur)]
    if size and re.fullmatch(r"\d{3,4}x\d{3,4}", str(size).strip()):
        sr_parts.extend(["--size", str(size).strip()])
    sr_parts.append(remote_path)
    sr_cmd = " ".join(sr_parts)
    shell_cmd = f"{sr_cmd} & echo $!; wait"

    proc = subprocess.Popen(
        [adb, "-s", dev, "shell", shell_cmd],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )

    remote_pid: str | None = None
    if proc.stdout is not None:
        # Read PID printed immediately before `wait` blocks on screenrecord.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            line = proc.stdout.readline().strip()
            if line and line.isdigit():
                remote_pid = line
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)

    if proc.poll() is not None and proc.returncode != 0:
        err = ""
        if proc.stderr is not None:
            err = proc.stderr.read().strip()
        raise RuntimeError(f"screenrecord failed to start on {dev}: {err or f'exit={proc.returncode}'}")

    rec = {
        "recording_id": rec_id,
        "adb": adb,
        "device_id": dev,
        "remote_path": remote_path,
        "remote_pid": remote_pid,
        "name": safe_name,
        "proc": proc,
        "started_at": time.monotonic(),
        "max_duration_s": dur,
        "bit_rate": br,
    }
    with _REC_LOCK:
        _ACTIVE_RECORDINGS[rec_id] = rec

    return {
        "ok": True,
        "recording_id": rec_id,
        "device_id": dev,
        "remote_path": remote_path,
        "remote_pid": remote_pid,
        "max_duration_s": dur,
        "bit_rate": br,
    }


def stop_android_screenrecord(
    out_dir: str,
    recording_id: str | None = None,
) -> dict[str, Any]:
    """Stop an active screen recording cleanly via SIGINT, finalize MP4, pull locally, and remove remote temp file."""
    with _REC_LOCK:
        if recording_id:
            rec = _ACTIVE_RECORDINGS.pop(recording_id, None)
        elif _ACTIVE_RECORDINGS:
            last_key = list(_ACTIVE_RECORDINGS.keys())[-1]
            rec = _ACTIVE_RECORDINGS.pop(last_key)
        else:
            rec = None

    if rec is None:
        raise ValueError(f"no active recording found{f' for id {recording_id}' if recording_id else ''}")

    adb = rec["adb"]
    dev = rec["device_id"]
    remote_path = rec["remote_path"]
    remote_pid = rec.get("remote_pid")
    rec_id = rec["recording_id"]
    safe_name = rec["name"]
    proc = rec["proc"]
    elapsed = max(0.0, time.monotonic() - rec["started_at"])

    # Send SIGINT (kill -2) so Android MediaMuxer writes a valid MP4 moov atom.
    stop_cmd = f"kill -2 {remote_pid}" if remote_pid else "pkill -2 screenrecord"
    try:
        subprocess.run([adb, "-s", dev, "shell", stop_cmd], capture_output=True, text=True, timeout=10)
    except Exception:
        pass

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()

    time.sleep(0.8)

    os.makedirs(out_dir, exist_ok=True)
    local_mp4 = os.path.join(out_dir, f"{safe_name}_{rec_id}.mp4")
    pull = subprocess.run([adb, "-s", dev, "pull", remote_path, local_mp4], capture_output=True, text=True, timeout=60)
    try:
        subprocess.run([adb, "-s", dev, "shell", "rm", "-f", remote_path], capture_output=True, text=True, timeout=10)
    except Exception:
        pass

    if pull.returncode != 0 or not os.path.isfile(local_mp4):
        raise RuntimeError(f"adb pull screenrecord failed: {(pull.stderr or pull.stdout).strip()}")

    sz = os.path.getsize(local_mp4)
    if sz <= 1024:
        raise RuntimeError(f"recorded MP4 is unexpectedly small ({sz} bytes)")

    return {
        "ok": True,
        "recording_id": rec_id,
        "device_id": dev,
        "path": local_mp4,
        "artifact_name": os.path.basename(local_mp4),
        "size_bytes": sz,
        "mime": "video/mp4",
        "duration_s": round(elapsed, 2),
    }


def record_android_steps(
    out_dir: str,
    steps: list[dict[str, Any]],
    device_id: str | None = None,
    max_duration_s: int = 60,
    bit_rate: int = 1_500_000,
    name: str = "android_demo",
) -> dict[str, Any]:
    """Start screen recording, execute a sequence of allowlisted android_interact steps, and pull the finalized MP4."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("record_steps requires a non-empty 'steps' list")

    started = start_android_screenrecord(
        device_id=device_id,
        max_duration_s=max_duration_s,
        bit_rate=bit_rate,
        name=name,
    )
    rec_id = started["recording_id"]
    dev = started["device_id"]
    executed = 0
    step_err: str | None = None
    try:
        time.sleep(0.5)
        for step in steps:
            if not isinstance(step, dict):
                continue
            android_interact(
                action=step.get("action", ""),
                device_id=dev,
                x=step.get("x"),
                y=step.get("y"),
                x2=step.get("x2"),
                y2=step.get("y2"),
                text=step.get("text"),
                keycode=step.get("keycode"),
                duration_ms=int(step.get("duration_ms", 250)),
            )
            executed += 1
            delay_ms = max(0, min(5000, int(step.get("delay_ms", 350))))
            if delay_ms > 0:
                time.sleep(delay_ms / 1000.0)
        time.sleep(0.8)
    except Exception as e:
        step_err = f"{type(e).__name__}: {e}"
    finally:
        stopped = stop_android_screenrecord(out_dir=out_dir, recording_id=rec_id)

    res = {**stopped, "steps_executed": executed}
    if step_err:
        res["step_error"] = step_err
    return res
