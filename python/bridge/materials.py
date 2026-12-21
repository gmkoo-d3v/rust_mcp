import json
import math

import bpy
import numpy as np

from .errors import BridgeError
from .security import sanitize_name, validate_safe_path

from .common import _finite_number, _get_object, _opt_int, _require_str, _same_file


def _check_uv_valid(mesh_obj) -> tuple[bool, dict]:
    mesh = mesh_obj.data
    if not mesh or not hasattr(mesh, "uv_layers") or not mesh.uv_layers or not mesh.uv_layers.active:
        return False, {"reason": "no_uv_layer"}
    uv_data = mesh.uv_layers.active.data
    if len(uv_data) == 0:
        return False, {"reason": "empty_uv_loops"}
    arr = np.empty(len(uv_data) * 2, dtype=np.float32)
    uv_data.foreach_get("uv", arr)
    uvs = arr.reshape((len(uv_data), 2))
    span_u = float(uvs[:, 0].max() - uvs[:, 0].min())
    span_v = float(uvs[:, 1].max() - uvs[:, 1].min())
    if span_u < 1e-5 or span_v < 1e-5:
        return False, {"reason": "degenerate_uv", "span": [span_u, span_v]}
    return True, {"span": [span_u, span_v]}

def _validate_color_param(raw, key: str) -> list[float]:
    if (
        not isinstance(raw, (list, tuple))
        or len(raw) not in (3, 4)
        or any(
            isinstance(v, bool)
            or not isinstance(v, (int, float))
            or not math.isfinite(float(v))
            for v in raw
        )
    ):
        raise BridgeError("INVALID_PARAMS", f"'{key}' must be an array of 3 or 4 finite numbers")
    return [float(v) for v in raw]


_TEX_SPECS = [
    ("base_color_texture", "Base Color", "sRGB", "COLOR"),
    ("roughness_texture", "Roughness", "Non-Color", "SCALAR"),
    ("metallic_texture", "Metallic", "Non-Color", "SCALAR"),
    ("bump_texture", "Normal", "Non-Color", "BUMP"),
    ("normal_texture", "Normal", "Non-Color", "NORMAL"),
]


def _validate_material_params(params: dict):
    base_color = _validate_color_param(params["base_color"], "base_color") if "base_color" in params else None
    emission_color = _validate_color_param(params["emission_color"], "emission_color") if "emission_color" in params else None
    has_uv_scale = "uv_scale" in params
    uv_scale = params.get("uv_scale")
    if has_uv_scale:
        if (
            not isinstance(uv_scale, list)
            or len(uv_scale) != 2
            or any(
                isinstance(v, bool)
                or not isinstance(v, (int, float))
                or not math.isfinite(float(v))
                or float(v) <= 0.0
                for v in uv_scale
            )
        ):
            raise BridgeError("INVALID_PARAMS", "uv_scale must be [u, v] with positive finite numbers")
    for key, lo, hi in (
        ("sheen", 0.0, 1.0),
        ("sheen_roughness", 0.0, 1.0),
        ("bump_strength", 0.0, 1.0),
        ("bump_distance", 0.0, 10.0),
    ):
        if key in params:
            _finite_number(params[key], key, lo, hi)
    for key in ("metallic", "roughness", "alpha", "transmission"):
        if key in params:
            _finite_number(params[key], key, 0.0, 1.0)
    if "emission_strength" in params:
        _finite_number(params["emission_strength"], "emission_strength", 0.0)
    return base_color, emission_color, uv_scale


