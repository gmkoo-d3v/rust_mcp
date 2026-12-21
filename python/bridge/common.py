from contextlib import contextmanager
import math
import os
import re

import bpy
from bpy_extras import anim_utils
import mathutils
import numpy as np

from .errors import BridgeError
from .security import sanitize_name

_AXIS_VECS = {"X": (1.0, 0.0, 0.0), "Y": (0.0, 1.0, 0.0), "Z": (0.0, 0.0, 1.0)}
_KEY_INTERPOLATIONS = ("CONSTANT", "LINEAR", "BEZIER")
_OPENPOSE_FORMATS = ("RAW", "COCO18", "BODY25")
_LINEART_STYLES = ("fast_workbench", "freestyle")
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$")


def set_rotation_deg(target, rot_deg):
    euler = mathutils.Euler(tuple(math.radians(float(v)) for v in rot_deg), "XYZ")
    mode = target.rotation_mode
    if mode == "QUATERNION":
        target.rotation_quaternion = euler.to_quaternion()
    elif mode == "AXIS_ANGLE":
        axis, angle = euler.to_quaternion().to_axis_angle()
        target.rotation_axis_angle = (angle, axis.x, axis.y, axis.z)
    else:
        target.rotation_euler = euler.to_quaternion().to_euler(mode)


def get_rotation_deg(target) -> list[float]:
    mode = target.rotation_mode
    if mode == "QUATERNION":
        euler = target.rotation_quaternion.to_euler("XYZ")
    elif mode == "AXIS_ANGLE":
        aa = target.rotation_axis_angle
        euler = mathutils.Quaternion((aa[1], aa[2], aa[3]), aa[0]).to_euler("XYZ")
    else:
        euler = target.rotation_euler.to_quaternion().to_euler("XYZ")
    return [math.degrees(euler.x), math.degrees(euler.y), math.degrees(euler.z)]


@contextmanager
def mode_guard():
    vl = bpy.context.view_layer
    active = vl.objects.active
    prev_name, prev_mode = (active.name, active.mode) if active else (None, None)
    prev_selected = [o.name for o in vl.objects if o.select_get()] if active else []
    if active and active.mode != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except Exception:
            pass
    try:
        yield
    finally:
        if prev_name and prev_name in bpy.data.objects:
            obj = bpy.data.objects[prev_name]
            try:
                vl.objects.active = obj
                if prev_mode and prev_mode != "OBJECT":
                    for o in list(vl.objects):
                        try:
                            o.select_set(False)
                        except Exception:
                            pass
                    for nm in prev_selected:
                        so = bpy.data.objects.get(nm)
                        if so is not None and nm in vl.objects:
                            try:
                                so.select_set(True)
                            except Exception:
                                pass
                    try:
                        obj.select_set(True)
                    except Exception:
                        pass
                if prev_mode and obj.mode != prev_mode:
                    bpy.ops.object.mode_set(mode=prev_mode)
            except Exception:
                pass


def to_json_safe(val, depth=0):
    if depth > 64:
        return repr(val)
    if isinstance(val, float):
        return val if math.isfinite(val) else str(val)
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, (mathutils.Vector, mathutils.Color, mathutils.Euler, mathutils.Quaternion)):
        return [to_json_safe(float(x), depth + 1) for x in val]
    if isinstance(val, mathutils.Matrix):
        return [[to_json_safe(float(c), depth + 1) for c in row] for row in val]
    if isinstance(val, bpy.types.bpy_struct):
        return {"type": type(val).__name__, "name": getattr(val, "name", repr(val))}
    if isinstance(val, dict):
        return {str(k): to_json_safe(v, depth + 1) for k, v in val.items()}
    if isinstance(val, (list, tuple, set)):
        return [to_json_safe(x, depth + 1) for x in val]
    return repr(val)


def _snapshot_rna_value(val):
    if isinstance(val, bpy.types.bpy_struct):
        return val
    if isinstance(val, (mathutils.Vector, mathutils.Color, mathutils.Euler, mathutils.Quaternion, mathutils.Matrix)):
        return val.copy()
    if isinstance(val, bpy.types.bpy_prop_array) or isinstance(val, (list, tuple)):
        return tuple(val)
    if isinstance(val, (dict, set)):
        return val.copy()
    return val


def _get_object(name: str):
    obj = bpy.data.objects.get(name)
    if obj is None:
        raise BridgeError("NOT_FOUND", f"Object '{name}' not found")
    return obj


def _link_object_collection(obj, collection_name: str | None):
    scene_root = bpy.context.scene.collection
    if collection_name:
        cname = sanitize_name(collection_name)
        col = bpy.data.collections.get(cname) or bpy.data.collections.new(cname)
        if col is not scene_root and col not in scene_root.children_recursive:
            scene_root.children.link(col)
    else:
        col = scene_root
    if obj.name not in col.objects:
        col.objects.link(obj)
    for other in list(obj.users_collection):
        if other != col:
            other.objects.unlink(obj)


def _descendant_names(root_obj) -> set[str]:
    out, stack = {root_obj.name}, [root_obj]
    while stack:
        cur = stack.pop()
        for ch in bpy.data.objects:
            if ch.parent == cur and ch.name not in out:
                out.add(ch.name)
                stack.append(ch)
    return out


def _parent_linear_space(obj) -> mathutils.Matrix:
    if obj.parent is None:
        return mathutils.Matrix.Identity(4)
    ps = _parent_space(obj.parent, obj.parent_type, obj.parent_bone)
    if ps is not None:
        L = ps @ obj.matrix_parent_inverse
    else:
        deps = bpy.context.evaluated_depsgraph_get()
        if not obj.evaluated_get(deps).is_evaluated or _has_enabled_constraints(obj):
            raise BridgeError("CONTEXT_ERROR", f"Cannot measure parent space of '{obj.name}' (parent_type {obj.parent_type}): not evaluated or constrained")
        L = obj.matrix_world @ obj.matrix_basis.inverted_safe()
    if abs(L.to_3x3().determinant()) < 1e-12:
        raise BridgeError("INVALID_PARAMS", f"Degenerate parent space for '{obj.name}' (zero scale?)")
    return L


def _world_delta_to_local(obj, dw) -> mathutils.Vector:
    return _parent_linear_space(obj).to_3x3().inverted() @ mathutils.Vector(dw)


