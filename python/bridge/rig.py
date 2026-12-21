import math

import bmesh
import bpy
from bpy_extras import object_utils
import mathutils

from .errors import BridgeError
from .security import sanitize_name, validate_safe_blend_path
from .common import (
    _KeyInsertLog, _NAME_RE, _OPENPOSE_FORMATS, _align_quaternion_action_signs, _auto_key_or_warn,
    _effective_resolution, _finite_number, _finite_vec, _get_object, _link_object_collection,
    _normalize_key_interpolation, _opt_bool, _opt_int, _remove_if_orphan_safe, _reparent_keep_world,
    _require_bones, _require_str_list, _rotation_as_quaternion, _rotation_path, _vec3_param, get_rotation_deg,
    mode_guard, set_rotation_deg,
)

_FRAME_MIN = -1_048_574
_FRAME_MAX = 1_048_574


class _PoseSnapshot:
    def __init__(self, arm_obj, bone_names):
        self.arm_obj = arm_obj
        self.items = [
            (n, pb.rotation_mode, pb.rotation_quaternion.copy(), pb.rotation_euler.copy(), tuple(pb.rotation_axis_angle), pb.location.copy(), pb.scale.copy())
            for n in dict.fromkeys(bone_names) for pb in (arm_obj.pose.bones[n],)
        ]

    def restore(self):
        for n, mode, quat, eul, aa, loc, scale in self.items:
            pb = self.arm_obj.pose.bones.get(n)
            if pb is not None:
                pb.rotation_mode = mode
                pb.rotation_quaternion, pb.rotation_euler, pb.rotation_axis_angle = quat, eul, aa
                pb.location, pb.scale = loc, scale
        bpy.context.view_layer.update()


_HUMANOID_PRESETS = {
    "realistic": {"height": 1.72, "shoulder_half": 0.19, "hip_half": 0.10, "limb_scale": 1.0},
    "stylized": {"height": 1.65, "shoulder_half": 0.21, "hip_half": 0.095, "limb_scale": 0.96},
    "child": {"height": 1.18, "shoulder_half": 0.14, "hip_half": 0.08, "limb_scale": 0.68},
}

_POSE_PRESETS = {
    "standing": {"upper_arm.L": [4.0, 0.0, -5.0], "upper_arm.R": [4.0, 0.0, 5.0]},
    "a_pose": {"upper_arm.L": [0.0, 0.0, -45.0], "upper_arm.R": [0.0, 0.0, 45.0]},
    "t_pose": {"upper_arm.L": [0.0, 0.0, -90.0], "upper_arm.R": [0.0, 0.0, 90.0]},
    "sitting": {"thigh.L": [-85.0, 0.0, 0.0], "thigh.R": [-85.0, 0.0, 0.0], "shin.L": [85.0, 0.0, 0.0], "shin.R": [85.0, 0.0, 0.0]},
    "walking_contact": {
        "thigh.L": [-22.0, 0.0, 0.0], "shin.L": [12.0, 0.0, 0.0], "thigh.R": [20.0, 0.0, 0.0],
        "shin.R": [18.0, 0.0, 0.0], "upper_arm.L": [16.0, 0.0, 0.0], "upper_arm.R": [-18.0, 0.0, 0.0],
    },
}


def _add_bone_box_to_bmesh(bm, vgroup_verts, vgroup_name: str, p0: mathutils.Vector, p1: mathutils.Vector, radius: float):
    delta = p1 - p0
    length = delta.length
    if length < 1e-5:
        return
    center = (p0 + p1) * 0.5
    quat = mathutils.Vector((0.0, 0.0, 1.0)).rotation_difference(delta.normalized())
    mat = mathutils.Matrix.Translation(center) @ quat.to_matrix().to_4x4() @ mathutils.Matrix.Diagonal((radius * 2.0, radius * 2.0, length, 1.0))
    vgroup_verts.setdefault(vgroup_name, []).extend(bmesh.ops.create_cube(bm, size=1.0, matrix=mat)["verts"])


def _apply_humanoid_pose_preset(rig_obj, pose_preset: str):
    pb = rig_obj.pose.bones
    for b in pb:
        set_rotation_deg(b, [0.0, 0.0, 0.0])
    for name, rot in _POSE_PRESETS.get(pose_preset, {}).items():
        set_rotation_deg(pb[name], rot)
    bpy.context.view_layer.update()


def _humanoid_bones(s, sh, hh):
    bones = [
        ("root", (0, 0, 0.0), (0, 0, 0.12 * s), None, False, 0.05 * s, False),
        ("hips", (0, 0, 0.92 * s), (0, 0, 1.04 * s), "root", False, 0.11 * s, True),
        ("spine", (0, 0, 1.04 * s), (0, 0, 1.22 * s), "hips", True, 0.10 * s, True),
        ("chest", (0, 0, 1.22 * s), (0, 0, 1.44 * s), "spine", True, 0.12 * s, True),
        ("neck", (0, 0, 1.44 * s), (0, 0, 1.53 * s), "chest", True, 0.045 * s, True),
        ("head", (0, 0, 1.53 * s), (0, 0, 1.72 * s), "neck", True, 0.095 * s, True),
    ]
    for side, sign in (("L", 1), ("R", -1)):
        x = sh * sign
        hx = hh * sign
        bones += [
            (f"shoulder.{side}", (0.03 * s * sign, 0, 1.40 * s), (x, 0, 1.40 * s), "chest", False, 0.045 * s, True),
            (f"upper_arm.{side}", (x, 0, 1.40 * s), (x, 0, 1.11 * s), f"shoulder.{side}", True, 0.045 * s, True),
            (f"forearm.{side}", (x, 0, 1.11 * s), (x, 0, 0.84 * s), f"upper_arm.{side}", True, 0.038 * s, True),
            (f"hand.{side}", (x, 0, 0.84 * s), (x, 0, 0.70 * s), f"forearm.{side}", True, 0.032 * s, True),
            (f"thigh.{side}", (hx, 0, 0.92 * s), (hx, 0, 0.50 * s), "hips", False, 0.06 * s, True),
            (f"shin.{side}", (hx, 0, 0.50 * s), (hx, 0, 0.08 * s), f"thigh.{side}", True, 0.048 * s, True),
            (f"foot.{side}", (hx, 0, 0.08 * s), (hx, -0.16 * s, 0.02 * s), f"shin.{side}", True, 0.045 * s, True),
        ]
    bones += [
        ("nose", (0.0, -0.10 * s, 1.61 * s), (0.0, -0.13 * s, 1.61 * s), "head", False, 0.0, False),
        ("eye.L", (0.035 * s, -0.09 * s, 1.65 * s), (0.035 * s, -0.11 * s, 1.65 * s), "head", False, 0.0, False),
        ("eye.R", (-0.035 * s, -0.09 * s, 1.65 * s), (-0.035 * s, -0.11 * s, 1.65 * s), "head", False, 0.0, False),
        ("ear.L", (0.085 * s, -0.01 * s, 1.63 * s), (0.10 * s, -0.01 * s, 1.63 * s), "head", False, 0.0, False),
        ("ear.R", (-0.085 * s, -0.01 * s, 1.63 * s), (-0.10 * s, -0.01 * s, 1.63 * s), "head", False, 0.0, False),
    ]
    return bones


