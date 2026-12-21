//! Shared helpers for the stdio-driven integration tests (audit 5-11).
//!
//! * [`RpcReader`] reads the child's stdout on a thread and exposes `recv_timeout` based reads, so a
//!   wedged server fails a test instead of hanging it forever (the old blocking `read_line`).
//! * [`ChildGuard`] only ever kills the child process it owns.
//! * [`TempDirGuard`] only ever deletes the `mcp_*` directory it created and asserts the deletion.
//! * [`MockBridge`] is a tiny TCP bridge that imitates the real Python bridge's job/cancel contract.

#![allow(dead_code)]

use blender_mcp::config::{Config, ErrorCode};
use blender_mcp::schemas::{tool_definitions, validate_tool_call};
use serde_json::{json, Value};
use std::collections::VecDeque;
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, ExitStatus, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc::{self, Receiver, RecvTimeoutError};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

/// Default bound for a single response of the real-Blender E2E tests (slow EEVEE renders, launches).
pub const E2E_RECV_TIMEOUT: Duration = Duration::from_secs(240);

pub fn free_port() -> u16 {
    let l = TcpListener::bind("127.0.0.1:0").unwrap();
    l.local_addr().unwrap().port()
}

pub fn send_rpc(writer: &mut impl Write, val: &Value) {
    writeln!(writer, "{}", val).unwrap();
    writer.flush().unwrap();
}

// --------------------------------------------------------------------------- temp dir

/// Creates `<temp>/mcp_<tag>_<pid>_<nanos>` and removes exactly that directory on drop.
pub struct TempDirGuard {
    path: PathBuf,
}

impl TempDirGuard {
    pub fn new(tag: &str) -> Self {
        let nanos = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let path =
            std::env::temp_dir().join(format!("mcp_{}_{}_{}", tag, std::process::id(), nanos));
        std::fs::create_dir_all(&path).unwrap();
        Self { path }
    }

    pub fn path(&self) -> &Path {
        &self.path
    }
}