def _translate_world(obj, dw) -> None:
    obj.location = obj.location + _world_delta_to_local(obj, dw)
    bpy.context.view_layer.update()


def _set_world_location(obj, p) -> None:
    target = mathutils.Vector(p)
    for _ in range(2):
        bpy.context.view_layer.update()
        delta = target - obj.matrix_world.translation
        if delta.length < 1e-9:
            return
        _translate_world(obj, delta)


def _local_rotation_matrix(obj) -> mathutils.Matrix:
    mode = obj.rotation_mode
    if mode == "QUATERNION":
        return obj.rotation_quaternion.normalized().to_matrix()
    if mode == "AXIS_ANGLE":
        aa = obj.rotation_axis_angle
        axis = mathutils.Vector((aa[1], aa[2], aa[3]))
        return mathutils.Matrix.Identity(3) if axis.length < 1e-9 else mathutils.Quaternion(axis, aa[0]).to_matrix()
    return obj.rotation_euler.to_matrix()


def _set_local_rotation_matrix(obj, R_l) -> None:
    mode = obj.rotation_mode
    if mode == "QUATERNION":
        q = R_l.to_quaternion()
        if q.dot(obj.rotation_quaternion) < 0.0:
            q.negate()
        obj.rotation_quaternion = q
    elif mode == "AXIS_ANGLE":
        axis, angle = R_l.to_quaternion().to_axis_angle()
        obj.rotation_axis_angle = (angle, axis.x, axis.y, axis.z)
    else:
        obj.rotation_euler = R_l.to_euler(mode, obj.rotation_euler)


def _local_rotation_for_world_basis(obj, R_w, primary: str) -> mathutils.Matrix:
    inv = _parent_linear_space(obj).to_3x3().inverted()
    R_w, primary = mathutils.Matrix(R_w).to_3x3(), primary.upper()
    a = inv @ (R_w @ mathutils.Vector(_AXIS_VECS[primary]))
    if a.length < 1e-12:
        raise BridgeError("INVALID_PARAMS", f"Degenerate parent space for '{obj.name}'")
    a.normalize()
    sec = "Y" if primary == "Z" else "Z"
    b = None
    for cand in (sec, "X", "Y", "Z"):
        if cand == primary:
            continue
        v = inv @ (R_w @ mathutils.Vector(_AXIS_VECS[cand]))
        v = v - a * v.dot(a)
        if v.length > 1e-9:
            b = v.normalized()
            break
    if b is None:
        raise BridgeError("INVALID_PARAMS", f"Cannot build a local basis for '{obj.name}'")
    if primary == "Z":
        x = b.cross(a)
        y, z = b, a
    elif primary == "Y":
        x = a.cross(b)
        y, z = a, b
    else:
        y = b.cross(a)
        x, z = a, b
    return mathutils.Matrix((x, y, z)).transposed()


def _world_rotation_basis(obj) -> mathutils.Matrix:
    m3 = obj.matrix_world.to_3x3()
    z = m3.col[2].normalized()
    y = m3.col[1] - z * m3.col[1].dot(z)
    if y.length < 1e-9:
        y = m3.col[0].cross(z)
    y.normalize()
    x = y.cross(z)
    return mathutils.Matrix((x, y, z)).transposed()


def _aim_world_rotation(dir_w, track: str):
    d = mathutils.Vector(dir_w)
    if d.length < 1e-6:
        return None
    d.normalize()
    return d.to_track_quat("-Z", "Y").to_matrix() if track == "-Z" else d.to_track_quat("Y", "Z").to_matrix()


def _aim_world_dir(obj, dir_w, track: str) -> bool:
    R_w = _aim_world_rotation(dir_w, track)
    if R_w is None:
        return False
    primary = "Z" if track == "-Z" else "Y"
    prev = (obj.rotation_mode, obj.rotation_euler.copy(), obj.rotation_quaternion.copy(), tuple(obj.rotation_axis_angle))
    try:
        _set_local_rotation_matrix(obj, _local_rotation_for_world_basis(obj, R_w, primary))
        bpy.context.view_layer.update()
        e = mathutils.Vector(_AXIS_VECS[primary])
        got = (_parent_linear_space(obj).to_3x3() @ _local_rotation_matrix(obj) @ e).normalized()
        if got.dot(R_w @ e) < 1.0 - 1e-6:
            raise BridgeError("CONTEXT_ERROR", f"Could not aim '{obj.name}': tracking axis off target")
    except BaseException:
        obj.rotation_mode, obj.rotation_euler, obj.rotation_quaternion, obj.rotation_axis_angle = prev
        bpy.context.view_layer.update()
        raise
    return True


def _aim_world(obj, target_point, track: str) -> bool:
    bpy.context.view_layer.update()
    return _aim_world_dir(obj, mathutils.Vector(target_point) - obj.matrix_world.translation, track)


def _collection_instance_support(obj, d, depsgraph) -> float | None:
    best = None
    for oi in depsgraph.object_instances:
        parent_original = getattr(oi.parent, "original", None) if oi.parent is not None else None
        if not (oi.is_instance and parent_original == obj):
            continue
        inst_obj = oi.object
        if inst_obj.type != "MESH":
            continue
        mw = oi.matrix_world.copy()
        val = None
        mesh = None
        try:
            try:
                mesh = inst_obj.to_mesh()
            except Exception:
                mesh = None
            if mesh is not None and len(mesh.vertices) > 0:
                n = len(mesh.vertices)
                if n <= 100000:
                    coords = np.empty(n * 3, dtype=np.float32)
                    mesh.vertices.foreach_get("co", coords)
                    pts = coords.reshape((n, 3)).astype(np.float64)
                    vec = np.array(mw.to_3x3(), dtype=np.float64).T @ np.array(d, dtype=np.float64)
                    val = float(
                        (pts @ vec + np.array(mw.translation, dtype=np.float64) @ np.array(d, dtype=np.float64)).max()
                    )
                else:
                    val = max(float((mw @ v.co).dot(d)) for v in mesh.vertices)
        finally:
            if mesh is not None:
                try:
                    inst_obj.to_mesh_clear()
                except Exception:
                    pass
        if val is None and inst_obj.bound_box:
            val = max(float((mw @ mathutils.Vector(corner)).dot(d)) for corner in inst_obj.bound_box)
        if val is not None and (best is None or val > best):
            best = val
    return best


