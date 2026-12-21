"""Perceptual and media quantitative regression tests with real headless Blender renders.

Covers: render pass pixel variance/hash/MAE invariants and effective-resolution floor, F3 bump-only
BOX fallback perceptual proof, OpenPose joint bounds + rasterized PNG, and VSE render/audio
mixdown verified with ffprobe and WAV RMS.

Run: blender.exe --background --factory-startup --python python/tests/test_perceptual_media_regression.py
"""
import hashlib
import json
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

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.abspath(os.path.join(HERE, ".."))
for candidate in (PYTHON_DIR, HERE):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import blender_mcp_bridge as bmb  # noqa: E402
from test_differential_rust_python import RustMcpClient, rust_call  # noqa: E402


def png_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def png_dims(path: Path) -> tuple[int, int, int, int]:
    data = path.read_bytes()[:32]
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError(f"not a PNG: {path}")
    w, h = struct.unpack(">II", data[16:24])
    return w, h, data[24], data[25]


def load_gray(path: Path) -> tuple[int, int, list[float]]:
    img = bpy.data.images.load(str(path), check_existing=False)
    try:
        w, h = int(img.size[0]), int(img.size[1])
        pixels = list(img.pixels)
    finally:
        bpy.data.images.remove(img)
    gray = []
    for i in range(w * h):
        r, g, b = pixels[i * 4], pixels[i * 4 + 1], pixels[i * 4 + 2]
        gray.append((0.299 * r + 0.587 * g + 0.114 * b) * 255.0)
    return w, h, gray


def mean(values) -> float:
    return sum(values) / float(len(values))


def stdev(values) -> float:
    if not values:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / float(len(values)))


def mae(a, b) -> float:
    return sum(abs(x - y) for x, y in zip(a, b)) / float(len(a))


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


def wav_rms(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        frames = wf.readframes(wf.getnframes())
    if not frames:
        return 0.0
    samples = struct.unpack("<" + "h" * (len(frames) // 2), frames)
    return math.sqrt(sum(float(v) * v for v in samples) / float(len(samples)))


class PerceptualBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_perceptual_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def setup_character_scene(self):
        sc = bpy.context.scene
        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "Hero", "pose_preset": "standing"})
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "PerfCam", "location": [3.5, -4.5, 2.2]})
        bmb.handle_camera_timeline(None, {"action": "aim_camera", "camera_name": "PerfCam", "target": [0.0, 0.0, 0.9]})
        bmb.handle_object_create(
            None,
            {
                "kind": "LIGHT",
                "name": "KeySun",
                "light_type": "SUN",
                "energy": 4.0,
                "rotation_deg": [45.0, 0.0, 30.0],
            },
        )
        sc.camera = bpy.data.objects["PerfCam"]
        sc.render.engine = "BLENDER_EEVEE"
        sc.render.resolution_x = 160
        sc.render.resolution_y = 90
        sc.render.resolution_percentage = 100
        sc.eevee.taa_render_samples = 1
        sc.frame_set(1)
        bpy.context.view_layer.update()


