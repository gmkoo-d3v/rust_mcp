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
from bpy_extras import anim_utils
import mathutils

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 10.0) -> dict:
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
        bridge.pump(25.0)
        time.sleep(0.005)
    t.join(timeout=1.0)
    if "exc" in err_holder:
        raise err_holder["exc"]
    return holder["resp"]


class TestDramaPhase2(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_p2_drama_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_keyframe_pose_inserts_layered_action_keys_for_all_bones(self):
        rpc_call(self.bridge, "armature_pose", {"action": "create_humanoid", "name": "Hero"})
        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "set_pose", "armature_name": "Hero_Rig", "bones": {"upper_arm.L": [30.0, 0.0, 0.0]}},
        )
        k1 = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "keyframe_pose", "armature_name": "Hero_Rig", "frame": 1, "interpolation": "LINEAR"},
        )
        self.assertTrue(k1["ok"], k1)

        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "set_pose", "armature_name": "Hero_Rig", "bones": {"upper_arm.L": [85.0, 0.0, 0.0]}},
        )
        k2 = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "keyframe_pose", "armature_name": "Hero_Rig", "frame": 15, "interpolation": "LINEAR"},
        )
        self.assertTrue(k2["ok"], k2)

        rig = bpy.data.objects["Hero_Rig"]
        self.assertIsNotNone(rig.animation_data)
        self.assertIsNotNone(rig.animation_data.action_slot)
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(rig.animation_data)
        self.assertIsNotNone(cb)
        arm_fcs = [fc for fc in cb.fcurves if fc.data_path == 'pose.bones["upper_arm.L"].rotation_quaternion']
        self.assertGreaterEqual(len(arm_fcs), 4)
        frames = {round(kp.co.x) for kp in arm_fcs[0].keyframe_points}
        self.assertEqual(frames, {1, 15})
        self.assertTrue(all(kp.interpolation == "LINEAR" for kp in arm_fcs[0].keyframe_points))

        # 5-5: whole-body keying: every pose bone has loc(3) + rot(3|4) + scale(3) curves keyed at 1 and 15, LINEAR.
        self.assertGreater(len(rig.pose.bones), 10)
        for pb in rig.pose.bones:
            rot_dp = "rotation_quaternion" if pb.rotation_mode == "QUATERNION" else (
                "rotation_axis_angle" if pb.rotation_mode == "AXIS_ANGLE" else "rotation_euler"
            )
            rot_n = {"rotation_quaternion": 4, "rotation_axis_angle": 4, "rotation_euler": 3}[rot_dp]
            for prop, n in (("location", 3), (rot_dp, rot_n), ("scale", 3)):
                dp = f'pose.bones["{pb.name}"].{prop}'
                for idx in range(n):
                    fcs = [fc for fc in cb.fcurves if fc.data_path == dp and fc.array_index == idx]
                    self.assertEqual(len(fcs), 1, f"{dp}[{idx}] curve count")
                    kps = fcs[0].keyframe_points
                    self.assertEqual({round(kp.co.x) for kp in kps}, {1, 15}, f"{dp}[{idx}] frames")
                    self.assertTrue(
                        all(kp.interpolation == "LINEAR" for kp in kps), f"{dp}[{idx}] interpolation"
                    )

    def test_cut_manage_syncs_timeline_markers_and_scene_mcp_cuts(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamA", "location": [0, -5, 1.5]})
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamB", "location": [4, -3, 1.5]})

        c1 = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "cut_manage",
                "op": "create",
                "cut_name": "Cut1",
                "frame": 1,
                "camera_name": "CamA",
                "note": "Wide establish",
            },
        )
        self.assertTrue(c1["ok"], c1)
        c2 = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "cut_manage",
                "op": "create",
                "cut_name": "Cut2",
                "frame": 20,
                "camera_name": "CamB",
                "note": "Close-up reaction",
            },
        )
        self.assertTrue(c2["ok"], c2)

        sc = bpy.context.scene
        self.assertEqual(sc.timeline_markers["Cut1"].camera.name, "CamA")
        self.assertEqual(sc.timeline_markers["Cut2"].frame, 20)

        upd = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "cut_manage", "op": "update", "cut_name": "Cut2", "frame": 24, "note": "강조 컷"},
        )
        self.assertTrue(upd["ok"], upd)
        self.assertEqual(sc.timeline_markers["Cut2"].frame, 24)

        rd = rpc_call(self.bridge, "camera_timeline", {"action": "cut_manage", "op": "read"})
        self.assertTrue(rd["ok"], rd)
        cuts = rd["result"]["cuts"]
        self.assertEqual(len(cuts), 2)
        self.assertEqual(cuts[1]["note"], "강조 컷")
        self.assertIn("mcp_cuts", sc)

        dl = rpc_call(self.bridge, "camera_timeline", {"action": "cut_manage", "op": "delete", "cut_name": "Cut2"})
        self.assertTrue(dl["ok"], dl)
        self.assertNotIn("Cut2", sc.timeline_markers)
        self.assertEqual(len(json.loads(sc["mcp_cuts"])), 1)

    def test_camera_background_image_sets_display_depth_and_frame_method(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamBG", "location": [0, -4, 1]})
        rpc_call(self.bridge, "object_create", {"kind": "MESH", "primitive": "CUBE", "name": "BgCube", "location": [0, 0, 1]})
        ref_png = os.path.join(self.tmp, "concept.png")
        img = bpy.data.images.new("concept.png", width=8, height=8)
        img.pixels = [0.2, 0.5, 0.8, 1.0] * 64
        img.filepath_raw = ref_png
        img.file_format = "PNG"
        img.save()

        res = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "frame_shot",
                "camera_name": "CamBG",
                "target_object": "BgCube",
                "background_image": {
                    "filepath": ref_png,
                    "alpha": 0.6,
                    "display_depth": "FRONT",
                    "frame_method": "FIT",
                },
            },
        )
        self.assertTrue(res["ok"], res)
        cam = bpy.data.objects["CamBG"]
        self.assertTrue(cam.data.show_background_images)
        self.assertGreaterEqual(len(cam.data.background_images), 1)
        bg = cam.data.background_images[-1]
        self.assertEqual(bg.display_depth, "FRONT")
        self.assertEqual(bg.frame_method, "FIT")
        self.assertAlmostEqual(bg.alpha, 0.6, places=3)
        self.assertTrue(res["result"]["background_image"]["viewport_overlay_only"])

    def test_animate_camera_dolly_orbit_and_handheld_noise(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamDolly", "location": [0, -6, 1]})
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamDolly", "target": [0, 0, 1]})
        d_res = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "animate_camera",
                "camera_name": "CamDolly",
                "motion": "dolly",
                "start_frame": 1,
                "end_frame": 10,
                "amount": 2.0,
                "easing": "EASE_IN_OUT",
            },
        )
        self.assertTrue(d_res["ok"], d_res)
        sc = bpy.context.scene
        cam_d = bpy.data.objects["CamDolly"]
        sc.frame_set(1)
        y1 = cam_d.matrix_world.translation.y
        sc.frame_set(10)
        y10 = cam_d.matrix_world.translation.y
        self.assertAlmostEqual(y10 - y1, 2.0, places=3)

        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamOrbit", "location": [0, -5, 1]})
        o_res = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "animate_camera",
                "camera_name": "CamOrbit",
                "motion": "orbit",
                "start_frame": 1,
                "end_frame": 20,
                "target": [0, 0, 1],
                "angle_deg": 90.0,
                "handheld_strength": 0.15,
            },
        )
        self.assertTrue(o_res["ok"], o_res)
        cam_o = bpy.data.objects["CamOrbit"]
        sc.frame_set(1)
        p1 = cam_o.matrix_world.translation.copy()
        sc.frame_set(20)
        p20 = cam_o.matrix_world.translation.copy()
        self.assertGreater((p20 - p1).length, 5.0)
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam_o.animation_data)
        self.assertIsNotNone(cb)
        noise_mods = [m for fc in cb.fcurves for m in fc.modifiers if m.type == "NOISE"]
        self.assertGreater(len(noise_mods), 0)
        self.assertTrue(noise_mods[0].use_restricted_range)

        # Finding #5 & #3: orbit re-run preserves radius, NOISE does not stack,
        # post-orbit dolly cleanly detaches pivot/TRACK_TO, frame_start/frame_end work and restore frame_current
        import mathutils

        sc.frame_set(3)
        o2_res = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "animate_camera",
                "camera_name": "CamOrbit",
                "motion": "orbit",
                "frame_start": 10,
                "frame_end": 22,
                "target": [0, 0, 1],
                "angle_deg": 45.0,
                "handheld_strength": 0.20,
            },
        )
        self.assertTrue(o2_res["ok"], o2_res)
        self.assertEqual(o2_res["result"]["start_frame"], 10)
        self.assertEqual(o2_res["result"]["end_frame"], 22)
        self.assertEqual(sc.frame_current, 3)

        cb2 = anim_utils.animdata_get_channelbag_for_assigned_slot(cam_o.animation_data)
        loc_fcs2 = [fc for fc in cb2.fcurves if fc.data_path == "location"]
        noise_counts = [len([m for m in fc.modifiers if m.type == "NOISE"]) for fc in loc_fcs2]
        self.assertTrue(all(c == 1 for c in noise_counts), f"stacked NOISE modifiers: {noise_counts}")

        sc.frame_set(10)
        bpy.context.view_layer.update()
        rad_at_10 = (cam_o.matrix_world.translation - mathutils.Vector((0.0, 0.0, 1.0))).length
        self.assertLess(abs(rad_at_10 - 5.0), 0.25)

        # Exact zero-drift orbit re-entry verification without NOISE jitter
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamOrbitExact", "location": [0, -5, 1]})
        self.assertTrue(rpc_call(self.bridge, "camera_timeline", {"action": "animate_camera", "camera_name": "CamOrbitExact", "motion": "orbit", "start_frame": 1, "end_frame": 10, "target": [0, 0, 1], "angle_deg": 45.0, "handheld_strength": 0.0})["ok"])
        self.assertTrue(rpc_call(self.bridge, "camera_timeline", {"action": "animate_camera", "camera_name": "CamOrbitExact", "motion": "orbit", "start_frame": 10, "end_frame": 20, "target": [0, 0, 1], "angle_deg": 45.0, "handheld_strength": 0.0})["ok"])
        sc.frame_set(20)
        bpy.context.view_layer.update()
        rad_exact = (bpy.data.objects["CamOrbitExact"].matrix_world.translation - mathutils.Vector((0.0, 0.0, 1.0))).length
        self.assertAlmostEqual(rad_exact, 5.0, places=3)

        after_res = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "animate_camera",
                "camera_name": "CamOrbit",
                "motion": "dolly",
                "frame_start": 22,
                "frame_end": 30,
                "amount": 1.0,
            },
        )
        self.assertTrue(after_res["ok"], after_res)
        self.assertIsNone(cam_o.parent)
        self.assertFalse(any(c.name == "MCP_ORBIT_TRACK" for c in cam_o.constraints))

        # Finding #3: bone_names filter on keyframe_pose
        rpc_call(self.bridge, "armature_pose", {"action": "create_humanoid", "name": "FilterRig", "pose_preset": "standing"})
        rk = rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "keyframe_pose", "armature_name": "FilterRig_Rig", "frame": 7, "bone_names": ["hips"]},
        )
        self.assertTrue(rk["ok"], rk)
        self.assertEqual(rk["result"]["keyed_bones"], ["hips"])

        # 5-5: only hips has frame-7 keys; every other pose bone has none.
        frig = bpy.data.objects["FilterRig_Rig"]
        fcb = anim_utils.animdata_get_channelbag_for_assigned_slot(frig.animation_data)
        self.assertIsNotNone(fcb)
        hips_f7 = 0
        for fc in fcb.fcurves:
            if not fc.data_path.startswith("pose.bones["):
                continue
            bone = fc.data_path.split('"')[1]
            has7 = any(round(kp.co.x) == 7 for kp in fc.keyframe_points)
            if bone == "hips":
                hips_f7 += int(has7)
            else:
                self.assertFalse(has7, f"{fc.data_path}[{fc.array_index}] must not be keyed at frame 7")
        self.assertGreaterEqual(hips_f7, 10, "hips loc(3)+rot(3|4)+scale(3) must all be keyed")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestDramaPhase2)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