def _world_support(obj, d, depsgraph) -> float:
    d = mathutils.Vector(d)
    if obj.type == "EMPTY" and obj.instance_type == "COLLECTION" and obj.instance_collection is not None:
        inst_support = _collection_instance_support(obj, d, depsgraph)
        if inst_support is not None:
            return inst_support
        return float(obj.matrix_world.translation.dot(d))
    if obj.type != "MESH" or not obj.data or len(obj.data.vertices) == 0:
        return float(obj.matrix_world.translation.dot(d))
    eval_obj = obj.evaluated_get(depsgraph)
    mesh = eval_obj.to_mesh()
    try:
        n = len(mesh.vertices)
        if n == 0:
            return float(obj.matrix_world.translation.dot(d))
        mw = eval_obj.matrix_world
        if n <= 100000:
            coords = np.empty(n * 3, dtype=np.float32)
            mesh.vertices.foreach_get("co", coords)
            pts = coords.reshape((n, 3)).astype(np.float64)
            return float((pts @ (np.array(mw.to_3x3(), dtype=np.float64).T @ np.array(d, dtype=np.float64)) + np.array(mw.translation, dtype=np.float64) @ np.array(d, dtype=np.float64)).max())
        return max(float((mw @ v.co).dot(d)) for v in mesh.vertices)
    finally:
        eval_obj.to_mesh_clear()


def _validate_snap_to(snap_cfg) -> dict:
    if not isinstance(snap_cfg, dict):
        raise BridgeError("INVALID_PARAMS", "snap_to must be an object")
    allowed_keys = {"target", "offset", "direction", "align_normal", "ray_height"}
    for key in snap_cfg:
        if not isinstance(key, str) or key not in allowed_keys:
            raise BridgeError("INVALID_PARAMS", f"Unknown snap_to field '{key}'")
    target = snap_cfg.get("target") if "target" in snap_cfg else None
    if "target" in snap_cfg and not isinstance(target, str):
        raise BridgeError("INVALID_PARAMS", "'snap_to.target' must be a string")
    offset = _finite_number(snap_cfg.get("offset", 0.0), "snap_to.offset")
    direction = _vec3_param(snap_cfg.get("direction", [0.0, 0.0, -1.0]), "snap_to.direction")
    if mathutils.Vector(direction).length < 1e-9:
        raise BridgeError("INVALID_PARAMS", "snap_to.direction must be a non-zero vector")
    align_normal = _opt_bool(snap_cfg, "align_normal", False)
    ray_height = _finite_number(snap_cfg.get("ray_height", 50.0), "snap_to.ray_height")
    return {
        "target": target,
        "offset": offset,
        "direction": direction,
        "align_normal": align_normal,
        "ray_height": ray_height,
    }


def _perform_snap_to(obj, snap_cfg: dict) -> dict:
    cfg = _validate_snap_to(snap_cfg)
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    excluded, target_name = _descendant_names(obj), cfg["target"]
    offset, align_normal = cfg["offset"], cfg["align_normal"]
    loc = obj.matrix_world.translation.copy()
    ray_dir = mathutils.Vector(cfg["direction"]).normalized()
    ray_origin = loc - ray_dir * cfg["ray_height"]
    best = None
    for oi in depsgraph.object_instances:
        src = oi.object
        if src.type != "MESH" or src.name in excluded or (target_name and src.name != target_name):
            continue
        mw = oi.matrix_world.copy()
        if abs(mw.to_3x3().determinant()) < 1e-12:
            continue
        inv = mw.inverted()
        local_dir = (inv.to_3x3() @ ray_dir).normalized()
        if local_dir.length < 1e-12:
            continue
        hit, local_pos, local_norm, _face_idx = src.ray_cast(inv @ ray_origin, local_dir, depsgraph=depsgraph)
        if not hit:
            continue
        world_pos = mw @ local_pos
        dist = (world_pos - ray_origin).length
        if best is None or dist < best[0]:
            best = (dist, world_pos, (inv.to_3x3().transposed() @ local_norm).normalized(), src.name)
    if best is None:
        return {"snapped": False, "reason": "no_surface_hit"}
    _dist, best_hit, best_norm, best_target = best
    if align_normal and best_norm is not None:
        if best_norm.dot(-ray_dir) < 0:
            best_norm = -best_norm
        _set_local_rotation_matrix(obj, _local_rotation_for_world_basis(obj, mathutils.Vector((0.0, 0.0, 1.0)).rotation_difference(best_norm).to_matrix(), "Z"))
    bpy.context.view_layer.update()
    support = _world_support(obj, ray_dir, bpy.context.evaluated_depsgraph_get())
    _translate_world(obj, ray_dir * (best_hit.dot(ray_dir) - offset - support))
    return {"snapped": True, "hit_target": best_target, "hit_point": [best_hit.x, best_hit.y, best_hit.z], "hit_normal": [best_norm.x, best_norm.y, best_norm.z] if best_norm else None}


def _apply_look_at(obj, target_pt):
    _aim_world(obj, mathutils.Vector(target_pt), "-Z" if obj.type in ("CAMERA", "LIGHT") else "Y")


