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


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 45.0) -> dict:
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


def decode_png_pixels(path: str) -> tuple[int, int, int, int, list[list[tuple[int, ...]]]]:
    with open(path, "rb") as fh:
        data = fh.read()
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError(f"Not a PNG: {path}")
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
        row = []
        for p in range(w):
            if bytes_per_sample == 2:
                vals = tuple(
                    struct.unpack(">H", cur[(p * channels + k) * 2 : (p * channels + k + 1) * 2])[0]
                    for k in range(channels)
                )
            else:
                vals = tuple(cur[p * channels + k] for k in range(channels))
            row.append(vals)
        rows.append(row)
    return w, h, bd, ct, rows


class TestPassesPhase2(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_p2pass_")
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
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_normal_pass_raw_camera_space_z_flip_yields_128_128_255(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamNorm", "location": [0, -5, 0]})
        bpy.context.scene.camera = bpy.data.objects["CamNorm"]
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamNorm", "target": [0, 0, 0]})
        rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "PLANE",
                "name": "FrontWall",
                "location": [0, 0, 0],
                "rotation_deg": [90, 0, 0],
                "scale": [0.8, 0.8, 1],
            },
        )
        sc = bpy.context.scene
        sc.view_settings.view_transform = "AgX"
        sc.view_settings.exposure = 1.8
        sc.view_settings.gamma = 1.4
        sc.render.dither_intensity = 0.9
        sc.render.film_transparent = True

        res = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "camera", "camera_name": "CamNorm", "passes": ["normal"], "frame": 1, "output_dir": self.tmp},
        )
        self.assertTrue(res["ok"], res)
        norm_png = os.path.join(self.tmp, "normal", "normal_0001.png")
        self.assertTrue(os.path.exists(norm_png), f"missing {norm_png}")

        w, h, bd, _ct, rows = decode_png_pixels(norm_png)
        self.assertEqual((w, h), (160, 90))
        self.assertEqual(bd, 8)
        px = rows[h // 2][w // 2]
        bg_px = rows[2][2]
        self.assertTrue(125 <= px[0] <= 131, f"expected R~128, got {px}")
        self.assertTrue(125 <= px[1] <= 131, f"expected G~128, got {px}")
        self.assertTrue(252 <= px[2] <= 255, f"expected B~255, got {px}")
        self.assertTrue(125 <= bg_px[0] <= 131 and 252 <= bg_px[2] <= 255, f"expected bg ~(128,128,255), got {bg_px}")
        self.assertTrue(sc.render.film_transparent)

        self.assertIsNone(bpy.context.view_layer.material_override)
        self.assertFalse(any(m.name.startswith("_mcp_normal_override") for m in bpy.data.materials))
        self.assertEqual(sc.view_settings.view_transform, "AgX")
        self.assertAlmostEqual(sc.view_settings.exposure, 1.8, places=4)
        self.assertAlmostEqual(sc.view_settings.gamma, 1.4, places=4)
        self.assertAlmostEqual(sc.render.dither_intensity, 0.9, places=4)

    def test_lineart_fast_workbench_and_freestyle_and_clay_passes(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamArt", "location": [3.5, -4.0, 2.2]})
        bpy.context.scene.camera = bpy.data.objects["CamArt"]
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamArt", "target": [0, 0, 0.5]})
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "StageCube", "location": [0, 0, 0.5], "scale": [1.0, 1.0, 1.0]},
        )

        sc = bpy.context.scene
        vl = bpy.context.view_layer
        sc.render.use_freestyle = False
        vl.use_freestyle = False
        vl.freestyle_settings.as_render_pass = False
        sc.render.use_compositing = False

        wb_dir = os.path.join(self.tmp, "wb")
        res_wb = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamArt",
                "passes": ["lineart", "clay"],
                "lineart_style": "fast_workbench",
                "frame": 1,
                "output_dir": wb_dir,
            },
        )
        self.assertTrue(res_wb["ok"], res_wb)
        wb_line_png = os.path.join(wb_dir, "lineart", "lineart_0001.png")
        clay_png = os.path.join(wb_dir, "clay", "clay_0001.png")
        self.assertTrue(os.path.exists(wb_line_png), f"missing {wb_line_png}")
        self.assertTrue(os.path.exists(clay_png), f"missing {clay_png}")

        _, _, _, _, lrows = decode_png_pixels(wb_line_png)
        l_lum = [0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2] for row in lrows for p in row]
        self.assertGreater(max(l_lum), 230)
        self.assertLess(min(l_lum), 110)

        _, _, _, _, crows = decode_png_pixels(clay_png)
        c_lum = {round(0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2]) for row in crows for p in row}
        self.assertGreater(len(c_lum), 5)

        fs_dir = os.path.join(self.tmp, "fs")
        res_fs = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamArt",
                "passes": ["lineart"],
                "lineart_style": "freestyle",
                "frame": 1,
                "output_dir": fs_dir,
            },
        )
        self.assertTrue(res_fs["ok"], res_fs)
        fs_line_png = os.path.join(fs_dir, "lineart", "lineart_0001.png")
        self.assertTrue(os.path.exists(fs_line_png), f"missing {fs_line_png}")
        _, _, _, _, frows = decode_png_pixels(fs_line_png)
        f_lum = [0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2] for row in frows for p in row]
        self.assertGreater(max(f_lum), 230)
        self.assertLess(min(f_lum), 130)

        self.assertFalse(sc.render.use_freestyle)
        self.assertFalse(vl.use_freestyle)
        self.assertFalse(vl.freestyle_settings.as_render_pass)
        self.assertFalse(sc.render.use_compositing)
        self.assertEqual(len(bpy.data.linestyles), 0)

        # Finding #8: clay/lineart before beauty under Workbench must not contaminate beauty shading
        sc.render.engine = "BLENDER_WORKBENCH"
        sc.display.shading.light = "FLAT"
        sc.display.shading.color_type = "SINGLE"
        sc.display.shading.single_color = (0.1, 0.85, 0.15)
        ref_wb = os.path.join(self.tmp, "wb_ref")
        r_ref_wb = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "camera", "camera_name": "CamArt", "passes": ["beauty"], "frame": 1, "output_dir": ref_wb},
        )
        self.assertTrue(r_ref_wb["ok"], r_ref_wb)
        mix_wb = os.path.join(self.tmp, "wb_mix")
        r_mix_wb = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "camera", "camera_name": "CamArt", "passes": ["clay", "lineart", "beauty"], "frame": 1, "output_dir": mix_wb},
        )
        self.assertTrue(r_mix_wb["ok"], r_mix_wb)
        _, _, _, _, wb_ref_px = decode_png_pixels(os.path.join(ref_wb, "beauty", "beauty_0001.png"))
        _, _, _, _, wb_mix_px = decode_png_pixels(os.path.join(mix_wb, "beauty", "beauty_0001.png"))
        self.assertEqual(wb_mix_px[45][80], wb_ref_px[45][80])

    def test_silhouette_mask_single_render_n_groups_and_in_frame_filter(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamMask", "location": [0, -6.0, 1.2]})
        bpy.context.scene.camera = bpy.data.objects["CamMask"]
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamMask", "target": [0, 0, 0.9]})

        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "create_humanoid", "name": "Hero", "location": [-1.5, 0.0, 0.0], "pose_preset": "standing"},
        )
        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "create_humanoid", "name": "Villain", "location": [1.5, 0.0, 0.0], "pose_preset": "standing"},
        )
        rpc_call(
            self.bridge,
            "armature_pose",
            {"action": "create_humanoid", "name": "Offscreen", "location": [0.0, -15.0, 0.0], "pose_preset": "standing"},
        )
        # Child outfit prop parented to Hero_Rig -> bundled via CryptoAsset / descendants
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "Hero_Hat", "location": [-1.5, 0.0, 1.85], "scale": [0.22, 0.22, 0.22]},
        )
        hat = bpy.data.objects["Hero_Hat"]
        hat.parent = bpy.data.objects["Hero_Rig"]
        hat.matrix_parent_inverse = bpy.data.objects["Hero_Rig"].matrix_world.inverted()

        sc = bpy.context.scene
        vl = bpy.context.view_layer
        vl.use_pass_cryptomatte_object = False
        vl.use_pass_cryptomatte_asset = False
        sc.render.use_compositing = False

        res_auto = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamMask",
                "passes": ["silhouette_mask"],
                "frame": 1,
                "samples": 2,
                "output_dir": self.tmp,
            },
        )
        self.assertTrue(res_auto["ok"], res_auto)
        masks_map = res_auto["result"]["files"]["silhouette_mask"]
        self.assertIn("Hero", masks_map)
        self.assertIn("Villain", masks_map)
        self.assertNotIn("Offscreen", masks_map)

        hero_png = masks_map["Hero"]
        villain_png = masks_map["Villain"]
        self.assertTrue(hero_png.endswith(os.path.join("masks", "Hero", "mask_0001.png")), hero_png)
        self.assertTrue(villain_png.endswith(os.path.join("masks", "Villain", "mask_0001.png")), villain_png)
        self.assertTrue(os.path.exists(hero_png))
        self.assertTrue(os.path.exists(villain_png))

        wh, hh, _, _, hrows = decode_png_pixels(hero_png)
        h_left_max = max(hrows[y][x][0] for y in range(hh) for x in range(wh // 2))
        h_right_max = max(hrows[y][x][0] for y in range(hh) for x in range(wh // 2, wh))
        self.assertGreater(h_left_max, 200)
        self.assertEqual(h_right_max, 0)

        wv, hv, _, _, vrows = decode_png_pixels(villain_png)
        v_left_max = max(vrows[y][x][0] for y in range(hv) for x in range(wv // 2))
        v_right_max = max(vrows[y][x][0] for y in range(hv) for x in range(wv // 2, wv))
        self.assertEqual(v_left_max, 0)
        self.assertGreater(v_right_max, 200)

        with open(os.path.join(self.tmp, "shot_manifest.json"), "r", encoding="utf-8") as fh:
            mf = json.load(fh)
        char_arms = [c["armature"] for c in mf["characters"]]
        self.assertEqual(set(char_arms), {"Hero_Rig", "Villain_Rig"})
        self.assertEqual(mf["passes"]["silhouette_mask"][0]["Hero"], hero_png)
        self.assertEqual(mf["passes"]["silhouette_mask"][0]["Villain"], villain_png)
        for ch in mf["characters"]:
            self.assertIn("mask_path", ch)
            self.assertTrue(os.path.exists(ch["mask_path"]))

        self.assertFalse(vl.use_pass_cryptomatte_object)
        self.assertFalse(vl.use_pass_cryptomatte_asset)
        self.assertFalse(sc.render.use_compositing)

        # Also test explicit mask_groups containing a collection instance EMPTY
        rpc_call(
            self.bridge,
            "collection_crud",
            {"action": "create", "name": "PropCol"},
        )
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "InstCrate", "collection": "PropCol", "location": [0, 0, 0], "scale": [0.4, 0.4, 0.4]},
        )
        # Hide source collection from view layer so only the instanced EMPTY displays at [-0.3, 0, 0.8]
        bpy.data.collections["PropCol"].hide_render = False
        src_col = bpy.data.collections["PropCol"]
        if src_col.name in sc.collection.children:
            sc.collection.children.unlink(src_col)
        inst_empty = bpy.data.objects.new("CrateInst", None)
        inst_empty.instance_type = "COLLECTION"
        inst_empty.instance_collection = src_col
        inst_empty.location = (0.0, 0.0, 0.8)
        sc.collection.objects.link(inst_empty)

        exp_dir = os.path.join(self.tmp, "explicit_masks")
        res_exp = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamMask",
                "passes": ["silhouette_mask"],
                "mask_groups": {"CrateGrp": ["CrateInst"]},
                "frame": 1,
                "samples": 2,
                "output_dir": exp_dir,
            },
        )
        self.assertTrue(res_exp["ok"], res_exp)
        crate_png = res_exp["result"]["files"]["silhouette_mask"]["CrateGrp"]
        self.assertTrue(os.path.exists(crate_png))
        _, _, _, _, crows = decode_png_pixels(crate_png)
        self.assertGreater(max(p[0] for row in crows for p in row), 200)

        # Finding #2: auto_in_frame_characters=False without mask_groups returns empty dict
        no_auto_dir = os.path.join(self.tmp, "no_auto_masks")
        res_no_auto = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamMask",
                "passes": ["silhouette_mask"],
                "auto_in_frame_characters": False,
                "frame": 1,
                "output_dir": no_auto_dir,
            },
        )
        self.assertTrue(res_no_auto["ok"], res_no_auto)
        self.assertEqual(res_no_auto["result"]["files"]["silhouette_mask"], {})

        # Finding #2: mask_mode='asset' includes Hero_Rig + child Hero_Hat while 'object' on Hero_Mesh isolates Hero_Mesh
        mode_dir = os.path.join(self.tmp, "mode_masks")
        res_asset = rpc_call(
            self.bridge,
            "render_capture",
            {
                "mode": "camera",
                "camera_name": "CamMask",
                "passes": ["silhouette_mask"],
                "mask_mode": "asset",
                "mask_groups": {"HeroAsset": ["Hero_Rig"]},
                "frame": 1,
                "samples": 2,
                "output_dir": mode_dir,
            },
        )
        self.assertTrue(res_asset["ok"], res_asset)
        _, _, _, _, arows = decode_png_pixels(res_asset["result"]["files"]["silhouette_mask"]["HeroAsset"])
        self.assertGreater(max(p[0] for row in arows for p in row), 200)

        # Finding #6: duplicate sanitized group name collision between Hero_Rig and Hero armature
        dup_arm_data = bpy.data.armatures.new("Hero_ExtraData")
        dup_arm = bpy.data.objects.new("Hero", dup_arm_data)
        dup_arm.location = (0.0, 0.0, 0.0)
        sc.collection.objects.link(dup_arm)
        bpy.ops.object.select_all(action="DESELECT")
        bpy.context.view_layer.objects.active = dup_arm
        dup_arm.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        eb = dup_arm_data.edit_bones.new("root")
        eb.head = (0.0, 0.0, 0.5)
        eb.tail = (0.0, 0.0, 1.5)
        bpy.ops.object.mode_set(mode="OBJECT")
        col_dir = os.path.join(self.tmp, "collision_masks")
        res_col = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "camera", "camera_name": "CamMask", "passes": ["silhouette_mask"], "frame": 1, "samples": 2, "output_dir": col_dir},
        )
        self.assertTrue(res_col["ok"], res_col)
        col_masks = res_col["result"]["files"]["silhouette_mask"]
        self.assertEqual(len(col_masks), 3, f"expected Hero + Hero_Rig + Villain without overwrite: {col_masks}")
        self.assertEqual(len(set(col_masks.values())), 3, f"distinct output files required: {col_masks}")

    def test_storyboard_renders_cut_frames_with_native_unicode_stamp(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamCutA", "location": [0, -5, 1.2]})
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamCutA", "target": [0, 0, 0.5]})
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamCutB", "location": [5, 0, 1.2]})
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamCutB", "target": [0, 0, 0.5]})
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "ActorCube", "location": [0, 0, 0.5], "scale": [0.8, 0.8, 0.8]},
        )

        r_c1 = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "cut_manage", "op": "create", "cut_name": "Cut1", "frame": 1, "camera_name": "CamCutA", "note": "컷1 도입부 대사"},
        )
        self.assertTrue(r_c1["ok"], r_c1)
        r_c2 = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "cut_manage", "op": "create", "cut_name": "Cut2", "frame": 10, "camera_name": "CamCutB", "note": "컷2 클로즈업"},
        )
        self.assertTrue(r_c2["ok"], r_c2)
        self.assertEqual(len(json.loads(bpy.context.scene["mcp_cuts"])), 2)

        sc = bpy.context.scene
        sc.camera = bpy.data.objects["CamCutA"]
        sc.frame_set(3)
        sc.render.use_stamp = False
        sc.render.use_stamp_note = False
        sc.render.stamp_note_text = ""

        sb_dir = os.path.join(self.tmp, "sb")
        res = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "storyboard", "columns": 2, "output_dir": sb_dir},
        )
        self.assertTrue(res["ok"], res)
        parts = res["result"]["storyboard_part_paths"]
        self.assertEqual(len(parts), 2)
        self.assertEqual(res["result"]["columns"], 2)
        for p in parts:
            self.assertTrue(os.path.exists(p), f"missing storyboard part {p}")
            w, h, _, _, rows = decode_png_pixels(p)
            self.assertEqual((w, h), (160, 90))
            distinct = {px for row in rows for px in row}
            self.assertGreater(len(distinct), 3)

        self.assertFalse(sc.render.use_stamp)
        self.assertFalse(sc.render.use_stamp_note)
        self.assertEqual(sc.render.stamp_note_text, "")
        self.assertEqual(sc.frame_current, 3)
        self.assertEqual(sc.camera.name, "CamCutA")

    def test_storyboard_note_stamp_only_changes_top_band(self):
        """5-6 (I8): Blender draws the note stamp at the top-left. Rendering the same cut with note A vs note B
        must differ only inside the top ``stamp_font_size * 4`` rows; the bottom half must be identical."""
        font_size = 24
        rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "update_settings", "resolution_x": 640, "resolution_y": 360},
        )
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamStamp", "location": [0, -5, 1.2]})
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamStamp", "target": [0, 0, 0.5]})
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "StampCube", "location": [0, 0, 0.5]},
        )

        def render_with_note(note: str, tag: str):
            r = rpc_call(
                self.bridge,
                "camera_timeline",
                {"action": "cut_manage", "op": "create", "cut_name": "CutS", "frame": 1, "camera_name": "CamStamp", "note": note},
            )
            self.assertTrue(r["ok"], r)
            out_dir = os.path.join(self.tmp, f"stamp_{tag}")
            res = rpc_call(
                self.bridge,
                "render_capture",
                {"mode": "storyboard", "columns": 1, "output_dir": out_dir, "stamp_font_size": font_size},
            )
            self.assertTrue(res["ok"], res)
            parts = res["result"]["storyboard_part_paths"]
            self.assertEqual(len(parts), 1)
            w, h, _, _, rows = decode_png_pixels(parts[0])
            self.assertEqual((w, h), (640, 360))
            return rows

        rows_a1 = render_with_note("NOTE ALPHA one", "a1")
        rows_a2 = render_with_note("NOTE ALPHA one", "a2")
        rows_b = render_with_note("NOTE BRAVO two", "b")

        def diff_rows(x, y):
            out = []
            for yy, (rx, ry) in enumerate(zip(x, y)):
                n = sum(1 for px, py in zip(rx, ry) if px != py)
                if n:
                    out.append((yy, n))
            return out

        # control: identical notes render identically (the diff below is caused by the note only)
        self.assertEqual(diff_rows(rows_a1, rows_a2), [], "identical notes must render identically")

        d = diff_rows(rows_a1, rows_b)
        total = sum(n for _, n in d)
        self.assertGreater(total, 0, "note A/B stamps must differ (stamp missing?)")
        band = font_size * 4
        self.assertLess(max(y for y, _ in d), band, f"note diff must stay within the top {band} rows: {d[:5]}...")
        self.assertEqual([y for y, _ in d if y >= 360 // 2], [], "bottom half must have zero diff")

    def test_mock_video_two_stage_vse_encodes_h264_mp4_and_restores_state(self):
        rpc_call(self.bridge, "object_create", {"kind": "CAMERA", "name": "CamMV", "location": [0, -5, 1.5]})
        bpy.context.scene.camera = bpy.data.objects["CamMV"]
        rpc_call(self.bridge, "camera_timeline", {"action": "aim_camera", "camera_name": "CamMV", "target": [0, 0, 0.5]})
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "PropMV", "location": [-1, 0, 0.5], "scale": [0.6, 0.6, 0.6]},
        )
        prop = bpy.data.objects["PropMV"]
        prop.location = (-1.0, 0.0, 0.5)
        prop.keyframe_insert(data_path="location", frame=1)
        prop.location = (1.0, 0.0, 0.5)
        prop.keyframe_insert(data_path="location", frame=6)

        sc = bpy.context.scene
        sc.render.image_settings.media_type = "IMAGE"
        sc.render.image_settings.file_format = "PNG"
        sc.render.use_sequencer = False
        sc.frame_start = 1
        sc.frame_end = 250
        sc.frame_set(1)

        mv_dir = os.path.join(self.tmp, "mv")
        # Finding #7: Pre-existing strip must be muted during Stage 2 and restored unmuted
        se = sc.sequence_editor_create()
        user_strip = se.strips.new_effect(name="UserColorStrip", type="COLOR", channel=2, frame_start=1, length=10)
        user_strip.mute = False

        res = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "mock_video", "frame_start": 1, "frame_end": 6, "chunk_frames": 2, "output_dir": mv_dir},
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["result"]["status"], "running")
        self.assertIn("job_id", res["result"])

        final_job = None
        deadline = time.monotonic() + 60.0
        while time.monotonic() < deadline:
            st = rpc_call(self.bridge, "render_capture", {"mode": "job_status"})
            self.assertTrue(st["ok"], st)
            payload = st["result"]
            if payload.get("status") in ("completed", "failed", "cancelled"):
                final_job = payload
                break
            time.sleep(0.02)

        self.assertIsNotNone(final_job, "mock_video job did not finish before timeout")
        self.assertEqual(final_job["status"], "completed", final_job)
        job_res = final_job["result"]
        mp4_path = job_res["mp4_path"]
        self.assertTrue(mp4_path.endswith("mock_video.mp4"), mp4_path)
        self.assertTrue(os.path.exists(mp4_path), f"missing {mp4_path}")
        self.assertGreater(os.path.getsize(mp4_path), 1024)
        with open(mp4_path, "rb") as fh:
            hdr = fh.read(64)
        self.assertIn(b"ftyp", hdr)
        self.assertEqual(job_res["frame_count"], 6)
        self.assertTrue(os.path.isdir(job_res["frames_dir"]))

        # 5-7 (G15): do not trust the job's self-report; inspect the container and decode it.
        with open(mp4_path, "rb") as fh:
            mp4_bytes = fh.read()
        self.assertIn(b"avc1", mp4_bytes, "H.264 sample entry (avc1) missing")
        self.assertIn(b"avcC", mp4_bytes, "H.264 configuration box (avcC) missing")
        clip = bpy.data.movieclips.load(mp4_path)
        probe = None
        try:
            self.assertEqual(clip.frame_duration, 6)
            # Decode frames 1 and 6 through a VSE movie strip in a throw-away scene.
            probe = bpy.data.scenes.new("_mcp_probe_scene")
            probe.render.engine = "BLENDER_WORKBENCH"
            probe.render.image_settings.media_type = "IMAGE"
            probe.render.image_settings.file_format = "PNG"
            probe.render.image_settings.color_mode = "RGB"
            probe.render.use_sequencer = True
            probe.render.use_compositing = False
            probe.view_settings.view_transform = "Standard"
            probe.render.resolution_x = int(clip.size[0])
            probe.render.resolution_y = int(clip.size[1])
            probe.render.resolution_percentage = 100
            pse = probe.sequence_editor_create()
            pse.strips.new_movie(name="_probe", filepath=mp4_path, channel=1, frame_start=1)
            probe.frame_start, probe.frame_end = 1, 6
            probe.render.filepath = os.path.join(self.tmp, "probe_")
            bpy.ops.render.render(animation=True, scene=probe.name)
            decoded = {}
            for fr in (1, 6):
                png = os.path.join(self.tmp, f"probe_{fr:04d}.png")
                self.assertTrue(os.path.exists(png), f"probe frame {fr} not rendered")
                _, _, _, _, prow = decode_png_pixels(png)
                decoded[fr] = prow
            total = 0.0
            count = 0
            for ra, rb in zip(decoded[1], decoded[6]):
                for pa, pb in zip(ra, rb):
                    total += sum(abs(a - b) for a, b in zip(pa[:3], pb[:3])) / (3.0 * 255.0)
                    count += 1
            self.assertGreater(count, 0)
            self.assertGreater(total / count, 1e-3, "decoded frame 1 and 6 are identical: video content is static")
        finally:
            if probe is not None:
                bpy.data.scenes.remove(probe)
            bpy.data.movieclips.remove(clip)

        self.assertIsNotNone(sc.sequence_editor)
        self.assertFalse(any(s.name == "_mcp_mock_strip" for s in sc.sequence_editor.strips))
        self.assertIn("UserColorStrip", [s.name for s in sc.sequence_editor.strips])
        self.assertFalse(sc.sequence_editor.strips["UserColorStrip"].mute)
        self.assertEqual(sc.render.image_settings.media_type, "IMAGE")
        self.assertEqual(sc.render.image_settings.file_format, "PNG")
        self.assertFalse(sc.render.use_sequencer)
        self.assertEqual(sc.frame_current, 1)
        self.assertEqual(sc.frame_start, 1)
        self.assertEqual(sc.frame_end, 250)
        self.assertEqual(sc.camera.name, "CamMV")

        # Finding #7: Cancelling a chunked mock_video job mid-flight skips Stage 2 VSE encoding
        mv_cancel_dir = os.path.join(self.tmp, "mv_cancel")
        res_c = rpc_call(
            self.bridge,
            "render_capture",
            {"mode": "mock_video", "frame_start": 1, "frame_end": 12, "chunk_frames": 1, "output_dir": mv_cancel_dir},
        )
        self.assertTrue(res_c["ok"], res_c)
        r_cancel = rpc_call(self.bridge, "render_capture", {"mode": "job_cancel"})
        self.assertTrue(r_cancel["ok"], r_cancel)
        deadline_c = time.monotonic() + 20.0
        cancelled_job = None
        while time.monotonic() < deadline_c:
            st = rpc_call(self.bridge, "render_capture", {"mode": "job_status"})
            if st["result"].get("status") in ("completed", "cancelled", "failed"):
                cancelled_job = st["result"]
                break
            time.sleep(0.02)
        self.assertIsNotNone(cancelled_job)
        self.assertEqual(cancelled_job["status"], "cancelled")
        self.assertFalse(os.path.exists(os.path.join(mv_cancel_dir, "mock_video.mp4")))


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestPassesPhase2)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
