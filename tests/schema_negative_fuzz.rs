//! Schema-driven negative fuzzing for every declared property of all 15 MCP tools.
//!
//! The fuzzer reads `blender_mcp::schemas::tool_definitions()` at runtime, builds valid minimal
//! base arguments for every tool/action/mode, and injects wrong-type, bogus-enum, wrong-shape and
//! boundary-violating values for every declared `inputSchema.properties` entry.
//!
//! A rejected call must return `ErrorCode::InvalidParams`. Any accepted invalid value, or any
//! non-`InvalidParams` error code, is reported with the exact
//! `(tool, action/mode context, property, injected value)` tuple and fails the test. Real gaps in
//! `src/schemas.rs` stay red on purpose.
//!
//! Run: cargo test --test schema_negative_fuzz -- --nocapture

use blender_mcp::config::Config;
use blender_mcp::schemas::{tool_definitions, validate_tool_call};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

struct Ctx {
    label: &'static str,
    args: Value,
}

fn s(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

fn temp_root() -> PathBuf {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let root = std::env::temp_dir().join(format!(
        "mcp_schema_fuzz_{}_{}",
        std::process::id(),
        nanos
    ));
    std::fs::create_dir_all(&root).unwrap();
    root
}

fn ctx(label: &'static str, args: Value) -> Ctx {
    Ctx { label, args }
}

fn build_contexts(tool: &str, root: &Path) -> Vec<Ctx> {
    let blend = s(&root.join("scene.blend"));
    let asset = s(&root.join("asset.glb"));
    let out = s(&root.join("out"));
    let png = s(&root.join("clip.png"));
    let wav = s(&root.join("tone.wav"));
    match tool {
        "blender_session" => ["status", "connect", "launch_gui", "launch_headless", "install_addon", "shutdown"]
            .iter()
            .map(|action| {
                let label: &'static str = match *action {
                    "status" => "status",
                    "connect" => "connect",
                    "launch_gui" => "launch_gui",
                    "launch_headless" => "launch_headless",
                    "install_addon" => "install_addon",
                    _ => "shutdown",
                };
                ctx(label, json!({"action": action}))
            })
            .collect(),
        "scene_read" => vec![ctx("default", json!({}))],
        "scene_manage" => vec![
            ctx("new_scene", json!({"action": "new_scene"})),
            ctx("open_file", json!({"action": "open_file", "filepath": blend})),
            ctx("save_file", json!({"action": "save_file", "filepath": blend})),
            ctx("update_settings", json!({"action": "update_settings"})),
            ctx("import_asset", json!({"action": "import_asset", "filepath": asset})),
            ctx("list_blend_contents", json!({"action": "list_blend_contents", "filepath": blend})),
            ctx("append_blend", json!({"action": "append_blend", "filepath": blend})),
            ctx("link_blend", json!({"action": "link_blend", "filepath": blend})),
            ctx(
                "save_asset_blend",
                json!({"action": "save_asset_blend", "collection": "C", "filepath": blend}),
            ),
            ctx("export_asset", json!({"action": "export_asset", "filepath": asset})),
            ctx("purge_orphans", json!({"action": "purge_orphans"})),
        ],
        "object_create" => vec![
            ctx("mesh", json!({"kind": "MESH"})),
            ctx("grid", json!({"kind": "MESH", "primitive": "GRID"})),
            ctx("light", json!({"kind": "LIGHT"})),
            ctx("camera", json!({"kind": "CAMERA"})),
        ],
        "object_read" => vec![ctx("default", json!({}))],
        "object_update" => vec![ctx("default", json!({"name": "Cube"}))],
        "object_delete" => vec![ctx("default", json!({"name": "Cube"}))],
        "collection_crud" => vec![
            ctx("create", json!({"action": "create", "name": "C"})),
            ctx("read", json!({"action": "read"})),
            ctx("update", json!({"action": "update", "name": "C"})),
            ctx("delete", json!({"action": "delete", "name": "C"})),
        ],
        "material_crud" => vec![
            ctx("create", json!({"action": "create", "name": "M"})),
            ctx("read", json!({"action": "read"})),
            ctx("assign", json!({"action": "assign", "name": "M", "object_name": "Cube"})),
        ],
        "modifier_crud" => vec![
            ctx(
                "create",
                json!({"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF"}),
            ),
            ctx("read", json!({"action": "read", "object_name": "Cube"})),
            ctx(
                "update",
                json!({"action": "update", "object_name": "Cube", "modifier_name": "M"}),
            ),
            ctx(
                "apply",
                json!({"action": "apply", "object_name": "Cube", "modifier_name": "M"}),
            ),
        ],
        "armature_pose" => vec![
            ctx("create_humanoid", json!({"action": "create_humanoid"})),
            ctx(
                "equip_outfit",
                json!({"action": "equip_outfit", "armature_name": "Rig", "slot": "top", "outfit_objects": ["Shirt"]}),
            ),
            ctx(
                "project_joints_2d",
                json!({"action": "project_joints_2d", "armature_name": "Rig"}),
            ),
            ctx(
                "keyframe_pose",
                json!({"action": "keyframe_pose", "armature_name": "Rig", "frame": 1}),
            ),
            ctx("set_ik", json!({"action": "set_ik", "armature_name": "Rig"})),
            ctx("set_pose", json!({"action": "set_pose", "armature_name": "Rig"})),
        ],
        "camera_timeline" => vec![
            ctx("aim_camera", json!({"action": "aim_camera", "target": [0, 0, 0]})),
            ctx("frame_shot", json!({"action": "frame_shot", "camera_name": "Cam"})),
            ctx("animate_camera", json!({"action": "animate_camera", "camera_name": "Cam"})),
            ctx("cut_manage", json!({"action": "cut_manage"})),
            ctx(
                "background_image",
                json!({"action": "background_image", "camera_name": "Cam"}),
            ),
            ctx(
                "set_keyframe",
                json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1}),
            ),
            ctx(
                "delete_keyframe",
                json!({"action": "delete_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1}),
            ),
            ctx(
                "list_keyframes",
                json!({"action": "list_keyframes", "object_name": "Cam"}),
            ),
            ctx("set_timeline", json!({"action": "set_timeline"})),
        ],
        "render_capture" => vec![
            ctx("camera", json!({"mode": "camera", "output_dir": out})),
            ctx("quad_view", json!({"mode": "quad_view", "output_dir": out})),
            ctx("storyboard", json!({"mode": "storyboard", "output_dir": out})),
            ctx("mock_video", json!({"mode": "mock_video", "output_dir": out})),
            ctx("sequence", json!({"mode": "sequence", "output_dir": out})),
            ctx("job_status", json!({"mode": "job_status"})),
            ctx("job_cancel", json!({"mode": "job_cancel"})),
            ctx("job_force_release", json!({"mode": "job_force_release"})),
        ],
        "vse_edit" => vec![
            ctx("timeline", json!({"action": "timeline"})),
            ctx("setup", json!({"action": "setup"})),
            ctx(
                "add_media",
                json!({"action": "add_media", "items": [{"filepath": png}]}),
            ),
            ctx("trim", json!({"action": "trim", "strip_name": "A"})),
            ctx(
                "arrange",
                json!({"action": "arrange", "op": "place", "order": ["A"]}),
            ),
            ctx(
                "arrange_remove",
                json!({"action": "arrange", "op": "remove", "strip_names": ["A"]}),
            ),
            ctx(
                "subtitle",
                json!({"action": "subtitle", "items": [{"text": "x"}]}),
            ),
            ctx(
                "audio",
                json!({"action": "audio", "items": [{"filepath": wav}]}),
            ),
            ctx(
                "transition_fade",
                json!({"action": "transition", "kind": "fade", "strip_name": "A", "fade_in_frames": 1}),
            ),
            ctx(
                "transition_cross",
                json!({"action": "transition", "kind": "cross", "from_strip": "A", "to_strip": "B", "overlap_frames": 2}),
            ),
            ctx(
                "color",
                json!({"action": "color", "all_strips": true, "brightness": 1.0}),
            ),
            ctx("render", json!({"action": "render", "output_dir": out})),
            ctx(
                "save",
                json!({"action": "save", "filepath": s(&root.join("vse.blend"))}),
            ),
        ],
        "execute_bpy" => vec![ctx("default", json!({"code": "result = 1"}))],
        other => panic!("unknown tool in tool_definitions: {}", other),
    }
}

