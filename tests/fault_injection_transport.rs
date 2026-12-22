//! Fault injection for the Rust TCP transport to the Blender bridge.
//!
//! Covers fragmented reads, mid-stream EOF/RST recovery, slow handshake/response timeouts with
//! desync state, corrupt/truncated/missing instance.json, and the exact 16 MB line boundary.
//!
//! Run: cargo test --test fault_injection_transport

use blender_mcp::bridge::{BridgeClient, MAX_TCP_LINE_BYTES};
use blender_mcp::config::{AutoLaunchMode, Config, ErrorCode, InstanceInfo};
use blender_mcp::session::SessionManager;
use serde_json::{json, Value};
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{Shutdown, TcpListener, TcpStream};
use std::time::Duration;

fn read_request(reader: &mut BufReader<TcpStream>) -> Value {
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    serde_json::from_str(line.trim()).unwrap()
}

fn hello_response(id: &Value) -> Value {
    json!({
        "id": id,
        "ok": true,
        "result": {
            "protocol_version": 1,
            "blender_version": "5.2.2",
            "pid": 4242,
            "mode": "headless",
            "active_sync_cmd": null,
            "last_completed_id": null,
            "active_job": null
        }
    })
}

fn abortive_close(stream: TcpStream) {
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawSocket;
        #[repr(C)]
        struct Linger {
            l_onoff: u16,
            l_linger: u16,
        }
        extern "system" {
            fn setsockopt(
                socket: usize,
                level: i32,
                optname: i32,
                optval: *const i8,
                optlen: i32,
            ) -> i32;
        }
        let linger = Linger {
            l_onoff: 1,
            l_linger: 0,
        };
        let rc = unsafe {
            setsockopt(
                stream.as_raw_socket() as usize,
                0xffff,
                0x0080,
                &linger as *const _ as *const i8,
                std::mem::size_of::<Linger>() as i32,
            )
        };
        assert_eq!(
            rc,
            0,
            "setsockopt(SO_LINGER) failed: {}",
            std::io::Error::last_os_error()
        );
    }
    #[cfg(unix)]
    {
        use std::ffi::c_void;
        use std::os::unix::io::AsRawFd;
        #[repr(C)]
        struct Linger {
            l_onoff: i32,
            l_linger: i32,
        }
        #[cfg(target_os = "linux")]
        const SOL_SOCKET: i32 = 1;
        #[cfg(target_os = "linux")]
        const SO_LINGER: i32 = 13;
        #[cfg(not(target_os = "linux"))]
        const SOL_SOCKET: i32 = 0xffff;
        #[cfg(not(target_os = "linux"))]
        const SO_LINGER: i32 = 0x0080;
        extern "C" {
            fn setsockopt(
                socket: i32,
                level: i32,
                optname: i32,
                optval: *const c_void,
                optlen: u32,
            ) -> i32;
        }
        let linger = Linger {
            l_onoff: 1,
            l_linger: 0,
        };
        let rc = unsafe {
            setsockopt(
                stream.as_raw_fd(),
                SOL_SOCKET,
                SO_LINGER,
                &linger as *const _ as *const c_void,
                std::mem::size_of::<Linger>() as u32,
            )
        };
        assert_eq!(
            rc,
            0,
            "setsockopt(SO_LINGER) failed: {}",
            std::io::Error::last_os_error()
        );
    }
    drop(stream);
}

fn write_fragmented(stream: &mut TcpStream, data: &[u8], chunk_sizes: &[usize]) {
    let _ = stream.set_nodelay(true);
    let mut idx = 0usize;
    let mut ci = 0usize;
    while idx < data.len() {
        let size = chunk_sizes[ci % chunk_sizes.len()].max(1);
        let end = (idx + size).min(data.len());
        stream.write_all(&data[idx..end]).unwrap();
        stream.flush().unwrap();
        idx = end;
        ci += 1;
        std::thread::sleep(Duration::from_millis(1));
    }
}

#[test]
fn test_abortive_close_sends_rst_not_fin() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        let _ = stream.set_nodelay(true);
        abortive_close(stream);
    });
    let mut client = TcpStream::connect(("127.0.0.1", port)).unwrap();
    client
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let mut buf = [0u8; 16];
    match client.read(&mut buf) {
        Err(e) if e.kind() == std::io::ErrorKind::ConnectionReset => {}
        other => panic!("abortive_close must send RST, got {other:?}"),
    }
    handle.join().unwrap();
}

