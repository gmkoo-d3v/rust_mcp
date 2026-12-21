import math

import bpy
from bpy_extras import anim_utils
import mathutils

from .errors import BridgeError
from .security import sanitize_name, validate_safe_blend_path
from .common import (
    _NAME_RE, _apply_look_at, _auto_key_or_warn, _collection_contains_armature, _copy_id_action,
    _descendant_names, _finite_number, _finite_vec, _get_object, _inspect_world_bounds,
    _library_abspath, _link_object_collection, _local_rotation_matrix, _object_instances_armature, _opt_bool,
    _perform_snap_to, _remove_if_orphan_safe, _reparent_keep_world, _require_str,
    _require_str_list, _resolve_collection, _rotation_path, _snapshot_rna_value, _validate_snap_to, _vec3_param,
    get_rotation_deg, mode_guard, set_rotation_deg,
)

_PRIMITIVES = {
    "CUBE": lambda size, loc, sub: bpy.ops.mesh.primitive_cube_add(size=size, location=loc),
    "UV_SPHERE": lambda size, loc, sub: bpy.ops.mesh.primitive_uv_sphere_add(radius=size * 0.5, location=loc),
    "ICO_SPHERE": lambda size, loc, sub: bpy.ops.mesh.primitive_ico_sphere_add(radius=size * 0.5, location=loc),
    "CYLINDER": lambda size, loc, sub: bpy.ops.mesh.primitive_cylinder_add(radius=size * 0.5, depth=size, location=loc),
    "CONE": lambda size, loc, sub: bpy.ops.mesh.primitive_cone_add(radius1=size * 0.5, depth=size, location=loc),
    "TORUS": lambda size, loc, sub: bpy.ops.mesh.primitive_torus_add(major_radius=size * 0.5, minor_radius=size * 0.15, location=loc),
    "PLANE": lambda size, loc, sub: bpy.ops.mesh.primitive_plane_add(size=size, location=loc),
    "MONKEY": lambda size, loc, sub: bpy.ops.mesh.primitive_monkey_add(size=size, location=loc),
}


_ROTATION_MODES = ("QUATERNION", "XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX", "AXIS_ANGLE")
_LIGHT_TYPES = ("POINT", "SUN", "SPOT", "AREA")


def _validate_grid_subdivisions(sub):
    if not isinstance(sub, list) or len(sub) != 2 or any(
        isinstance(v, bool) or not isinstance(v, int) or not 2 <= v <= 1000 for v in sub
    ):
        raise BridgeError("INVALID_PARAMS", "subdivisions must be [x, y] with integers in 2..1000")


def _create_grid(size, loc, sub):
    if sub is None:
        return bpy.ops.mesh.primitive_grid_add(size=size, location=loc)
    _validate_grid_subdivisions(sub)
    return bpy.ops.mesh.primitive_grid_add(size=size, location=loc, x_subdivisions=sub[0], y_subdivisions=sub[1])


def _apply_shade_smooth(obj, smooth: bool) -> None:
    if obj.type == "MESH" and obj.data is not None and len(obj.data.polygons) > 0:
        obj.data.polygons.foreach_set("use_smooth", [bool(smooth)] * len(obj.data.polygons))
        obj.data.update()


def handle_object_create(_bridge, params: dict):
    kind = str(params.get("kind", "")).upper()
    if "name" in params and not isinstance(params["name"], str):
        raise BridgeError("INVALID_PARAMS", "'name' must be a string")
    name = sanitize_name(params["name"]) if "name" in params else None
    if "collection" in params and not isinstance(params["collection"], str):
        raise BridgeError("INVALID_PARAMS", "'collection' must be a string")
    col_name = params.get("collection")
    loc = tuple(_vec3_param(params.get("location", [0.0, 0.0, 0.0]), "location"))
    scale = tuple(_vec3_param(params.get("scale", [1.0, 1.0, 1.0]), "scale"))
    rotation_deg = _vec3_param(params["rotation_deg"], "rotation_deg") if "rotation_deg" in params else None
    look_at_val = _vec3_param(params["look_at"], "look_at") if "look_at" in params else None
    shade_smooth_val = _opt_bool(params, "shade_smooth", False) if "shade_smooth" in params else None
    visible_camera_val = _opt_bool(params, "visible_camera", True) if "visible_camera" in params else None
    if "snap_to" in params:
        _validate_snap_to(params["snap_to"])
    size_val = _finite_number(params.get("size", 2.0), "size") if kind == "MESH" else None
    energy_val = _finite_number(params.get("energy", 100.0), "energy") if kind == "LIGHT" else None
    lens_val = _finite_number(params.get("lens", 50.0), "lens") if kind == "CAMERA" else None
    if kind == "MESH":
        prim = str(params.get("primitive", "CUBE")).upper()
        if prim != "GRID" and prim not in _PRIMITIVES:
            raise BridgeError("INVALID_PARAMS", f"Unsupported primitive '{prim}'")
        if prim == "GRID" and "subdivisions" in params:
            _validate_grid_subdivisions(params["subdivisions"])
    elif kind == "LIGHT":
        light_type = str(params.get("light_type", "POINT")).upper()
        if light_type not in _LIGHT_TYPES:
            raise BridgeError("INVALID_PARAMS", f"Unsupported light_type '{light_type}'")
    elif kind not in ("CAMERA", "EMPTY", "ARMATURE"):
        raise BridgeError("INVALID_PARAMS", f"Unsupported object kind '{kind}'")
    with mode_guard():
        if kind == "MESH":
            prim = str(params.get("primitive", "CUBE")).upper()
            size = size_val
            bpy.ops.object.select_all(action="DESELECT")
            if prim == "GRID":
                _create_grid(size, loc, params.get("subdivisions"))
            else:
                _PRIMITIVES[prim](size, loc, None)
            obj = bpy.context.active_object
            if name:
                obj.name = name
        elif kind == "LIGHT":
            ld = bpy.data.lights.new(name or "Light", type=str(params.get("light_type", "POINT")).upper())
            ld.energy = energy_val
            obj = bpy.data.objects.new(name or "Light", ld)
        elif kind == "CAMERA":
            cd = bpy.data.cameras.new(name or "Camera")
            cd.lens = lens_val
            obj = bpy.data.objects.new(name or "Camera", cd)
        elif kind == "EMPTY":
            obj = bpy.data.objects.new(name or "Empty", None)
        else:
            obj = bpy.data.objects.new(name or "Armature", bpy.data.armatures.new(name or "Armature"))
        if kind != "MESH":
            bpy.context.scene.collection.objects.link(obj)
        _link_object_collection(obj, col_name)
        obj.location = loc
        obj.scale = scale
        if rotation_deg is not None:
            set_rotation_deg(obj, rotation_deg)
        if shade_smooth_val is not None:
            _apply_shade_smooth(obj, shade_smooth_val)
        if visible_camera_val is not None and hasattr(obj, "visible_camera"):
            obj.visible_camera = visible_camera_val
        bpy.context.view_layer.update()
        if look_at_val is not None:
            _apply_look_at(obj, look_at_val)
            bpy.context.view_layer.update()
        snap_res = _perform_snap_to(obj, params["snap_to"]) if "snap_to" in params else None
        bpy.context.view_layer.update()
        return {
            "name": obj.name, "type": obj.type, "location": [float(v) for v in obj.location],
            "rotation_deg": get_rotation_deg(obj), "rotation_mode": obj.rotation_mode, "snap": snap_res,
        }