def _create_humanoid_rig_and_mesh(params: dict):
    base_name = sanitize_name(params.get("name", "Humanoid"))
    preset_name = params.get("proportion_preset", "realistic")
    if not isinstance(preset_name, str) or preset_name not in _HUMANOID_PRESETS:
        raise BridgeError("INVALID_PARAMS", f"Unknown proportion_preset '{preset_name}'")
    pose_preset = params.get("pose_preset", "standing")
    if not isinstance(pose_preset, str) or pose_preset not in _POSE_PRESETS:
        raise BridgeError("INVALID_PARAMS", f"Unknown pose_preset '{pose_preset}'")
    raw_color = params.get("color", [0.75, 0.78, 0.85, 1.0])
    if (
        not isinstance(raw_color, (list, tuple))
        or len(raw_color) not in (3, 4)
        or any(
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(float(v))
            for v in raw_color
        )
    ):
        raise BridgeError("INVALID_PARAMS", "'color' must be an array of 3 or 4 finite numbers")
    mat_col = [float(v) for v in raw_color]
    if len(mat_col) == 3:
        mat_col.append(1.0)
    location_val = _finite_vec(params.get("location", [0.0, 0.0, 0.0]), 3, "location")
    rotation_val = _finite_vec(params["rotation_deg"], 3, "rotation_deg") if "rotation_deg" in params else None
    cfg = _HUMANOID_PRESETS[preset_name]
    s, sh, hh = cfg["height"] / 1.72, cfg["shoulder_half"], cfg["hip_half"]
    rig_name, mesh_name = f"{base_name}_Rig", f"{base_name}_Mesh"
    if rig_name in bpy.data.objects or mesh_name in bpy.data.objects:
        raise BridgeError("ALREADY_EXISTS", f"Character '{base_name}' already exists")
    col_name = f"Char_{base_name}"
    col = bpy.data.collections.get(col_name) or bpy.data.collections.new(col_name)
    if col.name not in bpy.context.scene.collection.children:
        bpy.context.scene.collection.children.link(col)
    arm_data = bpy.data.armatures.new(f"{rig_name}_Data")
    rig_obj = bpy.data.objects.new(rig_name, arm_data)
    col.objects.link(rig_obj)
    rig_obj.location = tuple(location_val)
    if rotation_val is not None:
        set_rotation_deg(rig_obj, rotation_val)
    bone_defs = _humanoid_bones(s, sh, hh)
    with mode_guard():
        bpy.context.view_layer.objects.active = rig_obj
        rig_obj.select_set(True)
        bpy.ops.object.mode_set(mode="EDIT")
        created = {}
        for bname, h_co, t_co, pname, conn, _rad, use_deform in bone_defs:
            eb = arm_data.edit_bones.new(bname)
            eb.head, eb.tail, eb.roll, eb.use_deform = mathutils.Vector(h_co), mathutils.Vector(t_co), 0.0, use_deform
            if pname and pname in created:
                eb.parent, eb.use_connect = created[pname], conn
            created[bname] = eb
        bpy.ops.object.mode_set(mode="OBJECT")
    core_col, face_col = arm_data.collections.new("Deform"), arm_data.collections.new("FaceMarkers")
    face_names = {"nose", "eye.L", "eye.R", "ear.L", "ear.R"}
    for bname, *_rest in bone_defs:
        (face_col if bname in face_names else core_col).assign(arm_data.bones[bname])
    for pb in rig_obj.pose.bones:
        pb.rotation_mode = "QUATERNION"

    mesh_data = bpy.data.meshes.new(f"{mesh_name}_Data")
    mesh_obj = bpy.data.objects.new(mesh_name, mesh_data)
    col.objects.link(mesh_obj)
    mesh_obj.parent = rig_obj
    bm, vg_verts = bmesh.new(), {}
    for bname, h_co, t_co, _p, _c, rad, use_deform in bone_defs:
        if use_deform and rad > 0.0:
            _add_bone_box_to_bmesh(bm, vg_verts, bname, mathutils.Vector(h_co), mathutils.Vector(t_co), rad)
    bm.verts.ensure_lookup_table()
    vg_indices = {bn: [v.index for v in vs] for bn, vs in vg_verts.items()}
    bm.to_mesh(mesh_data)
    bm.free()
    for bn, idxs in vg_indices.items():
        vg = mesh_obj.vertex_groups.new(name=bn)
        if idxs:
            vg.add(idxs, 1.0, "REPLACE")
    mesh_obj.modifiers.new(name="Armature", type="ARMATURE").object = rig_obj
    mat = bpy.data.materials.new(f"{base_name}_Mat")
    mat.use_nodes = True
    next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED").inputs["Base Color"].default_value = tuple(float(c) for c in mat_col[:4])
    mesh_obj.data.materials.append(mat)
    _apply_humanoid_pose_preset(rig_obj, pose_preset)
    return {
        "name": base_name, "collection": col.name, "rig": rig_obj.name, "mesh": mesh_obj.name,
        "bones": [b.name for b in arm_data.bones], "pose_preset": pose_preset, "proportion_preset": preset_name,
    }


def _self_collection_mesh_names(arm_obj) -> set[str]:
    names = set()
    for o in bpy.data.objects:
        if o.type != "MESH":
            continue
        parent = o.parent
        while parent is not None and parent != arm_obj:
            parent = parent.parent
        if (
            parent == arm_obj
            or any(m.type == "ARMATURE" and m.object == arm_obj for m in o.modifiers)
            or o.get("mcp_outfit_owner") == arm_obj.name
            or o.get("_mcp_outfit_rig") == arm_obj.name
            or o.get("_mcp_body") == arm_obj.name
        ):
            names.add(o.name)
    return names


def _is_object_render_visible(obj, scene) -> bool:
    if obj is None or obj.hide_render:
        return False
    seen, stack = set(), [scene.collection]
    while stack:
        col = stack.pop()
        ptr = col.as_pointer()
        if ptr in seen:
            continue
        seen.add(ptr)
        if col.hide_render:
            continue
        if obj.name in col.objects:
            return True
        stack.extend(col.children)
    return False


def _ray_occluded_excluding_self(cam_origin: mathutils.Vector, target_pt: mathutils.Vector, self_meshes: set[str], depsgraph, margin: float = 0.10) -> bool:
    delta = target_pt - cam_origin
    total_dist = delta.length
    if total_dist <= margin + 1e-4:
        return False
    direction, cur_origin, traveled, max_travel = delta / total_dist, cam_origin.copy(), 0.0, total_dist - margin
    scene = bpy.context.scene
    for _ in range(64):
        rem = max_travel - traveled
        if rem <= 1e-4:
            return False
        hit, loc, _norm, _idx, hit_obj, _mat = scene.ray_cast(depsgraph, cur_origin, direction, distance=rem)
        if not hit:
            return False
        traveled += (loc - cur_origin).length
        if hit_obj is None or (hit_obj.name not in self_meshes and _is_object_render_visible(hit_obj, scene)):
            return True
        cur_origin = loc + direction * 1e-4
        traveled += 1e-4
    return False


def _skeleton_specs(fmt_u, pb, arm_obj, _pt, foot_l_toe, foot_r_toe):
    if fmt_u == "RAW":
        return [(None, b.name, arm_obj.matrix_world @ b.head) for b in pb]
    common = [
        (0, "nose", _pt("nose") or _pt("head")), (1, "neck", _pt("neck")),
        (2, "r_shoulder", _pt("upper_arm.R")), (3, "r_elbow", _pt("forearm.R")), (4, "r_wrist", _pt("hand.R", tail=False)),
        (5, "l_shoulder", _pt("upper_arm.L")), (6, "l_elbow", _pt("forearm.L")), (7, "l_wrist", _pt("hand.L", tail=False)),
    ]
    if fmt_u == "BODY25":
        return common + [
            (8, "mid_hip", _pt("hips")), (9, "r_hip", _pt("thigh.R")), (10, "r_knee", _pt("shin.R")), (11, "r_ankle", _pt("foot.R")),
            (12, "l_hip", _pt("thigh.L")), (13, "l_knee", _pt("shin.L")), (14, "l_ankle", _pt("foot.L")),
            (15, "r_eye", _pt("eye.R")), (16, "l_eye", _pt("eye.L")), (17, "r_ear", _pt("ear.R")), (18, "l_ear", _pt("ear.L")),
            (19, "l_big_toe", foot_l_toe), (20, "l_small_toe", foot_l_toe), (21, "l_heel", _pt("foot.L")),
            (22, "r_big_toe", foot_r_toe), (23, "r_small_toe", foot_r_toe), (24, "r_heel", _pt("foot.R")),
        ]
    return common + [
        (8, "r_hip", _pt("thigh.R")), (9, "r_knee", _pt("shin.R")), (10, "r_ankle", _pt("foot.R")),
        (11, "l_hip", _pt("thigh.L")), (12, "l_knee", _pt("shin.L")), (13, "l_ankle", _pt("foot.L")),
        (14, "r_eye", _pt("eye.R")), (15, "l_eye", _pt("eye.L")), (16, "r_ear", _pt("ear.R")), (17, "l_ear", _pt("ear.L")),
    ]


