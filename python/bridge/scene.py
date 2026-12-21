import json
import math
import os
from pathlib import Path

import bpy
import mathutils

from .errors import BridgeError
from . import platform_compat
from .security import sanitize_name, validate_safe_blend_path, validate_safe_path
from .common import (
    _UUID_RE, _collection_contains_armature, _collection_world_aabb, _finite_number,
    _inspect_world_bounds, _library_abspath, _link_object_collection, _object_instances_armature,
    _opt_bool, _opt_int, _require_str, _same_file, _vec3_param,
)


def _configure_cycles_gpu() -> list[str]:
    sc = bpy.context.scene
    backends = platform_compat.cycles_gpu_backends()
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        for backend in backends:
            try:
                prefs.compute_device_type = backend
                prefs.get_devices()
                if any(d.type != "CPU" for d in prefs.devices):
                    for d in prefs.devices:
                        d.use = True
                    sc.cycles.device = "GPU"
                    return []
            except Exception:
                continue
        sc.cycles.device = "CPU"
        return [
            f"Cycles GPU unavailable ({'/'.join(backends)} not found); fell back to CPU"
        ]
    except Exception as exc:
        sc.cycles.device = "CPU"
        return [f"Cycles GPU probe failed ({exc}); fell back to CPU"]


_ASSET_FORMAT_EXT = {"glb": ".glb", "gltf": ".gltf", "fbx": ".fbx", "obj": ".obj"}
_VIDEO_PRESETS = {"youtube_720p": (1280, 720), "youtube_1080p": (1920, 1080), "shorts_720p": (720, 1280), "wan_480p": (832, 480)}
_RENDER_AA_VALUES = ("OFF", "FXAA", "5", "8", "11", "16", "32")


def _resolve_asset_format(params: dict, path: Path):
    ext = path.suffix.lower()
    mapped = next((f for f, e in _ASSET_FORMAT_EXT.items() if e == ext), None)
    if "format" not in params:
        return mapped
    raw = params["format"]
    if not isinstance(raw, str):
        raise BridgeError("INVALID_PARAMS", "'format' must be a string")
    req = raw.strip().lower()
    if req not in _ASSET_FORMAT_EXT:
        raise BridgeError("INVALID_PARAMS", f"Unsupported asset format '{req}': expected one of glb, gltf, fbx, obj")
    if req != mapped:
        raise BridgeError("INVALID_PARAMS", f"Asset format '{req}' does not match file extension '{ext}'")
    return req


def _closure_ids(objs) -> list:
    ids = []
    for o in objs:
        ids.append(o)
        if o.data is not None:
            ids.append(o.data)
        if o.instance_collection is not None:
            ids.append(o.instance_collection)
        ids.extend(s.material for s in o.material_slots if s.material is not None)
    return ids


def _asset_snapshot(col):
    ad = col.asset_data
    return {
        "offset": tuple(col.instance_offset),
        "fake": col.use_fake_user,
        "asset": None if ad is None else {
            "description": ad.description,
            "author": ad.author,
            "catalog_id": ad.catalog_id,
            "tags": [t.name for t in ad.tags],
        },
    }


def _restore_asset_snapshot(col, snap):
    asset = snap["asset"]
    if asset is None:
        if col.asset_data is not None:
            col.asset_clear()
    else:
        ad = col.asset_data
        if ad is not None:
            ad.description, ad.author, ad.catalog_id = asset["description"], asset["author"], asset["catalog_id"]
            for t in list(ad.tags):
                ad.tags.remove(t)
            for tn in asset["tags"]:
                ad.tags.new(tn, skip_if_exists=True)
    col.instance_offset = snap["offset"]
    col.use_fake_user = snap["fake"]


