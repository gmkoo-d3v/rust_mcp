"""Wave 7 Batch 3 regression suite: rigging, pose presets, mirroring, aiming, OpenPose occlusion.

Covers all 10 Batch 3 defects:
  1. equip_outfit(bind_mode="heat") resolves the default body and rejects equipping it
  2. a_pose/t_pose raise upper arms sideways instead of twisting around bone-local Y
  3. mirror_pose mirrors paired bone translation/scale and center-bone X translation
  4. render-hidden objects/collections do not occlude OpenPose joint rays
  5. shared collection membership does not exempt unrelated wall meshes from occlusion
  6. set_pose rejects unknown transform keys and empty transform objects
  7. set_pose honors pose_preset (validation, application, overrides, auto_key)
  8. aim_bone rejects singular rig matrices and zero-direction targets cleanly
  9. project_joints_2d honors singular armature_name and rejects conflicting/plural params

Run: blender.exe --background --factory-startup --python python/tests/test_wave7_batch3_fixes.py
"""
import math
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge import camera as bridge_camera  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402


class Wave7Batch3Fixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave7_b3_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        self.prev_instance = os.environ.get("BLENDER_MCP_INSTANCE_FILE")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")

    def tearDown(self):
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

    def assert_bridge_error(self, code, fn, params):
        with self.assertRaises(BridgeError) as cm:
            fn(None, params)
        self.assertEqual(cm.exception.code, code, cm.exception.message)
        return cm.exception

    def rig(self, action, **params):
        payload = {"action": action}
        payload.update(params)
        return bmb.handle_armature_pose(None, payload)

    def skeleton(self, arm_name):
        return {b["name"]: b for b in self.rig("read_skeleton", armature_name=arm_name)["bones"]}

    def make_camera(self, name="Cam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0)):
        bmb.handle_object_create(
            None, {"kind": "CAMERA", "name": name, "location": list(loc), "look_at": list(look_at)}
        )
        return bpy.data.objects[name]

    def occluded_count(self, arm_name="A_Rig", camera="Cam"):
        res = self.rig(
            "project_joints_2d",
            camera_name=camera,
            armature_names=[arm_name],
            format="COCO18",
        )
        person = next(p for p in res["people"] if p["armature"] == arm_name)
        return sum(1 for j in person["joints"] if j["occluded"])

    # ---- 1. heat binding body guard ----
    def test_01_equip_outfit_heat_protects_body(self):
        self.rig("create_humanoid", name="A")
        body = bpy.data.objects["A_Mesh"]
        groups_before = len(body.vertex_groups)
        mods_before = len([m for m in body.modifiers if m.type == "ARMATURE"])
        err = self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_armature_pose,
            {
                "action": "equip_outfit",
                "armature_name": "A_Rig",
                "slot": "Shirt",
                "bind_mode": "heat",
                "outfit_objects": ["A_Mesh"],
            },
        )
        self.assertIn("A_Mesh", err.message)
        self.assertIn("A_Mesh", bpy.data.objects)
        self.assertEqual(len(body.vertex_groups), groups_before)
        self.assertEqual(len([m for m in body.modifiers if m.type == "ARMATURE"]), mods_before)
        self.assertNotIn("mcp_outfit_slot", body.keys())

        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        res = self.rig(
            "equip_outfit",
            armature_name="A_Rig",
            slot="Shirt",
            bind_mode="bone",
            bone_name="chest",
            outfit_objects=["Cube"],
        )
        self.assertEqual(res["equipped"][0]["name"], "Cube")
        self.assertIn("A_Mesh", bpy.data.objects)
        self.assertEqual(self.rig("read_skeleton", armature_name="A_Rig")["armature"], "A_Rig")

    # ---- 2. A/T pose arm elevation ----
    def test_02_pose_presets_arm_elevation(self):
        self.rig("create_humanoid", name="A", pose_preset="t_pose")
        t = self.skeleton("A_Rig")
        ul, ur = t["upper_arm.L"]["world_head"], t["upper_arm.R"]["world_head"]
        hl, hr = t["hand.L"]["world_head"], t["hand.R"]["world_head"]
        self.assertGreater(hl[0], ul[0] + 0.45, (ul, hl))
        self.assertLess(hr[0], ur[0] - 0.45, (ur, hr))
        self.assertAlmostEqual(hl[2], ul[2], places=3)
        self.assertAlmostEqual(hr[2], ur[2], places=3)
        self.assertAlmostEqual(hl[0], -hr[0], places=4)

        self.rig("reset_pose", armature_name="A_Rig", pose_preset="a_pose")
        a = self.skeleton("A_Rig")
        ul, ur = a["upper_arm.L"]["world_head"], a["upper_arm.R"]["world_head"]
        hl, hr = a["hand.L"]["world_head"], a["hand.R"]["world_head"]
        self.assertGreater(hl[0], ul[0] + 0.25, (ul, hl))
        self.assertLess(hr[0], ur[0] - 0.25, (ur, hr))
        self.assertLess(hl[2], ul[2] - 0.2, (ul, hl))
        self.assertAlmostEqual(hl[0], -hr[0], places=4)
        self.assertLess(hl[0] - ul[0], t["hand.L"]["world_head"][0] - t["upper_arm.L"]["world_head"][0] - 0.1)

        self.rig("reset_pose", armature_name="A_Rig", pose_preset="standing")
        s = self.skeleton("A_Rig")
        self.assertLess(s["hand.L"]["world_head"][2], s["upper_arm.L"]["world_head"][2] - 0.5)
        self.rig("reset_pose", armature_name="A_Rig", pose_preset="sitting")
        sit = self.skeleton("A_Rig")
        self.assertAlmostEqual(sit["thigh.L"]["rotation_deg"][0], -85.0, places=2)
        self.rig("reset_pose", armature_name="A_Rig", pose_preset="walking_contact")
        walk = self.skeleton("A_Rig")
        self.assertAlmostEqual(walk["thigh.L"]["rotation_deg"][0], -22.0, places=2)
        self.assertAlmostEqual(walk["thigh.R"]["rotation_deg"][0], 20.0, places=2)

    # ---- 3. mirror_pose translation + scale + center bones ----
    def test_03_mirror_pose_mirrors_translation_scale_and_center_bones(self):
        self.rig("create_humanoid", name="M", pose_preset="standing")
        self.rig(
            "set_pose",
            armature_name="M_Rig",
            bones={
                "shoulder.L": {"rotation_deg": [10.0, 30.0, 20.0], "location": [0.15, 0.05, 0.0]},
                "root": {"location": [0.2, 0.0, 0.0]},
            },
        )
        rig = bpy.data.objects["M_Rig"]
        rig.pose.bones["shoulder.L"].scale = (1.2, 0.8, 1.1)
        bpy.context.view_layer.update()
        before = self.skeleton("M_Rig")
        self.assertAlmostEqual(before["root"]["world_head"][0], 0.2, places=5)
        lh = before["shoulder.L"]["world_head"]
        self.assertGreater(lh[0], 0.25)

        res = self.rig("mirror_pose", armature_name="M_Rig", side="L_TO_R")
        self.assertIn("shoulder.R", res["mirrored"])
        self.assertIn("root", res["mirrored"])
        after = self.skeleton("M_Rig")
        rh = after["shoulder.R"]["world_head"]
        self.assertLess(math.dist([-lh[0], lh[1], lh[2]], rh), 1e-4, (lh, rh))
        self.assertAlmostEqual(after["root"]["world_head"][0], -0.2, places=5)
        self.assertLess(math.dist(tuple(rig.pose.bones["shoulder.R"].scale), (1.2, 0.8, 1.1)), 1e-5)

        self.rig("mirror_pose", armature_name="M_Rig", side="R_TO_L")
        back = self.skeleton("M_Rig")
        self.assertLess(math.dist(back["shoulder.L"]["world_head"], lh), 1e-4)
        self.assertAlmostEqual(back["root"]["world_head"][0], 0.2, places=5)

    # ---- 4. render-hidden occluders skipped ----
    def test_04_openpose_ignores_render_hidden_occluders(self):
        self.rig("create_humanoid", name="A", pose_preset="standing")
        self.make_camera("Cam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        self.assertEqual(self.occluded_count(), 0)

        bmb.handle_object_create(
            None,
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "Wall",
                "collection": "Walls",
                "location": [0.0, -2.0, 1.0],
                "scale": [2.0, 0.1, 2.0],
            },
        )
        blocked = self.occluded_count()
        self.assertGreater(blocked, 0)

        bmb.handle_collection_crud(None, {"action": "update", "name": "Walls", "hide_render": True})
        self.assertEqual(self.occluded_count(), 0)

        bmb.handle_collection_crud(None, {"action": "update", "name": "Walls", "hide_render": False})
        self.assertEqual(self.occluded_count(), blocked)
        bpy.data.objects["Wall"].hide_render = True
        self.assertEqual(self.occluded_count(), 0)

        # Ancestor collection hide_render propagates to nested collections.
        wall = bpy.data.objects["Wall"]
        wall.hide_render = False
        inner = bpy.data.collections.new("NestedWalls")
        outer = bpy.data.collections.new("OuterWalls")
        bpy.context.scene.collection.children.link(outer)
        outer.children.link(inner)
        bpy.data.collections["Walls"].objects.unlink(wall)
        inner.objects.link(wall)
        outer.hide_render = True
        self.assertEqual(self.occluded_count(), 0)
        outer.hide_render = False
        self.assertEqual(self.occluded_count(), blocked)

    # ---- 5. shared collection must not exempt unrelated wall ----
    def test_05_openpose_shared_collection_does_not_exempt_wall(self):
        self.rig("create_humanoid", name="A", pose_preset="standing")
        self.make_camera("Cam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        bmb.handle_collection_crud(None, {"action": "create", "name": "Props"})
        bmb.handle_object_create(
            None,
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "Wall",
                "collection": "Props",
                "location": [0.0, -2.0, 1.0],
                "scale": [2.0, 0.1, 2.0],
            },
        )
        before = self.occluded_count()
        self.assertGreater(before, 0)
        bmb.handle_object_update(None, {"name": "A_Rig", "collection": "Props"})
        self.assertIn("Props", [c.name for c in bpy.data.objects["A_Rig"].users_collection])
        after = self.occluded_count()
        self.assertEqual(before, after)
        # Character body remains self-exempt after the collection move.
        bpy.data.objects["Wall"].hide_render = True
        self.assertEqual(self.occluded_count(), 0)

    # ---- 6. set_pose unknown/misspelled transform keys ----
    def test_06_set_pose_rejects_unknown_and_empty_transform_keys(self):
        self.rig("create_humanoid", name="A", pose_preset="standing")
        bad_maps = [
            {"head": {"rotaton_deg": [35.0, 0.0, 0.0]}},
            {"head": {}},
            {"head": {"rotation_deg": [10.0, 0.0, 0.0], "extra": 1}},
            {"head": {"location": [0.0, 0.1, 0.0], "scale": [1.0, 1.0, 1.0]}},
        ]
        for bones in bad_maps:
            with self.subTest(bones=bones):
                self.assert_bridge_error(
                    "INVALID_PARAMS",
                    bmb.handle_armature_pose,
                    {"action": "set_pose", "armature_name": "A_Rig", "bones": bones},
                )
                head = self.skeleton("A_Rig")["head"]
                for deg in head["rotation_deg"]:
                    self.assertAlmostEqual(deg, 0.0, places=5)

        res = self.rig(
            "set_pose",
            armature_name="A_Rig",
            bones={"head": {"rotation_deg": [10.0, 0.0, 0.0], "location": [0.0, 0.1, 0.0]}},
        )
        self.assertEqual(res["updated_bones"], ["head"])
        self.assertAlmostEqual(self.skeleton("A_Rig")["head"]["rotation_deg"][0], 10.0, places=2)
        res = self.rig("set_pose", armature_name="A_Rig", bones={"head": [20.0, 0.0, 0.0]})
        self.assertEqual(res["updated_bones"], ["head"])

    # ---- 7. set_pose pose_preset support ----
    def test_07_set_pose_applies_pose_preset_with_overrides_and_auto_key(self):
        self.rig("create_humanoid", name="P", pose_preset="standing")
        before = self.skeleton("P_Rig")
        self.assertGreater(abs(before["upper_arm.L"]["rotation_deg"][2]), 1.0)

        res = self.rig("set_pose", armature_name="P_Rig", pose_preset="sitting")
        self.assertIn("thigh.L", res["updated_bones"])
        self.assertIn("shin.L", res["updated_bones"])
        sit = self.skeleton("P_Rig")
        self.assertAlmostEqual(sit["thigh.L"]["rotation_deg"][0], -85.0, places=2)
        self.assertAlmostEqual(sit["upper_arm.L"]["rotation_deg"][2], 0.0, places=3)

        res = self.rig(
            "set_pose",
            armature_name="P_Rig",
            pose_preset="a_pose",
            bones={"upper_arm.L": [0.0, 0.0, -10.0]},
        )
        self.assertIn("upper_arm.L", res["updated_bones"])
        self.assertIn("upper_arm.R", res["updated_bones"])
        over = self.skeleton("P_Rig")
        self.assertAlmostEqual(over["thigh.L"]["rotation_deg"][0], 0.0, places=3)
        self.assertAlmostEqual(over["upper_arm.L"]["rotation_deg"][2], -10.0, places=2)
        self.assertAlmostEqual(over["upper_arm.R"]["rotation_deg"][2], 45.0, places=2)

        # Missing preset bones are rejected before mutation.
        arm_data = bpy.data.armatures.new("MiniData")
        mini = bpy.data.objects.new("Mini", arm_data)
        bpy.context.scene.collection.objects.link(mini)
        bpy.context.view_layer.objects.active = mini
        mini.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        eb = arm_data.edit_bones.new("Bone")
        eb.head, eb.tail = (0.0, 0.0, 0.0), (0.0, 0.0, 1.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        mini.pose.bones["Bone"].rotation_mode = "QUATERNION"
        err = self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_armature_pose,
            {"action": "set_pose", "armature_name": "Mini", "pose_preset": "sitting"},
        )
        self.assertIn("thigh.L", err.message)
        self.assertAlmostEqual(mini.pose.bones["Bone"].rotation_quaternion.w, 1.0, places=5)

        # auto_key keys preset bones whose rotation paths already have keyframes.
        self.rig("create_humanoid", name="K", pose_preset="standing")
        k_rig = bpy.data.objects["K_Rig"]
        k_rig.pose.bones["thigh.L"].keyframe_insert("rotation_quaternion", frame=1)
        bpy.context.scene.frame_set(1)
        res = self.rig("set_pose", armature_name="K_Rig", pose_preset="sitting", auto_key=True)
        self.assertIn("thigh.L:rotation_quaternion", res["keyed"])
        self.assertAlmostEqual(self.skeleton("K_Rig")["thigh.L"]["rotation_deg"][0], -85.0, places=2)

    # ---- 8. aim_bone singular matrix and zero-direction target ----
    def test_08_aim_bone_singular_and_zero_direction_rejected(self):
        self.rig("create_humanoid", name="A", pose_preset="standing")
        bmb.handle_object_update(None, {"name": "A_Rig", "scale": [0.0, 1.0, 1.0]})
        err = self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_armature_pose,
            {"action": "aim_bone", "armature_name": "A_Rig", "bone_name": "head", "target": [1.0, -1.0, 3.0]},
        )
        self.assertIn("singular", err.message.lower())
        bmb.handle_object_update(None, {"name": "A_Rig", "scale": [1.0, 1.0, 1.0]})

        head = self.skeleton("A_Rig")["head"]
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_armature_pose,
            {"action": "aim_bone", "armature_name": "A_Rig", "bone_name": "head", "target": head["world_head"]},
        )
        unchanged = self.skeleton("A_Rig")["head"]
        for a, b in zip(unchanged["rotation_deg"], head["rotation_deg"]):
            self.assertAlmostEqual(a, b, places=5)

        res = self.rig("aim_bone", armature_name="A_Rig", bone_name="head", target=[2.0, -2.0, 3.0])
        self.assertEqual(res["aimed"], "head")

    # ---- 9. project_joints_2d singular armature_name ----
    def test_09_project_joints_2d_singular_armature_name(self):
        self.rig("create_humanoid", name="Hero", pose_preset="standing")
        bmb.handle_object_create(
            None,
            {"kind": "CAMERA", "name": "Cam", "location": [0.0, -6.0, 1.2], "look_at": [0.0, -12.0, 1.2]},
        )

        single = self.rig(
            "project_joints_2d", armature_name="Hero_Rig", camera_name="Cam", format="COCO18"
        )
        plural = self.rig(
            "project_joints_2d", armature_names=["Hero_Rig"], camera_name="Cam", format="COCO18"
        )
        self.assertEqual([p["armature"] for p in single["people"]], ["Hero_Rig"])
        self.assertEqual([p["armature"] for p in plural["people"]], ["Hero_Rig"])
        self.assertEqual(single["people"][0]["in_frame_ratio"], 0.0)
        self.assertEqual(plural["people"][0]["in_frame_ratio"], 0.0)

        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_armature_pose,
            {
                "action": "project_joints_2d",
                "armature_name": "Hero_Rig",
                "armature_names": ["Hero_Rig"],
                "camera_name": "Cam",
            },
        )
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_armature_pose,
            {"action": "project_joints_2d", "armature_name": "Hero_Mesh", "camera_name": "Cam"},
        )
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_armature_pose,
            {"action": "project_joints_2d", "armature_name": "Missing_Rig", "camera_name": "Cam"},
        )
        auto = self.rig("project_joints_2d", camera_name="Cam", format="COCO18")
        self.assertEqual(auto["people"], [])

        bridge_camera.handle_camera_timeline(
            None, {"action": "aim_camera", "camera_name": "Cam", "target": [0.0, 0.0, 1.0]}
        )
        facing = self.rig(
            "project_joints_2d", armature_name="Hero_Rig", camera_name="Cam", format="COCO18"
        )
        self.assertEqual([p["armature"] for p in facing["people"]], ["Hero_Rig"])
        self.assertGreater(facing["people"][0]["in_frame_ratio"], 0.2)


if __name__ == "__main__":
    argv = [sys.argv[0]]
    if "--" in sys.argv:
        argv += sys.argv[sys.argv.index("--") + 1 :]
    unittest.main(argv=argv, exit=True)