def _extract_skeleton_2d(arm_obj, cam_obj, fmt: str, depsgraph, bone_margin: float = 0.10) -> dict:
    sc = bpy.context.scene
    cam_origin = cam_obj.matrix_world.translation.copy()
    clip_start, clip_end = float(cam_obj.data.clip_start), float(cam_obj.data.clip_end)
    self_meshes, pb = _self_collection_mesh_names(arm_obj), arm_obj.pose.bones

    def _pt(bone_name: str, tail: bool = False):
        return arm_obj.matrix_world @ (pb[bone_name].tail if tail else pb[bone_name].head) if bone_name in pb else None

    foot_l_toe = arm_obj.matrix_world @ pb["foot.L"].tail if "foot.L" in pb else None
    foot_r_toe = arm_obj.matrix_world @ pb["foot.R"].tail if "foot.R" in pb else None
    joints, depths = [], []
    in_frame_count, min_u, min_v, max_u, max_v = 0, 1.0, 1.0, 0.0, 0.0
    for j_idx, j_name, w_pt in _skeleton_specs(fmt.upper(), pb, arm_obj, _pt, foot_l_toe, foot_r_toe):
        if w_pt is None:
            continue
        ndc = object_utils.world_to_camera_view(sc, cam_obj, w_pt)
        in_frame = clip_start < ndc.z < clip_end and 0.0 <= ndc.x <= 1.0 and 0.0 <= ndc.y <= 1.0
        u, v = float(ndc.x), float(1.0 - ndc.y)
        occluded = _ray_occluded_excluding_self(cam_origin, w_pt, self_meshes, depsgraph, margin=bone_margin) if in_frame else True
        if in_frame:
            in_frame_count += 1
            depths.append(float(ndc.z))
            min_u, max_u = min(min_u, max(0.0, min(1.0, u))), max(max_u, max(0.0, min(1.0, u)))
            min_v, max_v = min(min_v, max(0.0, min(1.0, v))), max(max_v, max(0.0, min(1.0, v)))
        joints.append({"index": j_idx, "name": j_name, "u": u, "v": v, "depth": float(ndc.z), "occluded": occluded, "in_frame": in_frame})
    total = max(len(joints), 1)
    return {
        "armature": arm_obj.name, "in_frame_ratio": float(in_frame_count) / float(total),
        "avg_depth": float(sum(depths) / len(depths)) if depths else float("inf"),
        "bbox_2d": [min_u, min_v, max_u, max_v] if in_frame_count > 0 else [0.0, 0.0, 0.0, 0.0], "joints": joints,
    }


_ID_KINDS = ("objects", "meshes", "armatures", "materials", "collections", "actions")


def _snapshot_id_pointers() -> dict[str, set[int]]:
    return {kind: {i.as_pointer() for i in getattr(bpy.data, kind)} for kind in _ID_KINDS}


def _new_ids_since(snap) -> list:
    return [i for kind in _ID_KINDS for i in getattr(bpy.data, kind) if i.as_pointer() not in snap.get(kind, set())]


def _zero_weight_vertex_count(obj, group_names: set[str]) -> int:
    idxs = {vg.index for vg in obj.vertex_groups if vg.name in group_names}
    return sum(1 for v in obj.data.vertices if sum(g.weight for g in v.groups if g.group in idxs) <= 1e-6)


def _default_outfit_body(rig):
    if rig.name.endswith("_Rig") and len(rig.name) > 4:
        cand = bpy.data.objects.get(rig.name[:-4] + "_Mesh")
        if cand is not None and cand.type == "MESH" and cand.library is None:
            return cand
    for o in sorted(bpy.data.objects, key=lambda x: x.name):
        if o.type == "MESH" and o.library is None and "mcp_outfit_slot" not in o and any(m.type == "ARMATURE" and m.object == rig for m in o.modifiers):
            return o
    return None


def _bone_groups(obj, bone_names: set[str]) -> list:
    return [vg for vg in obj.vertex_groups if vg.name in bone_names]


_ARMATURE_MOD_PROPS = ("use_vertex_groups", "use_bone_envelopes", "use_deform_preserve_volume", "use_multi_modifier", "vertex_group", "invert_vertex_group", "show_viewport", "show_render", "show_in_editmode", "show_on_cage")


def _snapshot_outfit_binding(o) -> dict:
    snap = {
        "type": o.type, "parent": o.parent, "parent_type": o.parent_type, "parent_bone": o.parent_bone,
        "matrix_parent_inverse": o.matrix_parent_inverse.copy(), "matrix_basis": o.matrix_basis.copy(),
        "data": o.data, "groups": [], "active_index": None, "modifiers": [],
    }
    if o.type != "MESH":
        return snap
    groups = [{"name": vg.name, "lock": vg.lock_weight, "weights": {}} for vg in o.vertex_groups]
    for v in o.data.vertices:
        for g in v.groups:
            if 0 <= g.group < len(groups):
                groups[g.group]["weights"][v.index] = g.weight
    snap["groups"], snap["active_index"] = groups, o.vertex_groups.active_index
    for m in o.modifiers:
        entry = {"name": m.name, "type": m.type}
        if m.type == "ARMATURE":
            entry["object"] = m.object
            for prop in _ARMATURE_MOD_PROPS:
                entry[prop] = getattr(m, prop)
        snap["modifiers"].append(entry)
    return snap


def _restore_outfit_binding(o, snap: dict) -> None:
    if o.type == "MESH":
        cur_data, orig_data = o.data, snap.get("data")
        if orig_data is not None and cur_data is not orig_data:
            o.data = orig_data
            if cur_data is not None and cur_data.users == 0:
                try:
                    bpy.data.meshes.remove(cur_data)
                except Exception:
                    pass
        for m in [m for m in o.modifiers if m.type == "ARMATURE"]:
            o.modifiers.remove(m)
        for i, entry in enumerate(snap["modifiers"]):
            if entry["type"] != "ARMATURE":
                continue
            m = o.modifiers.new(entry["name"], "ARMATURE")
            m.object = entry["object"]
            for prop in _ARMATURE_MOD_PROPS:
                setattr(m, prop, entry[prop])
            o.modifiers.move(next(j for j, x in enumerate(o.modifiers) if x.name == m.name), min(i, len(o.modifiers) - 1))
        for vg in list(o.vertex_groups):
            o.vertex_groups.remove(vg)
        for g in snap["groups"]:
            vg = o.vertex_groups.new(name=g["name"])
            vg.lock_weight = g["lock"]
            buckets = {}
            for vi, w in g["weights"].items():
                buckets.setdefault(w, []).append(vi)
            for w, idxs in buckets.items():
                vg.add(idxs, w, "REPLACE")
        if snap["active_index"] is not None and len(o.vertex_groups):
            o.vertex_groups.active_index = min(snap["active_index"], len(o.vertex_groups) - 1)
    o.parent, o.parent_type = snap["parent"], snap["parent_type"]
    if snap["parent_type"] == "BONE":
        o.parent_bone = snap["parent_bone"]
    o.matrix_parent_inverse, o.matrix_basis = snap["matrix_parent_inverse"], snap["matrix_basis"]


