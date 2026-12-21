"""Wave 7 Batch 2 regression suite: collection data loss, objects, modifiers, textures, library linking.

Covers all 15 Batch 2 defects:
  1. collection_crud(delete, delete_objects=false) keeps objects/children alive and reload-safe (P0)
  2. collection_crud(delete, delete_objects=true) removes nested collections/objects and IK helpers
  3. collection_crud(create) honors hide_viewport/hide_render with validation
  4. failed LINKED duplicate + apply_transform + make_single_user=false leaves no edit/copy
  5. library-linked object_update rejected before mutation
  6. collection move + replace_with_collection cannot defeat self-instance check; no temp leak
  7. apply_transform rejects animated transform F-curves before mutation
  8. animated COPY duplicate shifts location F-curves by offset_step; placements stay fixed
  9. apply_transform rejects posed armature with non-identity transform
 10. collection instance snap uses evaluated instanced geometry support
 11. modifier create None guard, pointer readback validation, curve apply structured error
 12. named object_read missing collection NOT_FOUND; parent_bone + collection response accurate
 13. corrupt texture preflight raises IO_ERROR without creating/mutating material or images
 14. append_blend/link_blend missing members NOT_FOUND; repeated link_blend object idempotent

Run: blender.exe --background --factory-startup --python python/tests/test_wave7_batch2_fixes.py
"""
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
from bridge.errors import BridgeError  # noqa: E402


