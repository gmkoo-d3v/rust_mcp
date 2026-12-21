"""Regression tests for the independent review R-01..R-06 (HEAD fa410da).

These tests cover three regressions introduced by the F-01..F-09 follow-up plus
three older contract gaps. Each test below fails on fa410da and pins the fixed
contract:

- R-01: a batch `audio` update that scales volume and replaces fade keys must be
  fully undone when a later item fails (keys, metadata, timeline and the rendered
  WAV, including a save/reopen round trip).
- R-02: user-authored all-zero volume keys (silent automation) are preserved by a
  `volume` update and the response says the scale was not applied; a managed
  fade whose base was 0.0 is rebuilt at the new base instead of being flattened.
- R-03: a successful render replaces only the tool-owned `frame_*.png` files, so
  user files inside `output_dir/frames/` survive; failures keep every hash.
- R-04: mixdown/encode failures return the documented
  `outputs_written`/`previous_outputs_preserved` details.
- R-05: a legacy (metadata-less) fade is repositioned by `trim` like a managed one.
- R-06: 23.976 fps (fps_base=1.001) with audio keeps the final video frame.

Run inside Blender:

    blender.exe --background --factory-startup --python python/tests/test_vse_review_rollback_84.py
"""

import hashlib
import json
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
from test_vse_review_9findings import (  # noqa: E402
    png_mean_rgb,
    rms,
    wav_channels,
    wav_env,
    write_tone,
)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def snapshot(paths) -> dict:
    return {str(p): sha256(p) for p in paths if Path(p).is_file()}


def ffprobe_json(path: Path, *args) -> dict:
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", *args, str(path)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise AssertionError(f"ffprobe failed: {proc.stderr[-800:]}")
    return json.loads(proc.stdout or "{}")


