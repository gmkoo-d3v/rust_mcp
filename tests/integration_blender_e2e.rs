mod common;

use common::{free_port, read_rpc, send_rpc, wait_exit, McpChild, RpcReader, TempDirGuard};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

#[test]
fn test_concurrent_ping_and_single_cut_comfyui_e2e() {
    let port = free_port();
    let tmp_guard = TempDirGuard::new("e2e");
    let base_tmp = tmp_guard.path().to_path_buf();
    let out_dir = base_tmp.join("comfy_out");
    std::fs::create_dir_all(&out_dir).unwrap();
    let (mut guard, mut stdin, mut stdout) = McpChild::spawn_headless(port, &base_tmp).into_parts();

    // 1. Control plane must respond immediately (< 2s even if Blender isn't started yet)
    let t0 = Instant::now();
    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
    );
    let init_resp = read_rpc(&mut stdout);
    assert_eq!(init_resp["id"], 1);
    assert!(
        t0.elapsed() < Duration::from_secs(2),
        "initialize took {:?}",
        t0.elapsed()
    );

    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    );
    let list_resp = read_rpc(&mut stdout);
    assert_eq!(list_resp["id"], 2);
    assert_eq!(list_resp["result"]["tools"].as_array().unwrap().len(), 15);
    common::assert_tool_surface(&list_resp);

    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "method": "notifications/initialized"}),
    );

    // Helper closure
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

    // 2. Scene setup + humanoid + camera + frame_shot
    let r1 = call_tool(
        10,
        "scene_manage",
        json!({"action": "update_settings", "render_engine": "BLENDER_EEVEE", "samples": 2, "resolution_x": 160, "resolution_y": 90}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r1["result"]["isError"], false,
        "update_settings failed: {}",
        r1
    );

    let r2 = call_tool(
        11,
        "object_create",
        json!({"kind": "MESH", "primitive": "CUBE", "name": "Floor", "location": [0, 0, -1], "scale": [5, 5, 0.5]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r2["result"]["isError"], false,
        "Floor create failed: {}",
        r2
    );

    let r3 = call_tool(
        12,
        "armature_pose",
        json!({"action": "create_humanoid", "name": "Hero", "pose_preset": "standing"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(r3["result"]["isError"], false, "Hero create failed: {}", r3);

    let r4 = call_tool(
        13,
        "object_create",
        json!({"kind": "CAMERA", "name": "MainCam", "location": [0, -4.5, 1.2]}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r4["result"]["isError"], false,
        "MainCam create failed: {}",
        r4
    );

    let r5 = call_tool(
        14,
        "camera_timeline",
        json!({"action": "frame_shot", "camera_name": "MainCam", "target_object": "Hero_Mesh", "shot_size": "full"}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(r5["result"]["isError"], false, "frame_shot failed: {}", r5);

    // 3. quad_view stitched by Rust + inline image
    let r_quad = call_tool(
        15,
        "render_capture",
        json!({"mode": "quad_view", "camera_name": "MainCam", "output_dir": out_dir.to_string_lossy(), "return_image": true}),
        &mut stdin,
        &mut stdout,
    );
    assert_eq!(
        r_quad["result"]["isError"], false,
        "quad_view failed: {}",
        r_quad
    );
    assert!(
        out_dir.join("quad_view.png").exists(),
        "quad_view.png missing"
    );
    assert!(r_quad["result"]["content"]
        .as_array()
        .unwrap()
        .iter()
        .any(|c| c["type"] == "image"));

    // 4. Slow single-cut EEVEE+depth+openpose render alongside immediate concurrent ping
    send_rpc(
        &mut stdin,
        &json!({
            "jsonrpc": "2.0",
            "id": 90,
            "method": "tools/call",
            "params": {
                "name": "render_capture",
                "arguments": {
                    "mode": "camera",
                    "camera_name": "MainCam",
                    "passes": ["beauty", "depth", "openpose"],
                    "frame": 1,
                    "return_image": true,
                    "output_dir": out_dir.to_string_lossy()
                }
            }
        }),
    );
    let ping_sent = Instant::now();
    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 91, "method": "ping"}),
    );

    let mut ping_elapsed = None;
    let mut render_resp = None;
    let mut order = Vec::new();
    for _ in 0..2 {
        let msg = read_rpc(&mut stdout);
        let id_num = msg["id"].as_u64().unwrap();
        order.push(id_num);
        if id_num == 91 {
            ping_elapsed = Some(ping_sent.elapsed());
        } else if id_num == 90 {
            render_resp = Some(msg);
        }
    }

    assert_eq!(
        order[0], 91,
        "ping must return before slow EEVEE render completes; order={:?}",
        order
    );
    assert!(
        ping_elapsed.unwrap() < Duration::from_secs(1),
        "ping blocked too long: {:?}",
        ping_elapsed
    );

    let r_cam = render_resp.unwrap();
    assert_eq!(
        r_cam["result"]["isError"], false,
        "camera render failed: {}",
        r_cam
    );
    assert!(r_cam["result"]["content"]
        .as_array()
        .unwrap()
        .iter()
        .any(|c| c["type"] == "image"));

    assert!(
        out_dir.join("shot_manifest.json").exists(),
        "shot_manifest.json missing"
    );
    assert!(
        out_dir.join("beauty").join("beauty_0001.png").exists(),
        "beauty_0001.png missing"
    );
    assert!(
        out_dir.join("depth").join("depth_0001.png").exists(),
        "depth_0001.png missing"
    );
    assert!(
        out_dir.join("openpose").join("openpose_0001.png").exists(),
        "openpose_0001.png missing"
    );

    // Verify 16-bit depth PNG via png crate
    let dfile = std::fs::File::open(out_dir.join("depth").join("depth_0001.png")).unwrap();
    let dinfo = png::Decoder::new(dfile).read_info().unwrap();
    assert_eq!(dinfo.info().bit_depth, png::BitDepth::Sixteen);

    // 5. Shutdown cleanly
    let r_sd = call_tool(
        99,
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