def handle_object_read(_bridge, params: dict):
    include_raw = params["include_bounds"] if "include_bounds" in params else None
    if "include_bounds" in params and not isinstance(include_raw, bool):
        raise BridgeError("INVALID_PARAMS", "'include_bounds' must be a boolean")
    col_filter = params["collection"] if "collection" in params else None
    if "collection" in params and not isinstance(col_filter, str):
        raise BridgeError("INVALID_PARAMS", "'collection' must be a string")
    col = None
    if col_filter is not None:
        col = bpy.data.collections.get(col_filter)
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{col_filter}' not found")
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    if "name" in params:
        obj = _get_object(params["name"])
        out = {
            "name": obj.name, "type": obj.type, "location": [float(v) for v in obj.location],
            "rotation_mode": obj.rotation_mode, "rotation_deg": get_rotation_deg(obj),
            "scale": [float(v) for v in obj.scale],
        }
        if include_raw is None or include_raw:
            out["world_bounds"] = _inspect_world_bounds(obj, depsgraph)
        out["modifiers"] = [m.name for m in obj.modifiers]
        if hasattr(obj, "material_slots"):
            out["materials"] = [sl.material.name if sl.material else None for sl in obj.material_slots]
        else:
            out["materials"] = [m.name if m else None for m in obj.data.materials] if hasattr(obj.data, "materials") else []
        out["children"] = [c.name for c in obj.children]
        if hasattr(obj, "visible_camera"):
            out["visible_camera"] = bool(obj.visible_camera)
        return out
    if col is not None:
        pool = col.objects
    else:
        pool = bpy.context.scene.objects
    kind_filter = params.get("kind")
    items = []
    for o in pool:
        if kind_filter and o.type != kind_filter:
            continue
        entry = {"name": o.name, "type": o.type, "location": [float(v) for v in o.location], "rotation_mode": o.rotation_mode}
        if include_raw:
            entry["world_bounds"] = _inspect_world_bounds(o, depsgraph)
        items.append(entry)
    return {"objects": items}


_BACKGROUND_IMAGE_MSG = "object_update.background_image moved to camera_timeline (action='background_image' or frame_shot.background_image)"


def _finite_vec3(raw, key: str, nonzero: bool = False) -> list[float]:
    vals = _vec3_param(raw, key)
    if nonzero and any(abs(v) <= 1e-8 for v in vals):
        raise BridgeError("INVALID_PARAMS", f"'{key}' components must have abs > 1e-8")
    return vals


def _validate_placements(raw, obj) -> list[dict]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 256:
        raise BridgeError("INVALID_PARAMS", "'placements' must be an array of 1..=256 objects")
    out, seen = [], set()
    for i, p in enumerate(raw):
        if not isinstance(p, dict):
            raise BridgeError("INVALID_PARAMS", f"placements[{i}] must be an object")
        if "location" not in p:
            raise BridgeError("INVALID_PARAMS", f"placements[{i}].location is required")
        entry = {"location": _finite_vec3(p["location"], f"placements[{i}].location")}
        if "rotation_deg" in p:
            entry["rotation_deg"] = _finite_vec3(p["rotation_deg"], f"placements[{i}].rotation_deg")
        if "scale" in p:
            entry["scale"] = _finite_vec3(p["scale"], f"placements[{i}].scale", nonzero=True)
        if "name" in p:
            nm = p["name"]
            if not isinstance(nm, str) or not _NAME_RE.match(nm):
                raise BridgeError("INVALID_PARAMS", f"placements[{i}].name must match [A-Za-z0-9_.-]+")
            if nm in seen:
                raise BridgeError("INVALID_PARAMS", f"duplicate placement name '{nm}'")
            seen.add(nm)
            entry["name"] = nm
        out.append(entry)
    for entry in out:
        nm = entry.get("name")
        if nm is not None and nm in bpy.data.objects:
            raise BridgeError("ALREADY_EXISTS", f"Object '{nm}' already exists")
    return out


def _copy_data_actions(obj, dup, cache: dict):
    if obj.data is None or dup.data is None:
        return
    _copy_id_action(obj.data, dup.data, cache)
    sk, dsk = getattr(obj.data, "shape_keys", None), getattr(dup.data, "shape_keys", None)
    if sk is not None and dsk is not None:
        _copy_id_action(sk, dsk, cache)


_TRANSFORM_ANIMATION_PATHS = frozenset(
    {"location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale"}
)


def _active_object_fcurves(obj) -> list:
    ad = obj.animation_data
    if ad is None or ad.action is None:
        return []
    fcurves = []
    if ad.action_slot is not None:
        cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
        if cb is not None:
            fcurves = list(cb.fcurves)
    if not fcurves:
        try:
            fcurves = list(ad.action.fcurves)
        except Exception:
            fcurves = []
    return fcurves


def _has_transform_animation(obj) -> bool:
    return any(fc.data_path in _TRANSFORM_ANIMATION_PATHS for fc in _active_object_fcurves(obj))


def _shift_action_location_fcurves(owner, delta) -> None:
    for fc in _active_object_fcurves(owner):
        if fc.data_path != "location" or fc.array_index not in (0, 1, 2):
            continue
        dy = float(delta[fc.array_index])
        if dy == 0.0:
            continue
        for kp in fc.keyframe_points:
            kp.co.y += dy
            kp.handle_left.y += dy
            kp.handle_right.y += dy
        fc.update()