#[test]
fn test_fragmented_one_byte_and_random_chunk_responses() {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut writer = stream;
        let hello_req = read_request(&mut reader);
        let hello_line = format!("{}\n", hello_response(&hello_req["id"]));
        write_fragmented(&mut writer, hello_line.as_bytes(), &[1]);
        let cmd_req = read_request(&mut reader);
        let resp = json!({
            "id": cmd_req["id"],
            "ok": true,
            "result": {"objects": [], "pad": "fragmented-ok"}
        });
        let cmd_line = format!("{}\n", resp);
        write_fragmented(&mut writer, cmd_line.as_bytes(), &[1, 2, 1, 5, 3, 7, 2, 11]);
    });

    let mut client = BridgeClient::new();
    let res = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 5_000)
        .unwrap();
    assert_eq!(res["pad"], "fragmented-ok");
    assert!(!client.is_desynced());
    handle.join().unwrap();
}

#[test]
fn test_mid_stream_eof_and_rst_return_io_error_and_recover() {
    // Connection 1: hello OK, command response truncated then EOF.
    // Connection 2: hello OK, command response truncated then RST.
    // Connection 3: clean response proving the client recovers on a fresh exchange.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = std::thread::spawn(move || {
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let _cmd = read_request(&mut reader);
            writer.write_all(b"{\"id\":\"cmd\",\"ok\":true,\"result\":{\"trun").unwrap();
            writer.flush().unwrap();
            let _ = writer.shutdown(Shutdown::Write);
        }
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let _cmd = read_request(&mut reader);
            writer.write_all(b"{\"id\":\"cmd\",\"ok\":true,\"result\":{\"par").unwrap();
            writer.flush().unwrap();
            abortive_close(writer);
        }
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let cmd_req = read_request(&mut reader);
            writeln!(
                writer,
                "{}",
                json!({"id": cmd_req["id"], "ok": true, "result": {"recovered": true}})
            )
            .unwrap();
            writer.flush().unwrap();
        }
    });

    let mut client = BridgeClient::new();
    let eof_err = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 2_000)
        .unwrap_err();
    assert_eq!(eof_err.code, ErrorCode::IoError, "{}", eof_err.message);
    assert!(!client.is_desynced());

    let rst_err = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 2_000)
        .unwrap_err();
    assert_eq!(rst_err.code, ErrorCode::IoError, "{}", rst_err.message);
    assert!(!client.is_desynced());

    let ok = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 2_000)
        .unwrap();
    assert_eq!(ok["recovered"], true);
    handle.join().unwrap();
}

#[test]
fn test_slow_handshake_and_response_timeout_with_desync_clearing() {
    // Slow handshake: hello response arrives after the probe timeout.
    let slow_listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let slow_port = slow_listener.local_addr().unwrap().port();
    let slow_handle = std::thread::spawn(move || {
        let (stream, _) = slow_listener.accept().unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut writer = stream;
        let hello_req = read_request(&mut reader);
        std::thread::sleep(Duration::from_millis(250));
        let _ = writeln!(writer, "{}", hello_response(&hello_req["id"]));
        let _ = writer.flush();
    });
    let hello_err = BridgeClient::probe_hello("127.0.0.1", slow_port, "tok", 80).unwrap_err();
    assert_eq!(hello_err.code, ErrorCode::Timeout, "{}", hello_err.message);
    slow_handle.join().unwrap();

    // Slow command response: sets desynced, next non-probe call clears it through status.
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let handle = std::thread::spawn(move || {
        // Connection 1: hello fast, command response slower than timeout.
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let _cmd = read_request(&mut reader);
            std::thread::sleep(Duration::from_millis(250));
            let _ = writer.write_all(b"{\"id\":\"late\",\"ok\":true,\"result\":{}}\n");
            let _ = writer.flush();
        }
        // Connection 2: clear-desync status probe with active_sync_cmd null.
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let status_req = read_request(&mut reader);
            writeln!(
                writer,
                "{}",
                json!({"id": status_req["id"], "ok": true, "result": {"active_sync_cmd": null}})
            )
            .unwrap();
            writer.flush().unwrap();
        }
        // Connection 3: the recovered command exchange.
        {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let hello_req = read_request(&mut reader);
            writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
            writer.flush().unwrap();
            let cmd_req = read_request(&mut reader);
            writeln!(
                writer,
                "{}",
                json!({"id": cmd_req["id"], "ok": true, "result": {"after_timeout": true}})
            )
            .unwrap();
            writer.flush().unwrap();
        }
    });

    let mut client = BridgeClient::new();
    let err = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 80)
        .unwrap_err();
    assert_eq!(err.code, ErrorCode::Timeout, "{}", err.message);
    assert!(client.is_desynced());

    let ok = client
        .send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 2_000)
        .unwrap();
    assert_eq!(ok["after_timeout"], true);
    assert!(!client.is_desynced());
    handle.join().unwrap();
}

