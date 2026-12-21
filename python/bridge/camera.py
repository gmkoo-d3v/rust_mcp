import json
import math
import re

import bpy
from bpy_extras import anim_utils
import mathutils

from .errors import BridgeError
from .security import validate_safe_path
from .common import (
    _aim_world, _aim_world_dir, _align_quaternion_action_signs, _finite_number, _get_object, _inspect_world_bounds,
    _local_rotation_for_world_basis, _normalize_key_interpolation, _opt_bool, _opt_int,
    _parent_linear_space, _parent_space, _require_str, _rotation_path, _set_local_rotation_matrix, _set_world_location,
    _snapshot_rna_value, _translate_world, _vec3_param, _world_rotation_basis, get_rotation_deg,
)

_CAMERA_DATA_PATHS = {"lens", "ortho_scale", "clip_start", "clip_end", "dof.focus_distance", "dof.aperture_fstop"}
_LIGHT_DATA_PATHS = {"energy", "color", "shadow_soft_size", "spot_size", "spot_blend"}
_BG_DEPTHS = ("BACK", "FRONT")
_BG_FRAME_METHODS = ("STRETCH", "FIT", "CROP")
_MCP_HANDHELD_NOISE = "_mcp_handheld"
_ORBIT_PREV_PARENT_TAG = "_mcp_orbit_prev_parent"
_ORBIT_PIVOT_PREFIX = "_mcp_orbit_pivot_"
_ORBIT_HELPER_TAG = "mcp_orbit_helper"
_FRAME_MIN = -1_048_574
_FRAME_MAX = 1_048_574


_SOCKET_INDEX_RE = re.compile(r"\.(inputs|outputs)\[(?:\"([^\"]+)\"|'([^']+)')\]")


def _canonicalize_node_tree_path(nt, data_path: str) -> str:
    out = data_path
    pos = 0
    while True:
        m = _SOCKET_INDEX_RE.search(out, pos)
        if m is None:
            return out
        prefix = out[:m.start()]
        try:
            owner = nt.path_resolve(prefix) if prefix else nt
        except (AttributeError, ValueError, TypeError, RuntimeError):
            pos = m.end()
            continue
        coll_name = m.group(1)
        sock_name = m.group(2) if m.group(2) is not None else m.group(3)
        sockets = getattr(owner, coll_name, None)
        idx = None
        if sockets is not None:
            for i, sock in enumerate(sockets):
                if sock.name == sock_name or sock.identifier == sock_name:
                    idx = i
                    break
        if idx is None:
            pos = m.end()
            continue
        replacement = f"{prefix}.{coll_name}[{idx}]"
        out = replacement + out[m.end():]
        pos = len(replacement)


def _route_material_key_path(mat, rest: str):
    if rest.startswith("node_tree."):
        nt = mat.node_tree
        if nt is None:
            raise BridgeError("NOT_FOUND", f"Material '{mat.name}' has no node_tree")
        return nt, _canonicalize_node_tree_path(nt, rest[len("node_tree."):])
    return mat, rest


def _resolve_material_key_target(obj, data_path: str):
    if data_path.startswith("active_material."):
        rest = data_path[len("active_material."):]
        mat = getattr(obj, "active_material", None)
        if mat is None:
            raise BridgeError("NOT_FOUND", f"Object '{obj.name}' has no active_material")
        return _route_material_key_path(mat, rest)
    if data_path.startswith("data.materials["):
        end = data_path.find("]")
        if end != -1 and data_path[end:].startswith("]."):
            raw_idx = data_path[len("data.materials["):end]
            rest = data_path[end + 2:]
            if raw_idx.isdigit():
                idx = int(raw_idx)
                mats = obj.data.materials if obj.data is not None and hasattr(obj.data, "materials") else None
                if mats is None or idx >= len(mats) or mats[idx] is None:
                    raise BridgeError("NOT_FOUND", f"Object '{obj.name}' has no material at data.materials[{idx}]")
                return _route_material_key_path(mats[idx], rest)
    if data_path.startswith("material_slots["):
        end = data_path.find("]")
        if end != -1 and data_path[end:].startswith("].material."):
            raw_idx = data_path[len("material_slots["):end]
            rest = data_path[end + len("].material."):]
            if raw_idx.isdigit():
                idx = int(raw_idx)
                slots = getattr(obj, "material_slots", None)
                mat = slots[idx].material if slots is not None and idx < len(slots) else None
                if mat is None:
                    raise BridgeError("NOT_FOUND", f"Object '{obj.name}' has no material at material_slots[{idx}]")
                return _route_material_key_path(mat, rest)
    return None


def _attached_materials(obj) -> list:
    mats = []
    slots = getattr(obj, "material_slots", None)
    if slots is not None:
        for slot in slots:
            if slot.material is not None:
                mats.append(slot.material)
    data = getattr(obj, "data", None)
    data_mats = getattr(data, "materials", None) if data is not None else None
    if data_mats is not None:
        for mat in data_mats:
            if mat is not None:
                mats.append(mat)
    return mats


def _resolve_key_target_and_path(obj, data_path: str):
    mat_target = _resolve_material_key_target(obj, data_path)
    if mat_target is not None:
        return mat_target
    if obj.data is not None:
        inner = data_path[5:] if data_path.startswith("data.") else data_path
        if obj.type == "CAMERA" and inner in _CAMERA_DATA_PATHS:
            return obj.data, inner
        if obj.type == "LIGHT" and inner in _LIGHT_DATA_PATHS:
            return obj.data, inner
    return obj, data_path


def _split_data_path_leaf(data_path: str):
    quote = None
    in_bracket = False
    last_dot = -1
    for i, ch in enumerate(data_path):
        if quote is not None:
            if ch == quote and (i == 0 or data_path[i - 1] != "\\"):
                quote = None
            continue
        if ch in ("'", '"'):
            quote = ch
        elif ch == "[":
            in_bracket = True
        elif ch == "]":
            in_bracket = False
        elif ch == "." and not in_bracket:
            last_dot = i
    return ("", data_path) if last_dot == -1 else (data_path[:last_dot], data_path[last_dot + 1:])


def _validate_cut_name(raw, key: str = "cut_name") -> str:
    if not isinstance(raw, str):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be a string")
    name = raw.strip()
    if not name:
        raise BridgeError("INVALID_PARAMS", f"'{key}' must not be empty")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in name):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must not contain control characters")
    if len(name.encode("utf-8")) > 63:
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be at most 63 UTF-8 bytes")
    return name


def _resolve_cut_camera(cam_name):
    if not isinstance(cam_name, str) or not cam_name:
        raise BridgeError("INVALID_PARAMS", "'camera_name' must be a non-empty string")
    cam_obj = _get_object(cam_name)
    if cam_obj.type != "CAMERA":
        raise BridgeError("INVALID_PARAMS", f"'{cam_obj.name}' is not a CAMERA")
    return cam_obj