def _preload_texture_images(params: dict):
    loaded = {}
    created = []
    before_ptrs = {im.as_pointer() for im in bpy.data.images}
    try:
        for key, _socket_name, colorspace, _kind in _TEX_SPECS:
            if key not in params:
                continue
            raw_p = params[key]
            if not isinstance(raw_p, str) or not raw_p.strip():
                raise BridgeError("INVALID_PARAMS", f"'{key}' must be a non-empty string")
            p = validate_safe_path(raw_p)
            if not p.is_file():
                raise BridgeError("NOT_FOUND", f"Texture image file not found: {p}")
            img = None
            for cand in bpy.data.images:
                if cand.colorspace_settings.name == colorspace and _same_file(cand.filepath, str(p)):
                    img = cand
                    break
            if img is None:
                try:
                    img = bpy.data.images.load(str(p), check_existing=False)
                except Exception as exc:
                    raise BridgeError("INVALID_PARAMS", f"Cannot load texture image '{p}': {exc}") from exc
                try:
                    img.colorspace_settings.name = colorspace
                except Exception:
                    pass
            if img.size[0] <= 0 or img.size[1] <= 0:
                try:
                    img.reload()
                except Exception:
                    pass
            if img.size[0] <= 0 or img.size[1] <= 0:
                if img.as_pointer() not in before_ptrs and all(c.as_pointer() != img.as_pointer() for c in created):
                    created.append(img)
                raise BridgeError("IO_ERROR", f"Cannot decode texture image '{p}'")
            if img.as_pointer() not in before_ptrs and all(c.as_pointer() != img.as_pointer() for c in created):
                created.append(img)
            loaded[key] = (img, colorspace)
    except BaseException:
        for img in created:
            try:
                if img.users == 0:
                    bpy.data.images.remove(img)
            except Exception:
                pass
        raise
    return loaded, created


def _cleanup_created_images(created):
    for img in created:
        try:
            if img.name in bpy.data.images and img.users == 0:
                bpy.data.images.remove(img)
        except Exception:
            pass


