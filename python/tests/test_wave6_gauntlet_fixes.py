"""Wave 6 regression suite: Commercial-Release Stress Gauntlet bugs W6-01 & W6-02.

Covers:
  1. vse_edit(trim) validates dependent CROSS transitions on move, shorten, and channel collision
  2. vse_edit(transition/subtitle) also protect existing dependent CROSS transitions on strip move
  3. scene_manage(open_file, list_blend_contents, append_blend, link_blend) return NOT_FOUND for
     missing or directory .blend paths instead of crashing with RuntimeError

Run: blender.exe --background --factory-startup --python python/tests/test_wave6_gauntlet_fixes.py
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


def write_png_seq(directory: Path, count: int, rgba: tuple[float, float, float, float]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    first = directory / "frame_0001.png"
    for i in range(1, count + 1):
        out = directory / f"frame_{i:04d}.png"
        img = bpy.data.images.new(f"w6_tmp_{i}", width=8, height=8, alpha=False)
        try:
            img.generated_color = rgba
            img.filepath_raw = str(out)
            img.file_format = "PNG"
            img.save()
        finally:
            bpy.data.images.remove(img)
    return first


class Wave6GauntletFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave6_"))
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
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _setup_cross_scene(self, scene_name: str = "W6Vse"):
        seq_a = write_png_seq(self.tmp / "seq_a", 15, (0.85, 0.2, 0.15, 1.0))
        seq_b = write_png_seq(self.tmp / "seq_b", 15, (0.15, 0.35, 0.85, 1.0))
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": scene_name,
                "fps": 24,
                "resolution_x": 160,
                "resolution_y": 90,
                "resolution_percentage": 100,
                "frame_start": 1,
                "frame_end": 100,
                "reset": True,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": scene_name,
                "items": [
                    {
                        "filepath": str(seq_a),
                        "name": "ClipA",
                        "channel": 1,
                        "timeline_start": 1,
                        "frame_count": 15,
                        "duration_frames": 10,
                    },
                    {
                        "filepath": str(seq_b),
                        "name": "ClipB",
                        "channel": 2,
                        "timeline_start": 6,
                        "frame_count": 15,
                        "duration_frames": 10,
                    },
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "transition",
                "scene_name": scene_name,
                "kind": "cross",
                "from_strip": "ClipA",
                "to_strip": "ClipB",
                "overlap_frames": 5,
                "channel": 3,
            },
        )
        return scene_name

    def _spans(self, scene_name: str) -> dict[str, tuple[int, int, int, int]]:
        tl = bmb.handle_vse_edit(None, {"action": "timeline", "scene_name": scene_name})
        return {
            s["name"]: (s["channel"], s["frame_start"], s["frame_end"], s["duration"])
            for s in tl["strips"]
        }

    def test_w6_01_vse_trim_move_rejects_broken_cross_and_rolls_back(self):
        sc = self._setup_cross_scene("W6TrimMove")
        before = self._spans(sc)
        self.assertEqual(before["ClipA"], (1, 1, 10, 10))
        self.assertEqual(before["ClipB"], (2, 6, 15, 10))
        self.assertEqual(before["Xfade_ClipA_ClipB"], (3, 6, 10, 5))

        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "trim",
                    "scene_name": sc,
                    "strip_name": "ClipA",
                    "duration_frames": 10,
                    "timeline_start": 50,
                },
            )
        self.assertEqual(cm.exception.code, "CONFLICT")
        self.assertEqual(self._spans(sc), before)

    def test_w6_01_vse_trim_shorten_rejects_broken_cross_and_rolls_back(self):
        sc = self._setup_cross_scene("W6TrimShorten")
        before = self._spans(sc)

        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "trim",
                    "scene_name": sc,
                    "strip_name": "ClipA",
                    "duration_frames": 5,
                },
            )
        self.assertEqual(cm.exception.code, "CONFLICT")
        self.assertEqual(self._spans(sc), before)

    def test_w6_01_vse_trim_cross_channel_collision_rolls_back(self):
        sc = self._setup_cross_scene("W6TrimCollide")
        seq_c = write_png_seq(self.tmp / "seq_c", 10, (0.2, 0.8, 0.3, 1.0))
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": sc,
                "items": [
                    {
                        "filepath": str(seq_c),
                        "name": "BlockerC",
                        "channel": 3,
                        "timeline_start": 11,
                        "frame_count": 10,
                        "duration_frames": 10,
                    }
                ],
            },
        )
        before = self._spans(sc)
        self.assertEqual(before["BlockerC"], (3, 11, 20, 10))

        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "trim",
                    "scene_name": sc,
                    "strip_name": "ClipA",
                    "duration_frames": 15,
                },
            )
        self.assertEqual(cm.exception.code, "CONFLICT")
        self.assertEqual(self._spans(sc), before)

    def test_w6_01_vse_transition_cross_protects_existing_dependent_cross(self):
        sc = "W6CrossChain"
        seq_a = write_png_seq(self.tmp / "chain_a", 10, (0.8, 0.2, 0.2, 1.0))
        seq_b = write_png_seq(self.tmp / "chain_b", 10, (0.2, 0.8, 0.2, 1.0))
        seq_c = write_png_seq(self.tmp / "chain_c", 10, (0.2, 0.2, 0.8, 1.0))
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": sc,
                "fps": 24,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 100,
                "reset": True,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": sc,
                "items": [
                    {"filepath": str(seq_a), "name": "A", "channel": 1, "timeline_start": 1, "frame_count": 10},
                    {"filepath": str(seq_b), "name": "B", "channel": 2, "timeline_start": 15, "frame_count": 10},
                    {"filepath": str(seq_c), "name": "C", "channel": 1, "timeline_start": 20, "frame_count": 10},
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "transition",
                "scene_name": sc,
                "kind": "cross",
                "from_strip": "B",
                "to_strip": "C",
                "overlap_frames": 5,
                "channel": 3,
            },
        )
        before = self._spans(sc)

        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "transition",
                    "scene_name": sc,
                    "kind": "cross",
                    "from_strip": "A",
                    "to_strip": "B",
                    "overlap_frames": 5,
                    "channel": 4,
                },
            )
        self.assertEqual(cm.exception.code, "CONFLICT")
        self.assertEqual(self._spans(sc), before)

    def test_w6_01_vse_subtitle_update_rejects_broken_cross_and_rolls_back(self):
        sc = "W6SubCross"
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": sc,
                "fps": 24,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 100,
                "reset": True,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "subtitle",
                "scene_name": sc,
                "items": [
                    {"name": "SubA", "text": "One", "channel": 1, "timeline_start": 1, "duration_frames": 10},
                    {"name": "SubB", "text": "Two", "channel": 2, "timeline_start": 6, "duration_frames": 10},
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "transition",
                "scene_name": sc,
                "kind": "cross",
                "from_strip": "SubA",
                "to_strip": "SubB",
                "overlap_frames": 5,
                "channel": 3,
            },
        )
        before = self._spans(sc)

        with self.assertRaises(BridgeError) as cm:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "subtitle",
                    "scene_name": sc,
                    "items": [{"name": "SubA", "timeline_start": 30}],
                },
            )
        self.assertEqual(cm.exception.code, "CONFLICT")
        self.assertEqual(self._spans(sc), before)

    def test_w6_02_scene_manage_missing_blend_returns_not_found(self):
        missing = str(self.tmp / "does_not_exist.blend")
        dir_blend = self.tmp / "fake_dir.blend"
        dir_blend.mkdir()

        for target in (missing, str(dir_blend)):
            for action in ("open_file", "list_blend_contents", "append_blend", "link_blend"):
                with self.subTest(action=action, target=target):
                    with self.assertRaises(BridgeError) as cm:
                        bmb.handle_scene_manage(None, {"action": action, "filepath": target})
                    self.assertEqual(cm.exception.code, "NOT_FOUND")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave6GauntletFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