def _inspect_world_bounds(obj, depsgraph) -> dict | None:
    mins, maxs, found = [float("inf")] * 3, [float("-inf")] * 3, False
    descendants = None
    if obj.type == "EMPTY" and obj.instance_type != "COLLECTION" and obj.children:
        descendants = _descendant_names(obj)
    elif obj.type == "ARMATURE":
        descendants = _descendant_names(obj) if obj.children else set()
        for candidate in bpy.data.objects:
            if candidate.type == "MESH" and any(
                m.type == "ARMATURE" and m.object == obj for m in candidate.modifiers
            ):
                descendants.add(candidate.name)
    is_instancer = obj.type == "EMPTY" and obj.instance_type == "COLLECTION"
    for oi in depsgraph.object_instances:
        original = getattr(oi.object, "original", None)
        parent_original = getattr(oi.parent, "original", None) if oi.parent is not None else None
        if descendants is not None:
            if oi.is_instance:
                match = parent_original is not None and parent_original.name in descendants
            else:
                match = original is not None and original.name in descendants
        elif is_instancer:
            match = oi.is_instance and parent_original == obj
        else:
            match = (not oi.is_instance) and original == obj
        if not match or oi.object.type != "MESH" or not oi.object.bound_box:
            continue
        for corner in oi.object.bound_box:
            wc = oi.matrix_world @ mathutils.Vector(corner)
            found = True
            for i in range(3):
                mins[i], maxs[i] = min(mins[i], wc[i]), max(maxs[i], wc[i])
    if not found and obj.type == "ARMATURE":
        eval_obj = obj.evaluated_get(depsgraph)
        mw = eval_obj.matrix_world
        bones = eval_obj.pose.bones if eval_obj.pose and eval_obj.pose.bones else (eval_obj.data.bones if eval_obj.data else [])
        for b in bones:
            for pt in (getattr(b, "head", getattr(b, "head_local", None)), getattr(b, "tail", getattr(b, "tail_local", None))):
                if pt is None:
                    continue
                wc = mw @ mathutils.Vector(pt)
                found = True
                for i in range(3):
                    mins[i], maxs[i] = min(mins[i], wc[i]), max(maxs[i], wc[i])
    return {"min": mins, "max": maxs} if found else None


def _same_file(a, b) -> bool:
    if not a or not b:
        return False
    pa, pb = bpy.path.abspath(str(a)), bpy.path.abspath(str(b))
    try:
        if os.path.exists(pa) and os.path.exists(pb):
            return os.path.samefile(pa, pb)
    except OSError:
        pass
    return os.path.normcase(os.path.realpath(pa)) == os.path.normcase(os.path.realpath(pb))


def _library_abspath(lib) -> str:
    return os.path.abspath(bpy.path.abspath(lib.filepath))


def _collection_contains_armature(col, _seen=None) -> bool:
    seen = _seen if _seen is not None else set()
    if col.as_pointer() in seen:
        return False
    seen.add(col.as_pointer())
    for o in col.all_objects:
        if o.type == "ARMATURE" or (o.instance_type == "COLLECTION" and o.instance_collection is not None and _collection_contains_armature(o.instance_collection, seen)):
            return True
    return False


def _object_instances_armature(obj) -> bool:
    return obj.type == "ARMATURE" or (obj.instance_type == "COLLECTION" and obj.instance_collection is not None and _collection_contains_armature(obj.instance_collection))


def _collection_world_aabb(col, depsgraph):
    names, mins, maxs, found = {o.name for o in col.all_objects}, [float("inf")] * 3, [float("-inf")] * 3, False
    for oi in depsgraph.object_instances:
        ob = oi.object
        match = ob.name in names if not oi.is_instance else (oi.parent is not None and oi.parent.name in names)
        if not match or ob.type != "MESH" or not ob.bound_box:
            continue
        for corner in ob.bound_box:
            wc = oi.matrix_world @ mathutils.Vector(corner)
            found = True
            for i in range(3):
                mins[i], maxs[i] = min(mins[i], wc[i]), max(maxs[i], wc[i])
    return (mathutils.Vector(mins), mathutils.Vector(maxs)) if found else None


def _resolve_collection(name: str, library_path: str | None = None):
    if library_path:
        for c in bpy.data.collections:
            if c.name == name and c.library is not None and _same_file(c.library.filepath, library_path):
                return c
        if not os.path.isfile(library_path):
            raise BridgeError("NOT_FOUND", f"Library file '{library_path}' not found")
        existing_obj_ptrs = {o.as_pointer() for o in bpy.data.objects}
        existing_col_ptrs = {c.as_pointer() for c in bpy.data.collections}
        with bpy.data.libraries.load(library_path, link=True) as (df, dt):
            if name not in df.collections:
                raise BridgeError("NOT_FOUND", f"Collection '{name}' not found in library '{library_path}'")
            dt.collections = [name]
        col = dt.collections[0] if dt.collections else None
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{name}' not found in library '{library_path}'")
        if _collection_contains_armature(col):
            for o in list(bpy.data.objects):
                if o.as_pointer() not in existing_obj_ptrs and o.library is not None:
                    bpy.data.objects.remove(o, do_unlink=True)
            for c in list(bpy.data.collections):
                if c.as_pointer() not in existing_col_ptrs and c.library is not None:
                    bpy.data.collections.remove(c)
            raise BridgeError("UNSUPPORTED", "Collections containing an ARMATURE cannot be instanced; use append_blend/equip_outfit")
        return col
    cands = [c for c in bpy.data.collections if c.name == name]
    if not cands:
        raise BridgeError("NOT_FOUND", f"Collection '{name}' not found")
    if len(cands) > 1:
        raise BridgeError("INVALID_PARAMS", f"Collection name '{name}' is ambiguous; pass collection_library", details={"candidates": [{"name": c.name, "library": _library_abspath(c.library) if c.library is not None else None} for c in cands]})
    return cands[0]


def _parent_space(parent, parent_type: str, bone: str):
    if parent is None:
        return None
    if parent_type == "OBJECT":
        return parent.matrix_world.copy()
    if parent_type == "BONE" and parent.type == "ARMATURE":
        pb = parent.pose.bones.get(bone)
        if pb is None:
            return None
        return parent.matrix_world @ pb.matrix @ (pb.bone.matrix_local.inverted() if pb.bone.use_relative_parent else mathutils.Matrix.Translation((0.0, pb.bone.length, 0.0)))
    return None


def _has_enabled_constraints(obj) -> bool:
    return any(c.enabled and c.influence > 0.0 for c in obj.constraints)


