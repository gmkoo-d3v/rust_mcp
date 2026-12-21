"""Wave 4 Batch 3 regression suite: VSE hardening (9 run-proven bugs).

Covers:
38. arrange remove / setup reset delete dependent CROSS strips without stale-handle crashes
39. arrange place rejects broken/overlapping dependent transitions and rolls back
40. VSE transaction rollback restores bpy_prop_array/VectorFont strip properties
41. vse_edit subtitle partial update preserves unspecified timing and style fields
42. vse_edit render defaults resolution_percentage to the scene value
43. failed audio batch rollback removes newly loaded orphan bpy.data.sounds
44. oversized VSE strip names rejected before Blender truncates at 61 bytes
45. VSE frame_start/frame_end/frame_current bounded to Blender's 1_048_574 max
46. vse_edit setup applies frame_current; add_media rejects phantom volume

Run: blender.exe --background --factory-startup --python python/tests/test_wave4_vse_fixes.py
"""
import array
import math
import os
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge import platform_compat  # noqa: E402

MAX_FRAME = 1_048_574


def write_tone(path: Path, seconds: float = 2.0, rate: int = 48000, freq: float = 440.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    samples = array.array("h")
    for i in range(frames):
        value = int(12000 * math.sin(2.0 * math.pi * freq * i / rate))
        samples.append(value)
        samples.append(value)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())