fn pick_label(tool: &str, prop: &str) -> &'static str {
    match (tool, prop) {
        ("scene_manage", "action") => "update_settings",
        ("scene_manage", "use_scripts") => "open_file",
        ("scene_manage", "use_empty") => "new_scene",
        ("scene_manage", "filepath") => "open_file",
        ("scene_manage", "format") => "import_asset",
        ("scene_manage", "collections" | "objects") => "append_blend",
        (
            "scene_manage",
            "collection"
            | "pivot"
            | "instance_offset"
            | "mark_asset"
            | "asset_description"
            | "asset_author"
            | "asset_tags"
            | "asset_catalog_id"
            | "overwrite"
            | "compress",
        ) => "save_asset_blend",
        ("scene_manage", "preserve_timeline" | "unit_scale" | "target_height") => "import_asset",
        ("scene_manage", "use_save_compress") => "save_file",
        (
            "scene_manage",
            "render_engine"
            | "samples"
            | "use_denoising"
            | "render_aa"
            | "resolution_x"
            | "resolution_y"
            | "resolution_percentage"
            | "video_preset"
            | "world_hdri_path"
            | "hdri_strength"
            | "hdri_rotation_z_deg"
            | "world_sky"
            | "sky_type"
            | "sun_elevation_deg"
            | "sun_rotation_deg"
            | "world_color"
            | "world_strength"
            | "view_transform"
            | "look"
            | "exposure",
        ) => "update_settings",
        ("object_create", "subdivisions") => "grid",
        ("object_create", "light_type" | "energy") => "light",
        ("object_create", "lens") => "camera",
        ("collection_crud", "parent" | "hide_viewport" | "hide_render" | "delete_objects") => "update",
        ("material_crud", "object_name" | "slot_index") => "assign",
        ("modifier_crud", "modifier_name") => "update",
        ("modifier_crud", "make_single_user") => "apply",
        (
            "armature_pose",
            "outfit_objects"
            | "outfit_collection"
            | "filepath"
            | "slot"
            | "bind_mode"
            | "body_name"
            | "max_distance"
            | "replace_existing"
            | "link"
            | "bone_name",
        ) => "equip_outfit",
        ("armature_pose", "format" | "output_path" | "return_image") => "project_joints_2d",
        ("armature_pose", "frame" | "bone_names" | "interpolation" | "bones" | "auto_key") => {
            "keyframe_pose"
        }
        (
            "armature_pose",
            "target" | "follow_chain" | "chain_length" | "keep_constraint" | "use_tail",
        ) => "set_ik",
        ("camera_timeline", "action") => "aim_camera",
        (
            "camera_timeline",
            "camera_name"
            | "target"
            | "target_object"
            | "target_objects"
            | "shot_size"
            | "padding"
            | "use_dof"
            | "focus_object"
            | "focus_distance"
            | "aperture_fstop",
        ) => "frame_shot",
        (
            "camera_timeline",
            "motion" | "amount" | "angle_deg" | "easing" | "handheld_strength" | "start_frame"
            | "end_frame",
        ) => "animate_camera",
        ("camera_timeline", "op" | "cut_name" | "note") => "cut_manage",
        (
            "camera_timeline",
            "background_image" | "filepath" | "alpha" | "display_depth" | "frame_method",
        ) => "background_image",
        (
            "camera_timeline",
            "object_name" | "data_path" | "frame" | "interpolation" | "value",
        ) => "set_keyframe",
        ("camera_timeline", "frame_start" | "frame_end" | "frame_current" | "fps" | "new_name") => {
            "set_timeline"
        }
        (
            "render_capture",
            "columns" | "cuts" | "note" | "stamp_font_size",
        ) => "storyboard",
        ("render_capture", "frame_start" | "frame_end" | "frame_step" | "chunk_frames") => {
            "sequence"
        }
        ("render_capture", "ttl_seconds" | "force" | "job_id") => "job_force_release",
        ("vse_edit", "action") => "setup",
        ("vse_edit", "scene_name" | "allow_foreign_scene") => "timeline",
        (
            "vse_edit",
            "fps" | "fps_base" | "resolution_x" | "resolution_y" | "resolution_percentage"
            | "frame_start" | "frame_end" | "frame_current" | "reset" | "adopt_existing",
        ) => "setup",
        ("vse_edit", "items") => "subtitle",
        ("vse_edit", "op" | "order" | "gap_frames") => "arrange",
        ("vse_edit", "strip_names") => "arrange_remove",
        ("vse_edit", "frame_count") => "add_media",
        ("vse_edit", "strip_name") => "trim",
        (
            "vse_edit",
            "channel" | "timeline_start" | "source_start_frame" | "source_end_frame"
            | "duration_frames" | "fit" | "scale_x" | "scale_y" | "offset_x" | "offset_y"
            | "rotation_deg" | "mute",
        ) => "trim",
        ("vse_edit", "overlap_frames" | "from_strip" | "to_strip") => "transition_cross",
        ("vse_edit", "fade_in_frames" | "fade_out_frames" | "audio" | "video") => "transition_fade",
        (
            "vse_edit",
            "all_strips" | "brightness" | "saturation" | "tint" | "tint_strength",
        ) => "color",
        ("vse_edit", "volume" | "pan" | "trim_start_seconds" | "trim_end_seconds") => "audio",
        ("vse_edit", "encode" | "encoder" | "cq" | "preset" | "output_dir") => "render",
        ("vse_edit", "filepath" | "make_relative") => "save",
        ("vse_edit", "kind") => "transition_fade",
        (
            "vse_edit",
            "text" | "font" | "font_size" | "color" | "location_x" | "location_y" | "anchor_x"
            | "anchor_y" | "wrap_width" | "shadow" | "outline" | "box" | "box_color"
            | "box_margin" | "line_spacing",
        ) => "subtitle",
        _ => "",
    }
}