def _validate_asset_params(params: dict):
    for key in ("overwrite", "mark_asset", "compress"):
        if key in params and not isinstance(params[key], bool):
            raise BridgeError("INVALID_PARAMS", f"'{key}' must be a boolean")
    pivot = params["pivot"] if "pivot" in params else None
    if "pivot" in params and pivot not in ("bottom_center", "center", "origin", "keep"):
        raise BridgeError("INVALID_PARAMS", f"Unknown pivot '{pivot}'")
    if "pivot" in params and "instance_offset" in params:
        raise BridgeError("INVALID_PARAMS", "'pivot' and 'instance_offset' are mutually exclusive")
    mark_asset = _opt_bool(params, "mark_asset", True)
    desc = params["asset_description"] if "asset_description" in params else None
    author = params["asset_author"] if "asset_author" in params else None
    tags_raw = params["asset_tags"] if "asset_tags" in params else None
    catalog = params["asset_catalog_id"] if "asset_catalog_id" in params else None
    if any(k in params for k in ("asset_description", "asset_author", "asset_tags", "asset_catalog_id")) and not mark_asset:
        raise BridgeError("INVALID_PARAMS", "asset metadata requires mark_asset=true")
    if "asset_description" in params and (not isinstance(desc, str) or len(desc.encode("utf-8")) > 4096):
        raise BridgeError("INVALID_PARAMS", "'asset_description' must be a string of at most 4096 bytes")
    if "asset_author" in params and (not isinstance(author, str) or len(author.encode("utf-8")) > 255):
        raise BridgeError("INVALID_PARAMS", "'asset_author' must be a string of at most 255 bytes")
    if "asset_catalog_id" in params and (not isinstance(catalog, str) or not _UUID_RE.match(catalog)):
        raise BridgeError("INVALID_PARAMS", "'asset_catalog_id' must be a canonical UUID")
    tags = []
    if "asset_tags" in params:
        if not isinstance(tags_raw, list) or len(tags_raw) > 32:
            raise BridgeError("INVALID_PARAMS", "'asset_tags' must be an array of at most 32 strings")
        for t in tags_raw:
            if not isinstance(t, str):
                raise BridgeError("INVALID_PARAMS", "'asset_tags' entries must be strings")
            t = t.strip()
            if not t or len(t.encode("utf-8")) > 63:
                raise BridgeError("INVALID_PARAMS", "asset tag must be 1..=63 UTF-8 bytes")
            if t not in tags:
                tags.append(t)
    return pivot or "bottom_center", mark_asset, tags, desc, author, catalog


def _save_asset_blend(params: dict):
    warnings = []
    cname = params.get("collection")
    if not isinstance(cname, str) or not cname:
        raise BridgeError("INVALID_PARAMS", "'collection' must be a non-empty string")
    pivot, mark_asset, tags, desc, author, catalog = _validate_asset_params(params)
    overwrite, compress = _opt_bool(params, "overwrite", False), _opt_bool(params, "compress", True)
    explicit_offset = _vec3_param(params["instance_offset"], "instance_offset") if "instance_offset" in params else None

    locals_ = [c for c in bpy.data.collections if c.name == cname and c.library is None]
    if not locals_:
        if any(c.name == cname for c in bpy.data.collections):
            raise BridgeError("INVALID_PARAMS", f"Collection '{cname}' is linked; only local collections can be saved")
        raise BridgeError("NOT_FOUND", f"Collection '{cname}' not found")
    col = locals_[0]
    target = validate_safe_blend_path(params.get("filepath"), for_write=True)
    if _same_file(target, bpy.data.filepath):
        raise BridgeError("INVALID_PARAMS", "Refusing to overwrite the currently open main .blend file")
    if target.is_dir():
        raise BridgeError("INVALID_PARAMS", f"Target '{target}' is a directory")
    existed = target.exists()
    if existed and not overwrite:
        raise BridgeError("ALREADY_EXISTS", f"File '{target}' exists; pass overwrite=true")
    temp_marker = Path(str(target) + "@")
    temp_preexisted = temp_marker.exists()
    objs = list(col.all_objects)
    if not objs:
        raise BridgeError("INVALID_PARAMS", f"collection has no objects: '{cname}'")
    lib_deps = sorted({_library_abspath(i.library) for i in _closure_ids(objs) if getattr(i, "library", None) is not None})

    bpy.context.view_layer.update()
    if explicit_offset is not None:
        offset = explicit_offset
    elif pivot == "keep":
        offset = [float(v) for v in col.instance_offset]
    elif pivot == "origin":
        offset = [0.0, 0.0, 0.0]
    else:
        aabb = _collection_world_aabb(col, bpy.context.evaluated_depsgraph_get())
        if aabb is not None:
            lo, hi = aabb
        else:
            pts = [o.matrix_world.translation.copy() for o in objs]
            lo = mathutils.Vector([min(p[i] for p in pts) for i in range(3)])
            hi = mathutils.Vector([max(p[i] for p in pts) for i in range(3)])
        if pivot == "center":
            offset = [float((lo[i] + hi[i]) * 0.5) for i in range(3)]
        else:
            offset = [float((lo.x + hi.x) * 0.5), float((lo.y + hi.y) * 0.5), float(lo.z)]

    snap = _asset_snapshot(col)
    asset_info = {"marked": False}
    try:
        col.instance_offset = offset
        if mark_asset:
            if col.asset_data is None:
                col.asset_mark()
            ad = col.asset_data
            if desc is not None:
                ad.description = desc
            if author is not None:
                ad.author = author
            if catalog is not None:
                ad.catalog_id = catalog
            for t in tags:
                ad.tags.new(t, skip_if_exists=True)
        elif col.asset_data is not None:
            warnings.append("collection_already_marked")
        if col.asset_data is not None:
            ad = col.asset_data
            asset_info = {
                "marked": True, "tags": [t.name for t in ad.tags], "catalog_id": ad.catalog_id,
                "description": ad.description, "author": ad.author,
            }
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            bpy.data.libraries.write(str(target), {col}, path_remap="RELATIVE_ALL", fake_user=True, compress=compress)
        except OSError as e:
            try:
                if not temp_preexisted and temp_marker.exists():
                    temp_marker.unlink()
            except OSError:
                pass
            raise BridgeError("IO_ERROR", str(e))
    finally:
        if mark_asset:
            _restore_asset_snapshot(col, snap)
        else:
            col.instance_offset = snap["offset"]
            col.use_fake_user = snap["fake"]

    if not target.is_file():
        raise BridgeError("IO_ERROR", "write reported success but target is not a file")
    try:
        with bpy.data.libraries.load(str(target), link=False) as (df, _dt):
            file_contents = {k: sorted(getattr(df, k)) for k in ("collections", "objects", "meshes", "materials", "images", "armatures", "actions")}
    except (OSError, RuntimeError) as e:
        raise BridgeError("IO_ERROR", f"readback failed: {e}")

    obj_names = {o.name for o in objs}
    external = sorted(set(file_contents["objects"]) - obj_names)
    if external:
        warnings.append("external_dependencies")
    tdrive = os.path.normcase(os.path.splitdrive(str(target))[0])
    for iname in file_contents["images"]:
        img = bpy.data.images.get(iname)
        if img is None or img.library is not None or not img.filepath or img.packed_file is not None:
            continue
        idrive = os.path.normcase(os.path.splitdrive(os.path.abspath(bpy.path.abspath(img.filepath)))[0])
        if idrive != tdrive:
            warnings.append(f"absolute_path_remains:{iname}")
    if any(_same_file(target, lib.filepath) for lib in bpy.data.libraries):
        warnings.append("target_is_loaded_library")
    if lib_deps:
        warnings.append("linked_library_dependencies")
    if _collection_contains_armature(col):
        warnings.append("armature_in_asset")
    return {
        "filepath": str(target), "collection": col.name, "instance_offset": [float(v) for v in offset],
        "overwritten": existed, "objects": sorted(obj_names), "file_contents": file_contents,
        "external_dependencies": external, "library_dependencies": lib_deps, "asset": asset_info, "warnings": warnings,
    }


