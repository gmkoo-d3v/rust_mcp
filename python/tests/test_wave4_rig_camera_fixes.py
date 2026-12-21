"""Wave 4 Batch 1 regression suite: rigging, live IK, camera framing, orbit ownership, helper cleanup.

Covers 16 run-proven bugs:
 1. equip_outfit(bind_mode="bone") default body guard
 2. equip_outfit shared mesh isolation + rollback orphan cleanup
 3. object_update placements/duplicates strip mcp_outfit tags
 4. equip_outfit local outfit_collection companion cleanup
 5. reset_pose(pose_preset=...) pre-validates bones
 6. set_ik(use_tail=False) head error + ancestor bake chain
 7. project_joints_2d(frame=...) restores frame/subframe
 8. orbit helper ownership tagging + safe cleanup
 9. frame_shot detaches orbit parent/constraint (atomic)
10. frame_shot ORTHO/PERSP ultrawide + portrait fit
11. animate_camera easing only rewrites target data paths
12. animate_camera preserves frame_subframe and active camera
13. frame_shot numeric focus clears stale focus_object
14. animate_camera orbit validates target before creating helpers
15. delete_keyframe bad data_path + bounded frame ints
16. object_delete cleans up orphaned orbit/IK helper empties

Run: blender.exe --background --factory-startup --python python/tests/test_wave4_rig_camera_fixes.py
"""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import bpy
from bpy_extras import anim_utils
from bpy_extras.object_utils import world_to_camera_view
import mathutils

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

from bridge import camera as bridge_camera  # noqa: E402
from bridge import objects as bridge_objects  # noqa: E402
from bridge import rig as bridge_rig  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402

BIG_FRAME = 2**62