def _armature_has_pose(obj) -> bool:
    pose = getattr(obj, "pose", None)
    if pose is None:
        return False
    for pb in pose.bones:
        if any(abs(float(v)) > 1e-6 for v in pb.location):
            return True
        if any(abs(float(v) - 1.0) > 1e-6 for v in pb.scale):
            return True
        if pb.rotation_mode == "QUATERNION":
            q = pb.rotation_quaternion
            if abs(abs(float(q.w)) - 1.0) > 1e-6 or any(abs(float(v)) > 1e-6 for v in (q.x, q.y, q.z)):
                return True
        elif pb.rotation_mode == "AXIS_ANGLE":
            if abs(float(pb.rotation_axis_angle[0])) > 1e-6:
                return True
        elif any(abs(float(v)) > 1e-6 for v in pb.rotation_euler):
            return True
        if any(not c.mute for c in pb.constraints):
            return True
    return False


def _has_non_identity_transform(obj, loc_val, rot_val, scale_val) -> bool:
    loc = loc_val if loc_val is not None else [float(v) for v in obj.location]
    scale = scale_val if scale_val is not None else [float(v) for v in obj.scale]
    if any(abs(float(v)) > 1e-6 for v in loc) or any(abs(float(v) - 1.0) > 1e-6 for v in scale):
        return True
    if rot_val is not None:
        return any(abs(float(v)) > 1e-6 for v in rot_val)
    m3 = _local_rotation_matrix(obj)
    ident = mathutils.Matrix.Identity(3)
    return max(abs(float(m3[i][j] - ident[i][j])) for i in range(3) for j in range(3)) > 1e-6


_OUTFIT_TAGS = ("mcp_outfit_slot", "mcp_outfit_owner")


def _strip_outfit_tags(obj) -> None:
    for key in _OUTFIT_TAGS:
        if key in obj.keys():
            del obj[key]


def _perform_placements(obj, placements: list[dict], dup_mode: str, warnings: list[str]) -> list[dict]:
    bpy.context.view_layer.update()
    src_world = obj.matrix_world.copy()
    if obj.animation_data and obj.animation_data.action:
        warnings.append(f"'{obj.name}' is animated; placement copies carry no object animation (their world transform is fixed)")
    if obj.constraints:
        warnings.append(f"'{obj.name}' has constraints; placement copies drop constraints so their world transform is honored")
    results = []
    for pl in placements:
        d = obj.copy()
        _strip_outfit_tags(d)
        if dup_mode == "COPY" and obj.data is not None:
            d.data = obj.data.copy()
            _copy_data_actions(obj, d, {})
        d.animation_data_clear()
        if d.constraints:
            d.constraints.clear()
        for c in obj.users_collection:
            c.objects.link(d)
        d.parent = None
        rot = mathutils.Euler(tuple(math.radians(v) for v in pl["rotation_deg"]), "XYZ").to_quaternion() if "rotation_deg" in pl else src_world.to_quaternion()
        scl = mathutils.Vector(pl["scale"]) if "scale" in pl else src_world.to_scale()
        d.matrix_world = mathutils.Matrix.LocRotScale(mathutils.Vector(pl["location"]), rot, scl)
        if "name" in pl:
            d.name = pl["name"]
        eul = rot.to_euler("XYZ")
        results.append({
            "name": d.name, "location": [float(v) for v in pl["location"]],
            "rotation_deg": [math.degrees(eul.x), math.degrees(eul.y), math.degrees(eul.z)],
            "scale": [float(v) for v in scl],
        })
    return results


def _copy_custom_props(src, dst):
    for k in list(src.keys()):
        if k.startswith("_"):
            continue
        v = src[k]
        if hasattr(v, "to_dict"):
            v = v.to_dict()
        elif hasattr(v, "to_list"):
            v = v.to_list()
        dst[k] = v


def _restore_children(prev_all):
    for ch, prev in reversed(prev_all):
        try:
            ch.parent, ch.parent_type = prev[0], prev[1]
            ch.parent_bone = prev[2]
            ch.matrix_parent_inverse = prev[3]
        except ReferenceError:
            pass


def _validate_replace_with_collection(obj, params: dict):
    if obj.type == "ARMATURE":
        raise BridgeError("UNSUPPORTED", "replace_with_collection on an ARMATURE placeholder is forbidden")
    lib_param = params.get("collection_library")
    lib_path = str(validate_safe_blend_path(lib_param)) if lib_param else None
    col = _resolve_collection(str(params["replace_with_collection"]), lib_path)
    if _collection_contains_armature(col):
        raise BridgeError("UNSUPPORTED", "Collections containing an ARMATURE cannot be instanced; use append_blend/equip_outfit")
    if any(o == obj for o in col.all_objects):
        raise BridgeError("INVALID_PARAMS", "The placeholder is a member of the target collection (self-replacement)")
    if params.get("collection"):
        target_name = sanitize_name(params["collection"])
        if target_name == col.name:
            raise BridgeError(
                "CONFLICT",
                f"Cannot move placeholder into collection '{target_name}' while replacing it with that same collection",
            )
        target_col = bpy.data.collections.get(target_name)
        if target_col is not None and target_col.name in {c.name for c in col.children_recursive}:
            raise BridgeError(
                "CONFLICT",
                f"Cannot move placeholder into descendant collection '{target_name}' of replacement collection '{col.name}'",
            )
    return col, lib_path