def handle_scene_read(_bridge, params: dict):
    sc = bpy.context.scene
    out = {
        "name": sc.name, "frame_start": sc.frame_start, "frame_end": sc.frame_end,
        "frame_current": sc.frame_current, "fps": sc.render.fps, "fps_base": sc.render.fps_base,
        "render_engine": sc.render.engine,
        "resolution": [sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage],
        "camera": sc.camera.name if sc.camera else None, "view_transform": sc.view_settings.view_transform,
        "world": sc.world.name if sc.world else None,
        "mcp_cuts": json.loads(sc["mcp_cuts"]) if "mcp_cuts" in sc else [],
    }
    if _opt_bool(params, "include_collections", True):
        out["collections"] = [{"name": c.name, "objects": [o.name for o in c.objects]} for c in bpy.data.collections]
    if _opt_bool(params, "include_objects", True):
        out["objects"] = [{"name": o.name, "type": o.type, "location": [float(v) for v in o.location]} for o in sc.objects]
    if _opt_bool(params, "include_materials", True):
        out["materials"] = [m.name for m in bpy.data.materials]
    return out


def _load_verified_hdri(hp):
    try:
        img = bpy.data.images.load(str(hp), check_existing=False)
    except Exception as exc:
        raise BridgeError("INVALID_PARAMS", f"Unreadable HDRI image '{hp}': {exc}") from exc
    if img.size[0] <= 0 or img.size[1] <= 0 or not img.has_data:
        try:
            bpy.data.images.remove(img)
        except Exception:
            pass
        raise BridgeError("INVALID_PARAMS", f"HDRI image '{hp}' could not be decoded")
    return img


def _preflight_hdri_image(params: dict):
    if "world_hdri_path" not in params:
        return None
    hp = validate_safe_path(params["world_hdri_path"])
    return _load_verified_hdri(hp)


def _new_world_bg(sc, strength: float):
    if sc.world is None:
        sc.world = bpy.data.worlds.new("World")
    sc.world.use_nodes = True
    nt = sc.world.node_tree
    nt.nodes.clear()
    out_w = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    bg.inputs["Strength"].default_value = strength
    return nt, out_w, bg


