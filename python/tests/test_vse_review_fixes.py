"""Regression tests for the independent VSE Phase 4 review findings (VSE-01..19).

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_review_fixes.py

Each test reproduces one review finding against the public `vse_edit` bridge handler and
pins the expected behaviour.  Fixtures live under a temporary BLENDER_MCP_ROOTS directory.
"""

import array
import math
import os
import shutil
import struct
import subprocess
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


def write_mono_tone(path: Path, seconds: float = 2.0, rate: int = 48000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(rate * seconds)
    frames = bytearray()
    for i in range(n):
        value = int(0.35 * 32767 * math.sin(2.0 * math.pi * 440.0 * i / rate))
        frames += struct.pack("<h", value)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(frames))


def ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise unittest.SkipTest("ffmpeg is required to generate movie fixtures")
    return exe


def make_movie(path: Path, fps: str = "24", seconds: float = 1.0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=64x36:r={fps}:d={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", fps, "-fps_mode", "cfr",
            "-movflags", "+faststart", str(path),
        ],
        check=True,
    )


def wav_channels(path: Path) -> tuple[list[float], list[float], float]:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate()
        channels = wf.getnchannels()
        n = wf.getnframes()
        data = wf.readframes(n)
    samples = array.array("h")
    samples.frombytes(data)
    left, right = [], []
    if channels == 1:
        left = list(samples)
        right = list(samples)
    else:
        left = list(samples[0::channels])
        right = list(samples[1::channels])
    return left, right, n / float(rate)


def rms(values: list[int], start: float = 0.2, end: float = 0.8, rate: int = 48000) -> float:
    if not values:
        return 0.0
    a = int(start * rate)
    b = int(end * rate)
    seg = values[a:b]
    if not seg:
        return 0.0
    return math.sqrt(sum(float(v) * v for v in seg) / len(seg))


def png_mean_rgb(path: Path) -> list[float]:
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        pixels = list(image.pixels)
    finally:
        bpy.data.images.remove(image)
    n = len(pixels) // 4
    return [round(sum(pixels[i::4]) / n * 255.0, 1) for i in range(3)]


class TestVseReviewFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_fix_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "Fix"
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            image = bpy.data.images.new(f"fix_fixture_{i}", 96, 54, alpha=False)
            image.generated_color = (i / 14.0, 0.25, 1.0 - i / 14.0, 1.0)
            image.filepath_raw = str(self.seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        self.wav = self.tmp / "audio" / "tone.wav"
        write_tone(self.wav, seconds=2.0)
        self.mono = self.tmp / "audio" / "mono.wav"
        write_mono_tone(self.mono, seconds=2.0)
        self.movie = self.tmp / "movie" / "clip24.mp4"
        make_movie(self.movie, fps="24", seconds=1.0)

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

    def add_seq(self, name="A", channel=1, start=1, count=6, source_start=None, source_end=None, **extra):
        item = {
            "filepath": str(self.seq_dir / "frame_0001.png"),
            "name": name,
            "kind": "image_sequence",
            "frame_count": count,
            "channel": channel,
            "timeline_start": start,
            "fit": "FIT",
        }
        if source_start is not None:
            item["source_start_frame"] = source_start
        if source_end is not None:
            item["source_end_frame"] = source_end
        item.update(extra)
        return self.call({"action": "add_media", "scene_name": self.scene_name, "items": [item]})

    def add_audio(self, name="BGM", channel=7, start=1, **extra):
        item = {"filepath": str(self.wav), "name": name, "channel": channel, "timeline_start": start, "volume": 0.5}
        item.update(extra)
        return self.call({"action": "audio", "scene_name": self.scene_name, "items": [item]})

    def render(self, out, start=1, end=12, encode=False, audio=True, fps=12, **extra):
        params = {
            "action": "render",
            "scene_name": self.scene_name,
            "output_dir": str(self.tmp / out),
            "frame_start": start,
            "frame_end": end,
            "fps": fps,
            "encode": encode,
            "audio": audio,
        }
        params.update(extra)
        return self.call(params)

    # ------------------------------------------------------------------ VSE-01

    def test_vse01_arrange_remove_is_atomic(self):
        self.setup_scene()
        self.add_seq(name="R1", channel=1, start=1, count=4)
        removed = self.call(
            {"action": "arrange", "scene_name": self.scene_name, "op": "remove", "strip_name": "R1"}
        )
        self.assertEqual(removed["removed"], ["R1"])
        self.assertNotIn("R1", self.strips())

        self.add_seq(name="R2", channel=2, start=1, count=4)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "arrange",
                    "scene_name": self.scene_name,
                    "op": "remove",
                    "strip_names": ["R2", "R2"],
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertIn("R2", self.strips())

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "arrange",
                    "scene_name": self.scene_name,
                    "op": "remove",
                    "strip_names": ["R2", "Missing"],
                }
            )
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertIn("R2", self.strips())

    # ------------------------------------------------------------------ VSE-02

    def test_vse02_scalar_keyframe_rollback(self):
        self.setup_scene()
        self.add_seq(name="A", channel=1, start=1, count=8)
        strip = self.strips()["A"]
        log = bmb._KeyInsertLog(self.scene())
        log.insert(strip, "blend_alpha", 1)
        self.assertIn("blend_alpha", bmb._vse_strip_keys(self.scene(), strip))
        log.rollback()
        self.assertNotIn("blend_alpha", bmb._vse_strip_keys(self.scene(), strip))

        # A pre-existing key must be restored, not deleted.
        self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade", "strip_name": "A", "fade_in_frames": 2}
        )
        before = bmb._vse_strip_keys(self.scene(), strip)["blend_alpha"][0]["keys"]
        log2 = bmb._KeyInsertLog(self.scene())
        log2.insert(strip, "blend_alpha", 3)
        strip.blend_alpha = 0.25
        log2.rollback()
        after = bmb._vse_strip_keys(self.scene(), strip)["blend_alpha"][0]["keys"]
        self.assertEqual(before, after)

    def test_vse02_failed_fade_does_not_leave_keys(self):
        self.setup_scene()
        self.call(
            {
                "action": "add_media",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "filepath": str(self.movie),
                        "name": "M",
                        "kind": "movie",
                        "channel": 1,
                        "timeline_start": 1,
                    }
                ],
            }
        )
        strip = self.strips()["M"]
        original_alpha = float(strip.blend_alpha)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "transition",
                    "scene_name": self.scene_name,
                    "kind": "fade",
                    "strip_name": "M",
                    "fade_in_frames": 2,
                    "fade_out_frames": 2,
                    "audio": True,
                    "video": True,
                }
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("blend_alpha", bmb._vse_strip_keys(self.scene(), strip))
        self.assertAlmostEqual(float(strip.blend_alpha), original_alpha, places=5)

    # ------------------------------------------------------------------ VSE-03

    def test_vse03_trim_channel_collision_is_conflict(self):
        self.setup_scene()
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=2, start=9, count=8)
        before = (int(self.strips()["A"].channel), int(self.strips()["A"].frame_final_start))
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "trim",
                    "scene_name": self.scene_name,
                    "strip_name": "A",
                    "channel": 2,
                    "timeline_start": 9,
                    "source_start_frame": 2,
                    "source_end_frame": 8,
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        after = (int(self.strips()["A"].channel), int(self.strips()["A"].frame_final_start))
        self.assertEqual(before, after)

    def test_vse03_add_media_uses_requested_channel_after_trim(self):
        self.setup_scene()
        self.add_seq(name="B", channel=2, start=5, count=8)
        result = self.add_seq(name="N", channel=2, start=1, count=8, source_start=2, source_end=6)
        item = result["items"][0]
        self.assertEqual(item["channel"], 2)
        self.assertEqual(item["frame_start"], 1)
        self.assertEqual(int(self.strips()["N"].channel), 2)

    def test_vse03_add_media_overlap_is_conflict(self):
        self.setup_scene()
        self.add_seq(name="B", channel=2, start=3, count=8)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.add_seq(name="N", channel=2, start=1, count=8)
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertNotIn("N", self.strips())

    def test_vse03_arrange_place_uses_requested_channel(self):
        self.setup_scene()
        self.add_seq(name="C", channel=4, start=1, count=8)
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_seq(name="B", channel=2, start=9, count=8)
        result = self.call(
            {
                "action": "arrange",
                "scene_name": self.scene_name,
                "op": "place",
                "order": ["C", "A", "B"],
                "gap_frames": 2,
                "channel": 4,
                "timeline_start": 1,
            }
        )
        placed = {item["name"]: item for item in result["items"]}
        self.assertEqual(placed["C"]["channel"], 4)
        self.assertEqual(placed["A"]["channel"], 4)
        self.assertEqual(placed["B"]["channel"], 4)
        self.assertEqual([placed[n]["frame_start"] for n in ("C", "A", "B")], [1, 11, 21])
        self.assertEqual({s.name: int(s.channel) for s in self.strips().values()}, {"C": 4, "A": 4, "B": 4})

    def test_vse03_audio_channel_collision_is_conflict(self):
        self.setup_scene()
        self.add_audio(name="BGM", channel=7, start=1, duration_frames=8)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.add_audio(name="SFX", channel=7, start=2, duration_frames=8)
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertNotIn("SFX", self.strips())

    # ------------------------------------------------------------------ VSE-04

    def test_vse04_subtitle_update_and_rollback(self):
        self.setup_scene()
        self.call(
            {
                "action": "subtitle",
                "scene_name": self.scene_name,
                "items": [
                    {"text": "원본", "name": "Sub", "channel": 6, "timeline_start": 1, "duration_frames": 8, "font": "default"}
                ],
            }
        )
        self.add_seq(name="D", channel=6, start=10, count=2)
        updated = self.call(
            {
                "action": "subtitle",
                "scene_name": self.scene_name,
                "items": [
                    {"text": "변경", "name": "Sub", "channel": 6, "timeline_start": 13, "duration_frames": 4, "font": "default"}
                ],
            }
        )["items"][0]
        self.assertEqual(updated["channel"], 6)
        self.assertEqual(updated["frame_start"], 13)
        self.assertEqual(updated["duration"], 4)
        self.assertEqual(updated["text"], "변경")

        # Overlapping the existing image strip must fail without changing the subtitle.
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "subtitle",
                    "scene_name": self.scene_name,
                    "items": [
                        {"text": "겹침", "name": "Sub", "channel": 6, "timeline_start": 11, "duration_frames": 4, "font": "default"}
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        strip = self.strips()["Sub"]
        self.assertEqual(int(strip.channel), 6)
        self.assertEqual(int(strip.frame_final_start), 13)
        self.assertEqual(int(strip.frame_final_duration), 4)
        self.assertEqual(str(strip.text), "변경")

    # ------------------------------------------------------------------ VSE-05 / 06

    def test_vse05_repeated_audio_render_and_stale_audio(self):
        self.setup_scene(frame_end=12)
        self.add_seq(name="A", channel=1, start=1, count=8)
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5)
        first = self.render("repeat", end=12)
        first_wav = Path(first["audio"]["path"])
        first_stat = (first_wav.stat().st_mtime_ns, first_wav.stat().st_size)
        left, _right, duration = wav_channels(first_wav)
        self.assertGreater(rms(left), 1000)
        self.assertAlmostEqual(duration, 1.0, delta=0.05)

        self.call(
            {"action": "arrange", "scene_name": self.scene_name, "op": "mute", "strip_name": "BGM"}
        )
        second = self.render("repeat", end=12)
        second_wav = Path(second["audio"]["path"])
        second_stat = (second_wav.stat().st_mtime_ns, second_wav.stat().st_size)
        self.assertNotEqual(first_stat, second_stat)
        left2, right2, _duration2 = wav_channels(second_wav)
        self.assertEqual(max(abs(v) for v in left2), 0)
        self.assertEqual(max(abs(v) for v in right2), 0)

        third = self.render("repeat2", end=12)
        self.assertTrue(Path(third["audio"]["path"]).exists())

    # ------------------------------------------------------------------ VSE-07

    def test_vse07_missing_media_render_is_refused(self):
        self.setup_scene(frame_end=4)
        self.add_seq(name="A", channel=1, start=1, count=4)
        (self.seq_dir / "frame_0003.png").unlink()
        out = self.tmp / "missing_render"
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.render("missing_render", start=1, end=4, audio=False)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertIn("missing", ctx.exception.details or {})
        self.assertFalse((out / "frames").exists() and any((out / "frames").glob("frame_*.png")))

    # ------------------------------------------------------------------ VSE-08

    def test_vse08_audio_only_render(self):
        self.setup_scene(frame_end=12)
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5)
        result = self.render("audio_only", end=12)
        self.assertEqual(result["frame_count"], 12)
        self.assertTrue(Path(result["audio"]["path"]).exists())
        mean = png_mean_rgb(Path(result["frames_dir"]) / "frame_0001.png")
        self.assertLess(max(mean), 2.0)

    # ------------------------------------------------------------------ VSE-09 / 10

    def test_vse09_trim_sound_source_range(self):
        self.setup_scene(frame_end=24)
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5)
        result = self.call(
            {
                "action": "trim",
                "scene_name": self.scene_name,
                "strip_name": "BGM",
                "source_start_frame": 6,
                "source_end_frame": 18,
            }
        )
        self.assertEqual(result["source"]["source_start"], 6)
        self.assertEqual(result["source"]["source_end"], 18)
        self.assertEqual(result["source"]["duration"], 12)
        self.assertEqual(int(self.strips()["BGM"].frame_final_duration), 12)
        self.assertEqual(int(self.strips()["BGM"].frame_final_start), 1)

    def test_vse10_trim_preserves_position_and_transform(self):
        self.setup_scene(frame_end=24)
        self.add_seq(name="C", channel=3, start=1, count=8)
        self.call(
            {
                "action": "trim",
                "scene_name": self.scene_name,
                "strip_name": "C",
                "scale_x": 1.0,
                "scale_y": 1.0,
            }
        )
        start_before = int(self.strips()["C"].frame_final_start)
        result = self.call(
            {
                "action": "trim",
                "scene_name": self.scene_name,
                "strip_name": "C",
                "source_start_frame": 2,
                "source_end_frame": 6,
            }
        )
        strip = self.strips()["C"]
        self.assertEqual(result["source"]["source_start"], 2)
        self.assertEqual(int(strip.frame_final_start), start_before)
        self.assertAlmostEqual(float(strip.transform.scale_x), 1.0, places=5)
        self.assertAlmostEqual(float(strip.transform.scale_y), 1.0, places=5)

        fitted = self.call(
            {
                "action": "trim",
                "scene_name": self.scene_name,
                "strip_name": "C",
                "source_start_frame": 1,
                "source_end_frame": 5,
                "fit": "FIT",
            }
        )
        self.assertTrue(fitted["fit"]["applied"])
        self.assertGreater(float(self.strips()["C"].transform.scale_x), 1.0)

    # ------------------------------------------------------------------ VSE-11

    def test_vse11_adopt_existing_preserves_settings(self):
        self.setup_scene(name="Adopt", fps=24, frame_end=48, resolution_x=320, resolution_y=180)
        self.scene_name = "Adopt"
        self.add_seq(name="A", channel=1, start=1, count=8)
        adopted = self.call(
            {"action": "setup", "scene_name": "Adopt", "adopt_existing": True}
        )
        self.assertFalse(adopted["created"])
        info = adopted["scene"]
        self.assertEqual(info["fps"], 24.0)
        self.assertEqual(info["resolution"], [320, 180])
        self.assertEqual(info["frame_start"], 1)
        self.assertEqual(info["frame_end"], 48)
        self.assertIn("A", self.strips("Adopt"))

        # An explicit value still wins over the adopted value.
        updated = self.call(
            {
                "action": "setup",
                "scene_name": "Adopt",
                "adopt_existing": True,
                "fps": 30,
                "frame_end": 60,
            }
        )
        self.assertEqual(updated["scene"]["fps"], 30.0)
        self.assertEqual(updated["scene"]["frame_end"], 60)

    # ------------------------------------------------------------------ VSE-12

    def test_vse12_setup_defaults_to_active_scene(self):
        active = bpy.context.scene.name
        result = self.call(
            {
                "action": "setup",
                "fps": 12,
                "resolution_x": 320,
                "resolution_y": 180,
                "frame_start": 1,
                "frame_end": 24,
                "reset": True,
            }
        )
        self.assertEqual(result["scene"]["name"], active)
        self.scene_name = active
        self.add_seq(name="NoScene", channel=1, start=1, count=4)
        timeline = self.call({"action": "timeline"})
        self.assertEqual(timeline["scene"]["name"], active)
        self.assertIn("NoScene", {s["name"] for s in timeline["strips"]})

    # ------------------------------------------------------------------ VSE-14

    def test_vse14_audio_update_by_name(self):
        self.setup_scene(frame_end=24)
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5)
        updated = self.call(
            {
                "action": "audio",
                "scene_name": self.scene_name,
                "items": [
                    {"filepath": str(self.wav), "name": "BGM", "channel": 7, "timeline_start": 1, "volume": 0.9, "pan": -0.5}
                ],
            }
        )["items"][0]
        self.assertEqual(updated["volume"], 0.9)
        self.assertEqual(updated["pan"], -0.5)
        self.assertAlmostEqual(float(self.strips()["BGM"].volume), 0.9, places=5)
        self.assertEqual(len(self.strips()), 1)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": self.scene_name,
                    "items": [
                        {"filepath": str(self.mono), "name": "BGM", "channel": 7, "timeline_start": 1, "volume": 0.9}
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertAlmostEqual(float(self.strips()["BGM"].volume), 0.9, places=5)

    # ------------------------------------------------------------------ VSE-15

    def test_vse15_movie_source_fps_reported(self):
        self.setup_scene(fps=12, frame_end=24)
        result = self.call(
            {
                "action": "add_media",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "filepath": str(self.movie),
                        "name": "M",
                        "kind": "movie",
                        "channel": 1,
                        "timeline_start": 1,
                    }
                ],
            }
        )["items"][0]
        self.assertEqual(result["source_fps"], 24.0)
        self.assertTrue(result["fps_mismatch"])
        self.assertEqual(result["duration"], 12)  # 1.0s at 12 fps
        timeline = self.call({"action": "timeline", "scene_name": self.scene_name})
        strip = next(s for s in timeline["strips"] if s["name"] == "M")
        self.assertEqual(strip["source_fps"], 24.0)
        self.assertTrue(strip["auto_playback_rate"])

    # ------------------------------------------------------------------ VSE-16

    def test_vse16_render_restores_compression(self):
        self.setup_scene(frame_end=4)
        self.add_seq(name="A", channel=1, start=1, count=4)
        self.scene().render.image_settings.compression = 50
        self.render("compression", start=1, end=2, audio=False)
        self.assertEqual(int(self.scene().render.image_settings.compression), 50)

    # ------------------------------------------------------------------ VSE-17

    def test_vse17_pan_applies_to_stereo(self):
        self.setup_scene(frame_end=12)
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5, pan=-1.0)
        result = self.render("pan", end=12)
        left, right, _duration = wav_channels(Path(result["audio"]["path"]))
        self.assertGreater(rms(left), 1000)
        self.assertLess(rms(right), 0.1 * rms(left))
        item = self.call({"action": "timeline", "scene_name": self.scene_name})["strips"]
        bgm = next(s for s in item if s["name"] == "BGM")
        self.assertEqual(bgm["pan"], -1.0)
        self.assertEqual(bgm["source_channels"], 2)
        self.assertTrue(bgm["pan_applied"])

    # ------------------------------------------------------------------ VSE-18

    def test_vse18_failed_foreign_scene_rolls_back_sequence_editor(self):
        foreign = bpy.data.scenes.new("ForeignFix")
        self.assertIsNone(foreign.sequence_editor)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "add_media",
                    "scene_name": "ForeignFix",
                    "allow_foreign_scene": True,
                    "items": [
                        {
                            "filepath": str(self.tmp / "nope.png"),
                            "name": "F",
                            "kind": "image_sequence",
                            "frame_count": 1,
                            "channel": 1,
                            "timeline_start": 1,
                        }
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertIsNone(foreign.sequence_editor)

    # ------------------------------------------------------------------ VSE-19

    def test_vse19_effective_fps_reported(self):
        self.setup_scene(fps=24, frame_end=24, fps_base=1.001)
        info = self.call({"action": "timeline", "scene_name": self.scene_name})["scene"]
        self.assertEqual(info["fps"], 24.0)
        self.assertAlmostEqual(info["fps_base"], 1.001, places=6)
        self.assertAlmostEqual(info["effective_fps"], 24.0 / 1.001, places=4)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseReviewFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
