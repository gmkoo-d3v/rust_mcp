"""Bounded soak and resource-leak checks for the Python bridge.

Run: blender.exe --background --factory-startup --python python/tests/test_soak_resource_leaks.py
"""
import json
import os
import shutil
import socket
import statistics
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 30.0) -> dict:
    holder = {}
    err_holder = {}
    ev = threading.Event()

    def _client():
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                f = sock.makefile("r", encoding="utf-8")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
                )
                f.readline()
                sock.sendall((json.dumps({"id": "c1", "command": cmd, "params": params}) + "\n").encode("utf-8"))
                holder["resp"] = json.loads(f.readline())
        except Exception as exc:
            err_holder["exc"] = exc
        finally:
            ev.set()

    t = threading.Thread(target=_client, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while not ev.is_set() and time.monotonic() < deadline:
        bridge.pump(25.0)
        time.sleep(0.005)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    if "resp" not in holder:
        raise TimeoutError(f"Timed out waiting for {cmd}")
    return holder["resp"]


class TestSoakResourceLeaks(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_soak_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call_ok(self, cmd, params):
        resp = rpc_call(self.bridge, cmd, params)
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def test_bounded_soak_latency_objects_and_vse_temp_cleanup(self):
        started = time.monotonic()
        # 1) 120 consecutive scene_read calls: bounded latency, no runaway tail degradation.
        latencies = []
        for _ in range(120):
            t0 = time.monotonic()
            self.call_ok("scene_read", {"include_objects": False, "include_materials": False})
            latencies.append(time.monotonic() - t0)
        p50 = statistics.median(latencies)
        p95 = sorted(latencies)[int(len(latencies) * 0.95) - 1]
        first_med = statistics.median(latencies[:20])
        last_med = statistics.median(latencies[-20:])
        self.assertLess(p95, 1.0, f"p95 latency too high: {p95:.4f}s p50={p50:.4f}s")
        self.assertLessEqual(
            last_med,
            max(0.1, first_med * 5.0),
            f"tail latency degraded: first_med={first_med:.4f}s last_med={last_med:.4f}s",
        )

        # 2) Repeated object+material create/delete + purge cycles keep datablock counts bounded.
        self.call_ok("scene_manage", {"action": "purge_orphans"})
        baseline = {
            "objects": len(bpy.data.objects),
            "meshes": len(bpy.data.meshes),
            "materials": len(bpy.data.materials),
        }
        peak = dict(baseline)
        for i in range(15):
            self.call_ok(
                "object_create",
                {"kind": "MESH", "primitive": "CUBE", "name": f"SoakCube_{i}"},
            )
            self.call_ok(
                "material_crud",
                {"action": "create", "name": f"SoakMat_{i}", "base_color": [0.3, 0.4, 0.5]},
            )
            self.call_ok(
                "material_crud",
                {"action": "assign", "name": f"SoakMat_{i}", "object_name": f"SoakCube_{i}", "slot_index": 0},
            )
            self.call_ok("object_delete", {"name": f"SoakCube_{i}", "purge_orphans": False})
            self.call_ok("material_crud", {"action": "delete", "name": f"SoakMat_{i}"})
            self.call_ok("scene_manage", {"action": "purge_orphans"})
            current = {
                "objects": len(bpy.data.objects),
                "meshes": len(bpy.data.meshes),
                "materials": len(bpy.data.materials),
            }
            for key in baseline:
                peak[key] = max(peak[key], current[key])
            for key in baseline:
                self.assertLessEqual(
                    current[key],
                    baseline[key] + 3,
                    f"{key} leaked at cycle {i}: baseline={baseline} current={current}",
                )
        for key in baseline:
            self.assertLessEqual(
                peak[key],
                baseline[key] + 5,
                f"{key} peak grew too far: baseline={baseline} peak={peak}",
            )

        # 3) Repeated VSE render cycles do not leak temp/backup directories.
        seq_dir = self.tmp / "seq"
        seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 3):
            image = bpy.data.images.new(f"soak_fixture_{i}", 32, 18, alpha=False)
            image.generated_color = (0.8, 0.2 + 0.1 * i, 0.1, 1.0)
            image.filepath_raw = str(seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        self.call_ok(
            "vse_edit",
            {
                "action": "setup",
                "scene_name": "SoakVSE",
                "fps": 12,
                "resolution_x": 64,
                "resolution_y": 36,
                "frame_start": 1,
                "frame_end": 2,
                "reset": True,
            },
        )
        self.call_ok(
            "vse_edit",
            {
                "action": "add_media",
                "scene_name": "SoakVSE",
                "items": [
                    {
                        "filepath": str(seq_dir / "frame_0001.png"),
                        "name": "SoakClip",
                        "kind": "image_sequence",
                        "frame_count": 2,
                        "channel": 1,
                        "timeline_start": 1,
                        "fit": "FIT",
                    }
                ],
            },
        )
        out_dir = self.tmp / "vse_cycles"
        for cycle in range(4):
            self.call_ok(
                "vse_edit",
                {
                    "action": "render",
                    "scene_name": "SoakVSE",
                    "output_dir": str(out_dir),
                    "frame_start": 1,
                    "frame_end": 2,
                    "fps": 12,
                    "encode": False,
                    "audio": False,
                },
            )
            frames = sorted((out_dir / "frames").glob("frame_*.png"))
            self.assertEqual(len(frames), 2, f"cycle {cycle}: frames={frames}")
            self.assertEqual(list(out_dir.glob(".vse_render_*")), [])
            self.assertEqual(list(out_dir.glob(".vse_old_outputs_*")), [])

        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 25.0, f"soak suite exceeded 25s bound: {elapsed:.1f}s")
        print(
            f"soak: p50={p50 * 1000:.2f}ms p95={p95 * 1000:.2f}ms "
            f"baseline={baseline} peak={peak} elapsed={elapsed:.2f}s"
        )


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestSoakResourceLeaks)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
