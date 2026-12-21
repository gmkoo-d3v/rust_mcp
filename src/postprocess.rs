use crate::config::{validate_path, Config, ErrorCode, McpError, PathAccess};
use crate::mcp::ToolCallResult;
use crate::png_ops::{self, OpenPosePerson};
use crate::schemas::{self, PostProcessHint};
use serde_json::{json, Value};
use std::collections::HashSet;
use std::path::{Path, PathBuf};

/// Worker-lifetime state for post-processing (K7: one OpenPose rasterization per job).
#[derive(Debug, Default)]
pub struct PostProcessState {
    pub rasterized_jobs: HashSet<String>,
}

/// K12: canvas size must fit `u32` and be non-zero (no silent truncation).
fn canvas_dim(v: Option<&Value>, default: u64, axis: &str) -> Result<u32, McpError> {
    let raw = match v {
        None | Some(Value::Null) => default,
        Some(n) => n.as_u64().ok_or_else(|| {
            McpError::new(
                ErrorCode::IoError,
                format!("OpenPose canvas {} must be a non-negative integer", axis),
            )
        })?,
    };
    u32::try_from(raw).ok().filter(|n| *n > 0).ok_or_else(|| {
        McpError::new(
            ErrorCode::IoError,
            format!(
                "OpenPose canvas {} {} is out of range (1..=u32::MAX)",
                axis, raw
            ),
        )
    })
}

pub fn rasterize_openpose_frames(
    frames_val: &Value,
    allowed_roots: &[PathBuf],
) -> Result<Option<PathBuf>, McpError> {
    let Some(arr) = frames_val.as_array() else {
        return Ok(None);
    };
    let mut first_out = None;
    for item in arr {
        let w = canvas_dim(item.get("width"), 0, "width")?;
        let h = canvas_dim(item.get("height"), 0, "height")?;
        let _ = png_ops::checked_canvas_len(w, h)?;
        let fmt = item
            .get("format")
            .and_then(|v| v.as_str())
            .unwrap_or("COCO18");
        let Some(out_str) = item.get("out_png").and_then(|v| v.as_str()) else {
            continue;
        };
        let out_path = validate_path(Path::new(out_str), allowed_roots, PathAccess::Write)?;
        let people_val = item.get("people").cloned().unwrap_or_else(|| json!([]));
        let people: Vec<OpenPosePerson> = serde_json::from_value(people_val).map_err(|e| {
            McpError::new(
                ErrorCode::IoError,
                format!("Failed parsing openpose payload: {}", e),
            )
        })?;
        png_ops::rasterize_openpose(&people, w, h, fmt, &out_path)?;
        if first_out.is_none() {
            first_out = Some(out_path);
        }
    }
    Ok(first_out)
}

/// K7 (C09/I2): rasterize a completed job's OpenPose frames at most once per job.
///
/// Only `status == "completed"` with a non-empty `result.openpose_frames` array is considered.
/// The job id enters the cache only after a *successful* rasterization, so a failed attempt is
/// retried on the next poll and a `running` poll (where `result` is null) never poisons it.
/// Frames without `out_png` write nothing, so they are neither cached nor reported as `written`.
fn rasterize_completed_job_once(
    res: &mut Value,
    allowed_roots: &[PathBuf],
    state: &mut PostProcessState,
) -> Result<(), McpError> {
    if res.get("status").and_then(|v| v.as_str()) != Some("completed") {
        return Ok(());
    }
    let has_frames = res
        .get("result")
        .and_then(|r| r.get("openpose_frames"))
        .and_then(|f| f.as_array())
        .map(|a| !a.is_empty())
        .unwrap_or(false);
    if !has_frames {
        return Ok(());
    }
    let job_id = res
        .get("job_id")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string());
    if let Some(id) = &job_id {
        if state.rasterized_jobs.contains(id) {
            if let Some(obj) = res.as_object_mut() {
                obj.insert("openpose_rasterized".to_string(), json!("cached"));
            }
            return Ok(());
        }
    }
    let frames = res["result"]["openpose_frames"].clone();
    if rasterize_openpose_frames(&frames, allowed_roots)?.is_none() {
        // A success response can omit out_png (e.g. a mock bridge): nothing was written, so no claim/cache entry.
        return Ok(());
    }
    if let Some(id) = job_id {
        state.rasterized_jobs.insert(id);
    }
    if let Some(obj) = res.as_object_mut() {
        obj.insert("openpose_rasterized".to_string(), json!("written"));
    }
    Ok(())
}