def _perform_replace_with_collection(obj, params: dict, keep_name: bool, warnings: list[str], resolved=None):
    if obj.type == "ARMATURE":
        raise BridgeError("UNSUPPORTED", "replace_with_collection on an ARMATURE placeholder is forbidden")
    if resolved is None:
        col, lib_path = _validate_replace_with_collection(obj, params)
    else:
        col, lib_path = resolved
    lib_abs = _library_abspath(col.library) if col.library is not None else None
    offset = [float(v) for v in col.instance_offset]
    if obj.instance_type == "COLLECTION" and obj.instance_collection == col:
        return obj, {
            "placeholder": obj.name, "instance": obj.name, "collection": col.name, "library": lib_abs,
            "instance_offset": offset, "children_reparented": [], "removed_data": [], "already_instance": True,
        }

    vl = bpy.context.view_layer
    vl.update()
    ph_world = obj.matrix_world.copy()
    inst = bpy.data.objects.new(obj.name + "__mcp_tmp", None)
    try:
        inst.instance_type, inst.instance_collection = "COLLECTION", col
        for uc in obj.users_collection:
            uc.objects.link(inst)
    except BaseException:
        try:
            bpy.data.objects.remove(inst, do_unlink=True)
        except Exception:
            pass
        raise
    try:
        inst.rotation_mode = obj.rotation_mode
        inst.parent = obj.parent
        if obj.parent is not None:
            if obj.parent_type in ("VERTEX", "VERTEX_TRI"):
                warnings.append(f"parent_type_{obj.parent_type.lower()}_downgraded_to_object")
                inst.parent_type = "OBJECT"
                if abs(obj.parent.matrix_world.determinant()) > 1e-12:
                    L_old = ph_world @ obj.matrix_basis.inverted_safe()
                    inst.matrix_parent_inverse = obj.parent.matrix_world.inverted() @ L_old
            else:
                inst.parent_type = obj.parent_type
                if obj.parent_type == "BONE":
                    inst.parent_bone = obj.parent_bone
                inst.matrix_parent_inverse = obj.matrix_parent_inverse.copy()
        for attr in ("location", "rotation_euler", "rotation_quaternion", "rotation_axis_angle", "scale", "delta_location", "delta_rotation_euler", "delta_rotation_quaternion", "delta_scale", "hide_render", "hide_viewport"):
            setattr(inst, attr, getattr(obj, attr))
        if hasattr(obj, "visible_camera") and hasattr(inst, "visible_camera"):
            inst.visible_camera = obj.visible_camera
        try:
            inst.hide_set(obj.hide_get())
        except RuntimeError:
            pass
        _copy_custom_props(obj, inst)
        if obj.animation_data and obj.animation_data.action:
            inst.animation_data_create()
            inst.animation_data.action = obj.animation_data.action
            if obj.animation_data.action_slot is not None:
                inst.animation_data.action_slot = obj.animation_data.action_slot
        if obj.constraints:
            warnings.append("constraints_not_transferred")
        vl.update()
        children = list(obj.children)
        if children and not inst.evaluated_get(bpy.context.evaluated_depsgraph_get()).is_evaluated:
            raise BridgeError("CONTEXT_ERROR", f"Instancer for '{obj.name}' is not evaluated in the active view layer")
        prev_all = [(ch, (ch.parent, ch.parent_type, ch.parent_bone, ch.matrix_parent_inverse.copy())) for ch in children]
        try:
            for ch in children:
                _reparent_keep_world(ch, inst, "OBJECT")
        except BaseException:
            _restore_children(prev_all)
            vl.update()
            raise
    except BaseException:
        try:
            bpy.data.objects.remove(inst, do_unlink=True)
        except Exception:
            pass
        raise

    old_name, old_data = obj.name, obj.data
    reparented = [ch.name for ch in children]
    try:
        bpy.data.objects.remove(obj, do_unlink=True)
    except BaseException:
        _restore_children(prev_all)
        vl.update()
        try:
            bpy.data.objects.remove(inst, do_unlink=True)
        except Exception:
            pass
        raise
    inst.name = old_name if keep_name else sanitize_name(f"{col.name}_Inst")
    removed = _remove_if_orphan_safe([old_data], warnings, "replace")
    vl.update()
    if inst.evaluated_get(bpy.context.evaluated_depsgraph_get()).is_evaluated:
        err = max(abs(inst.matrix_world[i][j] - ph_world[i][j]) for i in range(4) for j in range(4))
        if err > 1e-5:
            warnings.append(f"world_mismatch:{err:.3g}")
    return inst, {
        "placeholder": old_name, "instance": inst.name, "collection": col.name, "library": lib_abs,
        "instance_offset": offset, "children_reparented": reparented, "removed_data": removed,
        "already_instance": False,
    }


def _validate_parent_bone(obj, cfg) -> dict:
    if not isinstance(cfg, dict):
        raise BridgeError("INVALID_PARAMS", "'parent_bone' must be an object")
    arm_name, bone = cfg.get("armature"), cfg.get("bone")
    for key, val in (("armature", arm_name), ("bone", bone)):
        if not isinstance(val, str) or not val or len(val.encode("utf-8")) > 63:
            raise BridgeError("INVALID_PARAMS", f"'parent_bone.{key}' must be a non-empty string (<= 63 bytes)")
    join = cfg.get("join_character_collection", True)
    if not isinstance(join, bool):
        raise BridgeError("INVALID_PARAMS", "'parent_bone.join_character_collection' must be a boolean")
    arm = _get_object(arm_name)
    if arm.type != "ARMATURE":
        raise BridgeError("INVALID_PARAMS", f"Object '{arm_name}' is not an ARMATURE")
    if bone not in arm.data.bones or bone not in arm.pose.bones:
        raise BridgeError("NOT_FOUND", f"Bone '{bone}' not found in '{arm.name}'")
    if obj == arm or arm.name in _descendant_names(obj):
        raise BridgeError("INVALID_PARAMS", f"Cannot parent '{obj.name}' to '{arm.name}': it would create a parent cycle")
    return {"arm": arm, "bone": bone, "join": join}


def _perform_parent_bone(obj, cfg: dict) -> dict:
    arm, bone = cfg["arm"], cfg["bone"]
    chk = _reparent_keep_world(obj, arm, "BONE", bone)
    char_name = None
    if cfg["join"] and arm.name.endswith("_Rig") and len(arm.name) > 4:
        char_col = bpy.data.collections.get(f"Char_{arm.name[:-4]}")
        if char_col is not None and char_col.library is None:
            _link_object_collection(obj, char_col.name)
            char_name = char_col.name
    return {"armature": arm.name, "bone": bone, "world_error": float(chk["world_error"]), "world_check": chk["world_check"], "character_collection": char_name}


