use crate::config::{ErrorCode, McpError};
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, SocketAddr, TcpStream, ToSocketAddrs};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::Duration;

pub const MAX_TCP_LINE_BYTES: usize = 16 * 1024 * 1024;
static NEXT_CMD_ID: AtomicU64 = AtomicU64::new(1);

fn next_id(prefix: &str) -> String {
    let n = NEXT_CMD_ID.fetch_add(1, Ordering::Relaxed);
    format!("{}-{}", prefix, n)
}

fn is_probe_command(cmd: &str, params: &Value) -> bool {
    if matches!(
        cmd,
        "hello" | "ping" | "status" | "shutdown" | "job_status" | "job_cancel" | "job_force_release"
    ) {
        return true;
    }
    cmd == "render_capture"
        && matches!(
            params.get("mode").and_then(|v| v.as_str()),
            Some("job_status" | "job_cancel" | "job_force_release")
        )
}

fn resolve_addrs(host: &str, port: u16) -> Result<Vec<SocketAddr>, McpError> {
    let mut addrs: Vec<SocketAddr> = (host, port)
        .to_socket_addrs()
        .map_err(|e| McpError::new(ErrorCode::IoError, format!("Address resolve error: {}", e)))?
        .collect();
    if addrs.is_empty() {
        return Err(McpError::new(
            ErrorCode::IoError,
            "No resolved socket address",
        ));
    }
    // Prefer IPv4 loopback first because Blender's HardenedTCPServer binds AF_INET (127.0.0.1),
    // while Windows resolves "localhost" to [::1] before 127.0.0.1.
    addrs.sort_by_key(|a| a.is_ipv6());
    Ok(addrs)
}

fn read_line_capped(stream: &TcpStream) -> Result<String, McpError> {
    let mut limited = stream
        .try_clone()
        .map_err(|e| McpError::new(ErrorCode::IoError, format!("Failed cloning stream: {}", e)))?
        .take((MAX_TCP_LINE_BYTES + 2) as u64);
    let mut reader = BufReader::new(&mut limited);
    let mut line = String::new();
    let bytes = reader.read_line(&mut line).map_err(|e| {
        if matches!(
            e.kind(),
            std::io::ErrorKind::TimedOut | std::io::ErrorKind::WouldBlock
        ) {
            McpError::new(ErrorCode::Timeout, format!("TCP read timeout: {}", e))
        } else {
            McpError::new(ErrorCode::IoError, format!("TCP read failed: {}", e))
        }
    })?;
    if bytes == 0 {
        return Err(McpError::new(
            ErrorCode::IoError,
            "Bridge closed TCP connection unexpectedly",
        ));
    }
    let payload = line
        .strip_suffix('\n')
        .map(|s| s.strip_suffix('\r').unwrap_or(s))
        .unwrap_or(&line);
    let payload_len = payload.len();
    if payload_len > MAX_TCP_LINE_BYTES {
        return Err(McpError::new(
            ErrorCode::IoError,
            format!("Bridge response exceeded {} bytes", MAX_TCP_LINE_BYTES),
        ));
    }
    Ok(line)
}

fn parse_bridge_response(line: &str) -> Result<Value, McpError> {
    let val: Value = serde_json::from_str(line.trim()).map_err(|e| {
        McpError::new(
            ErrorCode::IoError,
            format!("Invalid JSON response from bridge: {}", e),
        )
    })?;
    if val.get("ok").and_then(|v| v.as_bool()).unwrap_or(false) {
        return Ok(val.get("result").cloned().unwrap_or(Value::Null));
    }
    let err_obj = val.get("error");
    let code = err_obj
        .and_then(|e| e.get("code"))
        .and_then(|c| c.as_str())
        .map(ErrorCode::from_code)
        .unwrap_or(ErrorCode::ExecutionError);
    let msg = err_obj
        .and_then(|e| e.get("message"))
        .and_then(|m| m.as_str())
        .unwrap_or("Bridge command failed")
        .to_string();
    let details = err_obj.and_then(|e| e.get("details")).cloned();
    Err(McpError {
        code,
        message: msg,
        details,
    })
}