def _stage_outfit(o, rig, body, body_ok: bool, bind_mode: str, bone_names: set[str], max_distance: float, warnings: list) -> dict:
    stage = o.copy()
    stage.data = o.data.copy()
    stage.name, stage.data.name = f"_mcp_stage_{o.name}", f"_mcp_stage_{o.data.name}"
    for key in list(stage.keys()):
        del stage[key]
    if stage.animation_data is not None:
        stage.animation_data_clear()
    bpy.context.scene.collection.objects.link(stage)
    try:
        for m in [m for m in stage.modifiers if m.type == "ARMATURE"]:
            stage.modifiers.remove(m)
        for vg in _bone_groups(stage, bone_names):
            stage.vertex_groups.remove(vg)
        bpy.context.view_layer.update()
        reason, bind = None, None
        if bind_mode in ("auto", "weights") and body_ok:
            with bpy.context.temp_override(object=body, active_object=body, selected_objects=[body, stage], selected_editable_objects=[body, stage]):
                bpy.ops.object.data_transfer(use_reverse_transfer=False, data_type="VGROUP_WEIGHTS", use_create=True, vert_mapping="POLYINTERP_NEAREST", layers_select_src="ALL", layers_select_dst="NAME", mix_mode="REPLACE", use_max_distance=True, max_distance=max_distance)
            n_groups = len(_bone_groups(stage, bone_names))
            zero = _zero_weight_vertex_count(stage, bone_names)
            if bind_mode == "weights":
                if n_groups == 0:
                    raise BridgeError("CONTEXT_ERROR", f"weight transfer created no bone groups on '{o.name}'")
                bind = "weights"
            elif n_groups and zero == 0:
                bind = "weights"
            else:
                reason = "no_groups" if not n_groups else f"zero_weight_vertices:{zero}"
                for vg in _bone_groups(stage, bone_names):
                    stage.vertex_groups.remove(vg)
        elif bind_mode == "auto":
            reason = "no_body" if body is None else "body_not_evaluated"
            if reason == "body_not_evaluated":
                warnings.append(f"body_not_evaluated:{body.name}")
        if bind is None:
            with bpy.context.temp_override(object=rig, active_object=rig, selected_objects=[stage, rig], selected_editable_objects=[stage, rig]):
                bpy.ops.object.parent_set(type="ARMATURE_AUTO", keep_transform=True)
            if not [m for m in stage.modifiers if m.type == "ARMATURE" and m.object == rig]:
                raise BridgeError("CONTEXT_ERROR", f"Heat weighting created no Armature modifier on '{o.name}'")
            bind = "heat"
        vgs = _bone_groups(stage, bone_names)
        idx_name = {vg.index: vg.name for vg in vgs}
        weights = {vg.name: {} for vg in vgs}
        for v in stage.data.vertices:
            for g in v.groups:
                n = idx_name.get(g.group)
                if n is not None:
                    weights[n][v.index] = g.weight
        return {"bind": bind, "reason": reason, "groups": [(vg.name, weights[vg.name]) for vg in vgs], "zero": _zero_weight_vertex_count(stage, bone_names)}
    finally:
        data = stage.data
        bpy.data.objects.remove(stage, do_unlink=True)
        if data is not None and data.users == 0:
            bpy.data.meshes.remove(data)


def _strip_outfit_bone_binding(o, bone_names: set[str]) -> None:
    for m in [m for m in o.modifiers if m.type == "ARMATURE"]:
        o.modifiers.remove(m)
    for vg in _bone_groups(o, bone_names):
        o.vertex_groups.remove(vg)


def _isolate_outfit_mesh(o) -> None:
    if o.type == "MESH" and o.data is not None and o.data.users > 1:
        o.data = o.data.copy()


def _commit_outfit(o, rig, staged: dict, bone_names: set[str]) -> None:
    _reparent_keep_world(o, rig, "OBJECT")
    _isolate_outfit_mesh(o)
    _strip_outfit_bone_binding(o, bone_names)
    for name, weights in staged["groups"]:
        vg = o.vertex_groups.new(name=name)
        buckets = {}
        for vi, w in weights.items():
            buckets.setdefault(w, []).append(vi)
        for w, idxs in buckets.items():
            vg.add(idxs, w, "REPLACE")
    m = o.modifiers.new("MCP_Armature", "ARMATURE")
    m.object, m.use_vertex_groups = rig, True
    o.modifiers.move(next(i for i, x in enumerate(o.modifiers) if x.name == m.name), 0)


def _commit_outfit_bone(o, rig, bone_name: str, bone_names: set[str]) -> None:
    _reparent_keep_world(o, rig, "BONE", bone_name)
    if o.type == "MESH":
        _isolate_outfit_mesh(o)
        _strip_outfit_bone_binding(o, bone_names)


def _validate_outfit_params(rig, params):
    slot = params.get("slot")
    if not isinstance(slot, str) or not _NAME_RE.match(slot) or len(slot.encode("utf-8")) > 63:
        raise BridgeError("INVALID_PARAMS", "'slot' must match [A-Za-z0-9_.-]+ (<= 63 bytes)")
    if _opt_bool(params, "link", False):
        raise BridgeError("UNSUPPORTED", "linked outfits cannot be rebound; outfits are always appended")
    outfit_names, outfit_col_name, filepath = params.get("outfit_objects"), params.get("outfit_collection"), params.get("filepath")
    if (outfit_names is None) == (outfit_col_name is None):
        raise BridgeError("INVALID_PARAMS", "Provide exactly one of 'outfit_objects' or 'outfit_collection'")
    if outfit_names is not None and (not isinstance(outfit_names, list) or not 1 <= len(outfit_names) <= 64 or any(not isinstance(n, str) or not n for n in outfit_names)):
        raise BridgeError("INVALID_PARAMS", "'outfit_objects' must be 1..=64 non-empty strings")
    if outfit_col_name is not None and (not isinstance(outfit_col_name, str) or not _NAME_RE.match(outfit_col_name)):
        raise BridgeError("INVALID_PARAMS", "'outfit_collection' must match [A-Za-z0-9_.-]+")
    if filepath is not None and outfit_col_name is None:
        raise BridgeError("INVALID_PARAMS", "'filepath' requires 'outfit_collection'")
    bind_mode = params.get("bind_mode", "auto")
    if bind_mode not in ("auto", "weights", "heat", "bone"):
        raise BridgeError("INVALID_PARAMS", "'bind_mode' must be one of auto|weights|heat|bone")
    bone_name = params.get("bone_name")
    if bind_mode == "bone" and not bone_name:
        raise BridgeError("INVALID_PARAMS", "bind_mode 'bone' requires 'bone_name'")
    if bone_name is not None and bind_mode != "bone":
        raise BridgeError("INVALID_PARAMS", "'bone_name' is only valid with bind_mode 'bone'")
    max_distance = params.get("max_distance", 0.5)
    if isinstance(max_distance, bool) or not isinstance(max_distance, (int, float)) or not 0.0 < float(max_distance) <= 10.0:
        raise BridgeError("INVALID_PARAMS", "'max_distance' must be a number in (0, 10]")
    replace_existing = params.get("replace_existing", True)
    if not isinstance(replace_existing, bool):
        raise BridgeError("INVALID_PARAMS", "'replace_existing' must be a boolean")
    if bind_mode == "bone" and (not isinstance(bone_name, str) or bone_name not in rig.data.bones):
        raise BridgeError("NOT_FOUND", f"Bone '{bone_name}' not found in '{rig.name}'")
    return slot, outfit_names, outfit_col_name, filepath, bind_mode, bone_name, float(max_distance), replace_existing