impl Drop for TempDirGuard {
    fn drop(&mut self) {
        let name = self.path.file_name().and_then(|n| n.to_str()).unwrap_or("");
        assert!(
            name.starts_with("mcp_"),
            "refusing to delete a directory this guard did not name: {:?}",
            self.path
        );
        for _ in 0..30 {
            if std::fs::remove_dir_all(&self.path).is_ok() || !self.path.exists() {
                break;
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        if self.path.exists() && !std::thread::panicking() {
            panic!("temp dir {:?} could not be removed", self.path);
        }
    }
}

// --------------------------------------------------------------------------- child process

/// Owns one child. On drop it gives the process a few seconds to exit by itself (stdin EOF makes
/// `blender-mcp` stop its own headless Blender), then kills + reaps it. Never touches other PIDs.
pub struct ChildGuard(pub Option<Child>);

impl Drop for ChildGuard {
    fn drop(&mut self) {
        if let Some(mut c) = self.0.take() {
            drop(c.stdin.take());
            let deadline = Instant::now() + Duration::from_secs(8);
            while Instant::now() < deadline {
                if let Ok(Some(_)) = c.try_wait() {
                    return;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
            let _ = c.kill();
            let _ = c.wait();
        }
    }
}

/// Bounded wait for the guarded child to exit on its own (after `blender_session shutdown` + stdin EOF).
pub fn wait_exit(guard: &mut ChildGuard, timeout: Duration) -> ExitStatus {
    let child = guard.0.as_mut().expect("child already reaped");
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            return status;
        }
        assert!(
            Instant::now() < deadline,
            "blender-mcp did not exit within {:?}",
            timeout
        );
        std::thread::sleep(Duration::from_millis(50));
    }
}

// --------------------------------------------------------------------------- bounded reader

pub struct RpcReader {
    rx: Receiver<Result<Value, String>>,
    pending: VecDeque<Value>,
    timeout: Duration,
}

impl RpcReader {
    pub fn new(stdout: ChildStdout) -> Self {
        Self::with_timeout(stdout, E2E_RECV_TIMEOUT)
    }

    pub fn with_timeout(stdout: ChildStdout, timeout: Duration) -> Self {
        let (tx, rx) = mpsc::channel();
        std::thread::spawn(move || {
            let mut reader = BufReader::new(stdout);
            loop {
                let mut line = String::new();
                match reader.read_line(&mut line) {
                    Ok(0) => {
                        let _ = tx.send(Err("EOF on blender-mcp stdout".to_string()));
                        return;
                    }
                    Ok(_) => {}
                    Err(e) => {
                        let _ = tx.send(Err(format!("stdout read error: {}", e)));
                        return;
                    }
                }
                let item = serde_json::from_str::<Value>(line.trim())
                    .map_err(|e| format!("bad json '{}': {}", line.trim(), e));
                if tx.send(item).is_err() {
                    return;
                }
            }
        });
        Self {
            rx,
            pending: VecDeque::new(),
            timeout,
        }
    }

    /// Next message (buffered ones first). `Err` carries a description on timeout / EOF / bad JSON.
    pub fn recv_timeout(&mut self, timeout: Duration) -> Result<Value, String> {
        if let Some(v) = self.pending.pop_front() {
            return Ok(v);
        }
        match self.rx.recv_timeout(timeout) {
            Ok(Ok(v)) => Ok(v),
            Ok(Err(e)) => Err(e),
            Err(RecvTimeoutError::Timeout) => Err(format!(
                "timed out after {:?} waiting for a message",
                timeout
            )),
            Err(RecvTimeoutError::Disconnected) => Err("stdout reader thread ended".to_string()),
        }
    }

    /// The response whose `id` equals `id`; other messages stay buffered for later reads.
    pub fn read_response(&mut self, id: &Value, timeout: Duration) -> Value {
        if let Some(pos) = self.pending.iter().position(|m| &m["id"] == id) {
            return self.pending.remove(pos).unwrap();
        }
        let deadline = Instant::now() + timeout;
        loop {
            let left = deadline.saturating_duration_since(Instant::now());
            let msg = match self.rx.recv_timeout(left) {
                Ok(Ok(v)) => v,
                Ok(Err(e)) => panic!(
                    "waiting for response id {}: {} (buffered: {:?})",
                    id, e, self.pending
                ),
                Err(_) => panic!(
                    "timed out after {:?} waiting for response id {} (buffered: {:?})",
                    timeout, id, self.pending
                ),
            };
            if &msg["id"] == id {
                return msg;
            }
            self.pending.push_back(msg);
        }
    }
}

/// Drop-in for the old blocking `read_rpc`: next message, bounded by the reader's default timeout.
pub fn read_rpc(reader: &mut RpcReader) -> Value {
    let t = reader.timeout;
    reader
        .recv_timeout(t)
        .unwrap_or_else(|e| panic!("read_rpc: {}", e))
}

// --------------------------------------------------------------------------- MCP child

pub struct McpChild {
    pub guard: ChildGuard,
    stdin: Option<ChildStdin>,
    pub reader: RpcReader,
    stderr_log: PathBuf,
}

impl McpChild {
    fn spawn(envs: &[(&str, String)], root: &Path) -> Self {
        let stderr_log = root.join("blender-mcp.stderr.log");
        let stderr = std::fs::File::create(&stderr_log).unwrap();
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_blender-mcp"));
        for (k, v) in envs {
            cmd.env(k, v);
        }
        // Keep everything the server (and a Blender it launches) puts under the temp dir, including
        // the default render dir, inside the guarded test directory.
        let child_tmp = root.join("tmp");
        std::fs::create_dir_all(&child_tmp).unwrap();
        cmd.env("TEMP", &child_tmp)
            .env("TMP", &child_tmp)
            .env("TMPDIR", &child_tmp);
        let mut child = cmd
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::from(stderr))
            .spawn()
            .expect("spawn blender-mcp");
        let stdin = child.stdin.take().unwrap();
        let stdout = child.stdout.take().unwrap();
        Self {
            guard: ChildGuard(Some(child)),
            stdin: Some(stdin),
            reader: RpcReader::new(stdout),
            stderr_log,
        }
    }

    /// `blender-mcp` talking to a mock bridge on `port`; never launches Blender.
    pub fn spawn_mock(port: u16, root: &Path) -> Self {
        Self::spawn(
            &[
                ("BLENDER_HOST", "127.0.0.1".to_string()),
                ("BLENDER_PORT", port.to_string()),
                ("BLENDER_MCP_TOKEN", "tok".to_string()),
                ("BLENDER_AUTO_LAUNCH", "none".to_string()),
                (
                    "BLENDER_MCP_INSTANCE_FILE",
                    root.join("instance.json").to_string_lossy().to_string(),
                ),
                ("BLENDER_MCP_ROOTS", root.to_string_lossy().to_string()),
            ],
            root,
        )
    }

    /// `blender-mcp` that lazily launches its own headless Blender on `port`.
    pub fn spawn_headless(port: u16, root: &Path) -> Self {
        let bridge_script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("python")
            .join("blender_mcp_bridge.py");
        Self::spawn(
            &[
                ("BLENDER_HOST", "127.0.0.1".to_string()),
                ("BLENDER_PORT", port.to_string()),
                ("BLENDER_AUTO_LAUNCH", "headless".to_string()),
                ("BLENDER_FACTORY_STARTUP", "true".to_string()),
                (
                    "BLENDER_MCP_INSTANCE_FILE",
                    root.join("instance.json").to_string_lossy().to_string(),
                ),
                ("BLENDER_MCP_ROOTS", root.to_string_lossy().to_string()),
                (
                    "BLENDER_BRIDGE_SCRIPT",
                    bridge_script.to_string_lossy().to_string(),
                ),
            ],
            root,
        )
    }

    /// Split into the owned pieces for tests that drive stdin/stdout through plain variables.
    pub fn into_parts(self) -> (ChildGuard, ChildStdin, RpcReader) {
        let stdin = self.stdin.expect("stdin already closed");
        (self.guard, stdin, self.reader)
    }

    pub fn stderr_tail(&self) -> String {
        let s = std::fs::read_to_string(&self.stderr_log).unwrap_or_default();
        let start = s.len().saturating_sub(2000);
        s[start..].to_string()
    }

    pub fn send(&mut self, msg: &Value) {
        send_rpc(self.stdin.as_mut().expect("stdin already closed"), msg);
    }

    pub fn initialize(&mut self, timeout: Duration) {
        self.send(&json!({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}}));
        let r = self.reader.read_response(&json!(0), timeout);
        assert!(r["result"].is_object(), "initialize failed: {}", r);
        self.send(&json!({"jsonrpc": "2.0", "method": "notifications/initialized"}));
    }