fn single_exchange(
    host: &str,
    port: u16,
    token: &str,
    command: &str,
    params: Value,
    timeout_ms: u64,
) -> Result<Value, McpError> {
    let addrs = resolve_addrs(host, port)?;
    let timeout = Duration::from_millis(timeout_ms.max(50));
    let mut last_err = None;
    let mut connected = None;
    for addr in addrs {
        match TcpStream::connect_timeout(&addr, Duration::from_millis(2000)) {
            Ok(s) => {
                connected = Some(s);
                break;
            }
            Err(e) => last_err = Some(e),
        }
    }
    let mut stream = connected.ok_or_else(|| {
        McpError::new(
            ErrorCode::IoError,
            format!(
                "Failed connecting to Blender bridge {}:{}: {}",
                host,
                port,
                last_err
                    .map(|e| e.to_string())
                    .unwrap_or_else(|| "no reachable address".to_string())
            ),
        )
    })?;
    let _ = stream.set_read_timeout(Some(timeout));
    let _ = stream.set_write_timeout(Some(Duration::from_millis(2000)));

    let hello_req = json!({
        "id": next_id("hello"),
        "command": "hello",
        "params": { "token": token }
    });
    writeln!(stream, "{}", hello_req)
        .map_err(|e| McpError::new(ErrorCode::IoError, format!("Failed sending hello: {}", e)))?;
    let _ = stream.flush();

    let hello_line = match read_line_capped(&stream) {
        Ok(l) => l,
        Err(mut e) => {
            if e.code == ErrorCode::IoError && e.message.contains("closed TCP connection") {
                e.code = ErrorCode::Unauthorized;
                e.message = "Bridge rejected hello handshake (connection closed)".to_string();
            }
            let _ = stream.shutdown(Shutdown::Both);
            return Err(e);
        }
    };
    let hello_res = match parse_bridge_response(&hello_line) {
        Ok(r) => r,
        Err(e) => {
            let _ = stream.shutdown(Shutdown::Both);
            return Err(e);
        }
    };

    if command == "hello" {
        let _ = stream.shutdown(Shutdown::Both);
        return Ok(hello_res);
    }

    let req = json!({
        "id": next_id("cmd"),
        "command": command,
        "params": params
    });
    if let Err(e) = writeln!(stream, "{}", req) {
        let _ = stream.shutdown(Shutdown::Both);
        return Err(McpError::new(
            ErrorCode::IoError,
            format!("Failed sending command '{}': {}", command, e),
        ));
    }
    let _ = stream.flush();

    let resp_line = read_line_capped(&stream);
    let _ = stream.shutdown(Shutdown::Both);
    drop(stream);

    parse_bridge_response(&resp_line?)
}

#[derive(Debug, Default)]
pub struct BridgeClient {
    desynced: bool,
}

impl BridgeClient {
    pub fn new() -> Self {
        Self { desynced: false }
    }

    pub fn is_desynced(&self) -> bool {
        self.desynced
    }

    pub fn probe_hello(
        host: &str,
        port: u16,
        token: &str,
        timeout_ms: u64,
    ) -> Result<Value, McpError> {
        single_exchange(host, port, token, "hello", json!({}), timeout_ms)
    }

    pub fn try_clear_desync(
        &mut self,
        host: &str,
        port: u16,
        token: &str,
    ) -> Result<Value, McpError> {
        let status = single_exchange(host, port, token, "status", json!({}), 2000)?;
        let active_sync = status.get("active_sync_cmd");
        let is_clear = match active_sync {
            None | Some(Value::Null) => true,
            Some(_) => false,
        };
        if is_clear {
            self.desynced = false;
            Ok(status)
        } else {
            Err(McpError::with_details(
                ErrorCode::BusyDesync,
                "Bridge still executing prior timed-out sync command",
                status,
            ))
        }
    }