def _reparent_keep_world(obj, parent, parent_type: str = "OBJECT", bone: str = "") -> dict:
    vl = bpy.context.view_layer
    vl.update()
    deps = bpy.context.evaluated_depsgraph_get()
    L_old = _parent_linear_space(obj)
    if parent is not None and not parent.evaluated_get(deps).is_evaluated:
        raise BridgeError("CONTEXT_ERROR", f"Parent '{parent.name}' is not evaluated in the active view layer")
    P = _parent_space(parent, parent_type, bone)
    if P is None:
        raise BridgeError("INVALID_PARAMS", f"Unsupported parent_type '{parent_type}'")
    if abs(P.determinant()) < 1e-12:
        raise BridgeError("INVALID_PARAMS", "Degenerate parent space (zero scale?)")
    expected = L_old @ obj.matrix_basis
    prev = (obj.parent, obj.parent_type, obj.parent_bone, obj.matrix_parent_inverse.copy())
    obj.parent, obj.parent_type = parent, parent_type
    if parent_type == "BONE":
        obj.parent_bone = bone
    obj.matrix_parent_inverse = P.inverted() @ L_old
    vl.update()
    deps = bpy.context.evaluated_depsgraph_get()
    if obj.evaluated_get(deps).is_evaluated and not _has_enabled_constraints(obj):
        got, check = obj.matrix_world, "evaluated"
    else:
        got, check = _parent_space(parent, parent_type, bone) @ obj.matrix_parent_inverse @ obj.matrix_basis, "analytic"
    err = max(abs(got[i][j] - expected[i][j]) for i in range(4) for j in range(4))
    if err > 1e-4:
        obj.parent, obj.parent_type, obj.parent_bone = prev[0], prev[1], prev[2]
        obj.matrix_parent_inverse = prev[3]
        vl.update()
        raise BridgeError("CONTEXT_ERROR", f"World transform not preserved for '{obj.name}' (error {err:.3g}); reverted")
    return {"world_error": err, "world_check": check}


def _copy_id_action(src_id, dst_id, cache: dict):
    ad = getattr(src_id, "animation_data", None)
    if ad is None or ad.action is None:
        return None
    key = ad.action.as_pointer()
    new_act = cache.get(key) or cache.setdefault(key, ad.action.copy())
    dst_ad = dst_id.animation_data or dst_id.animation_data_create()
    dst_ad.action = new_act
    if ad.action_slot is not None:
        slot = next((sl for sl in new_act.slots if sl.identifier == ad.action_slot.identifier), None)
        if slot is not None:
            dst_ad.action_slot = slot
    return new_act.name


def _remove_if_orphan_safe(data_ids, warnings: list[str], tag: str) -> list[str]:
    try:
        return _remove_if_orphan(data_ids)
    except Exception as exc:
        warnings.append(f"{tag}_cleanup_failed:{type(exc).__name__}")
        return []


def _remove_if_orphan(data_ids) -> list[str]:
    removed, mats = [], []
    for d in data_ids:
        if d is None or d.users != 0 or d.library is not None:
            continue
        if isinstance(d, bpy.types.Mesh):
            mats.extend(m for m in d.materials if m is not None)
            coll = bpy.data.meshes
        elif isinstance(d, bpy.types.Armature):
            coll = bpy.data.armatures
        elif isinstance(d, bpy.types.Curve):
            mats.extend(m for m in d.materials if m is not None)
            coll = bpy.data.curves
        else:
            continue
        name = d.name
        coll.remove(d)
        removed.append(name)
    for m in mats:
        try:
            if m.name in bpy.data.materials and m.users == 0 and not m.use_fake_user and m.library is None:
                name = m.name
                bpy.data.materials.remove(m)
                removed.append(name)
        except ReferenceError:
            continue
    return removed


def _keyed_paths(id_data) -> set[str]:
    ad = getattr(id_data, "animation_data", None)
    if ad is None or ad.action is None or ad.action_slot is None:
        return set()
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
    return {fc.data_path for fc in cb.fcurves} if cb is not None else set()


def _rotation_path(target) -> str:
    return {"QUATERNION": "rotation_quaternion", "AXIS_ANGLE": "rotation_axis_angle"}.get(target.rotation_mode, "rotation_euler")


def _auto_key_or_warn(id_data, paths, auto_key: bool, frame: int, label: str, keyed: list, warnings: list, key_owner=None) -> None:
    owner = key_owner if key_owner is not None else id_data
    existing = _keyed_paths(owner)
    inserted_any = False
    for p in paths:
        full = f'pose.bones["{id_data.name}"].{p}' if key_owner is not None else p
        if full not in existing:
            continue
        if auto_key:
            id_data.keyframe_insert(p, frame=frame)
            keyed.append(f"{id_data.name}:{p}" if key_owner is not None else p)
            inserted_any = True
        else:
            warnings.append(f"'{label}' has keyframes on '{p}'; the new value is overwritten on the next frame change (pass auto_key=true to key frame {frame})")
    if inserted_any:
        bpy.context.view_layer.update()


def _vec3_param(raw, key: str) -> list[float]:
    return _finite_vec(raw, 3, key)


def _opt_bool(params: dict, key: str, default: bool) -> bool:
    if key not in params:
        return default
    val = params[key]
    if isinstance(val, bool):
        return val
    raise BridgeError("INVALID_PARAMS", f"'{key}' must be a boolean")


def _opt_int(params: dict, key: str, default: int, lo: int | None = None, hi: int | None = None) -> int:
    if key not in params:
        return default
    val = params[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer")
    if (lo is not None and val < lo) or (hi is not None and val > hi):
        if lo is not None and hi is not None:
            raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer in {lo}..{hi}")
        if lo is not None:
            raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer >= {lo}")
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer <= {hi}")
    return val


def _require_str(params: dict, key: str) -> str:
    val = params.get(key)
    if not isinstance(val, str) or not val.strip():
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be a non-empty string")
    return val


def _finite_number(raw, key: str, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
        raise BridgeError("INVALID_PARAMS", f"{key} must be a finite number")
    value = float(raw)
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise BridgeError("INVALID_PARAMS", f"{key} must be a finite number in {lo}..{hi}")
    return value


def _finite_vec(raw, n: int, key: str) -> list[float]:
    if not isinstance(raw, (list, tuple)) or len(raw) != n or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)) for v in raw):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be an array of {n} finite numbers")
    return [float(v) for v in raw]


def _require_str_list(raw, key: str) -> list[str]:
    if not isinstance(raw, list) or any(not isinstance(v, str) or not v for v in raw):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be an array of non-empty strings")
    return list(raw)


def _require_bones(arm_obj, names: list[str]) -> list:
    missing = [n for n in names if n not in arm_obj.pose.bones]
    if missing:
        raise BridgeError("NOT_FOUND", f"Bone(s) not found in '{arm_obj.name}': {', '.join(missing)}", details={"missing": missing})
    return [arm_obj.pose.bones[n] for n in names]


