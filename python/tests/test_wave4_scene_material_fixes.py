"""Wave 4 Batch 2 regression suite: scene, objects, common, render, transport, materials.

Covers 21 run-proven bugs:
17. world_hdri_path corrupt image preflight leaves world/scene untouched
18. update_settings preserves Workbench AA and Cycles device when render_engine omitted
19. object_update pre-validates replace_with_collection and multi-user apply_transform
20. placement copies drop source constraints and honor requested world transforms
21. _link_object_collection does not duplicate nested collections at scene root
22. mode_guard restores Edit Mode selection membership
23. _inspect_world_bounds excludes remote collection instances; replace_with_collection child stable
24. multi-root import_asset scales root translations for unit_scale/target_height
25. link_blend rejects collection-instancer empties containing an ARMATURE
26. stamp_font_size bounded to 4..=256 (Rust schema + Python)
27. quad_view rejects missing/non-camera camera_name
28. openpose skips hide_render armatures
29. job_status filters by job_id and reports not_found on mismatch
30. render_capture output_dir existing file returns CONFLICT
31. omitted output paths stay inside BLENDER_MCP_ROOTS (Rust config/schema tests)
32. material assign + object_read honor OBJECT-linked material slots
33. external material update with textures runs degenerate-UV fallback
34. texture image colorspace does not leak across materials
35. 1D line UVs trigger degenerate BOX fallback
36. material read/update targets BSDF connected to active OUTPUT_MATERIAL
37. repeated external texture updates prune orphaned bridge-added nodes

Run: blender.exe --background --factory-startup --python python/tests/test_wave4_scene_material_fixes.py
"""
import base64
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest import mock

import bmesh
import bpy
import mathutils

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402
from bridge import materials as bridge_materials  # noqa: E402
from bridge import render as bridge_render  # noqa: E402
from bridge import scene as bridge_scene  # noqa: E402
from bridge.errors import BridgeError  # noqa: E402

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
BIG = 2**62