def _configure_material_tree(mat, params: dict, force_box: bool):
    base_color, emission_color, uv_scale = _validate_material_params(params)
    try:
        params_json = json.dumps({k: v for k, v in params.items() if k != "action"}, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise BridgeError("INVALID_PARAMS", f"Material parameters are not finite JSON values: {exc}") from exc
    loaded, created_images = _preload_texture_images(params)
    try:
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()
        out_node = nt.nodes.new("ShaderNodeOutputMaterial")
        out_node.location = (400, 0)
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        bsdf.location = (100, 0)
        nt.links.new(bsdf.outputs["BSDF"], out_node.inputs["Surface"])

        if base_color is not None:
            col = list(base_color)
            if len(col) == 3:
                col.append(1.0)
            bsdf.inputs["Base Color"].default_value = tuple(col[:4])
        if "metallic" in params:
            bsdf.inputs["Metallic"].default_value = float(params["metallic"])
        if "roughness" in params:
            bsdf.inputs["Roughness"].default_value = float(params["roughness"])
        if emission_color is not None:
            ec = list(emission_color)
            if len(ec) == 3:
                ec.append(1.0)
            bsdf.inputs["Emission Color"].default_value = tuple(ec[:4])
        if "emission_strength" in params:
            bsdf.inputs["Emission Strength"].default_value = float(params["emission_strength"])
        if "alpha" in params:
            bsdf.inputs["Alpha"].default_value = float(params["alpha"])
        if "transmission" in params and "Transmission Weight" in bsdf.inputs:
            bsdf.inputs["Transmission Weight"].default_value = float(params["transmission"])
        if "sheen" in params and "Sheen Weight" in bsdf.inputs:
            bsdf.inputs["Sheen Weight"].default_value = float(params["sheen"])
        if "sheen_roughness" in params and "Sheen Roughness" in bsdf.inputs:
            bsdf.inputs["Sheen Roughness"].default_value = float(params["sheen_roughness"])

        proj_req = str(params.get("projection", "UV")).upper()
        use_box = force_box or (proj_req == "BOX")
        has_tex = bool(loaded)
        tc_node = None
        mapping_node = None
        if has_tex:
            tc_node = nt.nodes.new("ShaderNodeTexCoord")
            tc_node.location = (-600, 0)
            if uv_scale is not None:
                mapping_node = nt.nodes.new("ShaderNodeMapping")
                mapping_node.location = (-460, 0)
                mapping_node.inputs["Scale"].default_value = (
                    float(uv_scale[0]),
                    float(uv_scale[1]),
                    float(uv_scale[1]) if use_box else 1.0,
                )
                out_sock = "Object" if use_box else "UV"
                nt.links.new(tc_node.outputs[out_sock], mapping_node.inputs["Vector"])

        y_off = 250
        bump_node = None
        for key, socket_name, colorspace, kind in _TEX_SPECS:
            if key not in loaded:
                continue
            img, _colorspace = loaded[key]
            try:
                img.colorspace_settings.name = colorspace
            except Exception:
                pass
            tex = nt.nodes.new("ShaderNodeTexImage")
            tex.image = img
            tex.projection = "BOX" if use_box else "FLAT"
            tex.location = (-320, y_off)
            y_off -= 280
            if mapping_node is not None:
                nt.links.new(mapping_node.outputs["Vector"], tex.inputs["Vector"])
            elif tc_node is not None:
                out_sock = "Object" if use_box else "UV"
                nt.links.new(tc_node.outputs[out_sock], tex.inputs["Vector"])

            if kind == "BUMP":
                bump = nt.nodes.new("ShaderNodeBump")
                bump.location = (-80, -300)
                bump.inputs["Strength"].default_value = float(params.get("bump_strength", 1.0))
                bump.inputs["Distance"].default_value = float(params.get("bump_distance", 0.01))
                nt.links.new(tex.outputs["Color"], bump.inputs["Height"])
                nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
                bump_node = bump
            elif kind == "NORMAL":
                if use_box:
                    n_node = nt.nodes.new("ShaderNodeBump")
                    n_node.location = (-180, -450)
                    nt.links.new(tex.outputs["Color"], n_node.inputs["Height"])
                else:
                    n_node = nt.nodes.new("ShaderNodeNormalMap")
                    n_node.location = (-180, -450)
                    nt.links.new(tex.outputs["Color"], n_node.inputs["Color"])
                if bump_node is not None:
                    nt.links.new(n_node.outputs["Normal"], bump_node.inputs["Normal"])
                else:
                    nt.links.new(n_node.outputs["Normal"], bsdf.inputs["Normal"])
            else:
                nt.links.new(tex.outputs["Color"], bsdf.inputs[socket_name])

        mat["mcp_params_json"] = params_json
    except BaseException:
        _cleanup_created_images(created_images)
        raise


def _find_active_bsdf(nt):
    if nt is None:
        return None
    out = next(
        (n for n in nt.nodes if n.type == "OUTPUT_MATERIAL" and getattr(n, "is_active_output", False)),
        None,
    )
    if out is None:
        out = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
    surface = out.inputs.get("Surface") if out is not None else None
    if surface is not None:
        seen = set()
        queue = [lnk.from_node for lnk in surface.links]
        while queue:
            node = queue.pop(0)
            if node is None or node.as_pointer() in seen:
                continue
            seen.add(node.as_pointer())
            if node.type == "BSDF_PRINCIPLED":
                return node
            for inp in node.inputs:
                for lnk in inp.links:
                    queue.append(lnk.from_node)
    return next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)


def _prune_mcp_added_nodes(nt) -> None:
    changed = True
    while changed:
        changed = False
        for node in list(nt.nodes):
            if not node.get("mcp_added_node"):
                continue
            if any(len(sock.links) > 0 for sock in node.outputs):
                continue
            nt.nodes.remove(node)
            changed = True


def _material_uv_fallback(mat, params: dict, force_box: bool) -> bool:
    if force_box:
        return True
    check_objs = []
    if params.get("object_name"):
        check_objs.append(_get_object(params["object_name"]))
    else:
        for o in bpy.data.objects:
            if o.type == "MESH" and any(sl.material == mat for sl in o.material_slots):
                check_objs.append(o)
    for co in check_objs:
        valid_uv, _ = _check_uv_valid(co)
        if not valid_uv:
            return True
    return False


