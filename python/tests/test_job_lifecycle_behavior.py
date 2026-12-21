"""TDD public-behavior tests for render_capture background job lifecycle.

Every contract assertion goes through the public TCP/RPC interface (`render_capture` with
mode=sequence / job_status / job_cancel / job_force_release) and user-observable Blender scene
state. Private `_active_job` / `_last_finished_job` fields are never inspected.

Run: blender.exe --background --factory-startup --python python/tests/test_job_lifecycle_behavior.py
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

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


class JobLifecycleBehaviorBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_job_behavior_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

        sc = bpy.context.scene
        cam_a = bpy.data.objects.new("CamA", bpy.data.cameras.new("CamA_Data"))
        cam_b = bpy.data.objects.new("CamB", bpy.data.cameras.new("CamB_Data"))
        sc.collection.objects.link(cam_a)
        sc.collection.objects.link(cam_b)
        cam_b.location = (0.0, -5.0, 1.5)
        sc.collection.objects.link(bpy.data.objects.new("Cube", bpy.data.meshes.new("CubeMesh")))
        world_a = bpy.data.worlds.new("WorldA")
        sc.world = world_a
        sc.camera = cam_a
        sc.render.engine = "BLENDER_EEVEE"
        sc.render.resolution_x = 160
        sc.render.resolution_y = 90
        sc.render.resolution_percentage = 100
        sc.eevee.taa_render_samples = 1
        sc.frame_start = 1
        sc.frame_end = 40
        sc.frame_set(5)
        bpy.context.view_layer.update()

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers -------------------------------------------------------
    def call(self, cmd, params):
        return rpc_call(self.bridge, cmd, params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

    def start_sequence(self, frames=8, camera="CamB", owner="owner-1", out_name="seq", engine="BLENDER_WORKBENCH"):
        params = {
            "mode": "sequence",
            "camera_name": camera,
            "engine": engine,
            "frame_start": 1,
            "frame_end": frames,
            "passes": ["beauty"],
            "output_dir": os.path.join(self.tmp, out_name),
            "_mcp_request_id": owner,
        }
        res = self.assert_ok(self.call("render_capture", params))
        self.assertEqual(res["status"], "running", res)
        self.assertIn("job_id", res)
        return res["job_id"]

    def job_status(self):
        return self.assert_ok(self.call("render_capture", {"mode": "job_status"}))

    def wait_terminal(self, timeout=40.0):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.job_status()
            if last.get("status") in ("completed", "failed", "cancelled"):
                return last
        self.fail(f"job did not reach a terminal state before {timeout}s: {last}")

    def assert_scene_restored(self):
        sc = bpy.context.scene
        self.assertEqual(sc.frame_current, 5)
        self.assertIs(sc.camera, bpy.data.objects.get("CamA"))
        self.assertEqual(sc.render.engine, "BLENDER_EEVEE")
        self.assertIs(sc.world, bpy.data.worlds.get("WorldA"))

    # ---- completion and busy lock --------------------------------------
    def test_completion_blocks_busy_commands_then_restores_snapshot(self):
        job_id = self.start_sequence(frames=8, out_name="complete")
        busy = self.call("scene_read", {"include_objects": False})
        self.assert_err(busy, "BUSY_JOB")
        busy_read = self.call("object_read", {"name": "Cube"})
        self.assert_err(busy_read, "BUSY_JOB")

        final = self.wait_terminal()
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["kind"], "render_sequence")
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["result"]["mode"], "sequence")
        manifest = final["result"]["manifest_path"]
        self.assertTrue(os.path.isfile(manifest), f"missing manifest {manifest}")
        with open(manifest, "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["passes"]["beauty"][-1].endswith("beauty_0008.png"), True)

        # Repeated polls return the same finished job and never re-run the snapshot restore.
        again = self.job_status()
        self.assertEqual(again["job_id"], job_id)
        self.assertEqual(again["status"], "completed")
        self.assert_scene_restored()

        # The job lock is released after the terminal transition.
        scene = self.assert_ok(self.call("scene_read", {"include_objects": False}))
        self.assertIn("name", scene)
        self.assert_scene_restored()

    # ---- cancellation ownership ---------------------------------------
    def test_cancel_requires_matching_owner_and_job_id_and_restores_snapshot(self):
        job_id = self.start_sequence(frames=40, owner="owner-1", out_name="cancel")

        wrong_owner = self.assert_ok(
            self.call("render_capture", {"mode": "job_cancel", "owner_request_id": "someone-else", "job_id": job_id})
        )
        self.assertFalse(wrong_owner["cancelled"])
        self.assertEqual(wrong_owner["reason"], "not_owner")
        self.assertEqual(wrong_owner["active_job_id"], job_id)
        self.assertEqual(self.job_status()["status"], "running")

        wrong_job = self.assert_ok(
            self.call("render_capture", {"mode": "job_cancel", "owner_request_id": "owner-1", "job_id": "job_wrong"})
        )
        self.assertFalse(wrong_job["cancelled"])
        self.assertEqual(wrong_job["reason"], "job_id_mismatch")
        self.assertEqual(self.job_status()["status"], "running")

        accepted = self.assert_ok(
            self.call("render_capture", {"mode": "job_cancel", "owner_request_id": "owner-1", "job_id": job_id})
        )
        self.assertTrue(accepted["cancel_requested"])
        self.assertEqual(accepted["job_id"], job_id)
        final = self.wait_terminal()
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["reason"], "cancel_requested")
        self.assert_scene_restored()

    def test_legacy_job_cancel_without_ownership_fields_cancels_active_job(self):
        job_id = self.start_sequence(frames=40, owner="owner-legacy", out_name="legacy")
        res = self.assert_ok(self.call("render_capture", {"mode": "job_cancel"}))
        self.assertTrue(res["cancel_requested"])
        self.assertEqual(res["job_id"], job_id)
        final = self.wait_terminal()
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["reason"], "cancel_requested")
        self.assert_scene_restored()

    def test_force_release_ttl_then_force_and_restore_snapshot(self):
        job_id = self.start_sequence(frames=40, owner="owner-force", out_name="force")
        blocked = self.call("render_capture", {"mode": "job_force_release", "force": False, "ttl_seconds": 1000.0})
        self.assert_err(blocked, "BUSY_JOB")
        self.assertEqual(self.job_status()["status"], "running")

        flagged = self.assert_ok(
            self.call("render_capture", {"mode": "job_force_release", "force": True, "ttl_seconds": 1000.0})
        )
        self.assertTrue(flagged["force_release_flagged"])
        final = self.wait_terminal()
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["status"], "cancelled")
        self.assertEqual(final["reason"], "force_release")
        self.assert_scene_restored()

    def test_idle_job_commands_report_idle(self):
        self.assertEqual(self.job_status()["status"], "idle")
        cancel = self.assert_ok(self.call("render_capture", {"mode": "job_cancel"}))
        self.assertFalse(cancel["cancelled"])
        self.assertEqual(cancel["reason"], "no_active_job")
        release = self.assert_ok(self.call("render_capture", {"mode": "job_force_release", "force": True}))
        self.assertFalse(release["released"])
        self.assertEqual(release["reason"], "idle")

    # ---- error path ----------------------------------------------------
    def test_job_error_terminates_failed_and_restores_snapshot(self):
        job_id = self.start_sequence(frames=10, out_name="error")
        cam_b = bpy.data.objects.get("CamB")
        self.assertIsNotNone(cam_b)
        bpy.data.objects.remove(cam_b, do_unlink=True)
        final = self.wait_terminal()
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["reason"], "error")
        self.assertIn("error", final["result"])
        self.assert_scene_restored()
        # Bridge remains usable after the failed job.
        self.assertIn("name", self.assert_ok(self.call("scene_read", {"include_objects": False})))

    # ---- restore_error visibility --------------------------------------
    def test_restore_error_is_visible_via_job_status_without_wedging_bridge(self):
        with mock.patch.object(bmb.SceneStateSnapshot, "restore", side_effect=RuntimeError("injected restore failure")):
            job_id = self.start_sequence(frames=1, owner="owner-restore", out_name="restore_err")
            final = self.wait_terminal()
        self.assertEqual(final["job_id"], job_id)
        self.assertEqual(final["status"], "completed")
        self.assertIn("injected restore failure", final.get("restore_error") or "")

        again = self.job_status()
        self.assertEqual(again["job_id"], job_id)
        self.assertIn("injected restore failure", again.get("restore_error") or "")

        # The bridge is not wedged: RPC works and a later job can still start and finish.
        self.assertIn("name", self.assert_ok(self.call("scene_read", {"include_objects": False})))
        bpy.context.scene.camera = bpy.data.objects.get("CamA")
        second_id = self.start_sequence(frames=1, owner="owner-after", out_name="after_restore_err")
        second = self.wait_terminal()
        self.assertEqual(second["job_id"], second_id)
        self.assertEqual(second["status"], "completed")
        self.assertIsNone(second.get("restore_error"))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(JobLifecycleBehaviorBase)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