#[test]
fn test_corrupt_truncated_missing_instance_json_handling() {
    let dir = std::env::temp_dir().join(format!(
        "mcp_fault_inst_{}_{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos()
    ));
    std::fs::create_dir_all(&dir).unwrap();
    let missing = dir.join("missing.json");
    let err = InstanceInfo::read_from_path(&missing).unwrap_err();
    assert_eq!(err.code, ErrorCode::NotFound);

    let corrupt = dir.join("corrupt.json");
    std::fs::write(&corrupt, "{not-valid-json").unwrap();
    let err = InstanceInfo::read_from_path(&corrupt).unwrap_err();
    assert_eq!(err.code, ErrorCode::IoError);

    let truncated = dir.join("truncated.json");
    std::fs::write(&truncated, r#"{"port":19876,"token":"abc"#).unwrap();
    let err = InstanceInfo::read_from_path(&truncated).unwrap_err();
    assert_eq!(err.code, ErrorCode::IoError);

    let mut cfg = Config::from_lookup(|_| None);
    cfg.instance_file = corrupt.clone();
    cfg.auto_launch = AutoLaunchMode::None;
    cfg.token_override = None;
    cfg.port = 19876;
    let mut mgr = SessionManager::new(cfg.clone());
    let err = mgr.ensure_connected().unwrap_err();
    assert_eq!(err.code, ErrorCode::IoError);

    cfg.instance_file = missing.clone();
    let mut mgr = SessionManager::new(cfg);
    let err = mgr.ensure_connected().unwrap_err();
    assert_eq!(err.code, ErrorCode::NotFound);

    let _ = std::fs::remove_dir_all(&dir);
}

fn run_response_line(payload_len: usize, line_ending: &str) -> Result<Value, blender_mcp::config::McpError> {
    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    let port = listener.local_addr().unwrap().port();
    let ending = line_ending.to_string();
    let handle = std::thread::spawn(move || {
        let (stream, _) = listener.accept().unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        let mut writer = stream;
        let hello_req = read_request(&mut reader);
        writeln!(writer, "{}", hello_response(&hello_req["id"])).unwrap();
        writer.flush().unwrap();
        let cmd_req = read_request(&mut reader);
        let prefix = format!("{{\"id\":{},\"ok\":true,\"result\":{{\"pad\":\"", cmd_req["id"]);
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
    let res = client.send_command("127.0.0.1", port, "tok", "scene_read", json!({}), 15_000);
    let _ = handle.join();
    res
}

#[test]
fn test_exact_16mb_line_boundary_lf_crlf_and_no_newline_eof() {
    let max = MAX_TCP_LINE_BYTES;
    for (ending, label) in [("\n", "LF"), ("\r\n", "CRLF"), ("", "EOF-no-newline")] {
        let ok = run_response_line(max, ending)
            .unwrap_or_else(|e| panic!("MAX payload with {} must be accepted: {:?}", label, e));
        assert!(ok.get("pad").is_some(), "{}", label);
    }
    for (ending, label) in [("\n", "LF"), ("\r\n", "CRLF"), ("", "EOF-no-newline")] {
        let err = run_response_line(max + 1, ending)
            .unwrap_err();
        assert_eq!(
            err.code,
            ErrorCode::IoError,
            "MAX+1 payload with {} must be rejected: {}",
            label,
            err.message
        );
    }
}