def handle_object_update(_bridge, params: dict):
    if "background_image" in params:
        raise BridgeError("UNSUPPORTED", _BACKGROUND_IMAGE_MSG)
    apply_transform = _opt_bool(params, "apply_transform", False)
    make_single_user = _opt_bool(params, "make_single_user", True)
    obj = _get_object(params["name"])
    if obj.library is not None:
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Object '{obj.name}' is library-linked from '{obj.library.filepath}' and cannot be edited directly; append or create a local override first",
        )
    if apply_transform and not make_single_user and obj.data is not None and obj.data.library is not None:
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Data '{obj.data.name}' of '{obj.name}' is library-linked from '{obj.data.library.filepath}' and cannot be transformed with make_single_user=false; append or create a local override first",
        )
    if apply_transform and obj.type in ("EMPTY", "CAMERA", "LIGHT"):
        raise BridgeError(
            "UNSUPPORTED",
            f"apply_transform is not supported on {obj.type} object '{obj.name}' (no geometry data to bake transforms into)",
        )
    loc_val = _vec3_param(params["location"], "location") if "location" in params else None
    rot_val = _vec3_param(params["rotation_deg"], "rotation_deg") if "rotation_deg" in params else None
    scale_val = _vec3_param(params["scale"], "scale") if "scale" in params else None
    look_at_val = _vec3_param(params["look_at"], "look_at") if "look_at" in params else None
    offset_step_val = _vec3_param(params["offset_step"], "offset_step") if "offset_step" in params else None
    if "snap_to" in params:
        _validate_snap_to(params["snap_to"])
    rotation_mode_val = None
    if "rotation_mode" in params:
        raw_mode = params["rotation_mode"]
        if not isinstance(raw_mode, str) or raw_mode not in _ROTATION_MODES:
            raise BridgeError("INVALID_PARAMS", f"Unsupported rotation_mode '{raw_mode}'")
        rotation_mode_val = raw_mode
    if "collection" in params and not isinstance(params["collection"], str):
        raise BridgeError("INVALID_PARAMS", "'collection' must be a string")
    energy_val = _finite_number(params["energy"], "energy") if "energy" in params else None
    color_val = _finite_vec(params["color"], 3, "color") if "color" in params else None
    lens_val = _finite_number(params["lens"], "lens") if "lens" in params else None
    shade_smooth_val = _opt_bool(params, "shade_smooth", False) if "shade_smooth" in params else None
    visible_camera_val = _opt_bool(params, "visible_camera", True) if "visible_camera" in params else None
    warnings = []
    dup_mode = str(params.get("duplicate_mode", "NONE")).upper()
    if dup_mode not in ("NONE", "COPY", "LINKED"):
        raise BridgeError("INVALID_PARAMS", f"Unknown duplicate_mode '{dup_mode}'")
    has_replace = "replace_with_collection" in params
    has_placements = "placements" in params
    replace_name = params["replace_with_collection"] if has_replace else None
    placements_raw = params["placements"] if has_placements else None
    if "collection_library" in params and not has_replace:
        raise BridgeError("INVALID_PARAMS", "'collection_library' requires 'replace_with_collection'")
    keep_name = params.get("keep_name", True)
    if not isinstance(keep_name, bool):
        raise BridgeError("INVALID_PARAMS", "'keep_name' must be a boolean")
    bpy.context.view_layer.update()
    placements = None
    if has_placements:
        if "duplicate_mode" not in params:
            dup_mode = "LINKED"
        if dup_mode == "NONE":
            raise BridgeError("INVALID_PARAMS", "'placements' requires duplicate_mode LINKED or COPY")
        if "count" in params or "offset_step" in params:
            raise BridgeError("INVALID_PARAMS", "'placements' cannot be combined with count/offset_step")
        placements = _validate_placements(placements_raw, obj)
    if has_replace:
        if not isinstance(replace_name, str) or not _NAME_RE.match(replace_name):
            raise BridgeError("INVALID_PARAMS", "'replace_with_collection' must match [A-Za-z0-9_.-]+")
        if dup_mode != "NONE" or has_placements or "count" in params or apply_transform:
            raise BridgeError("INVALID_PARAMS", "'replace_with_collection' cannot be combined with duplicate_mode/placements/count/apply_transform")
    auto_key = params.get("auto_key", False)
    if not isinstance(auto_key, bool):
        raise BridgeError("INVALID_PARAMS", "'auto_key' must be a boolean")
    parent_cfg = _validate_parent_bone(obj, params["parent_bone"]) if "parent_bone" in params else None
    do_count_dup = placements is None and replace_name is None and dup_mode != "NONE"
    if do_count_dup or placements is not None:
        if dup_mode == "LINKED" and obj.type == "ARMATURE":
            raise BridgeError("UNSUPPORTED", "LINKED duplication of ARMATURE objects is forbidden")
        if obj.type != "ARMATURE" and _object_instances_armature(obj):
            raise BridgeError("UNSUPPORTED", "Instancers of collections containing an ARMATURE cannot be duplicated")
    count = 1
    if do_count_dup:
        raw_count = params.get("count", 1)
        if isinstance(raw_count, bool) or not isinstance(raw_count, int) or not 1 <= raw_count <= 256:
            raise BridgeError("INVALID_PARAMS", "'count' must be an integer in 1..=256")
        count = raw_count

    replace_resolved = _validate_replace_with_collection(obj, params) if replace_name is not None else None
    if apply_transform and not make_single_user and obj.data is not None and obj.data.users > 1:
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Cannot apply_transform to '{obj.name}': data '{obj.data.name}' is shared by {obj.data.users} users and make_single_user is false",
        )
    if (
        apply_transform
        and not make_single_user
        and dup_mode == "LINKED"
        and (do_count_dup or placements is not None)
        and obj.data is not None
    ):
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Cannot apply_transform to '{obj.name}' with duplicate_mode=LINKED and make_single_user=false: duplicated copies would share data '{obj.data.name}'",
        )
    if apply_transform:
        if _has_transform_animation(obj):
            raise BridgeError(
                "CONTEXT_ERROR",
                f"Cannot apply_transform to animated object '{obj.name}' with active transform F-curves; clear or bake animation first",
            )
        if obj.type == "ARMATURE" and _armature_has_pose(obj) and _has_non_identity_transform(obj, loc_val, rot_val, scale_val):
            raise BridgeError(
                "CONTEXT_ERROR",
                f"Cannot apply_transform to posed armature '{obj.name}': reset pose before baking armature transforms",
            )

    parent_res = _perform_parent_bone(obj, parent_cfg) if parent_cfg is not None else None
    if rotation_mode_val is not None:
        obj.rotation_mode = rotation_mode_val
    if loc_val is not None:
        obj.location = tuple(loc_val)
    if rot_val is not None:
        set_rotation_deg(obj, rot_val)
    if scale_val is not None:
        obj.scale = tuple(scale_val)
    if "collection" in params:
        _link_object_collection(obj, params["collection"])
        if parent_res is not None and parent_res.get("character_collection"):
            char_col = bpy.data.collections.get(parent_res["character_collection"])
            if char_col is None or obj.name not in char_col.objects:
                final_cols = [c.name for c in obj.users_collection if c != bpy.context.scene.collection]
                parent_res["character_collection"] = final_cols[0] if final_cols else None
    if obj.type == "LIGHT" and energy_val is not None:
        obj.data.energy = energy_val
    if obj.type == "LIGHT" and color_val is not None:
        obj.data.color = tuple(color_val)
    if obj.type == "CAMERA" and lens_val is not None:
        obj.data.lens = lens_val
    if shade_smooth_val is not None:
        _apply_shade_smooth(obj, shade_smooth_val)
    if visible_camera_val is not None and hasattr(obj, "visible_camera"):
        obj.visible_camera = visible_camera_val
    bpy.context.view_layer.update()
    if look_at_val is not None:
        _apply_look_at(obj, look_at_val)
        bpy.context.view_layer.update()
    snap_res = _perform_snap_to(obj, params["snap_to"]) if "snap_to" in params else None

    keyed, obj_paths, data_paths = [], [], []
    snapped = bool(snap_res and snap_res.get("snapped", True))
    snap_cfg = params.get("snap_to")
    if "location" in params or snapped:
        obj_paths.append("location")
    if "rotation_deg" in params or "look_at" in params or (snapped and isinstance(snap_cfg, dict) and _opt_bool(snap_cfg, "align_normal", False)):
        obj_paths.append(_rotation_path(obj))
    if "scale" in params:
        obj_paths.append("scale")
    if obj.type == "CAMERA" and "lens" in params:
        data_paths.append("lens")
    if obj.type == "LIGHT" and "energy" in params:
        data_paths.append("energy")
    if obj.type == "LIGHT" and "color" in params:
        data_paths.append("color")
    frame_now = bpy.context.scene.frame_current
    _auto_key_or_warn(obj, obj_paths, auto_key, frame_now, obj.name, keyed, warnings)
    if data_paths and obj.data is not None:
        _auto_key_or_warn(obj.data, data_paths, auto_key, frame_now, obj.data.name, keyed, warnings)

    dup_names, placement_res, replaced = [], None, None
    if do_count_dup:
        step = mathutils.Vector(offset_step_val if offset_step_val is not None else [2.0, 0.0, 0.0])
        for i in range(1, count + 1):
            dup = obj.copy()
            _strip_outfit_tags(dup)
            if dup_mode == "COPY":
                cache = {}
                if obj.data is not None:
                    dup.data = obj.data.copy()
                    _copy_data_actions(obj, dup, cache)
                _copy_id_action(obj, dup, cache)
                _shift_action_location_fcurves(dup, step * i)
            dup.location = obj.location + step * i
            for c in obj.users_collection:
                c.objects.link(dup)
            dup_names.append(dup.name)
    elif placements is not None:
        placement_res = _perform_placements(obj, placements, dup_mode, warnings)
        dup_names = [p["name"] for p in placement_res]
    elif replace_name is not None:
        obj, replaced = _perform_replace_with_collection(obj, params, keep_name, warnings, resolved=replace_resolved)

    instancing_broken = False
    if apply_transform:
        with mode_guard():
            if make_single_user and obj.data and obj.data.users > 1:
                obj.data = obj.data.copy()
                instancing_broken = True
            with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj], selected_editable_objects=[obj]):
                bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    out = {
        "name": obj.name, "location": [float(v) for v in obj.location], "rotation_deg": get_rotation_deg(obj),
        "rotation_mode": obj.rotation_mode, "snap": snap_res, "duplicates": dup_names,
        "instancing_broken": instancing_broken, "warnings": warnings,
    }
    if parent_res is not None:
        out["parent"] = parent_res
    if auto_key:
        out["keyed"] = keyed
    if placement_res is not None:
        out["placements"] = placement_res
    if replaced is not None:
        out["replaced"] = replaced
    return out


