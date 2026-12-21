"""Cross-layer differential tests: Rust MCP server vs direct Python TCP bridge.

Path A drives the compiled `blender-mcp.exe` over stdio JSON-RPC (`initialize` -> `tools/call`)
connected to this process's real headless Blender bridge.
Path B sends the same call directly to the bridge over TCP, bypassing Rust.

Both layers must agree on `ok` vs error code for every boundary/negative matrix entry.

Run: blender.exe --background --factory-startup --python python/tests/test_differential_rust_python.py
"""
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
MAX_LINE_BYTES = 16 * 1024 * 1024


def find_mcp_exe() -> Path:
    candidates = [
        REPO_ROOT / "target" / "debug" / "blender-mcp.exe",
        REPO_ROOT / "target" / "x86_64-pc-windows-gnu" / "debug" / "blender-mcp.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def pump_bridge(bridge, ms=5.0):
    bridge.pump(ms)
    time.sleep(0.001)


class RustMcpClient:
    """Minimal stdio JSON-RPC client for blender-mcp.exe; caller pumps the in-process bridge."""

    def __init__(self, bridge, tmp_dir: Path):
        mcp_exe = find_mcp_exe()
        if not mcp_exe.is_file():
            raise AssertionError(
                f"{mcp_exe} does not exist; run `cargo build` before this differential suite"
            )
        child_tmp = tmp_dir / "child_tmp"
        child_tmp.mkdir(parents=True, exist_ok=True)
        self.stderr_path = tmp_dir / "blender-mcp.stderr.log"
        env = os.environ.copy()
        env.update(
            {
                "BLENDER_HOST": "127.0.0.1",
                "BLENDER_PORT": str(bridge.port),
                "BLENDER_MCP_TOKEN": bridge.token,
                "BLENDER_AUTO_LAUNCH": "none",
                "BLENDER_MCP_INSTANCE_FILE": os.path.join(str(tmp_dir), "instance.json"),
                "BLENDER_MCP_ROOTS": str(tmp_dir),
                "TEMP": str(child_tmp),
                "TMP": str(child_tmp),
            }
        )
        self._stderr = open(self.stderr_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [str(mcp_exe)],
            cwd=str(REPO_ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self._stderr,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        self._queue = queue.Queue()
        self._reader = threading.Thread(target=self._read_stdout, daemon=True)
        self._reader.start()
        self._pending = []
        self.next_id = 0

    def _read_stdout(self):
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                self._queue.put(json.loads(line))
            except Exception as exc:
                self._queue.put({"__parse_error__": str(exc), "raw": line[:200]})

    def _write(self, payload):
        self.proc.stdin.write(json.dumps(payload, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def request(self, payload, expected_id, bridge, timeout=30.0):
        self._write(payload)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            for i, msg in enumerate(self._pending):
                if msg.get("id") == expected_id:
                    return self._pending.pop(i)
            try:
                msg = self._queue.get_nowait()
            except queue.Empty:
                pump_bridge(bridge)
                continue
            if msg.get("id") == expected_id:
                return msg
            self._pending.append(msg)
        raise TimeoutError(f"no response id={expected_id}; stderr={self.stderr_tail()}")

    def initialize(self, bridge):
        resp = self.request(
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
            0,
            bridge,
            timeout=10.0,
        )
        assert "result" in resp, f"initialize failed: {resp}"
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def call_tool(self, bridge, name, args, timeout=30.0):
        self.next_id += 1
        req_id = self.next_id
        resp = self.request(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            },
            req_id,
            bridge,
            timeout=timeout,
        )
        return resp

    def stderr_tail(self):
        try:
            self._stderr.flush()
            data = self.stderr_path.read_text(encoding="utf-8", errors="replace")
            return data[-1500:]
        except OSError:
            return ""

    def close(self):
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5.0)
        try:
            self._stderr.close()
        except OSError:
            pass


def direct_line_call(bridge, line_bytes: bytes, timeout: float = 30.0):
    holder = {}
    err_holder = {}
    ev = threading.Event()

    def _client():
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                f = sock.makefile("r", encoding="utf-8", errors="replace")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
                )
                hello = f.readline()
                if not hello:
                    raise RuntimeError("bridge closed during hello")
                sock.sendall(line_bytes + b"\n")
                raw = f.readline()
                holder["resp"] = json.loads(raw) if raw else None
        except Exception as exc:
            err_holder["exc"] = exc
        finally:
            ev.set()

    t = threading.Thread(target=_client, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while not ev.is_set() and time.monotonic() < deadline:
        pump_bridge(bridge)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    return holder.get("resp")


def direct_call(bridge, cmd, params, timeout: float = 30.0):
    line = json.dumps({"id": "d", "command": cmd, "params": params}, separators=(",", ":")).encode("utf-8")
    resp = direct_line_call(bridge, line, timeout=timeout)
    if resp is None:
        return ("err", "NO_RESPONSE", None)
    if resp.get("ok"):
        return ("ok", None, resp.get("result"))
    err = resp.get("error") or {}
    return ("err", err.get("code"), err)


def rust_call(client, bridge, cmd, params, timeout=30.0):
    resp = client.call_tool(bridge, cmd, params, timeout=timeout)
    result = resp.get("result") or {}
    content = result.get("content") or []
    text = content[0].get("text", "") if content else ""
    try:
        payload = json.loads(text)
    except Exception:
        payload = None
    if result.get("isError"):
        err = (payload or {}).get("error") or {}
        return ("err", err.get("code"), payload if payload is not None else text)
    return ("ok", None, payload)


class DifferentialRustPythonBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_diff_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "DiffCam", "location": [0.0, -5.0, 1.5]})
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "DiffCube"})
        bpy.context.scene.camera = bpy.data.objects["DiffCam"]
        bmb.handle_material_crud(None, {"action": "create", "name": "DiffMat", "base_color": [0.5, 0.5, 0.5]})
        bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "DiffVSE", "frame_end": 24})
        bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "DiffConflict", "frame_end": 24})
        bmb.handle_vse_edit(
            None,
            {"action": "subtitle", "scene_name": "DiffConflict", "items": [{"text": "occupied"}]},
        )
        bpy.context.scene.frame_set(1)
        bpy.context.view_layer.update()
        self.client = RustMcpClient(self.bridge, self.tmp)
        self.client.initialize(self.bridge)

    def tearDown(self):
        self.client.close()
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestDifferentialRustPython(DifferentialRustPythonBase):
    def test_boundary_and_negative_matrix_parity(self):
        missing_hdri = str(self.tmp / "missing.hdr")
        cases = [
            ("bool_string_false", "scene_read", {"include_objects": "false"}),
            ("enum_bogus", "render_capture", {"mode": "BOGUS"}),
            (
                "slot_index_negative",
                "material_crud",
                {"action": "assign", "name": "DiffMat", "object_name": "DiffCube", "slot_index": -1},
            ),
            (
                "slot_index_over",
                "material_crud",
                {"action": "assign", "name": "DiffMat", "object_name": "DiffCube", "slot_index": 1025},
            ),
            ("vse_fps_zero", "vse_edit", {"action": "setup", "scene_name": "DiffVSE_fps", "fps": 0}),
            (
                "vse_color_channel_zero",
                "vse_edit",
                {
                    "action": "color",
                    "scene_name": "DiffVSE",
                    "all_strips": True,
                    "brightness": 1.1,
                    "channel": 0,
                },
            ),
            *[
                (
                    f"vse_subtitle_location_x_{value}",
                    "vse_edit",
                    {
                        "action": "subtitle",
                        "scene_name": "DiffVSE",
                        "items": [{"text": "diff", "location_x": value}],
                    },
                )
                for value in (0.01, 0.02, 0.98, 0.99)
            ],
            *[
                (
                    f"base_color_len_{len(rgb)}",
                    "material_crud",
                    {"action": "update", "name": "DiffMat", "base_color": rgb},
                )
                for rgb in (
                    [0.1, 0.2],
                    [0.1, 0.2, 0.3],
                    [0.1, 0.2, 0.3, 1.0],
                    [0.1, 0.2, 0.3, 1.0, 1.0],
                )
            ],
            (
                "passes_integer",
                "render_capture",
                {"mode": "camera", "camera_name": "DiffCam", "passes": 5},
            ),
            (
                "passes_string",
                "render_capture",
                {"mode": "camera", "camera_name": "DiffCam", "passes": "beauty"},
            ),
            ("missing_action_scene_manage", "scene_manage", {}),
            ("missing_name_material_create", "material_crud", {"action": "create"}),
            (
                "missing_location_component",
                "object_create",
                {"kind": "MESH", "location": [1.0, 2.0]},
            ),
            (
                "missing_hdri_not_found",
                "scene_manage",
                {"action": "update_settings", "world_hdri_path": missing_hdri},
            ),
            (
                "depth_range_bad_order",
                "render_capture",
                {"mode": "camera", "camera_name": "DiffCam", "depth_range": [10.0, 1.0]},
            ),
            (
                "depth_range_zero_near",
                "render_capture",
                {"mode": "camera", "camera_name": "DiffCam", "depth_range": [0.0, 10.0]},
            ),
            (
                "bone_margin_string",
                "armature_pose",
                {"action": "project_joints_2d", "armature_name": "DiffRig", "bone_margin": "abc"},
            ),
            (
                "vse_setup_conflict",
                "vse_edit",
                {"action": "setup", "scene_name": "DiffConflict"},
            ),
        ]
        failures = []
        for name, cmd, params in cases:
            a = rust_call(self.client, self.bridge, cmd, params)
            b = direct_call(self.bridge, cmd, params)
            if (a[0], a[1]) != (b[0], b[1]):
                failures.append(
                    f"{name}: rust=({a[0]}, {a[1]}) direct=({b[0]}, {b[1]}) cmd={cmd} params={params}\n"
                    f"  rust_payload={a[2]}\n  direct_payload={b[2]}"
                )
        if failures:
            print(f"differential mismatches ({len(failures)}):")
            for f in failures:
                print("  " + f.replace("\n", "\n  "))
            self.fail(
                f"{len(failures)}/{len(cases)} differential cases disagree between Rust and Python; see stdout"
            )

    def test_16mb_line_boundary_parity(self):
        # Path B: direct TCP bridge request line at exactly MAX and MAX+1 bytes.
        code_prefix = "result = 1  # "
        probe_payload = {"id": "b", "command": "execute_bpy", "params": {"code": code_prefix}}
        base_len = len(json.dumps(probe_payload, separators=(",", ":")).encode("utf-8"))
        pad_max = "x" * (MAX_LINE_BYTES - base_len)
        line_max = json.dumps(
            {"id": "b", "command": "execute_bpy", "params": {"code": code_prefix + pad_max}},
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertEqual(len(line_max), MAX_LINE_BYTES)
        resp_max = direct_line_call(self.bridge, line_max, timeout=60.0)
        self.assertIsNotNone(resp_max, "direct MAX line got no response")
        self.assertTrue(resp_max.get("ok"), f"direct MAX line rejected: {resp_max}")
        direct_max = ("ok", None)

        # Rebuild cleanly with one extra pad byte so JSON stays valid.
        pad_over = "x" * (MAX_LINE_BYTES - base_len + 1)
        line_over = json.dumps(
            {"id": "b", "command": "execute_bpy", "params": {"code": code_prefix + pad_over}},
            separators=(",", ":"),
        ).encode("utf-8")
        self.assertEqual(len(line_over), MAX_LINE_BYTES + 1)
        resp_over = direct_line_call(self.bridge, line_over, timeout=60.0)
        self.assertIsNotNone(resp_over, "direct MAX+1 line got no response")
        self.assertFalse(resp_over.get("ok"), f"direct MAX+1 line accepted: {resp_over}")
        direct_over = ("err", (resp_over.get("error") or {}).get("code"))

        # Path A: calibrate the exact Rust->bridge request line length through the in-process bridge.
        orig_readline = bmb._BufferedSocketLines.readline
        recorded = []

        def spy_readline(sock_lines, max_bytes, deadline=None):
            line = orig_readline(sock_lines, max_bytes, deadline)
            if line is not None:
                recorded.append(line)
            return line

        with mock.patch.object(bmb._BufferedSocketLines, "readline", spy_readline):
            calibration_pad = "x" * 1000
            cal_outcome = rust_call(
                self.client,
                self.bridge,
                "execute_bpy",
                {"code": code_prefix + calibration_pad},
                timeout=30.0,
            )
            self.assertEqual(cal_outcome[0], "ok", cal_outcome)
            self.assertTrue(recorded, "bridge did not record any request lines")
            cal_line = recorded[-1].decode("utf-8")
            cal_req = json.loads(cal_line)
            cmd_id = cal_req["id"]
            self.assertTrue(cmd_id.startswith("cmd-"), cmd_id)
            cal_num = int(cmd_id.split("-")[1])
            fixed_len = len(cal_line) - len(calibration_pad) - len(str(cal_num))

            # Next tools/call uses cmd id = cal_num + 3 (probe hello + single_exchange hello + cmd).
            target_num = cal_num + 3
            pad_exact = MAX_LINE_BYTES - fixed_len - len(str(target_num))
            recorded.clear()
            exact_outcome = rust_call(
                self.client,
                self.bridge,
                "execute_bpy",
                {"code": code_prefix + ("x" * pad_exact)},
                timeout=60.0,
            )
            self.assertEqual(exact_outcome[0], "ok", f"rust MAX line rejected: {exact_outcome}")
            self.assertEqual(len(recorded[-1]), MAX_LINE_BYTES, "calibration missed exact 16MB boundary")
            rust_max = ("ok", None)

            over_num = target_num + 3
            pad_over_rust = MAX_LINE_BYTES + 1 - fixed_len - len(str(over_num))
            over_outcome = rust_call(
                self.client,
                self.bridge,
                "execute_bpy",
                {"code": code_prefix + ("x" * pad_over_rust)},
                timeout=60.0,
            )
            rust_over = (over_outcome[0], over_outcome[1])

        self.assertEqual(rust_max, direct_max, "16MB exact boundary parity mismatch")
        self.assertEqual(rust_over, direct_over, "16MB+1 boundary parity mismatch")
        self.assertEqual(rust_over, ("err", "IO_ERROR"), f"expected IO_ERROR at 16MB+1, got {rust_over}")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestDifferentialRustPython)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