def _inspect_material_detail(mat) -> dict:
    nt = mat.node_tree if mat.use_nodes else None
    bsdf = _find_active_bsdf(nt) if nt else None
    bsdf_info = None
    if bsdf is not None:
        def _val(sock_name):
            if sock_name not in bsdf.inputs:
                return None
            dv = bsdf.inputs[sock_name].default_value
            if hasattr(dv, "__len__"):
                return [float(x) for x in dv]
            return float(dv)

        bsdf_info = {
            "base_color": _val("Base Color"),
            "metallic": _val("Metallic"),
            "roughness": _val("Roughness"),
            "alpha": _val("Alpha"),
            "emission_color": _val("Emission Color"),
            "emission_strength": _val("Emission Strength"),
            "linked_inputs": sorted(inp.name for inp in bsdf.inputs if inp.is_linked),
        }
    textures = []
    if nt is not None:
        for n in nt.nodes:
            if n.type == "TEX_IMAGE":
                img = getattr(n, "image", None)
                textures.append({
                    "node": n.name,
                    "image": img.name if img else None,
                    "filepath": img.filepath if img else "",
                    "packed": bool(img and img.packed_file is not None),
                    "size": [int(img.size[0]), int(img.size[1])] if img else [0, 0],
                    "colorspace": img.colorspace_settings.name if img else None,
                })
    return {
        "name": mat.name,
        "use_nodes": bool(mat.use_nodes),
        "users": int(mat.users),
        "mcp_managed": bool(mat.get("mcp_params_json")),
        "node_count": len(nt.nodes) if nt else 0,
        "bsdf": bsdf_info,
        "textures": textures,
    }


def _set_bsdf_scalar_preserving_links(nt, bsdf, sock_name: str, value) -> None:
    if sock_name not in bsdf.inputs:
        return
    sock = bsdf.inputs[sock_name]
    sock.default_value = value
    if not sock.is_linked:
        return
    # glTF ORM maps wire SeparateColor -> Math(MULTIPLY, factor) -> Roughness/Metallic.
    # Updating the unlinked factor preserves packed ORM textures while honoring scalar edits.
    if isinstance(value, (int, float)) and len(sock.links) == 1:
        src = sock.links[0].from_node
        if src.type == "MATH" and getattr(src, "operation", None) == "MULTIPLY":
            unlinked = [inp for inp in list(src.inputs)[:2] if not inp.is_linked]
            if len(unlinked) == 1:
                unlinked[0].default_value = float(value)
                return
        # Blender 5.2 glTF importer wires SeparateColor directly to Roughness/Metallic when
        # the factor is 1.0. Insert an in-line MULTIPLY so scalar edits preserve the ORM map.
        from_socket = sock.links[0].from_socket
        nt.links.remove(sock.links[0])
        math_node = nt.nodes.new("ShaderNodeMath")
        math_node.operation = "MULTIPLY"
        math_node.use_clamp = True
        math_node["mcp_added_node"] = True
        math_node.inputs[1].default_value = float(value)
        nt.links.new(from_socket, math_node.inputs[0])
        nt.links.new(math_node.outputs[0], sock)
        return
    for lnk in list(sock.links):
        nt.links.remove(lnk)


