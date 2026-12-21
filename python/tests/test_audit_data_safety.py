"""Wave F2 (audit fixes): data protection, atomic CRUD, asset format contract, pose validation and pin tests.

Run: blender.exe --background --factory-startup --python-exit-code 1 --python python/tests/test_audit_data_safety.py
"""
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


def snap_binding(o) -> dict:
    """Test-local, implementation independent snapshot of everything C04 must preserve on an outfit."""
    groups = []
    for vg in o.vertex_groups:
        weights = {}
        for v in o.data.vertices:
            for g in v.groups:
                if g.group == vg.index:
                    weights[v.index] = g.weight
        groups.append({"name": vg.name, "lock": vg.lock_weight, "weights": weights})
    mods = []
    for m in o.modifiers:
        entry = {"name": m.name, "type": m.type}
        if m.type == "ARMATURE":
            entry.update(
                object=m.object.name if m.object else None,
                use_vertex_groups=m.use_vertex_groups,
                use_bone_envelopes=m.use_bone_envelopes,
                preserve=m.use_deform_preserve_volume,
                multi=m.use_multi_modifier,
                vertex_group=m.vertex_group,
                invert=m.invert_vertex_group,
            )
        mods.append(entry)
    return {
        "groups": groups,
        "active_index": o.vertex_groups.active_index,
        "mods": mods,
        "parent": o.parent.name if o.parent else None,
        "parent_type": o.parent_type,
        "parent_bone": o.parent_bone,
        "mpi": [list(r) for r in o.matrix_parent_inverse],
        "basis": [list(r) for r in o.matrix_basis],
        "world": [list(r) for r in o.matrix_world],
    }


class DataSafetyBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_f2_ds_")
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

    def pose(self, params):
        return self.call("armature_pose", params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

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

    def make_empty(self, name, loc=(0.0, 0.0, 0.0), col=None):
        o = bpy.data.objects.new(name, None)
        (col or bpy.context.scene.collection).objects.link(o)
        o.location = loc
        return o

    def make_rig(self, name, specs, loc=(0.0, 0.0, 0.0)):
        """specs: [(bone, head, tail, parent_or_None, roll)]"""
        arm_data = bpy.data.armatures.new(name + "Data")
        rig = bpy.data.objects.new(name, arm_data)
        bpy.context.scene.collection.objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        for spec in specs:
            bname, head, tail, parent = spec[:4]
            eb = arm_data.edit_bones.new(bname)
            eb.head, eb.tail = head, tail
            eb.roll = spec[4] if len(spec) > 4 else 0.0
            if parent:
                eb.parent = arm_data.edit_bones[parent]
        bpy.ops.object.mode_set(mode="OBJECT")
        rig.location = loc
        bpy.context.view_layer.update()
        return rig

    def two_bone_rig(self, name="Rig"):
        return self.make_rig(
            name,
            [("Bone", (0, 0, 0), (0, 0, 1), None), ("Bone2", (0, 0, 1), (0, 0, 2), "Bone")],
        )

    def channelbag(self, id_data):
        return anim_utils.animdata_get_channelbag_for_assigned_slot(id_data.animation_data)

    def key_state(self, id_data, data_path, index, frame):
        cb = self.channelbag(id_data)
        for fc in cb.fcurves:
            if fc.data_path == data_path and fc.array_index == index:
                for kp in fc.keyframe_points:
                    if abs(kp.co.x - frame) < 0.01:
                        return {
                            "co": tuple(kp.co),
                            "hl": tuple(kp.handle_left),
                            "hr": tuple(kp.handle_right),
                            "hlt": kp.handle_left_type,
                            "hrt": kp.handle_right_type,
                            "interp": kp.interpolation,
                        }
        return None


# ---- C04 helpers -------------------------------------------------------------


def _box_mesh(name, half_xy, z0, z1, cuts=4):
    mesh = bpy.data.meshes.new(name + "Mesh")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    for v in bm.verts:
        v.co = (v.co.x * 2.0 * half_xy, v.co.y * 2.0 * half_xy, z0 + (v.co.z + 0.5) * (z1 - z0))
    bmesh.ops.subdivide_edges(bm, edges=bm.edges[:], cuts=cuts, use_grid_fill=True)
    bm.normal_update()
    bm.to_mesh(mesh)
    bm.free()
    return mesh


class TestC04OutfitBinding(DataSafetyBase):
    def make_body(self, weighted: bool):
        mesh = _box_mesh("Body", 0.25, 0.0, 2.0)
        body = bpy.data.objects.new("Body", mesh)
        bpy.context.scene.collection.objects.link(body)
        if weighted:
            g1 = body.vertex_groups.new(name="Bone")
            g2 = body.vertex_groups.new(name="Bone2")
            for v in mesh.vertices:
                t = min(1.0, max(0.0, v.co.z / 2.0))
                g1.add([v.index], 1.0 - t, "REPLACE")
                g2.add([v.index], t, "REPLACE")
        return body

    def make_outfit(self, name, rig, holder=None, loc=(0.0, 0.0, 0.0), bind_existing=True):
        mesh = _box_mesh(name, 0.3, 0.1, 1.9)
        o = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(o)
        o.location = loc
        if bind_existing:
            pin = o.vertex_groups.new(name="Pin")
            bone = o.vertex_groups.new(name="Bone")
            pin.lock_weight = True
            for v in mesh.vertices:
                pin.add([v.index], 0.25, "REPLACE")
                bone.add([v.index], 0.5 + 0.1 * (v.index % 3), "REPLACE")
            o.vertex_groups.active_index = 1
            m = o.modifiers.new("Original", "ARMATURE")
            m.object = rig
            m.use_deform_preserve_volume = True
            o.modifiers.new("Sub", "SUBSURF")
        if holder is not None:
            o.parent = holder
            o.matrix_parent_inverse = holder.matrix_world.inverted()
        bpy.context.view_layer.update()
        return o

    def scene_counts(self):
        return (len(bpy.data.objects), len(bpy.data.meshes))

    def assert_no_stage(self):
        self.assertEqual([o.name for o in bpy.data.objects if o.name.startswith("_mcp_stage_")], [])
        self.assertEqual([m.name for m in bpy.data.meshes if m.name.startswith("_mcp_stage_")], [])

    def test_c04_failed_weight_transfer_preserves_existing_outfit_binding(self):
        rig = self.two_bone_rig()
        self.make_body(weighted=False)
        holder = self.make_empty("Holder", loc=(0.0, 0.5, 0.0))
        outfit = self.make_outfit("Outfit", rig, holder)
        before = snap_binding(outfit)
        counts = self.scene_counts()
        resp = self.pose(
            {
                "action": "equip_outfit",
                "armature_name": "Rig",
                "slot": "shirt",
                "outfit_objects": ["Outfit"],
                "bind_mode": "weights",
                "body_name": "Body",
            }
        )
        self.assert_err(resp, "CONTEXT_ERROR")
        self.assertEqual(snap_binding(outfit), before)
        self.assert_no_stage()
        self.assertEqual(self.scene_counts(), counts)
        self.assertNotIn("mcp_outfit_slot", outfit.keys())

    def test_c04_successful_rebind_replaces_only_bone_groups_and_armature_modifier(self):
        rig = self.two_bone_rig()
        body = self.make_body(weighted=True)
        outfit = self.make_outfit("Outfit", rig)
        # reference: direct transfer onto a pristine copy
        ref = outfit.copy()
        ref.data = outfit.data.copy()
        bpy.context.scene.collection.objects.link(ref)
        for m in list(ref.modifiers):
            ref.modifiers.remove(m)
        for vg in list(ref.vertex_groups):
            ref.vertex_groups.remove(vg)
        bpy.context.view_layer.update()
        with bpy.context.temp_override(
            object=body, active_object=body, selected_objects=[body, ref], selected_editable_objects=[body, ref]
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
                max_distance=0.5,
            )
        ref_w = {}
        for vg in ref.vertex_groups:
            ref_w[vg.name] = {
                v.index: g.weight for v in ref.data.vertices for g in v.groups if g.group == vg.index
            }
        self.assertEqual(sorted(ref_w), ["Bone", "Bone2"])
        bpy.data.objects.remove(ref, do_unlink=True)

        res = self.assert_ok(
            self.pose(
                {
                    "action": "equip_outfit",
                    "armature_name": "Rig",
                    "slot": "shirt",
                    "outfit_objects": ["Outfit"],
                    "bind_mode": "weights",
                    "body_name": "Body",
                }
            )
        )
        self.assertEqual(res["equipped"][0]["bind"], "weights")
        self.assertEqual([vg.name for vg in outfit.vertex_groups], ["Pin", "Bone", "Bone2"])
        self.assertEqual([(m.name, m.type) for m in outfit.modifiers], [("MCP_Armature", "ARMATURE"), ("Sub", "SUBSURF")])
        for v in outfit.data.vertices:
            w = {outfit.vertex_groups[g.group].name: g.weight for g in v.groups}
            self.assertAlmostEqual(w["Pin"], 0.25, places=5)
            for name in ("Bone", "Bone2"):
                self.assertAlmostEqual(w.get(name, 0.0), ref_w[name].get(v.index, 0.0), places=5)
        self.assert_no_stage()
        self.assertEqual(outfit.get("mcp_outfit_slot"), "shirt")

    def test_c04_commit_failure_on_second_outfit_restores_both(self):
        rig = self.two_bone_rig()
        self.make_body(weighted=True)
        out_a = self.make_outfit("OutA", rig)
        out_b = self.make_outfit("OutB", rig, loc=(0.0, 0.05, 0.0))
        before = {o.name: snap_binding(o) for o in (out_a, out_b)}
        import bridge.rig as bridge_rig

        real = bridge_rig._reparent_keep_world
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("injected second reparent failure")
            return real(*args, **kwargs)

        bridge_rig._reparent_keep_world = flaky
        try:
            resp = self.pose(
                {
                    "action": "equip_outfit",
                    "armature_name": "Rig",
                    "slot": "shirt",
                    "outfit_objects": ["OutA", "OutB"],
                    "bind_mode": "weights",
                    "body_name": "Body",
                }
            )
        finally:
            bridge_rig._reparent_keep_world = real
        self.assertFalse(resp["ok"], resp)
        self.assertGreaterEqual(calls["n"], 2)
        for o in (out_a, out_b):
            self.assertEqual(snap_binding(o), before[o.name], o.name)
            self.assertNotIn("mcp_outfit_slot", o.keys())
        self.assert_no_stage()

    def test_c04_heat_fallback_is_staged(self):
        rig = self.two_bone_rig()
        outfit = self.make_outfit("Outfit", rig, bind_existing=False)
        pin = outfit.vertex_groups.new(name="Pin")
        for v in outfit.data.vertices:
            pin.add([v.index], 0.4, "REPLACE")
        outfit.modifiers.new("Sub", "SUBSURF")
        counts = self.scene_counts()
        res = self.assert_ok(
            self.pose(
                {
                    "action": "equip_outfit",
                    "armature_name": "Rig",
                    "slot": "shirt",
                    "outfit_objects": ["Outfit"],
                    "bind_mode": "auto",
                }
            )
        )
        self.assertEqual(res["equipped"][0]["bind"], "heat")
        names = [vg.name for vg in outfit.vertex_groups]
        self.assertIn("Pin", names)
        self.assertTrue({"Bone", "Bone2"} & set(names))
        self.assertEqual([m.name for m in outfit.modifiers], ["MCP_Armature", "Sub"])
        self.assert_no_stage()
        self.assertEqual(self.scene_counts(), counts)
        self.assertEqual(outfit.parent, rig)

    def test_outfit_binding_snapshot_restore_round_trip(self):
        rig = self.two_bone_rig()
        holder = self.make_empty("Holder", loc=(0.0, 0.5, 0.0))
        outfit = self.make_outfit("Outfit", rig, holder)
        before = snap_binding(outfit)
        snap = bmb._snapshot_outfit_binding(outfit)
        for m in [m for m in outfit.modifiers if m.type == "ARMATURE"]:
            outfit.modifiers.remove(m)
        for vg in list(outfit.vertex_groups):
            outfit.vertex_groups.remove(vg)
        outfit.modifiers.new("MCP_Armature", "ARMATURE")
        outfit.parent = None
        bmb._restore_outfit_binding(outfit, snap)
        self.assertEqual(snap_binding(outfit), before)


# ---- F2.2 --------------------------------------------------------------------


class TestAtomicCrud(DataSafetyBase):
    def test_c01_object_delete_is_atomic_and_dedupes_hierarchy(self):
        self.make_cube("DeleteMe")
        resp = self.call("object_delete", {"names": ["DeleteMe", "Missing"]})
        err = self.assert_err(resp, "NOT_FOUND")
        self.assertEqual(err["details"]["missing"], ["Missing"])
        self.assertIn("DeleteMe", bpy.data.objects)

        parent = self.make_cube("Parent")
        child = self.make_cube("Child")
        grand = self.make_cube("Grand")
        keep = self.make_cube("Keep")
        child.parent = parent
        grand.parent = child
        res = self.assert_ok(
            self.call("object_delete", {"names": ["Child", "Parent"], "delete_hierarchy": True})
        )
        self.assertEqual(res["deleted"], ["Child", "Parent", "Grand"])
        for n in ("Child", "Parent", "Grand"):
            self.assertNotIn(n, bpy.data.objects)
        self.assertIn("Keep", bpy.data.objects)
        self.assertIn("DeleteMe", bpy.data.objects)

        resp = self.call("object_delete", {"names": ["Keep", 3]})
        self.assert_err(resp, "INVALID_PARAMS")
        self.assertIn("Keep", bpy.data.objects)

    def _replace_scene(self):
        col = bpy.data.collections.new("Hi")
        self.make_cube("HiObj", col)
        bpy.context.scene.collection.children.link(col)
        ph = self.make_empty("PH", loc=(1.0, 2.0, 0.5))
        ph.rotation_euler = (0.1, 0.2, math.radians(40))
        ph.scale = (1.5, 0.7, 2.0)
        bpy.context.view_layer.update()
        kids = []
        for i, loc in enumerate(((0.3, 0.0, 1.0), (0.0, 0.4, -1.0))):
            k = self.make_empty(f"Kid{i}", loc=loc)
            k.parent = ph
            k.matrix_parent_inverse = ph.matrix_world.inverted()
            kids.append(k)
        bpy.context.view_layer.update()
        return ph, kids

    def _kid_state(self, kid):
        bpy.context.view_layer.update()
        return (kid.parent, kid.parent_type, kid.parent_bone, [list(r) for r in kid.matrix_parent_inverse], kid.matrix_world.copy())

    def _run_replace_with_injection(self, exc_factory):
        ph, kids = self._replace_scene()
        before = [self._kid_state(k) for k in kids]
        import bridge.objects as bridge_objects

        real = bridge_objects._reparent_keep_world
        calls = {"n": 0}

        def flaky(obj, parent, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:
                obj.parent = parent
                raise exc_factory()
            return real(obj, parent, *args, **kwargs)

        bridge_objects._reparent_keep_world = flaky
        try:
            with self.assertRaises(BaseException) as ctx:
                bmb._perform_replace_with_collection(ph, {"replace_with_collection": "Hi"}, True, [])
        finally:
            bridge_objects._reparent_keep_world = real
        self.assertEqual(calls["n"], 2)
        self.assertIn("PH", bpy.data.objects)
        self.assertEqual([o.name for o in bpy.data.objects if o.name.endswith("__mcp_tmp")], [])
        for k, b in zip(kids, before):
            after = self._kid_state(k)
            self.assertIs(after[0], b[0], k.name)
            self.assertEqual(after[1:4], b[1:4], k.name)
            self.assertLessEqual(mat_diff(after[4], b[4]), 1e-6, k.name)
        return ctx.exception

    def test_c10_replace_with_collection_restores_all_children_on_any_exception(self):
        exc = self._run_replace_with_injection(lambda: RuntimeError("injected"))
        self.assertIsInstance(exc, RuntimeError)

    def test_c10_replace_with_collection_restores_children_on_keyboard_interrupt(self):
        exc = self._run_replace_with_injection(KeyboardInterrupt)
        self.assertIsInstance(exc, KeyboardInterrupt)

    def test_c10_cleanup_exception_after_commit_keeps_replacement_consistent(self):
        """Once the placeholder has been removed the replacement is committed: a later orphan-cleanup failure must
        not turn that committed state into a reported rollback (the original object identity is already gone)."""
        ph, kids = self._replace_scene()
        ph_ptr = ph.as_pointer()
        before = [self._kid_state(k) for k in kids]
        warnings = []
        import bridge.common as bridge_common

        real = bridge_common._remove_if_orphan

        def boom(_ids):
            raise RuntimeError("injected post-commit cleanup failure")

        bridge_common._remove_if_orphan = boom
        try:
            inst, info = bmb._perform_replace_with_collection(
                ph, {"replace_with_collection": "Hi"}, True, warnings
            )
        finally:
            bridge_common._remove_if_orphan = real

        self.assertNotIn(ph_ptr, {o.as_pointer() for o in bpy.data.objects})
        self.assertEqual(inst.name, "PH")
        self.assertEqual(inst.instance_type, "COLLECTION")
        self.assertEqual(inst.instance_collection.name, "Hi")
        self.assertEqual([o.name for o in bpy.data.objects if o.name.endswith("__mcp_tmp")], [])
        self.assertEqual(info["placeholder"], "PH")
        self.assertEqual(info["instance"], "PH")
        self.assertEqual(info["children_reparented"], ["Kid0", "Kid1"])
        self.assertEqual(info["removed_data"], [])
        self.assertTrue(any("cleanup" in w for w in warnings), warnings)
        for k, b in zip(kids, before):
            after = self._kid_state(k)
            self.assertIs(after[0], inst, k.name)
            self.assertLessEqual(mat_diff(after[4], b[4]), 1e-6, k.name)

    def test_c02_collection_create_missing_parent_leaves_no_orphan(self):
        resp = self.call("collection_crud", {"action": "create", "name": "OrphanTest", "parent": "Missing"})
        self.assert_err(resp, "NOT_FOUND")
        self.assertNotIn("OrphanTest", bpy.data.collections)


# ---- F2.3 --------------------------------------------------------------------


class TestReadAndAssetContract(DataSafetyBase):
    def test_a03_object_read_single_include_bounds_contract(self):
        self.make_cube("Cube")
        self.assertIn("world_bounds", self.assert_ok(self.call("object_read", {"name": "Cube"})))
        self.assertIn("world_bounds", self.assert_ok(self.call("object_read", {"name": "Cube", "include_bounds": True})))
        res = self.assert_ok(self.call("object_read", {"name": "Cube", "include_bounds": False}))
        self.assertNotIn("world_bounds", res)
        self.assert_err(self.call("object_read", {"name": "Cube", "include_bounds": "no"}), "INVALID_PARAMS")
        listing = self.assert_ok(self.call("object_read", {}))
        self.assertTrue(listing["objects"])
        self.assertTrue(all("world_bounds" not in o for o in listing["objects"]))
        listing = self.assert_ok(self.call("object_read", {"include_bounds": True}))
        self.assertTrue(all("world_bounds" in o for o in listing["objects"]))

    def test_b03_object_read_missing_collection_not_found(self):
        col = bpy.data.collections.new("ColA")
        bpy.context.scene.collection.children.link(col)
        self.make_cube("InA", col)
        self.make_cube("Outside")
        self.assert_err(self.call("object_read", {"collection": "Missing"}), "NOT_FOUND")
        res = self.assert_ok(self.call("object_read", {"collection": "ColA"}))
        self.assertEqual([o["name"] for o in res["objects"]], ["InA"])

    def test_a04_import_export_format_extension_contract(self):
        self.make_cube("Exported")
        obj_path = os.path.join(self.tmp, "test.obj")
        resp = self.call("scene_manage", {"action": "export_asset", "filepath": obj_path, "format": "glb"})
        self.assert_err(resp, "INVALID_PARAMS")
        self.assertFalse(os.path.exists(obj_path))

        gltf = os.path.join(self.tmp, "g", "t.gltf")
        res = self.assert_ok(self.call("scene_manage", {"action": "export_asset", "filepath": gltf}))
        self.assertEqual(res["format"], "gltf")
        self.assertTrue(os.path.isfile(gltf))
        self.assertTrue(os.path.isfile(os.path.join(self.tmp, "g", "t.bin")))
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "g", "t.glb")))

        glb = os.path.join(self.tmp, "t2.glb")
        res = self.assert_ok(self.call("scene_manage", {"action": "export_asset", "filepath": glb, "format": "GLB"}))
        self.assertEqual(res["format"], "glb")
        self.assertTrue(os.path.isfile(glb))

        n_before = len(bpy.data.objects)
        self.assert_err(
            self.call("scene_manage", {"action": "import_asset", "filepath": gltf, "format": "fbx"}), "INVALID_PARAMS"
        )
        self.assertEqual(len(bpy.data.objects), n_before)
        imp = self.assert_ok(self.call("scene_manage", {"action": "import_asset", "filepath": gltf}))
        self.assertGreaterEqual(imp["total_imported"], 1)
        self.assertEqual(imp["format"], "gltf")


