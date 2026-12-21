"""Wave 7 Batch 1 regression suite: P0 PNG overwrite guard and Python-side validation.

Covers:
  2. Oversize OpenPose sequence/camera rejected before creating output_dir/manifest/job
  4. Single silhouette_mask camera render exposes preview_image_path
  6. Edge-position subtitles (0.02/0.98) survive text-only updates despite float32 rounding
  7. vse_edit color rejects explicit TEXT strip targets while all_strips still skips them
  8. scene_manage update_settings resolution bounds validated before mutating settings
  9. material_crud enforces physical PBR scalar ranges

Run: blender.exe --background --factory-startup --python python/tests/test_wave7_batch1_fixes.py
"""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402


def write_png(path: Path, w: int = 16, h: int = 9) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = bpy.data.images.new(path.name, width=w, height=h, alpha=False)
    try:
        img.generated_color = (0.2, 0.5, 0.8, 1.0)
        img.filepath_raw = str(path)
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)


class Wave7Batch1Fixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave7_b1_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self.prev_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")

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

    def _make_scene_with_camera(self):
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "Camera", "location": [0.0, -6.0, 1.2]})
        bmb.handle_camera_timeline(
            None, {"action": "aim_camera", "camera_name": "Camera", "target": [0.0, 0.0, 0.0]}
        )
        bpy.context.scene.camera = bpy.data.objects["Camera"]

    def test_oversize_openpose_preflight_rejects_before_job_or_manifest(self):
        self._make_scene_with_camera()
        sc = bpy.context.scene
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 7680, 4320, 100
        out = self.tmp / "oversize"
        for mode in ("sequence", "camera"):
            with self.assertRaises(BridgeError) as cm:
                bmb.handle_render_capture(
                    None,
                    {
                        "mode": mode,
                        "camera_name": "Camera",
                        "passes": ["openpose"],
                        "frame_start": 1,
                        "frame_end": 1,
                        "output_dir": str(out),
                        "return_image": False,
                    },
                )
            self.assertEqual(cm.exception.code, "INVALID_PARAMS", mode)
            self.assertEqual(
                cm.exception.message,
                "Canvas 7680x4320 exceeds maximum allowed pixel count 16777216",
            )
            self.assertFalse(out.exists(), f"{mode} created output_dir before rejecting")

        # Exactly 16_777_216 pixels is accepted and reaches job start.
        sc.render.resolution_x, sc.render.resolution_y = 4096, 4096
        started = []

        class FakeBridge:
            def start_test_job(self, kind, state, tick, owner_request_id=None):
                started.append((kind, state))
                return "job_fake_1"

        res = bmb.handle_render_capture(
            FakeBridge(),
            {
                "mode": "sequence",
                "camera_name": "Camera",
                "passes": ["openpose"],
                "frame_start": 1,
                "frame_end": 1,
                "output_dir": str(self.tmp / "at_cap"),
                "return_image": False,
            },
        )
        self.assertEqual(res["job_id"], "job_fake_1")
        self.assertEqual(len(started), 1)

    def test_silhouette_mask_single_preview_selected(self):
        self._make_scene_with_camera()
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        sc = bpy.context.scene
        sc.render.engine = "BLENDER_EEVEE"
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 64, 36, 100

        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "Camera",
                "passes": ["silhouette_mask"],
                "mask_groups": {"Hero": ["Cube"]},
                "samples": 1,
                "return_image": True,
                "output_dir": str(self.tmp / "mask_single"),
            },
        )
        hero = res["files"]["silhouette_mask"]["Hero"]
        self.assertTrue(Path(hero).is_file(), res)
        self.assertEqual(res["preview_image_path"], hero, res)

        res_two = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "Camera",
                "passes": ["silhouette_mask"],
                "mask_groups": {"Hero": ["Cube"], "Other": ["Cube"]},
                "samples": 1,
                "return_image": True,
                "output_dir": str(self.tmp / "mask_two"),
            },
        )
        self.assertIsNone(res_two["preview_image_path"], res_two)

    def test_subtitle_edge_locations_preserved_on_text_only_update(self):
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": "W7Edge",
                "fps": 12,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 24,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "subtitle",
                "scene_name": "W7Edge",
                "items": [{"name": "S", "text": "before", "location_x": 0.02, "location_y": 0.98}],
            },
        )
        res = bmb.handle_vse_edit(
            None,
            {"action": "subtitle", "scene_name": "W7Edge", "items": [{"name": "S", "text": "after"}]},
        )
        item = res["items"][0]
        self.assertEqual(item["text"], "after")
        self.assertAlmostEqual(item["location"][0], 0.02, places=5)
        self.assertAlmostEqual(item["location"][1], 0.98, places=5)

        for bad in (0.01, 0.019999, 0.980001):
            with self.assertRaises(BridgeError) as cm:
                bmb.handle_vse_edit(
                    None,
                    {
                        "action": "subtitle",
                        "scene_name": "W7Edge",
                        "items": [{"name": "S", "text": "after", "location_x": bad}],
                    },
                )
            self.assertEqual(cm.exception.code, "INVALID_PARAMS", bad)

    def test_color_rejects_explicit_text_strip_but_skips_all_strips(self):
        png = self.tmp / "still.png"
        write_png(png)
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": "W7Color",
                "fps": 12,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 24,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "W7Color",
                "items": [
                    {
                        "filepath": str(png),
                        "name": "Still",
                        "channel": 1,
                        "timeline_start": 1,
                        "duration_frames": 10,
                    }
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "subtitle",
                "scene_name": "W7Color",
                "items": [
                    {"name": "SubMain", "text": "자막", "channel": 6, "timeline_start": 1, "duration_frames": 10}
                ],
            },
        )
        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {"action": "color", "scene_name": "W7Color", "strip_name": "SubMain", "brightness": 1.5},
            )
        self.assertEqual(cm.exception.code, "INVALID_PARAMS")
        self.assertIn("TEXT", cm.exception.message)

        res = bmb.handle_vse_edit(
            None,
            {"action": "color", "scene_name": "W7Color", "all_strips": True, "brightness": 1.5},
        )
        names = [s["name"] for s in res["strips"]]
        self.assertIn("Still", names)
        self.assertNotIn("SubMain", names)

    def test_scene_resolution_bounds_validate_before_mutation(self):
        sc = bpy.context.scene
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 320, 180, 100
        sc.view_settings.exposure = 0.0
        sc.render.engine = "BLENDER_EEVEE"
        for bad in (
            {"resolution_x": 3},
            {"resolution_x": 65537},
            {"resolution_y": 3},
            {"resolution_y": 65537},
            {"resolution_percentage": 0},
            {"resolution_percentage": 1001},
        ):
            args = {"action": "update_settings", "exposure": 1.5, "render_engine": "BLENDER_WORKBENCH"}
            args.update(bad)
            with self.assertRaises(BridgeError) as cm:
                bmb.handle_scene_manage(None, args)
            self.assertEqual(cm.exception.code, "INVALID_PARAMS", bad)
            self.assertEqual(sc.render.resolution_x, 320)
            self.assertEqual(sc.render.resolution_y, 180)
            self.assertEqual(sc.render.resolution_percentage, 100)
            self.assertEqual(float(sc.view_settings.exposure), 0.0)
            self.assertEqual(sc.render.engine, "BLENDER_EEVEE")

        res = bmb.handle_scene_manage(
            None,
            {
                "action": "update_settings",
                "resolution_x": 4,
                "resolution_y": 65536,
                "resolution_percentage": 1000,
            },
        )
        self.assertEqual(res["resolution"], [4, 65536])

    def test_material_pbr_scalar_bounds(self):
        bmb.handle_material_crud(
            None,
            {"action": "create", "name": "W7Mat", "base_color": [0.5, 0.5, 0.5, 1.0], "roughness": 0.25},
        )
        for key, val in (
            ("alpha", 2.0),
            ("alpha", -0.5),
            ("metallic", 3.0),
            ("metallic", -0.1),
            ("roughness", -2.0),
            ("roughness", 1.1),
            ("transmission", 5.0),
            ("transmission", -0.1),
            ("emission_strength", -4.0),
        ):
            with self.assertRaises(BridgeError) as cm:
                bmb.handle_material_crud(None, {"action": "update", "name": "W7Mat", key: val})
            self.assertEqual(cm.exception.code, "INVALID_PARAMS", f"{key}={val}")
        rd = bmb.handle_material_crud(None, {"action": "read", "name": "W7Mat"})
        bsdf = rd["bsdf"]
        self.assertEqual(bsdf["alpha"], 1.0)
        self.assertEqual(bsdf["metallic"], 0.0)
        self.assertEqual(bsdf["roughness"], 0.25)
        self.assertEqual(bsdf["emission_strength"], 0.0)

        ok = bmb.handle_material_crud(
            None,
            {
                "action": "update",
                "name": "W7Mat",
                "alpha": 1.0,
                "metallic": 1.0,
                "roughness": 0.5,
                "transmission": 1.0,
                "emission_strength": 2.0,
            },
        )
        self.assertEqual(ok["name"], "W7Mat")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave7Batch1Fixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
