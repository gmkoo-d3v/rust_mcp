"""Regression tests for the five remaining independent-review FAILs.

These tests pin the contracts verified by the X1/X3/X9/M12/NB checks:

- X1: a non-overlapping subtitle update succeeds and moves channel/position;
      an overlapping update is CONFLICT and restores channel/position/duration/text.
- X3: a source-trimmed add_media keeps the requested channel when the final
      range does not overlap; a true overlap is CONFLICT with no side effects.
- X9: a muted second render writes a new silent WAV and MP4, never reuses the
      previous audio_mix.wav.
- M12: a 24 fps movie keeps real-time duration on a 12 fps timeline.
- NB: timeline reports raw fps and fps_base plus effective_fps.

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_review_5fails.py
"""

import array
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.abspath(os.path.join(HERE, ".."))
for candidate in (PYTHON_DIR, HERE):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import blender_mcp_bridge as bmb  # noqa: E402
from test_vse_review_fixes import (  # noqa: E402
    make_movie,
    png_mean_rgb,
    rms,
    wav_channels,
    write_tone,
)


def ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise unittest.SkipTest("ffmpeg is required for the MP4 audio check")
    return exe


def bright_bottom(path: Path, threshold: float = 0.5) -> int:
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        pixels = list(image.pixels)
        width, height = image.size
    finally:
        bpy.data.images.remove(image)
    count = 0
    # Blender image pixels start at the bottom row; the subtitle sits in the
    # lower half of the picture, i.e. the first half of the pixel buffer.
    for y in range(0, height // 2):
        row = y * width * 4
        for x in range(width):
            i = row + x * 4
            if min(pixels[i], pixels[i + 1], pixels[i + 2]) > threshold:
                count += 1
    return count


def mp4_audio_rms(path: Path) -> tuple[float, float]:
    proc = subprocess.run(
        [
            ffmpeg(), "-v", "error", "-i", str(path), "-map", "0:a:0",
            "-f", "f32le", "-ac", "1", "-ar", "48000", "-",
        ],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise AssertionError(proc.stderr.decode("utf-8", "replace")[-1000:])
    samples = array.array("f")
    samples.frombytes(proc.stdout)
    if not samples:
        return 0.0, 0.0
    return (
        math.sqrt(sum(float(v) * v for v in samples) / len(samples)),
        max(abs(float(v)) for v in samples),
    )


class TestVseReview5Fails(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_5fails_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            image = bpy.data.images.new(f"fix5_{i}", 96, 54, alpha=False)
            image.generated_color = (i / 14.0, 0.25, 1.0 - i / 14.0, 1.0)
            image.filepath_raw = str(self.seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        self.wav = self.tmp / "audio" / "tone.wav"
        write_tone(self.wav, seconds=2.0)
        self.movie = self.tmp / "movie" / "clip24.mp4"
        make_movie(self.movie, fps="24", seconds=2.0)
        self.solid_red = self.tmp / "solid_red"
        self.solid_blue = self.tmp / "solid_blue"
        for directory, color in ((self.solid_red, (220, 30, 30)), (self.solid_blue, (30, 60, 220))):
            directory.mkdir(parents=True, exist_ok=True)
            for i in range(1, 9):
                image = bpy.data.images.new(f"{directory.name}_{i}", 96, 54, alpha=False)
                image.generated_color = (color[0] / 255.0, color[1] / 255.0, color[2] / 255.0, 1.0)
                image.filepath_raw = str(directory / f"frame_{i:04d}.png")
                image.file_format = "PNG"
                image.save()
                bpy.data.images.remove(image)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, params):
        return bmb.handle_vse_edit(None, params)

    def setup_scene(self, name="Five", fps=12, frame_end=24, **extra):
        params = {
            "action": "setup", "scene_name": name, "fps": fps,
            "resolution_x": 320, "resolution_y": 180, "frame_start": 1,
            "frame_end": frame_end, "reset": True,
        }
        params.update(extra)
        return self.call(params)

    def scene(self, name="Five"):
        return bpy.data.scenes[name]

    def strips(self, name="Five"):
        scene = bpy.data.scenes.get(name)
        se = scene.sequence_editor if scene is not None else None
        return {s.name: s for s in se.strips} if se is not None else {}

    def timeline(self, name="Five"):
        return self.call({"action": "timeline", "scene_name": name})

    def add_seq(self, name="A", channel=1, start=1, count=6, scene="Five", source_start=None, source_end=None, first_path=None, **extra):
        item = {
            "filepath": str(first_path or (self.seq_dir / "frame_0001.png")), "name": name,
            "kind": "image_sequence", "frame_count": count, "channel": channel,
            "timeline_start": start, "fit": "FIT",
        }
        if source_start is not None:
            item["source_start_frame"] = source_start
        if source_end is not None:
            item["source_end_frame"] = source_end
        item.update(extra)
        return self.call({"action": "add_media", "scene_name": scene, "items": [item]})

    def add_audio(self, name="BGM", channel=7, start=1, scene="Five", **extra):
        item = {"filepath": str(self.wav), "name": name, "channel": channel, "timeline_start": start}
        item.update(extra)
        return self.call({"action": "audio", "scene_name": scene, "items": [item]})

    def render(self, scene, out, start=1, end=12, fps=12, encode=False, audio=False, **extra):
        params = {
            "action": "render", "scene_name": scene, "output_dir": str(self.tmp / out),
            "frame_start": start, "frame_end": end, "fps": fps,
            "encode": encode, "audio": audio,
        }
        params.update(extra)
        return self.call(params)

    def add_subtitle(self, scene, text, start, duration, name="Sub"):
        return self.call({"action": "subtitle", "scene_name": scene, "items": [
            {"text": text, "name": name, "channel": 6, "timeline_start": start,
             "duration_frames": duration, "font": "default"}
        ]})

    # ------------------------------------------------------------------ X1

    def test_x1_subtitle_success_and_rollback(self):
        self.setup_scene("X1S", frame_end=20)
        self.add_subtitle("X1S", "원본", 1, 8)
        self.add_seq(name="D", channel=6, start=10, count=2, scene="X1S")
        success = self.call({"action": "subtitle", "scene_name": "X1S", "items": [
            {"text": "변경", "name": "Sub", "channel": 6, "timeline_start": 13,
             "duration_frames": 4, "font": "default"}
        ]})["items"][0]
        self.assertEqual(success["channel"], 6)
        self.assertEqual(success["frame_start"], 13)
        self.assertEqual(success["frame_end"], 16)
        self.assertEqual(success["duration"], 4)
        self.assertEqual(success["text"], "변경")
        rendered = self.render("X1S", "x1_success", 1, 20)
        pixels = {
            n: bright_bottom(Path(rendered["frames_dir"]) / f"frame_{n:04d}.png")
            for n in range(1, 21)
        }
        self.assertTrue(all(pixels[n] > 100 for n in range(13, 17)), pixels)
        self.assertTrue(all(pixels[n] == 0 for n in list(range(1, 9)) + [17, 18, 19, 20]), pixels)

        self.setup_scene("X1R", frame_end=20)
        self.add_subtitle("X1R", "원본", 1, 8)
        self.add_seq(name="D", channel=6, start=10, count=2, scene="X1R")
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call({"action": "subtitle", "scene_name": "X1R", "items": [
                {"text": "겹침", "name": "Sub", "channel": 6, "timeline_start": 11,
                 "duration_frames": 4, "font": "default"}
            ]})
        self.assertEqual(ctx.exception.code, "CONFLICT")
        strip = self.strips("X1R")["Sub"]
        self.assertEqual(int(strip.channel), 6)
        self.assertEqual(int(strip.frame_final_start), 1)
        self.assertEqual(int(strip.frame_final_duration), 8)
        self.assertEqual(str(strip.text), "원본")
        rendered = self.render("X1R", "x1_rollback", 1, 20)
        pixels = {
            n: bright_bottom(Path(rendered["frames_dir"]) / f"frame_{n:04d}.png")
            for n in range(1, 21)
        }
        self.assertTrue(all(pixels[n] > 100 for n in range(1, 9)), pixels)
        self.assertTrue(all(pixels[n] == 0 for n in range(11, 17)), pixels)

    # ------------------------------------------------------------------ X3

    def test_x3_trimmed_add_media_keeps_requested_channel(self):
        self.setup_scene("X3S", frame_end=24)
        self.add_seq(name="B", channel=2, start=5, count=8, scene="X3S",
                     first_path=self.solid_blue / "frame_0001.png")
        result = self.add_seq(
            name="N", channel=2, start=1, count=8, scene="X3S",
            source_start=2, source_end=6,
            first_path=self.solid_red / "frame_0001.png",
        )["items"][0]
        self.assertEqual(result["channel"], 2)
        self.assertEqual(result["frame_start"], 1)
        self.assertEqual(result["frame_end"], 4)
        strips = self.strips("X3S")
        self.assertEqual(int(strips["N"].channel), 2)
        self.assertEqual(int(strips["B"].channel), 2)
        self.assertEqual(int(strips["B"].frame_final_start), 5)
        self.assertEqual(sorted({int(s.channel) for s in strips.values()}), [2])
        rendered = self.render("X3S", "x3", 1, 6)
        frame4 = png_mean_rgb(Path(rendered["frames_dir"]) / "frame_0004.png")
        frame5 = png_mean_rgb(Path(rendered["frames_dir"]) / "frame_0005.png")
        self.assertGreater(frame4[0], 180)
        self.assertGreater(frame5[2], 150)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.add_seq(name="N2", channel=2, start=1, count=8, scene="X3S")
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertNotIn("N2", self.strips("X3S"))
        self.assertEqual(int(self.strips("X3S")["B"].channel), 2)
        self.assertEqual(int(self.strips("X3S")["B"].frame_final_start), 5)
        self.assertEqual(len(self.strips("X3S")), 2)

        # Raw Blender intent: extending the source offset on an overlapping
        # strip makes the VSE move it to another channel.
        raw_scene = bpy.data.scenes.new("X3RAW")
        raw_scene.render.fps = 12
        raw_scene.frame_start = 1
        raw_scene.frame_end = 24
        se = raw_scene.sequence_editor_create()
        blue = se.strips.new_image(name="B", filepath=str(self.seq_dir / "frame_0001.png"), channel=2, frame_start=5)
        for i in range(2, 9):
            blue.elements.append(f"frame_{i:04d}.png")
        n = se.strips.new_image(name="NRAW", filepath=str(self.seq_dir / "frame_0001.png"), channel=2, frame_start=1)
        for i in range(2, 9):
            n.elements.append(f"frame_{i:04d}.png")
        self.assertEqual(int(n.channel), 2)
        n.frame_offset_start = 2
        self.assertEqual(int(n.channel), 3)
        bpy.data.scenes.remove(raw_scene)

    # ------------------------------------------------------------------ X9

    def test_x9_muted_second_render_is_new_and_silent(self):
        self.setup_scene("X9", frame_end=12)
        self.add_seq(name="A", channel=1, start=1, count=8, scene="X9")
        self.add_audio(name="BGM", channel=7, start=1, volume=0.5, scene="X9")
        try:
            first = self.render("X9", "x9", 1, 12, encode=True, audio=True)
        except bmb.BridgeError as exc:
            if exc.code == "UNSUPPORTED":
                self.skipTest("no H.264 encoder is available")
            raise
        first_wav = Path(first["audio"]["path"])
        first_mp4 = Path(first["mp4_path"])
        first_stat = (first_wav.stat().st_mtime_ns, first_wav.stat().st_size)
        first_hash = first_wav.read_bytes()
        left, _right, _duration = wav_channels(first_wav)
        self.assertGreater(rms(left), 1000)
        first_mp4_rms, _first_mp4_peak = mp4_audio_rms(first_mp4)
        self.assertGreater(first_mp4_rms, 0.01)

        old_wav = self.tmp / "first_audio_mix.wav"
        old_mp4 = self.tmp / "first_vse_edit.mp4"
        shutil.copy2(first_wav, old_wav)
        shutil.copy2(first_mp4, old_mp4)

        self.call({"action": "arrange", "scene_name": "X9", "op": "mute", "strip_name": "BGM"})
        second = self.render("X9", "x9", 1, 12, encode=True, audio=True)
        second_wav = Path(second["audio"]["path"])
        second_mp4 = Path(second["mp4_path"])
        self.assertEqual(second["audio"]["mixed_strips"], [])
        self.assertNotEqual((second_wav.stat().st_mtime_ns, second_wav.stat().st_size), first_stat)
        self.assertNotEqual(second_wav.read_bytes(), first_hash)
        left2, right2, _duration2 = wav_channels(second_wav)
        self.assertEqual(max(abs(v) for v in left2), 0)
        self.assertEqual(max(abs(v) for v in right2), 0)
        second_mp4_rms, second_mp4_peak = mp4_audio_rms(second_mp4)
        self.assertEqual(second_mp4_rms, 0.0)
        self.assertEqual(second_mp4_peak, 0.0)
        old_left, _old_right, _old_duration = wav_channels(old_wav)
        self.assertGreater(rms(old_left), 1000)
        old_mp4_rms, _old_mp4_peak = mp4_audio_rms(old_mp4)
        self.assertGreater(old_mp4_rms, 0.01)

    # ------------------------------------------------------------------ M12

    def test_m12_movie_keeps_real_time_on_12fps_timeline(self):
        self.setup_scene("M12", fps=12, frame_end=24)
        result = self.call({"action": "add_media", "scene_name": "M12", "items": [
            {"filepath": str(self.movie), "name": "M", "kind": "movie",
             "channel": 1, "timeline_start": 1}
        ]})["items"][0]
        self.assertEqual(result["duration"], 24)
        self.assertEqual(result["frame_end"], 24)
        self.assertEqual(result["source"]["duration"], 48)
        self.assertEqual(result["source"]["timeline_duration"], 24)
        self.assertEqual(result["source"]["rate"], 2.0)
        self.assertEqual(result["source_fps"], 24.0)
        self.assertTrue(result["fps_mismatch"])
        self.assertTrue(result["auto_playback_rate"])
        strip = self.strips("M12")["M"]
        self.assertEqual(int(strip.frame_final_start), 1)
        self.assertEqual(int(strip.frame_final_end), 25)
        self.assertEqual(int(strip.frame_final_duration), 24)
        self.assertEqual(int(strip.get("_vse_source_fps", 0)), 24)
        rendered = self.render("M12", "m12", 1, 24, fps=12)
        self.assertEqual(rendered["frame_count"], 24)
        self.assertEqual(rendered["fps"], 12.0)
        # The old 1..48 render range still works but has 24 frames of black tail.
        old_range = self.render("M12", "m12_old_range", 1, 48, fps=12)
        self.assertEqual(old_range["frame_count"], 48)

    # ------------------------------------------------------------------ NB

    def test_nb_reports_fps_and_effective_fps(self):
        self.setup_scene("NB", fps=24, frame_end=24, fps_base=1.001)
        self.add_seq(name="A", channel=1, start=1, count=8, scene="NB")
        info = self.timeline("NB")["scene"]
        self.assertEqual(info["fps"], 24.0)
        self.assertAlmostEqual(info["fps_base"], 1.001, places=6)
        self.assertAlmostEqual(info["effective_fps"], 24.0 / 1.001, places=4)
        rendered = self.render("NB", "nb", 1, 24, fps=24, fps_base=1.001)
        self.assertAlmostEqual(rendered["fps"], 24.0 / 1.001, places=4)
        self.assertAlmostEqual(rendered["fps_base"], 1.001, places=6)
        self.assertEqual(rendered["frame_count"], 24)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseReview5Fails)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