def _camera_or_default(sc, params):
    cam_obj = _get_object(params.get("camera_name") or (sc.camera.name if sc.camera else ""))
    if cam_obj.type != "CAMERA":
        raise BridgeError("INVALID_PARAMS", f"Object '{cam_obj.name}' is not a CAMERA")
    return cam_obj


def _find_cut(cuts: list, markers, name: str):
    return next((c for c in cuts if c.get("name") == name), None), markers.get(name)


def _cut_frame(raw) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)) or float(raw) != int(raw):
        raise BridgeError("INVALID_PARAMS", "'frame' must be an integer")
    value = int(raw)
    if value < _FRAME_MIN or value > _FRAME_MAX:
        raise BridgeError("INVALID_PARAMS", f"'frame' must be an integer in {_FRAME_MIN}..{_FRAME_MAX}")
    return value


def _load_mcp_cuts(sc) -> list[dict]:
    if "mcp_cuts" in sc:
        try:
            data = json.loads(sc["mcp_cuts"])
            if isinstance(data, list):
                return data
        except Exception:
            pass
    cuts = [
        {"name": m.name, "frame": int(m.frame), "camera": m.camera.name if m.camera else None, "note": ""}
        for m in sc.timeline_markers
    ]
    cuts.sort(key=lambda c: c["frame"])
    return cuts


def _save_mcp_cuts(sc, cuts: list[dict]):
    cuts.sort(key=lambda c: int(c.get("frame", 1)))
    sc["mcp_cuts"] = json.dumps(cuts, ensure_ascii=False)


def _remove_image_quietly(img) -> None:
    try:
        bpy.data.images.remove(img)
    except (RuntimeError, ReferenceError):
        pass


def _prepare_background_image(bg_cfg) -> dict:
    if not isinstance(bg_cfg, dict):
        raise BridgeError("INVALID_PARAMS", "background_image must be an object")
    fp = bg_cfg.get("filepath")
    if not isinstance(fp, str) or not fp:
        raise BridgeError("INVALID_PARAMS", "background_image.filepath must be a non-empty string")
    alpha = _finite_number(bg_cfg.get("alpha", 0.5), "background_image.alpha", 0.0, 1.0)
    depth, method = bg_cfg.get("display_depth", "BACK"), bg_cfg.get("frame_method", "FIT")
    if not isinstance(depth, str) or depth.upper() not in _BG_DEPTHS:
        raise BridgeError("INVALID_PARAMS", "background_image.display_depth must be BACK or FRONT")
    if not isinstance(method, str) or method.upper() not in _BG_FRAME_METHODS:
        raise BridgeError("INVALID_PARAMS", "background_image.frame_method must be STRETCH, FIT or CROP")
    p = validate_safe_path(fp)
    if not p.is_file():
        raise BridgeError("NOT_FOUND", f"Background image file not found: {p}")
    before = {im.as_pointer() for im in bpy.data.images}
    try:
        img = bpy.data.images.load(str(p), check_existing=True)
    except RuntimeError as exc:
        raise BridgeError("INVALID_PARAMS", f"Cannot load background image '{p}': {exc}") from exc
    created = img.as_pointer() not in before
    try:
        size = tuple(img.size)
        if size[0] <= 0 or size[1] <= 0 or not img.has_data:
            raise BridgeError("INVALID_PARAMS", f"Background image '{p}' could not be decoded as an image")
    except BaseException:
        if created:
            _remove_image_quietly(img)
        raise
    return {"path": p, "image": img, "created": created, "alpha": float(alpha), "display_depth": depth.upper(), "frame_method": method.upper()}


def _bg_entries_snapshot(cam_data) -> list[dict]:
    return [
        {
            "ptr": bg.as_pointer(), "image": bg.image, "alpha": float(bg.alpha),
            "display_depth": bg.display_depth, "frame_method": bg.frame_method,
        }
        for bg in cam_data.background_images
    ]


def _restore_bg_entries(cam_data, snap_entries: list[dict]) -> None:
    keep = {e["ptr"] for e in snap_entries}
    for bg in [b for b in cam_data.background_images if b.as_pointer() not in keep]:
        cam_data.background_images.remove(bg)
    by_ptr = {e["ptr"]: e for e in snap_entries}
    for bg in cam_data.background_images:
        entry = by_ptr.get(bg.as_pointer())
        if entry is not None:
            bg.image, bg.alpha = entry["image"], entry["alpha"]
            bg.display_depth, bg.frame_method = entry["display_depth"], entry["frame_method"]


def _apply_background_plan(cam_obj, plan: dict) -> dict:
    cam_obj.data.show_background_images = True
    bgs = cam_obj.data.background_images
    bg = bgs[-1] if len(bgs) else bgs.new()
    bg.image, bg.alpha = plan["image"], plan["alpha"]
    bg.display_depth, bg.frame_method = plan["display_depth"], plan["frame_method"]
    return {
        "filepath": str(plan["path"]), "alpha": float(bg.alpha), "display_depth": bg.display_depth,
        "frame_method": bg.frame_method, "viewport_overlay_only": True,
    }


def _apply_camera_background_image(cam_obj, bg_cfg: dict) -> dict:
    plan = _prepare_background_image(bg_cfg)
    show_before = bool(cam_obj.data.show_background_images)
    bg_snap = _bg_entries_snapshot(cam_obj.data)
    try:
        return _apply_background_plan(cam_obj, plan)
    except BaseException:
        _restore_bg_entries(cam_obj.data, bg_snap)
        cam_obj.data.show_background_images = show_before
        if plan["created"]:
            _remove_image_quietly(plan["image"])
        raise


def _apply_easing_and_handheld(id_data, f_start: int, f_end: int, easing: str, handheld_strength: float, data_paths):
    interp = "LINEAR" if str(easing).upper() == "LINEAR" else "BEZIER"
    if not (id_data.animation_data and id_data.animation_data.action_slot is not None):
        return
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(id_data.animation_data)
    if cb is None:
        return
    for fc in cb.fcurves:
        if fc.data_path not in data_paths:
            continue
        for kp in fc.keyframe_points:
            if f_start - 0.01 <= kp.co.x <= f_end + 0.01:
                kp.interpolation = interp
        if fc.data_path != "location":
            continue
        for m in list(fc.modifiers):
            if m.type != "NOISE":
                continue
            if not (m.name == _MCP_HANDHELD_NOISE or m.name.startswith(_MCP_HANDHELD_NOISE + ".")):
                continue
            overlaps = (not m.use_restricted_range) or (
                float(m.frame_start) <= float(f_end) and float(m.frame_end) >= float(f_start)
            )
            if overlaps:
                fc.modifiers.remove(m)
        if handheld_strength > 0.0:
            mod = fc.modifiers.new(type="NOISE")
            mod.name = _MCP_HANDHELD_NOISE
            mod.strength, mod.scale = float(handheld_strength), 8.0
            mod.phase = float(fc.array_index) * 17.3
            mod.use_restricted_range = True
            mod.frame_start, mod.frame_end = float(f_start), float(f_end)