def _validate_update_settings(params: dict):
    if "world_sky" in params and not isinstance(params["world_sky"], bool):
        raise BridgeError("INVALID_PARAMS", "world_sky must be a boolean")
    if "use_denoising" in params and not isinstance(params["use_denoising"], bool):
        raise BridgeError("INVALID_PARAMS", "use_denoising must be a boolean")
    if "render_engine" in params:
        engine = params["render_engine"]
        if not isinstance(engine, str) or engine not in ("BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"):
            raise BridgeError("INVALID_PARAMS", "'render_engine' must be one of BLENDER_WORKBENCH|BLENDER_EEVEE|CYCLES")
    if "samples" in params:
        _opt_int(params, "samples", 1, lo=1)
    for key in ("resolution_x", "resolution_y"):
        if key in params:
            _opt_int(params, key, 1, lo=4, hi=65536)
    if "resolution_percentage" in params:
        _opt_int(params, "resolution_percentage", 100, lo=1, hi=1000)
    if "hdri_rotation_z_deg" in params:
        _finite_number(params["hdri_rotation_z_deg"], "hdri_rotation_z_deg")
    if "world_hdri_path" in params:
        hp = validate_safe_path(params["world_hdri_path"])
        if not hp.is_file():
            raise BridgeError("NOT_FOUND", f"HDRI image file not found: {hp}")
    sky_type = str(params.get("sky_type", "MULTIPLE_SCATTERING")).upper()
    if sky_type not in ("SINGLE_SCATTERING", "MULTIPLE_SCATTERING", "PREETHAM", "HOSEK_WILKIE"):
        raise BridgeError("INVALID_PARAMS", f"Unknown sky_type '{sky_type}'")
    for key, lo, hi in (("sun_elevation_deg", -90.0, 90.0), ("sun_rotation_deg", -360.0, 360.0), ("world_strength", 0.0, 100.0), ("hdri_strength", 0.0, 100.0)):
        if key in params:
            _finite_number(params[key], key, lo, hi)
    if "world_color" in params:
        raw = params["world_color"]
        if not isinstance(raw, list) or len(raw) != 3:
            raise BridgeError("INVALID_PARAMS", "world_color must be [r, g, b] with numbers in 0..1")
        for v in raw:
            _finite_number(v, "world_color", 0.0, 1.0)
    for key in ("view_transform", "look"):
        if key in params and not isinstance(params[key], str):
            raise BridgeError("INVALID_PARAMS", f"{key} must be a string")
    if "exposure" in params:
        _finite_number(params["exposure"], "exposure", -10.0, 10.0)
    if "video_preset" in params:
        vp = params["video_preset"]
        if not isinstance(vp, str) or vp not in _VIDEO_PRESETS:
            raise BridgeError("INVALID_PARAMS", f"Unknown video_preset '{vp}'")
    if "render_aa" in params:
        ra = params["render_aa"]
        if not isinstance(ra, str) or ra.upper() not in _RENDER_AA_VALUES:
            raise BridgeError("INVALID_PARAMS", "'render_aa' must be one of OFF|FXAA|5|8|11|16|32")
    return sky_type


def _apply_color_management(sc, params):
    vs = sc.view_settings
    if "view_transform" in params or "look" in params:
        old_vt, old_look = vs.view_transform, vs.look
        try:
            if "view_transform" in params:
                vs.view_transform = params["view_transform"]
            if "look" in params:
                vs.look = params["look"]
        except Exception as exc:
            vs.view_transform, vs.look = old_vt, old_look
            raise BridgeError("INVALID_PARAMS", f"Invalid color management setting: {exc}")
    if "exposure" in params:
        vs.exposure = float(params["exposure"])


def _apply_render_settings(sc, params, warnings):
    engine_explicit = "render_engine" in params
    if engine_explicit:
        sc.render.engine = str(params["render_engine"])
    if sc.render.engine == "BLENDER_WORKBENCH":
        if "render_aa" in params or engine_explicit:
            aa = str(params.get("render_aa", "8")).upper()
            if aa in _RENDER_AA_VALUES:
                sc.display.render_aa = aa
    elif sc.render.engine == "CYCLES":
        if engine_explicit:
            warnings.extend(_configure_cycles_gpu())
        if "samples" in params:
            sc.cycles.samples = int(params["samples"])
    elif sc.render.engine == "BLENDER_EEVEE" and "samples" in params:
        sc.eevee.taa_render_samples = int(params["samples"])
    if "use_denoising" in params and hasattr(sc, "cycles") and hasattr(sc.cycles, "use_denoising"):
        sc.cycles.use_denoising = bool(params["use_denoising"])
    if "video_preset" in params:
        vp = params["video_preset"]
        if not isinstance(vp, str) or vp not in _VIDEO_PRESETS:
            raise BridgeError("INVALID_PARAMS", f"Unknown video_preset '{vp}'")
        sc.render.resolution_x, sc.render.resolution_y = _VIDEO_PRESETS[vp]
    if "resolution_x" in params:
        sc.render.resolution_x = int(params["resolution_x"])
    if "resolution_y" in params:
        sc.render.resolution_y = int(params["resolution_y"])
    if "resolution_percentage" in params:
        sc.render.resolution_percentage = int(params["resolution_percentage"])
    if sc.render.resolution_x % 16 != 0 or sc.render.resolution_y % 16 != 0:
        warnings.append(f"Resolution {sc.render.resolution_x}x{sc.render.resolution_y} is not divisible by 16 for ComfyUI video models")


