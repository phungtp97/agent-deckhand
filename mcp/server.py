#!/usr/bin/env python3
"""
Reusable local stdio MCP server for headless Flutter mobile testing on Linux.

Architecture:
- Strictly local stdio JSON-RPC 2.0 MCP server (zero public network endpoints).
- Manages a private headless Xvfb display + Mesa llvmpipe software OpenGL
  (LIBGL_ALWAYS_SOFTWARE=1), requiring no KVM or GPU.
- Embeds and delegates core Flutter lifecycle, DTD, VM Service, Inspector,
  Flutter Driver, Hot Reload/Restart, Logs, and Runtime Errors directly to the
  official first-party `dart mcp-server --enable all` shipped with Flutter.
- Adds only the missing mobile-testing glue:
  * Auto-managed Xvfb + DTD/VM Service connection on launch
  * Live iOS/Android simulated display profile switching
  * Structured live SemanticsNode tree + Semantics.identifier (accessibility ID) lookup
  * Directional swipe helper & simulated phone-frame PNG screenshots
  * Linux `-d linux` integration_test execution
"""

import atexit
import base64
import json
import os
import select
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


_FLUTTER_HOME = os.path.expanduser("~/.local/share/agent-deckhand/flutter")
_LEGACY_FLUTTER_HOME = os.path.expanduser("~/.local/share/flutter-mobile-worker/flutter")  # pre-rename installs
DEFAULT_FLUTTER_BIN = os.path.join(
    os.environ.get("FLUTTER_ROOT")
    or (_FLUTTER_HOME if os.path.isdir(_FLUTTER_HOME) or not os.path.isdir(_LEGACY_FLUTTER_HOME) else _LEGACY_FLUTTER_HOME),
    "bin",
)


def _find_flutter_bin_dir() -> str:
    env_root = os.environ.get("FLUTTER_ROOT")
    if env_root and os.path.isdir(os.path.join(env_root, "bin")):
        return os.path.join(env_root, "bin")
    if os.path.isdir(DEFAULT_FLUTTER_BIN):
        return DEFAULT_FLUTTER_BIN
    which = shutil.which("flutter")
    if which:
        return os.path.dirname(os.path.realpath(which))
    raise RuntimeError("Could not locate Flutter SDK bin directory (set FLUTTER_ROOT or PATH)")