# ---- F2.4 --------------------------------------------------------------------


class TestPoseValidation(DataSafetyBase):
    def keyframe(self, rig, **extra):
        params = {"action": "keyframe_pose", "armature_name": rig.name}
        params.update(extra)
        return self.pose(params)

    def test_a01_c05_keyframe_pose_validates_before_mutation(self):
        rig = self.two_bone_rig()
        err = self.assert_err(self.keyframe(rig, frame=3, bone_names=["Missing"]), "NOT_FOUND")
        self.assertEqual(err["details"]["missing"], ["Missing"])
        self.assertIsNone(rig.animation_data)
        self.assertEqual(len(bpy.data.actions), 0)
        self.assert_err(self.keyframe(rig, frame=3, bone_names=[]), "INVALID_PARAMS")
        self.assertEqual(len(bpy.data.actions), 0)
        self.assert_err(self.keyframe(rig, frame=3, interpolation="INVALID"), "INVALID_PARAMS")
        self.assertEqual(len(bpy.data.actions), 0)
        self.assertIsNone(rig.animation_data)

        res = self.assert_ok(self.keyframe(rig, frame=3, bones={"Bone": [0, 0, 0]}))
        self.assertEqual(res["keyed_bones"], ["Bone"])
        res = self.assert_ok(self.keyframe(rig, frame=7, bone_names=["Bone"], interpolation="linear"))
        self.assertEqual(res["interpolation"], "LINEAR")
        cb = self.channelbag(rig)
        found = 0
        for fc in cb.fcurves:
            for kp in fc.keyframe_points:
                if round(kp.co.x) == 7:
                    found += 1
                    self.assertEqual(kp.interpolation, "LINEAR", fc.data_path)
        self.assertGreater(found, 0)

    def _inject_failure_on_bone2(self):
        orig = bmb._KeyInsertLog.insert

        def failing(log, owner, data_path, frame, *a, **k):
            if getattr(owner, "name", None) == "Bone2":
                raise RuntimeError("injected keyframe_insert failure")
            return orig(log, owner, data_path, frame, *a, **k)

        return orig, failing

    def test_a01_c05_failure_on_second_bone_removes_created_action(self):
        rig = self.two_bone_rig()
        orig, failing = self._inject_failure_on_bone2()
        bmb._KeyInsertLog.insert = failing
        try:
            resp = self.keyframe(rig, frame=4, bone_names=["Bone", "Bone2"])
        finally:
            bmb._KeyInsertLog.insert = orig
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(len(bpy.data.actions), 0)
        self.assertIsNone(rig.animation_data)

        # pre-existing Action: its existing keys are untouched
        rig.pose.bones["Bone"].location = (1.0, 0.0, 0.0)
        rig.pose.bones["Bone"].keyframe_insert("location", frame=1)
        n_keys = sum(len(fc.keyframe_points) for fc in self.channelbag(rig).fcurves)
        n_curves = len(self.channelbag(rig).fcurves)
        action = rig.animation_data.action
        bmb._KeyInsertLog.insert = failing
        try:
            resp = self.keyframe(rig, frame=4, bone_names=["Bone", "Bone2"])
        finally:
            bmb._KeyInsertLog.insert = orig
        self.assertFalse(resp["ok"], resp)
        self.assertIs(rig.animation_data.action, action)
        self.assertEqual(sum(len(fc.keyframe_points) for fc in self.channelbag(rig).fcurves), n_keys)
        self.assertEqual(len(self.channelbag(rig).fcurves), n_curves)

    def test_a01_c05_key_rollback_preserves_existing_drivers(self):
        rig = self.two_bone_rig()
        fc = rig.driver_add('pose.bones["Bone"].rotation_euler', 0)
        fc.driver.type = "SCRIPTED"
        fc.driver.expression = "frame*0"
        self.assertEqual(len(rig.animation_data.drivers), 1)
        self.assertIsNone(rig.animation_data.action)
        orig, failing = self._inject_failure_on_bone2()
        bmb._KeyInsertLog.insert = failing
        try:
            resp = self.keyframe(rig, frame=4, bone_names=["Bone", "Bone2"])
        finally:
            bmb._KeyInsertLog.insert = orig
        self.assertFalse(resp["ok"], resp)
        self.assertIsNotNone(rig.animation_data)
        self.assertEqual(len(rig.animation_data.drivers), 1)
        drv = rig.animation_data.drivers[0]
        self.assertEqual(drv.data_path, 'pose.bones["Bone"].rotation_euler')
        self.assertEqual(drv.array_index, 0)
        self.assertEqual(drv.driver.expression, "frame*0")
        self.assertIsNone(rig.animation_data.action)
        self.assertEqual(len(bpy.data.actions), 0)

    def _key_related_data_action(self, rig):
        """Give `rig.data` (not the object) an Action with keys (1, 1.0) and (10, 2.0) on custom property "foo"."""
        rig.data["foo"] = 1.0
        rig.data.keyframe_insert('["foo"]', frame=1)
        rig.data["foo"] = 2.0
        rig.data.keyframe_insert('["foo"]', frame=10)
        action = rig.data.animation_data.action
        self.assertIsNotNone(action)
        self.assertIsNone(rig.animation_data)
        return action

    def _foo_keys(self, rig):
        cb = self.channelbag(rig.data)
        fcs = [fc for fc in cb.fcurves if fc.data_path == '["foo"]']
        self.assertEqual(len(fcs), 1)
        return sorted((round(kp.co.x), round(kp.co.y, 6)) for kp in fcs[0].keyframe_points)

    def _failing_keyframe_pose(self, rig):
        orig, failing = self._inject_failure_on_bone2()
        bmb._KeyInsertLog.insert = failing
        try:
            return self.keyframe(rig, frame=4, bone_names=["Bone", "Bone2"])
        finally:
            bmb._KeyInsertLog.insert = orig

    def test_a01_c05_key_rollback_keeps_related_id_action(self):
        """I-2: Blender reuses the related ID's (rig.data) Action for the object; a failed call must not delete it."""
        # case 1: the object has no animation_data at all
        rig = self.two_bone_rig()
        action = self._key_related_data_action(rig)
        slots_before = {s.identifier for s in action.slots}
        resp = self._failing_keyframe_pose(rig)
        self.assertFalse(resp["ok"], resp)
        self.assertIsNone(rig.animation_data)
        self.assertIsNotNone(rig.data.animation_data)
        self.assertIs(rig.data.animation_data.action, action)
        self.assertIn(action, list(bpy.data.actions))
        self.assertEqual(self._foo_keys(rig), [(1, 1.0), (10, 2.0)])
        self.assertEqual({s.identifier for s in action.slots}, slots_before, "empty slot created by the call must be removed")

        # case 2: the object only has a driver (animation_data present, action None)
        rig2 = self.two_bone_rig("Rig2")
        action2 = self._key_related_data_action(rig2)
        slots_before2 = {s.identifier for s in action2.slots}
        fc = rig2.driver_add('pose.bones["Bone"].rotation_euler', 0)
        fc.driver.type = "SCRIPTED"
        fc.driver.expression = "frame*0"
        self.assertIsNone(rig2.animation_data.action)
        resp = self._failing_keyframe_pose(rig2)
        self.assertFalse(resp["ok"], resp)
        self.assertIsNotNone(rig2.animation_data)
        self.assertEqual(len(rig2.animation_data.drivers), 1)
        self.assertEqual(rig2.animation_data.drivers[0].driver.expression, "frame*0")
        self.assertIsNone(rig2.animation_data.action)
        self.assertIs(rig2.data.animation_data.action, action2)
        self.assertIn(action2, list(bpy.data.actions))
        self.assertEqual(self._foo_keys(rig2), [(1, 1.0), (10, 2.0)])
        self.assertEqual({s.identifier for s in action2.slots}, slots_before2)

    def test_a01_c05_key_rollback_restores_none_slot_on_empty_action(self):
        rig = self.two_bone_rig()
        rig.animation_data_create()
        act = bpy.data.actions.new("EmptyAction")
        rig.animation_data.action = act
        self.assertIsNone(rig.animation_data.action_slot)
        self.assertEqual(len(act.slots), 0)
        resp = self._failing_keyframe_pose(rig)
        self.assertFalse(resp["ok"], resp)
        self.assertIs(rig.animation_data.action, act)
        self.assertIsNone(rig.animation_data.action_slot)
        self.assertEqual(len(act.slots), 0, "the slot created by the failed call must be removed")
        self.assertEqual(len(bpy.data.actions), 1)

    def test_a01_c05_key_rollback_restores_none_slot_and_keeps_existing_slots(self):
        rig = self.two_bone_rig()
        action = self._key_related_data_action(rig)
        slots_before = {s.identifier for s in action.slots}
        rig.animation_data_create()
        rig.animation_data.action = action
        rig.animation_data.action_slot = None
        self.assertIsNone(rig.animation_data.action_slot)
        resp = self._failing_keyframe_pose(rig)
        self.assertFalse(resp["ok"], resp)
        self.assertIs(rig.animation_data.action, action)
        self.assertIsNone(rig.animation_data.action_slot)
        self.assertEqual({s.identifier for s in action.slots}, slots_before)
        self.assertEqual(self._foo_keys(rig), [(1, 1.0), (10, 2.0)])
        self.assertEqual(len(bpy.data.actions), 1)

    def test_a01_c05_key_rollback_restores_same_frame_existing_keys(self):
        rig = self.two_bone_rig()
        pb = rig.pose.bones["Bone"]
        pb.location = (0.0, 0.0, 0.0)
        pb.keyframe_insert("location", frame=1)
        pb.location = (1.0, 2.0, 3.0)
        pb.keyframe_insert("location", frame=5)
        dp = 'pose.bones["Bone"].location'
        for fc in self.channelbag(rig).fcurves:
            if fc.data_path != dp:
                continue
            for kp in fc.keyframe_points:
                if round(kp.co.x) == 5:
                    kp.handle_left_type = "FREE"
                    kp.handle_right_type = "FREE"
                    kp.handle_left = (kp.co.x - 2.0, kp.co.y - 0.5)
                    kp.handle_right = (kp.co.x + 2.0, kp.co.y + 0.5)
                    kp.interpolation = "CONSTANT"
        saved5 = [self.key_state(rig, dp, i, 5) for i in range(3)]
        saved1 = [self.key_state(rig, dp, i, 1) for i in range(3)]
        n_curves = len(self.channelbag(rig).fcurves)
        pb.location = (9.0, 9.0, 9.0)
        orig, failing = self._inject_failure_on_bone2()
        bmb._KeyInsertLog.insert = failing
        try:
            resp = self.keyframe(rig, frame=5, bone_names=["Bone", "Bone2"])
        finally:
            bmb._KeyInsertLog.insert = orig
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(len(self.channelbag(rig).fcurves), n_curves)
        for i in range(3):
            now = self.key_state(rig, dp, i, 5)
            self.assertIsNotNone(now, f"frame 5 key {i} was deleted")
            for key in ("co", "hl", "hr"):
                for a, b in zip(now[key], saved5[i][key]):
                    self.assertAlmostEqual(a, b, places=6, msg=f"{key}[{i}]")
            for key in ("hlt", "hrt", "interp"):
                self.assertEqual(now[key], saved5[i][key], key)
            self.assertEqual(self.key_state(rig, dp, i, 1), saved1[i])

    def test_c06_set_pose_is_atomic(self):
        rig = self.two_bone_rig()
        pb = rig.pose.bones["Bone"]
        self.assert_err(
            self.pose({"action": "set_pose", "armature_name": "Rig", "bones": {"Bone": [30, 0, 0], "Missing": [0, 0, 0]}}),
            "NOT_FOUND",
        )
        self.assertAlmostEqual(abs(pb.rotation_quaternion.w), 1.0, places=6)
        self.assert_err(
            self.pose({"action": "set_pose", "armature_name": "Rig", "bones": {"Bone": [30, 0]}}), "INVALID_PARAMS"
        )
        self.assertAlmostEqual(abs(pb.rotation_quaternion.w), 1.0, places=6)
        self.assert_err(
            self.pose(
                {
                    "action": "set_pose",
                    "armature_name": "Rig",
                    "bones": {"Bone2": [10, 0, 0], "Bone": {"rotation_deg": [1, 2, "x"]}},
                }
            ),
            "INVALID_PARAMS",
        )
        self.assertAlmostEqual(abs(pb.rotation_quaternion.w), 1.0, places=6)
        self.assertAlmostEqual(abs(rig.pose.bones["Bone2"].rotation_quaternion.w), 1.0, places=6)
        self.assert_ok(
            self.pose({"action": "set_pose", "armature_name": "Rig", "bones": {"Bone": [30, 0, 0]}})
        )
        self.assertLess(pb.rotation_quaternion.w, 0.99)

    def tail_world(self, rig, bone):
        bpy.context.view_layer.update()
        return rig.matrix_world @ rig.pose.bones[bone].tail

    def test_a05_aim_bone_follow_chain_validated(self):
        rig = self.two_bone_rig()
        root, child = rig.pose.bones["Bone"], rig.pose.bones["Bone2"]

        def rots():
            return [tuple(pb.rotation_quaternion) for pb in (root, child)]

        base = rots()
        aim = {"action": "aim_bone", "armature_name": "Rig", "target": [2.0, 0.0, 2.0]}
        err = self.assert_err(self.pose(dict(aim, bone_name="Bone2", follow_chain={"Missing": 0.5})), "NOT_FOUND")
        self.assertEqual(rots(), base)
        self.assert_err(self.pose(dict(aim, bone_name="Bone", follow_chain={"Bone2": 0.5})), "INVALID_PARAMS")
        self.assertEqual(rots(), base)
        self.assert_err(self.pose(dict(aim, bone_name="Bone2", follow_chain={"Bone": 1.5})), "INVALID_PARAMS")
        self.assert_err(self.pose(dict(aim, bone_name="Bone2", follow_chain=[1])), "INVALID_PARAMS")
        self.assertEqual(rots(), base)
        self.assert_ok(self.pose(dict(aim, bone_name="Bone2", follow_chain={"Bone": 0.5})))
        self.assertLess(abs(root.rotation_quaternion.w), 0.9999)
        bpy.context.view_layer.update()
        head = rig.matrix_world @ child.head
        tail = rig.matrix_world @ child.tail
        d1 = (tail - head).normalized()
        d2 = (mathutils.Vector((2.0, 0.0, 2.0)) - head).normalized()
        self.assertGreaterEqual(d1.dot(d2), 0.9999)

    def test_a05_follow_chain_applies_root_to_leaf(self):
        rig = self.make_rig(
            "Chain",
            [
                ("A", (0, 0, 0), (0, 0, 1), None),
                ("B", (0, 0, 1), (0, 0, 2), "A"),
                ("C", (0, 0, 2), (0, 0, 3), "B"),
            ],
        )
        target = [2.0, 1.0, 3.0]

        def run(chain):
            for pb in rig.pose.bones:
                pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
            bpy.context.view_layer.update()
            self.assert_ok(
                self.pose(
                    {
                        "action": "aim_bone",
                        "armature_name": "Chain",
                        "bone_name": "C",
                        "target": target,
                        "follow_chain": chain,
                    }
                )
            )
            return [tuple(pb.rotation_quaternion) for pb in rig.pose.bones]

        r1 = run({"B": 0.5, "A": 0.5})
        r2 = run({"A": 0.5, "B": 0.5})
        for q1, q2 in zip(r1, r2):
            for a, b in zip(q1, q2):
                self.assertAlmostEqual(a, b, places=6)