def _collect_object_helpers(obj) -> set[str]:
    helper_names = set()
    if obj.type == "CAMERA":
        par = obj.parent
        if par is not None and par.type == "EMPTY" and (
            par.get("mcp_orbit_helper") == obj.name or par.name == f"_mcp_orbit_pivot_{obj.name}"
        ):
            helper_names.add(par.name)
        for c in obj.constraints:
            if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK":
                tgt = getattr(c, "target", None)
                if tgt is not None and tgt.type == "EMPTY":
                    helper_names.add(tgt.name)
    if obj.type == "ARMATURE":
        for pb in obj.pose.bones:
            for c in pb.constraints:
                if c.type == "IK" and (c.name == "MCP_IK" or c.name.startswith("MCP_IK.")):
                    tgt = getattr(c, "target", None)
                    if tgt is not None and tgt.type == "EMPTY" and tgt.name.startswith("_mcp_ik_tgt_"):
                        helper_names.add(tgt.name)
    for o in bpy.data.objects:
        if o.type == "EMPTY" and o.get("mcp_orbit_helper") == obj.name:
            helper_names.add(o.name)
    return helper_names


def _remove_helper_if_unused(hname: str) -> None:
    helper = bpy.data.objects.get(hname)
    if helper is None or helper.type != "EMPTY":
        return
    still_used = (
        any(o.parent == helper for o in bpy.data.objects)
        or any(getattr(c, "target", None) == helper for o in bpy.data.objects for c in o.constraints)
        or any(
            ob.type == "ARMATURE"
            and any(getattr(c, "target", None) == helper for b in ob.pose.bones for c in b.constraints)
            for ob in bpy.data.objects
        )
    )
    if not still_used:
        bpy.data.objects.remove(helper, do_unlink=True)


def _delete_object_with_helpers(ob) -> None:
    if ob.name not in bpy.data.objects:
        return
    helpers = _collect_object_helpers(ob)
    bpy.data.objects.remove(ob, do_unlink=True)
    for hname in helpers:
        _remove_helper_if_unused(hname)


