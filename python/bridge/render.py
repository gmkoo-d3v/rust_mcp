from contextlib import contextmanager
import json
import math
import os
import tempfile
import time
from pathlib import Path

import bpy
import mathutils

from .errors import BridgeError
from .security import sanitize_name, validate_safe_path
from .common import (
    SceneStateSnapshot, _LINEART_STYLES, _OPENPOSE_FORMATS, _effective_resolution, _finite_number,
    _get_object, _opt_bool, _opt_int, _optional_request_id, _vec3_param, set_rotation_deg,
)
from .rig import _extract_skeleton_2d, _self_collection_mesh_names
from .camera import _load_mcp_cuts

_RENDER_MODES = (
    "camera",
    "quad_view",
    "storyboard",
    "mock_video",
    "sequence",
    "job_status",
    "job_cancel",
    "job_force_release",
)
_MAX_CANVAS_PIXELS = 16_777_216


def _camera_intrinsics(cam_obj, w: int, h: int) -> dict:
    sc = bpy.context.scene
    depsgraph = bpy.context.evaluated_depsgraph_get()
    P = cam_obj.calc_matrix_camera(depsgraph, x=int(w), y=int(h), scale_x=float(sc.render.pixel_aspect_x), scale_y=float(sc.render.pixel_aspect_y))
    fx, fy = P[0][0] * w * 0.5, P[1][1] * h * 0.5
    if cam_obj.data.type == "ORTHO":
        cx, cy = w * 0.5 * (1.0 + P[0][3]), h * 0.5 * (1.0 - P[1][3])
    else:
        cx, cy = w * 0.5 * (1.0 - P[0][2]), h * 0.5 * (1.0 + P[1][2])
    return {"fx": float(fx), "fy": float(fy), "cx": float(cx), "cy": float(cy)}


@contextmanager
def _without_camera_markers(sc):
    """Temporarily clear timeline marker camera bindings so explicit sc.camera is honored."""
    saved = []
    for marker in sc.timeline_markers:
        if marker.camera is not None:
            saved.append((marker, marker.camera))
            marker.camera = None
    try:
        yield
    finally:
        for marker, cam in saved:
            try:
                marker.camera = cam
            except ReferenceError:
                pass


def _estimate_depth_range(cam_obj, depsgraph) -> tuple[float, float]:
    sc = bpy.context.scene
    cam_loc, cam_rot_q, _cam_scale = cam_obj.matrix_world.decompose()
    cam_rot = cam_rot_q.to_matrix()
    cam_rigid = mathutils.Matrix.Translation(cam_loc) @ cam_rot.to_4x4()
    cam_inv = cam_rigid.inverted()
    clip_start = max(float(getattr(cam_obj.data, "clip_start", 0.1)), 0.05)
    clip_end = max(float(getattr(cam_obj.data, "clip_end", 1000.0)), clip_start + 1.0)
    is_ortho = cam_obj.data.type == "ORTHO"

    ray_zs: list[float] = []
    try:
        tr, br, bl, tl = cam_obj.data.view_frame(scene=sc)
        nx, ny = 16, 12
        for iy in range(ny):
            v = (iy + 0.5) / ny
            left = bl.lerp(tl, v)
            right = br.lerp(tr, v)
            for ix in range(nx):
                u = (ix + 0.5) / nx
                p_local = left.lerp(right, u)
                if is_ortho:
                    ray_origin = cam_rigid @ mathutils.Vector((p_local.x, p_local.y, -clip_start))
                    ray_dir = (cam_rot @ mathutils.Vector((0.0, 0.0, -1.0))).normalized()
                else:
                    dir_local = p_local.normalized()
                    ray_origin = cam_rigid @ (dir_local * clip_start)
                    ray_dir = (cam_rot @ dir_local).normalized()
                hit, loc, _norm, _idx, _obj, _mat = sc.ray_cast(
                    depsgraph, ray_origin, ray_dir, distance=clip_end - clip_start
                )
                if hit:
                    z = -(cam_inv @ loc).z
                    if z > clip_start:
                        ray_zs.append(float(z))
    except Exception:
        ray_zs = []

    if len(ray_zs) >= 8:
        near = max(0.05, min(ray_zs) * 0.90)
        return float(near), float(max(near + 1.0, max(ray_zs) * 1.10))

    # Sparse/open scene supplement: only consider non-enclosing meshes whose AABB corners lie in front of clip_start
    w, h = _effective_resolution(sc)
    proj = cam_obj.calc_matrix_camera(
        depsgraph,
        x=int(w),
        y=int(h),
        scale_x=float(sc.render.pixel_aspect_x),
        scale_y=float(sc.render.pixel_aspect_y),
    )
    in_frustum_zs = list(ray_zs)
    fallback_min, fallback_max = float("inf"), 0.0
    for oi in depsgraph.object_instances:
        if oi.object.type != "MESH" or not oi.object.bound_box:
            continue
        cam_corners = [cam_inv @ (oi.matrix_world @ mathutils.Vector(c)) for c in oi.object.bound_box]
        zs = [-c.z for c in cam_corners]
        for z in zs:
            if z > 0.05:
                fallback_min, fallback_max = min(fallback_min, z), max(fallback_max, z)
        if min(zs) <= clip_start:
            continue
        for c, z in zip(cam_corners, zs):
            clip_p = proj @ mathutils.Vector((c.x, c.y, c.z, 1.0))
            if abs(clip_p.w) > 1e-9:
                ndc_x, ndc_y = clip_p.x / clip_p.w, clip_p.y / clip_p.w
                if -1.05 <= ndc_x <= 1.05 and -1.05 <= ndc_y <= 1.05:
                    in_frustum_zs.append(float(z))

    if in_frustum_zs:
        near = max(0.05, min(in_frustum_zs) * 0.85)
        return float(near), float(max(near + 1.0, max(in_frustum_zs) * 1.15))
    if fallback_min == float("inf") or fallback_max <= 0.05:
        return 0.5, 50.0
    near = max(0.05, fallback_min * 0.85)
    return float(near), float(max(near + 1.0, fallback_max * 1.15))


def _format_blender_frame(frame: int) -> str:
    return f"-{abs(frame):04d}" if frame < 0 else f"{frame:04d}"


def _locate_rendered_file(directory: Path, prefix: str, frame: int) -> str:
    tag = _format_blender_frame(frame)
    exact = directory / f"{prefix}_{tag}.png"
    if exact.exists():
        return str(exact)
    matches = sorted(directory.glob(f"{prefix}*.png"))
    if matches:
        return str(matches[-1])
    raise BridgeError("IO_ERROR", f"Rendered PNG not found in '{directory}' for '{prefix}_{tag}.png'")


@contextmanager
def _compositor_pass(sc, name: str):
    prev_comp, prev_ng = sc.render.use_compositing, sc.compositing_node_group
    ng = bpy.data.node_groups.new(name, "CompositorNodeTree")
    try:
        sc.render.use_compositing = True
        sc.compositing_node_group = ng
        ng.interface.new_socket("Image", in_out="OUTPUT", socket_type="NodeSocketColor")
        g_out = ng.nodes.new("NodeGroupOutput")
        rl = ng.nodes.new("CompositorNodeRLayers")
        yield ng, rl, g_out
    finally:
        sc.render.use_compositing, sc.compositing_node_group = prev_comp, prev_ng
        if ng.name in bpy.data.node_groups:
            bpy.data.node_groups.remove(ng)


def _add_png_output(
    ng,
    directory: Path,
    file_name: str,
    *,
    color_mode: str,
    color_depth: str,
    socket_type: str,
    save_as_render: bool,
    view_transform: str | None = None,
    linear_cs: str | None = None,
):
    out_node = ng.nodes.new("CompositorNodeOutputFile")
    out_node.directory, out_node.file_name = str(directory), file_name
    out_node.format.media_type, out_node.format.file_format = "IMAGE", "PNG"
    out_node.format.color_mode, out_node.format.color_depth = color_mode, color_depth
    if view_transform is not None:
        out_node.format.color_management = "OVERRIDE"
        out_node.format.view_settings.view_transform = view_transform
        out_node.format.view_settings.look = "None"
        if view_transform == "Raw":
            out_node.format.view_settings.exposure, out_node.format.view_settings.gamma = 0.0, 1.0
    if linear_cs is not None:
        out_node.format.linear_colorspace_settings.name = linear_cs
    out_node.save_as_render = save_as_render
    out_node.file_output_items.clear()
    out_node.file_output_items.new(socket_type, "")
    for it in out_node.file_output_items:
        it.name, it.save_as_render = "", save_as_render
    return out_node


