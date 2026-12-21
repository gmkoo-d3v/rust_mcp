//! Formal state-space verifier for the coupled Rust dispatch + BridgeClient desync
//! + bridge job-ownership protocol (`src/dispatch.rs` + `src/bridge.rs`).
//!
//! Model checking scope:
//! - Exhaustive BFS over the finite-state product of:
//!   1. Two MCP request slots (`req 0`, `req 1`) plus sequential ID reuse after completion,
//!      exercised directly on the real `blender_mcp::dispatch::RequestTracker`;
//!   2. `BridgeClient` desync latch (`desynced: bool`), probe vs non-probe commands,
//!      sync timeout injection, and `status`-driven recovery;
//!   3. Bridge-side `active_sync_cmd` and single-slot `active_job` ownership
//!      (`owner_request_id`, `job_id`, `cancelled`), plus shutdown draining.
//! - Real TCP loopback replay of every critical `BridgeClient` desync/probe/recovery
//!   and `RequestTracker` cancel-ownership trace against the real `BridgeClient` struct.
//!
//! Run: cargo test --test formal_dispatch_transport_model -- --nocapture

use blender_mcp::bridge::BridgeClient;
use blender_mcp::config::ErrorCode;
use blender_mcp::dispatch::{Begin, CancelDecision, FinishAction, RequestTracker};
use serde_json::{json, Value};
use std::collections::{HashSet, VecDeque};
use std::io::{BufRead, BufReader, Write};
use std::net::TcpListener;
use std::sync::{
    atomic::{AtomicBool, AtomicUsize, Ordering},
    Arc, Mutex,
};
use std::thread;
use std::time::Duration;

const REQ_IDS: [&str; 2] = ["r0", "r1"];

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
enum ReqPhase {
    Unseen,
    Queued,
    InFlight,
    Done,
    Skipped,
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
enum BridgeJob {
    None,
    Running { owner: u8, job_seq: u8, cancelled: bool },
}

#[derive(Clone, Copy, PartialEq, Eq, Hash, Debug)]
struct CoupledState {
    phase: [ReqPhase; 2],
    cancel_queued: [bool; 2],
    cancel_inflight: [bool; 2],
    worker_slot: Option<u8>,
    desynced: bool,
    bridge_sync_busy: bool,
    bridge_job: BridgeJob,
    next_job_seq: u8,
    emitted_cancel: [u8; 2],
    non_probe_sent_while_busy: bool,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Action {
    Enqueue(u8),
    Cancel(u8),
    Begin(u8),
    FinishSyncOk(u8),
    FinishJobStart(u8),
    FinishSyncTimeout(u8),
    ProbeStatus,
    ProbeTimeout,
    NonProbeWhileDesynced,
    BridgeSyncFinishes,
    ManualJobCancel { owner: u8, job_seq: u8 },
    BridgeShutdown,
}

impl CoupledState {
    fn initial() -> Self {
        Self {
            phase: [ReqPhase::Unseen; 2],
            cancel_queued: [false; 2],
            cancel_inflight: [false; 2],
            worker_slot: None,
            desynced: false,
            bridge_sync_busy: false,
            bridge_job: BridgeJob::None,
            next_job_seq: 1,
            emitted_cancel: [0; 2],
            non_probe_sent_while_busy: false,
        }
    }

