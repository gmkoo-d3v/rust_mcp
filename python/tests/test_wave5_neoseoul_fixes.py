"""Wave 5 regression suite: Neo-Seoul 5-Act production bugs BUG-01 through BUG-09.

Covers:
  1. material_crud(update) preserves packed glTF ORM links by inserting an in-line Math(MULTIPLY)
  2. animate_camera orbit -> non-orbit bakes preserved orbit world-space keys before detach
  3. chained animate_camera with handheld_strength=0 preserves disjoint earlier handheld noise
  4. render_capture OpenPose excludes armatures hidden via collection.hide_render
  5. silhouette_mask auto-discovery excludes armatures hidden via collection.hide_render
  6. scene_manage(save_file) honors compress/use_save_compress and rejects conflicts
  7. vse_edit(save, make_relative=True) recomputes absolute_strips after relative remap
  8. render_capture(mode='sequence') resolves per-frame mcp_cuts cameras when camera_name is omitted
  9. direct blender_mcp_bridge.py execution evicts a stale preloaded bridge and singleton

Run: blender.exe --background --factory-startup --python python/tests/test_wave5_neoseoul_fixes.py
"""
import importlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
import wave

import bpy
from bpy_extras import anim_utils

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402


def write_wav(path: Path, seconds: float = 0.5, rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    frames = int(seconds * rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(b"\x00\x00" * frames)


def write_png(path: Path, w: int = 8, h: int = 8) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = bpy.data.images.new(path.name, width=w, height=h, alpha=False)
    try:
        img.generated_color = (0.2, 0.5, 0.8, 1.0)
        img.filepath_raw = str(path)
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)


class Wave5NeoSeoulFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave5_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self.prev_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        self.bridge = None

    def tearDown(self):
        if self.bridge is not None:
            bmb.shutdown_singleton()
        bmb.shutdown_singleton()
        if self.prev_roots is None:
            os.environ.pop("BLENDER_MCP_ROOTS", None)
        else:
            os.environ["BLENDER_MCP_ROOTS"] = self.prev_roots
        if self.prev_instance is None:
            os.environ.pop("BLENDER_MCP_INSTANCE_FILE", None)
        else:
            os.environ["BLENDER_MCP_INSTANCE_FILE"] = self.prev_instance
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers -------------------------------------------------------
    def assert_bridge_error(self, code, fn, *args):
        with self.assertRaises(BridgeError) as cm:
            fn(*args)
        self.assertEqual(cm.exception.code, code, str(cm.exception))
        return cm.exception

    def sample_world(self, obj, frames):
        sc = bpy.context.scene
        orig_frame, orig_sub = sc.frame_current, sc.frame_subframe
        out = {}
        try:
            for f in frames:
                sc.frame_set(f)
                bpy.context.view_layer.update()
                out[f] = obj.matrix_world.translation.copy()
        finally:
            sc.frame_set(orig_frame, subframe=orig_sub)
            bpy.context.view_layer.update()
        return out

    def make_camera(self, name, loc=(4.0, -6.0, 3.0), look_at=(0.0, 0.0, 1.2)):
        bmb.handle_object_create(
            None,
            {"kind": "CAMERA", "name": name, "location": list(loc), "look_at": list(look_at)},
        )
        return bpy.data.objects[name]

    def animate(self, name, motion, start, end, **extra):
        params = {
            "action": "animate_camera",
            "camera_name": name,
            "motion": motion,
            "start_frame": start,
            "end_frame": end,
        }
        params.update(extra)
        return bmb.handle_camera_timeline(None, params)

    def make_hidden_character_scene(self):
        bmb.handle_armature_pose(
            None,
            {"action": "create_humanoid", "name": "Hero", "location": [-1.2, 0.0, 0.0], "pose_preset": "standing"},
        )
        bmb.handle_armature_pose(
            None,
            {"action": "create_humanoid", "name": "StuntDouble", "location": [1.2, 0.0, 0.0], "pose_preset": "standing"},
        )
        bmb.handle_collection_crud(None, {"action": "update", "name": "Char_StuntDouble", "hide_render": True})
        cam = self.make_camera("CamOP", loc=(0.0, -6.0, 1.2), look_at=(0.0, 0.0, 1.0))
        sc = bpy.context.scene
        sc.camera = cam
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 160, 90, 100
        bpy.context.view_layer.update()
        return cam

    # ---- BUG-01 --------------------------------------------------------
    def test_bug01_material_update_preserves_direct_gltf_orm_links(self):
        mat = bpy.data.materials.new("Mat_RooftopDeck_ORM")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        nt.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
        nt.links.new(sep.outputs["Blue"], bsdf.inputs["Metallic"])

        bmb.handle_material_crud(
            None,
            {"action": "update", "name": mat.name, "roughness": 0.42, "metallic": 0.33},
        )
        res = bmb.handle_material_crud(None, {"action": "read", "name": mat.name})
        self.assertIn("Roughness", res["bsdf"]["linked_inputs"])
        self.assertIn("Metallic", res["bsdf"]["linked_inputs"])

        for sock_name, channel, expected in (("Roughness", "Green", 0.42), ("Metallic", "Blue", 0.33)):
            sock = bsdf.inputs[sock_name]
            self.assertTrue(sock.is_linked, sock_name)
            link = sock.links[0]
            node = link.from_node
            self.assertEqual(node.type, "MATH", sock_name)
            self.assertEqual(node.operation, "MULTIPLY", sock_name)
            self.assertTrue(node.use_clamp, sock_name)
            self.assertTrue(node.get("mcp_added_node"), sock_name)
            self.assertEqual(link.from_socket, node.outputs[0])
            src_links = [inp for inp in list(node.inputs)[:2] if inp.is_linked]
            unlinked = [inp for inp in list(node.inputs)[:2] if not inp.is_linked]
            self.assertEqual(len(src_links), 1, sock_name)
            self.assertEqual(src_links[0].links[0].from_node, sep, sock_name)
            self.assertEqual(src_links[0].links[0].from_socket, sep.outputs[channel], sock_name)
            self.assertEqual(len(unlinked), 1, sock_name)
            self.assertAlmostEqual(float(unlinked[0].default_value), expected, places=6)

        nodes_before = len(nt.nodes)
        bmb.handle_material_crud(None, {"action": "update", "name": mat.name, "roughness": 0.77})
        self.assertEqual(len(nt.nodes), nodes_before, "repeated scalar updates must not accumulate Math nodes")
        rnode = bsdf.inputs["Roughness"].links[0].from_node
        unlinked = [inp for inp in list(rnode.inputs)[:2] if not inp.is_linked]
        self.assertEqual(len(unlinked), 1)
        self.assertAlmostEqual(float(unlinked[0].default_value), 0.77, places=6)

        # Non-scalar Base Color behavior stays intact: tuple updates do not insert Math helpers.
        math_before = {n.as_pointer() for n in nt.nodes if n.type == "MATH"}
        bmb.handle_material_crud(None, {"action": "update", "name": mat.name, "base_color": [0.1, 0.2, 0.3, 1.0]})
        math_after = {n.as_pointer() for n in nt.nodes if n.type == "MATH"}
        self.assertEqual(math_after, math_before)
        self.assertAlmostEqual(float(bsdf.inputs["Base Color"].default_value[0]), 0.1, places=5)

    # ---- BUG-02 --------------------------------------------------------
    def test_bug02_orbit_to_crane_bakes_orbit_world_path_and_continuity(self):
        cam = self.make_camera("Cam_Hero")
        self.animate("Cam_Hero", "dolly", 1, 12, amount=1.0, handheld_strength=0.0)
        self.animate("Cam_Hero", "truck", 13, 24, amount=1.0, handheld_strength=0.0)
        self.animate(
            "Cam_Hero",
            "orbit",
            25,
            36,
            target=[0.0, 0.0, 1.2],
            angle_deg=60.0,
            handheld_strength=0.0,
        )
        arc_before = self.sample_world(cam, list(range(25, 37)))
        self.assertGreater((arc_before[36] - arc_before[25]).length, 1.0)

        self.animate("Cam_Hero", "crane", 37, 48, amount=1.2, handheld_strength=0.0)
        self.assertEqual([o.name for o in bpy.data.objects if o.name.startswith("_mcp_orbit_")], [])

        arc_after = self.sample_world(cam, list(range(25, 37)))
        max_err = max((arc_after[f] - arc_before[f]).length for f in arc_before)
        self.assertLess(max_err, 1e-4, f"orbit arc drifted by {max_err}")
        self.assertGreater((arc_after[36] - arc_after[25]).length, 1.0, "orbit collapsed to a point")

        post = self.sample_world(cam, [36, 37])
        step = (post[37] - post[36]).length
        self.assertLess(step, 0.05, f"orbit->crane 1-frame teleport {step:.4f}m")

    # ---- BUG-03 --------------------------------------------------------
    def test_bug03_disjoint_handheld_noise_survives_chained_motion(self):
        cam = self.make_camera("Cam_Noise", loc=(4.0, -6.0, 3.0))
        self.animate("Cam_Noise", "dolly", 1, 12, amount=1.0, handheld_strength=0.05)
        noisy_before = self.sample_world(cam, [1, 6, 12])

        self.animate("Cam_Noise", "truck", 13, 24, amount=1.0, handheld_strength=0.0)
        noisy_after = self.sample_world(cam, [1, 6, 12])
        max_delta = max((noisy_after[f] - noisy_before[f]).length for f in noisy_before)
        self.assertLess(max_delta, 1e-5, f"earlier segment handheld noise changed by {max_delta}")

        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam.animation_data)
        loc_mods = [
            m
            for fc in cb.fcurves
            if fc.data_path == "location"
            for m in fc.modifiers
            if m.type == "NOISE" and (m.name == "_mcp_handheld" or m.name.startswith("_mcp_handheld."))
        ]
        self.assertEqual(len(loc_mods), 3, "segment 1 handheld modifier should remain on all 3 location curves")
        for m in loc_mods:
            self.assertTrue(m.use_restricted_range)
            self.assertAlmostEqual(float(m.frame_start), 1.0, places=4)
            self.assertAlmostEqual(float(m.frame_end), 12.0, places=4)
            self.assertAlmostEqual(float(m.strength), 0.05, places=4)

        # Overwriting the same range with handheld_strength=0 removes that segment's noise.
        self.animate("Cam_Noise", "dolly", 1, 12, amount=1.0, handheld_strength=0.0)
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam.animation_data)
        remaining = [
            m.name
            for fc in cb.fcurves
            if fc.data_path == "location"
            for m in fc.modifiers
            if m.type == "NOISE" and (m.name == "_mcp_handheld" or m.name.startswith("_mcp_handheld."))
        ]
        self.assertEqual(remaining, [])

    # ---- BUG-04 --------------------------------------------------------
    def test_bug04_openpose_excludes_hidden_collection_armature(self):
        self.make_hidden_character_scene()
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "CamOP",
                "passes": ["openpose"],
                "frame": 1,
                "output_dir": str(self.tmp / "op_hidden_col"),
                "return_image": False,
            },
        )
        data = json.loads(Path(res["files"]["openpose_json"]).read_text(encoding="utf-8"))
        arms = [p["armature"] for p in data["people"]]
        self.assertIn("Hero_Rig", arms)
        self.assertNotIn("StuntDouble_Rig", arms, arms)

    # ---- BUG-05 --------------------------------------------------------
    def test_bug05_silhouette_mask_excludes_hidden_collection_armature(self):
        self.make_hidden_character_scene()
        res = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "CamOP",
                "passes": ["silhouette_mask"],
                "frame": 1,
                "samples": 2,
                "output_dir": str(self.tmp / "sil_hidden_col"),
                "return_image": False,
            },
        )
        masks = res["files"]["silhouette_mask"]
        self.assertIn("Hero", masks)
        self.assertNotIn("StuntDouble", masks, masks)
        self.assertFalse((self.tmp / "sil_hidden_col" / "masks" / "StuntDouble").exists())
        manifest = json.loads(Path(res["manifest_path"]).read_text(encoding="utf-8"))
        self.assertNotIn("StuntDouble_Rig", [c["armature"] for c in manifest["characters"]])

    # ---- BUG-06 --------------------------------------------------------
    def test_bug06_save_file_honors_compress_and_rejects_conflict(self):
        plain = self.tmp / "plain.blend"
        comp = self.tmp / "compressed.blend"
        alias_plain = self.tmp / "alias_plain.blend"
        conflict = self.tmp / "conflict.blend"

        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(plain), "compress": False})
        self.assertTrue(plain.read_bytes().startswith(b"BLENDER"), plain.read_bytes()[:8])

        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(comp), "compress": True})
        self.assertTrue(comp.read_bytes().startswith(bytes.fromhex("28b52ffd")), comp.read_bytes()[:8])

        bmb.handle_scene_manage(
            None, {"action": "save_file", "filepath": str(alias_plain), "use_save_compress": False}
        )
        self.assertTrue(alias_plain.read_bytes().startswith(b"BLENDER"), alias_plain.read_bytes()[:8])

        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_scene_manage,
            None,
            {
                "action": "save_file",
                "filepath": str(conflict),
                "compress": False,
                "use_save_compress": True,
            },
        )
        self.assertFalse(conflict.exists())

    # ---- BUG-07 --------------------------------------------------------
    def test_bug07_vse_save_recomputes_absolute_strips_after_relative_remap(self):
        assets = self.tmp / "assets"
        png = assets / "shot2_0001.png"
        wav = assets / "bgm.wav"
        write_png(png)
        write_wav(wav)

        work = self.tmp / "repro_vse_work.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(work), "compress": False})
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": "Edit_Repro",
                "fps": 24,
                "fps_base": 1.001,
                "resolution_x": 640,
                "resolution_y": 360,
                "resolution_percentage": 50,
                "frame_start": 1,
                "frame_end": 12,
                "frame_current": 1,
                "reset": True,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "Edit_Repro",
                "items": [
                    {
                        "filepath": str(png),
                        "name": "ShotA",
                        "kind": "image_sequence",
                        "frame_count": 1,
                        "duration_frames": 5,
                        "channel": 1,
                        "timeline_start": 1,
                    }
                ],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "audio",
                "scene_name": "Edit_Repro",
                "items": [
                    {
                        "filepath": str(wav),
                        "name": "BGM",
                        "channel": 7,
                        "timeline_start": 1,
                        "duration_frames": 12,
                        "volume": 0.5,
                    }
                ],
            },
        )
        out_blend = self.tmp / "repro_vse.blend"
        sv = bmb.handle_vse_edit(
            None,
            {
                "action": "save",
                "scene_name": "Edit_Repro",
                "filepath": str(out_blend),
                "make_relative": True,
            },
        )
        self.assertTrue(out_blend.exists())
        self.assertTrue(sv["media"])
        self.assertTrue(all(m["relative"] for m in sv["media"]), sv["media"])
        self.assertEqual(sv["absolute_strips"], [])
        self.assertEqual(
            sv["absolute_strips"],
            [m["strip"] for m in sv["media"] if not m["relative"]],
        )

    # ---- BUG-08 --------------------------------------------------------
    def test_bug08_sequence_resolves_cut_cameras_when_camera_name_omitted(self):
        bmb.handle_object_create(
            None,
            {"kind": "CAMERA", "name": "CamA", "location": [4.0, -6.0, 3.0], "look_at": [0.0, 0.0, 1.0]},
        )
        bmb.handle_object_create(
            None,
            {"kind": "CAMERA", "name": "CamB", "location": [-4.0, -6.0, 3.0], "look_at": [0.0, 0.0, 1.0]},
        )
        bmb.handle_object_create(
            None,
            {"kind": "MESH", "primitive": "CUBE", "name": "StageBlock", "location": [0.0, 0.0, 1.0], "size": 1.5},
        )
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "CutA", "frame": 1, "camera_name": "CamA"}
        )
        bmb.handle_camera_timeline(
            None, {"action": "cut_manage", "op": "create", "cut_name": "CutB", "frame": 10, "camera_name": "CamB"}
        )
        sc = bpy.context.scene
        sc.camera = bpy.data.objects["CamA"]
        sc.frame_start, sc.frame_end, sc.frame_current = 1, 24, 1
        bmb.handle_scene_manage(
            None,
            {
                "action": "update_settings",
                "resolution_x": 160,
                "resolution_y": 90,
                "resolution_percentage": 100,
                "render_engine": "BLENDER_WORKBENCH",
            },
        )
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

        def run_sequence(out_name, frames, **extra):
            params = {
                "mode": "sequence",
                "frame_start": frames[0],
                "frame_end": frames[1],
                "frame_step": 9,
                "passes": ["beauty"],
                "engine": "BLENDER_WORKBENCH",
                "output_dir": str(self.tmp / out_name),
                "return_image": False,
            }
            params.update(extra)
            res = bmb.handle_render_capture(self.bridge, params)
            self.assertEqual(res["status"], "running", res)
            deadline = 120.0
            import time

            started = time.monotonic()
            while self.bridge.is_job_active():
                self.assertLess(time.monotonic() - started, deadline, f"sequence job timed out: {out_name}")
                self.bridge.pump(20.0)
            manifest = json.loads((self.tmp / out_name / "shot_manifest.json").read_text(encoding="utf-8"))
            return manifest

        manifest = run_sequence("seq_cuts", [1, 19])
        self.assertEqual(manifest["camera_name"], "CamA")
        cams = [entry["camera"] for entry in manifest["camera_trajectory"]]
        self.assertEqual(cams, ["CamA", "CamB", "CamB"], manifest["camera_trajectory"])
        self.assertEqual(manifest["cut_cameras"], {"1": "CamA", "10": "CamB", "19": "CamB"})

        explicit = run_sequence("seq_explicit", [1, 10], camera_name="CamA")
        self.assertEqual(explicit["camera_name"], "CamA")
        self.assertEqual([entry["camera"] for entry in explicit["camera_trajectory"]], ["CamA", "CamA"])

    # ---- BUG-09 --------------------------------------------------------
    def test_bug09_direct_execution_evicts_stale_preloaded_bridge_and_singleton(self):
        self.assertTrue(hasattr(bmb, "_prepare_direct_bridge_import"), "repo-precedence loader missing")
        stale_root = self.tmp / "stale_addon"
        fake_pkg = types.ModuleType("bridge")
        fake_pkg.__path__ = [str(stale_root / "bridge")]
        fake_pkg.__file__ = str(stale_root / "bridge" / "__init__.py")
        fake_transport = types.ModuleType("bridge.transport")
        fake_transport.__file__ = str(stale_root / "bridge" / "transport.py")

        calls = []

        class FakeStaleSingleton:
            stop_requested = False

            def stop(self):
                calls.append("stop")
                self.stop_requested = True

        fake_inst = FakeStaleSingleton()
        fake_holder = types.ModuleType("_rust_blender_mcp_bridge_singleton")
        fake_holder.instance = fake_inst

        saved_modules = {
            name: mod
            for name, mod in sys.modules.items()
            if name == "bridge" or name.startswith("bridge.") or name == "_rust_blender_mcp_bridge_singleton"
        }
        saved_path = list(sys.path)
        try:
            for name in list(sys.modules):
                if name == "bridge" or name.startswith("bridge.") or name == "_rust_blender_mcp_bridge_singleton":
                    sys.modules.pop(name, None)
            sys.modules["bridge"] = fake_pkg
            sys.modules["bridge.transport"] = fake_transport
            sys.modules["_rust_blender_mcp_bridge_singleton"] = fake_holder

            bmb._prepare_direct_bridge_import(PYTHON_DIR)

            self.assertIn("stop", calls, "stale singleton stop() was not called")
            self.assertNotIn(fake_pkg, list(sys.modules.values()))
            self.assertNotIn(fake_transport, list(sys.modules.values()))
            self.assertIsNot(sys.modules.get("bridge"), fake_pkg)
            real_pkg = sys.modules.get("bridge")
            self.assertIsNotNone(real_pkg)
            self.assertTrue(
                os.path.realpath(real_pkg.__file__).startswith(os.path.realpath(PYTHON_DIR) + os.sep),
                real_pkg.__file__,
            )
            real_transport = importlib.import_module("bridge.transport")
            self.assertTrue(
                os.path.realpath(real_transport.__file__).startswith(os.path.realpath(PYTHON_DIR) + os.sep),
                real_transport.__file__,
            )
            self.assertIsNot(getattr(sys.modules.get("_rust_blender_mcp_bridge_singleton"), "instance", None), fake_inst)
            self.assertEqual(os.path.realpath(sys.path[0]), os.path.realpath(PYTHON_DIR))
        finally:
            for name in list(sys.modules):
                if name == "bridge" or name.startswith("bridge.") or name == "_rust_blender_mcp_bridge_singleton":
                    sys.modules.pop(name, None)
            sys.modules.update(saved_modules)
            sys.path[:] = saved_path


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave5NeoSeoulFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