def _write_shot_manifest(out_dir: Path, manifest: dict) -> Path:
    manifest_path = out_dir / "shot_manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2)
    return manifest_path


def _set_png(sc, color_mode="RGBA", color_depth="8"):
    img = sc.render.image_settings
    img.media_type, img.file_format, img.color_mode, img.color_depth = "IMAGE", "PNG", color_mode, color_depth


def _set_standard_view(sc):
    sc.view_settings.view_transform, sc.view_settings.look = "Standard", "None"
    sc.view_settings.exposure, sc.view_settings.gamma = 0.0, 1.0


def _view_state(sc):
    vs = sc.view_settings
    return {"view_transform": vs.view_transform, "look": vs.look, "exposure": float(vs.exposure), "gamma": float(vs.gamma), "dither_intensity": float(sc.render.dither_intensity)}


def _validate_depth_range(raw):
    if (
        not isinstance(raw, list)
        or len(raw) != 2
        or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
            for v in raw
        )
    ):
        raise BridgeError("INVALID_PARAMS", "'depth_range' must be an array of 2 finite numbers")
    near, far = float(raw[0]), float(raw[1])
    if near <= 0.0 or far <= near:
        raise BridgeError("INVALID_PARAMS", "'depth_range' must satisfy 0 < near < far")
    return near, far


def _depth_range(cam_obj, raw_depth):
    if raw_depth is not None:
        return _validate_depth_range(raw_depth)
    return _estimate_depth_range(cam_obj, bpy.context.evaluated_depsgraph_get())


def _snap_attrs(obj, names):
    return {n: getattr(obj, n) for n in names if hasattr(obj, n)}


def _restore_attrs(obj, snap):
    for n, v in snap.items():
        try:
            setattr(obj, n, v)
        except (ReferenceError, AttributeError):
            pass


def _render_single_beauty(sc, cam_obj, frame: int, beauty_dir: Path, orig_engine: str, samples: int | None, orig_view: dict) -> str:
    beauty_dir.mkdir(parents=True, exist_ok=True)
    sc.frame_set(frame)
    sc.camera = cam_obj
    sc.render.engine = orig_engine
    if samples is not None:
        if orig_engine == "BLENDER_EEVEE":
            sc.eevee.taa_render_samples = int(samples)
        elif orig_engine == "CYCLES":
            sc.cycles.samples = int(samples)
    sc.render.use_compositing = False
    vs = sc.view_settings
    vs.view_transform, vs.look = orig_view.get("view_transform", "AgX"), orig_view.get("look", "None")
    vs.exposure, vs.gamma = float(orig_view.get("exposure", 0.0)), float(orig_view.get("gamma", 1.0))
    sc.render.dither_intensity = float(orig_view.get("dither_intensity", 1.0))
    _set_png(sc)
    out_file = beauty_dir / f"beauty_{frame:04d}.png"
    sc.render.filepath = str(out_file)
    bpy.ops.render.render(write_still=True)
    return str(out_file)


def _render_single_depth(sc, vl, cam_obj, frame: int, depth_dir: Path, near: float, far: float, samples: int | None, orig_engine: str | None = None) -> str:
    depth_dir.mkdir(parents=True, exist_ok=True)
    sc.frame_set(frame)
    sc.camera = cam_obj
    if orig_engine is not None and orig_engine != "BLENDER_WORKBENCH":
        sc.render.engine = orig_engine
    elif sc.render.engine == "BLENDER_WORKBENCH":
        sc.render.engine = "BLENDER_EEVEE"
    if samples is not None and sc.render.engine == "BLENDER_EEVEE":
        sc.eevee.taa_render_samples = int(samples)
    vl.use_pass_z = True
    sc.render.dither_intensity = 0.0
    _set_standard_view(sc)
    with _compositor_pass(sc, f"_mcp_depth_comp_{os.getpid()}_{frame}") as (ng, rl, g_out):
        math_max = ng.nodes.new("ShaderNodeMath")
        math_max.operation, math_max.inputs[1].default_value = "MAXIMUM", float(near)
        math_div = ng.nodes.new("ShaderNodeMath")
        math_div.operation, math_div.inputs[0].default_value = "DIVIDE", 1.0
        map_r = ng.nodes.new("ShaderNodeMapRange")
        map_r.clamp = True
        for key, value in (("From Min", 1.0 / float(far)), ("From Max", 1.0 / float(near)), ("To Min", 0.0), ("To Max", 1.0)):
            map_r.inputs[key].default_value = value
        out_node = _add_png_output(ng, depth_dir, "depth_####", color_mode="BW", color_depth="16", socket_type="FLOAT", save_as_render=False)
        ng.links.new(rl.outputs["Depth"], math_max.inputs[0])
        ng.links.new(math_max.outputs[0], math_div.inputs[1])
        ng.links.new(math_div.outputs[0], map_r.inputs["Value"])
        ng.links.new(map_r.outputs["Result"], out_node.inputs[0])
        ng.links.new(map_r.outputs["Result"], g_out.inputs["Image"])
        sc.render.filepath = str(depth_dir / "_discard.png")
        bpy.ops.render.render(write_still=False)
    return _locate_rendered_file(depth_dir, "depth", frame)


def _render_quad_view_parts(sc, params: dict, out_dir: Path) -> dict:
    parts_dir = out_dir / "quad_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    snap, temp_cam = SceneStateSnapshot(), None
    snap.capture()
    try:
        frame = int(params.get("frame", sc.frame_current))
        sc.frame_set(frame)
        sc.render.engine, sc.render.use_compositing = "BLENDER_WORKBENCH", False
        _set_standard_view(sc)
        sc.display.shading.light, sc.display.shading.color_type = "STUDIO", "MATERIAL"
        _set_png(sc)
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        pts = [oi.matrix_world @ mathutils.Vector(c) for oi in depsgraph.object_instances if oi.object.type == "MESH" and oi.object.bound_box for c in oi.object.bound_box]
        if "target" in params:
            center = mathutils.Vector(params["target"])
        elif pts:
            center = mathutils.Vector((sum(p.x for p in pts) / len(pts), sum(p.y for p in pts) / len(pts), sum(p.z for p in pts) / len(pts)))
        else:
            center = mathutils.Vector((0.0, 0.0, 0.0))
        radius = max(max([(p - center).length for p in pts], default=2.0), 1.5)
        dist = radius * 3.0
        cam_data = bpy.data.cameras.new("_mcp_quad_cam_data")
        cam_data.type, cam_data.ortho_scale = "ORTHO", radius * 2.6
        temp_cam = bpy.data.objects.new("_mcp_quad_cam", cam_data)
        sc.collection.objects.link(temp_cam)
        active_cam_name = params.get("camera_name") or (sc.camera.name if sc.camera else None)
        active_cam = bpy.data.objects.get(active_cam_name) if active_cam_name else None
        views = [
            ("front", center + mathutils.Vector((0.0, -dist, 0.0))),
            ("side", center + mathutils.Vector((dist, 0.0, 0.0))),
            ("top", center + mathutils.Vector((0.0, 0.0, dist))),
            ("camera", None),
        ]
        part_paths = []
        with _without_camera_markers(sc):
            for vname, pos in views:
                if vname == "camera" and active_cam is not None and active_cam.type == "CAMERA":
                    sc.camera = active_cam
                else:
                    sc.camera = temp_cam
                    pos = center + mathutils.Vector((dist * 0.7, -dist * 0.7, dist * 0.5)) if pos is None else pos
                    temp_cam.location = pos
                    direction = (center - pos).normalized()
                    rot_q = mathutils.Euler((0.0, 0.0, 0.0), "XYZ").to_quaternion() if abs(direction.z) > 0.99 else direction.to_track_quat("-Z", "Y")
                    set_rotation_deg(temp_cam, [math.degrees(x) for x in rot_q.to_euler("XYZ")])
                    bpy.context.view_layer.update()
                out_p = parts_dir / f"{vname}.png"
                sc.render.filepath = str(out_p)
                bpy.ops.render.render(write_still=True)
                part_paths.append(str(out_p))
        return {"mode": "quad_view", "quad_part_paths": part_paths, "quad_output_path": str(out_dir / "quad_view.png"), "output_dir": str(out_dir)}
    finally:
        if temp_cam is not None and temp_cam.name in bpy.data.objects:
            cam_d = temp_cam.data
            bpy.data.objects.remove(temp_cam, do_unlink=True)
            if cam_d and cam_d.name in bpy.data.cameras:
                bpy.data.cameras.remove(cam_d)
        snap.restore()


