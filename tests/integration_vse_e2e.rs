//! Public-MCP end-to-end regression for the `vse_edit` tool on a real headless Blender 5.2.2.
//!
//! Everything is driven through `tools/call`; the test never imports bpy. Fixtures are tiny PNG
//! sequences and a generated PCM WAV under the guarded temp root, so the path allow-list is active.

mod common;

use common::{free_port, read_rpc, send_rpc, wait_exit, McpChild, RpcReader, TempDirGuard};
use serde_json::{json, Value};
use std::fs::File;
use std::io::BufWriter;
use std::path::{Path, PathBuf};
use std::time::Duration;

fn tool_text(resp: &Value) -> String {
    resp["result"]["content"][0]["text"]
        .as_str()
        .unwrap_or("")
        .to_string()
}

fn parse_tool_json(resp: &Value) -> Value {
    serde_json::from_str(&tool_text(resp)).expect("expected valid JSON tool text payload")
}

struct Session {
    stdin: std::process::ChildStdin,
    stdout: RpcReader,
    next_id: u64,
}

impl Session {
    fn call(&mut self, name: &str, args: Value) -> Value {
        self.next_id += 1;
        send_rpc(
            &mut self.stdin,
            &json!({"jsonrpc": "2.0", "id": self.next_id, "method": "tools/call", "params": {"name": name, "arguments": args}}),
        );
        let resp = read_rpc(&mut self.stdout);
        assert_eq!(resp["id"], self.next_id);
        resp
    }

    fn ok(&mut self, name: &str, args: Value) -> Value {
        let resp = self.call(name, args.clone());
        assert_eq!(
            resp["result"]["isError"], false,
            "{} {} failed: {}",
            name, args, resp
        );
        parse_tool_json(&resp)
    }

    fn err(&mut self, name: &str, args: Value) -> String {
        let resp = self.call(name, args.clone());
        assert_eq!(
            resp["result"]["isError"], true,
            "{} {} expected an error: {}",
            name, args, resp
        );
        tool_text(&resp)
    }
}

fn write_png(path: &Path, rgb: [u8; 3], width: u32, height: u32) {
    let file = File::create(path).unwrap();
    let writer = BufWriter::new(file);
    let mut encoder = png::Encoder::new(writer, width, height);
    encoder.set_color(png::ColorType::Rgb);
    encoder.set_depth(png::BitDepth::Eight);
    let mut png_writer = encoder.write_header().unwrap();
    let mut data = Vec::with_capacity((width * height * 3) as usize);
    for _ in 0..(width * height) {
        data.extend_from_slice(&rgb);
    }
    png_writer.write_image_data(&data).unwrap();
}

fn write_wav(path: &Path, seconds: f32) {
    let rate: u32 = 48_000;
    let frames: u32 = (rate as f32 * seconds) as u32;
    let data_len = frames * 2 * 2; // stereo, 16-bit
    let mut bytes = Vec::with_capacity(44 + data_len as usize);
    bytes.extend_from_slice(b"RIFF");
    bytes.extend_from_slice(&(36 + data_len).to_le_bytes());
    bytes.extend_from_slice(b"WAVEfmt ");
    bytes.extend_from_slice(&16u32.to_le_bytes());
    bytes.extend_from_slice(&1u16.to_le_bytes());
    bytes.extend_from_slice(&2u16.to_le_bytes());
    bytes.extend_from_slice(&rate.to_le_bytes());
    bytes.extend_from_slice(&(rate * 4).to_le_bytes());
    bytes.extend_from_slice(&4u16.to_le_bytes());
    bytes.extend_from_slice(&16u16.to_le_bytes());
    bytes.extend_from_slice(b"data");
    bytes.extend_from_slice(&data_len.to_le_bytes());
    for i in 0..frames {
        let sample = ((i as f32 * 0.031).sin() * 9000.0) as i16;
        bytes.extend_from_slice(&sample.to_le_bytes());
        bytes.extend_from_slice(&sample.to_le_bytes());
    }
    std::fs::write(path, bytes).unwrap();
}

fn make_sequence(dir: &Path, rgb: [u8; 3], count: u32) -> PathBuf {
    std::fs::create_dir_all(dir).unwrap();
    for i in 1..=count {
        write_png(&dir.join(format!("frame_{:04}.png", i)), rgb, 96, 54);
    }
    dir.join("frame_0001.png")
}