class Wave4RigCameraFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave4_b1_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self.prev_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")

    def tearDown(self):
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
    def make_humanoid(self, name="Hero", **extra):
        params = {"action": "create_humanoid", "name": name}
        params.update(extra)
        return bridge_rig.handle_armature_pose(None, params)

    def make_cube(self, name, loc=(0.0, 0.0, 0.0), size=2.0):
        bridge_objects.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": name, "location": list(loc), "size": size}
        )
        return bpy.data.objects[name]

    def make_camera(self, name, loc=(0.0, -5.0, 1.5), look_at=None):
        params = {"kind": "CAMERA", "name": name, "location": list(loc)}
        if look_at is not None:
            params["look_at"] = list(look_at)
        bridge_objects.handle_object_create(None, params)
        return bpy.data.objects[name]

    def make_simple_rig(self, name="SimpleRig", bone="Bone"):
        arm_data = bpy.data.armatures.new(name + "Data")
        rig = bpy.data.objects.new(name, arm_data)
        bpy.context.scene.collection.objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        eb = arm_data.edit_bones.new(bone)
        eb.head = (0.0, 0.0, 0.0)
        eb.tail = (0.0, 0.0, 1.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        return rig

    def assert_bridge_error(self, code, fn, *args):
        with self.assertRaises(BridgeError) as cm:
            fn(*args)
        self.assertEqual(cm.exception.code, code, str(cm.exception))
        return cm.exception

    def equip_bone(self, rig_name, slot, outfit_names, bone="head", **extra):
        params = {
            "action": "equip_outfit",
            "armature_name": rig_name,
            "slot": slot,
            "outfit_objects": outfit_names,
            "bind_mode": "bone",
            "bone_name": bone,
        }
        params.update(extra)
        return bridge_rig.handle_armature_pose(None, params)

    def vg_snapshot(self, obj):
        out = []
        for vg in obj.vertex_groups:
            weights = {}
            for v in obj.data.vertices:
                for g in v.groups:
                    if g.group == vg.index:
                        weights[v.index] = g.weight
            out.append((vg.name, weights))
        return out

    # ---- 1. bone outfit must never target the default character body ----
    def test_01_equip_outfit_bone_rejects_default_body(self):
        self.make_humanoid("Actor")
        body = bpy.data.objects["Actor_Mesh"]
        groups_before = self.vg_snapshot(body)
        arm_mods_before = [m.name for m in body.modifiers if m.type == "ARMATURE"]
        self.assertTrue(groups_before, "humanoid body should start weighted")
        self.assertTrue(arm_mods_before)

        err = self.assert_bridge_error(
            "INVALID_PARAMS",
            bridge_rig.handle_armature_pose,
            None,
            {
                "action": "equip_outfit",
                "armature_name": "Actor_Rig",
                "slot": "hat",
                "outfit_objects": ["Actor_Mesh"],
                "bind_mode": "bone",
                "bone_name": "head",
            },
        )
        self.assertIn("body", err.message.lower())
        self.assertEqual(self.vg_snapshot(body), groups_before)
        self.assertEqual([m.name for m in body.modifiers if m.type == "ARMATURE"], arm_mods_before)
        self.assertNotIn("mcp_outfit_slot", body.keys())

        bridge_objects.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "Hat", "location": [0.0, 0.0, 1.8], "size": 0.2}
        )
        self.equip_bone("Actor_Rig", "hat", ["Hat"])
        self.assertIn("Actor_Mesh", bpy.data.objects)
        self.assertEqual(self.vg_snapshot(body), groups_before)

    # ---- 2. shared outfit mesh isolation + rollback orphan cleanup ----
    def test_02_equip_outfit_bone_isolates_shared_mesh_and_rolls_back(self):
        self.make_humanoid("Shared")
        src = self.make_cube("SharedA", loc=(0.0, 0.0, 1.8), size=0.3)
        vg = src.vertex_groups.new(name="head")
        vg.add(list(range(len(src.data.vertices))), 1.0, "REPLACE")
        shared_b = src.copy()
        shared_b.name = "SharedB"
        bpy.context.scene.collection.objects.link(shared_b)
        self.assertEqual(src.data.users, 2)
        before_groups = self.vg_snapshot(src)
        before_data = src.data

        self.equip_bone("Shared_Rig", "hat", ["SharedB"])
        self.assertIsNot(src.data, shared_b.data, "linked mesh data must be isolated before mutation")
        self.assertEqual(self.vg_snapshot(src), before_groups)
        self.assertEqual(before_data.users, 1)
        self.assertIn("head", src.vertex_groups)
        # Equipped copy has an isolated copy of the data and the head group stripped in bone mode.
        self.assertNotIn("head", [g.name for g in shared_b.vertex_groups])

        # Rollback after partial failure must restore shared data and remove orphan copies.
        self.make_humanoid("Rollback")
        r1 = self.make_cube("RollA", loc=(0.0, 0.0, 1.8), size=0.3)
        r1.vertex_groups.new(name="head").add(list(range(len(r1.data.vertices))), 1.0, "REPLACE")
        r2 = r1.copy()
        r2.name = "RollB"
        bpy.context.scene.collection.objects.link(r2)
        self.assertEqual(r1.data.users, 2)
        mesh_ptrs_before = {m.as_pointer() for m in bpy.data.meshes}
        groups_before_r1 = self.vg_snapshot(r1)
        groups_before_r2 = self.vg_snapshot(r2)
        orig_commit = bridge_rig._commit_outfit_bone
        calls = {"n": 0}

        def flaky(o, rig, bone_name, bone_names):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("synthetic commit failure")
            return orig_commit(o, rig, bone_name, bone_names)

        with mock.patch.object(bridge_rig, "_commit_outfit_bone", side_effect=flaky):
            self.assert_bridge_error(
                "CONTEXT_ERROR",
                bridge_rig.handle_armature_pose,
                None,
                {
                    "action": "equip_outfit",
                    "armature_name": "Rollback_Rig",
                    "slot": "hat",
                    "outfit_objects": ["RollA", "RollB"],
                    "bind_mode": "bone",
                    "bone_name": "head",
                },
            )
        self.assertIs(r1.data, r2.data, "rollback must restore the original shared mesh datablock")
        self.assertEqual(r1.data.users, 2)
        self.assertEqual(self.vg_snapshot(r1), groups_before_r1)
        self.assertEqual(self.vg_snapshot(r2), groups_before_r2)
        self.assertEqual({m.as_pointer() for m in bpy.data.meshes}, mesh_ptrs_before)
        self.assertNotIn("mcp_outfit_slot", r1.keys())
        self.assertNotIn("mcp_outfit_slot", r2.keys())

    # ---- 3. detached placement/duplicate copies drop outfit ownership tags ----
    def test_03_detached_copies_drop_outfit_tags_and_survive_replacement(self):
        self.make_humanoid("TagHero")
        self.make_cube("H1", loc=(0.0, 0.0, 1.8), size=0.3)
        self.equip_bone("TagHero_Rig", "hat", ["H1"])
        h1 = bpy.data.objects["H1"]
        self.assertEqual(h1.get("mcp_outfit_slot"), "hat")
        self.assertEqual(h1.get("mcp_outfit_owner"), "TagHero_Rig")

        bridge_objects.handle_object_update(
            None, {"name": "H1", "placements": [{"location": [2.0, 0.0, 1.0], "name": "Shelf"}]}
        )
        shelf = bpy.data.objects["Shelf"]
        self.assertNotIn("mcp_outfit_slot", shelf.keys())
        self.assertNotIn("mcp_outfit_owner", shelf.keys())

        self.make_cube("H2", loc=(0.0, 0.0, 1.8), size=0.3)
        self.equip_bone("TagHero_Rig", "hat", ["H2"], replace_existing=True)
        self.assertIn("Shelf", bpy.data.objects, "detached placement copy must survive slot replacement")
        self.assertNotIn("H1", bpy.data.objects)

        bridge_objects.handle_object_update(
            None, {"name": "H2", "duplicate_mode": "COPY", "count": 1}
        )
        dup = bpy.data.objects["H2.001"]
        self.assertNotIn("mcp_outfit_slot", dup.keys())
        self.assertNotIn("mcp_outfit_owner", dup.keys())
        self.make_cube("H3", loc=(0.0, 0.0, 1.8), size=0.3)
        self.equip_bone("TagHero_Rig", "hat", ["H3"], replace_existing=True)
        self.assertIn("H2.001", bpy.data.objects, "independent COPY duplicate must survive replacement")

    # ---- 4. local outfit_collection companions are tagged and replaced ----
    def test_04_local_outfit_collection_companion_cleanup(self):
        self.make_humanoid("CompHero")
        bridge_objects.handle_collection_crud(None, {"action": "create", "name": "Outfit_Local"})
        bridge_objects.handle_object_create(
            None,
            {"kind": "MESH", "primitive": "CUBE", "name": "LocalMesh", "location": [0.0, 0.0, 1.2], "size": 0.3, "collection": "Outfit_Local"},
        )
        bridge_objects.handle_object_create(
            None,
            {"kind": "EMPTY", "name": "LocalHelper", "location": [0.0, 0.0, 1.2], "collection": "Outfit_Local"},
        )
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "equip_outfit",
                "armature_name": "CompHero_Rig",
                "slot": "chest",
                "outfit_collection": "Outfit_Local",
                "bind_mode": "weights",
            },
        )
        helper = bpy.data.objects["LocalHelper"]
        self.assertEqual(helper.get("mcp_outfit_slot"), "chest")
        self.assertEqual(helper.get("mcp_outfit_owner"), "CompHero_Rig")

        self.make_cube("LocalMesh2", loc=(0.0, 0.0, 1.2), size=0.3)
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "equip_outfit",
                "armature_name": "CompHero_Rig",
                "slot": "chest",
                "outfit_objects": ["LocalMesh2"],
                "bind_mode": "weights",
                "replace_existing": True,
            },
        )
        self.assertNotIn("LocalMesh", bpy.data.objects)
        self.assertNotIn("LocalHelper", bpy.data.objects, "local companion helper leaked after replacement")
        self.assertNotIn("Outfit_Local", bpy.data.collections, "emptied local outfit collection leaked")

    # ---- 5. reset_pose preset validates bones before mutating ----
    def test_05_reset_pose_preset_validates_missing_bones_before_mutating(self):
        rig = self.make_simple_rig("PresetRig")
        pb = rig.pose.bones["Bone"]
        q_before = pb.rotation_quaternion.copy()
        pb.rotation_quaternion = mathutils.Euler((0.6, 0.2, -0.3), "XYZ").to_quaternion()
        posed = pb.rotation_quaternion.copy()
        self.assertGreater(posed.rotation_difference(q_before).angle, 0.1)

        err = self.assert_bridge_error(
            "INVALID_PARAMS",
            bridge_rig.handle_armature_pose,
            None,
            {"action": "reset_pose", "armature_name": "PresetRig", "pose_preset": "a_pose"},
        )
        self.assertIn("upper_arm.L", err.message)
        bpy.context.view_layer.update()
        self.assertAlmostEqual(pb.rotation_quaternion.rotation_difference(posed).angle, 0.0, places=5)

        bridge_rig.handle_armature_pose(None, {"action": "reset_pose", "armature_name": "PresetRig"})
        bpy.context.view_layer.update()
        self.assertAlmostEqual(pb.rotation_quaternion.angle, 0.0, places=5)

    # ---- 6. set_ik(use_tail=False) head error + ancestor bake ----
    def test_06_set_ik_use_tail_false_bakes_ancestors_and_measures_head(self):
        self.make_humanoid("IkLive")
        self.make_humanoid("IkBake")
        target = [0.45, -0.25, 1.05]
        live = bridge_rig.handle_armature_pose(
            None,
            {
                "action": "set_ik",
                "armature_name": "IkLive_Rig",
                "bone_name": "hand.L",
                "target": target,
                "chain_length": 2,
                "use_tail": False,
                "keep_constraint": True,
            },
        )
        baked = bridge_rig.handle_armature_pose(
            None,
            {
                "action": "set_ik",
                "armature_name": "IkBake_Rig",
                "bone_name": "hand.L",
                "target": target,
                "chain_length": 2,
                "use_tail": False,
                "keep_constraint": False,
            },
        )
        bpy.context.view_layer.update()
        rig_l, rig_b = bpy.data.objects["IkLive_Rig"], bpy.data.objects["IkBake_Rig"]
        head_l = rig_l.matrix_world @ rig_l.pose.bones["hand.L"].head
        head_b = rig_b.matrix_world @ rig_b.pose.bones["hand.L"].head
        self.assertLess(live["target_error"], 1e-3, live)
        self.assertLess(baked["target_error"], 1e-3, baked)
        self.assertLess((head_b - mathutils.Vector(target)).length, 1e-3)
        self.assertLess((head_b - head_l).length, 1e-3, "bake must preserve the live head solve")
        tail_l = rig_l.matrix_world @ rig_l.pose.bones["upper_arm.L"].tail
        tail_b = rig_b.matrix_world @ rig_b.pose.bones["upper_arm.L"].tail
        self.assertLess((tail_b - tail_l).length, 1e-3, "bake dropped the animated upper-arm ancestor")
        self.assertIn("upper_arm.L", baked["chain"])
        self.assertIn("forearm.L", baked["chain"])
        self.assertNotIn("hand.L", baked["chain"])

    # ---- 7. project_joints_2d restores scene frame/subframe ----
    def test_07_project_joints_2d_restores_frame_and_subframe(self):
        self.make_humanoid("Proj")
        cam = self.make_camera("ProjCam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        sc = bpy.context.scene
        sc.camera = cam
        sc.frame_set(3, subframe=0.25)
        res = bridge_rig.handle_armature_pose(
            None,
            {"action": "project_joints_2d", "armature_name": "Proj_Rig", "camera_name": "ProjCam", "frame": 10},
        )
        self.assertEqual(res["frame"], 10)
        self.assertEqual(sc.frame_current, 3)
        self.assertAlmostEqual(sc.frame_subframe, 0.25, places=5)

    # ---- 8. orbit helper ownership ----
    def test_08_orbit_helpers_tagged_and_user_meshes_survive_non_orbit_motion(self):
        self.make_camera("ShotA", loc=(0.0, -5.0, 1.5))
        for nm in ("_mcp_orbit_pivot_ShotA", "_mcp_orbit_target_ShotA"):
            bridge_objects.handle_object_create(
                None, {"kind": "MESH", "primitive": "CUBE", "name": nm, "location": [0.0, 0.0, 0.0], "size": 0.1}
            )
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "ShotA", "motion": "dolly", "amount": 1.0, "start_frame": 1, "end_frame": 10},
        )
        for nm in ("_mcp_orbit_pivot_ShotA", "_mcp_orbit_target_ShotA"):
            self.assertIn(nm, bpy.data.objects)
            self.assertEqual(bpy.data.objects[nm].type, "MESH")

        self.make_camera("CamB", loc=(0.0, -5.0, 1.5))
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "CamB", "motion": "orbit", "target": [0.0, 0.0, 1.0], "angle_deg": 20.0, "start_frame": 1, "end_frame": 10},
        )
        piv, tgt = bpy.data.objects["_mcp_orbit_pivot_CamB"], bpy.data.objects["_mcp_orbit_target_CamB"]
        self.assertEqual(piv.type, "EMPTY")
        self.assertEqual(tgt.type, "EMPTY")
        self.assertEqual(piv.get("mcp_orbit_helper"), "CamB")
        self.assertEqual(tgt.get("mcp_orbit_helper"), "CamB")
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "CamB", "motion": "dolly", "amount": 1.0, "start_frame": 1, "end_frame": 10},
        )
        self.assertNotIn("_mcp_orbit_pivot_CamB", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_target_CamB", bpy.data.objects)

    # ---- 9. frame_shot detaches orbit and stays atomic ----
    def test_09_frame_shot_detaches_orbit_and_restores_on_error(self):
        cam = self.make_camera("OrbShot", loc=(0.0, -6.0, 1.5))
        cube = self.make_cube("OrbTarget", loc=(0.0, 0.0, 1.0), size=2.0)
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "OrbShot", "motion": "orbit", "target": [0.0, 0.0, 1.0], "angle_deg": 45.0, "start_frame": 1, "end_frame": 10},
        )
        self.assertIsNotNone(cam.parent)
        self.assertTrue(any(c.name == "MCP_ORBIT_TRACK" for c in cam.constraints))

        res = bridge_camera.handle_camera_timeline(
            None, {"action": "frame_shot", "camera_name": "OrbShot", "target_object": "OrbTarget", "shot_size": "full"}
        )
        self.assertTrue(res["camera"])
        bpy.context.view_layer.update()
        self.assertIsNone(cam.parent)
        self.assertFalse([c for c in cam.constraints if c.name == "MCP_ORBIT_TRACK"])
        self.assertNotIn("_mcp_orbit_pivot_OrbShot", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_target_OrbShot", bpy.data.objects)
        for corner in cube.bound_box:
            co = world_to_camera_view(bpy.context.scene, cam, cube.matrix_world @ mathutils.Vector(corner))
            self.assertTrue(-1e-4 <= co.x <= 1.0 + 1e-4 and -1e-4 <= co.y <= 1.0 + 1e-4 and co.z > 0.0, co)

        # Re-create orbit and force a failure after detachment; state must roll back atomically.
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "OrbShot", "motion": "orbit", "target": [0.0, 0.0, 1.0], "angle_deg": 30.0, "start_frame": 1, "end_frame": 10},
        )
        bpy.context.view_layer.update()
        prev_parent = cam.parent
        prev_loc = cam.matrix_world.translation.copy()
        prev_rot = cam.matrix_world.to_quaternion()
        prev_track = [c for c in cam.constraints if c.name == "MCP_ORBIT_TRACK"]
        self.assertIsNotNone(prev_parent)
        self.assertEqual(len(prev_track), 1)
        prev_target = prev_track[0].target
        with mock.patch.object(bridge_camera, "_aim_world_dir", side_effect=RuntimeError("synthetic aim failure")):
            with self.assertRaises(RuntimeError):
                bridge_camera.handle_camera_timeline(
                    None, {"action": "frame_shot", "camera_name": "OrbShot", "target_object": "OrbTarget", "shot_size": "full"}
                )
        bpy.context.view_layer.update()
        self.assertIs(cam.parent, prev_parent)
        self.assertLess((cam.matrix_world.translation - prev_loc).length, 1e-4)
        self.assertLess(cam.matrix_world.to_quaternion().rotation_difference(prev_rot).angle, 1e-4)
        restored = [c for c in cam.constraints if c.name == "MCP_ORBIT_TRACK"]
        self.assertEqual(len(restored), 1)
        self.assertIs(restored[0].target, prev_target)
        self.assertIn("_mcp_orbit_pivot_OrbShot", bpy.data.objects)
        self.assertIn("_mcp_orbit_target_OrbShot", bpy.data.objects)

    # ---- 10. frame_shot fits ultrawide/portrait ORTHO and PERSP ----
    def test_10_frame_shot_fits_ultrawide_and_portrait_frames(self):
        cam = self.make_camera("FitCam", loc=(0.0, -6.0, 1.5))
        cube = self.make_cube("FitCube", loc=(0.0, 0.0, 1.0), size=2.0)
        sc = bpy.context.scene
        cases = [
            (1200, 800, "PERSP", "AUTO"),
            (2560, 1080, "PERSP", "AUTO"),
            (1080, 1920, "PERSP", "AUTO"),
            (1200, 800, "ORTHO", "AUTO"),
            (1080, 1920, "ORTHO", "AUTO"),
            (360, 640, "ORTHO", "AUTO"),
            (2560, 1080, "ORTHO", "HORIZONTAL"),
            (1080, 1920, "ORTHO", "VERTICAL"),
            (1080, 1920, "ORTHO", "HORIZONTAL"),
            (2560, 1080, "ORTHO", "VERTICAL"),
        ]
        for res_x, res_y, cam_type, fit in cases:
            sc.render.resolution_x, sc.render.resolution_y = res_x, res_y
            cam.data.type = cam_type
            cam.data.sensor_fit = fit
            res = bridge_camera.handle_camera_timeline(
                None,
                {
                    "action": "frame_shot",
                    "camera_name": "FitCam",
                    "target_object": "FitCube",
                    "shot_size": "full",
                    "padding": 1.25,
                },
            )
            bpy.context.view_layer.update()
            for corner in cube.bound_box:
                co = world_to_camera_view(sc, cam, cube.matrix_world @ mathutils.Vector(corner))
                self.assertTrue(
                    -1e-4 <= co.x <= 1.0 + 1e-4 and -1e-4 <= co.y <= 1.0 + 1e-4 and co.z > 0.0,
                    f"{res_x}x{res_y} {cam_type} {fit} corner out of frame: {co} (ortho_scale={res.get('ortho_scale')})",
                )

    # ---- 11. easing only rewrites target data paths ----
    def test_11_animate_camera_easing_preserves_unrelated_fcurves(self):
        cam = self.make_camera("CurveCam", loc=(0.0, -5.0, 1.5), look_at=(0.0, 0.0, 0.0))
        sc = bpy.context.scene
        sc.frame_set(1)
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "CurveCam", "data_path": "scale", "value": [1.0, 1.0, 1.0], "frame": 1, "interpolation": "CONSTANT"}
        )
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "CurveCam", "data_path": "scale", "value": [3.0, 3.0, 3.0], "frame": 11, "interpolation": "CONSTANT"}
        )
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "CurveCam", "motion": "truck", "amount": 1.0, "easing": "LINEAR", "start_frame": 1, "end_frame": 11},
        )
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam.animation_data)
        self.assertIsNotNone(cb)
        for fc in cb.fcurves:
            if fc.data_path == "scale":
                for kp in fc.keyframe_points:
                    self.assertEqual(kp.interpolation, "CONSTANT", "unrelated scale interpolation was rewritten")
            elif fc.data_path == "location":
                for kp in fc.keyframe_points:
                    if abs(kp.co.x - 1.0) < 0.01 or abs(kp.co.x - 11.0) < 0.01:
                        self.assertEqual(kp.interpolation, "LINEAR")
        sc.frame_set(6)
        bpy.context.view_layer.update()
        self.assertAlmostEqual(cam.scale.x, 1.0, places=3, msg="CONSTANT scale was evaluated as linear")

    # ---- 12. animate_camera restores subframe and active camera ----
    def test_12_animate_camera_restores_subframe_and_active_camera(self):
        sc = bpy.context.scene
        cam = self.make_camera("SubCam", loc=(0.0, -5.0, 1.5), look_at=(0.0, 0.0, 0.0))
        sc.camera = cam
        sc.frame_set(7, subframe=0.375)
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "SubCam", "motion": "truck", "amount": 1.0, "start_frame": 7, "end_frame": 12},
        )
        self.assertEqual(sc.frame_current, 7)
        self.assertAlmostEqual(sc.frame_subframe, 0.375, places=5)

        manual = self.make_camera("ManualCam", loc=(0.0, -5.0, 1.5))
        still = self.make_camera("StillCam", loc=(1.0, -5.0, 1.5))
        other = self.make_camera("OtherCam", loc=(2.0, -5.0, 1.5))
        marker = sc.timeline_markers.new("CutStill", frame=8)
        marker.camera = still
        sc.frame_set(8)
        sc.camera = manual
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "OtherCam", "motion": "dolly", "amount": 1.0, "start_frame": 1, "end_frame": 12},
        )
        self.assertEqual(sc.frame_current, 8)
        self.assertIs(sc.camera, manual, "marker evaluation overwrote the active camera")

    # ---- 13. numeric focus clears stale focus_object ----
    def test_13_frame_shot_numeric_focus_clears_focus_object(self):
        cam = self.make_camera("DofCam", loc=(0.0, -5.0, 1.5))
        self.make_cube("DofTarget", loc=(0.0, 0.0, 1.0), size=2.0)
        bridge_objects.handle_object_create(None, {"kind": "EMPTY", "name": "Distant", "location": [0.0, 50.0, 1.0]})
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "frame_shot", "camera_name": "DofCam", "target_object": "DofTarget", "use_dof": True, "focus_object": "Distant"},
        )
        self.assertIs(cam.data.dof.focus_object, bpy.data.objects["Distant"])
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "frame_shot", "camera_name": "DofCam", "target_object": "DofTarget", "use_dof": True, "focus_distance": 4.0},
        )
        self.assertTrue(cam.data.dof.use_dof)
        self.assertIsNone(cam.data.dof.focus_object)
        self.assertAlmostEqual(cam.data.dof.focus_distance, 4.0, places=4)

    # ---- 14. orbit target validated before creating helpers ----
    def test_14_animate_camera_orbit_bad_target_is_invalid_params_and_leaks_nothing(self):
        cam = self.make_camera("OCam", loc=(0.0, -5.0, 1.5))
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bridge_camera.handle_camera_timeline,
            None,
            {"action": "animate_camera", "camera_name": "OCam", "motion": "orbit", "target": [1.0, 2.0], "start_frame": 1, "end_frame": 10},
        )
        self.assertNotIn("_mcp_orbit_pivot_OCam", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_target_OCam", bpy.data.objects)
        self.assertIsNone(cam.parent)

    # ---- 15. delete_keyframe bad data_path + bounded frame ints ----
    def test_15_delete_keyframe_bad_path_and_bounded_frames(self):
        cam = self.make_camera("KfCam", loc=(0.0, -5.0, 1.5))
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "KfCam", "data_path": "location", "frame": 1}
        )
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bridge_camera.handle_camera_timeline,
            None,
            {"action": "delete_keyframe", "object_name": "KfCam", "data_path": "nonexistent", "frame": 1},
        )

        self.make_humanoid("BoundHero")
        self.make_camera("BoundCam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        bad_calls = [
            (bridge_camera.handle_camera_timeline, {"action": "cut_manage", "op": "create", "cut_name": "BigCut", "frame": BIG_FRAME}),
            (bridge_camera.handle_camera_timeline, {"action": "cut_manage", "op": "create", "cut_name": "BigCut", "frame": -1_048_575}),
            (bridge_camera.handle_camera_timeline, {"action": "animate_camera", "camera_name": "KfCam", "motion": "dolly", "start_frame": BIG_FRAME, "end_frame": BIG_FRAME + 10}),
            (bridge_camera.handle_camera_timeline, {"action": "animate_camera", "camera_name": "KfCam", "motion": "dolly", "start_frame": 1, "end_frame": BIG_FRAME}),
            (bridge_camera.handle_camera_timeline, {"action": "animate_camera", "camera_name": "KfCam", "motion": "dolly", "start_frame": -1_048_575, "end_frame": 10}),
            (bridge_camera.handle_camera_timeline, {"action": "set_keyframe", "object_name": "KfCam", "data_path": "location", "frame": BIG_FRAME}),
            (bridge_camera.handle_camera_timeline, {"action": "delete_keyframe", "object_name": "KfCam", "data_path": "location", "frame": BIG_FRAME}),
            (bridge_rig.handle_armature_pose, {"action": "project_joints_2d", "armature_name": "BoundHero_Rig", "camera_name": "BoundCam", "frame": BIG_FRAME}),
            (bridge_rig.handle_armature_pose, {"action": "keyframe_pose", "armature_name": "BoundHero_Rig", "frame": BIG_FRAME}),
        ]
        for fn, params in bad_calls:
            self.assert_bridge_error("INVALID_PARAMS", fn, None, params)
        self.assertEqual(bpy.context.scene.frame_current, 1)

        # Exact bounds remain valid.
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "KfCam", "data_path": "location", "frame": 1_048_574}
        )
        bridge_camera.handle_camera_timeline(
            None, {"action": "delete_keyframe", "object_name": "KfCam", "data_path": "location", "frame": 1_048_574}
        )

    # ---- 16. object_delete cleans up orphaned MCP helpers ----
    def test_16_object_delete_cleans_orphaned_orbit_and_ik_helpers(self):
        self.make_camera("DelCam", loc=(0.0, -5.0, 1.5))
        bridge_camera.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "DelCam", "motion": "orbit", "target": [0.0, 0.0, 1.0], "angle_deg": 20.0, "start_frame": 1, "end_frame": 10},
        )
        self.assertIn("_mcp_orbit_pivot_DelCam", bpy.data.objects)
        self.assertIn("_mcp_orbit_target_DelCam", bpy.data.objects)
        bridge_objects.handle_object_delete(None, {"name": "DelCam"})
        self.assertNotIn("DelCam", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_pivot_DelCam", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_target_DelCam", bpy.data.objects)

        self.make_humanoid("DelIk")
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "DelIk_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
        )
        del_target = [c.target.name for c in bpy.data.objects["DelIk_Rig"].pose.bones["hand.R"].constraints if c.type == "IK"][0]
        self.assertIn(del_target, bpy.data.objects)
        bridge_objects.handle_object_delete(None, {"name": "DelIk_Rig"})
        self.assertNotIn(del_target, bpy.data.objects)

        self.make_humanoid("KeepIk")
        self.make_humanoid("DropIk", location=[3.0, 0.0, 0.0])
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "KeepIk_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
        )
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "DropIk_Rig", "bone_name": "hand.R", "target": [2.65, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
        )
        keep_tgt = [c.target.name for c in bpy.data.objects["KeepIk_Rig"].pose.bones["hand.R"].constraints if c.type == "IK"][0]
        drop_tgt = [c.target.name for c in bpy.data.objects["DropIk_Rig"].pose.bones["hand.R"].constraints if c.type == "IK"][0]
        self.assertNotEqual(keep_tgt, drop_tgt)
        bridge_objects.handle_object_delete(None, {"name": "DropIk_Rig"})
        self.assertNotIn(drop_tgt, bpy.data.objects)
        self.assertIn(keep_tgt, bpy.data.objects)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave4RigCameraFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