def _render_single_lineart(sc, vl, cam_obj, frame: int, lineart_dir: Path, style: str = "fast_workbench", samples: int | None = None) -> str:
    lineart_dir.mkdir(parents=True, exist_ok=True)
    sc.frame_set(frame)
    sc.camera = cam_obj
    out_path = lineart_dir / f"lineart_{frame:04d}.png"
    _set_png(sc)
    _set_standard_view(sc)
    if style == "freestyle":
        orig = {
            "use_fs": sc.render.use_freestyle, "vl_fs": vl.use_freestyle,
            "as_pass": vl.freestyle_settings.as_render_pass, "comp": sc.render.use_compositing,
            "ng": sc.compositing_node_group, "samples": sc.eevee.taa_render_samples,
        }
        created_ls, created_style, ng = None, None, None
        before_styles = set(bpy.data.linestyles.keys())
        orig_ls_show = [(l, getattr(l, "show_render", True)) for l in vl.freestyle_settings.linesets]
        try:
            for l, _prev in orig_ls_show:
                if hasattr(l, "show_render"):
                    l.show_render = False
            sc.render.engine, sc.eevee.taa_render_samples = "BLENDER_EEVEE", max(1, int(samples or 4))
            sc.render.use_compositing, sc.render.use_freestyle, vl.use_freestyle = True, True, True
            vl.freestyle_settings.as_render_pass = True
            ls = vl.freestyle_settings.linesets.new("_mcp_lineset")
            created_ls = ls
            if hasattr(ls, "show_render"):
                ls.show_render = True
            if ls.linestyle is None:
                st = bpy.data.linestyles.new(f"_mcp_linestyle_{os.getpid()}_{frame}")
                ls.linestyle, created_style = st, st
            ls.linestyle.color, ls.linestyle.thickness, ls.linestyle.alpha = (0.0, 0.0, 0.0), 2.0, 1.0
            for flag in ("select_silhouette", "select_border", "select_crease", "select_external_contour"):
                setattr(ls, flag, True)
            with _compositor_pass(sc, f"_mcp_lineart_comp_{os.getpid()}_{frame}") as (ng, rl, g_out):
                ao = ng.nodes.new("CompositorNodeAlphaOver")
                ao.inputs["Background"].default_value = (1.0, 1.0, 1.0, 1.0)
                out_node = _add_png_output(ng, lineart_dir, "lineart_####", color_mode="RGBA", color_depth="8", socket_type="RGBA", save_as_render=True, view_transform="Standard")
                ng.links.new(rl.outputs["Freestyle"], ao.inputs["Foreground"])
                ng.links.new(ao.outputs["Image"], out_node.inputs[0])
                ng.links.new(ao.outputs["Image"], g_out.inputs["Image"])
                sc.render.filepath = str(lineart_dir / "_discard.png")
                bpy.ops.render.render(write_still=False)
        finally:
            sc.eevee.taa_render_samples = orig["samples"]
            if created_ls is not None and created_ls.name in vl.freestyle_settings.linesets:
                vl.freestyle_settings.linesets.remove(created_ls)
            for l, prev_show in orig_ls_show:
                try:
                    if hasattr(l, "show_render"):
                        l.show_render = prev_show
                except ReferenceError:
                    pass
            if created_style is not None and created_style.name in bpy.data.linestyles:
                bpy.data.linestyles.remove(created_style)
            for st_name in list(bpy.data.linestyles.keys()):
                if st_name not in before_styles and st_name in bpy.data.linestyles:
                    bpy.data.linestyles.remove(bpy.data.linestyles[st_name])
            sc.render.use_freestyle, vl.use_freestyle = orig["use_fs"], orig["vl_fs"]
            vl.freestyle_settings.as_render_pass = orig["as_pass"]
        return _locate_rendered_file(lineart_dir, "lineart", frame)

    sh = sc.display.shading
    names = ["light", "color_type", "single_color", "show_object_outline", "show_cavity", "background_type", "background_color", "cavity_type", "curvature_valley_factor", "curvature_ridge_factor", "cavity_valley_factor", "cavity_ridge_factor"]
    orig_sh = _snap_attrs(sh, names)
    orig = {"render_aa": getattr(sc.display, "render_aa", "8"), "film_transp": bool(sc.render.film_transparent), "world": sc.world}
    lineart_world = None
    try:
        lineart_world = bpy.data.worlds.new(f"_mcp_lineart_world_{os.getpid()}_{frame}")
        lineart_world.use_nodes = True
        bg = lineart_world.node_tree.nodes.get("Background")
        if bg is not None:
            bg.inputs["Color"].default_value, bg.inputs["Strength"].default_value = (1.0, 1.0, 1.0, 1.0), 1.0
        sc.render.engine, sc.render.use_compositing, sc.render.film_transparent, sc.world = "BLENDER_WORKBENCH", False, False, lineart_world
        if hasattr(sc.display, "render_aa"):
            sc.display.render_aa = "OFF"
        sh.light, sh.color_type, sh.single_color = "FLAT", "SINGLE", (1.0, 1.0, 1.0)
        sh.show_object_outline, sh.object_outline_color, sh.show_cavity = True, (0.0, 0.0, 0.0), True
        for name, value in (("cavity_type", "BOTH"), ("curvature_valley_factor", 2.0), ("curvature_ridge_factor", 2.0), ("cavity_valley_factor", 2.5), ("cavity_ridge_factor", 2.5)):
            if hasattr(sh, name):
                setattr(sh, name, value)
        sc.render.filepath = str(out_path)
        bpy.ops.render.render(write_still=True)
    finally:
        sc.world = orig["world"]
        if lineart_world is not None and lineart_world.name in bpy.data.worlds:
            bpy.data.worlds.remove(lineart_world)
        sc.render.film_transparent = orig["film_transp"]
        if hasattr(sc.display, "render_aa"):
            sc.display.render_aa = orig["render_aa"]
        _restore_attrs(sh, orig_sh)
    return str(out_path)


def _render_single_normal(sc, vl, cam_obj, frame: int, normal_dir: Path) -> str:
    normal_dir.mkdir(parents=True, exist_ok=True)
    sc.frame_set(frame)
    sc.camera = cam_obj
    orig = {"samples": sc.eevee.taa_render_samples, "dither": sc.render.dither_intensity, "override": vl.material_override, "world": sc.world, "comp": sc.render.use_compositing, "ng": sc.compositing_node_group, "film": bool(sc.render.film_transparent)}
    norm_mat = norm_world = ng = None
    try:
        sc.render.engine, sc.eevee.taa_render_samples = "BLENDER_EEVEE", 1
        sc.render.use_compositing, sc.render.film_transparent, sc.render.dither_intensity = True, False, 0.0
        sc.view_settings.view_transform, sc.view_settings.look, sc.view_settings.exposure, sc.view_settings.gamma = "Raw", "None", 0.0, 1.0
        norm_mat = bpy.data.materials.new(f"_mcp_normal_override_{os.getpid()}_{frame}")
        norm_mat.use_nodes = True
        nt = norm_mat.node_tree
        nt.nodes.clear()
        geo, vt = nt.nodes.new("ShaderNodeNewGeometry"), nt.nodes.new("ShaderNodeVectorTransform")
        vt.vector_type, vt.convert_from, vt.convert_to = "NORMAL", "WORLD", "CAMERA"
        mul = nt.nodes.new("ShaderNodeVectorMath")
        mul.operation, mul.inputs[1].default_value = "MULTIPLY", (1.0, 1.0, -1.0)
        scale = nt.nodes.new("ShaderNodeVectorMath")
        scale.operation, scale.inputs["Scale"].default_value = "SCALE", 0.5
        add = nt.nodes.new("ShaderNodeVectorMath")
        add.operation, add.inputs[1].default_value = "ADD", (0.5, 0.5, 0.5)
        em, m_out = nt.nodes.new("ShaderNodeEmission"), nt.nodes.new("ShaderNodeOutputMaterial")
        em.inputs["Strength"].default_value = 1.0
        for src, dst in ((geo.outputs["Normal"], vt.inputs["Vector"]), (vt.outputs["Vector"], mul.inputs[0]), (mul.outputs["Vector"], scale.inputs[0]), (scale.outputs["Vector"], add.inputs[0]), (add.outputs["Vector"], em.inputs["Color"]), (em.outputs["Emission"], m_out.inputs["Surface"])):
            nt.links.new(src, dst)
        norm_world = bpy.data.worlds.new(f"_mcp_normal_world_{os.getpid()}_{frame}")
        norm_world.use_nodes = True
        bg = norm_world.node_tree.nodes.get("Background")
        if bg is not None:
            bg.inputs["Color"].default_value, bg.inputs["Strength"].default_value = (0.5, 0.5, 1.0, 1.0), 1.0
        vl.material_override, sc.world = norm_mat, norm_world
        with _compositor_pass(sc, f"_mcp_norm_comp_{os.getpid()}_{frame}") as (ng, rl, g_out):
            out_node = _add_png_output(ng, normal_dir, "normal_####", color_mode="RGBA", color_depth="8", socket_type="RGBA", save_as_render=True, view_transform="Raw", linear_cs="Non-Color")
            ng.links.new(rl.outputs["Image"], out_node.inputs[0])
            ng.links.new(rl.outputs["Image"], g_out.inputs["Image"])
            sc.render.filepath = str(normal_dir / "_discard.png")
            bpy.ops.render.render(write_still=False)
    finally:
        vl.material_override, sc.world = orig["override"], orig["world"]
        sc.eevee.taa_render_samples, sc.render.dither_intensity = orig["samples"], orig["dither"]
        sc.render.film_transparent = orig["film"]
        if norm_mat is not None and norm_mat.name in bpy.data.materials:
            bpy.data.materials.remove(norm_mat)
        if norm_world is not None and norm_world.name in bpy.data.worlds:
            bpy.data.worlds.remove(norm_world)
    return _locate_rendered_file(normal_dir, "normal", frame)