class XvfbManager:
    """Manages a private headless Xvfb display for software-rendered Flutter Linux apps."""

    def __init__(self, width: int = 480, height: int = 960, depth: int = 24):
        self.width = width
        self.height = height
        self.depth = depth
        self.display: Optional[str] = None
        self.proc: Optional[subprocess.Popen] = None

    def ensure_started(self) -> str:
        if self.proc is not None and self.proc.poll() is None and self.display:
            return self.display
        for disp_num in range(90, 140):
            lock = f"/tmp/.X{disp_num}-lock"
            sock = f"/tmp/.X11-unix/X{disp_num}"
            if os.path.exists(lock) or os.path.exists(sock):
                continue
            disp = f":{disp_num}"
            p = subprocess.Popen(
                [
                    "Xvfb", disp, "-screen", "0", f"{self.width}x{self.height}x{self.depth}",
                    "-ac", "+extension", "GLX", "+render", "-noreset", "-nolisten", "tcp",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            time.sleep(0.35)
            if p.poll() is None:
                self.proc = p
                self.display = disp
                return disp
        raise RuntimeError("Failed to start Xvfb on displays :90-:139")

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        self.display = None


class DartMcpBridge:
    """JSON-RPC 2.0 stdio client driving the official `dart mcp-server --enable all`."""

    def __init__(self, flutter_bin: str, env: Dict[str, str], initial_roots: List[str]):
        self.flutter_bin = flutter_bin
        self.env = env
        self.roots = [self._to_file_uri(r) for r in initial_roots]
        self.proc: Optional[subprocess.Popen] = None
        self._next_id = 1
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[int, Tuple[threading.Event, List[Dict[str, Any]]]] = {}
        self._started = False
        self._stderr_lines: List[str] = []

    @staticmethod
    def _to_file_uri(path: str) -> str:
        if path.startswith("file://"):
            return path
        return "file://" + os.path.abspath(path)

    def _drain_stderr(self, pipe) -> None:
        try:
            for line in pipe:
                self._stderr_lines.append(line.rstrip())
                if len(self._stderr_lines) > 200:
                    self._stderr_lines = self._stderr_lines[-200:]
        except Exception:
            pass

    def _reader_loop(self, pipe) -> None:
        try:
            for line in pipe:
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                # Handle server-initiated requests immediately (e.g. roots/list)
                if "method" in msg and "id" in msg:
                    if msg["method"] == "roots/list":
                        self._send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "result": {
                                "roots": [{"uri": u, "name": os.path.basename(u)} for u in self.roots]
                            },
                        })
                    else:
                        self._send({
                            "jsonrpc": "2.0",
                            "id": msg["id"],
                            "error": {"code": -32601, "message": f"Unsupported client method: {msg['method']}"},
                        })
                    continue
                if "id" in msg and msg["id"] is not None:
                    req_id = msg["id"]
                    with self._pending_lock:
                        entry = self._pending.get(req_id)
                    if entry is not None:
                        ev, box = entry
                        box.append(msg)
                        ev.set()
        finally:
            # Wake any pending waiters if pipe closes
            with self._pending_lock:
                for ev, _ in self._pending.values():
                    ev.set()

    def ensure_started(self) -> None:
        if self._started and self.proc is not None and self.proc.poll() is None:
            return
        dart_exe = os.path.join(self.flutter_bin, "dart")
        flutter_root = os.path.dirname(self.flutter_bin)
        self.proc = subprocess.Popen(
            [dart_exe, "mcp-server", "--enable", "all", "--flutter-sdk", flutter_root],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            text=True,
            bufsize=1,
        )
        threading.Thread(target=self._drain_stderr, args=(self.proc.stderr,), daemon=True).start()
        threading.Thread(target=self._reader_loop, args=(self.proc.stdout,), daemon=True).start()
        init_res = self._request("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {"roots": {"listChanged": True}},
            "clientInfo": {"name": "flutter-mobile-runtime-mcp", "version": "1.0.0"},
        })
        if "error" in init_res:
            raise RuntimeError(f"dart mcp-server initialize failed: {init_res['error']}")
        self._notify("notifications/initialized", {})
        time.sleep(0.15)
        self._started = True

    def add_root(self, path: str) -> None:
        uri = self._to_file_uri(path)
        if uri not in self.roots:
            self.roots.append(uri)
        if self._started and self.proc and self.proc.poll() is None:
            try:
                self.call_tool("roots", {"command": "add", "uris": [uri]})
            except Exception:
                pass

    def _send(self, obj: Dict[str, Any]) -> None:
        with self._write_lock:
            assert self.proc and self.proc.stdin
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()

    def _notify(self, method: str, params: Dict[str, Any]) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: Dict[str, Any], timeout: float = 180.0) -> Dict[str, Any]:
        ev = threading.Event()
        box: List[Dict[str, Any]] = []
        with self._pending_lock:
            req_id = self._next_id
            self._next_id += 1
            self._pending[req_id] = (ev, box)
        try:
            self._send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            if not ev.wait(timeout=timeout):
                raise TimeoutError(f"dart mcp-server request '{method}' timed out after {timeout}s")
            if not box:
                err = "\n".join(self._stderr_lines[-20:])
                raise RuntimeError(f"dart mcp-server exited unexpectedly ({self.proc.poll() if self.proc else '?'}): {err}")
            return box[0]
        finally:
            with self._pending_lock:
                self._pending.pop(req_id, None)

    def call_tool(self, name: str, arguments: Dict[str, Any], timeout: float = 180.0) -> Dict[str, Any]:
        self.ensure_started()
        resp = self._request("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        if "error" in resp:
            raise RuntimeError(f"dart mcp-server tool '{name}' RPC error: {resp['error']}")
        result = resp.get("result", {})
        if result.get("isError"):
            text = "\n".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
            raise RuntimeError(f"dart mcp-server tool '{name}' returned error: {text or result}")
        return result

    @staticmethod
    def extract_text(result: Dict[str, Any]) -> str:
        parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
        return "\n".join(parts).strip()

    @staticmethod
    def extract_json(result: Dict[str, Any]) -> Any:
        if "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        txt = DartMcpBridge.extract_text(result)
        if not txt:
            return {}
        try:
            return json.loads(txt)
        except json.JSONDecodeError:
            return {"raw": txt}

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        self._started = False


class FlutterMobileRuntimeServer:
    """MCP server coordinating Xvfb, official dart mcp-server, and mobile testing tools."""

    def __init__(self) -> None:
        self.flutter_bin = _find_flutter_bin_dir()
        self.xvfb = XvfbManager()
        self.bridge: Optional[DartMcpBridge] = None
        self.pid: Optional[int] = None
        self.dtd_uri: Optional[str] = None
        self.app_uri: Optional[str] = None
        self.isolate_id: Optional[str] = None
        self.project_root: Optional[str] = None
        self.active_profile: str = "iphone15"
        atexit.register(self.cleanup)

    def _runtime_env(self) -> Dict[str, str]:
        disp = self.xvfb.ensure_started()
        env = os.environ.copy()
        env["PATH"] = self.flutter_bin + ":" + env.get("PATH", "")
        env["DISPLAY"] = disp
        env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        env["MESA_GL_VERSION_OVERRIDE"] = "3.3"
        return env

    def _ensure_bridge(self, root: Optional[str] = None) -> DartMcpBridge:
        env = self._runtime_env()
        if self.bridge is None:
            roots = [root] if root else [os.getcwd()]
            self.bridge = DartMcpBridge(self.flutter_bin, env, roots)
            self.bridge.ensure_started()
        elif root:
            self.bridge.add_root(root)
        return self.bridge

    def cleanup(self) -> None:
        if self.pid and self.bridge:
            try:
                self.bridge.call_tool("stop_app", {"pid": self.pid}, timeout=10)
            except Exception:
                pass
            self.pid = None
        if self.bridge:
            self.bridge.stop()
            self.bridge = None
        self.xvfb.stop()

    def _refresh_isolate_id(self) -> str:
        assert self.bridge and self.app_uri
        res = self.bridge.call_tool("vm_service", {
            "command": "callMethod",
            "appUri": self.app_uri,
            "method": "getVM",
        })
        data = DartMcpBridge.extract_json(res)
        # Extract isolate id from structured or nested response
        isolates = None
        if isinstance(data, dict):
            if "isolates" in data:
                isolates = data["isolates"]
            elif isinstance(data.get("result"), dict):
                isolates = data["result"].get("isolates")
            elif isinstance(data.get("json"), dict):
                isolates = data["json"].get("isolates")
        if not isolates:
            # Fallback regex search on raw text
            raw = DartMcpBridge.extract_text(res)
            import re
            m = re.search(r"isolates/[0-9]+", raw)
            if m:
                self.isolate_id = m.group(0)
                return self.isolate_id
            raise RuntimeError(f"Could not find isolateId in getVM response: {data}")
        self.isolate_id = isolates[0]["id"]
        return self.isolate_id

    def _call_vm_extension(self, method: str, args: Optional[Dict[str, Any]] = None) -> Any:
        assert self.bridge and self.app_uri
        if not self.isolate_id:
            self._refresh_isolate_id()
        payload: Dict[str, Any] = {
            "command": "callMethod",
            "appUri": self.app_uri,
            "method": method,
            "isolateId": self.isolate_id,
        }
        if args:
            payload["arguments"] = args
        res = self.bridge.call_tool("vm_service", payload)
        data = DartMcpBridge.extract_json(res)
        # Official vm_service tool may wrap ServiceExtensionResponse JSON
        if isinstance(data, dict) and "json" in data and isinstance(data["json"], dict):
            return data["json"]
        if isinstance(data, dict) and "result" in data and isinstance(data["result"], dict):
            return data["result"]
        return data

    @staticmethod
    def _finder_args(by: str, value: str) -> Dict[str, Any]:
        if by == "text":
            return {"finderType": "ByText", "text": value}
        if by == "key":
            return {"finderType": "ByValueKey", "keyValueString": value, "keyValueType": "String"}
        if by == "semantics_label":
            return {"finderType": "BySemanticsLabel", "label": value}
        if by == "tooltip":
            return {"finderType": "ByTooltipMessage", "text": value}
        if by == "type":
            return {"finderType": "ByType", "type": value}
        raise ValueError(f"Unsupported flutter_driver finder '{by}'")

    @staticmethod
    def _find_semantics_by_identifier(node: Dict[str, Any], identifier: str) -> Optional[Dict[str, Any]]:
        if node.get("identifier") == identifier:
            return node
        for child in node.get("children", []):
            found = FlutterMobileRuntimeServer._find_semantics_by_identifier(child, identifier)
            if found:
                return found
        return None

    # ---------------- MCP Tool Implementations ----------------

    def tool_launch_app(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        root = os.path.abspath(args["project_root"])
        target = args.get("target", "test_driver/main_driver.dart")
        profile = args.get("profile", "iphone15")
        timeout_s = int(args.get("timeout_s", 120))

        # Stop previous app if running
        if self.pid is not None and self.bridge is not None:
            try:
                self.bridge.call_tool("stop_app", {"pid": self.pid}, timeout=10)
            except Exception:
                pass
            self.pid = None
            self.app_uri = None
            self.isolate_id = None

        bridge = self._ensure_bridge(root)
        self.project_root = root
        self.active_profile = profile

        launch_res = bridge.call_tool(
            "launch_app",
            {
                "root": "file://" + root,
                "target": target,
                "device": "linux",
                "args": [f"--dart-define=MOBILE_PROFILE={profile}"],
                "timeout": timeout_s * 1000,
            },
            timeout=timeout_s + 30,
        )
        launch_data = DartMcpBridge.extract_json(launch_res)
        self.pid = launch_data.get("pid")
        self.dtd_uri = launch_data.get("dtdUri")
        if not self.dtd_uri:
            raise RuntimeError(f"launch_app did not return dtdUri: {launch_data}")

        # Connect official DTD and discover app VM Service URI
        bridge.call_tool("dtd", {"command": "connect", "uri": self.dtd_uri})
        # Poll briefly until app registers with DTD
        self.app_uri = None
        for _ in range(40):
            apps_res = bridge.call_tool("dtd", {"command": "listConnectedApps"})
            apps_txt = DartMcpBridge.extract_text(apps_res)
            apps_data = DartMcpBridge.extract_json(apps_res)
            import re
            candidates = [u.rstrip(".,;:") for u in re.findall(r"ws://[^\s\"'`,\)\]]+", apps_txt)]
            candidates = [u for u in candidates if u != self.dtd_uri]
            ws_first = [u for u in candidates if u.endswith("/ws")]
            if ws_first:
                self.app_uri = ws_first[0]
                break
            if candidates:
                self.app_uri = candidates[0]
                break
            if isinstance(apps_data, dict):
                for item in apps_data.get("apps", []):
                    if isinstance(item, dict) and item.get("uri"):
                        self.app_uri = item["uri"]
                        break
            if self.app_uri:
                break
            time.sleep(0.25)

        if not self.app_uri:
            raise RuntimeError("App launched, DTD connected, but no VM Service URI appeared")

        self._refresh_isolate_id()
        # Enable semantics via official Flutter Driver
        try:
            bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "set_semantics",
                "enabled": "true",
            })
        except Exception:
            pass

        elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
        return self._text_result({
            "pid": self.pid,
            "dtdUri": self.dtd_uri,
            "appUri": self.app_uri,
            "isolateId": self.isolate_id,
            "display": self.xvfb.display,
            "profile": profile,
            "launchLatencyMs": elapsed_ms,
        })

    def tool_stop_app(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        pid = args.get("pid") or self.pid
        if not pid or not self.bridge:
            return self._text_result({"success": False, "message": "No running app"})
        res = self.bridge.call_tool("stop_app", {"pid": int(pid)})
        data = DartMcpBridge.extract_json(res)
        if pid == self.pid:
            self.pid = None
            self.app_uri = None
            self.isolate_id = None
            self.dtd_uri = None
        return self._text_result({
            "success": data.get("success", True),
            "pid": pid,
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_set_device_profile(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        profile = args["profile"]
        ext_res = self._call_vm_extension("ext.mobile_runtime.setProfile", {"profile": profile})
        self.active_profile = profile
        # Also sync official Flutter platformOverride extension
        target_plat = "iOS" if profile.startswith("iphone") or profile.startswith("ipad") else "android"
        try:
            self._call_vm_extension("ext.flutter.platformOverride", {"value": target_plat})
        except Exception:
            pass
        time.sleep(0.15)
        return self._text_result({
            "profile": ext_res.get("profile", profile),
            "availableProfiles": ext_res.get("availableProfiles"),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_get_widget_tree(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        summary_only = bool(args.get("summary_only", True))
        res = self.bridge.call_tool("widget_inspector", {
            "command": "get_widget_tree",
            "summaryOnly": summary_only,
            "appUri": self.app_uri,
        })
        txt = DartMcpBridge.extract_text(res)
        return self._text_result({
            "summaryOnly": summary_only,
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            "widgetTree": txt,
        })

    def tool_get_semantics_tree(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        data = self._call_vm_extension("ext.mobile_runtime.getSemanticsTree")
        return self._text_result({
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            "profile": data.get("profile"),
            "trees": data.get("trees", []),
        })

    def tool_find_element(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        by = args["by"]
        value = str(args["value"])
        timeout_ms = int(args.get("timeout_ms", 5000))

        if by == "accessibility_id":
            deadline = time.monotonic() + timeout_ms / 1000.0
            node = None
            while time.monotonic() < deadline:
                sem = self._call_vm_extension("ext.mobile_runtime.getSemanticsTree")
                for tree in sem.get("trees", []):
                    node = self._find_semantics_by_identifier(tree, value)
                    if node:
                        break
                if node:
                    break
                time.sleep(0.1)
            return self._text_result({
                "found": node is not None,
                "by": by,
                "value": value,
                "node": node,
                "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            })

        finder = self._finder_args(by, value)
        try:
            self.bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "waitFor",
                "timeout": str(timeout_ms),
                **finder,
            })
            off_res = self.bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "get_offset",
                "offsetType": "center",
                **finder,
            })
            offset = DartMcpBridge.extract_json(off_res)
            text_val = None
            try:
                txt_res = self.bridge.call_tool("flutter_driver_command", {
                    "appUri": self.app_uri,
                    "command": "get_text",
                    **finder,
                })
                text_val = DartMcpBridge.extract_json(txt_res)
            except Exception:
                pass
            return self._text_result({
                "found": True,
                "by": by,
                "value": value,
                "center": offset,
                "text": text_val,
                "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            })
        except Exception as e:
            return self._text_result({
                "found": False,
                "by": by,
                "value": value,
                "error": str(e),
                "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            })

    def tool_tap(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        by = args["by"]
        value = str(args["value"])

        if by == "accessibility_id":
            sem = self._call_vm_extension("ext.mobile_runtime.getSemanticsTree")
            node = None
            for tree in sem.get("trees", []):
                node = self._find_semantics_by_identifier(tree, value)
                if node:
                    break
            if not node:
                raise RuntimeError(f"Element with accessibility_id '{value}' not found in semantics tree")
            rect = node["rect"]
            tap_res = self._call_vm_extension("ext.mobile_runtime.tapAt", {
                "x": str(rect["centerX"]),
                "y": str(rect["centerY"]),
            })
            return self._text_result({
                "tapped": True,
                "by": by,
                "value": value,
                "center": {"x": rect["centerX"], "y": rect["centerY"]},
                "result": tap_res,
                "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            })

        if by == "coordinates":
            x_str, y_str = [p.strip() for p in value.split(",")]
            tap_res = self._call_vm_extension("ext.mobile_runtime.tapAt", {"x": x_str, "y": y_str})
            return self._text_result({
                "tapped": True,
                "by": by,
                "value": value,
                "result": tap_res,
                "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
            })

        finder = self._finder_args(by, value)
        res = self.bridge.call_tool("flutter_driver_command", {
            "appUri": self.app_uri,
            "command": "tap",
            **finder,
        })
        return self._text_result({
            "tapped": True,
            "by": by,
            "value": value,
            "result": DartMcpBridge.extract_json(res),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_enter_text(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        text = str(args["text"])
        if args.get("by") and args.get("value"):
            self.tool_tap({"by": args["by"], "value": args["value"]})
            time.sleep(0.1)
        res = self.bridge.call_tool("flutter_driver_command", {
            "appUri": self.app_uri,
            "command": "enter_text",
            "text": text,
        })
        action = args.get("submit_action")
        if action:
            self.bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "send_text_input_action",
                "action": action,
            })
        return self._text_result({
            "entered": text,
            "result": DartMcpBridge.extract_json(res),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_scroll(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        by = args.get("by", "key")
        value = str(args["value"])
        dx = float(args.get("dx", 0.0))
        dy = float(args.get("dy", -300.0))
        duration_ms = int(args.get("duration_ms", 300))
        frequency = int(args.get("frequency", 60))

        finder = self._finder_args(by, value)
        res = self.bridge.call_tool("flutter_driver_command", {
            "appUri": self.app_uri,
            "command": "scroll",
            "dx": str(dx),
            "dy": str(dy),
            "duration": str(duration_ms * 1000),
            "frequency": str(frequency),
            **finder,
        })
        return self._text_result({
            "scrolled": True,
            "dx": dx,
            "dy": dy,
            "durationMs": duration_ms,
            "result": DartMcpBridge.extract_json(res),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_swipe(self, args: Dict[str, Any]) -> Dict[str, Any]:
        direction = args["direction"].lower()
        distance = float(args.get("distance", 350.0))
        duration_ms = int(args.get("duration_ms", 150))
        by = args.get("by", "key")
        value = str(args.get("value", "mainScrollView"))
        mapping = {
            "up": (0.0, -distance),
            "down": (0.0, distance),
            "left": (-distance, 0.0),
            "right": (distance, 0.0),
        }
        if direction not in mapping:
            raise ValueError(f"direction must be one of up/down/left/right, got '{direction}'")
        dx, dy = mapping[direction]
        return self.tool_scroll({
            "by": by,
            "value": value,
            "dx": dx,
            "dy": dy,
            "duration_ms": duration_ms,
            "frequency": 60,
        })

    def tool_capture_screenshot(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        source = args.get("source", "auto")
        output_path = args.get("output_path")
        pixel_ratio = args.get("pixel_ratio", 2.0)

        png_b64: Optional[str] = None
        meta: Dict[str, Any] = {}

        if source in ("driver",):
            res = self.bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "screenshot",
            })
            # Check for image content or base64 json
            for c in res.get("content", []):
                if c.get("type") == "image" and c.get("data"):
                    png_b64 = c["data"]
                    meta["source"] = "flutter_driver"
                    break
            if not png_b64:
                d = DartMcpBridge.extract_json(res)
                if isinstance(d, dict) and d.get("data"):
                    png_b64 = d["data"]
                    meta["source"] = "flutter_driver"

        if not png_b64 and source in ("auto", "harness"):
            ext = self._call_vm_extension("ext.mobile_runtime.screenshot", {
                "pixelRatio": str(pixel_ratio),
            })
            png_b64 = ext.get("pngBase64")
            meta.update({
                "source": "mobile_runtime_harness",
                "width": ext.get("width"),
                "height": ext.get("height"),
                "pixelRatio": ext.get("pixelRatio"),
                "profile": ext.get("profile"),
            })

        if not png_b64:
            raise RuntimeError("Failed to capture screenshot from both driver and harness")

        raw_bytes = base64.b64decode(png_b64)
        if output_path:
            os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
            with open(output_path, "wb") as f:
                f.write(raw_bytes)
            meta["outputPath"] = os.path.abspath(output_path)

        meta["bytes"] = len(raw_bytes)
        meta["latencyMs"] = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "content": [
                {"type": "text", "text": json.dumps(meta)},
                {"type": "image", "data": png_b64, "mimeType": "image/png"},
            ]
        }

    def tool_hot_reload(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        res = self.bridge.call_tool("hot_reload", {
            "appUri": self.app_uri,
            "clearRuntimeErrors": bool(args.get("clear_runtime_errors", False)),
        })
        return self._text_result({
            "result": DartMcpBridge.extract_json(res),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_hot_restart(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        preserve_profile = bool(args.get("preserve_profile", True))
        res = self.bridge.call_tool("hot_restart", {"appUri": self.app_uri})
        time.sleep(0.3)
        self._refresh_isolate_id()
        try:
            self.bridge.call_tool("flutter_driver_command", {
                "appUri": self.app_uri,
                "command": "set_semantics",
                "enabled": "true",
            })
        except Exception:
            pass
        if preserve_profile and self.active_profile:
            try:
                self._call_vm_extension("ext.mobile_runtime.setProfile", {"profile": self.active_profile})
            except Exception:
                pass
        return self._text_result({
            "result": DartMcpBridge.extract_json(res),
            "isolateId": self.isolate_id,
            "profile": self.active_profile,
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_get_logs(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.pid
        max_lines = int(args.get("max_lines", 200))
        res = self.bridge.call_tool("get_app_logs", {"pid": self.pid, "maxLines": max_lines})
        data = DartMcpBridge.extract_json(res)
        return self._text_result({
            "pid": self.pid,
            "logs": data.get("logs", []),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_get_exceptions(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        assert self.bridge and self.app_uri
        clear = bool(args.get("clear", False))
        res = self.bridge.call_tool("get_runtime_errors", {
            "appUri": self.app_uri,
            "clearRuntimeErrors": clear,
        })
        return self._text_result({
            "errors": DartMcpBridge.extract_text(res),
            "latencyMs": round((time.monotonic() - t0) * 1000.0, 1),
        })

    def tool_run_integration_test(self, args: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.monotonic()
        root = os.path.abspath(args.get("project_root") or self.project_root or os.getcwd())
        test_path = args.get("test_path", "integration_test/app_test.dart")
        env = self._runtime_env()
        flutter_exe = os.path.join(self.flutter_bin, "flutter")
        proc = subprocess.run(
            [flutter_exe, "test", test_path, "-d", "linux"],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        return self._text_result({
            "passed": proc.returncode == 0,
            "exitCode": proc.returncode,
            "testPath": test_path,
            "durationMs": round((time.monotonic() - t0) * 1000.0, 1),
            "output": (proc.stdout + "\n" + proc.stderr).strip()[-4000:],
        })

    @staticmethod
    def _text_result(obj: Any) -> Dict[str, Any]:
        return {"content": [{"type": "text", "text": json.dumps(obj, indent=2)}]}

    # ---------------- MCP Schema & Dispatch ----------------

    def tool_definitions(self) -> List[Dict[str, Any]]:
        return [
            {
                "name": "launch_app",
                "description": "Launch a Flutter app headlessly on Linux with software rendering (Xvfb + llvmpipe), auto-connect official DTD/VM Service, enable semantics, and set simulated mobile profile.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_root": {"type": "string", "description": "Absolute path to Flutter project root"},
                        "target": {"type": "string", "default": "test_driver/main_driver.dart"},
                        "profile": {"type": "string", "enum": ["iphone15", "iphone16pro", "pixel9", "pixel8a"], "default": "iphone15"},
                        "timeout_s": {"type": "integer", "default": 120},
                    },
                    "required": ["project_root"],
                },
            },
            {
                "name": "stop_app",
                "description": "Terminate the running Flutter application via official dart mcp-server stop_app.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"pid": {"type": "integer"}},
                },
            },
            {
                "name": "set_device_profile",
                "description": "Switch live between simulated iOS (iphone15, iphone16pro) and Android (pixel9, pixel8a) display profiles and Flutter TargetPlatform override.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profile": {"type": "string", "enum": ["iphone15", "iphone16pro", "pixel9", "pixel8a"]},
                    },
                    "required": ["profile"],
                },
            },
            {
                "name": "get_widget_tree",
                "description": "Retrieve the live widget tree via official Flutter Widget Inspector.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"summary_only": {"type": "boolean", "default": True}},
                },
            },
            {
                "name": "get_semantics_tree",
                "description": "Retrieve the live structured SemanticsNode tree including accessibility identifiers, labels, global rects, flags, and actions.",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "find_element",
                "description": "Find an element by text, key, semantics_label, accessibility_id (Semantics.identifier), or type.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "by": {"type": "string", "enum": ["text", "key", "semantics_label", "accessibility_id", "type"]},
                        "value": {"type": "string"},
                        "timeout_ms": {"type": "integer", "default": 5000},
                    },
                    "required": ["by", "value"],
                },
            },
            {
                "name": "tap",
                "description": "Tap an element by text, key, semantics_label, accessibility_id, type, or coordinates ('x,y').",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "by": {"type": "string", "enum": ["text", "key", "semantics_label", "accessibility_id", "type", "coordinates"]},
                        "value": {"type": "string"},
                    },
                    "required": ["by", "value"],
                },
            },
            {
                "name": "enter_text",
                "description": "Focus an optional target input widget and enter text via official Flutter Driver.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"},
                        "by": {"type": "string", "enum": ["text", "key", "semantics_label", "accessibility_id", "type"]},
                        "value": {"type": "string"},
                        "submit_action": {"type": "string", "enum": ["done", "go", "search", "send", "next", "newline"]},
                    },
                    "required": ["text"],
                },
            },
            {
                "name": "scroll",
                "description": "Scroll a widget by (dx, dy) over duration_ms via official Flutter Driver.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "by": {"type": "string", "enum": ["key", "text", "semantics_label", "type"], "default": "key"},
                        "value": {"type": "string"},
                        "dx": {"type": "number", "default": 0.0},
                        "dy": {"type": "number", "default": -300.0},
                        "duration_ms": {"type": "integer", "default": 300},
                        "frequency": {"type": "integer", "default": 60},
                    },
                    "required": ["value"],
                },
            },
            {
                "name": "swipe",
                "description": "Perform a fast directional swipe (up, down, left, right) on a widget via Flutter Driver.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                        "by": {"type": "string", "enum": ["key", "text", "semantics_label", "type"], "default": "key"},
                        "value": {"type": "string", "default": "mainScrollView"},
                        "distance": {"type": "number", "default": 350.0},
                        "duration_ms": {"type": "integer", "default": 150},
                    },
                    "required": ["direction"],
                },
            },
            {
                "name": "capture_screenshot",
                "description": "Capture a PNG screenshot of the simulated mobile device viewport (returns MCP image content and optionally writes output_path).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "output_path": {"type": "string"},
                        "source": {"type": "string", "enum": ["auto", "driver", "harness"], "default": "auto"},
                        "pixel_ratio": {"type": "number", "default": 2.0},
                    },
                },
            },
            {
                "name": "hot_reload",
                "description": "Perform stateful hot reload via official dart mcp-server.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"clear_runtime_errors": {"type": "boolean", "default": False}},
                },
            },
            {
                "name": "hot_restart",
                "description": "Perform hot restart via official dart mcp-server and optionally preserve active display profile.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"preserve_profile": {"type": "boolean", "default": True}},
                },
            },
            {
                "name": "get_logs",
                "description": "Retrieve recent stdout/stderr application logs via official dart mcp-server get_app_logs.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"max_lines": {"type": "integer", "default": 200}},
                },
            },
            {
                "name": "get_exceptions",
                "description": "Retrieve recent Flutter runtime exceptions/errors via official dart mcp-server get_runtime_errors.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"clear": {"type": "boolean", "default": False}},
                },
            },
            {
                "name": "run_integration_test",
                "description": "Run a Flutter integration_test suite headlessly on Linux software rendering (-d linux under managed Xvfb + llvmpipe).",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "project_root": {"type": "string"},
                        "test_path": {"type": "string", "default": "integration_test/app_test.dart"},
                    },
                },
            },
        ]

    def handle_request(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "flutter-mobile-runtime-mcp",
                        "version": "1.0.0",
                    },
                },
            }
        if method == "notifications/initialized":
            return None
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self.tool_definitions()},
            }
        if method == "tools/call":
            name = params.get("name", "")
            args = params.get("arguments") or {}
            dispatch = {
                "launch_app": self.tool_launch_app,
                "stop_app": self.tool_stop_app,
                "set_device_profile": self.tool_set_device_profile,
                "get_widget_tree": self.tool_get_widget_tree,
                "get_semantics_tree": self.tool_get_semantics_tree,
                "find_element": self.tool_find_element,
                "tap": self.tool_tap,
                "enter_text": self.tool_enter_text,
                "scroll": self.tool_scroll,
                "swipe": self.tool_swipe,
                "capture_screenshot": self.tool_capture_screenshot,
                "hot_reload": self.tool_hot_reload,
                "hot_restart": self.tool_hot_restart,
                "get_logs": self.tool_get_logs,
                "get_exceptions": self.tool_get_exceptions,
                "run_integration_test": self.tool_run_integration_test,
            }
            if name not in dispatch:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            try:
                res = dispatch[name](args)
                return {"jsonrpc": "2.0", "id": req_id, "result": res}
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}],
                    },
                }

        if req_id is not None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        return None

    def serve_stdio(self) -> None:
        def _sig_handler(_signum, _frame):
            self.cleanup()
            sys.exit(0)

        signal.signal(signal.SIGTERM, _sig_handler)
        signal.signal(signal.SIGINT, _sig_handler)

        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as e:
                resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(e)}}
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
                continue
            resp = self.handle_request(msg)
            if resp is not None:
                sys.stdout.write(json.dumps(resp) + "\n")
                sys.stdout.flush()
        self.cleanup()


if __name__ == "__main__":
    FlutterMobileRuntimeServer().serve_stdio()