def _align_appended_outfit_to_rig(new_objs, outfits, rig) -> bool:
    """Place origin-authored .blend outfit assets onto a translated/rotated rig before REST-pose binding."""
    rig_mw = rig.matrix_world.copy()
    ident = mathutils.Matrix.Identity(4)
    if mat_max_diff(rig_mw, ident) <= 1e-5:
        return False
    bpy.context.view_layer.update()
    pts = []
    for o in outfits:
        if o.type == "MESH" and o.bound_box:
            pts.extend(o.matrix_world @ mathutils.Vector(c) for c in o.bound_box)
        else:
            pts.append(o.matrix_world.translation.copy())
    if not pts:
        return False
    c_raw = sum(pts, mathutils.Vector((0.0, 0.0, 0.0))) / float(len(pts))
    bone_pts = [rig_mw @ b.head_local for b in rig.data.bones] + [rig_mw @ b.tail_local for b in rig.data.bones]
    rig_mid = (
        sum(bone_pts, mathutils.Vector((0.0, 0.0, 0.0))) / float(len(bone_pts))
        if bone_pts
        else rig_mw.translation.copy()
    )
    c_aligned = rig_mw @ c_raw
    if (c_aligned - rig_mid).length > (c_raw - rig_mid).length + 0.05:
        return False
    new_set = set(new_objs)
    for o in new_objs:
        if o.parent is None or o.parent not in new_set:
            o.matrix_world = rig_mw @ o.matrix_world
    bpy.context.view_layer.update()
    return True


def _equip_outfit(rig, params: dict):
    warnings, removed_data = [], []
    if rig.library is not None:
        raise BridgeError("INVALID_PARAMS", f"Armature '{rig.name}' is linked and cannot be modified")
    slot, outfit_names, outfit_col_name, filepath, bind_mode, bone_name, max_distance, replace_existing = _validate_outfit_params(rig, params)
    body, body_name = None, params.get("body_name")
    if body_name is not None:
        body = bpy.data.objects.get(body_name) if isinstance(body_name, str) else None
        if body is None:
            raise BridgeError("NOT_FOUND", f"Body '{body_name}' not found")
        if body.type != "MESH" or body.library is not None:
            raise BridgeError("INVALID_PARAMS", f"Body '{body.name}' must be a local MESH")
    else:
        body = _default_outfit_body(rig)
    if bind_mode == "weights" and body is None:
        raise BridgeError("NOT_FOUND", "bind_mode 'weights' needs a body mesh (pass body_name)")

    def _eligible(o):
        return o.type != "ARMATURE" if bind_mode == "bone" else o.type == "MESH"

    outfits, companions, src_col, lib_path = [], [], None, None
    if outfit_names is not None:
        for n in outfit_names:
            o = bpy.data.objects.get(n)
            if o is None:
                raise BridgeError("NOT_FOUND", f"Outfit object '{n}' not found")
            if o.library is not None:
                raise BridgeError("INVALID_PARAMS", f"Outfit '{n}' is linked and cannot be rebound")
            if o == rig or o == body:
                raise BridgeError("INVALID_PARAMS", f"Outfit '{n}' cannot be the armature or the body")
            if not _eligible(o):
                raise BridgeError("INVALID_PARAMS", f"Outfit '{n}' must be a MESH object (bind_mode '{bind_mode}')")
            if o not in outfits:
                outfits.append(o)
    elif filepath:
        lib_path = validate_safe_blend_path(filepath)
        if not lib_path.is_file():
            raise BridgeError("NOT_FOUND", f"File '{lib_path}' not found")
        try:
            with bpy.data.libraries.load(str(lib_path), link=False) as (df, _dt):
                available = list(df.collections)
        except (OSError, RuntimeError) as e:
            raise BridgeError("IO_ERROR", f"Cannot read '{lib_path}': {e}")
        if outfit_col_name not in available:
            raise BridgeError("NOT_FOUND", f"Collection '{outfit_col_name}' not found in '{lib_path}'")
    else:
        src_col = next((c for c in bpy.data.collections if c.name == outfit_col_name and c.library is None), None)
        if src_col is None:
            raise BridgeError("NOT_FOUND", f"Local collection '{outfit_col_name}' not found")
        members = sorted(src_col.all_objects, key=lambda x: x.name)
        if any(o.type == "ARMATURE" for o in members) or rig in members or (body is not None and body in members):
            raise BridgeError("INVALID_PARAMS", "Outfit collections must not contain the armature, the body or an ARMATURE")
        outfits = [o for o in members if _eligible(o) and o.library is None]
        if not outfits:
            raise BridgeError("INVALID_PARAMS", f"Collection '{src_col.name}' has no eligible outfit objects")
        companions = [o for o in members if o not in outfits and o.library is None]

    char_col = None
    if rig.name.endswith("_Rig") and len(rig.name) > 4:
        cand = bpy.data.collections.get(f"Char_{rig.name[:-4]}")
        if cand is not None and cand.library is None:
            char_col = cand
    if char_col is None:
        warnings.append("no_character_collection")

    vl, scene_root = bpy.context.view_layer, bpy.context.scene.collection
    bone_names, appended, snap_ids, new_col, equipped, bone_mode_before, replaced = {b.name for b in rig.data.bones}, [], None, None, [], [], []
    prev_pose = rig.data.pose_position
    touch_body = body is not None and bind_mode in ("auto", "weights")
    prev_body_hide = body.hide_viewport if touch_body else None
    try:
        if lib_path is not None:
            snap_ids = _snapshot_id_pointers()
            try:
                with bpy.data.libraries.load(str(lib_path), link=False) as (_df, dt):
                    dt.collections = [outfit_col_name]
            except (OSError, RuntimeError) as e:
                raise BridgeError("IO_ERROR", f"Cannot append from '{lib_path}': {e}")
            new_col = dt.collections[0] if dt.collections else None
            if new_col is None:
                raise BridgeError("NOT_FOUND", f"Collection '{outfit_col_name}' could not be appended")
            new_objs = sorted(new_col.all_objects, key=lambda x: x.name)
            if any(o.type == "ARMATURE" for o in new_objs):
                raise BridgeError("INVALID_PARAMS", "Outfit collections must not contain an ARMATURE")
            for o in new_objs:
                clean = sanitize_name(o.name)
                if clean != o.name:
                    o.name = clean
                for key in ("mcp_outfit_slot", "mcp_outfit_owner"):
                    if key in o.keys():
                        del o[key]
            (char_col.children if char_col is not None else scene_root.children).link(new_col)
            new_col["mcp_outfit_owner"] = rig.name
            outfits = [o for o in new_objs if _eligible(o)]
            companions = [o for o in new_objs if o not in outfits]
            appended = [o.name for o in new_objs]
            if not outfits:
                raise BridgeError("INVALID_PARAMS", f"Appended collection '{new_col.name}' has no eligible outfit objects")
            _align_appended_outfit_to_rig(new_objs, outfits, rig)

        existing = [o for o in bpy.data.objects if o.get("mcp_outfit_slot") == slot and o.get("mcp_outfit_owner") == rig.name and o not in outfits]
        with mode_guard():
            try:
                rig.data.pose_position = "REST"
                if touch_body:
                    body.hide_viewport = False
                vl.update()
                deps = bpy.context.evaluated_depsgraph_get()
                body_ok = touch_body and body.evaluated_get(deps).is_evaluated
                if bind_mode == "weights" and not body_ok:
                    raise BridgeError("CONTEXT_ERROR", "body not evaluated in active view layer")
                staged_by_name = {}
                if bind_mode != "bone":
                    for o in outfits:
                        staged_by_name[o.name] = _stage_outfit(o, rig, body, body_ok, bind_mode, bone_names, max_distance, warnings)
                snapshots = [(o, _snapshot_outfit_binding(o)) for o in outfits]
                companion_tags = [(o, o.get("mcp_outfit_slot"), o.get("mcp_outfit_owner")) for o in companions]
                committed = []
                try:
                    for o, snap in snapshots:
                        mw_before = o.matrix_world.copy()
                        prev_tags = (o.get("mcp_outfit_slot"), o.get("mcp_outfit_owner"))
                        prev_cols = list(o.users_collection)
                        committed.append((o, snap, prev_tags, prev_cols))
                        reason = None
                        if bind_mode == "bone":
                            _commit_outfit_bone(o, rig, bone_name, bone_names)
                            bind = "bone"
                            bone_mode_before.append((o, mw_before))
                        else:
                            staged = staged_by_name[o.name]
                            _commit_outfit(o, rig, staged, bone_names)
                            bind, reason = staged["bind"], staged["reason"]
                        zero_final = staged_by_name[o.name]["zero"] if bind_mode != "bone" else 0
                        if zero_final > 0:
                            warnings.append(f"zero_weight_vertices:{o.name}:{zero_final}")
                        o["mcp_outfit_slot"], o["mcp_outfit_owner"] = slot, rig.name
                        if char_col is not None and outfit_names is not None:
                            _link_object_collection(o, char_col.name)
                        equipped.append({
                            "name": o.name, "bind": bind, "fit_space": "REST",
                            "vertex_groups": len(_bone_groups(o, bone_names)) if o.type == "MESH" else 0,
                            "zero_weight_vertices": zero_final, "fallback_reason": reason,
                        })
                    for co in companions:
                        co["mcp_outfit_slot"], co["mcp_outfit_owner"] = slot, rig.name
                except BaseException:
                    for co, c_slot, c_owner in companion_tags:
                        for key, prev in (("mcp_outfit_slot", c_slot), ("mcp_outfit_owner", c_owner)):
                            if prev is None:
                                if key in co.keys():
                                    del co[key]
                            else:
                                co[key] = prev
                    for o, snap, (tag_slot, tag_owner), prev_cols in reversed(committed):
                        _restore_outfit_binding(o, snap)
                        for key, prev in (("mcp_outfit_slot", tag_slot), ("mcp_outfit_owner", tag_owner)):
                            if prev is None:
                                if key in o.keys():
                                    del o[key]
                            else:
                                o[key] = prev
                        for cur_c in list(o.users_collection):
                            if cur_c not in prev_cols:
                                try:
                                    cur_c.objects.unlink(o)
                                except RuntimeError:
                                    pass
                        for orig_c in prev_cols:
                            if o.name not in orig_c.objects:
                                try:
                                    orig_c.objects.link(o)
                                except RuntimeError:
                                    pass
                    equipped.clear()
                    vl.update()
                    raise
            except RuntimeError as e:
                raise BridgeError("CONTEXT_ERROR", str(e))
            finally:
                rig.data.pose_position = prev_pose
                if touch_body:
                    body.hide_viewport = prev_body_hide
                vl.update()
        for o, mw_before in bone_mode_before:
            if mat_max_diff(o.matrix_world, mw_before) > 1e-4:
                warnings.append(f"rest_fit_pose_delta:{o.name}")
    except Exception:
        if snap_ids is not None:
            try:
                bpy.data.batch_remove(_new_ids_since(snap_ids))
            except Exception:
                pass
        raise

    if snap_ids is not None and new_col is not None:
        keep = set(new_col.all_objects)
        stray = [o for o in _new_ids_since(snap_ids) if isinstance(o, bpy.types.Object) and o not in keep and o.users == 0]
        stray_data = [o.data for o in stray if o.data is not None]
        if stray:
            bpy.data.batch_remove(stray)
        removed_data += _remove_if_orphan_safe(stray_data, warnings, "appended")

    keep_col = new_col if new_col is not None else src_col
    if src_col is not None and char_col is not None:
        if src_col is not char_col and src_col not in char_col.children_recursive and char_col not in src_col.children_recursive:
            if src_col.name not in char_col.children:
                char_col.children.link(src_col)
            if src_col.name in scene_root.children:
                scene_root.children.unlink(src_col)
            src_col["mcp_outfit_owner"] = rig.name
    if replace_existing:
        for old in sorted(existing, key=lambda x: x.name):
            data, name = old.data, old.name
            bpy.data.objects.remove(old, do_unlink=True)
            replaced.append(name)
            removed_data += _remove_if_orphan_safe([data], warnings, "replaced")
        for c in [c for c in bpy.data.collections if c.library is None and c.get("mcp_outfit_owner") == rig.name and c is not keep_col and not c.all_objects]:
            bpy.data.collections.remove(c)
    elif existing:
        warnings.append("slot_occupied_by:" + ",".join(sorted(o.name for o in existing)))
    bpy.context.view_layer.update()
    return {
        "armature": rig.name, "slot": slot, "character_collection": char_col.name if char_col is not None else None,
        "equipped": equipped, "replaced": replaced, "appended": appended, "removed_data": removed_data, "warnings": warnings,
    }