    pub fn send_tool_call(&mut self, id: u64, name: &str, args: Value) {
        self.send(&json!({
            "jsonrpc": "2.0", "id": id, "method": "tools/call",
            "params": {"name": name, "arguments": args}
        }));
    }

    pub fn send_cancel(&mut self, request_id: Value) {
        self.send(&json!({
            "jsonrpc": "2.0", "method": "notifications/cancelled",
            "params": {"requestId": request_id}
        }));
    }

    pub fn read_response(&mut self, id: &Value, timeout: Duration) -> Value {
        self.reader.read_response(id, timeout)
    }

    /// Send a tools/call and wait (bounded) for its own response.
    pub fn call_tool(&mut self, id: u64, name: &str, args: Value) -> Value {
        self.send_tool_call(id, name, args);
        let t = self.reader.timeout;
        self.reader.read_response(&json!(id), t)
    }

    /// Close stdin (EOF) and wait, bounded, for the child to exit on its own.
    pub fn close_and_wait(&mut self, timeout: Duration) -> ExitStatus {
        drop(self.stdin.take());
        let child = self.guard.0.as_mut().expect("child already reaped");
        let deadline = Instant::now() + timeout;
        loop {
            if let Some(status) = child.try_wait().unwrap() {
                return status;
            }
            if Instant::now() >= deadline {
                panic!(
                    "blender-mcp did not exit within {:?}; stderr tail:\n{}",
                    timeout,
                    self.stderr_tail()
                );
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    /// For mock tests: EOF on stdin must stop the server cleanly.
    pub fn shutdown_and_wait(&mut self, timeout: Duration) {
        let status = self.close_and_wait(timeout);
        assert!(
            status.success(),
            "blender-mcp exited non-zero: {:?}",
            status
        );
    }
}

// --------------------------------------------------------------------------- mock bridge

#[derive(Debug, Clone)]
pub struct Recorded {
    pub at: Instant,
    pub command: String,
    pub params: Value,
    /// For `job_cancel`: whether owner_request_id + job_id matched the active job.
    pub accepted: bool,
}

pub const SEQUENCE_DELAY_MS: u64 = 1000;

pub struct MockBridge {
    pub port: u16,
    log: Arc<Mutex<Vec<Recorded>>>,
    sequence_responded_at: Arc<Mutex<Option<Instant>>>,
    scene_read_delay_ms: Arc<std::sync::atomic::AtomicU64>,
}

impl MockBridge {
    pub fn start() -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let log: Arc<Mutex<Vec<Recorded>>> = Arc::new(Mutex::new(Vec::new()));
        let responded_at: Arc<Mutex<Option<Instant>>> = Arc::new(Mutex::new(None));
        let job_active = Arc::new(AtomicBool::new(false));
        let owner: Arc<Mutex<Option<String>>> = Arc::new(Mutex::new(None));
        let scene_read_delay_ms = Arc::new(std::sync::atomic::AtomicU64::new(0));
        let (log_c, resp_c, delay_c) = (
            Arc::clone(&log),
            Arc::clone(&responded_at),
            Arc::clone(&scene_read_delay_ms),
        );
        // The accept loop (and its connection threads) lives for the rest of the test process.
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { break };
                let log = Arc::clone(&log_c);
                let responded_at = Arc::clone(&resp_c);
                let job_active = Arc::clone(&job_active);
                let owner = Arc::clone(&owner);
                let delay_ms = Arc::clone(&delay_c);
                std::thread::spawn(move || {
                    let mut reader = BufReader::new(stream.try_clone().unwrap());
                    let mut writer = stream;
                    loop {
                        let mut line = String::new();
                        match reader.read_line(&mut line) {
                            Ok(0) | Err(_) => break,
                            Ok(_) => {}
                        }
                        let Ok(req) = serde_json::from_str::<Value>(line.trim()) else {
                            break;
                        };
                        let command = req["command"].as_str().unwrap_or("").to_string();
                        let params = req["params"].clone();
                        let mut accepted = false;
                        let result = match command.as_str() {
                            "hello" => json!({
                                "protocol_version": 1, "blender_version": "5.2.2", "pid": 4242,
                                "mode": "gui", "active_sync_cmd": null,
                                "last_completed_id": null, "active_job": null
                            }),
                            "scene_read" => {
                                let ms = delay_ms.swap(0, Ordering::SeqCst);
                                log.lock().unwrap().push(Recorded {
                                    at: Instant::now(),
                                    command: command.clone(),
                                    params: params.clone(),
                                    accepted: false,
                                });
                                std::thread::sleep(Duration::from_millis(ms));
                                let _ = writeln!(
                                    writer,
                                    "{}",
                                    json!({"id": req["id"], "ok": true, "result": {"objects": []}})
                                );
                                continue;
                            }
                            "render_capture" => match params["mode"].as_str() {
                                Some("sequence") => {
                                    log.lock().unwrap().push(Recorded {
                                        at: Instant::now(),
                                        command: command.clone(),
                                        params: params.clone(),
                                        accepted: false,
                                    });
                                    std::thread::sleep(Duration::from_millis(SEQUENCE_DELAY_MS));
                                    *owner.lock().unwrap() =
                                        params["_mcp_request_id"].as_str().map(|s| s.to_string());
                                    *responded_at.lock().unwrap() = Some(Instant::now());
                                    job_active.store(true, Ordering::SeqCst);
                                    let res = json!({"job_id": "job_1_1", "status": "running"});
                                    let _ = writeln!(
                                        writer,
                                        "{}",
                                        json!({"id": req["id"], "ok": true, "result": res})
                                    );
                                    continue;
                                }
                                Some("job_cancel") => {
                                    if !job_active.load(Ordering::SeqCst) {
                                        json!({"cancelled": false, "reason": "no_active_job"})
                                    } else {
                                        let owner_ok = params["owner_request_id"].as_str()
                                            == owner.lock().unwrap().as_deref();
                                        let job_ok = params["job_id"].as_str() == Some("job_1_1");
                                        if owner_ok && job_ok {
                                            accepted = true;
                                            json!({"cancel_requested": true, "job_id": "job_1_1"})
                                        } else if !job_ok {
                                            json!({"cancelled": false, "reason": "job_id_mismatch", "active_job_id": "job_1_1"})
                                        } else {
                                            json!({"cancelled": false, "reason": "not_owner", "active_job_id": "job_1_1"})
                                        }
                                    }
                                }
                                _ => json!({}),
                            },
                            _ => json!({}),
                        };
                        if command != "hello" {
                            log.lock().unwrap().push(Recorded {
                                at: Instant::now(),
                                command: command.clone(),
                                params: params.clone(),
                                accepted,
                            });
                        }
                        let _ = writeln!(
                            writer,
                            "{}",
                            json!({"id": req["id"], "ok": true, "result": result})
                        );
                    }
                });
            }
        });
        Self {
            port,
            log,
            sequence_responded_at: responded_at,
            scene_read_delay_ms,
        }
    }

    pub fn set_next_scene_read_delay_ms(&self, ms: u64) {
        self.scene_read_delay_ms.store(ms, Ordering::SeqCst);
    }

    pub fn records(&self, command: &str) -> Vec<Recorded> {
        self.log
            .lock()
            .unwrap()
            .iter()
            .filter(|r| r.command == command)
            .cloned()
            .collect()
    }

    /// Every `render_capture {mode:"job_cancel"}` the bridge received.
    pub fn job_cancels(&self) -> Vec<Recorded> {
        self.records("render_capture")
            .into_iter()
            .filter(|r| r.params["mode"] == "job_cancel")
            .collect()
    }

    pub fn sequence_responded_at(&self) -> Option<Instant> {
        *self.sequence_responded_at.lock().unwrap()
    }
}

