use crate::config::{
    is_loopback_host, is_windows_reserved_device_name, validate_blend_path, validate_path, Config,
    ErrorCode, McpError, PathAccess,
};
use serde_json::{json, Value};
use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::{SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, PartialEq)]
pub enum PostProcessHint {
    None,
    QuadView {
        output_path: PathBuf,
        return_image: bool,
    },
    CameraOrSequence {
        return_image: bool,
    },
    OpenPoseProject {
        output_path: Option<PathBuf>,
        return_image: bool,
        format: String,
    },
    Storyboard {
        output_path: PathBuf,
        columns: u32,
        return_image: bool,
    },
}

#[derive(Debug, Clone)]
pub struct ValidatedCall {
    pub bridge_command: String,
    pub params: Value,
    pub timeout_ms: u64,
    pub post_process: PostProcessHint,
}

fn flat_tool(name: &str, description: &str, properties: Value, required: &[&str]) -> Value {
    json!({
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": false
        }
    })
}

pub fn tool_definitions() -> Vec<Value> {
    vec![
        flat_tool(
            "blender_session",
            "Manage Blender connection lifecycle: status, connect, launch_gui, launch_headless, install_addon, shutdown.",
            json!({
                "action": { "type": "string", "enum": ["status", "connect", "launch_gui", "launch_headless", "install_addon", "shutdown"] },
                "host": { "type": "string" },
                "port": { "type": "integer" },
                "token": { "type": "string" },
                "factory_startup": { "type": "boolean" }
            }),
            &["action"],
        ),
        flat_tool(
            "scene_read",
            "Inspect active scene metadata, render engine settings, world, collections, objects, materials, and mcp_cuts.",
            json!({
                "include_objects": { "type": "boolean" },
                "include_materials": { "type": "boolean" },
                "include_collections": { "type": "boolean" }
            }),
            &[],
        ),
        flat_tool(
            "scene_manage",
            "Manage scenes and blend/asset I/O: new_scene, open_file (use_scripts=false default), save_file, update_settings, import_asset, list_blend_contents, append_blend, link_blend (no ARMATURE collections), save_asset_blend (write a collection as a marked, reusable asset .blend), export_asset, purge_orphans. All .blend paths must end in .blend and stay inside BLENDER_MCP_ROOTS. import_asset/export_asset `format` is optional (glb|gltf|fbx|obj, case-insensitive) and must match the file extension (.glb<->glb, .gltf<->gltf, .fbx<->fbx, .obj<->obj); .gltf exports write GLTF_SEPARATE (.gltf + .bin), .glb exports write GLB; a mismatch or unsupported format is INVALID_PARAMS. update_settings configures the world with world_hdri_path (HDRI), world_sky + sky_type + sun_elevation_deg + sun_rotation_deg (procedural sky), or world_color + world_strength (flat background); world_strength also scales HDRI/sky. view_transform, look, and exposure set color management.",
            json!({
                "action": { "type": "string", "enum": ["new_scene", "open_file", "save_file", "update_settings", "import_asset", "list_blend_contents", "append_blend", "link_blend", "save_asset_blend", "export_asset", "purge_orphans"] },
                "filepath": { "type": "string" },
                "use_scripts": { "type": "boolean" },
                "use_empty": { "type": "boolean" },
                "format": { "type": "string" },
                "collections": { "type": "array", "items": { "type": "string" } },
                "objects": { "type": "array", "items": { "type": "string" } },
                "unit_scale": { "type": "number" },
                "target_height": { "type": "number" },
                "preserve_timeline": { "type": "boolean" },
                "render_engine": { "type": "string" },
                "samples": { "type": "integer" },
                "use_denoising": { "type": "boolean" },
                "render_aa": { "type": "string" },
                "resolution_x": { "type": "integer" },
                "resolution_y": { "type": "integer" },
                "resolution_percentage": { "type": "integer" },
                "video_preset": { "type": "string" },
                "world_hdri_path": { "type": "string" },
                "hdri_strength": { "type": "number" },
                "hdri_rotation_z_deg": { "type": "number" },
                "world_sky": { "type": "boolean" },
                "sky_type": { "type": "string", "enum": ["SINGLE_SCATTERING", "MULTIPLE_SCATTERING", "PREETHAM", "HOSEK_WILKIE"] },
                "sun_elevation_deg": { "type": "number" },
                "sun_rotation_deg": { "type": "number" },
                "world_color": { "type": "array", "items": { "type": "number" } },
                "world_strength": { "type": "number" },
                "view_transform": { "type": "string" },
                "look": { "type": "string" },
                "exposure": { "type": "number" },
                "use_save_compress": { "type": "boolean" },
                "collection": { "type": "string" },
                "overwrite": { "type": "boolean" },
                "pivot": { "type": "string", "enum": ["bottom_center", "center", "origin", "keep"] },
                "instance_offset": { "type": "array", "items": { "type": "number" } },
                "mark_asset": { "type": "boolean" },
                "asset_description": { "type": "string" },
                "asset_author": { "type": "string" },
                "asset_tags": { "type": "array", "items": { "type": "string" } },
                "asset_catalog_id": { "type": "string" },
                "compress": { "type": "boolean" }
            }),
            &["action"],
        ),
        flat_tool(
            "object_create",
            "Create MESH primitives (CUBE, UV_SPHERE, ICO_SPHERE, CYLINDER, CONE, TORUS, PLANE, MONKEY, GRID), LIGHT, CAMERA, EMPTY, or ARMATURE objects with optional snap_to and look_at. GRID accepts subdivisions [x, y] in 2..1000 for dense cloth-like meshes.",
            json!({
                "kind": { "type": "string", "enum": ["MESH", "LIGHT", "CAMERA", "EMPTY", "ARMATURE"] },
                "primitive": { "type": "string", "enum": ["CUBE", "UV_SPHERE", "ICO_SPHERE", "CYLINDER", "CONE", "TORUS", "PLANE", "MONKEY", "GRID"] },
                "name": { "type": "string" },
                "collection": { "type": "string" },
                "location": { "type": "array", "items": { "type": "number" } },
                "rotation_deg": { "type": "array", "items": { "type": "number" } },
                "scale": { "type": "array", "items": { "type": "number" } },
                "size": { "type": "number" },
                "subdivisions": { "type": "array", "items": { "type": "integer" } },
                "shade_smooth": { "type": "boolean" },
                "visible_camera": { "type": "boolean" },
                "snap_to": { "type": "object" },
                "look_at": { "type": "array", "items": { "type": "number" } },
                "light_type": { "type": "string" },
                "energy": { "type": "number" },
                "lens": { "type": "number" }
            }),
            &["kind"],
        ),
        flat_tool(
            "object_read",
            "List objects or inspect detailed transforms, rotation_mode, depsgraph world_bounds, modifiers, materials, and hierarchy. `include_bounds` defaults to true for a single-object read (`name` given; false omits world_bounds) and to false for list reads. A named `collection` that does not exist is NOT_FOUND.",
            json!({
                "name": { "type": "string" },
                "kind": { "type": "string" },
                "collection": { "type": "string" },
                "include_bounds": { "type": "boolean" }
            }),
            &[],
        ),
        flat_tool(
            "object_update",
            "Update object transforms, shared rotation, look_at, snap_to, duplicate (COPY/LINKED), placements (absolute world-transform copies), replace_with_collection (swap a placeholder for a collection instance, optionally from collection_library .blend), parent_bone (world-preserving bone attach), auto_key (key already-animated channels), apply_transform, light, or camera properties. background_image moved to camera_timeline.",
            json!({
                "name": { "type": "string" },
                "location": { "type": "array", "items": { "type": "number" } },
                "rotation_deg": { "type": "array", "items": { "type": "number" } },
                "rotation_mode": { "type": "string" },
                "scale": { "type": "array", "items": { "type": "number" } },
                "look_at": { "type": "array", "items": { "type": "number" } },
                "snap_to": { "type": "object" },
                "duplicate_mode": { "type": "string", "enum": ["NONE", "COPY", "LINKED"] },
                "count": { "type": "integer" },
                "offset_step": { "type": "array", "items": { "type": "number" } },
                "apply_transform": { "type": "boolean" },
                "make_single_user": { "type": "boolean" },
                "shade_smooth": { "type": "boolean" },
                "visible_camera": { "type": "boolean" },
                "collection": { "type": "string" },
                "energy": { "type": "number" },
                "color": { "type": "array", "items": { "type": "number" } },
                "lens": { "type": "number" },
                "parent_bone": { "type": "object" },
                "placements": { "type": "array", "items": { "type": "object" } },
                "replace_with_collection": { "type": "string" },
                "collection_library": { "type": "string" },
                "keep_name": { "type": "boolean" },
                "auto_key": { "type": "boolean" }
            }),
            &["name"],
        ),
        flat_tool(
            "object_delete",
            "Delete one or more objects by name, optionally removing child hierarchy and purging orphaned datablocks.",
            json!({
                "name": { "type": "string" },
                "names": { "type": "array", "items": { "type": "string" } },
                "delete_hierarchy": { "type": "boolean" },
                "purge_orphans": { "type": "boolean" }
            }),
            &[],
        ),
        flat_tool(
            "collection_crud",
            "Create, read, update, or delete Blender scene collections.",
            json!({
                "action": { "type": "string", "enum": ["create", "read", "update", "delete"] },
                "name": { "type": "string" },
                "new_name": { "type": "string" },
                "parent": { "type": "string" },
                "hide_viewport": { "type": "boolean" },
                "hide_render": { "type": "boolean" },
                "delete_objects": { "type": "boolean" }
            }),
            &["action"],
        ),
        flat_tool(
            "material_crud",
            "Create, read, update, delete, or assign PBR materials and image textures with automatic degenerate-UV BOX/Bump fallback. Use uv_scale [u, v] to tile textures on scaled cube primitives. sheen/sheen_roughness add fabric sheen; bump_texture with bump_strength/bump_distance drives a Bump node from a grayscale height image.",
            json!({
                "action": { "type": "string", "enum": ["create", "read", "update", "delete", "assign"] },
                "name": { "type": "string" },
                "object_name": { "type": "string" },
                "slot_index": { "type": "integer" },
                "base_color": { "type": "array", "items": { "type": "number" } },
                "metallic": { "type": "number" },
                "roughness": { "type": "number" },
                "emission_color": { "type": "array", "items": { "type": "number" } },
                "emission_strength": { "type": "number" },
                "alpha": { "type": "number" },
                "transmission": { "type": "number" },
                "sheen": { "type": "number" },
                "sheen_roughness": { "type": "number" },
                "projection": { "type": "string", "enum": ["UV", "BOX"] },
                "base_color_texture": { "type": "string" },
                "roughness_texture": { "type": "string" },
                "normal_texture": { "type": "string" },
                "metallic_texture": { "type": "string" },
                "bump_texture": { "type": "string" },
                "bump_strength": { "type": "number" },
                "bump_distance": { "type": "number" },
                "uv_scale": { "type": "array", "items": { "type": "number" } }
            }),
            &["action"],
        ),
        flat_tool(
            "modifier_crud",
            "Create, read, update, apply (temp_override; make_single_user=true default copies shared mesh data before applying), or delete object modifiers.",
            json!({
                "action": { "type": "string", "enum": ["create", "read", "update", "apply", "delete"] },
                "object_name": { "type": "string" },
                "modifier_name": { "type": "string" },
                "modifier_type": { "type": "string" },
                "settings": { "type": "object" },
                "make_single_user": { "type": "boolean" }
            }),
            &["action", "object_name"],
        ),
        flat_tool(
            "armature_pose",
            "Create humanoid base rigs, pose joints via QUATERNION-safe helpers, aim bones, bake IK in POSE space, mirror poses, equip_outfit (bind outfit meshes to a rig by weights/heat/bone, in REST pose), and project 2D OpenPose joints.",
            json!({
                "action": { "type": "string", "enum": ["create_humanoid", "read_skeleton", "set_pose", "keyframe_pose", "aim_bone", "set_ik", "equip_outfit", "reset_pose", "mirror_pose", "project_joints_2d"] },
                "name": { "type": "string" },
                "armature_name": { "type": "string" },
                "armature_names": { "type": "array", "items": { "type": "string" } },
                "location": { "type": "array", "items": { "type": "number" } },
                "rotation_deg": { "type": "array", "items": { "type": "number" } },
                "proportion_preset": { "type": "string", "enum": ["realistic", "stylized", "child"] },
                "pose_preset": { "type": "string", "enum": ["standing", "a_pose", "t_pose", "sitting", "walking_contact"] },
                "color": { "type": "array", "items": { "type": "number" } },
                "bones": { "type": "object" },
                "bone_names": { "type": "array", "items": { "type": "string" } },
                "interpolation": { "type": "string", "enum": ["CONSTANT", "LINEAR", "BEZIER"] },
                "bone_name": { "type": "string" },
                "target": { "type": "array", "items": { "type": "number" } },
                "follow_chain": { "type": "object" },
                "chain_length": { "type": "integer" },
                "keep_constraint": { "type": "boolean" },
                "use_tail": { "type": "boolean" },
                "side": { "type": "string", "enum": ["L_TO_R", "R_TO_L"] },
                "camera_name": { "type": "string" },
                "frame": { "type": "integer" },
                "format": { "type": "string", "enum": ["RAW", "COCO18", "BODY25"] },
                "output_path": { "type": "string" },
                "bone_margin": { "type": "number" },
                "return_image": { "type": "boolean" },
                "slot": { "type": "string" },
                "outfit_objects": { "type": "array", "items": { "type": "string" } },
                "outfit_collection": { "type": "string" },
                "filepath": { "type": "string" },
                "bind_mode": { "type": "string", "enum": ["auto", "weights", "heat", "bone"] },
                "body_name": { "type": "string" },
                "max_distance": { "type": "number" },
                "replace_existing": { "type": "boolean" },
                "link": { "type": "boolean" },
                "auto_key": { "type": "boolean" }
            }),
            &["action"],
        ),
        flat_tool(
            "camera_timeline",
            "Aim cameras, frame PERSP/ORTHO shots (with optional background_image), animate drama camera motion (dolly/truck/pan/orbit/crane/handheld), manage cuts, and control Layered Action keyframes and timeline ranges.",
            json!({
                "action": { "type": "string", "enum": ["aim_camera", "frame_shot", "animate_camera", "cut_manage", "background_image", "set_keyframe", "delete_keyframe", "list_keyframes", "set_timeline"] },
                "camera_name": { "type": "string" },
                "target": { "type": "array", "items": { "type": "number" } },
                "target_object": { "type": "string" },
                "target_objects": { "type": "array", "items": { "type": "string" } },
                "shot_size": { "type": "string", "enum": ["full", "medium", "close_up"] },
                "padding": { "type": "number" },
                "use_dof": { "type": "boolean" },
                "focus_object": { "type": "string" },
                "focus_distance": { "type": "number" },
                "aperture_fstop": { "type": "number" },
                "motion": { "type": "string", "enum": ["dolly", "truck", "pan", "orbit", "crane"] },
                "amount": { "type": "number" },
                "angle_deg": { "type": "number" },
                "easing": { "type": "string", "enum": ["LINEAR", "EASE_IN_OUT"] },
                "handheld_strength": { "type": "number" },
                "op": { "type": "string", "enum": ["create", "read", "update", "delete"] },
                "cut_name": { "type": "string" },
                "note": { "type": "string" },
                "background_image": { "type": "object" },
                "filepath": { "type": "string" },
                "alpha": { "type": "number" },
                "display_depth": { "type": "string", "enum": ["BACK", "FRONT"] },
                "frame_method": { "type": "string", "enum": ["STRETCH", "FIT", "CROP"] },
                "object_name": { "type": "string" },
                "data_path": { "type": "string" },
                "frame": { "type": "integer" },
                "interpolation": { "type": "string", "enum": ["CONSTANT", "LINEAR", "BEZIER"] },
                "start_frame": { "type": "integer" },
                "end_frame": { "type": "integer" },
                "frame_start": { "type": "integer" },
                "frame_end": { "type": "integer" },
                "frame_current": { "type": "integer" },
                "fps": { "type": "integer" },
                "new_name": { "type": "string" },
                "value": {}
            }),
            &["action"],
        ),
        flat_tool(
            "render_capture",
            "Render camera previews, 2x2 Workbench quad_view, native-stamped storyboard sheets, VSE H.264 mock_video MP4, ComfyUI passes (beauty, 16-bit depth, lineart, Raw normal, clay, silhouette_mask, openpose), and shot_manifest.json. lineart_style is fast_workbench|freestyle (exact match), openpose_format is RAW|COCO18|BODY25, storyboard columns is an integer 1..=256. MCP cancellation (notifications/cancelled) reaches a background job only while the request that created it (sequence/mock_video) has not yet responded; once it has responded, or for a request that already completed, the cancel is ignored and the job must be stopped explicitly with mode=job_cancel and job_id. A cancelled request still waiting in the queue is dropped without touching any job. Completed openpose_frames PNGs are rasterized once per job per server process (job_status reports openpose_rasterized written|cached; a server restart may write them once more). project_joints_2d without output_path and return_image=true writes a per-call unique openpose_preview_*.png.",
            json!({
                "mode": { "type": "string", "enum": ["camera", "quad_view", "storyboard", "mock_video", "sequence", "job_status", "job_cancel", "job_force_release"] },
                "camera_name": { "type": "string" },
                "cut_name": { "type": "string" },
                "output_dir": { "type": "string" },
                "passes": { "type": "array", "items": { "type": "string" } },
                "lineart_style": { "type": "string", "enum": ["fast_workbench", "freestyle"] },
                "mask_groups": { "type": "object" },
                "auto_in_frame_characters": { "type": "boolean" },
                "mask_mode": { "type": "string", "enum": ["auto", "object", "asset"] },
                "columns": { "type": "integer" },
                "cuts": { "type": "array", "items": { "type": "object" } },
                "frame": { "type": "integer" },
                "frame_start": { "type": "integer" },
                "frame_end": { "type": "integer" },
                "frame_step": { "type": "integer" },
                "chunk_frames": { "type": "integer" },
                "engine": { "type": "string", "enum": ["BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"] },
                "stamp_font_size": { "type": "integer", "minimum": 4, "maximum": 256 },
                "note": { "type": "string" },
                "ttl_seconds": { "type": "number" },
                "force": { "type": "boolean" },
                "job_id": { "type": "string", "description": "Target job for job_cancel/job_status; with job_cancel the cancel only applies when it matches the active job." },
                "depth_range": { "type": "array", "items": { "type": "number" } },
                "openpose_format": { "type": "string", "enum": ["RAW", "COCO18", "BODY25"] },
                "return_image": { "type": "boolean" },
                "samples": { "type": "integer" },
                "target": { "type": "array", "items": { "type": "number" } },
                "timeout_ms": { "type": "integer" }
            }),
            &["mode"],
        ),
        flat_tool(
            "vse_edit",
            "Edit a dedicated Blender Video Sequencer timeline: inspect strips, create/reset a protected edit scene, import movies or image sequences with source trims, concatenate/reorder/trim clips, add text subtitles with platform system font tokens (default resolves to a system CJK or sans font, then Blender's built-in font), add BGM/SFX with volume and fades, cross-dissolve or fade, apply basic colour correction, render the sequencer to PNG frames plus a mixed WAV, encode MP4 with auto platform hardware probing (h264_nvenc, h264_videotoolbox, h264_vaapi, h264_amf, h264_qsv, then libx264) or an explicit encoder, and save a relative-path .blend. Every mutating action refuses scenes that setup did not mark as a VSE edit scene unless allow_foreign_scene is true, and rolls back created/modified strips and keyframes on error. add_media/timeline_start append after the current timeline end when omitted; overlap_frames moves a clip earlier for a dissolve. Trim ranges are source frames; invalid ranges, same-channel overlaps, duplicate names and fades longer than the strip are CONFLICT/INVALID_PARAMS. An explicit encoder never falls back to another encoder: an unavailable encoder or a failed preflight returns UNSUPPORTED.",
            json!({
                "action": { "type": "string", "enum": ["timeline", "setup", "add_media", "trim", "arrange", "subtitle", "audio", "transition", "color", "render", "save"] },
                "scene_name": { "type": "string" },
                "allow_foreign_scene": { "type": "boolean" },
                "fps": { "type": "integer" },
                "fps_base": { "type": "number" },
                "resolution_x": { "type": "integer" },
                "resolution_y": { "type": "integer" },
                "resolution_percentage": { "type": "integer" },
                "frame_start": { "type": "integer" },
                "frame_end": { "type": "integer" },
                "frame_current": { "type": "integer" },
                "reset": { "type": "boolean" },
                "adopt_existing": { "type": "boolean" },
                "items": { "type": "array", "items": { "type": "object" } },
                "strip_name": { "type": "string" },
                "strip_names": { "type": "array", "items": { "type": "string" } },
                "all_strips": { "type": "boolean" },
                "op": { "type": "string", "enum": ["place", "remove", "mute", "unmute", "fit"] },
                "order": { "type": "array", "items": { "type": "string" } },
                "gap_frames": { "type": "integer" },
                "channel": { "type": "integer" },
                "timeline_start": { "type": "integer" },
                "overlap_frames": { "type": "integer" },
                "source_start_frame": { "type": "integer" },
                "source_end_frame": { "type": "integer" },
                "trim_start_seconds": { "type": "number" },
                "trim_end_seconds": { "type": "number" },
                "duration_frames": { "type": "integer" },
                "frame_count": { "type": "integer" },
                "kind": { "type": "string", "enum": ["movie", "image_sequence", "cross", "fade"] },
                "fit": { "type": "string", "enum": ["FIT", "STRETCH", "CROP", "NONE"] },
                "scale_x": { "type": "number" },
                "scale_y": { "type": "number" },
                "offset_x": { "type": "number" },
                "offset_y": { "type": "number" },
                "rotation_deg": { "type": "number" },
                "mute": { "type": "boolean" },
                "volume": { "type": "number", "minimum": 0.0, "maximum": 2.0 },
                "pan": { "type": "number", "minimum": -1.0, "maximum": 1.0 },
                "fade_in_frames": { "type": "integer" },
                "fade_out_frames": { "type": "integer" },
                "brightness": { "type": "number" },
                "saturation": { "type": "number" },
                "tint": { "type": "array", "items": { "type": "number" } },
                "tint_strength": { "type": "number" },
                "from_strip": { "type": "string" },
                "to_strip": { "type": "string" },
                "audio": { "type": "boolean" },
                "video": { "type": "boolean" },
                "text": { "type": "string" },
                "font": { "type": "string" },
                "font_size": { "type": "integer", "minimum": 8, "maximum": 400 },
                "color": { "type": "array", "items": { "type": "number", "minimum": 0.0, "maximum": 1.0 }, "minItems": 3, "maxItems": 3 },
                "location_x": { "type": "number", "minimum": 0.02, "maximum": 0.98 },
                "location_y": { "type": "number", "minimum": 0.02, "maximum": 0.98 },
                "anchor_x": { "type": "string", "enum": ["LEFT", "CENTER", "RIGHT"] },
                "anchor_y": { "type": "string", "enum": ["TOP", "CENTER", "BOTTOM"] },
                "wrap_width": { "type": "number" },
                "shadow": { "type": "boolean" },
                "outline": { "type": "boolean" },
                "box": { "type": "boolean" },
                "box_color": { "type": "array", "items": { "type": "number", "minimum": 0.0, "maximum": 1.0 }, "minItems": 4, "maxItems": 4 },
                "box_margin": { "type": "number" },
                "line_spacing": { "type": "number" },
                "output_dir": { "type": "string" },
                "filepath": { "type": "string" },
                "encode": { "type": "boolean" },
                "encoder": { "type": "string", "enum": ["auto", "h264_nvenc", "h264_videotoolbox", "h264_vaapi", "h264_amf", "h264_qsv", "libx264"] },
                "cq": { "type": "integer" },
                "preset": { "type": "string", "enum": ["p1", "p2", "p3", "p4", "p5", "p6", "p7"] },
                "make_relative": { "type": "boolean" },
                "timeout_ms": { "type": "integer" }
            }),
            &["action"],
        ),
        flat_tool(
            "execute_bpy",
            "Execute guarded Python code inside Blender main thread with line-timeout and JSON serialization (disabled when BLENDER_ALLOW_EXEC_BPY=false).",
            json!({
                "code": { "type": "string" },
                "timeout_ms": { "type": "integer" }
            }),
            &["code"],
        ),
    ]
}

static TOOL_SCHEMA_INDEX: OnceLock<HashMap<String, Value>> = OnceLock::new();

fn tool_schema_index() -> &'static HashMap<String, Value> {
    TOOL_SCHEMA_INDEX.get_or_init(|| {
        tool_definitions()
            .into_iter()
            .filter_map(|def| {
                let name = def.get("name")?.as_str()?.to_string();
                let schema = def.get("inputSchema")?.clone();
                Some((name, schema))
            })
            .collect()
    })
}

fn schema_type_ok(value: &Value, ty: &str) -> bool {
    match ty {
        "boolean" => value.is_boolean(),
        "integer" => value.is_i64() || value.is_u64(),
        "number" => value.as_f64().is_some_and(f64::is_finite),
        "string" => value.is_string(),
        "array" => value.is_array(),
        "object" => value.is_object(),
        _ => true,
    }
}

fn schema_type_label(ty: &str) -> String {
    let article = if matches!(ty, "integer" | "array" | "object") {
        "an"
    } else {
        "a"
    };
    format!("{} {}", article, ty)
}