fn wrong_type_values(ty: &str) -> Vec<Value> {
    match ty {
        "boolean" => vec![json!("false"), json!(1), json!([])],
        "integer" => vec![json!("1"), json!(1.5), json!(true)],
        "number" => vec![json!("1.0"), json!(true), json!([])],
        "string" => vec![json!(123), json!(true), json!([])],
        "array" => vec![json!(5), json!("not_an_array"), json!({})],
        "object" => vec![json!("not_an_object"), json!([]), json!(123)],
        _ => Vec::new(),
    }
}

fn boundary_values(tool: &str, prop: &str) -> Vec<Value> {
    match (tool, prop) {
        ("blender_session", "port") => vec![json!(0), json!(65536)],
        ("scene_manage", "samples") => vec![json!(0)],
        ("scene_manage", "resolution_x" | "resolution_y") => {
            vec![json!(0), json!(3), json!(65537)]
        }
        ("scene_manage", "unit_scale" | "target_height") => vec![json!(0.0), json!(-1.0)],
        ("scene_manage", "resolution_percentage") => vec![json!(0), json!(1001)],
        ("scene_manage", "sun_elevation_deg") => vec![json!(-91.0), json!(91.0)],
        ("scene_manage", "sun_rotation_deg") => vec![json!(-361.0), json!(361.0)],
        ("scene_manage", "world_strength" | "hdri_strength") => vec![json!(-1.0), json!(101.0)],
        ("scene_manage", "exposure") => vec![json!(-11.0), json!(11.0)],
        ("scene_manage", "world_color") => vec![json!([0.0, 0.0]), json!([0.0, 0.0, 0.0, 0.0]), json!([2.0, 0.0, 0.0])],
        ("scene_manage", "instance_offset") => vec![json!([1.0, 2.0])],
        ("scene_manage", "asset_tags") => vec![json!([1])],
        ("scene_manage", "asset_catalog_id") => vec![json!("not-a-uuid")],
        ("scene_manage", "asset_description") => vec![json!("d".repeat(4097))],
        ("scene_manage", "asset_author") => vec![json!("a".repeat(256))],
        ("object_create", "subdivisions") => vec![json!([1, 10]), json!([1001, 10]), json!([10])],
        ("object_create", "location" | "rotation_deg" | "scale") => vec![json!([1.0, 2.0])],
        ("object_update", "count") => vec![json!(0), json!(257)],
        ("object_update", "placements") => vec![json!([])],
        ("object_update", "parent_bone") => vec![json!("not-an-object")],
        ("material_crud", "slot_index") => vec![json!(-1), json!(1025)],
        ("material_crud", "base_color" | "emission_color") => {
            vec![json!([1.0, 2.0]), json!([1.0, 2.0, 3.0, 4.0, 5.0])]
        }
        ("material_crud", "uv_scale") => vec![json!([1.0]), json!([0.0, 1.0]), json!([-1.0, 1.0])],
        ("material_crud", "sheen" | "sheen_roughness" | "bump_strength") => {
            vec![json!(-0.1), json!(1.1)]
        }
        ("material_crud", "bump_distance") => vec![json!(-0.1), json!(10.1)],
        ("material_crud", "metallic" | "roughness" | "alpha" | "transmission") => {
            vec![json!(-0.1), json!(1.1)]
        }
        ("material_crud", "emission_strength") => vec![json!(-0.1)],
        ("armature_pose", "bone_margin") => vec![json!(-0.1)],
        ("armature_pose", "max_distance") => vec![json!(0.0), json!(11.0)],
        ("armature_pose", "outfit_objects") => vec![json!([])],
        ("camera_timeline", "fps") => vec![json!(0), json!(241)],
        ("camera_timeline", "background_image") => vec![json!("not-an-object")],
        ("render_capture", "columns") => vec![json!(0), json!(257)],
        ("render_capture", "ttl_seconds") => vec![json!(-1.0)],
        ("render_capture", "samples") => vec![json!(0)],
        ("render_capture", "depth_range") => {
            vec![json!([0.0, 10.0]), json!([10.0, 1.0]), json!([1.0])]
        }
        ("render_capture", "passes") => vec![json!(["bogus"]), json!("beauty"), json!(5)],
        ("vse_edit", "fps") => vec![json!(0), json!(241)],
        ("vse_edit", "fps_base") => vec![json!(0.0), json!(101.0)],
        ("vse_edit", "resolution_x" | "resolution_y") => vec![json!(8), json!(7681)],
        ("vse_edit", "resolution_percentage") => vec![json!(0), json!(1001)],
        ("vse_edit", "frame_start" | "frame_end" | "timeline_start") => vec![json!(0)],
        ("vse_edit", "channel") => vec![json!(0), json!(129)],
        ("vse_edit", "location_x" | "location_y") => vec![json!(0.01), json!(0.99)],
        ("vse_edit", "font_size") => vec![json!(7), json!(401)],
        ("vse_edit", "cq") => vec![json!(-1), json!(52)],
        ("vse_edit", "volume") => vec![json!(-0.1), json!(2.1)],
        ("vse_edit", "pan") => vec![json!(-1.1), json!(1.1)],
        ("vse_edit", "brightness" | "saturation") => vec![json!(-0.1), json!(4.1)],
        ("vse_edit", "tint") => vec![json!([1.0, 1.0]), json!([2.0, 0.0, 0.0])],
        ("vse_edit", "box_color") => vec![json!([1.0, 1.0, 1.0]), json!([1.0, 1.0, 1.0, 2.0])],
        ("vse_edit", "scale_x" | "scale_y") => vec![json!(0.0), json!(101.0)],
        ("vse_edit", "rotation_deg") => vec![json!(-3601.0), json!(3601.0)],
        ("vse_edit", "gap_frames") => vec![json!(-1)],
        ("vse_edit", "overlap_frames") => vec![json!(0)],
        ("vse_edit", "fade_in_frames" | "fade_out_frames") => vec![json!(-1)],
        ("vse_edit", "duration_frames") => vec![json!(0)],
        ("vse_edit", "source_start_frame") => vec![json!(-1)],
        ("vse_edit", "source_end_frame") => vec![json!(0)],
        ("vse_edit", "items") => vec![json!([])],
        ("vse_edit", "strip_names") => vec![json!([])],
        ("vse_edit", "order") => vec![json!([])],
        ("execute_bpy" | "render_capture" | "vse_edit", "timeout_ms") => vec![json!(0), json!(-1)],
        _ => Vec::new(),
    }
}

