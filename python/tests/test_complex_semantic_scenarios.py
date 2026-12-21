"""Deep multi-character, multi-track and round-trip semantic scenario tests.

Run inside Blender:
    blender.exe --background --factory-startup --python python/tests/test_complex_semantic_scenarios.py

The suite is parallel-safe: each test uses a unique temporary BLENDER_MCP_ROOTS directory,
an ephemeral TCP port, and tears down the bridge and temporary files.
"""

import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import bmesh
import bpy
from bpy_extras import anim_utils
from bpy_extras.object_utils import world_to_camera_view
import mathutils

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.abspath(os.path.join(HERE, ".."))
for candidate in (PYTHON_DIR, HERE):
    if candidate not in sys.path:
        sys.path.insert(0, candidate)

import blender_mcp_bridge as bmb  # noqa: E402
from test_differential_rust_python import RustMcpClient, rust_call  # noqa: E402
from test_vse_review_9findings import rms, wav_channels, write_tone  # noqa: E402


def png_dims(path: Path) -> tuple[int, int]:
    data = Path(path).read_bytes()[:32]
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError(f"not a PNG: {path}")
    w, h = struct.unpack(">II", data[16:24])
    return int(w), int(h)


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


class SemanticScenarioBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_semantic_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def assert_bridge_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(bmb.BridgeError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        return ctx.exception

    def make_sequence(self, directory: Path, count: int, rgb: tuple[int, int, int]) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        src = directory / "_src.png"
        image = bpy.data.images.new(f"{directory.name}_src", 96, 54, alpha=False)
        image.generated_color = (rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, 1.0)
        image.filepath_raw = str(src)
        image.file_format = "PNG"
        image.save()
        bpy.data.images.remove(image)
        data = src.read_bytes()
        for i in range(1, count + 1):
            (directory / f"frame_{i:04d}.png").write_bytes(data)
        src.unlink()
        return directory / "frame_0001.png"


class TestComplexSemanticScenarios(SemanticScenarioBase):
    def test_scenario1_multi_character_rigging_ik_bone_attach_and_multi_openpose(self):
        sc = bpy.context.scene
        sc.render.resolution_x = 320
        sc.render.resolution_y = 180
        sc.render.resolution_percentage = 100
        sc.frame_set(1)

        bmb.handle_armature_pose(
            None,
            {"action": "create_humanoid", "name": "HeroA", "location": [-1.2, 0.0, 0.0], "pose_preset": "standing"},
        )
        bmb.handle_armature_pose(
            None,
            {"action": "create_humanoid", "name": "HeroB", "location": [1.2, 0.0, 0.0], "pose_preset": "standing"},
        )
        rig_a = bpy.data.objects["HeroA_Rig"]
        rig_b = bpy.data.objects["HeroB_Rig"]
        rig_a.scale = (1.0, 1.5, 1.0)
        rig_a.rotation_euler = (0.0, 0.0, math.radians(15.0))
        bpy.context.view_layer.update()

        # set_ik with use_tail=True (baked, constraint removed)
        pb_a = rig_a.pose.bones["hand.R"]
        target_a = [float(v) for v in (rig_a.matrix_world @ pb_a.tail + mathutils.Vector((0.05, -0.08, 0.08)))]
        ik_tail = bmb.handle_armature_pose(
            None,
            {
                "action": "set_ik",
                "armature_name": "HeroA_Rig",
                "bone_name": "hand.R",
                "target": target_a,
                "chain_length": 3,
                "keep_constraint": False,
                "use_tail": True,
            },
        )
        self.assertTrue(ik_tail["baked"])
        self.assertLess(ik_tail["target_error"], 0.05)
        self.assertEqual([c for c in pb_a.constraints if c.type == "IK"], [])

        # set_ik with use_tail=False (keep constraint to prove the flag is honored)
        pb_b = rig_b.pose.bones["hand.L"]
        bpy.context.view_layer.update()
        target_b = [float(v) for v in (rig_b.matrix_world @ pb_b.head + mathutils.Vector((0.05, -0.05, 0.05)))]
        ik_head = bmb.handle_armature_pose(
            None,
            {
                "action": "set_ik",
                "armature_name": "HeroB_Rig",
                "bone_name": "hand.L",
                "target": target_b,
                "chain_length": 2,
                "keep_constraint": True,
                "use_tail": False,
            },
        )
        self.assertFalse(ik_head["baked"])
        con = next(c for c in pb_b.constraints if c.name == "MCP_IK")
        self.assertFalse(con.use_tail)
        tgt_obj = con.target
        pb_b.constraints.remove(con)
        bpy.data.objects.remove(tgt_obj, do_unlink=True)
        bpy.context.view_layer.update()

        # mirror_pose + keyframe_pose
        bmb.handle_armature_pose(
            None,
            {"action": "set_pose", "armature_name": "HeroA_Rig", "bones": {"upper_arm.L": [35.0, 0.0, 15.0]}},
        )
        mirrored = bmb.handle_armature_pose(
            None, {"action": "mirror_pose", "armature_name": "HeroA_Rig", "side": "L_TO_R"}
        )
        self.assertIn("upper_arm.R", mirrored["mirrored"])
        keyed = bmb.handle_armature_pose(
            None,
            {"action": "keyframe_pose", "armature_name": "HeroA_Rig", "frame": 1, "interpolation": "BEZIER"},
        )
        self.assertIn("upper_arm.L", keyed["keyed_bones"])
        self.assertIsNotNone(rig_a.animation_data.action)

        # BONE attachment of a prop pre-parented under a sheared/non-uniform holder
        mesh = bpy.data.meshes.new("HeroA_PropMesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=0.2)
        bm.to_mesh(mesh)
        bm.free()
        prop = bpy.data.objects.new("HeroA_Prop", mesh)
        sc.collection.objects.link(prop)
        prop.location = (0.3, 0.2, 1.9)
        prop.rotation_euler = (0.1, 0.7, 0.3)
        holder = bpy.data.objects.new("ShearHolder", None)
        sc.collection.objects.link(holder)
        holder.location = (1.0, 2.0, 0.5)
        holder.rotation_euler = (0.0, 0.0, 0.5)
        holder.scale = (2.0, 0.5, 1.0)
        bpy.context.view_layer.update()
        shear = mathutils.Matrix(
            (
                (1.0, 0.35, 0.0, 0.0),
                (0.0, 1.0, 0.0, 0.0),
                (0.0, 0.0, 1.0, 0.0),
                (0.0, 0.0, 0.0, 1.0),
            )
        )
        prop.parent = holder
        prop.matrix_parent_inverse = shear @ holder.matrix_world.inverted()
        bpy.context.view_layer.update()
        before_world = prop.matrix_world.copy()
        attached = bmb.handle_object_update(
            None,
            {
                "name": "HeroA_Prop",
                "parent_bone": {"armature": "HeroA_Rig", "bone": "head", "join_character_collection": False},
            },
        )
        self.assertEqual(prop.parent, rig_a)
        self.assertEqual(prop.parent_type, "BONE")
        self.assertEqual(prop.parent_bone, "head")
        self.assertLessEqual(attached["parent"]["world_error"], 1e-4)
        after_world = prop.matrix_world.copy()
        max_diff = max(abs(before_world[i][j] - after_world[i][j]) for i in range(4) for j in range(4))
        self.assertLessEqual(max_diff, 1e-4)

        # Camera and multi-person projection
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MultiCam", "location": [0.0, -6.0, 1.2]})
        cam = bpy.data.objects["MultiCam"]
        sc.camera = cam
        bmb.handle_camera_timeline(None, {"action": "aim_camera", "camera_name": "MultiCam", "target": [0.0, 0.0, 1.0]})
        bpy.context.view_layer.update()

        proj = bmb.handle_armature_pose(
            None, {"action": "project_joints_2d", "camera_name": "MultiCam", "format": "COCO18"}
        )
        people = proj["people"]
        self.assertEqual(len(people), 2, proj)
        self.assertEqual({p["armature"] for p in people}, {"HeroA_Rig", "HeroB_Rig"})
        centers = {}
        for person in people:
            self.assertGreater(person["in_frame_ratio"], 0.2, person)
            finite = [j for j in person["joints"] if math.isfinite(j["u"]) and math.isfinite(j["v"])]
            self.assertTrue(finite)
            in_frame = [j for j in person["joints"] if j["in_frame"]]
            self.assertTrue(in_frame, person["armature"])
            for joint in in_frame:
                self.assertTrue(0.0 <= joint["u"] <= 1.0 and 0.0 <= joint["v"] <= 1.0, joint)
            centers[person["armature"]] = sum(j["u"] for j in in_frame) / len(in_frame)
        self.assertGreater(centers["HeroB_Rig"] - centers["HeroA_Rig"], 0.15, centers)

        # Rasterized OpenPose output through the real Rust MCP post-processing path
        client = RustMcpClient(self.bridge, self.tmp)
        try:
            client.initialize(self.bridge)
            png_path = self.tmp / "multi_openpose.png"
            outcome = rust_call(
                client,
                self.bridge,
                "armature_pose",
                {
                    "action": "project_joints_2d",
                    "camera_name": "MultiCam",
                    "format": "COCO18",
                    "output_path": str(png_path),
                    "return_image": False,
                },
            )
            self.assertEqual(outcome[0], "ok", outcome)
            payload = outcome[2]
            self.assertEqual(len(payload["people"]), 2, payload)
            self.assertTrue(png_path.is_file())
            self.assertGreater(png_path.stat().st_size, 100)
            w, h = png_dims(png_path)
            self.assertEqual((w, h), (320, 180))
            gw, gh, gray = load_gray(png_path)
            self.assertEqual((gw, gh), (320, 180))
            left_ink = max(gray[y * w + x] for y in range(h) for x in range(w // 2))
            right_ink = max(gray[y * w + x] for y in range(h) for x in range(w // 2, w))
            self.assertGreater(left_ink, 5.0, "left character missing from OpenPose raster")
            self.assertGreater(right_ink, 5.0, "right character missing from OpenPose raster")
        finally:
            client.close()

    def _vse_curve_state(self, scene):
        ad = scene.animation_data
        if ad is None or ad.action is None or ad.action_slot is None:
            return []
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
        if cb is None:
            return []
        out = []
        for fc in sorted(cb.fcurves, key=lambda f: (f.data_path, f.array_index)):
            fc.update()
            out.append(
                {
                    "data_path": fc.data_path,
                    "array_index": fc.array_index,
                    "keys": [
                        {
                            "co": [round(float(k.co[0]), 4), round(float(k.co[1]), 6)],
                            "hl": [round(float(v), 6) for v in k.handle_left],
                            "hr": [round(float(v), 6) for v in k.handle_right],
                            "hlt": k.handle_left_type,
                            "hrt": k.handle_right_type,
                            "interp": k.interpolation,
                        }
                        for k in fc.keyframe_points
                    ],
                }
            )
        return out

    def _vse_state_snapshot(self, scene_name):
        scene = bpy.data.scenes[scene_name]
        timeline = bmb.handle_vse_edit(None, {"action": "timeline", "scene_name": scene_name})
        se = scene.sequence_editor
        meta = {s.name: bmb._vse_managed_meta(s) for s in se.strips}
        return {
            "timeline": json.loads(json.dumps(timeline)),
            "curves": self._vse_curve_state(scene),
            "meta": json.loads(json.dumps(meta)),
        }

    def _insert_user_key(self, scene_name, strip_name, prop, frame, value):
        scene = bpy.data.scenes[scene_name]
        strip = scene.sequence_editor.strips[strip_name]
        previous = scene.frame_current
        scene.frame_set(frame)
        setattr(strip, prop, value)
        strip.keyframe_insert(data_path=prop, frame=frame)
        scene.frame_set(previous)

    def test_scenario2_complex_vse_multitrack_rollback_and_render_proof(self):
        red = self.make_sequence(self.tmp / "seq_red", 12, (220, 30, 30))
        blue = self.make_sequence(self.tmp / "seq_blue", 12, (30, 60, 220))
        green = self.make_sequence(self.tmp / "seq_green", 12, (40, 190, 60))
        bgm = self.tmp / "bgm.wav"
        sfx = self.tmp / "sfx.wav"
        write_tone(bgm, seconds=2.0, freq=440.0)
        write_tone(sfx, seconds=1.0, freq=660.0)

        call = lambda params: bmb.handle_vse_edit(None, params)
        call(
            {
                "action": "setup",
                "scene_name": "SemanticVSE",
                "fps": 12,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 20,
                "reset": True,
            }
        )
        call(
            {
                "action": "add_media",
                "scene_name": "SemanticVSE",
                "items": [
                    {"filepath": str(red), "name": "ClipA", "kind": "image_sequence", "frame_count": 8, "channel": 1, "timeline_start": 1, "fit": "FIT"},
                    {"filepath": str(blue), "name": "ClipB", "kind": "image_sequence", "frame_count": 8, "channel": 2, "timeline_start": 9, "fit": "FIT"},
                    {"filepath": str(green), "name": "ClipC", "kind": "image_sequence", "frame_count": 6, "channel": 4, "timeline_start": 15, "fit": "FIT"},
                    {"filepath": str(green), "name": "ClipD", "kind": "image_sequence", "frame_count": 3, "channel": 5, "timeline_start": 18, "fit": "FIT"},
                ],
            }
        )
        cross = call(
            {
                "action": "transition",
                "scene_name": "SemanticVSE",
                "kind": "cross",
                "from_strip": "ClipA",
                "to_strip": "ClipB",
                "overlap_frames": 3,
                "channel": 3,
            }
        )
        self.assertEqual(cross["result"]["strip"], "Xfade_ClipA_ClipB")

        # legacy (metadata-less) fade on ClipB, then trim promotes + repositions it
        for frame, value in ((6, 0.0), (8, 1.0), (11, 1.0), (13, 0.0)):
            self._insert_user_key("SemanticVSE", "ClipB", "blend_alpha", frame, value)
        trimmed = call(
            {"action": "trim", "scene_name": "SemanticVSE", "strip_name": "ClipB", "duration_frames": 6}
        )
        self.assertIsNotNone(trimmed["fades"])
        scene = bpy.data.scenes["SemanticVSE"]
        b_keys = bmb._vse_strip_keys(scene, scene.sequence_editor.strips["ClipB"])["blend_alpha"][0]["keys"]
        self.assertEqual([round(k[0]) for k in b_keys], [6, 8, 9, 11])

        arranged = call(
            {
                "action": "arrange",
                "scene_name": "SemanticVSE",
                "op": "place",
                "order": ["ClipC", "ClipD"],
                "timeline_start": 15,
                "gap_frames": 1,
            }
        )
        placed = {item["name"]: item for item in arranged["items"]}
        self.assertEqual(placed["ClipC"]["channel"], 4)
        self.assertEqual(placed["ClipD"]["channel"], 5)
        self.assertEqual(placed["ClipD"]["frame_start"], placed["ClipC"]["frame_end"] + 2)

        call(
            {
                "action": "subtitle",
                "scene_name": "SemanticVSE",
                "items": [
                    {
                        "text": "다중 트랙 테스트",
                        "name": "Sub_KO",
                        "channel": 6,
                        "timeline_start": 2,
                        "duration_frames": 12,
                        "font": "default",
                        "font_size": 18,
                        "location_x": 0.5,
                        "location_y": 0.12,
                    }
                ],
            }
        )
        call(
            {
                "action": "audio",
                "scene_name": "SemanticVSE",
                "items": [
                    {"filepath": str(bgm), "name": "BGM", "channel": 7, "timeline_start": 1, "duration_frames": 16, "volume": 0.5, "fade_in_frames": 2, "fade_out_frames": 2},
                    {"filepath": str(sfx), "name": "SFX", "channel": 8, "timeline_start": 4, "duration_frames": 4, "volume": 0.8, "pan": 0.25},
                ],
            }
        )
        call(
            {
                "action": "color",
                "scene_name": "SemanticVSE",
                "all_strips": True,
                "brightness": 1.08,
                "saturation": 0.92,
                "tint": [1.0, 0.96, 0.9],
                "tint_strength": 0.2,
                "channel": 9,
            }
        )

        before = self._vse_state_snapshot("SemanticVSE")
        self.assertTrue(before["curves"])
        self.assertTrue(before["meta"])

        # Failing mid-session batch: BGM update succeeds, then a same-channel conflict aborts all of it
        with self.assertRaises(bmb.BridgeError) as ctx:
            call(
                {
                    "action": "audio",
                    "scene_name": "SemanticVSE",
                    "items": [
                        {"filepath": str(bgm), "name": "BGM", "channel": 7, "timeline_start": 1, "volume": 0.9, "fade_in_frames": 4},
                        {"filepath": str(bgm), "name": "BGM_CONFLICT", "channel": 7, "timeline_start": 1},
                    ],
                }
            )
        self.assertEqual(ctx.exception.code, "CONFLICT")
        self.assertEqual(self._vse_state_snapshot("SemanticVSE"), before)

        # Failing bad fade mid-session must also leave every strip/key/handle intact
        with self.assertRaises(bmb.BridgeError) as ctx2:
            call(
                {
                    "action": "transition",
                    "scene_name": "SemanticVSE",
                    "kind": "fade",
                    "strip_name": "ClipB",
                    "fade_in_frames": 99,
                }
            )
        self.assertEqual(ctx2.exception.code, "INVALID_PARAMS")
        self.assertEqual(self._vse_state_snapshot("SemanticVSE"), before)

        out = self.tmp / "semantic_render"
        rendered = call(
            {
                "action": "render",
                "scene_name": "SemanticVSE",
                "output_dir": str(out),
                "frame_start": 1,
                "frame_end": 8,
                "fps": 12,
                "encode": True,
                "audio": True,
            }
        )
        self.assertEqual(rendered["frame_count"], 8)
        frames = sorted((out / "frames").glob("frame_*.png"))
        self.assertEqual(len(frames), 8)
        self.assertTrue(all(p.stat().st_size > 0 for p in frames))

        wav_path = Path(rendered["audio"]["path"])
        self.assertTrue(wav_path.is_file())
        rate, left, _right = wav_channels(wav_path)
        env = [rms(left, (i - 1) / 12.0, i / 12.0, rate) for i in range(1, 9)]
        self.assertGreater(max(env), 1500.0, env)
        self.assertGreater(max(env[2:6]), 1000.0, env)

        ffprobe = shutil.which("ffprobe")
        if not ffprobe:
            self.skipTest("ffprobe is required for the MP4 stream verification")
        mp4 = Path(rendered["mp4_path"])
        self.assertTrue(mp4.is_file())
        probe = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-count_frames",
                "-show_entries",
                "stream=codec_type,codec_name,width,height,nb_read_frames",
                "-of",
                "json",
                str(mp4),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr[-500:])
        streams = json.loads(probe.stdout or "{}").get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video")
        audio_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
        self.assertEqual(video.get("codec_name"), "h264")
        self.assertEqual((int(video.get("width")), int(video.get("height"))), (160, 90))
        self.assertEqual(int(video.get("nb_read_frames")), 8)
        self.assertIsNotNone(audio_stream, streams)

    def test_scenario3_blend_and_asset_lifecycle_round_trip(self):
        tex_path = self.tmp / "lifecycle_tex.png"
        image = bpy.data.images.new("LifecycleTexSrc", 8, 8, alpha=False)
        image.generated_color = (0.8, 0.2, 0.1, 1.0)
        image.filepath_raw = str(tex_path)
        image.file_format = "PNG"
        image.save()
        bpy.data.images.remove(image)

        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "LifecycleMesh", "location": [1.0, 2.0, 3.0]}
        )
        bmb.handle_material_crud(
            None,
            {
                "action": "create",
                "name": "LifecycleMat",
                "base_color": [0.8, 0.2, 0.1],
                "roughness": 0.35,
                "base_color_texture": str(tex_path),
            },
        )
        bmb.handle_material_crud(
            None, {"action": "assign", "name": "LifecycleMat", "object_name": "LifecycleMesh", "slot_index": 0}
        )
        for frame, value in ((1, [1.0, 2.0, 3.0]), (10, [4.0, 5.0, 6.0])):
            bmb.handle_camera_timeline(
                None,
                {
                    "action": "set_keyframe",
                    "object_name": "LifecycleMesh",
                    "data_path": "location",
                    "value": value,
                    "frame": frame,
                    "interpolation": "LINEAR",
                },
            )
        bmb.handle_collection_crud(None, {"action": "create", "name": "LifecycleCol"})
        bmb.handle_object_update(None, {"name": "LifecycleMesh", "collection": "LifecycleCol"})

        blend = self.tmp / "lifecycle_roundtrip.blend"
        saved = bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(blend)})
        self.assertTrue(Path(saved["saved"]).is_file())

        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        self.assertIsNone(bpy.data.objects.get("LifecycleMesh"))

        opened = bmb.handle_scene_manage(
            None, {"action": "open_file", "filepath": str(blend), "use_scripts": False}
        )
        self.assertFalse(opened["use_scripts"])
        self.assertIn("LifecycleMesh", bpy.data.objects)
        self.assertIn("LifecycleMat", bpy.data.materials)
        self.assertIn("LifecycleCol", bpy.data.collections)
        mesh_obj = bpy.data.objects["LifecycleMesh"]
        self.assertEqual([c.name for c in mesh_obj.users_collection], ["LifecycleCol"])
        mat = bpy.data.materials["LifecycleMat"]
        self.assertTrue(any(n.type == "TEX_IMAGE" and n.image is not None for n in mat.node_tree.nodes))
        ad = mesh_obj.animation_data
        self.assertIsNotNone(ad and ad.action)
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
        loc_curves = [fc for fc in cb.fcurves if fc.data_path == "location"]
        self.assertEqual(len(loc_curves), 3)
        self.assertTrue(all(len(fc.keyframe_points) == 2 for fc in loc_curves))

        asset_blend = self.tmp / "assets" / "LifecycleAsset.blend"
        asset_res = bmb.handle_scene_manage(
            None,
            {
                "action": "save_asset_blend",
                "collection": "LifecycleCol",
                "filepath": str(asset_blend),
                "asset_description": "Lifecycle asset",
                "asset_author": "semantic",
                "asset_tags": ["lifecycle", "semantic"],
                "pivot": "bottom_center",
            },
        )
        self.assertTrue(asset_blend.is_file())
        self.assertTrue(asset_res["asset"]["marked"])
        self.assertIn("LifecycleCol", asset_res["file_contents"]["collections"])
        self.assertIn("LifecycleMesh", asset_res["file_contents"]["objects"])
        self.assertIn("LifecycleMat", asset_res["file_contents"]["materials"])

        listed = bmb.handle_scene_manage(None, {"action": "list_blend_contents", "filepath": str(asset_blend)})
        self.assertIn("LifecycleCol", listed["collections"])
        self.assertIn("LifecycleMesh", listed["objects"])
        self.assertIn("LifecycleMat", listed["materials"])

        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        appended = bmb.handle_scene_manage(
            None, {"action": "append_blend", "filepath": str(asset_blend), "collections": ["LifecycleCol"]}
        )
        self.assertIn("LifecycleCol", appended["appended"])
        self.assertIn("LifecycleMesh", bpy.data.objects)

        outside_blend = self.tmp.parent / "outside_escape_semantic.blend"
        outside_glb = self.tmp.parent / "outside_escape_semantic.glb"
        for params in (
            {"action": "save_file", "filepath": str(outside_blend)},
            {"action": "open_file", "filepath": str(outside_blend)},
            {"action": "import_asset", "filepath": str(outside_glb)},
            {"action": "export_asset", "filepath": str(outside_glb)},
            {"action": "save_asset_blend", "collection": "LifecycleCol", "filepath": str(outside_blend)},
            {"action": "append_blend", "filepath": str(outside_blend), "collections": ["LifecycleCol"]},
        ):
            self.assert_bridge_error("UNAUTHORIZED", bmb.handle_scene_manage, None, params)

        glb = self.tmp / "exports" / "lifecycle.glb"
        exported = bmb.handle_scene_manage(
            None, {"action": "export_asset", "filepath": str(glb), "format": "glb"}
        )
        self.assertEqual(exported["format"], "glb")
        self.assertTrue(glb.is_file() and glb.stat().st_size > 0)

        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        imported = bmb.handle_scene_manage(
            None, {"action": "import_asset", "filepath": str(glb), "format": "glb", "target_height": 2.0}
        )
        self.assertEqual(imported["format"], "glb")
        self.assertGreater(imported["total_imported"], 0)
        self.assertTrue(any("LifecycleMesh" in name for name in imported["imported_objects"]), imported)

        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        linked = bmb.handle_scene_manage(
            None, {"action": "link_blend", "filepath": str(asset_blend), "collections": ["LifecycleCol"]}
        )
        self.assertTrue(linked["linked"])
        self.assertIn("LifecycleCol_Inst", bpy.data.objects)
        self.assertIsNotNone(bpy.data.collections["LifecycleCol"].library)

    def test_scenario4_modifier_crud_bracket_keyframe_sheared_frame_shot_and_quat_bezier(self):
        sc = bpy.context.scene
        sc.render.resolution_x = 320
        sc.render.resolution_y = 180
        sc.render.resolution_percentage = 100
        sc.frame_set(1)

        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "ModObj"})
        created = bmb.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "ModObj",
                "modifier_type": "BEVEL",
                "modifier_name": "Bevel",
                "settings": {"width": 0.1, "segments": 2},
            },
        )
        self.assertEqual(created["modifier"], "Bevel")
        read = bmb.handle_modifier_crud(None, {"action": "read", "object_name": "ModObj"})
        self.assertIn("Bevel", [m["name"] for m in read["modifiers"]])
        bmb.handle_modifier_crud(
            None,
            {"action": "update", "object_name": "ModObj", "modifier_name": "Bevel", "settings": {"width": 0.25}},
        )
        self.assertAlmostEqual(bpy.data.objects["ModObj"].modifiers["Bevel"].width, 0.25, places=5)
        applied = bmb.handle_modifier_crud(
            None, {"action": "apply", "object_name": "ModObj", "modifier_name": "Bevel"}
        )
        self.assertEqual(applied["applied"], "Bevel")
        self.assertNotIn("Bevel", [m.name for m in bpy.data.objects["ModObj"].modifiers])
        self.assertGreater(len(bpy.data.objects["ModObj"].data.vertices), 8)
        bmb.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "ModObj",
                "modifier_type": "SUBSURF",
                "modifier_name": "SubD",
                "settings": {"levels": 1},
            },
        )
        deleted = bmb.handle_modifier_crud(
            None, {"action": "delete", "object_name": "ModObj", "modifier_name": "SubD"}
        )
        self.assertEqual(deleted["deleted"], "SubD")
        self.assertNotIn("SubD", [m.name for m in bpy.data.objects["ModObj"].modifiers])

        # bracket-path keyframe animates a modifier property
        bmb.handle_modifier_crud(
            None,
            {"action": "create", "object_name": "ModObj", "modifier_type": "WAVE", "modifier_name": "Wind"},
        )
        bracket_path = 'modifiers["Wind"].time_offset'
        bmb.handle_camera_timeline(
            None,
            {
                "action": "set_keyframe",
                "object_name": "ModObj",
                "data_path": bracket_path,
                "value": 0.0,
                "frame": 1,
                "interpolation": "LINEAR",
            },
        )
        bmb.handle_camera_timeline(
            None,
            {
                "action": "set_keyframe",
                "object_name": "ModObj",
                "data_path": bracket_path,
                "value": 10.0,
                "frame": 11,
                "interpolation": "LINEAR",
            },
        )
        mod_obj = bpy.data.objects["ModObj"]
        for frame, expected in ((1, 0.0), (6, 5.0), (11, 10.0)):
            sc.frame_set(frame)
            bpy.context.view_layer.update()
            self.assertAlmostEqual(mod_obj.modifiers["Wind"].time_offset, expected, places=4)
        listed = bmb.handle_camera_timeline(None, {"action": "list_keyframes", "object_name": "ModObj"})
        self.assertEqual(
            sorted(round(k["frame"]) for k in listed["keyframes"] if k["data_path"] == bracket_path),
            [1, 11],
        )

        # frame_shot containing a target under a sheared / non-uniformly scaled parent
        target_parent = bpy.data.objects.new("ShearedTargetParent", None)
        sc.collection.objects.link(target_parent)
        target_parent.location = (1.0, 1.5, 0.4)
        target_parent.scale = (2.5, 0.6, 0.8)
        target_parent.rotation_euler = tuple(math.radians(v) for v in (35.0, 15.0, 50.0))
        mesh = bpy.data.meshes.new("ShearedTargetMesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.2)
        bm.to_mesh(mesh)
        bm.free()
        target = bpy.data.objects.new("ShearedTarget", mesh)
        sc.collection.objects.link(target)
        target.parent = target_parent
        target.location = (0.2, 0.3, 0.1)
        target.rotation_euler = tuple(math.radians(v) for v in (10.0, 20.0, 30.0))
        bpy.context.view_layer.update()
        cam_data = bpy.data.cameras.new("ShearShotCamData")
        cam = bpy.data.objects.new("ShearShotCam", cam_data)
        sc.collection.objects.link(cam)
        cam.location = (4.0, -4.5, 2.6)
        sc.camera = cam
        for cam_type in ("PERSP", "ORTHO"):
            cam.data.type = cam_type
            framed = bmb.handle_camera_timeline(
                None,
                {
                    "action": "frame_shot",
                    "camera_name": "ShearShotCam",
                    "target_object": "ShearedTarget",
                    "padding": 1.25,
                },
            )
            self.assertGreater(framed["distance"], 0.0)
            bpy.context.view_layer.update()
            deps = bpy.context.evaluated_depsgraph_get()
            ev = target.evaluated_get(deps)
            for corner in target.bound_box:
                world_co = ev.matrix_world @ mathutils.Vector(corner)
                ndc = world_to_camera_view(sc, cam, world_co)
                self.assertTrue(
                    0.0 <= ndc.x <= 1.0 and 0.0 <= ndc.y <= 1.0 and ndc.z > 0.0,
                    f"{cam_type} corner {tuple(world_co)} -> {ndc}",
                )

        # quaternion Bezier sign alignment
        bmb.handle_object_create(None, {"kind": "EMPTY", "name": "QuatBezier"})
        qobj = bpy.data.objects["QuatBezier"]
        qobj.rotation_mode = "QUATERNION"
        s = math.sqrt(0.5)
        bmb.handle_camera_timeline(
            None,
            {
                "action": "set_keyframe",
                "object_name": "QuatBezier",
                "data_path": "rotation_quaternion",
                "value": [1.0, 0.0, 0.0, 0.0],
                "frame": 1,
                "interpolation": "BEZIER",
            },
        )
        bmb.handle_camera_timeline(
            None,
            {
                "action": "set_keyframe",
                "object_name": "QuatBezier",
                "data_path": "rotation_quaternion",
                "value": [-s, 0.0, 0.0, -s],
                "frame": 10,
                "interpolation": "BEZIER",
            },
        )
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(qobj.animation_data)
        curves = {fc.array_index: fc for fc in cb.fcurves if fc.data_path == "rotation_quaternion"}
        self.assertEqual(set(curves), {0, 1, 2, 3})
        for idx in (0, 3):
            kp = next(k for k in curves[idx].keyframe_points if abs(k.co.x - 10) < 0.01)
            self.assertGreater(kp.co.y, 0.0)
            self.assertGreater(kp.handle_left.y, 0.0)
            self.assertGreater(kp.handle_right.y, 0.0)
        angles = []
        for frame in range(1, 11):
            q = mathutils.Quaternion([curves[i].evaluate(frame) for i in range(4)])
            self.assertLessEqual(abs(1.0 - q.magnitude), 0.1)
            angles.append(2.0 * math.acos(max(-1.0, min(1.0, q.normalized().w))))
        for a, b in zip(angles, angles[1:]):
            self.assertGreaterEqual(b, a - 1e-6, angles)
        self.assertAlmostEqual(math.degrees(angles[-1]), 90.0, delta=0.01)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestComplexSemanticScenarios)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