def _transform_state(obj) -> dict:
    return {
        "parent": obj.parent, "parent_type": obj.parent_type, "parent_bone": obj.parent_bone,
        "mpi": obj.matrix_parent_inverse.copy(), "location": obj.location.copy(),
        "rotation_mode": obj.rotation_mode, "euler": obj.rotation_euler.copy(),
        "quat": obj.rotation_quaternion.copy(), "aa": tuple(obj.rotation_axis_angle), "scale": obj.scale.copy(),
    }


def _restore_transform_state(obj, st: dict) -> None:
    obj.parent, obj.parent_type, obj.parent_bone = st["parent"], st["parent_type"], st["parent_bone"]
    obj.matrix_parent_inverse, obj.location = st["mpi"], st["location"]
    obj.rotation_mode = st["rotation_mode"]
    obj.rotation_euler, obj.rotation_quaternion, obj.rotation_axis_angle = st["euler"], st["quat"], st["aa"]
    obj.scale = st["scale"]
    bpy.context.view_layer.update()


def _check_world_pose(obj, p, R_w) -> tuple[float, float, float]:
    M = _parent_linear_space(obj) @ obj.matrix_basis
    m3 = M.to_3x3()
    pos_err = (M.translation - mathutils.Vector(p)).length
    z_w = (m3 @ mathutils.Vector((0.0, 0.0, 1.0))).normalized()
    z_t = R_w @ mathutils.Vector((0.0, 0.0, 1.0))
    y_w = (m3 @ mathutils.Vector((0.0, 1.0, 0.0))).normalized()
    y_t = R_w @ mathutils.Vector((0.0, 1.0, 0.0))
    roll = math.acos(max(-1.0, min(1.0, y_w.dot(y_t))))
    return pos_err, z_w.dot(z_t), roll


def _pivot_rotation_basis_fail(obj, what: str, pos_err: float, fwd_dot: float):
    return BridgeError(
        "CONTEXT_ERROR",
        f"Could not {what} orbit pivot for '{obj.name}' without moving the camera "
        f"(position error {pos_err:.3g}, forward dot {fwd_dot:.9g}); reverted",
    )


def _detach_orbit_parent(obj, warnings: list) -> None:
    par = obj.parent
    if par is None or par.type != "EMPTY" or par.get(_ORBIT_HELPER_TAG) != obj.name:
        return
    bpy.context.view_layer.update()
    pre = _transform_state(obj)
    p0, R0 = obj.matrix_world.translation.copy(), _world_rotation_basis(obj)
    data = None
    tag_raw = obj.get(_ORBIT_PREV_PARENT_TAG)
    if tag_raw:
        try:
            data = json.loads(str(tag_raw))
        except (TypeError, ValueError):
            data = None
    new_warnings = []
    try:
        restored = False
        if data is not None:
            par = bpy.data.objects.get(data.get("parent", ""))
            if par is not None:
                ptype, pbone = data.get("parent_type", "OBJECT"), data.get("parent_bone", "") or ""
                if _parent_space(par, ptype, pbone) is not None:
                    obj.parent, obj.parent_type, obj.parent_bone = par, ptype, pbone
                    mpi, scale = data.get("mpi"), data.get("scale")
                    obj.matrix_parent_inverse = mathutils.Matrix(mpi) if mpi else mathutils.Matrix.Identity(4)
                    if scale and len(scale) == 3:
                        obj.scale = tuple(float(v) for v in scale)
                    restored = True
            if not restored:
                new_warnings.append("orbit_prev_parent_missing")
        if not restored:
            obj.parent, obj.parent_type, obj.parent_bone = None, "OBJECT", ""
            obj.matrix_parent_inverse = mathutils.Matrix.Identity(4)
        bpy.context.view_layer.update()
        _set_world_location(obj, p0)
        _set_local_rotation_matrix(obj, _local_rotation_for_world_basis(obj, R0, "Z"))
        bpy.context.view_layer.update()
        pos_err, fwd_dot, roll = _check_world_pose(obj, p0, R0)
        if pos_err > 1e-4 or fwd_dot < 1.0 - 1e-6:
            raise _pivot_rotation_basis_fail(obj, "leave", pos_err, fwd_dot)
        if roll > 1e-3:
            new_warnings.append("orbit_restore_roll_approximated")
    except BaseException:
        _restore_transform_state(obj, pre)
        raise
    if _ORBIT_PREV_PARENT_TAG in obj:
        del obj[_ORBIT_PREV_PARENT_TAG]
    warnings.extend(new_warnings)


def _attach_orbit_pivot(cam_obj, pivot, warnings: list) -> None:
    bpy.context.view_layer.update()
    pre = _transform_state(cam_obj)
    had_tag = _ORBIT_PREV_PARENT_TAG in cam_obj
    old_tag = cam_obj.get(_ORBIT_PREV_PARENT_TAG) if had_tag else None
    p0, R0 = cam_obj.matrix_world.translation.copy(), _world_rotation_basis(cam_obj)
    m3 = cam_obj.matrix_world.to_3x3()
    world_scale = mathutils.Vector((m3.col[0].length, m3.col[1].length, m3.col[2].length))
    orig_parent = cam_obj.parent
    try:
        if orig_parent is None:
            if had_tag:
                del cam_obj[_ORBIT_PREV_PARENT_TAG]
        else:
            cam_obj[_ORBIT_PREV_PARENT_TAG] = json.dumps({
                "parent": orig_parent.name, "parent_type": cam_obj.parent_type, "parent_bone": cam_obj.parent_bone,
                "mpi": [[float(v) for v in row] for row in cam_obj.matrix_parent_inverse],
                "scale": [float(v) for v in cam_obj.scale],
            })
        cam_obj.parent, cam_obj.parent_type, cam_obj.parent_bone = pivot, "OBJECT", ""
        cam_obj.matrix_parent_inverse = pivot.matrix_world.inverted()
        bpy.context.view_layer.update()
        cam_obj.scale = world_scale
        _set_world_location(cam_obj, p0)
        _set_local_rotation_matrix(cam_obj, _local_rotation_for_world_basis(cam_obj, R0, "Z"))
        bpy.context.view_layer.update()
        pos_err, fwd_dot, _roll = _check_world_pose(cam_obj, p0, R0)
        if pos_err > 1e-4 or fwd_dot < 1.0 - 1e-6:
            raise _pivot_rotation_basis_fail(cam_obj, "attach", pos_err, fwd_dot)
    except BaseException:
        _restore_transform_state(cam_obj, pre)
        if had_tag:
            cam_obj[_ORBIT_PREV_PARENT_TAG] = old_tag
        elif _ORBIT_PREV_PARENT_TAG in cam_obj:
            del cam_obj[_ORBIT_PREV_PARENT_TAG]
        raise
    if orig_parent is not None:
        warnings.append(f"orbit_parent_suspended:{orig_parent.name}")