#[test]
fn test_schema_negative_fuzz_all_tools_and_properties() {
    let root = temp_root();
    let mut cfg = Config::from_lookup(|_| None);
    cfg.allowed_roots = vec![root.clone(), cfg.default_render_dir.clone()];
    cfg.allow_exec_bpy = true;

    let defs = tool_definitions();
    assert_eq!(defs.len(), 15, "expected 15 tool definitions");

    let mut failures: Vec<String> = Vec::new();
    let mut checked = 0usize;
    let mut skipped_untyped = 0usize;

    for def in &defs {
        let tool = def["name"].as_str().expect("tool name");
        let props = def["inputSchema"]["properties"]
            .as_object()
            .unwrap_or_else(|| panic!("{} has no properties object", tool));
        let contexts = build_contexts(tool, &root);
        assert!(!contexts.is_empty(), "{} has no base contexts", tool);
        for c in &contexts {
            if let Err(e) = validate_tool_call(tool, &c.args, &cfg) {
                panic!(
                    "base context {}/{} is not valid: code={:?} msg={} args={}",
                    tool, c.label, e.code, e.message, c.args
                );
            }
        }
        assert_eq!(
            def["inputSchema"]["additionalProperties"], false,
            "{} must advertise additionalProperties: false",
            tool
        );
        // Inject an unknown/misspelled parameter on the base context and confirm rejection.
        let mut unknown_args = contexts[0].args.clone();
        unknown_args
            .as_object_mut()
            .unwrap()
            .insert("__unknown_param_fuzz__".to_string(), json!(true));
        match validate_tool_call(tool, &unknown_args, &cfg) {
            Err(e) if e.code == blender_mcp::config::ErrorCode::InvalidParams => {}
            other => failures.push(format!(
                "{}/{} __unknown_param_fuzz__ -> {:?}",
                tool, contexts[0].label, other
            )),
        }
        checked += 1;

        for (prop, prop_schema) in props {
            let ty = prop_schema.get("type").and_then(Value::as_str);
            let mut values = match ty {
                Some(t) => wrong_type_values(t),
                None => {
                    skipped_untyped += 1;
                    Vec::new()
                }
            };
            if let Some(enums) = prop_schema.get("enum").and_then(Value::as_array) {
                let _ = enums;
                values.push(json!("__BOGUS_ENUM_VALUE__"));
            }
            values.extend(boundary_values(tool, prop));
            if values.is_empty() {
                continue;
            }
            let label = pick_label(tool, prop);
            let base = if label.is_empty() {
                &contexts[0]
            } else {
                contexts
                    .iter()
                    .find(|c| c.label == label)
                    .unwrap_or_else(|| {
                        panic!(
                            "no base context '{}' for {}.{} (have {:?})",
                            label,
                            tool,
                            prop,
                            contexts.iter().map(|c| c.label).collect::<Vec<_>>()
                        )
                    })
            };
            for injected in values {
                checked += 1;
                let mut args = base.args.clone();
                args[prop.as_str()] = injected.clone();
                match validate_tool_call(tool, &args, &cfg) {
                    Ok(_) => failures.push(format!(
                        "{}.{} [{}] injected {} -> ACCEPTED (expected INVALID_PARAMS)",
                        tool, prop, base.label, injected
                    )),
                    Err(e) => {
                        if e.code != blender_mcp::config::ErrorCode::InvalidParams {
                            failures.push(format!(
                                "{}.{} [{}] injected {} -> {:?}: {} (expected INVALID_PARAMS)",
                                tool, prop, base.label, injected, e.code, e.message
                            ));
                        }
                    }
                }
            }
        }
    }

    assert!(checked > 0, "no schema properties were fuzzed");
    println!(
        "schema_negative_fuzz: {} tools, {} injections, {} untyped properties skipped, {} gaps",
        defs.len(),
        checked,
        skipped_untyped,
        failures.len()
    );
    if !failures.is_empty() {
        println!("schema_negative_fuzz validation gaps ({}):", failures.len());
        for f in &failures {
            println!("  {}", f);
        }
        panic!(
            "schema_negative_fuzz found {} validation gap(s); see stdout above for exact (tool, context, property, value) tuples",
            failures.len()
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn test_spec_disabled_properties_return_unsupported() {
    let root = temp_root();
    let mut cfg = Config::from_lookup(|_| None);
    cfg.allowed_roots = vec![root.clone(), cfg.default_render_dir.clone()];
    cfg.allow_exec_bpy = false;

    let mat = validate_tool_call(
        "material_crud",
        &json!({"action": "create", "name": "M", "procedural_preset": "wood"}),
        &cfg,
    )
    .unwrap_err();
    assert_eq!(mat.code, blender_mcp::config::ErrorCode::Unsupported);

    let modifier = validate_tool_call(
        "modifier_crud",
        &json!({"action": "create", "object_name": "Cube", "modifier_type": "ARRAY", "move_direction": "X"}),
        &cfg,
    )
    .unwrap_err();
    assert_eq!(modifier.code, blender_mcp::config::ErrorCode::Unsupported);

    let bpy_err = validate_tool_call("execute_bpy", &json!({"code": "result = 1"}), &cfg)
        .unwrap_err();
    assert_eq!(bpy_err.code, blender_mcp::config::ErrorCode::Unsupported);
    let _ = std::fs::remove_dir_all(&root);
}
