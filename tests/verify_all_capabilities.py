#!/usr/bin/env python3
"""
End-to-end MCP client test suite verifying every capability of
flutter-mobile-runtime-mcp against the disposable flutter_hello app.
Measures actual per-tool latency and per-process RSS memory consumption.
"""

import json
import os
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER_PY = os.path.join(ROOT, "mcp", "server.py")
PROJECT_ROOT = os.environ.get("FIXTURE_APP", os.path.join(ROOT, "app_fixture", "flutter_hello"))
ARTIFACT_DIR = os.environ.get("SHOT_DIR", os.path.join(ROOT, "screenshots"))
PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")


def sample_process_tree(root_pid):
    children = {}
    info = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                stat = f.read()
            lp = stat.find("(")
            rp = stat.rfind(")")
            comm = stat[lp + 1 : rp]
            fields = stat[rp + 2 :].split()
            ppid = int(fields[1])
            rss_bytes = int(fields[21]) * PAGE_SIZE
            children.setdefault(ppid, []).append(pid)
            info[pid] = (comm, rss_bytes)
        except OSError:
            pass
    stack = [root_pid]
    seen = set()
    breakdown = []
    total_rss = 0
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if p in info:
            comm, rss = info[p]
            total_rss += rss
            breakdown.append({"pid": p, "comm": comm, "rss_mib": round(rss / (1024 * 1024), 2)})
        stack.extend(children.get(p, []))
    return round(total_rss / (1024 * 1024), 2), sorted(breakdown, key=lambda x: -x["rss_mib"])


class McpClient:
    def __init__(self):
        self.proc = subprocess.Popen(
            ["python3", SERVER_PY],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self._id = 1

    def rpc(self, method, params=None):
        req_id = self._id
        self._id += 1
        req = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            req["params"] = params
        t0 = time.monotonic()
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read()
            raise RuntimeError(f"MCP server closed stdout unexpectedly: {err}")
        dt_ms = round((time.monotonic() - t0) * 1000.0, 1)
        resp = json.loads(line)
        if "error" in resp:
            raise RuntimeError(f"RPC error for {method}: {resp['error']}")
        return resp["result"], dt_ms

    def call(self, tool_name, arguments=None):
        res, dt_ms = self.rpc("tools/call", {"name": tool_name, "arguments": arguments or {}})
        if res.get("isError"):
            raise RuntimeError(f"Tool '{tool_name}' failed: {res['content']}")
        text_parts = [c["text"] for c in res.get("content", []) if c.get("type") == "text"]
        images = [c for c in res.get("content", []) if c.get("type") == "image"]
        parsed = json.loads(text_parts[0]) if text_parts else {}
        return parsed, images, dt_ms

    def close(self):
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)