pub fn apply_post_process(
    hint: PostProcessHint,
    cmd: &str,
    params: &Value,
    mut res: Value,
    cfg: &Config,
    state: &mut PostProcessState,
) -> Result<ToolCallResult, McpError> {
    match hint {
        PostProcessHint::QuadView {
            output_path,
            return_image,
        } => {
            let safe_output = validate_path(&output_path, &cfg.allowed_roots, PathAccess::Write)?;
            let parts = res
                .get("quad_part_paths")
                .and_then(|v| v.as_array())
                .ok_or_else(|| McpError::new(ErrorCode::IoError, "Missing quad_part_paths"))?;
            if parts.len() != 4 {
                return Err(McpError::new(
                    ErrorCode::IoError,
                    format!("Expected 4 quad_part_paths, got {}", parts.len()),
                ));
            }
            let mut safe_parts = Vec::with_capacity(4);
            for (idx, part) in parts.iter().enumerate() {
                let raw = part.as_str().ok_or_else(|| {
                    McpError::new(
                        ErrorCode::IoError,
                        format!("quad_part_paths[{}] must be a string", idx),
                    )
                })?;
                safe_parts.push(validate_path(
                    Path::new(raw),
                    &cfg.allowed_roots,
                    PathAccess::Read,
                )?);
            }
            let dims = png_ops::stitch_quad_view(
                [
                    safe_parts[0].as_path(),
                    safe_parts[1].as_path(),
                    safe_parts[2].as_path(),
                    safe_parts[3].as_path(),
                ],
                &safe_output,
            )?;
            if let Some(obj) = res.as_object_mut() {
                obj.insert(
                    "quad_view_path".to_string(),
                    Value::String(safe_output.to_string_lossy().into_owned()),
                );
                obj.insert("stitched_size".to_string(), json!([dims.0, dims.1]));
            }
            if return_image {
                let b64 = png_ops::make_preview_png_base64(&safe_output, 1024)?;
                return Ok(ToolCallResult::ok_json_with_image(&res, b64));
            }
            Ok(ToolCallResult::ok_json(&res))
        }
        PostProcessHint::CameraOrSequence { return_image } => {
            let first_op = if let Some(frames) = res.get("openpose_frames") {
                rasterize_openpose_frames(frames, &cfg.allowed_roots)?
            } else {
                None
            };
            if return_image {
                let preview_candidate = res
                    .get("preview_image_path")
                    .and_then(|v| v.as_str())
                    .map(PathBuf::from)
                    .or_else(|| {
                        res.get("files").and_then(|f| f.as_object()).and_then(|m| {
                            ["beauty", "lineart", "clay", "normal", "depth"]
                                .iter()
                                .find_map(|k| m.get(*k).and_then(|v| v.as_str()).map(PathBuf::from))
                        })
                    })
                    .or_else(|| {
                        res.get("files")
                            .and_then(|f| f.get("silhouette_mask"))
                            .and_then(|m| m.as_object())
                            .and_then(|mask_map| {
                                if mask_map.len() == 1 {
                                    mask_map
                                        .values()
                                        .next()
                                        .and_then(|v| v.as_str())
                                        .filter(|s| !s.is_empty())
                                        .map(PathBuf::from)
                                } else {
                                    None
                                }
                            })
                    })
                    .or(first_op);
                if let Some(raw_pp) = preview_candidate {
                    let safe_pp = validate_path(&raw_pp, &cfg.allowed_roots, PathAccess::Read)?;
                    if safe_pp.exists() {
                        let b64 = png_ops::make_preview_png_base64(&safe_pp, 1024)?;
                        return Ok(ToolCallResult::ok_json_with_image(&res, b64));
                    }
                }
            }
            Ok(ToolCallResult::ok_json(&res))
        }
        PostProcessHint::Storyboard {
            output_path,
            columns,
            return_image,
        } => {
            let safe_output = validate_path(&output_path, &cfg.allowed_roots, PathAccess::Write)?;
            let parts = res
                .get("storyboard_part_paths")
                .and_then(|v| v.as_array())
                .ok_or_else(|| {
                    McpError::new(ErrorCode::IoError, "Missing storyboard_part_paths")
                })?;
            let mut path_bufs = Vec::with_capacity(parts.len());
            for (idx, part) in parts.iter().enumerate() {
                let raw = part.as_str().ok_or_else(|| {
                    McpError::new(
                        ErrorCode::IoError,
                        format!("storyboard_part_paths[{}] must be a string", idx),
                    )
                })?;
                path_bufs.push(validate_path(
                    Path::new(raw),
                    &cfg.allowed_roots,
                    PathAccess::Read,
                )?);
            }
            let path_refs: Vec<&Path> = path_bufs.iter().map(|p| p.as_path()).collect();
            let dims = png_ops::stitch_storyboard(&path_refs, columns, &safe_output)?;
            if let Some(obj) = res.as_object_mut() {
                obj.insert(
                    "storyboard_path".to_string(),
                    Value::String(safe_output.to_string_lossy().into_owned()),
                );
                obj.insert("stitched_size".to_string(), json!([dims.0, dims.1]));
            }
            if return_image {
                let b64 = png_ops::make_preview_png_base64(&safe_output, 1024)?;
                return Ok(ToolCallResult::ok_json_with_image(&res, b64));
            }
            Ok(ToolCallResult::ok_json(&res))
        }
        PostProcessHint::OpenPoseProject {
            output_path,
            return_image,
            format,
        } => {
            let w = canvas_dim(res.get("width"), 1280, "width")?;
            let h = canvas_dim(res.get("height"), 720, "height")?;
            let people_val = res.get("people").cloned().unwrap_or_else(|| json!([]));
            let people: Vec<OpenPosePerson> = serde_json::from_value(people_val).map_err(|e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Failed parsing project_joints_2d people: {}", e),
                )
            })?;
            // schemas::validate_tool_call already assigns a per-call unique path for
            // return_image; this fallback only guards direct callers.
            let target_png = output_path.or_else(|| {
                if return_image {
                    Some(schemas::unique_openpose_preview(&cfg.default_output_root()))
                } else {
                    None
                }
            });
            if let Some(raw_tp) = target_png {
                let _ = png_ops::checked_canvas_len(w, h)?;
                let tp = validate_path(&raw_tp, &cfg.allowed_roots, PathAccess::Write)?;
                png_ops::rasterize_openpose(&people, w, h, &format, &tp)?;
                if let Some(obj) = res.as_object_mut() {
                    obj.insert(
                        "openpose_png_path".to_string(),
                        Value::String(tp.to_string_lossy().into_owned()),
                    );
                }
                if return_image {
                    let b64 = png_ops::make_preview_png_base64(&tp, 1024)?;
                    return Ok(ToolCallResult::ok_json_with_image(&res, b64));
                }
            }
            Ok(ToolCallResult::ok_json(&res))
        }
        PostProcessHint::None => {
            // Also post-process openpose_frames if render_capture(mode="job_status") completed a sequence
            if cmd == "render_capture"
                && params.get("mode").and_then(|v| v.as_str()) == Some("job_status")
            {
                rasterize_completed_job_once(&mut res, &cfg.allowed_roots, state)?;
            }
            Ok(ToolCallResult::ok_json(&res))
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::mcp::ToolContent;

    struct TempDir(PathBuf);
    impl TempDir {
        fn new(tag: &str) -> Self {
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos();
            let dir = std::env::temp_dir().join(format!(
                "mcp_pp_{}_{}_{}",
                tag,
                std::process::id(),
                nanos
            ));
            std::fs::create_dir_all(&dir).unwrap();
            Self(dir)
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }

    fn people() -> Value {
        json!([
            {"armature": "A", "joints": [
                {"index": 1, "name": "neck", "u": 0.25, "v": 0.30, "occluded": false, "in_frame": true},
                {"index": 2, "name": "r_shoulder", "u": 0.35, "v": 0.30, "occluded": false, "in_frame": true}
            ]},
            {"armature": "B", "joints": [
                {"index": 1, "name": "neck", "u": 0.65, "v": 0.30, "occluded": false, "in_frame": true},
                {"index": 2, "name": "r_shoulder", "u": 0.75, "v": 0.30, "occluded": false, "in_frame": true}
            ]}
        ])
    }

    fn frame(out_png: &Path) -> Value {
        json!({
            "width": 64, "height": 48, "format": "COCO18",
            "out_png": out_png.to_string_lossy(), "people": people()
        })
    }

    fn completed(job_id: &str, out_png: &Path) -> Value {
        json!({"job_id": job_id, "status": "completed", "result": {"openpose_frames": [frame(out_png)]}})
    }

    fn poll_with_root(root: &Path, state: &mut PostProcessState, res: Value) -> Result<Value, McpError> {
        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![root.to_path_buf()];
        let out = apply_post_process(
            PostProcessHint::None,
            "render_capture",
            &json!({"mode": "job_status"}),
            res,
            &cfg,
            state,
        )?;
        let ToolContent::Text { text } = &out.content[0] else {
            panic!("expected text content");
        };
        Ok(serde_json::from_str(text).unwrap())
    }

    #[test]
    fn test_c09_job_status_rasterizes_openpose_once_per_job() {
        let tmp = TempDir::new("once");
        let png = tmp.0.join("op_0001.png");
        let mut state = PostProcessState::default();

        let first = poll_with_root(&tmp.0, &mut state, completed("job_1_1", &png)).unwrap();
        assert!(png.exists(), "first completed poll must write the PNG");
        assert_eq!(first["openpose_rasterized"], "written");

        std::fs::write(&png, b"marker").unwrap();
        let second = poll_with_root(&tmp.0, &mut state, completed("job_1_1", &png)).unwrap();
        assert_eq!(
            std::fs::read(&png).unwrap(),
            b"marker",
            "second poll must not rasterize again"
        );
        assert_eq!(second["openpose_rasterized"], "cached");
    }

    #[test]
    fn test_c09_distinct_jobs_rasterize_independently() {
        let tmp = TempDir::new("distinct");
        let png_a = tmp.0.join("a.png");
        let png_b = tmp.0.join("b.png");
        let mut state = PostProcessState::default();
        assert_eq!(
            poll_with_root(&tmp.0, &mut state, completed("job_1_1", &png_a)).unwrap()["openpose_rasterized"],
            "written"
        );
        assert_eq!(
            poll_with_root(&tmp.0, &mut state, completed("job_2_2", &png_b)).unwrap()["openpose_rasterized"],
            "written"
        );
        assert!(png_a.exists() && png_b.exists());
    }

    #[test]
    fn test_c09_running_poll_does_not_poison_cache() {
        let tmp = TempDir::new("running");
        let png = tmp.0.join("op_0001.png");
        let mut state = PostProcessState::default();

        let running = poll_with_root(
            &tmp.0,
            &mut state,
            json!({"job_id": "job_1_1", "status": "running", "result": null}),
        )
        .unwrap();
        assert!(!png.exists());
        assert!(running.get("openpose_rasterized").is_none());
        assert!(
            state.rasterized_jobs.is_empty(),
            "running poll must not touch the cache"
        );

        let done = poll_with_root(&tmp.0, &mut state, completed("job_1_1", &png)).unwrap();
        assert!(png.exists());
        assert_eq!(done["openpose_rasterized"], "written");

        // Completed job without frames never enters the cache either.
        let empty = poll_with_root(
            &tmp.0,
            &mut state,
            json!({"job_id": "job_9_9", "status": "completed", "result": {"openpose_frames": []}}),
        )
        .unwrap();
        assert!(empty.get("openpose_rasterized").is_none());
        assert!(!state.rasterized_jobs.contains("job_9_9"));
        assert_eq!(state.rasterized_jobs.len(), 1);
    }

    #[test]
    fn test_c09_failed_rasterize_retries_next_poll() {
        let tmp = TempDir::new("retry");
        let blocker = tmp.0.join("blocker.txt");
        std::fs::write(&blocker, b"x").unwrap();
        let bad = blocker.join("op.png");
        let good = tmp.0.join("op_good.png");
        let mut state = PostProcessState::default();

        let err = poll_with_root(&tmp.0, &mut state, completed("job_1_1", &bad)).unwrap_err();
        assert_eq!(err.code, ErrorCode::IoError);
        assert!(
            state.rasterized_jobs.is_empty(),
            "failed rasterization must not be cached"
        );

        let ok = poll_with_root(&tmp.0, &mut state, completed("job_1_1", &good)).unwrap();
        assert!(good.exists());
        assert_eq!(ok["openpose_rasterized"], "written");
        assert!(state.rasterized_jobs.contains("job_1_1"));
    }

    #[test]
    fn test_c09_completed_without_out_png_is_not_reported_written() {
        let tmp = TempDir::new("no_out");
        let mut state = PostProcessState::default();
        let res = json!({
            "job_id": "job_1_1", "status": "completed",
            "result": {"openpose_frames": [{
                "width": 64, "height": 48, "format": "COCO18", "people": people()
            }]}
        });
        let first = poll_with_root(&tmp.0, &mut state, res.clone()).unwrap();
        assert!(
            first.get("openpose_rasterized").is_none(),
            "nothing was written, so no written claim: {}",
            first
        );
        assert!(
            state.rasterized_jobs.is_empty(),
            "a frame without out_png must not enter the cache"
        );
        let second = poll_with_root(&tmp.0, &mut state, res).unwrap();
        assert!(second.get("openpose_rasterized").is_none(), "{}", second);
        assert!(state.rasterized_jobs.is_empty());
    }

    #[test]
    fn test_openpose_dimension_overflow_rejected() {
        let tmp = TempDir::new("dims");
        let png = tmp.0.join("op.png");
        let mut state = PostProcessState::default();
        for (w, h) in [
            (4_294_967_296u64, 48u64),
            (64, 4_294_967_296u64),
            (0, 48),
            (64, 0),
        ] {
            let res = json!({
                "job_id": "job_7_7", "status": "completed",
                "result": {"openpose_frames": [{
                    "width": w, "height": h, "format": "COCO18",
                    "out_png": png.to_string_lossy(), "people": people()
                }]}
            });
            let err = poll_with_root(&tmp.0, &mut state, res).unwrap_err();
            assert_eq!(err.code, ErrorCode::IoError, "{}x{}", w, h);
            assert!(!png.exists());
        }
        // Product overflow / maximum pixel bound returns INVALID_PARAMS without panicking.
        for (w, h) in [(65536u64, 65536u64), (4097, 4096)] {
            let res = json!({
                "job_id": "job_8_8", "status": "completed",
                "result": {"openpose_frames": [{
                    "width": w, "height": h, "format": "COCO18",
                    "out_png": png.to_string_lossy(), "people": people()
                }]}
            });
            let err = poll_with_root(&tmp.0, &mut state, res).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}x{}", w, h);
            assert!(!png.exists());
        }
        // project_joints_2d path: same guard on the response width/height.
        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![tmp.0.clone()];
        let err = apply_post_process(
            PostProcessHint::OpenPoseProject {
                output_path: Some(png.clone()),
                return_image: false,
                format: "COCO18".to_string(),
            },
            "armature_pose",
            &json!({}),
            json!({"width": 4_294_967_296u64, "height": 48, "people": people()}),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::IoError);
        assert!(!png.exists());
    }

    #[test]
    fn test_p0_postprocess_rejects_bridge_response_paths_outside_allowed_roots() {
        let allowed = TempDir::new("pp_allowed");
        let outside = TempDir::new("pp_outside");
        let evil_out = outside.0.join("escape.png");
        let outside_tile = outside.0.join("secret.png");
        png_ops::rasterize_openpose(&[], 4, 4, "COCO18", &outside_tile).unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![allowed.0.clone()];
        let mut state = PostProcessState::default();

        // 1. Rogue bridge openpose_frames out_png outside allowed_roots must fail without writing
        let err = apply_post_process(
            PostProcessHint::CameraOrSequence { return_image: true },
            "render_capture",
            &json!({"mode": "camera"}),
            json!({"openpose_frames": [frame(&evil_out)]}),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        assert!(!evil_out.exists(), "rogue out_png must not be written outside roots");

        // 2. Rogue bridge preview_image_path outside allowed_roots must fail without reading
        let err = apply_post_process(
            PostProcessHint::CameraOrSequence { return_image: true },
            "render_capture",
            &json!({"mode": "camera"}),
            json!({"preview_image_path": outside_tile.to_string_lossy()}),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);

        // 3. Rogue bridge quad_part_paths outside allowed_roots must fail
        let err = apply_post_process(
            PostProcessHint::QuadView {
                output_path: allowed.0.join("quad.png"),
                return_image: true,
            },
            "render_capture",
            &json!({"mode": "quad_view"}),
            json!({
                "quad_part_paths": [
                    outside_tile.to_string_lossy(),
                    outside_tile.to_string_lossy(),
                    outside_tile.to_string_lossy(),
                    outside_tile.to_string_lossy()
                ]
            }),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);

        // 4. Rogue bridge storyboard_part_paths outside allowed_roots must fail
        let err = apply_post_process(
            PostProcessHint::Storyboard {
                output_path: allowed.0.join("sb.png"),
                columns: 1,
                return_image: false,
            },
            "render_capture",
            &json!({"mode": "storyboard"}),
            json!({"storyboard_part_paths": [outside_tile.to_string_lossy()]}),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
    }

    #[test]
    fn test_wave7_metadata_only_8k_openpose_projection() {
        let tmp = TempDir::new("wave7_8k");
        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![tmp.0.clone()];
        let mut state = PostProcessState::default();
        let res = json!({"width": 7680, "height": 4320, "people": people()});
        let out = apply_post_process(
            PostProcessHint::OpenPoseProject {
                output_path: None,
                return_image: false,
                format: "COCO18".to_string(),
            },
            "armature_pose",
            &json!({}),
            res,
            &cfg,
            &mut state,
        )
        .unwrap();
        assert!(!out.is_error);
        let ToolContent::Text { text } = &out.content[0] else {
            panic!("expected text content");
        };
        let parsed: Value = serde_json::from_str(text).unwrap();
        assert_eq!(parsed["width"], 7680);
        assert_eq!(parsed["height"], 4320);
        assert_eq!(parsed["people"].as_array().unwrap().len(), 2);

        let png = tmp.0.join("too_big.png");
        let err = apply_post_process(
            PostProcessHint::OpenPoseProject {
                output_path: Some(png.clone()),
                return_image: false,
                format: "COCO18".to_string(),
            },
            "armature_pose",
            &json!({}),
            json!({"width": 7680, "height": 4320, "people": people()}),
            &cfg,
            &mut state,
        )
        .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert!(!png.exists());
    }

    #[test]
    fn test_wave7_silhouette_mask_single_preview_fallback() {
        let tmp = TempDir::new("wave7_mask");
        let mut cfg = Config::from_lookup(|_| None);
        cfg.allowed_roots = vec![tmp.0.clone()];
        let mut state = PostProcessState::default();
        let mask = tmp.0.join("mask_0001.png");
        png_ops::rasterize_openpose(&[], 8, 8, "COCO18", &mask).unwrap();

        let out = apply_post_process(
            PostProcessHint::CameraOrSequence { return_image: true },
            "render_capture",
            &json!({"mode": "camera"}),
            json!({
                "preview_image_path": null,
                "files": {"silhouette_mask": {"Hero": mask.to_string_lossy()}}
            }),
            &cfg,
            &mut state,
        )
        .unwrap();
        assert!(
            out.content
                .iter()
                .any(|c| matches!(c, ToolContent::Image { .. })),
            "single silhouette mask must produce an inline preview"
        );

        let mask2 = tmp.0.join("mask_0002.png");
        png_ops::rasterize_openpose(&[], 8, 8, "COCO18", &mask2).unwrap();
        let out2 = apply_post_process(
            PostProcessHint::CameraOrSequence { return_image: true },
            "render_capture",
            &json!({"mode": "camera"}),
            json!({
                "preview_image_path": null,
                "files": {"silhouette_mask": {
                    "Hero": mask.to_string_lossy(),
                    "Villain": mask2.to_string_lossy()
                }}
            }),
            &cfg,
            &mut state,
        )
        .unwrap();
        assert_eq!(
            out2.content.len(),
            1,
            "ambiguous multi-mask output must not pick a preview"
        );
    }
}
