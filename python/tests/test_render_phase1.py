import json
import os
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import zlib

import bpy

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 35.0) -> dict:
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
    if "resp" not in holder:
        raise TimeoutError(f"Timed out waiting for {cmd}")
    return holder["resp"]


def decode_png_raw_channels(path: str) -> tuple[int, int, int, int, list[list[int]]]:
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a PNG")
    pos = 8
    w = h = bd = ct = 0
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bd, ct = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    raw = zlib.decompress(bytes(idat))
    channels = {0: 1, 2: 3, 4: 2, 6: 4}[ct]
    bytes_per_sample = bd // 8
    bpp = channels * bytes_per_sample
    stride = w * bpp

    def _paeth(a: int, b: int, c: int) -> int:
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        if pa <= pb and pa <= pc:
            return a
        if pb <= pc:
            return b
        return c

    prev = bytearray(stride)
    rows = []
    idx = 0
    for _y in range(h):
        ftype = raw[idx]
        idx += 1
        cur = bytearray(raw[idx : idx + stride])
        idx += stride
        for i in range(stride):
            a = cur[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if ftype == 1:
                cur[i] = (cur[i] + a) & 0xFF
            elif ftype == 2:
                cur[i] = (cur[i] + b) & 0xFF
            elif ftype == 3:
                cur[i] = (cur[i] + ((a + b) // 2)) & 0xFF
            elif ftype == 4:
                cur[i] = (cur[i] + _paeth(a, b, c)) & 0xFF
        prev = cur
        if bytes_per_sample == 2:
            vals = [struct.unpack(">H", cur[j * 2 : j * 2 + 2])[0] for j in range(w * channels)]
            # Sample channel 0 per pixel
            rows.append([vals[p * channels] for p in range(w)])
        else:
            rows.append([cur[p * channels] for p in range(w)])
    return w, h, bd, ct, rows


class TestRenderPhase1(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_rend_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
        rpc_call(
            self.bridge,
            "scene_manage",
            {
                "action": "update_settings",
                "render_engine": "BLENDER_EEVEE",
                "samples": 2,
                "resolution_x": 160,
                "resolution_y": 90,
            },
        )

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_depth_pass_16bit_monotonic_inverse_and_frame_naming(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamDepth", "location": [0, 0, 0]})
        bpy.context.scene.camera = bpy.data.objects["CamDepth"]
        rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "aim_camera", "camera_name": "CamDepth", "target": [0, 10, 0]},
        )
        # Near cube on left, far cube on right, sky elsewhere
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "NearObj", "location": [-0.8, 3.0, 0.0], "scale": [0.4, 0.4, 0.4]},
        )
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "FarObj", "location": [1.8, 10.0, 0.0], "scale": [1.0, 1.0, 1.0]},
        )

        res = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamDepth",
                "passes": ["depth"],
                "frame": 5,
                "depth_range": [1.0, 20.0],
                "output_dir": self.tmp,
            },
        )
        self.assertTrue(res["ok"], res)
        depth_png = os.path.join(self.tmp, "depth", "depth_0005.png")
        self.assertTrue(os.path.exists(depth_png), f"missing {depth_png}")

        w, h, bd, _ct, rows = decode_png_raw_channels(depth_png)
        self.assertEqual((w, h), (160, 90))
        self.assertEqual(bd, 16)

        left_max = max(rows[y][x] for y in range(20, 70) for x in range(10, 75))
        right_max = max(rows[y][x] for y in range(20, 70) for x in range(90, 155))
        sky_top = rows[2][w // 2]
        self.assertGreater(left_max, right_max)
        self.assertGreater(right_max, sky_top)
        self.assertEqual(sky_top, 0)

    def test_render_on_finish_restores_frame_before_camera_and_media_type(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamPrimary", "location": [0, -5, 1]})
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamCut2", "location": [5, 0, 1]})
        sc = bpy.context.scene
        cam_p = bpy.data.objects["CamPrimary"]
        cam_2 = bpy.data.objects["CamCut2"]
        m = sc.timeline_markers.new("Cut2", frame=10)
        m.camera = cam_2
        sc.frame_set(1)
        sc.camera = cam_p
        self.assertEqual(sc.camera.name, "CamPrimary")
        sc.render.dither_intensity = 1.0
        sc.view_settings.view_transform = "AgX"
        sc.render.use_compositing = False
        sc.render.image_settings.media_type = "IMAGE"
        sc.render.image_settings.file_format = "PNG"

        res = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamCut2",
                "passes": ["beauty", "depth"],
                "frame": 10,
                "depth_range": [1.0, 20.0],
                "output_dir": self.tmp,
            },
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(sc.frame_current, 1)
        self.assertEqual(sc.camera.name, "CamPrimary")
        self.assertAlmostEqual(sc.render.dither_intensity, 1.0, places=5)
        self.assertEqual(sc.view_settings.view_transform, "AgX")
        self.assertFalse(sc.render.use_compositing)
        self.assertEqual(sc.render.image_settings.media_type, "IMAGE")
        self.assertEqual(sc.render.image_settings.file_format, "PNG")

    def test_quad_view_and_shot_manifest_schema(self):
        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "create_humanoid", "name": "Hero", "pose_preset": "standing"},
        )
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamShot", "location": [0, -4, 1.2]})
        bpy.context.scene.camera = bpy.data.objects["CamShot"]
        rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "frame_shot", "camera_name": "CamShot", "target_object": "Hero_Mesh", "shot_size": "full"},
        )

        q_res = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "quad_view", "camera_name": "CamShot", "target": [0, 0, 1.0], "output_dir": self.tmp},
        )
        self.assertTrue(q_res["ok"], q_res)
        parts = q_res["result"]["quad_part_paths"]
        self.assertEqual(len(parts), 4)
        for p in parts:
            self.assertTrue(os.path.exists(p), f"missing quad part {p}")

        c_res = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamShot",
                "passes": ["beauty", "depth", "openpose"],
                "frame": 1,
                "output_dir": self.tmp,
            },
        )
        self.assertTrue(c_res["ok"], c_res)
        manifest_path = os.path.join(self.tmp, "shot_manifest.json")
        self.assertTrue(os.path.exists(manifest_path))
        with open(manifest_path, "r", encoding="utf-8") as fh:
            mf = json.load(fh)
        self.assertEqual(mf["camera_name"], "CamShot")
        self.assertEqual(mf["resolution"], [160, 90])
        self.assertEqual(len(mf["characters"]), 1)
        self.assertEqual(len(mf["camera_trajectory"]), 1)
        self.assertIn("fx", mf["camera_trajectory"][0])
        self.assertIn("beauty", mf["passes"])
        self.assertIn("depth", mf["passes"])
        self.assertIn("openpose", mf["passes"])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "beauty", "beauty_0001.png")))
        self.assertGreater(len(c_res["result"]["openpose_frames"]), 0)

    def test_depth_then_beauty_preserves_color_settings_and_samples(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamMix", "location": [0, -4, 0]})
        bpy.context.scene.camera = bpy.data.objects["CamMix"]
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamMix", "target": [0, 0, 0]})
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "LitCube", "location": [0, 0, 0], "scale": [2, 2, 2]},
        )
        rpc_call(
            self.bridge,
            "material_crud",
            {
                "action": "create",
                "name": "EmitMat",
                "object_name": "LitCube",
                "emission_color": [0.25, 0.25, 0.25, 1.0],
                "emission_strength": 1.0,
            },
        )
        rpc_call(
            self.bridge,
            "material_crud",
            {"action": "assign", "name": "EmitMat", "object_name": "LitCube"},
        )

        sc = bpy.context.scene
        vl = bpy.context.view_layer
        sc.eevee.taa_render_samples = 16
        sc.cycles.samples = 32
        sc.view_settings.exposure = 1.5
        sc.view_settings.gamma = 1.2
        sc.render.dither_intensity = 0.7
        vl.use_pass_z = False

        ref_dir = os.path.join(self.tmp, "ref_beauty")
        mix_dir = os.path.join(self.tmp, "mix_db")
        r_ref = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "camera", "camera_name": "CamMix", "passes": ["beauty"], "frame": 1, "samples": 2, "output_dir": ref_dir},
        )
        self.assertTrue(r_ref["ok"], r_ref)

        r_mix = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamMix",
                "passes": ["depth", "beauty"],
                "frame": 1,
                "samples": 2,
                "depth_range": [1.0, 20.0],
                "output_dir": mix_dir,
            },
        )
        self.assertTrue(r_mix["ok"], r_mix)

        self.assertEqual(sc.eevee.taa_render_samples, 16)
        self.assertEqual(sc.cycles.samples, 32)
        self.assertAlmostEqual(sc.view_settings.exposure, 1.5, places=4)
        self.assertAlmostEqual(sc.view_settings.gamma, 1.2, places=4)
        self.assertAlmostEqual(sc.render.dither_intensity, 0.7, places=4)
        self.assertFalse(vl.use_pass_z)

        _, _, _, _, rows_ref = decode_png_raw_channels(os.path.join(ref_dir, "beauty", "beauty_0001.png"))
        _, _, _, _, rows_mix = decode_png_raw_channels(os.path.join(mix_dir, "beauty", "beauty_0001.png"))
        self.assertLessEqual(abs(rows_mix[45][80] - rows_ref[45][80]), 2)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestRenderPhase1)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
