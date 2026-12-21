//! Contract E2E for the 30-finding audit remediation (real headless Blender, real stdio server).
//!
//! `test_audit_contracts_e2e` walks the Rust <-> Python seams that unit tests on either side cannot
//! see; `test_projection_and_depth_pixels_e2e` checks real pixels of a known geometry (audit 5-10)
//! instead of "a file exists".

mod common;

use common::{file_hash, free_port, McpChild, Png, TempDirGuard};
use serde_json::{json, Value};
use std::path::PathBuf;
use std::time::{Duration, Instant};

const EXIT_WAIT: Duration = Duration::from_secs(60);

fn tool_text(resp: &Value) -> String {
    resp["result"]["content"][0]["text"]
        .as_str()
        .unwrap_or("")
        .to_string()
}

fn parse_tool_json(resp: &Value) -> Value {
    serde_json::from_str(&tool_text(resp))
        .unwrap_or_else(|e| panic!("tool text is not JSON ({}): {}", e, tool_text(resp)))
}

struct Session {
    child: McpChild,
    next_id: u64,
}

impl Session {
    fn start(tag: &str) -> (TempDirGuard, Session) {
        let tmp = TempDirGuard::new(tag);
        let port = free_port();
        let mut child = McpChild::spawn_headless(port, tmp.path());
        child.initialize(Duration::from_secs(10));
        (
            tmp,
            Session {
                child,
                next_id: 100,
            },
        )
    }

    fn call(&mut self, name: &str, args: Value) -> Value {
        self.next_id += 1;
        let id = self.next_id;
        let resp = self.child.call_tool(id, name, args);
        assert_eq!(resp["id"], id);
        resp
    }