def _render_single_clay(sc, cam_obj, frame: int, clay_dir: Path) -> str:
    clay_dir.mkdir(parents=True, exist_ok=True)
    sc.frame_set(frame)
    sc.camera = cam_obj
    sh = sc.display.shading
    orig_sh = _snap_attrs(sh, ["light", "color_type", "single_color", "show_object_outline", "show_cavity", "cavity_type"])
    orig_film = bool(sc.render.film_transparent)
    try:
        sc.render.engine, sc.render.use_compositing, sc.render.film_transparent = "BLENDER_WORKBENCH", False, False
        _set_standard_view(sc)
        sh.light, sh.color_type, sh.single_color = "STUDIO", "SINGLE", (0.72, 0.70, 0.68)
        sh.show_object_outline, sh.show_cavity = False, True
        if hasattr(sh, "cavity_type"):
            sh.cavity_type = "BOTH"
        _set_png(sc)
        out_path = clay_dir / f"clay_{frame:04d}.png"
        sc.render.filepath = str(out_path)
        bpy.ops.render.render(write_still=True)
    finally:
        sc.render.film_transparent = orig_film
        _restore_attrs(sh, orig_sh)
    return str(out_path)


def _collect_mesh_ids_from_collection(col, visited: set) -> list[str]:
    if col is None or col.name in visited:
        return []
    visited.add(col.name)
    out = []
    for o in col.all_objects:
        if o.type == "MESH":
            out.append(o.name)
        elif o.type == "EMPTY" and o.instance_type == "COLLECTION" and o.instance_collection is not None:
            out.extend(_collect_mesh_ids_from_collection(o.instance_collection, visited))
    return out


def _collect_group_crypto_ids(targets: list[str]) -> tuple[list[str], list[str]]:
    obj_ids, asset_ids, visited_cols = set(), set(), set()

    def _add_obj_tree(o):
        if o is None:
            return
        if o.type == "EMPTY" and o.instance_type == "COLLECTION" and o.instance_collection is not None:
            asset_ids.add(o.name)
            obj_ids.update(_collect_mesh_ids_from_collection(o.instance_collection, visited_cols))
        else:
            obj_ids.add(o.name)
            asset_ids.add(o.name)
            if o.type == "ARMATURE":
                obj_ids.update(_self_collection_mesh_names(o))
        for child in o.children_recursive:
            if child.type == "EMPTY" and child.instance_type == "COLLECTION" and child.instance_collection is not None:
                asset_ids.add(child.name)
                obj_ids.update(_collect_mesh_ids_from_collection(child.instance_collection, visited_cols))
            else:
                obj_ids.add(child.name)

    for raw_t in targets:
        t = str(raw_t)
        if t in bpy.data.objects:
            _add_obj_tree(bpy.data.objects[t])
        elif t in bpy.data.collections:
            for co in bpy.data.collections[t].all_objects:
                _add_obj_tree(co)
        else:
            rig_obj, char_col = bpy.data.objects.get(f"{t}_Rig"), bpy.data.collections.get(f"Char_{t}")
            if rig_obj is not None:
                _add_obj_tree(rig_obj)
            if char_col is not None:
                for co in char_col.all_objects:
                    _add_obj_tree(co)
    return sorted(obj_ids), sorted(asset_ids)


def _is_hidden_from_render(obj, sc, vl=None) -> bool:
    if obj is None or bool(obj.hide_render):
        return True
    root_col = sc.collection
    root_lc = vl.layer_collection if vl is not None else None
    found_visible = False

    def walk(col, lc, path):
        nonlocal found_visible
        if found_visible:
            return
        if bool(getattr(col, "hide_render", False)):
            return
        if lc is not None and bool(getattr(lc, "exclude", False)):
            return
        if col.objects.get(obj.name) is not None:
            found_visible = True
            return
        child_lcs = {}
        if lc is not None:
            for child_lc in lc.children:
                child_col = getattr(child_lc, "collection", None)
                if child_col is not None:
                    child_lcs[child_col.name] = child_lc
        next_path = path | {col.name}
        for child in col.children:
            if child.name in path:
                continue
            walk(child, child_lcs.get(child.name), next_path)

    walk(root_col, root_lc, set())
    return not found_visible


def _discover_in_frame_characters(sc, cam_obj, depsgraph, vl=None) -> list[dict]:
    chars = []
    for arm in sc.objects:
        if arm.type != "ARMATURE" or _is_hidden_from_render(arm, sc, vl):
            continue
        pdata = _extract_skeleton_2d(arm, cam_obj, "coco18", depsgraph)
        if pdata["in_frame_ratio"] <= 0.0:
            raw_data = _extract_skeleton_2d(arm, cam_obj, "raw", depsgraph)
            if raw_data["in_frame_ratio"] > 0.0:
                pdata = raw_data
        if pdata["in_frame_ratio"] > 0.0:
            grp = arm.name[:-4] if arm.name.endswith("_Rig") and len(arm.name) > 4 else arm.name
            chars.append({"armature": arm.name, "group": sanitize_name(grp), "avg_depth": pdata["avg_depth"], "in_frame_ratio": pdata["in_frame_ratio"], "bbox_2d": pdata["bbox_2d"]})
    chars.sort(key=lambda c: c["avg_depth"])
    return chars