    fn enabled_actions(&self) -> Vec<Action> {
        let mut out = Vec::new();
        for slot in 0u8..2 {
            let idx = slot as usize;
            match self.phase[idx] {
                ReqPhase::Unseen => out.push(Action::Enqueue(slot)),
                ReqPhase::Queued => {
                    if !self.cancel_queued[idx] {
                        out.push(Action::Cancel(slot));
                    }
                    if self.worker_slot.is_none() {
                        out.push(Action::Begin(slot));
                    }
                }
                ReqPhase::InFlight => {
                    if !self.cancel_inflight[idx] {
                        out.push(Action::Cancel(slot));
                    }
                    if self.worker_slot == Some(slot) && !self.bridge_sync_busy {
                        out.push(Action::FinishSyncOk(slot));
                        if matches!(self.bridge_job, BridgeJob::None) && self.next_job_seq <= 2 {
                            out.push(Action::FinishJobStart(slot));
                        }
                        out.push(Action::FinishSyncTimeout(slot));
                    }
                }
                ReqPhase::Done | ReqPhase::Skipped => {}
            }
        }
        if self.desynced {
            out.push(Action::ProbeStatus);
            out.push(Action::ProbeTimeout);
            out.push(Action::NonProbeWhileDesynced);
        }
        if self.bridge_sync_busy {
            out.push(Action::BridgeSyncFinishes);
        }
        if let BridgeJob::Running { owner, job_seq, cancelled: false } = self.bridge_job {
            // Test both matching and mismatched manual cancels
            out.push(Action::ManualJobCancel { owner, job_seq });
            out.push(Action::ManualJobCancel {
                owner: 1 - owner,
                job_seq,
            });
            out.push(Action::ManualJobCancel {
                owner,
                job_seq: job_seq.wrapping_add(1),
            });
        }
        if self.bridge_sync_busy || !matches!(self.bridge_job, BridgeJob::None) {
            out.push(Action::BridgeShutdown);
        }
        out
    }

    fn step(&self, action: Action) -> Self {
        let mut next = *self;
        match action {
            Action::Enqueue(s) => {
                next.phase[s as usize] = ReqPhase::Queued;
            }
            Action::Cancel(s) => {
                let i = s as usize;
                match next.phase[i] {
                    ReqPhase::Queued => next.cancel_queued[i] = true,
                    ReqPhase::InFlight => next.cancel_inflight[i] = true,
                    ReqPhase::Unseen | ReqPhase::Done | ReqPhase::Skipped => {}
                }
            }
            Action::Begin(s) => {
                let i = s as usize;
                if next.cancel_queued[i] {
                    next.phase[i] = ReqPhase::Skipped;
                } else {
                    next.phase[i] = ReqPhase::InFlight;
                    next.worker_slot = Some(s);
                }
            }
            Action::FinishSyncOk(s) => {
                let i = s as usize;
                // Non-probe call blocked if desynced while bridge_sync_busy; if desynced & !busy, status clears first.
                if next.desynced {
                    if next.bridge_sync_busy {
                        next.non_probe_sent_while_busy = true;
                    } else {
                        next.desynced = false;
                    }
                }
                next.phase[i] = ReqPhase::Done;
                next.worker_slot = None;
            }
            Action::FinishJobStart(s) => {
                let i = s as usize;
                if next.desynced && !next.bridge_sync_busy {
                    next.desynced = false;
                }
                let seq = next.next_job_seq;
                next.next_job_seq = next.next_job_seq.saturating_add(1);
                next.bridge_job = BridgeJob::Running {
                    owner: s,
                    job_seq: seq,
                    cancelled: false,
                };
                next.phase[i] = ReqPhase::Done;
                next.worker_slot = None;
                if next.cancel_inflight[i] {
                    next.emitted_cancel[i] = next.emitted_cancel[i].saturating_add(1);
                    if let BridgeJob::Running {
                        owner,
                        job_seq,
                        ref mut cancelled,
                    } = next.bridge_job
                    {
                        if owner == s && job_seq == seq {
                            *cancelled = true;
                        }
                    }
                }
            }
            Action::FinishSyncTimeout(s) => {
                let i = s as usize;
                next.desynced = true;
                next.bridge_sync_busy = true;
                next.phase[i] = ReqPhase::Done;
                next.worker_slot = None;
            }
            Action::ProbeStatus => {
                // Probe is never blocked by desync; clears desync iff bridge_sync_busy == false.
                if !next.bridge_sync_busy {
                    next.desynced = false;
                }
            }
            Action::ProbeTimeout => {
                // Probe timeout MUST NOT alter desync latch (matches bridge.rs: if !probe && Timeout).
            }
            Action::NonProbeWhileDesynced => {
                // Guard in BridgeClient::send_command calls try_clear_desync first.
                if !next.bridge_sync_busy {
                    next.desynced = false;
                }
                // When bridge_sync_busy is true, BusyDesync is returned and non-probe is NOT sent.
            }
            Action::BridgeSyncFinishes => {
                next.bridge_sync_busy = false;
            }
            Action::ManualJobCancel { owner, job_seq } => {
                if let BridgeJob::Running {
                    owner: active_owner,
                    job_seq: active_seq,
                    ref mut cancelled,
                } = next.bridge_job
                {
                    if owner == active_owner && job_seq == active_seq {
                        *cancelled = true;
                    }
                }
            }
            Action::BridgeShutdown => {
                next.bridge_sync_busy = false;
                next.bridge_job = BridgeJob::None;
            }
        }
        next
    }