    pub fn send_command(
        &mut self,
        host: &str,
        port: u16,
        token: &str,
        command: &str,
        params: Value,
        timeout_ms: u64,
    ) -> Result<Value, McpError> {
        let probe = is_probe_command(command, &params);
        if self.desynced && !probe {
            self.try_clear_desync(host, port, token)?;
        }

        match single_exchange(host, port, token, command, params, timeout_ms) {
            Ok(res) => Ok(res),
            Err(err) => {
                if !probe && err.code == ErrorCode::Timeout {
                    self.desynced = true;
                }
                Err(err)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Config;
    use crate::session::SessionManager;
    use serde_json::json;
    use std::io::{BufRead, BufReader, Write};
    use std::net::TcpListener;

    #[test]
    fn test_reuses_existing_instance_json_token() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let temp_dir = std::env::temp_dir().join(format!("mcp_inst_reuse_{}", port));
        let _ = std::fs::create_dir_all(&temp_dir);
        let inst_path = temp_dir.join("instance.json");
        let token = "live-gui-secret-token-64";
        let orig_json = format!(
            r#"{{"port":{},"token":"{}","pid":9999,"started":1700000001}}"#,
            port, token
        );
        std::fs::write(&inst_path, &orig_json).unwrap();

        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(line.trim()).unwrap();
            assert_eq!(req["command"], "hello");
            assert_eq!(req["params"]["token"], token);
            let resp = json!({
                "id": req["id"],
                "ok": true,
                "result": {
                    "protocol_version": 1,
                    "blender_version": "5.2.2",
                    "pid": 9999,
                    "mode": "gui",
                    "active_sync_cmd": null,
                    "last_completed_id": null,
                    "active_job": null
                }
            });
            writeln!(writer, "{}", resp).unwrap();
        });

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = port;
        cfg.instance_file = inst_path.clone();
        cfg.auto_launch = crate::config::AutoLaunchMode::None;

        let mut mgr = SessionManager::new(cfg);
        mgr.ensure_connected().unwrap();
        assert_eq!(std::fs::read_to_string(&inst_path).unwrap(), orig_json);
        handle.join().unwrap();
    }

