import glob
import json
import math
import os
import shutil
import socket
import stat
import subprocess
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


def rpc_call(bridge, cmd: str, params: dict, timeout: float = 20.0) -> dict:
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


def _norm(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


class TestAssetsPhase3(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bmb_p3_assets_")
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

    def scene(self, params):
        return self.call("scene_manage", params)

    def obj_update(self, params):
        return self.call("object_update", params)

    def assert_ok(self, resp):
        self.assertTrue(resp["ok"], resp)
        return resp["result"]

    def assert_err(self, resp, code):
        self.assertFalse(resp["ok"], resp)
        self.assertEqual(resp["error"]["code"], code, resp)
        return resp["error"]

    def make_collection(self, name, link=True):
        col = bpy.data.collections.new(name)
        if link:
            bpy.context.scene.collection.children.link(col)
        return col

    def make_mesh_object(self, name, col, loc=(0.0, 0.0, 0.0), size=1.0, mesh_name=None):
        mesh = bpy.data.meshes.new(mesh_name or (name + "Mesh"))
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=size)
        bm.to_mesh(mesh)
        bm.free()
        obj = bpy.data.objects.new(name, mesh)
        obj.location = loc
        col.objects.link(obj)
        return obj

    def make_prop(self, name="PropChair", loc=(5.0, 3.0, 0.5), tex_path=None):
        col = self.make_collection(name)
        chair = self.make_mesh_object("Chair", col, loc=loc, mesh_name="ChairMesh")
        anchor = bpy.data.objects.new("ChairAnchor", None)
        anchor.parent = chair
        col.objects.link(anchor)
        if tex_path:
            os.makedirs(os.path.dirname(tex_path), exist_ok=True)
            tmp_img = bpy.data.images.new("TmpTex", 4, 4)
            tmp_img.filepath_raw = tex_path
            tmp_img.file_format = "PNG"
            tmp_img.save()
            bpy.data.images.remove(tmp_img)
            img = bpy.data.images.load(tex_path)
            mat = bpy.data.materials.new("ChairMat")
            mat.use_nodes = True
            tex = mat.node_tree.nodes.new("ShaderNodeTexImage")
            tex.image = img
            chair.data.materials.append(mat)
        bpy.context.view_layer.update()
        return col, chair

    def save_params(self, collection, filepath, **extra):
        p = {"action": "save_asset_blend", "collection": collection, "filepath": filepath}
        p.update(extra)
        return p

    # ---- Task 2 --------------------------------------------------------
    def test_save_asset_blend_writes_marked_asset_and_restores_live_state(self):
        tex_path = os.path.join(self.tmp, "tex", "texA.png")
        col, chair = self.make_prop(tex_path=tex_path)
        img = bpy.data.images["texA.png"]
        img_path_before = img.filepath
        target = os.path.join(self.tmp, "assets", "PropChair.blend")
        uuid = "c2962088-ca0d-4975-b01f-4d95a375bc75"
        params = self.save_params(
            "PropChair",
            target,
            asset_tags=["furniture", "가구", "furniture"],
            asset_description="Wooden chair",
            asset_author="studio",
            asset_catalog_id=uuid,
            pivot="bottom_center",
        )
        res = self.assert_ok(self.scene(params))
        self.assertTrue(os.path.isfile(target))
        for got, exp in zip(res["instance_offset"], [5.0, 3.0, 0.0]):
            self.assertAlmostEqual(got, exp, places=4)
        self.assertFalse(res["overwritten"])
        self.assertEqual(res["file_contents"]["collections"], ["PropChair"])
        self.assertEqual(res["file_contents"]["meshes"], ["ChairMesh"])
        self.assertEqual(res["file_contents"]["materials"], ["ChairMat"])
        self.assertEqual(res["file_contents"]["images"], ["texA.png"])
        self.assertEqual(res["objects"], ["Chair", "ChairAnchor"])
        self.assertEqual(res["external_dependencies"], [])
        self.assertEqual(res["library_dependencies"], [])
        self.assertTrue(res["asset"]["marked"])
        self.assertEqual(res["asset"]["tags"], ["furniture", "가구"])
        self.assertEqual(res["asset"]["catalog_id"], uuid)
        self.assertEqual(glob.glob(os.path.join(self.tmp, "assets", "*.blend@")), [])

        # live scene untouched
        self.assertEqual(tuple(col.instance_offset), (0.0, 0.0, 0.0))
        self.assertIsNone(col.asset_data)
        self.assertFalse(col.use_fake_user)
        self.assertEqual(len(bpy.data.libraries), 0)
        self.assertEqual(img.filepath, img_path_before)

        # second call with overwrite -> OK and overwritten
        res2 = self.assert_ok(self.scene(dict(params, overwrite=True)))
        self.assertTrue(res2["overwritten"])
        self.assertEqual(res2["file_contents"], res["file_contents"])
        self.assertIsNone(col.asset_data)
        self.assertFalse(col.use_fake_user)

        # the written file is a valid marked asset
        bpy.ops.wm.read_factory_settings(use_empty=True)
        with bpy.data.libraries.load(target, link=True) as (df, dt):
            self.assertEqual(list(df.collections), ["PropChair"])
            dt.collections = ["PropChair"]
        linked = dt.collections[0]
        self.assertIsNotNone(linked.library)
        ad = linked.asset_data
        self.assertIsNotNone(ad)
        self.assertEqual(ad.description, "Wooden chair")
        self.assertEqual(ad.author, "studio")
        self.assertEqual(ad.catalog_id, uuid)
        self.assertEqual(sorted(t.name for t in ad.tags), ["furniture", "가구"])
        for got, exp in zip(linked.instance_offset, (5.0, 3.0, 0.0)):
            self.assertAlmostEqual(got, exp, places=4)
        limg = [i for i in bpy.data.images if i.library is not None]
        self.assertEqual(len(limg), 1)
        self.assertTrue(limg[0].filepath.startswith("//"), limg[0].filepath)

    def test_save_asset_blend_guards_overwrite_extension_mainfile_linked_empty(self):
        col, chair = self.make_prop()
        target = os.path.join(self.tmp, "assets", "Guard.blend")
        self.assert_ok(self.scene(self.save_params("PropChair", target)))

        self.assert_err(self.scene(self.save_params("PropChair", target)), "ALREADY_EXISTS")
        self.assert_err(self.scene(self.save_params("PropChair", os.path.join(self.tmp, "x.txt"))), "INVALID_PARAMS")
        self.assert_err(self.scene(self.save_params("PropChair", os.path.join(self.tmp, "x.blend1"))), "INVALID_PARAMS")
        self.assert_err(
            self.scene(self.save_params("PropChair", os.path.join(self.tmp, "startup.blend"))), "UNAUTHORIZED"
        )
        self.assert_err(
            self.scene(self.save_params("PropChair", os.path.join(self.tmp, "sub", "..", "x.blend"))),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.scene(self.save_params("PropChair", os.path.join(os.path.dirname(self.tmp), "out.blend"))),
            "UNAUTHORIZED",
        )

        # open main file guard
        main = os.path.join(self.tmp, "main.blend")
        bpy.ops.wm.save_as_mainfile(filepath=main)
        mtime = os.stat(main).st_mtime_ns
        with open(main, "rb") as fh:
            main_bytes = fh.read()
        self.assert_err(self.scene(self.save_params("PropChair", main, overwrite=True)), "INVALID_PARAMS")
        self.assertEqual(os.stat(main).st_mtime_ns, mtime)
        with open(main, "rb") as fh:
            self.assertEqual(fh.read(), main_bytes)

        # embedded NUL must not truncate to the open main file / an existing asset
        self.assert_err(self.scene(self.save_params("PropChair", main + "\x00.blend", overwrite=True)), "INVALID_PARAMS")
        self.assertEqual(os.stat(main).st_mtime_ns, mtime)
        with open(main, "rb") as fh:
            self.assertEqual(fh.read(), main_bytes)
        target_mtime = os.stat(target).st_mtime_ns
        self.assert_err(self.scene(self.save_params("PropChair", target + "\x00.blend", overwrite=True)), "INVALID_PARAMS")
        self.assertEqual(os.stat(target).st_mtime_ns, target_mtime)

        # empty / unknown
        self.make_collection("EmptyCol")
        self.assert_err(self.scene(self.save_params("EmptyCol", os.path.join(self.tmp, "e.blend"))), "INVALID_PARAMS")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "e.blend")))
        self.assert_err(self.scene(self.save_params("NoSuchCol", os.path.join(self.tmp, "n.blend"))), "NOT_FOUND")

        # linked collection
        lib_path = os.path.join(self.tmp, "libcol.blend")
        tmp_col = self.make_collection("LinkedOnly")
        self.make_mesh_object("LinkedObj", tmp_col)
        bpy.data.libraries.write(lib_path, {tmp_col})
        bpy.data.objects.remove(bpy.data.objects["LinkedObj"], do_unlink=True)
        bpy.data.collections.remove(tmp_col)
        with bpy.data.libraries.load(lib_path, link=True) as (df, dt):
            dt.collections = ["LinkedOnly"]
        bpy.context.scene.collection.children.link(dt.collections[0])
        self.assert_err(
            self.scene(self.save_params("LinkedOnly", os.path.join(self.tmp, "l.blend"))), "INVALID_PARAMS"
        )

        # out-of-collection parent -> external dependency
        dep_col = self.make_collection("DepCol")
        outside = bpy.data.objects.new("OutsideParent", None)
        bpy.context.scene.collection.objects.link(outside)
        child = self.make_mesh_object("DepChild", dep_col)
        child.parent = outside
        dep_target = os.path.join(self.tmp, "dep.blend")
        res = self.assert_ok(self.scene(self.save_params("DepCol", dep_target)))
        self.assertEqual(res["external_dependencies"], ["OutsideParent"])
        self.assertIn("external_dependencies", res["warnings"])
        self.assertEqual(glob.glob(os.path.join(self.tmp, "*.blend@")), [])

        # already marked collection keeps its tags
        col.asset_mark()
        col.asset_data.tags.new("keep")
        mark_target = os.path.join(self.tmp, "marked.blend")
        res = self.assert_ok(self.scene(self.save_params("PropChair", mark_target, asset_tags=["new"])))
        self.assertIn("new", res["asset"]["tags"])
        self.assertEqual([t.name for t in col.asset_data.tags], ["keep"])
        self.assertTrue(col.use_fake_user)
        self.assertEqual(tuple(col.instance_offset), (0.0, 0.0, 0.0))

    def test_save_asset_blend_failure_paths_restore_state_and_library_dependencies(self):
        col, chair = self.make_prop()
        col.asset_mark()
        col.asset_data.tags.new("keep")
        col.asset_data.description = "orig"
        col.asset_data.license = "CC0"
        col.instance_offset = (1.0, 2.0, 3.0)

        # read-only target + overwrite -> IO_ERROR, bytes unchanged, state restored
        target = os.path.join(self.tmp, "ro", "ReadOnly.blend")
        self.assert_ok(self.scene(self.save_params("PropChair", target, mark_asset=False)))
        with open(target, "rb") as fh:
            before_bytes = fh.read()
        os.chmod(target, stat.S_IREAD)
        try:
            err = self.assert_err(
                self.scene(
                    self.save_params(
                        "PropChair",
                        target,
                        overwrite=True,
                        asset_tags=["zzz"],
                        asset_description="changed",
                        instance_offset=[9.0, 9.0, 9.0],
                    )
                ),
                "IO_ERROR",
            )
            self.assertTrue(err["message"])
            with open(target, "rb") as fh:
                self.assertEqual(fh.read(), before_bytes)
            self.assertEqual(glob.glob(os.path.join(self.tmp, "ro", "*.blend@")), [])
        finally:
            os.chmod(target, stat.S_IWRITE | stat.S_IREAD)
        self.assertEqual(tuple(col.instance_offset), (1.0, 2.0, 3.0))
        self.assertTrue(col.use_fake_user)
        self.assertEqual([t.name for t in col.asset_data.tags], ["keep"])
        self.assertEqual(col.asset_data.description, "orig")
        self.assertEqual(col.asset_data.license, "CC0")

        # directory as target
        os.makedirs(os.path.join(self.tmp, "d.blend"))
        self.assert_err(self.scene(self.save_params("PropChair", os.path.join(self.tmp, "d.blend"))), "INVALID_PARAMS")

        # mark_asset false never touches an existing asset state
        mtarget = os.path.join(self.tmp, "nomark.blend")
        res = self.assert_ok(self.scene(self.save_params("PropChair", mtarget, mark_asset=False)))
        self.assertIn("collection_already_marked", res["warnings"])
        self.assertEqual(col.asset_data.license, "CC0")
        self.assertEqual([t.name for t in col.asset_data.tags], ["keep"])
        self.assertEqual(col.asset_data.description, "orig")
        self.assertTrue(col.use_fake_user)
        self.assertEqual(tuple(col.instance_offset), (1.0, 2.0, 3.0))

        # linked library dependency
        bpy.ops.wm.read_factory_settings(use_empty=True)
        libmesh = os.path.join(self.tmp, "libmesh.blend")
        mesh = bpy.data.meshes.new("LinkedMesh")
        bm = bmesh.new()
        bmesh.ops.create_cube(bm, size=1.0)
        bm.to_mesh(mesh)
        bm.free()
        bpy.data.libraries.write(libmesh, {mesh})
        bpy.ops.wm.read_factory_settings(use_empty=True)
        with bpy.data.libraries.load(libmesh, link=True) as (df, dt):
            dt.meshes = ["LinkedMesh"]
        dep_col = self.make_collection("DepAsset")
        uses = bpy.data.objects.new("UsesLinked", dt.meshes[0])
        dep_col.objects.link(uses)
        dtarget = os.path.join(self.tmp, "dep_asset.blend")
        res = self.assert_ok(self.scene(self.save_params("DepAsset", dtarget)))
        self.assertEqual([_norm(p) for p in res["library_dependencies"]], [_norm(libmesh)])
        self.assertIn("linked_library_dependencies", res["warnings"])

    def _make_junction(self, link, target):
        """Create an NTFS junction ``link`` -> ``target`` or skip with the concrete reason."""
        try:
            proc = subprocess.run(["cmd", "/c", "mklink", "/J", link, target], capture_output=True)
        except OSError as exc:
            self.skipTest(f"mklink /J could not be launched: {exc}")
        if proc.returncode != 0 or not os.path.isdir(link):
            detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace").strip()
            self.skipTest(f"mklink /J {link} -> {target} failed (rc={proc.returncode}): {detail}")

    @staticmethod
    def _drop_junction(link):
        """Remove only the junction itself (never its target contents)."""
        if os.path.isdir(link):
            os.rmdir(link)

    def test_save_asset_blend_junction_to_open_main_file(self):
        col, chair = self.make_prop()
        jx = os.path.join(self.tmp, "jx")
        self._make_junction(jx, self.tmp)
        try:
            self._check_main_file_junction(jx)
        finally:
            self._drop_junction(jx)

    def _check_main_file_junction(self, jx):
        bpy.ops.wm.save_as_mainfile(filepath=os.path.join(jx, "main.blend"))
        main = os.path.join(self.tmp, "main.blend")
        self.assertTrue(os.path.isfile(main))
        with open(main, "rb") as fh:
            main_bytes = fh.read()
        self.assert_err(self.scene(self.save_params("PropChair", main, overwrite=True)), "INVALID_PARAMS")
        with open(main, "rb") as fh:
            self.assertEqual(fh.read(), main_bytes)

    def test_save_asset_blend_junction_cannot_hide_blender_config_dir(self):
        # independent of the first junction scenario: the rules apply to the canonical path
        col, chair = self.make_prop()
        cfg = os.path.join(self.tmp, "Blender Foundation", "Blender", "5.2", "config")
        os.makedirs(cfg)
        jc = os.path.join(self.tmp, "innocent")
        self._make_junction(jc, cfg)
        try:
            self.assert_err(
                self.scene(self.save_params("PropChair", os.path.join(jc, "x.blend"))), "UNAUTHORIZED"
            )
            self.assertFalse(os.path.exists(os.path.join(cfg, "x.blend")))
        finally:
            self._drop_junction(jc)

    def test_blend_path_rules_on_direct_bridge_calls(self):
        txt = os.path.join(self.tmp, "x.txt")
        self.assert_err(self.scene({"action": "append_blend", "filepath": txt, "collections": ["A"]}), "INVALID_PARAMS")
        self.assert_err(self.scene({"action": "link_blend", "filepath": txt, "collections": ["A"]}), "INVALID_PARAMS")
        self.assert_err(self.scene({"action": "list_blend_contents", "filepath": txt}), "INVALID_PARAMS")
        self.assert_err(self.scene({"action": "save_file", "filepath": txt}), "INVALID_PARAMS")
        self.assertFalse(os.path.exists(txt))
        self.assert_err(self.scene({"action": "save_file", "filepath": txt + "\x00.blend"}), "INVALID_PARAMS")
        self.assertFalse(os.path.exists(txt))
        self.assert_err(
            self.scene({"action": "save_file", "filepath": os.path.join(self.tmp, "note.txt:.blend")}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.scene({"action": "open_file", "filepath": os.path.join(self.tmp, "a.blend1")}), "INVALID_PARAMS"
        )
        startup = os.path.join(self.tmp, "startup.blend")
        with open(startup, "wb") as fh:
            fh.write(b"not a blend")
        self.assert_err(self.scene({"action": "open_file", "filepath": startup}), "UNAUTHORIZED")
        self.assert_err(
            self.scene({"action": "save_file", "filepath": os.path.join(self.tmp, "UserPref.blend")}), "UNAUTHORIZED"
        )


    # ---- Task 3 helpers ------------------------------------------------
    def make_rig(self, name="Rig", col=None):
        arm_data = bpy.data.armatures.new(name + "Data")
        rig = bpy.data.objects.new(name, arm_data)
        (col or bpy.context.scene.collection).objects.link(rig)
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        root = arm_data.edit_bones.new("root")
        root.head, root.tail = (0, 0, 0), (0, 0, 1)
        head = arm_data.edit_bones.new("head")
        head.head, head.tail = (0, 0, 1), (0, 0.5, 1.8)
        head.roll = 0.7
        head.parent = root
        bpy.ops.object.mode_set(mode="OBJECT")
        rig.location = (1.0, -2.0, 0.5)
        rig.scale = (1.0, 2.0, 1.0)
        rig.rotation_euler = (0.0, 0.0, math.radians(30))
        pb = rig.pose.bones["head"]
        pb.rotation_mode = "XYZ"
        pb.rotation_euler = (math.radians(20), 0.0, math.radians(15))
        bpy.context.view_layer.update()
        return rig

    def max_diff(self, a, b):
        return max(abs(a[i][j] - b[i][j]) for i in range(4) for j in range(4))

    def make_empty(self, name, col=None, loc=(0, 0, 0)):
        o = bpy.data.objects.new(name, None)
        (col or bpy.context.scene.collection).objects.link(o)
        o.location = loc
        return o

    def assert_world_kept(self, child, before, tol=1e-4):
        bpy.context.view_layer.update()
        self.assertLessEqual(self.max_diff(child.matrix_world, before), tol, child.name)

    # ---- Task 3 --------------------------------------------------------
    def test_reparent_keep_world_analytic_hidden_excluded_constrained(self):
        rig = self.make_rig()
        vl = bpy.context.view_layer

        def child_cube(name, col=None, loc=(0.3, 0.2, 1.9)):
            c = self.make_mesh_object(name, col or bpy.context.scene.collection, loc=loc, size=0.2)
            c.rotation_euler = (0.1, 0.7, 0.3)
            vl.update()
            return c

        # 1. hide_viewport child
        c1 = child_cube("C1")
        w1, b1 = c1.matrix_world.copy(), c1.matrix_basis.copy()
        c1.hide_viewport = True
        r = bmb._reparent_keep_world(c1, rig, "BONE", "head")
        c1.hide_viewport = False
        self.assert_world_kept(c1, w1)
        self.assertEqual(c1.parent_type, "BONE")
        self.assertLess(self.max_diff(c1.matrix_basis, b1), 1e-9)
        self.assertLess(r["world_error"], 1e-4)

        # 2. child in an excluded collection
        ex = bpy.data.collections.new("Excl")
        bpy.context.scene.collection.children.link(ex)
        c2 = child_cube("C2", ex)
        w2, b2 = c2.matrix_world.copy(), c2.matrix_basis.copy()
        lc = vl.layer_collection.children["Excl"]
        lc.exclude = True
        vl.update()
        r = bmb._reparent_keep_world(c2, rig, "BONE", "head")
        self.assertEqual(r["world_check"], "analytic")
        lc.exclude = False
        self.assert_world_kept(c2, w2)
        self.assertLess(self.max_diff(c2.matrix_basis, b2), 1e-9)

        # 3. unparented child with TRACK_TO
        aim = self.make_empty("Aim", loc=(4, 4, 4))
        c3 = child_cube("C3")
        con = c3.constraints.new("TRACK_TO")
        con.target = aim
        vl.update()
        w3, b3 = c3.matrix_world.copy(), c3.matrix_basis.copy()
        r = bmb._reparent_keep_world(c3, rig, "BONE", "head")
        self.assert_world_kept(c3, w3)
        self.assertLess(self.max_diff(c3.matrix_basis, b3), 1e-9)

        # 4. child already parented to a non-uniformly scaled EMPTY with non-identity parent inverse
        par = self.make_empty("Par", loc=(2, 1, 0))
        par.scale = (2.0, 0.5, 1.0)
        par.rotation_euler = (0.2, 0.0, 0.5)
        c4 = child_cube("C4")
        c4.parent = par
        c4.matrix_parent_inverse = mathutils.Matrix.Translation((0.3, 0.1, 0.0)) @ mathutils.Matrix.Rotation(0.4, 4, "Z")
        vl.update()
        w4, b4 = c4.matrix_world.copy(), c4.matrix_basis.copy()
        r = bmb._reparent_keep_world(c4, rig, "BONE", "head")
        self.assert_world_kept(c4, w4)
        self.assertLess(self.max_diff(c4.matrix_basis, b4), 1e-9)
        self.assertEqual(r["world_check"], "evaluated")

        # 5. use_relative_parent bone
        rig.data.bones["head"].use_relative_parent = True
        c5 = child_cube("C5")
        w5 = c5.matrix_world.copy()
        bmb._reparent_keep_world(c5, rig, "BONE", "head")
        self.assert_world_kept(c5, w5)
        rig.data.bones["head"].use_relative_parent = False

        # 6. OBJECT parent
        c6 = child_cube("C6")
        w6 = c6.matrix_world.copy()
        bmb._reparent_keep_world(c6, par, "OBJECT")
        self.assert_world_kept(c6, w6)
        self.assertEqual(c6.parent, par)

        # 7. idempotent re-parent to the same bone
        r = bmb._reparent_keep_world(c1, rig, "BONE", "head")
        self.assertLess(r["world_error"], 1e-5)
        self.assert_world_kept(c1, w1)

        # 8. zero-scale rig -> INVALID_PARAMS, child untouched
        c8 = child_cube("C8")
        c8.parent = par
        vl.update()
        prev = (c8.parent, c8.parent_type, c8.matrix_parent_inverse.copy())
        saved_scale = tuple(rig.scale)
        rig.scale = (0.0, 0.0, 0.0)
        vl.update()
        with self.assertRaises(bmb.BridgeError) as cm:
            bmb._reparent_keep_world(c8, rig, "BONE", "head")
        self.assertEqual(cm.exception.code, "INVALID_PARAMS")
        self.assertEqual((c8.parent, c8.parent_type), prev[:2])
        self.assertLess(self.max_diff(c8.matrix_parent_inverse, prev[2]), 1e-12)
        rig.scale = saved_scale

        # 9. rig in an excluded collection -> CONTEXT_ERROR, child untouched
        rc = bpy.data.collections.new("RigCol")
        bpy.context.scene.collection.children.link(rc)
        rig2 = self.make_rig("Rig2", rc)
        c9 = child_cube("C9")
        vl.layer_collection.children["RigCol"].exclude = True
        vl.update()
        with self.assertRaises(bmb.BridgeError) as cm:
            bmb._reparent_keep_world(c9, rig2, "BONE", "head")
        self.assertEqual(cm.exception.code, "CONTEXT_ERROR")
        self.assertIsNone(c9.parent)

    def test_replace_with_collection_preserves_world_parent_collections_children_and_cleans_data(self):
        sc_root = bpy.context.scene.collection
        hi = bpy.data.collections.new("ChairHi")
        self.make_mesh_object("ChairHiObj", hi, size=1.0)
        hi.instance_offset = (0.0, 0.0, -0.5)
        setc = self.make_collection("Set")
        anchor = self.make_empty("Anchor", setc, loc=(1.0, 2.0, 0.0))
        anchor.rotation_euler = (0.0, 0.0, math.radians(20))
        anchor.scale = (1.5, 1.0, 0.7)
        bpy.context.view_layer.update()

        def make_placeholder(name, mesh_name):
            ph = self.make_mesh_object(name, setc, loc=(3.0, 0.0, 0.0), mesh_name=mesh_name)
            ph.rotation_euler = (0.0, 0.0, math.radians(45))
            ph.scale = (2.0, 2.0, 2.0)
            mat = bpy.data.materials.new(mesh_name + "Mat")
            ph.data.materials.append(mat)
            ph.parent = anchor
            ph.matrix_parent_inverse = anchor.matrix_world.inverted() @ mathutils.Matrix.Translation((0.1, 0.0, 0.0))
            bpy.context.view_layer.update()
            return ph

        ph = make_placeholder("Chair_PH", "PlaceM")
        ph["mcp_tag"] = "x"
        ph.keyframe_insert("location", frame=1)
        self.assertIsNotNone(ph.animation_data.action_slot)
        aim = self.make_empty("Aim", setc, loc=(5, 5, 5))
        kid = self.make_empty("PH_Child", setc, loc=(0.0, 0.0, 1.0))
        kid.parent = ph
        kid.matrix_parent_inverse = ph.matrix_world.inverted()
        hid = self.make_mesh_object("PH_HiddenChild", setc, loc=(0.5, 0.5, 0.5), size=0.2)
        hid.parent = ph
        hid.matrix_parent_inverse = ph.matrix_world.inverted()
        con = hid.constraints.new("TRACK_TO")
        con.target = aim
        bpy.context.view_layer.update()
        ph_world = ph.matrix_world.copy()
        kid_world, kid_basis = kid.matrix_world.copy(), kid.matrix_basis.copy()
        hid_world, hid_basis = hid.matrix_world.copy(), hid.matrix_basis.copy()
        mpi = ph.matrix_parent_inverse.copy()
        hid.hide_viewport = True

        res = self.assert_ok(self.obj_update({"name": "Chair_PH", "replace_with_collection": "ChairHi"}))
        rep = res["replaced"]
        self.assertEqual(rep["instance"], "Chair_PH")
        self.assertEqual(rep["placeholder"], "Chair_PH")
        self.assertEqual(rep["collection"], "ChairHi")
        self.assertFalse(rep["already_instance"])
        self.assertEqual(sorted(rep["children_reparented"]), ["PH_Child", "PH_HiddenChild"])
        self.assertIn("PlaceM", rep["removed_data"])
        self.assertEqual(rep["instance_offset"], [0.0, 0.0, -0.5])
        self.assertEqual(res["name"], "Chair_PH")

        inst = bpy.data.objects["Chair_PH"]
        self.assertEqual(inst.type, "EMPTY")
        self.assertEqual(inst.instance_type, "COLLECTION")
        self.assertEqual(inst.instance_collection, hi)
        hid.hide_viewport = False
        bpy.context.view_layer.update()
        self.assertLessEqual(self.max_diff(inst.matrix_world, ph_world), 1e-5)
        self.assertEqual(inst.parent, anchor)
        self.assertLess(self.max_diff(inst.matrix_parent_inverse, mpi), 1e-6)
        self.assertEqual([c.name for c in inst.users_collection], ["Set"])
        self.assertLessEqual(self.max_diff(kid.matrix_world, kid_world), 1e-5)
        self.assertLessEqual(self.max_diff(hid.matrix_world, hid_world), 1e-5)
        self.assertLess(self.max_diff(kid.matrix_basis, kid_basis), 1e-9)
        self.assertLess(self.max_diff(hid.matrix_basis, hid_basis), 1e-9)
        self.assertEqual(kid.parent, inst)
        self.assertEqual(hid.parent, inst)
        self.assertIsNotNone(inst.animation_data)
        self.assertIsNotNone(inst.animation_data.action)
        self.assertIsNotNone(inst.animation_data.action_slot)
        self.assertEqual(inst["mcp_tag"], "x")
        self.assertNotIn("PlaceM", bpy.data.meshes)
        self.assertNotIn("PlaceMMat", bpy.data.materials)

        # idempotent repeat
        n_before = len(bpy.data.objects)
        res2 = self.assert_ok(self.obj_update({"name": "Chair_PH", "replace_with_collection": "ChairHi"}))
        self.assertTrue(res2["replaced"]["already_instance"])
        self.assertEqual(len(bpy.data.objects), n_before)

        # keep_name false -> sanitize_name("<col>_Inst"), Blender suffixes on collision
        make_placeholder("Chair_PH2", "PlaceM2")
        res3 = self.assert_ok(
            self.obj_update({"name": "Chair_PH2", "replace_with_collection": "ChairHi", "keep_name": False})
        )
        self.assertEqual(res3["replaced"]["instance"], "ChairHi_Inst")
        self.assertNotIn("Chair_PH2", bpy.data.objects)
        make_placeholder("Chair_PH3", "PlaceM3")
        res4 = self.assert_ok(
            self.obj_update({"name": "Chair_PH3", "replace_with_collection": "ChairHi", "keep_name": False})
        )
        self.assertNotEqual(res4["replaced"]["instance"], "ChairHi_Inst")
        self.assertTrue(res4["replaced"]["instance"].startswith("ChairHi_Inst"))

        # conflicting params are rejected before any change
        make_placeholder("Chair_PH4", "PlaceM4")
        self.assert_err(
            self.obj_update({"name": "Chair_PH4", "replace_with_collection": "ChairHi", "duplicate_mode": "COPY"}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.obj_update({"name": "Chair_PH4", "replace_with_collection": "ChairHi", "apply_transform": True}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.obj_update({"name": "Chair_PH4", "collection_library": os.path.join(self.tmp, "l.blend")}),
            "INVALID_PARAMS",
        )
        self.assertIn("Chair_PH4", bpy.data.objects)
        self.assertEqual(bpy.data.objects["Chair_PH4"].type, "MESH")

    def test_replace_and_placements_block_armature_collections_and_resolve_linked_vs_local(self):
        lib_path = os.path.join(self.tmp, "lib.blend")
        hi = bpy.data.collections.new("ChairHi")
        bpy.context.scene.collection.children.link(hi)
        self.make_mesh_object("ChairHiObj", hi)
        bpy.data.libraries.write(lib_path, {hi})
        bpy.data.objects.remove(bpy.data.objects["ChairHiObj"], do_unlink=True)
        local_obj = self.make_mesh_object("LocalObj", hi)

        # identity self-replacement: the object really is inside the local collection
        self.assert_err(self.obj_update({"name": "LocalObj", "replace_with_collection": "ChairHi"}), "INVALID_PARAMS")
        self.assertIn("LocalObj", bpy.data.objects)

        # link the file's ChairHi next to the local one
        with bpy.data.libraries.load(lib_path, link=True) as (df, dt):
            dt.collections = ["ChairHi"]
        linked = dt.collections[0]
        self.assertIsNotNone(linked.library)
        ph1 = self.make_mesh_object("Ph1", bpy.context.scene.collection, loc=(1, 2, 3))
        err = self.assert_err(self.obj_update({"name": "Ph1", "replace_with_collection": "ChairHi"}), "INVALID_PARAMS")
        self.assertEqual(len(err["details"]["candidates"]), 2)

        res = self.assert_ok(
            self.obj_update({"name": "Ph1", "replace_with_collection": "ChairHi", "collection_library": lib_path})
        )
        inst1 = bpy.data.objects[res["replaced"]["instance"]]
        self.assertIsNotNone(inst1.instance_collection.library)
        self.assertEqual(inst1.instance_collection, linked)
        self.assertEqual(_norm(res["replaced"]["library"]), _norm(lib_path))

        # linked collection contains 'ChairHiObj'; a local placeholder of the same name is not self-replacement
        names = [o.name for o in linked.all_objects]
        self.assertEqual(names, ["ChairHiObj"])
        same = self.make_mesh_object("ChairHiObj", bpy.context.scene.collection, loc=(7, 0, 0))
        self.assertIsNone(same.library)
        self.assertEqual(same.name, "ChairHiObj")
        res = self.assert_ok(
            self.obj_update({"name": "ChairHiObj", "replace_with_collection": "ChairHi", "collection_library": lib_path})
        )
        self.assertEqual(res["replaced"]["instance"], "ChairHiObj")
        self.assertEqual(bpy.data.objects["ChairHiObj"].instance_collection, linked)
        self.assertIsNone(bpy.data.objects["ChairHiObj"].library)

        # unknown library collection
        ph_x = self.make_mesh_object("PhX", bpy.context.scene.collection)
        self.assert_err(
            self.obj_update({"name": "PhX", "replace_with_collection": "NoSuch", "collection_library": lib_path}),
            "NOT_FOUND",
        )
        self.assert_err(self.obj_update({"name": "PhX", "replace_with_collection": "NoSuch"}), "NOT_FOUND")

        # armature collections
        arm_col = bpy.data.collections.new("ArmCol")
        bpy.context.scene.collection.children.link(arm_col)
        arm = bpy.data.objects.new("ArmObj", bpy.data.armatures.new("ArmData"))
        arm_col.objects.link(arm)
        self.assert_err(self.obj_update({"name": "PhX", "replace_with_collection": "ArmCol"}), "UNSUPPORTED")
        self.assertEqual(bpy.data.objects["PhX"].type, "MESH")
        armi = bpy.data.objects.new("ArmInst", None)
        armi.instance_type = "COLLECTION"
        armi.instance_collection = arm_col
        bpy.context.scene.collection.objects.link(armi)
        for mode in ("LINKED", "COPY"):
            n = len(bpy.data.objects)
            self.assert_err(
                self.obj_update(
                    {"name": "ArmInst", "duplicate_mode": mode, "placements": [{"location": [0, 0, 0]}]}
                ),
                "UNSUPPORTED",
            )
            self.assertEqual(len(bpy.data.objects), n)
            self.assert_err(
                self.obj_update({"name": "ArmInst", "duplicate_mode": mode, "count": 1}), "UNSUPPORTED"
            )
            self.assertEqual(len(bpy.data.objects), n)
        # nested instancer containing an armature is still blocked
        outer_col = bpy.data.collections.new("OuterCol")
        bpy.context.scene.collection.children.link(outer_col)
        outer_col.objects.link(bpy.data.objects.new("Nest", None))
        nest = bpy.data.objects["Nest"]
        nest.instance_type = "COLLECTION"
        nest.instance_collection = arm_col
        self.assert_err(self.obj_update({"name": "PhX", "replace_with_collection": "OuterCol"}), "UNSUPPORTED")
        # armature placeholder
        self.assert_err(self.obj_update({"name": "ArmObj", "replace_with_collection": "ChairHi"}), "UNSUPPORTED")
        self.assertEqual(bpy.data.objects["ArmObj"].type, "ARMATURE")

    def test_placements_linked_and_copy_world_transforms_and_animation_rules(self):
        vl = bpy.context.view_layer
        par = self.make_empty("SrcParent", loc=(1.0, 1.0, 0.0))
        par.rotation_euler = (0.0, 0.0, math.radians(30))
        src = self.make_mesh_object("Src", bpy.context.scene.collection, loc=(0.0, 1.0, 0.0), size=0.5)
        src.parent = par
        src.keyframe_insert("location", frame=1)
        vl.update()
        src_q = src.matrix_world.to_quaternion()
        src_s = src.matrix_world.to_scale()
        params = {
            "name": "Src",
            "duplicate_mode": "LINKED",
            "placements": [
                {"location": [0, 5, 0], "rotation_deg": [0, 0, 90], "scale": [1, 2, 1], "name": "Chair_A"},
                {"location": [2, 5, 0]},
            ],
        }
        res = self.assert_ok(self.obj_update(params))
        self.assertEqual(len(res["placements"]), 2)
        self.assertEqual(res["placements"][0]["name"], "Chair_A")
        self.assertTrue(any("anim" in w.lower() for w in res["warnings"]), res["warnings"])
        a = bpy.data.objects["Chair_A"]
        b = bpy.data.objects[res["placements"][1]["name"]]
        vl.update()
        for o in (a, b):
            self.assertIs(o.data, src.data)
            self.assertIsNone(o.parent)
            self.assertTrue(o.animation_data is None or o.animation_data.action is None)
            self.assertEqual([c.name for c in o.users_collection], [c.name for c in src.users_collection])
        for got, exp in zip(a.matrix_world.translation, (0, 5, 0)):
            self.assertAlmostEqual(got, exp, places=5)
        for got, exp in zip(a.matrix_world.to_scale(), (1, 2, 1)):
            self.assertAlmostEqual(got, exp, places=5)
        for got, exp in zip(a.matrix_world.to_euler(), (0, 0, math.radians(90))):
            self.assertAlmostEqual(got, exp, places=5)
        for got, exp in zip(b.matrix_world.translation, (2, 5, 0)):
            self.assertAlmostEqual(got, exp, places=5)
        self.assertLess(abs(b.matrix_world.to_quaternion().rotation_difference(src_q).angle), 1e-4)
        for got, exp in zip(b.matrix_world.to_scale(), src_s):
            self.assertAlmostEqual(got, exp, places=5)
        # source untouched
        self.assertIsNotNone(src.animation_data.action)
        self.assertEqual(src.parent, par)

        # COPY -> separate data
        res = self.assert_ok(
            self.obj_update({"name": "Src", "duplicate_mode": "COPY", "placements": [{"location": [4, 4, 0]}]})
        )
        c = bpy.data.objects[res["placements"][0]["name"]]
        self.assertIsNot(c.data, src.data)
        self.assertEqual(c.data.users, 1)

        # D12: placements without duplicate_mode behave as LINKED
        res = self.assert_ok(self.obj_update({"name": "Src", "placements": [{"location": [6, 4, 0]}]}))
        d = bpy.data.objects[res["placements"][0]["name"]]
        self.assertIs(d.data, src.data)
        self.assert_err(
            self.obj_update({"name": "Src", "duplicate_mode": "NONE", "placements": [{"location": [0, 0, 0]}]}),
            "INVALID_PARAMS",
        )
        self.assert_err(
            self.obj_update({"name": "Src", "placements": [{"location": [0, 0, 0]}], "count": 2}), "INVALID_PARAMS"
        )

        # name collision -> ALREADY_EXISTS and nothing created
        n = len(bpy.data.objects)
        self.assert_err(
            self.obj_update(
                {
                    "name": "Src",
                    "placements": [{"location": [0, 0, 0], "name": "Fresh"}, {"location": [1, 0, 0], "name": "Src"}],
                }
            ),
            "ALREADY_EXISTS",
        )
        self.assertEqual(len(bpy.data.objects), n)
        self.assertNotIn("Fresh", bpy.data.objects)

        # EMPTY collection instancer (data is None) can be COPY-placed
        col = bpy.data.collections.new("PropCol")
        self.make_mesh_object("PropObj", col)
        inst = bpy.data.objects.new("Inst", None)
        inst.instance_type = "COLLECTION"
        inst.instance_collection = col
        bpy.context.scene.collection.objects.link(inst)
        res = self.assert_ok(
            self.obj_update({"name": "Inst", "duplicate_mode": "COPY", "placements": [{"location": [9, 9, 0]}]})
        )
        e = bpy.data.objects[res["placements"][0]["name"]]
        self.assertIsNone(e.data)
        self.assertIs(e.instance_collection, col)

    def test_copy_duplicate_separates_object_and_data_actions_with_slots(self):
        cam_data = bpy.data.cameras.new("CamD")
        cam = bpy.data.objects.new("Cam", cam_data)
        bpy.context.scene.collection.objects.link(cam)
        cam.keyframe_insert("location", frame=1)
        cam_data.keyframe_insert("lens", frame=1)
        src_action = cam.animation_data.action
        self.assertIs(cam_data.animation_data.action, src_action)
        self.assertEqual(cam.animation_data.action_slot.identifier, "OBCam")
        self.assertEqual(cam_data.animation_data.action_slot.identifier, "CACamD")
        n_actions = len(bpy.data.actions)
        res = self.assert_ok(self.obj_update({"name": "Cam", "duplicate_mode": "COPY", "count": 1}))
        dup = bpy.data.objects[res["duplicates"][0]]
        self.assertIsNot(dup.data, cam_data)
        new_action = dup.animation_data.action
        self.assertIsNot(new_action, src_action)
        self.assertIs(dup.data.animation_data.action, new_action)
        self.assertEqual(dup.animation_data.action_slot.identifier, "OBCam")
        self.assertEqual(dup.data.animation_data.action_slot.identifier, "CACamD")
        self.assertEqual(len(bpy.data.actions), n_actions + 1)

        cb_dup = anim_utils.animdata_get_channelbag_for_assigned_slot(dup.data.animation_data)
        fc = next(f for f in cb_dup.fcurves if f.data_path == "lens")
        fc.keyframe_points[0].co.y = 99.0
        cb_src = anim_utils.animdata_get_channelbag_for_assigned_slot(cam_data.animation_data)
        fc_src = next(f for f in cb_src.fcurves if f.data_path == "lens")
        self.assertAlmostEqual(fc_src.keyframe_points[0].co.y, 50.0, places=3)

    def test_object_update_background_image_redirects_to_camera_timeline(self):
        err = self.assert_err(
            self.obj_update({"name": "Nope", "background_image": {"filepath": os.path.join(self.tmp, "a.png")}}),
            "UNSUPPORTED",
        )
        self.assertIn("camera_timeline", err["message"])


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestAssetsPhase3)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