class Wave4VseFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave4_b3_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.png = self.tmp / "still.png"
        image = bpy.data.images.new("wave4_b3_fixture", 64, 36, alpha=False)
        image.generated_color = (0.2, 0.5, 0.8, 1.0)
        image.filepath_raw = str(self.png)
        image.file_format = "PNG"
        image.save()
        bpy.data.images.remove(image)
        self.wav = self.tmp / "tone.wav"
        write_tone(self.wav)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def call(self, params):
        return bmb.handle_vse_edit(None, params)

    def setup_scene(self, name="V", fps=12, frame_start=1, frame_end=64, reset=True, **extra):
        params = {
            "action": "setup",
            "scene_name": name,
            "fps": fps,
            "resolution_x": 320,
            "resolution_y": 180,
            "frame_start": frame_start,
            "frame_end": frame_end,
            "reset": reset,
        }
        params.update(extra)
        return self.call(params)

    def strips(self, name="V"):
        scene = bpy.data.scenes.get(name)
        se = scene.sequence_editor if scene is not None else None
        return {s.name: s for s in se.strips} if se is not None else {}

    def add_still(self, name, channel, start, duration, scene="V"):
        return self.call(
            {
                "action": "add_media",
                "scene_name": scene,
                "items": [
                    {
                        "filepath": str(self.png),
                        "name": name,
                        "kind": "image_sequence",
                        "frame_count": 1,
                        "channel": channel,
                        "timeline_start": start,
                        "duration_frames": duration,
                        "fit": "FIT",
                    }
                ],
            }
        )

    def add_cross(self, from_name, to_name, overlap=5, channel=3, scene="V"):
        return self.call(
            {
                "action": "transition",
                "scene_name": scene,
                "kind": "cross",
                "from_strip": from_name,
                "to_strip": to_name,
                "overlap_frames": overlap,
                "channel": channel,
            }
        )

    def snapshot_spans(self, scene="V"):
        return {
            name: (int(s.channel), int(s.frame_final_start), int(s.frame_final_end))
            for name, s in self.strips(scene).items()
        }

    # ------------------------------------------------------------------ 38

    def test_38_arrange_remove_and_setup_reset_delete_dependent_cross(self):
        self.setup_scene(frame_end=40)
        self.add_still("A", 1, 1, 15)
        self.add_still("B", 2, 1, 15)
        cross = self.add_cross("A", "B", 5, 3)["result"]
        cross_name = cross["strip"]
        self.assertEqual((cross["frame_start"], cross["frame_end"]), (11, 15))
        removed = self.call(
            {
                "action": "arrange",
                "scene_name": "V",
                "op": "remove",
                "strip_names": ["A", cross_name, "B"],
            }
        )
        self.assertEqual(removed["removed"], ["A", cross_name, "B"])
        self.assertEqual(self.strips(), {})

        # Removing only the input lets Blender auto-remove the CROSS without error.
        self.setup_scene(frame_end=40, reset=True)
        self.add_still("A", 1, 1, 15)
        self.add_still("B", 2, 1, 15)
        self.add_cross("A", "B", 5, 3)
        removed = self.call(
            {"action": "arrange", "scene_name": "V", "op": "remove", "strip_name": "A"}
        )
        self.assertEqual(removed["removed"], ["A"])
        self.assertEqual(set(self.strips()), {"B"})

        # setup reset=True clears a timeline with a dependent CROSS.
        self.setup_scene(frame_end=40, reset=True)
        self.add_still("A", 1, 1, 15)
        self.add_still("B", 2, 1, 15)
        self.add_cross("A", "B", 5, 3)
        result = self.setup_scene(frame_end=40, reset=True)
        self.assertEqual(result["strip_count"], 0)
        self.assertEqual(self.strips(), {})

    # ------------------------------------------------------------------ 39

    def test_39_arrange_place_rejects_broken_cross_and_rolls_back(self):
        self.setup_scene(frame_end=64)
        self.add_still("A", 1, 1, 15)
        self.add_still("B", 2, 1, 15)
        cross_name = self.add_cross("A", "B", 5, 3)["result"]["strip"]
        before = self.snapshot_spans()

        # Moving B to 40 removes the overlap between its CROSS inputs.
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "arrange",
                    "scene_name": "V",
                    "op": "place",
                    "order": ["B"],
                    "channel": 2,
                    "timeline_start": 40,
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self.snapshot_spans(), before)
        self.assertEqual(int(self.strips()[cross_name].frame_final_start), 11)
        self.assertEqual(int(self.strips()[cross_name].frame_final_end), 16)

        # A third strip on the CROSS channel collides with the recomputed span.
        self.add_still("Third", 3, 18, 15)
        before = self.snapshot_spans()
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "arrange",
                    "scene_name": "V",
                    "op": "place",
                    "order": ["B"],
                    "channel": 2,
                    "timeline_start": 40,
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self.snapshot_spans(), before)

    # ------------------------------------------------------------------ 40

    def test_40_rollback_restores_rna_array_vector_and_font_properties(self):
        self.setup_scene(frame_end=64)
        if sys.platform == "win32":
            old_font_token, new_font_token = "malgun", "malgunbd"
        else:
            old_font_token, new_font_token = "sans", "serif"
        old_font_path = platform_compat.resolve_vse_font_path(old_font_token)
        new_font_path = platform_compat.resolve_vse_font_path(new_font_token)
        self.assertIsNotNone(old_font_path, old_font_token)
        self.assertIsNotNone(new_font_path, new_font_token)
        self.assertNotEqual(old_font_path, new_font_path)
        self.call(
            {
                "action": "subtitle",
                "scene_name": "V",
                "items": [
                    {
                        "text": "Old",
                        "name": "Sub",
                        "channel": 6,
                        "timeline_start": 5,
                        "duration_frames": 13,
                        "font": old_font_token,
                        "font_size": 48,
                        "color": [1.0, 0.0, 0.0],
                        "box_color": [0.2, 0.0, 0.2, 1.0],
                        "location_x": 0.3,
                        "location_y": 0.25,
                        "box": True,
                        "shadow": False,
                        "outline": False,
                    }
                ],
            }
        )
        self.add_still("Blocker", 6, 30, 5)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "subtitle",
                    "scene_name": "V",
                    "items": [
                        {
                            "text": "New",
                            "name": "Sub",
                            "channel": 6,
                            "timeline_start": 7,
                            "duration_frames": 20,
                            "font": new_font_token,
                            "font_size": 72,
                            "color": [0.0, 1.0, 0.0],
                            "box_color": [0.9, 0.9, 0.9, 0.9],
                            "location_x": 0.6,
                            "location_y": 0.7,
                            "box": True,
                            "shadow": True,
                            "outline": True,
                        },
                        {
                            "text": "Clash",
                            "name": "Clash",
                            "channel": 6,
                            "timeline_start": 31,
                            "duration_frames": 4,
                        },
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        strip = self.strips()["Sub"]
        self.assertEqual(str(strip.text), "Old")
        self.assertEqual(int(strip.frame_final_start), 5)
        self.assertEqual(int(strip.frame_final_duration), 13)
        self.assertAlmostEqual(float(strip.font_size), 48.0, places=4)
        if sys.platform == "win32":
            self.assertIn("malgun.ttf", strip.font.filepath)
            self.assertNotIn("malgunbd", strip.font.filepath)
        else:
            self.assertEqual(Path(strip.font.filepath).name, old_font_path.name)
            self.assertNotEqual(Path(strip.font.filepath).name, new_font_path.name)
        self.assertEqual(tuple(round(float(v), 4) for v in strip.color), (1.0, 0.0, 0.0, 1.0))
        self.assertEqual(
            tuple(round(float(v), 4) for v in strip.box_color), (0.2, 0.0, 0.2, 1.0)
        )
        self.assertAlmostEqual(float(strip.location[0]), 0.3, places=4)
        self.assertAlmostEqual(float(strip.location[1]), 0.25, places=4)
        self.assertFalse(bool(strip.use_shadow))
        self.assertFalse(bool(strip.use_outline))
        self.assertTrue(bool(strip.use_box))

    # ------------------------------------------------------------------ 41

    def test_41_subtitle_partial_update_preserves_unspecified_fields(self):
        self.setup_scene(frame_end=64)
        self.call(
            {
                "action": "subtitle",
                "scene_name": "V",
                "items": [
                    {
                        "text": "Original",
                        "name": "Sub",
                        "channel": 6,
                        "timeline_start": 10,
                        "duration_frames": 40,
                        "font": "default",
                        "font_size": 80,
                        "color": [1.0, 0.0, 0.0],
                        "box_color": [0.1, 0.2, 0.3, 0.5],
                        "location_x": 0.3,
                        "location_y": 0.25,
                        "anchor_x": "LEFT",
                        "anchor_y": "TOP",
                        "wrap_width": 0.5,
                        "box_margin": 0.05,
                        "line_spacing": 1.3,
                        "box": False,
                        "shadow": False,
                        "outline": False,
                    }
                ],
            }
        )
        updated = self.call(
            {
                "action": "subtitle",
                "scene_name": "V",
                "items": [{"name": "Sub", "text": "Updated"}],
            }
        )["items"][0]
        self.assertEqual(updated["text"], "Updated")
        self.assertEqual(updated["frame_start"], 10)
        self.assertEqual(updated["frame_end"], 49)
        self.assertEqual(updated["duration"], 40)
        self.assertEqual(updated["channel"], 6)
        self.assertAlmostEqual(updated["font_size"], 80.0, places=4)
        self.assertAlmostEqual(updated["location"][0], 0.3, places=3)
        self.assertAlmostEqual(updated["location"][1], 0.25, places=3)
        self.assertEqual(updated["anchor"], ["LEFT", "TOP"])
        strip = self.strips()["Sub"]
        expected_font = platform_compat.resolve_vse_font_path("default")
        self.assertIsNotNone(expected_font)
        if sys.platform == "win32":
            self.assertIn("malgun.ttf", strip.font.filepath)
        else:
            self.assertEqual(Path(strip.font.filepath).name, expected_font.name)
        self.assertEqual(tuple(round(float(v), 4) for v in strip.color), (1.0, 0.0, 0.0, 1.0))
        self.assertEqual(
            tuple(round(float(v), 4) for v in strip.box_color), (0.1, 0.2, 0.3, 0.5)
        )
        self.assertFalse(bool(strip.use_box))
        self.assertFalse(bool(strip.use_shadow))
        self.assertFalse(bool(strip.use_outline))
        self.assertAlmostEqual(float(strip.wrap_width), 0.5, places=4)
        self.assertAlmostEqual(float(strip.box_margin), 0.05, places=4)
        self.assertAlmostEqual(float(strip.space_line), 1.3, places=4)

    # ------------------------------------------------------------------ 42

    def test_42_render_defaults_resolution_percentage_to_scene_value(self):
        self.setup_scene(
            frame_end=2,
            resolution_x=320,
            resolution_y=180,
            resolution_percentage=50,
        )
        self.add_still("A", 1, 1, 2)
        rendered = self.call(
            {
                "action": "render",
                "scene_name": "V",
                "output_dir": str(self.tmp / "out42"),
                "frame_start": 1,
                "frame_end": 2,
                "fps": 12,
                "encode": False,
                "audio": False,
            }
        )
        self.assertEqual(rendered["resolution"], [160, 90])
        frame = Path(rendered["frames_dir"]) / "frame_0001.png"
        width, height = struct.unpack(">II", frame.read_bytes()[16:24])
        self.assertEqual((width, height), (160, 90))

    # ------------------------------------------------------------------ 43

    def test_43_failed_audio_batch_removes_orphan_sounds(self):
        self.setup_scene(frame_end=32)
        before = {s.as_pointer() for s in bpy.data.sounds}
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": "V",
                    "items": [
                        {
                            "filepath": str(self.wav),
                            "name": "Good",
                            "channel": 7,
                            "timeline_start": 1,
                            "duration_frames": 4,
                        },
                        {
                            "filepath": str(self.wav),
                            "name": "Bad",
                            "channel": 8,
                            "timeline_start": 1,
                            "volume": 2.5,
                        },
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(self.strips(), {})
        leaked = [s.name for s in bpy.data.sounds if s.as_pointer() not in before]
        self.assertEqual(leaked, [])

    # ------------------------------------------------------------------ 44

    def test_44_oversized_strip_names_rejected_before_truncation(self):
        self.setup_scene(frame_end=32)
        too_long = "S" * 62
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.add_still(too_long, 1, 1, 4)
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(self.strips(), {})

        ok_name = "S" * 61
        self.add_still(ok_name, 1, 1, 4)
        self.assertIn(ok_name, self.strips())

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": "V",
                    "items": [
                        {
                            "filepath": str(self.wav),
                            "name": "A" * 62,
                            "channel": 7,
                            "timeline_start": 1,
                        }
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "subtitle",
                    "scene_name": "V",
                    "items": [
                        {
                            "text": "x",
                            "name": "T" * 62,
                            "channel": 6,
                            "timeline_start": 1,
                            "duration_frames": 4,
                        }
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    # ------------------------------------------------------------------ 45

    def test_45_frame_bounds_match_blender_rna_max(self):
        self.setup_scene(frame_end=32)
        for bad_params in (
            {"frame_start": 1_200_000},
            {"frame_end": 1_200_000},
            {"frame_current": 1_200_000},
            {"frame_end": MAX_FRAME + 1},
        ):
            params = {"action": "setup", "scene_name": "V2", "reset": True}
            params.update(bad_params)
            with self.assertRaises(bmb.BridgeError) as ctx:
                self.call(params)
            self.assertEqual(ctx.exception.code, "INVALID_PARAMS", bad_params)
        result = self.call(
            {
                "action": "setup",
                "scene_name": "V2",
                "reset": True,
                "frame_start": 1,
                "frame_end": MAX_FRAME,
                "frame_current": MAX_FRAME,
            }
        )
        self.assertEqual(result["scene"]["frame_end"], MAX_FRAME)
        self.assertEqual(result["scene"]["frame_current"], MAX_FRAME)

        for key in ("frame_start", "frame_end"):
            params = {
                "action": "render",
                "scene_name": "V",
                "output_dir": str(self.tmp / "out45"),
                key: 1_200_000,
            }
            with self.assertRaises(bmb.BridgeError) as ctx:
                self.call(params)
            self.assertEqual(ctx.exception.code, "INVALID_PARAMS", key)

    # ------------------------------------------------------------------ 46

    def test_46_setup_applies_frame_current_and_media_rejects_volume(self):
        result = self.setup_scene(frame_current=17)
        self.assertEqual(result["scene"]["frame_current"], 17)
        self.assertEqual(int(bpy.data.scenes["V"].frame_current), 17)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "add_media",
                    "scene_name": "V",
                    "items": [
                        {
                            "filepath": str(self.png),
                            "name": "Clip",
                            "kind": "image_sequence",
                            "frame_count": 1,
                            "channel": 1,
                            "timeline_start": 1,
                            "volume": 0.3,
                        }
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(self.strips(), {})


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave4VseFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