// --------------------------------------------------------------------------- pixels / hashing

/// Decoded PNG: `channels` samples per pixel, 16-bit samples widened to u16, 8-bit kept as is.
pub struct Png {
    pub width: u32,
    pub height: u32,
    pub channels: usize,
    pub bit_depth: u8,
    data: Vec<u8>,
}

impl Png {
    pub fn open(path: &Path) -> Self {
        let file = std::fs::File::open(path).unwrap_or_else(|e| panic!("open {:?}: {}", path, e));
        let mut reader = png::Decoder::new(file).read_info().unwrap();
        let mut buf = vec![0; reader.output_buffer_size()];
        let info = reader.next_frame(&mut buf).unwrap();
        buf.truncate(info.buffer_size());
        Self {
            width: info.width,
            height: info.height,
            channels: info.color_type.samples(),
            bit_depth: match info.bit_depth {
                png::BitDepth::Sixteen => 16,
                png::BitDepth::Eight => 8,
                other => panic!("unsupported bit depth {:?}", other),
            },
            data: buf,
        }
    }

    pub fn pixel(&self, x: u32, y: u32) -> Vec<u16> {
        assert!(x < self.width && y < self.height);
        let bytes = (self.bit_depth / 8) as usize;
        let base = ((y * self.width + x) as usize) * self.channels * bytes;
        (0..self.channels)
            .map(|c| {
                let i = base + c * bytes;
                if bytes == 2 {
                    u16::from_be_bytes([self.data[i], self.data[i + 1]])
                } else {
                    self.data[i] as u16
                }
            })
            .collect()
    }
}