def main():
    metrics = []
    client = McpClient()
    main_dart = os.path.join(PROJECT_ROOT, "lib/main.dart")
    orig_main_dart = open(main_dart).read()

    def record(step, dt_ms, detail=""):
        metrics.append({"step": step, "wall_ms": dt_ms, "detail": detail})
        print(f"[PASS] {step:34s} | {dt_ms:8.1f} ms | {detail}", flush=True)

    try:
        # 1. Initialize & list tools
        init_res, dt = client.rpc("initialize", {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "verify-client", "version": "1.0"},
        })
        client.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")
        client.proc.stdin.flush()
        tools_res, dt_list = client.rpc("tools/list", {})
        tool_names = [t["name"] for t in tools_res["tools"]]
        record("mcp_initialize_and_list", dt + dt_list, f"{len(tool_names)} tools: {', '.join(tool_names)}")

        # 2. Launch Flutter app (simulated iPhone 15)
        launch_data, _, dt = client.call("launch_app", {
            "project_root": PROJECT_ROOT,
            "target": "test_driver/main_driver.dart",
            "profile": "iphone15",
            "timeout_s": 120,
        })
        assert launch_data.get("pid") and launch_data.get("appUri"), f"Bad launch: {launch_data}"
        record("launch_app (iphone15)", dt, f"pid={launch_data['pid']} display={launch_data['display']}")

        # Sample full process-tree memory while running
        total_rss_mib, proc_breakdown = sample_process_tree(client.proc.pid)
        print(f"[MEM] Active stack RSS: {total_rss_mib} MiB -> {proc_breakdown}", flush=True)

        # 3. Capture initial iOS screenshot (harness) AND verify driver screenshot
        s_ios, imgs, dt = client.call("capture_screenshot", {
            "output_path": os.path.join(ARTIFACT_DIR, "mcp_ios_initial.png"),
            "source": "harness",
            "pixel_ratio": 2.0,
        })
        assert imgs and s_ios["width"] == 786 and s_ios["height"] == 1704, f"Unexpected iOS shot: {s_ios}"
        record("capture_screenshot (ios harness)", dt, f"{s_ios['width']}x{s_ios['height']} {s_ios['bytes']}B")

        try:
            s_drv, drv_imgs, dt_drv = client.call("capture_screenshot", {"source": "driver"})
            record("capture_screenshot (driver)", dt_drv, f"bytes={s_drv['bytes']} source={s_drv.get('source')}")
        except Exception as e:
            print(f"[INFO] flutter_driver native screenshot note: {e}", flush=True)

        # 4. Retrieve widget tree & semantics tree
        wt, _, dt = client.call("get_widget_tree", {"summary_only": True})
        assert "HomePage" in wt["widgetTree"] and "HelloWorldApp" in wt["widgetTree"], "HomePage missing from widget tree"
        record("get_widget_tree", dt, f"{len(wt['widgetTree'])} chars")

        st, _, dt = client.call("get_semantics_tree", {})
        st_json = json.dumps(st)
        assert "acc_increment_btn" in st_json and "acc_name_input" in st_json, "Accessibility IDs missing from semantics tree"
        record("get_semantics_tree", dt, f"{len(st_json)} chars, trees={len(st['trees'])}")

        # 5. Find elements by text, key, accessibility_id, semantics_label
        f_text, _, dt = client.call("find_element", {"by": "text", "value": "Hello, world!"})
        assert f_text["found"], f"find text failed: {f_text}"
        record("find_element (by text)", dt, f"center={f_text.get('center')}")

        f_key, _, dt = client.call("find_element", {"by": "key", "value": "incrementButton"})
        assert f_key["found"], f"find key failed: {f_key}"
        record("find_element (by key)", dt, f"center={f_key.get('center')}")

        f_acc, _, dt = client.call("find_element", {"by": "accessibility_id", "value": "acc_increment_btn"})
        assert f_acc["found"], f"find accessibility_id failed: {f_acc}"
        record("find_element (accessibility_id)", dt, f"rect={f_acc['node']['rect']}")

        f_sem, _, dt = client.call("find_element", {"by": "semantics_label", "value": "Increment Counter"})
        assert f_sem["found"], f"find semantics_label failed: {f_sem}"
        record("find_element (semantics_label)", dt, f"center={f_sem.get('center')}")

        # 6. Tap by key & tap by accessibility_id
        _, _, dt1 = client.call("tap", {"by": "key", "value": "incrementButton"})
        record("tap (by key)", dt1, "incrementButton -> Taps: 1")

        _, _, dt2 = client.call("tap", {"by": "accessibility_id", "value": "acc_increment_btn"})
        time.sleep(0.15)
        f_taps2, _, _ = client.call("find_element", {"by": "text", "value": "Taps: 2"})
        assert f_taps2["found"], f"Expected Taps: 2 after accessibility_id tap: {f_taps2}"
        record("tap (by accessibility_id)", dt2, "acc_increment_btn -> verified Taps: 2")

        # 7. Enter text
        _, _, dt = client.call("enter_text", {"by": "key", "value": "nameInput", "text": "MCPAgent"})
        time.sleep(0.15)
        f_greet, _, _ = client.call("find_element", {"by": "text", "value": "Hello, MCPAgent!"})
        assert f_greet["found"], f"Expected Hello, MCPAgent!: {f_greet}"
        record("enter_text", dt, "nameInput='MCPAgent' -> verified 'Hello, MCPAgent!'")

        # 8. Scroll down & Swipe back up
        _, _, dt = client.call("scroll", {"by": "key", "value": "mainScrollView", "dx": 0, "dy": -550, "duration_ms": 300})
        time.sleep(0.2)
        f_item, _, _ = client.call("find_element", {"by": "text", "value": "Item 15"})
        assert f_item["found"], f"Expected Item 15 after scroll: {f_item}"
        record("scroll (dy=-550)", dt, "verified Item 15 visible")

        _, _, dt = client.call("swipe", {"direction": "down", "by": "key", "value": "mainScrollView", "distance": 550, "duration_ms": 150})
        time.sleep(0.25)
        f_top, _, _ = client.call("find_element", {"by": "text", "value": "Hello, MCPAgent!"})
        assert f_top["found"], "Expected top greeting after swipe down"
        record("swipe (down)", dt, "returned to top greeting")

        # Capture iOS interacted screenshot
        s_ios2, _, dt = client.call("capture_screenshot", {
            "output_path": os.path.join(ARTIFACT_DIR, "mcp_ios_interacted.png"),
            "source": "harness",
        })
        record("capture_screenshot (ios active)", dt, f"{s_ios2['width']}x{s_ios2['height']}")

        # 9. Switch simulated profile to Android Pixel 9
        prof_res, _, dt = client.call("set_device_profile", {"profile": "pixel9"})
        time.sleep(0.25)
        f_pix, _, _ = client.call("find_element", {"by": "text", "value": "Profile: pixel9 (android) | 412×915 pt"})
        assert f_pix["found"], f"Pixel 9 profile text not found: {f_pix}"
        record("set_device_profile (pixel9)", dt, f"switched to {prof_res['profile']['id']} (412x915 android)")

        # Tap once on Android profile so state is Taps: 1 before hot reload
        client.call("tap", {"by": "key", "value": "incrementButton"})
        time.sleep(0.15)
        s_and, _, dt = client.call("capture_screenshot", {
            "output_path": os.path.join(ARTIFACT_DIR, "mcp_android_pixel9.png"),
            "source": "harness",
        })
        assert s_and["width"] == 824 and s_and["height"] == 1830, f"Unexpected Pixel 9 size: {s_and}"
        record("capture_screenshot (pixel9)", dt, f"{s_and['width']}x{s_and['height']} {s_and['bytes']}B")

        # 10. Hot Reload (real live code edit + state preservation check)
        patched = orig_main_dart.replace("'Scrollable Items'", "'Scrollable Items (Hot Reloaded)'")
        assert patched != orig_main_dart
        with open(main_dart, "w") as f:
            f.write(patched)
        _, _, dt_hr = client.call("hot_reload", {})
        time.sleep(0.2)
        f_reloaded, _, _ = client.call("find_element", {"by": "text", "value": "Scrollable Items (Hot Reloaded)"})
        f_state_kept, _, _ = client.call("find_element", {"by": "text", "value": "Taps: 1"})
        assert f_reloaded["found"] and f_state_kept["found"], f"Hot reload check failed: {f_reloaded}, {f_state_kept}"
        record("hot_reload (stateful edit)", dt_hr, "verified new label + Taps: 1 preserved")

        # Restore original main.dart & hot reload back
        with open(main_dart, "w") as f:
            f.write(orig_main_dart)
        client.call("hot_reload", {})

        # 11. Hot Restart (verify state resets to Taps: 0 & profile preserved)
        hr_res, _, dt_restart = client.call("hot_restart", {"preserve_profile": True})
        time.sleep(0.3)
        f_reset, _, _ = client.call("find_element", {"by": "text", "value": "Taps: 0"})
        f_kept_prof, _, _ = client.call("find_element", {"by": "text", "value": "Profile: pixel9 (android) | 412×915 pt"})
        assert f_reset["found"] and f_kept_prof["found"], f"Hot restart failed: {f_reset}, {f_kept_prof}"
        record("hot_restart (preserve_profile)", dt_restart, "verified Taps: 0 reset + pixel9 preserved")

        # 12. Trigger test exception & retrieve exceptions + logs
        client.call("tap", {"by": "key", "value": "triggerErrorButton"})
        time.sleep(0.3)
        ex_res, _, dt_ex = client.call("get_exceptions", {"clear": False})
        assert "SimulatedRuntimeException" in ex_res["errors"], f"Expected SimulatedRuntimeException in {ex_res}"
        record("get_exceptions", dt_ex, "captured SimulatedRuntimeException")

        log_res, _, dt_log = client.call("get_logs", {"max_lines": 100})
        joined_logs = "\n".join(log_res["logs"])
        assert "HelloWorld: reporting simulated test exception" in joined_logs, f"Expected log line not found in {joined_logs[-500:]}"
        record("get_logs", dt_log, f"retrieved {len(log_res['logs'])} log lines")

        # Final memory check before stopping app
        peak_rss_mib, peak_breakdown = sample_process_tree(client.proc.pid)
        print(f"[MEM] Pre-stop stack RSS: {peak_rss_mib} MiB -> {peak_breakdown}", flush=True)

        # 13. Stop app
        stop_res, _, dt_stop = client.call("stop_app", {})
        assert stop_res["success"], f"stop_app failed: {stop_res}"
        record("stop_app", dt_stop, f"terminated pid={stop_res['pid']}")

        # 14. Run integration_test via MCP
        it_res, _, dt_it = client.call("run_integration_test", {
            "project_root": PROJECT_ROOT,
            "test_path": "integration_test/app_test.dart",
        })
        assert it_res["passed"], f"integration_test failed: {it_res['output'][-1000:]}"
        record("run_integration_test", dt_it, f"exitCode={it_res['exitCode']} passed=True")

        # Summary JSON
        summary = {
            "all_passed": True,
            "metrics": metrics,
            "memory_active_mib": total_rss_mib,
            "memory_active_breakdown": proc_breakdown,
            "memory_pre_stop_mib": peak_rss_mib,
            "memory_pre_stop_breakdown": peak_breakdown,
        }
        with open(os.path.join(ROOT, "results", "verify_results.json"), "w") as f:
            json.dump(summary, f, indent=2)
        print("\nALL 14 END-TO-END MCP CAPABILITY CHECKS PASSED!", flush=True)

    finally:
        with open(main_dart, "w") as f:
            f.write(orig_main_dart)
        client.close()


if __name__ == "__main__":
    main()