class Wave7Batch2Fixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave7_b2_"))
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

    # ---- 1. P0 collection delete keeps objects and nested collections ----
    def test_collection_delete_keep_objects_survives_reload(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Old"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "Keep", "collection": "Old"}
        )
        res = bmb.handle_collection_crud(None, {"action": "delete", "name": "Old", "delete_objects": False})
        self.assertEqual(res["deleted"], "Old")
        self.assertIn("Keep", bpy.data.objects)
        self.assertIn("Keep", bpy.context.scene.objects)
        path = self.tmp / "preserve.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(path)})
        bmb.handle_scene_manage(None, {"action": "open_file", "filepath": str(path)})
        self.assertIn("Keep", bpy.data.objects)
        self.assertIn("Keep", bpy.context.scene.objects)

    def test_collection_delete_keep_relinks_nested_children_and_respects_other_collections(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Parent"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "Nested", "parent": "Parent"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "NestedKeep", "collection": "Nested"}
        )
        bmb.handle_collection_crud(None, {"action": "create", "name": "Shared"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "SharedObj", "collection": "Parent"}
        )
        bpy.data.collections["Shared"].objects.link(bpy.data.objects["SharedObj"])
        bmb.handle_collection_crud(None, {"action": "delete", "name": "Parent", "delete_objects": False})
        self.assertIn("Nested", bpy.data.collections)
        self.assertIn("Nested", bpy.context.scene.collection.children)
        self.assertEqual([c.name for c in bpy.data.objects["SharedObj"].users_collection], ["Shared"])
        path = self.tmp / "nested_preserve.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(path)})
        bmb.handle_scene_manage(None, {"action": "open_file", "filepath": str(path)})
        self.assertIn("Nested", bpy.data.collections)
        self.assertIn("NestedKeep", bpy.data.objects)
        self.assertIn("NestedKeep", bpy.context.scene.objects)

    # ---- 2. nested delete + IK helper cleanup ----
    def test_collection_delete_objects_true_removes_nested_collections_and_ik_helpers(self):
        for name, parent in (("Arch", None), ("Sub", "Arch"), ("SubSub", "Sub")):
            params = {"action": "create", "name": name}
            if parent is not None:
                params["parent"] = parent
            bmb.handle_collection_crud(None, params)
        for name, col in (("ArchCube", "Arch"), ("SubCube", "Sub"), ("SubSubCube", "SubSub")):
            bmb.handle_object_create(
                None, {"kind": "MESH", "primitive": "CUBE", "name": name, "collection": col}
            )
        bmb.handle_collection_crud(None, {"action": "delete", "name": "Arch", "delete_objects": True})
        for name in ("Arch", "Sub", "SubSub"):
            self.assertNotIn(name, bpy.data.collections)
        for name in ("ArchCube", "SubCube", "SubSubCube"):
            self.assertNotIn(name, bpy.data.objects)

        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
        bmb.handle_armature_pose(
            None,
            {
                "action": "set_ik",
                "armature_name": "A_Rig",
                "bone_name": "hand.L",
                "chain_length": 2,
                "target": [0.6, 0.0, 1.2],
                "keep_constraint": True,
            },
        )
        self.assertTrue(any(o.type == "EMPTY" and o.name.startswith("_mcp_ik_tgt_") for o in bpy.data.objects))
        bmb.handle_collection_crud(None, {"action": "delete", "name": "Char_A", "delete_objects": True})
        self.assertEqual([o.name for o in bpy.data.objects if o.type == "EMPTY"], [])
        self.assertNotIn("A_Rig", bpy.data.objects)

    # ---- 3. collection create hide flags ----
    def test_collection_create_applies_hide_flags_and_validates(self):
        bmb.handle_collection_crud(
            None, {"action": "create", "name": "NoShow", "hide_viewport": True, "hide_render": True}
        )
        col = bpy.data.collections["NoShow"]
        self.assertTrue(col.hide_viewport)
        self.assertTrue(col.hide_render)
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_collection_crud,
            {"action": "create", "name": "BadFlags", "hide_viewport": "false"},
        )
        self.assertNotIn("BadFlags", bpy.data.collections)
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_collection_crud,
            {"action": "create", "name": "BadFlags2", "hide_render": "false"},
        )
        self.assertNotIn("BadFlags2", bpy.data.collections)

    # ---- 4. failed LINKED duplicate + apply_transform ----
    def test_failed_linked_duplicate_apply_transform_leaves_no_edit_or_copy(self):
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_object_update,
            {
                "name": "Cube",
                "location": [3.0, 0.0, 0.0],
                "duplicate_mode": "LINKED",
                "apply_transform": True,
                "make_single_user": False,
            },
        )
        cube = bpy.data.objects["Cube"]
        self.assertEqual([float(v) for v in cube.location], [0.0, 0.0, 0.0])
        self.assertNotIn("Cube.001", bpy.data.objects)
        self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_object_update,
            {
                "name": "Cube",
                "placements": [{"location": [5.0, 0.0, 0.0]}],
                "duplicate_mode": "LINKED",
                "apply_transform": True,
                "make_single_user": False,
            },
        )
        self.assertEqual([o.name for o in bpy.data.objects], ["Cube"])

    # ---- 5. library-linked object edits rejected ----
    def test_library_linked_object_update_rejected_before_mutation(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Library"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "collection": "Library"}
        )
        src = self.tmp / "source.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(src)})
        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
        bmb.handle_scene_manage(
            None, {"action": "link_blend", "filepath": str(src), "objects": ["Cube"]}
        )
        linked = bpy.data.objects["Cube"]
        self.assertIsNotNone(linked.library)
        for params in (
            {"name": "Cube", "location": [3.0, 0.0, 0.0]},
            {"name": "Cube", "location": [3.0, 0.0, 0.0], "apply_transform": True},
        ):
            with self.subTest(params=params):
                err = self.assert_bridge_error("CONTEXT_ERROR", bmb.handle_object_update, params)
                self.assertIn("library-linked", err.message)
                self.assertEqual([float(v) for v in linked.location], [0.0, 0.0, 0.0])
        spath = self.tmp / "linked_saved.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(spath)})
        bmb.handle_scene_manage(None, {"action": "open_file", "filepath": str(spath)})
        self.assertEqual([float(v) for v in bpy.data.objects["Cube"].location], [0.0, 0.0, 0.0])

    # ---- 6. collection move + replace_with_collection self-instance guard ----
    def test_collection_move_cannot_defeat_self_replace_check(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Pack"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "PackSub", "parent": "Pack"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "PackMesh", "collection": "Pack"}
        )
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        for target in ("Pack", "PackSub"):
            with self.subTest(target=target):
                self.assert_bridge_error(
                    "CONFLICT",
                    bmb.handle_object_update,
                    {"name": "Cube", "replace_with_collection": "Pack", "collection": target},
                )
                cube = bpy.data.objects["Cube"]
                self.assertEqual(cube.type, "MESH")
                self.assertNotIn("Cube", bpy.data.collections["Pack"].objects)
                self.assertNotIn("Cube", bpy.data.collections["PackSub"].objects)
                self.assertNotIn("Cube__mcp_tmp", bpy.data.objects)

    # ---- 7. apply_transform rejects animated transform F-curves ----
    def test_apply_transform_rejects_animated_transform_fcurves(self):
        for i, (path, value) in enumerate(
            (
                ("location", [3.0, 0.0, 0.0]),
                ("rotation_euler", [0.0, 0.0, 0.5]),
                ("scale", [2.0, 1.0, 1.0]),
            )
        ):
            name = f"Anim{i}"
            bmb.handle_object_create(
                None, {"kind": "MESH", "primitive": "CUBE", "name": name, "scale": [1.0, 2.0, 1.0]}
            )
            bmb.handle_camera_timeline(
                None,
                {"action": "set_keyframe", "object_name": name, "data_path": path, "value": value, "frame": 1},
            )
            obj = bpy.data.objects[name]
            before = ([float(v) for v in obj.location], [float(v) for v in obj.rotation_euler], [float(v) for v in obj.scale])
            self.assert_bridge_error("CONTEXT_ERROR", bmb.handle_object_update, {"name": name, "apply_transform": True})
            after = ([float(v) for v in obj.location], [float(v) for v in obj.rotation_euler], [float(v) for v in obj.scale])
            self.assertEqual(after, before)

        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "Plain", "location": [1.0, 0.0, 0.0]}
        )
        bmb.handle_object_update(None, {"name": "Plain", "apply_transform": True})
        self.assertEqual([float(v) for v in bpy.data.objects["Plain"].location], [0.0, 0.0, 0.0])

    # ---- 8. animated COPY duplicate shifts location F-curves ----
    def test_animated_copy_duplicate_shifts_offset_step_fcurves(self):
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        bmb.handle_camera_timeline(
            None,
            {"action": "set_keyframe", "object_name": "Cube", "data_path": "location", "value": [1.0, 0.0, 0.0], "frame": 1, "interpolation": "LINEAR"},
        )
        bmb.handle_camera_timeline(
            None,
            {"action": "set_keyframe", "object_name": "Cube", "data_path": "location", "value": [3.0, 0.0, 0.0], "frame": 10, "interpolation": "LINEAR"},
        )
        bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        bmb.handle_object_update(
            None, {"name": "Cube", "duplicate_mode": "COPY", "offset_step": [5.0, 0.0, 0.0]}
        )
        dup = bpy.data.objects["Cube.001"]
        self.assertAlmostEqual(float(dup.location.x), 6.0, places=4)
        bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 10})
        bpy.context.view_layer.update()
        self.assertAlmostEqual(float(bpy.data.objects["Cube"].location.x), 3.0, places=4)
        self.assertAlmostEqual(float(dup.location.x), 8.0, places=4)

        res = bmb.handle_object_update(
            None,
            {
                "name": "Cube",
                "duplicate_mode": "COPY",
                "placements": [{"location": [10.0, 0.0, 0.0], "name": "Placed"}],
            },
        )
        self.assertEqual(res["placements"][0]["name"], "Placed")
        bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        bpy.context.view_layer.update()
        self.assertAlmostEqual(float(bpy.data.objects["Placed"].location.x), 10.0, places=4)

    # ---- 9. posed armature apply_transform rejected ----
    def test_apply_transform_rejects_posed_armature_with_non_identity_transform(self):
        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
        bmb.handle_armature_pose(
            None,
            {"action": "set_pose", "armature_name": "A_Rig", "bones": {"upper_arm.L": [40.0, 0.0, 30.0]}},
        )
        bmb.handle_object_update(
            None, {"name": "A_Rig", "scale": [1.33, 0.9, 0.6], "rotation_deg": [28.0, 20.0, 18.0]}
        )
        rig = bpy.data.objects["A_Rig"]

        def hand_tail():
            bpy.context.view_layer.update()
            return list(rig.matrix_world @ rig.pose.bones["hand.L"].tail)

        before = hand_tail()
        self.assert_bridge_error("CONTEXT_ERROR", bmb.handle_object_update, {"name": "A_Rig", "apply_transform": True})
        for got, exp in zip([float(v) for v in rig.scale], [1.33, 0.9, 0.6]):
            self.assertAlmostEqual(got, exp, places=4)
        self.assertEqual(hand_tail(), before)

        # Non-identity transform supplied in the same call is also rejected before mutating.
        rig.scale = (1.0, 1.0, 1.0)
        rig.rotation_euler = (0.0, 0.0, 0.0)
        rig.location = (0.0, 0.0, 0.0)
        bpy.context.view_layer.update()
        self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_object_update,
            {"name": "A_Rig", "location": [1.0, 0.0, 0.0], "apply_transform": True},
        )
        self.assertEqual([float(v) for v in rig.location], [0.0, 0.0, 0.0])

    # ---- 10. collection instance snap support ----
    def test_collection_instance_snap_uses_instanced_geometry(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Block"})
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "Mesh", "collection": "Block"}
        )
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        bmb.handle_object_update(
            None, {"name": "Cube", "replace_with_collection": "Block", "location": [2.0, 0.0, 5.0]}
        )
        bmb.handle_object_create(
            None, {"kind": "MESH", "primitive": "PLANE", "name": "Plane", "size": 100.0}
        )
        res = bmb.handle_object_update(None, {"name": "Cube", "snap_to": {"target": "Plane"}})
        self.assertTrue(res["snap"]["snapped"], res)
        bounds = bmb.handle_object_read(None, {"name": "Cube"})["world_bounds"]
        self.assertAlmostEqual(bounds["min"][2], 0.0, places=4)
        self.assertAlmostEqual(bounds["max"][2], 2.0, places=4)

    # ---- 11. modifier guards ----
    def test_modifier_create_none_guard_and_pointer_validation_and_curve_apply(self):
        bmb.handle_object_create(None, {"kind": "CAMERA", "name": "Camera"})
        bmb.handle_object_create(None, {"kind": "EMPTY", "name": "EmptyMod"})
        for name in ("Camera", "EmptyMod"):
            with self.subTest(name=name):
                self.assert_bridge_error(
                    "INVALID_PARAMS",
                    bmb.handle_modifier_crud,
                    {"action": "create", "object_name": name, "modifier_type": "SUBSURF", "modifier_name": "Sub"},
                )
                self.assertEqual(len(bpy.data.objects[name].modifiers), 0)

        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        bmb.handle_object_create(None, {"kind": "LIGHT", "name": "Lamp", "light_type": "AREA"})
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_modifier_crud,
            {
                "action": "create",
                "object_name": "Cube",
                "modifier_type": "ARMATURE",
                "modifier_name": "Arm",
                "settings": {"object": "Lamp"},
            },
        )
        self.assertEqual(len(bpy.data.objects["Cube"].modifiers), 0)

        bmb.handle_object_create(None, {"kind": "ARMATURE", "name": "Rig"})
        bmb.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "Cube",
                "modifier_type": "ARMATURE",
                "modifier_name": "Arm",
                "settings": {"object": "Rig"},
            },
        )
        self.assertEqual(bpy.data.objects["Cube"].modifiers["Arm"].object.name, "Rig")
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_modifier_crud,
            {
                "action": "update",
                "object_name": "Cube",
                "modifier_name": "Arm",
                "settings": {"object": "Lamp"},
            },
        )
        self.assertEqual(bpy.data.objects["Cube"].modifiers["Arm"].object.name, "Rig")

        curve_data = bpy.data.curves.new("CurveData", "CURVE")
        curve_obj = bpy.data.objects.new("CurveObj", curve_data)
        bpy.context.scene.collection.objects.link(curve_obj)
        spline = curve_data.splines.new("POLY")
        spline.points.add(2)
        spline.points[0].co = (0.0, 0.0, 0.0, 1.0)
        spline.points[1].co = (1.0, 0.0, 0.0, 1.0)
        spline.points[2].co = (1.0, 1.0, 0.0, 1.0)
        bmb.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "CurveObj",
                "modifier_type": "BEVEL",
                "modifier_name": "CurveBevel",
                "settings": {"width": 0.05, "segments": 2},
            },
        )
        err = self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_modifier_crud,
            {"action": "apply", "object_name": "CurveObj", "modifier_name": "CurveBevel"},
        )
        self.assertNotIn("Traceback", err.message)
        self.assertEqual(bpy.data.objects["CurveObj"].data, curve_data)
        self.assertIn("CurveBevel", bpy.data.objects["CurveObj"].modifiers)

    # ---- 12. object_read + parent_bone collection response ----
    def test_object_read_named_missing_collection_and_parent_bone_collection_response(self):
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_object_read,
            {"name": "Cube", "collection": "MissingCol"},
        )
        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "Props"})
        bmb.handle_object_create(
            None,
            {"kind": "MESH", "primitive": "CUBE", "name": "Prop", "collection": "Props", "location": [0.0, 0.0, 3.0]},
        )
        res = bmb.handle_object_update(
            None,
            {
                "name": "Prop",
                "parent_bone": {"armature": "A_Rig", "bone": "head"},
                "collection": "Props",
            },
        )
        char = res["parent"]["character_collection"]
        self.assertEqual(char, "Props")
        self.assertIn("Prop", [o.name for o in bpy.data.collections[char].objects])
        self.assertEqual([c.name for c in bpy.data.objects["Prop"].users_collection], ["Props"])

        res2 = bmb.handle_object_update(
            None, {"name": "Prop", "parent_bone": {"armature": "A_Rig", "bone": "head"}}
        )
        self.assertEqual(res2["parent"]["character_collection"], "Char_A")
        self.assertIn("Prop", [o.name for o in bpy.data.collections["Char_A"].objects])

    # ---- 13. corrupt texture preflight ----
    def test_corrupt_texture_preflight_rejects_without_material_or_image(self):
        bad = self.tmp / "bad.png"
        bad.write_text("not an image")
        mats_before = set(bpy.data.materials.keys())
        imgs_before = set(bpy.data.images.keys())
        err = self.assert_bridge_error(
            "IO_ERROR",
            bmb.handle_material_crud,
            {"action": "create", "name": "Bad", "base_color_texture": str(bad)},
        )
        self.assertIn("bad.png", err.message)
        self.assertEqual(set(bpy.data.materials.keys()), mats_before)
        self.assertEqual(set(bpy.data.images.keys()), imgs_before)

        bmb.handle_material_crud(
            None, {"action": "create", "name": "Good", "base_color": [0.2, 0.3, 0.4, 1.0]}
        )
        mat = bpy.data.materials["Good"]
        nodes_before = [n.name for n in mat.node_tree.nodes]
        self.assert_bridge_error(
            "IO_ERROR",
            bmb.handle_material_crud,
            {"action": "update", "name": "Good", "base_color_texture": str(bad)},
        )
        self.assertEqual([n.name for n in mat.node_tree.nodes], nodes_before)
        self.assertEqual(set(bpy.data.images.keys()), imgs_before)

    # ---- 14. library missing members + idempotent link ----
    def test_blend_library_missing_members_and_idempotent_object_link(self):
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
        src = self.tmp / "source.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(src)})
        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})

        err = self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_scene_manage,
            {"action": "append_blend", "filepath": str(src), "objects": ["Cube", "MissingObj"]},
        )
        self.assertIn("MissingObj", err.message)
        self.assertNotIn("Cube", bpy.data.objects)

        err = self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_scene_manage,
            {"action": "link_blend", "filepath": str(src), "collections": ["MissingCol"]},
        )
        self.assertIn("MissingCol", err.message)
        self.assertEqual(list(bpy.data.collections.keys()), [])

        res1 = bmb.handle_scene_manage(
            None, {"action": "link_blend", "filepath": str(src), "objects": ["Cube"]}
        )
        res2 = bmb.handle_scene_manage(
            None, {"action": "link_blend", "filepath": str(src), "objects": ["Cube"]}
        )
        self.assertEqual(res1["linked"], ["Cube"])
        self.assertEqual(res2["linked"], ["Cube"])
        self.assertEqual([o.name for o in bpy.context.scene.objects].count("Cube"), 1)
        self.assertIn("Cube", bpy.context.scene.collection.objects)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave7Batch2Fixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