def _render_silhouette_masks(sc, vl, cam_obj, frame: int, masks_root: Path, mask_groups: dict | None, samples: int | None, mask_mode: str = "auto", auto_in_frame_characters: bool = True) -> tuple[dict[str, str], list[dict]]:
    sc.frame_set(frame)
    sc.camera = cam_obj
    bpy.context.view_layer.update()
    depsgraph = bpy.context.evaluated_depsgraph_get()
    in_frame_chars = _discover_in_frame_characters(sc, cam_obj, depsgraph, vl)
    resolved, seen_safe, used_disp = [], set(), set()
    if mask_groups:
        for grp_name, raw_targets in mask_groups.items():
            safe = sanitize_name(grp_name)
            safe_key = safe.lower()
            if safe_key in seen_safe:
                raise BridgeError("INVALID_PARAMS", f"Duplicate sanitized mask group '{safe}'")
            seen_safe.add(safe_key)
            targets = [str(x) for x in raw_targets] if isinstance(raw_targets, (list, tuple)) else [str(raw_targets)]
            resolved.append((str(grp_name), safe, targets))
    elif mask_groups is None and auto_in_frame_characters:
        for ch in in_frame_chars:
            base_disp = ch["group"]
            disp = base_disp if base_disp not in used_disp else ch["armature"]
            idx_d = 2
            while disp in used_disp:
                disp, idx_d = f"{ch['armature']}_{idx_d}", idx_d + 1
            used_disp.add(disp)
            safe_base = sanitize_name(disp)
            safe, idx_s = safe_base, 2
            while safe.lower() in seen_safe:
                safe, idx_s = f"{safe_base}_{idx_s}", idx_s + 1
            seen_safe.add(safe.lower())
            ch["_disp_name"] = disp
            resolved.append((disp, safe, [ch["armature"]]))
    if not resolved:
        return {}, []
    use_obj_pass, use_asset_pass = mask_mode in ("auto", "object"), mask_mode in ("auto", "asset")
    masks_root.mkdir(parents=True, exist_ok=True)
    orig = {"co": vl.use_pass_cryptomatte_object, "ca": vl.use_pass_cryptomatte_asset, "samples": sc.eevee.taa_render_samples, "dither": sc.render.dither_intensity}
    grp_dirs = {}
    try:
        sc.render.engine, sc.eevee.taa_render_samples = "BLENDER_EEVEE", max(1, int(samples or 4))
        sc.render.dither_intensity = 0.0
        vl.use_pass_cryptomatte_object, vl.use_pass_cryptomatte_asset = use_obj_pass, use_asset_pass
        with _compositor_pass(sc, f"_mcp_mask_comp_{os.getpid()}_{frame}") as (ng, rl, g_out):
            ng.links.new(rl.outputs["Image"], g_out.inputs["Image"])
            for disp_name, safe_name, targets in resolved:
                obj_ids, asset_ids = _collect_group_crypto_ids(targets)
                sockets = []
                if use_obj_pass and obj_ids:
                    cr = ng.nodes.new("CompositorNodeCryptomatteV2")
                    cr.source, cr.scene, cr.layer_name, cr.matte_id = "RENDER", sc, f"{vl.name}.CryptoObject", ",".join(obj_ids)
                    sockets.append(cr.outputs["Matte"])
                if use_asset_pass and asset_ids:
                    cr = ng.nodes.new("CompositorNodeCryptomatteV2")
                    cr.source, cr.scene, cr.layer_name, cr.matte_id = "RENDER", sc, f"{vl.name}.CryptoAsset", ",".join(asset_ids)
                    sockets.append(cr.outputs["Matte"])
                if len(sockets) == 2:
                    mmax = ng.nodes.new("ShaderNodeMath")
                    mmax.operation = "MAXIMUM"
                    ng.links.new(sockets[0], mmax.inputs[0])
                    ng.links.new(sockets[1], mmax.inputs[1])
                    matte_sock = mmax.outputs[0]
                elif len(sockets) == 1:
                    matte_sock = sockets[0]
                else:
                    blank = ng.nodes.new("ShaderNodeValue")
                    blank.outputs[0].default_value = 0.0
                    matte_sock = blank.outputs[0]
                grp_dir = masks_root / safe_name
                grp_dir.mkdir(parents=True, exist_ok=True)
                grp_dirs[disp_name] = grp_dir
                out_node = _add_png_output(ng, grp_dir, "mask_####", color_mode="BW", color_depth="8", socket_type="FLOAT", save_as_render=False)
                ng.links.new(matte_sock, out_node.inputs[0])
            sc.render.filepath = str(masks_root / "_discard.png")
            bpy.ops.render.render(write_still=False)
    finally:
        vl.use_pass_cryptomatte_object, vl.use_pass_cryptomatte_asset = orig["co"], orig["ca"]
        sc.eevee.taa_render_samples, sc.render.dither_intensity = orig["samples"], orig["dither"]
    out_paths = {disp: _locate_rendered_file(gdir, "mask", frame) for disp, gdir in grp_dirs.items()}
    clean_chars = []
    for ch in in_frame_chars:
        dname = ch.pop("_disp_name", ch["group"])
        if dname in out_paths:
            ch["mask_path"] = out_paths[dname]
        elif ch["armature"] in out_paths:
            ch["mask_path"] = out_paths[ch["armature"]]
        clean_chars.append(ch)
    return out_paths, clean_chars


def _render_frame_passes(sc, vl, cam_obj, frame: int, passes: list[str], out_dir: Path, depth_range: tuple[float, float], openpose_fmt: str, orig_engine: str, samples: int | None, orig_world, orig_view: dict, lineart_style: str = "fast_workbench", mask_groups: dict | None = None, mask_mode: str = "auto", auto_in_frame_characters: bool = True) -> dict:
    with _without_camera_markers(sc):
        sc.frame_set(frame)
        sc.camera = cam_obj
        sc.world = orig_world
        bpy.context.view_layer.update()
        depsgraph = bpy.context.evaluated_depsgraph_get()
        w, h = _effective_resolution(sc)
        intr = _camera_intrinsics(cam_obj, w, h)
        traj_entry = {"frame": frame, "matrix_world": [[float(c) for c in row] for row in cam_obj.matrix_world], **intr}
        frame_files, people_summary, op_payload = {}, [], None
        if "beauty" in passes:
            frame_files["beauty"] = _render_single_beauty(sc, cam_obj, frame, out_dir / "beauty", orig_engine, samples, orig_view)
        if "depth" in passes:
            frame_files["depth"] = _render_single_depth(sc, vl, cam_obj, frame, out_dir / "depth", depth_range[0], depth_range[1], samples, orig_engine=orig_engine)
        if "lineart" in passes:
            frame_files["lineart"] = _render_single_lineart(sc, vl, cam_obj, frame, out_dir / "lineart", style=lineart_style, samples=samples)
        if "normal" in passes:
            frame_files["normal"] = _render_single_normal(sc, vl, cam_obj, frame, out_dir / "normal")
        if "clay" in passes:
            frame_files["clay"] = _render_single_clay(sc, cam_obj, frame, out_dir / "clay")
        if "silhouette_mask" in passes:
            mask_map, mask_chars = _render_silhouette_masks(sc, vl, cam_obj, frame, out_dir / "masks", mask_groups, samples, mask_mode=mask_mode, auto_in_frame_characters=auto_in_frame_characters)
            frame_files["silhouette_mask"] = mask_map
            if not people_summary:
                people_summary = [{k: v for k, v in ch.items() if k != "group"} for ch in mask_chars]
        if "openpose" in passes:
            sc.frame_set(frame)
            sc.camera = cam_obj
            bpy.context.view_layer.update()
            depsgraph = bpy.context.evaluated_depsgraph_get()
            people = []
            for arm in [o for o in sc.objects if o.type == "ARMATURE" and not _is_hidden_from_render(o, sc, vl)]:
                pdata = _extract_skeleton_2d(arm, cam_obj, openpose_fmt, depsgraph)
                if pdata["in_frame_ratio"] > 0.0:
                    people.append(pdata)
            people.sort(key=lambda p: p["avg_depth"])
            op_dir = out_dir / "openpose"
            op_dir.mkdir(parents=True, exist_ok=True)
            op_json, op_png = op_dir / f"openpose_{frame:04d}.json", op_dir / f"openpose_{frame:04d}.png"
            with open(op_json, "w", encoding="utf-8") as fh:
                json.dump({"frame": frame, "width": w, "height": h, "format": openpose_fmt, "people": people}, fh, indent=2)
            frame_files["openpose"], frame_files["openpose_json"] = str(op_png), str(op_json)
            existing_masks = {c["armature"]: c["mask_path"] for c in people_summary if "mask_path" in c}
            people_summary = [{"armature": p["armature"], "avg_depth": p["avg_depth"], "in_frame_ratio": p["in_frame_ratio"], "bbox_2d": p["bbox_2d"], **({"mask_path": existing_masks[p["armature"]]} if p["armature"] in existing_masks else {})} for p in people]
            op_payload = {"frame": frame, "width": w, "height": h, "format": openpose_fmt, "out_png": str(op_png), "people": people}
        if not people_summary:
            arms = [o for o in sc.objects if o.type == "ARMATURE" and not _is_hidden_from_render(o, sc, vl)]
            if arms:
                sc.frame_set(frame)
                sc.camera = cam_obj
                bpy.context.view_layer.update()
                depsgraph = bpy.context.evaluated_depsgraph_get()
                people = []
                for arm in arms:
                    pdata = _extract_skeleton_2d(arm, cam_obj, openpose_fmt, depsgraph)
                    if pdata["in_frame_ratio"] > 0.0:
                        people.append(pdata)
                people.sort(key=lambda p: p["avg_depth"])
                people_summary = [
                    {"armature": p["armature"], "avg_depth": p["avg_depth"], "in_frame_ratio": p["in_frame_ratio"], "bbox_2d": p["bbox_2d"]}
                    for p in people
                ]
        return {"frame_files": frame_files, "traj": traj_entry, "people_summary": people_summary, "openpose_frame": op_payload}


