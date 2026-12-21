//! C03 cancellation ownership, exercised through the real `blender-mcp` stdio binary against a
//! mock TCP bridge (no Blender needed).
//!
//! The mock behaves like the real Python bridge for `render_capture`:
//! * `sequence` creates its job only at the very END of the request (after `SEQUENCE_DELAY_MS`);
//! * a `job_cancel` that arrives BEFORE that moment gets `{cancelled:false, reason:"no_active_job"}`
//!   (so an eager/immediate cancel would be silently lost, review item I1);
//! * a `job_cancel` that arrives afterwards is honoured only when `owner_request_id` and `job_id`
//!   both match the active job (`{cancel_requested:true, job_id}`), otherwise
//!   `{cancelled:false, reason:"not_owner" | "job_id_mismatch"}`.

mod common;

use common::{McpChild, MockBridge, TempDirGuard};
use serde_json::{json, Value};
use std::time::{Duration, Instant};

const RECV: Duration = Duration::from_secs(10);

fn start(tag: &str) -> (TempDirGuard, MockBridge, McpChild) {
    let tmp = TempDirGuard::new(tag);
    let mock = MockBridge::start();
    let mut child = McpChild::spawn_mock(mock.port, tmp.path());
    child.initialize(RECV);
    (tmp, mock, child)
}

fn is_error(resp: &Value) -> bool {
    resp["result"]["isError"].as_bool().expect("isError flag")
}

fn text(resp: &Value) -> String {
    resp["result"]["content"][0]["text"]
        .as_str()
        .unwrap_or("")
        .to_string()
}

fn wait_for_job_cancels(mock: &MockBridge, at_least: usize, timeout: Duration) {
    let deadline = Instant::now() + timeout;
    while mock.job_cancels().len() < at_least && Instant::now() < deadline {
        std::thread::sleep(Duration::from_millis(25));
    }
}

#[test]
fn test_c03_cancel_queued_request_sends_no_job_cancel() {
    let (_tmp, mock, mut child) = start("cancel_q");

    // id1: connect + warm the session. id2 occupies the single worker; id3 waits in the queue.
    child.send_tool_call(1, "scene_read", json!({}));
    assert!(!is_error(&child.read_response(&json!(1), RECV)));
    mock.set_next_scene_read_delay_ms(800);
    child.send_tool_call(2, "scene_read", json!({}));
    child.send_tool_call(3, "scene_read", json!({}));
    child.send_cancel(json!(3));

    let r2 = child.read_response(&json!(2), RECV);
    assert!(!is_error(&r2), "id2 must finish normally: {}", r2);
    let r3 = child.read_response(&json!(3), RECV);
    assert!(
        is_error(&r3),
        "cancelled queued request must be an error: {}",
        r3
    );
    assert!(
        text(&r3).contains("cancelled before execution"),
        "{}",
        text(&r3)
    );

    std::thread::sleep(Duration::from_millis(400));
    assert_eq!(
        mock.job_cancels().len(),
        0,
        "a queued cancel must never reach the bridge"
    );
    assert_eq!(
        mock.records("scene_read").len(),
        2,
        "only ids 1 and 2 reached the bridge; the cancelled id3 never executed"
    );
    child.shutdown_and_wait(RECV);
}