def handle_object_delete(_bridge, params: dict):
    requested = []
    if "name" in params:
        if not isinstance(params["name"], str) or not params["name"]:
            raise BridgeError("INVALID_PARAMS", "'name' must be a non-empty string")
        requested.append(params["name"])
    if "names" in params:
        requested.extend(_require_str_list(params["names"], "names"))
    requested = list(dict.fromkeys(requested))
    missing = [n for n in requested if n not in bpy.data.objects]
    if missing:
        raise BridgeError("NOT_FOUND", f"Object(s) not found: {', '.join(missing)}", details={"missing": missing})
    order = list(requested)
    if _opt_bool(params, "delete_hierarchy", False):
        extra = set()
        for n in requested:
            extra |= _descendant_names(bpy.data.objects[n])
        order.extend(sorted(extra - set(requested)))
    for n in order:
        target = bpy.data.objects.get(n)
        if target is not None:
            _delete_object_with_helpers(target)
    if _opt_bool(params, "purge_orphans", False):
        bpy.ops.outliner.orphans_purge(do_recursive=True)
    return {"deleted": order}


def handle_collection_crud(_bridge, params: dict):
    action = params.get("action")
    sc_root = bpy.context.scene.collection
    if action == "create":
        cname = sanitize_name(params["name"])
        if cname in bpy.data.collections:
            raise BridgeError("ALREADY_EXISTS", f"Collection '{cname}' exists")
        hide_viewport_val = _opt_bool(params, "hide_viewport", False) if "hide_viewport" in params else None
        hide_render_val = _opt_bool(params, "hide_render", False) if "hide_render" in params else None
        parent = bpy.data.collections.get(params.get("parent")) if params.get("parent") else sc_root
        if parent is None:
            raise BridgeError("NOT_FOUND", f"Parent collection '{params.get('parent')}' not found")
        col = bpy.data.collections.new(cname)
        if hide_viewport_val is not None:
            col.hide_viewport = hide_viewport_val
        if hide_render_val is not None:
            col.hide_render = hide_render_val
        try:
            parent.children.link(col)
        except BaseException:
            bpy.data.collections.remove(col)
            raise
        return {"name": col.name}
    if action == "read":
        return {"collections": [
            {"name": c.name, "objects": [o.name for o in c.objects], "hide_viewport": c.hide_viewport, "hide_render": c.hide_render}
            for c in bpy.data.collections
        ]}
    if action == "update":
        raw_name = params.get("name")
        if not isinstance(raw_name, str) or not raw_name:
            raise BridgeError("INVALID_PARAMS", "'name' must be a non-empty string")
        col = bpy.data.collections.get(raw_name)
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{raw_name}' not found")
        new_name_val = None
        if "new_name" in params:
            if not isinstance(params["new_name"], str):
                raise BridgeError("INVALID_PARAMS", "'new_name' must be a string")
            new_name_val = sanitize_name(params["new_name"])
        hide_viewport_val = _opt_bool(params, "hide_viewport", False) if "hide_viewport" in params else None
        hide_render_val = _opt_bool(params, "hide_render", False) if "hide_render" in params else None
        target_parent = None
        if "parent" in params:
            raw_parent = params["parent"]
            if not isinstance(raw_parent, str) or not raw_parent.strip():
                raise BridgeError("INVALID_PARAMS", "'parent' must be a non-empty string")
            if raw_parent == bpy.context.scene.collection.name:
                target_parent = bpy.context.scene.collection
            else:
                target_parent = bpy.data.collections.get(raw_parent)
                if target_parent is None:
                    raise BridgeError("NOT_FOUND", f"Parent collection '{raw_parent}' not found")
            if target_parent is col or target_parent in col.children_recursive:
                raise BridgeError("INVALID_PARAMS", f"Cannot reparent collection '{col.name}' under itself or its descendant '{target_parent.name}'")
        if new_name_val is not None:
            col.name = new_name_val
        if hide_viewport_val is not None:
            col.hide_viewport = hide_viewport_val
        if hide_render_val is not None:
            col.hide_render = hide_render_val
        if target_parent is not None:
            parents_to_check = [bpy.context.scene.collection, *list(bpy.data.collections)]
            for candidate in parents_to_check:
                if candidate is not target_parent and col.name in candidate.children:
                    candidate.children.unlink(col)
            if col.name not in target_parent.children:
                target_parent.children.link(col)
        return {"name": col.name}
    if action == "delete":
        col = bpy.data.collections.get(params["name"])
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{params['name']}' not found")
        if _opt_bool(params, "delete_objects", False):
            descendant_cols = list(col.children_recursive)
            all_obj_names = list(dict.fromkeys([
                *(o.name for o in col.objects),
                *(o.name for c in descendant_cols for o in c.objects),
            ]))
            for ob_name in all_obj_names:
                ob = bpy.data.objects.get(ob_name)
                if ob is not None:
                    _delete_object_with_helpers(ob)
            for c in reversed(descendant_cols):
                if c.name in bpy.data.collections:
                    bpy.data.collections.remove(c)
        else:
            surviving_parent = next(
                (c for c in bpy.data.collections if c != col and col.name in c.children),
                sc_root,
            )
            for child in list(col.children):
                other_parent = any(c != col and child.name in c.children for c in bpy.data.collections)
                if not other_parent and child.name not in sc_root.children:
                    if child.name not in surviving_parent.children:
                        surviving_parent.children.link(child)
            for ob in list(col.objects):
                if any(uc != col for uc in ob.users_collection):
                    continue
                if ob.name not in surviving_parent.objects:
                    surviving_parent.objects.link(ob)
        bpy.data.collections.remove(col)
        return {"deleted": params["name"]}
    raise BridgeError("INVALID_PARAMS", f"Invalid collection_crud action '{action}'")


def _valid_modifier_types() -> set[str]:
    try:
        return {item.identifier.upper() for item in bpy.types.Modifier.bl_rna.properties["type"].enum_items}
    except Exception:
        return set()


_POINTER_DATA_POOLS = {
    "Object": "objects",
    "Collection": "collections",
    "Mesh": "meshes",
    "Curve": "curves",
    "Image": "images",
    "Texture": "textures",
    "Material": "materials",
    "Armature": "armatures",
    "Lattice": "lattices",
    "Camera": "cameras",
    "Light": "lights",
}