# ---- F2.5 --------------------------------------------------------------------


def pose_quat(pb) -> mathutils.Quaternion:
    if pb.rotation_mode == "QUATERNION":
        return pb.rotation_quaternion.copy()
    if pb.rotation_mode == "AXIS_ANGLE":
        a = pb.rotation_axis_angle
        return mathutils.Quaternion((a[1], a[2], a[3]), a[0])
    return pb.rotation_euler.to_quaternion()


def set_pose_quat(pb, mode, q):
    pb.rotation_mode = mode
    if mode == "QUATERNION":
        pb.rotation_quaternion = q
    elif mode == "AXIS_ANGLE":
        ax, ang = q.to_axis_angle()
        pb.rotation_axis_angle = (ang, ax.x, ax.y, ax.z)
    else:
        pb.rotation_euler = q.to_euler(mode)


class TestMirrorAndQuaternionHandles(DataSafetyBase):
    def mirror_rig(self):
        return self.make_rig(
            "Sym",
            [
                ("Bone.L", (0.5, 0.0, 0.0), (0.5, 0.2, 1.0), None, 0.3),
                ("Bone.R", (-0.5, 0.0, 0.0), (-0.5, 0.2, 1.0), None, -0.3),
            ],
        )

    def test_b10_mirror_pose_axis_angle_and_round_trip(self):
        rig = self.mirror_rig()
        mx = mathutils.Matrix(((-1, 0, 0), (0, 1, 0), (0, 0, 1)))
        q = mathutils.Quaternion((1.0, 0.3, 0.2), math.radians(75.0))
        for src_mode in ("QUATERNION", "AXIS_ANGLE", "XYZ", "ZXY"):
            for dst_mode in ("QUATERNION", "AXIS_ANGLE", "XYZ"):
                with self.subTest(src=src_mode, dst=dst_mode):
                    pl, pr = rig.pose.bones["Bone.L"], rig.pose.bones["Bone.R"]
                    set_pose_quat(pl, src_mode, q)
                    set_pose_quat(pr, dst_mode, mathutils.Quaternion())
                    bpy.context.view_layer.update()
                    self.assert_ok(
                        self.pose({"action": "mirror_pose", "armature_name": "Sym", "side": "L_TO_R"})
                    )
                    bpy.context.view_layer.update()
                    tail_err = (pr.tail - mx @ pl.tail).length
                    self.assertLessEqual(tail_err, 1e-5)
                    zl = pl.matrix.to_3x3().col[2]
                    zr = pr.matrix.to_3x3().col[2]
                    self.assertLessEqual(abs(abs(zr.dot(mx @ zl)) - 1.0), 1e-5)

    def test_b10_mirror_pose_axis_angle_report_case_is_not_identity(self):
        rig = self.mirror_rig()
        pl, pr = rig.pose.bones["Bone.L"], rig.pose.bones["Bone.R"]
        pl.rotation_mode = "AXIS_ANGLE"
        pl.rotation_axis_angle = (math.radians(90.0), 1.0, 0.0, 0.0)
        pr.rotation_mode = "QUATERNION"
        self.assert_ok(self.pose({"action": "mirror_pose", "armature_name": "Sym", "side": "L_TO_R"}))
        self.assertLess(abs(pr.rotation_quaternion.w), 0.99)

    def test_b10_mirror_round_trip(self):
        rig = self.mirror_rig()
        q = mathutils.Quaternion((1.0, 0.3, 0.2), math.radians(75.0))
        for l_mode in ("QUATERNION", "AXIS_ANGLE", "XYZ"):
            for r_mode in ("QUATERNION", "AXIS_ANGLE", "XYZ"):
                with self.subTest(l=l_mode, r=r_mode):
                    pl, pr = rig.pose.bones["Bone.L"], rig.pose.bones["Bone.R"]
                    set_pose_quat(pl, l_mode, q)
                    set_pose_quat(pr, r_mode, mathutils.Quaternion())
                    self.assert_ok(self.pose({"action": "mirror_pose", "armature_name": "Sym", "side": "L_TO_R"}))
                    set_pose_quat(pl, l_mode, mathutils.Quaternion())
                    self.assert_ok(self.pose({"action": "mirror_pose", "armature_name": "Sym", "side": "R_TO_L"}))
                    diff = pose_quat(pl).rotation_difference(q).angle
                    self.assertLessEqual(math.degrees(diff), 1e-4)

    def _quat_key_rig(self, handle_type):
        rig = self.make_rig("QRig", [("Bone", (0, 0, 0), (0, 0, 1), None)])
        pb = rig.pose.bones["Bone"]
        pb.rotation_mode = "QUATERNION"
        s = math.sqrt(0.5)
        pb.rotation_quaternion = (1.0, 0.0, 0.0, 0.0)
        pb.keyframe_insert("rotation_quaternion", frame=1)
        pb.rotation_quaternion = (-s, 0.0, 0.0, -s)
        pb.keyframe_insert("rotation_quaternion", frame=10)
        for fc in self.channelbag(rig).fcurves:
            for kp in fc.keyframe_points:
                kp.handle_left_type = handle_type
                kp.handle_right_type = handle_type
                if handle_type == "FREE" and round(kp.co.x) == 10:
                    kp.handle_left = (kp.co.x - 3.0, kp.co.y - 0.1)
                    kp.handle_right = (kp.co.x + 3.0, kp.co.y + 0.1)
        return rig

    def _assert_quaternion_curve_sane(self, fcurves_by_index, frames=range(1, 11)):
        worst = 0.0
        angles = []
        for f in frames:
            q = mathutils.Quaternion([fcurves_by_index[i].evaluate(f) for i in range(4)])
            worst = max(worst, abs(1.0 - q.magnitude))
            angles.append(2.0 * math.acos(max(-1.0, min(1.0, q.normalized().w))))
        self.assertLessEqual(worst, 0.1)
        for a, b in zip(angles, angles[1:]):
            self.assertGreaterEqual(b, a - 1e-6, angles)
        self.assertAlmostEqual(math.degrees(angles[-1]), 90.0, delta=0.01)

    def test_b11_quaternion_sign_alignment_flips_handles(self):
        dp = 'pose.bones["Bone"].rotation_quaternion'
        for htype in ("AUTO_CLAMPED", "FREE", "ALIGNED", "VECTOR"):
            with self.subTest(handle=htype):
                bpy.ops.wm.read_factory_settings(use_empty=True)
                rig = self._quat_key_rig(htype)
                cb = self.channelbag(rig)
                before = {i: self.key_state(rig, dp, i, 10) for i in range(4)}
                self.assertLess(before[0]["co"][1], 0.0)
                bmb._align_quaternion_action_signs(cb)
                after = {i: self.key_state(rig, dp, i, 10) for i in range(4)}
                self.assertGreater(after[0]["co"][1], 0.0)
                for i in (0, 3):  # components with a non-zero value at frame 10
                    self.assertLess(before[i]["hl"][1] * after[i]["hl"][1], 0.0, f"handle_left.y[{i}]")
                    self.assertLess(before[i]["hr"][1] * after[i]["hr"][1], 0.0, f"handle_right.y[{i}]")
                curves = {fc.array_index: fc for fc in cb.fcurves if fc.data_path == dp}
                self._assert_quaternion_curve_sane(curves)

    def test_c05_camera_set_keyframe_rejects_bad_interpolation_before_mutation(self):
        cam = bpy.data.objects.new("CamI", bpy.data.cameras.new("CamIData"))
        bpy.context.scene.collection.objects.link(cam)
        resp = self.call(
            "camera_timeline",
            {
                "action": "set_keyframe",
                "object_name": "CamI",
                "data_path": "location",
                "frame": 3,
                "value": [1.0, 2.0, 3.0],
                "interpolation": "SPLINE",
            },
        )
        self.assert_err(resp, "INVALID_PARAMS")
        self.assertEqual(tuple(cam.location), (0.0, 0.0, 0.0))
        self.assertIsNone(cam.animation_data)

    def test_b11_set_keyframe_and_animate_camera_quaternion_paths(self):
        s = math.sqrt(0.5)
        cam_data = bpy.data.cameras.new("CamData")
        cam = bpy.data.objects.new("Cam", cam_data)
        bpy.context.scene.collection.objects.link(cam)
        cam.rotation_mode = "QUATERNION"
        for frame, value in ((1, [1.0, 0.0, 0.0, 0.0]), (10, [-s, 0.0, 0.0, -s])):
            self.assert_ok(
                self.call(
                    "camera_timeline",
                    {
                        "action": "set_keyframe",
                        "object_name": "Cam",
                        "data_path": "rotation_quaternion",
                        "frame": frame,
                        "value": value,
                        "interpolation": "BEZIER",
                    },
                )
            )
        dp = "rotation_quaternion"
        curves = {fc.array_index: fc for fc in self.channelbag(cam).fcurves if fc.data_path == dp}
        self.assertGreater(self.key_state(cam, dp, 0, 10)["co"][1], 0.0)
        self.assertGreater(self.key_state(cam, dp, 0, 10)["hl"][1], 0.0)
        self._assert_quaternion_curve_sane(curves)

        cam2_data = bpy.data.cameras.new("Cam2Data")
        cam2 = bpy.data.objects.new("Cam2", cam2_data)
        bpy.context.scene.collection.objects.link(cam2)
        cam2.rotation_mode = "QUATERNION"
        self.assert_ok(
            self.call(
                "camera_timeline",
                {
                    "action": "animate_camera",
                    "camera_name": "Cam2",
                    "motion": "pan",
                    "angle_deg": 270.0,
                    "start_frame": 1,
                    "end_frame": 10,
                },
            )
        )
        curves = {fc.array_index: fc for fc in self.channelbag(cam2).fcurves if fc.data_path == dp}
        self.assertGreater(self.key_state(cam2, dp, 0, 10)["co"][1], 0.0)
        worst = 0.0
        for f in range(1, 11):
            q = mathutils.Quaternion([curves[i].evaluate(f) for i in range(4)])
            worst = max(worst, abs(1.0 - q.magnitude))
        self.assertLessEqual(worst, 0.1)