def _update_existing_bsdf_in_place(mat, params: dict, force_box: bool) -> None:
    """Update scalar/texture inputs on an external (e.g. glTF) Principled BSDF without clearing untouched nodes."""
    base_color, emission_color, uv_scale = _validate_material_params(params)
    nt = mat.node_tree
    bsdf = _find_active_bsdf(nt)
    if bsdf is None:
        raise BridgeError("CONTEXT_ERROR", f"Material '{mat.name}' has no Principled BSDF")
    loaded, created_images = _preload_texture_images(params)
    try:
        if base_color is not None:
            col = list(base_color)
            if len(col) == 3:
                col.append(1.0)
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Base Color", tuple(col[:4]))
        if "metallic" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Metallic", float(params["metallic"]))
        if "roughness" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Roughness", float(params["roughness"]))
        if emission_color is not None:
            ec = list(emission_color)
            if len(ec) == 3:
                ec.append(1.0)
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Emission Color", tuple(ec[:4]))
        if "emission_strength" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Emission Strength", float(params["emission_strength"]))
        if "alpha" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Alpha", float(params["alpha"]))
        if "transmission" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Transmission Weight", float(params["transmission"]))
        if "sheen" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Sheen Weight", float(params["sheen"]))
        if "sheen_roughness" in params:
            _set_bsdf_scalar_preserving_links(nt, bsdf, "Sheen Roughness", float(params["sheen_roughness"]))

        if loaded:
            proj_req = str(params.get("projection", "UV")).upper()
            use_box = force_box or (proj_req == "BOX")
            tc_node = nt.nodes.new("ShaderNodeTexCoord")
            tc_node["mcp_added_node"] = True
            tc_node.location = (-600, 0)
            mapping_node = None
            if uv_scale is not None:
                mapping_node = nt.nodes.new("ShaderNodeMapping")
                mapping_node["mcp_added_node"] = True
                mapping_node.location = (-460, 0)
                mapping_node.inputs["Scale"].default_value = (
                    float(uv_scale[0]),
                    float(uv_scale[1]),
                    float(uv_scale[1]) if use_box else 1.0,
                )
                nt.links.new(tc_node.outputs["Object" if use_box else "UV"], mapping_node.inputs["Vector"])
            y_off = 250
            bump_node = None
            for key, socket_name, colorspace, kind in _TEX_SPECS:
                if key not in loaded:
                    continue
                img, _cs = loaded[key]
                try:
                    img.colorspace_settings.name = colorspace
                except Exception:
                    pass
                tex = nt.nodes.new("ShaderNodeTexImage")
                tex["mcp_added_node"] = True
                tex.image = img
                tex.projection = "BOX" if use_box else "FLAT"
                tex.location = (-320, y_off)
                y_off -= 280
                if mapping_node is not None:
                    nt.links.new(mapping_node.outputs["Vector"], tex.inputs["Vector"])
                else:
                    nt.links.new(tc_node.outputs["Object" if use_box else "UV"], tex.inputs["Vector"])
                if socket_name in bsdf.inputs and kind != "NORMAL":
                    for lnk in list(bsdf.inputs[socket_name].links):
                        nt.links.remove(lnk)
                if kind == "BUMP":
                    bump = nt.nodes.new("ShaderNodeBump")
                    bump["mcp_added_node"] = True
                    bump.location = (-80, -300)
                    bump.inputs["Strength"].default_value = float(params.get("bump_strength", 1.0))
                    bump.inputs["Distance"].default_value = float(params.get("bump_distance", 0.01))
                    nt.links.new(tex.outputs["Color"], bump.inputs["Height"])
                    nt.links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
                    bump_node = bump
                elif kind == "NORMAL":
                    n_node = nt.nodes.new("ShaderNodeBump" if use_box else "ShaderNodeNormalMap")
                    n_node["mcp_added_node"] = True
                    n_node.location = (-180, -450)
                    nt.links.new(tex.outputs["Color"], n_node.inputs["Height" if use_box else "Color"])
                    if bump_node is not None:
                        nt.links.new(n_node.outputs["Normal"], bump_node.inputs["Normal"])
                    else:
                        for lnk in list(bsdf.inputs["Normal"].links):
                            nt.links.remove(lnk)
                        nt.links.new(n_node.outputs["Normal"], bsdf.inputs["Normal"])
                else:
                    nt.links.new(tex.outputs["Color"], bsdf.inputs[socket_name])
        _prune_mcp_added_nodes(nt)
    except BaseException:
        _cleanup_created_images(created_images)
        raise