def _cam_snapshot(cam_obj):
    cd = cam_obj.data
    return {
        "location": cam_obj.location.copy(), "rot_mode": cam_obj.rotation_mode,
        "euler": cam_obj.rotation_euler.copy(), "quat": cam_obj.rotation_quaternion.copy(),
        "aa": tuple(cam_obj.rotation_axis_angle), "ortho_scale": float(cd.ortho_scale),
        "clip_end": float(cd.clip_end), "use_dof": bool(cd.dof.use_dof),
        "focus_object": cd.dof.focus_object, "focus_distance": float(cd.dof.focus_distance),
        "aperture_fstop": float(cd.dof.aperture_fstop), "show_bg": bool(cd.show_background_images),
        "bg_state": _bg_entries_snapshot(cd),
    }


def _restore_cam_snapshot(cam_obj, snap, bg_plan):
    cd = cam_obj.data
    cam_obj.rotation_mode = snap["rot_mode"]
    cam_obj.rotation_euler, cam_obj.rotation_quaternion, cam_obj.rotation_axis_angle = snap["euler"], snap["quat"], snap["aa"]
    cam_obj.location = snap["location"]
    cd.ortho_scale, cd.clip_end = snap["ortho_scale"], snap["clip_end"]
    cd.dof.use_dof, cd.dof.focus_object = snap["use_dof"], snap["focus_object"]
    cd.dof.focus_distance, cd.dof.aperture_fstop = snap["focus_distance"], snap["aperture_fstop"]
    _restore_bg_entries(cd, snap["bg_state"])
    cd.show_background_images = snap["show_bg"]
    if bg_plan is not None and bg_plan["created"]:
        _remove_image_quietly(bg_plan["image"])
    bpy.context.view_layer.update()


def _aim_camera(sc, params):
    tgt = mathutils.Vector(_vec3_param(params.get("target"), "target"))
    cam_obj = _camera_or_default(sc, params)
    bpy.context.view_layer.update()
    if (tgt - cam_obj.matrix_world.translation).length < 1e-6:
        raise BridgeError("INVALID_PARAMS", "Camera location equals aim target")
    _aim_world(cam_obj, tgt, "-Z")
    bpy.context.view_layer.update()
    warnings = []
    if any(c.type == "TRACK_TO" for c in cam_obj.constraints):
        warnings.append("Camera has TRACK_TO constraint that may override manual rotation")
    if cam_obj.animation_data and cam_obj.animation_data.action:
        warnings.append("Camera has existing animation action")
    return {"camera": cam_obj.name, "rotation_deg": get_rotation_deg(cam_obj), "warnings": warnings}