def _resolve_modifier_pointer(mod, key: str, val):
    prop = mod.bl_rna.properties.get(key)
    if prop is None or prop.type != "POINTER":
        return val
    if val is None or isinstance(val, bpy.types.ID):
        return val
    fixed = getattr(prop, "fixed_type", None)
    fixed_id = getattr(fixed, "identifier", None) if fixed is not None else None
    pool_attr = _POINTER_DATA_POOLS.get(fixed_id)
    if pool_attr is None:
        return val
    if not isinstance(val, str) or not val.strip():
        raise BridgeError("INVALID_PARAMS", f"Modifier setting '{key}' expects a {fixed_id} name or null")
    pool = getattr(bpy.data, pool_attr)
    resolved = pool.get(val)
    if resolved is None:
        raise BridgeError("NOT_FOUND", f"{fixed_id} '{val}' not found for modifier setting '{key}'")
    return resolved


def _apply_modifier_settings(mod, settings: dict):
    for k, v in settings.items():
        if not isinstance(k, str) or not hasattr(mod, k):
            raise BridgeError("INVALID_PARAMS", f"Modifier '{mod.name}' has no setting '{k}'")
        prop = mod.bl_rna.properties.get(k)
        coerced = _resolve_modifier_pointer(mod, k, v)
        try:
            setattr(mod, k, coerced)
        except (TypeError, ValueError, AttributeError) as exc:
            raise BridgeError("INVALID_PARAMS", f"Invalid modifier setting '{k}': {exc}") from exc
        if prop is not None and prop.type == "POINTER" and coerced is not None:
            if mod.type == "ARMATURE" and k == "object" and getattr(coerced, "type", None) != "ARMATURE":
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"Incompatible {type(coerced).__name__} '{getattr(coerced, 'name', coerced)}' for modifier setting '{k}' on '{mod.name}'",
                )
            if getattr(mod, k) != coerced:
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"Incompatible {type(coerced).__name__} '{getattr(coerced, 'name', coerced)}' for modifier setting '{k}' on '{mod.name}'",
                )


def handle_modifier_crud(_bridge, params: dict):
    action = params.get("action")
    object_name = _require_str(params, "object_name")
    if "settings" in params and not isinstance(params["settings"], dict):
        raise BridgeError("INVALID_PARAMS", "'settings' must be an object")
    if action in ("update", "apply", "delete"):
        mod_name = _require_str(params, "modifier_name")
    elif action == "create":
        mod_name = _require_str(params, "modifier_name") if "modifier_name" in params else None
    else:
        mod_name = params.get("modifier_name")
    obj = _get_object(object_name)
    if action == "read":
        return {"modifiers": [{"name": m.name, "type": m.type} for m in obj.modifiers]}
    if action == "create":
        raw_type = _require_str(params, "modifier_type")
        mtype = raw_type.upper()
        if mtype not in _valid_modifier_types():
            raise BridgeError("INVALID_PARAMS", f"Unsupported modifier_type '{raw_type}'")
        settings = params.get("settings") or {}
        try:
            mod = obj.modifiers.new(name=mod_name or mtype.title(), type=mtype)
        except (TypeError, ValueError, RuntimeError) as exc:
            raise BridgeError("INVALID_PARAMS", f"Cannot create modifier '{raw_type}': {exc}") from exc
        if mod is None:
            raise BridgeError(
                "INVALID_PARAMS", f"Modifier type '{mtype}' is not supported on {obj.type} object '{obj.name}'"
            )
        try:
            _apply_modifier_settings(mod, settings)
        except BaseException:
            if mod.name in obj.modifiers:
                obj.modifiers.remove(mod)
            raise
        return {"object": obj.name, "modifier": mod.name, "type": mod.type}
    mod = obj.modifiers.get(mod_name or "")
    if mod is None:
        raise BridgeError("NOT_FOUND", f"Modifier '{mod_name}' not found on '{obj.name}'")
    if action == "update":
        settings = params.get("settings") or {}
        snapshot = {}
        for k in settings:
            if not isinstance(k, str) or not hasattr(mod, k):
                raise BridgeError("INVALID_PARAMS", f"Modifier '{mod.name}' has no setting '{k}'")
            old = getattr(mod, k)
            snapshot[k] = _snapshot_rna_value(old)
        try:
            _apply_modifier_settings(mod, settings)
        except BaseException:
            for k, old in snapshot.items():
                try:
                    setattr(mod, k, old)
                except Exception:
                    pass
            raise
        return {"object": obj.name, "modifier": mod.name}
    if action == "delete":
        obj.modifiers.remove(mod)
        return {"deleted": mod_name}
    if action == "apply":
        make_single_user = _opt_bool(params, "make_single_user", True)
        if obj.type == "MESH" and obj.data and obj.data.shape_keys is not None:
            raise BridgeError("CONTEXT_ERROR", f"Cannot apply modifier on '{obj.name}' while it has shape keys")
        instancing_broken = False
        orig_data = None
        if obj.data is not None and obj.data.users > 1:
            if not make_single_user:
                raise BridgeError(
                    "CONTEXT_ERROR",
                    f"Cannot apply modifier on '{obj.name}': data is shared by {obj.data.users} objects (pass make_single_user=true to copy)",
                )
            orig_data = obj.data
            obj.data = obj.data.copy()
            instancing_broken = True
        def _restore_data():
            if orig_data is None:
                return
            copied = obj.data
            obj.data = orig_data
            if copied is not None and copied.users == 0:
                try:
                    if isinstance(copied, bpy.types.Mesh):
                        bpy.data.meshes.remove(copied)
                    elif isinstance(copied, bpy.types.Curve):
                        bpy.data.curves.remove(copied)
                except Exception:
                    pass
        try:
            with mode_guard():
                with bpy.context.temp_override(object=obj, active_object=obj, selected_objects=[obj], selected_editable_objects=[obj]):
                    op_res = bpy.ops.object.modifier_apply(modifier=mod.name)
            if "FINISHED" not in op_res:
                raise RuntimeError("modifier_apply operator did not finish")
        except RuntimeError as exc:
            _restore_data()
            raise BridgeError(
                "CONTEXT_ERROR",
                f"Cannot apply modifier '{mod_name}' on {obj.type} object '{obj.name}': {exc}",
            ) from exc
        except BaseException:
            _restore_data()
            raise
        return {"applied": mod_name, "object": obj.name, "instancing_broken": instancing_broken}
    raise BridgeError("INVALID_PARAMS", f"Invalid modifier_crud action '{action}'")