def mat_max_diff(a, b) -> float:
    return max(abs(a[i][j] - b[i][j]) for i in range(4) for j in range(4))


def _is_mcp_ik_constraint(c) -> bool:
    return c.type == "IK" and (c.name == "MCP_IK" or c.name.startswith("MCP_IK."))


def _clear_mcp_ik_constraints(pb) -> None:
    to_remove = [c for c in pb.constraints if _is_mcp_ik_constraint(c)]
    if not to_remove:
        return
    old_targets = []
    for c in to_remove:
        tgt = getattr(c, "target", None)
        if tgt is not None and tgt.type == "EMPTY" and tgt.name.startswith("_mcp_ik_tgt_"):
            old_targets.append(tgt)
        pb.constraints.remove(c)
    for tgt in old_targets:
        if tgt.name not in bpy.data.objects:
            continue
        still_used = any(
            any(getattr(c, "target", None) == tgt for c in ob.constraints)
            or (ob.type == "ARMATURE" and any(getattr(c, "target", None) == tgt for b in ob.pose.bones for c in b.constraints))
            for ob in bpy.data.objects
        )
        if not still_used:
            bpy.data.objects.remove(tgt, do_unlink=True)


def _project_joints_2d(params):
    sc = bpy.context.scene
    orig_time = None
    if "frame" in params:
        frame = _opt_int(params, "frame", sc.frame_current, lo=_FRAME_MIN, hi=_FRAME_MAX)
        orig_time = (sc.frame_current, sc.frame_subframe)
        sc.frame_set(frame)
    try:
        cam_name = params.get("camera_name")
        cam_obj = _get_object(cam_name) if cam_name else sc.camera
        if cam_obj is None or cam_obj.type != "CAMERA":
            raise BridgeError("NOT_FOUND", "No valid camera found for project_joints_2d")
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        fmt = params.get("format", "COCO18")
        if fmt not in _OPENPOSE_FORMATS:
            raise BridgeError("INVALID_PARAMS", "'format' must be one of RAW|COCO18|BODY25")
        margin = _finite_number(params.get("bone_margin", 0.10), "bone_margin", 0.0)
        has_plural = "armature_names" in params and params["armature_names"] is not None
        has_single = "armature_name" in params and params["armature_name"] is not None
        if has_plural and has_single:
            raise BridgeError("INVALID_PARAMS", "Pass either 'armature_name' or 'armature_names', not both")
        explicit_arms = None
        if has_plural:
            explicit_arms = params["armature_names"]
            if not isinstance(explicit_arms, list) or any(not isinstance(n, str) or not n for n in explicit_arms):
                raise BridgeError("INVALID_PARAMS", "'armature_names' must be an array of non-empty strings")
        elif has_single:
            single = params["armature_name"]
            if not isinstance(single, str) or not single:
                raise BridgeError("INVALID_PARAMS", "'armature_name' must be a non-empty string")
            explicit_arms = [single]
        arms = [_get_object(n) for n in explicit_arms] if explicit_arms is not None else [o for o in sc.objects if o.type == "ARMATURE"]
        filter_frustum = explicit_arms is None
        people = []
        for arm in arms:
            if arm.type != "ARMATURE":
                if explicit_arms is not None:
                    raise BridgeError("INVALID_PARAMS", f"Object '{arm.name}' is not an ARMATURE")
                continue
            pdata = _extract_skeleton_2d(arm, cam_obj, fmt, depsgraph, bone_margin=margin)
            if filter_frustum and pdata["in_frame_ratio"] <= 0.0:
                continue
            people.append(pdata)
        people.sort(key=lambda p: p["avg_depth"])
        eff_w, eff_h = _effective_resolution(sc)
        return {"camera": cam_obj.name, "frame": sc.frame_current, "format": fmt, "width": eff_w, "height": eff_h, "people": people}
    finally:
        if orig_time is not None:
            sc.frame_set(orig_time[0], subframe=orig_time[1])