# ---- F2.6 pin tests ----------------------------------------------------------


class TestPinnedCrudActions(DataSafetyBase):
    def test_object_delete_single_hierarchy_and_purge(self):
        parent = self.make_cube("P1")
        child = self.make_cube("C1")
        child.parent = parent
        res = self.assert_ok(self.call("object_delete", {"name": "P1"}))
        self.assertEqual(res["deleted"], ["P1"])
        self.assertNotIn("P1", bpy.data.objects)
        self.assertIn("C1", bpy.data.objects)
        self.assertIsNone(bpy.data.objects["C1"].parent)

        p2 = self.make_cube("P2")
        c2 = self.make_cube("C2")
        c2.parent = p2
        res = self.assert_ok(self.call("object_delete", {"name": "P2", "delete_hierarchy": True}))
        self.assertEqual(sorted(res["deleted"]), ["C2", "P2"])
        self.assertNotIn("C2", bpy.data.objects)

        self.assertIn("P1Mesh", bpy.data.meshes)  # orphaned, not purged yet
        self.make_cube("Lonely")
        self.assert_ok(self.call("object_delete", {"name": "Lonely", "purge_orphans": True}))
        self.assertNotIn("LonelyMesh", bpy.data.meshes)
        self.assertNotIn("P1Mesh", bpy.data.meshes)

    def test_collection_crud_read_update_delete(self):
        self.assert_ok(self.call("collection_crud", {"action": "create", "name": "ColX"}))
        rows = {c["name"]: c for c in self.assert_ok(self.call("collection_crud", {"action": "read"}))["collections"]}
        self.assertIn("ColX", rows)
        self.assertFalse(rows["ColX"]["hide_viewport"])
        self.assertFalse(rows["ColX"]["hide_render"])
        self.assert_ok(
            self.call(
                "collection_crud",
                {"action": "update", "name": "ColX", "new_name": "ColY", "hide_viewport": True, "hide_render": True},
            )
        )
        rows = {c["name"]: c for c in self.assert_ok(self.call("collection_crud", {"action": "read"}))["collections"]}
        self.assertNotIn("ColX", rows)
        self.assertTrue(rows["ColY"]["hide_viewport"])
        self.assertTrue(rows["ColY"]["hide_render"])

        self.make_cube("KeepMe", bpy.data.collections["ColY"])
        self.assert_ok(self.call("collection_crud", {"action": "delete", "name": "ColY"}))
        self.assertNotIn("ColY", bpy.data.collections)
        self.assertIn("KeepMe", bpy.data.objects)

        self.assert_ok(self.call("collection_crud", {"action": "create", "name": "ColZ"}))
        self.make_cube("GoneWithCol", bpy.data.collections["ColZ"])
        self.assert_ok(self.call("collection_crud", {"action": "delete", "name": "ColZ", "delete_objects": True}))
        self.assertNotIn("GoneWithCol", bpy.data.objects)
        self.assert_err(self.call("collection_crud", {"action": "delete", "name": "ColZ"}), "NOT_FOUND")
        self.assert_err(self.call("collection_crud", {"action": "update", "name": "NoSuch", "hide_render": True}), "NOT_FOUND")

    def test_material_crud_read_delete(self):
        color = [0.25, 0.5, 0.75]
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "Mat1", "base_color": color}))
        rows = self.assert_ok(self.call("material_crud", {"action": "read"}))["materials"]
        self.assertEqual([r for r in rows if r["name"] == "Mat1"], [{"name": "Mat1", "use_nodes": True}])
        bsdf = next(n for n in bpy.data.materials["Mat1"].node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        got = list(bsdf.inputs["Base Color"].default_value)
        for a, b in zip(got[:3], color):
            self.assertAlmostEqual(a, b, places=6)
        self.assert_ok(self.call("material_crud", {"action": "delete", "name": "Mat1"}))
        self.assertNotIn("Mat1", bpy.data.materials)
        self.assert_err(self.call("material_crud", {"action": "delete", "name": "Mat1"}), "NOT_FOUND")

    def test_modifier_crud_read_update_delete(self):
        self.make_cube("ModObj")
        self.assert_ok(
            self.call(
                "modifier_crud",
                {"action": "create", "object_name": "ModObj", "modifier_type": "SUBSURF", "modifier_name": "Sub"},
            )
        )
        mods = self.assert_ok(self.call("modifier_crud", {"action": "read", "object_name": "ModObj"}))["modifiers"]
        self.assertEqual(mods, [{"name": "Sub", "type": "SUBSURF"}])
        self.assert_ok(
            self.call(
                "modifier_crud",
                {"action": "update", "object_name": "ModObj", "modifier_name": "Sub", "settings": {"levels": 2}},
            )
        )
        self.assertEqual(bpy.data.objects["ModObj"].modifiers["Sub"].levels, 2)
        self.assert_ok(self.call("modifier_crud", {"action": "delete", "object_name": "ModObj", "modifier_name": "Sub"}))
        self.assertEqual(len(bpy.data.objects["ModObj"].modifiers), 0)
        self.assert_err(
            self.call("modifier_crud", {"action": "delete", "object_name": "ModObj", "modifier_name": "Sub"}),
            "NOT_FOUND",
        )
        self.assert_err(self.call("modifier_crud", {"action": "read", "object_name": "NoObj"}), "NOT_FOUND")

    def test_read_skeleton_aim_bone_reset_pose(self):
        self.assert_ok(self.pose({"action": "create_humanoid", "name": "SmokeHero"}))
        rig = bpy.data.objects["SmokeHero_Rig"]
        skel = self.assert_ok(self.pose({"action": "read_skeleton", "armature_name": "SmokeHero_Rig"}))
        self.assertEqual(len(skel["bones"]), 25)
        by_name = {b["name"]: b for b in skel["bones"]}
        self.assertEqual(by_name["head"]["parent"], "neck")
        for b in skel["bones"]:
            self.assertEqual(len(b["world_head"]), 3)
            self.assertEqual(len(b["world_tail"]), 3)

        target = mathutils.Vector((2.0, -2.0, 3.0))
        self.assert_ok(
            self.pose(
                {"action": "aim_bone", "armature_name": "SmokeHero_Rig", "bone_name": "head", "target": list(target)}
            )
        )
        bpy.context.view_layer.update()
        pb = rig.pose.bones["head"]
        head = rig.matrix_world @ pb.head
        tail = rig.matrix_world @ pb.tail
        self.assertGreaterEqual((tail - head).normalized().dot((target - head).normalized()), 0.9999)
        self.assert_err(
            self.pose(
                {"action": "aim_bone", "armature_name": "SmokeHero_Rig", "bone_name": "no_such_bone", "target": [0, 0, 1]}
            ),
            "NOT_FOUND",
        )

        self.assert_ok(self.pose({"action": "reset_pose", "armature_name": "SmokeHero_Rig"}))
        for pbone in rig.pose.bones:
            for a, b in zip(bmb.get_rotation_deg(pbone), (0.0, 0.0, 0.0)):
                self.assertAlmostEqual(a, b, places=4, msg=pbone.name)
            self.assertLessEqual(max(abs(v) for v in pbone.location), 1e-9)
            self.assertLessEqual(max(abs(v - 1.0) for v in pbone.scale), 1e-9)

        self.assert_ok(
            self.pose({"action": "reset_pose", "armature_name": "SmokeHero_Rig", "pose_preset": "t_pose"})
        )
        deg = bmb.get_rotation_deg(rig.pose.bones["upper_arm.L"])
        self.assertAlmostEqual(deg[2], -90.0, places=3)
        deg_r = bmb.get_rotation_deg(rig.pose.bones["upper_arm.R"])
        self.assertAlmostEqual(deg_r[2], 90.0, places=3)


if __name__ == "__main__":
    argv = [sys.argv[0]]
    if "--" in sys.argv:
        argv += sys.argv[sys.argv.index("--") + 1 :]
    unittest.main(argv=argv, exit=True)