/// Content hash (std SipHash; collision resistance is irrelevant, change detection is the point).
pub fn file_hash(path: &Path) -> u64 {
    use std::hash::{Hash, Hasher};
    let bytes = std::fs::read(path).unwrap_or_else(|e| panic!("read {:?}: {}", path, e));
    let mut h = std::collections::hash_map::DefaultHasher::new();
    bytes.hash(&mut h);
    h.finish()
}

// --------------------------------------------------------------------------- tool surface

/// Exact tool-name set and enum value sets that make up the public MCP contract (audit 5-10:
/// a bare `len() == 15` hides a renamed or silently dropped tool/action).
pub fn assert_tool_surface(list_resp: &Value) {
    let tools = list_resp["result"]["tools"]
        .as_array()
        .expect("tools array");
    type EnumConstraint<'a> = (&'a str, &'a [&'a str]);
    type ToolContract<'a> = (&'a str, &'a [EnumConstraint<'a>]);
    let expected: &[ToolContract<'_>] = &[
        (
            "blender_session",
            &[(
                "action",
                &[
                    "status",
                    "connect",
                    "launch_gui",
                    "launch_headless",
                    "install_addon",
                    "shutdown",
                ],
            )],
        ),
        ("scene_read", &[]),
        (
            "scene_manage",
            &[(
                "action",
                &[
                    "new_scene",
                    "open_file",
                    "save_file",
                    "update_settings",
                    "import_asset",
                    "list_blend_contents",
                    "append_blend",
                    "link_blend",
                    "save_asset_blend",
                    "export_asset",
                    "purge_orphans",
                ],
            )],
        ),
        (
            "object_create",
            &[("kind", &["MESH", "LIGHT", "CAMERA", "EMPTY", "ARMATURE"])],
        ),
        ("object_read", &[]),
        ("object_update", &[]),
        ("object_delete", &[]),
        (
            "collection_crud",
            &[("action", &["create", "read", "update", "delete"])],
        ),
        (
            "material_crud",
            &[("action", &["create", "read", "update", "delete", "assign"])],
        ),
        (
            "modifier_crud",
            &[("action", &["create", "read", "update", "apply", "delete"])],
        ),
        (
            "armature_pose",
            &[(
                "action",
                &[
                    "create_humanoid",
                    "read_skeleton",
                    "set_pose",
                    "keyframe_pose",
                    "aim_bone",
                    "set_ik",
                    "equip_outfit",
                    "reset_pose",
                    "mirror_pose",
                    "project_joints_2d",
                ],
            )],
        ),
        (
            "camera_timeline",
            &[
                (
                    "action",
                    &[
                        "aim_camera",
                        "frame_shot",
                        "animate_camera",
                        "cut_manage",
                        "background_image",
                        "set_keyframe",
                        "delete_keyframe",
                        "list_keyframes",
                        "set_timeline",
                    ],
                ),
                ("motion", &["dolly", "truck", "pan", "orbit", "crane"]),
                ("op", &["create", "read", "update", "delete"]),
                ("shot_size", &["full", "medium", "close_up"]),
            ],
        ),
        (
            "render_capture",
            &[(
                "mode",
                &[
                    "camera",
                    "quad_view",
                    "storyboard",
                    "mock_video",
                    "sequence",
                    "job_status",
                    "job_cancel",
                    "job_force_release",
                ],
            )],
        ),
        (
            "vse_edit",
            &[
                (
                    "action",
                    &[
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
                    ],
                ),
                ("op", &["place", "remove", "mute", "unmute", "fit"]),
                ("kind", &["movie", "image_sequence", "cross", "fade"]),
                ("fit", &["FIT", "STRETCH", "CROP", "NONE"]),
                ("anchor_x", &["LEFT", "CENTER", "RIGHT"]),
                ("anchor_y", &["TOP", "CENTER", "BOTTOM"]),
                (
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
                ),
                ("preset", &["p1", "p2", "p3", "p4", "p5", "p6", "p7"]),
            ],
        ),
        ("execute_bpy", &[]),
    ];
    let got: std::collections::BTreeSet<String> = tools
        .iter()
        .map(|t| t["name"].as_str().unwrap().to_string())
        .collect();
    let want: std::collections::BTreeSet<String> =
        expected.iter().map(|(n, _)| n.to_string()).collect();
    assert_eq!(got, want, "tools/list name set changed");
    assert_eq!(
        tools.len(),
        want.len(),
        "duplicate tool names in tools/list"
    );
    for tool in tools {
        let name = tool["name"].as_str().unwrap();
        let (_, enums) = expected.iter().find(|(n, _)| *n == name).unwrap();
        let props = &tool["inputSchema"]["properties"];
        let got_enums: std::collections::BTreeMap<String, std::collections::BTreeSet<String>> =
            props
                .as_object()
                .unwrap()
                .iter()
                .filter(|(k, _)| {
                    matches!(
                        k.as_str(),
                        "action"
                            | "mode"
                            | "kind"
                            | "op"
                            | "motion"
                            | "shot_size"
                            | "fit"
                            | "anchor_x"
                            | "anchor_y"
                            | "encoder"
                            | "preset"
                    )
                })
                .filter_map(|(k, v)| {
                    v.get("enum").and_then(|e| e.as_array()).map(|e| {
                        (
                            k.clone(),
                            e.iter().map(|x| x.as_str().unwrap().to_string()).collect(),
                        )
                    })
                })
                .collect();
        let want_enums: std::collections::BTreeMap<String, std::collections::BTreeSet<String>> =
            enums
                .iter()
                .map(|(k, vs)| (k.to_string(), vs.iter().map(|v| v.to_string()).collect()))
                .collect();
        assert_eq!(
            got_enums, want_enums,
            "enum sets of tool '{}' changed",
            name
        );
    }

    let defs = tool_definitions();
    let required: &[(&str, &str, &str)] = &[
        ("vse_edit", "fps_base", "number"),
        ("vse_edit", "resolution_percentage", "integer"),
        ("scene_manage", "use_empty", "boolean"),
        ("scene_manage", "resolution_percentage", "integer"),
        ("armature_pose", "bone_margin", "number"),
    ];
    for (tool, prop, ty) in required {
        let from_defs = defs
            .iter()
            .find(|t| t["name"].as_str() == Some(tool))
            .and_then(|t| t["inputSchema"]["properties"].get(*prop))
            .and_then(|v| v.get("type"))
            .and_then(Value::as_str);
        assert_eq!(
            from_defs,
            Some(*ty),
            "tool_definitions missing {}.{}",
            tool,
            prop
        );
        let from_list = tools
            .iter()
            .find(|t| t["name"].as_str() == Some(tool))
            .and_then(|t| t["inputSchema"]["properties"].get(*prop))
            .and_then(|v| v.get("type"))
            .and_then(Value::as_str);
        assert_eq!(
            from_list,
            Some(*ty),
            "tools/list missing {}.{}",
            tool,
            prop
        );
    }

    let cfg = Config::from_lookup(|_| None);
    let base_args = |tool: &str| -> Value {
        match tool {
            "blender_session" => json!({"action": "status"}),
            "scene_manage" => json!({"action": "update_settings"}),
            "object_create" => json!({"kind": "MESH"}),
            "object_update" => json!({"name": "Cube"}),
            "object_delete" => json!({"name": "Cube"}),
            "collection_crud" => json!({"action": "read"}),
            "modifier_crud" => json!({"action": "apply", "object_name": "Cube", "modifier_name": "Subsurf"}),
            "armature_pose" => json!({"action": "create_humanoid"}),
            "camera_timeline" => json!({"action": "aim_camera", "target": [0, 0, 0]}),
            "render_capture" => json!({"mode": "job_status"}),
            "vse_edit" => json!({"action": "timeline"}),
            _ => json!({}),
        }
    };
    let mut checked = 0usize;
    for tool_def in &defs {
        let tool = tool_def["name"].as_str().unwrap();
        let props = tool_def["inputSchema"]["properties"].as_object().unwrap();
        let bool_keys: Vec<&str> = props
            .iter()
            .filter(|(_, v)| v.get("type").and_then(Value::as_str) == Some("boolean"))
            .map(|(k, _)| k.as_str())
            .collect();
        if bool_keys.is_empty() {
            continue;
        }
        let base = base_args(tool);
        let baseline = validate_tool_call(tool, &base, &cfg);
        assert!(
            baseline.is_ok(),
            "boolean surface baseline invalid for {}: {:?}",
            tool,
            baseline
        );
        for key in bool_keys {
            let mut args = base.clone();
            args[key] = Value::String("false".to_string());
            let err = validate_tool_call(tool, &args, &cfg)
                .expect_err(&format!("boolean string accepted for {}.{}", tool, key));
            assert_eq!(
                err.code,
                ErrorCode::InvalidParams,
                "wrong error code for {}.{} = \"false\"",
                tool,
                key
            );
            assert!(
                err.message.contains("must be a boolean"),
                "unexpected boolean error for {}.{}: {}",
                tool,
                key,
                err.message
            );
            checked += 1;
        }
    }
    assert!(checked > 0, "no boolean schema properties were checked");
}