def _normalize_key_interpolation(raw) -> str:
    if not isinstance(raw, str) or raw.strip().upper() not in _KEY_INTERPOLATIONS:
        raise BridgeError("INVALID_PARAMS", "'interpolation' must be one of CONSTANT|LINEAR|BEZIER")
    return raw.strip().upper()


def _find_fcurve_key(id_data, full_path: str, index: int, frame: float):
    ad = getattr(id_data, "animation_data", None)
    if ad is None or ad.action is None or ad.action_slot is None:
        return None, None
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
    if cb is None:
        return None, None
    for fc in cb.fcurves:
        if fc.data_path == full_path and fc.array_index == index:
            for kp in fc.keyframe_points:
                if abs(kp.co.x - frame) < 0.01:
                    return fc, kp
            return fc, None
    return None, None


def _key_entry(owner, data_path: str, full: str, idx: int, is_scalar: bool, frame: int, **extra) -> dict:
    entry = {"owner": owner, "data_path": data_path, "full": full, "index": idx, "scalar": is_scalar, "frame": frame}
    entry.update(extra)
    return entry


def _kp_state(kp) -> dict:
    return {"co": tuple(kp.co), "hl": tuple(kp.handle_left), "hr": tuple(kp.handle_right), "hlt": kp.handle_left_type, "hrt": kp.handle_right_type, "interp": kp.interpolation, "easing": kp.easing}


def _restore_kp(kp, s: dict) -> None:
    kp.handle_left_type, kp.handle_right_type = s["hlt"], s["hrt"]
    kp.co, kp.handle_left, kp.handle_right = s["co"], s["hl"], s["hr"]
    kp.interpolation, kp.easing = s["interp"], s["easing"]


class _KeyInsertLog:
    def __init__(self, owner_id):
        self.owner_id = owner_id
        ad = owner_id.animation_data
        self.had_anim_data = ad is not None
        self.orig_action = ad.action if ad is not None else None
        self.orig_slot = ad.action_slot if (ad is not None and self.orig_action is not None) else None
        self.entries, self.deletions, self.originals = [], [], {}
        self.actions_before = {a.as_pointer(): {s.identifier for s in a.slots} for a in bpy.data.actions}
        self.groups_before = None
        cb = self._channelbag()
        if cb is not None:
            self.groups_before = {g.name for g in cb.groups}

    def _channelbag(self):
        ad = self.owner_id.animation_data
        if ad is None or ad.action is None or ad.action_slot is None:
            return None
        return anim_utils.animdata_get_channelbag_for_assigned_slot(ad)

    @staticmethod
    def _slot_fcurves(act, slot):
        cb = anim_utils.action_get_channelbag_for_slot(act, slot)
        return list(cb.fcurves) if cb is not None else []

    def _remember_original(self, full: str, index: int, frame: int, saved):
        key = (full, int(index), int(round(frame)))
        if key not in self.originals:
            self.originals[key] = saved
        return self.originals[key]

    def insert(self, owner, data_path: str, frame: int):
        full, value = owner.path_from_id(data_path), owner.path_resolve(data_path)
        is_scalar = not hasattr(value, "__len__")
        count = 1 if is_scalar else len(value)
        new_entries = []
        for idx in range(count):
            _fc, kp = _find_fcurve_key(self.owner_id, full, idx, frame)
            saved = _kp_state(kp) if kp is not None else None
            self._remember_original(full, idx, frame, saved)
            new_entries.append(_key_entry(owner, data_path, full, idx, is_scalar, frame, saved=saved))
        self.entries.extend(new_entries)
        return owner.keyframe_insert(data_path=data_path, frame=frame)

    def replace(self, owner, data_path: str, frame: int, value: float, scale=None):
        full, rna = owner.path_from_id(data_path), owner.path_resolve(data_path)
        is_scalar = not hasattr(rna, "__len__")
        for idx in range(1 if is_scalar else len(rna)):
            fc, kp = _find_fcurve_key(self.owner_id, full, idx, frame)
            if kp is None:
                continue
            state = _kp_state(kp)
            self._remember_original(full, idx, frame, state)
            self.entries.append(_key_entry(owner, data_path, full, idx, is_scalar, frame, keep_interp=True, saved=state))
            old_value = float(kp.co[1])
            kp.co[1] = float(value)
            if scale is None:
                delta = float(value) - old_value
                kp.handle_left[1] += delta
                kp.handle_right[1] += delta
            else:
                kp.handle_left[1] *= float(scale)
                kp.handle_right[1] *= float(scale)
            if fc is not None:
                fc.update()

    def remove(self, owner, data_path: str, frame: int):
        full, value = owner.path_from_id(data_path), owner.path_resolve(data_path)
        is_scalar = not hasattr(value, "__len__")
        removed = []
        for idx in range(1 if is_scalar else len(value)):
            _fc, kp = _find_fcurve_key(self.owner_id, full, idx, frame)
            if kp is None:
                continue
            original = self._remember_original(full, idx, frame, _kp_state(kp))
            self.deletions.append(_key_entry(owner, data_path, full, idx, is_scalar, frame, saved=original, created=original is None))
            removed.append(idx)
        for idx in removed:
            try:
                owner.keyframe_delete(data_path=data_path, frame=frame) if is_scalar else owner.keyframe_delete(data_path=data_path, index=idx, frame=frame)
            except (RuntimeError, TypeError):
                pass

    def _insert_owner_key(self, e):
        e["owner"].keyframe_insert(data_path=e["data_path"], frame=e["frame"]) if e.get("scalar") else e["owner"].keyframe_insert(data_path=e["data_path"], index=e["index"], frame=e["frame"])

    def _delete_owner_key(self, e):
        e["owner"].keyframe_delete(data_path=e["data_path"], frame=e["frame"]) if e.get("scalar") else e["owner"].keyframe_delete(data_path=e["data_path"], index=e["index"], frame=e["frame"])

    def _restore_entries(self, entries, use_original=False):
        restored = []
        for e in reversed(entries):
            if e["saved"] is None:
                try:
                    self._delete_owner_key(e)
                except (RuntimeError, TypeError):
                    pass
                continue
            _fc, kp = _find_fcurve_key(self.owner_id, e["full"], e["index"], e["frame"])
            if kp is None:
                continue
            s = self.originals.get((e["full"], int(e["index"]), int(round(e["frame"])))) if use_original else e["saved"]
            if s is None:
                continue
            _restore_kp(kp, s)
            restored.append((e["full"], e["index"], e["frame"]))
        for full, idx, frame in restored:
            fc, _kp = _find_fcurve_key(self.owner_id, full, idx, frame)
            if fc is not None:
                fc.update()

    def _restore_deletions(self):
        restored = []
        for e in reversed(self.deletions):
            if e.get("created") or e.get("saved") is None:
                continue
            try:
                self._insert_owner_key(e)
            except (RuntimeError, TypeError):
                continue
            _fc, kp = _find_fcurve_key(self.owner_id, e["full"], e["index"], e["frame"])
            if kp is None:
                continue
            s = self.originals.get((e["full"], int(e["index"]), int(round(e["frame"]))), e["saved"])
            if s is not None:
                _restore_kp(kp, s)
                restored.append((e["full"], e["index"], e["frame"]))
        for full, idx, frame in restored:
            fc, _kp = _find_fcurve_key(self.owner_id, full, idx, frame)
            if fc is not None:
                fc.update()

    def set_interpolation(self, interp: str):
        for e in self.entries:
            if not e.get("keep_interp"):
                _fc, kp = _find_fcurve_key(self.owner_id, e["full"], e["index"], e["frame"])
                if kp is not None:
                    kp.interpolation = interp

    def _restore_first_seen_key_states(self):
        touched = []
        for e in reversed(self.entries):
            s = self.originals.get((e["full"], int(e["index"]), int(round(e["frame"]))))
            if s is None:
                continue
            fc, kp = _find_fcurve_key(self.owner_id, e["full"], e["index"], e["frame"])
            if kp is not None:
                _restore_kp(kp, s)
                if fc is not None:
                    touched.append(fc)
        for fc in touched:
            fc.update()

    def _drop_slot_if_new(self, act, slot):
        if slot is None:
            return
        act_ptr = act.as_pointer()
        if slot.identifier in self.actions_before.get(act_ptr, set()):
            return
        try:
            if not any(True for _ in self._slot_fcurves(act, slot)):
                act.slots.remove(slot)
        except (RuntimeError, ReferenceError, TypeError, AttributeError):
            pass

    def rollback(self):
        self._restore_entries(self.entries)
        self._restore_deletions()
        self._restore_first_seen_key_states()
        cb = self._channelbag()
        if cb is not None and self.groups_before is not None:
            for g in list(cb.groups):
                if g.name not in self.groups_before and not g.channels:
                    try:
                        cb.groups.remove(g)
                    except (RuntimeError, TypeError):
                        pass
        ad = self.owner_id.animation_data
        if ad is None:
            return
        if self.orig_action is None and ad.action is not None:
            act, slot = ad.action, ad.action_slot
            act_ptr = act.as_pointer()
            ad.action = None
            if act_ptr not in self.actions_before:
                try:
                    bpy.data.actions.remove(act)
                except (RuntimeError, ReferenceError):
                    pass
            else:
                self._drop_slot_if_new(act, slot)
        elif self.orig_action is not None and self.orig_slot is not None and ad.action_slot != self.orig_slot:
            try:
                ad.action_slot = self.orig_slot
            except (RuntimeError, TypeError):
                pass
        elif self.orig_action is not None and self.orig_slot is None and ad.action_slot is not None:
            slot = ad.action_slot
            try:
                ad.action_slot = None
            except (RuntimeError, TypeError):
                pass
            if ad.action is not None:
                self._drop_slot_if_new(ad.action, slot)
        if not self.had_anim_data:
            self.owner_id.animation_data_clear()


