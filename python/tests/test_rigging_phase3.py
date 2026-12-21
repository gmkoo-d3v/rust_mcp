import json
import math
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

import bmesh
import bpy
from bpy_extras import anim_utils
import mathutils

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 60.0) -> dict:
    holder = {}
    err_holder = {}
    ev = threading.Event()

    def _client():
        try:
            with socket.create_connection(("127.0.0.1", bridge.port), timeout=timeout) as sock:
                sock.settimeout(timeout)
                f = sock.makefile("r", encoding="utf-8")
                sock.sendall(
                    (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
                )
                f.readline()
                sock.sendall((json.dumps({"id": "c1", "command": cmd, "params": params}) + "\n").encode("utf-8"))
                raw = f.readline()
                holder["resp"] = json.loads(raw)
        except Exception as exc:
            err_holder["exc"] = exc
        finally:
            ev.set()

    t = threading.Thread(target=_client, daemon=True)
    t.start()
    deadline = time.monotonic() + timeout
    while not ev.is_set() and time.monotonic() < deadline:
        bridge.pump(25.0)
        time.sleep(0.005)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    return holder["resp"]


def mat_diff(a, b) -> float:
    return max(abs(a[i][j] - b[i][j]) for i in range(4) for j in range(4))


class TestRiggingPhase3(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_p3_rig_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---- helpers -------------------------------------------------------
    def call(self, cmd, params):
        return rpc_call(self.bridge, cmd, params)

    def obj_update(self, params):
        return self.call("object_update", params)

    def pose(self, params):
        return self.call("armature_pose", params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

    def world(self, obj):
        bpy.context.view_layer.update()
        return obj.matrix_world.copy()

    def make_hero(self, name="Hero", **extra):
        params = {"action": "create_humanoid", "name": name}
        params.update(extra)
        self.assert_ok(self.pose(params))
        return bpy.data.objects[f"{name}_Rig"]

    def make_cube(self, name, col=None, loc=(0.0, 0.0, 0.0), size=1.0):
        mesh = bpy.data.meshes.new(name + "Mesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=size)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        obj.location = loc
        (col or bpy.context.scene.collection).objects.link(obj)
        return obj

    def fcurve_frames(self, id_data, data_path):
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(id_data.animation_data)
        frames = set()
        for fc in cb.fcurves:
            if fc.data_path == data_path:
                for kp in fc.keyframe_points:
                    frames.add(round(kp.co.x))
        return frames

    def posed_rig(self):
        rig = self.make_hero()
        rig.scale = (1.0, 2.0, 1.0)
        rig.rotation_euler = (0.0, 0.0, math.radians(30.0))
        pb = rig.pose.bones["head"]
        pb.rotation_quaternion = mathutils.Euler(
            (math.radians(20.0), 0.0, math.radians(15.0)), "XYZ"
        ).to_quaternion()
        bpy.context.view_layer.update()
        return rig

    def make_hat(self, name="Hat", col=None):
        hat = self.make_cube(name, col, loc=(0.3, 0.2, 1.9), size=0.2)
        hat.rotation_euler = (0.1, 0.7, 0.3)
        bpy.context.view_layer.update()
        return hat

    # ---- Task 4 --------------------------------------------------------
    def test_parent_bone_preserves_world_under_nonuniform_scale_and_follows_pose(self):
        rig = self.posed_rig()
        hat = self.make_hat()
        before = self.world(hat)
        basis_before = hat.matrix_basis.copy()
        res = self.assert_ok(
            self.obj_update({"name": "Hat", "parent_bone": {"armature": "Hero_Rig", "bone": "head"}})
        )
        self.assertLessEqual(mat_diff(self.world(hat), before), 1e-4)
        self.assertLessEqual(mat_diff(hat.matrix_basis, basis_before), 1e-9)
        self.assertEqual(hat.parent, rig)
        self.assertEqual(hat.parent_type, "BONE")
        self.assertEqual(hat.parent_bone, "head")
        self.assertEqual(res["parent"]["armature"], "Hero_Rig")
        self.assertEqual(res["parent"]["bone"], "head")
        self.assertEqual(res["parent"]["character_collection"], "Char_Hero")
        self.assertLessEqual(res["parent"]["world_error"], 1e-4)
        self.assertEqual([c.name for c in hat.users_collection], ["Char_Hero"])
        # follows the pose
        rig.pose.bones["head"].rotation_quaternion = mathutils.Euler((math.radians(-40.0), 0.0, 0.0), "XYZ").to_quaternion()
        moved = self.world(hat)
        self.assertGreater((moved.translation - before.translation).length, 0.01)
        # idempotent repeat keeps the (moved) world
        self.assert_ok(self.obj_update({"name": "Hat", "parent_bone": {"armature": "Hero_Rig", "bone": "head"}}))
        self.assertLessEqual(mat_diff(self.world(hat), moved), 1e-4)

    def test_parent_bone_hidden_excluded_constrained_and_preparented_hats(self):
        rig = self.posed_rig()
        call = {"armature": "Hero_Rig", "bone": "head"}

        # (1) hide_viewport=True
        h1 = self.make_hat("Hat1")
        before = self.world(h1)
        basis = h1.matrix_basis.copy()
        h1.hide_viewport = True
        res = self.assert_ok(self.obj_update({"name": "Hat1", "parent_bone": call}))
        self.assertEqual(res["parent"]["world_check"], "analytic")
        h1.hide_viewport = False
        self.assertLessEqual(mat_diff(self.world(h1), before), 1e-4)
        self.assertLessEqual(mat_diff(h1.matrix_basis, basis), 1e-9)

        # (2) hat lives in an excluded collection
        h2 = self.make_hat("Hat2")
        before = self.world(h2)
        basis = h2.matrix_basis.copy()
        hidden = bpy.data.collections.new("HiddenCol")
        bpy.context.scene.collection.children.link(hidden)
        hidden.objects.link(h2)
        bpy.context.scene.collection.objects.unlink(h2)
        bpy.context.view_layer.update()
        lc = bpy.context.view_layer.layer_collection.children["HiddenCol"]
        lc.exclude = True
        res = self.assert_ok(
            self.obj_update({"name": "Hat2", "parent_bone": dict(call, join_character_collection=False)})
        )
        self.assertEqual(res["parent"]["world_check"], "analytic")
        lc.exclude = False
        self.assertLessEqual(mat_diff(self.world(h2), before), 1e-4)
        self.assertLessEqual(mat_diff(h2.matrix_basis, basis), 1e-9)

        # (3) TRACK_TO constraint
        h3 = self.make_hat("Hat3")
        tgt = bpy.data.objects.new("TrackTgt", None)
        tgt.location = (3.0, -2.0, 4.0)
        bpy.context.scene.collection.objects.link(tgt)
        con = h3.constraints.new("TRACK_TO")
        con.target = tgt
        before = self.world(h3)
        basis = h3.matrix_basis.copy()
        res = self.assert_ok(self.obj_update({"name": "Hat3", "parent_bone": call}))
        self.assertEqual(res["parent"]["world_check"], "analytic")
        self.assertLessEqual(mat_diff(self.world(h3), before), 1e-4)
        self.assertLessEqual(mat_diff(h3.matrix_basis, basis), 1e-9)

        # (4) already parented to a scaled EMPTY with a non-identity parent inverse
        h4 = self.make_hat("Hat4")
        holder = bpy.data.objects.new("Holder", None)
        holder.location = (1.0, 2.0, 0.5)
        holder.rotation_euler = (0.0, 0.0, 0.6)
        holder.scale = (2.0, 0.5, 1.0)
        bpy.context.scene.collection.objects.link(holder)
        bpy.context.view_layer.update()
        h4.parent = holder
        h4.matrix_parent_inverse = mathutils.Matrix.Translation((0.4, -0.3, 0.2)) @ holder.matrix_world.inverted()
        before = self.world(h4)
        basis = h4.matrix_basis.copy()
        res = self.assert_ok(self.obj_update({"name": "Hat4", "parent_bone": call}))
        self.assertEqual(res["parent"]["world_check"], "evaluated")
        self.assertLessEqual(mat_diff(self.world(h4), before), 1e-4)
        self.assertLessEqual(mat_diff(h4.matrix_basis, basis), 1e-9)
        self.assertEqual(h4.parent, rig)

    def test_parent_bone_validation_and_char_collection_join(self):
        rig = self.posed_rig()
        props = bpy.data.collections.new("Props")
        bpy.context.scene.collection.children.link(props)
        hat = self.make_hat("Hat", props)
        call = {"armature": "Hero_Rig", "bone": "head"}

        self.assert_err(self.obj_update({"name": "Hat", "parent_bone": dict(call, bone="nope")}), "NOT_FOUND")
        self.assert_err(self.obj_update({"name": "Hat", "parent_bone": dict(call, armature="Missing_Rig")}), "NOT_FOUND")
        self.assert_err(self.obj_update({"name": "Hat", "parent_bone": dict(call, armature="Hero_Mesh")}), "INVALID_PARAMS")
        self.assert_err(self.obj_update({"name": "Hero_Rig", "parent_bone": call}), "INVALID_PARAMS")
        self.assertIsNone(hat.parent)

        # cycle: Hero_Rig -> child armature Foe_Rig
        foe = self.make_hero("Foe")
        foe.parent = rig
        bpy.context.view_layer.update()
        self.assert_err(
            self.obj_update({"name": "Hero_Rig", "parent_bone": {"armature": "Foe_Rig", "bone": "head"}}),
            "INVALID_PARAMS",
        )
        self.assertIsNone(rig.parent)

        # join_character_collection false keeps the original collections
        before = self.world(hat)
        res = self.assert_ok(
            self.obj_update({"name": "Hat", "parent_bone": dict(call, join_character_collection=False)})
        )
        self.assertIsNone(res["parent"]["character_collection"])
        self.assertEqual([c.name for c in hat.users_collection], ["Props"])
        self.assertLessEqual(mat_diff(self.world(hat), before), 1e-4)
        # default joins Char_Hero only
        res = self.assert_ok(self.obj_update({"name": "Hat", "parent_bone": call}))
        self.assertEqual(res["parent"]["character_collection"], "Char_Hero")
        self.assertEqual([c.name for c in hat.users_collection], ["Char_Hero"])

        # degenerate rig: previous parent state restored
        holder = bpy.data.objects.new("Holder", None)
        holder.location = (1.0, 0.0, 0.0)
        bpy.context.scene.collection.objects.link(holder)
        hat2 = self.make_hat("Hat2")
        hat2.parent = holder
        hat2.matrix_parent_inverse = holder.matrix_world.inverted()
        bpy.context.view_layer.update()
        pmi = hat2.matrix_parent_inverse.copy()
        before = self.world(hat2)
        rig.scale = (0.0, 0.0, 0.0)
        bpy.context.view_layer.update()
        self.assert_err(self.obj_update({"name": "Hat2", "parent_bone": call}), "INVALID_PARAMS")
        self.assertEqual(hat2.parent, holder)
        self.assertEqual(hat2.parent_type, "OBJECT")
        self.assertLessEqual(mat_diff(hat2.matrix_parent_inverse, pmi), 1e-9)
        self.assertLessEqual(mat_diff(self.world(hat2), before), 1e-4)

    def test_auto_key_inserts_or_warns_for_animated_targets(self):
        sc = bpy.context.scene
        cube = self.make_cube("KeyCube")
        cube.location = (0.0, 0.0, 0.0)
        cube.keyframe_insert("location", frame=1)
        sc.frame_set(10)

        res = self.assert_ok(self.obj_update({"name": "KeyCube", "location": [1.0, 2.0, 3.0]}))
        self.assertTrue(any("location" in w for w in res["warnings"]), res["warnings"])
        self.assertEqual(res.get("keyed", []), [])
        self.assertEqual(self.fcurve_frames(cube, "location"), {1})

        res = self.assert_ok(self.obj_update({"name": "KeyCube", "location": [1.0, 2.0, 3.0], "auto_key": True}))
        self.assertEqual(res["keyed"], ["location"])
        self.assertEqual(res["warnings"], [])
        self.assertEqual(self.fcurve_frames(cube, "location"), {1, 10})

        # un-animated object: nothing to key or warn about
        plain = self.make_cube("PlainCube")
        for ak in (False, True):
            res = self.assert_ok(self.obj_update({"name": "PlainCube", "location": [4.0, 4.0, 4.0], "auto_key": ak}))
            self.assertEqual(res["warnings"], [])
            self.assertEqual(res.get("keyed", []), [])
        self.assertIsNone(plain.animation_data)

        # camera lens (data channel)
        cam_data = bpy.data.cameras.new("KeyCamData")
        cam = bpy.data.objects.new("KeyCam", cam_data)
        sc.collection.objects.link(cam)
        cam_data.lens = 35.0
        cam_data.keyframe_insert("lens", frame=1)
        res = self.assert_ok(self.obj_update({"name": "KeyCam", "lens": 60.0}))
        self.assertTrue(any("lens" in w for w in res["warnings"]), res["warnings"])
        self.assertEqual(self.fcurve_frames(cam_data, "lens"), {1})
        res = self.assert_ok(self.obj_update({"name": "KeyCam", "lens": 70.0, "auto_key": True}))
        self.assertEqual(res["keyed"], ["lens"])
        self.assertEqual(self.fcurve_frames(cam_data, "lens"), {1, 10})

        # armature_pose set_pose
        rig = self.make_hero()
        pb = rig.pose.bones["upper_arm.L"]
        path = 'pose.bones["upper_arm.L"].rotation_quaternion'
        pb.keyframe_insert("rotation_quaternion", frame=1)
        sc.frame_set(10)
        res = self.assert_ok(
            self.pose({"action": "set_pose", "armature_name": "Hero_Rig", "bones": {"upper_arm.L": [0.0, 0.0, 30.0]}})
        )
        self.assertTrue(any("rotation_quaternion" in w for w in res["warnings"]), res["warnings"])
        self.assertEqual(self.fcurve_frames(rig, path), {1})
        res = self.assert_ok(
            self.pose(
                {
                    "action": "set_pose",
                    "armature_name": "Hero_Rig",
                    "bones": {"upper_arm.L": [0.0, 0.0, 30.0], "upper_arm.R": [0.0, 0.0, -30.0]},
                    "auto_key": True,
                }
            )
        )
        self.assertEqual(res["keyed"], ["upper_arm.L:rotation_quaternion"])
        self.assertEqual(res["warnings"], [])
        self.assertEqual(self.fcurve_frames(rig, path), {1, 10})
        self.assertNotIn(
            'pose.bones["upper_arm.R"].rotation_quaternion',
            {fc.data_path for fc in anim_utils.animdata_get_channelbag_for_assigned_slot(rig.animation_data).fcurves},
        )

    # ---- Task 5 --------------------------------------------------------
    def make_cylinder(self, name, col=None, loc=(0.0, 0.0, 1.25), radius=0.2, depth=0.5, segments=12):
        mesh = bpy.data.meshes.new(name + "Mesh")
        bm = bmesh.new()
        bmesh.ops.create_cone(
            bm, cap_ends=True, cap_tris=False, segments=segments, radius1=radius, radius2=radius, depth=depth
        )
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        obj.location = loc
        (col or bpy.context.scene.collection).objects.link(obj)
        return obj

    def equip(self, slot, **extra):
        params = {"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": slot}
        params.update(extra)
        return self.pose(params)

    def bone_groups(self, obj, rig):
        names = {b.name for b in rig.data.bones}
        return [vg.name for vg in obj.vertex_groups if vg.name in names]

    def vertex_weights(self, obj, rig):
        names = {b.name for b in rig.data.bones}
        out = []
        for v in obj.data.vertices:
            out.append(
                {obj.vertex_groups[g.group].name: g.weight for g in v.groups
                 if obj.vertex_groups[g.group].name in names and g.weight > 1e-6}
            )
        return out

    def eval_points(self, obj):
        deps = bpy.context.evaluated_depsgraph_get()
        ev = obj.evaluated_get(deps)
        me = ev.to_mesh()
        pts = [ev.matrix_world @ v.co for v in me.vertices]
        ev.to_mesh_clear()
        return pts

    def manual_transfer(self, body, dst, max_distance=0.5):
        with bpy.context.temp_override(
            object=body, active_object=body, selected_objects=[body, dst], selected_editable_objects=[body, dst]
        ):
            bpy.ops.object.data_transfer(
                use_reverse_transfer=False,
                data_type="VGROUP_WEIGHTS",
                use_create=True,
                vert_mapping="POLYINTERP_NEAREST",
                layers_select_src="ALL",
                layers_select_dst="NAME",
                mix_mode="REPLACE",
                use_max_distance=True,
                max_distance=max_distance,
            )

    def counts(self):
        return (
            len(bpy.data.objects),
            len(bpy.data.collections),
            len(bpy.data.meshes),
            len(bpy.data.armatures),
        )

    def test_equip_outfit_weights_transfer_in_rest_pose_deforms_with_pose(self):
        rig = self.make_hero("Hero", pose_preset="a_pose")
        body = bpy.data.objects["Hero_Mesh"]
        # strongly non-REST torso pose so that a posed transfer would differ from the REST transfer
        rig.pose.bones["chest"].rotation_quaternion = mathutils.Euler((math.radians(50.0), 0.0, 0.0), "XYZ").to_quaternion()
        rig.pose.bones["spine"].rotation_quaternion = mathutils.Euler((math.radians(-25.0), 0.0, 0.0), "XYZ").to_quaternion()
        shirt = self.make_cylinder("Shirt")
        self.assertEqual(len(shirt.data.vertices), 24)
        bpy.context.view_layer.update()
        mw_before = shirt.matrix_world.copy()

        # reference: manual transfer with the rig in REST on a copy
        ref = shirt.copy()
        ref.data = shirt.data.copy()
        ref.name = "ShirtRef"
        bpy.context.scene.collection.objects.link(ref)
        self.assertNotEqual(rig.pose.bones["upper_arm.L"].rotation_quaternion[:], (1.0, 0.0, 0.0, 0.0))
        rig.data.pose_position = "REST"
        bpy.context.view_layer.update()
        self.manual_transfer(body, ref)
        rig.data.pose_position = "POSE"
        bpy.context.view_layer.update()
        ref_weights = self.vertex_weights(ref, rig)
        bpy.data.objects.remove(ref, do_unlink=True)

        # D12: no bind_mode / max_distance / replace_existing -> auto / 0.5 / true
        res = self.assert_ok(self.equip("top", outfit_objects=["Shirt"]))
        eq = res["equipped"][0]
        self.assertEqual(eq["name"], "Shirt")
        self.assertEqual(eq["bind"], "weights")
        self.assertEqual(eq["fit_space"], "REST")
        self.assertEqual(eq["vertex_groups"], 19)
        self.assertEqual(eq["zero_weight_vertices"], 0)
        self.assertIsNone(eq["fallback_reason"])
        self.assertEqual(res["armature"], "Hero_Rig")
        self.assertEqual(res["slot"], "top")
        self.assertEqual(res["character_collection"], "Char_Hero")
        self.assertEqual(shirt.modifiers[0].name, "MCP_Armature")
        self.assertEqual(shirt.modifiers[0].type, "ARMATURE")
        self.assertEqual(shirt.modifiers[0].object, rig)
        self.assertEqual(shirt.parent, rig)
        self.assertEqual(shirt["mcp_outfit_slot"], "top")
        self.assertEqual(shirt["mcp_outfit_owner"], "Hero_Rig")
        self.assertEqual([c.name for c in shirt.users_collection], ["Char_Hero"])
        self.assertEqual(rig.data.pose_position, "POSE")
        bpy.context.view_layer.update()
        self.assertLessEqual(mat_diff(shirt.matrix_world, mw_before), 1e-4)

        # weights are the REST-pose weights
        got = self.vertex_weights(shirt, rig)
        self.assertEqual(len(got), len(ref_weights))
        for gv, rv in zip(got, ref_weights):
            self.assertEqual(set(gv), set(rv))
            for k in gv:
                self.assertAlmostEqual(gv[k], rv[k], places=4)

        # deforms with the pose
        base_pts = self.eval_points(shirt)
        chest_q = rig.pose.bones["chest"].rotation_quaternion.copy()
        rig.pose.bones["chest"].rotation_quaternion = mathutils.Euler((0.0, 0.0, math.radians(40.0)), "XYZ").to_quaternion()
        bpy.context.view_layer.update()
        moved = self.eval_points(shirt)
        self.assertGreater(max((a - b).length for a, b in zip(base_pts, moved)), 0.05)
        rig.pose.bones["chest"].rotation_quaternion = chest_q
        bpy.context.view_layer.update()

        # idempotent
        res = self.assert_ok(self.equip("top", outfit_objects=["Shirt"]))
        self.assertEqual(res["equipped"][0]["bind"], "weights")
        self.assertEqual(res["replaced"], [])
        self.assertEqual(len([m for m in shirt.modifiers if m.type == "ARMATURE"]), 1)
        self.assertEqual(len(self.bone_groups(shirt, rig)), 19)
        self.assertIn("Shirt", bpy.data.objects)

        # (h) silhouette mask coverage
        obj_ids, _asset_ids = bmb._collect_group_crypto_ids(["Hero"])
        self.assertIn("Shirt", obj_ids)

    def test_equip_outfit_auto_fallback_heat_bone_mode_and_slot_replacement(self):
        rig = self.make_hero("Hero")
        body = bpy.data.objects["Hero_Mesh"]

        # (a) far cube + auto -> heat fallback
        far = self.make_cube("Far", loc=(3.0, 0.0, 1.0), size=0.4)
        res = self.assert_ok(self.equip("far", outfit_objects=["Far"], bind_mode="auto", max_distance=0.3))
        eq = res["equipped"][0]
        self.assertEqual(eq["bind"], "heat")
        self.assertTrue(eq["fallback_reason"].startswith("zero_weight_vertices"), eq)
        self.assertEqual(far.modifiers[0].name, "MCP_Armature")
        self.assertEqual(far.parent, rig)
        self.assertGreater(len(self.bone_groups(far, rig)), 0)
        # (b) weights on the same far cube: bound with a zero-weight warning, never heat
        res = self.assert_ok(self.equip("far", outfit_objects=["Far"], bind_mode="weights", max_distance=0.3))
        eq = res["equipped"][0]
        self.assertEqual(eq["bind"], "weights")
        self.assertGreater(eq["zero_weight_vertices"], 0)
        self.assertTrue(any("zero_weight" in w for w in res["warnings"]), res["warnings"])

        # (c1) hidden body still transfers; hide_viewport restored
        shirt = self.make_cylinder("Shirt")
        body.hide_viewport = True
        res = self.assert_ok(self.equip("top", outfit_objects=["Shirt"], bind_mode="weights"))
        self.assertEqual(res["equipped"][0]["bind"], "weights")
        self.assertEqual(res["equipped"][0]["vertex_groups"], 19)
        self.assertTrue(body.hide_viewport)
        body.hide_viewport = False

        # (c2)/(c3) body in an excluded collection
        excl = bpy.data.collections.new("BodyExcluded")
        bpy.context.scene.collection.children.link(excl)
        for c in list(body.users_collection):
            c.objects.unlink(body)
        excl.objects.link(body)
        bpy.context.view_layer.update()
        lc = bpy.context.view_layer.layer_collection.children["BodyExcluded"]
        lc.exclude = True
        body.hide_viewport = True
        shirt2 = self.make_cylinder("Shirt2")
        before_counts = self.counts()
        self.assert_err(self.equip("top2", outfit_objects=["Shirt2"], bind_mode="weights"), "CONTEXT_ERROR")
        self.assertEqual(rig.data.pose_position, "POSE")
        self.assertTrue(body.hide_viewport)
        self.assertEqual(self.bone_groups(shirt2, rig), [])
        self.assertEqual([m for m in shirt2.modifiers if m.type == "ARMATURE"], [])
        self.assertNotIn("mcp_outfit_slot", shirt2)
        self.assertEqual(self.counts(), before_counts)
        res = self.assert_ok(self.equip("top2", outfit_objects=["Shirt2"], bind_mode="auto"))
        eq = res["equipped"][0]
        self.assertEqual(eq["bind"], "heat")
        self.assertEqual(eq["fallback_reason"], "body_not_evaluated")
        self.assertIn("body_not_evaluated:Hero_Mesh", res["warnings"])
        self.assertEqual(rig.data.pose_position, "POSE")
        self.assertTrue(body.hide_viewport)
        lc.exclude = False
        body.hide_viewport = False
        excl.objects.unlink(body)
        bpy.data.collections["Char_Hero"].objects.link(body)
        bpy.data.collections.remove(excl)
        bpy.context.view_layer.update()

        # (d) REST-fit bone mode
        hat = self.make_cube("Hat", loc=(0.0, 0.0, 1.8), size=0.2)
        bpy.context.view_layer.update()
        pb = rig.pose.bones["head"]
        pb.rotation_quaternion = mathutils.Euler((math.radians(30.0), 0.0, 0.0), "XYZ").to_quaternion()
        bpy.context.view_layer.update()
        mw_before = hat.matrix_world.copy()
        res = self.assert_ok(
            self.equip("hat", outfit_objects=["Hat"], bind_mode="bone", bone_name="head")
        )
        eq = res["equipped"][0]
        self.assertEqual(eq["bind"], "bone")
        self.assertEqual(eq["fit_space"], "REST")
        self.assertEqual(hat.parent, rig)
        self.assertEqual(hat.parent_type, "BONE")
        self.assertEqual(hat.parent_bone, "head")
        self.assertIn("rest_fit_pose_delta:Hat", res["warnings"])
        self.assertEqual(rig.data.pose_position, "POSE")
        bpy.context.view_layer.update()
        bone = rig.data.bones["head"]
        t_len = mathutils.Matrix.Translation((0.0, bone.length, 0.0))
        expected = rig.matrix_world @ pb.matrix @ t_len @ (rig.matrix_world @ bone.matrix_local @ t_len).inverted() @ mw_before
        self.assertLessEqual(mat_diff(hat.matrix_world, expected), 1e-4)
        self.assertGreater(mat_diff(hat.matrix_world, mw_before), 0.01)
        # head at REST: world == mw_before, no delta warning
        pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        bpy.context.view_layer.update()
        hat2 = self.make_cube("Hat2", loc=(0.1, 0.0, 1.8), size=0.2)
        bpy.context.view_layer.update()
        mw2 = hat2.matrix_world.copy()
        res = self.assert_ok(self.equip("hat2", outfit_objects=["Hat2"], bind_mode="bone", bone_name="head"))
        self.assertFalse([w for w in res["warnings"] if w.startswith("rest_fit_pose_delta")], res["warnings"])
        self.assertLessEqual(mat_diff(self.world(hat2), mw2), 1e-4)

        # (e) slot replacement
        a = self.make_cylinder("SlotA")
        b = self.make_cylinder("SlotB")
        self.assert_ok(self.equip("s1", outfit_objects=["SlotA"]))
        self.assertIn("SlotAMesh", bpy.data.meshes)
        res = self.assert_ok(self.equip("s1", outfit_objects=["SlotB"]))
        self.assertEqual(res["replaced"], ["SlotA"])
        self.assertNotIn("SlotA", bpy.data.objects)
        self.assertNotIn("SlotAMesh", bpy.data.meshes)
        self.assertIn("SlotAMesh", res["removed_data"])
        c = self.make_cylinder("SlotC")
        res = self.assert_ok(self.equip("s1", outfit_objects=["SlotC"], replace_existing=False))
        self.assertEqual(res["replaced"], [])
        self.assertIn("SlotB", bpy.data.objects)
        self.assertIn("slot_occupied_by:SlotB", res["warnings"])

        # (g) invalid outfits
        empty = bpy.data.objects.new("EmptyOutfit", None)
        bpy.context.scene.collection.objects.link(empty)
        self.assert_err(self.equip("g", outfit_objects=["EmptyOutfit"], bind_mode="auto"), "INVALID_PARAMS")
        self.assert_err(self.equip("g", outfit_objects=["Hero_Mesh"]), "INVALID_PARAMS")
        self.assert_err(self.equip("g", outfit_objects=["Hero_Rig"]), "INVALID_PARAMS")
        self.assert_err(self.equip("g", outfit_objects=["NoSuchOutfit"]), "NOT_FOUND")
        self.assert_err(self.equip("g", outfit_objects=["SlotC"], body_name="NoSuchBody"), "NOT_FOUND")
        self.assert_err(
            self.equip("g", outfit_objects=["SlotC"], bind_mode="bone", bone_name="nope"), "NOT_FOUND"
        )

    def test_equip_outfit_cleanup_exception_after_slot_replacement_is_best_effort(self):
        self.make_hero("Hero")
        self.make_cylinder("SlotA")
        self.assert_ok(self.equip("s1", outfit_objects=["SlotA"]))
        self.make_cylinder("SlotB")
        import bridge.common as bridge_common

        real = bridge_common._remove_if_orphan

        def boom(ids):
            if ids:
                raise RuntimeError("injected post-commit cleanup failure")
            return []

        bridge_common._remove_if_orphan = boom
        try:
            res = self.assert_ok(self.equip("s1", outfit_objects=["SlotB"]))
        finally:
            bridge_common._remove_if_orphan = real
        self.assertEqual(res["replaced"], ["SlotA"])
        self.assertNotIn("SlotA", bpy.data.objects)
        self.assertTrue(any("cleanup" in w for w in res["warnings"]), res["warnings"])

    def test_equipped_outfit_protrusion_appears_in_silhouette_mask(self):
        """5-8: an equipped outfit sticking out 0.3 m beyond the body must add mask pixels that sit inside
        the outfit's projected box (hide_render on/off difference), not merely 'a mask file exists'."""
        from bpy_extras.object_utils import world_to_camera_view
        import numpy as np

        rig = self.make_hero("Hero")
        self.assert_ok(
            self.call(
                "scene_manage",
                {
                    "action": "update_settings",
                    "render_engine": "BLENDER_EEVEE",
                    "samples": 2,
                    "resolution_x": 320,
                    "resolution_y": 180,
                },
            )
        )
        self.assert_ok(self.call("object_create", {"kind": "CAMERA", "name": "CamMaskR", "location": [0.0, -6.0, 1.2]}))
        bpy.context.scene.camera = bpy.data.objects["CamMaskR"]
        self.assert_ok(
            self.call("camera_timeline", {"action": "aim_camera", "camera_name": "CamMaskR", "target": [0.0, 0.0, 0.9]})
        )
        # 0.3 m cube whose far side is >= 0.3 m outside the widest body extent (x > 0.6 in the standing pose)
        pad = self.make_cube("Pauldron", loc=(0.9, 0.0, 1.2), size=0.3)
        bpy.context.view_layer.update()
        res = self.assert_ok(self.equip("pad", outfit_objects=["Pauldron"], bind_mode="bone", bone_name="chest"))
        self.assertEqual(res["equipped"][0]["bind"], "bone")
        bpy.context.view_layer.update()

        def read_mask(path):
            img = bpy.data.images.load(path)
            try:
                w, h = img.size
                px = np.empty(w * h * 4, dtype=np.float32)
                img.pixels.foreach_get(px)
            finally:
                bpy.data.images.remove(img)
            return px.reshape((h, w, 4))[:, :, 0] > 0.5  # rows bottom-up

        def render(tag):
            out_dir = os.path.join(self.tmp, f"mask_{tag}")
            r = self.assert_ok(
                self.call(
                    "render_capture",
                    {"mode": "camera", "camera_name": "CamMaskR", "passes": ["silhouette_mask"], "frame": 1, "samples": 2, "output_dir": out_dir},
                )
            )
            self.assertIn("Hero", r["files"]["silhouette_mask"])
            return read_mask(r["files"]["silhouette_mask"]["Hero"])

        mask_on = render("on")
        pad.hide_render = True
        mask_off = render("off")
        pad.hide_render = False
        self.assertEqual(mask_on.shape, mask_off.shape)
        h, w = mask_on.shape

        # projected box of the outfit (image rows are bottom-up in bpy pixels)
        cam = bpy.data.objects["CamMaskR"]
        pts = [world_to_camera_view(bpy.context.scene, cam, pad.matrix_world @ mathutils.Vector(c)) for c in pad.bound_box]
        x0 = max(0, int(math.floor(min(p.x for p in pts) * w)) - 2)
        x1 = min(w - 1, int(math.ceil(max(p.x for p in pts) * w)) + 2)
        y0 = max(0, int(math.floor(min(p.y for p in pts) * h)) - 2)
        y1 = min(h - 1, int(math.ceil(max(p.y for p in pts) * h)) + 2)

        diff = mask_on & ~mask_off
        self.assertFalse((mask_off & ~mask_on).any(), "the outfit must only ADD mask pixels")
        self.assertGreater(int(diff.sum()), 20, "outfit produced no extra mask pixels (outfit missing from silhouette?)")
        ys, xs = np.nonzero(diff)
        self.assertGreaterEqual(int(xs.min()), x0)
        self.assertLessEqual(int(xs.max()), x1)
        self.assertGreaterEqual(int(ys.min()), y0)
        self.assertLessEqual(int(ys.max()), y1)
        # and the body alone does not already cover the outfit box (it really protrudes)
        self.assertFalse(mask_off[y0 : y1 + 1, x0 : x1 + 1].all())
        self.assertGreater(int(diff[y0 : y1 + 1, x0 : x1 + 1].sum()), 0.4 * (x1 - x0 - 4) * (y1 - y0 - 4))

    def test_equip_outfit_append_from_blend_rollback_and_reequip_without_stray_rigs(self):
        rig = self.make_hero("Hero")
        body = bpy.data.objects["Hero_Mesh"]

        # an outfit collection written to a .blend
        coat_col = bpy.data.collections.new("Outfit_Coat")
        bpy.context.scene.collection.children.link(coat_col)
        coat = self.make_cylinder("Coat", coat_col)
        coat["mcp_outfit_slot"] = "stale_slot"  # file-borne tags must be dropped
        coat["mcp_outfit_owner"] = "Somebody"
        coat_path = os.path.join(self.tmp, "coat.blend")
        bpy.data.libraries.write(coat_path, {coat_col}, path_remap="RELATIVE_ALL", fake_user=True, compress=False)
        bpy.data.objects.remove(coat, do_unlink=True)
        bpy.data.collections.remove(coat_col)
        bpy.data.meshes.remove(bpy.data.meshes["CoatMesh"])

        # failure: collection missing in the file -> NOT_FOUND, nothing appended
        before = self.counts()
        self.assert_err(self.equip("coat", outfit_collection="Nope", filepath=coat_path), "NOT_FOUND")
        self.assertEqual(self.counts(), before)

        # failure after append: excluded body + weights -> CONTEXT_ERROR, rolled back
        excl = bpy.data.collections.new("BodyExcluded")
        bpy.context.scene.collection.children.link(excl)
        for c in list(body.users_collection):
            c.objects.unlink(body)
        excl.objects.link(body)
        bpy.context.view_layer.update()
        lc = bpy.context.view_layer.layer_collection.children["BodyExcluded"]
        lc.exclude = True
        before = self.counts()
        self.assert_err(
            self.equip("coat", outfit_collection="Outfit_Coat", filepath=coat_path, bind_mode="weights"),
            "CONTEXT_ERROR",
        )
        self.assertEqual(self.counts(), before)
        self.assertNotIn("Outfit_Coat", bpy.data.collections)
        self.assertEqual(rig.data.pose_position, "POSE")
        lc.exclude = False
        excl.objects.unlink(body)
        bpy.data.collections["Char_Hero"].objects.link(body)
        bpy.data.collections.remove(excl)
        bpy.context.view_layer.update()

        # success
        res = self.assert_ok(self.equip("coat", outfit_collection="Outfit_Coat", filepath=coat_path))
        self.assertEqual(res["appended"], ["Coat"])
        col = bpy.data.collections["Outfit_Coat"]
        self.assertIn(col, list(bpy.data.collections["Char_Hero"].children))
        self.assertEqual(col["mcp_outfit_owner"], "Hero_Rig")
        coat = bpy.data.objects["Coat"]
        self.assertEqual(coat["mcp_outfit_slot"], "coat")
        self.assertEqual(coat["mcp_outfit_owner"], "Hero_Rig")
        self.assertEqual(res["equipped"][0]["bind"], "weights")
        self.assertEqual(coat.parent, rig)

        # slot replacement removes the emptied appended collection
        shirt = self.make_cylinder("Shirt")
        res = self.assert_ok(self.equip("coat", outfit_objects=["Shirt"]))
        self.assertEqual(res["replaced"], ["Coat"])
        self.assertNotIn("Coat", bpy.data.objects)
        self.assertNotIn("Outfit_Coat", bpy.data.collections)

        # re-equip from an asset saved while equipped (the closure drags the rig along)
        jac_col = bpy.data.collections.new("Outfit_Jacket")
        bpy.context.scene.collection.children.link(jac_col)
        self.make_cylinder("Jacket", jac_col)
        self.assert_ok(self.equip("jacket", outfit_collection="Outfit_Jacket"))
        jacket = bpy.data.objects["Jacket"]
        self.assertEqual(jacket["mcp_outfit_slot"], "jacket")
        self.assertIn(jac_col, list(bpy.data.collections["Char_Hero"].children))
        jac_path = os.path.join(self.tmp, "jacket.blend")
        self.assert_ok(
            self.call("scene_manage", {"action": "save_asset_blend", "collection": "Outfit_Jacket", "filepath": jac_path})
        )
        self.assertIn("Hero_Rig", self.last_file_objects(jac_path))
        bpy.data.objects.remove(jacket, do_unlink=True)
        bpy.data.collections.remove(jac_col)
        bpy.data.meshes.remove(bpy.data.meshes["JacketMesh"])
        res = self.assert_ok(self.equip("outer", outfit_collection="Outfit_Jacket", filepath=jac_path))
        self.assertEqual(res["appended"], ["Jacket"])
        self.assertEqual([o.name for o in bpy.data.objects if o.type == "ARMATURE"], ["Hero_Rig"])
        self.assertEqual(len(bpy.data.armatures), 1)
        jacket = bpy.data.objects["Jacket"]
        arm_mods = [m for m in jacket.modifiers if m.type == "ARMATURE"]
        self.assertEqual(len(arm_mods), 1)
        self.assertEqual(arm_mods[0].object, rig)
        self.assertEqual(jacket.parent, rig)
        self.assertEqual(jacket["mcp_outfit_slot"], "outer")
        self.assertEqual(jacket["mcp_outfit_owner"], "Hero_Rig")

    def last_file_objects(self, path):
        with bpy.data.libraries.load(path, link=False) as (df, _dt):
            return list(df.objects)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestRiggingPhase3)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