def _validate_columns(raw) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or not 1 <= raw <= 256:
        raise BridgeError("INVALID_PARAMS", "'columns' must be an integer in 1..=256")
    return int(raw)


def _plan_storyboard(sc, params: dict) -> tuple[int, list]:
    columns = _validate_columns(params["columns"] if "columns" in params else 3)
    raw_cuts = params.get("cuts")
    if "cuts" in params and not isinstance(raw_cuts, list):
        raise BridgeError("INVALID_PARAMS", "'cuts' must be an array")
    if "camera_name" in params and not isinstance(params["camera_name"], str):
        raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
    if "frame" in params:
        _opt_int(params, "frame", sc.frame_current, lo=-1_048_574, hi=1_048_574)
    if "stamp_font_size" in params:
        _opt_int(params, "stamp_font_size", 24, lo=4, hi=256)
    if isinstance(raw_cuts, list):
        for idx, cut in enumerate(raw_cuts):
            if not isinstance(cut, dict):
                raise BridgeError("INVALID_PARAMS", f"cuts[{idx}] must be an object")
            if "frame" in cut:
                _opt_int(cut, "frame", sc.frame_current, lo=-1_048_574, hi=1_048_574)
            for key in ("camera", "camera_name"):
                if key in cut and not isinstance(cut[key], str):
                    raise BridgeError("INVALID_PARAMS", f"cuts[{idx}].{key} must be a string")
    cuts = list(raw_cuts) if isinstance(raw_cuts, list) and raw_cuts else _load_mcp_cuts(sc)
    if not cuts:
        cuts = [{
            "name": str(params.get("cut_name") or "Cut_1"),
            "frame": int(params.get("frame", sc.frame_current)),
            "camera": params.get("camera_name") or (sc.camera.name if sc.camera else None),
            "note": str(params.get("note", "")),
        }]
    plan = []
    fallback_obj = None
    if params.get("camera_name"):
        fallback_obj = _get_object(params["camera_name"])
        if fallback_obj.type != "CAMERA":
            raise BridgeError("INVALID_PARAMS", f"Object '{fallback_obj.name}' is not a CAMERA")
    for idx, cut in enumerate(cuts):
        f = int(cut.get("frame", sc.frame_current))
        cname_cam = cut.get("camera") or cut.get("camera_name")
        if cname_cam:
            cobj = bpy.data.objects.get(cname_cam)
            if cobj is None:
                if fallback_obj is not None:
                    cobj = fallback_obj
                else:
                    raise BridgeError("NOT_FOUND", f"Storyboard cut {idx + 1} references missing camera '{cname_cam}'")
            elif cobj.type != "CAMERA":
                raise BridgeError("INVALID_PARAMS", f"Storyboard cut {idx + 1} has no valid camera")
        else:
            cobj = fallback_obj if fallback_obj is not None else sc.camera
            if cobj is None or cobj.type != "CAMERA":
                raise BridgeError("INVALID_PARAMS", f"Storyboard cut {idx + 1} has no valid camera")
        plan.append((idx, cut, f, cobj))
    return columns, plan


def _render_storyboard_parts(sc, params: dict, out_dir: Path, preplanned=None) -> dict:
    columns, plan = preplanned if preplanned is not None else _plan_storyboard(sc, params)
    parts_dir = out_dir / "storyboard_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    snap = SceneStateSnapshot()
    snap.capture()
    try:
        sc.render.engine, sc.render.use_compositing, sc.render.use_sequencer = str(params.get("engine", "BLENDER_WORKBENCH")), False, False
        _set_standard_view(sc)
        sc.display.shading.light, sc.display.shading.color_type = "STUDIO", "MATERIAL"
        _set_png(sc)
        sc.render.use_stamp = sc.render.use_stamp_frame = sc.render.use_stamp_camera = sc.render.use_stamp_note = True
        sc.render.use_stamp_marker = sc.render.use_stamp_filename = sc.render.use_stamp_time = sc.render.use_stamp_date = sc.render.use_stamp_render_time = sc.render.use_stamp_scene = False
        sc.render.stamp_font_size = _opt_int(params, "stamp_font_size", 24, lo=4, hi=256)
        sc.render.stamp_foreground, sc.render.stamp_background = (1.0, 1.0, 1.0, 1.0), (0.0, 0.0, 0.0, 0.75)
        part_paths, rendered_cuts = [], []
        with _without_camera_markers(sc):
            for idx, cut, f, cobj in plan:
                sc.frame_set(f)
                sc.camera = cobj
                cname, cnote = str(cut.get("name", f"Cut_{idx + 1}")), str(cut.get("note", ""))
                sc.render.stamp_note_text = f"{cname} | {cnote}" if cnote else cname
                fp = parts_dir / f"cut_{idx + 1:03d}_{_format_blender_frame(f)}.png"
                sc.render.filepath = str(fp)
                bpy.ops.render.render(write_still=True)
                part_paths.append(str(fp))
                rendered_cuts.append({"name": cname, "frame": f, "camera": cobj.name, "note": cnote, "path": str(fp)})
        return {"mode": "storyboard", "output_dir": str(out_dir), "storyboard_part_paths": part_paths, "storyboard_output_path": str(out_dir / "storyboard.png"), "cuts": rendered_cuts, "columns": columns, "return_image": _opt_bool(params, "return_image", True)}
    finally:
        snap.restore()


def _resolve_cut_camera_plan(sc, frames: list[int], explicit_cam_name: str | None, mode_label: str) -> dict[int, str]:
    cuts = _load_mcp_cuts(sc)
    fallback_cam_name = sc.camera.name if sc.camera and sc.camera.type == "CAMERA" else None

    def _resolve_cut_cam_name(frame_num: int):
        if explicit_cam_name:
            return explicit_cam_name
        active = None
        active_frame = None
        for c in cuts:
            cf, cn = int(c.get("frame", 1)), c.get("camera")
            if cf <= frame_num and cn and (active_frame is None or cf >= active_frame):
                active, active_frame = c, cf
        if active is not None:
            cn = active.get("camera")
            cobj = bpy.data.objects.get(cn)
            if cobj is None or cobj.type != "CAMERA":
                raise BridgeError(
                    "NOT_FOUND",
                    f"Cut '{active.get('name')}' at frame {active_frame} references missing camera '{cn}'",
                )
            return cn
        return fallback_cam_name if fallback_cam_name and fallback_cam_name in bpy.data.objects else None

    cam_plan = {f: _resolve_cut_cam_name(f) for f in frames}
    missing_frames = [f for f in frames if cam_plan[f] is None]
    if missing_frames:
        raise BridgeError(
            "NOT_FOUND",
            f"No active or cut camera for {mode_label} frame(s) {missing_frames[:10]}",
            details={"frames_without_camera": missing_frames},
        )
    return cam_plan


def _plan_mock_video(sc, params: dict) -> tuple[list[int], dict[int, str]]:
    frames = _validate_render_frame_range(sc, params, "Empty frame range for mock_video")
    explicit_cam_name = params.get("camera_name")
    if "camera_name" in params and not isinstance(explicit_cam_name, str):
        raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
    if explicit_cam_name:
        cam_obj = _get_object(explicit_cam_name)
        if cam_obj.type != "CAMERA":
            raise BridgeError("INVALID_PARAMS", f"Object '{explicit_cam_name}' is not a CAMERA")
    return frames, _resolve_cut_camera_plan(sc, frames, explicit_cam_name, "mock_video")