class TestRenderPassPerceptualInvariants(PerceptualBase):
    def test_all_passes_have_pixel_variance_distinct_hashes_and_dimensions(self):
        self.setup_character_scene()
        out = self.tmp / "passes"
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "PerfCam",
                "passes": ["beauty", "depth", "normal", "lineart", "clay", "silhouette_mask"],
                "engine": "BLENDER_EEVEE",
                "samples": 1,
                "frame": 1,
                "output_dir": str(out),
                "return_image": False,
            },
        )
        files = res["files"]
        mask_map = files["silhouette_mask"]
        self.assertIsInstance(mask_map, dict)
        self.assertTrue(mask_map, f"no silhouette mask group produced: {res}")
        paths = {
            "beauty": Path(files["beauty"]),
            "depth": Path(files["depth"]),
            "normal": Path(files["normal"]),
            "lineart": Path(files["lineart"]),
            "clay": Path(files["clay"]),
            "silhouette_mask": Path(next(iter(mask_map.values()))),
        }
        hashes = {}
        grays = {}
        for name, path in paths.items():
            self.assertTrue(path.is_file(), f"missing {name}: {path}")
            w, h, _depth, _ctype = png_dims(path)
            self.assertEqual((w, h), (160, 90), f"{name} dimensions")
            gw, gh, gray = load_gray(path)
            self.assertEqual((gw, gh), (160, 90), f"{name} decoded size")
            spread = max(gray) - min(gray)
            sd = stdev(gray)
            self.assertGreater(spread, 5.0, f"{name} is blank/solid: spread={spread}")
            self.assertGreater(sd, 0.5, f"{name} has near-zero pixel variance: stdev={sd}")
            hashes[name] = png_sha256(path)
            grays[name] = gray
        self.assertEqual(len(set(hashes.values())), len(paths), f"duplicate pass hashes: {hashes}")
        names = list(paths)
        for i in range(len(names)):
            for j in range(i + 1, len(names)):
                diff = mae(grays[names[i]], grays[names[j]])
                self.assertGreater(
                    diff,
                    0.05,
                    f"{names[i]} vs {names[j]} MAE too small: {diff}",
                )

    def test_effective_resolution_floor_matches_png_dimensions(self):
        self.setup_character_scene()
        sc = bpy.context.scene
        sc.render.resolution_percentage = 33
        out = self.tmp / "pct33"
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "PerfCam",
                "passes": ["beauty"],
                "engine": "BLENDER_WORKBENCH",
                "frame": 1,
                "output_dir": str(out),
                "return_image": False,
            },
        )
        path = Path(res["files"]["beauty"])
        w, h, _depth, _ctype = png_dims(path)
        expected = ((160 * 33) // 100, (90 * 33) // 100)
        self.assertEqual((w, h), expected)
        with open(res["manifest_path"], "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh)["resolution"], list(expected))


class TestBumpFallbackPerceptual(PerceptualBase):
    def _make_checker_png(self, path: Path, size: int = 64) -> None:
        img = bpy.data.images.new("BumpCheckerSrc", size, size, alpha=False)
        pixels = [0.0] * (size * size * 4)
        for y in range(size):
            for x in range(size):
                v = 1.0 if ((x // 8) + (y // 8)) % 2 == 0 else 0.0
                i = (y * size + x) * 4
                pixels[i] = pixels[i + 1] = pixels[i + 2] = v
                pixels[i + 3] = 1.0
        img.pixels = pixels
        img.filepath_raw = str(path)
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)

    def _render_beauty(self, out_dir: Path) -> Path:
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "BumpCam",
                "passes": ["beauty"],
                "engine": "BLENDER_EEVEE",
                "samples": 1,
                "frame": 1,
                "output_dir": str(out_dir),
                "return_image": False,
            },
        )
        return Path(res["files"]["beauty"])

    def test_degenerate_uv_bump_only_uses_box_and_changes_pixels(self):
        sc = bpy.context.scene
        bmb.handle_object_create(
            None,
            {"kind": "MESH", "primitive": "CUBE", "name": "BumpCube", "location": [0.0, 0.0, 0.0], "rotation_deg": [20.0, 0.0, 25.0]},
        )
        cube = bpy.data.objects["BumpCube"]
        uv_data = cube.data.uv_layers.active.data
        for loop_uv in uv_data:
            loop_uv.uv = (0.5, 0.5)
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "BumpCam", "location": [3.0, -3.0, 2.2]})
        bmb.handle_camera_timeline(None, {"action": "aim_camera", "camera_name": "BumpCam", "target": [0.0, 0.0, 0.0]})
        bmb.handle_object_create(
            None,
            {"kind": "LIGHT", "name": "BumpSun", "light_type": "SUN", "energy": 3.5, "rotation_deg": [55.0, 0.0, 35.0]},
        )
        bmb.handle_scene_manage(
            None, {"action": "update_settings", "world_color": [0.05, 0.05, 0.05], "world_strength": 0.4}
        )
        sc.camera = bpy.data.objects["BumpCam"]
        sc.render.engine = "BLENDER_EEVEE"
        sc.render.resolution_x = 160
        sc.render.resolution_y = 90
        sc.render.resolution_percentage = 100
        sc.eevee.taa_render_samples = 1
        sc.frame_set(1)
        bpy.context.view_layer.update()

        bmb.handle_material_crud(
            None,
            {"action": "create", "name": "FlatMat", "base_color": [0.6, 0.6, 0.6], "roughness": 0.5},
        )
        bmb.handle_material_crud(
            None,
            {"action": "assign", "name": "FlatMat", "object_name": "BumpCube", "slot_index": 0},
        )
        base_path = self._render_beauty(self.tmp / "flat")

        bump_png = self.tmp / "bump_checker.png"
        self._make_checker_png(bump_png)
        created = bmb.handle_material_crud(
            None,
            {
                "action": "create",
                "name": "BumpMat",
                "object_name": "BumpCube",
                "base_color": [0.6, 0.6, 0.6],
                "roughness": 0.5,
                "bump_texture": str(bump_png),
                "bump_strength": 1.0,
                "bump_distance": 0.5,
            },
        )
        self.assertTrue(created["uv_fallback_used"], created)
        mat = bpy.data.materials["BumpMat"]
        nodes = mat.node_tree.nodes
        tex_nodes = [n for n in nodes if n.type == "TEX_IMAGE" and n.image is not None]
        self.assertTrue(tex_nodes, "bump texture node missing")
        self.assertEqual(tex_nodes[0].projection, "BOX")
        bump_nodes = [n for n in nodes if n.type == "BUMP"]
        self.assertEqual(len(bump_nodes), 1)
        self.assertAlmostEqual(bump_nodes[0].inputs["Strength"].default_value, 1.0, places=5)
        self.assertAlmostEqual(bump_nodes[0].inputs["Distance"].default_value, 0.5, places=5)
        bsdf = next(n for n in nodes if n.type == "BSDF_PRINCIPLED")
        self.assertTrue(
            any(link.from_node == bump_nodes[0] and link.to_socket == bsdf.inputs["Normal"] for link in mat.node_tree.links),
            "Bump node is not wired to Principled Normal",
        )
        bmb.handle_material_crud(
            None,
            {"action": "assign", "name": "BumpMat", "object_name": "BumpCube", "slot_index": 0},
        )
        bump_path = self._render_beauty(self.tmp / "bump")

        w1, h1, flat = load_gray(base_path)
        w2, h2, bumped = load_gray(bump_path)
        self.assertEqual((w1, h1), (160, 90))
        self.assertEqual((w2, h2), (160, 90))
        diff = mae(flat, bumped)
        self.assertGreater(diff, 0.05, f"bump-only BOX fallback produced no measurable pixel change: MAE={diff}")
        self.assertNotEqual(png_sha256(base_path), png_sha256(bump_path))


