"""Regression tests for VSE real-time playback of movie strips.

The public `vse_edit add_media` action must preserve the real-time duration of a
movie whose frame rate differs from the scene frame rate.  Blender's raw
`Strips.new_movie()` maps one source frame to one timeline frame, so a 24 fps
1-second clip becomes 2 seconds on a 12 fps timeline and its audio stays at
1 second.  These tests pin the expected real-time mapping.

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_avsync.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise unittest.SkipTest("ffmpeg is required to generate movie fixtures")
    return exe


def make_movie(path: Path, fps: str, seconds: float, width: int = 64, height: int = 36) -> None:
    subprocess.run(
        [
            ffmpeg(), "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:r={fps}:d={seconds}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", fps, "-fps_mode", "cfr",
            "-movflags", "+faststart", str(path),
        ],
        check=True,
    )


class TestVseAvSync(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_avsync_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "VSE_AVSync"
        self.movie_24 = self.tmp / "movie_24fps_1s.mp4"
        make_movie(self.movie_24, "24", 1.0)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, params):
        return bmb.handle_vse_edit(None, params)

    def setup_scene(self, fps, frame_end=120):
        return self.call(
            {
                "action": "setup",
                "scene_name": self.scene_name,
                "fps": fps,
                "resolution_x": 320,
                "resolution_y": 180,
                "frame_start": 1,
                "frame_end": frame_end,
                "reset": True,
            }
        )

    def add_movie(self, **extra):
        item = {
            "filepath": str(self.movie_24),
            "name": "Ref",
            "channel": 1,
            "timeline_start": 1,
        }
        item.update(extra)
        return self.call(
            {"action": "add_media", "scene_name": self.scene_name, "items": [item]}
        )["items"][0]

    def strip(self):
        return bpy.data.scenes[self.scene_name].sequence_editor.strips["Ref"]

    def test_12fps_timeline_keeps_one_second_movie_at_one_second(self):
        self.setup_scene(12)
        item = self.add_movie()
        # 24 source frames at 24 fps = 1.0 s = 12 timeline frames at 12 fps.
        self.assertEqual(item["source"]["source_total"], 24)
        self.assertEqual(item["source"]["duration"], 24)
        self.assertEqual(item["duration"], 12)
        self.assertEqual(item["frame_start"], 1)
        self.assertEqual(item["frame_end"], 12)
        self.assertEqual(int(self.strip().duration), 12)
        self.assertAlmostEqual(float(self.strip().fps), 24.0, places=3)

    def test_12fps_source_trim_stays_in_source_frames(self):
        self.setup_scene(12)
        item = self.add_movie(source_start_frame=6, source_end_frame=18)
        # 12 source frames = 0.5 s = 6 timeline frames at 12 fps.
        self.assertEqual(item["source"]["source_total"], 24)
        self.assertEqual(item["source"]["source_start"], 6)
        self.assertEqual(item["source"]["source_end"], 18)
        self.assertEqual(item["source"]["duration"], 12)
        self.assertEqual(item["duration"], 6)
        self.assertEqual(item["frame_start"], 1)
        self.assertEqual(item["frame_end"], 6)
        strip = self.strip()
        self.assertEqual(int(strip.frame_offset_start), 3)
        self.assertEqual(int(strip.frame_offset_end), 3)
        self.assertEqual(int(strip.frame_final_duration), 6)

    def test_30fps_timeline_keeps_one_second_movie_at_one_second(self):
        self.setup_scene(30)
        item = self.add_movie()
        # 24 source frames at 24 fps = 1.0 s = 30 timeline frames at 30 fps.
        self.assertEqual(item["source"]["source_total"], 24)
        self.assertEqual(item["source"]["duration"], 24)
        self.assertEqual(item["duration"], 30)
        self.assertEqual(item["frame_end"], 30)

    def test_24fps_timeline_is_unchanged(self):
        self.setup_scene(24)
        item = self.add_movie()
        self.assertEqual(item["source"]["source_total"], 24)
        self.assertEqual(item["source"]["duration"], 24)
        self.assertEqual(item["duration"], 24)
        self.assertEqual(item["frame_end"], 24)

    def test_23_976_source_on_24fps_timeline_keeps_real_time(self):
        movie = self.tmp / "movie_23976_1s.mp4"
        make_movie(movie, "24000/1001", 1.0)
        self.setup_scene(24)
        item = self.call(
            {
                "action": "add_media",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "filepath": str(movie),
                        "name": "Ref",
                        "channel": 1,
                        "timeline_start": 1,
                    }
                ],
            }
        )["items"][0]
        # 23.976 fps is 0.1% slower than 24 fps, so 24 source frames are still
        # one second: 24 timeline frames, not a 1.001x speed change.
        self.assertIn(item["duration"], (23, 24))
        self.assertAlmostEqual(item["source"]["source_total"], 24, delta=1)
        self.assertAlmostEqual(item["source"]["duration"], 24, delta=1)

    def test_fps_base_23976_timeline_and_render(self):
        movie = self.tmp / "movie_23976_1s.mp4"
        make_movie(movie, "24000/1001", 1.0)
        setup = self.call(
            {
                "action": "setup",
                "scene_name": self.scene_name,
                "fps": 24,
                "fps_base": 1.001,
                "resolution_x": 320,
                "resolution_y": 180,
                "frame_start": 1,
                "frame_end": 24,
                "reset": True,
            }
        )
        self.assertAlmostEqual(setup["scene"]["effective_fps"], 23.976023976, places=5)
        item = self.call(
            {
                "action": "add_media",
                "scene_name": self.scene_name,
                "items": [
                    {
                        "filepath": str(movie),
                        "name": "Ref",
                        "channel": 1,
                        "timeline_start": 1,
                    }
                ],
            }
        )["items"][0]
        self.assertAlmostEqual(item["duration"], 24, delta=1)
        self.assertAlmostEqual(item["source"]["duration"], 24, delta=1)
        render = self.call(
            {
                "action": "render",
                "scene_name": self.scene_name,
                "output_dir": str(self.tmp / "render_fps_base"),
                "frame_start": 1,
                "frame_end": 2,
                "fps": 24,
                "fps_base": 1.001,
                "encode": False,
                "audio": False,
            }
        )
        self.assertAlmostEqual(render["fps"], 23.976023976, places=5)
        self.assertEqual(render["frame_count"], 2)


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]], verbosity=2)