def _apply_world_settings(sc, params, sky_type, hdri_image=None):
    world_strength = float(params.get("world_strength", params.get("hdri_strength", 1.0)))
    if "world_hdri_path" in params:
        hp = validate_safe_path(params["world_hdri_path"])
        if not hp.is_file():
            raise BridgeError("NOT_FOUND", f"HDRI image file not found: {hp}")
        img = hdri_image if hdri_image is not None else _load_verified_hdri(hp)
        nt, out_w, bg = _new_world_bg(sc, world_strength)
        env = nt.nodes.new("ShaderNodeTexEnvironment")
        env.image = img
        mapping = nt.nodes.new("ShaderNodeMapping")
        rotation_z = _finite_number(params.get("hdri_rotation_z_deg", 0.0), "hdri_rotation_z_deg")
        mapping.inputs["Rotation"].default_value = (0.0, 0.0, math.radians(rotation_z))
        tc = nt.nodes.new("ShaderNodeTexCoord")
        nt.links.new(tc.outputs["Generated"], mapping.inputs["Vector"])
        nt.links.new(mapping.outputs["Vector"], env.inputs["Vector"])
        nt.links.new(env.outputs["Color"], bg.inputs["Color"])
        nt.links.new(bg.outputs["Background"], out_w.inputs["Surface"])
        return "hdri"
    if _opt_bool(params, "world_sky", False):
        nt, out_w, bg = _new_world_bg(sc, world_strength)
        sky = nt.nodes.new("ShaderNodeTexSky")
        sky.sky_type = sky_type
        sky.sun_elevation = math.radians(float(params.get("sun_elevation_deg", 27.0)))
        sky.sun_rotation = math.radians(float(params.get("sun_rotation_deg", 140.0)))
        if hasattr(sky, "sun_disc"):
            sky.sun_disc = True
        nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
        nt.links.new(bg.outputs["Background"], out_w.inputs["Surface"])
        return "sky"
    if "world_color" in params or "world_strength" in params:
        if sc.world is None:
            sc.world = bpy.data.worlds.new("World")
        sc.world.use_nodes = True
        nt = sc.world.node_tree
        if "world_color" in params:
            nt, out_w, bg = _new_world_bg(sc, world_strength)
            bg.inputs["Color"].default_value = (*[float(v) for v in params["world_color"]], 1.0)
            nt.links.new(bg.outputs["Background"], out_w.inputs["Surface"])
            return "color"
        bg = next((n for n in nt.nodes if n.type == "BACKGROUND"), None)
        if bg is None:
            out_w = next((n for n in nt.nodes if n.type == "OUTPUT_WORLD"), None) or nt.nodes.new("ShaderNodeOutputWorld")
            bg = nt.nodes.new("ShaderNodeBackground")
            nt.links.new(bg.outputs["Background"], out_w.inputs["Surface"])
        bg.inputs["Strength"].default_value = world_strength
        return "strength"
    return None


_PENDING_UI_TIMER = None
_PENDING_PANEL_CATS: list[str | None] = []


def _iter_view3d_entries():
    wm = getattr(bpy.context, "window_manager", None)
    windows = list(getattr(wm, "windows", ())) if wm is not None else []
    if not windows:
        for data_wm in getattr(bpy.data, "window_managers", ()):
            windows.extend(getattr(data_wm, "windows", ()))
    if windows:
        for win in windows:
            scr = getattr(win, "screen", None)
            if scr is None:
                continue
            for area in scr.areas:
                if area.type == "VIEW_3D":
                    yield win, scr, area
        return
    scr = getattr(bpy.context, "screen", None)
    if scr is not None:
        for area in scr.areas:
            if area.type == "VIEW_3D":
                yield None, scr, area


def _clear_pending_view3d_ui_timer() -> None:
    global _PENDING_UI_TIMER, _PENDING_PANEL_CATS
    if _PENDING_UI_TIMER is not None:
        try:
            if bpy.app.timers.is_registered(_PENDING_UI_TIMER):
                bpy.app.timers.unregister(_PENDING_UI_TIMER)
        except (ValueError, RuntimeError):
            pass
        _PENDING_UI_TIMER = None
    _PENDING_PANEL_CATS = []