class TestVseReviewRollback84(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_vse_rb84_"))
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.scene_name = "V"
        self.seq_dir = self.tmp / "seq"
        self.seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 13):
            image = bpy.data.images.new(f"rb84_fixture_{i}", 96, 54, alpha=False)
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

    def add_seq(self, name="A", channel=1, start=1, count=8, kind="image_sequence", **extra):
        item = {
            "filepath": str(self.seq_dir / "frame_0001.png"),
            "name": name,
            "kind": kind,
            "channel": channel,
            "timeline_start": start,
            "fit": "FIT",
        }
        if kind == "image_sequence":
            item["frame_count"] = count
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

    def audio_batch(self, items):
        return self.call({"action": "audio", "scene_name": self.scene_name, "items": items})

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
        """Exact f-curve state, including handles/interpolation, for rollback checks."""
        scene = self.scene()
        strip = self.strips()[strip_name]
        cb = bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(scene.animation_data)
        if cb is None:
            return []
        full = strip.path_from_id(prop)
        for fc in cb.fcurves:
            if fc.data_path == full and fc.array_index == 0:
                fc.update()
                # Auto handles are derived from the neighbours, so only authored
                # (FREE/ALIGNED/VECTOR) handle positions are part of the state.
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
        strip = self.strips()[strip_name]
        return json.loads(json.dumps(bmb._vse_managed_meta(strip)))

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

    # ------------------------------------------------------------------ R-01

    def test_r01_batch_failure_restores_scaled_fade_keys_meta_and_wav(self):
        self.setup_scene(frame_end=24)
        self.add_audio(channel=4, volume=0.5, duration_frames=24,
                       fade_in_frames=2, fade_out_frames=2)
        self.insert_user_key("BGM", "volume", 10, 0.25)
        self.make_free_handles("BGM", "volume", 10, (8.5, 0.1), (11.5, 0.4))
        keys_before = self.curve_keys("BGM")
        raw_before = self.raw_curve("BGM")
        meta_before = self.managed_meta("BGM")
        wav_before = self.render("r01_before", 1, 24)
        env_before = wav_env(Path(wav_before["audio"]["path"]), 24)
        # Snapshot the timeline after a render refreshed the animated RNA value.
        timeline_before = self.timeline_strip("BGM")

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.audio_batch(
                [
                    {"name": "BGM", "filepath": str(self.wav), "volume": 1.0, "fade_in_frames": 4},
                    {"name": "NEW", "filepath": str(self.wav), "channel": 4, "timeline_start": 2},
                ]
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")

        # f-curve (values, handles, interpolation), managed metadata and the
        # timeline view must all be back to their pre-call state.
        self.assertEqual(self.raw_curve("BGM"), raw_before)
        self.assertEqual(self.curve_keys("BGM"), keys_before)
        self.assertEqual(self.managed_meta("BGM"), meta_before)
        timeline_after = self.timeline_strip("BGM")
        for field in ("volume", "volume_base", "volume_keyed", "keyframes", "frame_start", "frame_end"):
            self.assertEqual(timeline_after[field], timeline_before[field], field)

        wav_after = self.render("r01_after", 1, 24)
        env_after = wav_env(Path(wav_after["audio"]["path"]), 24)
        self.assertEqual(env_after, env_before)

        # The stale metadata must not block a later fade update on frame 22.
        updated = self.call(
            {"action": "transition", "scene_name": self.scene_name, "kind": "fade",
             "strip_name": "BGM", "fade_in_frames": 4}
        )
        # The user key at frame 10 survives; the managed fade moves to 1/5/22/24.
        self.assertEqual([round(k[0]) for k in self.curve_keys("BGM")], [1, 5, 10, 22, 24])
        self.assertAlmostEqual(updated["result"]["audio"]["base"], 0.5, places=6)

    def test_r01_second_repro_restores_three_times_scale(self):
        self.setup_scene(frame_end=24)
        self.add_audio(channel=4, volume=0.4, duration_frames=24,
                       fade_in_frames=3, fade_out_frames=4)
        keys_before = self.curve_keys("BGM")
        wav_before = self.render("r01b_before", 1, 24)
        env_before = wav_env(Path(wav_before["audio"]["path"]), 24)

        with self.assertRaises(bmb.BridgeError) as ctx:
            self.audio_batch(
                [
                    {"name": "BGM", "filepath": str(self.wav), "volume": 1.2, "fade_in_frames": 6},
                    {"name": "NEW3", "filepath": str(self.wav), "channel": 4, "timeline_start": 3},
                ]
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self.curve_keys("BGM"), keys_before)
        wav_after = self.render("r01b_after", 1, 24)
        self.assertEqual(wav_env(Path(wav_after["audio"]["path"]), 24), env_before)

    def test_r01_rollback_does_not_leave_keys_created_by_the_failed_batch(self):
        # A pre-existing user key keeps the strip's Action alive across rollback,
        # so keys the failed batch created must be removed explicitly.
        self.setup_scene(frame_end=24)
        self.add_audio(channel=4, volume=0.5, duration_frames=24)
        self.insert_user_key("BGM", "volume", 10, 0.3)
        raw_before = self.raw_curve("BGM")
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.audio_batch(
                [
                    {"name": "BGM", "filepath": str(self.wav), "fade_in_frames": 4},
                    {"name": "BGM", "filepath": str(self.wav), "fade_in_frames": 6},
                    {"name": "NEW", "filepath": str(self.wav), "channel": 4, "timeline_start": 2},
                ]
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self.raw_curve("BGM"), raw_before)
        self.assertEqual([round(k[0]) for k in self.curve_keys("BGM")], [10])

    def test_r01_rollback_survives_save_and_reopen(self):
        self.setup_scene(frame_end=24)
        self.add_audio(channel=4, volume=0.5, duration_frames=24,
                       fade_in_frames=2, fade_out_frames=2)
        keys_before = self.curve_keys("BGM")
        meta_before = self.managed_meta("BGM")
        with self.assertRaises(bmb.BridgeError):
            self.audio_batch(
                [
                    {"name": "BGM", "filepath": str(self.wav), "volume": 1.0, "fade_in_frames": 4},
                    {"name": "NEW", "filepath": str(self.wav), "channel": 4, "timeline_start": 2},
                ]
            )
        blend = self.tmp / "rollback.blend"
        self.call({"action": "save", "scene_name": self.scene_name, "filepath": str(blend),
                   "make_relative": False})
        bpy.ops.wm.open_mainfile(filepath=str(blend))
        scene = bpy.data.scenes[self.scene_name]
        strip = scene.sequence_editor.strips["BGM"]
        reopened_keys = [
            [round(float(k.co[0]), 3), round(float(k.co[1]), 4)]
            for fc in bmb.anim_utils.animdata_get_channelbag_for_assigned_slot(
                scene.animation_data
            ).fcurves
            if fc.data_path == strip.path_from_id("volume")
            for k in fc.keyframe_points
        ]
        self.assertEqual(reopened_keys, keys_before)
        self.assertEqual(json.loads(json.dumps(bmb._vse_managed_meta(strip))), meta_before)
        # A normal update still works after the reopen.
        updated = self.add_audio(volume=1.0)["items"][0]
        self.assertAlmostEqual(updated["volume"], 1.0, places=6)
        self.assertEqual([round(k[0]) for k in self.curve_keys("BGM")], [1, 3, 22, 24])

    # ------------------------------------------------------------------ R-02

    def test_r02_all_zero_user_keys_are_preserved_and_reported(self):
        self.setup_scene(frame_end=12)
        self.add_audio(volume=0.8, duration_frames=24)
        self.insert_user_key("BGM", "volume", 2, 0.0)
        self.insert_user_key("BGM", "volume", 10, 0.0)
        keys_before = self.curve_keys("BGM")
        silent = self.render("r02_before", 1, 12)
        env_before = wav_env(Path(silent["audio"]["path"]), 12)
        self.assertEqual(max(env_before), 0.0)

        updated = self.add_audio(volume=0.9)["items"][0]
        self.assertEqual(self.curve_keys("BGM"), keys_before)
        scale = updated.get("volume_scale") or {}
        self.assertFalse(scale.get("applied"))
        self.assertEqual(scale.get("preserved_keys"), 2)
        self.assertAlmostEqual(updated["volume"], 0.9, places=6)
        self.assertTrue(updated["volume_keyed"])
        self.assertAlmostEqual(updated["effective_volume"], 0.0, places=6)
        self.assertAlmostEqual(self.timeline_strip("BGM")["volume_base"], 0.9, places=6)

        audible = self.render("r02_after", 1, 12)
        self.assertEqual(wav_env(Path(audible["audio"]["path"]), 12), env_before)

    def test_r02_managed_zero_base_fade_is_rebuilt_at_the_new_base(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.0, duration_frames=24, fade_in_frames=2, fade_out_frames=2)
        updated = self.add_audio(volume=0.9)["items"][0]
        keys = self.curve_keys("BGM")
        self.assertEqual([round(k[0]) for k in keys], [1, 3, 22, 24])
        self.assertAlmostEqual(keys[0][1], 0.0, places=4)
        self.assertAlmostEqual(keys[1][1], 0.9, places=4)
        self.assertAlmostEqual(keys[2][1], 0.9, places=4)
        self.assertAlmostEqual(keys[3][1], 0.0, places=4)
        self.assertTrue((updated.get("volume_scale") or {}).get("applied"))
        out = self.render("r02_managed", 1, 24)
        env = wav_env(Path(out["audio"]["path"]), 24)
        self.assertLess(env[0], env[2] * 0.6)
        self.assertGreater(env[11], 3000)
        self.assertLess(env[-1], env[11] * 0.6)

    # ------------------------------------------------------------------ R-03

    def test_r03_successful_render_keeps_user_files_inside_frames_dir(self):
        self.setup_scene(frame_end=12)
        self.add_seq(count=8)
        out = self.tmp / "reuse"
        first = self.render("reuse", 1, 8, audio=False)
        self.assertEqual(len(list((out / "frames").glob("frame_*.png"))), 8)
        user_inner = out / "frames" / "user_frame_note.txt"
        user_inner.write_text("keep inner", encoding="utf-8")
        user_top = out / "user_notes.txt"
        user_top.write_text("keep top", encoding="utf-8")
        inner_hash = sha256(user_inner)

        self.render("reuse", 1, 4, audio=False)
        self.assertTrue(user_inner.exists())
        self.assertEqual(sha256(user_inner), inner_hash)
        self.assertTrue(user_top.exists())
        # Only the tool-owned frames are replaced: stale frames from the longer
        # previous render are gone, the four new frames are present.
        self.assertEqual(
            sorted(p.name for p in (out / "frames").glob("frame_*.png")),
            [f"frame_{i:04d}.png" for i in range(1, 5)],
        )
        self.assertEqual(list(out.glob(".vse_old_frames_*")), [])
        self.assertEqual(list(out.glob(".vse_render_*")), [])

    def test_r03_failed_render_keeps_every_frames_hash(self):
        self.setup_scene(frame_end=8)
        media = self.tmp / "media"
        shutil.copytree(self.seq_dir, media)
        self.add_seq(count=8, filepath=str(media / "frame_0001.png"))
        self.add_audio(volume=0.5)
        out = self.tmp / "keep"
        first = self.render("keep", 1, 4, encode=True)
        user_inner = out / "frames" / "user_frame_note.txt"
        user_inner.write_text("keep inner", encoding="utf-8")
        before = snapshot(
            [first["mp4_path"], first["audio"]["path"], user_inner]
            + sorted((out / "frames").glob("frame_*.png"))
        )
        (media / "frame_0003.png").unlink()
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.render("keep", 1, 4, encode=True)
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        details = ctx.exception.details or {}
        self.assertFalse(details.get("outputs_written"))
        self.assertFalse(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertEqual(
            snapshot(
                [first["mp4_path"], first["audio"]["path"], user_inner]
                + sorted((out / "frames").glob("frame_*.png"))
            ),
            before,
        )

    # ------------------------------------------------------------------ R-04

    def test_r04_mixdown_and_encode_failures_report_preserved_outputs(self):
        self.setup_scene(frame_end=8)
        self.add_seq(count=8)
        bad = self.tmp / "audio" / "bad.wav"
        write_tone(bad, seconds=1.0)
        self.add_audio(volume=0.5, filepath=str(bad))
        out = self.tmp / "r04"
        first = self.render("r04", 1, 4, encode=True)
        before = snapshot([first["mp4_path"], first["audio"]["path"]]
                          + sorted((out / "frames").glob("frame_*.png")))
        # (a) mixdown failure: the strip's media exists but cannot be decoded.
        bad.write_bytes(b"not a wave file at all")
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.render("r04", 1, 4, encode=True)
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertFalse(details.get("outputs_written"))
        self.assertFalse(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertIn("audio_mix.wav", details.get("previous_outputs") or [])
        self.assertIn("left untouched", details.get("note", ""))
        self.assertEqual(
            snapshot([first["mp4_path"], first["audio"]["path"]]
                     + sorted((out / "frames").glob("frame_*.png"))),
            before,
        )
        # (b) explicit encoder failure: 17x17 is not divisible by 2 for yuv420p.
        write_tone(bad, seconds=1.0)
        with self.assertRaises(bmb.BridgeError) as ctx:
            self.call(
                {"action": "render", "scene_name": self.scene_name,
                 "output_dir": str(out), "frame_start": 1, "frame_end": 4,
                 "fps": 12, "encode": True, "audio": True,
                 "encoder": "libx264",
                 "resolution_x": 17, "resolution_y": 17}
            )
        details = ctx.exception.details or {}
        self.assertEqual(ctx.exception.code, "EXECUTION_ERROR")
        self.assertFalse(details.get("outputs_written"))
        self.assertFalse(details.get("outputs_from_this_call"))
        self.assertTrue(details.get("previous_outputs_preserved"))
        self.assertIn("returncode", details)
        self.assertIn("left untouched", details.get("note", ""))
        self.assertEqual(
            snapshot([first["mp4_path"], first["audio"]["path"]]
                     + sorted((out / "frames").glob("frame_*.png"))),
            before,
        )

    # ------------------------------------------------------------------ R-05

    def test_r05_legacy_fade_is_repositioned_by_trim(self):
        self.setup_scene(frame_end=24)
        self.add_audio(volume=0.4, duration_frames=24)
        for frame, value in ((1, 0.0), (4, 0.4), (21, 0.4), (24, 0.0)):
            self.insert_user_key("BGM", "volume", frame, value)
        self.assertEqual([round(k[0]) for k in self.curve_keys("BGM")], [1, 4, 21, 24])
        result = self.call(
            {"action": "trim", "scene_name": self.scene_name, "strip_name": "BGM",
             "duration_frames": 12}
        )
        self.assertEqual([round(k[0]) for k in self.curve_keys("BGM")], [1, 4, 9, 12])
        self.assertIsNotNone(result["fades"])
        self.assertEqual(result["fades"]["audio"]["fade_in_frames"], 3)
        self.assertEqual(result["fades"]["audio"]["fade_out_frames"], 3)
        out = self.render("r05", 1, 12)
        env = wav_env(Path(out["audio"]["path"]), 12)
        self.assertGreater(env[6], 3000)
        self.assertLess(env[-1], env[6] * 0.6)

    # ------------------------------------------------------------------ R-06

    def test_r06_23976_with_audio_keeps_the_final_video_frame(self):
        if not shutil.which("ffprobe"):
            self.skipTest("ffprobe is required for the frame count check")
        self.setup_scene(fps=24, frame_end=120)
        long_dir = self.tmp / "seq120"
        long_dir.mkdir(parents=True, exist_ok=True)
        image = bpy.data.images.new("rb84_long", 96, 54, alpha=False)
        image.generated_color = (0.1, 0.2, 0.8, 1.0)
        image.file_format = "PNG"
        for i in range(1, 121):
            image.filepath_raw = str(long_dir / f"frame_{i:04d}.png")
            image.save()
        bpy.data.images.remove(image)
        self.add_seq(name="A", channel=1, start=1, count=120,
                     filepath=str(long_dir / "frame_0001.png"))
        self.add_audio(name="EV", channel=2, start=1, duration_frames=120)
        out = self.render("r06", 1, 120, encode=True, audio=True, fps=24,
                          fps_base=1.001, resolution_x=320, resolution_y=180)
        self.assertEqual(out["frame_count"], 120)
        mp4 = Path(out["mp4_path"])
        probe = ffprobe_json(
            mp4, "-count_frames", "-select_streams", "v:0",
            "-show_entries", "stream=nb_read_frames,duration,r_frame_rate",
        )
        stream = (probe.get("streams") or [{}])[0]
        self.assertEqual(int(stream.get("nb_read_frames") or 0), 120)
        self.assertEqual(stream.get("r_frame_rate"), "24000/1001")
        audio = ffprobe_json(mp4, "-select_streams", "a:0",
                             "-show_entries", "stream=duration")
        audio_duration = float(((audio.get("streams") or [{}])[0]).get("duration") or 0.0)
        video_duration = float(stream.get("duration") or 0.0)
        self.assertAlmostEqual(video_duration, 120 * 1001 / 24000, places=3)
        self.assertAlmostEqual(audio_duration, video_duration, places=2)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestVseReviewRollback84)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
