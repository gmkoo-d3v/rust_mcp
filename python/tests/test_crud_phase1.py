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
import mathutils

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


class TestCrudPhase1(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_crud_")
        os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(self.tmp, "instance.json")
        os.environ["BLENDER_MCP_ROOTS"] = self.tmp
        os.environ["BLENDER_ALLOW_EXEC_BPY"] = "true"
        self.bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)

    def tearDown(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bmb.shutdown_singleton()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_primitives_have_valid_uv_and_sanitized_names(self):
        for prim, req_name, exp_name in [
            ("CUBE", "Box Hero!", "Box_Hero_"),
            ("TORUS", "Ring/01", "Ring_01"),
        ]:
            res = rpc_call(
                self.bridge,
                "object_create",
                {"kind": "MESH", "primitive": prim, "name": req_name},
            )
            self.assertTrue(res["ok"], res)
            obj_name = res["result"]["name"]
            self.assertEqual(obj_name, exp_name)
            obj = bpy.data.objects[obj_name]
            self.assertGreater(len(obj.data.uv_layers), 0)

    def test_snap_to_non_uniform_scale_and_singular_guard(self):
        # Tilted non-uniformly scaled floor
        r_floor = rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "TiltedFloor",
                "location": [0, 0, 0],
                "rotation_deg": [0, 20, 0],
                "scale": [4.0, 2.0, 0.25],
            },
        )
        self.assertTrue(r_floor["ok"], r_floor)

        r_box = rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "SnapBox",
                "location": [0.5, 0.0, 5.0],
                "snap_to": {"target": "TiltedFloor", "align_normal": True},
            },
        )
        self.assertTrue(r_box["ok"], r_box)
        snap_obj = bpy.data.objects["SnapBox"]
        bpy.context.view_layer.update()
        # Local Z axis should align with tilted world surface normal (~sin(20 deg) along -X or +X depending on sign, non-vertical)
        z_world = (snap_obj.matrix_world.to_3x3() @ mathutils.Vector((0, 0, 1))).normalized()
        self.assertGreater(abs(z_world.x), 0.25)
        self.assertGreater(z_world.z, 0.85)

        # 5-3: pin the target, the sign of the alignment and the physical contact.
        snap = r_box["result"]["snap"]
        self.assertTrue(snap["snapped"], snap)
        self.assertEqual(snap["hit_target"], "TiltedFloor")
        hit_normal = mathutils.Vector(snap["hit_normal"]).normalized()
        self.assertGreater(hit_normal.z, 0.0, "normal must face the SnapBox side (up)")
        self.assertGreaterEqual(z_world.dot(hit_normal), 0.999)
        # The default snap direction is -Z: the lowest world vertex must touch the hit point.
        mw = snap_obj.matrix_world
        lowest_z = min((mw @ v.co).z for v in snap_obj.data.vertices)
        self.assertLessEqual(abs(lowest_z - snap["hit_point"][2]), 1e-4)

        # Singular (0,0,0) scale object must not raise ZeroDivisionError or LinAlgError
        r_sing = rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "CUBE",
                "name": "ZeroScale",
                "location": [0, 0, 2.0],
                "scale": [0.0, 0.0, 0.0],
            },
        )
        self.assertTrue(r_sing["ok"], r_sing)
        r_snap2 = rpc_call(
            self.bridge,
            "object_update",
            {
                "name": "SnapBox",
                "location": [0.0, 0.0, 4.0],
                "snap_to": {"align_normal": True},
            },
        )
        self.assertTrue(r_snap2["ok"], r_snap2)

        # 5-3: an explicit zero-scale target cannot be hit: soft failure, no exception.
        r_snap3 = rpc_call(
            self.bridge,
            "object_update",
            {
                "name": "SnapBox",
                "location": [0.0, 0.0, 4.0],
                "snap_to": {"target": "ZeroScale", "align_normal": True},
            },
        )
        self.assertTrue(r_snap3["ok"], r_snap3)
        self.assertFalse(r_snap3["result"]["snap"]["snapped"], r_snap3)
        self.assertEqual(r_snap3["result"]["snap"]["reason"], "no_surface_hit")

    def test_open_file_disables_auto_scripts_by_default(self):
        blend_path = os.path.join(self.tmp, "safe.blend")
        save_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "save_file", "filepath": blend_path},
        )
        self.assertTrue(save_res["ok"], save_res)

        trav_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "open_file", "filepath": "../outside.blend"},
        )
        self.assertFalse(trav_res["ok"])
        self.assertEqual(trav_res["error"]["code"], "INVALID_PARAMS")

        open_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "open_file", "filepath": blend_path},
        )
        self.assertTrue(open_res["ok"], open_res)
        self.assertFalse(open_res["result"]["use_scripts"])

    def test_link_blend_and_linked_duplicate_block_armature(self):
        lib_path = os.path.join(self.tmp, "char_lib.blend")
        col = bpy.data.collections.new("HeroCol")
        bpy.context.scene.collection.children.link(col)
        arm_data = bpy.data.armatures.new("HeroRigData")
        arm_obj = bpy.data.objects.new("HeroRig", arm_data)
        col.objects.link(arm_obj)
        bpy.data.libraries.write(lib_path, {col})

        bpy.ops.wm.read_factory_settings(use_empty=True)
        link_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "link_blend", "filepath": lib_path, "collections": ["HeroCol"]},
        )
        self.assertFalse(link_res["ok"])
        self.assertEqual(link_res["error"]["code"], "UNSUPPORTED")

        app_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "append_blend", "filepath": lib_path, "collections": ["HeroCol"]},
        )
        self.assertTrue(app_res["ok"], app_res)

        dup_linked = rpc_call(
            self.bridge,
            "object_update",
            {"name": "HeroRig", "duplicate_mode": "LINKED", "count": 1},
        )
        self.assertFalse(dup_linked["ok"])
        self.assertEqual(dup_linked["error"]["code"], "UNSUPPORTED")

    def test_material_degenerate_uv_falls_back_to_box_and_bump(self):
        mesh = bpy.data.meshes.new("DegenerateMesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        uv_layer = bm.loops.layers.uv.new("UVMap")
        for f in bm.faces:
            for l in f.loops:
                l[uv_layer].uv = (0.0, 0.0)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new("DegenBox", mesh)
        bpy.context.scene.collection.objects.link(obj)

        # Create dummy 2x2 PNGs
        tex_color = os.path.join(self.tmp, "col.png")
        tex_norm = os.path.join(self.tmp, "norm.png")
        for p, rgba in [(tex_color, (0.8, 0.2, 0.1, 1.0)), (tex_norm, (0.5, 0.5, 1.0, 1.0))]:
            img = bpy.data.images.new(os.path.basename(p), width=2, height=2)
            img.pixels = list(rgba) * 4
            img.filepath_raw = p
            img.file_format = "PNG"
            img.save()

        mat_res = rpc_call(
            self.bridge,
            "material_crud",
            {
                "action": "create",
                "name": "BoxMat",
                "base_color_texture": tex_color,
                "normal_texture": tex_norm,
            },
        )
        self.assertTrue(mat_res["ok"], mat_res)

        assign_res = rpc_call(
            self.bridge,
            "material_crud",
            {"action": "assign", "name": "BoxMat", "object_name": "DegenBox"},
        )
        self.assertTrue(assign_res["ok"], assign_res)
        self.assertTrue(assign_res["result"]["uv_fallback_used"])

        mat = bpy.data.materials["BoxMat"]
        nodes = mat.node_tree.nodes
        bump_nodes = [n for n in nodes if n.type == "BUMP"]
        self.assertEqual(len(bump_nodes), 1)
        tex_nodes = [n for n in nodes if n.type == "TEX_IMAGE"]
        # 5-1: both textures (color + normal) must exist; an empty list must not pass vacuously.
        self.assertEqual(len(tex_nodes), 2)
        self.assertTrue(all(n.projection == "BOX" for n in tex_nodes))
        tcs = [n for n in nodes if n.type == "TEX_COORD"]
        self.assertEqual(len(tcs), 1)
        tc = tcs[0]
        vector_links = 0
        for tex in tex_nodes:
            incoming = [lk for lk in mat.node_tree.links if lk.to_node == tex and lk.to_socket.name == "Vector"]
            self.assertEqual(len(incoming), 1, f"{tex.name}: expected exactly one Vector link")
            self.assertEqual(incoming[0].from_node, tc)
            self.assertEqual(incoming[0].from_socket.name, "Object")
            vector_links += len(incoming)
        self.assertEqual(vector_links, len(tex_nodes))

    def test_material_uv_scale_tiles_textures_and_validates(self):
        tex = os.path.join(self.tmp, "tile.png")
        img = bpy.data.images.new("tile", width=2, height=2)
        img.pixels = [0.8, 0.2, 0.1, 1.0] * 4
        img.filepath_raw = tex
        img.file_format = "PNG"
        img.save()

        created = rpc_call(
            self.bridge,
            "material_crud",
            {
                "action": "create",
                "name": "TiledMat",
                "base_color_texture": tex,
                "uv_scale": [4.0, 8.0],
            },
        )
        self.assertTrue(created["ok"], created)
        mat = bpy.data.materials["TiledMat"]
        nodes = mat.node_tree.nodes
        mappings = [n for n in nodes if n.type == "MAPPING"]
        self.assertEqual(len(mappings), 1)
        self.assertEqual(tuple(round(v, 4) for v in mappings[0].inputs["Scale"].default_value), (4.0, 8.0, 1.0))
        tc = next(n for n in nodes if n.type == "TEX_COORD")
        tex_node = next(n for n in nodes if n.type == "TEX_IMAGE")
        links = mat.node_tree.links
        self.assertTrue(any(l.from_node == tc and l.to_node == mappings[0] for l in links))
        self.assertTrue(any(l.from_node == mappings[0] and l.to_node == tex_node for l in links))

        updated = rpc_call(
            self.bridge,
            "material_crud",
            {"action": "update", "name": "TiledMat", "uv_scale": [2.0, 3.0]},
        )
        self.assertTrue(updated["ok"], updated)
        mapping = next(n for n in bpy.data.materials["TiledMat"].node_tree.nodes if n.type == "MAPPING")
        self.assertEqual(tuple(round(v, 4) for v in mapping.inputs["Scale"].default_value), (2.0, 3.0, 1.0))

        for bad in ([2.0], [0.0, 2.0], ["a", 2.0]):
            res = rpc_call(
                self.bridge,
                "material_crud",
                {"action": "create", "name": "BadTiled", "base_color_texture": tex, "uv_scale": bad},
            )
            self.assertFalse(res["ok"], bad)
            self.assertEqual(res["error"]["code"], "INVALID_PARAMS", bad)

    def test_grid_subdivisions_and_uvs(self):
        res = rpc_call(
            self.bridge,
            "object_create",
            {
                "kind": "MESH",
                "primitive": "GRID",
                "name": "FlagGrid",
                "size": 2.0,
                "subdivisions": [12, 8],
            },
        )
        self.assertTrue(res["ok"], res)
        obj = bpy.data.objects["FlagGrid"]
        self.assertEqual(len(obj.data.vertices), (12 + 1) * (8 + 1))
        self.assertGreater(len(obj.data.uv_layers), 0)

        for bad in ([1, 8], [8], [8, "x"], [1001, 8]):
            res = rpc_call(
                self.bridge,
                "object_create",
                {
                    "kind": "MESH",
                    "primitive": "GRID",
                    "name": "BadFlagGrid",
                    "subdivisions": bad,
                },
            )
            self.assertFalse(res["ok"], bad)
            self.assertEqual(res["error"]["code"], "INVALID_PARAMS", bad)
        self.assertNotIn("BadFlagGrid", bpy.data.objects)

    def test_update_settings_world_sky_and_color(self):
        sky_res = rpc_call(
            self.bridge,
            "scene_manage",
            {
                "action": "update_settings",
                "world_sky": True,
                "sky_type": "MULTIPLE_SCATTERING",
                "sun_elevation_deg": 27.0,
                "sun_rotation_deg": 140.0,
                "world_strength": 0.8,
            },
        )
        self.assertTrue(sky_res["ok"], sky_res)
        self.assertEqual(sky_res["result"]["world_mode"], "sky")
        world = bpy.context.scene.world
        nodes = world.node_tree.nodes
        sky_nodes = [n for n in nodes if n.type == "TEX_SKY"]
        self.assertEqual(len(sky_nodes), 1)
        sky = sky_nodes[0]
        self.assertEqual(sky.sky_type, "MULTIPLE_SCATTERING")
        self.assertAlmostEqual(sky.sun_elevation, math.radians(27.0), places=4)
        self.assertAlmostEqual(sky.sun_rotation, math.radians(140.0), places=4)
        bg = next(n for n in nodes if n.type == "BACKGROUND")
        self.assertAlmostEqual(bg.inputs["Strength"].default_value, 0.8, places=4)
        links = world.node_tree.links
        self.assertTrue(any(l.from_node == sky and l.to_node == bg and l.to_socket.name == "Color" for l in links))
        self.assertTrue(any(l.from_node == bg and l.to_socket.name == "Surface" for l in links))

        color_res = rpc_call(
            self.bridge,
            "scene_manage",
            {
                "action": "update_settings",
                "world_color": [0.2, 0.3, 0.5],
                "world_strength": 1.2,
            },
        )
        self.assertTrue(color_res["ok"], color_res)
        self.assertEqual(color_res["result"]["world_mode"], "color")
        nodes = bpy.context.scene.world.node_tree.nodes
        self.assertFalse([n for n in nodes if n.type == "TEX_SKY"])
        bg = next(n for n in nodes if n.type == "BACKGROUND")
        self.assertEqual(tuple(round(v, 4) for v in bg.inputs["Color"].default_value[:3]), (0.2, 0.3, 0.5))
        self.assertAlmostEqual(bg.inputs["Strength"].default_value, 1.2, places=4)

        for bad in (
            {"world_sky": "yes"},
            {"sky_type": "NOPE"},
            {"sun_elevation_deg": 91.0},
            {"sun_rotation_deg": 361.0},
            {"world_strength": -1.0},
            {"world_color": [0.2, 0.3]},
            {"world_color": [0.2, 0.3, 1.5]},
        ):
            args = {"action": "update_settings"}
            args.update(bad)
            res = rpc_call(self.bridge, "scene_manage", args)
            self.assertFalse(res["ok"], bad)
            self.assertEqual(res["error"]["code"], "INVALID_PARAMS", bad)
        # Invalid calls must not replace the previously configured world.
        nodes = bpy.context.scene.world.node_tree.nodes
        bg = next(n for n in nodes if n.type == "BACKGROUND")
        self.assertEqual(tuple(round(v, 4) for v in bg.inputs["Color"].default_value[:3]), (0.2, 0.3, 0.5))

    def test_update_settings_color_management(self):
        res = rpc_call(
            self.bridge,
            "scene_manage",
            {
                "action": "update_settings",
                "view_transform": "AgX",
                "look": "AgX - Punchy",
                "exposure": 0.4,
            },
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["result"]["view_transform"], "AgX")
        self.assertEqual(res["result"]["look"], "AgX - Punchy")
        self.assertAlmostEqual(res["result"]["exposure"], 0.4, places=4)
        vs = bpy.context.scene.view_settings
        self.assertEqual(vs.view_transform, "AgX")
        self.assertEqual(vs.look, "AgX - Punchy")
        self.assertAlmostEqual(vs.exposure, 0.4, places=4)

        for bad in (
            {"view_transform": "NoSuchTransform"},
            {"look": "NoSuchLook"},
            {"view_transform": 1},
            {"look": 1},
            {"exposure": 11.0},
            {"exposure": "x"},
        ):
            args = {"action": "update_settings"}
            args.update(bad)
            r = rpc_call(self.bridge, "scene_manage", args)
            self.assertFalse(r["ok"], bad)
            self.assertEqual(r["error"]["code"], "INVALID_PARAMS", bad)
        self.assertEqual(vs.view_transform, "AgX")
        self.assertEqual(vs.look, "AgX - Punchy")
        self.assertAlmostEqual(vs.exposure, 0.4, places=4)

    def test_material_sheen_and_bump_texture(self):
        tex = os.path.join(self.tmp, "weave.png")
        img = bpy.data.images.new("weave", width=2, height=2)
        img.pixels = [0.5, 0.5, 0.5, 1.0] * 4
        img.filepath_raw = tex
        img.file_format = "PNG"
        img.save()

        created = rpc_call(
            self.bridge,
            "material_crud",
            {
                "action": "create",
                "name": "FlagFabric",
                "sheen": 0.08,
                "sheen_roughness": 0.85,
                "bump_texture": tex,
                "bump_strength": 0.4,
                "bump_distance": 0.02,
            },
        )
        self.assertTrue(created["ok"], created)
        mat = bpy.data.materials["FlagFabric"]
        bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        self.assertAlmostEqual(bsdf.inputs["Sheen Weight"].default_value, 0.08, places=4)
        self.assertAlmostEqual(bsdf.inputs["Sheen Roughness"].default_value, 0.85, places=4)
        bump = next(n for n in mat.node_tree.nodes if n.type == "BUMP")
        self.assertAlmostEqual(bump.inputs["Strength"].default_value, 0.4, places=4)
        self.assertAlmostEqual(bump.inputs["Distance"].default_value, 0.02, places=4)
        tex_node = next(n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE")
        links = mat.node_tree.links
        self.assertTrue(any(l.from_node == tex_node and l.to_node == bump and l.to_socket.name == "Height" for l in links))
        self.assertTrue(any(l.from_node == bump and l.to_node == bsdf and l.to_socket.name == "Normal" for l in links))

        updated = rpc_call(
            self.bridge,
            "material_crud",
            {
                "action": "update",
                "name": "FlagFabric",
                "sheen": 0.2,
                "bump_distance": 0.05,
            },
        )
        self.assertTrue(updated["ok"], updated)
        mat = bpy.data.materials["FlagFabric"]
        bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        bump = next(n for n in mat.node_tree.nodes if n.type == "BUMP")
        self.assertAlmostEqual(bsdf.inputs["Sheen Weight"].default_value, 0.2, places=4)
        self.assertAlmostEqual(bump.inputs["Distance"].default_value, 0.05, places=4)
        self.assertAlmostEqual(bump.inputs["Strength"].default_value, 0.4, places=4)

        bad_update = rpc_call(
            self.bridge,
            "material_crud",
            {"action": "update", "name": "FlagFabric", "sheen": 1.5},
        )
        self.assertFalse(bad_update["ok"])
        self.assertEqual(bad_update["error"]["code"], "INVALID_PARAMS")
        bsdf = next(n for n in bpy.data.materials["FlagFabric"].node_tree.nodes if n.type == "BSDF_PRINCIPLED")
        self.assertAlmostEqual(bsdf.inputs["Sheen Weight"].default_value, 0.2, places=4)

        bad_create = rpc_call(
            self.bridge,
            "material_crud",
            {"action": "create", "name": "BadFabric", "bump_texture": tex, "bump_strength": 2.0},
        )
        self.assertFalse(bad_create["ok"])
        self.assertEqual(bad_create["error"]["code"], "INVALID_PARAMS")
        self.assertNotIn("BadFabric", bpy.data.materials)

    def test_set_keyframe_modifier_data_path(self):
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "GRID", "name": "WaveFlag", "subdivisions": [8, 4]},
        )
        created = rpc_call(
            self.bridge,
            "modifier_crud",
            {
                "action": "create",
                "object_name": "WaveFlag",
                "modifier_name": "Wind",
                "modifier_type": "WAVE",
                "settings": {"time_offset": 0.0, "height": 0.2},
            },
        )
        self.assertTrue(created["ok"], created)
        dp = 'modifiers["Wind"].time_offset'
        first = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "set_keyframe",
                "object_name": "WaveFlag",
                "data_path": dp,
                "frame": 1,
                "value": 0.0,
                "interpolation": "LINEAR",
            },
        )
        self.assertTrue(first["ok"], first)
        second = rpc_call(
            self.bridge,
            "camera_timeline",
            {
                "action": "set_keyframe",
                "object_name": "WaveFlag",
                "data_path": dp,
                "frame": 24,
                "value": 5.5,
                "interpolation": "LINEAR",
            },
        )
        self.assertTrue(second["ok"], second)
        obj = bpy.data.objects["WaveFlag"]
        self.assertAlmostEqual(obj.modifiers["Wind"].time_offset, 5.5, places=4)
        listed = rpc_call(
            self.bridge,
            "camera_timeline",
            {"action": "list_keyframes", "object_name": "WaveFlag"},
        )
        self.assertTrue(listed["ok"], listed)
        kfs = [k for k in listed["result"]["keyframes"] if k["data_path"] == dp]
        self.assertEqual([(round(k["frame"]), round(k["value"], 3)) for k in kfs], [(1.0, 0.0), (24.0, 5.5)])

    def test_modifier_apply_temp_override_and_shape_keys_error(self):
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "ModCube"},
        )
        rpc_call(
            self.bridge,
            "modifier_crud",
            {
                "action": "create",
                "object_name": "ModCube",
                "modifier_name": "Subsurf",
                "modifier_type": "SUBSURF",
                "settings": {"levels": 1, "render_levels": 1},
            },
        )
        apply_ok = rpc_call(
            self.bridge,
            "modifier_crud",
            {"action": "apply", "object_name": "ModCube", "modifier_name": "Subsurf"},
        )
        self.assertTrue(apply_ok["ok"], apply_ok)
        self.assertGreater(len(bpy.data.objects["ModCube"].data.vertices), 8)

        # Shape key guard
        obj = bpy.data.objects["ModCube"]
        obj.shape_key_add(name="Basis")
        rpc_call(
            self.bridge,
            "modifier_crud",
            {
                "action": "create",
                "object_name": "ModCube",
                "modifier_name": "Bevel",
                "modifier_type": "BEVEL",
            },
        )
        apply_err = rpc_call(
            self.bridge,
            "modifier_crud",
            {"action": "apply", "object_name": "ModCube", "modifier_name": "Bevel"},
        )
        self.assertFalse(apply_err["ok"])
        self.assertEqual(apply_err["error"]["code"], "CONTEXT_ERROR")

    def test_execute_bpy_timeout_and_serialization(self):
        ok_res = rpc_call(
            self.bridge,
            "execute_bpy",
            {"code": "import mathutils\nresult = {'vec': mathutils.Vector((1, 2, 3)), 'objs': list(bpy.data.objects)}"},
        )
        self.assertTrue(ok_res["ok"], ok_res)
        self.assertEqual(ok_res["result"]["value"]["vec"], [1.0, 2.0, 3.0])

        timeout_res = rpc_call(
            self.bridge,
            "execute_bpy",
            {"code": "while True:\n    pass", "timeout_ms": 100},
        )
        self.assertFalse(timeout_res["ok"])
        self.assertEqual(timeout_res["error"]["code"], "TIMEOUT")

    def test_import_asset_target_height_and_material_update_preserves_box_uv(self):
        # 1. Export a 2m cube, reset, import with target_height=4.0
        glb_path = os.path.join(self.tmp, "cube_2m.glb")
        rpc_call(
            self.bridge,
            "object_create",
            {"kind": "MESH", "primitive": "CUBE", "name": "SrcCube", "size": 2.0},
        )
        exp_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "export_asset", "filepath": glb_path},
        )
        self.assertTrue(exp_res["ok"], exp_res)
        rpc_call(self.bridge, "scene_manage", {"action": "new_scene", "use_empty": True})

        imp_res = rpc_call(
            self.bridge,
            "scene_manage",
            {"action": "import_asset", "filepath": glb_path, "target_height": 4.0},
        )
        self.assertTrue(imp_res["ok"], imp_res)
        bpy.context.view_layer.update()
        deps = bpy.context.evaluated_depsgraph_get()
        mesh_objs = [o for o in bpy.data.objects if o.type == "MESH"]
        self.assertGreater(len(mesh_objs), 0)
        wb = bmb._inspect_world_bounds(mesh_objs[0], deps)
        z_height = wb["max"][2] - wb["min"][2]
        self.assertAlmostEqual(z_height, 4.0, places=2)

        # 2. Update material assigned to degenerate-UV mesh must retain BOX + Bump
        mesh = bpy.data.meshes.new("UpdDegenMesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        uv_layer = bm.loops.layers.uv.new("UVMap")
        for f in bm.faces:
            for l in f.loops:
                l[uv_layer].uv = (0.0, 0.0)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new("UpdDegenBox", mesh)
        bpy.context.scene.collection.objects.link(obj)

        tex_norm = os.path.join(self.tmp, "upd_norm.png")
        img = bpy.data.images.new("upd_norm.png", width=2, height=2)
        img.pixels = [0.5, 0.5, 1.0, 1.0] * 4
        img.filepath_raw = tex_norm
        img.file_format = "PNG"
        img.save()

        rpc_call(self.bridge, "material_crud", {"action": "create", "name": "UpdMat", "normal_texture": tex_norm})
        rpc_call(self.bridge, "material_crud", {"action": "assign", "name": "UpdMat", "object_name": "UpdDegenBox"})
        upd_res = rpc_call(
            self.bridge,
            "material_crud",
            {"action": "update", "name": "UpdMat", "roughness": 0.35, "normal_texture": tex_norm},
        )
        self.assertTrue(upd_res["ok"], upd_res)
        mat = bpy.data.materials["UpdMat"]
        tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
        bump_nodes = [n for n in mat.node_tree.nodes if n.type == "BUMP"]
        self.assertEqual(len(bump_nodes), 1)
        # 5-1: exactly the one supplied normal texture, BOX-projected, fed by TEX_COORD.Object.
        self.assertEqual(len(tex_nodes), 1)
        self.assertTrue(all(n.projection == "BOX" for n in tex_nodes))
        tcs = [n for n in mat.node_tree.nodes if n.type == "TEX_COORD"]
        self.assertEqual(len(tcs), 1)
        incoming = [
            lk for lk in mat.node_tree.links if lk.to_node == tex_nodes[0] and lk.to_socket.name == "Vector"
        ]
        self.assertEqual(len(incoming), 1)
        self.assertEqual(incoming[0].from_node, tcs[0])
        self.assertEqual(incoming[0].from_socket.name, "Object")


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestCrudPhase1)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
