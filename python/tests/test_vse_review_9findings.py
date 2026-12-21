"""Regression tests for the independent review F-01..F-09 (HEAD 4b22ea5).

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_review_9findings.py

The tests use the public `vse_edit` handler and verify the rendered WAV envelope,
actual PNG pixels and the returned timeline JSON, not just the response fields.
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


def write_tone(path: Path, seconds: float = 2.0, rate: int = 48000, freq: float = 440.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(rate * seconds)
    frames = bytearray()
    for i in range(n):
        value = int(0.35 * 32767 * math.sin(2.0 * math.pi * freq * i / rate))
        frames += struct.pack("<hh", value, value)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))


def wav_channels(path: Path):
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        data = wf.readframes(wf.getnframes())
    samples = array.array("h")
    samples.frombytes(data)
    left = list(samples[0::channels])
    right = list(samples[1::channels])
    return rate, left, right


def rms(values, start: float, end: float, rate: int = 48000) -> float:
    a = int(start * rate)
    b = int(end * rate)
    seg = values[a:b]
    if not seg:
        return 0.0
    return math.sqrt(sum(float(v) * v for v in seg) / len(seg))


def wav_env(path: Path, frames: int, fps: float = 12.0):
    rate, left, _right = wav_channels(path)
    return [round(rms(left, (i - 1) / fps, i / fps, rate), 1) for i in range(1, frames + 1)]


def png_mean_rgb(path: Path):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        pixels = list(image.pixels)
    finally:
        bpy.data.images.remove(image)
    n = len(pixels) // 4
    return [round(sum(pixels[i::4]) / n * 255.0, 1) for i in range(3)]


class TestVseReview9Findings(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_9f_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "V"
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        self.blue_dir = self.tmp / "seq_blue"
        self.blue_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            for directory, color in ((self.seq_dir, (220, 30, 30)), (self.blue_dir, (30, 60, 220))):
                image = bpy.data.images.new(f"nine_fixture_{i}", 96, 54, alpha=False)
                image.generated_color = (color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, 1.0)
                image.filepath_raw = str(directory / f"frame_{i:04d}.png")
                image.file_format = "PNG"
                image.save()
                bpy.data.images.remove(image)
        self.wav = self.tmp / "audio" / "tone.wav"
        write_tone(self.wav, seconds=2.0)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ------------------------------------------------------------------ helpers

    def call(self, params):
        return bmb.handle_vse_edit(None, params)

    def setup_scene(self, name=None, fps=12, frame_end=24, reset=True, **extra):
        params = {
            "action": "setup",
            "scene_name": name or self.scene_name,
            "fps": fps,
            "resolution_x": 320,
            "resolution_y": 180,
            "frame_start": 1,
            "frame_end": frame_end,
            "reset": reset,
        }
        params.update(extra)
        return self.call(params)

    def scene(self, name=None):
        return bpy.data.scenes[name or self.scene_name]

    def strips(self, name=None):
        scene = bpy.data.scenes.get(name or self.scene_name)
        se = scene.sequence_editor if scene is not None else None
        return {s.name: s for s in se.strips} if se is not None else {}

    def add_seq(self, name="A", channel=1, start=1, count=8, directory=None):
        return self.call(
            {
                "action": "add_media",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "filepath": str((directory or self.seq_dir) / "frame_0001.png"),
                        "name": name,
                        "kind": "image_sequence",
                        "frame_count": count,
                        "channel": channel,
                        "timeline_start": start,
                        "fit": "FIT",
                    }
                ],
            }
        )

    def add_audio(self, name="BGM", channel=7, start=1, **extra):
        item = {
            "filepath": str(self.wav),
            "name": name,
            "channel": channel,
            "timeline_start": start,
        }
        item.update(extra)
        return self.call({"action": "audio", "scene_name": self.scene_name, "items": [item]})

    def render(self, out, start=1, end=12, encode=False, audio=True, fps=12):
        return self.call(
            {
                "action": "render",
                "scene_name": self.scene_name,
                "output_dir": str(self.tmp / out),
                "frame_start": start,
                "frame_end": end,
                "fps": fps,
                "encode": encode,
                "audio": audio,
            }
        )

    def timeline_strip(self, name):
        info = self.call({"action": "timeline", "scene_name": self.scene_name})
        return next(s for s in info["strips"] if s["name"] == name)

    def curve_keys(self, strip_name, prop):
        info = self.timeline_strip(strip_name)
        curves = (info.get("keyframes") or {}).get(prop) or []
        if not curves:
            return []
        return [[round(float(k[0]), 3), round(float(k[1]), 4)] for k in curves[0]["keys"]]

    def insert_user_key(self, strip_name, prop, frame, value):
        strip = self.strips()[strip_name]
        scene = self.scene()
        previous = scene.frame_current
        scene.frame_set(frame)
        setattr(strip, prop, value)
        strip.keyframe_insert(data_path=prop, frame=frame)
        scene.frame_set(previous)

    # ------------------------------------------------------------------ F-01

    def test_f01_volume_update_with_fade_keys_changes_wav(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2, fade_out_frames=2)
        before = self.render("f01_before", 1, 24)
        env_before = wav_env(Path(before["audio"]["path"]), 24)
        updated = self.add_audio(volume=0.9)["items"][0]
        after = self.render("f01_after", 1, 24)
        env_after = wav_env(Path(after["audio"]["path"]), 24)

        self.assertAlmostEqual(updated["volume"], 0.9, places=6)
        self.assertTrue(updated["volume_keyed"])
        self.assertGreater(env_after[11], env_before[11] * 1.6)
        keys = self.curve_keys("BGM", "volume")
        self.assertAlmostEqual(max(v for _f, v in keys), 0.9, places=3)
        self.assertAlmostEqual(keys[0][1], 0.0, places=4)
        self.assertAlmostEqual(keys[-1][1], 0.0, places=4)
        self.assertAlmostEqual(self.timeline_strip("BGM")["volume_base"], 0.9, places=6)

    def test_f01_volume_update_scales_user_keys(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5)
        self.insert_user_key("BGM", "volume", 2, 0.25)
        self.insert_user_key("BGM", "volume", 5, 0.5)
        strip = self.strips()["BGM"]
        scene = self.scene()
        cb = bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(scene.animation_data)
        fc = next(f for f in cb.fcurves if f.data_path == strip.path_from_id("volume"))
        for kp in fc.keyframe_points:
            if round(float(kp.co[0])) == 2:
                kp.interpolation = "CONSTANT"
                kp.handle_left_type = "FREE"
                kp.handle_right_type = "FREE"
                kp.handle_left = (1.6, 0.10)
                kp.handle_right = (2.4, 0.40)
        updated = self.add_audio(volume=0.9)["items"][0]
        keys = self.curve_keys("BGM", "volume")
        self.assertAlmostEqual(updated["volume"], 0.9, places=6)
        self.assertEqual([round(k[0]) for k in keys], [2, 5])
        self.assertAlmostEqual(keys[0][1], 0.45, places=4)
        self.assertAlmostEqual(keys[1][1], 0.9, places=4)
        cb = bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(scene.animation_data)
        fc = next(f for f in cb.fcurves if f.data_path == strip.path_from_id("volume"))
        kp = next(k for k in fc.keyframe_points if round(float(k.co[0])) == 2)
        self.assertEqual(kp.interpolation, "CONSTANT")
        self.assertEqual(kp.handle_left_type, "FREE")
        self.assertAlmostEqual(kp.handle_left[1], 0.18, places=4)
        self.assertAlmostEqual(kp.handle_right[1], 0.72, places=4)

    # ------------------------------------------------------------------ F-02

    def test_f02_fade_update_without_volume_keeps_base(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2, fade_out_frames=2)
        updated = self.add_audio(fade_in_frames=4)["items"][0]
        out = self.render("f02", 1, 24)
        env = wav_env(Path(out["audio"]["path"]), 24)

        self.assertAlmostEqual(updated["volume"], 0.5, places=6)
        self.assertEqual(updated["fades"]["fade_in_frames"], 4)
        self.assertEqual(updated["fades"]["fade_out_frames"], 2)
        self.assertTrue(env[0] < env[1] < env[2] < env[3] < env[4])
        self.assertGreater(env[5], 3000)
        self.assertGreater(env[11], 3000)
        self.assertLess(env[23], env[11] * 0.1)
        keys = self.curve_keys("BGM", "volume")
        self.assertIn([5.0, 0.5], keys)
        self.assertNotIn([5.0, 0.0], keys)

    # ------------------------------------------------------------------ F-03

    def test_f03_fade_extension_replaces_managed_key(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2)
        updated = self.add_audio(volume=0.5, fade_in_frames=4)["items"][0]
        out = self.render("f03", 1, 24)
        env = wav_env(Path(out["audio"]["path"]), 24)
        keys = self.curve_keys("BGM", "volume")

        self.assertEqual([round(k[0]) for k in keys], [1, 5])
        self.assertAlmostEqual(keys[0][1], 0.0, places=4)
        self.assertAlmostEqual(keys[1][1], 0.5, places=4)
        self.assertLess(env[2], env[4] * 0.7)
        self.assertGreater(env[4], 3000)
        self.assertEqual(updated["fades"]["frames"], [1, 5])

    def test_f03_duration_change_repositions_managed_fade_out(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_out_frames=2)
        self.add_audio(duration_frames=12)
        out = self.render("f03dur", 1, 12)
        env = wav_env(Path(out["audio"]["path"]), 12)
        keys = self.curve_keys("BGM", "volume")
        self.assertEqual([round(k[0]) for k in keys], [10, 12])
        self.assertLess(env[-1], env[6] * 0.7)

    def test_f03_trim_duration_repositions_audio_fade_out(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_out_frames=2)
        result = self.call(
            {"action": "trim", "scene_name": self.scene_name, "strip_name": "BGM",
             "duration_frames": 12}
        )
        keys = self.curve_keys("BGM", "volume")
        self.assertEqual([round(k[0]) for k in keys], [10, 12])
        self.assertEqual(result["fades"]["audio"]["fade_out_frames"], 2)
        out = self.render("f03trim", 1, 12)
        env = wav_env(Path(out["audio"]["path"]), 12)
        self.assertLess(env[-1], env[6] * 0.7)

    def test_f05_trim_duration_repositions_visual_fade_out(self):
        self.setup_scene(frame_end=24)
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "A", "fade_out_frames": 2}
        )
        result = self.call(
            {"action": "trim", "scene_name": self.scene_name, "strip_name": "A",
             "duration_frames": 4}
        )
        keys = self.curve_keys("A", "blend_alpha")
        self.assertEqual([round(k[0]) for k in keys], [2, 4])
        self.assertEqual(result["fades"]["video"]["fade_out_frames"], 2)
        out = self.render("f05trim", 1, 4, audio=False)
        values = [png_mean_rgb(Path(out["frames_dir"]) / f"frame_{i:04d}.png")[0] for i in range(1, 5)]
        self.assertLess(values[-1], values[1] * 0.1)

    # ------------------------------------------------------------------ F-04

    def test_f04_zero_fades_remove_managed_keys(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2, fade_out_frames=2)
        updated = self.add_audio(fade_in_frames=0, fade_out_frames=0)["items"][0]
        out = self.render("f04", 1, 24)
        env = wav_env(Path(out["audio"]["path"]), 24)
        keys = self.curve_keys("BGM", "volume")

        self.assertEqual(keys, [])
        self.assertAlmostEqual(updated["volume"], 0.5, places=6)
        self.assertEqual(updated["fades"]["frames"], [])
        self.assertGreater(env[0], 3000)
        self.assertGreater(env[11], 3000)
        self.assertGreater(env[23], 3000)

    def test_f04_zero_fades_preserve_user_keys(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2, fade_out_frames=2)
        self.insert_user_key("BGM", "volume", 2, 0.25)
        updated = self.add_audio(fade_in_frames=0, fade_out_frames=0)["items"][0]
        keys = self.curve_keys("BGM", "volume")
        self.assertEqual([round(k[0]) for k in keys], [2])
        self.assertAlmostEqual(keys[0][1], 0.25, places=4)
        self.assertEqual(updated["fades"]["preserved_keys"], 1)

    # ------------------------------------------------------------------ F-05

    def test_f05_visual_repeat_fade_replaces_managed_keys(self):
        self.setup_scene(frame_end=24)
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "A", "fade_in_frames": 2}
        )
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "A", "fade_in_frames": 4}
        )
        out = self.render("f05v", 1, 8, audio=False)
        values = [png_mean_rgb(Path(out["frames_dir"]) / f"frame_{i:04d}.png")[0] for i in range(1, 9)]
        keys = self.curve_keys("A", "blend_alpha")
        self.assertEqual([round(k[0]) for k in keys], [1, 5])
        self.assertLess(values[2], values[3] * 0.8)
        self.assertGreater(values[4], values[3] * 0.9)

    def test_f05_audio_repeat_fade_replaces_managed_keys(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5)
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "BGM", "fade_in_frames": 2}
        )
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "BGM", "fade_in_frames": 4}
        )
        out = self.render("f05a", 1, 8)
        env = wav_env(Path(out["audio"]["path"]), 8)
        keys = self.curve_keys("BGM", "volume")
        self.assertEqual([round(k[0]) for k in keys], [1, 5])
        self.assertLess(env[2], env[4] * 0.8)

    def test_f05_user_keys_preserved_and_collision_conflicts(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.5, fade_in_frames=2)
        self.insert_user_key("BGM", "volume", 2, 0.25)
        updated = self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "BGM", "fade_in_frames": 4}
        )
        keys = self.curve_keys("BGM", "volume")
        self.assertEqual([round(k[0]) for k in keys], [1, 2, 5])
        self.assertAlmostEqual(keys[1][1], 0.25, places=4)
        self.assertEqual(updated["result"]["audio"]["preserved_keys"], 1)

        self.insert_user_key("BGM", "volume", 5, 0.7)
        before = self.curve_keys("BGM", "volume")
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
                 "strip_name": "BGM", "fade_in_frames": 4}
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertTrue((ctx.exception.details or {}).get("volume_keyed"))
        self.assertEqual(self.curve_keys("BGM", "volume"), before)

    # ------------------------------------------------------------------ F-06

    def test_f06_same_channel_reorder_succeeds(self):
        self.setup_scene(name="AR", frame_end=16)
        self.scene_name = "AR"
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=1, start=9, count=8, directory=self.blue_dir)
        result = self.call(
            {"action": "arrange", "scene_name": "AR", "op": "place",
             "order": ["B", "A"], "channel": 1, "timeline_start": 1, "gap_frames": 0}
        )
        placed = {item["name"]: item for item in result["items"]}
        self.assertEqual((placed["B"]["channel"], placed["B"]["frame_start"], placed["B"]["frame_end"]), (1, 1, 8))
        self.assertEqual((placed["A"]["channel"], placed["A"]["frame_start"], placed["A"]["frame_end"]), (1, 9, 16))
        out = self.render("f06", 1, 16, audio=False)
        self.assertGreater(png_mean_rgb(Path(out["frames_dir"]) / "frame_0001.png")[2], 150)
        self.assertGreater(png_mean_rgb(Path(out["frames_dir"]) / "frame_0009.png")[0], 150)

    def test_f06_conflict_restores_original_layout(self):
        self.setup_scene(name="AR", frame_end=32)
        self.scene_name = "AR"
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=2, start=9, count=8)
        self.add_seq(name="C", channel=2, start=1, count=4)
        before = {
            name: (int(s.channel), int(s.frame_final_start), int(s.frame_final_end))
            for name, s in self.strips().items()
        }
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "arrange", "scene_name": "AR", "op": "place",
                 "order": ["B", "A"], "channel": 2, "timeline_start": 1, "gap_frames": 0}
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        after = {
            name: (int(s.channel), int(s.frame_final_start), int(s.frame_final_end))
            for name, s in self.strips().items()
        }
        self.assertEqual(before, after)

    # ------------------------------------------------------------------ F-07

    def test_f07_duplicate_order_is_invalid_params(self):
        self.setup_scene(name="DUP", frame_end=32)
        self.scene_name = "DUP"
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=1, start=9, count=8)
        before = {
            name: (int(s.channel), int(s.frame_final_start), int(s.frame_final_end))
            for name, s in self.strips().items()
        }
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "arrange", "scene_name": "DUP", "op": "place",
                 "order": ["A", "A"], "channel": 1, "timeline_start": 1, "gap_frames": 0}
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        after = {
            name: (int(s.channel), int(s.frame_final_start), int(s.frame_final_end))
            for name, s in self.strips().items()
        }
        self.assertEqual(before, after)

    # ------------------------------------------------------------------ F-08

    def test_f08_missing_media_preserves_previous_outputs_and_says_so(self):
        self.setup_scene(name="V", frame_end=8)
        media = self.tmp / "media"
        shutil.copytree(self.seq_dir, media)
        self.call(
            {
                "action": "add_media",
                "scene_name": "V",
                "items": [
                    {
                        "filepath": str(media / "frame_0001.png"),
                        "name": "A",
                        "kind": "image_sequence",
                        "frame_count": 8,
                        "channel": 1,
                        "timeline_start": 1,
                        "fit": "FIT",
                    }
                ],
            }
        )
        self.add_audio(volume=0.5)
        out = self.tmp / "reuse"
        out.mkdir(parents=True, exist_ok=True)
        user_file = out / "user_notes.txt"
        user_file.write_text("keep me", encoding="utf-8")
        first = self.render("reuse", 1, 4, encode=True, audio=True)
        mp4 = Path(first["mp4_path"])
        wav = Path(first["audio"]["path"])
        frames = sorted((out / "frames").glob("frame_*.png"))
        self.assertTrue(mp4.exists())
        self.assertTrue(wav.exists())
        self.assertEqual(len(frames), 4)
        before = {
            "mp4": (mp4.stat().st_size, mp4.stat().st_mtime_ns),
            "wav": (wav.stat().st_size, wav.stat().st_mtime_ns),
            "frames": [(p.stat().st_size, p.stat().st_mtime_ns) for p in frames],
        }

        (media / "frame_0003.png").unlink()
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.render("reuse", 1, 4, encode=True, audio=True)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        details = ctx.exception.details or {}
        self.assertFalse(details.get("outputs_written"))
        self.assertFalse(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertIn("left untouched", details.get("note", ""))

        # The previous successful render is preserved byte-for-byte; the error
        # response says this call wrote nothing.
        self.assertTrue(mp4.exists())
        self.assertTrue(wav.exists())
        self.assertEqual((mp4.stat().st_size, mp4.stat().st_mtime_ns), before["mp4"])
        self.assertEqual((wav.stat().st_size, wav.stat().st_mtime_ns), before["wav"])
        self.assertEqual(
            [(p.stat().st_size, p.stat().st_mtime_ns) for p in sorted((out / "frames").glob("frame_*.png"))],
            before["frames"],
        )
        self.assertTrue(user_file.exists())
        self.assertEqual(user_file.read_text(encoding="utf-8"), "keep me")
        self.assertEqual(list(out.glob(".vse_render_*")), [])

        # Restoring the media lets a later render publish fresh outputs.
        shutil.copy2(self.seq_dir / "frame_0003.png", media / "frame_0003.png")
        second = self.render("reuse", 1, 4, encode=True, audio=True)
        self.assertTrue(Path(second["mp4_path"]).exists())
        self.assertTrue(Path(second["audio"]["path"]).exists())
        self.assertEqual(len(list((out / "frames").glob("frame_*.png"))), 4)
        self.assertTrue(user_file.exists())
        self.assertEqual(list(out.glob(".vse_render_*")), [])

    def test_f08_missing_media_fresh_output_has_no_outputs(self):
        self.setup_scene(name="V", frame_end=4)
        media = self.tmp / "media2"
        shutil.copytree(self.seq_dir, media)
        self.call(
            {
                "action": "add_media",
                "scene_name": "V",
                "items": [
                    {
                        "filepath": str(media / "frame_0001.png"),
                        "name": "A",
                        "kind": "image_sequence",
                        "frame_count": 4,
                        "channel": 1,
                        "timeline_start": 1,
                        "fit": "FIT",
                    }
                ],
            }
        )
        (media / "frame_0002.png").unlink()
        out = self.tmp / "fresh_missing"
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.render("fresh_missing", 1, 4, encode=True, audio=True)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertFalse((out / "vse_edit.mp4").exists())
        self.assertFalse((out / "audio_mix.wav").exists())
        self.assertEqual(list((out / "frames").glob("frame_*.png")), [])

    # ------------------------------------------------------------------ F-09

    def test_f09_adopt_nonexistent_scene_is_rejected(self):
        self.setup_scene(name="AD", fps=24, frame_end=48, resolution_x=320, resolution_y=180)
        self.scene_name = "AD"
        self.add_seq(name="A", channel=1, start=1, count=8)
        adopted = self.call({"action": "setup", "scene_name": "AD", "adopt_existing": True})
        self.assertFalse(adopted["created"])
        self.assertEqual(adopted["scene"]["fps"], 24.0)
        self.assertEqual(adopted["scene"]["resolution"], [320, 180])
        self.assertIn("A", self.strips("AD"))

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call({"action": "setup", "scene_name": "NEWADOPT", "adopt_existing": True})
        self.assertIn(ctx.exception.code, ("NOT_FOUND", "INVALID_PARAMS"))
        self.assertIsNone(bpy.data.scenes.get("NEWADOPT"))

        created = self.call(
            {"action": "setup", "scene_name": "NEWPLAIN", "fps": 12,
             "resolution_x": 320, "resolution_y": 180, "frame_start": 1, "frame_end": 24}
        )
        self.assertTrue(created["created"])
        self.assertEqual(created["scene"]["fps"], 12.0)
        self.assertEqual(created["scene"]["resolution"], [320, 180])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseReview9Findings)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