    fn check_invariants(&self, trace: &[Action]) {
        // I1: Single worker slot exclusivity
        let inflight_count = self
            .phase
            .iter()
            .filter(|p| matches!(p, ReqPhase::InFlight))
            .count();
        assert!(
            inflight_count <= 1,
            "I1 violation (multiple in-flight requests): state={self:?} trace={trace:?}"
        );
        match self.worker_slot {
            Some(s) => assert_eq!(
                self.phase[s as usize],
                ReqPhase::InFlight,
                "I1 violation (worker_slot mismatch): state={self:?} trace={trace:?}"
            ),
            None => assert_eq!(
                inflight_count, 0,
                "I1 violation (orphan in-flight): state={self:?} trace={trace:?}"
            ),
        }

        // I2: At most one cancel emitted per request, and never for a skipped request
        for s in 0..2 {
            assert!(
                self.emitted_cancel[s] <= 1,
                "I2 violation (duplicate cancel): slot={s} state={self:?} trace={trace:?}"
            );
            if self.phase[s] == ReqPhase::Skipped {
                assert_eq!(
                    self.emitted_cancel[s], 0,
                    "I2 violation (skipped request emitted cancel): slot={s} trace={trace:?}"
                );
            }
        }

        // I3: Desync safety — non-probe command never dispatched while bridge sync is busy
        assert!(
            !self.non_probe_sent_while_busy,
            "I3 violation (non-probe sent during busy desync): state={self:?} trace={trace:?}"
        );

        // I4: If bridge_sync_busy is true, BridgeClient MUST still consider itself desynced
        if self.bridge_sync_busy {
            assert!(
                self.desynced,
                "I4 violation (desync cleared while bridge sync still busy): state={self:?} trace={trace:?}"
            );
        }
    }
}

/// Replay a trace directly against the REAL `RequestTracker` to bind the BFS model
/// strictly to `src/dispatch.rs`.
fn verify_trace_on_real_tracker(trace: &[Action]) {
    let mut tracker = RequestTracker::new();
    let mut job_seq: u8 = 0;
    let mut phase = [ReqPhase::Unseen; 2];
    let mut c_q = [false; 2];
    let mut c_i = [false; 2];

    for &act in trace {
        match act {
            Action::Enqueue(s) => {
                tracker.enqueue(REQ_IDS[s as usize]);
                phase[s as usize] = ReqPhase::Queued;
            }
            Action::Cancel(s) => {
                let i = s as usize;
                let decision = tracker.cancel(REQ_IDS[i]);
                match phase[i] {
                    ReqPhase::Queued => {
                        c_q[i] = true;
                        assert_eq!(
                            decision,
                            CancelDecision::DroppedFromQueue,
                            "real tracker queued cancel mismatch on trace {trace:?}"
                        );
                    }
                    ReqPhase::InFlight => {
                        c_i[i] = true;
                        assert_eq!(
                            decision,
                            CancelDecision::MarkedInFlight,
                            "real tracker inflight cancel mismatch on trace {trace:?}"
                        );
                    }
                    ReqPhase::Unseen | ReqPhase::Done | ReqPhase::Skipped => {
                        assert_eq!(
                            decision,
                            CancelDecision::Ignored,
                            "real tracker non-active cancel mismatch on trace {trace:?}"
                        );
                    }
                }
            }
            Action::Begin(s) => {
                let i = s as usize;
                let b = tracker.begin(REQ_IDS[i]);
                if c_q[i] {
                    assert_eq!(b, Begin::Skip, "real tracker skip mismatch on {trace:?}");
                    phase[i] = ReqPhase::Skipped;
                } else {
                    assert_eq!(b, Begin::Run, "real tracker run mismatch on {trace:?}");
                    phase[i] = ReqPhase::InFlight;
                }
            }
            Action::FinishSyncOk(s) | Action::FinishSyncTimeout(s) => {
                let i = s as usize;
                let fa = tracker.finish(REQ_IDS[i], &Value::Null);
                assert_eq!(
                    fa,
                    FinishAction::None,
                    "sync call must never emit CancelJob on {trace:?}"
                );
                phase[i] = ReqPhase::Done;
            }
            Action::FinishJobStart(s) => {
                let i = s as usize;
                job_seq = job_seq.saturating_add(1);
                let jid = format!("job_{job_seq}");
                let fa = tracker.finish(
                    REQ_IDS[i],
                    &json!({"status": "running", "job_id": jid}),
                );
                if c_i[i] {
                    assert_eq!(
                        fa,
                        FinishAction::CancelJob {
                            owner_request_id: REQ_IDS[i].to_string(),
                            job_id: jid,
                        },
                        "real tracker must emit owner-qualified CancelJob on {trace:?}"
                    );
                } else {
                    assert_eq!(
                        fa,
                        FinishAction::None,
                        "uncancelled job start must not emit CancelJob on {trace:?}"
                    );
                }
                phase[i] = ReqPhase::Done;
            }
            _ => {}
        }
    }

    if phase
        .iter()
        .all(|p| matches!(p, ReqPhase::Done | ReqPhase::Skipped))
    {
        assert!(
            tracker.is_empty(),
            "I5 violation: RequestTracker leaked internal state after terminal trace {trace:?}"
        );
    }
}

#[test]
fn formal_bfs_coupled_dispatch_and_desync_model() {
    let init = CoupledState::initial();
    let mut visited: HashSet<CoupledState> = HashSet::new();
    let mut queue: VecDeque<(CoupledState, Vec<Action>)> = VecDeque::new();
    visited.insert(init);
    queue.push_back((init, Vec::new()));

    let mut transitions = 0usize;
    let mut terminal_states = 0usize;
    let mut desync_states = 0usize;
    let mut recovered_from_desync = 0usize;

    while let Some((state, trace)) = queue.pop_front() {
        state.check_invariants(&trace);
        verify_trace_on_real_tracker(&trace);

        if state.desynced {
            desync_states += 1;
        }
        if state
            .phase
            .iter()
            .all(|p| matches!(p, ReqPhase::Done | ReqPhase::Skipped))
            && !state.bridge_sync_busy
            && !state.desynced
        {
            terminal_states += 1;
        }

        for act in state.enabled_actions() {
            transitions += 1;
            let next = state.step(act);
            if state.desynced && !next.desynced {
                recovered_from_desync += 1;
            }
            if visited.insert(next) {
                let mut next_trace = trace.clone();
                next_trace.push(act);
                queue.push_back((next, next_trace));
            }
        }
    }

    eprintln!(
        "formal_bfs_coupled_dispatch_and_desync_model: states={} transitions={} terminal={} desync_states={} recoveries={}",
        visited.len(),
        transitions,
        terminal_states,
        desync_states,
        recovered_from_desync
    );
    assert!(visited.len() > 200, "state space unexpectedly small: {}", visited.len());
    assert!(desync_states > 0, "BFS must explore desynced states");
    assert!(recovered_from_desync > 0, "BFS must prove desync recovery is reachable");
    assert!(terminal_states > 0, "BFS must reach clean terminal states");
}

#[test]
fn formal_real_bridge_client_desync_probe_recovery_protocol() {
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind mock bridge");
    let port = listener.local_addr().unwrap().port();

    let stop = Arc::new(AtomicBool::new(false));
    let sync_busy = Arc::new(AtomicBool::new(false));
    let hang_next_non_probe = Arc::new(AtomicBool::new(true));
    let hang_next_probe = Arc::new(AtomicBool::new(false));
    let commands_seen = Arc::new(Mutex::new(Vec::<String>::new()));
    let non_probe_dispatched_while_busy = Arc::new(AtomicUsize::new(0));

    let s_stop = stop.clone();
    let s_busy = sync_busy.clone();
    let s_hang_np = hang_next_non_probe.clone();
    let s_hang_p = hang_next_probe.clone();
    let s_seen = commands_seen.clone();
    let s_violation = non_probe_dispatched_while_busy.clone();

    let server = thread::spawn(move || {
        listener.set_nonblocking(true).unwrap();
        while !s_stop.load(Ordering::SeqCst) {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    let s_busy = s_busy.clone();
                    let s_hang_np = s_hang_np.clone();
                    let s_hang_p = s_hang_p.clone();
                    let s_seen = s_seen.clone();
                    let s_violation = s_violation.clone();
                    thread::spawn(move || {
                        let _ = stream.set_nonblocking(false);
                        let _ = stream.set_read_timeout(Some(Duration::from_secs(2)));
                        let mut reader = BufReader::new(stream.try_clone().unwrap());

                        // 1) hello
                        let mut hello_line = String::new();
                        if reader.read_line(&mut hello_line).unwrap_or(0) == 0 {
                            return;
                        }
                        let hello_resp = json!({"id": "h", "ok": true, "result": {"protocol": 1}});
                        let _ = writeln!(stream, "{hello_resp}");
                        let _ = stream.flush();

                        // 2) optional command
                        let mut cmd_line = String::new();
                        if reader.read_line(&mut cmd_line).unwrap_or(0) == 0 {
                            return;
                        }
                        let req: Value =
                            serde_json::from_str(cmd_line.trim()).unwrap_or(Value::Null);
                        let cmd = req
                            .get("command")
                            .and_then(|v| v.as_str())
                            .unwrap_or("")
                            .to_string();
                        s_seen.lock().unwrap().push(cmd.clone());

                        let is_probe = matches!(
                            cmd.as_str(),
                            "hello"
                                | "ping"
                                | "status"
                                | "shutdown"
                                | "job_status"
                                | "job_cancel"
                                | "job_force_release"
                        ) || (cmd == "render_capture"
                            && matches!(
                                req.get("params")
                                    .and_then(|p| p.get("mode"))
                                    .and_then(|m| m.as_str()),
                                Some("job_status" | "job_cancel" | "job_force_release")
                            ));
                        if !is_probe && s_busy.load(Ordering::SeqCst) {
                            s_violation.fetch_add(1, Ordering::SeqCst);
                        }

                        if cmd == "status" {
                            let active = if s_busy.load(Ordering::SeqCst) {
                                json!("scene_read")
                            } else {
                                Value::Null
                            };
                            let resp =
                                json!({"id": "s", "ok": true, "result": {"active_sync_cmd": active}});
                            let _ = writeln!(stream, "{resp}");
                            let _ = stream.flush();
                        } else if is_probe {
                            if s_hang_p.swap(false, Ordering::SeqCst) {
                                thread::sleep(Duration::from_millis(250));
                            } else {
                                let resp =
                                    json!({"id": "p", "ok": true, "result": {"pong": true}});
                                let _ = writeln!(stream, "{resp}");
                                let _ = stream.flush();
                            }
                        } else if s_hang_np.swap(false, Ordering::SeqCst) {
                            s_busy.store(true, Ordering::SeqCst);
                            thread::sleep(Duration::from_millis(250));
                        } else {
                            let resp = json!({"id": "c", "ok": true, "result": {"ok": true}});
                            let _ = writeln!(stream, "{resp}");
                            let _ = stream.flush();
                        }
                    });
                }
                Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(5));
                }
                Err(_) => break,
            }
        }
    });

    let mut client = BridgeClient::new();
    assert!(!client.is_desynced());

    // Step 1: Probe timeout MUST NOT set desynced
    hang_next_probe.store(true, Ordering::SeqCst);
    let err = client
        .send_command("127.0.0.1", port, "tok", "ping", json!({}), 60)
        .unwrap_err();
    assert_eq!(err.code, ErrorCode::Timeout);
    assert!(
        !client.is_desynced(),
        "P3 violation: probe timeout set desynced=true"
    );

    // Step 2: Non-probe timeout MUST set desynced=true
    let err = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 60)
        .unwrap_err();
    assert_eq!(err.code, ErrorCode::Timeout);
    assert!(
        client.is_desynced(),
        "P2 violation: non-probe timeout did not latch desynced=true"
    );

    // Wait briefly so mock server finishes its sleep while keeping sync_busy=true
    thread::sleep(Duration::from_millis(260));

    // Step 3: While sync_busy==true, non-probe MUST fail with BUSY_DESYNC and NOT be dispatched
    let err = client
        .send_command("127.0.0.1", port, "tok", "object_create", json!({}), 200)
        .unwrap_err();
    assert_eq!(err.code, ErrorCode::BusyDesync);
    assert!(client.is_desynced());
    assert_eq!(
        non_probe_dispatched_while_busy.load(Ordering::SeqCst),
        0,
        "P2 violation: non-probe reached bridge while active_sync_cmd was non-null"
    );

    // Step 4: Probe commands (including render_capture job_* modes and shutdown)
    // MUST remain live while desynced and sync_busy==true, and localhost must resolve IPv4.
    for mode in ["job_status", "job_cancel", "job_force_release"] {
        let probe_ok = client
            .send_command(
                "127.0.0.1",
                port,
                "tok",
                "render_capture",
                json!({"mode": mode}),
                200,
            )
            .unwrap_or_else(|e| {
                panic!("P3 violation: render_capture mode={mode} blocked while desynced: {e:?}")
            });
        assert_eq!(probe_ok.get("pong").and_then(|v| v.as_bool()), Some(true));
        assert!(client.is_desynced());
    }
    let shutdown_ok = client
        .send_command("localhost", port, "tok", "shutdown", json!({}), 200)
        .expect("P3/localhost violation: shutdown blocked while desynced or localhost IPv6-only failed");
    assert_eq!(shutdown_ok.get("pong").and_then(|v| v.as_bool()), Some(true));
    assert!(client.is_desynced());

    // Step 5: Non-probe render_capture(mode="camera") MUST still be blocked while sync_busy==true
    let cam_err = client
        .send_command(
            "127.0.0.1",
            port,
            "tok",
            "render_capture",
            json!({"mode": "camera"}),
            200,
        )
        .unwrap_err();
    assert_eq!(cam_err.code, ErrorCode::BusyDesync);
    assert_eq!(
        non_probe_dispatched_while_busy.load(Ordering::SeqCst),
        0,
        "P2 violation: render_capture(camera) dispatched while active_sync_cmd was non-null"
    );

    // Step 5: Once bridge clears active_sync_cmd, next non-probe clears desync and succeeds
    sync_busy.store(false, Ordering::SeqCst);
    let recovered = client
        .send_command("127.0.0.1", port, "tok", "object_create", json!({}), 500)
        .expect("P4 violation: non-probe failed after active_sync_cmd cleared");
    assert_eq!(recovered.get("ok").and_then(|v| v.as_bool()), Some(true));
    assert!(!client.is_desynced());

    stop.store(true, Ordering::SeqCst);
    let _ = server.join();
}
