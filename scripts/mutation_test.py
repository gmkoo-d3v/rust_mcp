#!/usr/bin/env python3
"""Automated mutation testing harness for the Blender MCP bridge.

Copies the repository into an isolated temporary directory, applies one targeted source mutant at
a time, runs the narrowest real test for it, classifies KILLED/SURVIVED/ERROR, and restores the
file. The active working tree is never modified.

Usage:
    python scripts/mutation_test.py [--filter <substr>] [--json-out <path>]
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
PYTHON_DIR = REPO_ROOT / "python"
if str(PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(PYTHON_DIR))
from bridge import platform_compat  # noqa: E402

DEFAULT_BLENDER = platform_compat.default_blender_executable()

MUTANTS = [
    {
        "id": "rust_schemas_use_scripts_bool",
        "file": "src/schemas.rs",
        "find": '"use_scripts": { "type": "boolean" },',
        "replace": '"use_scripts": { "type": "string" },',
        "runner": {"kind": "rust", "test": "test_audit_f1_strict_boolean_validation_across_tools"},
        "description": "scene_manage.use_scripts strict boolean validation",
    },
    {
        "id": "rust_schemas_port_range",
        "file": "src/schemas.rs",
        "find": 'opt_i64_range(args, "port", 1, 65535, "blender_session")?;',
        "replace": 'opt_i64_range(args, "port", 0, 65535, "blender_session")?;',
        "runner": {"kind": "rust", "test": "test_audit_f2_blender_session_port_and_strings_validation"},
        "description": "blender_session port lower bound",
    },
    {
        "id": "rust_schemas_timeout_cap",
        "file": "src/schemas.rs",
        "find": "Ok((n as u64).min(cap))",
        "replace": "Ok((n as u64).min(cap + 1))",
        "runner": {"kind": "rust", "test": "test_audit_f7_render_capture_timeout_ms_validated_and_capped"},
        "description": "timeout_ms 600s cap",
    },
    {
        "id": "rust_schemas_slot_index_negative",
        "file": "src/schemas.rs",
        "find": 'let _ = opt_i64_range(args, "slot_index", 0, 1024, "material_crud")?;',
        "replace": 'let _ = opt_i64_range(args, "slot_index", -10, 1024, "material_crud")?;',
        "runner": {"kind": "rust", "test": "test_audit_f4_material_slot_index_validation"},
        "description": "material_crud slot_index negative guard",
    },
    {
        "id": "rust_schemas_engine_enum",
        "file": "src/schemas.rs",
        "find": '            let _ = opt_enum(\n                args,\n                "engine",\n                &["BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"],\n            )?;',
        "replace": '            let _ = opt_enum(\n                args,\n                "engine",\n                &["BLENDER_WORKBENCH", "BLENDER_EEVEE"],\n            )?;',
        "runner": {"kind": "rust", "test": "test_audit_f6_enum_and_range_guards"},
        "description": "render_capture engine enum guard",
    },
    {
        "id": "rust_schemas_storyboard_columns",
        "file": "src/schemas.rs",
        "find": ".filter(|n| (1..=256).contains(n))",
        "replace": ".filter(|n| (0..=256).contains(n))",
        "runner": {"kind": "rust", "test": "test_audit_storyboard_columns_guard"},
        "description": "storyboard columns 1..=256 guard",
    },
    {
        "id": "rust_bridge_max_line_gt",
        "file": "src/bridge.rs",
        "find": "if payload_len > MAX_TCP_LINE_BYTES {",
        "replace": "if payload_len >= MAX_TCP_LINE_BYTES {",
        "runner": {"kind": "rust", "test": "test_max_tcp_line_boundary_matches_python_limit"},
        "description": "MAX_TCP_LINE_BYTES exact boundary comparison",
    },
    {
        "id": "rust_session_pycache_skip",
        "file": "src/session.rs",
        "find": 'if name.to_string_lossy() == "__pycache__" {',
        "replace": 'if name.to_string_lossy() == "__pycache_disabled__" {',
        "runner": {"kind": "rust", "test": "test_install_addon_copies_bridge_py_files_and_skips_pycache"},
        "description": "install_addon __pycache__ skip",
    },
    {
        "id": "rust_config_path_traversal",
        "file": "src/config.rs",
        "find": """            Component::ParentDir => {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    format!("Path traversal '..' is forbidden: {}", path.display()),
                ));
            }""",
        "replace": """            Component::CurDir => {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    format!("Path traversal '..' is forbidden: {}", path.display()),
                ));
            }""",
        "runner": {"kind": "rust", "test": "test_path_allowlist_blocks_traversal_py_and_addons"},
        "description": "path traversal '..' rejection",
    },
    {
        "id": "py_common_opt_bool",
        "file": "python/bridge/common.py",
        "find": "    if isinstance(val, bool):\n        return val",
        "replace": "    if True:\n        return val",
        "runner": {"kind": "python", "probe": "bool"},
        "description": "_opt_bool strict boolean check",
    },
    {
        "id": "py_scene_open_use_scripts",
        "file": "python/bridge/scene.py",
        "find": 'use_scripts = _opt_bool(params, "use_scripts", False)',
        "replace": 'use_scripts = _opt_bool(params, "use_scripts", True)',
        "runner": {"kind": "python", "probe": "use_scripts"},
        "description": "open_file use_scripts defaults to False",
    },
    {
        "id": "py_scene_hdri_not_found",
        "file": "python/bridge/scene.py",
        "find": 'raise BridgeError("NOT_FOUND", f"HDRI image file not found: {hp}")',
        "replace": "pass",
        "count": 2,
        "runner": {"kind": "python", "probe": "hdri"},
        "description": "missing world_hdri_path returns NOT_FOUND",
    },
    {
        "id": "py_vse_color_channel_range",
        "file": "python/bridge/vse.py",
        "find": 'channel = _opt_int(params, "channel", 5, lo=1, hi=128)',
        "replace": 'channel = _opt_int(params, "channel", 5, lo=0, hi=128)',
        "runner": {"kind": "python", "probe": "vse_channel"},
        "description": "VSE color channel lower bound",
    },
    {
        "id": "py_vse_subtitle_margin",
        "file": "python/bridge/vse.py",
        "find": "if not (0.02 <= x <= 0.98 and 0.02 <= y <= 0.98):",
        "replace": "if not (0.0 <= x <= 0.98 and 0.0 <= y <= 0.98):",
        "runner": {"kind": "python", "probe": "subtitle_margin"},
        "description": "subtitle 0.02..0.98 safe margin",
    },
    {
        "id": "py_materials_color_len",
        "file": "python/bridge/materials.py",
        "find": "or len(raw) not in (3, 4)",
        "replace": "or len(raw) not in (2, 3, 4)",
        "runner": {"kind": "python", "probe": "material_color"},
        "description": "base_color length 3 or 4",
    },
    {
        "id": "py_materials_bump_strength_range",
        "file": "python/bridge/materials.py",
        "find": '("bump_strength", 0.0, 1.0),',
        "replace": '("bump_strength", 0.0, 2.0),',
        "runner": {"kind": "python", "probe": "material_bump"},
        "description": "bump_strength upper bound 1.0",
    },
    {
        "id": "py_transport_hello_timeout",
        "file": "python/bridge/transport.py",
        "find": "HELLO_TIMEOUT_S = 2.0",
        "replace": "HELLO_TIMEOUT_S = 0.0",
        "runner": {"kind": "python", "probe": "hello_timeout"},
        "description": "hello handshake timeout deadline",
    },
    {
        "id": "py_security_path_traversal",
        "file": "python/bridge/security.py",
        "find": 'if ".." in p.parts:',
        "replace": 'if "__never__" in p.parts:',
        "runner": {"kind": "python", "probe": "security_traversal"},
        "description": "Python path traversal '..' rejection",
    },
    {
        "id": "rust_schemas_path_non_string",
        "file": "src/schemas.rs",
        "find": """fn string_param_value<'a>(params: &'a Value, key: &str) -> Result<Option<&'a str>, McpError> {
    match params.get(key) {
        None => Ok(None),
        Some(v) => v
            .as_str()
            .map(Some)
            .ok_or_else(|| invalid(format!("'{}' must be a string", key))),
    }
}""",
        "replace": """fn string_param_value<'a>(params: &'a Value, key: &str) -> Result<Option<&'a str>, McpError> {
    Ok(params.get(key).and_then(|v| v.as_str()))
}""",
        "runner": {"kind": "rust", "test": "test_stage_c_path_and_boundary_validators"},
        "description": "path validators reject non-string values",
    },
    {
        "id": "rust_schemas_vse_color_short_circuit",
        "file": "src/schemas.rs",
        "find": """            let brightness = opt_f64_range(args, "brightness", 0.0, 4.0, "vse_edit")?;
            let saturation = opt_f64_range(args, "saturation", 0.0, 4.0, "vse_edit")?;
            let tint = opt_vec_range(args, "tint", 3, 0.0, 1.0, "vse_edit")?;
            let has_grade = brightness.is_some() || saturation.is_some() || tint.is_some();""",
        "replace": """            let has_grade = opt_f64_range(args, "brightness", 0.0, 4.0, "vse_edit")?.is_some()
                || opt_f64_range(args, "saturation", 0.0, 4.0, "vse_edit")?.is_some()
                || opt_vec_range(args, "tint", 3, 0.0, 1.0, "vse_edit")?.is_some();""",
        "runner": {"kind": "rust", "test": "test_stage_c_vse_color_unconditional_validation"},
        "description": "vse_edit color validates saturation/tint even when brightness is valid",
    },
    {
        "id": "rust_schemas_execute_bpy_timeout",
        "file": "src/schemas.rs",
        "find": '.filter(|n| *n >= 1)',
        "replace": '.filter(|n| *n >= 0)',
        "runner": {"kind": "rust", "test": "test_stage_c_execute_bpy_timeout_zero_rejected"},
        "description": "execute_bpy timeout_ms=0 rejected with INVALID_PARAMS",
    },
    {
        "id": "py_render_mode_before_path",
        "file": "python/bridge/render.py",
        "find": """    raw_mode = params.get("mode", "camera")
    if not isinstance(raw_mode, str) or raw_mode not in _RENDER_MODES:
        raise BridgeError("INVALID_PARAMS", f"Invalid render_capture mode '{raw_mode}'")
    mode = raw_mode""",
        "replace": '    mode = str(params.get("mode", "camera"))',
        "runner": {"kind": "python", "probe": "render_mode_before_path"},
        "description": "render.py validates mode before output_dir/mkdir",
    },
    {
        "id": "py_vse_setup_fps_zero",
        "file": "python/bridge/vse.py",
        "find": '        fps = pick_int("fps", 12, 1, 240, cur_render.fps if cur_render is not None else None)',
        "replace": '        fps = pick_int("fps", 12, 0, 240, cur_render.fps if cur_render is not None else None)',
        "runner": {"kind": "python", "probe": "vse_setup_fps_zero"},
        "description": "vse.py setup rejects fps=0 instead of clamping",
    },
    {
        "id": "py_rig_set_ik_use_tail_order",
        "file": "python/bridge/rig.py",
        "find": """        chain_len, keep_constraint = max(1, int(params.get("chain_length", 2))), _opt_bool(params, "keep_constraint", False)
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
        ik_con.name, ik_con.target, ik_con.chain_count, ik_con.use_tail = "MCP_IK", tgt_empty, len(chain), use_tail""",
        "replace": """        chain_len, keep_constraint = max(1, int(params.get("chain_length", 2))), _opt_bool(params, "keep_constraint", False)
        tgt_world = mathutils.Vector(params["target"])
        chain, cur = [pb], pb
        for _ in range(chain_len - 1):
            if cur.parent is None:
                break
            cur = cur.parent
            chain.append(cur)
        chain.reverse()
        _clear_mcp_ik_constraints(pb)
        tgt_empty = bpy.data.objects.new(f"_mcp_ik_tgt_{sanitize_name(bname)}", None)
        bpy.context.scene.collection.objects.link(tgt_empty)
        tgt_empty.location = tgt_world
        ik_con = pb.constraints.new("IK")
        ik_con.name, ik_con.target, ik_con.chain_count, ik_con.use_tail = "MCP_IK", tgt_empty, len(chain), _opt_bool(params, "use_tail", True)""",
        "runner": {"kind": "python", "probe": "rig_set_ik_use_tail"},
        "description": "set_ik validates use_tail before creating target empty and IK constraint",
    },
    {
        "id": "rust_bridge_cr_run_strip",
        "file": "src/bridge.rs",
        "find": r"""    let payload = line
        .strip_suffix('\n')
        .map(|s| s.strip_suffix('\r').unwrap_or(s))
        .unwrap_or(&line);
    let payload_len = payload.len();""",
        "replace": r"""    let payload_len = line.trim_end_matches(['\r', '\n']).len();""",
        "runner": {"kind": "rust", "test": "test_max_tcp_line_boundary_matches_python_limit"},
        "description": "read_line_capped strips only one trailing CRLF (trailing CR runs rejected)",
    },
    {
        "id": "py_vse_trim_mute_none",
        "file": "python/bridge/vse.py",
        "find": '            if "mute" in params:',
        "replace": '            if params.get("mute") is not None:',
        "runner": {"kind": "python", "probe": "vse_trim_mute_none"},
        "description": "vse trim explicit mute=null rejected",
    },
    {
        "id": "py_common_opt_bool_none",
        "file": "python/bridge/common.py",
        "find": """def _opt_bool(params: dict, key: str, default: bool) -> bool:
    if key not in params:
        return default
    val = params[key]""",
        "replace": """def _opt_bool(params: dict, key: str, default: bool) -> bool:
    if key not in params or params[key] is None:
        return default
    val = params[key]""",
        "runner": {"kind": "python", "probe": "bool_none"},
        "description": "_opt_bool rejects explicit null instead of using the default",
    },
    {
        "id": "py_transport_exec_bpy_default_timeout",
        "file": "python/bridge/transport.py",
        "find": 'timeout_s = _opt_int(params, "timeout_ms", 30000, lo=1) / 1000.0',
        "replace": 'timeout_s = _opt_int(params, "timeout_ms", 10000, lo=1) / 1000.0',
        "runner": {"kind": "python", "probe": "exec_bpy_default_timeout"},
        "description": "execute_bpy direct default timeout is 30000ms matching Rust",
    },
    {
        "id": "py_transport_readline_cursor",
        "file": "python/bridge/transport.py",
        "find": """            search_from = len(self.buf)
            chunk = self.conn.recv(65536)""",
        "replace": """            search_from = 0
            chunk = self.conn.recv(4096)""",
        "runner": {"kind": "python", "probe": "transport_readline_cursor"},
        "description": "_BufferedSocketLines.readline O(N) cursor and 16MB speed",
    },
    {
        "id": "rust_png_ops_canvas_overflow",
        "file": "src/png_ops.rs",
        "find": "    if pixels == 0 || pixels > MAX_CANVAS_PIXELS {",
        "replace": "    if pixels == 0 || pixels > MAX_CANVAS_PIXELS.saturating_mul(2) {",
        "runner": {"kind": "rust", "test": "test_wave4_canvas_overflow_and_max_pixel_bound_rejected"},
        "description": "OpenPose canvas maximum pixel bound rejects overflow",
    },
    {
        "id": "rust_config_trailing_dot_bypass",
        "file": "src/config.rs",
        "find": "                if text.ends_with('.') || text.ends_with(' ') {",
        "replace": "                if false && (text.ends_with('.') || text.ends_with(' ')) {",
        "count": 2,
        "runner": {"kind": "rust", "test": "test_wave4_trailing_dot_and_space_path_components_rejected"},
        "description": "Windows trailing dot/space path component rejection (input and resolved paths)",
    },
    {
        "id": "rust_config_lexical_parentdir_normalize",
        "file": "src/config.rs",
        "find": """                    Some(_) => {
                        stack.pop();
                    }""",
        "replace": """                    Some(_) => {}""",
        "runner": {"kind": "rust", "test": "test_normalize_lexical_components_resolves_dot_and_parent_segments"},
        "description": "dangling relative symlink lexical '..' normalization pops preceding components",
    },
    {
        "id": "rust_mcp_invalid_request_code",
        "file": "src/mcp.rs",
        "find": """        return ControlAction::Respond(JsonRpcResponse::rpc_error(
            Value::Null,
            -32600,
            "Invalid Request: expected a JSON object",
            None,
        ));""",
        "replace": """        return ControlAction::Respond(JsonRpcResponse::rpc_error(
            Value::Null,
            -32700,
            "Invalid Request: expected a JSON object",
            None,
        ));""",
        "runner": {"kind": "rust", "test": "test_wave4_jsonrpc_parse_invalid_request_and_strict_ids"},
        "description": "JSON-RPC valid non-object uses -32600 Invalid Request",
    },
    {
        "id": "py_transport_reject_nan",
        "file": "python/bridge/transport.py",
        "find": """                    req = json.loads(
                        raw_line.decode("utf-8"),
                        parse_constant=_reject_json_constant,
                        parse_float=_parse_finite_float,
                    )""",
        "replace": '                    req = json.loads(raw_line.decode("utf-8"))',
        "runner": {"kind": "python", "probe": "transport_reject_nan"},
        "description": "direct TCP rejects NaN/Infinity JSON constants",
    },
    {
        "id": "py_materials_update_prevalidate",
        "file": "python/bridge/materials.py",
        "find": """    loaded, created_images = _preload_texture_images(params)
    try:
        mat.use_nodes = True
        nt = mat.node_tree
        nt.nodes.clear()""",
        "replace": """    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    loaded, created_images = _preload_texture_images(params)
    try:
        pass""",
        "runner": {"kind": "python", "probe": "material_update_prevalidate"},
        "description": "material update preloads textures before clearing node tree",
    },
    {
        "id": "py_transport_shutdown_drain",
        "file": "python/bridge/transport.py",
        "find": """    def _drain_sync_queue(self):
        while True:""",
        "replace": """    def _drain_sync_queue(self):
        return
        while True:""",
        "runner": {"kind": "python", "probe": "transport_shutdown_drain"},
        "description": "shutdown drains queued sync requests and wakes clients",
    },
    {
        "id": "py_render_marker_camera_override_dogfood",
        "file": "python/bridge/render.py",
        "find": """        if marker.camera is not None:
            saved.append((marker, marker.camera))
            marker.camera = None""",
        "replace": """        if marker.camera is not None:
            saved.append((marker, marker.camera))""",
        "runner": {"kind": "python", "probe": "render_marker_camera_override"},
        "description": "render_capture suppresses timeline marker camera bindings during explicit render",
    },
    {
        "id": "py_objects_edit_mode_apply_guard_dogfood",
        "file": "python/bridge/objects.py",
        "find": """    if apply_transform:
        with mode_guard():""",
        "replace": """    if apply_transform:
        if True:""",
        "runner": {"kind": "python", "probe": "objects_edit_mode_apply_guard"},
        "description": "object_update apply_transform guards against Edit Mode",
    },
    {
        "id": "rust_vse_nested_item_unknown_key_dogfood",
        "file": "src/schemas.rs",
        "find": """        if !allowed.contains(&key.as_str()) {
            return Err(invalid(format!(
                "Unknown parameter '{}' in {} {}",
                key, action, field
            )));
        }""",
        "replace": """        if false && !allowed.contains(&key.as_str()) {
            return Err(invalid(format!(
                "Unknown parameter '{}' in {} {}",
                key, action, field
            )));
        }""",
        "runner": {"kind": "rust", "test": "test_dogfood_vse_render_filepath_nested_keys_and_shade_smooth"},
        "description": "vse_edit nested items reject unknown parameter keys",
    },
    {
        "id": "py_camera_light_data_keyframe_routing",
        "file": "python/bridge/camera.py",
        "find": """        if obj.type == "LIGHT" and inner in _LIGHT_DATA_PATHS:
            return obj.data, inner""",
        "replace": """        if False and obj.type == "LIGHT" and inner in _LIGHT_DATA_PATHS:
            return obj.data, inner""",
        "runner": {"kind": "python", "probe": "camera_light_keyframes"},
        "description": "camera_timeline routes LIGHT energy/color keyframes onto obj.data",
    },
    {
        "id": "py_transport_finalize_job_progress",
        "file": "python/bridge/transport.py",
        "find": '                    "progress": copy.deepcopy(job.get("progress", {})),',
        "replace": '                    "progress": {},',
        "runner": {"kind": "python", "probe": "transport_finished_progress"},
        "description": "transport._finalize_job preserves final job progress in last_finished_job",
    },
    {
        "id": "py_scene_import_asset_missing_not_found",
        "file": "python/bridge/scene.py",
        "find": """        if not p.is_file():
            raise BridgeError("NOT_FOUND", f"Asset file not found: {p}")""",
        "replace": """        if False and not p.is_file():
            raise BridgeError("NOT_FOUND", f"Asset file not found: {p}")""",
        "runner": {"kind": "python", "probe": "scene_import_asset_guards"},
        "description": "scene_manage import_asset returns NOT_FOUND when asset file is missing",
    },
    {
        "id": "py_materials_preserve_external_gltf_nodes",
        "file": "python/bridge/materials.py",
        "find": "        if has_external_bsdf:",
        "replace": "        if False and has_external_bsdf:",
        "runner": {"kind": "python", "probe": "materials_preserve_external"},
        "description": "material_crud update preserves external glTF packed textures and ORM nodes",
    },
    {
        "id": "py_objects_modifier_apply_multiuser",
        "file": "python/bridge/objects.py",
        "find": "        if obj.data is not None and obj.data.users > 1:",
        "replace": "        if False and obj.data is not None and obj.data.users > 1:",
        "runner": {"kind": "python", "probe": "modifier_apply_multiuser"},
        "description": "modifier_crud apply handles multi-user shared mesh data via make_single_user",
    },
    {
        "id": "py_objects_apply_transform_empty_guard",
        "file": "python/bridge/objects.py",
        "find": '    if apply_transform and obj.type in ("EMPTY", "CAMERA", "LIGHT"):',
        "replace": '    if False and apply_transform and obj.type in ("EMPTY", "CAMERA", "LIGHT"):',
        "runner": {"kind": "python", "probe": "apply_transform_empty_guard"},
        "description": "object_update apply_transform refuses EMPTY/CAMERA/LIGHT hierarchies",
    },
    {
        "id": "py_objects_modifier_pointer_resolution",
        "file": "python/bridge/objects.py",
        "find": "        coerced = _resolve_modifier_pointer(mod, k, v)",
        "replace": "        coerced = v",
        "runner": {"kind": "python", "probe": "modifier_pointer_resolution"},
        "description": "modifier_crud resolves RNA POINTER object names for BOOLEAN/ARRAY/MIRROR",
    },
    {
        "id": "py_rig_align_appended_outfit",
        "file": "python/bridge/rig.py",
        "find": "            _align_appended_outfit_to_rig(new_objs, outfits, rig)",
        "replace": "            pass",
        "runner": {"kind": "python", "probe": "equip_outfit_align"},
        "description": "equip_outfit aligns origin-authored .blend outfits onto translated/rotated rigs",
    },
    {
        "id": "py_vse_trim_single_image_hold",
        "file": "python/bridge/vse.py",
        "find": '        strip.type == "IMAGE"\n        and len(getattr(strip, "elements", ())) == 1',
        "replace": '        False and strip.type == "IMAGE"\n        and len(getattr(strip, "elements", ())) == 1',
        "runner": {"kind": "python", "probe": "vse_trim_still_hold"},
        "description": "vse_edit trim supports stretched single-image hold strips",
    },
    {
        "id": "py_common_armature_world_bounds",
        "file": "python/bridge/common.py",
        "find": '    elif obj.type == "ARMATURE":',
        "replace": '    elif False and obj.type == "ARMATURE":',
        "runner": {"kind": "python", "probe": "armature_world_bounds"},
        "description": "object_read world_bounds includes ARMATURE child meshes and bones",
    },
    {
        "id": "rust_camera_cut_manage_reject_range_keys",
        "file": "src/schemas.rs",
        "find": '            if action == "cut_manage" {',
        "replace": '            if false && action == "cut_manage" {',
        "runner": {"kind": "rust", "test": "test_cut_manage_rejects_range_frame_fields"},
        "description": "camera_timeline cut_manage rejects start_frame/end_frame range keys",
    },
    {
        "id": "py_render_storyboard_disable_filename_stamp",
        "file": "python/bridge/render.py",
        "find": "        sc.render.use_stamp_marker = sc.render.use_stamp_filename = sc.render.use_stamp_time = sc.render.use_stamp_date = sc.render.use_stamp_render_time = sc.render.use_stamp_scene = False",
        "replace": "        sc.render.use_stamp_marker = sc.render.use_stamp_filename = True; sc.render.use_stamp_time = sc.render.use_stamp_date = sc.render.use_stamp_render_time = sc.render.use_stamp_scene = False",
        "runner": {"kind": "python", "probe": "storyboard_stamps"},
        "description": "storyboard disables use_stamp_filename and broken use_stamp_marker",
    },
    {
        "id": "py_camera_set_keyframe_depsgraph_flush",
        "file": "python/bridge/camera.py",
        "find": '        bpy.context.view_layer.update()\n        if old_owner is not None and leaf is not None and frame != sc.frame_current:',
        "replace": '        if old_owner is not None and leaf is not None and frame != sc.frame_current:',
        "runner": {"kind": "python", "probe": "keyframe_depsgraph_flush"},
        "description": "set_keyframe flushes Blender 5.2 depsgraph so subsequent edits are not overwritten",
    },
    {
        "id": "py_rig_outfit_tag_companions",
        "file": "python/bridge/rig.py",
        "find": '                    for co in companions:\n                        co["mcp_outfit_slot"], co["mcp_outfit_owner"] = slot, rig.name',
        "replace": "                    for co in companions:\n                        pass",
        "runner": {"kind": "python", "probe": "outfit_companion_cleanup"},
        "description": "equip_outfit tags non-mesh companion objects in appended collections so replace_existing cleans them",
    },
    {
        "id": "py_camera_cleanup_orbit_helpers",
        "file": "python/bridge/camera.py",
        "find": "    _cleanup_orbit_helpers(cam_obj, orbit_refs)\n    bpy.context.view_layer.update()\n    if samples:",
        "replace": "    pass\n    bpy.context.view_layer.update()\n    if samples:",
        "runner": {"kind": "python", "probe": "orbit_helper_cleanup"},
        "description": "animate_camera removes unused _mcp_orbit_* empties when switching away from orbit",
    },
    {
        "id": "py_rig_set_ik_clear_previous",
        "file": "python/bridge/rig.py",
        "find": "        chain.reverse()\n        _clear_mcp_ik_constraints(pb)",
        "replace": "        chain.reverse()",
        "runner": {"kind": "python", "probe": "rig_live_ik_replace"},
        "description": "set_ik clears prior MCP_IK constraints and targets on the same bone before installing new IK",
    },
    {
        "id": "py_rig_reset_pose_clear_live_ik",
        "file": "python/bridge/rig.py",
        "find": "        for pb in arm_obj.pose.bones:\n            _clear_mcp_ik_constraints(pb)",
        "replace": "        for pb in arm_obj.pose.bones:",
        "runner": {"kind": "python", "probe": "rig_reset_pose_clears_ik"},
        "description": "reset_pose removes live MCP_IK constraints and unused target empties on the reset armature",
    },
    {
        "id": "py_wave4_bone_body_guard",
        "file": "python/bridge/rig.py",
        "find": '        body = _default_outfit_body(rig)',
        "replace": '        body = None',
        "runner": {"kind": "python", "probe": "wave4_bone_body_guard"},
        "description": "equip_outfit resolves the default body and rejects equipping it",
    },
    {
        "id": "py_wave4_shared_mesh_isolation",
        "file": "python/bridge/rig.py",
        "find": '    if o.type == "MESH" and o.data is not None and o.data.users > 1:',
        "replace": '    if False and o.type == "MESH" and o.data is not None and o.data.users > 1:',
        "runner": {"kind": "python", "probe": "wave4_shared_mesh_isolation"},
        "description": "equip_outfit isolates shared outfit mesh data before mutating vertex groups",
    },
    {
        "id": "py_wave4_orbit_helper_ownership",
        "file": "python/bridge/camera.py",
        "find": '        if o.type == "EMPTY" and (o.get(_ORBIT_HELPER_TAG) == cam_obj.name or o.as_pointer() in ref_ids)',
        "replace": "        if True",
        "runner": {"kind": "python", "probe": "wave4_orbit_helper_ownership"},
        "description": "orbit helper cleanup only deletes tagged/referenced EMPTY helpers, never user meshes",
    },
    {
        "id": "py_wave4_frame_shot_ortho_portrait",
        "file": "python/bridge/camera.py",
        "find": '            if sensor_fit == "VERTICAL" or (sensor_fit == "AUTO" and aspect < 1.0):',
        "replace": "            if False:",
        "runner": {"kind": "python", "probe": "wave4_frame_shot_ortho_portrait"},
        "description": "frame_shot ORTHO respects portrait/VERTICAL sensor fit",
    },
    {
        "id": "py_wave4_frame_shot_persp_ultrawide",
        "file": "python/bridge/camera.py",
        "find": """            frame = cd.view_frame(scene=sc)
            tan_hx = max(abs(float(c.x) / float(c.z)) if abs(float(c.z)) > 1e-9 else 0.0 for c in frame)
            tan_hy = max(abs(float(c.y) / float(c.z)) if abs(float(c.z)) > 1e-9 else 0.0 for c in frame)""",
        "replace": """            tan_hx = math.tan(max(0.05, float(cd.angle_x)) * 0.5)
            tan_hy = math.tan(max(0.05, float(cd.angle_y)) * 0.5)""",
        "runner": {"kind": "python", "probe": "wave4_frame_shot_persp_ultrawide"},
        "description": "frame_shot PERSP derives FOV tangents from view_frame for ultrawide aspect",
    },
    {
        "id": "py_wave4_ik_use_tail_false_bake",
        "file": "python/bridge/rig.py",
        "find": """        if use_tail:
            chain, cur = [pb], pb""",
        "replace": """        if True:
            chain, cur = [pb], pb""",
        "runner": {"kind": "python", "probe": "wave4_ik_use_tail_false_bake"},
        "description": "set_ik(use_tail=False) bakes the solved ancestor chain including upper arm",
    },
    {
        "id": "py_wave4_object_delete_helper_cleanup",
        "file": "python/bridge/objects.py",
        "find": "    for hname in helpers:\n        _remove_helper_if_unused(hname)",
        "replace": "    for hname in []:\n        _remove_helper_if_unused(hname)",
        "runner": {"kind": "python", "probe": "wave4_object_delete_helpers"},
        "description": "object_delete removes orphaned orbit/IK helper empties after deleting owners",
    },
    {
        "id": "py_wave4_strip_outfit_tags",
        "file": "python/bridge/objects.py",
        "find": "        d = obj.copy()\n        _strip_outfit_tags(d)",
        "replace": "        d = obj.copy()\n        pass",
        "runner": {"kind": "python", "probe": "wave4_strip_outfit_tags"},
        "description": "placement copies drop mcp_outfit tags so slot replacement does not delete detached copies",
    },
    {
        "id": "py_wave4_easing_data_paths",
        "file": "python/bridge/camera.py",
        "find": "        if fc.data_path not in data_paths:\n            continue",
        "replace": "        if False:\n            continue",
        "runner": {"kind": "python", "probe": "wave4_easing_data_paths"},
        "description": "animate_camera easing only rewrites target F-curve data paths",
    },
    {
        "id": "py_wave4_hdri_corrupt_precheck",
        "file": "python/bridge/scene.py",
        "find": "    if img.size[0] <= 0 or img.size[1] <= 0 or not img.has_data:",
        "replace": "    if False:",
        "runner": {"kind": "python", "probe": "wave4_hdri_corrupt_precheck"},
        "description": "world_hdri_path corrupt image preflight rejects before mutating scene/world",
    },
    {
        "id": "py_wave4_workbench_aa_preserve",
        "file": "python/bridge/scene.py",
        "find": "        if \"render_aa\" in params or engine_explicit:\n            aa = str(params.get(\"render_aa\", \"8\")).upper()",
        "replace": "        if True:\n            aa = str(params.get(\"render_aa\", \"8\")).upper()",
        "runner": {"kind": "python", "probe": "wave4_workbench_aa_preserve"},
        "description": "update_settings without render_aa preserves Workbench render_aa",
    },
    {
        "id": "py_wave4_object_material_assign",
        "file": "python/bridge/materials.py",
        "find": "        while len(obj.material_slots) <= slot_idx:\n            obj.data.materials.append(None)\n        obj.material_slots[slot_idx].material = mat",
        "replace": "        while len(obj.material_slots) <= slot_idx:\n            obj.data.materials.append(None)\n        obj.data.materials[slot_idx] = mat",
        "runner": {"kind": "python", "probe": "wave4_object_material_assign"},
        "description": "material assign updates OBJECT-linked slot without mutating shared mesh data",
    },
    {
        "id": "py_wave4_line_uv_fallback",
        "file": "python/bridge/materials.py",
        "find": "    if span_u < 1e-5 or span_v < 1e-5:",
        "replace": "    if span_u < 1e-5 and span_v < 1e-5:",
        "runner": {"kind": "python", "probe": "wave4_line_uv_fallback"},
        "description": "1D line-shaped UVs trigger degenerate BOX fallback",
    },
    {
        "id": "py_wave4_external_material_uv_fallback",
        "file": "python/bridge/materials.py",
        "find": "            if not force_box and any(k in params for k, *_ in _TEX_SPECS):\n                force_box = _material_uv_fallback(mat, params, force_box)",
        "replace": "            if False and any(k in params for k, *_ in _TEX_SPECS):\n                force_box = _material_uv_fallback(mat, params, force_box)",
        "runner": {"kind": "python", "probe": "wave4_external_material_uv_fallback"},
        "description": "external glTF material update with textures runs degenerate-UV fallback check",
    },
    {
        "id": "py_wave4_bounds_direct_only",
        "file": "python/bridge/common.py",
        "find": "        else:\n            match = (not oi.is_instance) and original == obj",
        "replace": "        else:\n            match = original == obj",
        "runner": {"kind": "python", "probe": "wave4_bounds_direct_only"},
        "description": "_inspect_world_bounds excludes remote collection instances from source object bounds",
    },
    {
        "id": "py_wave4_quad_view_bad_camera",
        "file": "python/bridge/render.py",
        "find": "        if params.get(\"camera_name\"):\n            qcam = _get_object(params[\"camera_name\"])\n            if qcam.type != \"CAMERA\":\n                raise BridgeError(\"INVALID_PARAMS\", f\"Object '{qcam.name}' is not a CAMERA\")",
        "replace": "        if False and params.get(\"camera_name\"):\n            qcam = _get_object(params[\"camera_name\"])\n            if qcam.type != \"CAMERA\":\n                raise BridgeError(\"INVALID_PARAMS\", f\"Object '{qcam.name}' is not a CAMERA\")",
        "runner": {"kind": "python", "probe": "wave4_quad_view_bad_camera"},
        "description": "render_capture quad_view rejects missing/invalid camera_name",
    },
    {
        "id": "py_wave4_vse_cross_remove_order",
        "file": "python/bridge/vse.py",
        "find": """def _vse_remove_strips(se, strips) -> list[str]:
    removed = []
    for strip in sorted(strips, key=_vse_effect_rank):
        try:
            name = strip.name
        except ReferenceError:
            continue
        current = se.strips.get(name)
        if current is None:
            continue
        se.strips.remove(current)
        removed.append(name)
    return removed""",
        "replace": """def _vse_remove_strips(se, strips) -> list[str]:
    removed = []
    for strip in strips:
        se.strips.remove(strip)
        removed.append(strip.name)
    return removed""",
        "runner": {"kind": "python", "probe": "wave4_vse_cross_remove"},
        "description": "VSE arrange remove/reset removes dependent CROSS strips first and skips stale handles",
    },
    {
        "id": "py_wave4_vse_cross_move_guard",
        "file": "python/bridge/vse.py",
        "find": "                _vse_validate_dependent_effects(scene, se)",
        "replace": "                pass",
        "runner": {"kind": "python", "probe": "wave4_vse_cross_move_guard"},
        "description": "vse arrange place rejects broken/colliding dependent CROSS spans and rolls back",
    },
    {
        "id": "py_wave4_vse_subtitle_rna_rollback",
        "file": "python/bridge/vse.py",
        "find": """            try:
                state[name] = _vse_snapshot_value(getattr(strip, name))
            except (ReferenceError, RuntimeError):
                continue""",
        "replace": """            try:
                state[name] = __import__("copy").deepcopy(getattr(strip, name))
            except Exception:
                pass""",
        "runner": {"kind": "python", "probe": "wave4_vse_subtitle_rna_rollback"},
        "description": "VSE rollback snapshots bpy_prop_array/VectorFont strip properties instead of deepcopy",
    },
    {
        "id": "py_wave4_vse_subtitle_partial_update",
        "file": "python/bridge/vse.py",
        "find": """        start = (
            _opt_int(item, "timeline_start", 0, lo=1, hi=10_000_000)
            if "timeline_start" in item
            else int(strip.frame_final_start)
        )""",
        "replace": """        start = (
            _opt_int(item, "timeline_start", 0, lo=1, hi=10_000_000)
            if "timeline_start" in item
            else int(scene.frame_start)
        )""",
        "runner": {"kind": "python", "probe": "wave4_vse_subtitle_partial_update"},
        "description": "vse subtitle partial update preserves existing timing and style fields",
    },
    {
        "id": "py_wave4_vse_render_resolution_percentage",
        "file": "python/bridge/vse.py",
        "find": """    resolution_percentage = (
        _opt_int(params, "resolution_percentage", 100, lo=1, hi=1000)
        if "resolution_percentage" in params
        else int(scene.render.resolution_percentage)
    )""",
        "replace": """    resolution_percentage = (
        _opt_int(params, "resolution_percentage", 100, lo=1, hi=1000)
        if "resolution_percentage" in params
        else 100
    )""",
        "runner": {"kind": "python", "probe": "wave4_vse_render_resolution_percentage"},
        "description": "vse render defaults resolution_percentage to the scene value",
    },
    {
        "id": "py_wave4_vse_setup_frame_current",
        "file": "python/bridge/vse.py",
        "find": """        if frame_current is not None:
            scene.frame_set(int(frame_current))""",
        "replace": """        if False:
            scene.frame_set(int(frame_current))""",
        "runner": {"kind": "python", "probe": "wave4_vse_setup_frame_current"},
        "description": "vse setup applies the validated frame_current to the scene",
    },
    {
        "id": "py_wave4_vse_sound_cleanup",
        "file": "python/bridge/vse.py",
        "find": """        for sound in list(bpy.data.sounds):
            if sound.as_pointer() not in self.sounds_before and sound.users == 0:
                try:
                    bpy.data.sounds.remove(sound)
                except (RuntimeError, ReferenceError):
                    pass""",
        "replace": "        pass",
        "runner": {"kind": "python", "probe": "wave4_vse_sound_cleanup"},
        "description": "failed VSE audio batch rollback removes orphan sound datablocks",
    },
    {
        "id": "py_wave5_orm_inline_multiply",
        "file": "python/bridge/materials.py",
        "find": "    if isinstance(value, (int, float)) and len(sock.links) == 1:",
        "replace": "    if False and isinstance(value, (int, float)) and len(sock.links) == 1:",
        "runner": {"kind": "python", "probe": "wave5_orm_inline_multiply"},
        "description": "material update inserts in-line Math MULTIPLY to preserve direct glTF ORM links",
    },
    {
        "id": "py_wave5_orbit_world_bake",
        "file": "python/bridge/camera.py",
        "find": """        frames_to_bake = [
            f for f in range(orb_start, orb_end + 1, step)
            if not (f_start <= f <= f_end)
        ]""",
        "replace": "        frames_to_bake = []",
        "runner": {"kind": "python", "probe": "wave5_orbit_world_bake"},
        "description": "animate_camera bakes preserved orbit world keys before detaching pivot",
    },
    {
        "id": "py_wave5_disjoint_handheld",
        "file": "python/bridge/camera.py",
        "find": """        for m in list(fc.modifiers):
            if m.type != "NOISE":
                continue
            if not (m.name == _MCP_HANDHELD_NOISE or m.name.startswith(_MCP_HANDHELD_NOISE + ".")):
                continue
            overlaps = (not m.use_restricted_range) or (
                float(m.frame_start) <= float(f_end) and float(m.frame_end) >= float(f_start)
            )
            if overlaps:
                fc.modifiers.remove(m)""",
        "replace": """        for m in list(fc.modifiers):
            if m.type == "NOISE" and m.name == _MCP_HANDHELD_NOISE:
                fc.modifiers.remove(m)""",
        "runner": {"kind": "python", "probe": "wave5_disjoint_handheld"},
        "description": "chained animate_camera preserves disjoint earlier handheld noise modifiers",
    },
    {
        "id": "py_wave5_hidden_collection_render",
        "file": "python/bridge/render.py",
        "find": '        if bool(getattr(col, "hide_render", False)):\n            return',
        "replace": '        if False and bool(getattr(col, "hide_render", False)):\n            return',
        "runner": {"kind": "python", "probe": "wave5_hidden_collection_render"},
        "description": "OpenPose and silhouette auto-discovery exclude collection.hide_render armatures",
    },
    {
        "id": "py_wave5_save_file_compress",
        "file": "python/bridge/scene.py",
        "find": """        elif "compress" in params:
            compress = _opt_bool(params, "compress", True)""",
        "replace": """        elif "compress" in params:
            compress = _opt_bool(params, "use_save_compress", True)""",
        "runner": {"kind": "python", "probe": "wave5_save_file_compress"},
        "description": "scene_manage save_file honors compress parameter",
    },
    {
        "id": "py_wave5_vse_save_absolute",
        "file": "python/bridge/vse.py",
        "find": '    absolute = [m["strip"] for m in media if not m["relative"]]',
        "replace": "    absolute = list(absolute)",
        "runner": {"kind": "python", "probe": "wave5_vse_save_absolute"},
        "description": "vse_edit save recomputes absolute_strips after relative remap",
    },
    {
        "id": "py_wave5_sequence_cut_cameras",
        "file": "python/bridge/render.py",
        "find": '                frame_cam = bpy.data.objects[st["cam_plan"][f]]',
        "replace": "                frame_cam = cam_obj",
        "runner": {"kind": "python", "probe": "wave5_sequence_cut_cameras"},
        "description": "render_capture sequence resolves per-frame mcp_cuts cameras when camera_name omitted",
    },
    {
        "id": "py_wave5_bridge_repo_precedence",
        "file": "python/blender_mcp_bridge.py",
        "find": "    if _has_stale_bridge(root):",
        "replace": "    if False and _has_stale_bridge(root):",
        "runner": {"kind": "python", "probe": "wave5_bridge_repo_precedence"},
        "description": "direct bridge execution evicts stale preloaded bridge module and singleton",
    },
    {
        "id": "py_wave6_vse_trim_validate_dependent_effects",
        "file": "python/bridge/vse.py",
        "find": "            _vse_move_strip(scene, strip, target_channel, target_start)\n            _vse_validate_dependent_effects(scene, se)",
        "replace": "            _vse_move_strip(scene, strip, target_channel, target_start)",
        "runner": {"kind": "python", "probe": "wave6_vse_trim_validate_dependent_effects"},
        "description": "vse_edit trim validates dependent CROSS effects and rolls back on broken overlap",
    },
    {
        "id": "py_wave6_scene_blend_not_found_guard",
        "file": "python/bridge/scene.py",
        "find": '    if not p.is_file():\n        raise BridgeError("NOT_FOUND", f"Blend file not found: {p}")',
        "replace": '    if False and not p.is_file():\n        raise BridgeError("NOT_FOUND", f"Blend file not found: {p}")',
        "runner": {"kind": "python", "probe": "wave6_scene_blend_not_found_guard"},
        "description": "scene_manage blend loaders return NOT_FOUND before opening missing files",
    },
    {
        "id": "wave7_rust_png_extension_guard",
        "file": "src/schemas.rs",
        "find": '    if !is_png {\n        return Err(invalid(format!(\n            "{} must end with .png (got \'{}\')",',
        "replace": '    if false && !is_png {\n        return Err(invalid(format!(\n            "{} must end with .png (got \'{}\')",',
        "runner": {"kind": "rust", "test": "test_wave7_png_output_extension_guard"},
        "description": "project_joints_2d output_path requires .png extension before touching files",
    },
    {
        "id": "wave7_rust_png_ops_extension_guard",
        "file": "src/png_ops.rs",
        "find": '    if !is_png {\n        return Err(McpError::new(',
        "replace": '    if false && !is_png {\n        return Err(McpError::new(',
        "runner": {"kind": "rust", "test": "test_wave7_png_ops_reject_non_png_destination_without_touching_file"},
        "description": "png_ops rasterizers reject non-.png destinations without truncating existing files",
    },
    {
        "id": "wave7_rust_metadata_only_8k_openpose",
        "file": "src/postprocess.rs",
        "find": "            let target_png = output_path.or_else(|| {",
        "replace": "            let _ = png_ops::checked_canvas_len(w, h)?;\n            let target_png = output_path.or_else(|| {",
        "runner": {"kind": "rust", "test": "test_wave7_metadata_only_8k_openpose_projection"},
        "description": "project_joints_2d metadata-only 8K projection skips raster pixel cap",
    },
    {
        "id": "wave7_rust_silhouette_mask_preview",
        "file": "src/postprocess.rs",
        "find": "                                if mask_map.len() == 1 {",
        "replace": "                                if mask_map.len() == 2 {",
        "runner": {"kind": "rust", "test": "test_wave7_silhouette_mask_single_preview_fallback"},
        "description": "single silhouette_mask fallback preview selection",
    },
    {
        "id": "wave7_rust_resolution_bounds",
        "file": "src/schemas.rs",
        "find": 'opt_i64_range(args, "resolution_x", 4, 65536, "scene_manage")?;',
        "replace": 'opt_i64_range(args, "resolution_x", 3, 65536, "scene_manage")?;',
        "runner": {"kind": "rust", "test": "test_wave7_scene_resolution_bounds"},
        "description": "scene_manage resolution_x lower bound 4",
    },
    {
        "id": "wave7_rust_material_pbr_bounds",
        "file": "src/schemas.rs",
        "find": 'let _ = opt_f64_range(args, key, 0.0, 1.0, "material_crud")?;',
        "replace": 'let _ = opt_f64_range(args, key, -10.0, 10.0, "material_crud")?;',
        "runner": {"kind": "rust", "test": "test_wave7_material_pbr_scalar_bounds"},
        "description": "material_crud metallic/roughness/alpha/transmission bounded to 0..1",
    },
    {
        "id": "wave7_py_oversize_openpose_preflight",
        "file": "python/bridge/render.py",
        "find": '    if mode in ("camera", "sequence") and "openpose" in passes:\n        eff_w, eff_h = _effective_resolution(sc)\n        if eff_w * eff_h > _MAX_CANVAS_PIXELS:',
        "replace": '    if False and mode in ("camera", "sequence") and "openpose" in passes:\n        eff_w, eff_h = _effective_resolution(sc)\n        if eff_w * eff_h > _MAX_CANVAS_PIXELS:',
        "runner": {"kind": "python", "probe": "wave7_oversize_openpose_preflight"},
        "description": "render.py rejects oversize OpenPose camera/sequence before creating output_dir or job",
    },
    {
        "id": "wave7_py_subtitle_edge_location",
        "file": "python/bridge/vse.py",
        "find": "        if 0.02 - 1e-5 <= x < 0.02:\n            x = 0.02\n        elif 0.98 < x <= 0.98 + 1e-5:\n            x = 0.98",
        "replace": "        if False and 0.02 - 1e-5 <= x < 0.02:\n            x = 0.02\n        elif False and 0.98 < x <= 0.98 + 1e-5:\n            x = 0.98",
        "runner": {"kind": "python", "probe": "wave7_subtitle_edge_location"},
        "description": "subtitle text-only update preserves stored float32 edge locations 0.02/0.98",
    },
    {
        "id": "wave7_py_vse_color_text_reject",
        "file": "python/bridge/vse.py",
        "find": '            elif strip.type == "TEXT":\n                raise BridgeError(\n                    "INVALID_PARAMS",\n                    f"Color adjustment is not supported for TEXT strip \'{strip.name}\'",\n                )',
        "replace": '            elif strip.type == "TEXT":\n                continue',
        "runner": {"kind": "python", "probe": "wave7_vse_color_text_reject"},
        "description": "vse_edit color rejects explicit TEXT strip targets",
    },
    {
        "id": "wave7_py_scene_resolution_bounds",
        "file": "python/bridge/scene.py",
        "find": '    for key in ("resolution_x", "resolution_y"):\n        if key in params:\n            _opt_int(params, key, 1, lo=4, hi=65536)',
        "replace": '    for key in ("resolution_x", "resolution_y"):\n        if key in params:\n            _opt_int(params, key, 1, lo=1, hi=65536)',
        "runner": {"kind": "python", "probe": "wave7_scene_resolution_bounds"},
        "description": "scene.py update_settings validates resolution_x/y 4..65536 before mutation",
    },
    {
        "id": "wave7_py_material_pbr_bounds",
        "file": "python/bridge/materials.py",
        "find": '    for key in ("metallic", "roughness", "alpha", "transmission"):\n        if key in params:\n            _finite_number(params[key], key, 0.0, 1.0)',
        "replace": '    for key in ("metallic", "roughness", "alpha", "transmission"):\n        if key in params:\n            _finite_number(params[key], key)',
        "runner": {"kind": "python", "probe": "wave7_material_pbr_bounds"},
        "description": "materials.py enforces metallic/roughness/alpha/transmission 0..1",
    },
    {
        "id": "py_wave7_b2_collection_delete_keep_objects",
        "file": "python/bridge/objects.py",
        "find": """            for ob in list(col.objects):
                if any(uc != col for uc in ob.users_collection):
                    continue
                if ob.name not in surviving_parent.objects:
                    surviving_parent.objects.link(ob)""",
        "replace": """            for ob in list(col.objects):
                if False and any(uc != col for uc in ob.users_collection):
                    continue
                if False and ob.name not in surviving_parent.objects:
                    surviving_parent.objects.link(ob)""",
        "runner": {"kind": "python", "probe": "wave7_b2_collection_delete_keep_objects"},
        "description": "collection_crud delete(delete_objects=false) re-links objects with no surviving collection",
    },
    {
        "id": "py_wave7_b2_collection_delete_nested",
        "file": "python/bridge/objects.py",
        "find": """        if _opt_bool(params, "delete_objects", False):
            descendant_cols = list(col.children_recursive)""",
        "replace": """        if _opt_bool(params, "delete_objects", False):
            descendant_cols = []""",
        "runner": {"kind": "python", "probe": "wave7_b2_collection_delete_nested"},
        "description": "collection_crud delete(delete_objects=true) removes nested descendant collections and objects",
    },
    {
        "id": "py_wave7_b2_collection_delete_ik_helper",
        "file": "python/bridge/objects.py",
        "find": """            for ob_name in all_obj_names:
                ob = bpy.data.objects.get(ob_name)
                if ob is not None:
                    _delete_object_with_helpers(ob)""",
        "replace": """            for ob_name in all_obj_names:
                ob = bpy.data.objects.get(ob_name)
                if ob is not None:
                    bpy.data.objects.remove(ob, do_unlink=True)""",
        "runner": {"kind": "python", "probe": "wave7_b2_collection_delete_ik_helper"},
        "description": "collection_crud delete(delete_objects=true) removes live IK helper empties with deleted rigs",
    },
    {
        "id": "py_wave7_b2_linked_object_edit_guard",
        "file": "python/bridge/objects.py",
        "find": """    if obj.library is not None:
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Object '{obj.name}' is library-linked from '{obj.library.filepath}' and cannot be edited directly; append or create a local override first",
        )""",
        "replace": """    if False and obj.library is not None:
        raise BridgeError(
            "CONTEXT_ERROR",
            f"Object '{obj.name}' is library-linked from '{obj.library.filepath}' and cannot be edited directly; append or create a local override first",
        )""",
        "runner": {"kind": "python", "probe": "wave7_b2_linked_object_edit_guard"},
        "description": "object_update rejects library-linked objects before mutating fields",
    },
    {
        "id": "py_wave7_b2_animated_apply_transform_guard",
        "file": "python/bridge/objects.py",
        "find": """    if apply_transform:
        if _has_transform_animation(obj):""",
        "replace": """    if apply_transform:
        if False and _has_transform_animation(obj):""",
        "runner": {"kind": "python", "probe": "wave7_b2_animated_apply_transform_guard"},
        "description": "apply_transform rejects objects with active transform F-curves",
    },
    {
        "id": "py_wave7_b2_posed_armature_guard",
        "file": "python/bridge/objects.py",
        "find": """        if obj.type == "ARMATURE" and _armature_has_pose(obj) and _has_non_identity_transform(obj, loc_val, rot_val, scale_val):""",
        "replace": """        if False and obj.type == "ARMATURE" and _armature_has_pose(obj) and _has_non_identity_transform(obj, loc_val, rot_val, scale_val):""",
        "runner": {"kind": "python", "probe": "wave7_b2_posed_armature_guard"},
        "description": "apply_transform rejects posed armatures with non-identity transforms",
    },
    {
        "id": "py_wave7_b2_collection_instance_snap",
        "file": "python/bridge/common.py",
        "find": """    if obj.type == "EMPTY" and obj.instance_type == "COLLECTION" and obj.instance_collection is not None:
        inst_support = _collection_instance_support(obj, d, depsgraph)""",
        "replace": """    if False and obj.type == "EMPTY" and obj.instance_type == "COLLECTION" and obj.instance_collection is not None:
        inst_support = _collection_instance_support(obj, d, depsgraph)""",
        "runner": {"kind": "python", "probe": "wave7_b2_collection_instance_snap"},
        "description": "snap_to computes support from evaluated collection instance geometry",
    },
    {
        "id": "py_wave7_b2_modifier_none_guard",
        "file": "python/bridge/objects.py",
        "find": """        if mod is None:
            raise BridgeError(
                "INVALID_PARAMS", f"Modifier type '{mtype}' is not supported on {obj.type} object '{obj.name}'"
            )""",
        "replace": """        if False and mod is None:
            raise BridgeError(
                "INVALID_PARAMS", f"Modifier type '{mtype}' is not supported on {obj.type} object '{obj.name}'"
            )""",
        "runner": {"kind": "python", "probe": "wave7_b2_modifier_none_guard"},
        "description": "modifier_crud create returns structured INVALID_PARAMS when modifiers.new returns None",
    },
    {
        "id": "py_wave7_b2_modifier_pointer_validation",
        "file": "python/bridge/objects.py",
        "find": """        if prop is not None and prop.type == "POINTER" and coerced is not None:
            if mod.type == "ARMATURE" and k == "object" and getattr(coerced, "type", None) != "ARMATURE":
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"Incompatible {type(coerced).__name__} '{getattr(coerced, 'name', coerced)}' for modifier setting '{k}' on '{mod.name}'",
                )
            if getattr(mod, k) != coerced:
                raise BridgeError(
                    "INVALID_PARAMS",
                    f"Incompatible {type(coerced).__name__} '{getattr(coerced, 'name', coerced)}' for modifier setting '{k}' on '{mod.name}'",
                )""",
        "replace": """        if False and prop is not None and prop.type == "POINTER" and coerced is not None:
            pass""",
        "runner": {"kind": "python", "probe": "wave7_b2_modifier_pointer_validation"},
        "description": "modifier pointer settings validate ARMATURE object type and RNA readback",
    },
    {
        "id": "py_wave7_b2_modifier_curve_apply_error",
        "file": "python/bridge/objects.py",
        "find": """        except RuntimeError as exc:
            _restore_data()
            raise BridgeError(
                "CONTEXT_ERROR",
                f"Cannot apply modifier '{mod_name}' on {obj.type} object '{obj.name}': {exc}",
            ) from exc""",
        "replace": """        except RuntimeError as exc:
            _restore_data()
            raise""",
        "runner": {"kind": "python", "probe": "wave7_b2_modifier_curve_apply_error"},
        "description": "modifier_crud apply converts RuntimeError (e.g. curve apply) into structured CONTEXT_ERROR",
    },
    {
        "id": "py_wave7_b2_corrupt_texture_preflight",
        "file": "python/bridge/materials.py",
        "find": """            if img.size[0] <= 0 or img.size[1] <= 0:
                if img.as_pointer() not in before_ptrs and all(c.as_pointer() != img.as_pointer() for c in created):
                    created.append(img)
                raise BridgeError("IO_ERROR", f"Cannot decode texture image '{p}'")""",
        "replace": """            if False:
                raise BridgeError("IO_ERROR", f"Cannot decode texture image '{p}'")""",
        "runner": {"kind": "python", "probe": "wave7_b2_corrupt_texture_preflight"},
        "description": "material_crud rejects corrupt/undecodable textures with IO_ERROR before creating material",
    },
    {
        "id": "py_wave7_b2_library_missing_members_guard",
        "file": "python/bridge/scene.py",
        "find": """        if missing_cols or missing_objs:
            missing_parts = []""",
        "replace": """        if False and (missing_cols or missing_objs):
            missing_parts = []""",
        "runner": {"kind": "python", "probe": "wave7_b2_library_missing_members_guard"},
        "description": "append_blend/link_blend reject missing requested library members with NOT_FOUND",
    },
    {
        "id": "py_wave7_b2_collection_create_hide_flags",
        "file": "python/bridge/objects.py",
        "find": """        col = bpy.data.collections.new(cname)
        if hide_viewport_val is not None:
            col.hide_viewport = hide_viewport_val
        if hide_render_val is not None:
            col.hide_render = hide_render_val""",
        "replace": """        col = bpy.data.collections.new(cname)
        if False and hide_viewport_val is not None:
            col.hide_viewport = hide_viewport_val
        if False and hide_render_val is not None:
            col.hide_render = hide_render_val""",
        "runner": {"kind": "python", "probe": "wave7_b2_collection_create_hide_flags"},
        "description": "collection_crud create applies and validates hide_viewport/hide_render",
    },
    {
        "id": "py_wave7_b2_animated_copy_offset_step",
        "file": "python/bridge/objects.py",
        "find": """                _copy_id_action(obj, dup, cache)
                _shift_action_location_fcurves(dup, step * i)""",
        "replace": """                _copy_id_action(obj, dup, cache)""",
        "runner": {"kind": "python", "probe": "wave7_b2_animated_copy_offset_step"},
        "description": "animated COPY duplicates shift copied location F-curves by offset_step",
    },
    {
        "id": "py_wave7_b2_object_read_missing_collection",
        "file": "python/bridge/objects.py",
        "find": """    col = None
    if col_filter is not None:
        col = bpy.data.collections.get(col_filter)
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{col_filter}' not found")""",
        "replace": """    col = None
    if False and col_filter is not None:
        col = bpy.data.collections.get(col_filter)
        if col is None:
            raise BridgeError("NOT_FOUND", f"Collection '{col_filter}' not found")""",
        "runner": {"kind": "python", "probe": "wave7_b2_object_read_missing_collection"},
        "description": "named object_read validates collection existence before returning object",
    },
    {
        "id": "py_wave7_b2_parent_bone_collection_response",
        "file": "python/bridge/objects.py",
        "find": """            if char_col is None or obj.name not in char_col.objects:
                final_cols = [c.name for c in obj.users_collection if c != bpy.context.scene.collection]
                parent_res["character_collection"] = final_cols[0] if final_cols else None""",
        "replace": """            if char_col is None or obj.name not in char_col.objects:
                pass""",
        "runner": {"kind": "python", "probe": "wave7_b2_parent_bone_collection_response"},
        "description": "object_update parent_bone response clears character_collection when collection move removes membership",
    },
    {
        "id": "py_wave7_b3_heat_body_guard",
        "file": "python/bridge/rig.py",
        "find": """    else:
        body = _default_outfit_body(rig)""",
        "replace": """    elif bind_mode in ("auto", "weights", "bone"):
        body = _default_outfit_body(rig)""",
        "runner": {"kind": "python", "probe": "wave7_b3_heat_body_guard"},
        "description": "equip_outfit(heat) resolves the default body and rejects equipping it",
    },
    {
        "id": "py_wave7_b3_t_pose_arms",
        "file": "python/bridge/rig.py",
        "find": '"t_pose": {"upper_arm.L": [0.0, 0.0, -90.0], "upper_arm.R": [0.0, 0.0, 90.0]},',
        "replace": '"t_pose": {"upper_arm.L": [0.0, 82.0, 0.0], "upper_arm.R": [0.0, -82.0, 0.0]},',
        "runner": {"kind": "python", "probe": "wave7_b3_pose_presets_arms"},
        "description": "t_pose abducts upper arms sideways to shoulder height",
    },
    {
        "id": "py_wave7_b3_a_pose_arms",
        "file": "python/bridge/rig.py",
        "find": '"a_pose": {"upper_arm.L": [0.0, 0.0, -45.0], "upper_arm.R": [0.0, 0.0, 45.0]},',
        "replace": '"a_pose": {"upper_arm.L": [0.0, 35.0, 0.0], "upper_arm.R": [0.0, -35.0, 0.0]},',
        "runner": {"kind": "python", "probe": "wave7_b3_pose_presets_arms"},
        "description": "a_pose abducts upper arms downward and outward",
    },
    {
        "id": "py_wave7_b3_mirror_pose_paired_translation",
        "file": "python/bridge/rig.py",
        "find": """            pb_dst.location = r_dst.inverted() @ (mx @ (r_src @ pb_src.location))
            pb_dst.scale = pb_src.scale.copy()""",
        "replace": """            pass
            pb_dst.scale = pb_src.scale.copy()""",
        "runner": {"kind": "python", "probe": "wave7_b3_mirror_pose_translation"},
        "description": "mirror_pose mirrors paired bone-local translation across armature X",
    },
    {
        "id": "py_wave7_b3_mirror_pose_center_translation",
        "file": "python/bridge/rig.py",
        "find": '            is_center = not pb_src.name.endswith((".L", ".R"))',
        "replace": "            is_center = False",
        "runner": {"kind": "python", "probe": "wave7_b3_mirror_pose_translation"},
        "description": "mirror_pose mirrors center-bone X translation",
    },
    {
        "id": "py_wave7_b3_openpose_hide_render",
        "file": "python/bridge/rig.py",
        "find": "        if hit_obj is None or (hit_obj.name not in self_meshes and _is_object_render_visible(hit_obj, scene)):",
        "replace": "        if hit_obj is None or hit_obj.name not in self_meshes:",
        "runner": {"kind": "python", "probe": "wave7_b3_openpose_hide_render"},
        "description": "OpenPose occlusion skips render-hidden objects/collections",
    },
    {
        "id": "py_wave7_b3_openpose_shared_collection",
        "file": "python/bridge/rig.py",
        "find": """def _self_collection_mesh_names(arm_obj) -> set[str]:
    names = set()
    for o in bpy.data.objects:""",
        "replace": """def _self_collection_mesh_names(arm_obj) -> set[str]:
    names = set()
    for col in arm_obj.users_collection:
        if col != bpy.context.scene.collection:
            names.update(o.name for o in col.all_objects if o.type == "MESH")
    for o in bpy.data.objects:""",
        "runner": {"kind": "python", "probe": "wave7_b3_openpose_shared_collection"},
        "description": "OpenPose self-exemption ignores unrelated meshes in shared collections",
    },
    {
        "id": "py_wave7_b3_set_pose_unknown_key",
        "file": "python/bridge/rig.py",
        "find": """                unknown = sorted(k for k in rot_val if k not in ("rotation_deg", "location"))
                if unknown:""",
        "replace": """                unknown = []
                if unknown:""",
        "runner": {"kind": "python", "probe": "wave7_b3_set_pose_unknown_key"},
        "description": "set_pose rejects unknown bone transform keys",
    },
    {
        "id": "py_wave7_b3_set_pose_pose_preset",
        "file": "python/bridge/rig.py",
        "find": "                _apply_humanoid_pose_preset(arm_obj, pose_preset)",
        "replace": "                pass",
        "runner": {"kind": "python", "probe": "wave7_b3_set_pose_pose_preset"},
        "description": "set_pose applies pose_preset before bone overrides",
    },
    {
        "id": "py_wave7_b3_aim_bone_singular",
        "file": "python/bridge/rig.py",
        "find": "        if abs(arm_obj.matrix_world.determinant()) < 1e-9:",
        "replace": "        if False:",
        "runner": {"kind": "python", "probe": "wave7_b3_aim_bone_singular"},
        "description": "aim_bone rejects singular armature world matrices with CONTEXT_ERROR",
    },
    {
        "id": "py_wave7_b3_aim_bone_zero_direction",
        "file": "python/bridge/rig.py",
        "find": """            if dir_arm.length < 1e-6:
                raise BridgeError("INVALID_PARAMS", f"Aim target coincides with head of bone '{pb_cur.name}' (zero direction)")""",
        "replace": """            if dir_arm.length < 1e-6:
                return""",
        "runner": {"kind": "python", "probe": "wave7_b3_aim_bone_zero_direction"},
        "description": "aim_bone rejects zero-direction targets at the bone head",
    },
    {
        "id": "py_wave7_b3_project_joints_singular_name",
        "file": "python/bridge/rig.py",
        "find": '        has_single = "armature_name" in params and params["armature_name"] is not None',
        "replace": "        has_single = False",
        "runner": {"kind": "python", "probe": "wave7_b3_project_joints_singular_name"},
        "description": "project_joints_2d honors singular armature_name as an explicit target",
    },
    {
        "id": "py_wave7_b4_scaled_camera_depth",
        "file": "python/bridge/render.py",
        "find": "    cam_inv = cam_rigid.inverted()",
        "replace": "    cam_inv = cam_obj.matrix_world.inverted()",
        "runner": {"kind": "python", "probe": "wave7_b4_scaled_camera_depth"},
        "description": "automatic depth range uses unscaled rigid camera basis when camera is scaled",
    },
    {
        "id": "py_wave7_b4_sequence_per_frame_depth",
        "file": "python/bridge/render.py",
        "find": '        auto_depth = "depth" in passes and raw_depth is None',
        "replace": "        auto_depth = False",
        "runner": {"kind": "python", "probe": "wave7_b4_sequence_per_frame_depth"},
        "description": "sequence computes automatic depth range per cut/frame",
    },
    {
        "id": "py_wave7_b4_single_frame_cut_camera",
        "file": "python/bridge/render.py",
        "find": """        try:
            sc.frame_set(frame)
            if explicit_cam_name:""",
        "replace": """        try:
            if explicit_cam_name:""",
        "runner": {"kind": "python", "probe": "wave7_b4_single_frame_cut_camera"},
        "description": "single-frame render_capture resolves the cut camera after frame_set",
    },
    {
        "id": "py_wave7_b4_cut_read_missing_cameras",
        "file": "python/bridge/camera.py",
        "find": """            if cn:
                cobj = bpy.data.objects.get(cn)
                if cobj is None or cobj.type != "CAMERA":
                    missing_cameras.append({"name": rec.get("name"), "frame": rec.get("frame"), "camera": cn})
                    rec["camera"] = None""",
        "replace": """            if False and cn:
                cobj = bpy.data.objects.get(cn)
                if cobj is None or cobj.type != "CAMERA":
                    missing_cameras.append({"name": rec.get("name"), "frame": rec.get("frame"), "camera": cn})
                    rec["camera"] = None""",
        "runner": {"kind": "python", "probe": "wave7_b4_cut_read_missing_cameras"},
        "description": "cut_manage read reports missing cameras and clears dangling camera names",
    },
    {
        "id": "py_wave7_b4_dangling_cut_resolution",
        "file": "python/bridge/render.py",
        "find": """            cobj = bpy.data.objects.get(cn)
            if cobj is None or cobj.type != "CAMERA":
                raise BridgeError(
                    "NOT_FOUND",
                    f"Cut '{active.get('name')}' at frame {active_frame} references missing camera '{cn}'",
                )
            return cn""",
        "replace": """            cobj = bpy.data.objects.get(cn)
            if cobj is not None and cobj.type == "CAMERA":
                return cn""",
        "runner": {"kind": "python", "probe": "wave7_b4_dangling_cut_resolution"},
        "description": "sequence/mock_video reject active cut referencing a deleted camera",
    },
    {
        "id": "py_wave7_b4_storyboard_missing_camera",
        "file": "python/bridge/render.py",
        "find": """            if cobj is None:
                if fallback_obj is not None:
                    cobj = fallback_obj
                else:
                    raise BridgeError("NOT_FOUND", f"Storyboard cut {idx + 1} references missing camera '{cname_cam}'")""",
        "replace": """            if cobj is None:
                cobj = fallback_obj if fallback_obj is not None else sc.camera
                if cobj is None:
                    raise BridgeError("INVALID_PARAMS", f"Storyboard cut {idx + 1} has no valid camera")""",
        "runner": {"kind": "python", "probe": "wave7_b4_dangling_cut_resolution"},
        "description": "storyboard rejects a dangling cut camera unless an explicit fallback camera is supplied",
    },
    {
        "id": "py_wave7_b4_negative_timeline_start",
        "file": "python/bridge/camera.py",
        "find": '            _opt_int(params, "frame_start", sc.frame_start, lo=0, hi=1_048_574)',
        "replace": '            _opt_int(params, "frame_start", sc.frame_start, lo=-1_048_574, hi=1_048_574)',
        "runner": {"kind": "python", "probe": "wave7_b4_negative_timeline_start"},
        "description": "set_timeline rejects negative frame_start instead of clamping to 0",
    },
    {
        "id": "py_wave7_b4_duplicate_pass_dedupe",
        "file": "python/bridge/render.py",
        "find": "    passes = list(dict.fromkeys(passes))",
        "replace": "    passes = list(passes)",
        "runner": {"kind": "python", "probe": "wave7_b4_duplicate_pass_dedupe"},
        "description": "render_capture deduplicates repeated pass names preserving order",
    },
    {
        "id": "py_wave7_b4_beauty_only_characters",
        "file": "python/bridge/render.py",
        "find": """        if not people_summary:
            arms = [o for o in sc.objects if o.type == "ARMATURE" and not _is_hidden_from_render(o, sc, vl)]""",
        "replace": """        if False and not people_summary:
            arms = [o for o in sc.objects if o.type == "ARMATURE" and not _is_hidden_from_render(o, sc, vl)]""",
        "runner": {"kind": "python", "probe": "wave7_b4_beauty_only_characters"},
        "description": "beauty-only shot manifests include in-frame character summaries",
    },
    {
        "id": "py_wave7_b4_material_key_routing",
        "file": "python/bridge/camera.py",
        "find": '    if data_path.startswith("active_material."):',
        "replace": '    if False and data_path.startswith("active_material."):',
        "runner": {"kind": "python", "probe": "wave7_b4_material_keyframes"},
        "description": "camera_timeline routes MATERIAL data paths onto material / node_tree ID blocks",
    },
    {
        "id": "py_wave7_b4_material_list_keyframes",
        "file": "python/bridge/camera.py",
        "find": "        for mat in _attached_materials(obj):",
        "replace": "        for mat in []:",
        "runner": {"kind": "python", "probe": "wave7_b4_material_keyframes"},
        "description": "list_keyframes includes keyframes from attached materials and their node trees",
    },
    {
        "id": "py_wave7_b4_background_image_in_place",
        "file": "python/bridge/camera.py",
        "find": "    bg = bgs[-1] if len(bgs) else bgs.new()",
        "replace": "    bg = bgs.new()",
        "runner": {"kind": "python", "probe": "wave7_b4_background_image_in_place"},
        "description": "background_image updates an existing overlay in place instead of appending duplicates",
    },
    {
        "id": "py_wave7_b4_background_image_rollback",
        "file": "python/bridge/camera.py",
        "find": """    except BaseException:
        _restore_bg_entries(cam_obj.data, bg_snap)
        cam_obj.data.show_background_images = show_before""",
        "replace": """    except BaseException:
        pass
        cam_obj.data.show_background_images = show_before""",
        "runner": {"kind": "python", "probe": "wave7_b4_background_image_rollback"},
        "description": "background_image restores the previous overlay atomically on apply failure",
    },
    {
        "id": "rust_platform_macos_config_dir",
        "file": "src/platform.rs",
        "find": 'if comp == "application support" || comp == ".config" {',
        "replace": 'if comp == "application support disabled" || comp == ".config" {',
        "runner": {"kind": "rust", "test": "test_blender_config_dir_blocks_all_platforms"},
        "description": "macOS Application Support Blender config directory blocked",
    },
    {
        "id": "rust_platform_linux_config_dir",
        "file": "src/platform.rs",
        "find": 'if comp == "application support" || comp == ".config" {',
        "replace": 'if comp == "application support" {',
        "runner": {"kind": "rust", "test": "test_blender_config_dir_blocks_all_platforms"},
        "description": "Linux .config Blender config directory blocked",
    },
    {
        "id": "rust_platform_roots_split_windows",
        "file": "src/platform.rs",
        "find": """    let delimiter = match os {
        HostOs::Windows => ';',
        HostOs::MacOs | HostOs::Linux => ':',
    };""",
        "replace": """    let delimiter = match os {
        HostOs::Windows => ':',
        HostOs::MacOs | HostOs::Linux => ':',
    };""",
        "runner": {"kind": "rust", "test": "test_split_and_join_roots_env_platform_delimiters"},
        "description": "Windows BLENDER_MCP_ROOTS splits only on ';'",
    },
    {
        "id": "py_platform_macos_config_dir",
        "file": "python/bridge/platform_compat.py",
        "find": '        if part in ("application support", ".config"):',
        "replace": '        if part in ("application support disabled", ".config"):',
        "runner": {"kind": "python", "probe": "platform_policies"},
        "description": "Python macOS Blender config directory blocked",
    },
    {
        "id": "py_platform_linux_config_dir",
        "file": "python/bridge/platform_compat.py",
        "find": '        if part in ("application support", ".config"):',
        "replace": '        if part in ("application support", ".config disabled"):',
        "runner": {"kind": "python", "probe": "platform_policies"},
        "description": "Python Linux .config Blender config directory blocked",
    },
    {
        "id": "py_platform_roots_split_windows",
        "file": "python/bridge/platform_compat.py",
        "find": '        return [_windows_path(part.strip()) for part in raw.split(";") if part.strip()]',
        "replace": '        return [_windows_path(part.strip()) for part in raw.replace(";", ":").split(":") if part.strip()]',
        "runner": {"kind": "python", "probe": "platform_policies"},
        "description": "Python Windows BLENDER_MCP_ROOTS splits only on ';'",
    },
    {
        "id": "py_platform_roots_split_posix",
        "file": "python/bridge/platform_compat.py",
        "find": '    return [_posix_path(part.strip()) for part in raw.split(":") if part.strip()]',
        "replace": '    return [_posix_path(part.strip()) for part in raw.replace(";", ":").split(":") if part.strip()]',
        "runner": {"kind": "python", "probe": "platform_policies"},
        "description": "Python POSIX BLENDER_MCP_ROOTS splits only on ':' and preserves ';' in paths",
    },
    {
        "id": "py_transport_posix_watchdog_reparent",
        "file": "python/bridge/transport.py",
        "find": "    if direct_parent and getppid() != parent_pid:",
        "replace": "    if False and direct_parent and getppid() != parent_pid:",
        "runner": {"kind": "python", "probe": "posix_watchdog"},
        "description": "POSIX ParentWatchdog detects reparented child after parent death",
    },
    {
        "id": "py_vse_strict_explicit_encoder",
        "file": "python/bridge/vse.py",
        "find": '    explicit = requested != "auto"',
        "replace": "    explicit = False",
        "runner": {"kind": "python", "probe": "strict_explicit_encoder"},
        "description": "explicit VSE encoder never falls back after preflight failure",
    },
    {
        "id": "rust_config_relative_nonexistent_root",
        "file": "src/config.rs",
        "find": "let absolute = if path.is_relative() {",
        "replace": "let absolute = if false && path.is_relative() {",
        "runner": {"kind": "rust", "test": "test_relative_nonexistent_root_resolves_absolute_without_duplication"},
        "description": "relative nonexistent paths resolve against cwd without duplication",
    },
    {
        "id": "rust_platform_device_font_prefix",
        "file": "src/platform.rs",
        "find": '["?", rest @ ..] | [".", rest @ ..] => rest,',
        "replace": '["?", rest @ ..] => rest,',
        "runner": {"kind": "rust", "test": "test_system_font_dirs_accept_win32_device_prefixes"},
        "description": "device-prefixed system font directories recognized",
    },
    {
        "id": "rust_schemas_font_non_string",
        "file": "src/schemas.rs",
        "find": 'if let Some(font_value) = item.get("font") {',
        "replace": 'if let Some(font_value) = item.get("font").filter(|v| v.is_string()) {',
        "runner": {"kind": "rust", "test": "test_vse_subtitle_font_rejects_non_string_and_accepts_uppercase_relative_extensions"},
        "description": "non-string VSE subtitle font rejected",
    },
    {
        "id": "rust_schemas_font_uppercase_ext",
        "file": "src/schemas.rs",
        "find": "let lower_font = font.to_ascii_lowercase();",
        "replace": "let lower_font = font.to_string();",
        "runner": {"kind": "rust", "test": "test_vse_subtitle_font_rejects_non_string_and_accepts_uppercase_relative_extensions"},
        "description": "uppercase relative font extensions accepted",
    },
    {
        "id": "rust_session_try_reuse_ephemeral_port",
        "file": "src/session.rs",
        "find": """    pub fn try_reuse_existing_instance(&mut self) -> Result<bool, McpError> {
        if self.active_port == 0 {
            return self.discover_ephemeral_instance();
        }""",
        "replace": """    pub fn try_reuse_existing_instance(&mut self) -> Result<bool, McpError> {
        if self.active_port == 0 {
            return Ok(false);
        }""",
        "runner": {"kind": "rust", "test": "test_try_reuse_existing_instance_adopts_ephemeral_port"},
        "description": "try_reuse_existing_instance adopts ephemeral port from instance.json",
    },
    {
        "id": "rust_session_poll_ready_ephemeral_port",
        "file": "src/session.rs",
        "find": """            let mut probe_port = self.active_port;
            let candidate_token = if self.active_port == 0 {""",
        "replace": """            let mut probe_port = self.active_port;
            let candidate_token = if false && self.active_port == 0 {""",
        "runner": {"kind": "rust", "test": "test_poll_ready_adopts_ephemeral_port_from_instance_json"},
        "description": "poll_ready adopts ephemeral port from instance.json",
    },
    {
        "id": "rust_session_reset_ephemeral_port",
        "file": "src/session.rs",
        "find": """    fn reset_ephemeral_port_if_configured(&mut self) {
        if self.cfg.port == 0 && self.active_host.eq_ignore_ascii_case(&self.cfg.host) {
            self.active_port = 0;
        }
    }""",
        "replace": """    fn reset_ephemeral_port_if_configured(&mut self) {
        if false && self.cfg.port == 0 && self.active_host.eq_ignore_ascii_case(&self.cfg.host) {
            self.active_port = 0;
        }
    }""",
        "runner": {"kind": "rust", "test": "test_ephemeral_port_resets_on_shutdown_and_reconnect_adopts_new_port"},
        "description": "ephemeral active_port resets to 0 on disconnect",
    },
    {
        "id": "rust_session_ephemeral_cross_host_guard",
        "file": "src/session.rs",
        "find": "        if self.active_port == 0 && !self.active_host.eq_ignore_ascii_case(&self.cfg.host) {",
        "replace": "        if false && self.active_port == 0 && !self.active_host.eq_ignore_ascii_case(&self.cfg.host) {",
        "runner": {"kind": "rust", "test": "test_ephemeral_port_reuse_and_poll_ready_reject_cross_host_without_local_token"},
        "description": "ephemeral discovery refuses non-configured host",
    },
    {
        "id": "rust_session_ephemeral_zero_port_guard",
        "file": "src/session.rs",
        "find": """        if info.port == 0 {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "instance.json advertises invalid port 0: {}",
                    self.cfg.instance_file.display()
                ),
            ));
        }
        let token = self""",
        "replace": """        if false && info.port == 0 {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "instance.json advertises invalid port 0: {}",
                    self.cfg.instance_file.display()
                ),
            ));
        }
        let token = self""",
        "runner": {"kind": "rust", "test": "test_ephemeral_port_rejects_zero_port_instance"},
        "description": "instance.json port 0 rejected during ephemeral reuse",
    },
    {
        "id": "rust_session_connect_ephemeral_port_discovery",
        "file": "src/session.rs",
        "find": """                            let info = InstanceInfo::read_from_path(&self.cfg.instance_file)?;
                            if info.port == 0 {
                                return Err(McpError::new(
                                    ErrorCode::NotFound,
                                    format!(
                                        "instance.json advertises invalid port 0: {}",
                                        self.cfg.instance_file.display()
                                    ),
                                ));
                            }
                            info.port""",
        "replace": """                            let info = InstanceInfo::read_from_path(&self.cfg.instance_file)?;
                            if info.port == 0 {
                                return Err(McpError::new(
                                    ErrorCode::NotFound,
                                    format!(
                                        "instance.json advertises invalid port 0: {}",
                                        self.cfg.instance_file.display()
                                    ),
                                ));
                            }
                            self.active_port""",
        "runner": {"kind": "rust", "test": "test_connect_omitted_port_discovers_ephemeral_port_from_instance_json"},
        "description": "connect with omitted port discovers ephemeral port from instance.json",
    },
    {
        "id": "rust_session_try_reuse_dead_ephemeral_recovery",
        "file": "src/session.rs",
        "find": """        if !stale_ephemeral {
            return Ok(false);
        }
        self.active_token = None;
        self.reset_ephemeral_port_if_configured();
        self.discover_ephemeral_instance()""",
        "replace": """        if !stale_ephemeral {
            return Ok(false);
        }
        Ok(false)""",
        "runner": {"kind": "rust", "test": "test_try_reuse_resets_dead_ephemeral_port_and_discovers_replacement_or_zero"},
        "description": "try_reuse resets a dead ephemeral port and discovers the replacement",
    },
    {
        "id": "rust_session_connect_dead_ephemeral_recovery",
        "file": "src/session.rs",
        "find": "                        if self.active_port != 0 && !ephemeral_local_omitted {",
        "replace": "                        if self.active_port != 0 {",
        "runner": {"kind": "rust", "test": "test_connect_omitted_port_recovers_from_dead_ephemeral_port"},
        "description": "connect with omitted port recovers from a dead ephemeral port",
    },
    {
        "id": "rust_config_symlink_parent_canonicalization",
        "file": "src/config.rs",
        "find": """    let base = if parent.as_os_str().is_empty() {
        PathBuf::new()
    } else {
        canonicalize_preserving_nonexistent_depth(parent, depth + 1)?
    };""",
        "replace": """    let base = if parent.as_os_str().is_empty() {
        PathBuf::new()
    } else {
        parent.to_path_buf()
    };""",
        "runner": {"kind": "rust", "test": "test_relative_symlink_target_resolves_symlinked_parent_before_lexical_dotdot"},
        "description": "relative symlink target resolves symlinked parent before lexical dotdot",
    },
    {
        "id": "py_security_symlink_parent_canonicalization",
        "file": "python/bridge/security.py",
        "find": """                else:
                    resolved_parent = _resolve_safe_path(parent, depth + 1)
                    redirected = resolved_parent / target""",
        "replace": """                else:
                    redirected = parent / target""",
        "runner": {"kind": "python", "probe": "symlink_parent_guard"},
        "description": "Python relative symlink target resolves symlinked parent before lexical dotdot",
    },
    {
        "id": "py_security_c1_controls",
        "file": "python/bridge/security.py",
        "find": "0x7F <= ord(ch) <= 0x9F",
        "replace": "ord(ch) == 0x7F",
        "runner": {"kind": "python", "probe": "platform_policies"},
        "description": "C1 control characters rejected in Python sandbox",
    },
    {
        "id": "py_vse_font_non_string",
        "file": "python/bridge/vse.py",
        "find": "if not isinstance(raw, str):",
        "replace": "if False:",
        "runner": {"kind": "python", "probe": "font_validation"},
        "description": "non-string VSE font rejected in Python bridge",
    },
]