#[test]
fn test_vse_edit_public_mcp_e2e() {
    let port = free_port();
    let tmp_guard = TempDirGuard::new("vse");
    let base_tmp = tmp_guard.path().to_path_buf();
    let media_dir = base_tmp.join("media");
    let seq_a = make_sequence(&media_dir.join("seq_a"), [210, 60, 40], 8);
    let seq_b = make_sequence(&media_dir.join("seq_b"), [40, 90, 210], 8);
    let tone = media_dir.join("tone.wav");
    write_wav(&tone, 2.0);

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
    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    );
    let list_resp = read_rpc(&mut stdout);
    assert_eq!(
        list_resp["result"]["tools"].as_array().unwrap().len(),
        15,
        "vse_edit must be the 15th public tool"
    );
    common::assert_tool_surface(&list_resp);

    let mut s = Session {
        stdin,
        stdout,
        next_id: 10,
    };

    // 1. Dedicated scene, protected by the marker.
    let setup = s.ok(
        "vse_edit",
        json!({
            "action": "setup", "scene_name": "VSE_Edit", "fps": 12,
            "resolution_x": 640, "resolution_y": 360, "frame_start": 1,
            "frame_end": 24, "reset": true
        }),
    );
    assert_eq!(setup["scene"]["marked"], true);
    assert_eq!(setup["scene"]["fps"], 12.0);

    // 2. Two trimmed image sequences on different channels + a fade-in.
    let media = s.ok(
        "vse_edit",
        json!({
            "action": "add_media", "scene_name": "VSE_Edit",
            "items": [
                {"filepath": seq_a.to_string_lossy(), "name": "Shot_A", "kind": "image_sequence",
                 "frame_count": 8, "channel": 1, "timeline_start": 1,
                 "source_start_frame": 0, "source_end_frame": 8, "fit": "FIT", "fade_in_frames": 2},
                {"filepath": seq_b.to_string_lossy(), "name": "Shot_B", "kind": "image_sequence",
                 "frame_count": 8, "channel": 2, "timeline_start": 9,
                 "source_start_frame": 0, "source_end_frame": 8, "fit": "FIT"}
            ]
        }),
    );
    assert_eq!(media["items"][0]["frame_start"], 1);
    assert_eq!(media["items"][0]["frame_end"], 8);
    assert_eq!(media["items"][1]["frame_start"], 9);

    // 3. Korean subtitle with the packed system font.
    let subtitle = s.ok(
        "vse_edit",
        json!({
            "action": "subtitle", "scene_name": "VSE_Edit",
            "items": [{"text": "카메라 전환 시연", "name": "Sub_01", "channel": 6,
                       "timeline_start": 1, "duration_frames": 8, "font": "default",
                       "font_size": 34, "location_x": 0.5, "location_y": 0.12,
                       "anchor_x": "CENTER", "anchor_y": "BOTTOM", "box": true}]
        }),
    );
    assert_eq!(subtitle["items"][0]["text"], "카메라 전환 시연");
    assert_eq!(subtitle["items"][0]["font_packed"], true);

    // 4. BGM with volume + fades.
    let audio = s.ok(
        "vse_edit",
        json!({
            "action": "audio", "scene_name": "VSE_Edit",
            "items": [{"filepath": tone.to_string_lossy(), "name": "BGM", "channel": 7,
                       "timeline_start": 1, "duration_frames": 16, "volume": 0.5,
                       "fade_in_frames": 2, "fade_out_frames": 2}]
        }),
    );
    assert_eq!(audio["items"][0]["volume"], 0.5);
    assert_eq!(audio["items"][0]["fades"]["property"], "volume");

    // 5. Cross dissolve (moves Shot_B onto the overlap) + colour grade.
    let cross = s.ok(
        "vse_edit",
        json!({"action": "transition", "scene_name": "VSE_Edit", "kind": "cross",
               "from_strip": "Shot_A", "to_strip": "Shot_B", "overlap_frames": 3, "channel": 3}),
    );
    assert_eq!(cross["result"]["frame_start"], 6);
    assert_eq!(cross["result"]["frame_end"], 8);
    let color = s.ok(
        "vse_edit",
        json!({"action": "color", "scene_name": "VSE_Edit", "all_strips": true,
               "brightness": 1.05, "saturation": 1.1,
               "tint": [1.0, 0.96, 0.92], "tint_strength": 0.15}),
    );
    assert!(color["global_grade"]["name"]
        .as_str()
        .unwrap()
        .contains("vse_grade"));

    // 6. Timeline reports all strips, keyframes and no missing media.
    let timeline = s.ok(
        "vse_edit",
        json!({"action": "timeline", "scene_name": "VSE_Edit"}),
    );
    let names: Vec<String> = timeline["strips"]
        .as_array()
        .unwrap()
        .iter()
        .map(|s| s["name"].as_str().unwrap().to_string())
        .collect();
    for expected in [
        "Shot_A",
        "Shot_B",
        "Sub_01",
        "BGM",
        "_vse_grade",
        "Xfade_Shot_A_Shot_B",
    ] {
        assert!(
            names.iter().any(|n| n == expected),
            "missing strip {} in {:?}",
            expected,
            names
        );
    }
    assert_eq!(timeline["missing_media"], json!([]));
    let shot_a = timeline["strips"]
        .as_array()
        .unwrap()
        .iter()
        .find(|s| s["name"] == "Shot_A")
        .unwrap();
    assert!(shot_a["keyframes"]["blend_alpha"].is_array());

    // 7. Render the VSE to PNG + mixed WAV without an encoder.
    let render_dir = base_tmp.join("render");
    let render = s.ok(
        "vse_edit",
        json!({"action": "render", "scene_name": "VSE_Edit",
               "output_dir": render_dir.to_string_lossy(), "frame_start": 1, "frame_end": 14,
               "fps": 12, "resolution_x": 640, "resolution_y": 360,
               "encode": false, "audio": true}),
    );
    assert_eq!(render["frame_count"], 14);
    assert_eq!(
        std::fs::read_dir(render_dir.join("frames"))
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().starts_with("frame_"))
            .count(),
        14
    );
    assert!(Path::new(render["audio"]["path"].as_str().unwrap()).exists());
    assert_eq!(render["processing"]["vse_frames"]["gpu_used"], false);
    assert_eq!(render["processing"]["final_encode"]["cpu_fallback"], false);

    // 8. Save a relative-path project and reopen it from the saved location.
    let project_dir = base_tmp.join("project");
    std::fs::create_dir_all(&project_dir).unwrap();
    let blend = project_dir.join("vse_edit.blend");
    let saved = s.ok(
        "vse_edit",
        json!({"action": "save", "scene_name": "VSE_Edit",
               "filepath": blend.to_string_lossy(), "make_relative": true}),
    );
    assert!(blend.exists());
    assert_eq!(saved["missing_media"], json!([]));
    let media_list = saved["media"].as_array().unwrap();
    assert!(
        media_list.len() >= 3,
        "expected movie/audio/image media: {}",
        saved
    );
    assert!(
        media_list.iter().all(|m| m["relative"] == true),
        "all media must be relative after save: {}",
        saved
    );
    assert!(
        saved["fonts"]
            .as_array()
            .unwrap()
            .iter()
            .any(|f| f["packed"] == true),
        "the Korean font must be packed: {}",
        saved
    );

    s.ok(
        "scene_manage",
        json!({"action": "open_file", "filepath": blend.to_string_lossy(), "use_scripts": false}),
    );
    let reopened = s.ok(
        "vse_edit",
        json!({"action": "timeline", "scene_name": "VSE_Edit"}),
    );
    assert_eq!(
        reopened["missing_media"],
        json!([]),
        "relative media must resolve after reopening: {}",
        reopened
    );
    let reopen_render_dir = base_tmp.join("reopen_render");
    let reopened_render = s.ok(
        "vse_edit",
        json!({"action": "render", "scene_name": "VSE_Edit",
               "output_dir": reopen_render_dir.to_string_lossy(),
               "frame_start": 1, "frame_end": 3, "encode": false, "audio": true}),
    );
    assert_eq!(reopened_render["frame_count"], 3);
    assert!(Path::new(reopened_render["audio"]["path"].as_str().unwrap()).exists());

    // 9. Conflict/invalid-range checks stay errors through the public tool.
    let conflict = s.err(
        "vse_edit",
        json!({"action": "setup", "scene_name": "VSE_Edit", "fps": 12}),
    );
    assert!(conflict.contains("CONFLICT"), "{}", conflict);
    let bad_range = s.err(
        "vse_edit",
        json!({"action": "add_media", "scene_name": "VSE_Edit",
               "items": [{"filepath": seq_a.to_string_lossy(), "name": "Bad",
                          "kind": "image_sequence", "frame_count": 8, "channel": 1,
                          "timeline_start": 1, "source_start_frame": 6, "source_end_frame": 2}]}),
    );
    assert!(bad_range.contains("INVALID_PARAMS"), "{}", bad_range);

    s.ok("blender_session", json!({"action": "shutdown"}));
    drop(s.stdin);
    let status = wait_exit(&mut guard, Duration::from_secs(30));
    assert!(status.success(), "blender-mcp exited with {:?}", status);
}