fn validate_schema_bounds(label: &str, value: &Value, schema: &Value) -> Result<(), McpError> {
    if let Some(min) = schema.get("minimum").and_then(Value::as_f64) {
        let n = value.as_f64().unwrap_or(f64::NAN);
        if !n.is_finite() || n < min {
            return Err(invalid(format!(
                "{} {} is below minimum {}",
                label, value, min
            )));
        }
    }
    if let Some(max) = schema.get("maximum").and_then(Value::as_f64) {
        let n = value.as_f64().unwrap_or(f64::NAN);
        if !n.is_finite() || n > max {
            return Err(invalid(format!(
                "{} {} exceeds maximum {}",
                label, value, max
            )));
        }
    }
    Ok(())
}

fn validate_schema_value(key: &str, value: &Value, schema: &Value) -> Result<(), McpError> {
    if let Some(ty) = schema.get("type").and_then(Value::as_str) {
        if !schema_type_ok(value, ty) {
            return Err(invalid(format!(
                "'{}' must be {}",
                key,
                schema_type_label(ty)
            )));
        }
    }
    if let Some(enum_vals) = schema.get("enum").and_then(Value::as_array) {
        let matched = if key == "interpolation" {
            value
                .as_str()
                .map(|s| {
                    let up = s.trim().to_ascii_uppercase();
                    enum_vals
                        .iter()
                        .filter_map(Value::as_str)
                        .any(|e| e.to_ascii_uppercase() == up)
                })
                .unwrap_or(false)
        } else {
            enum_vals.iter().any(|e| e == value)
        };
        if !matched {
            let allowed = enum_vals
                .iter()
                .filter_map(Value::as_str)
                .collect::<Vec<_>>()
                .join(", ");
            return Err(invalid(format!(
                "Invalid {} '{}': expected one of {}",
                key, value, allowed
            )));
        }
    }
    if let Some(arr) = value.as_array() {
        if let Some(min_items) = schema.get("minItems").and_then(Value::as_u64) {
            if (arr.len() as u64) < min_items {
                return Err(invalid(format!(
                    "'{}' must have at least {} items",
                    key, min_items
                )));
            }
        }
        if let Some(max_items) = schema.get("maxItems").and_then(Value::as_u64) {
            if (arr.len() as u64) > max_items {
                return Err(invalid(format!(
                    "'{}' must have at most {} items",
                    key, max_items
                )));
            }
        }
        if let Some(item_schema) = schema.get("items") {
            if let Some(item_ty) = item_schema.get("type").and_then(Value::as_str) {
                for (i, item) in arr.iter().enumerate() {
                    let label = format!("{}[{}]", key, i);
                    if !schema_type_ok(item, item_ty) {
                        return Err(invalid(format!(
                            "'{}' must be {}",
                            label,
                            schema_type_label(item_ty)
                        )));
                    }
                    validate_schema_bounds(&label, item, item_schema)?;
                }
            }
        }
    }
    validate_schema_bounds(key, value, schema)?;
    Ok(())
}

fn validate_against_tool_schema(tool: &str, args: &Value) -> Result<(), McpError> {
    let Some(schema) = tool_schema_index().get(tool) else {
        return Ok(());
    };
    let Some(props) = schema.get("properties").and_then(Value::as_object) else {
        return Ok(());
    };
    if let Some(arg_map) = args.as_object() {
        for key in arg_map.keys() {
            if !props.contains_key(key) {
                return Err(invalid(format!(
                    "Unknown parameter '{}' for tool '{}'",
                    key, tool
                )));
            }
        }
    }
    for (key, prop_schema) in props {
        let Some(value) = args.get(key) else {
            continue;
        };
        validate_schema_value(key, value, prop_schema)?;
    }
    Ok(())
}

fn string_param_value<'a>(params: &'a Value, key: &str) -> Result<Option<&'a str>, McpError> {
    match params.get(key) {
        None => Ok(None),
        Some(v) => v
            .as_str()
            .map(Some)
            .ok_or_else(|| invalid(format!("'{}' must be a string", key))),
    }
}

fn require_str<'a>(args: &'a Value, key: &str) -> Result<&'a str, McpError> {
    args.get(key)
        .and_then(|v| v.as_str())
        .map(|s| s.trim())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| {
            McpError::new(
                ErrorCode::InvalidParams,
                format!("Missing or empty string parameter '{}'", key),
            )
        })
}

fn validate_safe_name(name: &str, field: &str) -> Result<(), McpError> {
    if name.is_empty()
        || name == "."
        || name == ".."
        || name.ends_with('.')
        || is_windows_reserved_device_name(name)
        || !name
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '.' | '-'))
    {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!(
                "Invalid name '{}' in '{}': allowed characters are [A-Za-z0-9_.-] (no '.', '..', trailing '.', or reserved device names)",
                name, field
            ),
        ));
    }
    Ok(())
}

fn validate_opt_name(args: &Value, key: &str) -> Result<(), McpError> {
    if let Some(val) = args.get(key) {
        let s = val.as_str().ok_or_else(|| {
            McpError::new(
                ErrorCode::InvalidParams,
                format!("'{}' must be string", key),
            )
        })?;
        validate_safe_name(s, key)?;
    }
    Ok(())
}

fn validate_path_param_with<F>(
    params: &mut Value,
    key: &str,
    cfg: &Config,
    access: PathAccess,
    validator: F,
) -> Result<Option<PathBuf>, McpError>
where
    F: FnOnce(&Path, &[PathBuf], PathAccess) -> Result<PathBuf, McpError>,
{
    let Some(raw) = string_param_value(params, key)?.map(|s| s.to_string()) else {
        return Ok(None);
    };
    let validated = validator(Path::new(&raw), &cfg.allowed_roots, access)?;
    if let Some(obj) = params.as_object_mut() {
        obj.insert(
            key.to_string(),
            Value::String(validated.to_string_lossy().into_owned()),
        );
    }
    Ok(Some(validated))
}

fn validate_and_rewrite_path(
    params: &mut Value,
    key: &str,
    cfg: &Config,
    access: PathAccess,
) -> Result<Option<PathBuf>, McpError> {
    validate_path_param_with(params, key, cfg, access, validate_path)
}

fn validate_blend_and_rewrite(
    params: &mut Value,
    key: &str,
    cfg: &Config,
    access: PathAccess,
) -> Result<Option<PathBuf>, McpError> {
    validate_path_param_with(params, key, cfg, access, validate_blend_path)
}

fn invalid(msg: impl Into<String>) -> McpError {
    McpError::new(ErrorCode::InvalidParams, msg)
}

fn require_png_extension(path: &Path, field: &str) -> Result<(), McpError> {
    let is_png = path
        .extension()
        .and_then(|ext| ext.to_str())
        .is_some_and(|ext| ext.eq_ignore_ascii_case("png"));
    if !is_png {
        return Err(invalid(format!(
            "{} must end with .png (got '{}')",
            field,
            path.display()
        )));
    }
    Ok(())
}

fn utf8_len_ok(s: &str, max: usize) -> bool {
    s.len() <= max
}

/// Canonical 8-4-4-4-12 hex UUID (hand-written, no regex crate).
fn is_uuid(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 36
        && b.iter().enumerate().all(|(i, c)| match i {
            8 | 13 | 18 | 23 => *c == b'-',
            _ => c.is_ascii_hexdigit(),
        })
}

/// `Ok(None)` when the key is absent; otherwise exactly 3 finite numbers.
fn require_vec3(args: &Value, key: &str) -> Result<Option<[f64; 3]>, McpError> {
    let Some(v) = args.get(key) else {
        return Ok(None);
    };
    let arr = v
        .as_array()
        .filter(|a| a.len() == 3)
        .ok_or_else(|| invalid(format!("'{}' must be an array of exactly 3 numbers", key)))?;
    let mut out = [0.0f64; 3];
    for (i, n) in arr.iter().enumerate() {
        out[i] = n
            .as_f64()
            .filter(|f| f.is_finite())
            .ok_or_else(|| invalid(format!("'{}' entries must be finite numbers", key)))?;
    }
    Ok(Some(out))
}

fn opt_bool(args: &Value, key: &str) -> Result<Option<bool>, McpError> {
    match args.get(key) {
        None => Ok(None),
        Some(v) => v
            .as_bool()
            .map(Some)
            .ok_or_else(|| invalid(format!("'{}' must be a boolean", key))),
    }
}

fn opt_bools(args: &Value, keys: &[&str]) -> Result<(), McpError> {
    for key in keys {
        opt_bool(args, key)?;
    }
    Ok(())
}

fn opt_color_3_or_4(
    args: &Value,
    key: &str,
    field: &str,
) -> Result<Option<Vec<f64>>, McpError> {
    let Some(v) = args.get(key) else {
        return Ok(None);
    };
    let arr = v
        .as_array()
        .filter(|a| a.len() == 3 || a.len() == 4)
        .ok_or_else(|| {
            invalid(format!(
                "{}.{} must be an array of 3 or 4 finite numbers",
                field, key
            ))
        })?;
    let mut out = Vec::with_capacity(arr.len());
    for n in arr {
        let f = n.as_f64().filter(|f| f.is_finite()).ok_or_else(|| {
            invalid(format!("{}.{} entries must be finite numbers", field, key))
        })?;
        out.push(f);
    }
    Ok(Some(out))
}

fn require_i64(args: &Value, key: &str, field: &str) -> Result<i64, McpError> {
    args.get(key)
        .and_then(|v| v.as_i64())
        .ok_or_else(|| invalid(format!("{} requires integer '{}'", field, key)))
}

fn validate_depth_range(args: &Value) -> Result<(), McpError> {
    let Some(raw) = args.get("depth_range") else {
        return Ok(());
    };
    let arr = raw
        .as_array()
        .filter(|a| a.len() == 2)
        .ok_or_else(|| invalid("'depth_range' must be an array of 2 finite numbers"))?;
    let mut vals = [0.0f64; 2];
    for (i, n) in arr.iter().enumerate() {
        vals[i] = n
            .as_f64()
            .filter(|f| f.is_finite())
            .ok_or_else(|| invalid("'depth_range' entries must be finite numbers"))?;
    }
    if vals[0] <= 0.0 || vals[1] <= vals[0] {
        return Err(invalid("'depth_range' must satisfy 0 < near < far"));
    }
    Ok(())
}

fn validate_snap_to_schema(obj: &Value, field: &str) -> Result<(), McpError> {
    let Some(raw) = obj.get("snap_to") else {
        return Ok(());
    };
    let map = raw
        .as_object()
        .ok_or_else(|| invalid(format!("{}.snap_to must be an object", field)))?;
    for key in map.keys() {
        if !matches!(
            key.as_str(),
            "target" | "offset" | "direction" | "align_normal" | "ray_height"
        ) {
            return Err(invalid(format!(
                "{}.snap_to has unknown field '{}'",
                field, key
            )));
        }
    }
    if let Some(t) = map.get("target") {
        if !t.is_string() {
            return Err(invalid(format!("{}.snap_to.target must be a string", field)));
        }
    }
    if let Some(o) = map.get("offset") {
        o.as_f64().filter(|f| f.is_finite()).ok_or_else(|| {
            invalid(format!("{}.snap_to.offset must be a finite number", field))
        })?;
    }
    if let Some(d) = map.get("direction") {
        let arr = d
            .as_array()
            .filter(|a| a.len() == 3)
            .ok_or_else(|| {
                invalid(format!(
                    "{}.snap_to.direction must be an array of 3 finite numbers",
                    field
                ))
            })?;
        let mut v = [0.0f64; 3];
        for (i, n) in arr.iter().enumerate() {
            v[i] = n.as_f64().filter(|f| f.is_finite()).ok_or_else(|| {
                invalid(format!(
                    "{}.snap_to.direction entries must be finite numbers",
                    field
                ))
            })?;
        }
        let len = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt();
        if len < 1e-9 {
            return Err(invalid(format!(
                "{}.snap_to.direction must be a non-zero vector",
                field
            )));
        }
    }
    if let Some(a) = map.get("align_normal") {
        if !a.is_boolean() {
            return Err(invalid(format!(
                "{}.snap_to.align_normal must be a boolean",
                field
            )));
        }
    }
    if let Some(r) = map.get("ray_height") {
        r.as_f64().filter(|f| f.is_finite()).ok_or_else(|| {
            invalid(format!("{}.snap_to.ray_height must be a finite number", field))
        })?;
    }
    Ok(())
}

fn opt_string<'a>(args: &'a Value, key: &str) -> Result<Option<&'a str>, McpError> {
    string_param_value(args, key)
}

fn opt_enum<'a>(args: &'a Value, key: &str, allowed: &[&str]) -> Result<Option<&'a str>, McpError> {
    match opt_string(args, key)? {
        Some(s) if allowed.contains(&s) => Ok(Some(s)),
        Some(s) => Err(invalid(format!(
            "Invalid {} '{}': expected one of {}",
            key,
            s,
            allowed.join(", ")
        ))),
        None => Ok(None),
    }
}

/// Raw (untrimmed) `[A-Za-z0-9_.-]` name that must be present.
fn require_safe_name<'a>(args: &'a Value, key: &str) -> Result<&'a str, McpError> {
    let s = args
        .get(key)
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .ok_or_else(|| invalid(format!("Missing or empty string parameter '{}'", key)))?;
    validate_safe_name(s, key)?;
    Ok(s)
}

/// Raw non-empty string with a UTF-8 byte budget (bone/armature names may contain `:` etc.).
fn require_bounded_str<'a>(
    obj: &'a Value,
    key: &str,
    field: &str,
    max: usize,
) -> Result<&'a str, McpError> {
    let s = obj
        .get(key)
        .and_then(|v| v.as_str())
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| invalid(format!("{} requires a non-empty string '{}'", field, key)))?;
    if !utf8_len_ok(s, max) {
        return Err(invalid(format!(
            "{}.{} exceeds {} UTF-8 bytes",
            field, key, max
        )));
    }
    Ok(s)
}

fn insert_default(params: &mut Value, key: &str, value: Value) {
    if let Some(obj) = params.as_object_mut() {
        obj.entry(key.to_string()).or_insert(value);
    }
}

fn validate_save_asset_blend(
    args: &Value,
    params: &mut Value,
    cfg: &Config,
) -> Result<(), McpError> {
    require_safe_name(args, "collection")?;
    let _ = require_str(args, "filepath")?;
    validate_blend_and_rewrite(params, "filepath", cfg, PathAccess::Write)?;
    opt_bool(args, "overwrite")?;
    opt_bool(args, "compress")?;
    let mark_asset = opt_bool(args, "mark_asset")?.unwrap_or(true);
    let pivot = opt_enum(
        args,
        "pivot",
        &["bottom_center", "center", "origin", "keep"],
    )?;
    let offset = require_vec3(args, "instance_offset")?;
    if pivot.is_some() && offset.is_some() {
        return Err(invalid(
            "'pivot' and 'instance_offset' are mutually exclusive",
        ));
    }
    if let Some(d) = opt_string(args, "asset_description")? {
        if !utf8_len_ok(d, 4096) {
            return Err(invalid("asset_description exceeds 4096 UTF-8 bytes"));
        }
    }
    if let Some(a) = opt_string(args, "asset_author")? {
        if !utf8_len_ok(a, 255) {
            return Err(invalid("asset_author exceeds 255 UTF-8 bytes"));
        }
    }
    if let Some(tags) = args.get("asset_tags") {
        let arr = tags
            .as_array()
            .ok_or_else(|| invalid("asset_tags must be an array of strings"))?;
        if arr.len() > 32 {
            return Err(invalid("asset_tags allows at most 32 tags"));
        }
        for t in arr {
            let s = t
                .as_str()
                .ok_or_else(|| invalid("asset_tags entries must be strings"))?
                .trim();
            if s.is_empty() || !utf8_len_ok(s, 63) {
                return Err(invalid(
                    "asset_tags entries must be 1..=63 UTF-8 bytes after trimming",
                ));
            }
        }
    }
    if let Some(id) = opt_string(args, "asset_catalog_id")? {
        if !is_uuid(id) {
            return Err(invalid("asset_catalog_id must be a canonical UUID"));
        }
    }
    if !mark_asset {
        for k in [
            "asset_description",
            "asset_author",
            "asset_tags",
            "asset_catalog_id",
        ] {
            if args.get(k).is_some() {
                return Err(invalid(format!(
                    "'{}' cannot be combined with mark_asset=false",
                    k
                )));
            }
        }
    }
    insert_default(params, "mark_asset", Value::Bool(true));
    insert_default(params, "compress", Value::Bool(true));
    if offset.is_none() {
        insert_default(params, "pivot", Value::from("bottom_center"));
    }
    Ok(())
}

fn validate_object_update_phase3(
    args: &Value,
    params: &mut Value,
    cfg: &Config,
) -> Result<(), McpError> {
    if args.get("background_image").is_some() {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "object_update.background_image moved to camera_timeline (action='background_image' or frame_shot.background_image)",
        ));
    }
    let dup = opt_enum(args, "duplicate_mode", &["NONE", "COPY", "LINKED"])?;
    if let Some(c) = args.get("count") {
        if !c.as_u64().map(|n| (1..=256).contains(&n)).unwrap_or(false) {
            return Err(invalid("'count' must be an integer in 1..=256"));
        }
    }
    opt_bool(args, "auto_key")?;
    opt_bool(args, "keep_name")?;
    opt_bool(args, "make_single_user")?;
    opt_bool(args, "shade_smooth")?;
    opt_bool(args, "visible_camera")?;
    let apply_transform = opt_bool(args, "apply_transform")?.unwrap_or(false);
    let _ = require_vec3(args, "location")?;
    let _ = require_vec3(args, "rotation_deg")?;
    let _ = require_vec3(args, "scale")?;
    let _ = require_vec3(args, "look_at")?;
    let _ = require_vec3(args, "offset_step")?;
    let _ = require_vec3(args, "color")?;
    let _ = opt_enum(
        args,
        "rotation_mode",
        &["QUATERNION", "XYZ", "XZY", "YXZ", "YZX", "ZXY", "ZYX", "AXIS_ANGLE"],
    )?;
    validate_snap_to_schema(args, "object_update")?;

    if let Some(pb) = args.get("parent_bone") {
        if !pb.is_object() {
            return Err(invalid("'parent_bone' must be an object"));
        }
        require_bounded_str(pb, "armature", "parent_bone", 63)?;
        require_bounded_str(pb, "bone", "parent_bone", 63)?;
        opt_bool(pb, "join_character_collection")?;
    }

    if let Some(pl) = args.get("placements") {
        let arr = pl
            .as_array()
            .filter(|a| (1..=256).contains(&a.len()))
            .ok_or_else(|| invalid("'placements' must be an array of 1..=256 objects"))?;
        if dup == Some("NONE") {
            return Err(invalid("'placements' cannot use duplicate_mode 'NONE'"));
        }
        if args.get("count").is_some() || args.get("offset_step").is_some() {
            return Err(invalid(
                "'placements' cannot be combined with 'count' or 'offset_step'",
            ));
        }
        let mut seen = std::collections::HashSet::new();
        for (i, p) in arr.iter().enumerate() {
            if !p.is_object() {
                return Err(invalid(format!("placements[{}] must be an object", i)));
            }
            require_vec3(p, "location")?
                .ok_or_else(|| invalid(format!("placements[{}].location is required", i)))?;
            require_vec3(p, "rotation_deg")?;
            if let Some(s) = require_vec3(p, "scale")? {
                if s.iter().any(|v| v.abs() <= 1e-8) {
                    return Err(invalid(format!(
                        "placements[{}].scale components must have abs > 1e-8",
                        i
                    )));
                }
            }
            if p.get("name").is_some() {
                let n = require_safe_name(p, "name")?;
                if !seen.insert(n.to_string()) {
                    return Err(invalid(format!("Duplicate placement name '{}'", n)));
                }
            }
        }
        if dup.is_none() {
            insert_default(params, "duplicate_mode", Value::from("LINKED"));
        }
    }

    if args.get("replace_with_collection").is_some() {
        require_safe_name(args, "replace_with_collection")?;
        if matches!(dup, Some(d) if d != "NONE")
            || args.get("placements").is_some()
            || args.get("count").is_some()
            || apply_transform
        {
            return Err(invalid(
                "'replace_with_collection' cannot be combined with duplicate_mode, placements, count or apply_transform",
            ));
        }
        insert_default(params, "keep_name", Value::Bool(true));
    }
    if args.get("collection_library").is_some() {
        if args.get("replace_with_collection").is_none() {
            return Err(invalid(
                "'collection_library' is only allowed together with 'replace_with_collection'",
            ));
        }
        let _ = require_str(args, "collection_library")?;
        validate_blend_and_rewrite(params, "collection_library", cfg, PathAccess::Read)?;
    }
    Ok(())
}

fn validate_equip_outfit(args: &Value, params: &mut Value, cfg: &Config) -> Result<(), McpError> {
    if args.get("link").is_some() && opt_bool(args, "link")? == Some(true) {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "linked outfits cannot be rebound; outfits are always appended",
        ));
    }
    let _ = require_str(args, "armature_name")?;
    let slot = require_safe_name(args, "slot")?;
    if !utf8_len_ok(slot, 63) {
        return Err(invalid("slot exceeds 63 bytes"));
    }
    let has_objects = args.get("outfit_objects").is_some();
    let has_collection = args.get("outfit_collection").is_some();
    if has_objects == has_collection {
        return Err(invalid(
            "exactly one of 'outfit_objects' or 'outfit_collection' is required",
        ));
    }
    if has_objects {
        let arr = args["outfit_objects"]
            .as_array()
            .filter(|a| (1..=64).contains(&a.len()))
            .ok_or_else(|| invalid("'outfit_objects' must be an array of 1..=64 names"))?;
        for o in arr {
            if !o.as_str().map(|s| !s.trim().is_empty()).unwrap_or(false) {
                return Err(invalid(
                    "'outfit_objects' entries must be non-empty strings",
                ));
            }
        }
        if args.get("filepath").is_some() {
            return Err(invalid(
                "'filepath' is only allowed with 'outfit_collection'",
            ));
        }
    } else {
        require_safe_name(args, "outfit_collection")?;
    }
    let bind_mode = opt_enum(args, "bind_mode", &["auto", "weights", "heat", "bone"])?;
    let bone_name = match args.get("bone_name") {
        Some(_) => Some(require_bounded_str(args, "bone_name", "equip_outfit", 63)?),
        None => None,
    };
    match (bind_mode == Some("bone"), bone_name.is_some()) {
        (true, false) => return Err(invalid("bind_mode 'bone' requires 'bone_name'")),
        (false, true) => return Err(invalid("'bone_name' is only allowed with bind_mode 'bone'")),
        _ => {}
    }
    if let Some(b) = args.get("body_name") {
        if !b.as_str().map(|s| !s.trim().is_empty()).unwrap_or(false) {
            return Err(invalid("'body_name' must be a non-empty string"));
        }
    }
    if let Some(m) = args.get("max_distance") {
        if !m
            .as_f64()
            .map(|f| f.is_finite() && f > 0.0 && f <= 10.0)
            .unwrap_or(false)
        {
            return Err(invalid("'max_distance' must be a number in (0, 10]"));
        }
    }
    opt_bool(args, "replace_existing")?;
    if has_collection {
        validate_blend_and_rewrite(params, "filepath", cfg, PathAccess::Read)?;
    }
    insert_default(params, "bind_mode", Value::from("auto"));
    insert_default(params, "max_distance", Value::from(0.5));
    insert_default(params, "replace_existing", Value::Bool(true));
    Ok(())
}

/// K2 (A04): `format` <-> extension mapping shared by import_asset/export_asset.
const ASSET_FORMATS: &[(&str, &str)] = &[
    ("glb", "glb"),
    ("gltf", "gltf"),
    ("fbx", "fbx"),
    ("obj", "obj"),
];

/// K2 (A04): normalise `format` to lowercase and require it to match the file extension.
/// When `format` is omitted and the extension is a supported one, the inferred value is filled in.
fn validate_asset_format(params: &mut Value, path: &Path) -> Result<(), McpError> {
    let ext = path
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.to_ascii_lowercase())
        .unwrap_or_default();
    let mapped = ASSET_FORMATS
        .iter()
        .find(|(e, _)| *e == ext)
        .map(|(_, f)| *f);
    let requested = match params.get("format") {
        None => None,
        Some(v) => Some(
            v.as_str()
                .ok_or_else(|| invalid("'format' must be a string"))?
                .trim()
                .to_ascii_lowercase(),
        ),
    };
    let chosen = match (requested, mapped) {
        (Some(req), _) => {
            if !ASSET_FORMATS.iter().any(|(_, f)| *f == req) {
                return Err(invalid(format!(
                    "Unsupported asset format '{}': expected one of glb, gltf, fbx, obj",
                    req
                )));
            }
            if Some(req.as_str()) != mapped {
                return Err(invalid(format!(
                    "Asset format '{}' does not match file extension '.{}'",
                    req, ext
                )));
            }
            Some(req)
        }
        (None, Some(f)) => Some(f.to_string()),
        (None, None) => None,
    };
    if let (Some(f), Some(obj)) = (chosen, params.as_object_mut()) {
        obj.insert("format".to_string(), Value::String(f));
    }
    Ok(())
}

/// C05/K8: `interpolation` is CONSTANT|LINEAR|BEZIER (case-insensitive), normalised upper-case.
fn normalize_interpolation(params: &mut Value) -> Result<(), McpError> {
    let Some(raw) = params.get("interpolation") else {
        return Ok(());
    };
    let s = raw
        .as_str()
        .ok_or_else(|| invalid("'interpolation' must be a string"))?;
    let up = s.trim().to_ascii_uppercase();
    if !matches!(up.as_str(), "CONSTANT" | "LINEAR" | "BEZIER") {
        return Err(invalid(format!(
            "Invalid interpolation '{}': expected one of CONSTANT, LINEAR, BEZIER",
            s
        )));
    }
    if let Some(obj) = params.as_object_mut() {
        obj.insert("interpolation".to_string(), Value::String(up));
    }
    Ok(())
}

