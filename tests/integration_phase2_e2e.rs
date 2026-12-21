mod common;

use common::{free_port, read_rpc, send_rpc, wait_exit, McpChild, RpcReader, TempDirGuard};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

fn write_tiny_png(path: &Path) {
    let file = std::fs::File::create(path).unwrap();
    let w = std::io::BufWriter::new(file);
    let mut encoder = png::Encoder::new(w, 4, 4);
    encoder.set_color(png::ColorType::Rgba);
    encoder.set_depth(png::BitDepth::Eight);
    let mut writer = encoder.write_header().unwrap();
    let data = [120u8, 180u8, 220u8, 255u8].repeat(16);
    writer.write_image_data(&data).unwrap();
}

fn parse_tool_json(resp: &Value) -> Value {
    let text = resp["result"]["content"][0]["text"]
        .as_str()
        .expect("expected text block in tool result");
    serde_json::from_str(text).expect("expected valid JSON tool text payload")
}

#[test]
fn test_phase2_drama_storyboard_mock_video_and_all_passes_e2e() {
    let port = free_port();
    let tmp_guard = TempDirGuard::new("p2");
    let base_tmp = tmp_guard.path().to_path_buf();
    let out_dir = base_tmp.join("comfy_out");
    std::fs::create_dir_all(&out_dir).unwrap();
    let ref_png = base_tmp.join("ref_concept.png");
    write_tiny_png(&ref_png);

    let (mut guard, mut stdin, mut stdout) = McpChild::spawn_headless(port, &base_tmp).into_parts();

    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
    );
    let init_resp = read_rpc(&mut stdout);
    assert_eq!(init_resp["id"], 1);
    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "method": "notifications/initialized"}),
    );

    let call_tool = |id: u64,
                     name: &str,
                     args: Value,
                     stdin: &mut std::process::ChildStdin,
                     stdout: &mut RpcReader|
     -> Value {
        send_rpc(
            stdin,
            &json!({"jsonrpc": "2.0", "id": id, "method": "tools/call", "params": {"name": name, "arguments": args}}),
        );
        read_rpc(stdout)
    };

    // 1. Scene setup triggers lazy headless Blender launch + verify status connected
    let r_set = call_tool(
        3,
        "scene_manage",
        json!({"action": "update_settings", "render_engine": "BLENDER_EEVEE", "samples": 2, "resolution_x": 160, "resolution_y": 90}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_set["result"]["isError"], false,
        "update_settings failed: {}",
        r_set
    );

    let r_st = call_tool(
        2,
        "blender_session",
        json!({"action": "status"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(r_st["result"]["isError"], false, "status failed: {}", r_st);
    assert_eq!(parse_tool_json(&r_st)["connected"], json!(true));

    // 2. Create 2 visible humanoids + 1 offscreen humanoid + full-body keyframe
    for (id, name, loc) in [
        (4u64, "Hero", json!([-1.4, 0.0, 0.0])),
        (5u64, "Villain", json!([1.4, 0.0, 0.0])),
        (6u64, "Extra", json!([0.0, -15.0, 0.0])),
    ] {
        let r = call_tool(
            id,
            "armature_pose",
            json!({"action": "create_humanoid", "name": name, "location": loc, "pose_preset": "standing"}),
            &mut stdin,
            &mut stdout,
        );
        assert_eq!(
            r["result"]["isError"], false,
            "create_humanoid {} failed: {}",
            name, r
        );
    }

    let r_kp = call_tool(
        7,
        "armature_pose",
        json!({"action": "keyframe_pose", "armature_name": "Hero_Rig", "frame": 1}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_kp["result"]["isError"], false,
        "keyframe_pose failed: {}",
        r_kp
    );

    // 3. Create 2 cameras, background image, Korean cuts, and camera orbit animation + handheld noise
    let r_ca = call_tool(
        8,
        "object_create",
        json!({"kind": "CAMERA", "name": "CamA", "location": [0.0, -6.0, 1.2]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_ca["result"]["isError"], false,
        "CamA create failed: {}",
        r_ca
    );
    let r_aim_a = call_tool(
        9,
        "camera_timeline",
        json!({"action": "aim_camera", "camera_name": "CamA", "target": [0.0, 0.0, 0.9]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_aim_a["result"]["isError"], false,
        "CamA aim failed: {}",
        r_aim_a
    );

    let r_cb = call_tool(
        10,
        "object_create",
        json!({"kind": "CAMERA", "name": "CamB", "location": [4.5, -3.5, 1.5]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_cb["result"]["isError"], false,
        "CamB create failed: {}",
        r_cb
    );
    let r_aim_b = call_tool(
        11,
        "camera_timeline",
        json!({"action": "aim_camera", "camera_name": "CamB", "target": [0.0, 0.0, 0.9]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_aim_b["result"]["isError"], false,
        "CamB aim failed: {}",
        r_aim_b
    );

    let r_bg = call_tool(
        12,
        "camera_timeline",
        json!({
            "action": "background_image",
            "camera_name": "CamA",
            "filepath": ref_png.to_string_lossy(),
            "alpha": 0.4,
            "display_depth": "BACK",
            "frame_method": "FIT"
        }),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_bg["result"]["isError"], false,
        "background_image failed: {}",
        r_bg
    );

    let r_c1 = call_tool(
        13,
        "camera_timeline",
        json!({"action": "cut_manage", "op": "create", "cut_name": "Cut1", "frame": 1, "camera_name": "CamA", "note": "오프닝 투샷"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_c1["result"]["isError"], false,
        "cut_manage Cut1 failed: {}",
        r_c1
    );

    let r_c2 = call_tool(
        14,
        "camera_timeline",
        json!({"action": "cut_manage", "op": "create", "cut_name": "Cut2", "frame": 3, "camera_name": "CamB", "note": "오르빗 리액션"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_c2["result"]["isError"], false,
        "cut_manage Cut2 failed: {}",
        r_c2
    );

    let r_anim = call_tool(
        15,
        "camera_timeline",
        json!({
            "action": "animate_camera",
            "camera_name": "CamB",
            "motion": "orbit",
            "start_frame": 3,
            "end_frame": 6,
            "target": [0.0, 0.0, 0.9],
            "angle_deg": 25.0,
            "handheld_strength": 0.05
        }),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_anim["result"]["isError"], false,
        "animate_camera failed: {}",
        r_anim
    );

    // 4. Storyboard stitched by Rust + inline image
    let sb_dir = out_dir.join("sb");
    let r_sb = call_tool(
        16,
        "render_capture",
        json!({"mode": "storyboard", "columns": 2, "return_image": true, "output_dir": sb_dir.to_string_lossy()}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_sb["result"]["isError"], false,
        "storyboard failed: {}",
        r_sb
    );
    assert!(
        sb_dir.join("storyboard.png").exists(),
        "storyboard.png missing"
    );
    assert!(r_sb["result"]["content"]
        .as_array()
        .unwrap()
        .iter()
        .any(|c| c["type"] == "image"));
    let sb_json = parse_tool_json(&r_sb);
    assert_eq!(sb_json["stitched_size"], json!([320, 90]));

    // 5. All 7 ComfyUI passes + shot_manifest.json + Rust-rasterized openpose + frustum-filtered masks
    let cam_dir = out_dir.join("cam_all7");
    let r_all7 = call_tool(
        17,
        "render_capture",
        json!({
            "mode": "camera",
            "camera_name": "CamA",
            "passes": ["beauty", "depth", "lineart", "normal", "clay", "silhouette_mask", "openpose"],
            "lineart_style": "fast_workbench",
            "frame": 1,
            "return_image": true,
            "output_dir": cam_dir.to_string_lossy()
        }),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_all7["result"]["isError"], false,
        "all-7 camera render failed: {}",
        r_all7
    );
    assert!(r_all7["result"]["content"]
        .as_array()
        .unwrap()
        .iter()
        .any(|c| c["type"] == "image"));
    for rel in [
        "shot_manifest.json",
        "beauty/beauty_0001.png",
        "depth/depth_0001.png",
        "lineart/lineart_0001.png",
        "normal/normal_0001.png",
        "clay/clay_0001.png",
        "masks/Hero/mask_0001.png",
        "masks/Villain/mask_0001.png",
        "openpose/openpose_0001.png",
    ] {
        assert!(
            cam_dir.join(rel).exists(),
            "missing expected output {}",
            rel
        );
    }
    assert!(
        !cam_dir.join("masks/Extra/mask_0001.png").exists(),
        "offscreen Extra mask must be filtered out"
    );

    // 6. Async 2-stage VSE mock_video + poll job_status until completed
    let mv_dir = out_dir.join("mv");
    let r_mv = call_tool(
        18,
        "render_capture",
        json!({
            "mode": "mock_video",
            "frame_start": 1,
            "frame_end": 4,
            "chunk_frames": 2,
            "output_dir": mv_dir.to_string_lossy()
        }),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_mv["result"]["isError"], false,
        "mock_video start failed: {}",
        r_mv
    );

    let deadline = Instant::now() + Duration::from_secs(60);
    let mut completed_payload: Option<Value> = None;
    let mut req_id = 100u64;
    while Instant::now() < deadline {
        req_id += 1;
        let st = call_tool(
            req_id,
            "render_capture",
            json!({"mode": "job_status"}),
            &mut stdin,
            &mut stdout,
        );
        assert_eq!(st["result"]["isError"], false, "job_status failed: {}", st);
        let payload = parse_tool_json(&st);
        let status_str = payload["status"].as_str().unwrap_or("");
        if status_str == "completed" {
            completed_payload = Some(payload);
            break;
        }
        assert_ne!(status_str, "failed", "mock_video job failed: {}", payload);
        std::thread::sleep(Duration::from_millis(50));
    }
    let mv_done = completed_payload.expect("mock_video job timed out");
    let mp4_path = PathBuf::from(mv_done["result"]["mp4_path"].as_str().unwrap());
    assert!(mp4_path.exists(), "mock_video.mp4 missing: {:?}", mp4_path);
    let mp4_bytes = std::fs::read(&mp4_path).unwrap();
    assert!(mp4_bytes.len() > 1024, "mp4 too small: {}", mp4_bytes.len());
    let hdr_len = mp4_bytes.len().min(64);
    assert!(
        mp4_bytes[..hdr_len].windows(4).any(|w| w == b"ftyp"),
        "missing MP4 ftyp header"
    );

    // 7. object_update.background_image is permanently redirected to camera_timeline (UNSUPPORTED)
    let r_p3 = call_tool(
        200,
        "object_update",
        json!({"name": "Hero_Mesh", "background_image": {"filepath": ref_png.to_string_lossy()}}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_p3["result"]["isError"], true,
        "expected background_image redirect error: {}",
        r_p3
    );
    let p3_text = r_p3["result"]["content"][0]["text"].as_str().unwrap_or("");
    assert!(
        p3_text.contains("camera_timeline"),
        "unexpected error: {}",
        p3_text
    );

    // 8. Clean shutdown
    let r_sd = call_tool(
        201,
        "blender_session",
        json!({"action": "shutdown"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_sd["result"]["isError"], false,
        "shutdown failed: {}",
        r_sd
    );
    drop(stdin);
    let status = wait_exit(&mut guard, std::time::Duration::from_secs(30));
    assert!(
        status.success(),
        "blender-mcp exited non-zero: {:?}",
        status
    );
}