def _frame_shot(sc, params):
    cam_obj = _camera_or_default(sc, params)
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    target_names = list(params.get("target_objects", []))
    if "target_object" in params:
        target_names.append(params["target_object"])
    corners = []
    for tn in target_names:
        tobj = _get_object(tn)
        wb = _inspect_world_bounds(tobj, depsgraph)
        if wb:
            mn, mx = wb["min"], wb["max"]
            corners.extend(mathutils.Vector((x, y, z)) for x in (mn[0], mx[0]) for y in (mn[1], mx[1]) for z in (mn[2], mx[2]))
        else:
            corners.append(tobj.matrix_world.translation.copy())
    if not corners:
        raise BridgeError("INVALID_PARAMS", "frame_shot requires target_object or target_objects")
    focus_obj = _get_object(params["focus_object"]) if "use_dof" in params and params.get("focus_object") else None
    bg_plan = None
    if "background_image" in params:
        bg_cfg = params["background_image"]
        if not isinstance(bg_cfg, dict):
            raise BridgeError("INVALID_PARAMS", "background_image must be an object")
        bg_plan = _prepare_background_image(bg_cfg)
    min_v = mathutils.Vector((min(c.x for c in corners), min(c.y for c in corners), min(c.z for c in corners)))
    max_v = mathutils.Vector((max(c.x for c in corners), max(c.y for c in corners), max(c.z for c in corners)))
    shot_size = params.get("shot_size", "full")
    if not isinstance(shot_size, str) or shot_size not in ("full", "medium", "close_up"):
        raise BridgeError("INVALID_PARAMS", "'shot_size' must be one of full|medium|close_up")
    padding = float(params.get("padding", 1.25))
    if shot_size == "medium":
        min_v.z = max_v.z - (max_v.z - min_v.z) * 0.58
    elif shot_size == "close_up":
        min_v.z = max_v.z - (max_v.z - min_v.z) * 0.30
    center = (min_v + max_v) * 0.5
    box_corners = [mathutils.Vector((x, y, z)) for x in (min_v.x, max_v.x) for y in (min_v.y, max_v.y) for z in (min_v.z, max_v.z)]
    cam_world = cam_obj.matrix_world.translation.copy()
    view_dir = center - cam_world
    if view_dir.length < 1e-5:
        view_dir = mathutils.Vector((0.0, 1.0, 0.0))
    view_dir.normalize()
    pax = float(getattr(sc.render, "pixel_aspect_x", 1.0)) or 1.0
    pay = float(getattr(sc.render, "pixel_aspect_y", 1.0)) or 1.0
    aspect = (float(sc.render.resolution_x) * pax) / (max(float(sc.render.resolution_y), 1.0) * pay)
    cd = cam_obj.data
    snap = _cam_snapshot(cam_obj)
    tf_snap = _transform_state(cam_obj)
    had_prev_tag = _ORBIT_PREV_PARENT_TAG in cam_obj
    prev_parent_tag = cam_obj.get(_ORBIT_PREV_PARENT_TAG) if had_prev_tag else None
    orbit_parent = cam_obj.parent if (
        cam_obj.parent is not None and cam_obj.parent.type == "EMPTY"
        and cam_obj.parent.get(_ORBIT_HELPER_TAG) == cam_obj.name
    ) else None
    orbit_cons = [c for c in cam_obj.constraints if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK"]
    orbit_cons_snap = [{
        "name": c.name, "target": c.target, "track_axis": c.track_axis, "up_axis": c.up_axis,
        "owner_space": c.owner_space, "target_space": c.target_space,
        "influence": c.influence, "mute": c.mute,
    } for c in orbit_cons]
    try:
        warnings = []
        _detach_orbit_parent(cam_obj, warnings)
        for c in orbit_cons:
            cam_obj.constraints.remove(c)
        bpy.context.view_layer.update()
        _aim_world_dir(cam_obj, view_dir, "-Z")
        bpy.context.view_layer.update()
        axes = mathutils.Matrix((
            cam_obj.matrix_world.to_3x3().col[0].normalized(),
            cam_obj.matrix_world.to_3x3().col[1].normalized(),
            cam_obj.matrix_world.to_3x3().col[2].normalized(),
        )).transposed()
        inv_axes = axes.inverted_safe()
        rel = [inv_axes @ (c - center) for c in box_corners]
        half_w, half_h = max(abs(q.x) for q in rel), max(abs(q.y) for q in rel)
        front_d = max(abs(q.z) for q in rel)
        if cd.type == "ORTHO":
            dist = max((center - cam_world).length, front_d + 2.0)
            sensor_fit = cd.sensor_fit
            if sensor_fit == "VERTICAL" or (sensor_fit == "AUTO" and aspect < 1.0):
                cd.ortho_scale = max(half_h * 2.0 * padding, half_w * 2.0 * padding / aspect, 0.2)
            else:
                cd.ortho_scale = max(half_w * 2.0 * padding, half_h * 2.0 * padding * aspect, 0.2)
        else:
            frame = cd.view_frame(scene=sc)
            tan_hx = max(abs(float(c.x) / float(c.z)) if abs(float(c.z)) > 1e-9 else 0.0 for c in frame)
            tan_hy = max(abs(float(c.y) / float(c.z)) if abs(float(c.z)) > 1e-9 else 0.0 for c in frame)
            dx = (half_w * padding) / max(tan_hx, 1e-4)
            dy = (half_h * padding) / max(tan_hy, 1e-4)
            dist = max(dx, dy, 0.2) + front_d
        _set_world_location(cam_obj, center - view_dir * dist)
        cd.clip_end = max(cd.clip_end, dist + front_d + 100.0)
        if "use_dof" in params:
            cd.dof.use_dof = _opt_bool(params, "use_dof", False)
            if focus_obj is not None:
                cd.dof.focus_object = focus_obj
            else:
                cd.dof.focus_object = None
                if "focus_distance" in params:
                    cd.dof.focus_distance = float(params["focus_distance"])
                else:
                    cd.dof.focus_distance = float(dist)
            if "aperture_fstop" in params:
                cd.dof.aperture_fstop = float(params["aperture_fstop"])
        bpy.context.view_layer.update()
        cam_pos = cam_obj.matrix_world.translation.copy()
        hit, _loc, _norm, _idx, hit_obj, _mat = sc.ray_cast(depsgraph, cam_pos, view_dir, distance=max(dist - 0.1, 0.1))
        if hit and hit_obj and hit_obj.name not in set(target_names):
            warnings.append(f"Obstacle '{hit_obj.name}' detected between camera and target")
        bg_info = _apply_background_plan(cam_obj, bg_plan) if bg_plan is not None else None
    except BaseException:
        _restore_cam_snapshot(cam_obj, snap, bg_plan)
        _restore_transform_state(cam_obj, tf_snap)
        if had_prev_tag:
            cam_obj[_ORBIT_PREV_PARENT_TAG] = prev_parent_tag
        elif _ORBIT_PREV_PARENT_TAG in cam_obj:
            del cam_obj[_ORBIT_PREV_PARENT_TAG]
        for entry in orbit_cons_snap:
            con = next((c for c in cam_obj.constraints if c.name == entry["name"]), None)
            if con is None:
                con = cam_obj.constraints.new("TRACK_TO")
                con.name = entry["name"]
            con.target = entry["target"]
            con.track_axis = entry["track_axis"]
            con.up_axis = entry["up_axis"]
            con.owner_space = entry["owner_space"]
            con.target_space = entry["target_space"]
            con.influence = entry["influence"]
            con.mute = entry["mute"]
        bpy.context.view_layer.update()
        raise
    _cleanup_orbit_helpers(cam_obj, [orbit_parent, *[e["target"] for e in orbit_cons_snap]])
    return {
        "camera": cam_obj.name, "location": [float(v) for v in cam_pos], "distance": float(dist),
        "ortho_scale": float(cd.ortho_scale), "background_image": bg_info, "warnings": warnings,
    }


def _cut_manage(sc, params):
    for bad_k in ("start_frame", "end_frame", "frame_start", "frame_end"):
        if bad_k in params:
            raise BridgeError("INVALID_PARAMS", f"cut_manage uses 'frame', not '{bad_k}'")
    op = str(params.get("op", "read")).lower()
    cuts, markers = _load_mcp_cuts(sc), sc.timeline_markers
    if op == "read":
        missing_markers = [c["name"] for c in cuts if markers.get(c["name"]) is None]
        missing_cameras, clean_cuts = [], []
        for c in cuts:
            rec = dict(c)
            cn = rec.get("camera")
            if cn:
                cobj = bpy.data.objects.get(cn)
                if cobj is None or cobj.type != "CAMERA":
                    missing_cameras.append({"name": rec.get("name"), "frame": rec.get("frame"), "camera": cn})
                    rec["camera"] = None
            clean_cuts.append(rec)
        return {"cuts": clean_cuts, "missing_markers": missing_markers, "missing_cameras": missing_cameras}
    if op not in ("create", "update", "delete"):
        raise BridgeError("INVALID_PARAMS", f"Unknown cut_manage op '{op}'")
    if params.get("cut_name") is None or params.get("cut_name") == "":
        raise BridgeError("INVALID_PARAMS", "cut_manage requires cut_name")
    cut_name = _validate_cut_name(params["cut_name"])
    if op == "create":
        frame = _cut_frame(params["frame"]) if "frame" in params else sc.frame_current
        cam_name = params.get("camera_name")
        cam_obj = _resolve_cut_camera(cam_name) if cam_name else sc.camera
        if cam_obj and cam_obj.type != "CAMERA":
            raise BridgeError("INVALID_PARAMS", f"'{cam_obj.name}' is not a CAMERA")
        existing = markers.get(cut_name)
        m = markers.new(cut_name, frame=frame) if existing is None else existing
        if existing is not None:
            m.frame = frame
        if cam_obj:
            m.camera = cam_obj
        cuts = [c for c in cuts if c["name"] != cut_name]
        cuts.append({"name": cut_name, "frame": frame, "camera": cam_obj.name if cam_obj else None, "note": str(params.get("note", ""))})
        _save_mcp_cuts(sc, cuts)
        return {"created": cut_name, "frame": frame, "camera": cam_obj.name if cam_obj else None, "cuts": cuts}
    if op == "update":
        rec, marker = _find_cut(cuts, markers, cut_name)
        if marker is None and rec is None:
            raise BridgeError("NOT_FOUND", f"Cut '{cut_name}' not found")
        new_frame = _cut_frame(params["frame"]) if "frame" in params else None
        new_cam = _resolve_cut_camera(params["camera_name"]) if "camera_name" in params else None
        new_name = _validate_cut_name(params["new_name"], "new_name") if "new_name" in params else None
        if new_name is not None and new_name != cut_name:
            clash_rec = any(c is not rec and c.get("name") == new_name for c in cuts)
            clash_marker = markers.get(new_name) is not None and markers.get(new_name) != marker
            if clash_rec or clash_marker:
                raise BridgeError("ALREADY_EXISTS", f"Cut '{new_name}' already exists")
        if rec is None:
            rec = {"name": marker.name, "frame": int(marker.frame), "camera": marker.camera.name if marker.camera else None, "note": ""}
            cuts.append(rec)
        if new_frame is not None:
            rec["frame"] = new_frame
        if new_cam is not None:
            rec["camera"] = new_cam.name
        if "note" in params:
            rec["note"] = str(params["note"])
        if new_name is not None:
            rec["name"] = new_name
        marker_recreated = False
        if marker is None:
            marker = markers.new(rec["name"], frame=int(rec["frame"]))
            marker_recreated = True
            cobj = bpy.data.objects.get(rec["camera"]) if rec.get("camera") else None
            if cobj is not None and cobj.type == "CAMERA":
                marker.camera = cobj
        else:
            marker.frame = int(rec["frame"])
            if new_cam is not None:
                marker.camera = new_cam
            if new_name is not None:
                marker.name = new_name
        _save_mcp_cuts(sc, cuts)
        out = {"updated": rec["name"], "cut": rec, "cuts": cuts}
        if marker_recreated:
            out["marker_recreated"] = True
        return out
    rec, marker = _find_cut(cuts, markers, cut_name)
    if marker is None and rec is None:
        raise BridgeError("NOT_FOUND", f"Cut '{cut_name}' not found")
    if marker is not None:
        markers.remove(marker)
    cuts = [c for c in cuts if c.get("name") != cut_name]
    _save_mcp_cuts(sc, cuts)
    return {"deleted": cut_name, "cuts": cuts}


def _cleanup_orbit_helpers(cam_obj, referenced=()) -> None:
    ref_ids = {o.as_pointer() for o in referenced if o is not None}
    helpers = [
        o for o in bpy.data.objects
        if o.type == "EMPTY" and (o.get(_ORBIT_HELPER_TAG) == cam_obj.name or o.as_pointer() in ref_ids)
    ]
    for helper in helpers:
        if helper.children:
            continue
        in_use = any(
            getattr(c, "target", None) == helper
            for o in bpy.data.objects
            for c in o.constraints
        )
        if not in_use:
            bpy.data.objects.remove(helper, do_unlink=True)


def _active_orbit_pivot(cam_obj):
    par = cam_obj.parent
    if par is not None and par.type == "EMPTY" and par.get(_ORBIT_HELPER_TAG) == cam_obj.name:
        return par
    return None


def _orbit_pivot_frame_range(pivot):
    ad = pivot.animation_data
    if ad is None or ad.action_slot is None:
        return None
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
    if cb is None:
        return None
    frames = [
        kp.co.x
        for fc in cb.fcurves
        if fc.data_path == "rotation_euler"
        for kp in fc.keyframe_points
    ]
    if not frames:
        return None
    start, end = int(round(min(frames))), int(round(max(frames)))
    return (start, end) if end > start else None


def _finalize_orbit_with_bake(cam_obj, sc, warnings: list, f_start: int, f_end: int) -> bool:
    pivot = _active_orbit_pivot(cam_obj)
    if pivot is None:
        return False
    orb_range = _orbit_pivot_frame_range(pivot)
    frames_to_bake = []
    if orb_range is not None:
        orb_start, orb_end = orb_range
        span = orb_end - orb_start + 1
        step = max(1, math.ceil(span / 600)) if span > 600 else 1
        frames_to_bake = [
            f for f in range(orb_start, orb_end + 1, step)
            if not (f_start <= f <= f_end)
        ]
        if step > 1 and not (f_start <= orb_end <= f_end) and orb_end not in frames_to_bake:
            frames_to_bake.append(orb_end)
    bpy.context.view_layer.update()
    start_pos = cam_obj.matrix_world.translation.copy()
    start_rot = _world_rotation_basis(cam_obj)
    samples = {}
    if frames_to_bake:
        orig_frame, orig_subframe = sc.frame_current, sc.frame_subframe
        try:
            for f in frames_to_bake:
                sc.frame_set(f)
                bpy.context.view_layer.update()
                samples[f] = (cam_obj.matrix_world.translation.copy(), _world_rotation_basis(cam_obj))
        finally:
            sc.frame_set(orig_frame, subframe=orig_subframe)
            bpy.context.view_layer.update()
    orbit_refs = [pivot]
    for c in [c for c in cam_obj.constraints if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK"]:
        if c.target is not None:
            orbit_refs.append(c.target)
    _detach_orbit_parent(cam_obj, warnings)
    for c in [c for c in cam_obj.constraints if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK"]:
        cam_obj.constraints.remove(c)
    _cleanup_orbit_helpers(cam_obj, orbit_refs)
    bpy.context.view_layer.update()
    if samples:
        rot_dp = _rotation_path(cam_obj)
        for f in frames_to_bake:
            pos, rot = samples[f]
            sc.frame_set(f)
            bpy.context.view_layer.update()
            _set_world_location(cam_obj, pos)
            _set_local_rotation_matrix(cam_obj, _local_rotation_for_world_basis(cam_obj, rot, "Z"))
            cam_obj.keyframe_insert(data_path="location", frame=f)
            cam_obj.keyframe_insert(data_path=rot_dp, frame=f)
        if cam_obj.rotation_mode == "QUATERNION" and cam_obj.animation_data and cam_obj.animation_data.action_slot is not None:
            cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam_obj.animation_data)
            if cb is not None:
                _align_quaternion_action_signs(cb)
    sc.frame_set(f_start)
    bpy.context.view_layer.update()
    _set_world_location(cam_obj, start_pos)
    _set_local_rotation_matrix(cam_obj, _local_rotation_for_world_basis(cam_obj, start_rot, "Z"))
    bpy.context.view_layer.update()
    return True


def _animate_camera(sc, params):
    cam_obj = _camera_or_default(sc, params)
    motion = str(params.get("motion", "dolly")).lower()
    if motion not in ("dolly", "truck", "crane", "pan", "orbit"):
        raise BridgeError("INVALID_PARAMS", f"Unknown animate_camera motion '{motion}'")

    def _bounded_frame(raw, key):
        if isinstance(raw, bool) or not isinstance(raw, int) or not _FRAME_MIN <= raw <= _FRAME_MAX:
            raise BridgeError("INVALID_PARAMS", f"'{key}' must be an integer in {_FRAME_MIN}..{_FRAME_MAX}")
        return raw

    f_start = _bounded_frame(
        params["start_frame"] if "start_frame" in params else params.get("frame_start", sc.frame_start),
        "start_frame",
    )
    f_end = _bounded_frame(
        params["end_frame"] if "end_frame" in params else params.get("frame_end", max(f_start + 24, f_start + 1)),
        "end_frame",
    )
    if f_end <= f_start:
        raise BridgeError("INVALID_PARAMS", "end_frame must be greater than start_frame")
    easing = params.get("easing", "EASE_IN_OUT")
    if not isinstance(easing, str) or easing not in ("LINEAR", "EASE_IN_OUT"):
        raise BridgeError("INVALID_PARAMS", "'easing' must be one of LINEAR|EASE_IN_OUT")
    handheld = float(params.get("handheld_strength", 0.0))
    warnings = []
    orig_frame = sc.frame_current
    orig_subframe = sc.frame_subframe
    orig_camera = sc.camera
    try:
        bpy.context.view_layer.update()
        sc.frame_set(f_start)
        bpy.context.view_layer.update()
        if motion == "orbit":
            tgt_v = mathutils.Vector(_vec3_param(params.get("target", [0.0, 0.0, 0.0]), "target"))
            angle_deg = float(params.get("angle_deg", 45.0))
            pivot_name, tgt_name = f"{_ORBIT_PIVOT_PREFIX}{cam_obj.name}", f"_mcp_orbit_target_{cam_obj.name}"
            if not _finalize_orbit_with_bake(cam_obj, sc, warnings, f_start, f_end):
                _detach_orbit_parent(cam_obj, warnings)
            bpy.context.view_layer.update()
            pivot = next((
                o for o in bpy.data.objects
                if o.name == pivot_name and o.type == "EMPTY" and o.get(_ORBIT_HELPER_TAG) == cam_obj.name
            ), None)
            if pivot is None:
                pivot = bpy.data.objects.new(pivot_name, None)
                sc.collection.objects.link(pivot)
                pivot[_ORBIT_HELPER_TAG] = cam_obj.name
            pivot.location, pivot.rotation_mode, pivot.rotation_euler = tgt_v, "XYZ", (0.0, 0.0, 0.0)
            bpy.context.view_layer.update()
            _attach_orbit_pivot(cam_obj, pivot, warnings)
            tgt_empty = next((
                o for o in bpy.data.objects
                if o.name == tgt_name and o.type == "EMPTY" and o.get(_ORBIT_HELPER_TAG) == cam_obj.name
            ), None)
            if tgt_empty is None:
                tgt_empty = bpy.data.objects.new(tgt_name, None)
                sc.collection.objects.link(tgt_empty)
                tgt_empty[_ORBIT_HELPER_TAG] = cam_obj.name
            tgt_empty.location = tgt_v
            tt = next((c for c in cam_obj.constraints if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK"), None)
            if tt is None:
                tt = cam_obj.constraints.new("TRACK_TO")
                tt.name = "MCP_ORBIT_TRACK"
            tt.target, tt.track_axis, tt.up_axis = tgt_empty, "TRACK_NEGATIVE_Z", "UP_Y"
            pivot.keyframe_insert(data_path="rotation_euler", frame=f_start)
            pivot.rotation_euler.z += math.radians(angle_deg)
            pivot.keyframe_insert(data_path="rotation_euler", frame=f_end)
            _apply_easing_and_handheld(pivot, f_start, f_end, easing, 0.0, {"rotation_euler"})
            cam_obj.keyframe_insert(data_path="location", frame=f_start)
            cam_obj.keyframe_insert(data_path="location", frame=f_end)
            _apply_easing_and_handheld(cam_obj, f_start, f_end, easing, handheld, {"location"})
            bpy.context.view_layer.update()
            return {
                "camera": cam_obj.name, "motion": "orbit", "pivot": pivot.name, "start_frame": f_start,
                "end_frame": f_end, "angle_deg": angle_deg, "handheld_strength": handheld, "warnings": warnings,
            }
        if not _finalize_orbit_with_bake(cam_obj, sc, warnings, f_start, f_end):
            orbit_refs = []
            if _active_orbit_pivot(cam_obj) is not None:
                orbit_refs.append(cam_obj.parent)
            _detach_orbit_parent(cam_obj, warnings)
            for c in [c for c in cam_obj.constraints if c.type == "TRACK_TO" and c.name == "MCP_ORBIT_TRACK"]:
                if c.target is not None:
                    orbit_refs.append(c.target)
                cam_obj.constraints.remove(c)
            _cleanup_orbit_helpers(cam_obj, orbit_refs)
        bpy.context.view_layer.update()
        amount, angle_deg = float(params.get("amount", 1.0)), float(params.get("angle_deg", 15.0))
        m3 = cam_obj.matrix_world.to_3x3()
        rot_dp = _rotation_path(cam_obj)
        cam_obj.keyframe_insert(data_path="location", frame=f_start)
        cam_obj.keyframe_insert(data_path=rot_dp, frame=f_start)
        if motion == "dolly":
            _translate_world(cam_obj, (m3 @ mathutils.Vector((0.0, 0.0, -1.0))).normalized() * amount)
        elif motion == "truck":
            _translate_world(cam_obj, (m3 @ mathutils.Vector((1.0, 0.0, 0.0))).normalized() * amount)
        elif motion == "crane":
            _translate_world(cam_obj, mathutils.Vector((0.0, 0.0, amount)))
        elif motion == "pan":
            R_new = mathutils.Matrix.Rotation(math.radians(angle_deg), 3, "Z") @ _world_rotation_basis(cam_obj)
            _set_local_rotation_matrix(cam_obj, _local_rotation_for_world_basis(cam_obj, R_new, "Z"))
            bpy.context.view_layer.update()
        cam_obj.keyframe_insert(data_path="location", frame=f_end)
        cam_obj.keyframe_insert(data_path=rot_dp, frame=f_end)
        _apply_easing_and_handheld(cam_obj, f_start, f_end, easing, handheld, {"location", rot_dp})
        if cam_obj.rotation_mode == "QUATERNION" and cam_obj.animation_data and cam_obj.animation_data.action_slot is not None:
            cb_rot = anim_utils.animdata_get_channelbag_for_assigned_slot(cam_obj.animation_data)
            if cb_rot is not None:
                _align_quaternion_action_signs(cb_rot)
        bpy.context.view_layer.update()
        return {
            "camera": cam_obj.name, "motion": motion, "start_frame": f_start, "end_frame": f_end,
            "handheld_strength": handheld, "warnings": warnings,
        }
    finally:
        sc.frame_set(orig_frame, subframe=orig_subframe)
        sc.camera = orig_camera
        bpy.context.view_layer.update()


def handle_camera_timeline(_bridge, params: dict):
    action = params.get("action")
    sc = bpy.context.scene
    if action == "set_timeline":
        fps = _opt_int(params, "fps", 24, lo=1, hi=240) if "fps" in params else None
        frame_start = (
            _opt_int(params, "frame_start", sc.frame_start, lo=0, hi=1_048_574)
            if "frame_start" in params
            else None
        )
        frame_end = (
            _opt_int(params, "frame_end", sc.frame_end, lo=0, hi=1_048_574)
            if "frame_end" in params
            else None
        )
        frame_current = (
            _opt_int(params, "frame_current", sc.frame_current, lo=-1_048_574, hi=1_048_574)
            if "frame_current" in params
            else None
        )
        if frame_start is not None:
            sc.frame_start = frame_start
        if frame_end is not None:
            sc.frame_end = frame_end
        if fps is not None:
            sc.render.fps = fps
        if frame_current is not None:
            sc.frame_set(frame_current)
        return {"frame_start": sc.frame_start, "frame_end": sc.frame_end, "frame_current": sc.frame_current, "fps": sc.render.fps}
    if action == "aim_camera":
        return _aim_camera(sc, params)
    if action == "frame_shot":
        return _frame_shot(sc, params)
    if action == "background_image":
        cam_obj = _camera_or_default(sc, params)
        return {"camera": cam_obj.name, "background_image": _apply_camera_background_image(cam_obj, params)}
    if action == "cut_manage":
        return _cut_manage(sc, params)
    if action == "animate_camera":
        return _animate_camera(sc, params)
    if action == "set_keyframe":
        object_name = _require_str(params, "object_name")
        data_path = _require_str(params, "data_path")
        if "frame" not in params:
            raise BridgeError("INVALID_PARAMS", "'frame' is required")
        frame = _opt_int(params, "frame", 0, lo=_FRAME_MIN, hi=_FRAME_MAX)
        obj = _get_object(object_name)
        real_dp_obj, real_dp = _resolve_key_target_and_path(obj, data_path)
        interp = _normalize_key_interpolation(params.get("interpolation", "BEZIER"))
        try:
            real_dp_obj.path_resolve(real_dp)
        except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
            raise BridgeError("INVALID_PARAMS", f"Invalid data_path '{data_path}': {exc}") from exc
        old_owner = old_value = leaf = val = None
        if "value" in params:
            parent_path, leaf = _split_data_path_leaf(real_dp)
            try:
                old_owner = real_dp_obj.path_resolve(parent_path) if parent_path else real_dp_obj
            except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                raise BridgeError("INVALID_PARAMS", f"Invalid data_path '{data_path}': {exc}") from exc
            if not hasattr(old_owner, leaf):
                raise BridgeError("INVALID_PARAMS", f"Invalid data_path '{data_path}'")
            try:
                old_value = _snapshot_rna_value(getattr(old_owner, leaf))
            except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
                raise BridgeError("INVALID_PARAMS", f"Invalid data_path '{data_path}': {exc}") from exc
            val = params["value"]
            if isinstance(val, list):
                val = tuple(val)
            try:
                setattr(old_owner, leaf, val)
            except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
                try:
                    setattr(old_owner, leaf, old_value)
                except Exception:
                    pass
                raise BridgeError("INVALID_PARAMS", f"Invalid value for '{data_path}': {exc}") from exc
        try:
            ok = real_dp_obj.keyframe_insert(data_path=real_dp, frame=frame)
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            if old_owner is not None and leaf is not None:
                try:
                    setattr(old_owner, leaf, old_value)
                except Exception:
                    pass
            raise BridgeError("INVALID_PARAMS", f"Cannot keyframe '{data_path}': {exc}") from exc
        if real_dp_obj.animation_data and real_dp_obj.animation_data.action_slot is not None:
            cb = anim_utils.animdata_get_channelbag_for_assigned_slot(real_dp_obj.animation_data)
            if cb is not None:
                for fc in cb.fcurves:
                    if fc.data_path == real_dp:
                        for kp in fc.keyframe_points:
                            if abs(kp.co.x - frame) < 0.01:
                                kp.interpolation = interp
                _align_quaternion_action_signs(cb)
                if real_dp_obj.animation_data.action:
                    try:
                        anim_utils.action_make_compatible(real_dp_obj.animation_data.action)
                    except Exception:
                        pass
        bpy.context.view_layer.update()
        if old_owner is not None and leaf is not None and frame != sc.frame_current:
            setattr(old_owner, leaf, val)
        return {"inserted": bool(ok), "target": real_dp_obj.name, "data_path": real_dp, "frame": frame}
    if action == "delete_keyframe":
        object_name = _require_str(params, "object_name")
        data_path = _require_str(params, "data_path")
        if "frame" not in params:
            raise BridgeError("INVALID_PARAMS", "'frame' is required")
        frame = _opt_int(params, "frame", 0, lo=_FRAME_MIN, hi=_FRAME_MAX)
        obj = _get_object(object_name)
        real_dp_obj, real_dp = _resolve_key_target_and_path(obj, data_path)
        try:
            real_dp_obj.path_resolve(real_dp)
        except (AttributeError, ValueError, TypeError, RuntimeError) as exc:
            raise BridgeError("INVALID_PARAMS", f"Invalid data_path '{data_path}': {exc}") from exc
        try:
            deleted = bool(real_dp_obj.keyframe_delete(data_path=real_dp, frame=frame))
        except (AttributeError, TypeError, ValueError, RuntimeError) as exc:
            raise BridgeError("INVALID_PARAMS", f"Cannot delete keyframe '{data_path}': {exc}") from exc
        bpy.context.view_layer.update()
        return {"deleted": deleted, "target": real_dp_obj.name, "data_path": real_dp, "frame": frame}
    if action == "list_keyframes":
        obj = _get_object(_require_str(params, "object_name"))
        id_datas, seen_ptrs = [], set()

        def _add_id(id_data):
            if id_data is None:
                return
            ptr = id_data.as_pointer()
            if ptr not in seen_ptrs:
                seen_ptrs.add(ptr)
                id_datas.append(id_data)

        _add_id(obj)
        if obj.type in ("CAMERA", "LIGHT") and obj.data is not None:
            _add_id(obj.data)
        for mat in _attached_materials(obj):
            _add_id(mat)
            _add_id(mat.node_tree)
        out_kfs = []
        for id_data in id_datas:
            ad = id_data.animation_data
            if not ad or ad.action_slot is None:
                continue
            cb = anim_utils.animdata_get_channelbag_for_assigned_slot(ad)
            if cb is None:
                continue
            for fc in cb.fcurves:
                for kp in fc.keyframe_points:
                    out_kfs.append({
                        "target": id_data.name, "data_path": fc.data_path, "array_index": fc.array_index,
                        "frame": float(kp.co.x), "value": float(kp.co.y), "interpolation": kp.interpolation,
                    })
        return {"object": obj.name, "keyframes": out_kfs}
    raise BridgeError("INVALID_PARAMS", f"Invalid camera_timeline action '{action}'")