const OPENPOSE_FORMATS: &[&str] = &["RAW", "COCO18", "BODY25"];
const LINEART_STYLES: &[&str] = &["fast_workbench", "freestyle"];

/// K12: `columns` must be an integer in 1..=256 (no u64 -> u32 truncation).
fn storyboard_columns(args: &Value) -> Result<u32, McpError> {
    let Some(v) = args.get("columns") else {
        return Ok(3);
    };
    let n = v
        .as_u64()
        .filter(|n| (1..=256).contains(n))
        .ok_or_else(|| invalid("'columns' must be an integer between 1 and 256"))?;
    Ok(n as u32)
}

static PREVIEW_SEQ: AtomicU64 = AtomicU64::new(1);

/// K6 (C08): per-call OpenPose preview path `<dir>/openpose_preview_<nanos>_<seq>.png`.
pub fn unique_openpose_preview(base: &Path) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let seq = PREVIEW_SEQ.fetch_add(1, Ordering::Relaxed);
    base.join(format!("openpose_preview_{}_{}.png", nanos, seq))
}

fn unique_render_subdir(base: &Path) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    base.join(format!("shot_{}", nanos))
}

// --------------------------------------------------------------------------- VSE edit

const VSE_MOVIE_EXTS: &[&str] = &["mp4", "mov", "mkv", "avi", "webm", "m4v"];
const VSE_IMAGE_EXTS: &[&str] = &["png", "jpg", "jpeg", "exr", "tif", "tiff", "bmp", "webp"];
const VSE_SOUND_EXTS: &[&str] = &["wav", "mp3", "flac", "ogg", "m4a", "aac", "aif", "aiff"];
const VSE_FONT_EXTS: &[&str] = &["ttf", "ttc", "otf"];
/// Universal system font tokens resolved by the Python bridge through platform_compat tables.
/// A token never reaches the filesystem as a user-supplied path.
const VSE_FONT_TOKENS: &[&str] = &[
    "default",
    "sans",
    "serif",
    "mono",
    "noto",
    "apple_gothic",
    "malgun",
    "malgunbd",
    "gulim",
    "batang",
    "dotum",
];
const VSE_ACTIONS: &[&str] = &[
    "timeline",
    "setup",
    "add_media",
    "trim",
    "arrange",
    "subtitle",
    "audio",
    "transition",
    "color",
    "render",
    "save",
];

fn vse_path_ext(path: &Path) -> String {
    path.extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase()
}

fn vse_require_ext(path: &Path, allowed: &[&str], field: &str) -> Result<(), McpError> {
    let ext = vse_path_ext(path);
    if !allowed.contains(&ext.as_str()) {
        return Err(invalid(format!(
            "{} '{}' has unsupported extension '.{}' (expected one of {})",
            field,
            path.display(),
            ext,
            allowed.join(", ")
        )));
    }
    Ok(())
}

fn opt_timeout_ms(args: &Value, default: u64, cap: u64) -> Result<u64, McpError> {
    match args.get("timeout_ms") {
        None => Ok(default),
        Some(v) => {
            let n = v
                .as_i64()
                .filter(|n| *n >= 1)
                .ok_or_else(|| invalid("'timeout_ms' must be an integer >= 1"))?;
            Ok((n as u64).min(cap))
        }
    }
}

fn opt_i64_range(
    obj: &Value,
    key: &str,
    min: i64,
    max: i64,
    field: &str,
) -> Result<Option<i64>, McpError> {
    let Some(v) = obj.get(key) else {
        return Ok(None);
    };
    let n = v
        .as_i64()
        .ok_or_else(|| invalid(format!("{}.{} must be an integer", field, key)))?;
    if n < min || n > max {
        return Err(invalid(format!(
            "{}.{} {} is out of range ({}..={})",
            field, key, n, min, max
        )));
    }
    Ok(Some(n))
}

fn opt_f64_range(
    obj: &Value,
    key: &str,
    min: f64,
    max: f64,
    field: &str,
) -> Result<Option<f64>, McpError> {
    let Some(v) = obj.get(key) else {
        return Ok(None);
    };
    let n = v
        .as_f64()
        .filter(|n| n.is_finite())
        .ok_or_else(|| invalid(format!("{}.{} must be a finite number", field, key)))?;
    if n < min || n > max {
        return Err(invalid(format!(
            "{}.{} {} is out of range ({}..={})",
            field, key, n, min, max
        )));
    }
    Ok(Some(n))
}

fn opt_vec_range(
    obj: &Value,
    key: &str,
    len: usize,
    min: f64,
    max: f64,
    field: &str,
) -> Result<Option<Vec<f64>>, McpError> {
    let Some(v) = obj.get(key) else {
        return Ok(None);
    };
    let arr = v.as_array().filter(|a| a.len() == len).ok_or_else(|| {
        invalid(format!(
            "{}.{} must be an array of {} numbers",
            field, key, len
        ))
    })?;
    let mut out = Vec::with_capacity(len);
    for n in arr {
        let f = n
            .as_f64()
            .filter(|f| f.is_finite())
            .ok_or_else(|| invalid(format!("{}.{} entries must be finite numbers", field, key)))?;
        if f < min || f > max {
            return Err(invalid(format!(
                "{}.{} entry {} is out of range ({}..={})",
                field, key, f, min, max
            )));
        }
        out.push(f);
    }
    Ok(Some(out))
}

const VSE_MAX_STRIP_NAME_BYTES: usize = 61;

const VSE_FRAME_MAX: i64 = 1_048_574;

fn opt_vse_strip_name(obj: &Value, key: &str, field: &str) -> Result<Option<String>, McpError> {
    let Some(v) = obj.get(key) else {
        return Ok(None);
    };
    let s = v
        .as_str()
        .filter(|s| !s.is_empty())
        .ok_or_else(|| invalid(format!("{}.{} must be a non-empty string", field, key)))?;
    validate_safe_name(s, key)?;
    if s.len() > VSE_MAX_STRIP_NAME_BYTES {
        return Err(invalid(format!(
            "{}.{} exceeds Blender's {}-byte strip name limit",
            field, key, VSE_MAX_STRIP_NAME_BYTES
        )));
    }
    Ok(Some(s.to_string()))
}

fn opt_vse_strip_names(
    obj: &Value,
    key: &str,
    field: &str,
) -> Result<Option<Vec<String>>, McpError> {
    let Some(v) = obj.get(key) else {
        return Ok(None);
    };
    let arr = v.as_array().ok_or_else(|| {
        invalid(format!(
            "{}.{} must be an array of non-empty strings",
            field, key
        ))
    })?;
    if arr.len() > 128 {
        return Err(invalid(format!(
            "{}.{} may contain at most 128 entries",
            field, key
        )));
    }
    let mut out = Vec::with_capacity(arr.len());
    for name in arr {
        let s = name
            .as_str()
            .filter(|s| !s.is_empty())
            .ok_or_else(|| invalid(format!("{}.{} entries must be non-empty strings", field, key)))?;
        validate_safe_name(s, key)?;
        if s.len() > VSE_MAX_STRIP_NAME_BYTES {
            return Err(invalid(format!(
                "{}.{} exceeds Blender's {}-byte strip name limit",
                field, key, VSE_MAX_STRIP_NAME_BYTES
            )));
        }
        out.push(s.to_string());
    }
    Ok(Some(out))
}

fn vse_validate_text(text: &str, field: &str) -> Result<(), McpError> {
    if text.trim().is_empty() {
        return Err(invalid(format!("{} requires non-empty 'text'", field)));
    }
    if !utf8_len_ok(text, 1000) {
        return Err(invalid(format!("{}.text exceeds 1000 UTF-8 bytes", field)));
    }
    if text.chars().any(|c| c.is_control() && c != '\n') {
        return Err(invalid(format!(
            "{}.text must not contain control characters other than newline",
            field
        )));
    }
    let lines = text.split('\n').count();
    if lines > 5 {
        return Err(invalid(format!("{}.text may have at most 5 lines", field)));
    }
    for line in text.split('\n') {
        if !utf8_len_ok(line, 200) {
            return Err(invalid(format!(
                "{}.text line exceeds 200 UTF-8 bytes",
                field
            )));
        }
    }
    Ok(())
}

fn vse_reject_unknown_item_keys(
    item: &Value,
    allowed: &[&str],
    action: &str,
    field: &str,
) -> Result<(), McpError> {
    let map = item
        .as_object()
        .ok_or_else(|| invalid(format!("{} must be an object", field)))?;
    for key in map.keys() {
        if !allowed.contains(&key.as_str()) {
            return Err(invalid(format!(
                "Unknown parameter '{}' in {} {}",
                key, action, field
            )));
        }
    }
    Ok(())
}

const VSE_MEDIA_ITEM_KEYS: &[&str] = &[
    "filepath",
    "kind",
    "name",
    "channel",
    "timeline_start",
    "frame_count",
    "source_start_frame",
    "source_end_frame",
    "duration_frames",
    "overlap_frames",
    "fade_in_frames",
    "fade_out_frames",
    "fit",
    "scale_x",
    "scale_y",
    "offset_x",
    "offset_y",
    "rotation_deg",
    "brightness",
    "saturation",
];

const VSE_AUDIO_ITEM_KEYS: &[&str] = &[
    "filepath",
    "name",
    "channel",
    "timeline_start",
    "trim_start_seconds",
    "trim_end_seconds",
    "duration_frames",
    "fade_in_frames",
    "fade_out_frames",
    "volume",
    "pan",
];

const VSE_SUBTITLE_ITEM_KEYS: &[&str] = &[
    "text",
    "font",
    "name",
    "channel",
    "timeline_start",
    "duration_frames",
    "font_size",
    "color",
    "box_color",
    "location_x",
    "location_y",
    "anchor_x",
    "anchor_y",
    "wrap_width",
    "box_margin",
    "line_spacing",
    "shadow",
    "outline",
    "box",
];

fn vse_validate_media_item(item: &mut Value, cfg: &Config, idx: usize) -> Result<(), McpError> {
    let field = format!("items[{}]", idx);
    vse_reject_unknown_item_keys(item, VSE_MEDIA_ITEM_KEYS, "add_media", &field)?;
    let raw = item
        .get("filepath")
        .and_then(|v| v.as_str())
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| invalid(format!("{}.filepath is required", field)))?
        .to_string();
    let resolved = validate_path(Path::new(&raw), &cfg.allowed_roots, PathAccess::Read)?;
    let ext = vse_path_ext(&resolved);
    let is_image = VSE_IMAGE_EXTS.contains(&ext.as_str());
    let is_movie = VSE_MOVIE_EXTS.contains(&ext.as_str());
    if !is_image && !is_movie {
        return Err(invalid(format!(
            "{}.filepath has unsupported media extension '.{}'",
            field, ext
        )));
    }
    let kind = match opt_enum(item, "kind", &["movie", "image_sequence"])? {
        Some(k) => k.to_string(),
        None => {
            if is_image {
                "image_sequence".to_string()
            } else {
                "movie".to_string()
            }
        }
    };
    if kind == "image_sequence" && !is_image {
        return Err(invalid(format!(
            "{}.kind=image_sequence requires an image filepath",
            field
        )));
    }
    if kind == "movie" && !is_movie {
        return Err(invalid(format!(
            "{}.kind=movie requires a movie filepath",
            field
        )));
    }
    if is_image {
        opt_i64_range(item, "frame_count", 1, 1_000_000, &field)?;
    }
    item["filepath"] = Value::String(resolved.to_string_lossy().into_owned());
    item["kind"] = Value::String(kind);
    opt_vse_strip_name(item, "name", &field)?;
    opt_i64_range(item, "channel", 1, 128, &field)?;
    opt_i64_range(item, "timeline_start", 1, 10_000_000, &field)?;
    let src_start = opt_i64_range(item, "source_start_frame", 0, 10_000_000, &field)?;
    let src_end = opt_i64_range(item, "source_end_frame", 1, 10_000_000, &field)?;
    if let (Some(a), Some(b)) = (src_start, src_end) {
        if b <= a {
            return Err(invalid(format!(
                "{}.source_end_frame ({}) must be greater than source_start_frame ({})",
                field, b, a
            )));
        }
    }
    opt_i64_range(item, "duration_frames", 1, 10_000_000, &field)?;
    opt_i64_range(item, "overlap_frames", 0, 100_000, &field)?;
    opt_i64_range(item, "fade_in_frames", 0, 1_000_000, &field)?;
    opt_i64_range(item, "fade_out_frames", 0, 1_000_000, &field)?;
    opt_enum(item, "fit", &["FIT", "STRETCH", "CROP", "NONE"])?;
    opt_f64_range(item, "scale_x", 0.001, 100.0, &field)?;
    opt_f64_range(item, "scale_y", 0.001, 100.0, &field)?;
    opt_f64_range(item, "offset_x", -100_000.0, 100_000.0, &field)?;
    opt_f64_range(item, "offset_y", -100_000.0, 100_000.0, &field)?;
    opt_f64_range(item, "rotation_deg", -3600.0, 3600.0, &field)?;
    opt_f64_range(item, "brightness", 0.0, 4.0, &field)?;
    opt_f64_range(item, "saturation", 0.0, 4.0, &field)?;
    Ok(())
}

fn vse_validate_audio_item(item: &mut Value, cfg: &Config, idx: usize) -> Result<(), McpError> {
    let field = format!("items[{}]", idx);
    vse_reject_unknown_item_keys(item, VSE_AUDIO_ITEM_KEYS, "audio", &field)?;
    let raw = item
        .get("filepath")
        .and_then(|v| v.as_str())
        .filter(|s| !s.trim().is_empty())
        .ok_or_else(|| invalid(format!("{}.filepath is required", field)))?
        .to_string();
    let resolved = validate_path(Path::new(&raw), &cfg.allowed_roots, PathAccess::Read)?;
    vse_require_ext(&resolved, VSE_SOUND_EXTS, &format!("{}.filepath", field))?;
    item["filepath"] = Value::String(resolved.to_string_lossy().into_owned());
    opt_vse_strip_name(item, "name", &field)?;
    opt_i64_range(item, "channel", 1, 128, &field)?;
    opt_i64_range(item, "timeline_start", 1, 10_000_000, &field)?;
    let t_start = opt_f64_range(item, "trim_start_seconds", 0.0, 100_000.0, &field)?;
    let t_end = opt_f64_range(item, "trim_end_seconds", 0.0, 100_000.0, &field)?;
    if let (Some(a), Some(b)) = (t_start, t_end) {
        if b <= a {
            return Err(invalid(format!(
                "{}.trim_end_seconds ({}) must be greater than trim_start_seconds ({})",
                field, b, a
            )));
        }
    }
    opt_i64_range(item, "duration_frames", 1, 10_000_000, &field)?;
    opt_i64_range(item, "fade_in_frames", 0, 1_000_000, &field)?;
    opt_i64_range(item, "fade_out_frames", 0, 1_000_000, &field)?;
    opt_f64_range(item, "volume", 0.0, 2.0, &field)?;
    opt_f64_range(item, "pan", -1.0, 1.0, &field)?;
    Ok(())
}

fn vse_validate_subtitle_item(item: &mut Value, cfg: &Config, idx: usize) -> Result<(), McpError> {
    let field = format!("items[{}]", idx);
    vse_reject_unknown_item_keys(item, VSE_SUBTITLE_ITEM_KEYS, "subtitle", &field)?;
    match item.get("text") {
        Some(v) => {
            let text = v
                .as_str()
                .ok_or_else(|| invalid(format!("{}.text must be a string", field)))?;
            vse_validate_text(text, &field)?;
        }
        None => {
            let has_name = item
                .get("name")
                .and_then(|v| v.as_str())
                .is_some_and(|s| !s.trim().is_empty());
            if !has_name {
                return Err(invalid(format!(
                    "{}.text is required unless 'name' targets an existing strip",
                    field
                )));
            }
        }
    }
    if let Some(font_value) = item.get("font") {
        let font = font_value
            .as_str()
            .ok_or_else(|| invalid(format!("{}.font must be a string", field)))?;
        let lower_font = font.to_ascii_lowercase();
        let looks_like_path = font.contains('\\')
            || font.contains('/')
            || font.contains(':')
            || lower_font.ends_with(".ttf")
            || lower_font.ends_with(".ttc")
            || lower_font.ends_with(".otf");
        if looks_like_path {
            let resolved = validate_path(Path::new(font), &cfg.allowed_roots, PathAccess::Read)?;
            vse_require_ext(&resolved, VSE_FONT_EXTS, &format!("{}.font", field))?;
            item["font"] = Value::String(resolved.to_string_lossy().into_owned());
        } else {
            let token = font.trim().to_ascii_lowercase();
            if !VSE_FONT_TOKENS.contains(&token.as_str()) {
                return Err(invalid(format!(
                    "{}.font must be a font path or one of {}",
                    field,
                    VSE_FONT_TOKENS.join(", ")
                )));
            }
            item["font"] = Value::String(token);
        }
    }
    opt_vse_strip_name(item, "name", &field)?;
    opt_i64_range(item, "channel", 1, 128, &field)?;
    opt_i64_range(item, "timeline_start", 1, 10_000_000, &field)?;
    opt_i64_range(item, "duration_frames", 1, 10_000_000, &field)?;
    opt_i64_range(item, "font_size", 8, 400, &field)?;
    opt_vec_range(item, "color", 3, 0.0, 1.0, &field)?;
    opt_vec_range(item, "box_color", 4, 0.0, 1.0, &field)?;
    opt_f64_range(item, "location_x", 0.02, 0.98, &field)?;
    opt_f64_range(item, "location_y", 0.02, 0.98, &field)?;
    opt_enum(item, "anchor_x", &["LEFT", "CENTER", "RIGHT"])?;
    opt_enum(item, "anchor_y", &["TOP", "CENTER", "BOTTOM"])?;
    opt_f64_range(item, "wrap_width", 0.0, 2.0, &field)?;
    opt_f64_range(item, "box_margin", 0.0, 0.2, &field)?;
    opt_f64_range(item, "line_spacing", 0.5, 3.0, &field)?;
    opt_bool(item, "shadow")?;
    opt_bool(item, "outline")?;
    opt_bool(item, "box")?;
    Ok(())
}

fn vse_validate_items(params: &mut Value, cfg: &Config, action: &str) -> Result<(), McpError> {
    let items = params
        .get_mut("items")
        .and_then(|v| v.as_array_mut())
        .ok_or_else(|| invalid(format!("'items' must be a non-empty array for {}", action)))?;
    if items.is_empty() || items.len() > 64 {
        return Err(invalid(format!(
            "'items' must contain 1..=64 entries for {}",
            action
        )));
    }
    for (idx, item) in items.iter_mut().enumerate() {
        match action {
            "add_media" => vse_validate_media_item(item, cfg, idx)?,
            "audio" => vse_validate_audio_item(item, cfg, idx)?,
            "subtitle" => vse_validate_subtitle_item(item, cfg, idx)?,
            _ => unreachable!(),
        }
    }
    Ok(())
}

fn validate_vse_edit(args: &Value, params: &mut Value, cfg: &Config) -> Result<(), McpError> {
    let action = require_action(args, "vse_edit", "Unknown", VSE_ACTIONS)?;
    validate_opt_name(args, "scene_name")?;
    opt_bools(
        args,
        &[
            "allow_foreign_scene",
            "reset",
            "adopt_existing",
            "all_strips",
            "mute",
            "audio",
            "video",
            "box",
            "shadow",
            "outline",
            "encode",
            "make_relative",
        ],
    )?;
    match action {
        "timeline" => {}
        "setup" => {
            opt_i64_range(args, "fps", 1, 240, "vse_edit")?;
            opt_f64_range(args, "fps_base", 0.01, 100.0, "vse_edit")?;
            opt_i64_range(args, "resolution_x", 16, 7680, "vse_edit")?;
            opt_i64_range(args, "resolution_y", 16, 7680, "vse_edit")?;
            opt_i64_range(args, "resolution_percentage", 1, 1000, "vse_edit")?;
            opt_i64_range(args, "frame_current", 1, VSE_FRAME_MAX, "vse_edit")?;
            let start = opt_i64_range(args, "frame_start", 1, VSE_FRAME_MAX, "vse_edit")?;
            let end = opt_i64_range(args, "frame_end", 1, VSE_FRAME_MAX, "vse_edit")?;
            if let (Some(a), Some(b)) = (start, end) {
                if b < a {
                    return Err(invalid(format!(
                        "frame_end ({}) must not be less than frame_start ({})",
                        b, a
                    )));
                }
            }
            opt_bool(args, "reset")?;
            opt_bool(args, "adopt_existing")?;
        }
        "add_media" => {
            vse_validate_items(params, cfg, action)?;
        }
        "trim" => {
            if opt_vse_strip_name(args, "strip_name", "vse_edit")?.is_none() {
                return Err(invalid("vse_edit trim requires 'strip_name'"));
            }
            let src_start = opt_i64_range(args, "source_start_frame", 0, 10_000_000, "vse_edit")?;
            let src_end = opt_i64_range(args, "source_end_frame", 1, 10_000_000, "vse_edit")?;
            if let (Some(a), Some(b)) = (src_start, src_end) {
                if b <= a {
                    return Err(invalid(format!(
                        "source_end_frame ({}) must be greater than source_start_frame ({})",
                        b, a
                    )));
                }
            }
            opt_i64_range(args, "duration_frames", 1, 10_000_000, "vse_edit")?;
            opt_i64_range(args, "timeline_start", 1, 10_000_000, "vse_edit")?;
            opt_i64_range(args, "channel", 1, 128, "vse_edit")?;
            opt_enum(args, "fit", &["FIT", "STRETCH", "CROP", "NONE"])?;
            opt_f64_range(args, "scale_x", 0.001, 100.0, "vse_edit")?;
            opt_f64_range(args, "scale_y", 0.001, 100.0, "vse_edit")?;
            opt_f64_range(args, "offset_x", -100_000.0, 100_000.0, "vse_edit")?;
            opt_f64_range(args, "offset_y", -100_000.0, 100_000.0, "vse_edit")?;
            opt_f64_range(args, "rotation_deg", -3600.0, 3600.0, "vse_edit")?;
            opt_f64_range(args, "brightness", 0.0, 4.0, "vse_edit")?;
            opt_f64_range(args, "saturation", 0.0, 4.0, "vse_edit")?;
        }
        "arrange" => {
            let op = opt_enum(args, "op", &["place", "remove", "mute", "unmute", "fit"])?
                .ok_or_else(|| invalid("vse_edit arrange requires 'op'"))?;
            let has_single = opt_vse_strip_name(args, "strip_name", "vse_edit")?.is_some();
            let strip_names = opt_vse_strip_names(args, "strip_names", "vse_edit")?;
            let has_many = strip_names.as_ref().is_some_and(|a| !a.is_empty());
            let order = opt_vse_strip_names(args, "order", "vse_edit")?;
            let has_order = order.as_ref().is_some_and(|a| !a.is_empty());
            if !has_single && !has_many && !(op == "place" && has_order) {
                return Err(invalid(format!(
                    "vse_edit arrange op '{}' requires 'strip_name', 'strip_names' or a place 'order'",
                    op
                )));
            }
            if args.get("order").is_some() && !has_order {
                return Err(invalid("'order' must be a non-empty array of strip names"));
            }
            opt_i64_range(args, "gap_frames", 0, 100_000, "vse_edit")?;
            opt_i64_range(args, "channel", 1, 128, "vse_edit")?;
            opt_i64_range(args, "timeline_start", 1, 10_000_000, "vse_edit")?;
            opt_enum(args, "fit", &["FIT", "STRETCH", "CROP", "NONE"])?;
        }
        "subtitle" => {
            vse_validate_items(params, cfg, action)?;
        }
        "audio" => {
            vse_validate_items(params, cfg, action)?;
        }
        "transition" => {
            let kind = opt_enum(args, "kind", &["cross", "fade"])?
                .ok_or_else(|| invalid("vse_edit transition requires 'kind' (cross|fade)"))?;
            if kind == "cross" {
                if opt_vse_strip_name(args, "from_strip", "vse_edit")?.is_none()
                    || opt_vse_strip_name(args, "to_strip", "vse_edit")?.is_none()
                {
                    return Err(invalid(
                        "vse_edit transition cross requires 'from_strip' and 'to_strip'",
                    ));
                }
                let overlap = opt_i64_range(args, "overlap_frames", 1, 100_000, "vse_edit")?;
                if overlap.is_none() {
                    return Err(invalid(
                        "vse_edit transition cross requires 'overlap_frames' >= 1",
                    ));
                }
            } else {
                if opt_vse_strip_name(args, "strip_name", "vse_edit")?.is_none() {
                    return Err(invalid("vse_edit transition fade requires 'strip_name'"));
                }
                let fi = opt_i64_range(args, "fade_in_frames", 0, 1_000_000, "vse_edit")?;
                let fo = opt_i64_range(args, "fade_out_frames", 0, 1_000_000, "vse_edit")?;
                if fi.unwrap_or(0) == 0 && fo.unwrap_or(0) == 0 {
                    return Err(invalid(
                        "vse_edit transition fade requires fade_in_frames and/or fade_out_frames > 0",
                    ));
                }
            }
            opt_i64_range(args, "channel", 1, 128, "vse_edit")?;
            opt_bool(args, "audio")?;
            opt_bool(args, "video")?;
        }
        "color" => {
            opt_i64_range(args, "channel", 1, 128, "vse_edit")?;
            let all_strips = opt_bool(args, "all_strips")?.unwrap_or(false);
            let strip_name = opt_vse_strip_name(args, "strip_name", "vse_edit")?;
            let strip_names = opt_vse_strip_names(args, "strip_names", "vse_edit")?;
            let has_targets =
                all_strips || strip_name.is_some() || strip_names.is_some_and(|a| !a.is_empty());
            let brightness = opt_f64_range(args, "brightness", 0.0, 4.0, "vse_edit")?;
            let saturation = opt_f64_range(args, "saturation", 0.0, 4.0, "vse_edit")?;
            let tint = opt_vec_range(args, "tint", 3, 0.0, 1.0, "vse_edit")?;
            let has_grade = brightness.is_some() || saturation.is_some() || tint.is_some();
            if !has_targets {
                return Err(invalid(
                    "vse_edit color requires 'all_strips' or 'strip_name'/'strip_names'",
                ));
            }
            if !has_grade {
                return Err(invalid(
                    "vse_edit color requires brightness, saturation or tint",
                ));
            }
            opt_f64_range(args, "tint_strength", 0.0, 1.0, "vse_edit")?;
        }
        "render" => {
            if validate_and_rewrite_path(params, "output_dir", cfg, PathAccess::Write)?.is_none() {
                return Err(invalid("vse_edit render requires 'output_dir'"));
            }
            opt_i64_range(args, "resolution_percentage", 1, 1000, "vse_edit")?;
            let start = opt_i64_range(args, "frame_start", 1, VSE_FRAME_MAX, "vse_edit")?;
            let end = opt_i64_range(args, "frame_end", 1, VSE_FRAME_MAX, "vse_edit")?;
            if let (Some(a), Some(b)) = (start, end) {
                if b < a {
                    return Err(invalid(format!(
                        "frame_end ({}) must not be less than frame_start ({})",
                        b, a
                    )));
                }
            }
            opt_i64_range(args, "fps", 1, 240, "vse_edit")?;
            opt_f64_range(args, "fps_base", 0.01, 100.0, "vse_edit")?;
            opt_i64_range(args, "resolution_x", 16, 7680, "vse_edit")?;
            opt_i64_range(args, "resolution_y", 16, 7680, "vse_edit")?;
            let encode = opt_bool(args, "encode")?.unwrap_or(true);
            if let Some(mp4_path) =
                validate_and_rewrite_path(params, "filepath", cfg, PathAccess::Write)?
            {
                if !encode {
                    return Err(invalid("vse_edit render 'filepath' requires encode=true"));
                }
                vse_require_ext(&mp4_path, &["mp4"], "vse_edit.filepath")?;
            }
            let encoder_ok = opt_enum(
                args,
                "encoder",
                &[
                    "auto",
                    "h264_nvenc",
                    "h264_videotoolbox",
                    "h264_vaapi",
                    "h264_amf",
                    "h264_qsv",
                    "libx264",
                ],
            )?;
            if encoder_ok.is_none() {
                if let Some(obj) = params.as_object_mut() {
                    obj.insert("encoder".to_string(), Value::String("auto".to_string()));
                }
            }
            opt_i64_range(args, "cq", 0, 51, "vse_edit")?;
            opt_enum(args, "preset", &["p1", "p2", "p3", "p4", "p5", "p6", "p7"])?;
            opt_bool(args, "audio")?;
        }
        "save" => {
            if validate_blend_and_rewrite(params, "filepath", cfg, PathAccess::Write)?.is_none() {
                return Err(invalid(
                    "vse_edit save requires 'filepath' ending in .blend",
                ));
            }
            opt_bool(args, "make_relative")?;
        }
        _ => unreachable!(),
    }
    Ok(())
}