#[test]
fn test_c03_cancel_in_flight_request_sends_owned_job_cancel() {
    let (tmp, mock, mut child) = start("cancel_f");
    let out_dir = tmp.path().join("seq").to_string_lossy().to_string();

    child.send_tool_call(
        4,
        "render_capture",
        json!({"mode": "sequence", "output_dir": out_dir}),
    );
    // The mock answers `sequence` only after ~1s: cancel while the request is still running.
    std::thread::sleep(Duration::from_millis(200));
    child.send_cancel(json!(4));

    let resp = child.read_response(&json!(4), RECV);
    assert!(!is_error(&resp), "{}", resp);
    assert!(
        text(&resp).contains("job_1_1"),
        "sequence result must carry the job id: {}",
        text(&resp)
    );

    wait_for_job_cancels(&mock, 1, Duration::from_secs(5));
    std::thread::sleep(Duration::from_millis(300)); // a duplicate/eager send would show up now
    let cancels = mock.job_cancels();
    assert_eq!(
        cancels.len(),
        1,
        "exactly one job_cancel expected: {:?}",
        cancels
    );
    let responded_at = mock
        .sequence_responded_at()
        .expect("mock answered the sequence request");
    assert!(
        cancels[0].at >= responded_at,
        "job_cancel must be sent AFTER the sequence response (an immediate send finds no job)"
    );
    assert_eq!(cancels[0].params["owner_request_id"], "4");
    assert_eq!(cancels[0].params["job_id"], "job_1_1");
    assert!(
        cancels[0].accepted,
        "mock bridge accepts only a matching owner_request_id + job_id"
    );

    let seq = mock
        .records("render_capture")
        .into_iter()
        .filter(|r| r.params["mode"] == "sequence")
        .collect::<Vec<_>>();
    assert_eq!(seq.len(), 1);
    assert_eq!(
        seq[0].params["_mcp_request_id"], "4",
        "Rust must inject the string request id"
    );
    child.shutdown_and_wait(RECV);
}

#[test]
fn test_c03_cancel_after_completion_is_ignored() {
    let (tmp, mock, mut child) = start("cancel_c");
    let out_dir = tmp.path().join("seq").to_string_lossy().to_string();

    child.send_tool_call(
        5,
        "render_capture",
        json!({"mode": "sequence", "output_dir": out_dir}),
    );
    let resp = child.read_response(&json!(5), RECV);
    assert!(!is_error(&resp), "{}", resp);
    child.send_cancel(json!(5));

    std::thread::sleep(Duration::from_millis(1000));
    assert_eq!(
        mock.job_cancels().len(),
        0,
        "a cancel after the response must be ignored (K5)"
    );
    child.shutdown_and_wait(RECV);
}

#[test]
fn test_c03_cancel_of_in_flight_sync_request_sends_nothing() {
    let (_tmp, mock, mut child) = start("cancel_s");

    mock.set_next_scene_read_delay_ms(500);
    child.send_tool_call(7, "scene_read", json!({}));
    std::thread::sleep(Duration::from_millis(150));
    child.send_cancel(json!(7));
    let resp = child.read_response(&json!(7), RECV);
    assert!(
        !is_error(&resp),
        "an executing sync request is not aborted: {}",
        resp
    );

    std::thread::sleep(Duration::from_millis(500));
    assert_eq!(
        mock.job_cancels().len(),
        0,
        "sync results carry no job_id, nothing to cancel"
    );
    child.shutdown_and_wait(RECV);
}

#[test]
fn test_mcp_exit_does_not_stop_a_reused_gui_bridge() {
    let (_tmp, mock, mut child) = start("gui_exit");

    child.send_tool_call(1, "scene_read", json!({}));
    let resp = child.read_response(&json!(1), RECV);
    assert!(!is_error(&resp), "{}", resp);
    child.shutdown_and_wait(RECV);

    std::thread::sleep(Duration::from_millis(200));
    assert!(
        mock.records("shutdown").is_empty(),
        "server exit must not send shutdown to a reused GUI bridge: {:?}",
        mock.records("shutdown")
    );
}

#[test]
fn test_explicit_session_shutdown_still_stops_the_bridge() {
    let (_tmp, mock, mut child) = start("gui_shutdown");

    child.send_tool_call(1, "scene_read", json!({}));
    let resp = child.read_response(&json!(1), RECV);
    assert!(!is_error(&resp), "{}", resp);
    child.send_tool_call(2, "blender_session", json!({"action": "shutdown"}));
    let resp = child.read_response(&json!(2), RECV);
    assert!(!is_error(&resp), "{}", resp);
    std::thread::sleep(Duration::from_millis(200));
    assert!(
        !mock.records("shutdown").is_empty(),
        "explicit blender_session shutdown must still stop the bridge"
    );
    child.shutdown_and_wait(RECV);
}
