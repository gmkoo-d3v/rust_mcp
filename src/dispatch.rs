//! Request ownership tracking and the worker loop (K5/C03, review item I1).
//!
//! MCP `notifications/cancelled` is routed by *request ownership*:
//! * a request still waiting in the queue is dropped inside the queue and never touches the bridge;
//! * a request that is already executing is only *marked*. `sequence`/`mock_video` create their
//!   background job at the very end of the handler, so a `job_cancel` sent while the request runs
//!   would find no active job and be lost. When the request finishes, [`RequestTracker::finish`]
//!   inspects the result's `job_id` and the worker sends one owner-qualified `job_cancel` right
//!   after the response has been written;
//! * a cancel for a completed or unknown request is ignored (the job must then be stopped with an
//!   explicit `render_capture {mode:"job_cancel", job_id}`).

use crate::config::{Config, ErrorCode, McpError};
use crate::mcp::{JsonRpcResponse, ToolCallResult};
use crate::postprocess::{self, PostProcessState};
use crate::schemas;
use crate::session::SessionManager;
use serde_json::{json, Value};
use std::collections::HashSet;
use std::sync::{mpsc, Arc, Mutex};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum CancelDecision {
    /// Request had not started; it will be answered with a "cancelled before execution" error.
    DroppedFromQueue,
    /// Request is executing; ownership of any job it creates is resolved in `finish`.
    MarkedInFlight,
    /// Request already completed, or never seen.
    Ignored,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Begin {
    Run,
    Skip,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum FinishAction {
    None,
    CancelJob {
        owner_request_id: String,
        job_id: String,
    },
}

#[derive(Debug, Default)]
pub struct RequestTracker {
    queued: HashSet<String>,
    cancelled_queued: HashSet<String>,
    in_flight: HashSet<String>,
    in_flight_cancelled: HashSet<String>,
}

impl RequestTracker {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn enqueue(&mut self, id: &str) {
        self.queued.insert(id.to_string());
    }

    pub fn cancel(&mut self, id: &str) -> CancelDecision {
        if self.queued.contains(id) {
            self.cancelled_queued.insert(id.to_string());
            CancelDecision::DroppedFromQueue
        } else if self.in_flight.contains(id) {
            self.in_flight_cancelled.insert(id.to_string());
            CancelDecision::MarkedInFlight
        } else {
            CancelDecision::Ignored
        }
    }

    pub fn begin(&mut self, id: &str) -> Begin {
        self.queued.remove(id);
        if self.cancelled_queued.remove(id) {
            Begin::Skip
        } else {
            self.in_flight.insert(id.to_string());
            Begin::Run
        }
    }

    /// Called after the response for `id` has been written. `result` is the raw bridge result of a
    /// job-creating call (or `Null`). Returns the follow-up the worker must perform.
    pub fn finish(&mut self, id: &str, result: &Value) -> FinishAction {
        self.in_flight.remove(id);
        if !self.in_flight_cancelled.remove(id) {
            return FinishAction::None;
        }
        let running = result.get("status").and_then(|v| v.as_str()) == Some("running");
        match result.get("job_id").and_then(|v| v.as_str()) {
            Some(job_id) if running && !job_id.is_empty() => FinishAction::CancelJob {
                owner_request_id: id.to_string(),
                job_id: job_id.to_string(),
            },
            _ => FinishAction::None,
        }
    }

    pub fn is_empty(&self) -> bool {
        self.queued.is_empty()
            && self.cancelled_queued.is_empty()
            && self.in_flight.is_empty()
            && self.in_flight_cancelled.is_empty()
    }
}

pub type SharedTracker = Arc<Mutex<RequestTracker>>;

/// Canonical JSON form of a JSON-RPC id so numbers and strings never collide
/// (`4` -> `"4"`, `"4"` -> `"\"4\""`, `"abc"` -> `"\"abc\""`).
pub fn request_key(id: &Value) -> String {
    id.to_string()
}

/// Route an MCP `notifications/cancelled` through the tracker. Never touches the bridge.
pub fn handle_cancel(tracker: &SharedTracker, req_id: &Value) -> CancelDecision {
    let key = request_key(req_id);
    match tracker.lock() {
        Ok(mut t) => t.cancel(&key),
        Err(_) => CancelDecision::Ignored,
    }
}

/// Only calls that create a background job may hand their result to the tracker.
fn creates_job(tool: &str, args: &Value) -> bool {
    tool == "render_capture"
        && matches!(
            args.get("mode").and_then(|v| v.as_str()),
            Some("sequence") | Some("mock_video")
        )
}

/// Drain tool calls on a single worker thread. `write` emits one JSON-RPC response.
pub fn worker_loop<F>(
    rx: mpsc::Receiver<(Value, String, Value)>,
    tracker: SharedTracker,
    cfg: Config,
    write: F,
) where
    F: Fn(JsonRpcResponse),
{
    let mut session = SessionManager::new(cfg);
    let mut pp_state = PostProcessState::default();
    while let Ok((id, name, args)) = rx.recv() {
        let key = request_key(&id);
        let begin = tracker
            .lock()
            .map(|mut t| t.begin(&key))
            .unwrap_or(Begin::Run);
        if begin == Begin::Skip {
            let err_res = ToolCallResult::err(McpError::new(
                ErrorCode::ExecutionError,
                "Tool call cancelled before execution",
            ));
            write(JsonRpcResponse::success(
                id,
                serde_json::to_value(err_res).unwrap_or_else(|_| json!({})),
            ));
            continue;
        }

        let (tool_res, raw) =
            match execute_worker_call(&mut session, &name, &args, &key, &mut pp_state) {
                Ok(pair) => pair,
                Err(e) => (ToolCallResult::err(e), Value::Null),
            };
        write(JsonRpcResponse::success(
            id,
            serde_json::to_value(&tool_res).unwrap_or_else(|_| json!({})),
        ));

        let handoff = if creates_job(&name, &args) {
            raw
        } else {
            Value::Null
        };
        let action = tracker
            .lock()
            .map(|mut t| t.finish(&key, &handoff))
            .unwrap_or(FinishAction::None);
        if let FinishAction::CancelJob {
            owner_request_id,
            job_id,
        } = action
        {
            if let Some((host, port, tok)) = session.sideband_info() {
                let _ = SessionManager::sideband_job_cancel(
                    &host,
                    port,
                    &tok,
                    &owner_request_id,
                    &job_id,
                );
            }
        }
    }
    session.cleanup_on_exit();
}

/// Validate, forward to the bridge and post-process one tool call.
/// Returns the MCP result plus the raw bridge result (used for cancel ownership routing).
pub fn execute_worker_call(
    session: &mut SessionManager,
    name: &str,
    args: &Value,
    request_key: &str,
    pp_state: &mut PostProcessState,
) -> Result<(ToolCallResult, Value), McpError> {
    let mut validated = schemas::validate_tool_call(name, args, &session.cfg)?;
    if validated.bridge_command == "render_capture" {
        // K5: Python records this as the owner of jobs it creates (sequence/mock_video only).
        if let Some(obj) = validated.params.as_object_mut() {
            obj.insert(
                "_mcp_request_id".to_string(),
                Value::String(request_key.to_string()),
            );
        }
    }
    let res = if validated.bridge_command == "blender_session" {
        session.handle_session_tool(&validated.params)?
    } else {
        session.call_bridge(
            &validated.bridge_command,
            validated.params.clone(),
            validated.timeout_ms,
        )?
    };
    let raw = res.clone();
    let out = postprocess::apply_post_process(
        validated.post_process,
        &validated.bridge_command,
        &validated.params,
        res,
        &session.cfg,
        pp_state,
    )?;
    Ok((out, raw))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::AutoLaunchMode;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::{Duration, Instant};

    // ---------------------------------------------------------------- RequestTracker

    #[test]
    fn test_cancel_queued_request_only_marks_queue() {
        let mut t = RequestTracker::new();
        t.enqueue("3");
        assert_eq!(t.cancel("3"), CancelDecision::DroppedFromQueue);
        assert_eq!(t.begin("3"), Begin::Skip);
        assert!(t.is_empty());
    }

    #[test]
    fn test_cancel_in_flight_is_deferred_until_finish() {
        let mut t = RequestTracker::new();
        t.enqueue("2");
        assert_eq!(t.begin("2"), Begin::Run);
        assert_eq!(t.cancel("2"), CancelDecision::MarkedInFlight);
        assert_eq!(
            t.finish("2", &json!({"job_id": "job_1_1", "status": "running"})),
            FinishAction::CancelJob {
                owner_request_id: "2".to_string(),
                job_id: "job_1_1".to_string()
            }
        );
        assert!(t.is_empty());
    }

    #[test]
    fn test_finish_without_job_id_sends_nothing() {
        let mut t = RequestTracker::new();
        t.enqueue("5");
        assert_eq!(t.begin("5"), Begin::Run);
        assert_eq!(t.cancel("5"), CancelDecision::MarkedInFlight);
        assert_eq!(t.finish("5", &json!({"objects": []})), FinishAction::None);

        t.enqueue("6");
        t.begin("6");
        t.cancel("6");
        assert_eq!(
            t.finish("6", &Value::Null),
            FinishAction::None,
            "error results carry no job"
        );
        assert!(t.is_empty());
    }

    #[test]
    fn test_finish_not_cancelled_sends_nothing() {
        let mut t = RequestTracker::new();
        t.enqueue("6");
        t.begin("6");
        assert_eq!(
            t.finish("6", &json!({"job_id": "job_2_1", "status": "running"})),
            FinishAction::None
        );
    }

    #[test]
    fn test_cancel_unknown_or_completed_is_ignored() {
        let mut t = RequestTracker::new();
        t.enqueue("2");
        t.begin("2");
        t.finish("2", &json!({"job_id": "job_1_1", "status": "running"}));
        assert_eq!(
            t.cancel("2"),
            CancelDecision::Ignored,
            "cancel after completion is ignored (K5)"
        );
        assert_eq!(t.cancel("9"), CancelDecision::Ignored);
        assert!(t.is_empty(), "ignored cancels must not leave marks behind");
        // A later request that reuses a never-seen id is not poisoned by the ignored cancel.
        t.enqueue("9");
        assert_eq!(t.begin("9"), Begin::Run);
    }

    #[test]
    fn test_tracker_does_not_leak_ids() {
        let mut t = RequestTracker::new();
        for i in 0..100 {
            let id = i.to_string();
            t.enqueue(&id);
            match i % 4 {
                0 => {
                    t.cancel(&id);
                    assert_eq!(t.begin(&id), Begin::Skip);
                }
                1 => {
                    assert_eq!(t.begin(&id), Begin::Run);
                    t.cancel(&id);
                    t.finish(&id, &json!({"job_id": "j", "status": "running"}));
                }
                2 => {
                    assert_eq!(t.begin(&id), Begin::Run);
                    t.finish(&id, &json!({}));
                    t.cancel(&id);
                }
                _ => {
                    assert_eq!(t.begin(&id), Begin::Run);
                    t.cancel(&id);
                    t.finish(&id, &Value::Null);
                }
            }
        }
        assert!(t.is_empty());
    }

    #[test]
    fn test_request_key_normalizes_numeric_and_string_ids() {
        assert_eq!(request_key(&json!(4)), "4");
        assert_eq!(request_key(&json!("abc")), "\"abc\"");
        assert_ne!(
            request_key(&json!(4)),
            request_key(&json!("4")),
            "integer and string JSON-RPC ids must never collide"
        );
    }

    // ---------------------------------------------------------------- mock bridge + worker

    #[derive(Debug, Clone)]
    struct Recorded {
        at: Instant,
        command: String,
        params: Value,
        /// For job_cancel: whether the mock accepted it (owner/job id matched an active job).
        accepted: bool,
    }

    struct MockBridge {
        port: u16,
        log: Arc<Mutex<Vec<Recorded>>>,
        sequence_responded_at: Arc<Mutex<Option<Instant>>>,
        scene_read_delay_ms: Arc<std::sync::atomic::AtomicU64>,
    }

    impl MockBridge {
        fn start() -> Self {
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
                                    std::thread::sleep(Duration::from_millis(ms));
                                    json!({"objects": []})
                                }
                                "render_capture" => match params["mode"].as_str() {
                                    Some("sequence") => {
                                        log.lock().unwrap().push(Recorded {
                                            at: Instant::now(),
                                            command: command.clone(),
                                            params: params.clone(),
                                            accepted: false,
                                        });
                                        std::thread::sleep(Duration::from_millis(1000));
                                        *owner.lock().unwrap() = params["_mcp_request_id"]
                                            .as_str()
                                            .map(|s| s.to_string());
                                        *responded_at.lock().unwrap() = Some(Instant::now());
                                        job_active.store(true, Ordering::SeqCst);
                                        let res = json!({"job_id": "job_1_1", "status": "running"});
                                        writeln!(
                                            writer,
                                            "{}",
                                            json!({"id": req["id"], "ok": true, "result": res})
                                        )
                                        .unwrap();
                                        continue;
                                    }
                                    Some("job_cancel") => {
                                        if !job_active.load(Ordering::SeqCst) {
                                            json!({"cancelled": false, "reason": "no_active_job"})
                                        } else {
                                            let owner_ok = params["owner_request_id"].as_str()
                                                == owner.lock().unwrap().as_deref();
                                            let job_ok =
                                                params["job_id"].as_str() == Some("job_1_1");
                                            if owner_ok && job_ok {
                                                accepted = true;
                                                json!({"cancel_requested": true, "job_id": "job_1_1"})
                                            } else {
                                                json!({"cancelled": false, "reason": "not_owner"})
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

        fn set_next_scene_read_delay_ms(&self, ms: u64) {
            self.scene_read_delay_ms.store(ms, Ordering::SeqCst);
        }

        fn records(&self, command: &str, mode: Option<&str>) -> Vec<Recorded> {
            self.log
                .lock()
                .unwrap()
                .iter()
                .filter(|r| r.command == command && mode.is_none_or(|m| r.params["mode"] == m))
                .cloned()
                .collect()
        }
    }

    struct Harness {
        tx: Option<mpsc::Sender<(Value, String, Value)>>,
        tracker: SharedTracker,
        responses: mpsc::Receiver<JsonRpcResponse>,
        worker: Option<std::thread::JoinHandle<()>>,
        _root: std::path::PathBuf,
    }

    impl Harness {
        fn start(port: u16) -> Self {
            let mut cfg = Config::from_lookup(|_| None);
            cfg.port = port;
            cfg.token_override = Some("tok".to_string());
            cfg.auto_launch = AutoLaunchMode::None;
            let nanos = std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos();
            let root =
                std::env::temp_dir().join(format!("mcp_dispatch_{}_{}", std::process::id(), nanos));
            std::fs::create_dir_all(&root).unwrap();
            cfg.default_render_dir = root.join("renders");
            cfg.allowed_roots = vec![root.clone()];
            let (tx, rx) = mpsc::channel();
            let (rtx, rrx) = mpsc::channel();
            let tracker: SharedTracker = Arc::new(Mutex::new(RequestTracker::new()));
            let wt = Arc::clone(&tracker);
            let worker = std::thread::spawn(move || {
                worker_loop(rx, wt, cfg, move |resp| {
                    let _ = rtx.send(resp);
                });
            });
            Self {
                tx: Some(tx),
                tracker,
                responses: rrx,
                worker: Some(worker),
                _root: root,
            }
        }

        fn call(&self, id: i64, tool: &str, args: Value) {
            let key = request_key(&json!(id));
            self.tracker.lock().unwrap().enqueue(&key);
            self.tx
                .as_ref()
                .unwrap()
                .send((json!(id), tool.to_string(), args))
                .unwrap();
        }

        fn cancel(&self, id: i64) -> CancelDecision {
            handle_cancel(&self.tracker, &json!(id))
        }

        fn recv(&self) -> JsonRpcResponse {
            self.responses
                .recv_timeout(Duration::from_secs(10))
                .expect("worker response")
        }

        fn finish(mut self) {
            drop(self.tx.take());
            if let Some(w) = self.worker.take() {
                w.join().unwrap();
            }
            let _ = std::fs::remove_dir_all(&self._root);
        }
    }

    fn result_text(resp: &JsonRpcResponse) -> (bool, String) {
        let r = resp.result.as_ref().expect("result");
        (
            r["isError"].as_bool().unwrap(),
            r["content"][0]["text"].as_str().unwrap().to_string(),
        )
    }

    #[test]
    fn test_c03_cancel_queued_request_sends_no_job_cancel() {
        let mock = MockBridge::start();
        let h = Harness::start(mock.port);
        h.call(1, "scene_read", json!({}));
        assert!(!result_text(&h.recv()).0);
        mock.set_next_scene_read_delay_ms(800);
        h.call(2, "scene_read", json!({}));
        h.call(3, "scene_read", json!({}));
        std::thread::sleep(Duration::from_millis(200));
        assert_eq!(h.cancel(3), CancelDecision::DroppedFromQueue);
        let r2 = h.recv();
        assert_eq!(r2.id, json!(2));
        assert!(!result_text(&r2).0);
        let r3 = h.recv();
        assert_eq!(r3.id, json!(3));
        let (is_err, text) = result_text(&r3);
        assert!(
            is_err && text.contains("cancelled before execution"),
            "{}",
            text
        );
        std::thread::sleep(Duration::from_millis(300));
        assert_eq!(mock.records("render_capture", Some("job_cancel")).len(), 0);
        assert_eq!(mock.records("job_cancel", None).len(), 0);
        assert_eq!(
            mock.records("scene_read", None).len(),
            2,
            "only ids 1 and 2 reached the bridge"
        );
        h.finish();
    }

    #[test]
    fn test_c03_cancel_in_flight_request_sends_owned_job_cancel() {
        let mock = MockBridge::start();
        let h = Harness::start(mock.port);
        h.call(4, "render_capture", json!({"mode": "sequence"}));
        std::thread::sleep(Duration::from_millis(200));
        assert_eq!(h.cancel(4), CancelDecision::MarkedInFlight);
        // Nothing may be sent while the request that creates the job is still running.
        assert_eq!(mock.records("render_capture", Some("job_cancel")).len(), 0);
        let resp = h.recv();
        assert_eq!(resp.id, json!(4));
        let (is_err, text) = result_text(&resp);
        assert!(!is_err, "{}", text);
        assert!(text.contains("job_1_1"));

        let deadline = Instant::now() + Duration::from_secs(5);
        while mock
            .records("render_capture", Some("job_cancel"))
            .is_empty()
            && Instant::now() < deadline
        {
            std::thread::sleep(Duration::from_millis(25));
        }
        std::thread::sleep(Duration::from_millis(200));
        let cancels = mock.records("render_capture", Some("job_cancel"));
        assert_eq!(
            cancels.len(),
            1,
            "exactly one owned job_cancel: {:?}",
            cancels
        );
        let responded_at = mock
            .sequence_responded_at
            .lock()
            .unwrap()
            .expect("sequence answered");
        assert!(
            cancels[0].at >= responded_at,
            "job_cancel must follow the sequence response"
        );
        assert_eq!(cancels[0].params["owner_request_id"], "4");
        assert_eq!(cancels[0].params["job_id"], "job_1_1");
        assert!(
            cancels[0].accepted,
            "mock bridge must accept owner+job match"
        );
        let seq = mock.records("render_capture", Some("sequence"));
        assert_eq!(seq.len(), 1);
        assert_eq!(seq[0].params["_mcp_request_id"], "4");
        h.finish();
    }

    #[test]
    fn test_c03_cancel_after_completion_is_ignored() {
        let mock = MockBridge::start();
        let h = Harness::start(mock.port);
        h.call(5, "render_capture", json!({"mode": "sequence"}));
        let resp = h.recv();
        assert!(!result_text(&resp).0);
        assert_eq!(h.cancel(5), CancelDecision::Ignored);
        std::thread::sleep(Duration::from_millis(1000));
        assert_eq!(mock.records("render_capture", Some("job_cancel")).len(), 0);
        h.finish();
    }

    #[test]
    fn test_c03_cancel_of_sync_request_in_flight_sends_nothing() {
        let mock = MockBridge::start();
        let h = Harness::start(mock.port);
        mock.set_next_scene_read_delay_ms(400);
        h.call(7, "scene_read", json!({}));
        std::thread::sleep(Duration::from_millis(100));
        assert_eq!(h.cancel(7), CancelDecision::MarkedInFlight);
        assert_eq!(h.recv().id, json!(7));
        std::thread::sleep(Duration::from_millis(500));
        assert_eq!(mock.records("render_capture", Some("job_cancel")).len(), 0);
        h.finish();
    }
}