def _start_mock_video_job(bridge, sc, params: dict, out_dir: Path, owner_request_id: str | None = None, preplanned=None) -> dict:
    frames, cam_plan = preplanned if preplanned is not None else _plan_mock_video(sc, params)
    chunk_frames = max(1, int(params.get("chunk_frames", 4)))
    engine = str(params.get("engine", "BLENDER_WORKBENCH"))
    frames_dir, mp4_path = out_dir / "mock_frames", out_dir / "mock_video.mp4"
    frames_dir.mkdir(parents=True, exist_ok=True)
    mv_state = {"frames": frames, "idx": 0, "frame_paths": [], "progress": {"stage": "frames", "done": 0, "total": len(frames)}, "public_result": None}

    def _mock_tick(st):
        i = st["idx"]
        if i < len(st["frames"]):
            end_i = min(len(st["frames"]), i + chunk_frames)
            sc.render.engine, sc.render.use_sequencer, sc.render.use_compositing, sc.render.use_stamp = engine, False, False, False
            _set_standard_view(sc)
            sc.display.shading.light, sc.display.shading.color_type = "STUDIO", "MATERIAL"
            _set_png(sc)
            with _without_camera_markers(sc):
                for seq_i in range(i, end_i):
                    f = st["frames"][seq_i]
                    sc.frame_set(f)
                    sc.camera = bpy.data.objects[cam_plan[f]]
                    fp = frames_dir / f"frame_{seq_i + 1:04d}.png"
                    sc.render.filepath = str(fp)
                    bpy.ops.render.render(write_still=True)
                    st["frame_paths"].append(str(fp))
            st["idx"] = end_i
            st["progress"] = {"stage": "frames", "done": end_i, "total": len(st["frames"])}
            if end_i < len(st["frames"]):
                return False
            st["progress"] = {"stage": "encode_vse_pending", "done": len(st["frames"]), "total": len(st["frames"])}
            return False
        st["progress"] = {"stage": "encode_vse", "done": len(st["frames"]), "total": len(st["frames"])}
        se = sc.sequence_editor or sc.sequence_editor_create()
        created_strip, muted_strips = None, []
        try:
            for existing_s in se.strips:
                if not existing_s.mute:
                    existing_s.mute = True
                    muted_strips.append(existing_s)
            created_strip = se.strips.new_image(name="_mcp_mock_strip", filepath=st["frame_paths"][0], channel=1, frame_start=1)
            for fp in st["frame_paths"][1:]:
                created_strip.elements.append(os.path.basename(fp))
            sc.frame_start, sc.frame_end, sc.frame_current = 1, len(st["frame_paths"]), 1
            sc.render.use_sequencer, sc.render.use_compositing, sc.render.use_stamp = True, False, False
            sc.render.image_settings.media_type, sc.render.image_settings.file_format = "VIDEO", "FFMPEG"
            sc.render.ffmpeg.format, sc.render.ffmpeg.codec, sc.render.ffmpeg.audio_codec = "MPEG4", "H264", "NONE"
            sc.render.filepath = str(mp4_path)
            bpy.ops.render.render(animation=True)
        finally:
            if created_strip is not None and created_strip.name in se.strips:
                se.strips.remove(created_strip)
            for existing_s in muted_strips:
                try:
                    existing_s.mute = False
                except ReferenceError:
                    pass
            sc.render.image_settings.media_type, sc.render.image_settings.file_format = "IMAGE", "PNG"
            sc.render.use_sequencer = False
        st["public_result"] = {"mode": "mock_video", "output_dir": str(out_dir), "mp4_path": str(mp4_path), "frame_count": len(st["frame_paths"]), "frames_dir": str(frames_dir)}
        return True

    job_id = bridge.start_test_job("render_mock_video", mv_state, _mock_tick, owner_request_id=owner_request_id)
    return {"mode": "mock_video", "job_id": job_id, "status": "running", "frames": len(frames), "output_dir": str(out_dir)}


def _validate_render_frame_range(sc, params: dict, empty_message: str) -> list[int]:
    f_start = (
        _opt_int(params, "frame_start", sc.frame_start, lo=-1_048_574, hi=1_048_574)
        if "frame_start" in params
        else int(sc.frame_start)
    )
    f_end = (
        _opt_int(params, "frame_end", sc.frame_end, lo=-1_048_574, hi=1_048_574)
        if "frame_end" in params
        else int(sc.frame_end)
    )
    f_step = _opt_int(params, "frame_step", 1, lo=1, hi=1_048_574) if "frame_step" in params else 1
    frames = list(range(f_start, f_end + 1, f_step))
    if not frames:
        raise BridgeError("INVALID_PARAMS", empty_message)
    return frames


def _resolve_render_camera(sc, params: dict):
    if "camera_name" in params and not isinstance(params["camera_name"], str):
        raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
    cam_name = params.get("camera_name")
    cam_obj = _get_object(cam_name) if cam_name else sc.camera
    if cam_obj is None or cam_obj.type != "CAMERA":
        raise BridgeError("NOT_FOUND", "No valid camera found for render_capture")
    return cam_obj