fn validated(
    tool: &str,
    params: Value,
    timeout_ms: u64,
    post_process: PostProcessHint,
) -> ValidatedCall {
    ValidatedCall {
        bridge_command: tool.to_string(),
        params,
        timeout_ms,
        post_process,
    }
}

fn require_action<'a>(
    args: &'a Value,
    label: &str,
    unknown: &str,
    allowed: &[&str],
) -> Result<&'a str, McpError> {
    let action = require_str(args, "action")?;
    if !allowed.contains(&action) {
        return Err(invalid(format!("{} {} action '{}'", unknown, label, action)));
    }
    Ok(action)
}

fn require_enum<'a>(
    args: &'a Value,
    key: &str,
    allowed: &[&str],
    message: &str,
) -> Result<&'a str, McpError> {
    let value = require_str(args, key)?;
    if !allowed.contains(&value) {
        return Err(invalid(format!("{} '{}'", message, value)));
    }
    Ok(value)
}

pub fn validate_tool_call(
    tool: &str,
    args: &Value,
    cfg: &Config,
) -> Result<ValidatedCall, McpError> {
    if !args.is_object() {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            "Tool arguments must be a JSON object",
        ));
    }
    // Preserve explicit ErrorCode::Unsupported contracts before generic schema validation.
    if tool == "material_crud" && args.get("procedural_preset").is_some() {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "procedural_preset was removed in v2.7; use core PBR params or append_blend",
        ));
    }
    if tool == "modifier_crud" && args.get("move_direction").is_some() {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "modifier_crud move_direction is excluded by v2.7 spec",
        ));
    }
    if tool == "object_update" && args.get("background_image").is_some() {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "object_update.background_image moved to camera_timeline (action='background_image' or frame_shot.background_image)",
        ));
    }
    if tool == "execute_bpy" && !cfg.allow_exec_bpy {
        return Err(McpError::new(
            ErrorCode::Unsupported,
            "execute_bpy is disabled by BLENDER_ALLOW_EXEC_BPY=false",
        ));
    }
    validate_against_tool_schema(tool, args)?;

    let mut params = args.clone();
    let timeout_ms = opt_timeout_ms(args, 120_000, 600_000)?;

    match tool {
        "blender_session" => {
            require_action(
                args,
                "blender_session",
                "Unknown",
                &["status", "connect", "launch_gui", "launch_headless", "install_addon", "shutdown"],
            )?;
            opt_i64_range(args, "port", 1, 65535, "blender_session")?;
            opt_bools(args, &["factory_startup"])?;
            if let Some(host) = opt_string(args, "host")? {
                if !is_loopback_host(host) {
                    return Err(McpError::new(
                        ErrorCode::Unauthorized,
                        format!(
                            "Refusing non-loopback host '{}'; only 127.0.0.1, ::1, and localhost are permitted",
                            host
                        ),
                    ));
                }
            }
            opt_string(args, "token")?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "scene_read" => {
            opt_bools(
                args,
                &[
                    "include_objects",
                    "include_materials",
                    "include_collections",
                ],
            )?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "scene_manage" => {
            let action = require_action(
                args,
                "scene_manage",
                "Unknown",
                &[
                    "new_scene", "open_file", "save_file", "update_settings", "import_asset",
                    "list_blend_contents", "append_blend", "link_blend", "save_asset_blend",
                    "export_asset", "purge_orphans",
                ],
            )?;
            opt_bools(
                args,
                &[
                    "use_scripts",
                    "use_save_compress",
                    "use_empty",
                    "world_sky",
                    "use_denoising",
                    "preserve_timeline",
                    "overwrite",
                    "mark_asset",
                    "compress",
                ],
            )?;
            let path_access = match action {
                "save_file" | "export_asset" => PathAccess::Write,
                _ => PathAccess::Read,
            };
            if action == "save_asset_blend" {
                validate_save_asset_blend(args, &mut params, cfg)?;
            } else if matches!(
                action,
                "open_file" | "save_file" | "list_blend_contents" | "append_blend" | "link_blend"
            ) {
                // D5: every .blend path goes through the .blend guard.
                let _ = require_str(args, "filepath")?;
                validate_blend_and_rewrite(&mut params, "filepath", cfg, path_access)?;
            } else if matches!(action, "import_asset" | "export_asset") {
                let _ = require_str(args, "filepath")?;
                let validated =
                    validate_and_rewrite_path(&mut params, "filepath", cfg, path_access)?;
                if let Some(path) = validated {
                    validate_asset_format(&mut params, &path)?;
                }
                if action == "import_asset" {
                    validate_opt_name(args, "collection")?;
                    for k in ["unit_scale", "target_height"] {
                        if let Some(v) = args.get(k) {
                            if !v.as_f64().is_some_and(|n| n.is_finite() && n > 0.0) {
                                return Err(invalid(format!("'{}' must be a finite number > 0", k)));
                            }
                        }
                    }
                }
            }
            if action == "open_file" && params.get("use_scripts").is_none() {
                params
                    .as_object_mut()
                    .unwrap()
                    .insert("use_scripts".to_string(), Value::Bool(false));
            }
            if action == "update_settings" {
                validate_and_rewrite_path(&mut params, "world_hdri_path", cfg, PathAccess::Read)?;
                let _ = opt_enum(
                    args,
                    "render_engine",
                    &["BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"],
                )?;
                let _ = opt_i64_range(args, "samples", 1, i64::MAX, "scene_manage")?;
                let _ = opt_i64_range(args, "resolution_x", 4, 65536, "scene_manage")?;
                let _ = opt_i64_range(args, "resolution_y", 4, 65536, "scene_manage")?;
                let _ = opt_i64_range(
                    args,
                    "resolution_percentage",
                    1,
                    1000,
                    "scene_manage",
                )?;
                let _ = opt_f64_range(
                    args,
                    "hdri_rotation_z_deg",
                    f64::MIN,
                    f64::MAX,
                    "scene_manage",
                )?;
                let _ = opt_bool(args, "world_sky")?;
                let _ = opt_enum(
                    args,
                    "sky_type",
                    &[
                        "SINGLE_SCATTERING",
                        "MULTIPLE_SCATTERING",
                        "PREETHAM",
                        "HOSEK_WILKIE",
                    ],
                )?;
                let _ = opt_f64_range(args, "sun_elevation_deg", -90.0, 90.0, "scene_manage")?;
                let _ = opt_f64_range(args, "sun_rotation_deg", -360.0, 360.0, "scene_manage")?;
                let _ = opt_f64_range(args, "world_strength", 0.0, 100.0, "scene_manage")?;
                let _ = opt_vec_range(args, "world_color", 3, 0.0, 1.0, "scene_manage")?;
                let _ = opt_f64_range(args, "hdri_strength", 0.0, 100.0, "scene_manage")?;
                let _ = opt_string(args, "view_transform")?;
                let _ = opt_string(args, "look")?;
                let _ = opt_f64_range(args, "exposure", -10.0, 10.0, "scene_manage")?;
                let _ = opt_enum(
                    args,
                    "video_preset",
                    &["youtube_720p", "youtube_1080p", "shorts_720p", "wan_480p"],
                )?;
                if let Some(ra) = opt_string(args, "render_aa")? {
                    if !matches!(
                        ra.to_ascii_uppercase().as_str(),
                        "OFF" | "FXAA" | "5" | "8" | "11" | "16" | "32"
                    ) {
                        return Err(invalid(
                            "'render_aa' must be one of OFF|FXAA|5|8|11|16|32",
                        ));
                    }
                }
            }
            Ok(validated(tool, params, timeout_ms, PostProcessHint::None))
        }
        "object_create" => {
            let kind = require_str(args, "kind")?;
            if kind == "TEXT" || !matches!(kind, "MESH" | "LIGHT" | "CAMERA" | "EMPTY" | "ARMATURE")
            {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    format!("Unsupported object kind '{}'", kind),
                ));
            }
            if kind == "MESH" {
                if let Some(prim) = args.get("primitive").and_then(|v| v.as_str()) {
                    if !matches!(
                        prim,
                        "CUBE"
                            | "UV_SPHERE"
                            | "ICO_SPHERE"
                            | "CYLINDER"
                            | "CONE"
                            | "TORUS"
                            | "PLANE"
                            | "MONKEY"
                            | "GRID"
                    ) {
                        return Err(McpError::new(
                            ErrorCode::InvalidParams,
                            format!("Invalid mesh primitive '{}'", prim),
                        ));
                    }
                }
            }
            if let Some(sub) = args.get("subdivisions") {
                let arr = sub
                    .as_array()
                    .filter(|a| a.len() == 2)
                    .ok_or_else(|| invalid("object_create.subdivisions must be an array of two integers"))?;
                for value in arr {
                    let n = value.as_i64().ok_or_else(|| {
                        invalid("object_create.subdivisions entries must be integers")
                    })?;
                    if !(2..=1000).contains(&n) {
                        return Err(invalid(format!(
                            "object_create.subdivisions entry {} is out of range (2..=1000)",
                            n
                        )));
                    }
                }
            }
            let _ = require_vec3(args, "location")?;
            let _ = require_vec3(args, "rotation_deg")?;
            let _ = require_vec3(args, "scale")?;
            let _ = require_vec3(args, "look_at")?;
            validate_snap_to_schema(args, "object_create")?;
            opt_bool(args, "shade_smooth")?;
            opt_bool(args, "visible_camera")?;
            validate_opt_name(args, "name")?;
            validate_opt_name(args, "collection")?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "object_read" => {
            opt_bools(args, &["include_bounds"])?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "object_update" => {
            let _ = require_str(args, "name")?;
            validate_object_update_phase3(args, &mut params, cfg)?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "object_delete" => {
            opt_bools(args, &["delete_hierarchy", "purge_orphans"])?;
            if args.get("name").is_none() && args.get("names").is_none() {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    "object_delete requires 'name' or 'names'",
                ));
            }
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "collection_crud" => {
            let action = require_action(args, "collection_crud", "Invalid", &["create", "read", "update", "delete"])?;
            opt_bools(args, &["hide_viewport", "hide_render", "delete_objects"])?;
            if matches!(action, "create" | "update" | "delete") {
                let name = require_str(args, "name")?;
                validate_safe_name(name, "name")?;
            }
            validate_opt_name(args, "new_name")?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "material_crud" => {
            let action = require_action(
                args,
                "material_crud",
                "Invalid",
                &["create", "read", "update", "delete", "assign"],
            )?;
            if matches!(action, "create" | "update" | "delete" | "assign") {
                let _ = require_str(args, "name")?;
            }
            if action == "assign" {
                let _ = require_str(args, "object_name")?;
            }
            for tex_key in [
                "base_color_texture",
                "roughness_texture",
                "normal_texture",
                "metallic_texture",
                "bump_texture",
            ] {
                validate_and_rewrite_path(&mut params, tex_key, cfg, PathAccess::Read)?;
            }
            for key in ["metallic", "roughness", "alpha", "transmission"] {
                let _ = opt_f64_range(args, key, 0.0, 1.0, "material_crud")?;
            }
            let _ = opt_f64_range(args, "emission_strength", 0.0, f64::MAX, "material_crud")?;
            let _ = opt_f64_range(args, "sheen", 0.0, 1.0, "material_crud")?;
            let _ = opt_f64_range(args, "sheen_roughness", 0.0, 1.0, "material_crud")?;
            let _ = opt_f64_range(args, "bump_strength", 0.0, 1.0, "material_crud")?;
            let _ = opt_f64_range(args, "bump_distance", 0.0, 10.0, "material_crud")?;
            if let Some(scale) = args.get("uv_scale") {
                let pair = scale
                    .as_array()
                    .filter(|items| items.len() == 2)
                    .ok_or_else(|| {
                        invalid("material_crud.uv_scale must be an array of two numbers")
                    })?;
                for value in pair {
                    value
                        .as_f64()
                        .filter(|v| v.is_finite() && *v > 0.0)
                        .ok_or_else(|| {
                            invalid(
                                "material_crud.uv_scale entries must be positive finite numbers",
                            )
                        })?;
                }
            }
            validate_opt_name(args, "name")?;
            let _ = opt_i64_range(args, "slot_index", 0, 1024, "material_crud")?;
            let _ = opt_color_3_or_4(args, "base_color", "material_crud")?;
            let _ = opt_color_3_or_4(args, "emission_color", "material_crud")?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "modifier_crud" => {
            let _ = require_str(args, "object_name")?;
            let action = require_action(
                args,
                "modifier_crud",
                "Invalid",
                &["create", "read", "update", "apply", "delete"],
            )?;
            match action {
                "create" => {
                    let _ = require_str(args, "modifier_type")?;
                }
                "update" | "apply" | "delete" => {
                    let _ = require_str(args, "modifier_name")?;
                }
                _ => {}
            }
            if let Some(settings) = args.get("settings") {
                if !settings.is_object() {
                    return Err(invalid("'settings' must be an object"));
                }
            }
            opt_bool(args, "make_single_user")?;
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "armature_pose" => {
            let action = require_action(
                args,
                "armature_pose",
                "Invalid",
                &[
                    "create_humanoid", "read_skeleton", "set_pose", "keyframe_pose", "aim_bone",
                    "set_ik", "equip_outfit", "reset_pose", "mirror_pose", "project_joints_2d",
                ],
            )?;
            opt_bools(
                args,
                &[
                    "keep_constraint",
                    "use_tail",
                    "return_image",
                    "replace_existing",
                    "link",
                    "auto_key",
                ],
            )?;
            let _ = opt_enum(
                args,
                "pose_preset",
                &["standing", "a_pose", "t_pose", "sitting", "walking_contact"],
            )?;
            let _ = opt_enum(
                args,
                "proportion_preset",
                &["realistic", "stylized", "child"],
            )?;
            let _ = opt_enum(args, "side", &["L_TO_R", "R_TO_L"])?;
            let _ = opt_f64_range(args, "bone_margin", 0.0, f64::MAX, "armature_pose")?;
            if action == "create_humanoid" {
                let _ = opt_color_3_or_4(args, "color", "armature_pose")?;
                let _ = require_vec3(args, "location")?;
                let _ = require_vec3(args, "rotation_deg")?;
            }
            validate_opt_name(args, "name")?;
            if action == "equip_outfit" {
                validate_equip_outfit(args, &mut params, cfg)?;
            }
            if action == "set_pose" {
                opt_bool(args, "auto_key")?;
            }
            if action == "keyframe_pose" {
                normalize_interpolation(&mut params)?;
                let _ = opt_i64_range(args, "frame", -1_048_574, 1_048_574, "armature_pose")?;
            }
            if action == "project_joints_2d" {
                let _ = opt_i64_range(args, "frame", -1_048_574, 1_048_574, "armature_pose")?;
            }
            let project_format = if action == "project_joints_2d" {
                opt_enum(args, "format", OPENPOSE_FORMATS)?
                    .unwrap_or("COCO18")
                    .to_string()
            } else {
                String::new()
            };
            let mut validated_out =
                validate_and_rewrite_path(&mut params, "output_path", cfg, PathAccess::Write)?;
            if action == "project_joints_2d" {
                if let Some(path) = &validated_out {
                    require_png_extension(path, "armature_pose.output_path")?;
                }
            }
            let want_image = opt_bool(args, "return_image")?.unwrap_or(false);
            if action == "project_joints_2d" && want_image && validated_out.is_none() {
                // K6 (C08): never share a fixed preview file between calls.
                let p = unique_openpose_preview(&cfg.default_output_root());
                validated_out = Some(validate_path(&p, &cfg.allowed_roots, PathAccess::Write)?);
            }
            let post_process = if action == "project_joints_2d" {
                PostProcessHint::OpenPoseProject {
                    output_path: validated_out,
                    return_image: want_image,
                    format: project_format,
                }
            } else {
                PostProcessHint::None
            };
            let arm_timeout = if action == "equip_outfit" { 120_000 } else { 45_000 };
            Ok(validated(tool, params, arm_timeout, post_process))
        }
        "camera_timeline" => {
            let action = require_action(
                args,
                "camera_timeline",
                "Invalid",
                &[
                    "aim_camera", "frame_shot", "animate_camera", "cut_manage", "background_image",
                    "set_keyframe", "delete_keyframe", "list_keyframes", "set_timeline",
                ],
            )?;
            opt_bool(args, "use_dof")?;
            let _ = opt_enum(args, "shot_size", &["full", "medium", "close_up"])?;
            let _ = opt_enum(args, "easing", &["LINEAR", "EASE_IN_OUT"])?;
            let _ = opt_i64_range(args, "fps", 1, 240, "camera_timeline")?;
            if action == "aim_camera" {
                require_vec3(args, "target")?
                    .ok_or_else(|| invalid("camera_timeline.aim_camera requires 'target'"))?;
            }
            if action == "animate_camera" {
                let _ = require_vec3(args, "target")?;
                for key in ["start_frame", "end_frame", "frame_start", "frame_end"] {
                    let _ = opt_i64_range(args, key, -1_048_574, 1_048_574, "camera_timeline")?;
                }
            }
            if action == "cut_manage" {
                let _ = opt_i64_range(args, "frame", -1_048_574, 1_048_574, "camera_timeline")?;
                for bad_key in ["start_frame", "end_frame", "frame_start", "frame_end"] {
                    if args.get(bad_key).is_some() {
                        return Err(invalid(format!(
                            "camera_timeline.cut_manage uses 'frame', not '{}'",
                            bad_key
                        )));
                    }
                }
            }
            if action == "set_timeline" {
                let _ = opt_i64_range(
                    args,
                    "frame_start",
                    -1_048_574,
                    1_048_574,
                    "camera_timeline",
                )?;
                let _ = opt_i64_range(
                    args,
                    "frame_end",
                    -1_048_574,
                    1_048_574,
                    "camera_timeline",
                )?;
                let _ = opt_i64_range(
                    args,
                    "frame_current",
                    -1_048_574,
                    1_048_574,
                    "camera_timeline",
                )?;
            }
            if matches!(action, "set_keyframe" | "delete_keyframe") {
                let _ = require_str(args, "object_name")?;
                let _ = require_str(args, "data_path")?;
                let _ = require_i64(args, "frame", "camera_timeline")?;
                let _ = opt_i64_range(args, "frame", -1_048_574, 1_048_574, "camera_timeline")?;
            }
            if action == "list_keyframes" {
                let _ = require_str(args, "object_name")?;
            }
            if action == "background_image" {
                validate_and_rewrite_path(&mut params, "filepath", cfg, PathAccess::Read)?;
            }
            if action == "set_keyframe" {
                normalize_interpolation(&mut params)?;
            }
            if let Some(bg) = params.get_mut("background_image") {
                if !bg.is_object() {
                    return Err(invalid("'background_image' must be an object"));
                }
                validate_and_rewrite_path(bg, "filepath", cfg, PathAccess::Read)?;
            }
            Ok(validated(tool, params, 30_000, PostProcessHint::None))
        }
        "render_capture" => {
            let mode = require_enum(
                args,
                "mode",
                &[
                    "camera", "quad_view", "storyboard", "mock_video", "sequence", "job_status",
                    "job_cancel", "job_force_release",
                ],
                "Invalid render_capture mode",
            )?;
            opt_bools(
                args,
                &["return_image", "force", "auto_in_frame_characters"],
            )?;
            let _ = opt_enum(
                args,
                "engine",
                &["BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"],
            )?;
            let _ = opt_f64_range(args, "ttl_seconds", 0.0, f64::MAX, "render_capture")?;
            let _ = opt_i64_range(args, "samples", 1, i64::MAX, "render_capture")?;
            let _ = opt_i64_range(args, "stamp_font_size", 4, 256, "render_capture")?;
            validate_depth_range(args)?;
            let render_timeout = opt_timeout_ms(args, 180_000, 600_000)?;

            if let Some(raw) = args.get("passes") {
                let arr = raw
                    .as_array()
                    .ok_or_else(|| invalid("'passes' must be an array of strings"))?;
                for p in arr {
                    let ps = p.as_str().ok_or_else(|| {
                        McpError::new(ErrorCode::InvalidParams, "passes entries must be strings")
                    })?;
                    if !matches!(
                        ps,
                        "beauty"
                            | "depth"
                            | "lineart"
                            | "normal"
                            | "clay"
                            | "silhouette_mask"
                            | "openpose"
                    ) {
                        return Err(McpError::new(
                            ErrorCode::InvalidParams,
                            format!("Unknown render pass '{}'", ps),
                        ));
                    }
                }
            }

            let _ = opt_enum(args, "mask_mode", &["auto", "object", "asset"])?;

            let return_image = opt_bool(args, "return_image")?
                .unwrap_or(matches!(mode, "camera" | "quad_view" | "storyboard"));

            // K11 (B12): enum guards run before any output folder is created or render starts.
            opt_enum(args, "lineart_style", LINEART_STYLES)?;
            opt_enum(args, "openpose_format", OPENPOSE_FORMATS)?;
            // K5: job_id (optional) targets a specific job for job_cancel/job_status.
            opt_string(args, "job_id")?;
            let _ = require_vec3(args, "target")?;
            let storyboard_cols = if mode == "storyboard" {
                if let Some(cuts) = args.get("cuts") {
                    let arr = cuts
                        .as_array()
                        .ok_or_else(|| invalid("'cuts' must be an array"))?;
                    for (i, cut) in arr.iter().enumerate() {
                        let obj = cut.as_object().ok_or_else(|| {
                            invalid(format!("cuts[{}] must be an object", i))
                        })?;
                        if let Some(f) = obj.get("frame") {
                            if !(f.is_i64() || f.is_u64()) {
                                return Err(invalid(format!(
                                    "cuts[{}].frame must be an integer",
                                    i
                                )));
                            }
                        }
                        for key in ["camera", "camera_name"] {
                            if let Some(v) = obj.get(key) {
                                if !v.is_string() {
                                    return Err(invalid(format!(
                                        "cuts[{}].{} must be a string",
                                        i, key
                                    )));
                                }
                            }
                        }
                    }
                }
                Some(storyboard_columns(args)?)
            } else {
                None
            };

            let post_process = if matches!(
                mode,
                "camera" | "quad_view" | "storyboard" | "mock_video" | "sequence"
            ) {
                let output_dir = match validate_and_rewrite_path(
                    &mut params,
                    "output_dir",
                    cfg,
                    PathAccess::Write,
                )? {
                    Some(p) => p,
                    None => {
                        let p = unique_render_subdir(&cfg.default_output_root());
                        let validated = validate_path(&p, &cfg.allowed_roots, PathAccess::Write)?;
                        params.as_object_mut().unwrap().insert(
                            "output_dir".to_string(),
                            Value::String(validated.to_string_lossy().into_owned()),
                        );
                        validated
                    }
                };
                if mode == "quad_view" {
                    let p = output_dir.join("quad_view.png");
                    require_png_extension(&p, "render_capture.quad_view.output_path")?;
                    PostProcessHint::QuadView {
                        output_path: p,
                        return_image,
                    }
                } else if mode == "storyboard" {
                    let columns = storyboard_cols.unwrap_or(3);
                    let p = output_dir.join("storyboard.png");
                    require_png_extension(&p, "render_capture.storyboard.output_path")?;
                    PostProcessHint::Storyboard {
                        output_path: p,
                        columns,
                        return_image,
                    }
                } else if mode == "mock_video" {
                    PostProcessHint::None
                } else {
                    PostProcessHint::CameraOrSequence { return_image }
                }
            } else {
                PostProcessHint::None
            };

            Ok(validated(tool, params, render_timeout, post_process))
        }
        "vse_edit" => {
            validate_vse_edit(args, &mut params, cfg)?;
            let vse_timeout_ms = opt_timeout_ms(args, 600_000, 600_000)?;
            Ok(validated(tool, params, vse_timeout_ms, PostProcessHint::None))
        }
        "execute_bpy" => {
            let _ = require_str(args, "code")?;
            let py_timeout_ms = opt_timeout_ms(args, 30_000, 600_000)?;
            if let Some(obj) = params.as_object_mut() {
                obj.insert("timeout_ms".to_string(), Value::from(py_timeout_ms));
            }
            Ok(validated(tool, params, py_timeout_ms.saturating_add(3_000), PostProcessHint::None))
        }
        _ => Err(McpError::new(
            ErrorCode::NotFound,
            format!("Unknown MCP tool '{}'", tool),
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_config() -> Config {
        let mut cfg = Config::from_lookup(|_| None);
        let root = std::env::temp_dir().join("mcp_schema_test_root");
        let _ = std::fs::create_dir_all(&root);
        cfg.allowed_roots = vec![root.clone(), cfg.default_render_dir.clone()];
        cfg
    }

    #[test]
    fn test_all_15_schemas_are_flat_objects() {
        let defs = tool_definitions();
        assert_eq!(defs.len(), 15);
        let expected_names = [
            "blender_session",
            "scene_read",
            "scene_manage",
            "object_create",
            "object_read",
            "object_update",
            "object_delete",
            "collection_crud",
            "material_crud",
            "modifier_crud",
            "armature_pose",
            "camera_timeline",
            "render_capture",
            "vse_edit",
            "execute_bpy",
        ];
        for name in expected_names {
            let found = defs
                .iter()
                .find(|d| d["name"].as_str() == Some(name))
                .unwrap_or_else(|| panic!("missing tool definition: {}", name));
            let schema = &found["inputSchema"];
            assert_eq!(schema["type"], "object");
            assert_eq!(schema["additionalProperties"], false);
            assert!(schema.get("oneOf").is_none());
            assert!(schema.get("anyOf").is_none());
            assert!(schema.get("allOf").is_none());
        }
    }

    #[test]
    fn test_strict_unknown_and_phantom_parameters_rejected() {
        let cfg = test_config();
        let bad_cases = [
            ("scene_read", json!({"action": "summary"})),
            ("scene_read", json!({"include_lights": true})),
            ("object_create", json!({"kind": "MESH", "locaton": [1, 2, 3]})),
            ("object_read", json!({"name": "Cube", "include_modifiers": true})),
            ("object_read", json!({"name": "Cube", "include_materials": true})),
            ("object_delete", json!({"name": "Cube", "hierarchy": true})),
            ("object_delete", json!({"name": "Cube", "purge_data": true})),
            ("vse_edit", json!({"action": "timeline", "bogus_flag": 1})),
        ];
        for (tool, args) in bad_cases {
            let err = validate_tool_call(tool, &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
            assert!(
                err.message.contains("Unknown parameter"),
                "expected Unknown parameter error for {} {}, got: {}",
                tool,
                args,
                err.message
            );
        }
    }

    #[test]
    fn test_phase1_required_fields_and_invalid_params() {
        let cfg = test_config();
        let err = validate_tool_call("scene_manage", &json!({}), &cfg).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);

        let text_err = validate_tool_call(
            "object_create",
            &json!({"kind": "TEXT", "name": "BadText"}),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(text_err.code, ErrorCode::InvalidParams);

        let bad_path = validate_tool_call(
            "scene_manage",
            &json!({"action": "open_file", "filepath": "../escape.blend"}),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(bad_path.code, ErrorCode::InvalidParams);
    }

    #[test]
    fn test_material_crud_uv_scale_validation() {
        let cfg = test_config();
        let ok = validate_tool_call(
            "material_crud",
            &json!({"action": "create", "name": "Tiled", "uv_scale": [8.0, 40.0]}),
            &cfg,
        );
        assert!(ok.is_ok(), "valid uv_scale rejected: {:?}", ok);
        for bad in [
            json!([2.0]),
            json!([0.0, 2.0]),
            json!([-1.0, 2.0]),
            json!(["a", 2.0]),
            json!(2.0),
        ] {
            let err = validate_tool_call(
                "material_crud",
                &json!({"action": "create", "name": "BadTiled", "uv_scale": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "uv_scale {:?}", bad);
        }
    }

    #[test]
    fn test_world_sky_grid_subdivisions_and_fabric_material_validation() {
        let cfg = test_config();
        let tools = tool_definitions();
        let props = |name: &str| {
            tools.iter().find(|t| t["name"] == name).unwrap()["inputSchema"]["properties"].clone()
        };
        let sm = props("scene_manage");
        for k in [
            "world_sky",
            "sky_type",
            "sun_elevation_deg",
            "sun_rotation_deg",
            "world_color",
            "world_strength",
            "view_transform",
            "look",
            "exposure",
        ] {
            assert!(sm.get(k).is_some(), "scene_manage missing {}", k);
        }
        assert_eq!(
            sm["sky_type"]["enum"],
            json!(["SINGLE_SCATTERING", "MULTIPLE_SCATTERING", "PREETHAM", "HOSEK_WILKIE"])
        );
        let oc = props("object_create");
        assert!(oc.get("subdivisions").is_some());
        let mc = props("material_crud");
        for k in ["sheen", "sheen_roughness", "bump_texture", "bump_strength", "bump_distance"] {
            assert!(mc.get(k).is_some(), "material_crud missing {}", k);
        }

        for valid in [
            json!({"action": "update_settings", "world_sky": true, "sky_type": "MULTIPLE_SCATTERING", "sun_elevation_deg": 27.0, "sun_rotation_deg": 140.0, "world_strength": 0.8}),
            json!({"action": "update_settings", "world_color": [0.2, 0.3, 0.5], "world_strength": 1.2}),
            json!({"action": "update_settings", "view_transform": "AgX", "look": "AgX - Punchy", "exposure": 0.4}),
        ] {
            let ok = validate_tool_call("scene_manage", &valid, &cfg);
            assert!(ok.is_ok(), "valid update_settings rejected: {:?}", ok);
        }
        for bad in [
            json!({"action": "update_settings", "world_sky": "yes"}),
            json!({"action": "update_settings", "sky_type": "NOPE"}),
            json!({"action": "update_settings", "sun_elevation_deg": 91}),
            json!({"action": "update_settings", "sun_rotation_deg": 361}),
            json!({"action": "update_settings", "world_strength": -1}),
            json!({"action": "update_settings", "world_color": [0.2, 0.3]}),
            json!({"action": "update_settings", "world_color": [0.2, 0.3, 1.5]}),
            json!({"action": "update_settings", "hdri_strength": -2}),
            json!({"action": "update_settings", "view_transform": 1}),
            json!({"action": "update_settings", "look": 1}),
            json!({"action": "update_settings", "exposure": 11}),
        ] {
            let err = validate_tool_call("scene_manage", &bad, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "bad scene_manage {:?}", bad);
        }

        let ok = validate_tool_call(
            "object_create",
            &json!({"kind": "MESH", "primitive": "GRID", "subdivisions": [120, 60]}),
            &cfg,
        );
        assert!(ok.is_ok(), "valid subdivisions rejected: {:?}", ok);
        for bad in [
            json!([1, 60]),
            json!([120]),
            json!([120, 60, 2]),
            json!([120, "x"]),
            json!([1001, 10]),
        ] {
            let err = validate_tool_call(
                "object_create",
                &json!({"kind": "MESH", "primitive": "GRID", "subdivisions": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "subdivisions {:?}", bad);
        }

        let weave = std::env::temp_dir()
            .join("mcp_schema_test_root")
            .join("weave.png");
        let ok = validate_tool_call(
            "material_crud",
            &json!({"action": "create", "name": "FlagFabric", "sheen": 0.08, "sheen_roughness": 0.85, "bump_texture": weave.to_string_lossy(), "bump_strength": 0.4, "bump_distance": 0.02}),
            &cfg,
        );
        assert!(ok.is_ok(), "valid fabric material rejected: {:?}", ok);
        for bad in [
            json!({"sheen": -0.1}),
            json!({"sheen": 1.1}),
            json!({"sheen_roughness": "x"}),
            json!({"bump_strength": 2}),
            json!({"bump_distance": 11}),
        ] {
            let mut args = json!({"action": "create", "name": "BadFabric"});
            for (k, v) in bad.as_object().unwrap() {
                args[k] = v.clone();
            }
            let err = validate_tool_call("material_crud", &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "bad material {:?}", bad);
        }
    }

    #[test]
    fn test_phase2_actions_and_passes_are_accepted() {
        let cfg = test_config();
        let ref_img = std::env::temp_dir()
            .join("mcp_schema_test_root")
            .join("ref.png");
        let valid_cases = vec![
            (
                "camera_timeline",
                json!({"action": "cut_manage", "op": "create", "cut_name": "Cut1", "frame": 1, "camera_name": "CamA"}),
            ),
            (
                "camera_timeline",
                json!({"action": "animate_camera", "camera_name": "CamA", "motion": "orbit", "start_frame": 1, "end_frame": 24, "angle_deg": 45.0, "handheld_strength": 0.2}),
            ),
            (
                "camera_timeline",
                json!({"action": "frame_shot", "camera_name": "CamA", "target_object": "Cube", "background_image": {"filepath": ref_img.to_string_lossy(), "alpha": 0.5, "display_depth": "BACK", "frame_method": "FIT"}}),
            ),
            (
                "camera_timeline",
                json!({"action": "background_image", "camera_name": "CamA", "filepath": ref_img.to_string_lossy()}),
            ),
            (
                "armature_pose",
                json!({"action": "keyframe_pose", "armature_name": "Hero_Rig", "frame": 1}),
            ),
            (
                "render_capture",
                json!({"mode": "storyboard", "columns": 3, "stamp_font_size": 20, "note": "씬1"}),
            ),
            (
                "render_capture",
                json!({"mode": "mock_video", "frame_start": 1, "frame_end": 12, "chunk_frames": 4, "engine": "BLENDER_WORKBENCH"}),
            ),
            (
                "render_capture",
                json!({"mode": "camera", "passes": ["lineart", "normal", "clay", "silhouette_mask"], "mask_mode": "auto", "auto_in_frame_characters": false}),
            ),
            (
                "camera_timeline",
                json!({"action": "animate_camera", "camera_name": "CamA", "motion": "dolly", "frame_start": 1, "frame_end": 12, "amount": 1.0}),
            ),
            (
                "armature_pose",
                json!({"action": "keyframe_pose", "armature_name": "Hero_Rig", "frame": 1, "bone_names": ["hips"], "interpolation": "LINEAR"}),
            ),
        ];
        for (tool, args) in valid_cases {
            let res = validate_tool_call(tool, &args, &cfg);
            assert!(
                res.is_ok(),
                "expected Phase 2 call valid for {} {:?}, got {:?}",
                tool,
                args,
                res
            );
        }

        let bad_mask_mode = validate_tool_call(
            "render_capture",
            &json!({"mode": "camera", "passes": ["silhouette_mask"], "mask_mode": "bogus"}),
            &cfg,
        );
        assert!(
            bad_mask_mode.is_err(),
            "expected bogus mask_mode to be rejected"
        );

        let tools = tool_definitions();
        let find_props = |name: &str| {
            tools.iter().find(|t| t["name"] == name).unwrap()["inputSchema"]["properties"].clone()
        };
        let arm_p = find_props("armature_pose");
        assert!(arm_p.get("bone_names").is_some());
        assert!(arm_p.get("interpolation").is_some());
        let cam_p = find_props("camera_timeline");
        for k in ["start_frame", "end_frame", "new_name", "value"] {
            assert!(cam_p.get(k).is_some(), "missing camera_timeline prop {}", k);
        }
        let ren_p = find_props("render_capture");
        for k in [
            "chunk_frames",
            "engine",
            "stamp_font_size",
            "note",
            "ttl_seconds",
            "force",
        ] {
            assert!(ren_p.get(k).is_some(), "missing render_capture prop {}", k);
        }
        assert_eq!(
            ren_p["mask_mode"]["enum"],
            json!(["auto", "object", "asset"])
        );

        let bad_bg = validate_tool_call(
            "camera_timeline",
            &json!({"action": "background_image", "camera_name": "CamA", "filepath": "../secret.png"}),
            &cfg,
        );
        assert_eq!(bad_bg.unwrap_err().code, ErrorCode::InvalidParams);
    }

    fn root_dir() -> PathBuf {
        let root = std::env::temp_dir().join("mcp_schema_test_root");
        let _ = std::fs::create_dir_all(&root);
        root
    }

    fn rs(p: &Path) -> String {
        p.to_string_lossy().into_owned()
    }

    #[test]
    fn test_phase3_actions_are_accepted_and_validated() {
        let cfg = test_config();
        let root = root_dir();
        let chair = rs(&root.join("assets").join("PropChair.blend"));

        // --- scene_manage.save_asset_blend ---
        let full = json!({
            "action": "save_asset_blend",
            "collection": "PropChair",
            "filepath": chair,
            "overwrite": false,
            "pivot": "bottom_center",
            "mark_asset": true,
            "asset_description": "Wooden chair",
            "asset_author": "studio",
            "asset_tags": ["furniture", "가구"],
            "asset_catalog_id": "c2962088-ca0d-4975-b01f-4d95a375bc75",
            "compress": true
        });
        let v = validate_tool_call("scene_manage", &full, &cfg).unwrap();
        assert_eq!(v.bridge_command, "scene_manage");
        let full_offset = json!({
            "action": "save_asset_blend",
            "collection": "PropChair",
            "filepath": chair,
            "instance_offset": [0.0, 0.0, 0.0]
        });
        assert!(validate_tool_call("scene_manage", &full_offset, &cfg).is_ok());
        let min = validate_tool_call(
            "scene_manage",
            &json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": chair}),
            &cfg,
        )
        .unwrap();
        assert!(Path::new(min.params["filepath"].as_str().unwrap()).is_absolute());
        assert_eq!(min.params["mark_asset"], true);
        assert_eq!(min.params["compress"], true);
        assert_eq!(min.params["pivot"], "bottom_center");
        // instance_offset overrides pivot: no default pivot is injected next to it.
        let off = validate_tool_call("scene_manage", &full_offset, &cfg).unwrap();
        assert!(off.params.get("pivot").is_none());
        // mark_asset:false without metadata keys is fine.
        assert!(validate_tool_call(
            "scene_manage",
            &json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": chair, "mark_asset": false}),
            &cfg
        )
        .is_ok());

        // --- object_update ---
        assert!(validate_tool_call(
            "object_update",
            &json!({"name": "Hat", "parent_bone": {"armature": "Hero_Rig", "bone": "mixamorig:Head", "join_character_collection": true}}),
            &cfg
        )
        .is_ok());
        let lib = rs(&root.join("ChairHi.blend"));
        let rep = validate_tool_call(
            "object_update",
            &json!({"name": "Chair_PH", "replace_with_collection": "ChairHi", "collection_library": lib, "keep_name": true}),
            &cfg,
        )
        .unwrap();
        assert!(Path::new(rep.params["collection_library"].as_str().unwrap()).is_absolute());
        assert_eq!(rep.timeout_ms, 30_000);
        let rep_default = validate_tool_call(
            "object_update",
            &json!({"name": "Chair_PH", "replace_with_collection": "ChairHi"}),
            &cfg,
        )
        .unwrap();
        assert_eq!(rep_default.params["keep_name"], true);
        let pl = validate_tool_call(
            "object_update",
            &json!({"name": "Chair_Inst", "placements": [
                {"location": [0, 5, 0], "rotation_deg": [0, 0, 90], "scale": [1, 1, 1], "name": "Chair_A"},
                {"location": [2, 5, 0]}
            ]}),
            &cfg,
        )
        .unwrap();
        assert_eq!(pl.params["duplicate_mode"], "LINKED");
        let pl_copy = validate_tool_call(
            "object_update",
            &json!({"name": "Chair_Inst", "duplicate_mode": "COPY", "placements": [{"location": [0, 5, 0]}]}),
            &cfg,
        )
        .unwrap();
        assert_eq!(pl_copy.params["duplicate_mode"], "COPY");
        assert!(validate_tool_call(
            "object_update",
            &json!({"name": "Cube", "location": [1, 2, 3], "auto_key": true}),
            &cfg
        )
        .is_ok());
        assert!(validate_tool_call(
            "object_update",
            &json!({"name": "Cube", "duplicate_mode": "LINKED", "count": 256, "offset_step": [1, 0, 0]}),
            &cfg
        )
        .is_ok());

        // --- armature_pose.equip_outfit ---
        let eo = validate_tool_call(
            "armature_pose",
            &json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "top", "outfit_objects": ["Shirt"]}),
            &cfg,
        )
        .unwrap();
        assert_eq!(eo.timeout_ms, 120_000);
        assert_eq!(eo.params["bind_mode"], "auto");
        assert_eq!(eo.params["max_distance"], 0.5);
        assert_eq!(eo.params["replace_existing"], true);
        let jacket = root.join("Outfit_Jacket.blend");
        let eo_col = validate_tool_call(
            "armature_pose",
            &json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "top",
                    "outfit_collection": "Outfit_Jacket", "filepath": rs(&jacket), "body_name": "Hero_Mesh",
                    "max_distance": 10, "replace_existing": false}),
            &cfg,
        )
        .unwrap();
        let expected =
            crate::config::validate_blend_path(&jacket, &cfg.allowed_roots, PathAccess::Read)
                .unwrap();
        assert_eq!(eo_col.params["filepath"], rs(&expected));
        assert_eq!(eo_col.params["replace_existing"], false);
        for mode in ["auto", "weights", "heat"] {
            assert!(validate_tool_call(
                "armature_pose",
                &json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "top", "outfit_objects": ["Shirt"], "bind_mode": mode}),
                &cfg
            )
            .is_ok());
        }
        assert!(validate_tool_call(
            "armature_pose",
            &json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "hat", "outfit_objects": ["Hat"], "bind_mode": "bone", "bone_name": "head"}),
            &cfg
        )
        .is_ok());
        let sp = validate_tool_call(
            "armature_pose",
            &json!({"action": "set_pose", "armature_name": "Hero_Rig", "bones": {"head": {"rotation_deg": [10, 0, 0]}}, "auto_key": true}),
            &cfg,
        )
        .unwrap();
        assert_eq!(sp.timeout_ms, 45_000);
    }

    #[test]
    fn test_phase3_invalid_params_matrix() {
        let cfg = test_config();
        let root = root_dir();
        let blend = rs(&root.join("PropChair.blend"));
        let txt = rs(&root.join("x.txt"));
        let startup = rs(&root.join("startup.blend"));

        let save = |extra: Value| {
            let mut v =
                json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": blend});
            for (k, val) in extra.as_object().unwrap() {
                if val.is_null() {
                    v.as_object_mut().unwrap().remove(k);
                } else {
                    v[k] = val.clone();
                }
            }
            v
        };
        let tag64 = "a".repeat(64);
        let tags33: Vec<String> = (0..33).map(|i| format!("t{}", i)).collect();
        let mut cases: Vec<(&str, Value, ErrorCode)> = vec![
            (
                "scene_manage",
                save(json!({"collection": null})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"collection": "a b"})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"filepath": null})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"filepath": txt})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"filepath": startup})),
                ErrorCode::Unauthorized,
            ),
            (
                "scene_manage",
                save(json!({"pivot": "center", "instance_offset": [1, 2, 3]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"pivot": "bogus"})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"instance_offset": [1, 2]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"instance_offset": [1, 2, "x"]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"overwrite": "yes"})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"compress": 1})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"mark_asset": "no"})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_tags": [tag64]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_tags": tags33})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_tags": ["  "]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_tags": [1]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_catalog_id": "not-a-uuid"})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_description": "d".repeat(4097)})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"asset_author": "a".repeat(256)})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"mark_asset": false, "asset_tags": ["x"]})),
                ErrorCode::InvalidParams,
            ),
            (
                "scene_manage",
                save(json!({"mark_asset": false, "asset_description": "x"})),
                ErrorCode::InvalidParams,
            ),
            // --- object_update ---
            (
                "object_update",
                json!({"name": "C", "placements": []}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": vec![json!({"location": [0, 0, 0]}); 257]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [{"rotation_deg": [0, 0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [{"location": [0, 0, 0], "scale": [1, 0, 1]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [{"location": [0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [{"location": [0, 0, 0], "name": "A"}, {"location": [1, 0, 0], "name": "A"}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [{"location": [0, 0, 0], "name": "a b"}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "placements": [5]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "duplicate_mode": "NONE", "placements": [{"location": [0, 0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "count": 2, "placements": [{"location": [0, 0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "offset_step": [1, 0, 0], "placements": [{"location": [0, 0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "duplicate_mode": "COPY"}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "apply_transform": true}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "count": 2}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "placements": [{"location": [0, 0, 0]}]}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "a b"}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "collection_library": blend}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "collection_library": txt}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "collection_library": startup}),
                ErrorCode::Unauthorized,
            ),
            (
                "object_update",
                json!({"name": "C", "replace_with_collection": "ChairHi", "keep_name": "yes"}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "parent_bone": "head"}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "parent_bone": {"armature": "Rig"}}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "parent_bone": {"bone": "head"}}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "parent_bone": {"armature": "Rig", "bone": "b".repeat(64)}}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "parent_bone": {"armature": "Rig", "bone": "head", "join_character_collection": "yes"}}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "duplicate_mode": "BOGUS"}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "duplicate_mode": "COPY", "count": 0}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "duplicate_mode": "COPY", "count": 257}),
                ErrorCode::InvalidParams,
            ),
            (
                "object_update",
                json!({"name": "C", "auto_key": "yes"}),
                ErrorCode::InvalidParams,
            ),
        ];

        let eq = |extra: Value| {
            let mut v = json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "top", "outfit_objects": ["Shirt"]});
            for (k, val) in extra.as_object().unwrap() {
                if val.is_null() {
                    v.as_object_mut().unwrap().remove(k);
                } else {
                    v[k] = val.clone();
                }
            }
            v
        };
        cases.extend(vec![
            (
                "armature_pose",
                eq(json!({"slot": null})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"slot": "a b"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"armature_name": null})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_collection": "Outfit"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": null})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": []})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": [""]})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": vec!["S"; 65]})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"filepath": blend})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": null, "outfit_collection": "O", "filepath": txt})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": null, "outfit_collection": "a b"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"bind_mode": "bone"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"bind_mode": "bogus"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"bone_name": "head", "bind_mode": "auto"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"bone_name": "head"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"bind_mode": "bone", "bone_name": "b".repeat(64)})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"max_distance": 0})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"max_distance": 11})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"max_distance": "far"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"replace_existing": "yes"})),
                ErrorCode::InvalidParams,
            ),
            (
                "armature_pose",
                eq(json!({"link": true})),
                ErrorCode::Unsupported,
            ),
            (
                "armature_pose",
                eq(json!({"outfit_objects": null, "outfit_collection": "O", "filepath": startup})),
                ErrorCode::Unauthorized,
            ),
            (
                "armature_pose",
                json!({"action": "set_pose", "armature_name": "Hero_Rig", "auto_key": "yes"}),
                ErrorCode::InvalidParams,
            ),
            // --- D5 regression: every .blend action goes through the .blend guard ---
            (
                "object_update",
                json!({"name": "Cam", "background_image": {"filepath": "x.png"}}),
                ErrorCode::Unsupported,
            ),
        ]);
        for action in [
            "open_file",
            "save_file",
            "list_blend_contents",
            "append_blend",
            "link_blend",
        ] {
            cases.push((
                "scene_manage",
                json!({"action": action, "filepath": txt}),
                ErrorCode::InvalidParams,
            ));
            cases.push((
                "scene_manage",
                json!({"action": action, "filepath": startup}),
                ErrorCode::Unauthorized,
            ));
        }

        // Embedded NUL / control chars must be rejected on every .blend path parameter.
        let nul = rs(&root.join("a.txt\u{0}.blend"));
        for action in [
            "open_file",
            "save_file",
            "list_blend_contents",
            "append_blend",
            "link_blend",
        ] {
            cases.push((
                "scene_manage",
                json!({"action": action, "filepath": nul}),
                ErrorCode::InvalidParams,
            ));
        }
        cases.push((
            "scene_manage",
            save(json!({"filepath": nul})),
            ErrorCode::InvalidParams,
        ));
        cases.push((
            "armature_pose",
            eq(json!({"outfit_objects": null, "outfit_collection": "O", "filepath": nul})),
            ErrorCode::InvalidParams,
        ));
        cases.push((
            "object_update",
            json!({"name": "C", "replace_with_collection": "ChairHi", "collection_library": nul}),
            ErrorCode::InvalidParams,
        ));

        for (tool, args, code) in cases {
            let err = validate_tool_call(tool, &args, &cfg)
                .map(|_| ())
                .expect_err(&format!(
                    "expected {:?} for {} {}",
                    code,
                    tool,
                    args.to_string().chars().take(300).collect::<String>()
                ));
            assert_eq!(
                err.code,
                code,
                "wrong code for {} {} -> {:?}",
                tool,
                args.to_string().chars().take(300).collect::<String>(),
                err
            );
        }

        // equip_outfit with both sources and with neither.
        let both = eq(json!({"outfit_collection": "O"}));
        assert_eq!(
            validate_tool_call("armature_pose", &both, &cfg)
                .unwrap_err()
                .code,
            ErrorCode::InvalidParams
        );
    }

    #[test]
    fn test_object_update_background_image_redirects_to_camera_timeline() {
        let cfg = test_config();
        let err = validate_tool_call(
            "object_update",
            &json!({"name": "Cam", "background_image": {"filepath": "ref.png"}}),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unsupported);
        assert!(err.message.contains("camera_timeline"), "{}", err.message);
    }

    #[test]
    fn test_phase3_schema_properties_present_and_flat() {
        let tools = tool_definitions();
        assert_eq!(tools.len(), 15);
        for t in &tools {
            let s = &t["inputSchema"];
            assert_eq!(s["type"], "object");
            for k in ["oneOf", "anyOf", "allOf"] {
                assert!(s.get(k).is_none(), "{} has top-level {}", t["name"], k);
            }
        }
        let props = |name: &str| {
            tools.iter().find(|t| t["name"] == name).unwrap()["inputSchema"]["properties"].clone()
        };
        let sm = props("scene_manage");
        for k in [
            "collection",
            "overwrite",
            "pivot",
            "instance_offset",
            "mark_asset",
            "asset_description",
            "asset_author",
            "asset_tags",
            "asset_catalog_id",
            "compress",
        ] {
            assert!(sm.get(k).is_some(), "scene_manage missing {}", k);
        }
        assert_eq!(
            sm["pivot"]["enum"],
            json!(["bottom_center", "center", "origin", "keep"])
        );
        let ou = props("object_update");
        for k in [
            "parent_bone",
            "placements",
            "replace_with_collection",
            "collection_library",
            "keep_name",
            "auto_key",
        ] {
            assert!(ou.get(k).is_some(), "object_update missing {}", k);
        }
        assert!(ou.get("background_image").is_none());
        let ap = props("armature_pose");
        for k in [
            "outfit_objects",
            "outfit_collection",
            "filepath",
            "slot",
            "bind_mode",
            "body_name",
            "max_distance",
            "replace_existing",
            "auto_key",
        ] {
            assert!(ap.get(k).is_some(), "armature_pose missing {}", k);
        }
        assert_eq!(
            ap["bind_mode"]["enum"],
            json!(["auto", "weights", "heat", "bone"])
        );
    }

    #[test]
    fn test_phase3_helper_validators() {
        assert!(is_uuid("c2962088-ca0d-4975-b01f-4d95a375bc75"));
        assert!(is_uuid("C2962088-CA0D-4975-B01F-4D95A375BC75"));
        assert!(!is_uuid("c2962088ca0d4975b01f4d95a375bc75"));
        assert!(!is_uuid("c2962088-ca0d-4975-b01f-4d95a375bc7"));
        assert!(!is_uuid("c2962088-ca0d-4975-b01f-4d95a375bc7g"));
        assert!(!is_uuid("not-a-uuid"));
        assert!(!is_uuid("c2962088-ca0d-4975-b01f-4d95a375bc75\n"));
        assert!(utf8_len_ok("가나", 6));
        assert!(!utf8_len_ok("가나", 5));
        assert_eq!(
            require_vec3(&json!({"v": [1, 2.5, -3]}), "v").unwrap(),
            Some([1.0, 2.5, -3.0])
        );
        assert_eq!(require_vec3(&json!({}), "v").unwrap(), None);
        assert!(require_vec3(&json!({"v": [1, 2]}), "v").is_err());
        assert!(require_vec3(&json!({"v": "x"}), "v").is_err());
    }

    #[test]
    fn test_execute_bpy_blocked_when_disabled() {
        let mut cfg = test_config();
        cfg.allow_exec_bpy = false;
        let err =
            validate_tool_call("execute_bpy", &json!({"code": "result = 1"}), &cfg).unwrap_err();
        assert_eq!(err.code, ErrorCode::Unsupported);
    }

    #[test]
    fn test_execute_bpy_clamps_timeout_and_adds_tcp_headroom() {
        let cfg = test_config();
        let capped = validate_tool_call(
            "execute_bpy",
            &json!({"code": "result = 1", "timeout_ms": 9_999_999}),
            &cfg,
        )
        .unwrap();
        assert_eq!(capped.params["timeout_ms"], 600_000);
        assert_eq!(capped.timeout_ms, 603_000);

        let short = validate_tool_call(
            "execute_bpy",
            &json!({"code": "result = 1", "timeout_ms": 5_000}),
            &cfg,
        )
        .unwrap();
        assert_eq!(short.params["timeout_ms"], 5_000);
        assert_eq!(short.timeout_ms, 8_000);
    }

    // ---- Audit F1.1 (A04, B12, C05, K11, K12, C03 schema) ----

    #[test]
    fn test_audit_a04_asset_format_extension_mapping() {
        let cfg = test_config();
        let root = root_dir();
        let ok_cases: Vec<(&str, Option<&str>, &str)> = vec![
            ("x.glb", Some("glb"), "glb"),
            ("x.GLTF", Some("gltf"), "gltf"),
            ("x.fbx", Some("FBX"), "fbx"),
            ("x.obj", Some("obj"), "obj"),
            ("x.glb", None, "glb"),
        ];
        for action in ["import_asset", "export_asset"] {
            for (file, fmt, expected) in &ok_cases {
                let mut args = json!({"action": action, "filepath": rs(&root.join(file))});
                if let Some(f) = fmt {
                    args["format"] = json!(f);
                }
                let res = validate_tool_call("scene_manage", &args, &cfg);
                assert!(res.is_ok(), "{} {} {:?} -> {:?}", action, file, fmt, res);
                assert_eq!(
                    res.unwrap().params["format"],
                    *expected,
                    "{} {} {:?}",
                    action,
                    file,
                    fmt
                );
            }
            let bad_cases: Vec<(&str, Value)> = vec![
                ("test.obj", json!("glb")),
                ("x.gltf", json!("glb")),
                ("x.fbx", json!("usd")),
                ("x.obj", json!(3)),
                ("x.glb", json!("")),
            ];
            for (file, fmt) in bad_cases {
                let args =
                    json!({"action": action, "filepath": rs(&root.join(file)), "format": fmt});
                let err = validate_tool_call("scene_manage", &args, &cfg).unwrap_err();
                assert_eq!(
                    err.code,
                    ErrorCode::InvalidParams,
                    "{} {} {:?}",
                    action,
                    file,
                    args["format"]
                );
            }
        }
    }

    #[test]
    fn test_audit_b12_c05_enum_guards() {
        let cfg = test_config();
        let rc = |extra: Value| {
            let mut a = json!({"mode": "camera", "passes": ["lineart"]});
            for (k, v) in extra.as_object().unwrap() {
                a[k] = v.clone();
            }
            validate_tool_call("render_capture", &a, &cfg)
        };
        assert_eq!(
            rc(json!({"lineart_style": "TYPO"})).unwrap_err().code,
            ErrorCode::InvalidParams
        );
        assert_eq!(
            rc(json!({"lineart_style": "Freestyle"})).unwrap_err().code,
            ErrorCode::InvalidParams
        );
        assert_eq!(
            rc(json!({"lineart_style": 7})).unwrap_err().code,
            ErrorCode::InvalidParams
        );
        assert!(rc(json!({"lineart_style": "freestyle"})).is_ok());
        assert!(rc(json!({"lineart_style": "fast_workbench"})).is_ok());
        assert_eq!(
            rc(json!({"openpose_format": "COCO19"})).unwrap_err().code,
            ErrorCode::InvalidParams
        );
        assert!(rc(json!({"openpose_format": "BODY25"})).is_ok());

        let kp = |interp: Value| {
            validate_tool_call(
                "armature_pose",
                &json!({"action": "keyframe_pose", "armature_name": "Rig", "frame": 1, "interpolation": interp}),
                &cfg,
            )
        };
        assert_eq!(
            kp(json!("INVALID")).unwrap_err().code,
            ErrorCode::InvalidParams
        );
        assert_eq!(kp(json!(1)).unwrap_err().code, ErrorCode::InvalidParams);
        assert_eq!(
            kp(json!("linear")).unwrap().params["interpolation"],
            "LINEAR"
        );
        assert_eq!(
            kp(json!("BEZIER")).unwrap().params["interpolation"],
            "BEZIER"
        );

        let pj = |fmt: &str| {
            validate_tool_call(
                "armature_pose",
                &json!({"action": "project_joints_2d", "armature_name": "Rig", "format": fmt}),
                &cfg,
            )
        };
        assert_eq!(pj("BODY26").unwrap_err().code, ErrorCode::InvalidParams);
        assert!(pj("BODY25").is_ok());

        let ck = |interp: &str| {
            validate_tool_call(
                "camera_timeline",
                &json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1, "interpolation": interp}),
                &cfg,
            )
        };
        assert_eq!(ck("SPLINE").unwrap_err().code, ErrorCode::InvalidParams);
        assert_eq!(ck("constant").unwrap().params["interpolation"], "CONSTANT");
    }

    #[test]
    fn test_audit_storyboard_columns_guard() {
        let cfg = test_config();
        let sb = |cols: Option<Value>| {
            let mut a = json!({"mode": "storyboard"});
            if let Some(c) = cols {
                a["columns"] = c;
            }
            validate_tool_call("render_capture", &a, &cfg)
        };
        for bad in [
            json!(0),
            json!(-1),
            json!(257),
            json!(4294967296u64),
            json!(2.5),
            json!("3"),
            json!(null),
        ] {
            let err = sb(Some(bad.clone())).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "columns {:?}", bad);
        }
        for (good, expected) in [(1u32, 1u32), (3, 3), (256, 256)] {
            match sb(Some(json!(good))).unwrap().post_process {
                PostProcessHint::Storyboard { columns, .. } => assert_eq!(columns, expected),
                other => panic!("unexpected hint {:?}", other),
            }
        }
        match sb(None).unwrap().post_process {
            PostProcessHint::Storyboard { columns, .. } => assert_eq!(columns, 3),
            other => panic!("unexpected hint {:?}", other),
        }
    }

    #[test]
    fn test_audit_c03_job_cancel_accepts_job_id() {
        let cfg = test_config();
        let ok = validate_tool_call(
            "render_capture",
            &json!({"mode": "job_cancel", "job_id": "job_1_1"}),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["job_id"], "job_1_1");
        let err = validate_tool_call(
            "render_capture",
            &json!({"mode": "job_cancel", "job_id": 5}),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);

        let tools = tool_definitions();
        let rc = tools
            .iter()
            .find(|t| t["name"] == "render_capture")
            .unwrap();
        assert_eq!(rc["inputSchema"]["properties"]["job_id"]["type"], "string");
        for k in ["oneOf", "anyOf", "allOf"] {
            assert!(rc["inputSchema"].get(k).is_none());
        }
        let desc = rc["description"].as_str().unwrap();
        assert!(
            desc.contains("job_cancel"),
            "cancel ownership policy must be documented: {}",
            desc
        );
    }

    #[test]
    fn test_audit_c07_background_image_must_be_object() {
        let cfg = test_config();
        for bg in [json!("not-a-dict"), json!(null), json!(5), json!(["x"])] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({
                    "action": "frame_shot", "camera_name": "Cam",
                    "target_object": "Cube", "background_image": bg
                }),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(
                err.code,
                ErrorCode::InvalidParams,
                "background_image {:?}",
                bg
            );
        }
    }

    #[test]
    fn test_audit_c08_narrow_roots_confine_default_preview() {
        let mut cfg = test_config();
        let narrow = root_dir().join("narrow_only");
        std::fs::create_dir_all(&narrow).unwrap();
        cfg.allowed_roots = vec![narrow.clone()];
        let confined = validate_tool_call(
            "armature_pose",
            &json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": true}),
            &cfg,
        )
        .unwrap();
        match confined.post_process {
            PostProcessHint::OpenPoseProject {
                output_path: Some(p),
                ..
            } => {
                assert!(
                    p.starts_with(narrow.join("blender_mcp_renders")),
                    "{:?}",
                    p
                );
                assert!(validate_path(&p, &cfg.allowed_roots, PathAccess::Write).is_ok());
            }
            other => panic!("unexpected {:?}", other),
        }

        let explicit = rs(&narrow.join("preview.png"));
        let ok = validate_tool_call(
            "armature_pose",
            &json!({
                "action": "project_joints_2d", "armature_name": "Rig",
                "return_image": true, "output_path": explicit
            }),
            &cfg,
        )
        .unwrap();
        match ok.post_process {
            PostProcessHint::OpenPoseProject {
                output_path: Some(p),
                ..
            } => {
                assert_eq!(p.file_name().unwrap(), "preview.png")
            }
            other => panic!("unexpected {:?}", other),
        }
    }

    #[test]
    fn test_audit_c08_project_joints_default_output_is_unique() {
        let cfg = test_config();
        let call = |args: Value| {
            validate_tool_call("armature_pose", &args, &cfg)
                .unwrap()
                .post_process
        };
        let args =
            json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": true});
        let mut paths = Vec::new();
        for _ in 0..2 {
            match call(args.clone()) {
                PostProcessHint::OpenPoseProject {
                    output_path: Some(p),
                    ..
                } => paths.push(p),
                other => panic!("expected generated output_path, got {:?}", other),
            }
        }
        assert_ne!(
            paths[0], paths[1],
            "each call must get its own preview file"
        );
        for p in &paths {
            assert!(p.starts_with(&cfg.default_render_dir), "{:?}", p);
            let name = p.file_name().unwrap().to_string_lossy().into_owned();
            assert!(
                name.starts_with("openpose_preview_") && name.ends_with(".png"),
                "{}",
                name
            );
            assert_ne!(name, "openpose_preview.png");
        }
        match call(
            json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": false}),
        ) {
            PostProcessHint::OpenPoseProject { output_path, .. } => assert!(output_path.is_none()),
            other => panic!("unexpected {:?}", other),
        }
        let explicit = rs(&root_dir().join("mine.png"));
        match call(
            json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": true, "output_path": explicit}),
        ) {
            PostProcessHint::OpenPoseProject {
                output_path: Some(p),
                ..
            } => {
                assert_eq!(p.file_name().unwrap(), "mine.png")
            }
            other => panic!("unexpected {:?}", other),
        }
    }

    // ---- VSE edit schema and validation ----

    fn vse_root() -> PathBuf {
        let root = root_dir().join("vse");
        std::fs::create_dir_all(&root).unwrap();
        for name in [
            "clip.mp4",
            "frame_0001.png",
            "frame_0002.png",
            "music.wav",
            "sfx.wav",
            "font.ttf",
        ] {
            std::fs::write(root.join(name), b"x").unwrap();
        }
        root
    }

    fn vse_call(args: Value, cfg: &Config) -> Result<ValidatedCall, McpError> {
        validate_tool_call("vse_edit", &args, cfg)
    }

    #[test]
    fn test_vse_setup_and_timeline_are_validated() {
        let cfg = test_config();
        let v = vse_call(json!({"action": "timeline"}), &cfg).unwrap();
        assert_eq!(v.bridge_command, "vse_edit");
        assert_eq!(v.timeout_ms, 600_000);
        let v = vse_call(
            json!({"action": "setup", "scene_name": "VSE_Edit", "fps": 24, "fps_base": 1.001, "resolution_x": 960, "resolution_y": 540, "frame_start": 1, "frame_end": 96, "reset": true}),
            &cfg,
        )
        .unwrap();
        assert_eq!(v.params["fps"], 24);
        assert_eq!(v.params["fps_base"], 1.001);

        for bad in [
            json!({"action": "setup", "fps": 0}),
            json!({"action": "setup", "fps": 241}),
            json!({"action": "setup", "fps_base": 0}),
            json!({"action": "setup", "fps_base": 101}),
            json!({"action": "setup", "resolution_x": 8}),
            json!({"action": "setup", "resolution_x": 8000}),
            json!({"action": "setup", "frame_start": 10, "frame_end": 5}),
            json!({"action": "setup", "scene_name": "bad name"}),
            json!({"action": "setup", "scene_name": "../x"}),
            json!({"action": "nope"}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
    }

    #[test]
    fn test_vse_add_media_rewrites_paths_and_rejects_bad_ranges() {
        let cfg = test_config();
        let root = vse_root();
        let ok = vse_call(
            json!({
                "action": "add_media",
                "items": [
                    {"filepath": rs(&root.join("clip.mp4")), "name": "Clip_A", "channel": 1, "timeline_start": 1, "source_start_frame": 0, "source_end_frame": 18, "fit": "FIT"},
                    {"filepath": rs(&root.join("frame_0001.png")), "name": "Shot_A", "kind": "image_sequence", "frame_count": 2, "channel": 2, "fade_in_frames": 4}
                ]
            }),
            &cfg,
        )
        .unwrap();
        let items = ok.params["items"].as_array().unwrap();
        assert_eq!(items[0]["kind"], "movie");
        assert_eq!(items[1]["kind"], "image_sequence");
        assert!(Path::new(items[0]["filepath"].as_str().unwrap()).is_absolute());

        let outside = rs(&std::env::temp_dir().join("outside.mp4"));
        for bad in [
            json!({"action": "add_media", "items": []}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "source_start_frame": 20, "source_end_frame": 10}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "channel": 0}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "channel": 129}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "fit": "SQUASH"}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "timeline_start": 0}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("font.ttf"))}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "kind": "image_sequence"}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("clip.mp4")), "scale_x": 0.0}]}),
            json!({"action": "add_media", "items": [{"filepath": outside}]}),
            json!({"action": "add_media", "items": [{"filepath": "../clip.mp4"}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("evil.py"))}]}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
    }

    #[test]
    fn test_vse_subtitle_audio_transition_color_validation() {
        let cfg = test_config();
        let root = vse_root();
        let ok = vse_call(
            json!({
                "action": "subtitle",
                "items": [{"text": "카메라 전환 시연\n두 번째 줄", "name": "Sub_01", "channel": 4, "timeline_start": 1, "duration_frames": 24, "font": "malgun", "font_size": 36, "location_x": 0.5, "location_y": 0.12, "anchor_x": "CENTER", "anchor_y": "BOTTOM", "box": true, "box_color": [0.0, 0.0, 0.0, 0.6], "box_margin": 0.02, "color": [1.0, 1.0, 1.0]}]
            }),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["items"][0]["font"], "malgun");
        for token in [
            "default",
            "sans",
            "serif",
            "mono",
            "noto",
            "apple_gothic",
            "malgun",
            "malgunbd",
            "gulim",
            "batang",
            "dotum",
        ] {
            let accepted = vse_call(
                json!({"action": "subtitle", "items": [{"text": "x", "font": token}]}),
                &cfg,
            )
            .unwrap();
            assert_eq!(accepted.params["items"][0]["font"], token);
        }
        let font_path = vse_call(
            json!({"action": "subtitle", "items": [{"text": "x", "font": rs(&root.join("font.ttf"))}]}),
            &cfg,
        )
        .unwrap();
        assert!(Path::new(font_path.params["items"][0]["font"].as_str().unwrap()).is_absolute());
        for bad in [
            json!({"action": "subtitle", "items": [{"text": "   "}]}),
            json!({"action": "subtitle", "items": [{"text": "a\u{1}b"}]}),
            json!({"action": "subtitle", "items": [{"text": "1\n2\n3\n4\n5\n6"}]}),
            json!({"action": "subtitle", "items": [{"text": "x", "font": "comic_sans"}]}),
            json!({"action": "subtitle", "items": [{"text": "x", "font": "../evil.ttf"}]}),
            json!({"action": "subtitle", "items": [{"text": "x", "location_y": 1.2}]}),
            json!({"action": "subtitle", "items": [{"text": "x", "box_color": [0.0, 0.0, 0.0]}]}),
            json!({"action": "subtitle", "items": [{"text": "x", "font_size": 500}]}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }

        let ok = vse_call(
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("music.wav")), "name": "BGM", "channel": 6, "volume": 0.6, "pan": -0.2, "fade_in_frames": 12, "fade_out_frames": 12}]}),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["items"][0]["volume"], 0.6);
        for bad in [
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("music.wav")), "volume": 2.5}]}),
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("music.wav")), "pan": -2.0}]}),
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("clip.mp4"))}]}),
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("music.wav")), "trim_start_seconds": 3, "trim_end_seconds": 2}]}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }

        assert!(vse_call(json!({"action": "transition", "kind": "cross", "from_strip": "A", "to_strip": "B", "overlap_frames": 6}), &cfg).is_ok());
        for bad in [
            json!({"action": "transition", "kind": "cross", "from_strip": "A", "overlap_frames": 6}),
            json!({"action": "transition", "kind": "cross", "from_strip": "A", "to_strip": "B"}),
            json!({"action": "transition", "kind": "fade", "strip_name": "A"}),
            json!({"action": "transition", "kind": "wipe", "strip_name": "A", "fade_in_frames": 4}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
        assert!(vse_call(json!({"action": "transition", "kind": "fade", "strip_name": "A", "fade_in_frames": 6, "fade_out_frames": 6, "audio": true, "video": true}), &cfg).is_ok());

        assert!(vse_call(json!({"action": "color", "all_strips": true, "brightness": 1.05, "saturation": 1.1, "tint": [1.0, 0.95, 0.9], "tint_strength": 0.2}), &cfg).is_ok());
        for bad in [
            json!({"action": "color", "brightness": 1.1}),
            json!({"action": "color", "all_strips": true}),
            json!({"action": "color", "all_strips": true, "tint": [1.0, 0.9]}),
            json!({"action": "color", "all_strips": true, "brightness": 5.0}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
    }

    #[test]
    fn test_vse_subtitle_font_rejects_non_string_and_accepts_uppercase_relative_extensions() {
        let cfg = test_config();
        for font in [json!(null), json!(false), json!(0), json!([]), json!({})] {
            let err = vse_call(
                json!({"action": "subtitle", "items": [{"text": "x", "font": font}]}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "font {:?}", font);
        }
        for bad in ["", "   ", "comic_sans"] {
            let err = vse_call(
                json!({"action": "subtitle", "items": [{"text": "x", "font": bad}]}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "font {:?}", bad);
        }
        for name in ["FONT.TTF", "FONT.TTC", "FONT.OTF", "font.TtF"] {
            let ok = vse_call(
                json!({"action": "subtitle", "items": [{"text": "x", "font": name}]}),
                &cfg,
            )
            .unwrap_or_else(|e| panic!("uppercase relative font {name} rejected: {e:?}"));
            let resolved = ok.params["items"][0]["font"].as_str().unwrap();
            assert!(Path::new(resolved).is_absolute(), "{name} -> {resolved}");
            assert!(
                resolved.to_ascii_lowercase().ends_with(&name[name.rfind('.').unwrap()..].to_ascii_lowercase()),
                "{name} -> {resolved}"
            );
        }
    }

    #[test]
    fn test_vse_transition_kind_is_in_public_schema() {
        let defs = tool_definitions();
        let vse = defs
            .iter()
            .find(|d| d["name"].as_str() == Some("vse_edit"))
            .expect("vse_edit definition");
        let kinds: Vec<&str> = vse["inputSchema"]["properties"]["kind"]["enum"]
            .as_array()
            .expect("kind enum")
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert!(
            kinds.contains(&"cross"),
            "kind enum must advertise transition cross"
        );
        assert!(
            kinds.contains(&"fade"),
            "kind enum must advertise transition fade"
        );
        assert!(kinds.contains(&"movie"));
        assert!(kinds.contains(&"image_sequence"));

        let cfg = test_config();
        assert!(vse_call(
            json!({"action": "transition", "kind": "cross", "from_strip": "A", "to_strip": "B", "overlap_frames": 2}),
            &cfg
        )
        .is_ok());
        // The shared property is action-scoped: add_media still rejects cross/fade.
        let root = vse_root();
        let err = vse_call(
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("a.png")), "name": "A", "kind": "cross"}]}),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
    }

    #[test]
    fn test_vse_render_and_save_paths() {
        let cfg = test_config();
        let root = vse_root();
        let ok = vse_call(
            json!({"action": "render", "output_dir": rs(&root.join("out")), "frame_start": 1, "frame_end": 96, "fps": 12, "resolution_x": 960, "resolution_y": 540, "encoder": "h264_nvenc", "preset": "p5", "cq": 19, "audio": true}),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["encoder"], "h264_nvenc");
        assert!(Path::new(ok.params["output_dir"].as_str().unwrap()).is_absolute());
        let defaulted = vse_call(
            json!({"action": "render", "output_dir": rs(&root.join("out"))}),
            &cfg,
        )
        .unwrap();
        assert_eq!(defaulted.params["encoder"], "auto");
        for codec in [
            "auto",
            "h264_nvenc",
            "h264_videotoolbox",
            "h264_vaapi",
            "h264_amf",
            "h264_qsv",
            "libx264",
        ] {
            let accepted = vse_call(
                json!({"action": "render", "output_dir": rs(&root.join("out")), "encoder": codec}),
                &cfg,
            )
            .unwrap();
            assert_eq!(accepted.params["encoder"], codec);
        }
        for bad in [
            json!({"action": "render"}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "encoder": "bogus_codec"}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "encoder": "h264_bogus"}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "cq": 52}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "preset": "p8"}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "frame_start": 9, "frame_end": 3}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }

        let ok = vse_call(json!({"action": "save", "filepath": rs(&root.join("project.blend")), "make_relative": true}), &cfg).unwrap();
        assert!(ok.params["filepath"]
            .as_str()
            .unwrap()
            .ends_with("project.blend"));
        for bad in [
            json!({"action": "save"}),
            json!({"action": "save", "filepath": rs(&root.join("project.txt"))}),
            json!({"action": "save", "filepath": rs(&root.join("startup.blend"))}),
            json!({"action": "save", "filepath": "../project.blend"}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
    }

    #[test]
    fn test_wave4_b3_vse_strip_name_length_frame_bounds_and_media_volume() {
        let cfg = test_config();
        let root = vse_root();
        let png = rs(&root.join("clip.png"));
        let long_name = "S".repeat(62);
        let max_name = "S".repeat(61);
        assert!(
            vse_call(
                json!({"action": "add_media", "items": [{"filepath": png.clone(), "name": max_name}]}),
                &cfg,
            )
            .is_ok(),
            "61-byte strip name must be accepted"
        );
        for bad in [
            json!({"action": "add_media", "items": [{"filepath": png.clone(), "name": long_name}]}),
            json!({"action": "arrange", "op": "remove", "strip_name": long_name}),
            json!({"action": "add_media", "items": [{"filepath": png.clone(), "volume": 0.3}]}),
            json!({"action": "setup", "frame_start": 1_200_000}),
            json!({"action": "setup", "frame_end": 1_200_000}),
            json!({"action": "setup", "frame_current": 1_200_000}),
            json!({"action": "setup", "frame_end": 1_048_575}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "frame_start": 1_200_000}),
            json!({"action": "render", "output_dir": rs(&root.join("out")), "frame_end": 1_200_000}),
        ] {
            let err = vse_call(bad.clone(), &cfg).expect_err(&format!("expected error for {:?}", bad));
            assert_eq!(err.code, ErrorCode::InvalidParams, "payload={}", bad);
        }
        assert!(vse_call(
            json!({"action": "setup", "frame_start": 1, "frame_end": 1_048_574, "frame_current": 1_048_574}),
            &cfg,
        )
        .is_ok());
        assert!(vse_call(
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("tone.wav")), "volume": 0.5}]}),
            &cfg,
        )
        .is_ok());
    }

    #[test]
    fn test_vse_arrange_and_trim_validation() {
        let cfg = test_config();
        assert!(vse_call(json!({"action": "trim", "strip_name": "A", "source_start_frame": 0, "source_end_frame": 12, "timeline_start": 1, "channel": 2}), &cfg).is_ok());
        assert!(vse_call(json!({"action": "arrange", "op": "place", "order": ["A", "B"], "gap_frames": 0, "timeline_start": 1}), &cfg).is_ok());
        assert!(vse_call(
            json!({"action": "arrange", "op": "remove", "strip_names": ["A", "B"]}),
            &cfg
        )
        .is_ok());
        for bad in [
            json!({"action": "trim"}),
            json!({"action": "trim", "strip_name": "A", "source_start_frame": 12, "source_end_frame": 12}),
            json!({"action": "trim", "strip_name": "A", "channel": 0}),
            json!({"action": "arrange", "op": "place"}),
            json!({"action": "arrange", "op": "remove", "strip_names": []}),
            json!({"action": "arrange", "op": "explode", "strip_name": "A"}),
            json!({"action": "arrange", "op": "place", "order": ["A", "bad name"]}),
            json!({"action": "arrange", "op": "place", "order": ["A"], "gap_frames": -1}),
        ] {
            assert!(
                vse_call(bad.clone(), &cfg).is_err(),
                "expected error for {:?}",
                bad
            );
        }
    }

    #[test]
    fn test_audit_f1_strict_boolean_validation_across_tools() {
        let cfg = test_config();
        let root = root_dir();
        let blend = rs(&root.join("f1_bool.blend"));
        let asset = rs(&root.join("f1_bool.glb"));
        let out = rs(&root.join("f1_bool_out"));
        let cases: Vec<(&str, Value)> = vec![
            ("blender_session", json!({"action": "status", "factory_startup": "false"})),
            ("scene_read", json!({"include_objects": "false"})),
            ("scene_read", json!({"include_materials": 0})),
            ("scene_read", json!({"include_collections": "yes"})),
            ("scene_read", json!({"include_lights": "false"})),
            ("scene_manage", json!({"action": "open_file", "filepath": blend, "use_scripts": "false"})),
            ("scene_manage", json!({"action": "save_file", "filepath": blend, "use_save_compress": "false"})),
            ("scene_manage", json!({"action": "new_scene", "use_empty": "false"})),
            ("scene_manage", json!({"action": "update_settings", "world_sky": "yes"})),
            ("scene_manage", json!({"action": "import_asset", "filepath": asset, "preserve_timeline": "false"})),
            ("scene_manage", json!({"action": "save_asset_blend", "collection": "C", "filepath": blend, "overwrite": "yes"})),
            ("scene_manage", json!({"action": "save_asset_blend", "collection": "C", "filepath": blend, "compress": 1})),
            ("scene_manage", json!({"action": "save_asset_blend", "collection": "C", "filepath": blend, "mark_asset": "no"})),
            ("object_read", json!({"name": "Cube", "include_bounds": "false"})),
            ("object_read", json!({"name": "Cube", "include_modifiers": "false"})),
            ("object_read", json!({"name": "Cube", "include_materials": "false"})),
            ("object_update", json!({"name": "Cube", "make_single_user": "false"})),
            ("object_update", json!({"name": "Cube", "apply_transform": "false"})),
            ("object_update", json!({"name": "Cube", "keep_name": "yes"})),
            ("object_update", json!({"name": "Cube", "auto_key": "yes"})),
            ("object_delete", json!({"name": "Cube", "delete_hierarchy": "false"})),
            ("object_delete", json!({"name": "Cube", "purge_orphans": "false"})),
            ("object_delete", json!({"name": "Cube", "hierarchy": "false"})),
            ("object_delete", json!({"name": "Cube", "purge_data": "false"})),
            ("collection_crud", json!({"action": "update", "name": "C", "hide_viewport": "false"})),
            ("collection_crud", json!({"action": "update", "name": "C", "hide_render": "false"})),
            ("collection_crud", json!({"action": "delete", "name": "C", "delete_objects": "false"})),
            ("armature_pose", json!({"action": "set_ik", "armature_name": "Rig", "bone_name": "Bone", "keep_constraint": "false"})),
            ("armature_pose", json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": "false"})),
            ("armature_pose", json!({"action": "equip_outfit", "armature_name": "Rig", "slot": "top", "outfit_objects": ["Shirt"], "replace_existing": "yes"})),
            ("armature_pose", json!({"action": "equip_outfit", "armature_name": "Rig", "slot": "top", "outfit_objects": ["Shirt"], "link": "false"})),
            ("armature_pose", json!({"action": "set_pose", "armature_name": "Rig", "auto_key": "yes"})),
            ("camera_timeline", json!({"action": "frame_shot", "camera_name": "Cam", "target_object": "Cube", "use_dof": "false"})),
            ("render_capture", json!({"mode": "camera", "return_image": "false"})),
            ("render_capture", json!({"mode": "job_force_release", "force": "false"})),
            ("render_capture", json!({"mode": "camera", "auto_in_frame_characters": "false"})),
            ("vse_edit", json!({"action": "timeline", "allow_foreign_scene": "false"})),
            ("vse_edit", json!({"action": "setup", "reset": "false"})),
            ("vse_edit", json!({"action": "setup", "adopt_existing": "false"})),
            ("vse_edit", json!({"action": "color", "all_strips": "yes", "strip_name": "A", "brightness": 1.1})),
            ("vse_edit", json!({"action": "trim", "strip_name": "A", "mute": "false"})),
            ("vse_edit", json!({"action": "transition", "kind": "fade", "strip_name": "A", "fade_in_frames": 2, "audio": "false"})),
            ("vse_edit", json!({"action": "transition", "kind": "fade", "strip_name": "A", "fade_in_frames": 2, "video": "false"})),
            ("vse_edit", json!({"action": "subtitle", "items": [{"text": "x", "box": "false"}]})),
            ("vse_edit", json!({"action": "subtitle", "items": [{"text": "x", "shadow": "no"}]})),
            ("vse_edit", json!({"action": "subtitle", "items": [{"text": "x", "outline": "0"}]})),
            ("vse_edit", json!({"action": "render", "output_dir": out, "encode": "false"})),
            ("vse_edit", json!({"action": "render", "output_dir": out, "audio": "false"})),
            ("vse_edit", json!({"action": "save", "filepath": blend, "make_relative": "false"})),
        ];
        for (tool, args) in cases {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }

        let defaulted = validate_tool_call(
            "scene_manage",
            &json!({"action": "open_file", "filepath": blend}),
            &cfg,
        )
        .unwrap();
        assert_eq!(defaulted.params["use_scripts"], false);
        let explicit = validate_tool_call(
            "scene_manage",
            &json!({"action": "open_file", "filepath": blend, "use_scripts": true}),
            &cfg,
        )
        .unwrap();
        assert_eq!(explicit.params["use_scripts"], true);
    }

    #[test]
    fn test_audit_f2_blender_session_port_and_strings_validation() {
        let cfg = test_config();
        for port in [
            json!(0),
            json!(-1),
            json!(65536),
            json!(70000),
            json!(1.5),
            json!("19876"),
            json!(null),
        ] {
            let err = validate_tool_call(
                "blender_session",
                &json!({"action": "connect", "port": port}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "port {:?}", port);
        }
        for port in [json!(1), json!(65535)] {
            assert!(
                validate_tool_call(
                    "blender_session",
                    &json!({"action": "connect", "port": port}),
                    &cfg
                )
                .is_ok(),
                "valid port {:?} rejected",
                port
            );
        }
        for (key, val) in [
            ("factory_startup", json!("false")),
            ("factory_startup", json!(0)),
            ("host", json!(1)),
            ("token", json!(false)),
        ] {
            let mut args = json!({"action": "status"});
            args[key] = val;
            let err = validate_tool_call("blender_session", &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {:?}", key, args[key]);
        }
    }

    #[test]
    fn test_audit_f7_render_capture_timeout_ms_validated_and_capped() {
        let cfg = test_config();
        let root = root_dir();
        let out = rs(&root.join("f7_out"));
        let call = |timeout: Value| {
            let mut args = json!({"mode": "camera", "output_dir": out});
            args["timeout_ms"] = timeout;
            validate_tool_call("render_capture", &args, &cfg)
        };
        assert_eq!(call(json!(9_999_999)).unwrap().timeout_ms, 600_000);
        assert_eq!(call(json!(600_000)).unwrap().timeout_ms, 600_000);
        assert_eq!(call(json!(5_000)).unwrap().timeout_ms, 5_000);
        for bad in [json!(0), json!(-5), json!("5000"), json!(1.5), json!(null)] {
            let err = call(bad.clone()).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "timeout_ms {:?}", bad);
        }
    }

    #[test]
    fn test_audit_f4_material_slot_index_validation() {
        let cfg = test_config();
        let call = |slot: Value| {
            validate_tool_call(
                "material_crud",
                &json!({"action": "assign", "name": "Mat", "object_name": "Cube", "slot_index": slot}),
                &cfg,
            )
        };
        for good in [json!(0), json!(1), json!(1024)] {
            assert!(call(good.clone()).is_ok(), "slot_index {:?}", good);
        }
        for bad in [
            json!(-1),
            json!(1025),
            json!(1000000),
            json!("x"),
            json!(1.5),
            json!(true),
            json!(null),
        ] {
            let err = call(bad.clone()).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "slot_index {:?}", bad);
        }
    }

    #[test]
    fn test_audit_f5_required_fields_types_and_shapes() {
        let cfg = test_config();
        let root = root_dir();
        let blend = rs(&root.join("f5.blend"));
        let out = rs(&root.join("f5_out"));
        let mut cases: Vec<(&str, Value)> = vec![
            ("material_crud", json!({"action": "create"})),
            ("material_crud", json!({"action": "create", "name": ""})),
            ("material_crud", json!({"action": "create", "name": 5})),
            ("material_crud", json!({"action": "update"})),
            ("material_crud", json!({"action": "delete"})),
            ("material_crud", json!({"action": "assign", "name": "M"})),
            ("material_crud", json!({"action": "assign", "object_name": "Cube"})),
            ("material_crud", json!({"action": "assign", "name": "M", "object_name": ""})),
            ("material_crud", json!({"action": "assign", "name": "M", "object_name": 5})),
            ("material_crud", json!({"action": "create", "name": "M", "base_color": [1, 2]})),
            ("material_crud", json!({"action": "create", "name": "M", "base_color": ["a", 0, 0, 1]})),
            ("material_crud", json!({"action": "create", "name": "M", "base_color": [0, 0, 0, 1, 1]})),
            ("material_crud", json!({"action": "create", "name": "M", "base_color": 5})),
            ("material_crud", json!({"action": "create", "name": "M", "emission_color": [1, 2]})),
            ("material_crud", json!({"action": "update", "name": "M", "base_color": [1, 2]})),
            ("camera_timeline", json!({"action": "set_keyframe"})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam"})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location"})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": 5, "data_path": "location", "frame": 1})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": 5, "frame": 1})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": "1"})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1.5})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": true})),
            ("camera_timeline", json!({"action": "delete_keyframe"})),
            ("camera_timeline", json!({"action": "delete_keyframe", "object_name": "Cam", "data_path": "location"})),
            ("camera_timeline", json!({"action": "delete_keyframe", "object_name": "Cam", "frame": 1})),
            ("camera_timeline", json!({"action": "list_keyframes"})),
            ("object_create", json!({"kind": "MESH", "location": [1, 2]})),
            ("object_create", json!({"kind": "MESH", "location": ["a", 1, 2]})),
            ("object_create", json!({"kind": "MESH", "rotation_deg": [1]})),
            ("object_create", json!({"kind": "MESH", "scale": [1, 2, 3, 4]})),
            ("object_create", json!({"kind": "MESH", "scale": [1, 2, true]})),
            ("object_create", json!({"kind": "MESH", "location": "x"})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube"})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube", "modifier_type": ""})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube", "modifier_type": 5})),
            ("modifier_crud", json!({"action": "update", "object_name": "Cube"})),
            ("modifier_crud", json!({"action": "apply", "object_name": "Cube"})),
            ("modifier_crud", json!({"action": "delete", "object_name": "Cube"})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": 5})),
            ("modifier_crud", json!({"action": "update", "object_name": "Cube", "modifier_name": "Sub", "settings": "x"})),
            ("modifier_crud", json!({"action": "read", "object_name": "Cube", "settings": []})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": null})),
        ];
        for (tool, args) in cases.drain(..) {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }

        let valid = [
            ("material_crud", json!({"action": "create", "name": "M3", "base_color": [0.25, 0.5, 0.75]})),
            ("material_crud", json!({"action": "create", "name": "M4", "base_color": [1, 0, 0, 1], "emission_color": [0, 1, 0, 1]})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1})),
            ("camera_timeline", json!({"action": "delete_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1})),
            ("camera_timeline", json!({"action": "list_keyframes", "object_name": "Cam"})),
            ("object_create", json!({"kind": "MESH", "location": [1, 2, 3], "rotation_deg": [0, 0, 0], "scale": [1, 1, 1]})),
            ("modifier_crud", json!({"action": "create", "object_name": "Cube", "modifier_type": "SUBSURF", "settings": {"levels": 1}})),
            ("modifier_crud", json!({"action": "read", "object_name": "Cube"})),
        ];
        for (tool, args) in valid {
            assert!(
                validate_tool_call(tool, &args, &cfg).is_ok(),
                "valid call rejected: {} {}",
                tool,
                args
            );
        }
        let _ = (&blend, &out);
    }

    #[test]
    fn test_audit_f5_render_and_update_settings_validation() {
        let cfg = test_config();
        let root = root_dir();
        let out = rs(&root.join("f5_render_out"));
        let mut bad_calls: Vec<Value> = Vec::new();
        for passes in [json!(5), json!("beauty"), json!([5]), json!(["bogus"]), json!(null)] {
            bad_calls.push(json!({"mode": "camera", "passes": passes}));
        }
        for mask in [json!(5), json!("AUTO"), json!("bogus"), json!(null)] {
            bad_calls.push(json!({"mode": "camera", "mask_mode": mask}));
        }
        for depth in [
            json!("x"),
            json!([1]),
            json!([1, 2, 3]),
            json!(["a", 2]),
            json!([0, 10]),
            json!([-1, 5]),
            json!([10, 1]),
            json!([true, 2]),
            json!(null),
        ] {
            bad_calls.push(json!({"mode": "camera", "depth_range": depth}));
        }
        for ttl in [json!("abc"), json!(-1), json!(true), json!(null)] {
            bad_calls.push(json!({"mode": "job_force_release", "ttl_seconds": ttl}));
        }
        for samples in [json!(0), json!(-1), json!(1.5), json!("2"), json!(true), json!(null)] {
            bad_calls.push(json!({"mode": "camera", "samples": samples}));
        }
        for args in bad_calls {
            let err = validate_tool_call("render_capture", &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for render_capture {}", args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "render_capture {}", args);
        }

        let mut update_bad: Vec<Value> = Vec::new();
        for (key, vals) in [
            ("hdri_rotation_z_deg", vec![json!("abc"), json!(true), json!(null)]),
            ("render_engine", vec![json!("BOGUS"), json!(5), json!("workbench")]),
            ("samples", vec![json!(0), json!(-1), json!("2"), json!(1.5), json!(true), json!(null)]),
            ("resolution_x", vec![json!(0), json!(-1), json!("x"), json!(1.5), json!(true), json!(null)]),
            ("resolution_y", vec![json!(0), json!(-1), json!("x"), json!(1.5), json!(true), json!(null)]),
            ("resolution_percentage", vec![json!(0), json!(1001), json!("x"), json!(1.5), json!(true), json!(null)]),
        ] {
            for val in vals {
                let mut a = json!({"action": "update_settings"});
                a[key] = val;
                update_bad.push(a);
            }
        }
        for args in update_bad {
            let err = validate_tool_call("scene_manage", &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for update_settings {}", args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "update_settings {}", args);
        }

        let good_render = validate_tool_call(
            "render_capture",
            &json!({
                "mode": "camera", "output_dir": out, "passes": ["beauty"],
                "mask_mode": "auto", "depth_range": [1.0, 20.0],
                "ttl_seconds": 30.5, "samples": 2, "engine": "BLENDER_WORKBENCH"
            }),
            &cfg,
        );
        assert!(good_render.is_ok(), "valid render_capture rejected: {:?}", good_render);
        let good_update = validate_tool_call(
            "scene_manage",
            &json!({
                "action": "update_settings", "render_engine": "BLENDER_EEVEE",
                "samples": 2, "resolution_x": 160, "resolution_y": 90,
                "resolution_percentage": 50, "hdri_rotation_z_deg": 45.5
            }),
            &cfg,
        );
        assert!(good_update.is_ok(), "valid update_settings rejected: {:?}", good_update);
    }

    #[test]
    fn test_audit_f5_armature_bone_margin_validation() {
        let cfg = test_config();
        for bad in [json!("abc"), json!(-0.1), json!(true), json!(null)] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({"action": "project_joints_2d", "bone_margin": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "bone_margin {:?}", bad);
        }
        for good in [json!(0.0), json!(0.25), json!(5.0)] {
            assert!(validate_tool_call(
                "armature_pose",
                &json!({"action": "project_joints_2d", "bone_margin": good}),
                &cfg
            )
            .is_ok());
        }
    }

    #[test]
    fn test_audit_f6_enum_and_range_guards() {
        let cfg = test_config();
        let root = root_dir();
        let out = rs(&root.join("f6_out"));

        for good in ["BLENDER_WORKBENCH", "BLENDER_EEVEE", "CYCLES"] {
            assert!(validate_tool_call(
                "render_capture",
                &json!({"mode": "camera", "output_dir": out, "engine": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("BOGUS"), json!("workbench"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "render_capture",
                &json!({"mode": "camera", "output_dir": out, "engine": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "engine {:?}", bad);
        }

        for good in ["standing", "a_pose", "t_pose", "sitting", "walking_contact"] {
            assert!(validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "pose_preset": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!("Standing"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "pose_preset": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "pose_preset {:?}", bad);
        }
        for good in ["realistic", "stylized", "child"] {
            assert!(validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "proportion_preset": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!("Realistic"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "proportion_preset": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "proportion_preset {:?}", bad);
        }
        for good in ["L_TO_R", "R_TO_L"] {
            assert!(validate_tool_call(
                "armature_pose",
                &json!({"action": "mirror_pose", "side": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!("l_to_r"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({"action": "mirror_pose", "side": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "side {:?}", bad);
        }

        for good in ["full", "medium", "close_up"] {
            assert!(validate_tool_call(
                "camera_timeline",
                &json!({"action": "frame_shot", "shot_size": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!("FULL"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({"action": "frame_shot", "shot_size": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "shot_size {:?}", bad);
        }
        for good in ["LINEAR", "EASE_IN_OUT"] {
            assert!(validate_tool_call(
                "camera_timeline",
                &json!({"action": "animate_camera", "easing": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!("linear"), json!(5), json!(null)] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({"action": "animate_camera", "easing": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "easing {:?}", bad);
        }
        for good in [json!(1), json!(24), json!(240)] {
            assert!(validate_tool_call(
                "camera_timeline",
                &json!({"action": "set_timeline", "fps": good}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!(0), json!(-1), json!(241), json!(1.5), json!("24"), json!(true), json!(null)] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({"action": "set_timeline", "fps": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "fps {:?}", bad);
        }

        let color = |channel: Value| {
            validate_tool_call(
                "vse_edit",
                &json!({"action": "color", "all_strips": true, "brightness": 1.1, "channel": channel}),
                &cfg,
            )
        };
        for good in [json!(1), json!(5), json!(128)] {
            assert!(color(good.clone()).is_ok(), "color channel {:?}", good);
        }
        for bad in [json!(0), json!(129), json!(-1), json!("x"), json!(1.5), json!(true), json!(null)] {
            let err = color(bad.clone()).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "color channel {:?}", bad);
        }

        let sub = |key: &str, val: Value| {
            let mut item = json!({"text": "x"});
            item[key] = val;
            validate_tool_call("vse_edit", &json!({"action": "subtitle", "items": [item]}), &cfg)
        };
        for key in ["location_x", "location_y"] {
            for good in [json!(0.02), json!(0.5), json!(0.98)] {
                assert!(sub(key, good.clone()).is_ok(), "{} {:?}", key, good);
            }
            for bad in [json!(0.0), json!(0.01), json!(0.99), json!(1.0), json!("x"), json!(true)] {
                let err = sub(key, bad.clone()).unwrap_err();
                assert_eq!(err.code, ErrorCode::InvalidParams, "{} {:?}", key, bad);
            }
        }
    }

    #[test]
    fn test_stage_c_path_and_boundary_validators() {
        let cfg = test_config();
        let root = root_dir();
        let out = rs(&root.join("stage_c_out"));
        let blend = rs(&root.join("stage_c.blend"));

        // Path helpers reject present-but-non-string values instead of returning Ok(None).
        let mut params = json!({"output_dir": 123});
        let err = validate_and_rewrite_path(&mut params, "output_dir", &cfg, PathAccess::Write)
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        let mut blend_params = json!({"filepath": true});
        let err = validate_blend_and_rewrite(&mut blend_params, "filepath", &cfg, PathAccess::Write)
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        let mut absent = json!({});
        assert_eq!(
            validate_and_rewrite_path(&mut absent, "output_dir", &cfg, PathAccess::Write).unwrap(),
            None
        );

        // render_capture.output_dir and other path-family fields reject non-string values.
        for bad in [json!(123), json!(true), json!([]), json!({}), json!(null)] {
            let err = validate_tool_call(
                "render_capture",
                &json!({"mode": "camera", "output_dir": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "output_dir {:?}", bad);
        }
        for (tool, args) in [
            (
                "scene_manage",
                json!({"action": "update_settings", "world_hdri_path": 123}),
            ),
            (
                "material_crud",
                json!({"action": "create", "name": "M", "base_color_texture": 123}),
            ),
            (
                "material_crud",
                json!({"action": "create", "name": "M", "bump_texture": true}),
            ),
            (
                "armature_pose",
                json!({"action": "project_joints_2d", "armature_name": "Rig", "output_path": 123}),
            ),
            (
                "camera_timeline",
                json!({"action": "background_image", "camera_name": "Cam", "filepath": 123}),
            ),
            (
                "scene_manage",
                json!({"action": "save_file", "filepath": 123}),
            ),
        ] {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }
        assert!(validate_tool_call(
            "render_capture",
            &json!({"mode": "camera", "output_dir": out}),
            &cfg
        )
        .is_ok());
        assert!(validate_tool_call(
            "scene_manage",
            &json!({"action": "save_file", "filepath": blend}),
            &cfg
        )
        .is_ok());
    }

    #[test]
    fn test_stage_c_vse_color_unconditional_validation() {
        let cfg = test_config();
        let ok = validate_tool_call(
            "vse_edit",
            &json!({
                "action": "color", "all_strips": true, "brightness": 1.0,
                "saturation": 1.1, "tint": [1.0, 0.95, 0.9], "tint_strength": 0.2
            }),
            &cfg,
        );
        assert!(ok.is_ok(), "valid color rejected: {:?}", ok);
        for bad in [
            json!({"action": "color", "all_strips": true, "brightness": 1.0, "tint": [2.0, 0.0, 0.0]}),
            json!({"action": "color", "all_strips": true, "brightness": 1.0, "tint": [1.0, 1.0]}),
            json!({"action": "color", "all_strips": true, "brightness": 1.0, "saturation": "1.0"}),
            json!({"action": "color", "all_strips": true, "brightness": 1.0, "saturation": 4.1}),
            json!({"action": "color", "all_strips": true, "brightness": 1.0, "strip_names": "A"}),
        ] {
            let err = validate_tool_call("vse_edit", &bad, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "color {:?}", bad);
        }
        for bad in [
            json!({"action": "setup", "resolution_percentage": 0}),
            json!({"action": "setup", "resolution_percentage": 1001}),
            json!({"action": "setup", "frame_current": 0}),
        ] {
            let err = validate_tool_call("vse_edit", &bad, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "setup {:?}", bad);
        }
        assert!(validate_tool_call(
            "vse_edit",
            &json!({"action": "setup", "resolution_percentage": 50, "frame_current": 10}),
            &cfg
        )
        .is_ok());
    }

    #[test]
    fn test_stage_c_execute_bpy_timeout_zero_rejected() {
        let cfg = test_config();
        for bad in [json!(0), json!(-1), json!("5000"), json!(1.5), json!(true), json!(null)] {
            let err = validate_tool_call(
                "execute_bpy",
                &json!({"code": "result = 1", "timeout_ms": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "timeout_ms {:?}", bad);
        }
        let ok = validate_tool_call(
            "execute_bpy",
            &json!({"code": "result = 1", "timeout_ms": 5000}),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["timeout_ms"], 5000);
    }

    #[test]
    fn test_audit_f9_schema_advertises_implemented_properties() {
        let defs = tool_definitions();
        let props = |name: &str| {
            defs.iter().find(|t| t["name"] == name).unwrap()["inputSchema"]["properties"].clone()
        };
        let vse = props("vse_edit");
        assert_eq!(
            vse.get("fps_base").expect("vse_edit.fps_base missing")["type"],
            "number"
        );
        assert_eq!(
            vse.get("resolution_percentage")
                .expect("vse_edit.resolution_percentage missing")["type"],
            "integer"
        );
        let sm = props("scene_manage");
        assert_eq!(
            sm.get("use_empty").expect("scene_manage.use_empty missing")["type"],
            "boolean"
        );
        let ap = props("armature_pose");
        assert_eq!(
            ap.get("bone_margin")
                .expect("armature_pose.bone_margin missing")["type"],
            "number"
        );
        assert_eq!(
            sm.get("resolution_percentage")
                .expect("scene_manage.resolution_percentage missing")["type"],
            "integer"
        );
    }

    #[test]
    fn test_review_fix_armature_pose_use_tail_validation_and_schema() {
        let cfg = test_config();
        let defs = tool_definitions();
        let props = defs
            .iter()
            .find(|t| t["name"] == "armature_pose")
            .unwrap()["inputSchema"]["properties"]
            .clone();
        assert_eq!(
            props.get("use_tail").expect("armature_pose.use_tail missing")["type"],
            "boolean"
        );
        let err = validate_tool_call(
            "armature_pose",
            &json!({
                "action": "set_ik",
                "armature_name": "Hero_Rig",
                "bone_name": "hand.L",
                "target": [0, 0, 1],
                "use_tail": "false"
            }),
            &cfg,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams, "{}", err.message);
        assert!(validate_tool_call(
            "armature_pose",
            &json!({
                "action": "set_ik",
                "armature_name": "Hero_Rig",
                "bone_name": "hand.L",
                "target": [0, 0, 1],
                "use_tail": false
            }),
            &cfg,
        )
        .is_ok());
    }

    #[test]
    fn test_review_fix_camera_timeline_fps_schema_is_integer() {
        let defs = tool_definitions();
        let props = defs
            .iter()
            .find(|t| t["name"] == "camera_timeline")
            .unwrap()["inputSchema"]["properties"]
            .clone();
        assert_eq!(
            props.get("fps").expect("camera_timeline.fps missing")["type"],
            "integer"
        );
        let cfg = test_config();
        for bad in [json!(1.5), json!("24"), json!(true)] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({"action": "set_timeline", "fps": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "fps {:?}", bad);
        }
    }
    #[test]
    fn test_wave4_nested_validation_color_preset_snap_to_timeline_cuts() {
        let cfg = test_config();
        for preset in ["youtube_720p", "youtube_1080p", "shorts_720p", "wan_480p"] {
            assert!(validate_tool_call(
                "scene_manage",
                &json!({"action": "update_settings", "video_preset": preset}),
                &cfg
            )
            .is_ok());
        }
        for bad in [json!("bogus"), json!(""), json!(5)] {
            let err = validate_tool_call(
                "scene_manage",
                &json!({"action": "update_settings", "video_preset": bad}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "video_preset={:?}", bad);
        }
        assert!(validate_tool_call(
            "scene_manage",
            &json!({"action": "update_settings", "render_aa": "8"}),
            &cfg
        )
        .is_ok());
        assert_eq!(
            validate_tool_call(
                "scene_manage",
                &json!({"action": "update_settings", "render_aa": "bogus"}),
                &cfg
            )
            .unwrap_err()
            .code,
            ErrorCode::InvalidParams
        );

        for color in [json!([1, 2]), json!([1, 2, 3, 4, 5]), json!([1, "x", 3])] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "color": color}),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "color={}", color);
        }
        assert!(validate_tool_call(
            "armature_pose",
            &json!({"action": "create_humanoid", "color": [1, 2, 3, 4], "location": [1, 2, 3]}),
            &cfg
        )
        .is_ok());
        assert_eq!(
            validate_tool_call(
                "armature_pose",
                &json!({"action": "create_humanoid", "location": [1, 2]}),
                &cfg
            )
            .unwrap_err()
            .code,
            ErrorCode::InvalidParams
        );

        for (tool, args) in [
            ("object_create", json!({"kind": "MESH", "look_at": [1, 2]})),
            ("object_create", json!({"kind": "MESH", "snap_to": {"direction": [1, 2]}})),
            ("object_create", json!({"kind": "MESH", "snap_to": {"direction": [0, 0, 0]}})),
            ("object_create", json!({"kind": "MESH", "snap_to": {"align_normal": "false"}})),
            ("object_create", json!({"kind": "MESH", "snap_to": {"mode": "BOGUS"}})),
            ("object_update", json!({"name": "Cube", "location": [1, 2]})),
            ("object_update", json!({"name": "Cube", "look_at": [1, 2]})),
            ("object_update", json!({"name": "Cube", "offset_step": [1, 2]})),
            ("object_update", json!({"name": "Cube", "rotation_mode": "BOGUS"})),
            ("object_update", json!({"name": "Cube", "snap_to": {"ray_height": "x"}})),
            ("camera_timeline", json!({"action": "aim_camera"})),
            ("camera_timeline", json!({"action": "aim_camera", "target": [1, 2]})),
            ("camera_timeline", json!({"action": "set_timeline", "frame_start": 1_048_575})),
            ("camera_timeline", json!({"action": "set_timeline", "frame_end": -1_048_575})),
            ("camera_timeline", json!({"action": "set_timeline", "frame_current": 2_147_483_648i64})),
            ("render_capture", json!({"mode": "quad_view", "target": [1, 2]})),
            ("render_capture", json!({"mode": "storyboard", "cuts": [{"frame": "abc", "camera": "Camera"}]})),
            ("render_capture", json!({"mode": "storyboard", "cuts": [{"frame": 1, "camera": 5}]})),
            ("render_capture", json!({"mode": "storyboard", "cuts": [{"frame": 1.5, "camera": "Camera"}]})),
        ] {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }
        for (tool, args) in [
            ("object_create", json!({"kind": "MESH", "look_at": [1, 2, 3], "snap_to": {"target": "Cube", "offset": 0.5, "direction": [0, 0, -1], "align_normal": true, "ray_height": 10}})),
            ("object_update", json!({"name": "Cube", "location": [1, 2, 3], "look_at": [1, 2, 3], "offset_step": [1, 2, 3], "rotation_mode": "QUATERNION", "snap_to": {"align_normal": false}})),
            ("camera_timeline", json!({"action": "aim_camera", "target": [1, 2, 3]})),
            ("camera_timeline", json!({"action": "set_timeline", "frame_start": -1_048_574, "frame_end": 1_048_574, "frame_current": 0})),
            ("render_capture", json!({"mode": "quad_view", "target": [1, 2, 3]})),
            ("render_capture", json!({"mode": "storyboard", "cuts": [{"frame": 1, "camera": "Camera"}]})),
        ] {
            assert!(
                validate_tool_call(tool, &args, &cfg).is_ok(),
                "valid args rejected for {} {}",
                tool,
                args
            );
        }
    }

    #[test]
    fn test_dogfood_vse_render_filepath_nested_keys_and_shade_smooth() {
        let mut cfg = test_config();
        let root = std::env::temp_dir().join("blender_mcp_dogfood_schema_test");
        let _ = std::fs::create_dir_all(&root);
        cfg.allowed_roots = vec![root.clone()];
        let rs = |p: &Path| p.to_string_lossy().into_owned();

        // 1. vse_edit.color schema advertises minItems=3, maxItems=3
        let defs = tool_definitions();
        let vse_def = defs.iter().find(|t| t["name"] == "vse_edit").unwrap();
        assert_eq!(vse_def["inputSchema"]["properties"]["color"]["minItems"], 3);
        assert_eq!(vse_def["inputSchema"]["properties"]["color"]["maxItems"], 3);

        // 2. vse_edit render accepts valid .mp4 filepath inside allowed roots and rejects bad ones
        let ok_mp4 = root.join("out_video.mp4");
        let validated = validate_tool_call(
            "vse_edit",
            &json!({
                "action": "render",
                "output_dir": rs(&root.join("frames")),
                "filepath": rs(&ok_mp4),
                "encode": true,
            }),
            &cfg,
        )
        .expect("vse_edit render with valid .mp4 filepath should succeed");
        assert!(validated.params["filepath"].as_str().unwrap().ends_with("out_video.mp4"));

        for bad in [
            json!({"action": "render", "output_dir": rs(&root.join("frames")), "filepath": rs(&root.join("bad.py")), "encode": true}),
            json!({"action": "render", "output_dir": rs(&root.join("frames")), "filepath": rs(&root.join("bad.avi")), "encode": true}),
            json!({"action": "render", "output_dir": rs(&root.join("frames")), "filepath": rs(&ok_mp4), "encode": false}),
            json!({"action": "subtitle", "items": [{"text": "hello", "frame_start": 1, "frame_end": 10}]}),
            json!({"action": "add_media", "items": [{"filepath": rs(&root.join("a.png")), "unknown_field": 1}]}),
            json!({"action": "audio", "items": [{"filepath": rs(&root.join("a.wav")), "unknown_field": 1}]}),
        ] {
            let err = validate_tool_call("vse_edit", &bad, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {}", bad));
            assert_eq!(err.code, ErrorCode::InvalidParams, "payload={}", bad);
        }

        // Outside-root filepath on vse_edit render must be UNAUTHORIZED
        let outside_mp4 = root.parent().unwrap().join("escape_vse.mp4");
        let err = validate_tool_call(
            "vse_edit",
            &json!({"action": "render", "output_dir": rs(&root.join("frames")), "filepath": rs(&outside_mp4), "encode": true}),
            &cfg,
        )
        .expect_err("outside root render filepath must be UNAUTHORIZED");
        assert_eq!(err.code, ErrorCode::Unauthorized);

        // 3. object_create & object_update advertise and strictly validate shade_smooth
        for tname in ["object_create", "object_update"] {
            let td = defs.iter().find(|t| t["name"] == tname).unwrap();
            assert_eq!(
                td["inputSchema"]["properties"]["shade_smooth"]["type"],
                "boolean",
                "{} missing shade_smooth schema",
                tname
            );
        }
        assert!(validate_tool_call(
            "object_create",
            &json!({"kind": "MESH", "primitive": "UV_SPHERE", "shade_smooth": true}),
            &cfg
        )
        .is_ok());
        assert!(validate_tool_call(
            "object_update",
            &json!({"name": "Sphere", "shade_smooth": false}),
            &cfg
        )
        .is_ok());
        for (tool, args) in [
            ("object_create", json!({"kind": "MESH", "shade_smooth": "true"})),
            ("object_update", json!({"name": "Sphere", "shade_smooth": "false"})),
        ] {
            let err = validate_tool_call(tool, &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams);
        }
    }

    #[test]
    fn test_waterloo_dogfood_schema_contracts() {
        let mut cfg = test_config();
        let root = std::env::temp_dir().join("blender_mcp_waterloo_schema_test");
        let _ = std::fs::create_dir_all(&root);
        cfg.allowed_roots = vec![root.clone()];
        let glb = root.join("mesh.glb").to_string_lossy().into_owned();

        let defs = tool_definitions();
        let sm_def = defs.iter().find(|t| t["name"] == "scene_manage").unwrap();
        assert_eq!(
            sm_def["inputSchema"]["properties"]["use_denoising"]["type"],
            "boolean"
        );
        for tname in ["object_create", "object_update"] {
            let td = defs.iter().find(|t| t["name"] == tname).unwrap();
            assert_eq!(
                td["inputSchema"]["properties"]["visible_camera"]["type"],
                "boolean",
                "{} missing visible_camera schema",
                tname
            );
        }

        // Valid calls pass
        for (tool, args) in [
            ("scene_manage", json!({"action": "update_settings", "render_engine": "CYCLES", "use_denoising": true})),
            ("scene_manage", json!({"action": "update_settings", "use_denoising": false})),
            ("object_create", json!({"kind": "LIGHT", "light_type": "AREA", "visible_camera": false})),
            ("object_update", json!({"name": "Area", "visible_camera": false})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "unit_scale": 0.5, "target_height": 1.8})),
        ] {
            assert!(
                validate_tool_call(tool, &args, &cfg).is_ok(),
                "expected Ok for {} {}",
                tool,
                args
            );
        }

        // Invalid boolean strings & non-positive unit_scale / target_height rejected
        for (tool, args) in [
            ("scene_manage", json!({"action": "update_settings", "use_denoising": "true"})),
            ("object_create", json!({"kind": "LIGHT", "visible_camera": "false"})),
            ("object_update", json!({"name": "Area", "visible_camera": 0})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "unit_scale": 0})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "unit_scale": -1.5})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "target_height": 0.0})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "target_height": -2.0})),
        ] {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }
    }

    #[test]
    fn test_threejs_interop_schema_contracts() {
        let mut cfg = test_config();
        let root = std::env::temp_dir().join("blender_mcp_threejs_interop_schema_test");
        let _ = std::fs::create_dir_all(&root);
        cfg.allowed_roots = vec![root.clone()];
        let glb = root.join("trench.glb").to_string_lossy().into_owned();

        let defs = tool_definitions();
        let mod_def = defs.iter().find(|t| t["name"] == "modifier_crud").unwrap();
        assert_eq!(
            mod_def["inputSchema"]["properties"]["make_single_user"]["type"],
            "boolean"
        );

        // Valid calls pass
        assert!(validate_tool_call(
            "modifier_crud",
            &json!({"action": "apply", "object_name": "Sandbag_0", "modifier_name": "Subsurf", "make_single_user": true}),
            &cfg
        )
        .is_ok());
        assert!(validate_tool_call(
            "modifier_crud",
            &json!({"action": "apply", "object_name": "Sandbag_0", "modifier_name": "Subsurf", "make_single_user": false}),
            &cfg
        )
        .is_ok());
        assert!(validate_tool_call(
            "scene_manage",
            &json!({"action": "import_asset", "filepath": glb, "collection": "WW1_Imported"}),
            &cfg
        )
        .is_ok());

        // Invalid boolean / bad collection name rejected
        for (tool, args) in [
            ("modifier_crud", json!({"action": "apply", "object_name": "Sandbag_0", "modifier_name": "Subsurf", "make_single_user": "true"})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "collection": "bad name!"})),
            ("scene_manage", json!({"action": "import_asset", "filepath": glb, "collection": 123})),
        ] {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }
    }

    #[test]
    fn test_cut_manage_rejects_range_frame_fields() {
        let cfg = test_config();
        for key in ["start_frame", "end_frame", "frame_start", "frame_end"] {
            let err = validate_tool_call(
                "camera_timeline",
                &json!({
                    "action": "cut_manage",
                    "op": "create",
                    "cut_name": "Cut1",
                    "camera_name": "Cam",
                    key: 10
                }),
                &cfg,
            )
            .expect_err(&format!("expected INVALID_PARAMS for cut_manage {}", key));
            assert_eq!(err.code, ErrorCode::InvalidParams);
        }
        assert!(validate_tool_call(
            "camera_timeline",
            &json!({
                "action": "cut_manage",
                "op": "create",
                "cut_name": "Cut1",
                "camera_name": "Cam",
                "frame": 10
            }),
            &cfg
        )
        .is_ok());
    }

    #[test]
    fn test_wave4_orbit_target_and_frame_bounds_validation() {
        let cfg = test_config();
        for args in [
            json!({"action": "animate_camera", "camera_name": "Cam", "motion": "orbit", "target": [1, 2]}),
            json!({"action": "animate_camera", "camera_name": "Cam", "motion": "orbit", "target": [1, 2, 3, 4]}),
            json!({"action": "animate_camera", "camera_name": "Cam", "motion": "orbit", "target": "x"}),
        ] {
            let err = validate_tool_call("camera_timeline", &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {}", args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}", args);
        }
        for args in [
            json!({"action": "animate_camera", "camera_name": "Cam", "motion": "orbit", "target": [1, 2, 3]}),
            json!({"action": "animate_camera", "camera_name": "Cam", "motion": "orbit"}),
        ] {
            assert!(
                validate_tool_call("camera_timeline", &args, &cfg).is_ok(),
                "expected Ok for {}",
                args
            );
        }

        let big = 1_048_575_i64;
        let bad_calls = [
            ("camera_timeline", json!({"action": "cut_manage", "op": "create", "cut_name": "C", "frame": big})),
            ("camera_timeline", json!({"action": "cut_manage", "op": "create", "cut_name": "C", "frame": -big})),
            ("camera_timeline", json!({"action": "animate_camera", "camera_name": "Cam", "start_frame": big})),
            ("camera_timeline", json!({"action": "animate_camera", "camera_name": "Cam", "end_frame": -big})),
            ("camera_timeline", json!({"action": "animate_camera", "camera_name": "Cam", "frame_start": big})),
            ("camera_timeline", json!({"action": "animate_camera", "camera_name": "Cam", "frame_end": -big})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": big})),
            ("camera_timeline", json!({"action": "delete_keyframe", "object_name": "Cam", "data_path": "location", "frame": -big})),
            ("armature_pose", json!({"action": "project_joints_2d", "armature_name": "Rig", "frame": big})),
            ("armature_pose", json!({"action": "keyframe_pose", "armature_name": "Rig", "frame": -big})),
        ];
        for (tool, args) in bad_calls {
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("expected INVALID_PARAMS for {} {}", tool, args));
            assert_eq!(err.code, ErrorCode::InvalidParams, "{} {}", tool, args);
        }
        for (tool, args) in [
            ("camera_timeline", json!({"action": "cut_manage", "op": "create", "cut_name": "C", "frame": 1_048_574})),
            ("camera_timeline", json!({"action": "animate_camera", "camera_name": "Cam", "start_frame": -1_048_574, "end_frame": 1_048_574})),
            ("camera_timeline", json!({"action": "set_keyframe", "object_name": "Cam", "data_path": "location", "frame": -1_048_574})),
            ("camera_timeline", json!({"action": "delete_keyframe", "object_name": "Cam", "data_path": "location", "frame": 1_048_574})),
            ("armature_pose", json!({"action": "project_joints_2d", "armature_name": "Rig", "frame": 1_048_574})),
            ("armature_pose", json!({"action": "keyframe_pose", "armature_name": "Rig", "frame": -1_048_574})),
        ] {
            assert!(
                validate_tool_call(tool, &args, &cfg).is_ok(),
                "expected Ok for {} {}",
                tool,
                args
            );
        }
    }

    #[test]
    fn test_wave4_stamp_font_size_bounds() {
        let cfg = test_config();
        let call = |n: Value| {
            validate_tool_call(
                "render_capture",
                &json!({"mode": "storyboard", "stamp_font_size": n}),
                &cfg,
            )
        };
        for good in [json!(4), json!(24), json!(256)] {
            assert!(call(good.clone()).is_ok(), "stamp_font_size {:?}", good);
        }
        for bad in [
            json!(-5),
            json!(3),
            json!(257),
            json!(2i64.pow(62)),
            json!(1.5),
            json!("24"),
            json!(true),
        ] {
            let err = call(bad.clone()).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "stamp_font_size {:?}", bad);
        }
    }

    #[test]
    fn test_wave4_default_output_paths_confined_to_configured_roots() {
        let root = root_dir().join("wave4_default_output_roots");
        let fonts = PathBuf::from("/usr/share/fonts");
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![fonts.clone(), root.clone()];

        let call = validate_tool_call("render_capture", &json!({"mode": "camera"}), &cfg)
            .expect("render_capture with omitted output_dir must validate");
        match call.post_process {
            PostProcessHint::CameraOrSequence { .. } => {}
            other => panic!("unexpected post_process {:?}", other),
        }
        let out_dir = PathBuf::from(call.params["output_dir"].as_str().unwrap());
        assert!(out_dir.starts_with(&root), "{:?}", out_dir);
        assert!(
            out_dir.starts_with(root.join("blender_mcp_renders")),
            "{:?}",
            out_dir
        );
        assert!(validate_path(&out_dir, &cfg.allowed_roots, PathAccess::Write).is_ok());

        let arm = validate_tool_call(
            "armature_pose",
            &json!({"action": "project_joints_2d", "armature_name": "Rig", "return_image": true}),
            &cfg,
        )
        .expect("project_joints_2d default preview must validate");
        match arm.post_process {
            PostProcessHint::OpenPoseProject {
                output_path: Some(p),
                ..
            } => {
                assert!(p.starts_with(root.join("blender_mcp_renders")), "{:?}", p);
                assert!(validate_path(&p, &cfg.allowed_roots, PathAccess::Write).is_ok());
            }
            other => panic!("unexpected post_process {:?}", other),
        }
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_wave7_png_output_extension_guard() {
        let cfg = test_config();
        let root = root_dir();
        for bad in ["saved.blend", "pose.jpg", "pose.png.blend", "pose"] {
            let err = validate_tool_call(
                "armature_pose",
                &json!({
                    "action": "project_joints_2d",
                    "armature_name": "Rig",
                    "output_path": rs(&root.join(bad)),
                }),
                &cfg,
            )
            .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}", bad);
        }
        for good in ["pose.png", "pose.PNG", "pose.PnG"] {
            assert!(
                validate_tool_call(
                    "armature_pose",
                    &json!({
                        "action": "project_joints_2d",
                        "armature_name": "Rig",
                        "output_path": rs(&root.join(good)),
                    }),
                    &cfg,
                )
                .is_ok(),
                "{}",
                good
            );
        }
    }

    #[test]
    fn test_wave7_subtitle_partial_update_schema() {
        let cfg = test_config();
        let ok = vse_call(
            json!({
                "action": "subtitle",
                "items": [{"name": "S", "font_size": 32, "box_color": [0.2, 0.0, 0.0, 0.5]}]
            }),
            &cfg,
        )
        .unwrap();
        assert_eq!(ok.params["items"][0]["name"], "S");
        for bad in [
            json!({"action": "subtitle", "items": [{"font_size": 32}]}),
            json!({"action": "subtitle", "items": [{"name": "", "font_size": 32}]}),
            json!({"action": "subtitle", "items": [{"name": "S", "text": null}]}),
            json!({"action": "subtitle", "items": [{"name": "S", "text": 5}]}),
            json!({"action": "subtitle", "items": [{"name": "S", "text": "   "}]}),
        ] {
            let err = vse_call(bad.clone(), &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}", bad);
        }
    }

    #[test]
    fn test_wave7_scene_resolution_bounds() {
        let cfg = test_config();
        for (key, bad) in [
            ("resolution_x", 3),
            ("resolution_x", 65537),
            ("resolution_y", 3),
            ("resolution_y", 65537),
            ("resolution_percentage", 0),
            ("resolution_percentage", 1001),
        ] {
            let mut args = json!({"action": "update_settings"});
            args[key] = json!(bad);
            let err = validate_tool_call("scene_manage", &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}={}", key, bad);
        }
        for (key, good) in [
            ("resolution_x", 4),
            ("resolution_x", 65536),
            ("resolution_y", 4),
            ("resolution_y", 65536),
            ("resolution_percentage", 1),
            ("resolution_percentage", 1000),
        ] {
            let mut args = json!({"action": "update_settings"});
            args[key] = json!(good);
            assert!(
                validate_tool_call("scene_manage", &args, &cfg).is_ok(),
                "{}={}",
                key,
                good
            );
        }
    }

    #[test]
    fn test_wave7_material_pbr_scalar_bounds() {
        let cfg = test_config();
        for (key, bad) in [
            ("metallic", -0.01),
            ("metallic", 1.01),
            ("roughness", -0.1),
            ("roughness", 1.1),
            ("alpha", -0.5),
            ("alpha", 2.0),
            ("transmission", -0.1),
            ("transmission", 5.0),
            ("emission_strength", -4.0),
        ] {
            let mut args = json!({"action": "update", "name": "M"});
            args[key] = json!(bad);
            let err = validate_tool_call("material_crud", &args, &cfg).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}={}", key, bad);
        }
        for (key, good) in [
            ("metallic", 0.0),
            ("metallic", 1.0),
            ("roughness", 0.5),
            ("alpha", 0.0),
            ("alpha", 1.0),
            ("transmission", 1.0),
            ("emission_strength", 0.0),
            ("emission_strength", 1_000_000.0),
        ] {
            let mut args = json!({"action": "update", "name": "M"});
            args[key] = json!(good);
            assert!(
                validate_tool_call("material_crud", &args, &cfg).is_ok(),
                "{}={}",
                key,
                good
            );
        }
    }

}
