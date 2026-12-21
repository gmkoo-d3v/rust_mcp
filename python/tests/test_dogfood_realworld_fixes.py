"""TDD regression suite for real-world dogfooding defects (P1 + P2)."""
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
from pathlib import Path

import bpy
import numpy as np

PYTHON_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import blender_mcp_bridge as bmb  # noqa: E402


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 120.0) -> dict:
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


def load_png_rgb(path: str) -> np.ndarray:
    img = bpy.data.images.load(str(path), check_existing=False)
    try:
        w, h = img.size[0], img.size[1]
        arr = np.empty(w * h * 4, dtype=np.float32)
        img.pixels.foreach_get(arr)
        return arr.reshape((h, w, 4))[:, :, :3] * 255.0
    finally:
        bpy.data.images.remove(img)


def read_png_u16_gray(path: str) -> np.ndarray:
    """Decode a 16-bit grayscale PNG directly via zlib so values are exact u16 (0..65535)."""
    data = Path(path).read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    pos = 8
    w = h = bit_depth = color_type = 0
    idat = bytearray()
    while pos < len(data):
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            w, h, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    assert bit_depth == 16 and color_type == 0, f"Expected 16-bit gray PNG, got bit_depth={bit_depth}, color_type={color_type}"
    raw = zlib.decompress(bytes(idat))
    stride = w * 2
    out = np.zeros((h, stride), dtype=np.uint8)
    for y in range(h):
        row_start = y * (1 + stride)
        ftype = raw[row_start]
        row = np.frombuffer(raw[row_start + 1 : row_start + 1 + stride], dtype=np.uint8).copy()
        if ftype == 1:  # Sub (bpp=2)
            for i in range(2, stride):
                row[i] = (int(row[i]) + int(row[i - 2])) & 0xFF
        elif ftype == 2 and y > 0:  # Up
            row = ((row.astype(np.int32) + out[y - 1].astype(np.int32)) & 0xFF).astype(np.uint8)
        elif ftype == 3:  # Average
            prev = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for i in range(stride):
                left = int(row[i - 2]) if i >= 2 else 0
                row[i] = (int(row[i]) + ((left + int(prev[i])) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            prev = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for i in range(stride):
                a = int(row[i - 2]) if i >= 2 else 0
                b = int(prev[i])
                c = int(prev[i - 2]) if (y > 0 and i >= 2) else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[i] = (int(row[i]) + pr) & 0xFF
        out[y] = row
    return np.frombuffer(out.tobytes(), dtype=">u2").reshape((h, w))


def write_solid_png(path: Path, r: int, g: int, b: int, w: int = 32, h: int = 32) -> None:
    img = bpy.data.images.new("_tmp_solid", w, h, alpha=False)
    try:
        px = [r / 255.0, g / 255.0, b / 255.0, 1.0] * (w * h)
        img.pixels.foreach_set(px)
        img.filepath_raw = str(path)
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)


class TestDogfoodRealWorldFixes(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = Path(tempfile.mkdtemp(prefix="bmb_dogfood_"))
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = str(self.tmp / "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = str(self.tmp)
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, cmd: str, params: dict) -> dict:
        return rpc_call(self.bridge, cmd, params)

    def assert_ok(self, resp: dict) -> dict:
        self.assertTrue(resp.get("ok"), resp)
        return resp["result"]

    def assert_err(self, resp: dict, code: str) -> dict:
        self.assertFalse(resp.get("ok"), resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

    # ---- P1 #1: Timeline marker camera bindings must not hijack explicit camera / quad_view ----
    def test_p1_render_camera_and_quad_view_ignore_timeline_marker_camera_override(self):
        self.assert_ok(self.call("scene_manage", {
            "action": "update_settings",
            "render_engine": "BLENDER_WORKBENCH",
            "resolution_x": 160,
            "resolution_y": 90,
        }))
        # Two brightly distinct objects in opposite directions
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "RedMat", "base_color": [0.95, 0.05, 0.05, 1.0]}))
        self.assert_ok(self.call("material_crud", {"action": "create", "name": "BlueMat", "base_color": [0.05, 0.10, 0.95, 1.0]}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "RedBox", "location": [0.0, 5.0, 0.0], "scale": [3.0, 0.5, 3.0], "size": 1.0}))
        self.assert_ok(self.call("material_crud", {"action": "assign", "name": "RedMat", "object_name": "RedBox"}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "UV_SPHERE", "name": "BlueOrb", "location": [0.0, -5.0, 0.0], "scale": [3.0, 3.0, 3.0], "size": 1.0}))
        self.assert_ok(self.call("material_crud", {"action": "assign", "name": "BlueMat", "object_name": "BlueOrb"}))

        self.assert_ok(self.call("object_create", {"kind": "CAMERA", "name": "CamRed", "location": [0.0, 0.0, 0.0], "look_at": [0.0, 5.0, 0.0], "lens": 35.0}))
        self.assert_ok(self.call("object_create", {"kind": "CAMERA", "name": "CamBlue", "location": [0.0, 0.0, 0.0], "look_at": [0.0, -5.0, 0.0], "lens": 35.0}))

        # Baseline CamBlue without any timeline markers
        base_blue = self.assert_ok(self.call("render_capture", {
            "mode": "camera", "camera_name": "CamBlue", "frame": 1,
            "output_dir": str(self.tmp / "base_blue"), "engine": "BLENDER_WORKBENCH", "passes": ["beauty"], "return_image": False,
        }))
        base_red = self.assert_ok(self.call("render_capture", {
            "mode": "camera", "camera_name": "CamRed", "frame": 1,
            "output_dir": str(self.tmp / "base_red"), "engine": "BLENDER_WORKBENCH", "passes": ["beauty"], "return_image": False,
        }))
        img_blue_ref = load_png_rgb(base_blue["files"]["beauty"])
        img_red_ref = load_png_rgb(base_red["files"]["beauty"])
        self.assertGreater(float(np.mean(np.abs(img_blue_ref - img_red_ref))), 15.0)

        # Now bind CamRed at frame 1 via cut_manage
        self.assert_ok(self.call("camera_timeline", {
            "action": "cut_manage", "op": "create", "cut_name": "Cut_Red", "camera_name": "CamRed", "frame": 1,
        }))

        # Request CamBlue at frame 1 explicitly: MUST render CamBlue, NOT CamRed!
        got_blue = self.assert_ok(self.call("render_capture", {
            "mode": "camera", "camera_name": "CamBlue", "frame": 1,
            "output_dir": str(self.tmp / "with_marker_blue"), "engine": "BLENDER_WORKBENCH", "passes": ["beauty"], "return_image": False,
        }))
        img_got_blue = load_png_rgb(got_blue["files"]["beauty"])
        mae_vs_blue = float(np.mean(np.abs(img_got_blue - img_blue_ref)))
        mae_vs_red = float(np.mean(np.abs(img_got_blue - img_red_ref)))
        self.assertLess(mae_vs_blue, 2.0, f"Explicit CamBlue was hijacked by marker CamRed (mae_vs_blue={mae_vs_blue}, mae_vs_red={mae_vs_red})")
        self.assertGreater(mae_vs_red, 15.0)

        # Request quad_view at frame 1: front/side/top ortho views must NOT be overwritten by CamRed!
        qv = self.assert_ok(self.call("render_capture", {
            "mode": "quad_view", "camera_name": "CamBlue", "frame": 1,
            "output_dir": str(self.tmp / "quad_with_marker"), "return_image": False,
        }))
        parts = [load_png_rgb(p) for p in qv["quad_part_paths"]]
        self.assertEqual(len(parts), 4)
        front_vs_side = float(np.mean(np.abs(parts[0] - parts[1])))
        front_vs_top = float(np.mean(np.abs(parts[0] - parts[2])))
        self.assertGreater(max(front_vs_side, front_vs_top), 3.0, f"quad_view quadrants collapsed identically under marker: f-s={front_vs_side}, f-t={front_vs_top}")

        # Timeline marker camera binding must be preserved after renders
        marker = bpy.context.scene.timeline_markers.get("Cut_Red")
        self.assertIsNotNone(marker)
        self.assertEqual(marker.camera, bpy.data.objects["CamRed"])

    # ---- P1 #2: Edit Mode mode_guard on apply_transform & modifier_crud(apply) ----
    def test_p1_edit_mode_apply_transform_and_modifier_apply_succeed_and_restore_mode(self):
        self.assert_ok(self.call("object_create", {
            "kind": "MESH", "primitive": "CUBE", "name": "EditCube",
            "location": [0.0, 0.0, 0.0], "scale": [2.0, 1.0, 0.5], "size": 1.0,
        }))
        self.assert_ok(self.call("modifier_crud", {
            "action": "create", "object_name": "EditCube",
            "modifier_name": "BevelTest", "modifier_type": "BEVEL",
            "settings": {"width": 0.05, "segments": 2},
        }))
        obj = bpy.data.objects["EditCube"]
        verts_before = len(obj.data.vertices)
        bpy.context.view_layer.objects.active = obj
        obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        self.assertEqual(bpy.context.mode, "EDIT_MESH")

        self.assert_ok(self.call("object_update", {"name": "EditCube", "apply_transform": True}))
        self.assertEqual(bpy.context.mode, "EDIT_MESH")
        for s in obj.scale:
            self.assertAlmostEqual(float(s), 1.0, places=5)

        self.assert_ok(self.call("modifier_crud", {
            "action": "apply", "object_name": "EditCube", "modifier_name": "BevelTest",
        }))
        self.assertEqual(bpy.context.mode, "EDIT_MESH")
        self.assertEqual(len(obj.modifiers), 0)
        bpy.ops.object.mode_set(mode="OBJECT")
        self.assertGreater(len(obj.data.vertices), verts_before)

    # ---- P1/P2 #3: Interior room auto depth_range must not collapse to near=0.05 (1% brightness) ----
    def test_p1_interior_room_auto_depth_uses_visible_surface_range(self):
        self.assert_ok(self.call("scene_manage", {
            "action": "update_settings",
            "render_engine": "BLENDER_EEVEE",
            "samples": 8,
            "resolution_x": 160,
            "resolution_y": 90,
        }))
        # Enclosing interior room 10m x 14m x 5m wrapping around camera at (0, -5.5, 2.0)
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "PLANE", "name": "RoomFloor", "location": [0.0, 0.0, 0.0], "scale": [10.0, 14.0, 1.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "PLANE", "name": "RoomCeil", "location": [0.0, 0.0, 5.0], "scale": [10.0, 14.0, 1.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "NorthWall", "location": [0.0, 7.0, 2.5], "scale": [10.0, 0.2, 5.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "SouthWall", "location": [0.0, -7.0, 2.5], "scale": [10.0, 0.2, 5.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "EastWall", "location": [5.0, 0.0, 2.5], "scale": [0.2, 14.0, 5.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "WestWall", "location": [-5.0, 0.0, 2.5], "scale": [0.2, 14.0, 5.0], "size": 1.0}))
        # Interior table hero object + side pilaster beside camera (off-screen left at z_cam ~ 0.11m!)
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "InteriorTable", "location": [0.0, 0.0, 0.8], "scale": [2.0, 5.0, 1.6], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "OffscreenSidePillar", "location": [-4.8, -4.5, 2.5], "scale": [0.4, 0.4, 5.0], "size": 1.0}))
        self.assert_ok(self.call("object_create", {"kind": "CAMERA", "name": "RoomCam", "location": [-2.8, -5.5, 2.0], "look_at": [0.5, 2.0, 1.5], "lens": 28.0}))

        res = self.assert_ok(self.call("render_capture", {
            "mode": "camera", "camera_name": "RoomCam", "frame": 1,
            "output_dir": str(self.tmp / "interior_depth"), "engine": "BLENDER_EEVEE", "samples": 8,
            "passes": ["depth"], "return_image": False,
        }))
        near, far = res["depth_range"]
        self.assertGreater(near, 0.8, f"Interior auto depth near collapsed to {near}")
        self.assertGreater(far, near + 2.0)
        u16 = read_png_u16_gray(res["files"]["depth"])
        self.assertGreater(int(u16.max()), 15000, f"Interior auto depth map crushed black: max={int(u16.max())}, range={res['depth_range']}")
        span = float(np.percentile(u16, 98) - np.percentile(u16, 5))
        self.assertGreater(span, 5000.0, f"Interior depth contrast too narrow: p98-p5={span}")

    # ---- P2 #4: replace_with_collection auto-links collection_library without (0,0,0) ghost ----
    def test_p2_replace_with_collection_auto_links_library_without_origin_ghost(self):
        # Build & save asset .blend
        self.assert_ok(self.call("collection_crud", {"action": "create", "name": "AssetProp"}))
        self.assert_ok(self.call("object_create", {"kind": "MESH", "primitive": "CUBE", "name": "PropMesh", "collection": "AssetProp", "location": [0.0, 0.0, 0.5], "size": 1.0}))
        asset_path = self.tmp / "asset_prop.blend"
        self.assert_ok(self.call("scene_manage", {
            "action": "save_asset_blend", "collection": "AssetProp", "filepath": str(asset_path), "overwrite": True, "pivot": "bottom_center",
        }))

        # Also build an ARMATURE asset .blend to verify UNSUPPORTED still holds on auto-link
        self.assert_ok(self.call("scene_manage", {"action": "new_scene", "use_empty": True}))
        self.assert_ok(self.call("collection_crud", {"action": "create", "name": "ArmProp"}))
        self.assert_ok(self.call("object_create", {"kind": "ARMATURE", "name": "PropRig", "collection": "ArmProp"}))
        arm_asset = self.tmp / "arm_prop.blend"
        self.assert_ok(self.call("scene_manage", {
            "action": "save_asset_blend", "collection": "ArmProp", "filepath": str(arm_asset), "overwrite": True,
        }))

        # Start completely fresh scene: NO prior link_blend!
        self.assert_ok(self.call("scene_manage", {"action": "new_scene", "use_empty": True}))
        self.assert_ok(self.call("object_create", {"kind": "EMPTY", "name": "SpotA", "location": [5.0, 2.0, 0.0]}))
        res = self.assert_ok(self.call("object_update", {
            "name": "SpotA",
            "replace_with_collection": "AssetProp",
            "collection_library": str(asset_path),
            "keep_name": True,
        }))
        self.assertEqual(res["replaced"]["instance"], "SpotA")
        self.assertEqual(res["replaced"]["collection"], "AssetProp")
        # Exactly 1 object in the scene (SpotA), ZERO (0,0,0) ghost *_Inst objects!
        self.assertEqual([o.name for o in bpy.context.scene.objects], ["SpotA"])
        inst = bpy.data.objects["SpotA"]
        self.assertEqual(inst.instance_type, "COLLECTION")
        self.assertIsNotNone(inst.instance_collection.library)

        # Auto-link of ARMATURE collection must still be rejected with UNSUPPORTED & no leaks
        self.assert_ok(self.call("object_create", {"kind": "EMPTY", "name": "SpotArm", "location": [1.0, 0.0, 0.0]}))
        self.assert_err(self.call("object_update", {
            "name": "SpotArm", "replace_with_collection": "ArmProp", "collection_library": str(arm_asset),
        }), "UNSUPPORTED")
        self.assertNotIn("ArmProp", bpy.data.collections)

    # ---- P2 #5: VSE single-still hold, custom render filepath, and strict nested item keys ----
    def test_p2_vse_single_still_hold_custom_render_filepath_and_strict_item_keys(self):
        still_png = self.tmp / "hero_still.png"
        write_solid_png(still_png, 210, 80, 40)
        self.assert_ok(self.call("vse_edit", {
            "action": "setup", "scene_name": "DogfoodVSE", "fps": 24,
            "resolution_x": 160, "resolution_y": 90, "frame_start": 1, "frame_end": 12, "reset": True,
        }))

        # Single still PNG held for 12 frames without duplicating files
        added = self.assert_ok(self.call("vse_edit", {
            "action": "add_media", "scene_name": "DogfoodVSE",
            "items": [{"filepath": str(still_png), "name": "HeroStill", "channel": 1, "timeline_start": 1, "duration_frames": 12}],
        }))
        self.assertEqual(added["items"][0]["duration"], 12)
        self.assertEqual(added["items"][0]["frame_end"], 12)

        # Subtitle item with unknown key 'frame_start' must fail loudly with INVALID_PARAMS
        self.assert_err(self.call("vse_edit", {
            "action": "subtitle", "scene_name": "DogfoodVSE",
            "items": [{"name": "BadSub", "text": "안녕", "frame_start": 2, "frame_end": 10}],
        }), "INVALID_PARAMS")
        # Media item with unknown key must fail loudly
        self.assert_err(self.call("vse_edit", {
            "action": "add_media", "scene_name": "DogfoodVSE",
            "items": [{"filepath": str(still_png), "name": "BadMedia", "bogus_key": 1}],
        }), "INVALID_PARAMS")

        # Render with encode=False + filepath must fail cleanly
        self.assert_err(self.call("vse_edit", {
            "action": "render", "scene_name": "DogfoodVSE",
            "output_dir": str(self.tmp / "vse_out_bad"),
            "filepath": str(self.tmp / "custom_out" / "bad.mp4"),
            "encode": False,
        }), "INVALID_PARAMS")

        # Render with custom filepath must actually write the MP4 to that exact filepath
        custom_mp4 = self.tmp / "custom_out" / "my_dining_showcase.mp4"
        ren = self.assert_ok(self.call("vse_edit", {
            "action": "render", "scene_name": "DogfoodVSE",
            "output_dir": str(self.tmp / "vse_out"),
            "filepath": str(custom_mp4),
            "frame_start": 1, "frame_end": 4,
            "encode": True, "encoder": "h264_nvenc", "preset": "p5", "cq": 23,
        }))
        self.assertEqual(os.path.normcase(ren["mp4_path"]), os.path.normcase(str(custom_mp4)))
        self.assertTrue(custom_mp4.is_file() and custom_mp4.stat().st_size > 500)

    # ---- P2 #6: material_crud BOX projection uv_scale scales Z axis too ----
    def test_p2_material_box_projection_uv_scale_sets_z_axis(self):
        tex = self.tmp / "tile.png"
        write_solid_png(tex, 180, 150, 120)
        self.assert_ok(self.call("material_crud", {
            "action": "create", "name": "BoxScaledMat",
            "base_color_texture": str(tex), "projection": "BOX", "uv_scale": [3.0, 5.0],
        }))
        self.assert_ok(self.call("material_crud", {
            "action": "create", "name": "UvScaledMat",
            "base_color_texture": str(tex), "projection": "UV", "uv_scale": [3.0, 5.0],
        }))
        box_map = next(n for n in bpy.data.materials["BoxScaledMat"].node_tree.nodes if n.type == "MAPPING")
        uv_map = next(n for n in bpy.data.materials["UvScaledMat"].node_tree.nodes if n.type == "MAPPING")
        self.assertEqual(tuple(round(v, 4) for v in box_map.inputs["Scale"].default_value), (3.0, 5.0, 5.0))
        self.assertEqual(tuple(round(v, 4) for v in uv_map.inputs["Scale"].default_value), (3.0, 5.0, 1.0))

    # ---- P2 #7: object_create & object_update shade_smooth ----
    def test_p2_object_create_and_update_shade_smooth(self):
        self.assert_ok(self.call("object_create", {
            "kind": "MESH", "primitive": "UV_SPHERE", "name": "SmoothOrb",
            "location": [0.0, 0.0, 1.0], "shade_smooth": True,
        }))
        orb = bpy.data.objects["SmoothOrb"]
        self.assertTrue(all(p.use_smooth for p in orb.data.polygons))
        self.assert_ok(self.call("object_update", {"name": "SmoothOrb", "shade_smooth": False}))
        self.assertTrue(all(not p.use_smooth for p in orb.data.polygons))
        self.assert_err(self.call("object_create", {
            "kind": "MESH", "primitive": "UV_SPHERE", "name": "BadSmooth", "shade_smooth": "true",
        }), "INVALID_PARAMS")
        self.assert_err(self.call("object_update", {
            "name": "SmoothOrb", "shade_smooth": "false",
        }), "INVALID_PARAMS")

    # ---- W1: camera_timeline set_keyframe / list_keyframes / delete_keyframe on LIGHT data paths ----
    def test_w1_camera_timeline_light_data_keyframes_set_list_delete_and_rollback(self):
        self.assert_ok(self.call("object_create", {
            "kind": "LIGHT", "light_type": "SPOT", "name": "CannonLight",
            "location": [0.0, -3.0, 2.0], "energy": 250.0,
        }))
        # Bare 'energy', 'data.energy' alias, 'color', 'spot_size', and 'shadow_soft_size' all route to obj.data
        r1 = self.assert_ok(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "CannonLight",
            "data_path": "energy", "frame": 1, "value": 300.0,
        }))
        self.assertEqual(r1["data_path"], "energy")
        r2 = self.assert_ok(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "CannonLight",
            "data_path": "data.energy", "frame": 10, "value": 5200.0,
        }))
        self.assertEqual(r2["data_path"], "energy")
        self.assert_ok(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "CannonLight",
            "data_path": "color", "frame": 10, "value": [1.0, 0.4, 0.05],
        }))
        self.assert_ok(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "CannonLight",
            "data_path": "spot_size", "frame": 10, "value": 0.85,
        }))
        # Invalid color shape must fail with INVALID_PARAMS and roll back light.data.color cleanly
        before_color = tuple(round(c, 4) for c in bpy.data.objects["CannonLight"].data.color)
        self.assert_err(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "CannonLight",
            "data_path": "color", "frame": 12, "value": [1.0, 0.2],
        }), "INVALID_PARAMS")
        after_color = tuple(round(c, 4) for c in bpy.data.objects["CannonLight"].data.color)
        self.assertEqual(after_color, before_color)

        # list_keyframes must surface LIGHT data keyframes (energy, color, spot_size)
        listed = self.assert_ok(self.call("camera_timeline", {
            "action": "list_keyframes", "object_name": "CannonLight",
        }))
        paths = {(k["data_path"], int(round(k["frame"]))) for k in listed["keyframes"]}
        self.assertIn(("energy", 1), paths)
        self.assertIn(("energy", 10), paths)
        self.assertIn(("color", 10), paths)
        self.assertIn(("spot_size", 10), paths)

        # Evaluate animated light energy across frames
        bpy.context.scene.frame_set(1)
        self.assertAlmostEqual(bpy.data.objects["CannonLight"].data.energy, 300.0, places=2)
        bpy.context.scene.frame_set(10)
        self.assertAlmostEqual(bpy.data.objects["CannonLight"].data.energy, 5200.0, places=2)

        # delete_keyframe must delete light data keyframe cleanly (both bare and data.* alias)
        d1 = self.assert_ok(self.call("camera_timeline", {
            "action": "delete_keyframe", "object_name": "CannonLight",
            "data_path": "data.energy", "frame": 10,
        }))
        self.assertTrue(d1["deleted"])
        listed2 = self.assert_ok(self.call("camera_timeline", {
            "action": "list_keyframes", "object_name": "CannonLight",
        }))
        paths2 = {(k["data_path"], int(round(k["frame"]))) for k in listed2["keyframes"]}
        self.assertNotIn(("energy", 10), paths2)
        self.assertIn(("energy", 1), paths2)

        # Also verify camera 'data.lens' alias works symmetrically
        self.assert_ok(self.call("object_create", {"kind": "CAMERA", "name": "AliasCam", "lens": 35.0}))
        rc = self.assert_ok(self.call("camera_timeline", {
            "action": "set_keyframe", "object_name": "AliasCam",
            "data_path": "data.lens", "frame": 5, "value": 50.0,
        }))
        self.assertEqual(rc["data_path"], "lens")
        self.assertAlmostEqual(bpy.data.objects["AliasCam"].data.lens, 50.0, places=3)

    # ---- W2: job_status preserves final progress after completion/cancellation ----
    def test_w2_job_status_preserves_progress_after_completion(self):
        state = {"step": 0, "progress": {"done": 0, "total": 3}, "public_result": None}

        def tick(st):
            st["step"] += 1
            st["progress"] = {"done": st["step"], "total": 3, "last_frame": st["step"]}
            if st["step"] >= 3:
                st["public_result"] = {"frames": 3}
                return True
            return False

        job_id = self.bridge.start_test_job("render_sequence", state, tick)
        for _ in range(5):
            self.bridge._step_active_job()
        snap = self.bridge.snapshot_state()
        self.assertIsNone(snap["active_job"])
        fin = snap["last_finished_job"]
        self.assertIsNotNone(fin)
        self.assertEqual(fin["job_id"], job_id)
        self.assertEqual(fin["status"], "completed")
        self.assertEqual(fin.get("progress"), {"done": 3, "total": 3, "last_frame": 3})

    # ---- W3: scene_manage update_settings Cycles use_denoising ----
    def test_w3_scene_manage_cycles_use_denoising(self):
        res_on = self.assert_ok(self.call("scene_manage", {
            "action": "update_settings", "render_engine": "CYCLES", "samples": 16, "use_denoising": True,
        }))
        self.assertTrue(bpy.context.scene.cycles.use_denoising)
        self.assertIs(res_on.get("use_denoising"), True)
        res_off = self.assert_ok(self.call("scene_manage", {
            "action": "update_settings", "use_denoising": False,
        }))
        self.assertFalse(bpy.context.scene.cycles.use_denoising)
        self.assertIs(res_off.get("use_denoising"), False)
        self.assert_err(self.call("scene_manage", {
            "action": "update_settings", "use_denoising": "true",
        }), "INVALID_PARAMS")

    # ---- W4: object_create / object_update / object_read visible_camera ----
    def test_w4_object_visible_camera_create_update_read_and_replace(self):
        self.assert_ok(self.call("object_create", {
            "kind": "LIGHT", "light_type": "AREA", "name": "StudioRim",
            "location": [2.0, 2.0, 3.0], "visible_camera": False,
        }))
        self.assertFalse(bpy.data.objects["StudioRim"].visible_camera)
        rd1 = self.assert_ok(self.call("object_read", {"name": "StudioRim"}))
        self.assertIs(rd1.get("visible_camera"), False)

        self.assert_ok(self.call("object_update", {"name": "StudioRim", "visible_camera": True}))
        self.assertTrue(bpy.data.objects["StudioRim"].visible_camera)
        rd2 = self.assert_ok(self.call("object_read", {"name": "StudioRim"}))
        self.assertIs(rd2.get("visible_camera"), True)

        self.assert_err(self.call("object_create", {
            "kind": "LIGHT", "name": "BadVis", "visible_camera": "false",
        }), "INVALID_PARAMS")
        self.assert_err(self.call("object_update", {
            "name": "StudioRim", "visible_camera": "false",
        }), "INVALID_PARAMS")

    # ---- W5: scene_manage import_asset NOT_FOUND & positive unit_scale/target_height ----
    def test_w5_import_asset_missing_file_not_found_and_positive_scale_guards(self):
        missing = self.tmp / "does_not_exist.glb"
        self.assert_err(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(missing),
        }), "NOT_FOUND")
        self.assert_err(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(missing), "unit_scale": 0.0,
        }), "INVALID_PARAMS")
        self.assert_err(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(missing), "unit_scale": -1.0,
        }), "INVALID_PARAMS")
        self.assert_err(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(missing), "target_height": 0.0,
        }), "INVALID_PARAMS")
        self.assert_err(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(missing), "target_height": -0.5,
        }), "INVALID_PARAMS")

    # ---- T1 & T4: material_crud update preserves glTF packed ORM nodes; read(name=...) inspects details ----
    def test_t1_t4_material_update_preserves_external_orm_and_read_by_name(self):
        # Build a glTF-style external material (NO mcp_params_json!) with BaseColor texture + ORM SeparateColor -> Multiply -> Roughness/Metallic
        mat = bpy.data.materials.new("Ext_GLTF_Mud")
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out_n = nt.nodes.new("ShaderNodeOutputMaterial")
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])

        img_base = bpy.data.images.new("Packed_Base", width=4, height=4)
        img_orm = bpy.data.images.new("Packed_ORM", width=4, height=4)
        tex_base = nt.nodes.new("ShaderNodeTexImage")
        tex_base.image = img_base
        tex_orm = nt.nodes.new("ShaderNodeTexImage")
        tex_orm.image = img_orm
        sep = nt.nodes.new("ShaderNodeSeparateColor")
        mul_r = nt.nodes.new("ShaderNodeMath")
        mul_r.operation = "MULTIPLY"
        mul_r.inputs[1].default_value = 0.92
        mul_m = nt.nodes.new("ShaderNodeMath")
        mul_m.operation = "MULTIPLY"
        mul_m.inputs[1].default_value = 0.10
        nt.links.new(tex_base.outputs["Color"], bsdf.inputs["Base Color"])
        nt.links.new(tex_orm.outputs["Color"], sep.inputs["Color"])
        nt.links.new(sep.outputs["Green"], mul_r.inputs[0])
        nt.links.new(mul_r.outputs["Value"], bsdf.inputs["Roughness"])
        nt.links.new(sep.outputs["Blue"], mul_m.inputs[0])
        nt.links.new(mul_m.outputs["Value"], bsdf.inputs["Metallic"])

        # T4: material_crud(read, name=...) returns detailed inspection for single material & NOT_FOUND for missing
        rd = self.assert_ok(self.call("material_crud", {"action": "read", "name": "Ext_GLTF_Mud"}))
        self.assertEqual(rd["name"], "Ext_GLTF_Mud")
        self.assertEqual(len(rd["textures"]), 2)
        self.assertIn("Base Color", rd["bsdf"]["linked_inputs"])
        self.assertIn("Roughness", rd["bsdf"]["linked_inputs"])
        self.assertFalse(rd["mcp_managed"])
        self.assert_err(self.call("material_crud", {"action": "read", "name": "NoSuchMat"}), "NOT_FOUND")
        # List form (no name) remains backward-compatible
        rd_all = self.assert_ok(self.call("material_crud", {"action": "read"}))
        self.assertIn("materials", rd_all)

        # T1: Updating scalar roughness must preserve BOTH image textures, SeparateColor, and update the Multiply factor!
        self.assert_ok(self.call("material_crud", {
            "action": "update", "name": "Ext_GLTF_Mud", "roughness": 0.65, "emission_strength": 1.5,
        }))
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
        self.assertEqual(len(tex_nodes), 2, "material_crud update wiped external glTF textures!")
        self.assertTrue(bsdf.inputs["Base Color"].is_linked, "Base Color texture link was wiped")
        self.assertTrue(bsdf.inputs["Roughness"].is_linked, "ORM Roughness Multiply link was broken")
        self.assertAlmostEqual(float(mul_r.inputs[1].default_value), 0.65, places=4)
        self.assertAlmostEqual(float(bsdf.inputs["Emission Strength"].default_value), 1.5, places=4)

        # Failed update with missing texture must NOT mutate existing node tree or scalar values
        self.assert_err(self.call("material_crud", {
            "action": "update", "name": "Ext_GLTF_Mud", "roughness": 0.11,
            "base_color_texture": str(self.tmp / "nonexistent_tex.png"),
        }), "NOT_FOUND")
        self.assertAlmostEqual(float(mul_r.inputs[1].default_value), 0.65, places=4)
        self.assertEqual(len([n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]), 2)

        # Updating base_color_texture replaces ONLY Base Color link while keeping ORM texture intact
        new_png = self.tmp / "override_albedo.png"
        write_solid_png(new_png, 200, 100, 50)
        self.assert_ok(self.call("material_crud", {
            "action": "update", "name": "Ext_GLTF_Mud", "base_color_texture": str(new_png),
        }))
        self.assertTrue(bsdf.inputs["Roughness"].is_linked)
        self.assertEqual(bsdf.inputs["Base Color"].links[0].from_node.image.filepath, str(new_png))

    # ---- T2: modifier_crud apply on multi-user shared glTF meshes ----
    def test_t2_modifier_apply_handles_multi_user_mesh(self):
        self.assert_ok(self.call("object_create", {
            "kind": "MESH", "primitive": "CUBE", "name": "SharedBag_0", "size": 1.0,
        }))
        self.assert_ok(self.call("object_update", {
            "name": "SharedBag_0", "duplicate_mode": "LINKED", "count": 2,
        }))
        bag0 = bpy.data.objects["SharedBag_0"]
        bag1 = bpy.data.objects["SharedBag_0.001"]
        self.assertIs(bag0.data, bag1.data)
        orig_verts = len(bag1.data.vertices)

        self.assert_ok(self.call("modifier_crud", {
            "action": "create", "object_name": "SharedBag_0",
            "modifier_name": "Subdiv", "modifier_type": "SUBSURF", "settings": {"levels": 1, "render_levels": 1},
        }))
        # Explicit make_single_user=False must refuse with CONTEXT_ERROR and keep sharing intact
        self.assert_err(self.call("modifier_crud", {
            "action": "apply", "object_name": "SharedBag_0", "modifier_name": "Subdiv", "make_single_user": False,
        }), "CONTEXT_ERROR")
        self.assertIs(bag0.data, bag1.data)
        self.assertIn("Subdiv", bag0.modifiers)

        # Default make_single_user=True copies mesh data, applies modifier cleanly, and leaves sibling untouched
        res = self.assert_ok(self.call("modifier_crud", {
            "action": "apply", "object_name": "SharedBag_0", "modifier_name": "Subdiv",
        }))
        self.assertTrue(res["instancing_broken"])
        self.assertIsNot(bag0.data, bag1.data)
        self.assertGreater(len(bag0.data.vertices), orig_verts)
        self.assertEqual(len(bag1.data.vertices), orig_verts)

    # ---- T3: object_update apply_transform refuses EMPTY/CAMERA/LIGHT without wiping hierarchy ----
    def test_t3_object_update_apply_transform_refuses_empty_hierarchy(self):
        self.assert_ok(self.call("object_create", {
            "kind": "EMPTY", "name": "TankGroup", "location": [-3.8, 13.2, 0.5], "rotation_deg": [0.0, 0.0, 30.0],
        }))
        self.assert_ok(self.call("object_create", {
            "kind": "MESH", "primitive": "CUBE", "name": "TankHull", "location": [0.0, 0.0, 1.0], "size": 2.0,
        }))
        hull = bpy.data.objects["TankHull"]
        grp = bpy.data.objects["TankGroup"]
        hull.parent = grp
        bpy.context.view_layer.update()
        world_before = [float(v) for v in hull.matrix_world.translation]

        self.assert_err(self.call("object_update", {
            "name": "TankGroup", "location": [1.0, 2.0, 3.0], "apply_transform": True,
        }), "UNSUPPORTED")
        bpy.context.view_layer.update()
        self.assertAlmostEqual(grp.location.x, -3.8, places=4)
        self.assertAlmostEqual(grp.location.y, 13.2, places=4)
        for a, b in zip([float(v) for v in hull.matrix_world.translation], world_before):
            self.assertAlmostEqual(a, b, places=4)

    # ---- T5: import_asset root_objects + target collection & object_read EMPTY parent world_bounds ----
    def test_t5_import_asset_roots_collection_and_empty_hierarchy_bounds(self):
        # Build a nested parent EMPTY -> child MESH and export a real .glb
        self.assert_ok(self.call("object_create", {
            "kind": "EMPTY", "name": "Hero_Parent", "location": [4.0, 5.0, 0.0],
        }))
        self.assert_ok(self.call("object_create", {
            "kind": "MESH", "primitive": "CUBE", "name": "Hero_Child", "location": [0.0, 0.0, 1.0], "size": 2.0,
        }))
        bpy.data.objects["Hero_Child"].parent = bpy.data.objects["Hero_Parent"]
        bpy.context.view_layer.update()

        # T5b: object_read on parent EMPTY must compute descendant world_bounds (not None!)
        rd_parent = self.assert_ok(self.call("object_read", {"name": "Hero_Parent", "include_bounds": True}))
        wb = rd_parent["world_bounds"]
        self.assertIsNotNone(wb, "Parent EMPTY with mesh children returned world_bounds=None")
        self.assertAlmostEqual(wb["min"][0], 3.0, places=3)
        self.assertAlmostEqual(wb["max"][0], 5.0, places=3)
        self.assertAlmostEqual(wb["min"][2], 0.0, places=3)
        self.assertAlmostEqual(wb["max"][2], 2.0, places=3)

        # Bare EMPTY with no children still returns world_bounds=None
        self.assert_ok(self.call("object_create", {"kind": "EMPTY", "name": "BareEmpty", "location": [0.0, 0.0, 0.0]}))
        rd_bare = self.assert_ok(self.call("object_read", {"name": "BareEmpty", "include_bounds": True}))
        self.assertIsNone(rd_bare["world_bounds"])

        # Export GLB, clear scene, import into dedicated collection & verify root_objects
        glb_path = self.tmp / "nested_hero.glb"
        self.assert_ok(self.call("scene_manage", {"action": "export_asset", "filepath": str(glb_path), "format": "glb"}))
        self.assert_ok(self.call("scene_manage", {"action": "new_scene", "use_empty": True}))
        imp = self.assert_ok(self.call("scene_manage", {
            "action": "import_asset", "filepath": str(glb_path), "collection": "Imported_GLB_Col",
        }))
        self.assertEqual(imp.get("collection"), "Imported_GLB_Col")
        self.assertIn("Hero_Parent", imp.get("root_objects", []))
        col = bpy.data.collections.get("Imported_GLB_Col")
        self.assertIsNotNone(col)
        col_names = {o.name for o in col.objects}
        self.assertIn("Hero_Parent", col_names)
        self.assertIn("Hero_Child", col_names)
        # Verify imported objects were moved out of root Scene Collection
        root_names = {o.name for o in bpy.context.scene.collection.objects}
        self.assertNotIn("Hero_Parent", root_names)
        self.assertNotIn("Hero_Child", root_names)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestDogfoodRealWorldFixes)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