PROBE_SCRIPT = r'''
import json
import os
import socket
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON_DIR = os.path.join(HERE, "python")
if PYTHON_DIR not in sys.path:
    sys.path.insert(0, PYTHON_DIR)

import bpy
import mathutils
import blender_mcp_bridge as bmb


def expect_bridge_error(code, fn, *args, **kwargs):
    try:
        fn(*args, **kwargs)
    except bmb.BridgeError as exc:
        assert exc.code == code, f"expected {code}, got {exc.code}: {exc.message}"
        return
    raise AssertionError(f"expected BridgeError {code}, call succeeded")


def _probe_bridge():
    tmp = os.environ["BLENDER_MCP_ROOTS"]
    os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(tmp, "instance.json")
    return bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)


def _probe_run_job(bridge, params):
    res = bmb.handle_render_capture(bridge, params)
    assert res.get("status") == "running", res
    for _ in range(300):
        if not bridge.is_job_active():
            break
        bridge.pump(20.0)
    assert not bridge.is_job_active(), "probe job did not finish"
    fin = bridge.snapshot_state()["last_finished_job"]
    assert fin and fin.get("status") == "completed", fin
    return fin["result"]


def probe_bool():
    expect_bridge_error("INVALID_PARAMS", bmb.handle_scene_read, None, {"include_objects": "false"})


def probe_use_scripts():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    blend = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "probe_open.blend")
    bpy.ops.wm.save_as_mainfile(filepath=blend, compress=False)
    res = bmb.handle_scene_manage(None, {"action": "open_file", "filepath": blend})
    assert res["use_scripts"] is False, res


def probe_hdri():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    missing = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "missing.hdr")
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_scene_manage,
        None,
        {"action": "update_settings", "world_hdri_path": missing},
    )


def probe_vse_channel():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "MutVSE"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {"action": "color", "scene_name": "MutVSE", "all_strips": True, "brightness": 1.1, "channel": 0},
    )


def probe_subtitle_margin():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "MutVSE"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {"action": "subtitle", "scene_name": "MutVSE", "items": [{"text": "x", "location_x": 0.01}]},
    )


def probe_material_color():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_material_crud,
        None,
        {"action": "create", "name": "MutColor", "base_color": [1.0, 2.0]},
    )


def probe_material_bump():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_material_crud,
        None,
        {"action": "create", "name": "MutBump", "bump_strength": 1.5},
    )


def probe_hello_timeout():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    tmp = os.environ["BLENDER_MCP_ROOTS"]
    os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(tmp, "instance.json")
    bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            f = sock.makefile("r", encoding="utf-8")
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
            )
            line = f.readline()
            assert line, "hello returned no response"
            resp = json.loads(line)
            assert resp.get("ok"), resp
    finally:
        bmb.shutdown_singleton()


def probe_security_traversal():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    expect_bridge_error(
        "INVALID_PARAMS", bmb.validate_safe_path, os.path.join("..", "x.blend")
    )


def probe_render_mode_before_path():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    out = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_render_mode")
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_render_capture,
        None,
        {"mode": "BOGUS", "output_dir": out},
    )
    assert not os.path.exists(out), "output_dir created before mode validation"


def probe_vse_setup_fps_zero():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {"action": "setup", "scene_name": "MutVseFps", "fps": 0},
    )


class _ProbeChunkConn:
    def __init__(self, chunks):
        self.chunks = [bytes(c) for c in chunks]

    def recv(self, n):
        if not self.chunks:
            return b""
        chunk = self.chunks[0]
        if len(chunk) > n:
            self.chunks[0] = chunk[n:]
            return chunk[:n]
        return self.chunks.pop(0)

    def settimeout(self, timeout):
        pass


def probe_transport_readline_cursor():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    max_bytes = bmb.MAX_LINE_BYTES
    payload = b"x" * max_bytes + b"\n"
    chunks = [payload[i : i + 65536] for i in range(0, len(payload), 65536)]
    reader = bmb._BufferedSocketLines(_ProbeChunkConn(chunks))
    started = time.monotonic()
    line = reader.readline(max_bytes)
    elapsed = time.monotonic() - started
    assert len(line) == max_bytes, len(line)
    assert elapsed < 1.0, f"16MB readline took {elapsed:.3f}s"
    reader = bmb._BufferedSocketLines(_ProbeChunkConn([b"a\nb\r\nc"]))
    assert reader.readline(1024) == b"a"
    assert reader.readline(1024) == b"b\r"
    assert reader.readline(1024) == b"c"
    assert reader.readline(1024) is None


def probe_rig_set_ik_use_tail():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    arm_data = bpy.data.armatures.new("MutRigData")
    rig = bpy.data.objects.new("MutRig", arm_data)
    bpy.context.scene.collection.objects.link(rig)
    bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode="EDIT")
    eb = arm_data.edit_bones.new("Bone")
    eb.head = (0.0, 0.0, 0.0)
    eb.tail = (0.0, 0.0, 1.0)
    bpy.ops.object.mode_set(mode="OBJECT")
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {"action": "set_ik", "armature_name": "MutRig", "bone_name": "Bone", "target": [0, 0, 1], "use_tail": "false"},
    )
    assert "_mcp_ik_tgt_Bone" not in bpy.data.objects, "empty IK target leaked"
    assert not [c for c in rig.pose.bones["Bone"].constraints if c.type == "IK"], "IK constraint leaked"


def probe_vse_trim_mute_none():
    bpy.ops.wm.read_factory_settings(use_empty=False)
    img_path = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "probe_trim_mute.png")
    image = bpy.data.images.new("probe_trim_mute", 8, 8, alpha=False)
    image.filepath_raw = img_path
    image.file_format = "PNG"
    image.save()
    bpy.data.images.remove(image)
    bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "MutTrim", "frame_end": 12})
    bmb.handle_vse_edit(
        None,
        {"action": "add_media", "scene_name": "MutTrim", "items": [{"filepath": img_path, "name": "Img", "timeline_start": 1}]},
    )
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {"action": "trim", "scene_name": "MutTrim", "strip_name": "Img", "mute": None},
    )


def probe_bool_none():
    bpy.ops.wm.read_factory_settings(use_empty=False)
    expect_bridge_error("INVALID_PARAMS", bmb.handle_scene_read, None, {"include_objects": None})


def probe_exec_bpy_default_timeout():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    import bridge.transport as bridge_transport

    base = bridge_transport.time.monotonic()
    calls = {"n": 0}

    def fake_monotonic():
        calls["n"] += 1
        return base if calls["n"] == 1 else base + 20.0

    real = bridge_transport.time.monotonic
    bridge_transport.time.monotonic = fake_monotonic
    try:
        res = bmb.handle_execute_bpy(None, {"code": "result = 42"})
    finally:
        bridge_transport.time.monotonic = real
    assert res["value"] == 42, res



def probe_transport_reject_nan():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    tmp = os.environ["BLENDER_MCP_ROOTS"]
    os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(tmp, "instance.json")
    bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
    try:
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=2.0) as sock:
            sock.settimeout(2.0)
            f = sock.makefile("r", encoding="utf-8")
            sock.sendall(
                (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
            )
            assert json.loads(f.readline())["ok"]
            for payload in (
                '{"id":"n1","command":"status","params":{"x":NaN}}',
                '{"id":"n2","command":"status","params":{"x":Infinity}}',
            ):
                sock.sendall((payload + "\n").encode("utf-8"))
                resp = json.loads(f.readline())
                assert not resp["ok"], resp
                assert resp["error"]["code"] == "INVALID_PARAMS", resp
    finally:
        bmb.shutdown_singleton()


def probe_material_update_prevalidate():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_material_crud(None, {"action": "create", "name": "MutMat", "base_color": [1, 0, 0]})
    mat = bpy.data.materials["MutMat"]
    mat.use_nodes = True
    mat.node_tree.nodes.clear()
    marker = mat.node_tree.nodes.new("ShaderNodeValue")
    marker.name = "MARKER_KEEP"
    missing = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "missing_mut_tex.png")
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_material_crud,
        None,
        {"action": "update", "name": "MutMat", "base_color_texture": missing},
    )
    names = [n.name for n in mat.node_tree.nodes]
    assert names == ["MARKER_KEEP"], names
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_material_crud,
        None,
        {"action": "create", "name": "MutMatMissing", "base_color_texture": missing},
    )
    assert "MutMatMissing" not in bpy.data.materials


def probe_transport_shutdown_drain():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    tmp = os.environ["BLENDER_MCP_ROOTS"]
    os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(tmp, "instance.json")
    bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
    port = bridge.port

    def connect():
        s = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        s.settimeout(3.0)
        f = s.makefile("r", encoding="utf-8", errors="replace")
        s.sendall(
            (json.dumps({"id": "h", "command": "hello", "params": {"token": bridge.token}}) + "\n").encode("utf-8")
        )
        assert json.loads(f.readline())["ok"]
        return s, f

    sA, fA = connect()
    sA.sendall((json.dumps({"id": "a1", "command": "scene_read", "params": {}}) + "\n").encode("utf-8"))
    deadline = time.monotonic() + 2.0
    while bridge._sync_queue.empty() and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not bridge._sync_queue.empty(), "request was not queued"
    sB, fB = connect()
    sB.sendall((json.dumps({"id": "b1", "command": "shutdown", "params": {}}) + "\n").encode("utf-8"))
    assert json.loads(fB.readline())["ok"]
    bridge.shutdown()
    sA.settimeout(1.0)
    try:
        line = fA.readline()
    except socket.timeout:
        raise AssertionError("queued client hung after shutdown")
    assert line, "queued client got no response"
    resp = json.loads(line)
    assert not resp["ok"] and resp["id"] == "a1" and resp["error"]["code"] == "INTERNAL_ERROR", resp
    assert bridge._sync_queue.empty()
    sA.close()
    sB.close()

def probe_render_marker_camera_override():
    import numpy as np
    bpy.ops.wm.read_factory_settings(use_empty=True)
    root = os.environ["BLENDER_MCP_ROOTS"]
    bmb.handle_scene_manage(None, {"action": "update_settings", "render_engine": "BLENDER_WORKBENCH", "resolution_x": 64, "resolution_y": 36})
    bmb.handle_material_crud(None, {"action": "create", "name": "R", "base_color": [0.95, 0.05, 0.05, 1.0]})
    bmb.handle_material_crud(None, {"action": "create", "name": "B", "base_color": [0.05, 0.05, 0.95, 1.0]})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "RBox", "location": [0, 4, 0], "scale": [3, 1, 3], "size": 1.0})
    bmb.handle_material_crud(None, {"action": "assign", "name": "R", "object_name": "RBox"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "UV_SPHERE", "name": "BOrb", "location": [0, -4, 0], "scale": [3, 3, 3], "size": 1.0})
    bmb.handle_material_crud(None, {"action": "assign", "name": "B", "object_name": "BOrb"})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "CamR", "location": [0, 0, 0], "look_at": [0, 4, 0]})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "CamB", "location": [0, 0, 0], "look_at": [0, -4, 0]})
    ref = bmb.handle_render_capture(None, {"mode": "camera", "camera_name": "CamB", "frame": 1, "output_dir": os.path.join(root, "ref"), "engine": "BLENDER_WORKBENCH", "passes": ["beauty"], "return_image": False})
    bmb.handle_camera_timeline(None, {"action": "cut_manage", "op": "create", "cut_name": "CutR", "camera_name": "CamR", "frame": 1})
    got = bmb.handle_render_capture(None, {"mode": "camera", "camera_name": "CamB", "frame": 1, "output_dir": os.path.join(root, "got"), "engine": "BLENDER_WORKBENCH", "passes": ["beauty"], "return_image": False})
    def load_px(p):
        img = bpy.data.images.load(p, check_existing=False)
        arr = np.empty(img.size[0] * img.size[1] * 4, dtype=np.float32)
        img.pixels.foreach_get(arr)
        bpy.data.images.remove(img)
        return arr
    mae = float(np.mean(np.abs(load_px(ref["files"]["beauty"]) - load_px(got["files"]["beauty"]))))
    assert mae < 0.02, f"marker camera hijacked CamB: mae={mae}"


def probe_objects_edit_mode_apply_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "C", "scale": [2.0, 1.0, 1.0], "size": 1.0})
    obj = bpy.data.objects["C"]
    bpy.context.view_layer.objects.active = obj
    obj.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bmb.handle_object_update(None, {"name": "C", "apply_transform": True})
    assert abs(float(obj.scale[0]) - 1.0) < 1e-4


def probe_camera_light_keyframes():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "LIGHT", "light_type": "POINT", "name": "L1", "energy": 100.0})
    res = bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "L1", "data_path": "energy", "frame": 1, "value": 900.0})
    assert res["inserted"] and res["data_path"] == "energy", res


def probe_transport_finished_progress():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    tmp = os.environ["BLENDER_MCP_ROOTS"]
    os.environ["BLENDER_MCP_INSTANCE_FILE"] = os.path.join(tmp, "instance.json")
    bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
    try:
        st = {"n": 0, "progress": {"done": 0, "total": 2}, "public_result": None}
        def tick(s):
            s["n"] += 1
            s["progress"] = {"done": s["n"], "total": 2}
            if s["n"] >= 2:
                s["public_result"] = {"ok": True}
                return True
            return False
        bridge.start_test_job("render_sequence", st, tick)
        bridge._step_active_job()
        bridge._step_active_job()
        fin = bridge.snapshot_state()["last_finished_job"]
        assert fin and fin.get("progress") == {"done": 2, "total": 2}, fin
    finally:
        bmb.shutdown_singleton()


def probe_scene_import_asset_guards():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    missing = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "nope.glb")
    expect_bridge_error("NOT_FOUND", bmb.handle_scene_manage, None, {"action": "import_asset", "filepath": missing})


def probe_materials_preserve_external():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    mat = bpy.data.materials.new("ExtMat")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out_n = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
    tex = nt.nodes.new("ShaderNodeTexImage")
    tex.image = bpy.data.images.new("PackedBase", width=2, height=2)
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
    bmb.handle_material_crud(None, {"action": "update", "name": "ExtMat", "roughness": 0.4})
    assert any(n.type == "TEX_IMAGE" for n in mat.node_tree.nodes), "external texture wiped"
    assert bsdf.inputs["Base Color"].is_linked, "Base Color link broken"


def probe_modifier_apply_multiuser():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "S0", "size": 1.0})
    bmb.handle_object_update(None, {"name": "S0", "duplicate_mode": "LINKED", "count": 1})
    bmb.handle_modifier_crud(None, {"action": "create", "object_name": "S0", "modifier_name": "Sub", "modifier_type": "SUBSURF", "settings": {"levels": 1}})
    res = bmb.handle_modifier_crud(None, {"action": "apply", "object_name": "S0", "modifier_name": "Sub"})
    assert res.get("instancing_broken") is True, res


def probe_apply_transform_empty_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "EMPTY", "name": "E1", "location": [3.0, 4.0, 5.0]})
    expect_bridge_error("UNSUPPORTED", bmb.handle_object_update, None, {"name": "E1", "apply_transform": True})


def probe_modifier_pointer_resolution():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "B0"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CYLINDER", "name": "Cut0"})
    bmb.handle_modifier_crud(None, {"action": "create", "object_name": "B0", "modifier_name": "Bool0", "modifier_type": "BOOLEAN", "settings": {"object": "Cut0"}})
    assert bpy.data.objects["B0"].modifiers["Bool0"].object is bpy.data.objects["Cut0"]


def probe_equip_outfit_align():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "MutCapeCol"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CYLINDER", "name": "MutCape", "location": [0.0, 0.0, 1.2], "scale": [0.22, 0.16, 0.24], "collection": "MutCapeCol"})
    cape_path = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_cape.blend")
    bmb.handle_scene_manage(None, {"action": "save_asset_blend", "collection": "MutCapeCol", "filepath": cape_path, "pivot": "keep", "overwrite": True})
    bmb.handle_scene_manage(None, {"action": "new_scene"})
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutHero", "location": [-2.0, 0.0, 0.2], "rotation_deg": [0, 0, 35]})
    res = bmb.handle_armature_pose(None, {"action": "equip_outfit", "armature_name": "MutHero_Rig", "slot": "cape", "outfit_collection": "MutCapeCol", "filepath": cape_path, "bind_mode": "weights"})
    assert res["equipped"][0]["zero_weight_vertices"] == 0, res


def probe_vse_trim_still_hold():
    import base64
    bpy.ops.wm.read_factory_settings(use_empty=True)
    png = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_still.png")
    with open(png, "wb") as f:
        f.write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    bmb.handle_vse_edit(None, {"action": "setup", "resolution_x": 320, "resolution_y": 180, "fps": 24, "frame_start": 1, "frame_end": 40, "reset": True})
    bmb.handle_vse_edit(None, {"action": "add_media", "items": [{"name": "StillM", "kind": "image_sequence", "filepath": png, "channel": 1, "timeline_start": 1, "duration_frames": 25}]})
    res = bmb.handle_vse_edit(None, {"action": "trim", "strip_name": "StillM", "duration_frames": 20})
    assert res["strip"]["duration"] == 20, res


def probe_armature_world_bounds():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutRigB", "location": [1.5, 0.0, 0.0]})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "WideProp", "location": [5.5, 0.0, 1.0]})
    bpy.data.objects["WideProp"].parent = bpy.data.objects["MutRigB_Rig"]
    info = bmb.handle_object_read(None, {"name": "MutRigB_Rig", "include_bounds": True})
    assert info["world_bounds"] is not None and info["world_bounds"]["max"][0] > 4.5, info


def probe_storyboard_stamps():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "SbC"})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "SbCam", "location": [0, -4, 1], "look_at": [0, 0, 0]})
    bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 160, "resolution_y": 90})
    seen = []
    def _cb(sc):
        seen.append((bool(sc.render.use_stamp_filename), bool(sc.render.use_stamp_marker)))
    bpy.app.handlers.render_pre.append(_cb)
    try:
        out_dir = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_sb")
        os.makedirs(out_dir, exist_ok=True)
        bmb.handle_render_capture(None, {"mode": "storyboard", "cuts": [{"cut_name": "C1", "camera_name": "SbCam", "frame": 1}], "output_dir": out_dir})
    finally:
        if _cb in bpy.app.handlers.render_pre:
            bpy.app.handlers.render_pre.remove(_cb)
    assert seen and all(not a and not b for a, b in seen), seen


def probe_keyframe_depsgraph_flush():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "FlushBox"})
    bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "FlushBox", "frame": 1, "data_path": "location", "value": [1.0, 0.0, 0.0]})
    ob = bpy.data.objects["FlushBox"]
    ob.location = (5.0, 0.0, 0.0)
    bpy.context.view_layer.update()
    assert abs(ob.location.x - 5.0) < 1e-3, ob.location[:]


def probe_outfit_companion_cleanup():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "MutHier"})
    bmb.handle_object_create(None, {"kind": "EMPTY", "name": "MutHierEmpty", "location": [0, 0, 1.2], "collection": "MutHier"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CYLINDER", "name": "MutHierMesh", "location": [0, 0, 1.2], "scale": [0.22, 0.16, 0.24], "collection": "MutHier"})
    p = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_hier.blend")
    bmb.handle_scene_manage(None, {"action": "save_asset_blend", "collection": "MutHier", "filepath": p, "pivot": "keep", "overwrite": True})
    bmb.handle_scene_manage(None, {"action": "new_scene"})
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutH"})
    bmb.handle_armature_pose(None, {"action": "equip_outfit", "armature_name": "MutH_Rig", "slot": "top", "outfit_collection": "MutHier", "filepath": p, "bind_mode": "weights"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutTop2", "location": [0, 0, 1.2], "scale": [0.2, 0.15, 0.2]})
    bmb.handle_armature_pose(None, {"action": "equip_outfit", "armature_name": "MutH_Rig", "slot": "top", "outfit_objects": ["MutTop2"], "bind_mode": "weights", "replace_existing": True})
    assert "MutHierEmpty" not in bpy.data.objects, "companion empty leaked"


def probe_orbit_helper_cleanup():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutCam", "location": [0, -5, 1.5]})
    bmb.handle_camera_timeline(None, {"action": "animate_camera", "camera_name": "MutCam", "motion": "orbit", "target": [0, 0, 1], "angle_deg": 30, "start_frame": 1, "end_frame": 24})
    bmb.handle_camera_timeline(None, {"action": "animate_camera", "camera_name": "MutCam", "motion": "dolly", "amount": 1.0, "start_frame": 1, "end_frame": 24})
    assert "_mcp_orbit_pivot_MutCam" not in bpy.data.objects and "_mcp_orbit_target_MutCam" not in bpy.data.objects


def probe_rig_live_ik_replace():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutIK"})
    bmb.handle_armature_pose(None, {"action": "set_ik", "armature_name": "MutIK_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True})
    res = bmb.handle_armature_pose(None, {"action": "set_ik", "armature_name": "MutIK_Rig", "bone_name": "hand.R", "target": [-0.55, -0.25, 1.65], "chain_length": 3, "keep_constraint": True})
    assert res["target_error"] < 0.08, res
    assert len([o for o in bpy.data.objects if o.name.startswith("_mcp_ik_tgt_")]) == 1


def probe_rig_reset_pose_clears_ik():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutIKR"})
    rig = bpy.data.objects["MutIKR_Rig"]
    bmb.handle_armature_pose(None, {"action": "reset_pose", "armature_name": "MutIKR_Rig"})
    rest_tail = (rig.matrix_world @ rig.pose.bones["hand.R"].tail).copy()
    bmb.handle_armature_pose(None, {"action": "set_ik", "armature_name": "MutIKR_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True})
    bmb.handle_armature_pose(None, {"action": "reset_pose", "armature_name": "MutIKR_Rig"})
    after = (rig.matrix_world @ rig.pose.bones["hand.R"].tail).copy()
    assert (after - rest_tail).length < 0.01, (after, rest_tail)
    assert not [o for o in bpy.data.objects if o.name.startswith("_mcp_ik_tgt_")]


def probe_wave4_bone_body_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutBody"})
    body = bpy.data.objects["MutBody_Mesh"]
    before_groups = len(body.vertex_groups)
    before_mods = len([m for m in body.modifiers if m.type == "ARMATURE"])
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {"action": "equip_outfit", "armature_name": "MutBody_Rig", "slot": "hat", "outfit_objects": ["MutBody_Mesh"], "bind_mode": "bone", "bone_name": "head"},
    )
    assert len(body.vertex_groups) == before_groups
    assert len([m for m in body.modifiers if m.type == "ARMATURE"]) == before_mods


def probe_wave4_shared_mesh_isolation():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutShare"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutShareA", "location": [0, 0, 1.8], "size": 0.3})
    src = bpy.data.objects["MutShareA"]
    src.vertex_groups.new(name="head").add(list(range(len(src.data.vertices))), 1.0, "REPLACE")
    dup = src.copy()
    dup.name = "MutShareB"
    bpy.context.scene.collection.objects.link(dup)
    before = len(src.vertex_groups)
    bmb.handle_armature_pose(
        None,
        {"action": "equip_outfit", "armature_name": "MutShare_Rig", "slot": "hat", "outfit_objects": ["MutShareB"], "bind_mode": "bone", "bone_name": "head"},
    )
    assert len(src.vertex_groups) == before and "head" in src.vertex_groups, "shared mesh groups stripped"
    assert src.data is not dup.data


def probe_wave4_orbit_helper_ownership():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutOwnerCam", "location": [0, -5, 1.5]})
    for nm in ("_mcp_orbit_pivot_MutOwnerCam", "_mcp_orbit_target_MutOwnerCam"):
        bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": nm, "size": 0.1})
    bmb.handle_camera_timeline(None, {"action": "animate_camera", "camera_name": "MutOwnerCam", "motion": "dolly", "amount": 1.0, "start_frame": 1, "end_frame": 10})
    assert "_mcp_orbit_pivot_MutOwnerCam" in bpy.data.objects and "_mcp_orbit_target_MutOwnerCam" in bpy.data.objects


def probe_wave4_frame_shot_ortho_portrait():
    from bpy_extras.object_utils import world_to_camera_view

    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.resolution_x, sc.render.resolution_y = 1080, 1920
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutFitCube", "location": [0, 0, 1.0], "size": 2.0})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutFitCam", "location": [0, -6, 1.5]})
    cam = bpy.data.objects["MutFitCam"]
    cam.data.type = "ORTHO"
    bmb.handle_camera_timeline(None, {"action": "frame_shot", "camera_name": "MutFitCam", "target_object": "MutFitCube", "shot_size": "full", "padding": 1.25})
    bpy.context.view_layer.update()
    cube = bpy.data.objects["MutFitCube"]
    for corner in cube.bound_box:
        co = world_to_camera_view(sc, cam, cube.matrix_world @ mathutils.Vector(corner))
        assert 0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0, co


def probe_wave4_frame_shot_persp_ultrawide():
    from bpy_extras.object_utils import world_to_camera_view

    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.resolution_x, sc.render.resolution_y = 2560, 1080
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutWideCube", "location": [0, 0, 1.0], "size": 2.0})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutWideCam", "location": [0, -6, 1.5]})
    cam = bpy.data.objects["MutWideCam"]
    bmb.handle_camera_timeline(None, {"action": "frame_shot", "camera_name": "MutWideCam", "target_object": "MutWideCube", "shot_size": "full", "padding": 1.25})
    bpy.context.view_layer.update()
    cube = bpy.data.objects["MutWideCube"]
    for corner in cube.bound_box:
        co = world_to_camera_view(sc, cam, cube.matrix_world @ mathutils.Vector(corner))
        assert 0.0 <= co.x <= 1.0 and 0.0 <= co.y <= 1.0, co


def probe_wave4_ik_use_tail_false_bake():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutIkTail"})
    target = [0.45, -0.25, 1.05]
    res = bmb.handle_armature_pose(
        None,
        {"action": "set_ik", "armature_name": "MutIkTail_Rig", "bone_name": "hand.L", "target": target, "chain_length": 2, "use_tail": False, "keep_constraint": False},
    )
    bpy.context.view_layer.update()
    rig = bpy.data.objects["MutIkTail_Rig"]
    head = rig.matrix_world @ rig.pose.bones["hand.L"].head
    assert res["target_error"] < 1e-3, res
    assert (head - mathutils.Vector(target)).length < 1e-3, head
    assert "upper_arm.L" in res["chain"], res


def probe_wave4_object_delete_helpers():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutDelCam", "location": [0, -5, 1.5]})
    bmb.handle_camera_timeline(None, {"action": "animate_camera", "camera_name": "MutDelCam", "motion": "orbit", "target": [0, 0, 1], "angle_deg": 20, "start_frame": 1, "end_frame": 10})
    bmb.handle_object_delete(None, {"name": "MutDelCam"})
    assert "_mcp_orbit_pivot_MutDelCam" not in bpy.data.objects and "_mcp_orbit_target_MutDelCam" not in bpy.data.objects
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutDelIk"})
    bmb.handle_armature_pose(
        None,
        {"action": "set_ik", "armature_name": "MutDelIk_Rig", "bone_name": "hand.R", "target": [-0.35, -0.45, 1.55], "chain_length": 3, "keep_constraint": True},
    )
    tgt = [c.target.name for c in bpy.data.objects["MutDelIk_Rig"].pose.bones["hand.R"].constraints if c.type == "IK"][0]
    bmb.handle_object_delete(None, {"name": "MutDelIk_Rig"})
    assert tgt not in bpy.data.objects


def probe_wave4_strip_outfit_tags():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutTag"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutHat1", "location": [0, 0, 1.8], "size": 0.3})
    bmb.handle_armature_pose(
        None,
        {"action": "equip_outfit", "armature_name": "MutTag_Rig", "slot": "hat", "outfit_objects": ["MutHat1"], "bind_mode": "bone", "bone_name": "head"},
    )
    bmb.handle_object_update(None, {"name": "MutHat1", "placements": [{"location": [2, 0, 1], "name": "MutShelf"}]})
    shelf = bpy.data.objects["MutShelf"]
    assert "mcp_outfit_slot" not in shelf.keys() and "mcp_outfit_owner" not in shelf.keys()
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutHat2", "location": [0, 0, 1.8], "size": 0.3})
    bmb.handle_armature_pose(
        None,
        {"action": "equip_outfit", "armature_name": "MutTag_Rig", "slot": "hat", "outfit_objects": ["MutHat2"], "bind_mode": "bone", "bone_name": "head", "replace_existing": True},
    )
    assert "MutShelf" in bpy.data.objects


def probe_wave4_easing_data_paths():
    from bpy_extras import anim_utils

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutCurveCam", "location": [0, -5, 1.5], "look_at": [0, 0, 0]})
    bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "MutCurveCam", "data_path": "scale", "value": [1.0, 1.0, 1.0], "frame": 1, "interpolation": "CONSTANT"})
    bmb.handle_camera_timeline(None, {"action": "set_keyframe", "object_name": "MutCurveCam", "data_path": "scale", "value": [3.0, 3.0, 3.0], "frame": 11, "interpolation": "CONSTANT"})
    bmb.handle_camera_timeline(None, {"action": "animate_camera", "camera_name": "MutCurveCam", "motion": "truck", "amount": 1.0, "easing": "LINEAR", "start_frame": 1, "end_frame": 11})
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(bpy.data.objects["MutCurveCam"].animation_data)
    for fc in cb.fcurves:
        if fc.data_path == "scale":
            for kp in fc.keyframe_points:
                assert kp.interpolation == "CONSTANT", kp.interpolation


def probe_wave4_hdri_corrupt_precheck():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(
        None,
        {"action": "update_settings", "world_sky": True, "world_strength": 2.0, "resolution_x": 320},
    )
    bad = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_bad.hdr")
    with open(bad, "wb") as fh:
        fh.write(b"incomplete")
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_scene_manage,
        None,
        {"action": "update_settings", "world_hdri_path": bad, "resolution_x": 640},
    )
    sc = bpy.context.scene
    assert sc.render.resolution_x == 320, sc.render.resolution_x
    node_types = [n.type for n in sc.world.node_tree.nodes]
    assert "TEX_SKY" in node_types and "TEX_ENVIRONMENT" not in node_types, node_types


def probe_wave4_workbench_aa_preserve():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(
        None,
        {"action": "update_settings", "render_engine": "BLENDER_WORKBENCH", "render_aa": "16"},
    )
    assert bpy.context.scene.display.render_aa == "16"
    bmb.handle_scene_manage(None, {"action": "update_settings", "exposure": 1.0})
    assert bpy.context.scene.display.render_aa == "16", bpy.context.scene.display.render_aa


def probe_wave4_object_material_assign():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Chair"})
    bmb.handle_object_update(None, {"name": "Chair", "duplicate_mode": "LINKED", "count": 1})
    chair, other = bpy.data.objects["Chair"], bpy.data.objects["Chair.001"]
    for name, color in (("Fabric", [0.5, 0.5, 0.5]), ("Custom", [0.2, 0.2, 0.2]), ("Leather", [0.1, 0.05, 0.02])):
        bmb.handle_material_crud(None, {"action": "create", "name": name, "base_color": color})
    chair.data.materials.append(bpy.data.materials["Fabric"])
    chair.material_slots[0].link = "OBJECT"
    chair.material_slots[0].material = bpy.data.materials["Custom"]
    bmb.handle_material_crud(None, {"action": "assign", "name": "Leather", "object_name": "Chair"})
    assert chair.material_slots[0].material.name == "Leather", chair.material_slots[0].material
    assert other.material_slots[0].material.name == "Fabric", other.material_slots[0].material
    info = bmb.handle_object_read(None, {"name": "Chair"})
    assert info["materials"] == ["Leather"], info["materials"]


def probe_wave4_line_uv_fallback():
    import bmesh

    bpy.ops.wm.read_factory_settings(use_empty=True)
    mesh = bpy.data.meshes.new("LineMesh")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    uv_layer = bm.loops.layers.uv.new("UVMap")
    for i, face in enumerate(bm.faces):
        for j, loop in enumerate(face.loops):
            loop[uv_layer].uv = (float((i + j) % 2), 0.0)
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new("LineUV", mesh)
    bpy.context.scene.collection.objects.link(obj)
    png = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_line.png")
    img = bpy.data.images.new("mut_line.png", width=2, height=2)
    img.pixels = [0.5, 0.5, 1.0, 1.0] * 4
    img.filepath_raw = png
    img.file_format = "PNG"
    img.save()
    bmb.handle_material_crud(None, {"action": "create", "name": "LineMat", "base_color_texture": png})
    res = bmb.handle_material_crud(None, {"action": "assign", "name": "LineMat", "object_name": "LineUV"})
    assert res["uv_fallback_used"] is True, res
    mat = bpy.data.materials["LineMat"]
    tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    assert tex_nodes and all(n.projection == "BOX" for n in tex_nodes)


def probe_wave4_external_material_uv_fallback():
    import bmesh

    bpy.ops.wm.read_factory_settings(use_empty=True)
    mesh = bpy.data.meshes.new("ExtDegenMesh")
    bm = bmesh.new()
    bmesh.ops.create_cube(bm, size=1.0)
    uv_layer = bm.loops.layers.uv.new("UVMap")
    for face in bm.faces:
        for loop in face.loops:
            loop[uv_layer].uv = (0.0, 0.0)
    bm.to_mesh(mesh)
    bm.free()
    obj = bpy.data.objects.new("ExtDegen", mesh)
    bpy.context.scene.collection.objects.link(obj)
    mat = bpy.data.materials.new("ExtDegenMat")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out_n = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
    mesh.materials.append(mat)
    png = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_ext.png")
    img = bpy.data.images.new("mut_ext.png", width=2, height=2)
    img.pixels = [0.8, 0.2, 0.1, 1.0] * 4
    img.filepath_raw = png
    img.file_format = "PNG"
    img.save()
    res = bmb.handle_material_crud(
        None, {"action": "update", "name": "ExtDegenMat", "base_color_texture": png}
    )
    assert res["uv_fallback_used"] is True, res
    tex_nodes = [n for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"]
    assert tex_nodes and all(n.projection == "BOX" for n in tex_nodes), [
        n.projection for n in tex_nodes
    ]


def probe_wave4_bounds_direct_only():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "Tiles"})
    bmb.handle_object_create(
        None, {"kind": "MESH", "primitive": "CUBE", "name": "Tile", "collection": "Tiles", "size": 2.0}
    )
    bmb.handle_object_create(None, {"kind": "EMPTY", "name": "Replica", "location": [100.0, 0.0, 0.0]})
    bmb.handle_object_update(None, {"name": "Replica", "replace_with_collection": "Tiles"})
    deps = bpy.context.evaluated_depsgraph_get()
    wb = bmb._inspect_world_bounds(bpy.data.objects["Tile"], deps)
    assert wb and wb["max"][0] < 2.0, wb


def probe_wave4_quad_view_bad_camera():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    out = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_quad_bad_cam")
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_render_capture,
        None,
        {"mode": "quad_view", "camera_name": "NoSuchCam", "output_dir": out},
    )
    assert not os.path.exists(out), "output_dir created for missing quad_view camera"


def _wave4_b3_vse_setup(frame_end=64, **extra):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    params = {
        "action": "setup",
        "scene_name": "MutVSE",
        "fps": 12,
        "resolution_x": 320,
        "resolution_y": 180,
        "frame_start": 1,
        "frame_end": frame_end,
        "reset": True,
    }
    params.update(extra)
    return bmb.handle_vse_edit(None, params)


def _wave4_b3_png(name="mut_vse_still.png"):
    import base64
    path = os.path.join(os.environ["BLENDER_MCP_ROOTS"], name)
    with open(path, "wb") as f:
        f.write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    return path


def _wave4_b3_still(name, channel, start, duration=15, png=None):
    png = png or _wave4_b3_png()
    return bmb.handle_vse_edit(
        None,
        {
            "action": "add_media",
            "scene_name": "MutVSE",
            "items": [
                {
                    "filepath": png,
                    "name": name,
                    "kind": "image_sequence",
                    "frame_count": 1,
                    "channel": channel,
                    "timeline_start": start,
                    "duration_frames": duration,
                    "fit": "FIT",
                }
            ],
        },
    )


def probe_wave4_vse_cross_remove():
    _wave4_b3_vse_setup(frame_end=40)
    png = _wave4_b3_png()
    _wave4_b3_still("A", 1, 1, 15, png)
    _wave4_b3_still("B", 2, 1, 15, png)
    cross = bmb.handle_vse_edit(
        None,
        {
            "action": "transition",
            "scene_name": "MutVSE",
            "kind": "cross",
            "from_strip": "A",
            "to_strip": "B",
            "overlap_frames": 5,
            "channel": 3,
        },
    )["result"]["strip"]
    res = bmb.handle_vse_edit(
        None,
        {
            "action": "arrange",
            "scene_name": "MutVSE",
            "op": "remove",
            "strip_names": ["A", cross, "B"],
        },
    )
    assert res["removed"] == ["A", cross, "B"], res
    scene = bpy.data.scenes["MutVSE"]
    assert len(scene.sequence_editor.strips) == 0, list(scene.sequence_editor.strips)


def probe_wave4_vse_cross_move_guard():
    _wave4_b3_vse_setup(frame_end=64)
    png = _wave4_b3_png()
    _wave4_b3_still("A", 1, 1, 15, png)
    _wave4_b3_still("B", 2, 1, 15, png)
    cross = bmb.handle_vse_edit(
        None,
        {
            "action": "transition",
            "scene_name": "MutVSE",
            "kind": "cross",
            "from_strip": "A",
            "to_strip": "B",
            "overlap_frames": 5,
            "channel": 3,
        },
    )["result"]["strip"]
    _wave4_b3_still("Third", 3, 18, 15, png)
    expect_bridge_error(
        "CONFLICT",
        bmb.handle_vse_edit,
        None,
        {
            "action": "arrange",
            "scene_name": "MutVSE",
            "op": "place",
            "order": ["B"],
            "channel": 2,
            "timeline_start": 40,
        },
    )
    strips = bpy.data.scenes["MutVSE"].sequence_editor.strips
    assert int(strips["B"].frame_final_start) == 11, int(strips["B"].frame_final_start)
    assert int(strips[cross].frame_final_start) == 11, int(strips[cross].frame_final_start)
    assert int(strips[cross].frame_final_end) == 16, int(strips[cross].frame_final_end)
    assert int(strips["Third"].frame_final_start) == 18, int(strips["Third"].frame_final_start)


def probe_wave4_vse_subtitle_rna_rollback():
    from bridge import platform_compat

    if sys.platform == "win32":
        old_font_token, new_font_token = "malgun", "malgunbd"
    else:
        old_font_token, new_font_token = "sans", "serif"
    old_font_path = platform_compat.resolve_vse_font_path(old_font_token)
    new_font_path = platform_compat.resolve_vse_font_path(new_font_token)
    assert old_font_path is not None, old_font_token
    assert new_font_path is not None, new_font_token
    assert old_font_path != new_font_path, (old_font_path, new_font_path)
    _wave4_b3_vse_setup(frame_end=64)
    png = _wave4_b3_png()
    bmb.handle_vse_edit(
        None,
        {
            "action": "subtitle",
            "scene_name": "MutVSE",
            "items": [
                {
                    "text": "Old",
                    "name": "Sub",
                    "channel": 6,
                    "timeline_start": 5,
                    "duration_frames": 13,
                    "font": old_font_token,
                    "font_size": 48,
                    "color": [1.0, 0.0, 0.0],
                    "box_color": [0.2, 0.0, 0.2, 1.0],
                    "location_x": 0.3,
                    "location_y": 0.25,
                    "box": True,
                    "shadow": False,
                    "outline": False,
                }
            ],
        },
    )
    _wave4_b3_still("Blocker", 6, 30, 5, png)
    expect_bridge_error(
        "CONFLICT",
        bmb.handle_vse_edit,
        None,
        {
            "action": "subtitle",
            "scene_name": "MutVSE",
            "items": [
                {
                    "text": "New",
                    "name": "Sub",
                    "channel": 6,
                    "timeline_start": 7,
                    "duration_frames": 20,
                    "font": new_font_token,
                    "font_size": 72,
                    "color": [0.0, 1.0, 0.0],
                    "box_color": [0.9, 0.9, 0.9, 0.9],
                    "location_x": 0.6,
                    "location_y": 0.7,
                    "box": True,
                    "shadow": True,
                    "outline": True,
                },
                {"text": "Clash", "name": "Clash", "channel": 6, "timeline_start": 31, "duration_frames": 4},
            ],
        },
    )
    strip = bpy.data.scenes["MutVSE"].sequence_editor.strips["Sub"]
    assert os.path.basename(strip.font.filepath) == old_font_path.name, strip.font.filepath
    assert os.path.basename(strip.font.filepath) != new_font_path.name, strip.font.filepath
    assert [round(float(v), 4) for v in strip.color] == [1.0, 0.0, 0.0, 1.0], list(strip.color)
    assert [round(float(v), 4) for v in strip.box_color] == [0.2, 0.0, 0.2, 1.0], list(strip.box_color)
    assert abs(float(strip.location[0]) - 0.3) < 1e-4 and abs(float(strip.location[1]) - 0.25) < 1e-4


def probe_wave4_vse_subtitle_partial_update():
    _wave4_b3_vse_setup(frame_end=64)
    bmb.handle_vse_edit(
        None,
        {
            "action": "subtitle",
            "scene_name": "MutVSE",
            "items": [
                {
                    "text": "Original",
                    "name": "Sub",
                    "channel": 6,
                    "timeline_start": 10,
                    "duration_frames": 40,
                    "font": "default",
                    "font_size": 80,
                    "color": [1.0, 0.0, 0.0],
                    "box_color": [0.1, 0.2, 0.3, 0.5],
                    "location_x": 0.3,
                    "location_y": 0.25,
                    "anchor_x": "LEFT",
                    "anchor_y": "TOP",
                    "wrap_width": 0.5,
                    "box_margin": 0.05,
                    "line_spacing": 1.3,
                    "box": False,
                    "shadow": False,
                    "outline": False,
                }
            ],
        },
    )
    updated = bmb.handle_vse_edit(
        None,
        {"action": "subtitle", "scene_name": "MutVSE", "items": [{"name": "Sub", "text": "Updated"}]},
    )["items"][0]
    assert updated["text"] == "Updated", updated
    assert updated["frame_start"] == 10 and updated["duration"] == 40 and updated["channel"] == 6, updated
    assert abs(updated["font_size"] - 80.0) < 1e-4, updated
    assert abs(updated["location"][0] - 0.3) < 1e-3 and abs(updated["location"][1] - 0.25) < 1e-3, updated
    assert updated["anchor"] == ["LEFT", "TOP"], updated
    strip = bpy.data.scenes["MutVSE"].sequence_editor.strips["Sub"]
    assert [round(float(v), 4) for v in strip.color] == [1.0, 0.0, 0.0, 1.0], list(strip.color)
    assert abs(float(strip.wrap_width) - 0.5) < 1e-4 and abs(float(strip.box_margin) - 0.05) < 1e-4
    assert abs(float(strip.space_line) - 1.3) < 1e-4
    assert not strip.use_box and not strip.use_shadow and not strip.use_outline


def probe_wave4_vse_render_resolution_percentage():
    _wave4_b3_vse_setup(
        frame_end=2,
        resolution_x=320,
        resolution_y=180,
        resolution_percentage=50,
    )
    png = _wave4_b3_png()
    _wave4_b3_still("A", 1, 1, 2, png)
    out_dir = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_render_pct")
    res = bmb.handle_vse_edit(
        None,
        {
            "action": "render",
            "scene_name": "MutVSE",
            "output_dir": out_dir,
            "frame_start": 1,
            "frame_end": 2,
            "fps": 12,
            "encode": False,
            "audio": False,
        },
    )
    assert res["resolution"] == [160, 90], res["resolution"]


def probe_wave4_vse_setup_frame_current():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    res = bmb.handle_vse_edit(
        None,
        {
            "action": "setup",
            "scene_name": "MutVSE",
            "reset": True,
            "frame_end": 40,
            "frame_current": 17,
        },
    )
    assert res["scene"]["frame_current"] == 17, res["scene"]["frame_current"]
    assert bpy.data.scenes["MutVSE"].frame_current == 17


def probe_wave4_vse_sound_cleanup():
    import wave
    _wave4_b3_vse_setup(frame_end=32)
    wav = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_tone.wav")
    with wave.open(wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 800)
    before = {s.as_pointer() for s in bpy.data.sounds}
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {
            "action": "audio",
            "scene_name": "MutVSE",
            "items": [
                {
                    "filepath": wav,
                    "name": "Good",
                    "channel": 7,
                    "timeline_start": 1,
                    "duration_frames": 2,
                },
                {
                    "filepath": wav,
                    "name": "Bad",
                    "channel": 8,
                    "timeline_start": 1,
                    "volume": 2.5,
                },
            ],
        },
    )
    leaked = [s.name for s in bpy.data.sounds if s.as_pointer() not in before]
    assert leaked == [], leaked


def probe_wave5_orm_inline_multiply():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    mat = bpy.data.materials.new("MutORM")
    mat.use_nodes = True
    nt = mat.node_tree
    nt.nodes.clear()
    out_n = nt.nodes.new("ShaderNodeOutputMaterial")
    bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
    nt.links.new(bsdf.outputs["BSDF"], out_n.inputs["Surface"])
    sep = nt.nodes.new("ShaderNodeSeparateColor")
    nt.links.new(sep.outputs["Green"], bsdf.inputs["Roughness"])
    nt.links.new(sep.outputs["Blue"], bsdf.inputs["Metallic"])
    bmb.handle_material_crud(None, {"action": "update", "name": mat.name, "roughness": 0.42, "metallic": 0.33})
    for sock_name, channel, val in (("Roughness", "Green", 0.42), ("Metallic", "Blue", 0.33)):
        sock = bsdf.inputs[sock_name]
        assert sock.is_linked, sock_name
        node = sock.links[0].from_node
        assert node.type == "MATH" and node.operation == "MULTIPLY" and node.use_clamp, node
        assert node.get("mcp_added_node"), sock_name
        linked = [inp for inp in list(node.inputs)[:2] if inp.is_linked]
        unlinked = [inp for inp in list(node.inputs)[:2] if not inp.is_linked]
        assert len(linked) == 1 and linked[0].links[0].from_node == sep and linked[0].links[0].from_socket == sep.outputs[channel]
        assert len(unlinked) == 1 and abs(float(unlinked[0].default_value) - val) < 1e-5


def probe_wave5_orbit_world_bake():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutOrbitCam", "location": [4.0, -6.0, 3.0], "look_at": [0.0, 0.0, 1.2]})
    cam = bpy.data.objects["MutOrbitCam"]

    def anim(motion, a, b, **extra):
        p = {"action": "animate_camera", "camera_name": "MutOrbitCam", "motion": motion, "start_frame": a, "end_frame": b}
        p.update(extra)
        bmb.handle_camera_timeline(None, p)

    def sample(frames):
        orig = sc.frame_current
        out = {}
        try:
            for f in frames:
                sc.frame_set(f)
                bpy.context.view_layer.update()
                out[f] = cam.matrix_world.translation.copy()
        finally:
            sc.frame_set(orig)
            bpy.context.view_layer.update()
        return out

    anim("dolly", 1, 12, amount=1.0)
    anim("truck", 13, 24, amount=1.0)
    anim("orbit", 25, 36, target=[0, 0, 1.2], angle_deg=60.0)
    before = sample(list(range(25, 37)))
    anim("crane", 37, 48, amount=1.2)
    after = sample(list(range(25, 37)))
    assert max((after[f] - before[f]).length for f in before) < 1e-4
    post = sample([36, 37])
    assert (post[37] - post[36]).length < 0.05
    assert not [o for o in bpy.data.objects if o.name.startswith("_mcp_orbit_")]


def probe_wave5_disjoint_handheld():
    from bpy_extras import anim_utils

    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutNoiseCam", "location": [4, -6, 3], "look_at": [0, 0, 1.2]})
    cam = bpy.data.objects["MutNoiseCam"]

    def anim(motion, a, b, handheld):
        bmb.handle_camera_timeline(
            None,
            {"action": "animate_camera", "camera_name": "MutNoiseCam", "motion": motion, "start_frame": a, "end_frame": b, "amount": 1.0, "handheld_strength": handheld},
        )

    def sample(frames):
        orig = sc.frame_current
        out = {}
        try:
            for f in frames:
                sc.frame_set(f)
                bpy.context.view_layer.update()
                out[f] = cam.matrix_world.translation.copy()
        finally:
            sc.frame_set(orig)
            bpy.context.view_layer.update()
        return out

    anim("dolly", 1, 12, 0.05)
    before = sample([1, 6, 12])
    anim("truck", 13, 24, 0.0)
    after = sample([1, 6, 12])
    assert max((after[f] - before[f]).length for f in before) < 1e-5
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam.animation_data)
    mods = [m for fc in cb.fcurves if fc.data_path == "location" for m in fc.modifiers if m.type == "NOISE" and (m.name == "_mcp_handheld" or m.name.startswith("_mcp_handheld."))]
    assert len(mods) == 3, mods
    anim("dolly", 1, 12, 0.0)
    cb = anim_utils.animdata_get_channelbag_for_assigned_slot(cam.animation_data)
    remaining = [m.name for fc in cb.fcurves if fc.data_path == "location" for m in fc.modifiers if m.type == "NOISE" and (m.name == "_mcp_handheld" or m.name.startswith("_mcp_handheld."))]
    assert remaining == [], remaining


def probe_wave5_hidden_collection_render():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutHero", "location": [-1.2, 0, 0], "pose_preset": "standing"})
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutHidden", "location": [1.2, 0, 0], "pose_preset": "standing"})
    bmb.handle_collection_crud(None, {"action": "update", "name": "Char_MutHidden", "hide_render": True})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutHCam", "location": [0, -6, 1.2], "look_at": [0, 0, 1.0]})
    sc = bpy.context.scene
    sc.camera = bpy.data.objects["MutHCam"]
    sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 160, 90, 100
    out = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_hidden")
    res = bmb.handle_render_capture(
        None,
        {"mode": "camera", "camera_name": "MutHCam", "passes": ["openpose", "silhouette_mask"], "frame": 1, "samples": 2, "output_dir": out, "return_image": False},
    )
    with open(res["files"]["openpose_json"], encoding="utf-8") as fh:
        op = json.load(fh)
    arms = [p["armature"] for p in op["people"]]
    assert "MutHero_Rig" in arms and "MutHidden_Rig" not in arms, arms
    masks = res["files"]["silhouette_mask"]
    assert "MutHero" in masks and "MutHidden" not in masks, masks
    assert not os.path.exists(os.path.join(out, "masks", "MutHidden"))


def probe_wave5_save_file_compress():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    roots = os.environ["BLENDER_MCP_ROOTS"]
    plain = os.path.join(roots, "mut_plain.blend")
    comp = os.path.join(roots, "mut_comp.blend")
    bmb.handle_scene_manage(None, {"action": "save_file", "filepath": plain, "compress": False})
    with open(plain, "rb") as fh:
        assert fh.read(7) == b"BLENDER"
    bmb.handle_scene_manage(None, {"action": "save_file", "filepath": comp, "compress": True})
    with open(comp, "rb") as fh:
        assert fh.read(4) == bytes.fromhex("28b52ffd")
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_scene_manage,
        None,
        {"action": "save_file", "filepath": os.path.join(roots, "mut_conflict.blend"), "compress": False, "use_save_compress": True},
    )


def probe_wave5_vse_save_absolute():
    import base64
    import wave

    bpy.ops.wm.read_factory_settings(use_empty=True)
    roots = os.environ["BLENDER_MCP_ROOTS"]
    assets = os.path.join(roots, "mut_assets")
    os.makedirs(assets, exist_ok=True)
    png = os.path.join(assets, "shot.png")
    with open(png, "wb") as fh:
        fh.write(base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="))
    wav = os.path.join(assets, "bgm.wav")
    with wave.open(wav, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00" * 4000)
    bmb.handle_scene_manage(None, {"action": "save_file", "filepath": os.path.join(roots, "mut_vse_work.blend"), "compress": False})
    bmb.handle_vse_edit(None, {"action": "setup", "scene_name": "MutVSE5", "fps": 24, "fps_base": 1.001, "resolution_x": 640, "resolution_y": 360, "resolution_percentage": 50, "frame_start": 1, "frame_end": 12, "frame_current": 1, "reset": True})
    bmb.handle_vse_edit(None, {"action": "add_media", "scene_name": "MutVSE5", "items": [{"filepath": png, "name": "ShotA", "kind": "image_sequence", "frame_count": 1, "duration_frames": 5, "channel": 1, "timeline_start": 1}]})
    bmb.handle_vse_edit(None, {"action": "audio", "scene_name": "MutVSE5", "items": [{"filepath": wav, "name": "BGM", "channel": 7, "timeline_start": 1, "duration_frames": 12, "volume": 0.5}]})
    sv = bmb.handle_vse_edit(None, {"action": "save", "scene_name": "MutVSE5", "filepath": os.path.join(roots, "mut_vse.blend"), "make_relative": True})
    assert sv["media"] and all(m["relative"] for m in sv["media"]), sv["media"]
    assert sv["absolute_strips"] == [], sv["absolute_strips"]


def probe_wave5_sequence_cut_cameras():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    roots = os.environ["BLENDER_MCP_ROOTS"]
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutCamA", "location": [4, -6, 3], "look_at": [0, 0, 1]})
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "MutCamB", "location": [-4, -6, 3], "look_at": [0, 0, 1]})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MutStage", "location": [0, 0, 1], "size": 1.5})
    bmb.handle_camera_timeline(None, {"action": "cut_manage", "op": "create", "cut_name": "CutA", "frame": 1, "camera_name": "MutCamA"})
    bmb.handle_camera_timeline(None, {"action": "cut_manage", "op": "create", "cut_name": "CutB", "frame": 10, "camera_name": "MutCamB"})
    sc = bpy.context.scene
    sc.camera = bpy.data.objects["MutCamA"]
    sc.frame_start, sc.frame_end, sc.frame_current = 1, 24, 1
    bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 160, "resolution_y": 90, "resolution_percentage": 100, "render_engine": "BLENDER_WORKBENCH"})
    bridge = bmb.start_bridge(host="127.0.0.1", port=0, background_loop=False)
    try:
        out = os.path.join(roots, "mut_seq")
        bmb.handle_render_capture(bridge, {"mode": "sequence", "frame_start": 1, "frame_end": 10, "frame_step": 9, "passes": ["beauty"], "engine": "BLENDER_WORKBENCH", "output_dir": out, "return_image": False})
        deadline = time.monotonic() + 120
        while bridge.is_job_active():
            assert time.monotonic() < deadline
            bridge.pump(20.0)
        with open(os.path.join(out, "shot_manifest.json"), encoding="utf-8") as fh:
            man = json.load(fh)
        cams = [e["camera"] for e in man["camera_trajectory"]]
        assert cams == ["MutCamA", "MutCamB"], cams
        assert man["cut_cameras"] == {"1": "MutCamA", "10": "MutCamB"}, man["cut_cameras"]
    finally:
        bmb.shutdown_singleton()


def probe_wave5_bridge_repo_precedence():
    import types

    roots = os.environ["BLENDER_MCP_ROOTS"]
    stale_root = os.path.join(roots, "stale_addon")
    fake_pkg = types.ModuleType("bridge")
    fake_pkg.__path__ = [os.path.join(stale_root, "bridge")]
    fake_pkg.__file__ = os.path.join(stale_root, "bridge", "__init__.py")
    fake_transport = types.ModuleType("bridge.transport")
    fake_transport.__file__ = os.path.join(stale_root, "bridge", "transport.py")
    calls = []

    class FakeSingleton:
        stop_requested = False

        def stop(self):
            calls.append("stop")
            self.stop_requested = True

    fake_inst = FakeSingleton()
    holder = types.ModuleType("_rust_blender_mcp_bridge_singleton")
    holder.instance = fake_inst
    for name in list(sys.modules):
        if name == "bridge" or name.startswith("bridge.") or name == "_rust_blender_mcp_bridge_singleton":
            sys.modules.pop(name, None)
    sys.modules["bridge"] = fake_pkg
    sys.modules["bridge.transport"] = fake_transport
    sys.modules["_rust_blender_mcp_bridge_singleton"] = holder
    bmb._prepare_direct_bridge_import(PYTHON_DIR)
    assert calls and calls[0] == "stop", calls
    assert sys.modules.get("bridge") is not fake_pkg
    real = sys.modules.get("bridge")
    assert real is not None and os.path.realpath(real.__file__).startswith(os.path.realpath(PYTHON_DIR) + os.sep), real
    assert sys.modules.get("bridge.transport") is not fake_transport


def probe_wave6_vse_trim_validate_dependent_effects():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = "MutWave6Trim"
    bmb.handle_vse_edit(None, {"action": "setup", "scene_name": sc, "fps": 24, "resolution_x": 160, "resolution_y": 90, "frame_start": 1, "frame_end": 100, "reset": True})
    bmb.handle_vse_edit(None, {"action": "subtitle", "scene_name": sc, "items": [
        {"name": "S1", "text": "A", "channel": 1, "timeline_start": 1, "duration_frames": 10},
        {"name": "S2", "text": "B", "channel": 2, "timeline_start": 6, "duration_frames": 10},
    ]})
    bmb.handle_vse_edit(None, {"action": "transition", "scene_name": sc, "kind": "cross", "from_strip": "S1", "to_strip": "S2", "overlap_frames": 5, "channel": 3})
    expect_bridge_error("CONFLICT", bmb.handle_vse_edit, None, {"action": "trim", "scene_name": sc, "strip_name": "S1", "duration_frames": 10, "timeline_start": 40})
    expect_bridge_error("CONFLICT", bmb.handle_vse_edit, None, {"action": "trim", "scene_name": sc, "strip_name": "S1", "duration_frames": 5})
    tl = bmb.handle_vse_edit(None, {"action": "timeline", "scene_name": sc})
    spans = {s["name"]: (s["frame_start"], s["frame_end"]) for s in tl["strips"]}
    assert spans["S1"] == (1, 10) and spans["Xfade_S1_S2"] == (6, 10), spans


def probe_wave6_scene_blend_not_found_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    missing = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "missing_wave6.blend")
    for act in ("open_file", "list_blend_contents", "append_blend", "link_blend"):
        expect_bridge_error("NOT_FOUND", bmb.handle_scene_manage, None, {"action": act, "filepath": missing})


def probe_wave7_oversize_openpose_preflight():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 7680, 4320, 100
    out = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "mut_w7_oversize")
    for mode in ("sequence", "camera"):
        expect_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_render_capture,
            None,
            {
                "mode": mode,
                "passes": ["openpose"],
                "frame_start": 1,
                "frame_end": 1,
                "output_dir": out,
                "return_image": False,
            },
        )
        assert not os.path.exists(out), f"{mode} created output_dir before rejecting"


def probe_wave7_subtitle_edge_location():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_vse_edit(
        None,
        {
            "action": "setup",
            "scene_name": "MutW7Edge",
            "fps": 12,
            "resolution_x": 160,
            "resolution_y": 90,
            "frame_start": 1,
            "frame_end": 24,
        },
    )
    bmb.handle_vse_edit(
        None,
        {
            "action": "subtitle",
            "scene_name": "MutW7Edge",
            "items": [{"name": "S", "text": "before", "location_x": 0.02, "location_y": 0.98}],
        },
    )
    res = bmb.handle_vse_edit(
        None,
        {"action": "subtitle", "scene_name": "MutW7Edge", "items": [{"name": "S", "text": "after"}]},
    )
    loc = res["items"][0]["location"]
    assert abs(loc[0] - 0.02) < 1e-5 and abs(loc[1] - 0.98) < 1e-5, loc
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {
            "action": "subtitle",
            "scene_name": "MutW7Edge",
            "items": [{"name": "S", "text": "after", "location_x": 0.019999}],
        },
    )


def probe_wave7_vse_color_text_reject():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_vse_edit(
        None,
        {
            "action": "setup",
            "scene_name": "MutW7Color",
            "fps": 12,
            "resolution_x": 160,
            "resolution_y": 90,
            "frame_start": 1,
            "frame_end": 24,
        },
    )
    bmb.handle_vse_edit(
        None,
        {
            "action": "subtitle",
            "scene_name": "MutW7Color",
            "items": [{"name": "SubMain", "text": "x", "channel": 6, "timeline_start": 1, "duration_frames": 10}],
        },
    )
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_vse_edit,
        None,
        {"action": "color", "scene_name": "MutW7Color", "strip_name": "SubMain", "brightness": 1.5},
    )


def probe_wave7_scene_resolution_bounds():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.resolution_x, sc.render.resolution_y, sc.render.resolution_percentage = 320, 180, 100
    sc.view_settings.exposure = 0.0
    sc.render.engine = "BLENDER_EEVEE"
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_scene_manage,
        None,
        {
            "action": "update_settings",
            "exposure": 1.5,
            "render_engine": "BLENDER_WORKBENCH",
            "resolution_x": 3,
        },
    )
    assert sc.render.resolution_x == 320, sc.render.resolution_x
    assert float(sc.view_settings.exposure) == 0.0, sc.view_settings.exposure
    assert sc.render.engine == "BLENDER_EEVEE", sc.render.engine
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_scene_manage,
        None,
        {"action": "update_settings", "resolution_y": 65537},
    )
    bmb.handle_scene_manage(
        None, {"action": "update_settings", "resolution_x": 4, "resolution_y": 65536}
    )


def probe_wave7_b2_collection_delete_keep_objects():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "Old"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Keep", "collection": "Old"})
    bmb.handle_collection_crud(None, {"action": "delete", "name": "Old", "delete_objects": False})
    assert "Keep" in bpy.data.objects and "Keep" in bpy.context.scene.objects


def probe_wave7_b2_collection_delete_nested():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "Arch"})
    bmb.handle_collection_crud(None, {"action": "create", "name": "Sub", "parent": "Arch"})
    bmb.handle_collection_crud(None, {"action": "create", "name": "SubSub", "parent": "Sub"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "SubCube", "collection": "Sub"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "SubSubCube", "collection": "SubSub"})
    bmb.handle_collection_crud(None, {"action": "delete", "name": "Arch", "delete_objects": True})
    assert "SubCube" not in bpy.data.objects and "SubSubCube" not in bpy.data.objects
    assert "Sub" not in bpy.data.collections and "SubSub" not in bpy.data.collections


def probe_wave7_b2_collection_delete_ik_helper():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
    bmb.handle_armature_pose(
        None,
        {
            "action": "set_ik",
            "armature_name": "A_Rig",
            "bone_name": "hand.L",
            "chain_length": 2,
            "target": [0.6, 0.0, 1.2],
            "keep_constraint": True,
        },
    )
    assert any(o.type == "EMPTY" and o.name.startswith("_mcp_ik_tgt_") for o in bpy.data.objects)
    bmb.handle_collection_crud(None, {"action": "delete", "name": "Char_A", "delete_objects": True})
    left = [o.name for o in bpy.data.objects if o.type == "EMPTY"]
    assert not left, left


def probe_wave7_b2_linked_object_edit_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    root = os.environ["BLENDER_MCP_ROOTS"]
    bmb.handle_collection_crud(None, {"action": "create", "name": "Library"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "collection": "Library"})
    src = os.path.join(root, "lib_source.blend")
    bmb.handle_scene_manage(None, {"action": "save_file", "filepath": src})
    bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
    bmb.handle_scene_manage(None, {"action": "link_blend", "filepath": src, "objects": ["Cube"]})
    expect_bridge_error(
        "CONTEXT_ERROR", bmb.handle_object_update, None, {"name": "Cube", "location": [3.0, 0.0, 0.0]}
    )
    assert [float(v) for v in bpy.data.objects["Cube"].location] == [0.0, 0.0, 0.0]


def probe_wave7_b2_animated_apply_transform_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(
        None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "scale": [1.0, 2.0, 1.0]}
    )
    bmb.handle_camera_timeline(
        None,
        {"action": "set_keyframe", "object_name": "Cube", "data_path": "location", "value": [3.0, 0.0, 0.0], "frame": 1},
    )
    expect_bridge_error("CONTEXT_ERROR", bmb.handle_object_update, None, {"name": "Cube", "apply_transform": True})
    assert [float(v) for v in bpy.data.objects["Cube"].location] == [3.0, 0.0, 0.0]


def probe_wave7_b2_posed_armature_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
    bmb.handle_armature_pose(
        None, {"action": "set_pose", "armature_name": "A_Rig", "bones": {"upper_arm.L": [40.0, 0.0, 30.0]}}
    )
    bmb.handle_object_update(
        None, {"name": "A_Rig", "scale": [1.33, 0.9, 0.6], "rotation_deg": [28.0, 20.0, 18.0]}
    )
    expect_bridge_error("CONTEXT_ERROR", bmb.handle_object_update, None, {"name": "A_Rig", "apply_transform": True})


def probe_wave7_b2_collection_instance_snap():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(None, {"action": "create", "name": "Block"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Mesh", "collection": "Block"})
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
    bmb.handle_object_update(
        None, {"name": "Cube", "replace_with_collection": "Block", "location": [2.0, 0.0, 5.0]}
    )
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "PLANE", "name": "Plane", "size": 100.0})
    bmb.handle_object_update(None, {"name": "Cube", "snap_to": {"target": "Plane"}})
    bounds = bmb.handle_object_read(None, {"name": "Cube"})["world_bounds"]
    assert abs(bounds["min"][2]) < 1e-4 and abs(bounds["max"][2] - 2.0) < 1e-4, bounds


def probe_wave7_b2_modifier_none_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "EMPTY", "name": "EmptyMod"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_modifier_crud,
        None,
        {"action": "create", "object_name": "EmptyMod", "modifier_type": "SUBSURF", "modifier_name": "Sub"},
    )
    assert len(bpy.data.objects["EmptyMod"].modifiers) == 0


def probe_wave7_b2_modifier_pointer_validation():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
    bmb.handle_object_create(None, {"kind": "LIGHT", "name": "Lamp", "light_type": "AREA"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_modifier_crud,
        None,
        {
            "action": "create",
            "object_name": "Cube",
            "modifier_type": "ARMATURE",
            "modifier_name": "Arm",
            "settings": {"object": "Lamp"},
        },
    )
    assert len(bpy.data.objects["Cube"].modifiers) == 0


def probe_wave7_b2_modifier_curve_apply_error():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    curve_data = bpy.data.curves.new("CurveData", "CURVE")
    curve_obj = bpy.data.objects.new("CurveObj", curve_data)
    bpy.context.scene.collection.objects.link(curve_obj)
    spline = curve_data.splines.new("POLY")
    spline.points.add(2)
    spline.points[0].co = (0.0, 0.0, 0.0, 1.0)
    spline.points[1].co = (1.0, 0.0, 0.0, 1.0)
    spline.points[2].co = (1.0, 1.0, 0.0, 1.0)
    bmb.handle_modifier_crud(
        None,
        {
            "action": "create",
            "object_name": "CurveObj",
            "modifier_type": "BEVEL",
            "modifier_name": "CurveBevel",
            "settings": {"width": 0.05, "segments": 2},
        },
    )
    expect_bridge_error(
        "CONTEXT_ERROR",
        bmb.handle_modifier_crud,
        None,
        {"action": "apply", "object_name": "CurveObj", "modifier_name": "CurveBevel"},
    )
    assert bpy.data.objects["CurveObj"].data == curve_data


def probe_wave7_b2_corrupt_texture_preflight():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bad = os.path.join(os.environ["BLENDER_MCP_ROOTS"], "bad_tex.png")
    with open(bad, "w", encoding="utf-8") as fh:
        fh.write("not an image")
    mats_before = set(bpy.data.materials.keys())
    imgs_before = set(bpy.data.images.keys())
    expect_bridge_error(
        "IO_ERROR", bmb.handle_material_crud, None, {"action": "create", "name": "Bad", "base_color_texture": bad}
    )
    assert set(bpy.data.materials.keys()) == mats_before
    assert set(bpy.data.images.keys()) == imgs_before


def probe_wave7_b2_library_missing_members_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    root = os.environ["BLENDER_MCP_ROOTS"]
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
    src = os.path.join(root, "lib_missing.blend")
    bmb.handle_scene_manage(None, {"action": "save_file", "filepath": src})
    bmb.handle_scene_manage(None, {"action": "new_scene", "use_empty": True})
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_scene_manage,
        None,
        {"action": "append_blend", "filepath": src, "objects": ["Cube", "MissingObj"]},
    )
    assert "Cube" not in bpy.data.objects
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_scene_manage,
        None,
        {"action": "link_blend", "filepath": src, "collections": ["MissingCol"]},
    )


def probe_wave7_b2_collection_create_hide_flags():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_collection_crud(
        None, {"action": "create", "name": "NoShow", "hide_viewport": True, "hide_render": True}
    )
    col = bpy.data.collections["NoShow"]
    assert col.hide_viewport and col.hide_render
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_collection_crud,
        None,
        {"action": "create", "name": "BadFlags", "hide_viewport": "false"},
    )
    assert "BadFlags" not in bpy.data.collections


def probe_wave7_b2_animated_copy_offset_step():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
    bmb.handle_camera_timeline(
        None,
        {
            "action": "set_keyframe",
            "object_name": "Cube",
            "data_path": "location",
            "value": [1.0, 0.0, 0.0],
            "frame": 1,
            "interpolation": "LINEAR",
        },
    )
    bmb.handle_camera_timeline(
        None,
        {
            "action": "set_keyframe",
            "object_name": "Cube",
            "data_path": "location",
            "value": [3.0, 0.0, 0.0],
            "frame": 10,
            "interpolation": "LINEAR",
        },
    )
    bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
    bmb.handle_object_update(
        None, {"name": "Cube", "duplicate_mode": "COPY", "offset_step": [5.0, 0.0, 0.0]}
    )
    dup = bpy.data.objects["Cube.001"]
    bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 10})
    bpy.context.view_layer.update()
    assert abs(float(dup.location.x) - 8.0) < 1e-4, float(dup.location.x)


def probe_wave7_b2_object_read_missing_collection():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube"})
    expect_bridge_error(
        "NOT_FOUND", bmb.handle_object_read, None, {"name": "Cube", "collection": "MissingCol"}
    )


def probe_wave7_b2_parent_bone_collection_response():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
    bmb.handle_collection_crud(None, {"action": "create", "name": "Props"})
    bmb.handle_object_create(
        None, {"kind": "MESH", "primitive": "CUBE", "name": "Prop", "collection": "Props", "location": [0.0, 0.0, 3.0]}
    )
    res = bmb.handle_object_update(
        None,
        {
            "name": "Prop",
            "parent_bone": {"armature": "A_Rig", "bone": "head"},
            "collection": "Props",
        },
    )
    char = res["parent"]["character_collection"]
    assert char is None or "Prop" in [o.name for o in bpy.data.collections[char].objects], res["parent"]


def probe_wave7_b3_heat_body_guard():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutB3"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {
            "action": "equip_outfit",
            "armature_name": "MutB3_Rig",
            "slot": "top",
            "outfit_objects": ["MutB3_Mesh"],
            "bind_mode": "heat",
        },
    )
    assert "MutB3_Mesh" in bpy.data.objects


def probe_wave7_b3_pose_presets_arms():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutTP", "pose_preset": "t_pose"})

    def bones():
        res = bmb.handle_armature_pose(None, {"action": "read_skeleton", "armature_name": "MutTP_Rig"})
        return {b["name"]: b for b in res["bones"]}

    t = bones()
    assert t["hand.L"]["world_head"][0] > t["upper_arm.L"]["world_head"][0] + 0.45, t["hand.L"]
    assert t["hand.R"]["world_head"][0] < t["upper_arm.R"]["world_head"][0] - 0.45, t["hand.R"]
    bmb.handle_armature_pose(
        None, {"action": "reset_pose", "armature_name": "MutTP_Rig", "pose_preset": "a_pose"}
    )
    a = bones()
    assert a["hand.L"]["world_head"][0] > a["upper_arm.L"]["world_head"][0] + 0.25, a["hand.L"]
    assert a["hand.R"]["world_head"][0] < a["upper_arm.R"]["world_head"][0] - 0.25, a["hand.R"]


def probe_wave7_b3_mirror_pose_translation():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutMir"})
    bmb.handle_armature_pose(
        None,
        {
            "action": "set_pose",
            "armature_name": "MutMir_Rig",
            "bones": {
                "shoulder.L": {"rotation_deg": [10.0, 30.0, 20.0], "location": [0.15, 0.05, 0.0]},
                "root": {"location": [0.2, 0.0, 0.0]},
            },
        },
    )

    def heads():
        res = bmb.handle_armature_pose(None, {"action": "read_skeleton", "armature_name": "MutMir_Rig"})
        return {b["name"]: b["world_head"] for b in res["bones"]}

    before = heads()
    bmb.handle_armature_pose(None, {"action": "mirror_pose", "armature_name": "MutMir_Rig", "side": "L_TO_R"})
    after = heads()
    lh, rh = before["shoulder.L"], after["shoulder.R"]
    assert abs(rh[0] + lh[0]) < 1e-3 and abs(rh[1] - lh[1]) < 1e-3 and abs(rh[2] - lh[2]) < 1e-3, (lh, rh)
    assert abs(after["root"][0] + 0.2) < 1e-3, after["root"]


def probe_wave7_b3_openpose_hide_render():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutVis"})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "MutCam", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    bmb.handle_object_create(
        None,
        {
            "kind": "MESH",
            "primitive": "CUBE",
            "name": "MutWall",
            "collection": "MutWalls",
            "location": [0.0, -2.0, 1.0],
            "scale": [2.0, 0.1, 2.0],
        },
    )

    def occluded():
        res = bmb.handle_armature_pose(
            None,
            {
                "action": "project_joints_2d",
                "camera_name": "MutCam",
                "armature_names": ["MutVis_Rig"],
                "format": "COCO18",
            },
        )
        return sum(1 for j in res["people"][0]["joints"] if j["occluded"])

    assert occluded() > 0
    bmb.handle_collection_crud(None, {"action": "update", "name": "MutWalls", "hide_render": True})
    assert occluded() == 0, occluded()


def probe_wave7_b3_openpose_shared_collection():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutShareC"})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "MutCam2", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    bmb.handle_collection_crud(None, {"action": "create", "name": "MutProps"})
    bmb.handle_object_create(
        None,
        {
            "kind": "MESH",
            "primitive": "CUBE",
            "name": "MutWall2",
            "collection": "MutProps",
            "location": [0.0, -2.0, 1.0],
            "scale": [2.0, 0.1, 2.0],
        },
    )

    def occluded():
        res = bmb.handle_armature_pose(
            None,
            {
                "action": "project_joints_2d",
                "camera_name": "MutCam2",
                "armature_names": ["MutShareC_Rig"],
                "format": "COCO18",
            },
        )
        return sum(1 for j in res["people"][0]["joints"] if j["occluded"])

    before = occluded()
    assert before > 0, before
    bmb.handle_object_update(None, {"name": "MutShareC_Rig", "collection": "MutProps"})
    after = occluded()
    assert after == before, (before, after)


def probe_wave7_b3_set_pose_unknown_key():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutSP"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {"action": "set_pose", "armature_name": "MutSP_Rig", "bones": {"head": {"rotaton_deg": [35.0, 0.0, 0.0]}}},
    )
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {"action": "set_pose", "armature_name": "MutSP_Rig", "bones": {"head": {}}},
    )


def probe_wave7_b3_set_pose_pose_preset():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(
        None, {"action": "create_humanoid", "name": "MutPS", "pose_preset": "standing"}
    )
    res = bmb.handle_armature_pose(
        None, {"action": "set_pose", "armature_name": "MutPS_Rig", "pose_preset": "sitting"}
    )
    assert "thigh.L" in res["updated_bones"], res
    sk = bmb.handle_armature_pose(None, {"action": "read_skeleton", "armature_name": "MutPS_Rig"})
    thigh = next(b for b in sk["bones"] if b["name"] == "thigh.L")
    assert abs(thigh["rotation_deg"][0] + 85.0) < 0.1, thigh


def probe_wave7_b3_aim_bone_singular():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutSing"})
    bmb.handle_object_update(None, {"name": "MutSing_Rig", "scale": [0.0, 1.0, 1.0]})
    expect_bridge_error(
        "CONTEXT_ERROR",
        bmb.handle_armature_pose,
        None,
        {"action": "aim_bone", "armature_name": "MutSing_Rig", "bone_name": "head", "target": [1.0, -1.0, 3.0]},
    )


def probe_wave7_b3_aim_bone_zero_direction():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutZero"})
    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.handle_armature_pose,
        None,
        {"action": "aim_bone", "armature_name": "MutZero_Rig", "bone_name": "head", "target": [0.0, 0.0, 1.53]},
    )


def probe_wave7_b3_project_joints_singular_name():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "MutPJ"})
    bmb.handle_object_create(
        None,
        {
            "kind": "CAMERA",
            "name": "MutPJCam",
            "location": [0.0, -6.0, 1.2],
            "look_at": [0.0, -12.0, 1.2],
        },
    )
    res = bmb.handle_armature_pose(
        None,
        {
            "action": "project_joints_2d",
            "armature_name": "MutPJ_Rig",
            "camera_name": "MutPJCam",
            "format": "COCO18",
        },
    )
    assert [p["armature"] for p in res["people"]] == ["MutPJ_Rig"], res


def probe_wave7_material_pbr_bounds():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_material_crud(
        None, {"action": "create", "name": "MutW7Mat", "base_color": [0.5, 0.5, 0.5, 1.0]}
    )
    for key, val in (
        ("alpha", 2.0),
        ("metallic", 3.0),
        ("roughness", -2.0),
        ("transmission", 5.0),
        ("emission_strength", -4.0),
    ):
        expect_bridge_error(
            "INVALID_PARAMS",
            bmb.handle_material_crud,
            None,
            {"action": "update", "name": "MutW7Mat", key: val},
        )
    bmb.handle_material_crud(
        None,
        {
            "action": "update",
            "name": "MutW7Mat",
            "alpha": 1.0,
            "metallic": 1.0,
            "roughness": 0.5,
            "transmission": 1.0,
            "emission_strength": 2.0,
        },
    )


def probe_wave7_b4_scaled_camera_depth():
    from bridge import render as bridge_render
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "size": 2.0})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Cam", "location": [0.0, -5.0, 0.0], "look_at": [0.0, 0.0, 0.0]}
    )
    cam = bpy.data.objects["Cam"]
    bpy.context.view_layer.update()
    before = bridge_render._estimate_depth_range(cam, bpy.context.evaluated_depsgraph_get())
    cam.scale = (3.0, 3.0, 3.0)
    bpy.context.view_layer.update()
    after = bridge_render._estimate_depth_range(cam, bpy.context.evaluated_depsgraph_get())
    assert abs(before[0] - after[0]) < 0.01 and abs(before[1] - after[1]) < 0.01, (before, after)


def probe_wave7_b4_sequence_per_frame_depth():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(
        None,
        {
            "action": "update_settings",
            "resolution_x": 64,
            "resolution_y": 36,
            "resolution_percentage": 100,
            "render_engine": "BLENDER_WORKBENCH",
        },
    )
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "size": 2.0})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Camera", "location": [0.0, -5.0, 0.0], "look_at": [0.0, 0.0, 0.0]}
    )
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Far", "location": [0.0, -50.0, 0.0], "look_at": [0.0, 0.0, 0.0]}
    )
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "C1", "camera_name": "Camera", "frame": 1}
    )
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "C2", "camera_name": "Far", "frame": 2}
    )
    bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
    bridge = _probe_bridge()
    try:
        res = _probe_run_job(
            bridge,
            {
                "mode": "sequence",
                "frame_start": 1,
                "frame_end": 2,
                "passes": ["depth"],
                "samples": 1,
                "output_dir": os.path.join(os.environ["BLENDER_MCP_ROOTS"], "seq_depth"),
            },
        )
    finally:
        bmb.shutdown_singleton()
    manifest = json.load(open(res["manifest_path"], encoding="utf-8"))
    traj = manifest["camera_trajectory"]
    assert len(traj) == 2, traj
    assert traj[1]["depth_range"][1] > traj[0]["depth_range"][1] + 1.0, (
        traj[0]["depth_range"],
        traj[1]["depth_range"],
    )
    assert abs(manifest["depth_range"][1] - max(traj[0]["depth_range"][1], traj[1]["depth_range"][1])) < 1e-3


def probe_wave7_b4_single_frame_cut_camera():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 64, "resolution_y": 36})
    bmb.handle_object_create(
        None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "location": [0.0, 0.0, 1.0], "size": 1.0}
    )
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Camera", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "CutCam", "location": [2.0, -5.0, 1.0], "look_at": [2.0, 0.0, 1.0]}
    )
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "C1", "camera_name": "Camera", "frame": 1}
    )
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "C2", "camera_name": "CutCam", "frame": 2}
    )
    bmb.handle_camera_timeline(None, {"action": "set_timeline", "frame_current": 1})
    root = os.environ["BLENDER_MCP_ROOTS"]
    res = bmb.handle_render_capture(
        None, {"mode": "camera", "frame": 2, "passes": [], "output_dir": os.path.join(root, "cut1")}
    )
    man = json.load(open(res["manifest_path"], encoding="utf-8"))
    assert man["camera_name"] == "CutCam", man["camera_name"]
    res2 = bmb.handle_render_capture(
        None,
        {"mode": "camera", "frame": 2, "camera_name": "Camera", "passes": [], "output_dir": os.path.join(root, "cut2")},
    )
    man2 = json.load(open(res2["manifest_path"], encoding="utf-8"))
    assert man2["camera_name"] == "Camera", man2["camera_name"]


def probe_wave7_b4_cut_read_missing_cameras():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "Camera", "location": [0.0, -5.0, 1.0]})
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "First", "camera_name": "Camera", "frame": 1}
    )
    bmb.handle_object_delete(None, {"name": "Camera"})
    rd = bmb.handle_camera_timeline(None, {"action": "cut_manage", "op": "read"})
    assert rd.get("missing_cameras"), rd
    assert not any(c.get("camera") == "Camera" for c in rd["cuts"]), rd


def probe_wave7_b4_dangling_cut_resolution():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(None, {"action": "update_settings", "resolution_x": 64, "resolution_y": 36})
    bmb.handle_object_create(
        None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "location": [0.0, 0.0, 1.0], "size": 1.0}
    )
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "CamMain", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "CamCut", "location": [2.0, -5.0, 1.0], "look_at": [2.0, 0.0, 1.0]}
    )
    bpy.context.scene.camera = bpy.data.objects["CamMain"]
    bmb.handle_camera_timeline(
        None, {"action": "cut_manage", "op": "create", "cut_name": "Wide", "camera_name": "CamCut", "frame": 1}
    )
    bmb.handle_object_delete(None, {"name": "CamCut"})
    bpy.context.scene.camera = bpy.data.objects["CamMain"]
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "NewCam", "location": [1.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    root = os.environ["BLENDER_MCP_ROOTS"]
    expect_bridge_error(
        "NOT_FOUND", bmb.handle_render_capture, None, {"mode": "storyboard", "output_dir": os.path.join(root, "sb_missing")}
    )
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_render_capture,
        None,
        {"mode": "sequence", "frame_start": 1, "frame_end": 2, "passes": [], "output_dir": os.path.join(root, "seq_missing")},
    )
    expect_bridge_error(
        "NOT_FOUND",
        bmb.handle_render_capture,
        None,
        {"mode": "mock_video", "frame_start": 1, "frame_end": 2, "output_dir": os.path.join(root, "mv_missing")},
    )
    sb = bmb.handle_render_capture(
        None, {"mode": "storyboard", "camera_name": "NewCam", "output_dir": os.path.join(root, "sb_ok")}
    )
    assert sb["cuts"][0]["camera"] == "NewCam", sb["cuts"]


def probe_wave7_b4_negative_timeline_start():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.frame_start, sc.frame_end = 1, 250
    expect_bridge_error(
        "INVALID_PARAMS", bmb.handle_camera_timeline, None, {"action": "set_timeline", "frame_start": -8}
    )
    assert sc.frame_start == 1, sc.frame_start
    expect_bridge_error(
        "INVALID_PARAMS", bmb.handle_camera_timeline, None, {"action": "set_timeline", "frame_end": -2}
    )
    assert sc.frame_end == 250, sc.frame_end


def probe_wave7_b4_duplicate_pass_dedupe():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(
        None,
        {
            "action": "update_settings",
            "resolution_x": 64,
            "resolution_y": 36,
            "resolution_percentage": 100,
            "render_engine": "BLENDER_WORKBENCH",
        },
    )
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "Cube", "size": 2.0})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Camera", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 0.0]}
    )
    bpy.context.scene.camera = bpy.data.objects["Camera"]
    bridge = _probe_bridge()
    try:
        res = _probe_run_job(
            bridge,
            {
                "mode": "sequence",
                "frame_start": 1,
                "frame_end": 2,
                "passes": ["beauty", "beauty"],
                "output_dir": os.path.join(os.environ["BLENDER_MCP_ROOTS"], "seq_dup"),
            },
        )
    finally:
        bmb.shutdown_singleton()
    assert len(res["passes"]["beauty"]) == 2, res["passes"]


def probe_wave7_b4_beauty_only_characters():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_scene_manage(
        None,
        {
            "action": "update_settings",
            "resolution_x": 96,
            "resolution_y": 72,
            "resolution_percentage": 100,
            "render_engine": "BLENDER_WORKBENCH",
        },
    )
    bmb.handle_armature_pose(None, {"action": "create_humanoid", "name": "A"})
    bmb.handle_object_create(
        None, {"kind": "CAMERA", "name": "Face", "location": [0.0, -5.0, 1.0], "look_at": [0.0, 0.0, 1.0]}
    )
    root = os.environ["BLENDER_MCP_ROOTS"]
    r = bmb.handle_render_capture(
        None, {"mode": "camera", "camera_name": "Face", "passes": ["beauty"], "output_dir": os.path.join(root, "beauty")}
    )
    s = bmb.handle_render_capture(
        None,
        {
            "mode": "camera",
            "camera_name": "Face",
            "passes": ["beauty", "openpose"],
            "output_dir": os.path.join(root, "both"),
        },
    )
    chars = [json.load(open(x["manifest_path"], encoding="utf-8"))["characters"] for x in (r, s)]
    assert chars[0] and chars[0] == chars[1], chars


def probe_wave7_b4_material_keyframes():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "MESH", "primitive": "CUBE", "name": "MatCube", "size": 1.0})
    bmb.handle_material_crud(None, {"action": "create", "name": "KeyMat", "base_color": [0.2, 0.5, 0.8, 1.0]})
    bmb.handle_material_crud(
        None, {"action": "assign", "name": "KeyMat", "object_name": "MatCube", "slot_index": 0}
    )
    res = bmb.handle_camera_timeline(
        None,
        {
            "action": "set_keyframe",
            "object_name": "MatCube",
            "data_path": "active_material.diffuse_color",
            "frame": 1,
            "value": [0.9, 0.1, 0.1, 1.0],
        },
    )
    assert res["inserted"], res
    res2 = bmb.handle_camera_timeline(
        None,
        {
            "action": "set_keyframe",
            "object_name": "MatCube",
            "data_path": "data.materials[0].diffuse_color",
            "frame": 2,
            "value": [0.2, 0.2, 0.9, 1.0],
        },
    )
    assert res2["inserted"], res2
    listed = bmb.handle_camera_timeline(None, {"action": "list_keyframes", "object_name": "MatCube"})
    assert any(k["target"] == "KeyMat" and k["data_path"] == "diffuse_color" for k in listed["keyframes"]), listed["keyframes"]


def _probe_make_bg_fixture():
    bpy.ops.wm.read_factory_settings(use_empty=True)
    bmb.handle_object_create(None, {"kind": "CAMERA", "name": "CamA", "location": [0.0, -6.0, 2.0]})
    root = os.environ["BLENDER_MCP_ROOTS"]
    paths = []
    for name, color in (("bg_a.png", (0.2, 0.5, 0.8, 1.0)), ("bg_b.png", (0.8, 0.2, 0.3, 1.0))):
        p = os.path.join(root, name)
        img = bpy.data.images.new(name, width=8, height=8)
        img.pixels = list(color) * 64
        img.filepath_raw = p
        img.file_format = "PNG"
        img.save()
        bpy.data.images.remove(img)
        paths.append(p)
    bmb.handle_camera_timeline(
        None,
        {
            "action": "background_image",
            "camera_name": "CamA",
            "filepath": paths[0],
            "alpha": 0.4,
            "display_depth": "BACK",
            "frame_method": "FIT",
        },
    )
    bmb.handle_camera_timeline(
        None,
        {
            "action": "background_image",
            "camera_name": "CamA",
            "filepath": paths[1],
            "alpha": 0.85,
            "display_depth": "FRONT",
            "frame_method": "CROP",
        },
    )
    return paths


def probe_wave7_b4_background_image_in_place():
    _probe_make_bg_fixture()
    cam = bpy.data.objects["CamA"]
    bgs = cam.data.background_images
    assert len(bgs) == 1, len(bgs)
    bg = bgs[0]
    assert (
        os.path.basename(bg.image.filepath) == "bg_b.png"
        and abs(bg.alpha - 0.85) < 0.01
        and bg.display_depth == "FRONT"
        and bg.frame_method == "CROP"
    ), (bg.image.filepath, bg.alpha, bg.display_depth, bg.frame_method)


def probe_wave7_b4_background_image_rollback():
    paths = _probe_make_bg_fixture()
    from bridge import camera as bridge_camera

    real_apply = bridge_camera._apply_background_plan

    def failing_apply(cam_obj, plan):
        real_apply(cam_obj, plan)
        raise RuntimeError("boom after apply")

    bridge_camera._apply_background_plan = failing_apply
    try:
        try:
            bmb.handle_camera_timeline(
                None,
                {
                    "action": "background_image",
                    "camera_name": "CamA",
                    "filepath": paths[0],
                    "alpha": 0.2,
                    "display_depth": "BACK",
                    "frame_method": "STRETCH",
                },
            )
        except RuntimeError:
            pass
        else:
            raise AssertionError("expected RuntimeError")
    finally:
        bridge_camera._apply_background_plan = real_apply
    cam = bpy.data.objects["CamA"]
    assert len(cam.data.background_images) == 1, len(cam.data.background_images)
    bg = cam.data.background_images[0]
    assert (
        os.path.basename(bg.image.filepath) == "bg_b.png"
        and abs(bg.alpha - 0.85) < 0.01
        and bg.display_depth == "FRONT"
        and bg.frame_method == "CROP"
    ), (bg.image.filepath, bg.alpha, bg.display_depth, bg.frame_method)


def probe_platform_policies():
    from bridge import platform_compat as pc

    expect_bridge_error(
        "INVALID_PARAMS",
        bmb.validate_safe_path,
        os.path.join(os.environ["BLENDER_MCP_ROOTS"], "a\u0080b.png"),
    )
    assert pc.is_blender_config_dir(("library", "application support", "blender", "config"))
    assert pc.is_blender_config_dir(
        ("users", "alice", "library", "application support", "blender", "5.2", "config")
    )
    assert pc.is_blender_config_dir((".config", "blender", "custom", "config"))
    assert pc.is_blender_config_dir(("home", "alice", ".config", "blender", "5.2", "config"))
    assert pc.is_blender_config_dir(("home", "alice", "blender", "5.2", "config"))
    assert not pc.is_blender_config_dir(("home", "alice", "blender", "5.2", "scripts"))
    win = pc._split_roots_env_for("windows", r"C:\work;C:\out")
    assert [p.as_posix() for p in win] == ["C:/work", "C:/out"], win
    assert len(pc._split_roots_env_for("windows", r"C:\work:C:\out")) == 1
    posix = pc._split_roots_env_for("linux", "/work:/out;/legacy")
    assert [p.as_posix() for p in posix] == ["/work", "/out;/legacy"], posix
    macos = pc._split_roots_env_for("macos", "/Users/alice/My;Projects:/opt/blender")
    assert [p.as_posix() for p in macos] == ["/Users/alice/My;Projects", "/opt/blender"], macos
    assert pc.ascii_lower("ÄBC") == "Äbc"
    assert pc.ascii_upper("äbc") == "äBC"
    assert (
        pc._vse_system_font_candidates_for("windows", "  DEFAULT  ")[0]
        .as_posix()
        .endswith("C:/Windows/Fonts/malgun.ttf")
    )
    assert (
        pc._default_instance_file_for("linux", {"HOME": "/home/alice"}.get, "/tmp/fallback").as_posix()
        == "/home/alice/.local/state/rust-blender-mcp/instance.json"
    )
    assert (
        pc._default_instance_file_for("macos", {"HOME": "/Users/alice"}.get, "/tmp/fallback").as_posix()
        == "/Users/alice/Library/Caches/rust-blender-mcp/instance.json"
    )


def probe_posix_watchdog():
    from bridge import transport

    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))

    assert transport._posix_parent_alive(100, True, getppid=lambda: 200, kill=kill) is False
    assert calls == []
    assert transport._posix_parent_alive(100, True, getppid=lambda: 100, kill=kill) is True
    assert calls == [(100, 0)]

    def missing(_pid, _sig):
        raise ProcessLookupError

    def denied(_pid, _sig):
        raise PermissionError

    assert transport._posix_parent_alive(100, False, getppid=lambda: 1, kill=missing) is False
    assert transport._posix_parent_alive(100, False, getppid=lambda: 1, kill=denied) is True


def probe_strict_explicit_encoder():
    import types
    from pathlib import Path
    from unittest import mock
    from bridge import vse

    tmp = os.environ["BLENDER_MCP_ROOTS"]
    frames = Path(tmp) / "strict_frames"
    frames.mkdir(parents=True, exist_ok=True)
    mp4 = Path(tmp) / "strict.mp4"
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        mp4.write_bytes(b"mp4")
        return types.SimpleNamespace(returncode=0, stdout="", stderr=" ".join(cmd))

    with mock.patch.object(vse, "_vse_ffmpeg_tools", return_value=("/fake/ffmpeg", None)), \
         mock.patch.object(vse, "_vse_ffmpeg_has_encoder", side_effect=lambda _f, enc: (True, enc)), \
         mock.patch.object(vse, "_vse_encoder_preflight", side_effect=lambda _f, enc, _p, _c: {"ok": enc != "h264_nvenc", "encoder": enc, "command": [], "stderr_tail": ""}), \
         mock.patch.object(vse.platform_compat, "vse_encoder_probe_order", return_value=("h264_nvenc", "libx264")), \
         mock.patch.object(vse.subprocess, "run", side_effect=fake_run):
        try:
            vse._vse_encode(frames, None, mp4, 12.0, 1, {"encoder": "h264_nvenc", "preset": "p5", "cq": 19})
        except bmb.BridgeError as exc:
            assert exc.code == "UNSUPPORTED", exc.code
        else:
            raise AssertionError("explicit h264_nvenc fell back to another encoder")
        assert calls == [], calls
        res = vse._vse_encode(frames, None, mp4, 12.0, 1, {"encoder": "auto", "preset": "p5", "cq": 19})
        assert res["encoder"] == "libx264" and res["hardware_accelerated"] is False, res
        assert len(calls) == 1, calls


def probe_font_validation():
    from bridge import vse

    expect_bridge_error("INVALID_PARAMS", vse._vse_font, None)
    expect_bridge_error("INVALID_PARAMS", vse._vse_font, False)
    expect_bridge_error("INVALID_PARAMS", vse._vse_font, 0)
    expect_bridge_error("INVALID_PARAMS", vse._vse_font, "")
    expect_bridge_error("INVALID_PARAMS", vse._vse_font, "   ")


def probe_symlink_parent_guard():
    import shutil
    import subprocess
    import tempfile
    from pathlib import Path
    from unittest import mock
    from bridge import security

    root = Path(
        tempfile.mkdtemp(prefix="mutation_symlink_parent_", dir=os.environ["BLENDER_MCP_ROOTS"])
    )
    old_roots = os.environ.get("BLENDER_MCP_ROOTS")
    try:
        allowed = root / "allowed"
        outside_sub = root / "outside" / "sub"
        allowed.mkdir()
        outside_sub.mkdir(parents=True)
        dir_link = allowed / "dir"
        os.environ["BLENDER_MCP_ROOTS"] = str(allowed)
        if sys.platform == "win32":
            proc = subprocess.run(
                ["cmd", "/C", "mklink", "/J", str(dir_link), str(outside_sub)],
                capture_output=True,
                text=True,
                errors="replace",
            )
            assert proc.returncode == 0, proc.stderr
            bounce = outside_sub / "bounce"
            real_is_reparse = security._is_reparse_or_symlink
            real_readlink = os.readlink

            def fake_is_reparse(p):
                return p.name == bounce.name or real_is_reparse(p)

            def fake_readlink(p):
                if Path(p).name == bounce.name:
                    return "../evil_missing.png"
                return real_readlink(p)

            try:
                with mock.patch.object(
                    security, "_is_reparse_or_symlink", side_effect=fake_is_reparse
                ), mock.patch.object(security.os, "readlink", side_effect=fake_readlink):
                    expect_bridge_error(
                        "UNAUTHORIZED", security.validate_safe_path, str(dir_link / "bounce")
                    )
            finally:
                os.rmdir(dir_link)
        else:
            os.symlink(outside_sub, dir_link)
            os.symlink("../evil_missing.png", outside_sub / "bounce")
            expect_bridge_error(
                "UNAUTHORIZED", security.validate_safe_path, str(dir_link / "bounce")
            )
    finally:
        if old_roots is not None:
            os.environ["BLENDER_MCP_ROOTS"] = old_roots
        shutil.rmtree(root, ignore_errors=True)


PROBES = {
    "bool": probe_bool,
    "use_scripts": probe_use_scripts,
    "hdri": probe_hdri,
    "vse_channel": probe_vse_channel,
    "subtitle_margin": probe_subtitle_margin,
    "material_color": probe_material_color,
    "material_bump": probe_material_bump,
    "hello_timeout": probe_hello_timeout,
    "security_traversal": probe_security_traversal,
    "render_mode_before_path": probe_render_mode_before_path,
    "vse_setup_fps_zero": probe_vse_setup_fps_zero,
    "transport_readline_cursor": probe_transport_readline_cursor,
    "rig_set_ik_use_tail": probe_rig_set_ik_use_tail,
    "vse_trim_mute_none": probe_vse_trim_mute_none,
    "bool_none": probe_bool_none,
    "exec_bpy_default_timeout": probe_exec_bpy_default_timeout,
    "transport_reject_nan": probe_transport_reject_nan,
    "material_update_prevalidate": probe_material_update_prevalidate,
    "transport_shutdown_drain": probe_transport_shutdown_drain,
    "render_marker_camera_override": probe_render_marker_camera_override,
    "objects_edit_mode_apply_guard": probe_objects_edit_mode_apply_guard,
    "camera_light_keyframes": probe_camera_light_keyframes,
    "transport_finished_progress": probe_transport_finished_progress,
    "scene_import_asset_guards": probe_scene_import_asset_guards,
    "materials_preserve_external": probe_materials_preserve_external,
    "modifier_apply_multiuser": probe_modifier_apply_multiuser,
    "apply_transform_empty_guard": probe_apply_transform_empty_guard,
    "modifier_pointer_resolution": probe_modifier_pointer_resolution,
    "equip_outfit_align": probe_equip_outfit_align,
    "vse_trim_still_hold": probe_vse_trim_still_hold,
    "armature_world_bounds": probe_armature_world_bounds,
    "storyboard_stamps": probe_storyboard_stamps,
    "keyframe_depsgraph_flush": probe_keyframe_depsgraph_flush,
    "outfit_companion_cleanup": probe_outfit_companion_cleanup,
    "orbit_helper_cleanup": probe_orbit_helper_cleanup,
    "rig_live_ik_replace": probe_rig_live_ik_replace,
    "rig_reset_pose_clears_ik": probe_rig_reset_pose_clears_ik,
    "wave4_bone_body_guard": probe_wave4_bone_body_guard,
    "wave4_shared_mesh_isolation": probe_wave4_shared_mesh_isolation,
    "wave4_orbit_helper_ownership": probe_wave4_orbit_helper_ownership,
    "wave4_frame_shot_ortho_portrait": probe_wave4_frame_shot_ortho_portrait,
    "wave4_frame_shot_persp_ultrawide": probe_wave4_frame_shot_persp_ultrawide,
    "wave4_ik_use_tail_false_bake": probe_wave4_ik_use_tail_false_bake,
    "wave4_object_delete_helpers": probe_wave4_object_delete_helpers,
    "wave4_strip_outfit_tags": probe_wave4_strip_outfit_tags,
    "wave4_easing_data_paths": probe_wave4_easing_data_paths,
    "wave4_hdri_corrupt_precheck": probe_wave4_hdri_corrupt_precheck,
    "wave4_workbench_aa_preserve": probe_wave4_workbench_aa_preserve,
    "wave4_object_material_assign": probe_wave4_object_material_assign,
    "wave4_line_uv_fallback": probe_wave4_line_uv_fallback,
    "wave4_external_material_uv_fallback": probe_wave4_external_material_uv_fallback,
    "wave4_bounds_direct_only": probe_wave4_bounds_direct_only,
    "wave4_quad_view_bad_camera": probe_wave4_quad_view_bad_camera,
    "wave4_vse_cross_remove": probe_wave4_vse_cross_remove,
    "wave4_vse_cross_move_guard": probe_wave4_vse_cross_move_guard,
    "wave4_vse_subtitle_rna_rollback": probe_wave4_vse_subtitle_rna_rollback,
    "wave4_vse_subtitle_partial_update": probe_wave4_vse_subtitle_partial_update,
    "wave4_vse_render_resolution_percentage": probe_wave4_vse_render_resolution_percentage,
    "wave4_vse_setup_frame_current": probe_wave4_vse_setup_frame_current,
    "wave4_vse_sound_cleanup": probe_wave4_vse_sound_cleanup,
    "wave5_orm_inline_multiply": probe_wave5_orm_inline_multiply,
    "wave5_orbit_world_bake": probe_wave5_orbit_world_bake,
    "wave5_disjoint_handheld": probe_wave5_disjoint_handheld,
    "wave5_hidden_collection_render": probe_wave5_hidden_collection_render,
    "wave5_save_file_compress": probe_wave5_save_file_compress,
    "wave5_vse_save_absolute": probe_wave5_vse_save_absolute,
    "wave5_sequence_cut_cameras": probe_wave5_sequence_cut_cameras,
    "wave5_bridge_repo_precedence": probe_wave5_bridge_repo_precedence,
    "wave6_vse_trim_validate_dependent_effects": probe_wave6_vse_trim_validate_dependent_effects,
    "wave6_scene_blend_not_found_guard": probe_wave6_scene_blend_not_found_guard,
    "wave7_oversize_openpose_preflight": probe_wave7_oversize_openpose_preflight,
    "wave7_subtitle_edge_location": probe_wave7_subtitle_edge_location,
    "wave7_vse_color_text_reject": probe_wave7_vse_color_text_reject,
    "wave7_scene_resolution_bounds": probe_wave7_scene_resolution_bounds,
    "wave7_material_pbr_bounds": probe_wave7_material_pbr_bounds,
    "wave7_b2_collection_delete_keep_objects": probe_wave7_b2_collection_delete_keep_objects,
    "wave7_b2_collection_delete_nested": probe_wave7_b2_collection_delete_nested,
    "wave7_b2_collection_delete_ik_helper": probe_wave7_b2_collection_delete_ik_helper,
    "wave7_b2_linked_object_edit_guard": probe_wave7_b2_linked_object_edit_guard,
    "wave7_b2_animated_apply_transform_guard": probe_wave7_b2_animated_apply_transform_guard,
    "wave7_b2_posed_armature_guard": probe_wave7_b2_posed_armature_guard,
    "wave7_b2_collection_instance_snap": probe_wave7_b2_collection_instance_snap,
    "wave7_b2_modifier_none_guard": probe_wave7_b2_modifier_none_guard,
    "wave7_b2_modifier_pointer_validation": probe_wave7_b2_modifier_pointer_validation,
    "wave7_b2_modifier_curve_apply_error": probe_wave7_b2_modifier_curve_apply_error,
    "wave7_b2_corrupt_texture_preflight": probe_wave7_b2_corrupt_texture_preflight,
    "wave7_b2_library_missing_members_guard": probe_wave7_b2_library_missing_members_guard,
    "wave7_b2_collection_create_hide_flags": probe_wave7_b2_collection_create_hide_flags,
    "wave7_b2_animated_copy_offset_step": probe_wave7_b2_animated_copy_offset_step,
    "wave7_b2_object_read_missing_collection": probe_wave7_b2_object_read_missing_collection,
    "wave7_b2_parent_bone_collection_response": probe_wave7_b2_parent_bone_collection_response,
    "wave7_b3_heat_body_guard": probe_wave7_b3_heat_body_guard,
    "wave7_b3_pose_presets_arms": probe_wave7_b3_pose_presets_arms,
    "wave7_b3_mirror_pose_translation": probe_wave7_b3_mirror_pose_translation,
    "wave7_b3_openpose_hide_render": probe_wave7_b3_openpose_hide_render,
    "wave7_b3_openpose_shared_collection": probe_wave7_b3_openpose_shared_collection,
    "wave7_b3_set_pose_unknown_key": probe_wave7_b3_set_pose_unknown_key,
    "wave7_b3_set_pose_pose_preset": probe_wave7_b3_set_pose_pose_preset,
    "wave7_b3_aim_bone_singular": probe_wave7_b3_aim_bone_singular,
    "wave7_b3_aim_bone_zero_direction": probe_wave7_b3_aim_bone_zero_direction,
    "wave7_b3_project_joints_singular_name": probe_wave7_b3_project_joints_singular_name,
    "wave7_b4_scaled_camera_depth": probe_wave7_b4_scaled_camera_depth,
    "wave7_b4_sequence_per_frame_depth": probe_wave7_b4_sequence_per_frame_depth,
    "wave7_b4_single_frame_cut_camera": probe_wave7_b4_single_frame_cut_camera,
    "wave7_b4_cut_read_missing_cameras": probe_wave7_b4_cut_read_missing_cameras,
    "wave7_b4_dangling_cut_resolution": probe_wave7_b4_dangling_cut_resolution,
    "wave7_b4_negative_timeline_start": probe_wave7_b4_negative_timeline_start,
    "wave7_b4_duplicate_pass_dedupe": probe_wave7_b4_duplicate_pass_dedupe,
    "wave7_b4_beauty_only_characters": probe_wave7_b4_beauty_only_characters,
    "wave7_b4_material_keyframes": probe_wave7_b4_material_keyframes,
    "wave7_b4_background_image_in_place": probe_wave7_b4_background_image_in_place,
    "wave7_b4_background_image_rollback": probe_wave7_b4_background_image_rollback,
    "platform_policies": probe_platform_policies,
    "posix_watchdog": probe_posix_watchdog,
    "strict_explicit_encoder": probe_strict_explicit_encoder,
    "font_validation": probe_font_validation,
    "symlink_parent_guard": probe_symlink_parent_guard,
}

argv = sys.argv
probe_name = argv[argv.index("--") + 1] if "--" in argv else ""
try:
    PROBES[probe_name]()
except Exception:
    traceback.print_exc()
    print("MUTATION_KILLED")
    sys.exit(1)
print("MUTATION_PROBE_OK")
sys.exit(0)
'''


