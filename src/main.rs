use blender_mcp::config::Config;
use blender_mcp::dispatch::{self, RequestTracker, SharedTracker};
use blender_mcp::mcp::{self, ControlAction, JsonRpcResponse};
use blender_mcp::schemas;
use serde_json::Value;
use std::io::{BufRead, BufReader, BufWriter, Stdout, Write};
use std::sync::{mpsc, Arc, Mutex};

fn write_rpc_line(out: &Arc<Mutex<BufWriter<Stdout>>>, resp: &JsonRpcResponse) {
    if let Ok(mut guard) = out.lock() {
        if let Ok(line) = serde_json::to_string(resp) {
            let _ = guard.write_all(line.as_bytes());
            let _ = guard.write_all(b"\n");
            let _ = guard.flush();
        }
    }
}

fn main() {
    let cfg = Config::from_env();
    let tools = Arc::new(schemas::tool_definitions());
    let stdout = Arc::new(Mutex::new(BufWriter::new(std::io::stdout())));
    let tracker: SharedTracker = Arc::new(Mutex::new(RequestTracker::new()));

    let (tx, rx) = mpsc::channel::<(Value, String, Value)>();

    let worker_out = Arc::clone(&stdout);
    let worker_tracker = Arc::clone(&tracker);
    let worker_handle = std::thread::spawn(move || {
        dispatch::worker_loop(rx, worker_tracker, cfg, move |resp| {
            write_rpc_line(&worker_out, &resp);
        });
    });

    let stdin = std::io::stdin();
    let reader = BufReader::new(stdin.lock());
    for line_res in reader.lines() {
        let Ok(line) = line_res else {
            break;
        };
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        match mcp::classify_and_handle_control(trimmed, &tools) {
            ControlAction::Respond(resp) => {
                write_rpc_line(&stdout, &resp);
            }
            ControlAction::Cancelled(req_id) => {
                // Ownership routing only; a cancel never reaches the bridge from here (K5).
                let _ = dispatch::handle_cancel(&tracker, &req_id);
            }
            ControlAction::CallTool {
                id,
                name,
                arguments,
            } => {
                if let Ok(mut t) = tracker.lock() {
                    t.enqueue(&dispatch::request_key(&id));
                }
                if tx.send((id, name, arguments)).is_err() {
                    break;
                }
            }
            ControlAction::Ignore => {}
        }
    }

    drop(tx);
    let _ = worker_handle.join();
}