def _rotation_as_quaternion(pb) -> mathutils.Quaternion:
    mode = pb.rotation_mode
    if mode == "QUATERNION":
        return pb.rotation_quaternion.copy()
    if mode == "AXIS_ANGLE":
        aa = pb.rotation_axis_angle
        axis = mathutils.Vector((aa[1], aa[2], aa[3]))
        return mathutils.Quaternion((1.0, 0.0, 0.0, 0.0)) if axis.length < 1e-9 else mathutils.Quaternion(axis, aa[0])
    return pb.rotation_euler.to_quaternion()


def _align_quaternion_action_signs(cb):
    q_curves = {}
    for fc in cb.fcurves:
        if fc.data_path.endswith("rotation_quaternion"):
            q_curves.setdefault(fc.data_path, {})[fc.array_index] = fc
    for idx_map in q_curves.values():
        if len(idx_map) < 4:
            continue
        prev_q, flipped = None, False
        for f in sorted({round(kp.co.x, 4) for kp in idx_map[0].keyframe_points}):
            kps = {idx: next((k for k in idx_map[idx].keyframe_points if abs(k.co.x - f) < 0.01), None) for idx in range(4)}
            if any(k is None for k in kps.values()):
                continue
            q = mathutils.Quaternion((kps[0].co.y, kps[1].co.y, kps[2].co.y, kps[3].co.y))
            if prev_q is not None and prev_q.dot(q) < 0.0:
                q, flipped = -q, True
                for idx in range(4):
                    kp = kps[idx]
                    hl, hr = tuple(kp.handle_left), tuple(kp.handle_right)
                    kp.co.y, kp.handle_left, kp.handle_right = q[idx], (hl[0], -hl[1]), (hr[0], -hr[1])
            prev_q = q
        if flipped:
            for fc in idx_map.values():
                fc.update()


