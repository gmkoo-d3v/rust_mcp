"""Regression TDD suite for Crystal Observatory Clockwork Duel bug hunt (B1-B6).

Run: blender.exe --background --factory-startup --python python/tests/test_observatory_bug_fixes.py
"""
import base64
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

from bridge import camera as bridge_camera  # noqa: E402
from bridge import objects as bridge_objects  # noqa: E402
from bridge import render as bridge_render  # noqa: E402
from bridge import rig as bridge_rig  # noqa: E402
from bridge import scene as bridge_scene  # noqa: E402
from bridge import vse as bridge_vse  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class TestObservatoryBugFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mcp_obs_fix_"))
        self.prev_roots = os.environ.get("BLENDER_MCP_ROOTS")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        bridge_scene.handle_scene_manage(None, {"action": "new_scene"})

    def tearDown(self):
        if self.prev_roots is None:
            os.environ.pop("BLENDER_MCP_ROOTS", None)
        else:
            os.environ["BLENDER_MCP_ROOTS"] = self.prev_roots
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -------------------------------------------------------------------------
    # B1: modifier_crud resolves Object/ID pointer names for BOOLEAN, ARRAY, MIRROR
    # -------------------------------------------------------------------------
    def test_b1_modifier_crud_resolves_object_pointer_strings(self):
        bridge_objects.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "TableBox", "location": [0, 0, 0]}
        )
        bridge_objects.handle_object_create(
            None, {"kind": "MESH", "primitive": "CYLINDER", "name": "CutterCyl", "location": [0, 0, 0.4]}
        )
        bridge_objects.handle_object_create(
            None, {"kind": "EMPTY", "name": "OffsetEmpty", "location": [1.5, 0, 0]}
        )

        # BOOLEAN modifier with string object pointer + apply
        res_b = bridge_objects.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "TableBox",
                "modifier_name": "CutBool",
                "modifier_type": "BOOLEAN",
                "settings": {"operation": "DIFFERENCE", "object": "CutterCyl"},
            },
        )
        self.assertEqual(res_b["type"], "BOOLEAN")
        self.assertIs(bpy.data.objects["TableBox"].modifiers["CutBool"].object, bpy.data.objects["CutterCyl"])
        app = bridge_objects.handle_modifier_crud(
            None, {"action": "apply", "object_name": "TableBox", "modifier_name": "CutBool"}
        )
        self.assertEqual(app["applied"], "CutBool")

        # ARRAY modifier with string offset_object pointer + clear to None via update
        bridge_objects.handle_modifier_crud(
            None,
            {
                "action": "create",
                "object_name": "TableBox",
                "modifier_name": "ArrMod",
                "modifier_type": "ARRAY",
                "settings": {"count": 2, "use_object_offset": True, "offset_object": "OffsetEmpty"},
            },
        )
        self.assertIs(bpy.data.objects["TableBox"].modifiers["ArrMod"].offset_object, bpy.data.objects["OffsetEmpty"])
        bridge_objects.handle_modifier_crud(
            None,
            {
                "action": "update",
                "object_name": "TableBox",
                "modifier_name": "ArrMod",
                "settings": {"offset_object": None},
            },
        )
        self.assertIsNone(bpy.data.objects["TableBox"].modifiers["ArrMod"].offset_object)

        # Missing target object must raise NOT_FOUND and roll back modifier creation
        with self.assertRaises(BridgeError) as ctx:
            bridge_objects.handle_modifier_crud(
                None,
                {
                    "action": "create",
                    "object_name": "TableBox",
                    "modifier_name": "BadBool",
                    "modifier_type": "BOOLEAN",
                    "settings": {"object": "NoSuchCutter"},
                },
            )
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertNotIn("BadBool", bpy.data.objects["TableBox"].modifiers)

    # -------------------------------------------------------------------------
    # B2: equip_outfit(filepath=...) aligns origin-authored .blend outfit onto translated+rotated rig
    # -------------------------------------------------------------------------
    def test_b2_equip_outfit_blend_aligns_to_translated_rotated_rig(self):
        # Author origin-centered cape asset .blend
        bridge_objects.handle_collection_crud(None, {"action": "create", "name": "Asset_Cape"})
        bridge_objects.handle_object_create(
            None,
            {
                "kind": "MESH",
                "primitive": "CYLINDER",
                "name": "CapeMesh",
                "location": [0.0, 0.0, 1.20],
                "scale": [0.22, 0.16, 0.24],
                "collection": "Asset_Cape",
            },
        )
        cape_blend = self.tmp / "asset_cape.blend"
        bridge_scene.handle_scene_manage(
            None,
            {
                "action": "save_asset_blend",
                "collection": "Asset_Cape",
                "filepath": str(cape_blend),
                "pivot": "keep",
                "overwrite": True,
            },
        )

        # Fresh scene with translated & rotated posed rig!
        bridge_scene.handle_scene_manage(None, {"action": "new_scene"})
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "create_humanoid",
                "name": "Hero",
                "proportion_preset": "realistic",
                "location": [-2.0, -0.5, 0.3],
                "rotation_deg": [0.0, 0.0, 35.0],
            },
        )
        bridge_rig.handle_armature_pose(
            None, {"action": "set_pose", "armature_name": "Hero_Rig", "pose_preset": "walking_contact"}
        )
        res = bridge_rig.handle_armature_pose(
            None,
            {
                "action": "equip_outfit",
                "armature_name": "Hero_Rig",
                "slot": "cape",
                "outfit_collection": "Asset_Cape",
                "filepath": str(cape_blend),
                "bind_mode": "weights",
            },
        )
        eq = res["equipped"][0]
        self.assertEqual(eq["bind"], "weights")
        self.assertEqual(eq["zero_weight_vertices"], 0, f"outfit stayed detached from rig: {res}")

        cape_info = bridge_objects.handle_object_read(None, {"name": "CapeMesh", "include_bounds": True})
        rig_info = bridge_objects.handle_object_read(None, {"name": "Hero_Rig", "include_bounds": True})
        self.assertIsNotNone(cape_info["world_bounds"])
        self.assertIsNotNone(rig_info["world_bounds"])
        c_mid = [(cape_info["world_bounds"]["min"][i] + cape_info["world_bounds"]["max"][i]) * 0.5 for i in range(3)]
        r_mid = [(rig_info["world_bounds"]["min"][i] + rig_info["world_bounds"]["max"][i]) * 0.5 for i in range(3)]
        dist = math.sqrt(sum((a - b) ** 2 for a, b in zip(c_mid, r_mid)))
        self.assertLess(dist, 0.75, f"Cape center {c_mid} too far from translated rig {r_mid} (dist={dist:.3f})")

    # -------------------------------------------------------------------------
    # B3: vse_edit(trim) works on stretched single-image strips (duration_frames & transform-only)
    # -------------------------------------------------------------------------
    def test_b3_vse_trim_works_on_stretched_single_image_strip(self):
        img = self.tmp / "still.png"
        img.write_bytes(PNG_1X1)
        bridge_vse.handle_vse_edit(
            None, {"action": "setup", "resolution_x": 320, "resolution_y": 180, "fps": 24, "frame_start": 1, "frame_end": 60, "reset": True}
        )
        bridge_vse.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "items": [
                    {
                        "name": "StillShot",
                        "kind": "image_sequence",
                        "filepath": str(img),
                        "channel": 1,
                        "timeline_start": 1,
                        "duration_frames": 30,
                    }
                ],
            },
        )
        # Resize duration 30 -> 24 + scale
        tr1 = bridge_vse.handle_vse_edit(
            None,
            {"action": "trim", "strip_name": "StillShot", "duration_frames": 24, "scale_x": 1.1, "scale_y": 1.1},
        )
        self.assertEqual(tr1["strip"]["duration"], 24)
        self.assertAlmostEqual(tr1["strip"]["transform"]["scale"][0], 1.1, places=3)

        # Transform-only trim without duration_frames must preserve current stretched hold (24 frames)
        tr2 = bridge_vse.handle_vse_edit(
            None, {"action": "trim", "strip_name": "StillShot", "offset_x": 12.0, "brightness": 1.2}
        )
        self.assertEqual(tr2["strip"]["duration"], 24)
        self.assertAlmostEqual(tr2["strip"]["transform"]["offset"][0], 12.0, places=3)

    # -------------------------------------------------------------------------
    # B4: object_read(include_bounds=True) returns live world_bounds for ARMATURE (with mesh & bare)
    # -------------------------------------------------------------------------
    def test_b4_object_read_world_bounds_for_armature(self):
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "create_humanoid",
                "name": "BoundRig",
                "proportion_preset": "realistic",
                "location": [2.5, -1.0, 0.5],
            },
        )
        info = bridge_objects.handle_object_read(None, {"name": "BoundRig_Rig", "include_bounds": True})
        wb = info["world_bounds"]
        self.assertIsNotNone(wb, "ARMATURE world_bounds must not be None")
        self.assertGreater(wb["max"][2] - wb["min"][2], 1.2)
        self.assertAlmostEqual((wb["min"][0] + wb["max"][0]) * 0.5, 2.5, delta=0.4)

        # Bare armature without any child meshes falls back to posed bone bounds
        bridge_objects.handle_object_delete(None, {"name": "BoundRig_Mesh"})
        info_bare = bridge_objects.handle_object_read(None, {"name": "BoundRig_Rig", "include_bounds": True})
        wb_bare = info_bare["world_bounds"]
        self.assertIsNotNone(wb_bare, "Bare ARMATURE must still return bone world_bounds")
        self.assertGreater(wb_bare["max"][2] - wb_bare["min"][2], 1.2)

    # -------------------------------------------------------------------------
    # B5: cut_manage rejects start_frame / end_frame / frame_start / frame_end instead of silently ignoring
    # -------------------------------------------------------------------------
    def test_b5_cut_manage_rejects_range_frame_keys(self):
        bridge_objects.handle_object_create(
            None, {"kind": "CAMERA", "name": "CamCut", "location": [0, -5, 1.5]}
        )
        for bad_key in ("start_frame", "end_frame", "frame_start", "frame_end"):
            with self.assertRaises(BridgeError) as ctx:
                bridge_camera.handle_camera_timeline(
                    None,
                    {
                        "action": "cut_manage",
                        "op": "create",
                        "cut_name": "CutA",
                        "camera_name": "CamCut",
                        bad_key: 10,
                    },
                )
            self.assertEqual(ctx.exception.code, "INVALID_PARAMS", f"expected INVALID_PARAMS for {bad_key}")

        # Valid 'frame' works cleanly
        ok = bridge_camera.handle_camera_timeline(
            None,
            {"action": "cut_manage", "op": "create", "cut_name": "CutA", "camera_name": "CamCut", "frame": 12},
        )
        self.assertEqual(ok["frame"], 12)

    # -------------------------------------------------------------------------
    # B6: storyboard disables use_stamp_filename & broken use_stamp_marker and restores snapshot
    # -------------------------------------------------------------------------
    def test_b6_storyboard_disables_filename_and_broken_marker_stamps(self):
        bridge_objects.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "SbCube"})
        bridge_objects.handle_object_create(
            None, {"kind": "CAMERA", "name": "SbCam", "location": [0, -4, 1.2], "look_at": [0, 0, 0]}
        )
        bridge_scene.handle_scene_manage(
            None, {"action": "update_settings", "resolution_x": 320, "resolution_y": 180}
        )
        sc = bpy.context.scene
        sc.render.use_stamp_filename = True
        sc.render.use_stamp_marker = True

        seen_stamps = []
        out_dir = self.tmp / "sb_out"
        out_dir.mkdir()

        def _on_render_pre(_scene):
            seen_stamps.append(
                (bool(_scene.render.use_stamp_filename), bool(_scene.render.use_stamp_marker), bool(_scene.render.use_stamp_note))
            )

        bpy.app.handlers.render_pre.append(_on_render_pre)
        try:
            bridge_render.handle_render_capture(
                None,
                {
                    "mode": "storyboard",
                    "cuts": [{"cut_name": "Cut1", "camera_name": "SbCam", "frame": 1, "note": "Opening"}],
                    "output_dir": str(out_dir),
                },
            )
        finally:
            if _on_render_pre in bpy.app.handlers.render_pre:
                bpy.app.handlers.render_pre.remove(_on_render_pre)

        self.assertTrue(seen_stamps, "render_pre handler must fire during storyboard render")
        for fn_flag, mk_flag, note_flag in seen_stamps:
            self.assertFalse(fn_flag, "storyboard must disable use_stamp_filename so full paths never overflow")
            self.assertFalse(mk_flag, "storyboard must disable use_stamp_marker inside _without_camera_markers")
            self.assertTrue(note_flag, "storyboard must keep use_stamp_note enabled")
        # SceneStateSnapshot must restore original values cleanly
        self.assertTrue(sc.render.use_stamp_filename)
        self.assertTrue(sc.render.use_stamp_marker)

    # -------------------------------------------------------------------------
    # B7: Blender 5.2 depsgraph flush prevents keyframe_pose/set_keyframe wiping next edit
    # -------------------------------------------------------------------------
    def test_b7_depsgraph_keyframe_flush_prevents_pose_and_object_wipe(self):
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_timeline", "fps": 24, "frame_start": 1, "frame_end": 48, "frame_current": 1}
        )
        # 1) keyframe_pose(1) -> set_pose(NEW) -> keyframe_pose(24) must keep NEW at frame 24
        bridge_rig.handle_armature_pose(None, {"action": "create_humanoid", "name": "KeyHero"})
        bridge_rig.handle_armature_pose(
            None, {"action": "set_pose", "armature_name": "KeyHero_Rig", "bones": {"upper_arm.R": [-115, 0, -15]}}
        )
        bridge_rig.handle_armature_pose(None, {"action": "keyframe_pose", "armature_name": "KeyHero_Rig", "frame": 1})
        bridge_rig.handle_armature_pose(
            None, {"action": "set_pose", "armature_name": "KeyHero_Rig", "bones": {"upper_arm.R": [-35, 10, -25]}}
        )
        bridge_rig.handle_armature_pose(None, {"action": "keyframe_pose", "armature_name": "KeyHero_Rig", "frame": 24})
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        sk1 = {b["name"]: b for b in bridge_rig.handle_armature_pose(None, {"action": "read_skeleton", "armature_name": "KeyHero_Rig"})["bones"]}
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 24})
        sk24 = {b["name"]: b for b in bridge_rig.handle_armature_pose(None, {"action": "read_skeleton", "armature_name": "KeyHero_Rig"})["bones"]}
        delta = math.sqrt(sum((a - b) ** 2 for a, b in zip(sk1["hand.R"]["world_tail"], sk24["hand.R"]["world_tail"])))
        self.assertGreater(delta, 0.15, f"keyframe_pose(1) wiped subsequent set_pose before frame 24 (delta={delta})")

        # 2) set_keyframe(1) -> object_update([5,0,0]) -> set_keyframe(24) and auto_key same frame
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        bridge_objects.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "KfCube", "location": [0, 0, 0]})
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "KfCube", "frame": 1, "data_path": "location", "value": [1, 0, 0]}
        )
        bridge_objects.handle_object_update(None, {"name": "KfCube", "location": [5, 0, 0]})
        self.assertAlmostEqual(bpy.data.objects["KfCube"].location.x, 5.0, places=3)
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "KfCube", "frame": 24, "data_path": "location"}
        )
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 24})
        self.assertAlmostEqual(bpy.data.objects["KfCube"].location.x, 5.0, places=3)

        # 3) set_keyframe(1, [2,0,0]) -> object_update([9,0,0], auto_key=True) on same frame 1
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        bridge_objects.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "KfAuto", "location": [0, 0, 0]})
        bridge_camera.handle_camera_timeline(
            None, {"action": "set_keyframe", "object_name": "KfAuto", "frame": 1, "data_path": "location", "value": [2, 0, 0]}
        )
        bridge_objects.handle_object_update(None, {"name": "KfAuto", "location": [9, 0, 0], "auto_key": True})
        bridge_camera.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
        self.assertAlmostEqual(bpy.data.objects["KfAuto"].location.x, 9.0, places=3)

    # -------------------------------------------------------------------------
    # B8: equip_outfit replace_existing cleans up non-eligible EMPTY helpers in appended .blend collection
    # -------------------------------------------------------------------------
    def test_b8_hierarchical_outfit_replace_cleans_companion_empty(self):
        bridge_objects.handle_collection_crud(None, {"action": "create", "name": "Asset_Hier"})
        bridge_objects.handle_object_create(
            None, {"kind": "EMPTY", "name": "HierRootEmpty", "location": [0.0, 0.0, 1.2], "collection": "Asset_Hier"}
        )
        bridge_objects.handle_object_create(
            None,
            {
                "kind": "MESH",
                "primitive": "CYLINDER",
                "name": "HierPlate",
                "location": [0.0, 0.0, 1.2],
                "scale": [0.22, 0.16, 0.24],
                "collection": "Asset_Hier",
            },
        )
        hier_blend = self.tmp / "hier_outfit.blend"
        bridge_scene.handle_scene_manage(
            None,
            {
                "action": "save_asset_blend",
                "collection": "Asset_Hier",
                "filepath": str(hier_blend),
                "pivot": "keep",
                "overwrite": True,
            },
        )
        bridge_scene.handle_scene_manage(None, {"action": "new_scene"})
        bridge_rig.handle_armature_pose(None, {"action": "create_humanoid", "name": "HierHero"})
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "equip_outfit",
                "armature_name": "HierHero_Rig",
                "slot": "chest",
                "outfit_collection": "Asset_Hier",
                "filepath": str(hier_blend),
                "bind_mode": "weights",
            },
        )
        self.assertIn("HierRootEmpty", bpy.data.objects)
        bridge_objects.handle_object_create(
            None, {"kind": "MESH", "primitive": "CUBE", "name": "ChestV2", "location": [0.0, 0.0, 1.2], "scale": [0.2, 0.15, 0.2]}
        )
        bridge_rig.handle_armature_pose(
            None,
            {
                "action": "equip_outfit",
                "armature_name": "HierHero_Rig",
                "slot": "chest",
                "outfit_objects": ["ChestV2"],
                "bind_mode": "weights",
                "replace_existing": True,
            },
        )
        self.assertNotIn("HierPlate", bpy.data.objects)
        self.assertNotIn("HierRootEmpty", bpy.data.objects, "Companion EMPTY helper leaked after replace_existing")
        self.assertNotIn("Asset_Hier", bpy.data.collections, "Replaced outfit collection leaked")

    # -------------------------------------------------------------------------
    # B9: animate_camera switching from orbit -> dolly cleans up _mcp_orbit_* helper empties
    # -------------------------------------------------------------------------
    def test_b9_animate_camera_orbit_to_dolly_cleans_helper_empties(self):
        bridge_objects.handle_object_create(None, {"kind": "CAMERA", "name": "OrbCam", "location": [0, -5, 1.5]})
        bridge_camera.handle_camera_timeline(
            None,
            {
                "action": "animate_camera",
                "camera_name": "OrbCam",
                "motion": "orbit",
                "target": [0, 0, 1.0],
                "angle_deg": 30.0,
                "start_frame": 1,
                "end_frame": 24,
            },
        )
        self.assertIn("_mcp_orbit_pivot_OrbCam", bpy.data.objects)
        self.assertIn("_mcp_orbit_target_OrbCam", bpy.data.objects)
        bridge_camera.handle_camera_timeline(
            None,
            {
                "action": "animate_camera",
                "camera_name": "OrbCam",
                "motion": "dolly",
                "amount": 1.0,
                "start_frame": 1,
                "end_frame": 24,
            },
        )
        self.assertNotIn("_mcp_orbit_pivot_OrbCam", bpy.data.objects)
        self.assertNotIn("_mcp_orbit_target_OrbCam", bpy.data.objects)

    # -------------------------------------------------------------------------
    # B10: live set_ik(keep_constraint=True) lifecycle: repeat, bake handoff, reset_pose, multi-rig isolation
    # -------------------------------------------------------------------------
    def test_b10_live_ik_replace_bake_reset_and_multirig_isolation(self):
        bridge_rig.handle_armature_pose(None, {"action": "create_humanoid", "name": "IkA"})
        bridge_rig.handle_armature_pose(None, {"action": "create_humanoid", "name": "IkB", "location": [3.0, 0.0, 0.0]})
        rig_a = bpy.data.objects["IkA_Rig"]
        rig_b = bpy.data.objects["IkB_Rig"]
        bridge_rig.handle_armature_pose(None, {"action": "reset_pose", "armature_name": "IkA_Rig"})
        rest_a_r = (rig_a.matrix_world @ rig_a.pose.bones["hand.R"].tail).copy()

        # 1) Repeated live set_ik on IkA hand.R replaces prior MCP_IK + target empty cleanly
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "IkA_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
        )
        res2 = bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "IkA_Rig", "bone_name": "hand.R", "target": [-0.55, -0.25, 1.65], "chain_length": 3, "keep_constraint": True},
        )
        self.assertLess(res2["target_error"], 0.08, res2)
        ik_cons_a = [c for c in rig_a.pose.bones["hand.R"].constraints if c.type == "IK"]
        self.assertEqual(len(ik_cons_a), 1)
        ik_tgts = [o.name for o in bpy.data.objects if o.name.startswith("_mcp_ik_tgt_")]
        self.assertEqual(len(ik_tgts), 1, ik_tgts)

        # Invalid set_ik call must NOT disturb existing live constraint
        with self.assertRaises(BridgeError):
            bridge_rig.handle_armature_pose(
                None,
                {"action": "set_ik", "armature_name": "IkA_Rig", "bone_name": "hand.R", "target": [float("nan"), 0.0, 1.0]},
            )
        self.assertEqual(len([c for c in rig_a.pose.bones["hand.R"].constraints if c.type == "IK"]), 1)

        # 2) Live IK on IkB hand.R stays isolated when IkA runs reset_pose
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "IkB_Rig", "bone_name": "hand.R", "target": [2.65, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
        )
        bridge_rig.handle_armature_pose(None, {"action": "reset_pose", "armature_name": "IkA_Rig"})
        after_reset_a_r = (rig_a.matrix_world @ rig_a.pose.bones["hand.R"].tail).copy()
        self.assertLess((after_reset_a_r - rest_a_r).length, 0.01)
        self.assertEqual(len([c for c in rig_a.pose.bones["hand.R"].constraints if c.type == "IK"]), 0)
        # IkB's live IK constraint and target empty must still be intact
        ik_cons_b = [c for c in rig_b.pose.bones["hand.R"].constraints if c.type == "IK"]
        self.assertEqual(len(ik_cons_b), 1)
        self.assertIsNotNone(ik_cons_b[0].target)
        self.assertIn(ik_cons_b[0].target.name, bpy.data.objects)

        # 3) Live IK -> baked IK handoff on IkA hand.L removes old live constraint and hits new target
        bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "IkA_Rig", "bone_name": "hand.L", "target": [0.4, -0.4, 1.5], "chain_length": 3, "keep_constraint": True},
        )
        res_bake = bridge_rig.handle_armature_pose(
            None,
            {"action": "set_ik", "armature_name": "IkA_Rig", "bone_name": "hand.L", "target": [0.5, -0.3, 1.4], "chain_length": 3, "keep_constraint": False},
        )
        self.assertLess(res_bake["target_error"], 0.08, res_bake)
        self.assertEqual(len([c for c in rig_a.pose.bones["hand.L"].constraints if c.type == "IK"]), 0)
        self.assertEqual(len([o for o in bpy.data.objects if o.name.startswith("_mcp_ik_tgt_")]), 1)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestObservatoryBugFixes)
    res = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if res.wasSuccessful() else 1)
