mod common;

use common::{free_port, read_rpc, send_rpc, wait_exit, McpChild, RpcReader, TempDirGuard};
use serde_json::{json, Value};

fn tool_text(resp: &Value) -> String {
    resp["result"]["content"][0]["text"]
        .as_str()
        .unwrap_or("")
        .to_string()
}

fn parse_tool_json(resp: &Value) -> Value {
    serde_json::from_str(&tool_text(resp)).expect("expected valid JSON tool text payload")
}

fn vec3(v: &Value) -> [f64; 3] {
    let a = v
        .as_array()
        .unwrap_or_else(|| panic!("expected vec3, got {}", v));
    [
        a[0].as_f64().unwrap(),
        a[1].as_f64().unwrap(),
        a[2].as_f64().unwrap(),
    ]
}

fn assert_loc(actual: &Value, expected: [f64; 3], what: &str) {
    let a = vec3(actual);
    for i in 0..3 {
        assert!(
            (a[i] - expected[i]).abs() < 1e-4,
            "{} location mismatch: got {:?}, expected {:?}",
            what,
            a,
            expected
        );
    }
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
            "{} {} expected error: {}",
            name, args, resp
        );
        tool_text(&resp)
    }
}

#[test]
fn test_phase3_asset_reuse_replace_placements_bone_attach_outfit_e2e() {
    let port = free_port();
    let tmp_guard = TempDirGuard::new("p3");
    let base_tmp = tmp_guard.path().to_path_buf();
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

    // 1. tools/list -> 15 tools
    send_rpc(
        &mut stdin,
        &json!({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
    );
    let list_resp = read_rpc(&mut stdout);
    assert_eq!(list_resp["result"]["tools"].as_array().unwrap().len(), 15);
    common::assert_tool_surface(&list_resp);

    let mut s = Session {
        stdin,
        stdout,
        next_id: 10,
    };

    s.ok(
        "scene_manage",
        json!({"action": "update_settings", "render_engine": "BLENDER_EEVEE", "samples": 2, "resolution_x": 160, "resolution_y": 90}),
    );

    // 2. Build PropChair and save it as an asset .blend
    s.ok(
        "object_create",
        json!({"kind": "MESH", "primitive": "CUBE", "name": "ChairBody", "collection": "PropChair", "location": [0, 0, 0.5], "scale": [0.4, 0.4, 0.5]}),
    );
    let chair_blend = base_tmp.join("PropChair.blend");
    let saved = s.ok(
        "scene_manage",
        json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": chair_blend.to_string_lossy()}),
    );
    assert!(chair_blend.exists(), "PropChair.blend missing: {}", saved);
    assert_eq!(
        saved["asset"]["marked"],
        json!(true),
        "asset not marked: {}",
        saved
    );

    let t_dup = s.err(
        "scene_manage",
        json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": chair_blend.to_string_lossy()}),
    );
    assert!(
        t_dup.contains("ALREADY_EXISTS"),
        "expected ALREADY_EXISTS: {}",
        t_dup
    );
    let t_ext = s.err(
        "scene_manage",
        json!({"action": "save_asset_blend", "collection": "PropChair", "filepath": base_tmp.join("x.txt").to_string_lossy()}),
    );
    assert!(
        t_ext.contains("INVALID_PARAMS"),
        "expected INVALID_PARAMS: {}",
        t_ext
    );

    // 3. New scene, link the asset, replace two placeholders with collection instances
    s.ok("scene_manage", json!({"action": "new_scene"}));
    s.ok(
        "scene_manage",
        json!({"action": "link_blend", "filepath": chair_blend.to_string_lossy(), "collections": ["PropChair"]}),
    );
    let ph_locs = [[2.0, 1.0, 0.0], [-3.0, 2.0, 0.5]];
    for (name, loc) in [("Chair_A", ph_locs[0]), ("Chair_B", ph_locs[1])] {
        s.ok(
            "object_create",
            json!({"kind": "MESH", "primitive": "CUBE", "name": name, "location": loc}),
        );
        let rep = s.ok(
            "object_update",
            json!({"name": name, "replace_with_collection": "PropChair"}),
        );
        assert_eq!(
            rep["replaced"]["collection"], "PropChair",
            "replace failed: {}",
            rep
        );
    }
    for (name, loc) in [("Chair_A", ph_locs[0]), ("Chair_B", ph_locs[1])] {
        let r = s.ok("object_read", json!({"name": name}));
        assert_loc(&r["location"], loc, name);
    }

    // 4. Placements: 3 absolute world-transform copies from one instancer
    let pl_locs = [[5.0, 0.0, 0.0], [6.0, 1.0, 0.0], [7.0, 2.0, 0.0]];
    let pl = s.ok(
        "object_update",
        json!({"name": "Chair_A", "placements": pl_locs.iter().map(|l| json!({"location": l})).collect::<Vec<_>>()}),
    );
    let pl_arr = pl["placements"].as_array().expect("placements array");
    assert_eq!(pl_arr.len(), 3, "expected 3 placements: {}", pl);
    for (entry, loc) in pl_arr.iter().zip(pl_locs.iter()) {
        let nm = entry["name"].as_str().unwrap();
        let r = s.ok("object_read", json!({"name": nm}));
        assert_loc(&r["location"], *loc, nm);
    }

    // 5. Humanoid + hat attached to the head bone, world transform preserved
    s.ok(
        "armature_pose",
        json!({"action": "create_humanoid", "name": "Hero", "pose_preset": "standing"}),
    );
    s.ok(
        "object_create",
        json!({"kind": "MESH", "primitive": "CUBE", "name": "Hat", "location": [0.0, 0.0, 1.8], "scale": [0.15, 0.15, 0.1]}),
    );
    let hat_before = s.ok("object_read", json!({"name": "Hat"}));
    let pb = s.ok(
        "object_update",
        json!({"name": "Hat", "parent_bone": {"armature": "Hero_Rig", "bone": "head"}}),
    );
    assert!(
        pb["parent"]["world_error"].as_f64().unwrap() <= 1e-4,
        "world_error too large: {}",
        pb
    );
    let hat_after = s.ok("object_read", json!({"name": "Hat"}));
    assert_loc(&hat_after["location"], vec3(&hat_before["location"]), "Hat");
    // Local `location` alone does not prove the world pose; compare world_bounds.
    for corner in ["min", "max"] {
        let b = vec3(&hat_before["world_bounds"][corner]);
        let a = vec3(&hat_after["world_bounds"][corner]);
        for i in 0..3 {
            assert!(
                (a[i] - b[i]).abs() < 1e-3,
                "Hat world_bounds.{} changed after parent_bone: before {:?}, after {:?}",
                corner,
                b,
                a
            );
        }
    }

    // 6. Outfit bound by REST weight transfer
    s.ok(
        "object_create",
        json!({"kind": "MESH", "primitive": "CYLINDER", "name": "Shirt", "location": [0.0, 0.0, 1.25], "scale": [0.2, 0.2, 0.25]}),
    );
    let eq = s.ok(
        "armature_pose",
        json!({"action": "equip_outfit", "armature_name": "Hero_Rig", "slot": "top", "outfit_objects": ["Shirt"]}),
    );
    assert_eq!(
        eq["equipped"][0]["bind"], "weights",
        "equip_outfit did not bind by weights: {}",
        eq
    );

    // 7. Silhouette mask smoke render: outfit inside the rig mask
    s.ok(
        "object_create",
        json!({"kind": "CAMERA", "name": "MainCam", "location": [0.0, -6.0, 1.2]}),
    );
    s.ok(
        "camera_timeline",
        json!({"action": "aim_camera", "camera_name": "MainCam", "target": [0.0, 0.0, 0.9]}),
    );
    let cam_dir = base_tmp.join("cam_mask");
    s.ok(
        "render_capture",
        json!({
            "mode": "camera",
            "camera_name": "MainCam",
            "passes": ["silhouette_mask"],
            "frame": 1,
            "output_dir": cam_dir.to_string_lossy()
        }),
    );
    assert!(
        cam_dir.join("masks/Hero/mask_0001.png").exists(),
        "Hero silhouette mask missing"
    );

    // 8. background_image stays permanently redirected to camera_timeline
    let t_bg = s.err(
        "object_update",
        json!({"name": "Hat", "background_image": {"filepath": base_tmp.join("ref.png").to_string_lossy()}}),
    );
    assert!(
        t_bg.contains("camera_timeline"),
        "unexpected error: {}",
        t_bg
    );

    // 9. Clean shutdown
    s.ok("blender_session", json!({"action": "shutdown"}));
    drop(s);
    let status = wait_exit(&mut guard, std::time::Duration::from_secs(30));
    assert!(
        status.success(),
        "blender-mcp exited non-zero: {:?}",
        status
    );
}