def _effective_resolution(scene) -> tuple[int, int]:
    r = scene.render
    pct = int(r.resolution_percentage)
    return max(1, (int(r.resolution_x) * pct) // 100), max(1, (int(r.resolution_y) * pct) // 100)


def _optional_request_id(raw, key: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be a non-empty string")
    return raw


class SceneStateSnapshot:
    _REQUIRED_SPECS = (
        ("img", "media_type", "media_type", None),
        ("img", "file_format", "file_format", None),
        ("img", "color_mode", "color_mode", None),
        ("img", "color_depth", "color_depth", None),
        ("r", "engine", "engine", None),
        ("r", "use_compositing", "use_compositing", bool),
        ("vs", "view_transform", "view_transform", None),
        ("vs", "look", "look", None),
        ("vs", "exposure", "exposure", float),
        ("vs", "gamma", "gamma", float),
        ("r", "dither_intensity", "dither_intensity", float),
        ("r", "resolution_x", "resolution_x", int),
        ("r", "resolution_y", "resolution_y", int),
        ("r", "resolution_percentage", "resolution_percentage", int),
        ("r", "use_freestyle", "use_freestyle", bool),
        ("vl", "use_freestyle", "vl_use_freestyle", bool),
        ("vl_fs", "as_render_pass", "vl_freestyle_as_pass", bool),
        ("vl", "use_pass_cryptomatte_object", "use_pass_cryptomatte_object", bool),
        ("vl", "use_pass_cryptomatte_asset", "use_pass_cryptomatte_asset", bool),
        ("vl", "use_pass_z", "use_pass_z", bool),
        ("sh", "type", "shading_type", None),
        ("sh", "light", "shading_light", None),
        ("sh", "color_type", "shading_color_type", None),
        ("sh", "single_color", "shading_single_color", tuple),
        ("sh", "show_object_outline", "shading_show_object_outline", bool),
        ("sh", "show_cavity", "shading_show_cavity", bool),
        ("r", "filepath", "filepath", None),
        ("sc", "frame_start", "frame_start", int),
        ("sc", "frame_end", "frame_end", int),
        ("r", "use_sequencer", "use_sequencer", bool),
        ("r", "film_transparent", "film_transparent", bool),
        ("r", "use_stamp", "use_stamp", bool),
        ("r", "use_stamp_note", "use_stamp_note", bool),
        ("r", "stamp_note_text", "stamp_note_text", str),
        ("r", "use_stamp_marker", "use_stamp_marker", bool),
        ("r", "use_stamp_frame", "use_stamp_frame", bool),
        ("r", "use_stamp_camera", "use_stamp_camera", bool),
        ("r", "use_stamp_time", "use_stamp_time", bool),
        ("r", "use_stamp_date", "use_stamp_date", bool),
        ("r", "use_stamp_render_time", "use_stamp_render_time", bool),
        ("r", "use_stamp_scene", "use_stamp_scene", bool),
        ("r", "use_stamp_filename", "use_stamp_filename", bool),
        ("r", "stamp_font_size", "stamp_font_size", int),
        ("r", "stamp_foreground", "stamp_foreground", tuple),
        ("r", "stamp_background", "stamp_background", tuple),
        ("ffmpeg", "format", "ffmpeg_format", str),
        ("ffmpeg", "codec", "ffmpeg_codec", str),
        ("ffmpeg", "audio_codec", "ffmpeg_audio_codec", str),
    )
    _OPTIONAL_SPECS = (
        ("sh", "cavity_type", "shading_cavity_type", None, "SCREEN"),
        ("sh", "curvature_valley_factor", "shading_curvature_valley_factor", float, 1.0),
        ("sh", "curvature_ridge_factor", "shading_curvature_ridge_factor", float, 1.0),
        ("sh", "cavity_valley_factor", "shading_cavity_valley_factor", float, 1.0),
        ("sh", "cavity_ridge_factor", "shading_cavity_ridge_factor", float, 1.0),
        ("sh", "object_outline_color", "shading_object_outline_color", tuple, (0.0, 0.0, 0.0)),
        ("sh", "background_type", "shading_background_type", None, "THEME"),
        ("sh", "background_color", "shading_background_color", tuple, (0.05, 0.05, 0.05)),
        ("disp", "render_aa", "display_render_aa", None, "8"),
    )

    def __init__(self):
        self.data = {}

    @staticmethod
    def _targets(sc, vl):
        r = sc.render
        return {
            "sc": sc, "vl": vl, "vl_fs": vl.freestyle_settings,
            "r": r, "img": r.image_settings, "vs": sc.view_settings,
            "sh": sc.display.shading, "disp": sc.display, "ffmpeg": r.ffmpeg,
        }

    def capture(self):
        sc, vl = bpy.context.scene, bpy.context.view_layer
        targets = self._targets(sc, vl)
        d = {
            "frame_current": sc.frame_current,
            "camera_name": sc.camera.name if sc.camera else None,
            "eevee_samples": int(sc.eevee.taa_render_samples) if hasattr(sc, "eevee") else 64,
            "cycles_samples": int(sc.cycles.samples) if hasattr(sc, "cycles") else 128,
            "compositing_node_group_name": sc.compositing_node_group.name if getattr(sc, "compositing_node_group", None) else None,
            "material_override_name": vl.material_override.name if vl.material_override else None,
            "world_name": sc.world.name if sc.world else None,
        }
        for tname, attr, key, cast in self._REQUIRED_SPECS:
            val = getattr(targets[tname], attr)
            d[key] = cast(val) if cast is not None else val
        for tname, attr, key, cast, default in self._OPTIONAL_SPECS:
            val = getattr(targets[tname], attr, default)
            d[key] = cast(val) if cast is not None else val
        self.data = d

    def restore(self):
        if not self.data:
            return
        d, sc, vl = self.data, bpy.context.scene, bpy.context.view_layer
        targets = self._targets(sc, vl)
        sc.frame_set(d["frame_current"])
        if d["camera_name"] and d["camera_name"] in bpy.data.objects:
            sc.camera = bpy.data.objects[d["camera_name"]]
        elif d["camera_name"] is None:
            sc.camera = None
        if hasattr(sc, "eevee") and "eevee_samples" in d:
            sc.eevee.taa_render_samples = d["eevee_samples"]
        if hasattr(sc, "cycles") and "cycles_samples" in d:
            sc.cycles.samples = d["cycles_samples"]
        ng_name = d["compositing_node_group_name"]
        if hasattr(sc, "compositing_node_group"):
            sc.compositing_node_group = bpy.data.node_groups.get(ng_name) if ng_name else None
        vl.material_override = bpy.data.materials.get(d["material_override_name"]) if d["material_override_name"] else None
        sc.world = bpy.data.worlds.get(d["world_name"]) if d["world_name"] else None
        for tname, attr, key, _cast in self._REQUIRED_SPECS:
            setattr(targets[tname], attr, d[key])
        for tname, attr, key, _cast, _default in self._OPTIONAL_SPECS:
            target = targets[tname]
            if hasattr(target, attr):
                setattr(target, attr, d[key])
