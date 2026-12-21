//! Exhaustive interleaving check of the real `RequestTracker` (K5 cancel ownership).
//!
//! Scope: two distinct MCP request ids, one worker thread, every interleaving of
//! enqueue / notifications-cancelled / begin / finish that the reader + worker
//! protocol allows. Each event sequence is replayed on a fresh real
//! `RequestTracker` and every observable decision is compared with the model.
//!
//! Property: a cancellation is never lost and never poisons another request.
//! * cancel while queued -> begin returns Skip, the call never runs, no job_cancel;
//! * cancel while in flight -> finish returns CancelJob{owner, job_id} exactly when
//!   the finished call produced a running job with a non-empty job_id;
//! * cancel after completion / for an unknown id -> Ignored, no state left behind;
//! * after all requests are terminal, the tracker is empty.
//!
//! Run: cargo test --test cancel_ownership_model

use blender_mcp::dispatch::{Begin, CancelDecision, FinishAction, RequestTracker};
use serde_json::{json, Value};

const IDS: [&str; 2] = ["1", "2"];
const ALL_KINDS: [Kind; 5] = [
    Kind::RunningJob,
    Kind::RunningNoJobId,
    Kind::RunningEmptyJobId,
    Kind::NoJob,
    Kind::Null,
];

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Phase {
    Unseen,
    Queued,
    InFlight,
    Done,
    Skipped,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Kind {
    RunningJob,
    RunningNoJobId,
    RunningEmptyJobId,
    NoJob,
    Null,
}

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
enum Event {
    Enqueue(usize),
    Cancel(usize),
    Begin(usize),
    Finish(usize, Kind),
}

#[derive(Clone, Debug)]
struct Model {
    phase: [Phase; 2],
    worker: Option<usize>,
    cancel_queued: [bool; 2],
    cancel_inflight: [bool; 2],
    terminal_cancel_tried: [bool; 2],
    finish_kind: [Option<Kind>; 2],
    emitted: [usize; 2],
}

#[derive(Debug, PartialEq, Eq)]
enum Outcome {
    None,
    Cancel(CancelDecision),
    Begin(Begin),
    Finish(FinishAction),
}

impl Model {
    fn initial() -> Self {
        Self {
            phase: [Phase::Unseen, Phase::Unseen],
            worker: None,
            cancel_queued: [false, false],
            cancel_inflight: [false, false],
            terminal_cancel_tried: [false, false],
            finish_kind: [None, None],
            emitted: [0, 0],
        }
    }

    fn is_terminal(&self) -> bool {
        self.worker.is_none()
            && self
                .phase
                .iter()
                .all(|p| matches!(p, Phase::Done | Phase::Skipped))
            && self.terminal_cancel_tried.iter().all(|t| *t)
    }
}

fn result_for(kind: Kind, id: &str) -> Value {
    match kind {
        Kind::RunningJob => json!({"status": "running", "job_id": format!("job_{id}")}),
        Kind::RunningNoJobId => json!({"status": "running"}),
        Kind::RunningEmptyJobId => json!({"status": "running", "job_id": ""}),
        Kind::NoJob => json!({"objects": []}),
        Kind::Null => Value::Null,
    }
}

fn expected_job_cancel(kind: Kind, id: &str) -> FinishAction {
    if matches!(kind, Kind::RunningJob) {
        FinishAction::CancelJob {
            owner_request_id: id.to_string(),
            job_id: format!("job_{id}"),
        }
    } else {
        FinishAction::None
    }
}

/// Advance the model by one protocol event and return the observable decision
/// the real tracker must produce for it.
fn model_step(model: &mut Model, event: Event) -> Outcome {
    match event {
        Event::Enqueue(i) => {
            assert_eq!(
                model.phase[i],
                Phase::Unseen,
                "enqueue only for an unseen id"
            );
            model.phase[i] = Phase::Queued;
            Outcome::None
        }
        Event::Cancel(i) => match model.phase[i] {
            Phase::Queued => {
                model.cancel_queued[i] = true;
                Outcome::Cancel(CancelDecision::DroppedFromQueue)
            }
            Phase::InFlight => {
                model.cancel_inflight[i] = true;
                Outcome::Cancel(CancelDecision::MarkedInFlight)
            }
            Phase::Done | Phase::Skipped => {
                assert!(
                    !model.terminal_cancel_tried[i],
                    "cancel after completion tried once"
                );
                model.terminal_cancel_tried[i] = true;
                Outcome::Cancel(CancelDecision::Ignored)
            }
            Phase::Unseen => Outcome::Cancel(CancelDecision::Ignored),
        },
        Event::Begin(i) => {
            assert_eq!(model.phase[i], Phase::Queued, "begin only for a queued id");
            assert!(model.worker.is_none(), "single worker");
            if model.cancel_queued[i] {
                model.phase[i] = Phase::Skipped;
                Outcome::Begin(Begin::Skip)
            } else {
                model.phase[i] = Phase::InFlight;
                model.worker = Some(i);
                Outcome::Begin(Begin::Run)
            }
        }
        Event::Finish(i, kind) => {
            assert_eq!(
                model.worker,
                Some(i),
                "finish only for the in-flight request"
            );
            let action = if model.cancel_inflight[i] {
                expected_job_cancel(kind, IDS[i])
            } else {
                FinishAction::None
            };
            if !matches!(action, FinishAction::None) {
                model.emitted[i] += 1;
            }
            model.phase[i] = Phase::Done;
            model.finish_kind[i] = Some(kind);
            model.worker = None;
            Outcome::Finish(action)
        }
    }
}

fn enabled_events(model: &Model) -> Vec<Event> {
    let mut events = Vec::new();
    for i in 0..2 {
        match model.phase[i] {
            Phase::Unseen => {
                events.push(Event::Enqueue(i));
                // Unknown-id cancel before enqueue is covered by the deterministic test.
            }
            Phase::Queued => {
                if !model.cancel_queued[i] {
                    events.push(Event::Cancel(i));
                }
                if model.worker.is_none() {
                    events.push(Event::Begin(i));
                }
            }
            Phase::InFlight => {
                if !model.cancel_inflight[i] {
                    events.push(Event::Cancel(i));
                }
                if model.worker == Some(i) {
                    for kind in ALL_KINDS {
                        events.push(Event::Finish(i, kind));
                    }
                }
            }
            Phase::Done | Phase::Skipped => {
                if !model.terminal_cancel_tried[i] {
                    events.push(Event::Cancel(i));
                }
            }
        }
    }
    events
}

fn replay_and_check(events: &[Event]) -> RequestTracker {
    let mut tracker = RequestTracker::new();
    let mut model = Model::initial();
    for &event in events {
        let outcome = model_step(&mut model, event);
        match (event, outcome) {
            (Event::Enqueue(i), Outcome::None) => tracker.enqueue(IDS[i]),
            (Event::Cancel(i), Outcome::Cancel(expected)) => {
                assert_eq!(
                    tracker.cancel(IDS[i]),
                    expected,
                    "cancel({}) after {:?}",
                    IDS[i],
                    events
                );
            }
            (Event::Begin(i), Outcome::Begin(expected)) => {
                assert_eq!(
                    tracker.begin(IDS[i]),
                    expected,
                    "begin({}) after {:?}",
                    IDS[i],
                    events
                );
            }
            (Event::Finish(i, kind), Outcome::Finish(expected)) => {
                let actual = tracker.finish(IDS[i], &result_for(kind, IDS[i]));
                assert_eq!(
                    actual, expected,
                    "finish({}, {:?}) after {:?}",
                    IDS[i], kind, events
                );
            }
            other => panic!("model/event mismatch: {:?}", other),
        }
    }
    tracker
}

fn check_leaf(model: &Model, events: &[Event], tracker: &RequestTracker) {
    assert!(
        tracker.is_empty(),
        "tracker leaked state after {:?}",
        events
    );
    for i in 0..2 {
        assert!(
            model.emitted[i] <= 1,
            "at most one job_cancel per request: {:?}",
            events
        );
        let should_cancel =
            model.cancel_inflight[i] && matches!(model.finish_kind[i], Some(Kind::RunningJob));
        let expected_emitted = usize::from(should_cancel);
        assert_eq!(
            model.emitted[i], expected_emitted,
            "job_cancel emission for id {} after {:?}",
            IDS[i], events
        );
    }
}

fn explore(model: &mut Model, events: &mut Vec<Event>, leaves: &mut usize) {
    if model.is_terminal() {
        let tracker = replay_and_check(events);
        check_leaf(model, events, &tracker);
        *leaves += 1;
        return;
    }
    for event in enabled_events(model) {
        let mut next = model.clone();
        let _ = model_step(&mut next, event);
        events.push(event);
        explore(&mut next, events, leaves);
        events.pop();
    }
}

#[test]
fn test_all_interleavings_preserve_cancel_ownership() {
    let mut model = Model::initial();
    let mut events = Vec::new();
    let mut leaves = 0usize;
    explore(&mut model, &mut events, &mut leaves);
    assert!(
        leaves > 100,
        "expected a broad interleaving space, explored {leaves}"
    );
    eprintln!("explored {leaves} complete interleavings");
}

#[test]
fn test_queued_cancel_is_dropped_before_execution() {
    let mut t = RequestTracker::new();
    t.enqueue("3");
    assert_eq!(t.cancel("3"), CancelDecision::DroppedFromQueue);
    assert_eq!(
        t.cancel("3"),
        CancelDecision::DroppedFromQueue,
        "second cancel while queued is idempotent"
    );
    assert_eq!(t.begin("3"), Begin::Skip);
    assert_eq!(
        t.cancel("3"),
        CancelDecision::Ignored,
        "cancel after skip is ignored"
    );
    assert!(t.is_empty());
}

#[test]
fn test_in_flight_cancel_is_owner_qualified_once() {
    let mut t = RequestTracker::new();
    t.enqueue("4");
    assert_eq!(t.begin("4"), Begin::Run);
    assert_eq!(t.cancel("4"), CancelDecision::MarkedInFlight);
    let result = json!({"status": "running", "job_id": "job_4"});
    assert_eq!(
        t.finish("4", &result),
        FinishAction::CancelJob {
            owner_request_id: "4".to_string(),
            job_id: "job_4".to_string(),
        }
    );
    assert_eq!(t.cancel("4"), CancelDecision::Ignored);
    assert!(t.is_empty());
}

#[test]
fn test_completed_and_unknown_cancel_do_not_poison_id_reuse() {
    let mut t = RequestTracker::new();
    assert_eq!(t.cancel("9"), CancelDecision::Ignored);
    t.enqueue("9");
    assert_eq!(t.begin("9"), Begin::Run);
    assert_eq!(
        t.finish("9", &json!({"status": "running", "job_id": "job_9"})),
        FinishAction::None
    );
    assert_eq!(
        t.cancel("9"),
        CancelDecision::Ignored,
        "cancel after completion is ignored"
    );
    t.enqueue("9");
    assert_eq!(
        t.begin("9"),
        Begin::Run,
        "reused id is not poisoned by an ignored cancel"
    );
    assert_eq!(t.finish("9", &Value::Null), FinishAction::None);
    assert!(t.is_empty());
}

#[test]
fn test_finish_without_running_job_emits_nothing() {
    for kind in [
        Kind::RunningNoJobId,
        Kind::RunningEmptyJobId,
        Kind::NoJob,
        Kind::Null,
    ] {
        let mut t = RequestTracker::new();
        t.enqueue("5");
        assert_eq!(t.begin("5"), Begin::Run);
        assert_eq!(t.cancel("5"), CancelDecision::MarkedInFlight);
        assert_eq!(
            t.finish("5", &result_for(kind, "5")),
            FinishAction::None,
            "kind {:?}",
            kind
        );
        assert!(t.is_empty());
    }
}
