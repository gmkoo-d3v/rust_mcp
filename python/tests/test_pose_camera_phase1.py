import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

import bpy
import mathutils
from bpy_extras.object_utils import world_to_camera_view

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 5.0) -> dict:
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
                sock.sendall(
                    (json.dumps({"id": "c1", "command": cmd, "params": params}) + "\n").encode("utf-8")
                )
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
        bridge.pump(20.0)
        time.sleep(0.005)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    return holder["resp"]


class TestPoseCameraPhase1(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_pose_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_ik_pose_space_bake_and_self_occlusion_exempt_projection(self):
        res_h = rpc_call(
            self.bridge,
            "armature_pose",
            {
                "action": "create_humanoid",
                "name": "Hero",
                "proportion_preset": "realistic",
                "pose_preset": "standing",
            },
        )
        self.assertTrue(res_h["ok"], res_h)
        self.assertIn("Char_Hero", bpy.data.collections)
        self.assertIn("Hero_Rig", bpy.data.objects)
        self.assertIn("Hero_Mesh", bpy.data.objects)

        target_pt = [0.32, -0.30, 1.32]
        res_ik = rpc_call(
            self.bridge,
            "armature_pose",
            {
                "action": "set_ik",
                "armature_name": "Hero_Rig",
                "bone_name": "hand.R",
                "target": target_pt,
                "chain_length": 3,
                "keep_constraint": False,
            },
        )
        self.assertTrue(res_ik["ok"], res_ik)
        rig = bpy.data.objects["Hero_Rig"]
        hand_r = rig.pose.bones["hand.R"]
        self.assertEqual(len([c for c in hand_r.constraints if c.type == "IK"]), 0)
        tail_world = rig.matrix_world @ hand_r.tail
        self.assertLess((tail_world - mathutils.Vector(target_pt)).length, 0.02)

        cam_res = rpc_call(
            self.bridge,
            "object_create",
            {"kind": "CAMERA", "name": "CamMain", "location": [0.0, -4.5, 1.1]},
        )
        self.assertTrue(cam_res["ok"], cam_res)
        bpy.context.scene.camera = bpy.data.objects["CamMain"]
        rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "aim_camera", "camera_name": "CamMain", "target": [0.0, 0.0, 1.0]},
        )

        proj1 = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "project_joints_2d", "camera_name": "CamMain", "format": "COCO18"},
        )
        self.assertTrue(proj1["ok"], proj1)
        people = proj1["result"]["people"]
        self.assertEqual(len(people), 1)
        by_name = {j["name"]: j for j in people[0]["joints"]}
        self.assertFalse(by_name["neck"]["occluded"])
        self.assertFalse(by_name["r_shoulder"]["occluded"])
        self.assertGreater(people[0]["in_frame_ratio"], 0.8)

        # Place external occluder wall between camera and Hero
        rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "OccluderWall",
                "location": [0.0, -1.5, 1.0],
                "scale": [3.0, 0.1, 3.0],
            },
        )
        proj2 = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "project_joints_2d", "camera_name": "CamMain", "format": "COCO18"},
        )
        self.assertTrue(proj2["ok"], proj2)
        by_name2 = {j["name"]: j for j in proj2["result"]["people"][0]["joints"]}
        self.assertTrue(by_name2["neck"]["occluded"])

    def test_quaternion_pose_and_layered_action_lens_keyframe(self):
        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "create_humanoid", "name": "Actor", "pose_preset": "t_pose"},
        )
        rig = bpy.data.objects["Actor_Rig"]
        self.assertEqual(rig.pose.bones["upper_arm.L"].rotation_mode, "QUATERNION")

        res_p = rpc_call(
            self.bridge,
            "armature_pose",
            {
                "action": "set_pose",
                "armature_name": "Actor_Rig",
                "bones": {"upper_arm.L": [45.0, 0.0, 20.0]},
            },
        )
        self.assertTrue(res_p["ok"], res_p)
        q_l = rig.pose.bones["upper_arm.L"].rotation_quaternion
        self.assertGreater(abs(1.0 - q_l.w), 0.05)

        res_m = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "mirror_pose", "armature_name": "Actor_Rig", "side": "L_TO_R"},
        )
        self.assertTrue(res_m["ok"], res_m)
        vec_l = (rig.pose.bones["upper_arm.L"].tail - rig.pose.bones["upper_arm.L"].head).normalized()
        vec_r = (rig.pose.bones["upper_arm.R"].tail - rig.pose.bones["upper_arm.R"].head).normalized()
        self.assertAlmostEqual(vec_l.x, -vec_r.x, places=3)
        self.assertAlmostEqual(vec_l.y, vec_r.y, places=3)
        self.assertAlmostEqual(vec_l.z, vec_r.z, places=3)

        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamKF", "location": [0, -5, 1.5]})
        cam = bpy.data.objects["CamKF"]
        for f, lens in [(1, 35.0), (10, 85.0)]:
            kr = rpc_call(
                self.bridge,
                "camera_timeline",
                {
                    "action": "set_keyframe",
                    "object_name": "CamKF",
                    "data_path": "lens",
                    "value": lens,
                    "frame": f,
                    "interpolation": "LINEAR",
                },
            )
            self.assertTrue(kr["ok"], kr)
        self.assertIsNotNone(cam.data.animation_data)
        self.assertIsNotNone(cam.data.animation_data.action_slot)

        lk = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "list_keyframes", "object_name": "CamKF"},
        )
        self.assertTrue(lk["ok"], lk)
        self.assertGreaterEqual(len(lk["result"]["keyframes"]), 2)

        dk = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "delete_keyframe", "object_name": "CamKF", "data_path": "lens", "frame": 10},
        )
        self.assertTrue(dk["ok"], dk)
        # 5-4: the delete must be real, not just an ok envelope.
        self.assertIs(dk["result"]["deleted"], True, dk)
        lk2 = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "list_keyframes", "object_name": "CamKF"},
        )
        self.assertTrue(lk2["ok"], lk2)
        lens_frames = sorted(
            kf["frame"] for kf in lk2["result"]["keyframes"] if kf["data_path"] == "lens"
        )
        self.assertNotIn(10.0, lens_frames)
        self.assertEqual(lens_frames, [1.0], "only the untouched lens key at frame 1 must remain")

    def test_frame_shot_persp_and_ortho(self):
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "TargetCube", "location": [1.0, 2.0, 0.5]},
        )
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "CAMERA", "name": "CamShot", "location": [1.0, -4.0, 0.5]},
        )
        cam = bpy.data.objects["CamShot"]
        bpy.context.scene.camera = cam

        fp = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "frame_shot",
                "camera_name": "CamShot",
                "target_object": "TargetCube",
                "shot_size": "full",
                "padding": 1.25,
            },
        )
        self.assertTrue(fp["ok"], fp)
        bpy.context.view_layer.update()
        cube = bpy.data.objects["TargetCube"]
        for corner in cube.bound_box:
            co = world_to_camera_view(bpy.context.scene, cam, cube.matrix_world @ mathutils.Vector(corner))
            self.assertTrue(0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0 and co.z > 0.0, f"out of frame: {co}")

        cam.data.type = "ORTHO"
        fo = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "frame_shot",
                "camera_name": "CamShot",
                "target_object": "TargetCube",
                "shot_size": "full",
            },
        )
        self.assertTrue(fo["ok"], fo)
        bpy.context.view_layer.update()
        # 5-4 (G16): ORTHO "full" must keep all 8 AABB corners inside the frame.
        for corner in cube.bound_box:
            co = world_to_camera_view(bpy.context.scene, cam, cube.matrix_world @ mathutils.Vector(corner))
            self.assertTrue(
                0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0 and co.z > 0.0,
                f"ORTHO full: corner out of frame: {co}",
            )

        fm = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "frame_shot",
                "camera_name": "CamShot",
                "target_object": "TargetCube",
                "shot_size": "medium",
            },
        )
        self.assertTrue(fm["ok"], fm)
        bpy.context.view_layer.update()
        center = world_to_camera_view(bpy.context.scene, cam, cube.matrix_world.translation)
        self.assertTrue(0.1 <= center.x <= 0.9 and 0.1 <= center.y <= 0.9)
        # "medium" keeps the upper ~58%: only the 4 top corners are guaranteed in frame.
        top_z = max((cube.matrix_world @ mathutils.Vector(c)).z for c in cube.bound_box)
        top = [
            cube.matrix_world @ mathutils.Vector(c)
            for c in cube.bound_box
            if abs((cube.matrix_world @ mathutils.Vector(c)).z - top_z) < 1e-6
        ]
        self.assertEqual(len(top), 4)
        for p in top:
            co = world_to_camera_view(bpy.context.scene, cam, p)
            self.assertTrue(
                0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0 and co.z > 0.0,
                f"ORTHO medium: top corner out of frame: {co}",
            )


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestPoseCameraPhase1)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