    fn ok(&mut self, name: &str, args: Value) -> Value {
        let resp = self.call(name, args.clone());
        assert_eq!(
            resp["result"]["isError"],
            false,
            "{} {} failed: {}\nstderr tail:\n{}",
            name,
            args,
            tool_text(&resp),
            self.child.stderr_tail()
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

    fn shutdown(&mut self) {
        let r = self.call("blender_session", json!({"action": "shutdown"}));
        assert_eq!(r["result"]["isError"], false, "shutdown failed: {}", r);
        let status = self.child.close_and_wait(EXIT_WAIT);
        assert!(
            status.success(),
            "blender-mcp exited non-zero: {:?}",
            status
        );
    }
}

fn path_of(v: &Value, what: &str) -> PathBuf {
    PathBuf::from(
        v.as_str()
            .unwrap_or_else(|| panic!("{} missing in {}", what, v)),
    )
}

fn wait_job(s: &mut Session, wanted: &str, timeout: Duration) -> Value {
    let deadline = Instant::now() + timeout;
    loop {
        let st = s.ok("render_capture", json!({"mode": "job_status"}));
        let status = st["status"].as_str().unwrap_or("");
        if status == wanted {
            return st;
        }
        assert!(
            !matches!(status, "failed" | "cancelled") && Instant::now() < deadline,
            "job did not reach '{}': {}",
            wanted,
            st
        );
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[test]
fn test_audit_contracts_e2e() {
    let (tmp, mut s) = Session::start("audit");
    let root = tmp.path().to_path_buf();

    s.ok(
        "scene_manage",
        json!({"action": "update_settings", "render_engine": "BLENDER_EEVEE", "samples": 2, "resolution_x": 160, "resolution_y": 90}),
    );

    // 1. C01: a delete naming a missing object is atomic: error, and the real object survives.
    s.ok(
        "object_create",
        json!({"kind": "MESH", "primitive": "CUBE", "name": "A"}),
    );
    let del_err = s.err("object_delete", json!({"names": ["A", "Missing"]}));
    assert!(
        del_err.contains("Missing"),
        "error must name the missing object: {}",
        del_err
    );
    let a = s.ok("object_read", json!({"name": "A"}));
    assert!(
        a.to_string().contains("\"A\""),
        "A must still exist after the failed delete: {}",
        a
    );

    // 2. B07: two non-ASCII cuts stay distinct (they used to collapse onto one sanitized name).
    s.ok(
        "object_create",
        json!({"kind": "CAMERA", "name": "CamCut", "location": [0, -5, 1.5]}),
    );
    for (name, frame) in [("가", 1), ("나", 10)] {
        s.ok(
            "camera_timeline",
            json!({"action": "cut_manage", "op": "create", "cut_name": name, "frame": frame, "camera_name": "CamCut"}),
        );
    }
    let cuts = s.ok(
        "camera_timeline",
        json!({"action": "cut_manage", "op": "read"}),
    );
    let names: Vec<String> = cuts["cuts"]
        .as_array()
        .expect("cuts array")
        .iter()
        .map(|c| c["name"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(names.len(), 2, "both cuts must survive: {}", cuts);
    assert!(
        names.contains(&"가".to_string()) && names.contains(&"나".to_string()),
        "{:?}",
        names
    );

    // 3. A04: extension/format mismatch is rejected by the Rust schema before Blender, no file.
    let obj_path = root.join("x.obj");
    let fmt_err = s.err(
        "scene_manage",
        json!({"action": "export_asset", "filepath": obj_path.to_string_lossy(), "format": "glb"}),
    );
    assert!(fmt_err.contains("INVALID_PARAMS"), "{}", fmt_err);
    assert!(
        !obj_path.exists(),
        "a rejected export must not create a file"
    );

    // 4. B12: a misspelt enum is an error, not a silent default.
    let ls_err = s.err(
        "render_capture",
        json!({"mode": "camera", "camera_name": "CamCut", "lineart_style": "TYPO", "output_dir": root.join("typo").to_string_lossy()}),
    );
    assert!(
        ls_err.contains("INVALID_PARAMS") && ls_err.contains("lineart_style"),
        "{}",
        ls_err
    );

    // Scene for the OpenPose steps.
    s.ok(
        "armature_pose",
        json!({"action": "create_humanoid", "name": "Hero", "pose_preset": "standing"}),
    );
    s.ok(
        "object_create",
        json!({"kind": "CAMERA", "name": "MainCam", "location": [0, -6.0, 1.2]}),
    );
    s.ok(
        "camera_timeline",
        json!({"action": "aim_camera", "camera_name": "MainCam", "target": [0, 0, 0.9]}),
    );

    // 5. C08: return_image without output_path gets a unique PNG per call; an earlier file is never overwritten.
    let p1 = s.ok(
        "armature_pose",
        json!({"action": "project_joints_2d", "armature_name": "Hero_Rig", "camera_name": "MainCam", "return_image": true}),
    );
    let png1 = path_of(&p1["openpose_png_path"], "openpose_png_path (1)");
    assert!(png1.exists(), "first preview missing: {:?}", png1);
    assert!(
        png1.starts_with(&root),
        "preview must live under the test's temp dir: {:?}",
        png1
    );
    let hash1 = file_hash(&png1);
    let p2 = s.ok(
        "armature_pose",
        json!({"action": "project_joints_2d", "armature_name": "Hero_Rig", "camera_name": "MainCam", "return_image": true}),
    );
    let png2 = path_of(&p2["openpose_png_path"], "openpose_png_path (2)");
    assert_ne!(png1, png2, "two calls must not share one preview path");
    assert!(png2.exists());
    assert_eq!(
        file_hash(&png1),
        hash1,
        "the first preview must be left untouched"
    );

    // 6. C09: a completed sequence's OpenPose PNGs are written once, then served as `cached`.
    let seq_dir = root.join("seq");
    let seq = s.ok(
        "render_capture",
        json!({
            "mode": "sequence", "camera_name": "MainCam", "passes": ["openpose"],
            "frame_start": 1, "frame_end": 2, "output_dir": seq_dir.to_string_lossy()
        }),
    );
    assert_eq!(seq["status"], "running", "{}", seq);
    let job_id = seq["job_id"].as_str().expect("job_id").to_string();
    assert!(
        job_id.starts_with("job_"),
        "job ids look like job_<ms>_<n>: {}",
        job_id
    );
    let first = wait_job(&mut s, "completed", Duration::from_secs(120));
    assert_eq!(first["job_id"], job_id);
    assert_eq!(
        first["openpose_rasterized"], "written",
        "first completed poll writes: {}",
        first
    );
    let frames = first["result"]["openpose_frames"]
        .as_array()
        .expect("openpose_frames");
    assert!(!frames.is_empty());
    let op_png = path_of(&frames[0]["out_png"], "openpose_frames[0].out_png");
    assert!(
        op_png.exists(),
        "rasterized OpenPose PNG missing: {:?}",
        op_png
    );
    let (mtime, hash) = (
        std::fs::metadata(&op_png).unwrap().modified().unwrap(),
        file_hash(&op_png),
    );
    std::thread::sleep(Duration::from_millis(1100)); // coarse FS timestamps: a rewrite would move mtime
    let second = s.ok("render_capture", json!({"mode": "job_status"}));
    assert_eq!(second["status"], "completed");
    assert_eq!(
        second["openpose_rasterized"], "cached",
        "second poll must not re-rasterize: {}",
        second
    );
    assert_eq!(
        std::fs::metadata(&op_png).unwrap().modified().unwrap(),
        mtime,
        "PNG mtime changed"
    );
    assert_eq!(file_hash(&op_png), hash, "PNG content changed");

    // 7. A03: include_bounds is honoured for a single object read (default on, explicit false off).
    let with = s.ok("object_read", json!({"name": "A"}));
    assert!(
        with.to_string().contains("world_bounds"),
        "default must include world_bounds: {}",
        with
    );
    let without = s.ok("object_read", json!({"name": "A", "include_bounds": false}));
    assert!(
        !without.to_string().contains("world_bounds"),
        "include_bounds=false must omit it: {}",
        without
    );

    // 8. Clean shutdown.
    s.shutdown();
}

/// 5-10: a known geometry must land on the expected pixels: a flat emissive plane at the origin,
/// seen from straight above. Centre = plane (near, bright colour), corners = world background (far).
#[test]
fn test_projection_and_depth_pixels_e2e() {
    let (tmp, mut s) = Session::start("pix");
    let out = tmp.path().join("pix_out");

    s.ok(
        "scene_manage",
        json!({"action": "update_settings", "render_engine": "BLENDER_EEVEE", "samples": 2, "resolution_x": 160, "resolution_y": 90}),
    );
    // The factory startup scene has a default Cube at the origin that would hide the plane.
    s.ok(
        "object_delete",
        json!({"names": ["Cube", "Light", "Camera"]}),
    );
    s.ok(
        "object_create",
        json!({"kind": "MESH", "primitive": "PLANE", "name": "Wall", "location": [0, 0, 0]}),
    );
    s.ok(
        "material_crud",
        json!({"action": "create", "name": "FlatRed", "base_color": [1.0, 0.0, 0.0, 1.0], "emission_color": [1.0, 0.0, 0.0, 1.0], "emission_strength": 1.0}),
    );
    s.ok(
        "material_crud",
        json!({"action": "assign", "name": "FlatRed", "object_name": "Wall"}),
    );
    s.ok(
        "object_create",
        json!({"kind": "CAMERA", "name": "FrontCam", "location": [0, 0, 6.0]}),
    );
    s.ok(
        "camera_timeline",
        json!({"action": "aim_camera", "camera_name": "FrontCam", "target": [0, 0, 0]}),
    );

    s.ok(
        "render_capture",
        json!({
            "mode": "camera", "camera_name": "FrontCam", "passes": ["beauty", "depth"],
            "frame": 1, "samples": 2, "output_dir": out.to_string_lossy()
        }),
    );

    let beauty = Png::open(&out.join("beauty").join("beauty_0001.png"));
    let depth = Png::open(&out.join("depth").join("depth_0001.png"));
    assert_eq!((beauty.width, beauty.height), (160, 90));
    assert_eq!((depth.width, depth.height), (160, 90));
    assert_eq!(depth.bit_depth, 16);

    let (cx, cy) = (80, 45);
    let corners = [(2, 2), (157, 2), (2, 87), (157, 87)];
    let centre = beauty.pixel(cx, cy);
    let bg = beauty.pixel(corners[0].0, corners[0].1);
    let dist =
        |a: &[u16], b: &[u16]| -> i32 { (0..3).map(|i| (a[i] as i32 - b[i] as i32).abs()).sum() };
    // Corners are the (uniform) world background; the plane in the centre is clearly different.
    for (x, y) in corners {
        let p = beauty.pixel(x, y);
        assert!(
            dist(&p, &bg) < 12,
            "corner {:?} {:?} should match the background {:?}",
            (x, y),
            p,
            bg
        );
        assert!(
            dist(&centre, &p) > 80,
            "centre {:?} must differ from corner {:?} {:?} (plane missing / projection wrong)",
            centre,
            (x, y),
            p
        );
    }
    assert!(
        centre[0] > centre[1] && centre[0] > centre[2],
        "the emissive plane is red: {:?}",
        centre
    );

    // Inverse-depth encoding: the near plane is larger than the far background at every corner.
    let d_centre = depth.pixel(cx, cy)[0];
    assert!(d_centre > 0, "centre depth must be non-zero");
    for (x, y) in corners {
        let d = depth.pixel(x, y)[0];
        assert!(
            d_centre > d,
            "centre depth {} must beat corner {:?} depth {}",
            d_centre,
            (x, y),
            d
        );
    }

    // The plane spans +-1 m at 6 m with a ~39.6 deg horizontal FOV: the plane region is about half the
    // image width and centred. Check that the left/right plane edges bracket the centre.
    let red_cols: Vec<u32> = (0..beauty.width)
        .filter(|&x| dist(&beauty.pixel(x, cy), &bg) > 60)
        .collect();
    let (lo, hi) = (
        *red_cols.first().expect("no red columns"),
        *red_cols.last().unwrap(),
    );
    let mid = (lo + hi) / 2;
    assert!(
        (mid as i32 - cx as i32).abs() <= 2,
        "plane not centred: columns {}..{}",
        lo,
        hi
    );
    let width_frac = (hi - lo + 1) as f64 / beauty.width as f64;
    assert!(
        (0.38..0.56).contains(&width_frac),
        "plane width fraction {} outside 38%..56%",
        width_frac
    );

    s.shutdown();
}

/// C03 across the real Rust <-> Python seam: an MCP cancel that arrives while the job-creating
/// `sequence` request is still executing must cancel *that* job (owner id `"<n>"` + job id), with
/// no help from the client. The first bridge call launches headless Blender, so the request stays
/// in flight long enough for the cancel to land inside its window deterministically.
#[test]
fn test_c03_inflight_cancel_stops_owned_job_real_bridge_e2e() {
    let (tmp, mut s) = Session::start("c03");
    let root = tmp.path().to_path_buf();
    let id = 1000;
    s.child.send_tool_call(
        id,
        "render_capture",
        json!({
            "mode": "sequence", "camera_name": "Camera", "passes": ["openpose"],
            "frame_start": 1, "frame_end": 60, "output_dir": root.join("seq_0").to_string_lossy()
        }),
    );
    std::thread::sleep(Duration::from_millis(100));
    s.child.send_cancel(json!(id));
    let resp = s.child.read_response(&json!(id), common::E2E_RECV_TIMEOUT);
    assert_eq!(
        resp["result"]["isError"],
        false,
        "unexpected failure: {}",
        tool_text(&resp)
    );
    let created = parse_tool_json(&resp);
    let job_id = created["job_id"].as_str().expect("job_id").to_string();

    let deadline = Instant::now() + Duration::from_secs(15);
    let mut last = Value::Null;
    while Instant::now() < deadline {
        last = s.ok("render_capture", json!({"mode": "job_status"}));
        if last["job_id"] == job_id && last["status"] != "running" {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    assert_eq!(
        last["status"], "cancelled",
        "job was not cancelled: {}",
        last
    );
    assert_eq!(last["job_id"], job_id);
    s.shutdown();
}