class TestOpenPosePerceptual(PerceptualBase):
    def test_openpose_joint_bounds_and_rasterized_png(self):
        self.setup_character_scene()
        out = self.tmp / "openpose"
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "PerfCam",
                "passes": ["openpose"],
                "openpose_format": "COCO18",
                "frame": 1,
                "output_dir": str(out),
                "return_image": False,
            },
        )
        self.assertEqual(res["files"]["openpose_json"].endswith(".json"), True)
        data = json.loads(Path(res["files"]["openpose_json"]).read_text(encoding="utf-8"))
        self.assertEqual((data["width"], data["height"]), (160, 90))
        self.assertTrue(data["people"], f"no openpose person detected: {data}")
        in_frame_joints = 0
        for person in data["people"]:
            for joint in person["joints"]:
                self.assertTrue(math.isfinite(float(joint["u"])) and math.isfinite(float(joint["v"])), joint)
                if joint.get("in_frame"):
                    in_frame_joints += 1
                    self.assertGreaterEqual(float(joint["u"]), 0.0, joint)
                    self.assertLessEqual(float(joint["u"]), 1.0, joint)
                    self.assertGreaterEqual(float(joint["v"]), 0.0, joint)
                    self.assertLessEqual(float(joint["v"]), 1.0, joint)
        self.assertGreater(in_frame_joints, 0)

        projected = bmb.handle_armature_pose(
            None,
            {
                "action": "project_joints_2d",
                "camera_name": "PerfCam",
                "format": "COCO18",
                "armature_names": ["Hero_Rig"],
            },
        )
        self.assertEqual((projected["width"], projected["height"]), (160, 90))
        self.assertEqual(len(projected["people"]), 1)
        for joint in projected["people"][0]["joints"]:
            self.assertTrue(math.isfinite(float(joint["u"])) and math.isfinite(float(joint["v"])), joint)
            if joint.get("in_frame"):
                self.assertTrue(0.0 <= float(joint["u"]) <= 1.0, joint)
                self.assertTrue(0.0 <= float(joint["v"]) <= 1.0, joint)

        client = RustMcpClient(self.bridge, self.tmp)
        try:
            client.initialize(self.bridge)
            project_png = out / "project_preview.png"
            outcome = rust_call(
                client,
                self.bridge,
                "armature_pose",
                {
                    "action": "project_joints_2d",
                    "camera_name": "PerfCam",
                    "format": "COCO18",
                    "armature_names": ["Hero_Rig"],
                    "output_path": str(project_png),
                    "return_image": False,
                },
            )
            self.assertEqual(outcome[0], "ok", outcome)
            self.assertTrue(project_png.is_file(), "project_joints_2d did not rasterize a PNG")
            self.assertGreater(project_png.stat().st_size, 100)
            self.assertEqual(png_dims(project_png)[:2], (160, 90))
            _w, _h, gray = load_gray(project_png)
            self.assertGreater(max(gray), 5.0, "rasterized project_joints_2d PNG is blank")

            out2 = self.tmp / "openpose_rust"
            outcome2 = rust_call(
                client,
                self.bridge,
                "render_capture",
                {
                    "mode": "camera",
                    "camera_name": "PerfCam",
                    "passes": ["openpose"],
                    "openpose_format": "COCO18",
                    "frame": 1,
                    "output_dir": str(out2),
                    "return_image": False,
                },
            )
            self.assertEqual(outcome2[0], "ok", outcome2)
            frames = outcome2[2].get("openpose_frames") or []
            self.assertEqual(len(frames), 1, outcome2[2])
            op_png = Path(frames[0]["out_png"])
            self.assertTrue(op_png.is_file(), f"render_capture openpose PNG missing: {op_png}")
            self.assertGreater(op_png.stat().st_size, 100)
            self.assertEqual(png_dims(op_png)[:2], (160, 90))
            _w, _h, gray2 = load_gray(op_png)
            self.assertGreater(max(gray2), 5.0, "rasterized render_capture openpose PNG is blank")
        finally:
            client.close()