def copy_workspace(dest: Path) -> None:
    def ignore(_dir, names):
        ignored = set()
        for name in names:
            if name in {".git", "target", "__pycache__", ".pytest_cache", ".mypy_cache"}:
                ignored.add(name)
            elif name.endswith(".pyc"):
                ignored.add(name)
        return ignored

    shutil.copytree(REPO_ROOT, dest, ignore=ignore)
    (dest / "_mutation_probe.py").write_text(PROBE_SCRIPT, encoding="utf-8")


def classify_rust(returncode: int, output: str) -> str:
    if returncode == 0:
        return "SURVIVED"
    if "error: could not compile" in output or "error[E" in output:
        return "ERROR"
    if "test result: FAILED" in output or "panicked at" in output or "assertion" in output.lower():
        return "KILLED"
    return "ERROR"


def classify_python(returncode: int, output: str) -> str:
    if returncode == 0:
        return "SURVIVED"
    if "MUTATION_KILLED" in output:
        return "KILLED"
    if "SyntaxError" in output or "IndentationError" in output:
        return "ERROR"
    if "Traceback" in output or "AssertionError" in output:
        return "KILLED"
    return "ERROR"


def run_mutant(workspace: Path, mutant: dict, blender: Path, probe_tmp: Path, timeout: int):
    target = workspace / mutant["file"]
    original = target.read_bytes()
    raw_text = original.decode("utf-8")
    crlf = "\r\n" in raw_text
    text = raw_text.replace("\r\n", "\n") if crlf else raw_text
    expected = mutant.get("count", 1)
    found = text.count(mutant["find"])
    if found != expected:
        return "ERROR", 0.0, f"harness: expected {expected} occurrence(s), found {found} in {mutant['file']}"
    mutated_text = text.replace(mutant["find"], mutant["replace"])
    mutated = mutated_text.replace("\n", "\r\n") if crlf else mutated_text
    if mutant["runner"]["kind"] == "python":
        try:
            compile(mutated, str(target), "exec")
        except SyntaxError as exc:
            return "ERROR", 0.0, f"harness: mutated Python is invalid: {exc}"
    started = time.monotonic()
    try:
        target.write_bytes(mutated.encode("utf-8"))
        runner = mutant["runner"]
        if runner["kind"] == "rust":
            cmd = ["cargo", "test", "--lib", runner["test"]]
            env = os.environ.copy()
            env["CARGO_TARGET_DIR"] = str(workspace / "target")
            proc = subprocess.run(
                cmd,
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
            output = proc.stdout + proc.stderr
            return classify_rust(proc.returncode, output), time.monotonic() - started, output[-1200:]
        probe_env = os.environ.copy()
        probe_env.update(
            {
                "BLENDER_MCP_ROOTS": str(probe_tmp),
                "BLENDER_MCP_INSTANCE_FILE": str(probe_tmp / "instance.json"),
                "BLENDER_ALLOW_EXEC_BPY": "true",
                "PYTHONDONTWRITEBYTECODE": "1",
                "TMPDIR": str(probe_tmp),
            }
        )
        proc = subprocess.run(
            [
                str(blender),
                "--background",
                "--factory-startup",
                "--python",
                str(workspace / "_mutation_probe.py"),
                "--",
                runner["probe"],
            ],
            cwd=str(workspace),
            env=probe_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        output = proc.stdout + proc.stderr
        return classify_python(proc.returncode, output), time.monotonic() - started, output[-1200:]
    except subprocess.TimeoutExpired:
        return "ERROR", time.monotonic() - started, f"timeout after {timeout}s"
    finally:
        target.write_bytes(original)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--filter", default="", help="only run mutants whose id/file/probe contains this substring")
    parser.add_argument("--json-out", default="", help="write structured results JSON to this path")
    parser.add_argument("--timeout", type=int, default=120, help="per-mutant test timeout in seconds")
    parser.add_argument("--blender", default=os.environ.get("BLENDER_EXECUTABLE", str(DEFAULT_BLENDER)))
    args = parser.parse_args()

    selected = [
        m
        for m in MUTANTS
        if not args.filter
        or args.filter in m["id"]
        or args.filter in m["file"]
        or args.filter in m["runner"].get("probe", "")
        or args.filter in m["runner"].get("test", "")
    ]
    if not selected:
        print(f"no mutants match filter '{args.filter}'", file=sys.stderr)
        return 2

    blender = Path(args.blender)
    tmp_root = Path(tempfile.mkdtemp(prefix="blender_mcp_mutation_"))
    workspace = tmp_root / "repo"
    probe_tmp = tmp_root / "probe_tmp"
    probe_tmp.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        print(f"copying repository into isolated workspace {workspace}", flush=True)
        copy_workspace(workspace)
        if any(m["runner"]["kind"] == "rust" for m in selected):
            print("prebuilding Rust test binaries in isolated workspace...", flush=True)
            prebuild = subprocess.run(
                ["cargo", "test", "--lib", "--no-run"],
                cwd=str(workspace),
                env={**os.environ, "CARGO_TARGET_DIR": str(workspace / "target")},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=600,
            )
            if prebuild.returncode != 0:
                print(prebuild.stdout + prebuild.stderr, file=sys.stderr)
                print("baseline cargo test --lib --no-run failed", file=sys.stderr)
                return 2

        for index, mutant in enumerate(selected, 1):
            status, elapsed, detail = run_mutant(workspace, mutant, blender, probe_tmp, args.timeout)
            results.append(
                {
                    "id": mutant["id"],
                    "file": mutant["file"],
                    "description": mutant["description"],
                    "runner": mutant["runner"],
                    "status": status,
                    "elapsed_s": round(elapsed, 2),
                    "detail": detail,
                }
            )
            print(
                f"[{index}/{len(selected)}] {status:8s} {mutant['id']} ({mutant['file']}, {elapsed:.1f}s)",
                flush=True,
            )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    killed = sum(1 for r in results if r["status"] == "KILLED")
    survived = sum(1 for r in results if r["status"] == "SURVIVED")
    errors = sum(1 for r in results if r["status"] == "ERROR")
    scored = killed + survived
    kill_rate = (killed / scored) if scored else 0.0
    summary = {
        "total": len(results),
        "killed": killed,
        "survived": survived,
        "error": errors,
        "kill_rate": round(kill_rate, 4),
        "results": results,
    }
    print(
        f"mutation summary: total={len(results)} killed={killed} survived={survived} "
        f"error={errors} kill_rate={kill_rate:.1%}"
    )
    if survived:
        print("SURVIVED mutants (weak tests):")
        for r in results:
            if r["status"] == "SURVIVED":
                print(f"  {r['id']} ({r['file']})")
    if errors:
        print("ERROR mutants (harness or compile problems):")
        for r in results:
            if r["status"] == "ERROR":
                print(f"  {r['id']}: {r['detail'].splitlines()[-1] if r['detail'] else ''}")
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print(f"wrote {out_path}")
    return 1 if (survived or errors) else 0


if __name__ == "__main__":
    raise SystemExit(main())
