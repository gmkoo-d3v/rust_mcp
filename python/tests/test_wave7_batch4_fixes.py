"""Wave 7 Batch 4 regression suite: camera depth, cuts, keyframes, manifest characters, background overlays.

Covers all 9 Batch 4 defects:
  1. Scaled camera object keeps the automatic depth range (unscaled rigid basis)
  2. sequence computes automatic depth range per cut/frame and records per-frame + overall ranges
  3. single-frame render_capture(mode="camera") resolves the cut camera at the requested frame
  4. deleted cut camera is reported by cut_manage(read) and rejected by storyboard/sequence/mock_video
  5. negative timeline frame_start/frame_end are rejected instead of clamping to 0..0
  6. duplicate pass names are deduplicated preserving order
  7. beauty-only shot manifests include in-frame character summaries
  8. camera_timeline keyframes route MATERIAL data paths and list material keyframes
  9. background_image updates the existing overlay in place and rolls back atomically

Run: blender.exe --background --factory-startup --python python/tests/test_wave7_batch4_fixes.py
"""
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest import mock

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge import camera as bridge_camera  # noqa: E402
from bridge import render as bridge_render  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402


class Wave7Batch4Fixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave7_b4_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self.prev_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        if self.prev_roots is None:
            os.environ.pop("BLENDER_MCP_ROOTS", None)
        else:
            os.environ["BLENDER_MCP_ROOTS"] = self.prev_roots
        if self.prev_instance is None:
            os.environ.pop("BLENDER_MCP_INSTANCE_FILE", None)
        else:
            os.environ["BLENDER_MCP_INSTANCE_FILE"] = self.prev_instance
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assert_bridge_error(self, code, fn, params):
        with self.assertRaises(BridgeError) as cm:
            fn(None, params)
        self.assertEqual(cm.exception.code, code, cm.exception.message)
        return cm.exception

    def make_camera(self, name="Camera", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0)):
        bmb.handle_object_create(
            None, {"kind": "CAMERA", "name": name, "location": list(loc), "look_at": list(look_at)}
        )
        return bpy.data.objects[name]

    def make_cube(self, name="Cube", loc=(0.0, 0.0, 0.0), size=2.0):
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": name, "location": list(loc), "size": size}
        )
        return bpy.data.objects[name]

    def set_res(self, w=64, h=36, engine="BLENDER_WORKBENCH"):
        bmb.handle_scene_manage(
            None,
            {"action": "update_settings", "resolution_x": w, "resolution_y": h, "resolution_percentage": 100, "render_engine": engine},
        )

    def run_job(self, params):
        res = bmb.handle_render_capture(self.bridge, params)
        self.assertEqual(res["status"], "running")
        for _ in range(300):
            if not self.bridge.is_job_active():
                break
            self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active(), "job did not finish")
        fin = self.bridge.snapshot_state()["last_finished_job"]
        self.assertIsNotNone(fin)
        self.assertEqual(fin["status"], "completed", fin)
        return fin["result"]

    def write_png(self, name, color=(0.2, 0.5, 0.8, 1.0)):
        path = self.tmp / name
        img = bpy.data.images.new(name, width=8, height=8)
        img.pixels = list(color) * 64
        img.filepath_raw = str(path)
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)
        return str(path)

    # ---- 1. scaled camera depth range ----
    def test_01_scaled_camera_keeps_automatic_depth_range(self):
        self.make_cube("Cube", loc=(0.0, 0.0, 0.0), size=2.0)
        cam = self.make_camera("Camera", loc=(0.0, -5.0, 0.0), look_at=(0.0, 0.0, 0.0))
        bpy.context.view_layer.update()
        before = bridge_render._estimate_depth_range(cam, bpy.context.evaluated_depsgraph_get())
        cam.scale = (3.0, 3.0, 3.0)
        bpy.context.view_layer.update()
        after = bridge_render._estimate_depth_range(cam, bpy.context.evaluated_depsgraph_get())
        self.assertGreater(before[0], 0.0)
        self.assertGreater(before[1], before[0])
        self.assertAlmostEqual(before[0], after[0], places=3, msg=(before, after))
        self.assertAlmostEqual(before[1], after[1], places=3, msg=(before, after))

    # ---- 2. sequence per-frame auto depth range ----
    def test_02_sequence_computes_auto_depth_range_per_cut(self):
        self.set_res()
        self.make_cube("Cube", loc=(0.0, 0.0, 0.0), size=2.0)
        self.make_camera("Camera", loc=(0.0, -5.0, 0.0), look_at=(0.0, 0.0, 0.0))
        self.make_camera("Far", loc=(0.0, -50.0, 0.0), look_at=(0.0, 0.0, 0.0))
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "C1", "camera_name": "Camera", "frame": 1}
        )
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "C2", "camera_name": "Far", "frame": 2}
        )
        bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        out = self.tmp / "seq_depth"
        res = self.run_job(
            {
                "mode": "sequence",
                "frame_start": 1,
                "frame_end": 2,
                "passes": ["depth"],
                "samples": 1,
                "output_dir": str(out),
            }
        )
        manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
        traj = manifest["camera_trajectory"]
        self.assertEqual(len(traj), 2)
        near_r, far_r = traj[0]["depth_range"]
        near_f, far_f = traj[1]["depth_range"]
        self.assertGreater(far_f, far_r, (traj[0]["depth_range"], traj[1]["depth_range"]))
        self.assertAlmostEqual(manifest["depth_range"][0], min(near_r, near_f), places=4)
        self.assertAlmostEqual(manifest["depth_range"][1], max(far_r, far_f), places=4)
        self.assertEqual(len(manifest["passes"]["depth"]), 2)
        for p in manifest["passes"]["depth"]:
            self.assertTrue(os.path.isfile(p), p)

    # ---- 3. single-frame camera resolves cut camera at frame ----
    def test_03_single_frame_camera_uses_cut_camera_at_requested_frame(self):
        self.set_res()
        self.make_cube("Cube", loc=(0.0, 0.0, 1.0), size=1.0)
        self.make_camera("Camera", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        self.make_camera("CutCam", loc=(2.0, -5.0, 1.0), look_at=(2.0, 0.0, 1.0))
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "C1", "camera_name": "Camera", "frame": 1}
        )
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "C2", "camera_name": "CutCam", "frame": 2}
        )
        bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        out = self.tmp / "single_cut"
        res = bmb.handle_render_capture(
            None, {"mode": "camera", "frame": 2, "passes": [], "output_dir": str(out)}
        )
        manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["camera_name"], "CutCam")
        # explicit camera_name still overrides the timeline cut camera
        out2 = self.tmp / "single_explicit"
        res2 = bmb.handle_render_capture(
            None,
            {"mode": "camera", "frame": 2, "camera_name": "Camera", "passes": [], "output_dir": str(out2)},
        )
        manifest2 = json.loads(Path(res2["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest2["camera_name"], "Camera")

    # ---- 4. dangling cut camera ----
    def test_04_deleted_cut_camera_reported_and_rejected(self):
        self.set_res()
        self.make_cube("Cube", loc=(0.0, 0.0, 1.0), size=1.0)
        self.make_camera("CamMain", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        self.make_camera("CamCut", loc=(2.0, -5.0, 1.0), look_at=(2.0, 0.0, 1.0))
        bpy.context.scene.camera = bpy.data.objects["CamMain"]
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "First", "camera_name": "CamCut", "frame": 1}
        )
        bmb.handle_object_delete(None, {"name": "CamCut"})
        bpy.context.scene.camera = bpy.data.objects["CamMain"]
        rd = bmb.handle_camera_timeline(None, {"action": "cut_manage", "op": "read"})
        self.assertTrue(rd.get("missing_cameras"), rd)
        self.assertFalse(any(c.get("camera") == "CamCut" for c in rd["cuts"]), rd)
        self.make_camera("NewCam", loc=(1.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))

        # explicit fallback camera_name lets storyboard proceed
        seen = []
        fake_ops = types.SimpleNamespace(render=types.SimpleNamespace(render=lambda *a, **k: seen.append(1) or {"FINISHED"}))
        with mock.patch.object(bmb.bpy, "ops", fake_ops):
            sb = bmb.handle_render_capture(
                None,
                {"mode": "storyboard", "camera_name": "NewCam", "output_dir": str(self.tmp / "sb_fallback")},
            )
        self.assertEqual(len(seen), 1)
        self.assertEqual(sb["cuts"][0]["camera"], "NewCam")

        # without a fallback camera the dangling cut is NOT_FOUND
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_render_capture,
            {"mode": "storyboard", "output_dir": str(self.tmp / "sb_missing")},
        )
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_render_capture,
            {"mode": "sequence", "frame_start": 1, "frame_end": 2, "passes": [], "output_dir": str(self.tmp / "seq_missing")},
        )
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_render_capture,
            {"mode": "mock_video", "frame_start": 1, "frame_end": 2, "output_dir": str(self.tmp / "mv_missing")},
        )

    # ---- 5. negative timeline start/end ----
    def test_05_negative_timeline_start_end_rejected(self):
        sc = bpy.context.scene
        sc.frame_start, sc.frame_end = 1, 250
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_camera_timeline,
            {"action": "set_timeline", "frame_start": -8, "frame_end": -2, "frame_current": -3},
        )
        self.assertEqual((sc.frame_start, sc.frame_end), (1, 250))
        self.assert_bridge_error(
            "INVALID_PARAMS", bmb.handle_camera_timeline, {"action": "set_timeline", "frame_end": -2}
        )
        self.assertEqual(sc.frame_end, 250)
        # frame_current may still be negative (Blender supports it)
        res = bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_start": 0, "frame_end": 10, "frame_current": -3})
        self.assertEqual((res["frame_start"], res["frame_end"], res["frame_current"]), (0, 10, -3))

    # ---- 6. duplicate pass names deduplicated ----
    def test_06_duplicate_pass_names_are_deduplicated(self):
        self.set_res()
        self.make_cube("Cube", loc=(0.0, 0.0, 0.0), size=2.0)
        cam = self.make_camera("Camera", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 0.0))
        bpy.context.scene.camera = cam
        res = self.run_job(
            {
                "mode": "sequence",
                "frame_start": 1,
                "frame_end": 2,
                "passes": ["beauty", "beauty"],
                "output_dir": str(self.tmp / "seq_dup"),
            }
        )
        self.assertEqual(len(res["passes"]["beauty"]), 2, res["passes"])
        manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(manifest["passes"]["beauty"]), 2, manifest["passes"])

    # ---- 7. beauty-only manifest characters ----
    def test_07_beauty_only_manifest_includes_characters(self):
        self.set_res(96, 72, "BLENDER_WORKBENCH")
        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
        self.make_camera("Face", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        r = bmb.handle_render_capture(
            None, {"mode": "camera", "camera_name": "Face", "passes": ["beauty"], "output_dir": str(self.tmp / "beauty")}
        )
        s = bmb.handle_render_capture(
            None,
            {"mode": "camera", "camera_name": "Face", "passes": ["beauty", "openpose"], "output_dir": str(self.tmp / "both")},
        )
        chars = [json.loads(Path(x["manifest_path"]).read_text(encoding="utf-8"))["characters"] for x in (r, s)]
        self.assertTrue(chars[0], chars)
        self.assertEqual(chars[0], chars[1], chars)
        self.assertEqual(chars[0][0]["armature"], "A_Rig")

    # ---- 8. material keyframes ----
    def test_08_material_keyframes_set_list_delete(self):
        self.make_cube("MatCube", loc=(0.0, 0.0, 0.0), size=1.0)
        bmb.handle_material_crud(None, {"action": "create", "name": "KeyMat", "base_color": [0.2, 0.5, 0.8, 1.0]})
        bmb.handle_material_crud(
            None, {"action": "assign", "name": "KeyMat", "object_name": "MatCube", "slot_index": 0}
        )
        paths = [
            ("active_material.diffuse_color", [0.9, 0.1, 0.1, 1.0]),
            (
                'active_material.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value',
                [0.9, 0.1, 0.1, 1.0],
            ),
            ("data.materials[0].diffuse_color", [0.2, 0.2, 0.9, 1.0]),
            ("material_slots[0].material.diffuse_color", [0.1, 0.9, 0.1, 1.0]),
        ]
        for dp, val in paths:
            res = bmb.handle_camera_timeline(
                None,
                {
                    "action": "set_keyframe",
                    "object_name": "MatCube",
                    "data_path": dp,
                    "frame": 1,
                    "value": val,
                    "interpolation": "LINEAR",
                },
            )
            self.assertTrue(res["inserted"], (dp, res))
        listed = bmb.handle_camera_timeline(None, {"action": "list_keyframes", "object_name": "MatCube"})
        kfs = listed["keyframes"]
        self.assertTrue(any(k["target"] == "KeyMat" and k["data_path"] == "diffuse_color" for k in kfs), kfs)
        self.assertTrue(any("Principled BSDF" in k["data_path"] for k in kfs), kfs)
        deleted = bmb.handle_camera_timeline(
            None,
            {"action": "delete_keyframe", "object_name": "MatCube", "data_path": "active_material.diffuse_color", "frame": 1},
        )
        self.assertTrue(deleted["deleted"], deleted)
        listed2 = bmb.handle_camera_timeline(None, {"action": "list_keyframes", "object_name": "MatCube"})
        self.assertFalse(
            any(k["target"] == "KeyMat" and k["data_path"] == "diffuse_color" and int(round(k["frame"])) == 1 for k in listed2["keyframes"])
        )
        deleted_node = bmb.handle_camera_timeline(
            None,
            {
                "action": "delete_keyframe",
                "object_name": "MatCube",
                "data_path": 'active_material.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value',
                "frame": 1,
            },
        )
        self.assertTrue(deleted_node["deleted"], deleted_node)
        listed3 = bmb.handle_camera_timeline(None, {"action": "list_keyframes", "object_name": "MatCube"})
        self.assertFalse(any("Principled BSDF" in k["data_path"] for k in listed3["keyframes"]), listed3["keyframes"])

    # ---- 9. background_image in-place update ----
    def test_09_background_image_updates_in_place_and_rolls_back(self):
        self.make_camera("CamA", loc=(0.0, -6.0, 2.0), look_at=(0.0, 0.0, 1.0))
        a_path, b_path = self.write_png("bg_a.png"), self.write_png("bg_b.png")
        cam = bpy.data.objects["CamA"]
        bmb.handle_camera_timeline(
            None,
            {
                "action": "background_image",
                "camera_name": "CamA",
                "filepath": a_path,
                "alpha": 0.4,
                "display_depth": "BACK",
                "frame_method": "FIT",
            },
        )
        bmb.handle_camera_timeline(
            None,
            {
                "action": "background_image",
                "camera_name": "CamA",
                "filepath": b_path,
                "alpha": 0.85,
                "display_depth": "FRONT",
                "frame_method": "CROP",
            },
        )
        bgs = cam.data.background_images
        self.assertEqual(len(bgs), 1, [b.image.filepath if b.image else None for b in bgs])
        self.assertEqual(os.path.basename(bgs[0].image.filepath), "bg_b.png")
        self.assertAlmostEqual(bgs[0].alpha, 0.85, places=3)
        self.assertEqual(bgs[0].display_depth, "FRONT")
        self.assertEqual(bgs[0].frame_method, "CROP")

        # atomic rollback restores the previous overlay if applying a new plan fails midway
        real_apply = bridge_camera._apply_background_plan

        def failing_apply(cam_obj, plan):
            real_apply(cam_obj, plan)
            raise RuntimeError("boom after apply")

        with mock.patch.object(bridge_camera, "_apply_background_plan", side_effect=failing_apply):
            with self.assertRaises(RuntimeError):
                bmb.handle_camera_timeline(
                    None,
                    {
                        "action": "background_image",
                        "camera_name": "CamA",
                        "filepath": a_path,
                        "alpha": 0.2,
                        "display_depth": "BACK",
                        "frame_method": "STRETCH",
                    },
                )
        self.assertEqual(len(cam.data.background_images), 1)
        bg = cam.data.background_images[0]
        self.assertEqual(os.path.basename(bg.image.filepath), "bg_b.png")
        self.assertAlmostEqual(bg.alpha, 0.85, places=3)
        self.assertEqual(bg.display_depth, "FRONT")
        self.assertEqual(bg.frame_method, "CROP")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave7Batch4Fixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