class TestVseMediaRegression(PerceptualBase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_perceptual_vse_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def test_vse_render_audio_mixdown_ffprobe_and_mute(self):
        seq_dir = self.tmp / "seq"
        seq_dir.mkdir(parents=True, exist_ok=True)
        for i in range(1, 5):
            image = bpy.data.images.new(f"vse_fixture_{i}", 96, 54, alpha=False)
            image.generated_color = (min(1.0, 0.25 * i), 0.2, 0.8 - 0.15 * i, 1.0)
            image.filepath_raw = str(seq_dir / f"frame_{i:04d}.png")
            image.file_format = "PNG"
            image.save()
            bpy.data.images.remove(image)
        tone = self.tmp / "tone.wav"
        write_tone(tone, seconds=2.0)

        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": "PerfVSE",
                "fps": 12,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 4,
                "reset": True,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "PerfVSE",
                "items": [
                    {
                        "filepath": str(seq_dir / "frame_0001.png"),
                        "name": "Clip",
                        "kind": "image_sequence",
                        "frame_count": 4,
                        "channel": 1,
                        "timeline_start": 1,
                        "fit": "FIT",
                    }
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "audio",
                "scene_name": "PerfVSE",
                "items": [
                    {
                        "filepath": str(tone),
                        "name": "BGM",
                        "channel": 2,
                        "timeline_start": 1,
                        "volume": 0.8,
                        "duration_frames": 4,
                    }
                ],
            },
        )
        out_dir = self.tmp / "vse_out"
        rendered = bmb.handle_vse_edit(
            None,
            {
                "action": "render",
                "scene_name": "PerfVSE",
                "output_dir": str(out_dir),
                "frame_start": 1,
                "frame_end": 4,
                "fps": 12,
                "encode": True,
                "audio": True,
            },
        )
        mp4 = Path(rendered["mp4_path"])
        wav = Path(rendered["audio"]["path"])
        frames = sorted((out_dir / "frames").glob("frame_*.png"))
        self.assertEqual(len(frames), 4)
        self.assertTrue(mp4.is_file() and mp4.stat().st_size > 1000)
        self.assertTrue(wav.is_file())
        for frame_png in frames:
            self.assertEqual(png_dims(frame_png)[:2], (160, 90))

        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "json", "-show_streams", "-show_format", str(mp4)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr[-800:])
        info = json.loads(probe.stdout or "{}")
        streams = info.get("streams") or []
        video = next((st for st in streams if st.get("codec_type") == "video"), None)
        audio = next((st for st in streams if st.get("codec_type") == "audio"), None)
        self.assertIsNotNone(video, f"ffprobe found no video stream: {info}")
        self.assertIsNotNone(audio, f"ffprobe found no audio stream: {info}")
        self.assertEqual(video.get("codec_name"), "h264")
        self.assertEqual((int(video["width"]), int(video["height"])), (160, 90))
        nb_frames = int(video.get("nb_frames") or 0)
        self.assertEqual(nb_frames, 4, f"unexpected encoded frame count: {video}")
        duration = float(info.get("format", {}).get("duration") or 0.0)
        self.assertAlmostEqual(duration, 4.0 / 12.0, delta=0.15)

        loud = wav_rms(wav)
        self.assertGreater(loud, 500.0, f"unmuted WAV RMS too low: {loud}")

        bmb.handle_vse_edit(
            None, {"action": "trim", "scene_name": "PerfVSE", "strip_name": "BGM", "mute": True}
        )
        muted_dir = self.tmp / "vse_muted"
        muted = bmb.handle_vse_edit(
            None,
            {
                "action": "render",
                "scene_name": "PerfVSE",
                "output_dir": str(muted_dir),
                "frame_start": 1,
                "frame_end": 4,
                "fps": 12,
                "encode": False,
                "audio": True,
            },
        )
        muted_wav = Path(muted["audio"]["path"])
        self.assertTrue(muted_wav.is_file())
        quiet = wav_rms(muted_wav)
        self.assertLess(quiet, 50.0, f"muted WAV RMS too high: {quiet}")
        self.assertEqual(list(out_dir.glob(".vse_render_*")), [])
        self.assertEqual(list(out_dir.glob(".vse_old_outputs_*")), [])
        self.assertEqual(list(muted_dir.glob(".vse_render_*")), [])
        self.assertEqual(list(muted_dir.glob(".vse_old_outputs_*")), [])


if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite(
        [
            loader.loadTestsFromTestCase(TestRenderPassPerceptualInvariants),
            loader.loadTestsFromTestCase(TestBumpFallbackPerceptual),
            loader.loadTestsFromTestCase(TestOpenPosePerceptual),
            loader.loadTestsFromTestCase(TestVseMediaRegression),
        ]
    )
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