    #[test]
    fn test_hello_auth_failure_returns_unauthorized() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(line.trim()).unwrap();
            let resp = json!({
                "id": req["id"],
                "ok": false,
                "error": { "code": "UNAUTHORIZED", "message": "bad token" }
            });
            writeln!(writer, "{}", resp).unwrap();
        });

        let err = BridgeClient::probe_hello("127.0.0.1", port, "wrong", 2000).unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        handle.join().unwrap();
    }

    #[test]
    fn test_busy_desync_only_clears_when_active_sync_cmd_null() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            {
                let (stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut writer = stream;
                let mut line = String::new();
                reader.read_line(&mut line).unwrap();
                let req: Value = serde_json::from_str(line.trim()).unwrap();
                writeln!(
                    writer,
                    "{}",
                    json!({"id": req["id"], "ok": true, "result": {}})
                )
                .unwrap();
                let mut line2 = String::new();
                reader.read_line(&mut line2).unwrap();
                std::thread::sleep(std::time::Duration::from_millis(300));
            }
            {
                let (stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut writer = stream;
                for _ in 0..2 {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    let req: Value = serde_json::from_str(line.trim()).unwrap();
                    let result = if req["command"] == "hello" {
                        json!({})
                    } else {
                        json!({"active_sync_cmd": {"id": "1", "command": "scene_manage", "started_ms": 10}, "active_job": null})
                    };
                    writeln!(
                        writer,
                        "{}",
                        json!({"id": req["id"], "ok": true, "result": result})
                    )
                    .unwrap();
                }
            }
            {
                let (stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut writer = stream;
                for _ in 0..2 {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    let req: Value = serde_json::from_str(line.trim()).unwrap();
                    let result = if req["command"] == "hello" {
                        json!({})
                    } else {
                        json!({"active_sync_cmd": null, "active_job": null})
                    };
                    writeln!(
                        writer,
                        "{}",
                        json!({"id": req["id"], "ok": true, "result": result})
                    )
                    .unwrap();
                }
            }
            {
                let (stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut writer = stream;
                for _ in 0..2 {
                    let mut line = String::new();
                    reader.read_line(&mut line).unwrap();
                    let req: Value = serde_json::from_str(line.trim()).unwrap();
                    writeln!(
                        writer,
                        "{}",
                        json!({"id": req["id"], "ok": true, "result": {"cleared": true}})
                    )
                    .unwrap();
                }
            }
        });

        let mut client = BridgeClient::new();
        let err1 = client
            .send_command("127.0.0.1", port, "tok", "scene_manage", json!({}), 80)
            .unwrap_err();
        assert_eq!(err1.code, ErrorCode::Timeout);
        assert!(client.is_desynced());

        let err2 = client
            .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 500)
            .unwrap_err();
        assert_eq!(err2.code, ErrorCode::BusyDesync);
        assert!(client.is_desynced());

        let ok = client
            .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 500)
            .unwrap();
        assert_eq!(ok["cleared"], true);
        assert!(!client.is_desynced());
        handle.join().unwrap();
    }

    fn run_response_line(payload_len: usize, line_ending: &str) -> Result<Value, McpError> {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let ending = line_ending.to_string();
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let hello_req: Value = serde_json::from_str(line.trim()).unwrap();
            writeln!(
                writer,
                "{}",
                json!({"id": hello_req["id"], "ok": true, "result": {"protocol_version": 1, "pid": 1, "mode": "gui", "active_sync_cmd": null}})
            )
            .unwrap();
            writer.flush().unwrap();
            let mut req_line = String::new();
            reader.read_line(&mut req_line).unwrap();
            let req: Value = serde_json::from_str(req_line.trim()).unwrap();
            let prefix = format!("{{\"id\":{},\"ok\":true,\"result\":{{\"pad\":\"", req["id"]);
            let suffix = "\"}}";
            let pad_len = payload_len - prefix.len() - suffix.len();
            let mut resp = String::with_capacity(payload_len + ending.len());
            resp.push_str(&prefix);
            resp.extend(std::iter::repeat_n('a', pad_len));
            resp.push_str(suffix);
            assert_eq!(resp.len(), payload_len);
            resp.push_str(&ending);
            let _ = writer.write_all(resp.as_bytes());
            let _ = writer.flush();
            if ending.is_empty() {
                let _ = writer.shutdown(Shutdown::Write);
            }
            std::thread::sleep(Duration::from_millis(50));
        });
        let mut client = BridgeClient::new();
        let res = client.send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 10_000);
        let _ = handle.join();
        res
    }

    #[test]
    fn test_max_tcp_line_boundary_matches_python_limit() {
        let max = MAX_TCP_LINE_BYTES;
        let ok = run_response_line(max, "\n")
            .unwrap_or_else(|e| panic!("MAX payload with LF must be accepted: {:?}", e));
        assert!(ok.get("pad").is_some());
        let ok_crlf = run_response_line(max, "\r\n")
            .unwrap_or_else(|e| panic!("MAX payload with CRLF must be accepted: {:?}", e));
        assert!(ok_crlf.get("pad").is_some());
        let err = run_response_line(max + 1, "\n").unwrap_err();
        assert_eq!(err.code, ErrorCode::IoError, "{}", err.message);
        let err_eof = run_response_line(max + 1, "").unwrap_err();
        assert_eq!(err_eof.code, ErrorCode::IoError, "{}", err_eof.message);
        let err_cr = run_response_line(max, "\r\r\n").unwrap_err();
        assert_eq!(err_cr.code, ErrorCode::IoError, "{}", err_cr.message);
    }

    #[test]
    fn test_review_fix_trailing_cr_runs_are_rejected() {
        let max = MAX_TCP_LINE_BYTES;
        let err_cr = run_response_line(max, "\r\r\n").unwrap_err();
        assert_eq!(
            err_cr.code,
            ErrorCode::IoError,
            "MAX payload + \\r\\r\\n: {}",
            err_cr.message
        );
        let err_run = run_response_line(128, &format!("{}\n", "\r".repeat(max))).unwrap_err();
        assert_eq!(
            err_run.code,
            ErrorCode::IoError,
            "small JSON + 16MB CR run: {}",
            err_run.message
        );
    }
}