def _snapshot_view3d_ui() -> list[tuple[bool, str | None]]:
    global _PENDING_UI_TIMER, _PENDING_PANEL_CATS
    if _PENDING_UI_TIMER is not None:
        try:
            timer_alive = bool(bpy.app.timers.is_registered(_PENDING_UI_TIMER))
        except (ValueError, RuntimeError):
            timer_alive = False
        if not timer_alive:
            _PENDING_UI_TIMER = None
            _PENDING_PANEL_CATS = []
    state: list[tuple[bool, str | None]] = []
    for idx, (_win, _scr, area) in enumerate(_iter_view3d_entries()):
        space = getattr(area.spaces, "active", None)
        show_ui = bool(getattr(space, "show_region_ui", False)) if space is not None else False
        cat: str | None = None
        for region in area.regions:
            if region.type == "UI":
                raw_cat = getattr(region, "active_panel_category", None)
                if isinstance(raw_cat, str) and raw_cat and raw_cat != "UNSUPPORTED":
                    cat = raw_cat
                break
        # If a rapid back-to-back new_scene arrives before the deferred category timer ran,
        # keep the pending category rather than losing it to the transient reset state.
        if idx < len(_PENDING_PANEL_CATS) and _PENDING_PANEL_CATS[idx]:
            cat = _PENDING_PANEL_CATS[idx]
        state.append((show_ui, cat))
    return state


def _restore_view3d_ui(snapshot: list[tuple[bool, str | None]]) -> None:
    global _PENDING_UI_TIMER, _PENDING_PANEL_CATS
    _clear_pending_view3d_ui_timer()

    if not snapshot:
        return
    for (win, scr, area), (show_ui, cat) in zip(_iter_view3d_entries(), snapshot):
        space = getattr(area.spaces, "active", None)
        ui_region = next((r for r in area.regions if r.type == "UI"), None)

        def _apply():
            if space is not None and hasattr(space, "show_region_ui") and bool(space.show_region_ui) != show_ui:
                space.show_region_ui = show_ui
            if cat and ui_region is not None and hasattr(ui_region, "active_panel_category"):
                try:
                    ui_region.active_panel_category = cat
                except (AttributeError, TypeError, ValueError):
                    pass
            area.tag_redraw()

        # Setting show_region_ui inside bpy.app.timers requires a valid window context in GUI mode;
        # without temp_override(window=...), ED_region_visibility_change_update dereferences NULL window.
        try:
            if win is not None and scr is not None:
                override_kw = {"window": win, "screen": scr, "area": area}
                if ui_region is not None:
                    override_kw["region"] = ui_region
                with bpy.context.temp_override(**override_kw):
                    _apply()
            elif bpy.app.background:
                _apply()
        except (AttributeError, TypeError, ValueError, RuntimeError, ReferenceError):
            pass

    # After read_homefile, Blender repopulates sidebar panel categories on the first GUI draw pass;
    # re-apply the saved active_panel_category on the next timer tick so the user's tab stays selected.
    saved_cats = [cat for _show, cat in snapshot]
    if not bpy.app.background and any(saved_cats):
        _PENDING_PANEL_CATS = list(saved_cats)

        def _reapply_panel_categories():
            global _PENDING_UI_TIMER, _PENDING_PANEL_CATS
            try:
                for (win, scr, area), cat in zip(_iter_view3d_entries(), saved_cats):
                    if not cat or win is None or scr is None:
                        continue
                    ui_region = next((r for r in area.regions if r.type == "UI"), None)
                    if ui_region is None or not hasattr(ui_region, "active_panel_category"):
                        continue
                    try:
                        with bpy.context.temp_override(window=win, screen=scr, area=area, region=ui_region):
                            ui_region.active_panel_category = cat
                            area.tag_redraw()
                    except (AttributeError, TypeError, ValueError, RuntimeError, ReferenceError):
                        pass
            finally:
                _PENDING_UI_TIMER = None
                _PENDING_PANEL_CATS = []
            return None

        _PENDING_UI_TIMER = _reapply_panel_categories
        bpy.app.timers.register(_reapply_panel_categories, first_interval=0.05)


def _require_existing_blend(raw_path: str) -> Path:
    p = validate_safe_blend_path(raw_path)
    if not p.is_file():
        raise BridgeError("NOT_FOUND", f"Blend file not found: {p}")
    return p


