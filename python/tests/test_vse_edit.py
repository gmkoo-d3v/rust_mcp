"""Blender-side regression tests for the public `vse_edit` bridge handler.

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_edit.py

The tests exercise the same handler the Rust server dispatches to. Every fixture lives under the
temporary BLENDER_MCP_ROOTS directory, so the path allow-list is active in the tests too.
"""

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


def write_sine_wav(path: Path, seconds: float = 1.0, rate: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(rate * seconds)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        frames = bytearray()
        for i in range(n):
            value = int(0.35 * 32767 * math.sin(2.0 * math.pi * 440.0 * i / rate))
            frames += struct.pack("<hh", value, value)
        wf.writeframes(bytes(frames))


class TestVseEdit(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "VSE_Test"
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            image = bpy.data.images.new(f"vse_fixture_{i}", 96, 54, alpha=False)
            image.generated_color = (i / 14.0, 0.25, 1.0 - i / 14.0, 1.0)
            image.filepath_raw = str(self.seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        self.wav = self.tmp / "audio" / "tone.wav"
        write_sine_wav(self.wav, seconds=2.0)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def call(self, params):
        return bmb.handle_vse_edit(None, params)

    def setup_scene(self, frame_end=24):
        return self.call(
            {
                "action": "setup",
                "scene_name": self.scene_name,
                "fps": 12,
                "resolution_x": 640,
                "resolution_y": 360,
                "frame_start": 1,
                "frame_end": frame_end,
                "reset": True,
            }
        )

    def scene(self):
        return bpy.data.scenes[self.scene_name]

    def strips(self):
        scene = bpy.data.scenes.get(self.scene_name)
        se = scene.sequence_editor if scene is not None else None
        return {s.name: s for s in se.strips} if se is not None else {}

    def add_seq(self, name="Shot_A", channel=1, start=1, count=6, source_start=None, source_end=None, **extra):
        item = {
            "filepath": str(self.seq_dir / "frame_0001.png"),
            "name": name,
            "kind": "image_sequence",
            "frame_count": count,
            "channel": channel,
            "fit": "FIT",
        }
        if start is not None:
            item["timeline_start"] = start
        if source_start is not None:
            item["source_start_frame"] = source_start
        if source_end is not None:
            item["source_end_frame"] = source_end
        item.update(extra)
        return self.call({"action": "add_media", "scene_name": self.scene_name, "items": [item]})

    # ------------------------------------------------------------------ tests

    def test_setup_protects_existing_scene_and_reset_is_explicit(self):
        self.setup_scene()
        self.add_seq()
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call({"action": "setup", "scene_name": self.scene_name, "fps": 12})
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertIn("Shot_A", self.strips())

        adopted = self.call(
            {"action": "setup", "scene_name": self.scene_name, "fps": 12, "adopt_existing": True}
        )
        self.assertFalse(adopted["created"])
        self.assertIn("Shot_A", self.strips())

        reset = self.call(
            {"action": "setup", "scene_name": self.scene_name, "fps": 12, "reset": True}
        )
        self.assertEqual(reset["strip_count"], 0)
        self.assertEqual(self.strips(), {})

    def test_add_media_trims_concatenates_and_rolls_back(self):
        self.setup_scene()
        result = self.add_seq(count=6, source_start=2, source_end=6)
        item = result["items"][0]
        self.assertEqual(item["source"], {"source_total": 6, "source_start": 2, "source_end": 6, "duration": 4})
        self.assertEqual(item["frame_start"], 1)
        self.assertEqual(item["frame_end"], 4)
        self.assertEqual(item["fit"]["scale"], [640 / 96, 360 / 54])

        # Append after the current timeline end.
        second = self.add_seq(name="Shot_B", channel=1, start=None)
        self.assertEqual(second["items"][0]["frame_start"], 5)

        # A same-channel overlap must be CONFLICT and must not leave the first item behind.
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "add_media",
                    "scene_name": self.scene_name,
                    "items": [
                        {"filepath": str(self.seq_dir / "frame_0001.png"), "name": "New_A", "kind": "image_sequence", "frame_count": 4, "channel": 2, "timeline_start": 1},
                        {"filepath": str(self.seq_dir / "frame_0001.png"), "name": "New_B", "kind": "image_sequence", "frame_count": 4, "channel": 2, "timeline_start": 2},
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertNotIn("New_A", self.strips())
        self.assertNotIn("New_B", self.strips())

        # A missing frame in an image sequence must be NOT_FOUND and roll back.
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "add_media",
                    "scene_name": self.scene_name,
                    "items": [
                        {"filepath": str(self.seq_dir / "frame_0001.png"), "name": "Missing", "kind": "image_sequence", "frame_count": 99, "channel": 3, "timeline_start": 1}
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertNotIn("Missing", self.strips())

        # Invalid source range must not change the existing strip.
        before = (int(self.strips()["Shot_A"].frame_final_start), int(self.strips()["Shot_A"].frame_final_end))
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call({"action": "trim", "scene_name": self.scene_name, "strip_name": "Shot_A", "source_end_frame": 999})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        after = (int(self.strips()["Shot_A"].frame_final_start), int(self.strips()["Shot_A"].frame_final_end))
        self.assertEqual(before, after)

    def test_subtitle_korean_font_margin_and_rollback(self):
        self.setup_scene()
        result = self.call(
            {
                "action": "subtitle",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "text": "카메라 전환 시연\n두 번째 줄",
                        "name": "Sub_01",
                        "channel": 6,
                        "timeline_start": 2,
                        "duration_frames": 8,
                        "font": "default",
                        "font_size": 34,
                        "location_x": 0.5,
                        "location_y": 0.12,
                        "anchor_x": "CENTER",
                        "anchor_y": "BOTTOM",
                        "box": True,
                    }
                ],
            }
        )
        item = result["items"][0]
        self.assertEqual(item["text"], "카메라 전환 시연\n두 번째 줄")
        self.assertTrue(item["font_packed"])
        self.assertEqual(item["frame_start"], 2)
        self.assertEqual(item["frame_end"], 9)
        self.assertAlmostEqual(item["location"][1], 0.12, places=4)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "subtitle",
                    "scene_name": self.scene_name,
                    "items": [{"text": "위험", "name": "Sub_Bad", "channel": 6, "timeline_start": 1, "duration_frames": 4, "location_y": 1.5}],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("Sub_Bad", self.strips())

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "subtitle",
                    "scene_name": self.scene_name,
                    "items": [{"text": "폰트", "name": "Sub_Font", "channel": 6, "timeline_start": 1, "duration_frames": 4, "font": "not_a_font"}],
                }
            )
        self.assertIn(ctx.exception.code, ("INVALID_PARAMS", "NOT_FOUND"))
        self.assertNotIn("Sub_Font", self.strips())

    def test_audio_volume_fades_and_rollback(self):
        self.setup_scene()
        result = self.call(
            {
                "action": "audio",
                "scene_name": self.scene_name,
                "items": [
                    {"filepath": str(self.wav), "name": "BGM", "channel": 7, "timeline_start": 1, "duration_frames": 12, "volume": 0.4, "pan": -0.2, "fade_in_frames": 3, "fade_out_frames": 3}
                ],
            }
        )
        item = result["items"][0]
        self.assertEqual(item["volume"], 0.4)
        self.assertEqual(item["fades"]["property"], "volume")
        keys = bmb._vse_strip_keys(self.scene(), self.strips()["BGM"])["volume"][0]["keys"]
        self.assertEqual(keys, [[1.0, 0.0], [4.0, 0.4], [9.0, 0.4], [12.0, 0.0]])

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": self.scene_name,
                    "items": [{"filepath": str(self.wav), "name": "Bad", "channel": 8, "timeline_start": 1, "volume": 2.5}],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("Bad", self.strips())

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": self.scene_name,
                    "items": [{"filepath": str(self.wav), "name": "BadFade", "channel": 8, "timeline_start": 1, "duration_frames": 4, "fade_in_frames": 9}],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("BadFade", self.strips())

    def test_transition_cross_fade_and_rollback(self):
        self.setup_scene()
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=2, start=9, count=8)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "transition", "scene_name": self.scene_name, "kind": "cross", "from_strip": "A", "to_strip": "B", "overlap_frames": 99}
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(int(self.strips()["B"].frame_final_start), 9)

        cross = self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "cross", "from_strip": "A", "to_strip": "B", "overlap_frames": 3, "channel": 3}
        )["result"]
        self.assertEqual(cross["strip"], "Xfade_A_B")
        self.assertEqual(cross["frame_start"], 6)
        self.assertEqual(cross["frame_end"], 8)
        self.assertEqual(int(self.strips()["B"].frame_final_start), 6)

        self.call(
            {
                "action": "audio",
                "scene_name": self.scene_name,
                "items": [{"filepath": str(self.wav), "name": "SFX", "channel": 7, "timeline_start": 1, "duration_frames": 8, "volume": 0.8}],
            }
        )
        video_fade = self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade", "strip_name": "A", "fade_in_frames": 2, "fade_out_frames": 2}
        )["result"]
        self.assertEqual(video_fade["video"]["property"], "blend_alpha")
        audio_fade = self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade", "strip_name": "SFX", "fade_in_frames": 2, "fade_out_frames": 2}
        )["result"]
        self.assertEqual(audio_fade["audio"]["property"], "volume")
        self.assertIn("blend_alpha", bmb._vse_strip_keys(self.scene(), self.strips()["A"]))
        self.assertIn("volume", bmb._vse_strip_keys(self.scene(), self.strips()["SFX"]))

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "transition", "scene_name": self.scene_name, "kind": "fade", "strip_name": "A", "fade_in_frames": 99}
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_color_render_save_and_timeline(self):
        self.setup_scene(frame_end=12)
        self.add_seq(count=6)
        self.call(
            {
                "action": "audio",
                "scene_name": self.scene_name,
                "items": [{"filepath": str(self.wav), "name": "BGM", "channel": 7, "timeline_start": 1, "duration_frames": 6, "volume": 0.5}],
            }
        )
        self.call(
            {
                "action": "subtitle",
                "scene_name": self.scene_name,
                "items": [{"text": "렌더 테스트", "name": "Sub_01", "channel": 6, "timeline_start": 1, "duration_frames": 6, "font": "default", "font_size": 30}],
            }
        )
        color = self.call(
            {"action": "color", "scene_name": self.scene_name, "all_strips": True, "brightness": 1.05, "saturation": 1.1, "tint": [1.0, 0.95, 0.9], "tint_strength": 0.2}
        )
        self.assertIsNotNone(color["global_grade"])
        self.assertAlmostEqual(self.strips()["Shot_A"].color_multiply, 1.05, places=4)

        active_before = bpy.context.scene.name
        render = self.call(
            {
                "action": "render",
                "scene_name": self.scene_name,
                "output_dir": str(self.tmp / "render"),
                "frame_start": 1,
                "frame_end": 6,
                "fps": 12,
                "resolution_x": 640,
                "resolution_y": 360,
                "encode": False,
                "audio": True,
            }
        )
        self.assertEqual(render["frame_count"], 6)
        self.assertEqual(len(list((self.tmp / "render" / "frames").glob("frame_*.png"))), 6)
        self.assertTrue(Path(render["audio"]["path"]).exists())
        self.assertFalse(render["processing"]["vse_frames"]["gpu_used"])
        self.assertIsNone(render["processing"]["final_encode"]["encoder"])
        self.assertEqual(bpy.context.scene.name, active_before)
        self.assertEqual(int(self.scene().frame_start), 1)
        self.assertEqual(int(self.scene().frame_end), 12)

        libx264 = self.call(
            {
                "action": "render",
                "scene_name": self.scene_name,
                "output_dir": str(self.tmp / "render2"),
                "frame_start": 1,
                "frame_end": 2,
                "encoder": "libx264",
                "audio": False,
            }
        )
        self.assertEqual(libx264["encoder"], "libx264")
        self.assertFalse(libx264["hardware_accelerated"])
        self.assertEqual(libx264["encode"]["encoder"], "libx264")
        self.assertEqual(libx264["processing"]["final_encode"]["encoder"], "libx264")
        self.assertTrue(Path(libx264["mp4_path"]).is_file())

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "render", "scene_name": self.scene_name, "output_dir": str(self.tmp / "render3"), "frame_start": 1, "frame_end": 2, "encoder": "bogus_codec"}
            )
        self.assertEqual(ctx.exception.code, "UNSUPPORTED")

        save = self.call(
            {"action": "save", "scene_name": self.scene_name, "filepath": str(self.tmp / "project.blend"), "make_relative": True}
        )
        self.assertTrue(Path(save["saved"]).exists())
        self.assertEqual(save["missing_media"], [])
        self.assertTrue(all(m["relative"] for m in save["media"]))
        self.assertTrue(any(f["packed"] for f in save["fonts"]))

        timeline = self.call({"action": "timeline", "scene_name": self.scene_name})
        names = {s["name"] for s in timeline["strips"]}
        self.assertTrue({"Shot_A", "BGM", "Sub_01", "_vse_grade"}.issubset(names))
        self.assertEqual(timeline["missing_media"], [])
        self.assertTrue(timeline["gpu"]["cycles_addon"])

    def test_timeline_reports_missing_media(self):
        self.setup_scene()
        self.add_seq(count=3)
        target = self.seq_dir / "frame_0002.png"
        target.unlink()
        timeline = self.call({"action": "timeline", "scene_name": self.scene_name})
        self.assertTrue(timeline["missing_media"])
        self.assertIn("frame_0002.png", timeline["missing_media"][0]["file"])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseEdit)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
