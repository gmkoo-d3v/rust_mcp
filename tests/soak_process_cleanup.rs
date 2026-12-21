//! Process cleanup soak: a headless Blender launched by `blender-mcp.exe` must terminate when
//! the MCP server exits on stdin EOF, leaving no orphaned `blender.exe` process.
//!
//! Run: cargo test --test soak_process_cleanup

mod common;

use common::{free_port, McpChild, TempDirGuard};
use serde_json::{json, Value};
use std::process::Command;
use std::time::{Duration, Instant};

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

#[cfg(windows)]
fn pid_alive(pid: u32) -> bool {
    let output = Command::new("tasklist")
        .args(["/FI", &format!("PID eq {}", pid), "/FO", "CSV", "/NH"])
        .output()
        .expect("run tasklist");
    let text = String::from_utf8_lossy(&output.stdout);
    text.contains(&format!("\"{}\"", pid))
}

#[cfg(unix)]
fn pid_alive(pid: u32) -> bool {
    let output = Command::new("ps")
        .args(["-eo", "pid=,comm="])
        .output()
        .expect("run ps");
    String::from_utf8_lossy(&output.stdout).lines().any(|line| {
        line.split_whitespace()
            .next()
            .and_then(|value| value.parse::<u32>().ok())
            == Some(pid)
    })
}

#[cfg(windows)]
fn force_kill_pid(pid: u32) {
    let _ = Command::new("taskkill")
        .args(["/PID", &pid.to_string(), "/F"])
        .output();
}

#[cfg(unix)]
fn force_kill_pid(pid: u32) {
    let _ = Command::new("kill")
        .args(["-9", &pid.to_string()])
        .output();
}

#[test]
fn test_headless_blender_child_is_cleaned_up_on_mcp_stdin_eof() {
    let tmp = TempDirGuard::new("soakproc");
    let port = free_port();
    let mut child = McpChild::spawn_headless(port, tmp.path());
    child.initialize(Duration::from_secs(10));

    let mut next_id = 100u64;
    let mut call = |child: &mut McpChild, name: &str, args: Value| -> Value {
        next_id += 1;
        let resp = child.call_tool(next_id, name, args);
        assert_eq!(resp["id"], next_id);
        assert_eq!(
            resp["result"]["isError"],
            false,
            "{} failed: {}\nstderr:\n{}",
            name,
            tool_text(&resp),
            child.stderr_tail()
        );
        parse_tool_json(&resp)
    };

    for _ in 0..8 {
        let scene = call(&mut child, "scene_read", json!({"include_objects": false}));
        assert!(scene.get("name").is_some(), "scene_read payload: {}", scene);
    }

    let status = call(&mut child, "blender_session", json!({"action": "status"}));
    let blender_pid = status["pid"]
        .as_u64()
        .or_else(|| status["bridge_status"]["pid"].as_u64())
        .expect("status must expose the launched Blender pid") as u32;
    assert!(blender_pid > 0, "invalid Blender pid: {}", blender_pid);
    assert!(
        pid_alive(blender_pid),
        "headless Blender pid {} should be alive before shutdown",
        blender_pid
    );

    // Closing stdin ends the MCP server; its Drop/cleanup must stop the owned headless Blender.
    let exit = child.close_and_wait(Duration::from_secs(30));
    assert!(exit.success(), "blender-mcp exited non-zero: {:?}", exit);

    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if !pid_alive(blender_pid) {
            return;
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    force_kill_pid(blender_pid);
    panic!(
        "orphaned headless Blender pid {} still alive after blender-mcp exited",
        blender_pid
    );
}