class Wave4SceneMaterialFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_wave4_b2_"))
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
    def assert_bridge_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(BridgeError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code, str(cm.exception))
        return cm.exception

    def make_cube(self, name, loc=(0.0, 0.0, 0.0), size=2.0, collection=None):
        params = {"kind": "MESH", "primitive": "CUBE", "name": name, "location": list(loc), "size": size}
        if collection is not None:
            params["collection"] = collection
        bmb.handle_object_create(None, params)
        return bpy.data.objects[name]

    def make_camera(self, name, loc=(0.0, -5.0, 1.5), look_at=None):
        params = {"kind": "CAMERA", "name": name, "location": list(loc)}
        if look_at is not None:
            params["look_at"] = list(look_at)
        bmb.handle_object_create(None, params)
        return bpy.data.objects[name]

    def write_png(self, path: Path, w=2, h=2, rgba=(0.5, 0.5, 1.0, 1.0)):
        img = bpy.data.images.new(path.name, width=w, height=h)
        try:
            img.pixels = list(rgba) * (w * h)
            img.filepath_raw = str(path)
            img.file_format = "PNG"
            img.save()
        finally:
            bpy.data.images.remove(img)

    def make_line_uv_mesh(self, name, span_u=1.0):
        mesh = bpy.data.meshes.new(name + "Mesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        uv_layer = bm.loops.layers.uv.new("UVMap")
        for i, face in enumerate(bm.faces):
            for j, loop in enumerate(face.loops):
                loop[uv_layer].uv = (float((i + j) % 2) * span_u, 0.0)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        return obj

    def make_degenerate_uv_mesh(self, name):
        mesh = bpy.data.meshes.new(name + "Mesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        uv_layer = bm.loops.layers.uv.new("UVMap")
        for face in bm.faces:
            for loop in face.loops:
                loop[uv_layer].uv = (0.0, 0.0)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        return obj

    # ---- 17. corrupt HDRI preflight ----
    def test_17_hdri_corrupt_preflight_leaves_world_and_scene_untouched(self):
        bmb.handle_scene_manage(
            None,
            {"action": "update_settings", "world_sky": True, "world_strength": 2.0, "resolution_x": 320},
        )
        sc = bpy.context.scene
        self.assertEqual(sc.render.resolution_x, 320)
        bad = self.tmp / "bad_hdri.hdr"
        bad.write_bytes(b"incomplete")
        images_before = {im.name for im in bpy.data.images}

        err = self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_scene_manage,
            None,
            {"action": "update_settings", "world_hdri_path": str(bad), "resolution_x": 640},
        )
        self.assertIn("HDRI", err.message)
        self.assertEqual(sc.render.resolution_x, 320)
        node_types = [n.type for n in sc.world.node_tree.nodes]
        self.assertIn("TEX_SKY", node_types)
        self.assertNotIn("TEX_ENVIRONMENT", node_types)
        bg = next(n for n in sc.world.node_tree.nodes if n.type == "BACKGROUND")
        self.assertAlmostEqual(float(bg.inputs["Strength"].default_value), 2.0, places=4)
        self.assertEqual({im.name for im in bpy.data.images}, images_before)

        # A valid decodable image still installs an HDRI world.
        good = self.tmp / "good_hdri.png"
        good.write_bytes(PNG_1X1)
        res = bmb.handle_scene_manage(
            None, {"action": "update_settings", "world_hdri_path": str(good), "resolution_x": 640}
        )
        self.assertEqual(res["world_mode"], "hdri")
        env_nodes = [n for n in sc.world.node_tree.nodes if n.type == "TEX_ENVIRONMENT"]
        self.assertEqual(len(env_nodes), 1)
        self.assertGreater(env_nodes[0].image.size[0], 0)

    # ---- 18. AA / Cycles device preservation ----
    def test_18_update_settings_preserves_workbench_aa_and_cycles_device(self):
        sc = bpy.context.scene
        bmb.handle_scene_manage(
            None,
            {"action": "update_settings", "render_engine": "BLENDER_WORKBENCH", "render_aa": "FXAA"},
        )
        self.assertEqual(sc.display.render_aa, "FXAA")
        bmb.handle_scene_manage(None, {"action": "update_settings", "exposure": 1.0})
        self.assertEqual(sc.display.render_aa, "FXAA")
        bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 800})
        self.assertEqual(sc.display.render_aa, "FXAA")
        bmb.handle_scene_manage(None, {"action": "update_settings", "render_aa": "16"})
        self.assertEqual(sc.display.render_aa, "16")
        # Explicit engine switch without render_aa restores the Workbench default.
        bmb.handle_scene_manage(None, {"action": "update_settings", "render_engine": "BLENDER_WORKBENCH"})
        self.assertEqual(sc.display.render_aa, "8")

        sc.render.engine = "CYCLES"
        sc.cycles.device = "CPU"
        with mock.patch.object(
            bridge_scene, "_configure_cycles_gpu", side_effect=AssertionError("must not probe devices")
        ):
            res = bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 640})
        self.assertEqual(sc.cycles.device, "CPU")
        self.assertNotIn("Cycles GPU unavailable", " ".join(res["warnings"]))

        with mock.patch.object(bridge_scene, "_configure_cycles_gpu", return_value=["cycles_probed"]) as probe:
            res = bmb.handle_scene_manage(None, {"action": "update_settings", "render_engine": "CYCLES"})
        probe.assert_called_once()
        self.assertIn("cycles_probed", res["warnings"])

    # ---- 19. object_update pre-validation ----
    def test_19_object_update_prevalidates_before_mutating(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "StageA"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "StageB"})
        part = self.make_cube("PartA", loc=(1.0, 2.0, 3.0), collection="StageA")
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_object_update,
            None,
            {
                "name": "PartA",
                "location": [9.0, 8.0, 7.0],
                "collection": "StageB",
                "replace_with_collection": "NoSuchCol",
            },
        )
        self.assertEqual([float(v) for v in part.location], [1.0, 2.0, 3.0])
        self.assertEqual([c.name for c in part.users_collection], ["StageA"])

        self.make_cube("SrcMulti", loc=(0.0, 0.0, 0.0))
        bmb.handle_object_update(None, {"name": "SrcMulti", "duplicate_mode": "LINKED", "count": 1})
        dup = bpy.data.objects["SrcMulti.001"]
        self.assertEqual(dup.data.users, 2)
        before_loc = [float(v) for v in dup.location]
        before_rot = [float(v) for v in dup.rotation_euler]
        before_scale = [float(v) for v in dup.scale]
        data_ptr = dup.data.as_pointer()
        self.assert_bridge_error(
            "CONTEXT_ERROR",
            bmb.handle_object_update,
            None,
            {
                "name": "SrcMulti.001",
                "location": [3.0, 0.0, 0.0],
                "rotation_deg": [0.0, 0.0, 90.0],
                "apply_transform": True,
                "make_single_user": False,
            },
        )
        self.assertEqual([float(v) for v in dup.location], before_loc)
        self.assertEqual([float(v) for v in dup.rotation_euler], before_rot)
        self.assertEqual([float(v) for v in dup.scale], before_scale)
        self.assertEqual(dup.data.as_pointer(), data_ptr)
        self.assertEqual(dup.data.users, 2)

    # ---- 20. placements clear constraints ----
    def test_20_placements_clear_constraints_and_honor_world_position(self):
        src = self.make_cube("SrcPlace", loc=(0.0, 0.0, 0.0), size=1.0)
        aim = bpy.data.objects.new("AimPlace", None)
        bpy.context.scene.collection.objects.link(aim)
        aim.location = (5.0, 0.0, 0.0)
        con = src.constraints.new("COPY_LOCATION")
        con.target = aim
        bpy.context.view_layer.update()

        res = bmb.handle_object_update(
            None,
            {
                "name": "SrcPlace",
                "duplicate_mode": "COPY",
                "placements": [{"location": [11.0, 12.0, 13.0], "name": "Placed"}],
            },
        )
        self.assertTrue(any("constraint" in w.lower() for w in res["warnings"]), res["warnings"])
        placed = bpy.data.objects["Placed"]
        self.assertEqual(len(placed.constraints), 0)
        self.assertEqual(len(src.constraints), 1)
        bpy.context.view_layer.update()
        self.assertLess((placed.matrix_world.translation - mathutils.Vector((11.0, 12.0, 13.0))).length, 1e-4)

    # ---- 21. nested collection link ----
    def test_21_link_object_collection_keeps_nested_collection_hidden(self):
        sc_root = bpy.context.scene.collection
        parent = bpy.data.collections.new("ParentG")
        child = bpy.data.collections.new("ChildG")
        parent.children.link(child)
        sc_root.children.link(parent)
        parent.hide_viewport = True
        bpy.context.view_layer.update()

        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "PartG", "collection": "ChildG"})
        part = bpy.data.objects["PartG"]
        self.assertIn("ChildG", parent.children)
        self.assertNotIn("ChildG", [c.name for c in sc_root.children])
        self.assertIn(part.name, [o.name for o in child.objects])
        self.assertFalse(part.visible_get())

        parent.hide_viewport = False
        bpy.context.view_layer.update()
        self.assertTrue(part.visible_get())

    # ---- 22. mode_guard selection restore ----
    def test_22_mode_guard_restores_edit_selection_membership(self):
        self.make_cube("Original", size=1.0)
        original = bpy.data.objects["Original"]
        bpy.ops.object.select_all(action="DESELECT")
        original.select_set(True)
        bpy.context.view_layer.objects.active = original
        bpy.ops.object.mode_set(mode="EDIT")
        self.assertEqual(original.mode, "EDIT")
        self.assertEqual([o.name for o in bpy.context.selected_objects], ["Original"])

        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Inserted"})
        self.assertIn("Inserted", bpy.data.objects)
        self.assertIs(bpy.context.view_layer.objects.active, original)
        self.assertEqual(original.mode, "EDIT")
        self.assertEqual([o.name for o in bpy.context.selected_objects], ["Original"])
        self.assertEqual([o.name for o in bpy.context.objects_in_mode], ["Original"])

    # ---- 23. world bounds direct-only + replace child stability ----
    def test_23_world_bounds_excludes_remote_instances_and_replace_child_stable(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Tiles"})
        self.make_cube("Tile", loc=(0.0, 0.0, 0.0), size=2.0, collection="Tiles")
        bmb.handle_object_create(None, {"kind": "EMPTY", "name": "Replica", "location": [100.0, 0.0, 0.0]})
        bmb.handle_object_update(None, {"name": "Replica", "replace_with_collection": "Tiles"})

        tile_info = bmb.handle_object_read(None, {"name": "Tile", "include_bounds": True})
        wb = tile_info["world_bounds"]
        self.assertIsNotNone(wb)
        self.assertLess(wb["max"][0], 2.0, wb)
        self.assertGreater(wb["min"][0], -2.0, wb)
        rep_info = bmb.handle_object_read(None, {"name": "Replica", "include_bounds": True})
        rwb = rep_info["world_bounds"]
        self.assertIsNotNone(rwb)
        self.assertGreater(rwb["min"][0], 98.0, rwb)
        self.assertLess(rwb["max"][0], 102.0, rwb)

        # P6c: replace_with_collection with an animated placeholder and child keeps child world stable.
        bmb.handle_collection_crud(None, {"action": "create", "name": "Hi"})
        self.make_cube("HiObj", loc=(0.0, 0.0, 0.0), size=1.0, collection="Hi")
        ph = self.make_cube("PH", loc=(2.0, 3.0, 0.0), size=0.5)
        ph.keyframe_insert("location", frame=1)
        ph.location = (6.0, 3.0, 0.0)
        ph.keyframe_insert("location", frame=10)
        sc = bpy.context.scene
        sc.frame_set(1)
        bpy.context.view_layer.update()
        child = self.make_cube("PHChild", loc=(0.0, 0.0, 0.0), size=0.2)
        child.parent = ph
        child.matrix_parent_inverse = ph.matrix_world.inverted()
        child.location = (0.0, 0.0, 1.0)
        bpy.context.view_layer.update()
        before = child.matrix_world.copy()

        bmb.handle_object_update(None, {"name": "PH", "replace_with_collection": "Hi"})
        bpy.context.view_layer.update()
        after = bpy.data.objects["PHChild"].matrix_world.copy()
        child_jump = max(abs(after[i][j] - before[i][j]) for i in range(4) for j in range(4))
        self.assertLess(child_jump, 1e-4, f"child_jump={child_jump}")
        self.assertEqual(round(child_jump, 3), 0.0)

    # ---- 24. multi-root import scaling ----
    def test_24_import_asset_scales_multi_root_translations(self):
        self.make_cube("Low", loc=(0.0, 0.0, 0.0), size=2.0)
        self.make_cube("High", loc=(0.0, 0.0, 4.0), size=2.0)
        glb = self.tmp / "two_roots.glb"
        bmb.handle_scene_manage(None, {"action": "export_asset", "filepath": str(glb), "format": "glb"})

        def measure():
            bpy.context.view_layer.update()
            deps = bpy.context.evaluated_depsgraph_get()
            meshes = [o for o in bpy.context.scene.objects if o.type == "MESH"]
            bounds = [bmb._inspect_world_bounds(o, deps) for o in meshes]
            bounds = [b for b in bounds if b]
            self.assertTrue(bounds)
            height = max(b["max"][2] for b in bounds) - min(b["min"][2] for b in bounds)
            zs = sorted(float(o.matrix_world.translation.z) for o in meshes if o.type == "MESH")
            spacing = zs[-1] - zs[0] if len(zs) > 1 else 0.0
            return height, spacing

        for kwargs, exp_height, exp_spacing in (
            ({}, 6.0, 4.0),
            ({"target_height": 12.0}, 12.0, 8.0),
            ({"unit_scale": 2.0}, 12.0, 8.0),
        ):
            bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
            params = {"action": "import_asset", "filepath": str(glb)}
            params.update(kwargs)
            imp = bmb.handle_scene_manage(None, params)
            self.assertGreaterEqual(len(imp["root_objects"]), 2, imp)
            height, spacing = measure()
            self.assertAlmostEqual(height, exp_height, delta=0.2, msg=f"{kwargs} height={height}")
            self.assertAlmostEqual(spacing, exp_spacing, delta=0.2, msg=f"{kwargs} spacing={spacing}")

    # ---- 25. link_blend instancer armature rejection ----
    def test_25_link_blend_rejects_instancer_containing_armature(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "Actor"})
        bmb.handle_object_create(None, {"kind": "ARMATURE", "name": "RootRig", "collection": "Actor"})
        inst = bpy.data.objects.new("Character", None)
        inst.instance_type = "COLLECTION"
        inst.instance_collection = bpy.data.collections["Actor"]
        bpy.context.scene.collection.objects.link(inst)
        blend = self.tmp / "cast.blend"
        bmb.handle_scene_manage(None, {"action": "save_file", "filepath": str(blend)})
        bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})

        self.assert_bridge_error(
            "UNSUPPORTED",
            bmb.handle_scene_manage,
            None,
            {"action": "link_blend", "filepath": str(blend), "objects": ["Character"]},
        )
        self.assertNotIn("Character", bpy.data.objects)
        self.assertNotIn("Actor", bpy.data.collections)

    # ---- 26. stamp_font_size bounds ----
    def test_26_stamp_font_size_bounds(self):
        self.make_camera("SbCam", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 0.0))
        sc = bpy.context.scene
        for bad in (-5, 3, 257, BIG):
            out = self.tmp / f"sb_bad_{bad}"
            self.assert_bridge_error(
                "INVALID_PARAMS",
                bmb.handle_render_capture,
                None,
                {"mode": "storyboard", "stamp_font_size": bad, "output_dir": str(out)},
            )
            self.assertFalse(out.exists())
        for good in (4, 256):
            cols, plan = bridge_render._plan_storyboard(
                sc, {"stamp_font_size": good, "cuts": [{"frame": 1, "camera": "SbCam"}]}
            )
            self.assertEqual(len(plan), 1)
            self.assertEqual(cols, 3)

    # ---- 27. quad_view camera validation ----
    def test_27_quad_view_rejects_missing_or_non_camera_name(self):
        self.make_camera("QCam", loc=(0.0, -5.0, 1.5), look_at=(0.0, 0.0, 0.0))
        self.make_cube("NotACam", size=1.0)
        out_missing = self.tmp / "quad_missing"
        self.assert_bridge_error(
            "NOT_FOUND",
            bmb.handle_render_capture,
            None,
            {"mode": "quad_view", "camera_name": "NoSuchCam", "output_dir": str(out_missing)},
        )
        self.assertFalse(out_missing.exists())
        out_bad = self.tmp / "quad_bad"
        self.assert_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_render_capture,
            None,
            {"mode": "quad_view", "camera_name": "NotACam", "output_dir": str(out_bad)},
        )
        self.assertFalse(out_bad.exists())

    # ---- 28. openpose hide_render ----
    def test_28_openpose_skips_hide_render_armatures(self):
        bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "HidHero"})
        self.make_camera("CamOP", loc=(0.0, -5.0, 1.0), look_at=(0.0, 0.0, 1.0))
        sc = bpy.context.scene
        sc.render.resolution_x, sc.render.resolution_y = 160, 90
        sc.render.resolution_percentage = 100
        rig = bpy.data.objects["HidHero_Rig"]
        rig.hide_render = True
        bpy.context.view_layer.update()
        hidden = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "CamOP",
                "passes": ["openpose"],
                "frame": 1,
                "output_dir": str(self.tmp / "op_hidden"),
                "return_image": False,
            },
        )
        self.assertEqual(hidden["openpose_frames"][0]["people"], [])

        rig.hide_render = False
        bpy.context.view_layer.update()
        visible = bmb.handle_render_capture(
            None,
            {
                "mode": "camera",
                "camera_name": "CamOP",
                "passes": ["openpose"],
                "frame": 1,
                "output_dir": str(self.tmp / "op_visible"),
                "return_image": False,
            },
        )
        people = visible["openpose_frames"][0]["people"]
        self.assertTrue(any(p["armature"] == "HidHero_Rig" for p in people), people)

    # ---- 29. job_status job_id filter ----
    def test_29_job_status_filters_by_job_id(self):
        bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        try:
            state = {"n": 0}

            def tick(st):
                st["n"] += 1
                return st["n"] >= 1

            jid = bridge.start_test_job("render_sequence", state, tick)
            mismatched = bridge.handle_authenticated_request(
                {"id": "t1", "command": "render_capture", "params": {"mode": "job_status", "job_id": "bogus"}}
            )
            self.assertTrue(mismatched["ok"], mismatched)
            self.assertEqual(
                mismatched["result"],
                {"status": "not_found", "job_id": "bogus", "active_job_id": jid},
            )
            matched = bridge.handle_authenticated_request(
                {"id": "t2", "command": "render_capture", "params": {"mode": "job_status", "job_id": jid}}
            )
            self.assertEqual(matched["result"]["job_id"], jid)
            self.assertEqual(matched["result"]["status"], "running")
            bridge.pump(20.0)
            self.assertFalse(bridge.is_job_active())

            stale = bridge.handle_authenticated_request(
                {"id": "t3", "command": "render_capture", "params": {"mode": "job_status", "job_id": "bogus"}}
            )
            self.assertEqual(
                stale["result"],
                {"status": "not_found", "job_id": "bogus", "active_job_id": None},
            )
            finished = bridge.handle_authenticated_request(
                {"id": "t4", "command": "render_capture", "params": {"mode": "job_status", "job_id": jid}}
            )
            self.assertEqual(finished["result"]["job_id"], jid)
            self.assertEqual(finished["result"]["status"], "completed")
            unfiltered = bridge.handle_authenticated_request(
                {"id": "t5", "command": "render_capture", "params": {"mode": "job_status"}}
            )
            self.assertEqual(unfiltered["result"]["job_id"], jid)
        finally:
            bmb.shutdown_singleton()

    # ---- 30. output_dir existing file conflict ----
    def test_30_render_output_dir_existing_file_conflict(self):
        existing = self.tmp / "not_a_dir"
        existing.write_bytes(b"keep")
        self.assert_bridge_error(
            "CONFLICT",
            bmb.handle_render_capture,
            None,
            {"mode": "quad_view", "output_dir": str(existing)},
        )
        self.assertTrue(existing.is_file())
        self.assertEqual(existing.read_bytes(), b"keep")

    # ---- 32. OBJECT-linked material slots ----
    def test_32_material_assign_and_read_honor_object_linked_slots(self):
        self.make_cube("Chair", size=1.0)
        bmb.handle_object_update(None, {"name": "Chair", "duplicate_mode": "LINKED", "count": 1})
        chair, other = bpy.data.objects["Chair"], bpy.data.objects["Chair.001"]
        for name, color in (("Fabric", [0.5, 0.5, 0.5]), ("Custom", [0.2, 0.2, 0.2]), ("Leather", [0.1, 0.05, 0.02])):
            bmb.handle_material_crud(None, {"action": "create", "name": name, "base_color": color})
        chair.data.materials.append(bpy.data.materials["Fabric"])
        chair.material_slots[0].link = "OBJECT"
        chair.material_slots[0].material = bpy.data.materials["Custom"]
        bpy.context.view_layer.update()

        bmb.handle_material_crud(None, {"action": "assign", "name": "Leather", "object_name": "Chair", "slot_index": 0})
        self.assertEqual(chair.material_slots[0].material.name, "Leather")
        self.assertEqual(other.material_slots[0].material.name, "Fabric")
        self.assertEqual(chair.data.materials[0].name, "Fabric")
        self.assertEqual(bmb.handle_object_read(None, {"name": "Chair"})["materials"], ["Leather"])
        self.assertEqual(bmb.handle_object_read(None, {"name": "Chair.001"})["materials"], ["Fabric"])

    # ---- 33. external material update UV fallback ----
    def test_33_external_material_update_runs_degenerate_uv_check(self):
        degen = self.make_degenerate_uv_mesh("ExtDegen")
        mat = bpy.data.materials.new("ExtDegenMat")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
        degen.data.materials.append(mat)
        png = self.tmp / "ext_tex.png"
        self.write_png(png)

        res = bmb.handle_material_crud(
            None, {"action": "update", "name": "ExtDegenMat", "base_color_texture": str(png)}
        )
        self.assertTrue(res["uv_fallback_used"], res)
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
        self.assertTrue(tex_nodes)
        self.assertTrue(all(n.projection == "BOX" for n in tex_nodes))
        self.assertTrue(bsdf.inputs["Base Color"].is_linked)

        # object_name overrides mesh discovery.
        good = self.make_cube("ExtGood", size=1.0)
        mat2 = bpy.data.materials.new("ExtGoodMat")
        mat2.use_nodes = True
        nt2 = mat2.node_tree
        nt2.nodes.clear()
        out2 = nt2.nodes.new("ShaderNodeOutputMaterial")
        bsdf2 = nt2.nodes.new("ShaderNodeBsdfPrincipled")
        nt2.links.new(bsdf2.outputs["BSDF"], out2.inputs["Surface"])
        good.data.materials.append(mat2)
        res2 = bmb.handle_material_crud(
            None,
            {
                "action": "update",
                "name": "ExtGoodMat",
                "object_name": "ExtDegen",
                "base_color_texture": str(png),
            },
        )
        self.assertTrue(res2["uv_fallback_used"], res2)
        self.assertTrue(
            all(n.projection == "BOX" for n in mat2.node_tree.nodes if n.type == "TEX_IMAGE")
        )

    # ---- 34. colorspace isolation ----
    def test_34_texture_image_colorspace_isolated_per_material(self):
        png = self.tmp / "dual.png"
        self.write_png(png, w=4, h=4, rgba=(0.8, 0.3, 0.2, 1.0))
        bmb.handle_material_crud(
            None, {"action": "create", "name": "Pigment", "base_color_texture": str(png)}
        )
        bmb.handle_material_crud(
            None, {"action": "create", "name": "Surface", "roughness_texture": str(png)}
        )

        def tex_image(mat_name):
            mat = bpy.data.materials[mat_name]
            return next(n.image for n in mat.node_tree.nodes if n.type == "TEX_IMAGE" and n.image)

        pig_img = tex_image("Pigment")
        surf_img = tex_image("Surface")
        self.assertNotEqual(pig_img.as_pointer(), surf_img.as_pointer())
        self.assertEqual(pig_img.colorspace_settings.name, "sRGB")
        self.assertEqual(surf_img.colorspace_settings.name, "Non-Color")

        bmb.handle_material_crud(None, {"action": "update", "name": "Pigment", "metallic": 0.5})
        pig_img2 = tex_image("Pigment")
        surf_img2 = tex_image("Surface")
        self.assertNotEqual(pig_img2.as_pointer(), surf_img2.as_pointer())
        self.assertEqual(pig_img2.colorspace_settings.name, "sRGB")
        self.assertEqual(surf_img2.colorspace_settings.name, "Non-Color")

    # ---- 35. line UV fallback ----
    def test_35_line_shaped_uvs_trigger_box_fallback(self):
        obj = self.make_line_uv_mesh("LineUV", span_u=1.0)
        valid, info = bridge_materials._check_uv_valid(obj)
        self.assertFalse(valid)
        self.assertEqual(info["reason"], "degenerate_uv")
        self.assertAlmostEqual(info["span"][0], 1.0, places=4)
        self.assertAlmostEqual(info["span"][1], 0.0, places=4)

        png = self.tmp / "line_tex.png"
        self.write_png(png)
        bmb.handle_material_crud(None, {"action": "create", "name": "LineMat", "base_color_texture": str(png)})
        res = bmb.handle_material_crud(
            None, {"action": "assign", "name": "LineMat", "object_name": "LineUV"}
        )
        self.assertTrue(res["uv_fallback_used"], res)
        mat = bpy.data.materials["LineMat"]
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
        self.assertTrue(tex_nodes)
        self.assertTrue(all(n.projection == "BOX" for n in tex_nodes))

    # ---- 36. active BSDF selection ----
    def test_36_material_read_and_update_target_connected_bsdf(self):
        mat = bpy.data.materials.new("ExtTwoBsdf")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        inactive = nt.nodes.new("ShaderNodeBsdfPrincipled")
        inactive.inputs["Roughness"].default_value = 0.5
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        active = nt.nodes.new("ShaderNodeBsdfPrincipled")
        active.inputs["Roughness"].default_value = 0.5
        nt.links.new(active.outputs["BSDF"], out_n.inputs["Surface"])

        bmb.handle_material_crud(None, {"action": "update", "name": "ExtTwoBsdf", "roughness": 0.125})
        self.assertAlmostEqual(float(active.inputs["Roughness"].default_value), 0.125, places=5)
        self.assertAlmostEqual(float(inactive.inputs["Roughness"].default_value), 0.5, places=5)
        rd = bmb.handle_material_crud(None, {"action": "read", "name": "ExtTwoBsdf"})
        self.assertAlmostEqual(float(rd["bsdf"]["roughness"]), 0.125, places=5)

        # Fallback to first Principled when nothing is connected to Surface.
        mat2 = bpy.data.materials.new("ExtUnlinked")
        mat2.use_nodes = True
        nt2 = mat2.node_tree
        nt2.nodes.clear()
        nt2.nodes.new("ShaderNodeOutputMaterial")
        loose = nt2.nodes.new("ShaderNodeBsdfPrincipled")
        loose.inputs["Roughness"].default_value = 0.33
        rd2 = bmb.handle_material_crud(None, {"action": "read", "name": "ExtUnlinked"})
        self.assertAlmostEqual(float(rd2["bsdf"]["roughness"]), 0.33, places=5)

    # ---- 37. prune orphaned bridge nodes ----
    def test_37_repeated_external_texture_updates_prune_orphaned_nodes(self):
        mat = bpy.data.materials.new("ExtRepeat")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
        marker = nt.nodes.new("ShaderNodeValue")
        marker.name = "EXT_MARKER"
        png = self.tmp / "repeat_tex.png"
        self.write_png(png)

        counts = []
        for _ in range(4):
            bmb.handle_material_crud(
                None, {"action": "update", "name": "ExtRepeat", "base_color_texture": str(png)}
            )
            counts.append(len(nt.nodes))
            self.assertEqual(len([n for n in nt.nodes if n.type == "TEX_IMAGE"]), 1)
        self.assertEqual(counts, [5, 5, 5, 5], counts)
        self.assertIn("EXT_MARKER", nt.nodes)
        self.assertTrue(bsdf.inputs["Base Color"].is_linked)
        self.assertEqual(bsdf.inputs["Base Color"].links[0].from_node.type, "TEX_IMAGE")
        self.assertTrue(
            all(n.get("mcp_added_node") for n in nt.nodes if n.type in ("TEX_COORD", "TEX_IMAGE"))
        )


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(Wave4SceneMaterialFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
