"""Wave F3 (audit fixes): world-space snap/aim/motion, orbit parent restore, noise ownership, intrinsics,
unicode cut identity, render pre-validation and job lifecycle (ownership, unique ids, idempotent finalize).

Run: blender.exe --background --factory-startup --python-exit-code 1 --python python/tests/test_audit_camera_jobs.py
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
import types
import unittest
from unittest import mock

import bmesh
import bpy
from bpy_extras import anim_utils
from bpy_extras.object_utils import world_to_camera_view
from mathutils import Matrix, Vector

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
    n = len(a)
    return max(abs(a[i][j] - b[i][j]) for i in range(n) for j in range(n))


def update():
    bpy.context.view_layer.update()


def world_axis(obj, axis) -> Vector:
    update()
    return (obj.matrix_world.to_3x3() @ Vector(axis)).normalized()


def eval_world_points(obj):
    update()
    deps = bpy.context.evaluated_depsgraph_get()
    ev = obj.evaluated_get(deps)
    mesh = ev.to_mesh()
    try:
        return [ev.matrix_world @ v.co for v in mesh.vertices]
    finally:
        ev.to_mesh_clear()


class CameraJobsBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_f3_cj_")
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

    def cam_tl(self, params):
        return self.call("camera_timeline", params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

    def make_cube(self, name, loc=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0), rot_deg=(0.0, 0.0, 0.0), size=2.0, parent=None):
        mesh = bpy.data.meshes.new(name + "Mesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=size)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        bpy.context.scene.collection.objects.link(obj)
        if parent is not None:
            obj.parent = parent
        obj.location = loc
        obj.scale = scale
        obj.rotation_euler = tuple(math.radians(v) for v in rot_deg)
        update()
        return obj

    def make_empty(self, name, loc=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0), rot_deg=(0.0, 0.0, 0.0), parent=None):
        o = bpy.data.objects.new(name, None)
        bpy.context.scene.collection.objects.link(o)
        if parent is not None:
            o.parent = parent
        o.location = loc
        o.scale = scale
        o.rotation_euler = tuple(math.radians(v) for v in rot_deg)
        update()
        return o

    def make_rig(self, name, loc=(0.0, 0.0, 0.0), rot_deg=(0.0, 0.0, 0.0), scale=(1.0, 1.0, 1.0)):
        arm_data = bpy.data.armatures.new(name + "Data")
        rig = bpy.data.objects.new(name, arm_data)
        bpy.context.scene.collection.objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        eb = arm_data.edit_bones.new("B")
        eb.head, eb.tail = (0.0, 0.0, 0.0), (0.0, 1.0, 0.0)
        bpy.ops.object.mode_set(mode="OBJECT")
        rig.location = loc
        rig.scale = scale
        rig.rotation_euler = tuple(math.radians(v) for v in rot_deg)
        pb = rig.pose.bones["B"]
        pb.rotation_mode = "XYZ"
        pb.rotation_euler = (0.3, 0.2, 0.4)
        pb.location = (0.1, 0.2, 0.3)
        update()
        return rig

    def make_camera(self, name, loc, parent=None, parent_type="OBJECT", bone=""):
        data = bpy.data.cameras.new(name)
        obj = bpy.data.objects.new(name, data)
        bpy.context.scene.collection.objects.link(obj)
        if parent is not None:
            obj.parent = parent
            obj.parent_type = parent_type
            if parent_type == "BONE":
                obj.parent_bone = bone
        obj.location = loc
        update()
        return obj

    def make_light(self, name, loc, parent=None, parent_type="OBJECT", bone=""):
        obj = bpy.data.objects.new(name, bpy.data.lights.new(name, "POINT"))
        bpy.context.scene.collection.objects.link(obj)
        if parent is not None:
            obj.parent = parent
            obj.parent_type = parent_type
            if parent_type == "BONE":
                obj.parent_bone = bone
        obj.location = loc
        update()
        return obj

    def make_parent(self, kind, tag=""):
        """-> (parent_obj, parent_type, bone)"""
        if kind == "uniform":
            return self.make_empty("ParU" + tag, (2.0, 1.0, 0.5), (2.0, 2.0, 2.0), (20.0, 10.0, 40.0)), "OBJECT", ""
        if kind == "nonuniform":
            return self.make_empty("ParN" + tag, (1.0, 2.0, 0.5), (1.0, 2.0, 0.5), (30.0, 0.0, 60.0)), "OBJECT", ""
        if kind == "bone":
            rig = self.make_rig("ParB" + tag, (2.0, -1.0, 0.5), (20.0, 0.0, 35.0), (1.5, 1.5, 1.5))
            return rig, "BONE", "B"
        raise AssertionError(kind)

    PARENT_KINDS = ("uniform", "nonuniform", "bone")


# =====================================================================================
# F3.1  B01
# =====================================================================================
class TestB01Snap(CameraJobsBase):
    def _snap_response(self, res):
        for key in ("snap", "snap_to", "snap_result"):
            if key in res:
                return res[key]
        # fall back: find a dict with 'snapped'
        for v in res.values():
            if isinstance(v, dict) and "snapped" in v:
                return v
        raise AssertionError(f"no snap result in {res}")

    def _check_contact(self, subject, snap, d, offset=0.0, tol=1e-4):
        self.assertTrue(snap["snapped"], snap)
        self.assertEqual(snap["hit_target"], "Wall")
        hit = Vector(snap["hit_point"])
        pts = eval_world_points(subject)
        support = max(p.dot(d) for p in pts)
        gap = hit.dot(d) - support
        self.assertLessEqual(abs(gap - offset), tol, f"contact gap {gap} (offset {offset})")
        penetrating = [p for p in pts if p.dot(d) > hit.dot(d) - offset + tol]
        self.assertEqual(len(penetrating), 0)

    def _check_lateral(self, before, subject, d):
        update()
        delta = subject.matrix_world.translation - before
        lateral = delta - d * delta.dot(d)
        self.assertLessEqual(lateral.length, 1e-5, f"lateral shift {lateral.length}")

    def _run(self, subject, wall, direction, **kw):
        d = Vector(direction).normalized()
        before = subject.matrix_world.translation.copy()
        snap_cfg = {"target": wall.name, "direction": list(direction)}
        snap_cfg.update({k: v for k, v in kw.items() if k in ("offset", "align_normal")})
        res = self.assert_ok(self.call("object_update", {"name": subject.name, "snap_to": snap_cfg}))
        snap = self._snap_response(res)
        self._check_contact(subject, snap, d, kw.get("offset", 0.0))
        self._check_lateral(before, subject, d)
        return d, snap

    def test_b01_snap_to_projects_world_support_point_for_any_direction(self):
        # (1) straight down onto a floor
        floor = self.make_cube("Wall", (0, 0, 0), (5, 5, 0.05))
        s1 = self.make_cube("S1", (0.3, 0.2, 3.0), (1.0, 0.5, 2.0), (10, 20, 30), size=1.0)
        self._run(s1, floor, (0, 0, -1))
        bpy.data.objects.remove(floor)
        bpy.data.objects.remove(s1)

        # (2) horizontal -X onto a vertical wall: subject must not be re-lifted along Z
        wall = self.make_cube("Wall", (-3.0, 0, 0), (0.05, 5, 5))
        s2 = self.make_cube("S2", (1.0, 0.0, 0.5), (1.0, 1.0, 1.0), size=1.0)
        z_before = s2.matrix_world.translation.z
        self._run(s2, wall, (-1, 0, 0))
        self.assertAlmostEqual(s2.matrix_world.translation.z, z_before, places=5)
        # offset 0.2 -> 0.2 gap
        s2b = self.make_cube("S2b", (1.0, 0.0, 0.5), (1.0, 1.0, 1.0), size=1.0)
        self._run(s2b, wall, (-1, 0, 0), offset=0.2)

        # (3) oblique -X-Z
        s3 = self.make_cube("S3", (1.0, 0.0, 2.0), (1.0, 0.5, 2.0), (0, 0, 30), size=1.0)
        self._run(s3, wall, (-1, 0, -1))

        # (4) rotated + non-uniformly scaled subject, horizontal
        s4 = self.make_cube("S4", (1.0, 0.5, 0.5), (1.0, 0.5, 2.0), (20, 15, 30), size=1.0)
        self._run(s4, wall, (-1, 0, 0))

        # (5) subject under a rotated, non-uniformly scaled parent
        par = self.make_empty("SnapPar", (1.0, 0.0, 0.5), (2.0, 1.0, 0.5), (0, 0, 90))
        s5 = self.make_cube("S5", (0.0, 0.0, 0.0), (1.0, 1.0, 1.0), size=1.0, parent=par)
        self._run(s5, wall, (-1, 0, 0))
        self._run(s5, wall, (-1, 0, -1))

    def test_b01_snap_align_normal_oblique_plate(self):
        d = Vector((-1.0, 0.0, -1.0)).normalized()
        plate = self.make_cube("Wall", (-2.0, 0.0, -2.0), (0.05, 5, 5), (0, -45, 0))
        s = self.make_cube("Sn", (1.0, 0.0, 1.0), (1.0, 0.5, 2.0), size=1.0)
        res = self.assert_ok(
            self.call("object_update", {"name": "Sn", "snap_to": {"target": "Wall", "direction": list(d), "align_normal": True}})
        )
        snap = self._snap_response(res)
        self._check_contact(s, snap, d)
        z_axis = world_axis(s, (0, 0, 1))
        self.assertGreaterEqual(z_axis.dot(Vector(snap["hit_normal"])), 0.9999)

    def test_b01_align_normal_under_nonuniform_rotated_parent(self):
        par = self.make_empty("NPar", (0.0, 0.0, 1.0), (2.0, 1.0, 0.5), (30.0, 0.0, 60.0))
        s = self.make_cube("Sub", (0.5, 0.5, 0.5), (1.0, 1.0, 1.0), size=1.0, parent=par)
        p = s.matrix_world.translation.copy()
        d = Vector((-1.0, 0.0, -1.0)).normalized()
        q = Vector((1.0, 0.0, 0.0)).rotation_difference(-d)
        plate = self.make_cube("Wall", tuple(p + d * 4.0), (0.05, 5, 5))
        plate.rotation_mode = "QUATERNION"
        plate.rotation_quaternion = q
        update()
        res = self.assert_ok(
            self.call("object_update", {"name": "Sub", "snap_to": {"target": "Wall", "direction": list(d), "align_normal": True}})
        )
        snap = self._snap_response(res)
        n = Vector(snap["hit_normal"])
        self.assertGreaterEqual(world_axis(s, (0, 0, 1)).dot(n), 1 - 1e-6)
        self._check_contact(s, snap, d)

    def test_local_rotation_for_world_basis_primary_axis_exact(self):
        targets = [Vector((0.3, 0.8, -0.5)), Vector((-0.7, 0.2, 0.9)), Vector((0.0, 0.0, 1.0)), Vector((0.9, -0.1, 0.1))]
        parents = {
            "rot_nonuniform": self.make_empty("PA", (1, 2, 3), (2.0, 1.0, 0.5), (30.0, 0.0, 60.0)),
            "rot_nonuniform_2": self.make_empty("PB", (0, 1, 0), (1.0, 2.0, 0.5), (40.0, 10.0, 25.0)),
        }
        for label, par in parents.items():
            child = self.make_empty("C_" + label, (0.5, 0.2, 0.1), parent=par)
            for primary in ("Y", "Z"):
                for t in targets:
                    t = t.normalized()
                    R_w = t.to_track_quat("Y" if primary == "Y" else "Z", "Z" if primary == "Y" else "Y").to_matrix()
                    R_l = bmb._local_rotation_for_world_basis(child, R_w, primary)
                    self.assertLessEqual(mat_diff(R_l.transposed() @ R_l, Matrix.Identity(3)), 1e-6)
                    self.assertAlmostEqual(R_l.determinant(), 1.0, places=6)
                    L3 = bmb._parent_linear_space(child).to_3x3()
                    e = Vector((0, 1, 0)) if primary == "Y" else Vector((0, 0, 1))
                    got = (L3 @ R_l @ e).normalized()
                    self.assertGreaterEqual(got.dot(t), 1 - 1e-6, f"{label} {primary} {t}")
        # bone parent
        rig = self.make_rig("Rg", (1, 0, 0), (20, 0, 35), (1.5, 1.5, 1.5))
        child = self.make_empty("C_bone", (0.5, 0.2, 0.1), parent=rig)
        child.parent_type = "BONE"
        child.parent_bone = "B"
        update()
        for primary in ("Y", "Z"):
            t = Vector((0.2, -0.6, 0.77)).normalized()
            R_w = t.to_track_quat("Y" if primary == "Y" else "Z", "Z" if primary == "Y" else "Y").to_matrix()
            R_l = bmb._local_rotation_for_world_basis(child, R_w, primary)
            L3 = bmb._parent_linear_space(child).to_3x3()
            e = Vector((0, 1, 0)) if primary == "Y" else Vector((0, 0, 1))
            self.assertGreaterEqual((L3 @ R_l @ e).normalized().dot(t), 1 - 1e-6)
            self.assertAlmostEqual(R_l.determinant(), 1.0, places=6)


# =====================================================================================
# F3.2  B02 / B08
# =====================================================================================
class TestB02B08CameraWorldSpace(CameraJobsBase):
    TARGET = Vector((0.0, 0.0, 0.0))

    def fwd_dot(self, obj, target=None):
        target = self.TARGET if target is None else target
        update()
        mw = obj.matrix_world
        axis = Vector((0, 0, -1)) if obj.type in ("CAMERA", "LIGHT") else Vector((0, 1, 0))
        w = (mw.to_3x3() @ axis).normalized()
        return w.dot((target - mw.translation).normalized())

    def test_b02_look_at_and_aim_camera_with_parent_rotation_nonuniform_scale_and_bone(self):
        for kind in self.PARENT_KINDS:
            par, ptype, bone = self.make_parent(kind, kind)
            cam = self.make_camera("Cam_" + kind, (1.0, -2.0, 3.0), par, ptype, bone)
            lamp = self.make_light("Lamp_" + kind, (-1.0, 2.0, 1.0), par, ptype, bone)
            self.assertGreater((cam.matrix_world.translation - self.TARGET).length, 0.5)
            self.assertGreater((lamp.matrix_world.translation - self.TARGET).length, 0.5)

            self.assert_ok(self.call("object_update", {"name": cam.name, "look_at": [0, 0, 0]}))
            self.assertGreaterEqual(self.fwd_dot(cam), 1 - 1e-6, f"look_at camera {kind}")
            self.assert_ok(self.call("object_update", {"name": lamp.name, "look_at": [0, 0, 0]}))
            self.assertGreaterEqual(self.fwd_dot(lamp), 1 - 1e-6, f"look_at light {kind}")

            cam2 = self.make_camera("CamAim_" + kind, (-2.0, 1.0, 2.5), par, ptype, bone)
            self.assert_ok(self.cam_tl({"action": "aim_camera", "camera_name": cam2.name, "target": [0, 0, 0]}))
            self.assertGreaterEqual(self.fwd_dot(cam2), 1 - 1e-6, f"aim_camera {kind}")
            if kind in ("uniform", "bone"):
                right = world_axis(cam2, (1, 0, 0))
                self.assertLessEqual(abs(right.z), 1e-5, f"roll not level under similarity parent {kind}")

            cam3 = self.make_camera("CamShot_" + kind, (2.0, -3.0, 2.0), par, ptype, bone)
            tgt = self.make_cube("Tgt_" + kind, (0, 0, 0), size=2.0)
            p0 = cam3.matrix_world.translation.copy()
            center = Vector((0.0, 0.0, 0.0))
            view_dir0 = (center - p0).normalized()
            res = self.assert_ok(
                self.cam_tl({"action": "frame_shot", "camera_name": cam3.name, "target_object": tgt.name})
            )
            update()
            self.assertGreaterEqual(self.fwd_dot(cam3, center), 1 - 1e-6, f"frame_shot aim {kind}")
            expect = center - view_dir0 * res["distance"]
            self.assertLessEqual((cam3.matrix_world.translation - expect).length, 1e-4, f"frame_shot position {kind}")
            self.assertLessEqual((Vector(res["location"]) - cam3.matrix_world.translation).length, 1e-5)
            sc = bpy.context.scene
            for x in (-1, 1):
                for y in (-1, 1):
                    for z in (-1, 1):
                        co = world_to_camera_view(sc, cam3, Vector((x, y, z)))
                        self.assertTrue(0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0 and co.z > 0.0, f"{kind} corner {co}")
            bpy.data.objects.remove(tgt)

    SHEARED_PARENTS = (
        ((2.0, 1.0, 0.5), (30.0, 0.0, 60.0)),
        ((3.0, 1.0, 0.3), (45.0, 30.0, 60.0)),
        ((5.0, 1.0, 0.2), (40.0, 35.0, 20.0)),
    )

    def test_b02_frame_shot_contains_target_under_sheared_parents(self):
        """I-1: rotation + strongly non-uniform parent scale skews the camera axes; the depth extent must be measured in
        the same skewed basis as the half-width/height or the target leaves the frame (PERSP) / goes behind it (ORTHO)."""
        sc = bpy.context.scene
        for cam_type in ("PERSP", "ORTHO"):
            for i, (scale, rot) in enumerate(self.SHEARED_PARENTS):
                tag = f"{cam_type}{i}"
                par = self.make_empty("ParS" + tag, (1.0, 2.0, 0.5), scale, rot)
                cam = self.make_camera("CamS" + tag, (2.0, -3.0, 2.0), par)
                cam.data.type = cam_type
                tgt = self.make_cube("TgtS" + tag, (0, 0, 0), size=2.0)
                res = self.assert_ok(
                    self.cam_tl({"action": "frame_shot", "camera_name": cam.name, "target_object": tgt.name})
                )
                update()
                with self.subTest(cam_type=cam_type, scale=scale, rot=rot):
                    for x in (-1, 1):
                        for y in (-1, 1):
                            for z in (-1, 1):
                                co = world_to_camera_view(sc, cam, Vector((x, y, z)))
                                self.assertTrue(
                                    0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0 and co.z > 0.0,
                                    f"corner {(x, y, z)} -> {co} (distance {res['distance']})",
                                )

    def test_b02_frame_shot_distance_unchanged_without_parent(self):
        """Regression pin for I-1: no-parent frame_shot distance from view_frame FOV tangents (Wave 4 aspect fix)."""
        cam = self.make_camera("CamNoPar", (2.0, -3.0, 2.0))
        tgt = self.make_cube("TgtNoPar", (0, 0, 0), size=2.0)
        res = self.assert_ok(self.cam_tl({"action": "frame_shot", "camera_name": cam.name, "target_object": tgt.name}))
        self.assertAlmostEqual(res["distance"], self.NO_PARENT_DISTANCE, places=3)

    NO_PARENT_DISTANCE = 11.2480  # 1920x1080 AUTO: vertical tangent is 0.2025 from view_frame, not sensor angle_y

    def test_b02_frame_shot_obstacle_warning_with_parented_camera(self):
        par, ptype, bone = self.make_parent("nonuniform", "obs")
        cam = self.make_camera("CamObs", (2.0, -3.0, 2.0), par, ptype, bone)
        tgt = self.make_cube("Tgt", (0, 0, 0), size=2.0)
        first = self.assert_ok(self.cam_tl({"action": "frame_shot", "camera_name": cam.name, "target_object": tgt.name}))
        self.assertEqual(first["warnings"], [])
        p = cam.matrix_world.translation.copy()
        mid = p.lerp(Vector((0, 0, 0)), 0.5)
        self.make_cube("Obstacle", tuple(mid), size=0.4)
        res = self.assert_ok(self.cam_tl({"action": "frame_shot", "camera_name": cam.name, "target_object": tgt.name}))
        self.assertTrue(any("Obstacle" in w for w in res["warnings"]), res["warnings"])

    def test_b02_empty_look_at_y_axis_under_nonuniform_parents(self):
        for kind in self.PARENT_KINDS:
            par, ptype, bone = self.make_parent(kind, "y" + kind)
            for otype in ("EMPTY", "MESH"):
                if otype == "EMPTY":
                    o = self.make_empty("E_" + kind, (1.0, -2.0, 3.0), parent=par)
                else:
                    o = self.make_cube("M_" + kind, (1.0, -2.0, 3.0), size=1.0, parent=par)
                o.parent_type = ptype
                if ptype == "BONE":
                    o.parent_bone = bone
                update()
                res = self.call("object_update", {"name": o.name, "look_at": [0, 0, 0]})
                self.assert_ok(res)
                self.assertGreaterEqual(self.fwd_dot(o), 1 - 1e-6, f"{otype} look_at Y under {kind}")

    def test_b08_truck_dolly_crane_pan_world_axes_with_parent(self):
        sc = bpy.context.scene
        for kind in self.PARENT_KINDS:
            par, ptype, bone = self.make_parent(kind, "m" + kind)
            for motion in ("truck", "dolly", "crane", "pan"):
                cam = self.make_camera(f"Cm_{kind}_{motion}", (1.0, -2.0, 3.0), par, ptype, bone)
                self.assert_ok(self.cam_tl({"action": "aim_camera", "camera_name": cam.name, "target": [0, 0, 0]}))
                sc.frame_set(1)
                update()
                p1 = cam.matrix_world.translation.copy()
                right = world_axis(cam, (1, 0, 0))
                fwd = world_axis(cam, (0, 0, -1))
                params = {
                    "action": "animate_camera",
                    "camera_name": cam.name,
                    "motion": motion,
                    "start_frame": 1,
                    "end_frame": 10,
                    "amount": 1.0,
                    "angle_deg": 30.0,
                }
                self.assert_ok(self.cam_tl(params))
                sc.frame_set(10)
                update()
                p10 = cam.matrix_world.translation.copy()
                disp = p10 - p1
                if motion == "truck":
                    self.assertLessEqual((disp - right).length, 1e-5, f"truck {kind}: {disp}")
                    self.assertAlmostEqual(disp.length, 1.0, places=5)
                elif motion == "dolly":
                    self.assertLessEqual((disp - fwd).length, 1e-5, f"dolly {kind}: {disp}")
                    self.assertAlmostEqual(disp.length, 1.0, places=5)
                elif motion == "crane":
                    self.assertLessEqual((disp - Vector((0, 0, 1))).length, 1e-5, f"crane {kind}: {disp}")
                else:
                    self.assertLessEqual(disp.length, 1e-5)
                    expect = Matrix.Rotation(math.radians(30.0), 3, "Z") @ fwd
                    got = world_axis(cam, (0, 0, -1))
                    self.assertGreaterEqual(got.dot(expect), 1 - 1e-4, f"pan {kind}")
                sc.frame_set(1)


# =====================================================================================
# F3.3  C11 / C12
# =====================================================================================
class TestC11C12NoiseAndOrbit(CameraJobsBase):
    def channelbag(self, id_data):
        return anim_utils.animdata_get_channelbag_for_assigned_slot(id_data.animation_data)

    def noise_map(self, cam):
        out = {}
        for fc in self.channelbag(cam).fcurves:
            out[(fc.data_path, fc.array_index)] = [(m.name, round(m.strength, 6)) for m in fc.modifiers if m.type == "NOISE"]
        return out

    def test_c11_animate_camera_preserves_user_noise(self):
        sc = bpy.context.scene
        cam = self.make_camera("NCam", (0.0, -6.0, 1.0))
        cam.keyframe_insert(data_path="location", frame=1)
        cam.keyframe_insert(data_path="location", frame=100)
        cam.keyframe_insert(data_path="rotation_euler", frame=1)
        cb = self.channelbag(cam)
        loc_x = next(fc for fc in cb.fcurves if fc.data_path == "location" and fc.array_index == 0)
        rot_x = next(fc for fc in cb.fcurves if fc.data_path == "rotation_euler" and fc.array_index == 0)
        m1 = loc_x.modifiers.new(type="NOISE")
        m1.name = "UserNoise"
        m1.strength = 0.3
        m2 = rot_x.modifiers.new(type="NOISE")
        m2.name = "UserRotNoise"
        m2.strength = 0.4
        outside = {
            (fc.data_path, fc.array_index, round(kp.co.x)): round(kp.co.y, 6)
            for fc in cb.fcurves
            for kp in fc.keyframe_points
            if round(kp.co.x) in (1, 100)
        }

        def run(strength):
            self.assert_ok(
                self.cam_tl(
                    {
                        "action": "animate_camera",
                        "camera_name": "NCam",
                        "motion": "dolly",
                        "start_frame": 20,
                        "end_frame": 30,
                        "amount": 1.0,
                        "handheld_strength": strength,
                    }
                )
            )
            return self.noise_map(cam)

        nm = run(0.0)
        self.assertIn(("UserNoise", 0.3), nm[("location", 0)])
        self.assertIn(("UserRotNoise", 0.4), nm[("rotation_euler", 0)])
        self.assertFalse(any(n == "_mcp_handheld" for lst in nm.values() for n, _ in lst))

        nm = run(0.2)
        for idx in range(3):
            names = [n for n, _ in nm[("location", idx)]]
            self.assertEqual(names.count("_mcp_handheld"), 1, nm)
        self.assertIn(("UserNoise", 0.3), nm[("location", 0)])
        self.assertIn(("UserRotNoise", 0.4), nm[("rotation_euler", 0)])

        nm = run(0.1)
        for idx in range(3):
            lst = nm[("location", idx)]
            self.assertEqual([s for n, s in lst if n == "_mcp_handheld"], [0.1])
        self.assertIn(("UserNoise", 0.3), nm[("location", 0)])

        nm = run(0.0)
        self.assertFalse(any(n == "_mcp_handheld" for lst in nm.values() for n, _ in lst))
        self.assertIn(("UserNoise", 0.3), nm[("location", 0)])
        self.assertIn(("UserRotNoise", 0.4), nm[("rotation_euler", 0)])

        cb = self.channelbag(cam)
        after = {
            (fc.data_path, fc.array_index, round(kp.co.x)): round(kp.co.y, 6)
            for fc in cb.fcurves
            for kp in fc.keyframe_points
            if round(kp.co.x) in (1, 100)
        }
        self.assertEqual(outside, after)

    # ---- C12 -------------------------------------------------------------
    def _orbit(self, name, f0=1, f1=10, handheld=0.0):
        return self.cam_tl(
            {
                "action": "animate_camera",
                "camera_name": name,
                "motion": "orbit",
                "start_frame": f0,
                "end_frame": f1,
                "target": [0, 0, 1],
                "angle_deg": 90.0,
                "handheld_strength": handheld,
            }
        )

    def _dolly(self, name, f0=10, f1=20):
        return self.cam_tl(
            {
                "action": "animate_camera",
                "camera_name": name,
                "motion": "dolly",
                "start_frame": f0,
                "end_frame": f1,
                "amount": 1.0,
            }
        )

    def _muted_world(self, cam):
        """World matrix of the analytic basis, ignoring constraints."""
        for c in cam.constraints:
            c.mute = True
        update()
        w = cam.matrix_world.copy()
        for c in cam.constraints:
            c.mute = False
        update()
        return w

    def _orbit_roundtrip(self, kind):
        sc = bpy.context.scene
        par, ptype, bone = self.make_parent(kind, "o" + kind)
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par, ptype, bone)
        sc.frame_set(1)
        update()
        mpi0 = cam.matrix_parent_inverse.copy()
        scale0 = cam.scale.copy()
        res = self.assert_ok(self._orbit("OCam"))
        self.assertIn(f"orbit_parent_suspended:{par.name}", res.get("warnings", []), res)
        self.assertTrue(cam.parent.name.startswith("_mcp_orbit_pivot_"))
        self.assertEqual(cam.parent_type, "OBJECT")
        self.assertEqual(cam.parent_bone, "")
        self.assertIn("_mcp_orbit_prev_parent", cam)
        sc.frame_set(10)
        update()
        W10 = cam.matrix_world.copy()
        for row in W10:
            for v in row:
                self.assertTrue(math.isfinite(v))
        self.assert_ok(self._dolly("OCam", 10, 20))
        self.assertIs(cam.parent, par)
        self.assertEqual(cam.parent_type, ptype)
        self.assertEqual(cam.parent_bone, bone)
        self.assertLessEqual(mat_diff(cam.matrix_parent_inverse, mpi0), 1e-6)
        self.assertNotIn("_mcp_orbit_prev_parent", cam)
        self.assertLessEqual((cam.scale - scale0).length, 1e-6)
        sc.frame_set(10)
        update()
        self.assertLessEqual(mat_diff(cam.matrix_world, W10), 1e-4, f"{kind}: world matrix after restore")

    def test_c12_orbit_saves_and_restores_original_parent_world_kept(self):
        self._orbit_roundtrip("uniform")

    def test_c12_orbit_restores_bone_parent(self):
        self._orbit_roundtrip("bone")

    def test_c12_missing_original_parent_falls_back_to_none_with_warning(self):
        sc = bpy.context.scene
        par = self.make_empty("GoneP", (2.0, 1.0, 0.0), rot_deg=(0, 0, 40))
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par)
        self.assert_ok(self._orbit("OCam"))
        bpy.data.objects.remove(par)
        sc.frame_set(10)
        res = self.assert_ok(self._dolly("OCam", 10, 20))
        self.assertIsNone(cam.parent)
        self.assertIn("orbit_prev_parent_missing", res.get("warnings", []), res)
        self.assertNotIn("_mcp_orbit_prev_parent", cam)

    def test_c12_two_consecutive_orbits_keep_original_parent(self):
        sc = bpy.context.scene
        par = self.make_empty("KeepP", (2.0, 1.0, 0.0), rot_deg=(0, 0, 40))
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par)
        self.assert_ok(self._orbit("OCam", 1, 10))
        self.assert_ok(self._orbit("OCam", 10, 20))
        self.assertTrue(cam.parent.name.startswith("_mcp_orbit_pivot_"))
        self.assertIn("KeepP", cam["_mcp_orbit_prev_parent"])
        self.assert_ok(self._dolly("OCam", 20, 30))
        self.assertIs(cam.parent, par)

    def test_c12_orbit_under_nonuniform_rotated_parent(self):
        sc = bpy.context.scene
        par, ptype, bone = self.make_parent("nonuniform", "no")
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par, ptype, bone)
        self.assert_ok(self.call("object_update", {"name": "OCam", "look_at": [0, 0, 1]}))
        sc.frame_set(1)
        update()
        p_before = cam.matrix_world.translation.copy()
        fwd_before = world_axis(cam, (0, 0, -1))
        up_before = world_axis(cam, (0, 1, 0))
        mpi0 = cam.matrix_parent_inverse.copy()
        scale0 = cam.scale.copy()
        res = self.assert_ok(self._orbit("OCam"))
        sc.frame_set(1)
        update()
        w = self._muted_world(cam)
        self.assertLessEqual((w.translation - p_before).length, 1e-4, "attach moved the camera")
        fwd_after = (w.to_3x3() @ Vector((0, 0, -1))).normalized()
        self.assertGreaterEqual(fwd_after.dot(fwd_before), 1 - 1e-6, "attach changed the camera forward")
        sc.frame_set(10)
        update()
        W10 = cam.matrix_world.copy()
        fwd10 = (W10.to_3x3() @ Vector((0, 0, -1))).normalized()
        up10 = (W10.to_3x3() @ Vector((0, 1, 0))).normalized()
        res2 = self.assert_ok(self._dolly("OCam", 10, 20))
        self.assertIs(cam.parent, par)
        self.assertEqual(cam.parent_type, ptype)
        self.assertLessEqual(mat_diff(cam.matrix_parent_inverse, mpi0), 1e-6)
        self.assertLessEqual((cam.scale - scale0).length, 1e-6)
        sc.frame_set(10)
        update()
        self.assertLessEqual((cam.matrix_world.translation - W10.translation).length, 1e-4)
        fwd_after10 = world_axis(cam, (0, 0, -1))
        self.assertGreaterEqual(fwd_after10.dot(fwd10), 1 - 1e-6)
        up_after10 = world_axis(cam, (0, 1, 0))
        roll = math.acos(max(-1.0, min(1.0, up_after10.dot(up10))))
        if roll > 1e-3:
            self.assertIn("orbit_restore_roll_approximated", res2.get("warnings", []), res2)

    def test_c12_orbit_restore_failure_rolls_back_to_pivot(self):
        sc = bpy.context.scene
        par, ptype, bone = self.make_parent("nonuniform", "rf")
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par, ptype, bone)
        self.assert_ok(self._orbit("OCam"))
        sc.frame_set(10)
        update()
        pivot = cam.parent
        state = {
            "parent": pivot,
            "type": cam.parent_type,
            "bone": cam.parent_bone,
            "mpi": cam.matrix_parent_inverse.copy(),
            "loc": cam.location.copy(),
            "rot": cam.rotation_euler.copy(),
            "scale": cam.scale.copy(),
            "tag": cam["_mcp_orbit_prev_parent"],
        }

        def wrong(_obj, _R_w, _primary):
            return Matrix.Rotation(math.radians(30.0), 3, "X")

        import bridge.camera as bridge_camera

        with mock.patch.object(bridge_camera, "_local_rotation_for_world_basis", wrong):
            resp = self._dolly("OCam", 10, 20)
        self.assert_err(resp, "CONTEXT_ERROR")
        self.assertIs(cam.parent, state["parent"])
        self.assertEqual(cam.parent_type, state["type"])
        self.assertEqual(cam.parent_bone, state["bone"])
        self.assertLessEqual(mat_diff(cam.matrix_parent_inverse, state["mpi"]), 1e-9)
        self.assertLessEqual((cam.location - state["loc"]).length, 1e-9)
        self.assertLessEqual(max(abs(a - b) for a, b in zip(cam.rotation_euler, state["rot"])), 1e-9)
        self.assertLessEqual((cam.scale - state["scale"]).length, 1e-9)
        self.assertEqual(cam["_mcp_orbit_prev_parent"], state["tag"])

    def test_c12_stale_prev_parent_tag_cleared(self):
        sc = bpy.context.scene
        par = self.make_empty("StaleP", (2.0, 1.0, 0.0), rot_deg=(0, 0, 40))
        cam = self.make_camera("OCam", (0.0, -5.0, 1.0), par)
        self.assert_ok(self._orbit("OCam"))
        self.assertIn("_mcp_orbit_prev_parent", cam)
        mw = cam.matrix_world.copy()
        cam.parent = None
        cam.matrix_world = mw
        update()
        self.assert_ok(self._orbit("OCam", 10, 20))
        self.assert_ok(self._dolly("OCam", 20, 30))
        self.assertIsNone(cam.parent)
        self.assertNotIn("_mcp_orbit_prev_parent", cam)


# =====================================================================================
# F3.4  B09
# =====================================================================================
class TestB09Intrinsics(CameraJobsBase):
    CASES = [
        dict(label="persp_auto_land", type="PERSP", fit="AUTO", res=(800, 600), pct=100, pa=(1, 1), shift=(0.2, -0.1)),
        dict(label="persp_auto_portrait", type="PERSP", fit="AUTO", res=(600, 800), pct=100, pa=(1, 1), shift=(0.15, 0.1)),
        dict(label="persp_vertical", type="PERSP", fit="VERTICAL", res=(800, 600), pct=100, pa=(1, 1), shift=(-0.1, 0.2)),
        dict(label="persp_horizontal", type="PERSP", fit="HORIZONTAL", res=(600, 800), pct=100, pa=(1, 1), shift=(0.1, 0.1)),
        dict(label="ortho", type="ORTHO", fit="AUTO", res=(800, 600), pct=100, pa=(1, 1), shift=(0.2, 0.1)),
        dict(label="pa_2_1", type="PERSP", fit="AUTO", res=(800, 600), pct=100, pa=(2, 1), shift=(0.1, 0.0)),
        dict(label="pa_1_1.5", type="PERSP", fit="AUTO", res=(800, 600), pct=100, pa=(1, 1.5), shift=(0.0, 0.1)),
        dict(label="pa_1.2_1", type="PERSP", fit="AUTO", res=(800, 600), pct=100, pa=(1.2, 1), shift=(0.1, -0.1)),
        dict(label="pct50", type="PERSP", fit="AUTO", res=(800, 600), pct=50, pa=(1, 1), shift=(0.2, 0.0)),
    ]
    POINTS = [
        Vector((0.0, 0.0, 0.0)),
        Vector((0.5, 0.3, 0.2)),
        Vector((-0.4, 0.2, -0.3)),
        Vector((0.3, -0.5, 0.4)),
        Vector((-0.2, -0.1, 0.5)),
    ]

    def reproject_err(self, cam, w, h):
        sc = bpy.context.scene
        update()
        intr = bmb._camera_intrinsics(cam, w, h)
        inv = cam.matrix_world.inverted()
        worst = 0.0
        for P in self.POINTS:
            co = world_to_camera_view(sc, cam, P)
            self.assertGreater(co.z, 0.0)
            u_ref, v_ref = co.x * w, (1.0 - co.y) * h
            pc = inv @ P
            if cam.data.type == "ORTHO":
                u = intr["fx"] * pc.x + intr["cx"]
                v = intr["cy"] - intr["fy"] * pc.y
            else:
                zc = -pc.z
                u = intr["fx"] * pc.x / zc + intr["cx"]
                v = intr["cy"] - intr["fy"] * pc.y / zc
            worst = max(worst, abs(u - u_ref), abs(v - v_ref))
        return worst

    def test_b09_camera_intrinsics_match_world_to_camera_view_with_shift_and_pixel_aspect(self):
        sc = bpy.context.scene
        cam = self.make_camera("ICam", (3.0, -4.0, 2.5))
        cam.rotation_euler = (math.radians(70.0), 0.0, math.radians(30.0))
        sc.camera = cam
        for case in self.CASES:
            sc.render.resolution_x, sc.render.resolution_y = case["res"]
            sc.render.resolution_percentage = case["pct"]
            sc.render.pixel_aspect_x, sc.render.pixel_aspect_y = case["pa"]
            cam.data.type = case["type"]
            cam.data.sensor_fit = case["fit"]
            cam.data.shift_x, cam.data.shift_y = case["shift"]
            if case["type"] == "ORTHO":
                cam.data.ortho_scale = 6.0
            w, h = bmb._effective_resolution(sc)
            err = self.reproject_err(cam, w, h)
            self.assertLess(err, 0.01, f"{case['label']}: reprojection error {err}px")
        # report case: 800x600, shift_x 0.2 -> cx == 240
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 800, 600, 100
        sc.render.pixel_aspect_x = sc.render.pixel_aspect_y = 1
        cam.data.type = "PERSP"
        cam.data.sensor_fit = "AUTO"
        cam.data.shift_x, cam.data.shift_y = 0.2, 0.0
        intr = bmb._camera_intrinsics(cam, 800, 600)
        self.assertAlmostEqual(intr["cx"], 240.0, delta=1e-3)

    def test_b09_manifest_trajectory_matches_projection(self):
        sc = bpy.context.scene
        cam = self.make_camera("MCam", (3.0, -4.0, 2.5))
        cam.rotation_euler = (math.radians(70.0), 0.0, math.radians(30.0))
        cam.data.shift_x = 0.2
        sc.camera = cam
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 800, 600, 100
        out = os.path.join(self.tmp, "man")
        res = self.assert_ok(self.call("render_capture", {"mode": "camera", "passes": ["openpose"], "output_dir": out}))
        with open(res["manifest_path"], encoding="utf-8") as fh:
            man = json.load(fh)
        entry = man["camera_trajectory"][0]
        want = bmb._camera_intrinsics(cam, 800, 600)
        self.assertAlmostEqual(entry["cx"], 240.0, delta=1e-3)
        for k in ("fx", "fy", "cx", "cy"):
            self.assertAlmostEqual(entry[k], want[k], places=6)

    def test_b09_effective_resolution_floors_like_blender(self):
        sc = bpy.context.scene
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 1920, 1080, 33
        self.assertEqual(bmb._effective_resolution(sc), (633, 356))
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 1001, 999, 50
        self.assertEqual(bmb._effective_resolution(sc), (500, 499))

        cam = self.make_camera("RCam", (3.0, -4.0, 2.5))
        cam.rotation_euler = (math.radians(70.0), 0.0, math.radians(30.0))
        cam.data.shift_x = 0.1
        sc.camera = cam
        sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 1920, 1080, 33
        intr = bmb._camera_intrinsics(cam, 633, 356)
        deps = bpy.context.evaluated_depsgraph_get()
        P = cam.calc_matrix_camera(deps, x=633, y=356, scale_x=1.0, scale_y=1.0)
        self.assertAlmostEqual(intr["fx"], P[0][0] * 633 / 2.0, places=5)
        self.assertAlmostEqual(intr["fy"], P[1][1] * 356 / 2.0, places=5)
        self.assertAlmostEqual(intr["cx"], 633 / 2.0 * (1.0 - P[0][2]), places=5)
        self.assertAlmostEqual(intr["cy"], 356 / 2.0 * (1.0 + P[1][2]), places=5)
        # world_to_camera_view projects with the unscaled 1920x1080 aspect, the render with 633x356: <= ~0.02px apart
        self.assertLess(self.reproject_err(cam, 633, 356), 0.05)

        out = os.path.join(self.tmp, "man2")
        res = self.assert_ok(self.call("render_capture", {"mode": "camera", "passes": ["openpose"], "output_dir": out}))
        with open(res["manifest_path"], encoding="utf-8") as fh:
            man = json.load(fh)
        self.assertEqual(man["resolution"], [633, 356])
        pj = self.assert_ok(self.call("armature_pose", {"action": "project_joints_2d", "camera_name": "RCam"}))
        self.assertEqual((pj["width"], pj["height"]), (633, 356))


# =====================================================================================
# F3.5  cuts
# =====================================================================================
class TestCutIdentity(CameraJobsBase):
    def cut(self, params):
        return self.cam_tl(dict(action="cut_manage", **params))

    def marker_names(self):
        return [m.name for m in bpy.context.scene.timeline_markers]

    def test_b05_b06_b07_a02_cut_manage_unicode_identity(self):
        sc = bpy.context.scene
        cam = self.make_camera("Cam", (0, -5, 1))
        cube = self.make_cube("Cube")
        sc.camera = cam
        # B07: two distinct unicode names are two cuts
        self.assert_ok(self.cut({"op": "create", "cut_name": "가", "frame": 1}))
        self.assert_ok(self.cut({"op": "create", "cut_name": "나", "frame": 2}))
        rd = self.assert_ok(self.cut({"op": "read"}))
        self.assertEqual(sorted(c["name"] for c in rd["cuts"]), ["가", "나"])
        self.assertEqual(sorted(self.marker_names()), ["가", "나"])
        self.assertEqual(sorted(m.frame for m in sc.timeline_markers), [1, 2])
        self.assertEqual(rd.get("missing_markers"), [])
        self.cut({"op": "delete", "cut_name": "가"})
        self.cut({"op": "delete", "cut_name": "나"})

        # B05: rename onto another cut is rejected, nothing changes
        self.assert_ok(self.cut({"op": "create", "cut_name": "A", "frame": 1, "camera_name": "Cam"}))
        self.assert_ok(self.cut({"op": "create", "cut_name": "B", "frame": 2, "camera_name": "Cam"}))
        self.assert_err(self.cut({"op": "update", "cut_name": "A", "new_name": "B"}), "ALREADY_EXISTS")
        rd = self.assert_ok(self.cut({"op": "read"}))
        self.assertEqual(sorted(c["name"] for c in rd["cuts"]), ["A", "B"])
        self.assertEqual(sorted(self.marker_names()), ["A", "B"])
        self.assert_ok(self.cut({"op": "update", "cut_name": "A", "new_name": "A"}))
        self.assertEqual(sorted(self.marker_names()), ["A", "B"])

        # B06: validate camera/frame before touching anything
        self.assert_err(self.cut({"op": "update", "cut_name": "A", "frame": 7, "camera_name": "Cube"}), "INVALID_PARAMS")
        self.assert_err(self.cut({"op": "update", "cut_name": "A", "frame": 7, "camera_name": "NoSuchCam"}), "NOT_FOUND")
        rd = self.assert_ok(self.cut({"op": "read"}))
        rec_a = next(c for c in rd["cuts"] if c["name"] == "A")
        self.assertEqual(rec_a["frame"], 1)
        self.assertEqual(rec_a["camera"], "Cam")
        self.assertEqual(sc.timeline_markers["A"].frame, 1)
        self.assertEqual(sc.timeline_markers["A"].camera.name, "Cam")
        self.assertEqual(sc.camera.name, "Cam")

        # A02: a deleted marker is recreated from the record
        sc.timeline_markers.remove(sc.timeline_markers["A"])
        rd = self.assert_ok(self.cut({"op": "read"}))
        self.assertEqual(rd["missing_markers"], ["A"])
        up = self.assert_ok(self.cut({"op": "update", "cut_name": "A", "note": "n"}))
        self.assertTrue(up.get("marker_recreated"), up)
        self.assertIn("A", self.marker_names())
        self.assertEqual(sc.timeline_markers["A"].frame, 1)
        self.assertEqual(sc.timeline_markers["A"].camera.name, "Cam")
        rd = self.assert_ok(self.cut({"op": "read"}))
        self.assertEqual(rd["missing_markers"], [])

        # name validation (K4)
        self.assert_err(self.cut({"op": "create", "cut_name": "", "frame": 1}), "INVALID_PARAMS")
        self.assert_err(self.cut({"op": "create", "cut_name": "가" * 22, "frame": 1}), "INVALID_PARAMS")
        self.assert_err(self.cut({"op": "create", "cut_name": "a\nb", "frame": 1}), "INVALID_PARAMS")
        self.assert_err(self.cut({"op": "create", "cut_name": 5, "frame": 1}), "INVALID_PARAMS")
        self.assert_err(self.cut({"op": "update", "cut_name": "A", "new_name": "x\u0001y"}), "INVALID_PARAMS")
        long_ok = "가" * 21
        self.assertEqual(len(long_ok.encode("utf-8")), 63)
        self.assert_ok(self.cut({"op": "create", "cut_name": long_ok, "frame": 5}))
        self.assertIn(long_ok, self.marker_names())
        self.assertEqual(len(self.marker_names()[-1].encode("utf-8")) <= 63, True)

    def test_storyboard_stamp_uses_original_unicode_cut_name(self):
        sc = bpy.context.scene
        cam = self.make_camera("Cam", (0, -5, 1))
        sc.camera = cam
        self.assert_ok(self.cut({"op": "create", "cut_name": "가", "frame": 1, "camera_name": "Cam", "note": "메모"}))
        seen = []
        real_ops = bpy.ops

        def stub_render(*_a, **_k):
            seen.append(bpy.context.scene.render.stamp_note_text)
            return {"FINISHED"}

        fake_ops = types.SimpleNamespace(render=types.SimpleNamespace(render=stub_render))
        with mock.patch.object(bmb.bpy, "ops", fake_ops):
            self.assert_ok(self.call("render_capture", {"mode": "storyboard", "output_dir": os.path.join(self.tmp, "sb")}))
        self.assertIs(bpy.ops, real_ops)
        self.assertEqual(len(seen), 1)
        self.assertTrue(seen[0].startswith("가"), seen)


# =====================================================================================
# F3.6  B04 / B12 / C07
# =====================================================================================
class TestRenderPreValidation(CameraJobsBase):
    def test_b04_mock_video_and_storyboard_reject_missing_camera_before_job(self):
        sc = bpy.context.scene
        sc.camera = None
        out = os.path.join(self.tmp, "mv")
        err = self.assert_err(
            self.call("render_capture", {"mode": "mock_video", "frame_start": 1, "frame_end": 1, "output_dir": out}),
            "NOT_FOUND",
        )
        self.assertEqual(err["details"]["frames_without_camera"], [1])
        self.assertIsNone(self.bridge.snapshot_state()["active_job"])
        self.assertFalse(os.path.exists(os.path.join(out, "mock_frames")))

        cam = self.make_camera("Cam", (0, -5, 1))
        self.assert_ok(self.cam_tl({"action": "cut_manage", "op": "create", "cut_name": "C1", "frame": 3, "camera_name": "Cam"}))
        sc.camera = None
        out2 = os.path.join(self.tmp, "mv2")
        err = self.assert_err(
            self.call("render_capture", {"mode": "mock_video", "frame_start": 1, "frame_end": 4, "output_dir": out2}),
            "NOT_FOUND",
        )
        self.assertEqual(err["details"]["frames_without_camera"], [1, 2])
        self.assertIsNone(self.bridge.snapshot_state()["active_job"])
        self.assertFalse(os.path.exists(os.path.join(out2, "mock_frames")))

        # storyboard: second cut camera is a mesh -> INVALID_PARAMS before any render call
        cube = self.make_cube("Cube")
        calls = []

        def stub_render(*_a, **_k):
            calls.append(1)
            return {"FINISHED"}

        engine_before = sc.render.engine
        fp_before = sc.render.filepath
        fake_ops = types.SimpleNamespace(render=types.SimpleNamespace(render=stub_render))
        cuts = [
            {"name": "A", "frame": 1, "camera": "Cam"},
            {"name": "B", "frame": 2, "camera": "Cube"},
        ]
        with mock.patch.object(bmb.bpy, "ops", fake_ops):
            self.assert_err(
                self.call("render_capture", {"mode": "storyboard", "cuts": cuts, "output_dir": os.path.join(self.tmp, "sb")}),
                "INVALID_PARAMS",
            )
        self.assertEqual(len(calls), 0)
        self.assertEqual(sc.render.engine, engine_before)
        self.assertEqual(sc.render.filepath, fp_before)

    def test_b12_render_capture_rejects_unknown_lineart_style_before_render(self):
        sc = bpy.context.scene
        cam = self.make_camera("Cam", (0, -5, 1))
        sc.camera = cam
        calls = []

        def spy(*args, **kwargs):
            calls.append(kwargs.get("lineart_style"))
            return {"frame_files": {"lineart": "x.png"}, "traj": {}, "people_summary": [], "openpose_frame": None}

        import bridge.render as bridge_render

        with mock.patch.object(bridge_render, "_render_frame_passes", spy):
            for bad in ("TYPO", "Freestyle", "FAST_WORKBENCH", ""):
                out = os.path.join(self.tmp, "bad_" + (bad or "empty"))
                self.assert_err(
                    self.call(
                        "render_capture",
                        {"mode": "camera", "passes": ["lineart"], "lineart_style": bad, "output_dir": out},
                    ),
                    "INVALID_PARAMS",
                )
                self.assertFalse(os.path.exists(out), f"output_dir created for lineart_style={bad!r}")
            self.assertEqual(calls, [])
            out = os.path.join(self.tmp, "good")
            self.assert_ok(
                self.call(
                    "render_capture", {"mode": "camera", "passes": ["lineart"], "lineart_style": "freestyle", "output_dir": out}
                )
            )
            self.assertEqual(calls, ["freestyle"])
            # bad openpose_format also rejected before anything is created
            out2 = os.path.join(self.tmp, "bad_fmt")
            self.assert_err(
                self.call("render_capture", {"mode": "camera", "passes": ["openpose"], "openpose_format": "COCO19", "output_dir": out2}),
                "INVALID_PARAMS",
            )
            self.assertFalse(os.path.exists(out2))
            self.assert_err(self.call("armature_pose", {"action": "project_joints_2d", "format": "BODY26"}), "INVALID_PARAMS")

    def _write_png(self, path):
        img = bpy.data.images.new("tmp_good_png", 8, 8)
        img.filepath_raw = path
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)

    def cam_state(self, cam):
        d = cam.data
        return {
            "mw": cam.matrix_world.copy(),
            "ortho": float(d.ortho_scale),
            "clip_end": float(d.clip_end),
            "use_dof": bool(d.dof.use_dof),
            "focus_distance": float(d.dof.focus_distance),
            "show_bg": bool(d.show_background_images),
            "n_bg": len(d.background_images),
            "n_images": len(bpy.data.images),
        }

    def test_c07_frame_shot_background_image_validated_before_camera_change(self):
        sc = bpy.context.scene
        cam = self.make_camera("Cam", (4.0, -6.0, 3.0))
        tgt = self.make_cube("Tgt")
        sc.camera = cam
        good = os.path.join(self.tmp, "good.png")
        bad = os.path.join(self.tmp, "bad.png")
        missing = os.path.join(self.tmp, "nope.png")
        self._write_png(good)
        with open(bad, "w", encoding="utf-8") as fh:
            fh.write("this is not a png")
        base = {"action": "frame_shot", "camera_name": "Cam", "target_object": "Tgt", "use_dof": True}

        def run(bg, expect):
            before = self.cam_state(cam)
            resp = self.cam_tl(dict(base, background_image=bg))
            self.assert_err(resp, expect)
            after = self.cam_state(cam)
            self.assertLessEqual(mat_diff(before["mw"], after["mw"]), 1e-9)
            for k in ("ortho", "clip_end", "use_dof", "focus_distance", "show_bg", "n_bg", "n_images"):
                self.assertEqual(before[k], after[k], f"{k} changed for {bg}")

        run({"filepath": missing}, "NOT_FOUND")
        run({"filepath": bad}, "INVALID_PARAMS")
        run({"filepath": good, "alpha": 2}, "INVALID_PARAMS")
        run({"filepath": good, "alpha": "x"}, "INVALID_PARAMS")
        run({"filepath": good, "display_depth": "MIDDLE"}, "INVALID_PARAMS")
        run({"filepath": good, "frame_method": "SQUASH"}, "INVALID_PARAMS")

        # an already loaded image (good or even broken) is never removed by a failing call
        pre_good = bpy.data.images.load(good)
        pre_bad = bpy.data.images.load(bad)
        n = len(bpy.data.images)
        run({"filepath": good, "alpha": 2}, "INVALID_PARAMS")
        run({"filepath": bad}, "INVALID_PARAMS")
        self.assertEqual(len(bpy.data.images), n)
        self.assertIn(pre_good.name, bpy.data.images)
        self.assertIn(pre_bad.name, bpy.data.images)
        bpy.data.images.remove(pre_good)
        bpy.data.images.remove(pre_bad)

        # a healthy PNG still works (G22: must read size before has_data)
        res = self.assert_ok(self.cam_tl(dict(base, background_image={"filepath": good, "alpha": 0.5})))
        self.assertIsNotNone(res["background_image"])
        self.assertEqual(len(cam.data.background_images), 1)
        # the stand-alone background_image action validates the same way
        bad_resp = self.cam_tl({"action": "background_image", "camera_name": "Cam", "filepath": bad})
        self.assert_err(bad_resp, "INVALID_PARAMS")
        self.assertEqual(len(cam.data.background_images), 1)

    def test_c07_frame_shot_rejects_non_object_background_image_before_camera_change(self):
        sc = bpy.context.scene
        cam = self.make_camera("CamBadBg", (4.0, -6.0, 3.0))
        tgt = self.make_cube("TgtBadBg")
        sc.camera = cam
        base = {"action": "frame_shot", "camera_name": "CamBadBg", "target_object": "TgtBadBg"}
        for bg in ("not-a-dict", None, 5, ["x"]):
            before = self.cam_state(cam)
            resp = self.cam_tl(dict(base, background_image=bg))
            self.assert_err(resp, "INVALID_PARAMS")
            after = self.cam_state(cam)
            self.assertLessEqual(mat_diff(before["mw"], after["mw"]), 1e-9, f"camera moved for {bg!r}")
            for k in ("ortho", "clip_end", "use_dof", "focus_distance", "show_bg", "n_bg", "n_images"):
                self.assertEqual(before[k], after[k], f"{k} changed for {bg!r}")

    def test_k12_storyboard_columns_null_is_rejected_before_output_dir(self):
        out = os.path.join(self.tmp, "sb_null")
        import bridge.render as bridge_render

        with mock.patch.object(bridge_render, "_render_storyboard_parts", side_effect=AssertionError("must not run")):
            resp = self.call("render_capture", {"mode": "storyboard", "columns": None, "output_dir": out})
        self.assert_err(resp, "INVALID_PARAMS")
        self.assertFalse(os.path.exists(out), "output_dir created for columns=null")


# =====================================================================================
# F3.7  C03 / C09 / C13
# =====================================================================================
class TestJobLifecycle(CameraJobsBase):
    def long_job(self, owner=None, kind="dummy"):
        state = {"ticks": 0}

        def tick(st):
            st["ticks"] += 1
            return st["ticks"] >= 10_000

        return self.bridge.start_test_job(kind, state, tick, owner_request_id=owner)

    def job_cmd(self, cmd, params):
        p = dict(params)
        p["mode"] = cmd
        resp = self.bridge.handle_authenticated_request({"id": "t", "command": "render_capture", "params": p})
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def job_status(self):
        return self.job_cmd("job_status", {})

    def _count_restores(self):
        calls = []
        real = bmb.SceneStateSnapshot.restore

        def counting(snapshot_self):
            calls.append(1)
            return real(snapshot_self)

        return _RestorePatch(calls, counting)

    def test_c03_job_cancel_respects_owner_request_and_job_id(self):
        jid = self.long_job(owner="7")
        st = self.job_status()
        self.assertEqual(st["job_id"], jid)
        self.assertEqual(st["owner_request_id"], "7")
        self.assertTrue(self.bridge.is_job_active())
        r = self.job_cmd("job_cancel", {"owner_request_id": "8"})
        self.assertIs(r["cancelled"], False)
        self.assertEqual(r["reason"], "not_owner")
        self.assertEqual(r["active_job_id"], jid)
        self.bridge.pump(20.0)
        self.assertTrue(self.bridge.is_job_active())
        self.assertFalse(self.job_status()["cancel_requested"])

        r = self.job_cmd("job_cancel", {"job_id": "other"})
        self.assertIs(r["cancelled"], False)
        self.assertEqual(r["reason"], "job_id_mismatch")
        r = self.job_cmd("job_cancel", {"owner_request_id": "7", "job_id": "other"})
        self.assertEqual(r["reason"], "job_id_mismatch")
        self.bridge.pump(20.0)
        self.assertTrue(self.bridge.is_job_active())

        r = self.job_cmd("job_cancel", {"owner_request_id": "7", "job_id": jid})
        self.assertTrue(r["cancel_requested"])
        self.assertTrue(self.job_status()["cancel_requested"])
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        self.assertEqual(self.job_status()["status"], "cancelled")

        # owner only
        self.long_job(owner="7")
        r = self.job_cmd("job_cancel", {"owner_request_id": "7"})
        self.assertTrue(r["cancel_requested"])
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        self.assertEqual(self.job_status()["status"], "cancelled")

        # user-called job_cancel without ownership fields cancels (legacy), even with Rust's injected _mcp_request_id
        self.long_job(owner="7")
        r = self.job_cmd("job_cancel", {"_mcp_request_id": "99"})
        self.assertTrue(r["cancel_requested"], r)
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        self.assertEqual(self.job_status()["status"], "cancelled")
        self.long_job(owner="7")
        r = self.job_cmd("job_cancel", {})
        self.assertTrue(r["cancel_requested"])
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        # no active job
        r = self.job_cmd("job_cancel", {"owner_request_id": "7"})
        self.assertIs(r["cancelled"], False)
        self.assertEqual(r["reason"], "no_active_job")

    def test_c03_sequence_and_mock_video_store_owner_request_id(self):
        sc = bpy.context.scene
        cam = self.make_camera("Cam", (0, -5, 1))
        sc.camera = cam
        out = os.path.join(self.tmp, "seq")
        res = bmb.handle_render_capture(
            self.bridge,
            {"mode": "sequence", "passes": ["openpose"], "frame_start": 1, "frame_end": 50, "output_dir": out, "_mcp_request_id": "5"},
        )
        self.assertEqual(res["status"], "running")
        st = self.job_status()
        self.assertEqual(st["owner_request_id"], "5")
        self.assertEqual(st["job_id"], res["job_id"])
        self.job_cmd("job_cancel", {"owner_request_id": "5", "job_id": res["job_id"]})
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        self.assertEqual(self.job_status()["status"], "cancelled")

        out2 = os.path.join(self.tmp, "mv")
        res = bmb.handle_render_capture(
            self.bridge,
            {"mode": "mock_video", "camera_name": "Cam", "frame_start": 1, "frame_end": 3, "output_dir": out2, "_mcp_request_id": "6"},
        )
        self.assertEqual(self.job_status()["owner_request_id"], "6")
        r = self.job_cmd("job_cancel", {"owner_request_id": "5"})
        self.assertEqual(r["reason"], "not_owner")
        self.job_cmd("job_cancel", {"owner_request_id": "6", "job_id": res["job_id"]})
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())
        self.assertEqual(self.job_status()["status"], "cancelled")
        # a sequence started without _mcp_request_id has no owner
        res = bmb.handle_render_capture(
            self.bridge, {"mode": "sequence", "passes": ["openpose"], "frame_start": 1, "frame_end": 50, "output_dir": out}
        )
        self.assertIsNone(self.job_status()["owner_request_id"])
        self.job_cmd("job_cancel", {})
        self.bridge.pump(20.0)
        self.assertFalse(self.bridge.is_job_active())

    def test_c09_completed_job_ids_unique_and_result_stable(self):
        sc = bpy.context.scene
        ids = []
        with mock.patch.object(bmb.time, "time", return_value=1_700_000_000.0):
            for _ in range(2):
                state = {"public_result": {"x": 1}}
                ids.append(self.bridge.start_test_job("t", state, lambda st: True))
                self.bridge.pump(20.0)
                self.assertFalse(self.bridge.is_job_active())
        self.assertNotEqual(ids[0], ids[1])
        for i in ids:
            self.assertRegex(i, r"^job_\d+_\d+$")

        first = self.job_cmd("job_status", {})
        second = self.job_cmd("job_status", {})
        self.assertEqual(first, second)
        first["result"]["x"] = 999
        third = self.job_cmd("job_status", {})
        self.assertEqual(third["result"], {"x": 1})
        self.assertEqual(third["job_id"], ids[1])

        # sequence + openpose job result has job_id and openpose_frames
        cam = self.make_camera("Cam", (0, -5, 1))
        sc.camera = cam
        out = os.path.join(self.tmp, "seq")
        res = bmb.handle_render_capture(
            self.bridge, {"mode": "sequence", "passes": ["openpose"], "frame_start": 1, "frame_end": 3, "output_dir": out}
        )
        for _ in range(100):
            if not self.bridge.is_job_active():
                break
            self.bridge.pump(20.0)
        fin = self.job_cmd("job_status", {})
        self.assertEqual(fin["job_id"], res["job_id"])
        self.assertEqual(fin["status"], "completed")
        self.assertEqual(len(fin["result"]["openpose_frames"]), 3)
        self.assertNotEqual(res["job_id"], ids[1])

    def test_c13_shutdown_singleton_finalizes_active_job_once(self):
        sc = bpy.context.scene
        sc.render.resolution_x = 800
        bridge = self.bridge
        self.long_job(owner="1")
        sc.render.resolution_x = 123
        with self._count_restores() as calls:
            bmb.shutdown_singleton()
            self.assertFalse(bridge.is_job_active())
            self.assertEqual(sc.render.resolution_x, 800)
            fin = self.job_status()
            self.assertEqual(fin["status"], "cancelled")
            self.assertEqual(fin["reason"], "shutdown")
            self.assertEqual(len(calls), 1)
            sc.render.resolution_x = 456
            bridge.shutdown()
            self.assertEqual(sc.render.resolution_x, 456)
            self.assertEqual(len(calls), 1)

    def test_c13_completed_failed_cancelled_and_force_release_restore_once(self):
        sc = bpy.context.scene
        bridge = self.bridge

        def run(tick, finish):
            sc.render.resolution_x = 800
            bridge.start_test_job("t", {"public_result": {"a": 1}}, tick)
            sc.render.resolution_x = 321
            with self._count_restores() as calls:
                finish()
                for _ in range(5):
                    bridge.pump(20.0)
                self.assertFalse(bridge.is_job_active())
                self.assertEqual(sc.render.resolution_x, 800)
                self.assertEqual(len(calls), 1)
            return self.job_status()

        done = run(lambda st: True, lambda: None)
        self.assertEqual(done["status"], "completed")

        def boom(_st):
            raise RuntimeError("tick failed")

        failed = run(boom, lambda: None)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("tick failed", json.dumps(failed["result"]))

        cancelled = run(lambda st: False, lambda: bridge.handle_authenticated_request(
            {"id": "c", "command": "job_cancel", "params": {}}))
        self.assertEqual(cancelled["status"], "cancelled")

        forced = run(lambda st: False, lambda: bridge.handle_authenticated_request(
            {"id": "f", "command": "job_force_release", "params": {"force": True}}))
        self.assertEqual(forced["status"], "cancelled")

        # a normally finished job must not clobber later user changes at shutdown
        sc.render.resolution_x = 800
        bridge.start_test_job("t", {}, lambda st: True)
        with self._count_restores() as calls:
            bridge.pump(20.0)
            self.assertFalse(bridge.is_job_active())
            self.assertEqual(len(calls), 1)
            sc.render.resolution_x = 456
            bridge.shutdown()
            self.assertEqual(sc.render.resolution_x, 456)
            self.assertEqual(len(calls), 1)

    def test_c13_shutdown_cleans_up_even_if_restore_raises(self):
        bridge = self.bridge
        self.long_job(owner="1")

        def raising(_snapshot_self):
            raise RuntimeError("restore boom")

        with mock.patch.object(bmb.SceneStateSnapshot, "restore", raising):
            bmb.shutdown_singleton()
        self.assertFalse(bridge.is_job_active())
        self.assertIsNone(bmb.get_singleton())
        self.assertFalse(bpy.app.timers.is_registered(bridge._gui_timer_tick))
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", bridge.port), timeout=0.5).close()
        fin = self.job_status()
        self.assertIn("restore boom", fin["restore_error"])
        self.assertEqual(fin["status"], "cancelled")

    def test_c13_off_main_thread_shutdown_defers_cleanup(self):
        sc = bpy.context.scene
        sc.render.resolution_x = 800
        bridge = self.bridge
        self.long_job(owner="1")
        sc.render.resolution_x = 123
        with self._count_restores() as calls:
            t = threading.Thread(target=bridge.shutdown)
            t.start()
            t.join(timeout=10.0)
            self.assertFalse(t.is_alive())
            self.assertTrue(bridge.stop_requested)
            self.assertTrue(bridge.is_job_active())
            self.assertIs(bmb.get_singleton(), bridge)
            self.assertEqual(sc.render.resolution_x, 123)
            self.assertEqual(len(calls), 0)
            with self.assertRaises(OSError):
                socket.create_connection(("127.0.0.1", bridge.port), timeout=0.5).close()
            out = bridge._gui_timer_tick()
            self.assertIsNone(out)
            self.assertFalse(bridge.is_job_active())
            self.assertEqual(sc.render.resolution_x, 800)
            self.assertEqual(len(calls), 1)
            self.assertIsNone(bmb.get_singleton())


class _RestorePatch:
    def __init__(self, calls, counting):
        self.calls = calls
        self.counting = counting
        self._patcher = None

    def __enter__(self):
        self._patcher = mock.patch.object(bmb.SceneStateSnapshot, "restore", self.counting)
        self._patcher.start()
        return self.calls

    def __exit__(self, exc_type, exc, tb):
        self._patcher.stop()
        return False


if __name__ == "__main__":
    # Blender passes its own argv; run only this module's tests.
    argv = [sys.argv[0]]
    unittest.main(argv=argv, exit=True)
