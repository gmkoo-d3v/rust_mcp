import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bpy

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.abspath(os.path.join(HERE, ".."))
for candidate in (PYTHON_DIR, HERE):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import blender_mcp_bridge as bmb  # noqa: E402
from test_vse_review_9findings import wav_env, write_tone  # noqa: E402


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(paths) -> dict:
    return {str(p): sha256(p) for p in paths if Path(p).is_file()}


class TestVseReviewFixes86(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_f86_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "V"
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            image = bpy.data.images.new(f"f86_fixture_{i}", 96, 54, alpha=False)
            image.generated_color = (220 / 255.0, 30 / 255.0, 30 / 255.0, 1.0)
            image.filepath_raw = str(self.seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        self.wav = self.tmp / "audio" / "tone.wav"
        write_tone(self.wav, seconds=5.1)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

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

    def add_seq(self, name="A", channel=1, start=1, count=8, **extra):
        item = {
            "filepath": str(self.seq_dir / "frame_0001.png"),
            "name": name,
            "kind": "image_sequence",
            "frame_count": count,
            "channel": channel,
            "timeline_start": start,
            "fit": "FIT",
        }
        item.update(extra)
        return self.call({"action": "add_media", "scene_name": self.scene_name, "items": [item]})

    def add_audio(self, name="BGM", channel=7, start=1, **extra):
        item = {
            "filepath": str(self.wav),
            "name": name,
            "channel": channel,
            "timeline_start": start,
        }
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

    def timeline_strip(self, name):
        info = self.call({"action": "timeline", "scene_name": self.scene_name})
        return next(s for s in info["strips"] if s["name"] == name)

    def curve_keys(self, strip_name, prop="volume"):
        info = self.timeline_strip(strip_name)
        curves = (info.get("keyframes") or {}).get(prop) or []
        if not curves:
            return []
        return [[round(float(k[0]), 3), round(float(k[1]), 4)] for k in curves[0]["keys"]]

    def raw_curve(self, strip_name, prop="volume"):
        scene = self.scene()
        strip = self.strips()[strip_name]
        cb = bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(scene.animation_data)
        if cb is None:
            return []
        full = strip.path_from_id(prop)
        for fc in cb.fcurves:
            if fc.data_path == full and fc.array_index == 0:
                fc.update()
                return [
                    {
                        "frame": round(float(k.co[0]), 4),
                        "value": round(float(k.co[1]), 6),
                        "hl": (
                            [round(float(v), 6) for v in k.handle_left]
                            if k.handle_left_type not in ("AUTO", "AUTO_CLAMPED")
                            else None
                        ),
                        "hr": (
                            [round(float(v), 6) for v in k.handle_right]
                            if k.handle_right_type not in ("AUTO", "AUTO_CLAMPED")
                            else None
                        ),
                        "hlt": k.handle_left_type,
                        "hrt": k.handle_right_type,
                        "interp": k.interpolation,
                    }
                    for k in fc.keyframe_points
                ]
        return []

    def managed_meta(self, strip_name):
        return json.loads(json.dumps(bmb._vse_managed_meta(self.strips()[strip_name])))

    def make_free_handles(self, strip_name, prop, frame, left, right):
        scene = self.scene()
        strip = self.strips()[strip_name]
        cb = bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(scene.animation_data)
        fc = next(
            f for f in cb.fcurves
            if f.data_path == strip.path_from_id(prop) and f.array_index == 0
        )
        kp = next(k for k in fc.keyframe_points if round(float(k.co[0])) == frame)
        kp.handle_left_type = "FREE"
        kp.handle_right_type = "FREE"
        kp.interpolation = "BEZIER"
        kp.handle_left = left
        kp.handle_right = right
        fc.update()

    def insert_user_key(self, strip_name, prop, frame, value):
        strip = self.strips()[strip_name]
        scene = self.scene()
        previous = scene.frame_current
        scene.frame_set(frame)
        setattr(strip, prop, value)
        strip.keyframe_insert(data_path=prop, frame=frame)
        scene.frame_set(previous)

    def make_commit_fixtures(self, tag):
        out = self.tmp / tag / "out"
        temp = self.tmp / tag / "temp"
        (out / "frames").mkdir(parents=True, exist_ok=True)
        (temp / "frames").mkdir(parents=True, exist_ok=True)
        for i in range(1, 4):
            (out / "frames" / f"frame_{i:04d}.png").write_bytes(f"old-{i}".encode())
            (temp / "frames" / f"frame_{i:04d}.png").write_bytes(f"new-{i}".encode())
        (out / "audio_mix.wav").write_bytes(b"old-wav")
        (out / "vse_edit.mp4").write_bytes(b"old-mp4")
        (temp / "audio_mix.wav").write_bytes(b"new-wav")
        (temp / "vse_edit.mp4").write_bytes(b"new-mp4")
        return out, temp

    def test_f85_01_failed_frame_publish_restores_previous_frames(self):
        out, temp = self.make_commit_fixtures("f8501")
        before = snapshot(
            sorted((out / "frames").glob("frame_*.png"))
            + [out / "audio_mix.wav", out / "vse_edit.mp4"]
        )
        real_replace = os.replace

        def fail_second_frame(src, dst):
            if Path(src).parent == temp / "frames" and Path(src).name == "frame_0002.png":
                raise PermissionError("injected publish failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=fail_second_frame):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, True, True)
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        details = ctx.exception.details or {}
        self.assertEqual(details.get("stage"), "commit")
        self.assertEqual(details.get("failed_stage"), "frames")
        self.assertFalse(details.get("outputs_written"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertEqual(
            snapshot(
                sorted((out / "frames").glob("frame_*.png"))
                + [out / "audio_mix.wav", out / "vse_edit.mp4"]
            ),
            before,
        )
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_f85_04_failed_mp4_publish_restores_frames_and_wav(self):
        out, temp = self.make_commit_fixtures("f8504")
        before = snapshot(
            sorted((out / "frames").glob("frame_*.png"))
            + [out / "audio_mix.wav", out / "vse_edit.mp4"]
        )
        real_replace = os.replace

        def fail_mp4(src, dst):
            if Path(src).parent == temp and Path(dst) == out / "vse_edit.mp4":
                raise PermissionError("injected mp4 publish failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=fail_mp4):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, True, True)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertEqual(details.get("stage"), "commit")
        self.assertEqual(details.get("failed_stage"), "encode")
        self.assertFalse(details.get("outputs_written"))
        self.assertFalse(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertEqual(
            snapshot(
                sorted((out / "frames").glob("frame_*.png"))
                + [out / "audio_mix.wav", out / "vse_edit.mp4"]
            ),
            before,
        )
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_f85_02_rollback_restores_user_edited_managed_key_handles(self):
        self.setup_scene(frame_end=24)
        self.add_audio(channel=4, volume=0.5, duration_frames=24,
                       fade_in_frames=2, fade_out_frames=2)
        self.make_free_handles("BGM", "volume", 3, (2.0, 0.3), (4.0, 0.9))
        raw_before = self.raw_curve("BGM")
        meta_before = self.managed_meta("BGM")
        wav_before = self.render("f8502_before", 1, 24)
        env_before = wav_env(Path(wav_before["audio"]["path"]), 24)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "audio",
                    "scene_name": self.scene_name,
                    "items": [
                        {"name": "BGM", "filepath": str(self.wav), "fade_in_frames": 2},
                        {"name": "BGM", "filepath": str(self.wav), "volume": 0.8},
                        {"name": "NEW", "filepath": str(self.wav), "channel": 4,
                         "timeline_start": 1},
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self.raw_curve("BGM"), raw_before)
        self.assertEqual(self.managed_meta("BGM"), meta_before)
        wav_after = self.render("f8502_after", 1, 24)
        self.assertEqual(wav_env(Path(wav_after["audio"]["path"]), 24), env_before)

    def test_f85_03_legacy_fade_trim_with_timeline_start(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.35, duration_frames=24)
        for frame, value in ((1, 0.0), (4, 0.35), (20, 0.35), (24, 0.0)):
            self.insert_user_key("BGM", "volume", frame, value)
        self.assertIsNone((self.managed_meta("BGM").get("volume") or {}).get("keys"))
        result = self.call(
            {
                "action": "trim",
                "scene_name": self.scene_name,
                "strip_name": "BGM",
                "duration_frames": 14,
                "timeline_start": 6,
            }
        )
        keys = self.curve_keys("BGM")
        self.assertEqual([round(k[0]) for k in keys], [6, 9, 15, 19])
        self.assertAlmostEqual(keys[0][1], 0.0, places=4)
        self.assertAlmostEqual(keys[1][1], 0.35, places=4)
        self.assertAlmostEqual(keys[2][1], 0.35, places=4)
        self.assertAlmostEqual(keys[3][1], 0.0, places=4)
        self.assertIsNotNone(result["fades"])
        self.assertEqual(result["fades"]["audio"]["fade_in_frames"], 3)
        self.assertEqual(result["fades"]["audio"]["fade_out_frames"], 4)
        self.assertTrue((self.managed_meta("BGM").get("volume") or {}).get("keys"))
        out = self.render("f8503", 6, 19)
        env = wav_env(Path(out["audio"]["path"]), 14)
        self.assertGreater(max(env), 2000)
        self.assertLess(env[0], max(env) * 0.6)
        self.assertLess(env[-1], max(env) * 0.6)

    def test_publish_fresh_failure_reports_no_previous_outputs_and_no_frames_dir(self):
        out = self.tmp / "fresh_fail" / "out"
        temp = self.tmp / "fresh_fail" / "temp"
        out.mkdir(parents=True)
        (temp / "frames").mkdir(parents=True)
        for i in range(1, 4):
            (temp / "frames" / f"frame_{i:04d}.png").write_bytes(f"new-{i}".encode())
        real_replace = os.replace

        def fail_second_frame(src, dst):
            if Path(src).parent == temp / "frames" and Path(src).name == "frame_0002.png":
                raise PermissionError("injected publish failure")
            return real_replace(src, dst)

        with mock.patch("os.replace", side_effect=fail_second_frame):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, False, False)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertEqual(details.get("previous_outputs"), [])
        self.assertFalse(details.get("previous_outputs_preserved"))
        self.assertFalse((out / "frames").exists())
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_publish_cleanup_failure_reports_leftover_output(self):
        out = self.tmp / "cleanup_fail" / "out"
        temp = self.tmp / "cleanup_fail" / "temp"
        (out / "frames").mkdir(parents=True)
        (temp / "frames").mkdir(parents=True)
        for i in (1, 2):
            (out / "frames" / f"frame_{i:04d}.png").write_bytes(f"old-{i}".encode())
        for i in (1, 2, 3):
            (temp / "frames" / f"frame_{i:04d}.png").write_bytes(f"new-{i}".encode())
        (temp / "audio_mix.wav").write_bytes(b"new-wav")
        real_replace = os.replace
        real_unlink = Path.unlink
        leftover = out / "frames" / "frame_0003.png"

        def fail_audio(src, dst):
            if Path(src).parent == temp and Path(dst) == out / "audio_mix.wav":
                raise PermissionError("injected audio publish failure")
            return real_replace(src, dst)

        def fail_unlink(self_path, *args, **kwargs):
            if self_path == leftover:
                raise PermissionError("injected cleanup failure")
            return real_unlink(self_path, *args, **kwargs)

        with mock.patch("os.replace", side_effect=fail_audio), mock.patch(
            "pathlib.Path.unlink", autospec=True, side_effect=fail_unlink
        ):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb._vse_commit_render_outputs(out, temp, True, False)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertTrue(leftover.exists())
        self.assertEqual(leftover.read_bytes(), b"new-3")
        self.assertTrue(details.get("outputs_written"))
        self.assertTrue(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertIn(str(leftover), details.get("leftover_outputs") or [])
        self.assertEqual((out / "frames" / "frame_0001.png").read_bytes(), b"old-1")
        self.assertEqual((out / "frames" / "frame_0002.png").read_bytes(), b"old-2")
        self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_publish_non_file_reserved_paths_conflict_and_preserve(self):
        cases = (
            ("frames/frame_0001.png", ("frames", "frame_0001.png"), "frames"),
            ("audio_mix.wav", ("audio_mix.wav",), "wav"),
            ("vse_edit.mp4", ("vse_edit.mp4",), "mp4"),
        )
        for label, parts, kind in cases:
            with self.subTest(label=label):
                root = self.tmp / f"reserved_{kind}"
                out = root / "out"
                temp = root / "temp"
                (temp / "frames").mkdir(parents=True)
                (temp / "frames" / "frame_0001.png").write_bytes(b"new-frame")
                if kind == "wav":
                    (temp / "audio_mix.wav").write_bytes(b"new-wav")
                if kind == "mp4":
                    (temp / "vse_edit.mp4").write_bytes(b"new-mp4")
                reserved = out.joinpath(*parts)
                reserved.mkdir(parents=True)
                keep = reserved / "keep.txt"
                keep.write_text(f"keep-{kind}", encoding="utf-8")
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb._vse_commit_render_outputs(out, temp, kind == "wav", kind == "mp4")
                self.assertEqual(ctx.exception.code, "CONFLICT")
                self.assertTrue(reserved.is_dir())
                self.assertEqual(keep.read_text(encoding="utf-8"), f"keep-{kind}")
                self.assertEqual(list(out.glob(".vse_old_outputs_*")), [])

    def test_f85_05_output_dir_file_is_clean_conflict(self):
        self.setup_scene(frame_end=8)
        self.add_seq(count=4)
        blocker = self.tmp / "not_a_dir.txt"
        blocker.write_text("keep me", encoding="utf-8")
        before = sha256(blocker)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {
                    "action": "render",
                    "scene_name": self.scene_name,
                    "output_dir": str(blocker),
                    "frame_start": 1,
                    "frame_end": 4,
                    "fps": 12,
                    "encode": False,
                    "audio": False,
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        details = ctx.exception.details or {}
        self.assertFalse(details.get("outputs_written"))
        self.assertTrue(blocker.is_file())
        self.assertEqual(sha256(blocker), before)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseReviewFixes86)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