def handle_scene_manage(_bridge, params: dict):
    action = params.get("action")
    sc = bpy.context.scene
    if action == "save_asset_blend":
        return _save_asset_blend(params)
    if action == "new_scene":
        use_empty = _opt_bool(params, "use_empty", True)
        ui_snap = _snapshot_view3d_ui()
        bpy.ops.wm.read_homefile(use_empty=use_empty, load_ui=False, use_factory_startup=True)
        _restore_view3d_ui(ui_snap)
        return {"new_scene": True, "objects": len(bpy.data.objects)}
    if action == "open_file":
        p = _require_existing_blend(params["filepath"])
        use_scripts = _opt_bool(params, "use_scripts", False)
        _clear_pending_view3d_ui_timer()
        bpy.ops.wm.open_mainfile(filepath=str(p), load_ui=False, use_scripts=use_scripts)
        return {"opened": str(p), "use_scripts": use_scripts}
    if action == "save_file":
        p = validate_safe_blend_path(params["filepath"], for_write=True)
        if "compress" in params and "use_save_compress" in params:
            compress_flag = _opt_bool(params, "compress", True)
            legacy_compress = _opt_bool(params, "use_save_compress", True)
            if compress_flag != legacy_compress:
                raise BridgeError("INVALID_PARAMS", "Conflicting values for 'compress' and 'use_save_compress'")
            compress = compress_flag
        elif "compress" in params:
            compress = _opt_bool(params, "compress", True)
        else:
            compress = _opt_bool(params, "use_save_compress", True)
        p.parent.mkdir(parents=True, exist_ok=True)
        bpy.ops.wm.save_as_mainfile(filepath=str(p), compress=compress)
        return {"saved": str(p)}
    if action == "update_settings":
        sky_type = _validate_update_settings(params)
        hdri_image = _preflight_hdri_image(params)
        _apply_color_management(sc, params)
        warnings = []
        _apply_render_settings(sc, params, warnings)
        world_mode = _apply_world_settings(sc, params, sky_type, hdri_image)
        vs = sc.view_settings
        out = {
            "render_engine": sc.render.engine, "resolution": [sc.render.resolution_x, sc.render.resolution_y],
            "world_mode": world_mode, "view_transform": vs.view_transform, "look": vs.look,
            "exposure": float(vs.exposure), "warnings": warnings,
        }
        if hasattr(sc, "cycles") and hasattr(sc.cycles, "use_denoising"):
            out["use_denoising"] = bool(sc.cycles.use_denoising)
        return out
    if action == "list_blend_contents":
        p = _require_existing_blend(params["filepath"])
        with bpy.data.libraries.load(str(p), link=False) as (df, _dt):
            return {"collections": list(df.collections), "objects": list(df.objects), "materials": list(df.materials)}
    if action in ("append_blend", "link_blend"):
        p = _require_existing_blend(params["filepath"])
        req_cols, req_objs = list(params.get("collections", [])), list(params.get("objects", []))
        with bpy.data.libraries.load(str(p), link=False) as (df, _dt):
            available_cols, available_objs = set(df.collections), set(df.objects)
        missing_cols = [c for c in req_cols if c not in available_cols]
        missing_objs = [o for o in req_objs if o not in available_objs]
        if missing_cols or missing_objs:
            missing_parts = []
            if missing_cols:
                missing_parts.append(f"collection(s): {', '.join(missing_cols)}")
            if missing_objs:
                missing_parts.append(f"object(s): {', '.join(missing_objs)}")
            raise BridgeError("NOT_FOUND", f"Blend file '{p}' is missing requested {'; '.join(missing_parts)}")
        if action == "append_blend":
            with bpy.data.libraries.load(str(p), link=False) as (df, dt):
                dt.collections = [c for c in df.collections if c in req_cols]
                dt.objects = [o for o in df.objects if o in req_objs]
            appended = []
            for col in dt.collections:
                if col and col.name not in sc.collection.children:
                    col.name = sanitize_name(col.name)
                    sc.collection.children.link(col)
                    appended.append(col.name)
                    for ob in col.all_objects:
                        ob.name = sanitize_name(ob.name)
            for ob in dt.objects:
                if ob and ob.name not in sc.collection.objects:
                    ob.name = sanitize_name(ob.name)
                    sc.collection.objects.link(ob)
                    appended.append(ob.name)
            return {"appended": appended}
        existing_obj_ptrs = {o.as_pointer() for o in bpy.data.objects}
        existing_col_ptrs = {c.as_pointer() for c in bpy.data.collections}
        with bpy.data.libraries.load(str(p), link=True) as (df, dt):
            dt.collections = [c for c in df.collections if c in req_cols]
            dt.objects = [o for o in df.objects if o in req_objs]
        if any(c and _collection_contains_armature(c) for c in dt.collections) or any(o and _object_instances_armature(o) for o in dt.objects):
            for o in list(bpy.data.objects):
                if o.as_pointer() not in existing_obj_ptrs and o.library is not None:
                    bpy.data.objects.remove(o, do_unlink=True)
            for c in list(bpy.data.collections):
                if c.as_pointer() not in existing_col_ptrs and c.library is not None:
                    bpy.data.collections.remove(c)
            raise BridgeError("UNSUPPORTED", "LINKED instancing of ARMATURE collections/objects is forbidden; use append_blend")
        linked = []
        for col in dt.collections:
            if col:
                inst = bpy.data.objects.new(sanitize_name(col.name + "_Inst"), None)
                inst.instance_type, inst.instance_collection = "COLLECTION", col
                sc.collection.objects.link(inst)
                linked.append(inst.name)
        for ob in dt.objects:
            if ob:
                if ob.name not in sc.collection.objects:
                    sc.collection.objects.link(ob)
                linked.append(ob.name)
        return {"linked": linked}
    if action == "import_asset":
        p = validate_safe_path(params["filepath"])
        fmt = _resolve_asset_format(params, p)
        unit_scale_val = _finite_number(params["unit_scale"], "unit_scale") if "unit_scale" in params else None
        if unit_scale_val is not None and unit_scale_val <= 0.0:
            raise BridgeError("INVALID_PARAMS", "unit_scale must be > 0")
        target_height_val = _finite_number(params["target_height"], "target_height") if "target_height" in params else None
        if target_height_val is not None and target_height_val <= 0.0:
            raise BridgeError("INVALID_PARAMS", "target_height must be > 0")
        preserve_timeline = _opt_bool(params, "preserve_timeline", True)
        target_col = _require_str(params, "collection") if "collection" in params else None
        tl_snap = (sc.frame_start, sc.frame_end, sc.frame_current, sc.render.fps, sc.render.fps_base)
        before = set(bpy.data.objects.keys())
        before_mats = set(bpy.data.materials.keys())
        ext = p.suffix.lower()
        ops = {".glb": bpy.ops.import_scene.gltf, ".gltf": bpy.ops.import_scene.gltf, ".fbx": bpy.ops.import_scene.fbx, ".obj": bpy.ops.wm.obj_import}
        if ext not in ops:
            raise BridgeError("UNSUPPORTED", f"Unsupported import extension '{ext}'")
        if not p.is_file():
            raise BridgeError("NOT_FOUND", f"Asset file not found: {p}")
        ops[ext](filepath=str(p))
        if preserve_timeline:
            sc.frame_start, sc.frame_end, sc.frame_current, sc.render.fps, sc.render.fps_base = tl_snap
            sc.frame_set(tl_snap[2])
        new_objs = [bpy.data.objects[k] for k in bpy.data.objects.keys() if k not in before]
        for o in new_objs:
            o.name = sanitize_name(o.name)
        for m in [bpy.data.materials[k] for k in bpy.data.materials.keys() if k not in before_mats]:
            m.name = sanitize_name(m.name)
        if target_col is not None:
            for o in new_objs:
                _link_object_collection(o, target_col)
        roots = [o for o in new_objs if o.parent is None or o.parent not in new_objs]
        root_pivot = mathutils.Vector(roots[0].location) if roots else mathutils.Vector((0.0, 0.0, 0.0))

        def _scale_roots(factor: float) -> None:
            for r in roots:
                r.scale = (r.scale.x * factor, r.scale.y * factor, r.scale.z * factor)
                if len(roots) > 1:
                    rel = mathutils.Vector(r.location) - root_pivot
                    r.location = root_pivot + rel * factor

        if unit_scale_val is not None:
            _scale_roots(unit_scale_val)
        bpy.context.view_layer.update()
        if target_height_val is not None:
            target_h = target_height_val
            deps = bpy.context.evaluated_depsgraph_get()
            bounds = [_inspect_world_bounds(o, deps) for o in new_objs]
            bounds = [wb for wb in bounds if wb]
            if bounds:
                min_z = min(wb["min"][2] for wb in bounds)
                max_z = max(wb["max"][2] for wb in bounds)
                if min_z < max_z and (max_z - min_z) > 1e-6:
                    factor = target_h / (max_z - min_z)
                    _scale_roots(factor)
                    bpy.context.view_layer.update()
        names = [o.name for o in new_objs]
        out = {
            "imported_objects": names[:50],
            "root_objects": [o.name for o in roots],
            "total_imported": len(names),
            "format": fmt,
        }
        if target_col is not None:
            out["collection"] = sanitize_name(target_col)
        return out
    if action == "export_asset":
        p = validate_safe_path(params["filepath"])
        fmt = _resolve_asset_format(params, p)
        ext = p.suffix.lower()
        if ext not in (".glb", ".gltf", ".fbx", ".obj"):
            raise BridgeError("UNSUPPORTED", f"Unsupported export extension '{ext}'")
        p.parent.mkdir(parents=True, exist_ok=True)
        if ext == ".glb":
            bpy.ops.export_scene.gltf(filepath=str(p), export_format="GLB")
        elif ext == ".gltf":
            bpy.ops.export_scene.gltf(filepath=str(p), export_format="GLTF_SEPARATE")
        elif ext == ".fbx":
            bpy.ops.export_scene.fbx(filepath=str(p))
        else:
            bpy.ops.wm.obj_export(filepath=str(p))
        if not p.is_file():
            raise BridgeError("IO_ERROR", f"Export did not produce '{p}'")
        return {"exported": str(p), "format": fmt}
    if action == "purge_orphans":
        bpy.ops.outliner.orphans_purge(do_recursive=True)
        return {"purged": True}
    raise BridgeError("INVALID_PARAMS", f"Unknown scene_manage action '{action}'")