def handle_material_crud(_bridge, params: dict):
    action = params.get("action")
    if action == "create":
        name = sanitize_name(_require_str(params, "name"))
        if name in bpy.data.materials:
            raise BridgeError("ALREADY_EXISTS", f"Material '{name}' exists")
        force_box = False
        if params.get("object_name"):
            obj = _get_object(params["object_name"])
            valid_uv, _ = _check_uv_valid(obj)
            force_box = not valid_uv
        mat = bpy.data.materials.new(name)
        try:
            _configure_material_tree(mat, params, force_box=force_box)
        except Exception:
            if mat.name in bpy.data.materials:
                bpy.data.materials.remove(mat)
            raise
        return {"name": mat.name, "uv_fallback_used": force_box}

    if action == "read":
        if "name" in params:
            name = _require_str(params, "name")
            mat = bpy.data.materials.get(name)
            if mat is None:
                raise BridgeError("NOT_FOUND", f"Material '{name}' not found")
            return _inspect_material_detail(mat)
        return {"materials": [{"name": m.name, "use_nodes": m.use_nodes} for m in bpy.data.materials]}

    if action == "update":
        name = _require_str(params, "name")
        mat = bpy.data.materials.get(name)
        if mat is None:
            raise BridgeError("NOT_FOUND", f"Material '{name}' not found")
        has_external_bsdf = (
            not mat.get("mcp_params_json")
            and mat.use_nodes
            and mat.node_tree is not None
            and any(n.type == "BSDF_PRINCIPLED" for n in mat.node_tree.nodes)
        )
        if has_external_bsdf:
            force_box = str(params.get("projection", "UV")).upper() == "BOX"
            if not force_box and any(k in params for k, *_ in _TEX_SPECS):
                force_box = _material_uv_fallback(mat, params, force_box)
            _update_existing_bsdf_in_place(mat, params, force_box=force_box)
            return {"name": mat.name, "uv_fallback_used": force_box, "preserved_existing_tree": True}
        merged = json.loads(mat.get("mcp_params_json", "{}"))
        merged.update({k: v for k, v in params.items() if k != "action"})
        force_box = str(merged.get("projection", "UV")).upper() == "BOX"
        force_box = _material_uv_fallback(mat, merged, force_box)
        _configure_material_tree(mat, merged, force_box=force_box)
        return {"name": mat.name, "uv_fallback_used": force_box}

    if action == "delete":
        name = _require_str(params, "name")
        mat = bpy.data.materials.get(name)
        if mat is None:
            raise BridgeError("NOT_FOUND", f"Material '{name}' not found")
        bpy.data.materials.remove(mat)
        return {"deleted": name}

    if action == "assign":
        slot_idx = _opt_int(params, "slot_index", 0, lo=0, hi=1024)
        name = _require_str(params, "name")
        object_name = _require_str(params, "object_name")
        mat = bpy.data.materials.get(name)
        if mat is None:
            raise BridgeError("NOT_FOUND", f"Material '{name}' not found")
        obj = _get_object(object_name)
        if not hasattr(obj.data, "materials"):
            raise BridgeError("CONTEXT_ERROR", f"Object '{obj.name}' does not support material slots")
        valid_uv, uv_info = _check_uv_valid(obj)
        uv_fallback = False
        stored = json.loads(mat.get("mcp_params_json", "{}"))
        has_tex = any(stored.get(k) for k, *_ in _TEX_SPECS)
        if has_tex and (not valid_uv or str(stored.get("projection", "UV")).upper() == "BOX"):
            _configure_material_tree(mat, stored, force_box=True)
            uv_fallback = True
        while len(obj.material_slots) <= slot_idx:
            obj.data.materials.append(None)
        obj.material_slots[slot_idx].material = mat
        return {
            "assigned": mat.name,
            "object": obj.name,
            "uv_fallback_used": uv_fallback,
            "uv_info": uv_info,
        }

    raise BridgeError("INVALID_PARAMS", f"Invalid material_crud action '{action}'")