def handle_render_capture(bridge, params: dict):
    raw_mode = params.get("mode", "camera")
    if not isinstance(raw_mode, str) or raw_mode not in _RENDER_MODES:
        raise BridgeError("INVALID_PARAMS", f"Invalid render_capture mode '{raw_mode}'")
    mode = raw_mode
    if mode in ("job_status", "job_cancel", "job_force_release"):
        raise BridgeError("INVALID_PARAMS", f"Job control mode '{mode}' must be routed through the bridge transport")
    return_image = _opt_bool(params, "return_image", True)
    raw_passes = params.get("passes", ["beauty"] if mode in ("camera", "sequence") else [])
    if not isinstance(raw_passes, list) or any(not isinstance(p, str) for p in raw_passes):
        raise BridgeError("INVALID_PARAMS", "'passes' must be an array of strings")
    passes = list(raw_passes)
    lineart_style = params.get("lineart_style", "fast_workbench")
    if lineart_style not in _LINEART_STYLES:
        raise BridgeError("INVALID_PARAMS", "'lineart_style' must be fast_workbench or freestyle")
    openpose_fmt = params.get("openpose_format", "COCO18")
    if openpose_fmt not in _OPENPOSE_FORMATS:
        raise BridgeError("INVALID_PARAMS", "'openpose_format' must be one of RAW|COCO18|BODY25")
    if mode == "storyboard" and "columns" in params:
        _validate_columns(params["columns"])
    owner_request_id = _optional_request_id(params.get("_mcp_request_id"), "_mcp_request_id")
    mask_groups = params["mask_groups"] if "mask_groups" in params else None
    if "mask_groups" in params and not isinstance(mask_groups, dict):
        raise BridgeError("INVALID_PARAMS", "mask_groups must be an object mapping group names to target lists")
    raw_mask_mode = params.get("mask_mode", "auto")
    if not isinstance(raw_mask_mode, str) or raw_mask_mode not in ("auto", "object", "asset"):
        raise BridgeError("INVALID_PARAMS", f"Invalid mask_mode '{raw_mask_mode}'")
    mask_mode = raw_mask_mode
    auto_in_frame_characters = _opt_bool(params, "auto_in_frame_characters", True)
    if "engine" in params:
        engine = params["engine"]
        if not isinstance(engine, str) or engine not in ("BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"):
            raise BridgeError("INVALID_PARAMS", "'engine' must be one of BLENDER_WORKBENCH|BLENDER_EEVEE|CYCLES")
    samples = _opt_int(params, "samples", 0, lo=1) if "samples" in params else None
    raw_depth = params.get("depth_range")
    if "depth_range" in params:
        _validate_depth_range(params["depth_range"])
    if "ttl_seconds" in params:
        _finite_number(params["ttl_seconds"], "ttl_seconds", 0.0)
    for p in passes:
        if p not in ("beauty", "depth", "openpose", "lineart", "normal", "clay", "silhouette_mask"):
            raise BridgeError("INVALID_PARAMS", f"Unknown render pass '{p}'")
    passes = list(dict.fromkeys(passes))
    if "output_dir" in params:
        raw_dir = params["output_dir"]
        if not isinstance(raw_dir, str) or not raw_dir:
            raise BridgeError("INVALID_PARAMS", "Path must be a non-empty string")
    else:
        raw_dir = str(Path(tempfile.gettempdir()) / "blender_mcp_renders" / f"shot_{int(time.time())}")
    out_dir = validate_safe_path(raw_dir)
    sc, vl = bpy.context.scene, bpy.context.view_layer
    if mode in ("camera", "sequence") and "openpose" in passes:
        eff_w, eff_h = _effective_resolution(sc)
        if eff_w * eff_h > _MAX_CANVAS_PIXELS:
            raise BridgeError(
                "INVALID_PARAMS",
                f"Canvas {eff_w}x{eff_h} exceeds maximum allowed pixel count {_MAX_CANVAS_PIXELS}",
            )
    pre_cam = None
    explicit_cam_name = None
    sb_plan = None
    mv_plan = None
    seq_frames = None
    seq_cam_plan = None
    if mode == "quad_view":
        if "target" in params:
            _vec3_param(params["target"], "target")
        if "frame" in params:
            _opt_int(params, "frame", sc.frame_current, lo=-1_048_574, hi=1_048_574)
        if "camera_name" in params and not isinstance(params["camera_name"], str):
            raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
        if params.get("camera_name"):
            qcam = _get_object(params["camera_name"])
            if qcam.type != "CAMERA":
                raise BridgeError("INVALID_PARAMS", f"Object '{qcam.name}' is not a CAMERA")
    elif mode == "storyboard":
        sb_plan = _plan_storyboard(sc, params)
    elif mode == "mock_video":
        mv_plan = _plan_mock_video(sc, params)
    elif mode == "sequence":
        if "camera_name" in params and not isinstance(params["camera_name"], str):
            raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
        explicit_cam_name = params.get("camera_name")
        if explicit_cam_name:
            pre_cam = _resolve_render_camera(sc, params)
        seq_frames = _validate_render_frame_range(sc, params, "Sequence frame range is empty")
        seq_cam_plan = _resolve_cut_camera_plan(sc, seq_frames, explicit_cam_name, "sequence")
        if pre_cam is None:
            pre_cam = bpy.data.objects[seq_cam_plan[seq_frames[0]]]
    else:
        if "camera_name" in params and not isinstance(params["camera_name"], str):
            raise BridgeError("INVALID_PARAMS", "'camera_name' must be a string")
        explicit_cam_name = params.get("camera_name")
        if explicit_cam_name:
            pre_cam = _resolve_render_camera(sc, params)
        if "frame" in params:
            _opt_int(params, "frame", sc.frame_current, lo=-1_048_574, hi=1_048_574)
    if out_dir.exists() and not out_dir.is_dir():
        raise BridgeError("CONFLICT", f"output_dir '{out_dir}' exists and is not a directory")
    out_dir.mkdir(parents=True, exist_ok=True)
    if mode == "quad_view":
        return _render_quad_view_parts(sc, params, out_dir)
    if mode == "storyboard":
        return _render_storyboard_parts(sc, params, out_dir, preplanned=sb_plan)
    if mode == "mock_video":
        return _start_mock_video_job(bridge, sc, params, out_dir, owner_request_id, preplanned=mv_plan)
    cam_obj = pre_cam
    if mode == "camera":
        frame = _opt_int(params, "frame", sc.frame_current)
        snap = SceneStateSnapshot()
        snap.capture()
        orig_engine, orig_world, orig_view = sc.render.engine, sc.world, _view_state(sc)
        render_engine = params.get("engine") or orig_engine
        try:
            sc.frame_set(frame)
            if explicit_cam_name:
                cam_obj = pre_cam
            else:
                cam_obj = sc.camera
                if cam_obj is None or cam_obj.type != "CAMERA":
                    raise BridgeError("NOT_FOUND", "No valid camera found for render_capture")
            sc.camera = cam_obj
            bpy.context.view_layer.update()
            dr = _depth_range(cam_obj, raw_depth)
            step_res = _render_frame_passes(sc, vl, cam_obj, frame, passes, out_dir, dr, openpose_fmt, render_engine, samples, orig_world, orig_view, lineart_style=lineart_style, mask_groups=mask_groups, mask_mode=mask_mode, auto_in_frame_characters=auto_in_frame_characters)
            w, h = _effective_resolution(sc)
            passes_manifest = {p: [step_res["frame_files"][p]] for p in passes if p in step_res["frame_files"]}
            manifest = {"camera_name": cam_obj.name, "cut_name": params.get("cut_name"), "fps": sc.render.fps, "resolution": [w, h], "frame_range": [frame, frame], "depth_range": [dr[0], dr[1]], "characters": step_res["people_summary"], "camera_trajectory": [step_res["traj"]], "passes": passes_manifest}
            manifest_path = _write_shot_manifest(out_dir, manifest)
            files = step_res["frame_files"]
            primary_preview = next((files.get(k) for k in ("beauty", "lineart", "clay", "normal", "depth", "openpose") if files.get(k)), None)
            if not primary_preview:
                mask_map = files.get("silhouette_mask")
                if isinstance(mask_map, dict) and len(mask_map) == 1:
                    mask_path = next(iter(mask_map.values()))
                    if isinstance(mask_path, str) and mask_path:
                        primary_preview = mask_path
            return {"mode": "camera", "output_dir": str(out_dir), "manifest_path": str(manifest_path), "files": files, "depth_range": [dr[0], dr[1]], "openpose_frames": [step_res["openpose_frame"]] if step_res["openpose_frame"] else [], "preview_image_path": primary_preview, "return_image": return_image}
        finally:
            snap.restore()
    if mode == "sequence":
        frames = seq_frames
        bpy.context.view_layer.update()
        auto_depth = "depth" in passes and raw_depth is None
        dr = None if auto_depth else _depth_range(cam_obj, raw_depth)
        orig_engine, orig_world, orig_view = sc.render.engine, sc.world, _view_state(sc)
        render_engine = params.get("engine") or orig_engine
        w, h = _effective_resolution(sc)
        seq_state = {"frames": frames, "idx": 0, "cam_plan": seq_cam_plan, "cameras_used": [], "passes_manifest": {p: [] for p in passes}, "trajectory": [], "chars_by_name": {}, "openpose_frames": [], "depth_range": None, "progress": {"done": 0, "total": len(frames)}, "public_result": None}

        def _seq_tick(st):
            i = st["idx"]
            if i < len(st["frames"]):
                f = st["frames"][i]
                frame_cam = bpy.data.objects[st["cam_plan"][f]]
                if auto_depth:
                    sc.frame_set(f)
                    sc.camera = frame_cam
                    bpy.context.view_layer.update()
                    frame_dr = _depth_range(frame_cam, None)
                else:
                    frame_dr = dr
                res_f = _render_frame_passes(sc, vl, frame_cam, f, passes, out_dir, frame_dr, openpose_fmt, render_engine, samples, orig_world, orig_view, lineart_style=lineart_style, mask_groups=mask_groups, mask_mode=mask_mode, auto_in_frame_characters=auto_in_frame_characters)
                res_f["traj"]["camera"] = frame_cam.name
                res_f["traj"]["depth_range"] = [frame_dr[0], frame_dr[1]]
                if st["depth_range"] is None:
                    st["depth_range"] = [frame_dr[0], frame_dr[1]]
                else:
                    st["depth_range"] = [min(st["depth_range"][0], frame_dr[0]), max(st["depth_range"][1], frame_dr[1])]
                if frame_cam.name not in st["cameras_used"]:
                    st["cameras_used"].append(frame_cam.name)
                for p in passes:
                    if p in res_f["frame_files"]:
                        st["passes_manifest"][p].append(res_f["frame_files"][p])
                st["trajectory"].append(res_f["traj"])
                for ch in res_f["people_summary"]:
                    st["chars_by_name"][ch["armature"]] = ch
                if res_f["openpose_frame"]:
                    st["openpose_frames"].append(res_f["openpose_frame"])
                st["idx"] = i + 1
                st["progress"] = {"done": i + 1, "total": len(st["frames"]), "last_frame": f}
            if st["idx"] >= len(st["frames"]):
                manifest = {"camera_name": cam_obj.name, "cut_name": params.get("cut_name"), "fps": sc.render.fps, "resolution": [w, h], "frame_range": [frames[0], frames[-1]], "depth_range": st["depth_range"], "characters": sorted(st["chars_by_name"].values(), key=lambda c: c["avg_depth"]), "camera_trajectory": st["trajectory"], "cut_cameras": {str(f): st["cam_plan"][f] for f in frames}, "cameras_used": list(st["cameras_used"]), "passes": st["passes_manifest"]}
                manifest_path = _write_shot_manifest(out_dir, manifest)
                st["public_result"] = {"mode": "sequence", "output_dir": str(out_dir), "manifest_path": str(manifest_path), "passes": st["passes_manifest"], "openpose_frames": st["openpose_frames"]}
                return True
            return False

        job_id = bridge.start_test_job("render_sequence", seq_state, _seq_tick, owner_request_id=owner_request_id)
        return {"mode": "sequence", "job_id": job_id, "status": "running", "frames": len(frames), "output_dir": str(out_dir)}
    raise BridgeError("INVALID_PARAMS", f"Invalid render_capture mode '{mode}'")