def handle_armature_pose(_bridge, params: dict):
    action = params.get("action")
    if "pose_preset" in params:
        pose_preset = params["pose_preset"]
        if not isinstance(pose_preset, str) or pose_preset not in _POSE_PRESETS:
            raise BridgeError("INVALID_PARAMS", f"Unknown pose_preset '{pose_preset}'")
    if "proportion_preset" in params:
        proportion_preset = params["proportion_preset"]
        if not isinstance(proportion_preset, str) or proportion_preset not in _HUMANOID_PRESETS:
            raise BridgeError("INVALID_PARAMS", f"Unknown proportion_preset '{proportion_preset}'")
    if "side" in params:
        side = params["side"]
        if not isinstance(side, str) or side not in ("L_TO_R", "R_TO_L"):
            raise BridgeError("INVALID_PARAMS", "'side' must be one of L_TO_R|R_TO_L")
    if "bone_margin" in params:
        _finite_number(params["bone_margin"], "bone_margin", 0.0)
    if action == "create_humanoid":
        return _create_humanoid_rig_and_mesh(params)
    if action == "project_joints_2d":
        return _project_joints_2d(params)
    arm_name = params.get("armature_name")
    arm_obj = _get_object(arm_name)
    if arm_obj.type != "ARMATURE":
        raise BridgeError("INVALID_PARAMS", f"Object '{arm_name}' is not an ARMATURE")
    if action == "equip_outfit":
        return _equip_outfit(arm_obj, params)
    if action == "read_skeleton":
        bpy.context.view_layer.update()
        return {"armature": arm_obj.name, "bones": [
            {"name": pb.name, "parent": pb.parent.name if pb.parent else None, "rotation_mode": pb.rotation_mode, "rotation_deg": get_rotation_deg(pb), "world_head": [float(x) for x in (arm_obj.matrix_world @ pb.head)], "world_tail": [float(x) for x in (arm_obj.matrix_world @ pb.tail)]}
            for pb in arm_obj.pose.bones
        ]}
    if action == "reset_pose":
        if "pose_preset" in params:
            preset_bones = _POSE_PRESETS[params["pose_preset"]]
            missing = [n for n in preset_bones if n not in arm_obj.pose.bones]
            if missing:
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"pose_preset '{params['pose_preset']}' requires missing bone(s): {', '.join(missing)}",
                )
        bpy.context.view_layer.update()
        for pb in arm_obj.pose.bones:
            _clear_mcp_ik_constraints(pb)
            pb.location, pb.scale = (0.0, 0.0, 0.0), (1.0, 1.0, 1.0)
            set_rotation_deg(pb, [0.0, 0.0, 0.0])
        if "pose_preset" in params:
            _apply_humanoid_pose_preset(arm_obj, params["pose_preset"])
        bpy.context.view_layer.update()
        return {"armature": arm_obj.name, "reset": True}
    if action == "keyframe_pose":
        sc = bpy.context.scene
        frame = _opt_int(params, "frame", sc.frame_current, lo=_FRAME_MIN, hi=_FRAME_MAX)
        interp = _normalize_key_interpolation(params.get("interpolation", "BEZIER"))
        has_bone_filter = "bone_names" in params or "bones" in params
        bone_filter = params["bone_names"] if "bone_names" in params else params.get("bones")
        if not has_bone_filter:
            target_bones = list(arm_obj.pose.bones)
        else:
            names = list(bone_filter.keys()) if isinstance(bone_filter, dict) else _require_str_list(bone_filter, "bone_names")
            if not names:
                raise BridgeError("INVALID_PARAMS", "'bone_names' must not be empty (omit it to key every bone)")
            target_bones = _require_bones(arm_obj, list(dict.fromkeys(names)))
        log, keyed_bones = _KeyInsertLog(arm_obj), []
        try:
            for data_path in ("location", _rotation_path(arm_obj), "scale"):
                log.insert(arm_obj, data_path, frame)
            for pb in target_bones:
                for data_path in ("location", _rotation_path(pb), "scale"):
                    log.insert(pb, data_path, frame)
                keyed_bones.append(pb.name)
            log.set_interpolation(interp)
            cb = log._channelbag()
            if cb is not None:
                _align_quaternion_action_signs(cb)
        except BaseException:
            log.rollback()
            raise
        bpy.context.view_layer.update()
        return {"armature": arm_obj.name, "frame": frame, "interpolation": interp, "keyed_bones": keyed_bones}
    if action == "set_pose":
        bones_map, auto_key = params.get("bones", {}), params.get("auto_key", False)
        if not isinstance(auto_key, bool):
            raise BridgeError("INVALID_PARAMS", "'auto_key' must be a boolean")
        if not isinstance(bones_map, dict):
            raise BridgeError("INVALID_PARAMS", "'bones' must be an object {bone: [x,y,z] | {rotation_deg, location}}")
        pose_preset = params.get("pose_preset")
        preset_bones = []
        if pose_preset is not None:
            preset_map = _POSE_PRESETS[pose_preset]
            missing = [n for n in preset_map if n not in arm_obj.pose.bones]
            if missing:
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"pose_preset '{pose_preset}' requires missing bone(s): {', '.join(missing)}",
                )
            preset_bones = list(preset_map)
        _require_bones(arm_obj, [str(n) for n in bones_map])
        bpy.context.view_layer.update()
        plan = []
        for bname, rot_val in bones_map.items():
            if isinstance(rot_val, dict):
                unknown = sorted(k for k in rot_val if k not in ("rotation_deg", "location"))
                if unknown:
                    raise BridgeError("INVALID_PARAMS", f"bones.{bname} has unknown key(s): {', '.join(unknown)}")
                if not rot_val:
                    raise BridgeError("INVALID_PARAMS", f"bones.{bname} must specify 'rotation_deg' and/or 'location'")
                rot = _finite_vec(rot_val["rotation_deg"], 3, f"bones.{bname}.rotation_deg") if "rotation_deg" in rot_val else None
                loc = _finite_vec(rot_val["location"], 3, f"bones.{bname}.location") if "location" in rot_val else None
            else:
                rot, loc = _finite_vec(rot_val, 3, f"bones.{bname}"), None
            plan.append((bname, rot, loc))
        snapshot_names = [pb.name for pb in arm_obj.pose.bones] if preset_bones else [p[0] for p in plan]
        snapshot = _PoseSnapshot(arm_obj, snapshot_names)
        updated, changed_props, keyed, warnings = [], {}, [], []
        try:
            if preset_bones:
                _apply_humanoid_pose_preset(arm_obj, pose_preset)
                for bname in preset_bones:
                    updated.append(bname)
                    changed_props.setdefault(bname, []).append(_rotation_path(arm_obj.pose.bones[bname]))
            for bname, rot, loc in plan:
                pb = arm_obj.pose.bones[bname]
                props = changed_props.setdefault(bname, [])
                if rot is not None:
                    set_rotation_deg(pb, rot)
                    rpath = _rotation_path(pb)
                    if rpath not in props:
                        props.append(rpath)
                if loc is not None:
                    pb.location = tuple(loc)
                    if "location" not in props:
                        props.append("location")
                if bname not in updated:
                    updated.append(bname)
            bpy.context.view_layer.update()
            frame_now = bpy.context.scene.frame_current
            for bname, props in changed_props.items():
                _auto_key_or_warn(arm_obj.pose.bones[bname], props, auto_key, frame_now, f"{arm_obj.name}:{bname}", keyed, warnings, key_owner=arm_obj)
        except BaseException:
            snapshot.restore()
            raise
        out = {"armature": arm_obj.name, "updated_bones": updated, "warnings": warnings}
        if auto_key:
            out["keyed"] = keyed
        return out
    if action == "aim_bone":
        bname = params.get("bone_name")
        if not isinstance(bname, str) or bname not in arm_obj.pose.bones:
            raise BridgeError("NOT_FOUND", f"Bone '{bname}' not found")
        tgt_world = mathutils.Vector(_finite_vec(params.get("target"), 3, "target"))
        follow = params.get("follow_chain")
        follow = {} if follow is None else follow
        if not isinstance(follow, dict):
            raise BridgeError("INVALID_PARAMS", "'follow_chain' must be an object {ancestor_bone: weight}")
        _require_bones(arm_obj, list(follow.keys()))
        ancestors, cur = set(), arm_obj.pose.bones[bname].parent
        while cur is not None:
            ancestors.add(cur.name)
            cur = cur.parent
        for anc, w in follow.items():
            if anc not in ancestors:
                raise BridgeError("INVALID_PARAMS", f"follow_chain bone '{anc}' is not an ancestor of '{bname}'")
            if isinstance(w, bool) or not isinstance(w, (int, float)) or not math.isfinite(float(w)) or not 0.0 <= float(w) <= 1.0:
                raise BridgeError("INVALID_PARAMS", f"follow_chain weight for '{anc}' must be a finite number in [0, 1]")

        def _depth(name: str) -> int:
            d, node = 0, arm_obj.pose.bones[name].parent
            while node is not None:
                d, node = d + 1, node.parent
            return d

        if abs(arm_obj.matrix_world.determinant()) < 1e-9:
            raise BridgeError(
                "CONTEXT_ERROR",
                f"Armature '{arm_obj.name}' has a singular/zero-scale world matrix and cannot invert aim target",
            )
        tgt_arm = arm_obj.matrix_world.inverted() @ tgt_world

        def _aim_single(pb_cur, weight: float = 1.0):
            bpy.context.view_layer.update()
            dir_arm = tgt_arm - pb_cur.head
            if dir_arm.length < 1e-6:
                raise BridgeError("INVALID_PARAMS", f"Aim target coincides with head of bone '{pb_cur.name}' (zero direction)")
            dir_arm.normalize()
            delta_q = (pb_cur.tail - pb_cur.head).normalized().rotation_difference(dir_arm)
            if weight < 1.0:
                delta_q = mathutils.Quaternion((1.0, 0.0, 0.0, 0.0)).slerp(delta_q, weight)
            bm = pb_cur.matrix.copy()
            out_m = (delta_q.to_matrix() @ bm.to_3x3()).to_4x4()
            out_m.translation = bm.translation.copy()
            pb_cur.matrix = out_m
            bpy.context.view_layer.update()

        snapshot = _PoseSnapshot(arm_obj, list(follow.keys()) + [bname])
        try:
            for ancestor_name in sorted(follow.keys(), key=_depth):
                _aim_single(arm_obj.pose.bones[ancestor_name], float(follow[ancestor_name]))
            _aim_single(arm_obj.pose.bones[bname], 1.0)
        except BaseException:
            snapshot.restore()
            raise
        return {"armature": arm_obj.name, "aimed": bname}
    if action == "set_ik":
        bname = params.get("bone_name")
        if not isinstance(bname, str) or not bname:
            raise BridgeError("INVALID_PARAMS", "'bone_name' must be a non-empty string")
        if "target" not in params:
            raise BridgeError("INVALID_PARAMS", "set_ik requires 'target' [x, y, z]")
        _vec3_param(params["target"], "target")
        if bname not in arm_obj.pose.bones:
            raise BridgeError("NOT_FOUND", f"Bone '{bname}' not found")
        pb = arm_obj.pose.bones[bname]
        chain_len, keep_constraint = max(1, int(params.get("chain_length", 2))), _opt_bool(params, "keep_constraint", False)
        use_tail = _opt_bool(params, "use_tail", True)
        tgt_world = mathutils.Vector(params["target"])
        if use_tail:
            chain, cur = [pb], pb
            for _ in range(chain_len - 1):
                if cur.parent is None:
                    break
                cur = cur.parent
                chain.append(cur)
        else:
            chain, cur = [], pb.parent
            while cur is not None and len(chain) < chain_len:
                chain.append(cur)
                cur = cur.parent
            if not chain:
                chain = [pb]
        chain.reverse()
        _clear_mcp_ik_constraints(pb)
        tgt_empty = bpy.data.objects.new(f"_mcp_ik_tgt_{sanitize_name(bname)}", None)
        bpy.context.scene.collection.objects.link(tgt_empty)
        tgt_empty.location = tgt_world
        ik_con = pb.constraints.new("IK")
        ik_con.name, ik_con.target, ik_con.chain_count, ik_con.use_tail = "MCP_IK", tgt_empty, len(chain), use_tail
        try:
            bpy.context.view_layer.update()
            saved_mats = [b.matrix.copy() for b in chain]
            endpoint = pb.tail if use_tail else pb.head
            err_dist = ((arm_obj.matrix_world @ endpoint) - tgt_world).length
            if not keep_constraint:
                pb.constraints.remove(ik_con)
                ik_con = None
                bpy.data.objects.remove(tgt_empty, do_unlink=True)
                tgt_empty = None
                bpy.context.view_layer.update()
                for b, m in zip(chain, saved_mats):
                    b.matrix = m
                    bpy.context.view_layer.update()
        except BaseException:
            if ik_con is not None and ik_con.name in pb.constraints:
                pb.constraints.remove(ik_con)
            if tgt_empty is not None and tgt_empty.name in bpy.data.objects:
                bpy.data.objects.remove(tgt_empty, do_unlink=True)
            raise
        return {"armature": arm_obj.name, "bone": bname, "baked": not keep_constraint, "target_error": float(err_dist), "chain": [b.name for b in chain]}
    if action == "mirror_pose":
        side = params.get("side", "L_TO_R")
        src_suffix, dst_suffix = (".L", ".R") if side == "L_TO_R" else (".R", ".L")
        mx = mathutils.Matrix(((-1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)))
        mirrored = []
        for pb_src in arm_obj.pose.bones:
            is_src = pb_src.name.endswith(src_suffix)
            is_center = not pb_src.name.endswith((".L", ".R"))
            if not is_src and not is_center:
                continue
            if is_src:
                dst_name = pb_src.name[:-len(src_suffix)] + dst_suffix
                if dst_name not in arm_obj.pose.bones:
                    continue
                pb_dst = arm_obj.pose.bones[dst_name]
            else:
                dst_name, pb_dst = pb_src.name, pb_src
            r_src, r_dst = pb_src.bone.matrix_local.to_3x3(), pb_dst.bone.matrix_local.to_3x3()
            if is_src:
                r_local = _rotation_as_quaternion(pb_src).to_matrix()
                r_dst_local = r_dst.inverted() @ (mx @ (r_src @ r_local @ r_src.inverted()) @ mx) @ r_dst
                if pb_dst.rotation_mode == "QUATERNION":
                    pb_dst.rotation_quaternion = r_dst_local.to_quaternion()
                elif pb_dst.rotation_mode == "AXIS_ANGLE":
                    q = r_dst_local.to_quaternion()
                    ax, ang = q.to_axis_angle()
                    pb_dst.rotation_axis_angle = (ang, ax.x, ax.y, ax.z)
                else:
                    pb_dst.rotation_euler = r_dst_local.to_euler(pb_dst.rotation_mode)
            pb_dst.location = r_dst.inverted() @ (mx @ (r_src @ pb_src.location))
            pb_dst.scale = pb_src.scale.copy()
            mirrored.append(dst_name)
        bpy.context.view_layer.update()
        return {"armature": arm_obj.name, "mirrored": mirrored}
    raise BridgeError("INVALID_PARAMS", f"Unknown armature_pose action '{action}'")
