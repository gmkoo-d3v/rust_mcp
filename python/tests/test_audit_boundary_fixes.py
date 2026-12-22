"""Unit 1 boundary fixes: strict boolean validation at the Python TCP boundary (F1).

Run: blender.exe --background --factory-startup --python python/tests/test_audit_boundary_fixes.py
"""
import base64
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 30.0) -> dict:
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
                holder["resp"] = json.loads(f.readline())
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


def make_rig(name: str = "Rig", bone: str = "Bone"):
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


class AuditBoundaryFixesBase(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = tempfile.mkdtemp(prefix="bmb_unit1_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        bpy.ops.wm.read_factory_settings(use_empty=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, cmd, params):
        return rpc_call(self.bridge, cmd, params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code="INVALID_PARAMS"):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]


class TestStrictBooleanBoundary(AuditBoundaryFixesBase):
    def test_boolean_strings_and_ints_rejected_at_tcp_boundary(self):
        cases = [
            ("scene_read", {"include_objects": "false"}),
            ("scene_read", {"include_objects": 0}),
            ("scene_read", {"include_materials": "false"}),
            ("scene_read", {"include_collections": "false"}),
            ("scene_manage", {"action": "save_file", "filepath": os.path.join(self.tmp, "a.blend"), "use_save_compress": "false"}),
            ("object_update", {"name": "Cube", "apply_transform": "false"}),
            ("object_update", {"name": "Cube", "apply_transform": True, "make_single_user": "false"}),
            ("collection_crud", {"action": "update", "name": "Collection", "hide_viewport": "false"}),
            ("camera_timeline", {"action": "frame_shot", "camera_name": "Camera", "target_object": "Cube", "use_dof": "false"}),
            ("render_capture", {"mode": "camera", "camera_name": "NoSuchCam", "auto_in_frame_characters": "false"}),
            ("render_capture", {"mode": "camera", "camera_name": "NoSuchCam", "return_image": "false"}),
            ("render_capture", {"mode": "job_force_release", "force": "false"}),
        ]
        for cmd, params in cases:
            with self.subTest(cmd=cmd, params=params):
                self.assert_err(self.call(cmd, params), "INVALID_PARAMS")

    def test_object_delete_and_armature_ik_boolean_strings_rejected(self):
        col = bpy.data.collections.new("DelCol")
        bpy.context.scene.collection.children.link(col)
        obj = bpy.data.objects.new("DelObj", bpy.data.meshes.new("DelObjMesh"))
        col.objects.link(obj)
        self.assert_err(
            self.call("collection_crud", {"action": "delete", "name": "DelCol", "delete_objects": "false"}),
            "INVALID_PARAMS",
        )
        self.assertIn("DelObj", bpy.data.objects)

        make_rig()
        for params in (
            {"action": "set_ik", "armature_name": "Rig", "bone_name": "Bone", "target": [0, 0, 1], "keep_constraint": "false"},
        ):
            self.assert_err(self.call("armature_pose", params), "INVALID_PARAMS")

        for params in (
            {"name": "Cube", "delete_hierarchy": "false"},
            {"name": "Light", "purge_orphans": "false"},
        ):
            self.assert_err(self.call("object_delete", params), "INVALID_PARAMS")

    def test_scene_manage_boolean_strings_rejected_and_false_honored(self):
        blend = os.path.join(self.tmp, "bool_scene.blend")
        self.assert_ok(self.call("scene_manage", {"action": "save_file", "filepath": blend}))
        self.assert_err(
            self.call("scene_manage", {"action": "open_file", "filepath": blend, "use_scripts": "false"}),
            "INVALID_PARAMS",
        )
        opened = self.assert_ok(
            self.call("scene_manage", {"action": "open_file", "filepath": blend, "use_scripts": False})
        )
        self.assertFalse(opened["use_scripts"])
        self.assert_err(
            self.call("scene_manage", {"action": "new_scene", "use_empty": "false"}),
            "INVALID_PARAMS",
        )

    def test_vse_boolean_strings_rejected_and_false_honored(self):
        img_path = os.path.join(self.tmp, "img.png")
        with open(img_path, "wb") as fh:
            fh.write(PNG_1X1)
        self.assert_ok(self.call("vse_edit", {"action": "setup", "scene_name": "VSE_Bool"}))
        for key, val in (("box", "false"), ("shadow", "no"), ("outline", "0")):
            with self.subTest(key=key):
                self.assert_err(
                    self.call(
                        "vse_edit",
                        {
                            "action": "subtitle",
                            "scene_name": "VSE_Bool",
                            "items": [{"text": "x", "name": f"Sub_{key}", key: val}],
                        },
                    ),
                    "INVALID_PARAMS",
                )
        self.assert_ok(
            self.call(
                "vse_edit",
                {
                    "action": "add_media",
                    "scene_name": "VSE_Bool",
                    "items": [{"filepath": img_path, "name": "ImgTrim"}],
                },
            )
        )
        self.assert_err(
            self.call("vse_edit", {"action": "trim", "scene_name": "VSE_Bool", "strip_name": "ImgTrim", "mute": "false"}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.call(
                "vse_edit",
                {"action": "color", "scene_name": "VSE_Bool", "all_strips": "yes", "strip_name": "ImgTrim", "brightness": 1.1},
            ),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.call(
                "vse_edit",
                {
                    "action": "save",
                    "scene_name": "VSE_Bool",
                    "filepath": os.path.join(self.tmp, "vse_bool.blend"),
                    "make_relative": "false",
                },
            ),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.call("vse_edit", {"action": "setup", "scene_name": "VSE_ResetBool", "reset": "false"}),
            "INVALID_PARAMS",
        )

    def test_boolean_false_values_are_honored(self):
        res = self.assert_ok(
            self.call("scene_read", {"include_objects": False, "include_materials": False, "include_collections": False})
        )
        self.assertNotIn("objects", res)
        self.assertNotIn("materials", res)
        self.assertNotIn("collections", res)

        col = bpy.data.collections.new("KeepCol")
        bpy.context.scene.collection.children.link(col)
        obj = bpy.data.objects.new("KeepObj", bpy.data.meshes.new("KeepObjMesh"))
        col.objects.link(obj)
        self.assert_ok(self.call("collection_crud", {"action": "delete", "name": "KeepCol", "delete_objects": False}))
        self.assertIn("KeepObj", bpy.data.objects)

        img_path = os.path.join(self.tmp, "img_false.png")
        with open(img_path, "wb") as fh:
            fh.write(PNG_1X1)
        self.assert_ok(self.call("vse_edit", {"action": "setup", "scene_name": "VSE_False"}))
        self.assert_ok(
            self.call(
                "vse_edit",
                {
                    "action": "subtitle",
                    "scene_name": "VSE_False",
                    "items": [{"text": "hi", "name": "SubFalse", "box": False, "shadow": False, "outline": False}],
                },
            )
        )
        self.assert_ok(
            self.call(
                "vse_edit",
                {
                    "action": "add_media",
                    "scene_name": "VSE_False",
                    "items": [{"filepath": img_path, "name": "ImgFalse"}],
                },
            )
        )
        self.assert_ok(
            self.call("vse_edit", {"action": "trim", "scene_name": "VSE_False", "strip_name": "ImgFalse", "mute": False})
        )
        timeline = self.assert_ok(self.call("vse_edit", {"action": "timeline", "scene_name": "VSE_False"}))
        sub = next(s for s in timeline["strips"] if s["name"] == "SubFalse")
        self.assertFalse(sub["use_box"])
        img = next(s for s in timeline["strips"] if s["name"] == "ImgFalse")
        self.assertFalse(img["mute"])

        self.bridge.start_test_job("dummy", {"ticks": 0}, lambda _job: False)
        self.assert_err(
            self.call(
                "render_capture",
                {"mode": "job_force_release", "force": False, "ttl_seconds": 999},
            ),
            "BUSY_JOB",
        )


class TestUnit2BoundaryFixes(AuditBoundaryFixesBase):
    def test_f3_bump_only_material_assign_uses_box_fallback(self):
        png = os.path.join(self.tmp, "bump.png")
        with open(png, "wb") as fh:
            fh.write(PNG_1X1)
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "BumpCube"}))
        obj = bpy.data.objects["BumpCube"]
        for d in obj.data.uv_layers.active.data:
            d.uv = (0.0, 0.0)
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "BumpOnly", "bump_texture": png}))
        res = self.assert_ok(
            self.call("material_crud", {"action": "assign", "name": "BumpOnly", "object_name": "BumpCube"})
        )
        self.assertTrue(res["uv_fallback_used"], res)
        mat = bpy.data.materials["BumpOnly"]
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
        self.assertEqual(len(tex_nodes), 1)
        self.assertEqual(tex_nodes[0].projection, "BOX")
        self.assertTrue(any(n.type == "BUMP" for n in mat.node_tree.nodes))

    def test_f4_slot_index_validation(self):
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "SlotCube"}))
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "SlotMat"}))
        for good in (0, 1):
            self.assert_ok(
                self.call("material_crud", {"action": "assign", "name": "SlotMat", "object_name": "SlotCube", "slot_index": good})
            )
        for bad in (-1, 1025, 1000000, "x", 1.5, True, None):
            self.assert_err(
                self.call("material_crud", {"action": "assign", "name": "SlotMat", "object_name": "SlotCube", "slot_index": bad}),
                "INVALID_PARAMS",
            )

    def test_f5_material_required_fields_and_colors(self):
        for params in (
            {"action": "create"},
            {"action": "create", "name": ""},
            {"action": "create", "name": 5},
            {"action": "update"},
            {"action": "delete"},
            {"action": "assign", "name": "M"},
            {"action": "assign", "object_name": "Cube"},
            {"action": "assign", "name": "M", "object_name": ""},
        ):
            self.assert_err(self.call("material_crud", params), "INVALID_PARAMS")
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "ValidMat"}))
        for key, val in (
            ("base_color", [1, 2]),
            ("base_color", ["a", 0, 0, 1]),
            ("base_color", [0, 0, 0, 1, 1]),
            ("base_color", 5),
            ("emission_color", [1, 2]),
            ("emission_color", ["a", 0, 0, 1]),
        ):
            self.assert_err(
                self.call("material_crud", {"action": "create", "name": "BadMat", key: val}),
                "INVALID_PARAMS",
            )
            self.assert_err(
                self.call("material_crud", {"action": "update", "name": "ValidMat", key: val}),
                "INVALID_PARAMS",
            )
        self.assert_ok(
            self.call("material_crud", {"action": "create", "name": "RgbMat", "base_color": [0.25, 0.5, 0.75]})
        )
        self.assert_ok(
            self.call(
                "material_crud",
                {"action": "create", "name": "RgbaMat", "base_color": [1, 0, 0, 1], "emission_color": [0, 1, 0, 1]},
            )
        )

    def test_f5_camera_object_modifier_required_fields_and_shapes(self):
        for params in (
            {"action": "set_keyframe"},
            {"action": "set_keyframe", "object_name": "Camera"},
            {"action": "set_keyframe", "object_name": "Camera", "data_path": "location"},
            {"action": "set_keyframe", "object_name": 5, "data_path": "location", "frame": 1},
            {"action": "set_keyframe", "object_name": "Camera", "data_path": 5, "frame": 1},
            {"action": "set_keyframe", "object_name": "Camera", "data_path": "location", "frame": "1"},
            {"action": "set_keyframe", "object_name": "Camera", "data_path": "location", "frame": 1.5},
            {"action": "delete_keyframe"},
            {"action": "delete_keyframe", "object_name": "Camera", "data_path": "location"},
            {"action": "delete_keyframe", "object_name": "Camera", "frame": 1},
            {"action": "list_keyframes"},
        ):
            self.assert_err(self.call("camera_timeline", params), "INVALID_PARAMS")
        for params in (
            {"kind": "MESH", "location": [1, 2]},
            {"kind": "MESH", "location": ["a", 1, 2]},
            {"kind": "MESH", "rotation_deg": [1]},
            {"kind": "MESH", "scale": [1, 2, 3, 4]},
            {"kind": "MESH", "scale": [1, 2, True]},
            {"kind": "MESH", "location": "x"},
        ):
            self.assert_err(self.call("object_create", params), "INVALID_PARAMS")
        self.assert_ok(
            self.call(
                "object_create",
                {"kind": "MESH", "name": "GoodShape", "location": [1, 2, 3], "rotation_deg": [0, 0, 0], "scale": [1, 1, 1]},
            )
        )
        for params in (
            {"action": "create", "object_name": "Cube"},
            {"action": "create", "object_name": "Cube", "modifier_type": ""},
            {"action": "create", "object_name": "Cube", "modifier_type": 5},
            {"action": "update", "object_name": "Cube"},
            {"action": "apply", "object_name": "Cube"},
            {"action": "delete", "object_name": "Cube"},
            {"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": 5},
            {"action": "update", "object_name": "Cube", "modifier_name": "Sub", "settings": "x"},
            {"action": "read", "object_name": "Cube", "settings": []},
            {"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": None},
        ):
            self.assert_err(self.call("modifier_crud", params), "INVALID_PARAMS")
        self.assert_ok(
            self.call(
                "modifier_crud",
                {"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": {"levels": 1}},
            )
        )

    def test_f5_render_capture_and_scene_update_settings(self):
        out = os.path.join(self.tmp, "f5_render_out")
        base = {"mode": "camera", "camera_name": "Camera", "passes": [], "output_dir": out}
        for extra in (
            {"passes": 5},
            {"passes": "beauty"},
            {"passes": [5]},
            {"passes": ["bogus"]},
            {"mask_mode": 5},
            {"mask_mode": "bogus"},
            {"depth_range": "x"},
            {"depth_range": [1]},
            {"depth_range": [1, 2, 3]},
            {"depth_range": ["a", 2]},
            {"depth_range": [0, 10]},
            {"depth_range": [-1, 5]},
            {"depth_range": [10, 1]},
            {"depth_range": [True, 2]},
            {"samples": 0},
            {"samples": -1},
            {"samples": 1.5},
            {"samples": "2"},
            {"samples": True},
        ):
            args = dict(base)
            args.update(extra)
            self.assert_err(self.call("render_capture", args), "INVALID_PARAMS")
        for ttl in ("abc", -1, True, None):
            self.assert_err(
                self.call("render_capture", {"mode": "job_force_release", "ttl_seconds": ttl}),
                "INVALID_PARAMS",
            )
        png = os.path.join(self.tmp, "hdri.png")
        with open(png, "wb") as fh:
            fh.write(PNG_1X1)
        self.assert_err(
            self.call(
                "scene_manage",
                {"action": "update_settings", "world_hdri_path": png, "hdri_rotation_z_deg": "abc"},
            ),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.call(
                "scene_manage",
                {"action": "update_settings", "world_hdri_path": os.path.join(self.tmp, "missing_hdri.png")},
            ),
            "NOT_FOUND",
        )
        for extra in (
            {"render_engine": "BOGUS"},
            {"render_engine": 5},
            {"samples": 0},
            {"samples": "2"},
            {"resolution_x": 0},
            {"resolution_x": "x"},
            {"resolution_y": 0},
            {"resolution_percentage": 0},
            {"resolution_percentage": 1001},
            {"resolution_percentage": "x"},
        ):
            args = {"action": "update_settings"}
            args.update(extra)
            self.assert_err(self.call("scene_manage", args), "INVALID_PARAMS")
        good = self.assert_ok(
            self.call(
                "scene_manage",
                {
                    "action": "update_settings",
                    "render_engine": "BLENDER_EEVEE",
                    "samples": 2,
                    "resolution_x": 160,
                    "resolution_y": 90,
                    "resolution_percentage": 50,
                    "hdri_rotation_z_deg": 45.5,
                },
            )
        )
        self.assertEqual(good["render_engine"], "BLENDER_EEVEE")
        self.assertEqual(bpy.context.scene.render.resolution_percentage, 50)

    def test_f5_armature_bone_margin_validation(self):
        for bad in ("abc", -0.1, True, None):
            self.assert_err(
                self.call("armature_pose", {"action": "project_joints_2d", "bone_margin": bad}),
                "INVALID_PARAMS",
            )
        for good in (0.0, 0.25, 5.0):
            self.assert_ok(
                self.call("armature_pose", {"action": "project_joints_2d", "bone_margin": good})
            )

    def test_f6_enum_and_range_guards(self):
        out = os.path.join(self.tmp, "f6_out")
        for bad in ("BOGUS", "workbench", 5, None):
            self.assert_err(
                self.call(
                    "render_capture",
                    {"mode": "camera", "camera_name": "Camera", "passes": [], "engine": bad, "output_dir": out},
                ),
                "INVALID_PARAMS",
            )
        self.assert_ok(
            self.call(
                "render_capture",
                {"mode": "camera", "camera_name": "Camera", "passes": [], "engine": "BLENDER_WORKBENCH", "output_dir": out},
            )
        )
        for bad in ("bogus", "Standing", 5, None):
            self.assert_err(
                self.call("armature_pose", {"action": "create_humanoid", "name": "PoseHero", "pose_preset": bad}),
                "INVALID_PARAMS",
            )
        self.assert_ok(
            self.call("armature_pose", {"action": "create_humanoid", "name": "GoodPoseHero", "pose_preset": "standing"})
        )
        for bad in ("bogus", "Realistic", 5, None):
            self.assert_err(
                self.call("armature_pose", {"action": "create_humanoid", "name": "PropHero", "proportion_preset": bad}),
                "INVALID_PARAMS",
            )
        for bad in ("bogus", 5, None):
            self.assert_err(
                self.call("armature_pose", {"action": "mirror_pose", "armature_name": "GoodPoseHero_Rig", "side": bad}),
                "INVALID_PARAMS",
            )
        self.assert_ok(
            self.call("armature_pose", {"action": "mirror_pose", "armature_name": "GoodPoseHero_Rig", "side": "L_TO_R"})
        )
        for bad in ("bogus", "FULL", 5, None):
            self.assert_err(
                self.call("camera_timeline", {"action": "frame_shot", "camera_name": "Camera", "target_object": "Cube", "shot_size": bad}),
                "INVALID_PARAMS",
            )
        for bad in ("bogus", "linear", 5, None):
            self.assert_err(
                self.call(
                    "camera_timeline",
                    {"action": "animate_camera", "camera_name": "Camera", "motion": "dolly", "easing": bad, "start_frame": 1, "end_frame": 2},
                ),
                "INVALID_PARAMS",
            )
        for bad in (0, -1, 241, 1.5, "24", True, None):
            self.assert_err(
                self.call("camera_timeline", {"action": "set_timeline", "fps": bad}),
                "INVALID_PARAMS",
            )
        self.assert_ok(self.call("camera_timeline", {"action": "set_timeline", "fps": 24}))
        self.assert_ok(self.call("vse_edit", {"action": "setup", "scene_name": "VSE_F6"}))
        for bad in (0, 129, -1, "x", 1.5, True, None):
            self.assert_err(
                self.call(
                    "vse_edit",
                    {"action": "color", "scene_name": "VSE_F6", "all_strips": True, "tint": [1, 1, 1], "channel": bad},
                ),
                "INVALID_PARAMS",
            )
        self.assert_ok(
            self.call(
                "vse_edit",
                {"action": "color", "scene_name": "VSE_F6", "all_strips": True, "tint": [1, 1, 1], "channel": 5},
            )
        )
        for key_idx, key in enumerate(("location_x", "location_y")):
            for bad in (0.01, 0.99, "abc"):
                self.assert_err(
                    self.call(
                        "vse_edit",
                        {"action": "subtitle", "scene_name": "VSE_F6", "items": [{"text": "x", key: bad}]},
                    ),
                    "INVALID_PARAMS",
                )
            for idx, good in enumerate((0.02, 0.98)):
                self.assert_ok(
                    self.call(
                        "vse_edit",
                        {
                            "action": "subtitle",
                            "scene_name": "VSE_F6",
                            "items": [{"text": "x", "name": f"Sub_{key}_{idx}", "channel": 10 + key_idx * 2 + idx, key: good}],
                        },
                    )
                )

    def test_stage_c_render_vse_and_output_dir_boundaries(self):
        for bad in (123, True, [], {}, None):
            self.assert_err(
                self.call("render_capture", {"mode": "camera", "output_dir": bad}),
                "INVALID_PARAMS",
            )
        out = os.path.join(self.tmp, "stage_c_bad_mode")
        self.assert_err(
            self.call("render_capture", {"mode": "BOGUS", "output_dir": out}),
            "INVALID_PARAMS",
        )
        self.assertFalse(os.path.exists(out), "output_dir created before mode validation")
        self.assert_err(
            self.call("vse_edit", {"action": "setup", "scene_name": "StageCFps", "fps": 0}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.call("vse_edit", {"action": "setup", "scene_name": "StageCResPct", "resolution_percentage": 0}),
            "INVALID_PARAMS",
        )
        self.assert_ok(
            self.call("vse_edit", {"action": "setup", "scene_name": "StageCVse", "resolution_percentage": 50})
        )
        self.assert_err(
            self.call(
                "vse_edit",
                {
                    "action": "color",
                    "scene_name": "StageCVse",
                    "all_strips": True,
                    "brightness": 1.0,
                    "tint": [2.0, 0.0, 0.0],
                },
            ),
            "INVALID_PARAMS",
        )

    def test_f6_render_capture_engine_honored_and_restored(self):
        from unittest import mock
        import bridge.render as bridge_render

        bpy.context.scene.render.engine = "BLENDER_EEVEE"
        captured = {}

        def spy(*args, **kwargs):
            captured["engine"] = args[8]
            return {"frame_files": {"beauty": "x.png"}, "traj": {}, "people_summary": [], "openpose_frame": None}

        out = os.path.join(self.tmp, "engine_out")
        with mock.patch.object(bridge_render, "_render_frame_passes", spy):
            self.assert_ok(
                self.call(
                    "render_capture",
                    {
                        "mode": "camera",
                        "camera_name": "Camera",
                        "passes": ["beauty"],
                        "engine": "BLENDER_WORKBENCH",
                        "output_dir": out,
                    },
                )
            )
        self.assertEqual(captured.get("engine"), "BLENDER_WORKBENCH")
        self.assertEqual(bpy.context.scene.render.engine, "BLENDER_EEVEE")


class TestReviewRegressionFixes(AuditBoundaryFixesBase):
    def test_set_ik_invalid_use_tail_leaks_no_empty_or_constraint(self):
        rig = make_rig("IkLeakRig", "IkLeakBone")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_armature_pose(
                None,
                {
                    "action": "set_ik",
                    "armature_name": "IkLeakRig",
                    "bone_name": "IkLeakBone",
                    "target": [0, 0, 1],
                    "use_tail": "false",
                },
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("_mcp_ik_tgt_IkLeakBone", bpy.data.objects)
        self.assertEqual(
            [c for c in rig.pose.bones["IkLeakBone"].constraints if c.type == "IK"],
            [],
        )

    def test_vse_setup_atomicity_on_invalid_settings(self):
        img_path = os.path.join(self.tmp, "atomic.png")
        with open(img_path, "wb") as fh:
            fh.write(PNG_1X1)
        bmb.handle_vse_edit(
            None,
            {"action": "setup", "scene_name": "VseAtomic", "fps": 24, "frame_end": 48},
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "VseAtomic",
                "items": [{"filepath": img_path, "name": "KeepStrip"}],
            },
        )
        scene = bpy.data.scenes["VseAtomic"]
        before_fps = scene.render.fps
        before_names = sorted(s.name for s in scene.sequence_editor.strips)
        self.assertEqual(before_names, ["KeepStrip"])
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_vse_edit(
                None,
                {"action": "setup", "scene_name": "VseAtomic", "reset": True, "fps": 0},
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(sorted(s.name for s in scene.sequence_editor.strips), before_names)
        self.assertEqual(scene.render.fps, before_fps)
        with self.assertRaises(bmb.BridgeError) as ctx2:
            bmb.handle_vse_edit(
                None,
                {"action": "setup", "scene_name": "ShouldNotLeak", "fps": 0},
            )
        self.assertEqual(ctx2.exception.code, "INVALID_PARAMS")
        self.assertIsNone(bpy.data.scenes.get("ShouldNotLeak"))

    def test_python_explicit_none_rejected_for_boolean_and_vse_setup(self):
        cases = [
            ("scene_read.include_objects", bmb.handle_scene_read, {"include_objects": None}, None),
            (
                "vse_setup.reset",
                bmb.handle_vse_edit,
                {"action": "setup", "scene_name": "NoneReset", "reset": None},
                "NoneReset",
            ),
        ]
        for key in (
            "fps",
            "fps_base",
            "resolution_x",
            "resolution_y",
            "resolution_percentage",
            "frame_start",
            "frame_end",
        ):
            name = f"NoneVse_{key}"
            cases.append(
                (
                    f"vse_setup.{key}",
                    bmb.handle_vse_edit,
                    {"action": "setup", "scene_name": name, key: None},
                    name,
                )
            )
        for label, fn, params, scene_name in cases:
            with self.subTest(label=label):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    fn(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                if scene_name is not None:
                    self.assertIsNone(bpy.data.scenes.get(scene_name))

    def _assert_invalid_none(self, fn, params, label):
        with self.subTest(label=label):
            with self.assertRaises(bmb.BridgeError) as ctx:
                fn(None, params)
            self.assertEqual(ctx.exception.code, "INVALID_PARAMS", f"{label}: {ctx.exception.message}")

    def test_explicit_none_rejected_for_vse_typed_boundary_params(self):
        import math
        import struct
        import wave

        img_path = os.path.join(self.tmp, "none_img.png")
        with open(img_path, "wb") as fh:
            fh.write(PNG_1X1)
        wav_path = os.path.join(self.tmp, "none_tone.wav")
        rate = 8000
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(
                b"".join(
                    struct.pack("<h", int(3000 * math.sin(2.0 * math.pi * 440.0 * i / rate)))
                    for i in range(rate)
                )
            )
        bmb.handle_vse_edit(
            None,
            {
                "action": "setup",
                "scene_name": "NoneVSE",
                "fps": 12,
                "resolution_x": 160,
                "resolution_y": 90,
                "frame_start": 1,
                "frame_end": 24,
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "NoneVSE",
                "items": [{"filepath": img_path, "name": "Img", "timeline_start": 1}],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "add_media",
                "scene_name": "NoneVSE",
                "items": [{"filepath": img_path, "name": "Img2", "channel": 2, "timeline_start": 1}],
            },
        )
        bmb.handle_vse_edit(
            None,
            {
                "action": "audio",
                "scene_name": "NoneVSE",
                "items": [{"filepath": wav_path, "name": "Snd", "timeline_start": 1, "duration_frames": 6}],
            },
        )

        for key in (
            "mute",
            "channel",
            "timeline_start",
            "fit",
            "brightness",
            "saturation",
            "scale_x",
            "scale_y",
            "offset_x",
            "offset_y",
            "rotation_deg",
            "source_start_frame",
            "source_end_frame",
            "duration_frames",
        ):
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "trim", "scene_name": "NoneVSE", "strip_name": "Img", key: None},
                f"trim.{key}",
            )
        for key in ("fit", "scale_x", "scale_y", "offset_x", "offset_y", "rotation_deg", "brightness", "saturation"):
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "trim", "scene_name": "NoneVSE", "strip_name": "Snd", key: None},
                f"trim_sound.{key}",
            )
        strip = bpy.data.scenes["NoneVSE"].sequence_editor.strips["Img"]
        self.assertEqual(
            (int(strip.frame_final_start), int(strip.frame_final_duration), bool(strip.mute), int(strip.channel)),
            (1, 1, False, 1),
        )

        for key in ("brightness", "saturation", "tint", "tint_strength"):
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "color", "scene_name": "NoneVSE", "all_strips": True, key: None},
                f"color.{key}",
            )
        for extra, label in (
            ({"kind": "fade", "strip_name": "Img", "fade_in_frames": None}, "fade_in"),
            ({"kind": "fade", "strip_name": "Img", "fade_out_frames": None}, "fade_out"),
            ({"kind": "cross", "from_strip": "Img", "to_strip": "Img2", "overlap_frames": None}, "cross_overlap"),
            (
                {"kind": "cross", "from_strip": "Img", "to_strip": "Img2", "overlap_frames": 1, "channel": None},
                "cross_channel",
            ),
        ):
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "transition", "scene_name": "NoneVSE", **extra},
                f"transition.{label}",
            )

        for key in (
            "brightness",
            "saturation",
            "channel",
            "timeline_start",
            "fit",
            "scale_x",
            "offset_x",
            "rotation_deg",
            "fade_in_frames",
            "source_start_frame",
            "duration_frames",
        ):
            item = {"filepath": img_path, "name": f"BadMedia_{key}", "timeline_start": 1, key: None}
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "add_media", "scene_name": "NoneVSE", "items": [item]},
                f"add_media.{key}",
            )
            self.assertNotIn(f"BadMedia_{key}", bpy.data.scenes["NoneVSE"].sequence_editor.strips)

        for key in (
            "volume",
            "pan",
            "channel",
            "timeline_start",
            "fade_in_frames",
            "fade_out_frames",
            "trim_start_seconds",
            "trim_end_seconds",
            "duration_frames",
        ):
            item = {"filepath": wav_path, "name": f"BadAudio_{key}", "channel": 8, "timeline_start": 1, key: None}
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "audio", "scene_name": "NoneVSE", "items": [item]},
                f"audio.{key}",
            )
            self.assertNotIn(f"BadAudio_{key}", bpy.data.scenes["NoneVSE"].sequence_editor.strips)

        for key in (
            "channel",
            "timeline_start",
            "duration_frames",
            "font_size",
            "wrap_width",
            "box_margin",
            "line_spacing",
            "color",
            "box_color",
            "anchor_x",
            "anchor_y",
        ):
            item = {
                "text": "x",
                "name": f"BadSub_{key}",
                "timeline_start": 1,
                "duration_frames": 4,
                key: None,
            }
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {"action": "subtitle", "scene_name": "NoneVSE", "items": [item]},
                f"subtitle.{key}",
            )
            self.assertNotIn(f"BadSub_{key}", bpy.data.scenes["NoneVSE"].sequence_editor.strips)

        out = os.path.join(self.tmp, "none_render")
        for key in ("resolution_x", "resolution_y", "fps", "fps_base", "frame_start", "frame_end", "encoder"):
            self._assert_invalid_none(
                bmb.handle_vse_edit,
                {
                    "action": "render",
                    "scene_name": "NoneVSE",
                    "output_dir": out,
                    "frame_start": 1,
                    "frame_end": 2,
                    key: None,
                },
                f"render.{key}",
            )
        self.assertFalse(os.path.exists(out))

    def test_explicit_none_rejected_for_asset_object_material_render_rig_boundaries(self):
        glb = os.path.join(self.tmp, "empty.glb")
        with open(glb, "wb") as fh:
            fh.write(b"")
        self._assert_invalid_none(
            bmb.handle_scene_manage,
            {"action": "import_asset", "filepath": glb, "format": None},
            "import_asset.format",
        )
        self._assert_invalid_none(
            bmb.handle_scene_manage,
            {"action": "export_asset", "filepath": glb, "format": None},
            "export_asset.format",
        )
        blend = os.path.join(self.tmp, "asset_none.blend")
        for key in ("pivot", "asset_description", "asset_author", "asset_tags", "asset_catalog_id"):
            self._assert_invalid_none(
                bmb.handle_scene_manage,
                {"action": "save_asset_blend", "collection": "Collection", "filepath": blend, key: None},
                f"save_asset_blend.{key}",
            )
        for key in ("include_bounds", "collection"):
            self._assert_invalid_none(bmb.handle_object_read, {key: None}, f"object_read.{key}")
        for key in ("placements", "replace_with_collection"):
            self._assert_invalid_none(
                bmb.handle_object_update, {"name": "Cube", key: None}, f"object_update.{key}"
            )
        self._assert_invalid_none(
            bmb.handle_material_crud,
            {"action": "create", "name": "NoneUVMat", "uv_scale": None},
            "material_create.uv_scale",
        )
        self.assertNotIn("NoneUVMat", bpy.data.materials)
        bmb.handle_material_crud(None, {"action": "create", "name": "NoneUVMat2"})
        self._assert_invalid_none(
            bmb.handle_material_crud,
            {"action": "update", "name": "NoneUVMat2", "uv_scale": None},
            "material_update.uv_scale",
        )
        self._assert_invalid_none(
            bmb.handle_render_capture,
            {
                "mode": "camera",
                "camera_name": "NoSuchCam",
                "mask_groups": None,
                "output_dir": os.path.join(self.tmp, "none_mask"),
            },
            "render_capture.mask_groups",
        )
        make_rig("NoneBoneRig", "NoneBone")
        for key in ("bone_names", "bones"):
            self._assert_invalid_none(
                bmb.handle_armature_pose,
                {"action": "keyframe_pose", "armature_name": "NoneBoneRig", key: None},
                f"keyframe_pose.{key}",
            )

    def test_execute_bpy_direct_default_timeout_matches_rust_30s(self):
        from unittest import mock
        import bridge.transport as bridge_transport

        base = bridge_transport.time.monotonic()
        calls = {"n": 0}

        def fake_monotonic():
            calls["n"] += 1
            return base if calls["n"] == 1 else base + 20.0

        with mock.patch.object(bridge_transport.time, "monotonic", side_effect=fake_monotonic):
            res = bmb.handle_execute_bpy(None, {"code": "result = 42"})
        self.assertEqual(res["value"], 42)
        self._assert_invalid_none(
            bmb.handle_execute_bpy,
            {"code": "result = 1", "timeout_ms": None},
            "execute_bpy.timeout_ms",
        )

    def test_review_fix_parse_cargo_targets_fifo_alignment(self):
        import importlib.util
        from pathlib import Path

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "run_hammer_suite.py"
        spec = importlib.util.spec_from_file_location("run_hammer_suite_under_test", script_path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sample = "\n".join(
            [
                "     Running tests/a.rs (target/debug/deps/a-123)",
                "     Running tests/b.rs (target/debug/deps/b-456)",
                "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.01s",
                "test result: ok. 2 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.02s",
            ]
        )
        parsed = module.parse_cargo_targets(sample)
        self.assertEqual([t["target"] for t in parsed], ["tests/a.rs", "tests/b.rs"])
        self.assertEqual([t["passed"] for t in parsed], [1, 2])

    def test_review_fix_structure_check_portable_path(self):
        import importlib.util
        from pathlib import Path

        script_path = Path(__file__).resolve().parents[2] / "scripts" / "run_hammer_suite.py"
        sentinel = os.path.join(self.tmp, "custom_check_structure.py")
        old = os.environ.get("REFACTOR_VERIFY_SCRIPT")
        os.environ["REFACTOR_VERIFY_SCRIPT"] = sentinel
        try:
            spec = importlib.util.spec_from_file_location("run_hammer_suite_path_test", script_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        finally:
            if old is None:
                os.environ.pop("REFACTOR_VERIFY_SCRIPT", None)
            else:
                os.environ["REFACTOR_VERIFY_SCRIPT"] = old
        self.assertEqual(module.STRUCTURE_CHECK, Path(sentinel))


class TestWave4AuditFixes(AuditBoundaryFixesBase):
    def test_f2_execute_bpy_timeout_bypass_hardened(self):
        import bridge.transport as bridge_transport

        for label, code in (
            ("trace_off", "import sys, time\nsys.settrace(None)\ntime.sleep(0.25)\nresult='bypassed'"),
            ("sleep", "import time\ntime.sleep(0.25)\nresult='done'"),
            ("loop", "while True:\n    pass"),
        ):
            started = time.monotonic()
            with self.subTest(label=label):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_execute_bpy(None, {"code": code, "timeout_ms": 100})
                self.assertEqual(ctx.exception.code, "TIMEOUT")
                self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(bmb.handle_execute_bpy(None, {"code": "result = 42"})["value"], 42)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_execute_bpy(None, {"code": 123})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertIsNotNone(bridge_transport._SET_ASYNC_EXC)

    def test_f3_non_finite_direct_handler_and_json_safe(self):
        obj = bpy.data.objects["Cube"]
        obj.location = (0.0, 0.0, 0.0)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_object_update(None, {"name": "Cube", "location": [float("nan"), 0.0, 0.0]})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual([float(v) for v in obj.location], [0.0, 0.0, 0.0])
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_material_crud(None, {"action": "create", "name": "NanMat", "metallic": float("inf")})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("NanMat", bpy.data.materials)
        for val in (float("nan"), float("inf"), float("-inf")):
            encoded = json.dumps(bmb.to_json_safe(val), allow_nan=False)
            self.assertIsInstance(encoded, str)

    def test_f5_material_update_atomicity_and_texture_prevalidation(self):
        bmb.handle_material_crud(None, {"action": "create", "name": "Wave4Mat", "base_color": [1, 0, 0]})
        mat = bpy.data.materials["Wave4Mat"]
        mat.use_nodes = True
        mat.node_tree.nodes.clear()
        marker = mat.node_tree.nodes.new("ShaderNodeValue")
        marker.name = "MARKER_KEEP"
        before = [n.name for n in mat.node_tree.nodes]
        missing = os.path.join(self.tmp, "missing_wave4_tex.png")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_material_crud(None, {"action": "update", "name": "Wave4Mat", "base_color_texture": missing})
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertEqual([n.name for n in mat.node_tree.nodes], before)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_material_crud(
                None,
                {"action": "update", "name": "Wave4Mat", "normal_texture": os.path.join(self.tmp, "..", "..", "outside.png")},
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual([n.name for n in mat.node_tree.nodes], before)
        images_before = set(bpy.data.images.keys())
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_material_crud(None, {"action": "create", "name": "Wave4Missing", "base_color_texture": missing})
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertNotIn("Wave4Missing", bpy.data.materials)
        self.assertEqual(set(bpy.data.images.keys()) - images_before, set())
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_material_crud(None, {"action": "create", "name": "Wave4Nan", "metallic": float("nan")})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertNotIn("Wave4Nan", bpy.data.materials)

    def test_f6_create_humanoid_atomicity(self):
        before_objs = set(bpy.data.objects.keys())
        before_cols = set(bpy.data.collections.keys())
        before_mats = set(bpy.data.materials.keys())
        before_arms = set(bpy.data.armatures.keys())
        before_meshes = set(bpy.data.meshes.keys())
        for params in (
            {"action": "create_humanoid", "name": "BadColorHero", "color": [1, 2]},
            {"action": "create_humanoid", "name": "BadLocHero", "location": [1, 2]},
            {"action": "create_humanoid", "name": "BadRotHero", "rotation_deg": [1, 2, 3, 4]},
        ):
            with self.subTest(params=params):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_armature_pose(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(set(bpy.data.objects.keys()), before_objs)
        self.assertEqual(set(bpy.data.collections.keys()), before_cols)
        self.assertEqual(set(bpy.data.materials.keys()), before_mats)
        self.assertEqual(set(bpy.data.armatures.keys()), before_arms)
        self.assertEqual(set(bpy.data.meshes.keys()), before_meshes)

        rig_data = bpy.data.armatures.new("DupHero_Rig_Data")
        dup_obj = bpy.data.objects.new("DupHero_Rig", rig_data)
        bpy.context.scene.collection.objects.link(dup_obj)
        cols_before = set(bpy.data.collections.keys())
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "DupHero"})
        self.assertEqual(ctx.exception.code, "ALREADY_EXISTS")
        self.assertEqual(set(bpy.data.collections.keys()), cols_before)

    def test_f7_update_settings_prevalidates_before_mutation(self):
        sc = bpy.context.scene
        sc.render.engine = "BLENDER_EEVEE"
        sc.view_settings.view_transform = "AgX"
        sc.render.resolution_x = 1920
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_scene_manage(
                None,
                {
                    "action": "update_settings",
                    "render_engine": "BLENDER_WORKBENCH",
                    "view_transform": "Standard",
                    "resolution_x": 128,
                    "video_preset": "bogus",
                },
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(sc.render.engine, "BLENDER_EEVEE")
        self.assertEqual(sc.view_settings.view_transform, "AgX")
        self.assertEqual(sc.render.resolution_x, 1920)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_scene_manage(None, {"action": "update_settings", "render_engine": "BLENDER_WORKBENCH", "render_aa": "bogus"})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(sc.render.engine, "BLENDER_EEVEE")

    def test_f8_object_create_and_update_prevalidate_before_mutation(self):
        before = set(bpy.data.objects.keys())
        for params in (
            {"kind": "MESH", "primitive": "CUBE", "name": "LeakCube", "look_at": [1, 2]},
            {"kind": "MESH", "primitive": "CUBE", "name": "LeakSnap", "snap_to": {"direction": [1, 2]}},
            {"kind": "MESH", "primitive": "CUBE", "name": "LeakSnap2", "snap_to": {"align_normal": "false"}},
            {"kind": "LIGHT", "name": "LeakLight", "light_type": "BOGUS"},
        ):
            with self.subTest(params=params):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_object_create(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(set(bpy.data.objects.keys()), before)

        obj = bpy.data.objects["Cube"]
        obj.rotation_mode = "XYZ"
        obj.location = (0.0, 0.0, 0.0)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_object_update(None, {"name": "Cube", "rotation_mode": "QUATERNION", "location": [1, 2]})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(obj.rotation_mode, "XYZ")
        self.assertEqual([float(v) for v in obj.location], [0.0, 0.0, 0.0])
        for snap in ({"align_normal": "false"}, {"mode": "BOGUS"}, {"direction": [0, 0, 0]}):
            with self.subTest(snap=snap):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_object_update(None, {"name": "Cube", "location": [7, 0, 0], "snap_to": snap})
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual([float(v) for v in obj.location], [0.0, 0.0, 0.0])

    def test_f9_modifier_crud_prevalidation_and_rollback(self):
        obj = bpy.data.objects["Cube"]
        for params in (
            {"action": "create", "object_name": "Cube", "modifier_type": "BOGUS"},
            {"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": {"levels": "not-an-int"}},
            {"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": {"no_such_prop": 1}},
        ):
            with self.subTest(params=params):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_modifier_crud(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual([m.name for m in obj.modifiers], [])
        bmb.handle_modifier_crud(
            None, {"action": "create", "object_name": "Cube", "modifier_name": "Sub", "modifier_type": "SUBSURF", "settings": {"levels": 1}}
        )
        mod = obj.modifiers["Sub"]
        for settings in ({"levels": "bad"}, {"levels": 2, "no_such_prop": 1}):
            with self.subTest(settings=settings):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_modifier_crud(None, {"action": "update", "object_name": "Cube", "modifier_name": "Sub", "settings": settings})
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual(mod.levels, 1)

    def test_f10_camera_timeline_validation_and_atomicity(self):
        sc = bpy.context.scene
        sc.frame_start, sc.frame_end = 1, 250
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_camera_timeline(None, {"action": "aim_camera", "camera_name": "Camera"})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        for params in (
            {"action": "set_timeline", "frame_start": 5, "frame_end": 10**20},
            {"action": "set_timeline", "frame_start": 5, "frame_current": -10**20},
        ):
            with self.subTest(params=params):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_camera_timeline(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual((sc.frame_start, sc.frame_end), (1, 250))
        cam = bpy.data.objects["Camera"]
        cam.location = (0.0, 0.0, 0.0)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "Camera", "data_path": "not_a_real_path", "frame": 1, "value": 5})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "Camera", "data_path": "location", "frame": 1, "value": [1, 2]})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual([float(v) for v in cam.location], [0.0, 0.0, 0.0])
        ok = bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "Camera", "data_path": "location", "frame": 1, "value": [1, 2, 3]})
        self.assertTrue(ok["inserted"])

    def test_f11_render_capture_prevalidation_no_output_dir(self):
        cases = [
            ("camera_not_found", {"mode": "camera", "camera_name": "NoSuchCam", "passes": []}, "NOT_FOUND"),
            ("quad_bad_target", {"mode": "quad_view", "target": [1, 2]}, "INVALID_PARAMS"),
            ("storyboard_bad_frame", {"mode": "storyboard", "cuts": [{"frame": "abc", "camera": "Camera"}]}, "INVALID_PARAMS"),
            ("storyboard_bad_camera", {"mode": "storyboard", "cuts": [{"frame": 1, "camera": "Cube"}]}, "INVALID_PARAMS"),
            ("mockvideo_empty_range", {"mode": "mock_video", "frame_start": 10, "frame_end": 5}, "INVALID_PARAMS"),
            ("sequence_empty_range", {"mode": "sequence", "frame_start": 10, "frame_end": 5}, "INVALID_PARAMS"),
            ("sequence_bad_camera", {"mode": "sequence", "camera_name": "NoSuchCam", "frame_start": 1, "frame_end": 1}, "NOT_FOUND"),
        ]
        for label, extra, code in cases:
            with self.subTest(label=label):
                out = os.path.join(self.tmp, f"wave4_out_{label}")
                params = dict(extra)
                params["output_dir"] = out
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_render_capture(None, params)
                self.assertEqual(ctx.exception.code, code)
                self.assertFalse(os.path.exists(out), f"output_dir created for {label}")

    def test_f12_vse_add_media_fast_missing_frames(self):
        seq_dir = os.path.join(self.tmp, "seqperf")
        os.makedirs(seq_dir, exist_ok=True)
        img = os.path.join(seq_dir, "seq_0001.png")
        with open(img, "wb") as fh:
            fh.write(PNG_1X1)
        bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "Wave4Perf", "fps": 12, "resolution_x": 160, "resolution_y": 90})
        started = time.monotonic()
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_vse_edit(
                None,
                {
                    "action": "add_media",
                    "scene_name": "Wave4Perf",
                    "items": [
                        {"filepath": img, "name": "BigSeq", "kind": "image_sequence", "frame_count": 200000, "timeline_start": 1}
                    ],
                },
            )
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, "NOT_FOUND")
        self.assertLess(elapsed, 0.5, f"200k frame scan took {elapsed:.3f}s")
        self.assertEqual((ctx.exception.details or {}).get("missing", [None])[0], "seq_0002.png")

    def test_f14_direct_boundary_prevalidation(self):
        bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "Wave4NullVSE", "fps": 12, "resolution_x": 160, "resolution_y": 90})
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_vse_edit(None, {"action": "timeline", "scene_name": None})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

        col = bpy.data.collections.new("OrigCol")
        bpy.context.scene.collection.children.link(col)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_collection_crud(
                None, {"action": "update", "name": "OrigCol", "new_name": "RenamedCol", "hide_viewport": "false"}
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertIn("OrigCol", bpy.data.collections)
        self.assertNotIn("RenamedCol", bpy.data.collections)

        nested = os.path.join(self.tmp, "newparent", "sub", "a.blend")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_scene_manage(None, {"action": "save_file", "filepath": nested, "use_save_compress": "false"})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertFalse(os.path.isdir(os.path.dirname(nested)))

        glb = os.path.join(self.tmp, "wave4_cube.glb")
        bmb.handle_scene_manage(None, {"action": "export_asset", "filepath": glb})
        before = set(bpy.data.objects.keys())
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_scene_manage(None, {"action": "import_asset", "filepath": glb, "unit_scale": "not-a-number"})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(set(bpy.data.objects.keys()), before)


class TestWave5AuditFixes(AuditBoundaryFixesBase):
    def test_wave5_material_update_non_finite_extra_preserves_node_tree(self):
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "Wave5Mat", "base_color": [1, 0, 0]}))
        mat = bpy.data.materials["Wave5Mat"]
        mat.use_nodes = True
        mat.node_tree.nodes.clear()
        marker = mat.node_tree.nodes.new("ShaderNodeValue")
        marker.name = "MARKER_KEEP"
        before = [n.name for n in mat.node_tree.nodes]
        for bad in (float("inf"), float("-inf"), float("nan")):
            with self.subTest(bad=bad):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_material_crud(None, {"action": "update", "name": "Wave5Mat", "extra": bad})
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual([n.name for n in mat.node_tree.nodes], before)
        resp = self.call("material_crud", {"action": "update", "name": "Wave5Mat", "extra": 1e309})
        self.assert_err(resp, "INVALID_PARAMS")
        self.assertEqual([n.name for n in mat.node_tree.nodes], before)

    def test_wave5_set_keyframe_restores_live_vector_snapshot(self):
        import mathutils
        from unittest import mock
        import bridge.camera as bridge_camera

        class _LiveLocProxy:
            def __init__(self):
                self._vec = mathutils.Vector((0.25, 0.5, 0.75))
                self.name = "LiveLocProxy"

            @property
            def location(self):
                return self._vec

            @location.setter
            def location(self, val):
                self._vec[:] = val

            def path_resolve(self, path):
                return self.location if path == "location" else self

            def keyframe_insert(self, data_path, frame):
                raise RuntimeError("unanimatable RNA path")

        proxy = _LiveLocProxy()
        with mock.patch.object(bridge_camera, "_resolve_key_target_and_path", return_value=(proxy, "location")):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb.handle_camera_timeline(
                    None,
                    {
                        "action": "set_keyframe",
                        "object_name": "Camera",
                        "data_path": "location",
                        "frame": 1,
                        "value": [9.0, 8.0, 7.0],
                    },
                )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(tuple(proxy.location), (0.25, 0.5, 0.75))

    def test_wave5_modifier_update_restores_live_rna_array_snapshot(self):
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "MirrorRollback"}))
        self.assert_ok(
            self.call(
                "modifier_crud",
                {"action": "create", "object_name": "MirrorRollback", "modifier_name": "Mir", "modifier_type": "MIRROR"},
            )
        )
        mod = bpy.data.objects["MirrorRollback"].modifiers["Mir"]
        self.assertEqual(list(mod.use_axis), [True, False, False])
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_modifier_crud(
                None,
                {
                    "action": "update",
                    "object_name": "MirrorRollback",
                    "modifier_name": "Mir",
                    "settings": {"use_axis": [False, True, False], "merge_threshold": "bad"},
                },
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(list(mod.use_axis), [True, False, False])

    def test_wave5_vse_image_sequence_case_insensitive_windows_matching(self):
        seq_dir = os.path.join(self.tmp, "mixedcase_seq")
        os.makedirs(seq_dir, exist_ok=True)
        for name in ("frame_0001.png", "frame_0002.PNG"):
            with open(os.path.join(seq_dir, name), "wb") as fh:
                fh.write(PNG_1X1)
        self.assert_ok(self.call("vse_edit", {"action": "setup", "scene_name": "Wave5VSE", "fps": 12, "resolution_x": 160, "resolution_y": 90}))
        res = self.assert_ok(
            self.call(
                "vse_edit",
                {
                    "action": "add_media",
                    "scene_name": "Wave5VSE",
                    "items": [
                        {
                            "filepath": os.path.join(seq_dir, "frame_0001.png"),
                            "name": "MixedSeq",
                            "kind": "image_sequence",
                            "frame_count": 2,
                            "timeline_start": 1,
                        }
                    ],
                },
            )
        )
        self.assertEqual(res["items"][0]["elements"], 2)

    def test_wave5_object_update_prevalidates_apply_transform_and_make_single_user(self):
        obj = bpy.data.objects["Cube"]
        obj.location = (0.0, 0.0, 0.0)
        for extra in (
            {"apply_transform": "false"},
            {"make_single_user": "false"},
            {"apply_transform": True, "make_single_user": "false"},
        ):
            params = {"name": "Cube", "location": [5.0, 0.0, 0.0]}
            params.update(extra)
            with self.subTest(extra=extra):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_object_update(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                self.assertEqual([float(v) for v in obj.location], [0.0, 0.0, 0.0])

    def test_wave5_object_create_rejects_null_subdivisions_and_non_string_names(self):
        before = set(bpy.data.objects.keys())
        for params in (
            {"kind": "MESH", "primitive": "GRID", "name": "NullSubdivGrid", "subdivisions": None},
            {"kind": "MESH", "primitive": "CUBE", "name": 123},
            {"kind": "MESH", "primitive": "CUBE", "name": "BadColObj", "collection": 123},
            {"kind": "MESH", "primitive": "CUBE", "name": "NoneColObj", "collection": None},
        ):
            with self.subTest(params=params):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_object_create(None, params)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(set(bpy.data.objects.keys()), before)

    def test_wave5_material_texture_explicit_null_and_type_rejected(self):
        bmb.handle_material_crud(None, {"action": "create", "name": "Wave5TexMat"})
        mat = bpy.data.materials["Wave5TexMat"]
        mat.use_nodes = True
        mat.node_tree.nodes.clear()
        marker = mat.node_tree.nodes.new("ShaderNodeValue")
        marker.name = "MARKER_KEEP"
        before = [n.name for n in mat.node_tree.nodes]
        for bad in (None, 123, True, "", "   "):
            for key in ("base_color_texture", "bump_texture"):
                with self.subTest(key=key, bad=bad):
                    with self.assertRaises(bmb.BridgeError) as ctx:
                        bmb.handle_material_crud(None, {"action": "update", "name": "Wave5TexMat", key: bad})
                    self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
                    self.assertEqual([n.name for n in mat.node_tree.nodes], before)
        mats_before = set(bpy.data.materials.keys())
        for bad in (None, 123, ""):
            with self.subTest(create_bad=bad):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.handle_material_crud(None, {"action": "create", "name": "Wave5BadTexMat", "base_color_texture": bad})
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(set(bpy.data.materials.keys()), mats_before)

    def test_wave5_security_trailing_dot_space_components_rejected(self):
        for bad in (
            os.path.join("scripts ", "addons.", "pwn.png"),
            os.path.join("scripts ", "addons", "pwn.py."),
            "evil.py.",
            "evil.py ",
            "a.blend.",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.validate_safe_path(bad)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS", ctx.exception.message)
        for bad in (
            os.path.join("config ", "x.blend"),
            os.path.join("scripts ", "addons.", "pwn.png"),
            "startup.blend.",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(bmb.BridgeError) as ctx:
                    bmb.validate_safe_blend_path(bad)
                self.assertEqual(ctx.exception.code, "INVALID_PARAMS", ctx.exception.message)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.validate_safe_path(os.path.join(self.tmp, "scripts", "addons", "pwn.png"))
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.validate_safe_blend_path(os.path.join(self.tmp, "Blender Foundation", "Blender", "5.2", "config", "x.blend"))
        self.assertEqual(ctx.exception.code, "UNAUTHORIZED")


class TestWave6AuditFixes(AuditBoundaryFixesBase):
    def _make_mirror_with_empty(self):
        empty = bpy.data.objects.new("Wave6MirrorEmpty", None)
        bpy.context.scene.collection.objects.link(empty)
        mesh = bpy.data.meshes.new("Wave6MirrorMesh")
        obj = bpy.data.objects.new("Wave6MirrorObj", mesh)
        bpy.context.scene.collection.objects.link(obj)
        mod = obj.modifiers.new(name="Mir", type="MIRROR")
        mod.mirror_object = empty
        return obj, mod, empty

    def test_wave6_modifier_update_clears_id_pointer_without_orphan_clone(self):
        obj, mod, _original_empty = self._make_mirror_with_empty()
        count_before = len(bpy.data.objects)
        result = bmb.handle_modifier_crud(
            None,
            {
                "action": "update",
                "object_name": obj.name,
                "modifier_name": mod.name,
                "settings": {"mirror_object": None},
            },
        )
        self.assertEqual(result["modifier"], mod.name)
        self.assertIsNone(mod.mirror_object)
        self.assertEqual(len(bpy.data.objects), count_before)

    def test_wave6_modifier_update_restores_original_id_pointer_identity_on_rollback(self):
        obj, mod, original_empty = self._make_mirror_with_empty()
        count_before = len(bpy.data.objects)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_modifier_crud(
                None,
                {
                    "action": "update",
                    "object_name": obj.name,
                    "modifier_name": mod.name,
                    "settings": {"mirror_object": None, "merge_threshold": "bad"},
                },
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(len(bpy.data.objects), count_before)
        self.assertIs(mod.mirror_object, original_empty)

    def test_wave6_set_keyframe_restores_original_parent_identity_on_rollback(self):
        original_parent = bpy.data.objects.new("Wave6Parent", None)
        bpy.context.scene.collection.objects.link(original_parent)
        child = bpy.data.objects.new("Wave6Child", None)
        bpy.context.scene.collection.objects.link(child)
        child.parent = original_parent
        count_before = len(bpy.data.objects)
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_camera_timeline(
                None,
                {
                    "action": "set_keyframe",
                    "object_name": child.name,
                    "data_path": "parent",
                    "frame": 1,
                    "value": None,
                },
            )
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertEqual(len(bpy.data.objects), count_before)
        self.assertIs(child.parent, original_parent)

    def test_stage1_execute_bpy_long_sleep_times_out_promptly(self):
        # On Windows CPython 3.13 inside Blender, time.sleep(N) ignores PyThreadState_SetAsyncExc;
        # execute_bpy must interrupt a 5s sleep near timeout_ms (300ms) instead of hanging 5s.
        orig_allow = os.environ.get("BLENDER_ALLOW_EXEC_BPY")
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        try:
            started = time.monotonic()
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb.handle_execute_bpy(
                    None,
                    {
                        "code": "import sys, time\nsys.settrace(None)\ntime.sleep(5)\nresult = 'ESCAPED'",
                        "timeout_ms": 300,
                    },
                )
            elapsed = time.monotonic() - started
            self.assertEqual(ctx.exception.code, "TIMEOUT")
            self.assertLess(elapsed, 1.5, f"execute_bpy hung {elapsed:.2f}s on time.sleep(5) with 300ms timeout")
            # Confirm time.sleep was cleanly restored after execute_bpy returned.
            t_post = time.monotonic()
            time.sleep(0.05)
            self.assertGreaterEqual(time.monotonic() - t_post, 0.03)
        finally:
            if orig_allow is None:
                os.environ.pop("BLENDER_ALLOW_EXEC_BPY", None)
            else:
                os.environ["BLENDER_ALLOW_EXEC_BPY"] = orig_allow


class TestStage3ThermosFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=False)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_thermos3_"))
        self._old_roots = os.environ.get("BLENDER_MCP_ROOTS")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)

    def tearDown(self):
        if self._old_roots is None:
            os.environ.pop("BLENDER_MCP_ROOTS", None)
        else:
            os.environ["BLENDER_MCP_ROOTS"] = self._old_roots
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_p1_dos_device_names_rejected_and_sanitize_name_hardened(self):
        for bad in (
            "CON",
            "CON.png",
            "NUL.blend",
            "COM1.foo.png",
            os.path.join("LPT1", "a.png"),
            "CONIN$",
            "AUX.txt",
            "COM¹.png",
        ):
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb.validate_safe_path(str(self.tmp / bad))
            self.assertEqual(ctx.exception.code, "INVALID_PARAMS", f"expected reject for {bad}")
        self.assertEqual(bmb.sanitize_name(".."), "Object")
        self.assertEqual(bmb.sanitize_name("."), "Object")
        self.assertEqual(bmb.sanitize_name("hero."), "hero")
        self.assertEqual(bmb.sanitize_name("CON"), "_CON")

    def test_p1_start_bridge_bind_failure_does_not_poison_singleton(self):
        bmb.shutdown_singleton()
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]
        try:
            with self.assertRaises(OSError):
                bmb.start_bridge(host="127.0.0.1", port=busy_port, background_loop=False)
            self.assertIsNone(bmb.get_singleton(), "failed bind must never leave a poisoned singleton")
        finally:
            blocker.close()
            bmb.shutdown_singleton()

    def test_p1_parent_watchdog_detects_already_dead_pid(self):
        import subprocess
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait(timeout=10)
        wd = bmb.ParentWatchdog(proc.pid)
        try:
            self.assertFalse(wd.parent_alive(), "ParentWatchdog must detect an already-exited parent PID")
        finally:
            wd.close()

    def test_p2_execute_bpy_retained_sleep_reference_safe_after_exit(self):
        orig_allow = os.environ.get("BLENDER_ALLOW_EXEC_BPY")
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        try:
            res = bmb.handle_execute_bpy(
                None,
                {
                    "code": "from time import sleep\nbpy._mcp_test_retained_sleep = sleep\nresult = 'ok'",
                    "timeout_ms": 50,
                },
            )
            self.assertEqual(res["value"], "ok")
            time.sleep(0.08)
            retained = getattr(bpy, "_mcp_test_retained_sleep")
            retained(0.01)  # Must delegate to orig_sleep and NOT raise _ExecTimeout
        finally:
            if hasattr(bpy, "_mcp_test_retained_sleep"):
                delattr(bpy, "_mcp_test_retained_sleep")
            if orig_allow is None:
                os.environ.pop("BLENDER_ALLOW_EXEC_BPY", None)
            else:
                os.environ["BLENDER_ALLOW_EXEC_BPY"] = orig_allow

    def test_p2_material_non_mesh_assign_and_bump_normal_chain(self):
        # 1. Curve object has .data.materials but no uv_layers
        curve_data = bpy.data.curves.new("TestCurve", type="CURVE")
        curve_obj = bpy.data.objects.new("TestCurveObj", curve_data)
        bpy.context.scene.collection.objects.link(curve_obj)

        img_path = self.tmp / "tex.png"
        img = bpy.data.images.new("TmpTex", width=4, height=4)
        img.filepath_raw = str(img_path)
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)

        res_c = bmb.handle_material_crud(
            None,
            {
                "action": "create",
                "name": "DualNormalMat",
                "bump_texture": str(img_path),
                "normal_texture": str(img_path),
            },
        )
        mat = bpy.data.materials[res_c["name"]]
        bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        normal_links = list(bsdf.inputs["Normal"].links)
        self.assertEqual(len(normal_links), 1)
        self.assertEqual(normal_links[0].from_node.type, "BUMP")
        bump_normal_links = list(normal_links[0].from_node.inputs["Normal"].links)
        self.assertEqual(len(bump_normal_links), 1, "NormalMap must chain into Bump.Normal")
        self.assertEqual(bump_normal_links[0].from_node.type, "NORMAL_MAP")

        res_a = bmb.handle_material_crud(
            None,
            {"action": "assign", "name": mat.name, "object_name": curve_obj.name},
        )
        self.assertEqual(res_a["assigned"], mat.name)
        self.assertTrue(res_a["uv_fallback_used"])

    def test_p2_render_negative_frame_locator_and_job_mode_fast_fail(self):
        neg_dir = self.tmp / "neg_frames"
        neg_dir.mkdir()
        p_neg = neg_dir / "depth_-0001.png"
        p_pos = neg_dir / "depth_0001.png"
        p_neg.write_bytes(b"neg")
        p_pos.write_bytes(b"pos")
        located = bmb._locate_rendered_file(neg_dir, "depth", -1)
        self.assertEqual(Path(located), p_neg)

        unused_dir = self.tmp / "should_not_create"
        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_render_capture(None, {"mode": "job_status", "output_dir": str(unused_dir)})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")
        self.assertFalse(unused_dir.exists())

    def test_p3_collection_crud_update_reparents_and_rejects_cycles(self):
        bmb.handle_collection_crud(None, {"action": "create", "name": "ParentA"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "ParentB"})
        bmb.handle_collection_crud(None, {"action": "create", "name": "ChildCol", "parent": "ParentA"})
        self.assertIn("ChildCol", bpy.data.collections["ParentA"].children)

        bmb.handle_collection_crud(None, {"action": "update", "name": "ChildCol", "parent": "ParentB"})
        self.assertNotIn("ChildCol", bpy.data.collections["ParentA"].children)
        self.assertIn("ChildCol", bpy.data.collections["ParentB"].children)

        with self.assertRaises(bmb.BridgeError) as ctx:
            bmb.handle_collection_crud(None, {"action": "update", "name": "ParentB", "parent": "ChildCol"})
        self.assertEqual(ctx.exception.code, "INVALID_PARAMS")

    def test_p1_real_ntfs_dangling_junction_blocked_in_python_security(self):
        if sys.platform != "win32":
            self.skipTest("Windows-only NTFS junction test")
        import subprocess
        outside = Path(tempfile.mkdtemp(prefix="bmb_junc_outside_"))
        junc = self.tmp / "dangling_junc"
        try:
            proc = subprocess.run(
                ["cmd", "/C", "mklink", "/J", str(junc), str(outside)],
                capture_output=True,
                text=True,
            )
            if proc.returncode != 0:
                self.skipTest(f"mklink /J unavailable in current sandbox: {proc.stderr.strip()}")
            shutil.rmtree(outside)
            self.assertFalse(junc.exists())
            with self.assertRaises(bmb.BridgeError) as ctx:
                bmb.validate_safe_path(str(junc / "escape.png"))
            self.assertEqual(ctx.exception.code, "UNAUTHORIZED")
            with self.assertRaises(bmb.BridgeError) as ctx2:
                bmb.validate_safe_blend_path(str(junc / "escape.blend"))
            self.assertEqual(ctx2.exception.code, "UNAUTHORIZED")
        finally:
            if junc.is_symlink() or os.path.isjunction(junc):
                os.rmdir(junc)
            shutil.rmtree(outside, ignore_errors=True)


if __name__ == "__main__":
    loader = unittest.defaultTestLoader
    suite = unittest.TestSuite()
    suite.addTests(loader.loadTestsFromTestCase(TestStrictBooleanBoundary))
    suite.addTests(loader.loadTestsFromTestCase(TestUnit2BoundaryFixes))
    suite.addTests(loader.loadTestsFromTestCase(TestReviewRegressionFixes))
    suite.addTests(loader.loadTestsFromTestCase(TestWave4AuditFixes))
    suite.addTests(loader.loadTestsFromTestCase(TestWave5AuditFixes))
    suite.addTests(loader.loadTestsFromTestCase(TestWave6AuditFixes))
    suite.addTests(loader.loadTestsFromTestCase(TestStage3ThermosFixes))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
