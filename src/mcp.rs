use crate::config::McpError;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcErrorObj {
    pub code: i64,
    pub message: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub data: Option<Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct JsonRpcResponse {
    pub jsonrpc: String,
    pub id: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub result: Option<Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<JsonRpcErrorObj>,
}

impl JsonRpcResponse {
    pub fn success(id: Value, result: Value) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id,
            result: Some(result),
            error: None,
        }
    }

    pub fn rpc_error(
        id: Value,
        code: i64,
        message: impl Into<String>,
        data: Option<Value>,
    ) -> Self {
        Self {
            jsonrpc: "2.0".to_string(),
            id,
            result: None,
            error: Some(JsonRpcErrorObj {
                code,
                message: message.into(),
                data,
            }),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(tag = "type")]
pub enum ToolContent {
    #[serde(rename = "text")]
    Text { text: String },
    #[serde(rename = "image")]
    Image {
        data: String,
        #[serde(rename = "mimeType")]
        mime_type: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct ToolCallResult {
    pub content: Vec<ToolContent>,
    #[serde(rename = "isError")]
    pub is_error: bool,
}

impl ToolCallResult {
    pub fn ok_json(val: &Value) -> Self {
        let text = serde_json::to_string_pretty(val).unwrap_or_else(|_| "{}".to_string());
        Self {
            content: vec![ToolContent::Text { text }],
            is_error: false,
        }
    }

    pub fn ok_json_with_image(val: &Value, png_base64: String) -> Self {
        let text = serde_json::to_string_pretty(val).unwrap_or_else(|_| "{}".to_string());
        Self {
            content: vec![
                ToolContent::Text { text },
                ToolContent::Image {
                    data: png_base64,
                    mime_type: "image/png".to_string(),
                },
            ],
            is_error: false,
        }
    }

    pub fn err(err: McpError) -> Self {
        let payload = format_error_payload(&err);
        let text = serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{}".to_string());
        Self {
            content: vec![ToolContent::Text { text }],
            is_error: true,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub enum ControlAction {
    Respond(JsonRpcResponse),
    Cancelled(Value),
    CallTool {
        id: Value,
        name: String,
        arguments: Value,
    },
    Ignore,
}

pub fn format_error_payload(err: &McpError) -> Value {
    json!({
        "ok": false,
        "error": {
            "code": err.code.as_str(),
            "message": err.message,
            "details": err.details
        }
    })
}

fn valid_request_id(v: &Value) -> bool {
    v.is_string() || v.is_i64() || v.is_u64()
}

fn error_id_for(obj: &serde_json::Map<String, Value>) -> Value {
    match obj.get("id") {
        Some(v) if valid_request_id(v) => v.clone(),
        _ => Value::Null,
    }
}

pub fn classify_and_handle_control(raw_line: &str, tools: &[Value]) -> ControlAction {
    let parsed: Value = match serde_json::from_str(raw_line) {
        Ok(v) => v,
        Err(e) => {
            return ControlAction::Respond(JsonRpcResponse::rpc_error(
                Value::Null,
                -32700,
                format!("Parse error: {}", e),
                None,
            ));
        }
    };
    let Value::Object(obj) = parsed else {
        return ControlAction::Respond(JsonRpcResponse::rpc_error(
            Value::Null,
            -32600,
            "Invalid Request: expected a JSON object",
            None,
        ));
    };
    let Some(method) = obj.get("method").and_then(Value::as_str) else {
        return ControlAction::Respond(JsonRpcResponse::rpc_error(
            error_id_for(&obj),
            -32600,
            "Invalid Request: missing or non-string 'method'",
            None,
        ));
    };
    if let Some(jr) = obj.get("jsonrpc") {
        if jr.as_str() != Some("2.0") {
            return ControlAction::Respond(JsonRpcResponse::rpc_error(
                error_id_for(&obj),
                -32600,
                "Invalid Request: 'jsonrpc' must be \"2.0\"",
                None,
            ));
        }
    }
    let id = match obj.get("id") {
        None => None,
        Some(v) if valid_request_id(v) => Some(v.clone()),
        Some(_) => {
            return ControlAction::Respond(JsonRpcResponse::rpc_error(
                Value::Null,
                -32600,
                "Invalid Request: 'id' must be a string or integer",
                None,
            ));
        }
    };
    let params = obj.get("params").cloned();

    let Some(id) = id else {
        if method == "notifications/cancelled" {
            let cancel_id = params
                .as_ref()
                .and_then(|p| p.get("requestId"))
                .cloned()
                .unwrap_or(Value::Null);
            return ControlAction::Cancelled(cancel_id);
        }
        return ControlAction::Ignore;
    };

    match method {
        "initialize" => ControlAction::Respond(JsonRpcResponse::success(
            id,
            json!({
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {}
                },
                "serverInfo": {
                    "name": "blender-mcp",
                    "version": "0.1.0"
                }
            }),
        )),
        "ping" => ControlAction::Respond(JsonRpcResponse::success(id, json!({}))),
        "tools/list" => {
            ControlAction::Respond(JsonRpcResponse::success(id, json!({ "tools": tools })))
        }
        "tools/call" => {
            let params = params.unwrap_or_else(|| json!({}));
            let Some(name) = params
                .get("name")
                .and_then(|v| v.as_str())
                .map(|s| s.to_string())
            else {
                return ControlAction::Respond(JsonRpcResponse::rpc_error(
                    id,
                    -32602,
                    "Missing tool 'name' in params",
                    None,
                ));
            };
            let arguments = params
                .get("arguments")
                .cloned()
                .unwrap_or_else(|| json!({}));
            ControlAction::CallTool {
                id,
                name,
                arguments,
            }
        }
        _ => ControlAction::Respond(JsonRpcResponse::rpc_error(
            id,
            -32601,
            format!("Method not found: {}", method),
            None,
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::ErrorCode;

    #[test]
    fn test_initialize_ping_and_notification_suppression() {
        let dummy_tools = vec![json!({"name": "blender_session"})];

        match classify_and_handle_control(
            r#"{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}"#,
            &dummy_tools,
        ) {
            ControlAction::Respond(resp) => {
                assert_eq!(resp.id, json!(1));
                let res = resp.result.unwrap();
                assert_eq!(res["serverInfo"]["name"], "blender-mcp");
            }
            other => panic!("expected Respond, got {:?}", other),
        }

        match classify_and_handle_control(
            r#"{"jsonrpc":"2.0","id":"p1","method":"ping"}"#,
            &dummy_tools,
        ) {
            ControlAction::Respond(resp) => {
                assert_eq!(resp.id, json!("p1"));
                assert_eq!(resp.result.unwrap(), json!({}));
            }
            other => panic!("expected Respond for ping, got {:?}", other),
        }

        let notif = classify_and_handle_control(
            r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
            &dummy_tools,
        );
        assert_eq!(notif, ControlAction::Ignore);

        let err_res = ToolCallResult::err(McpError::new(ErrorCode::InvalidParams, "bad input"));
        assert!(err_res.is_error);
        match &err_res.content[0] {
            ToolContent::Text { text } => {
                let parsed: Value = serde_json::from_str(text).unwrap();
                assert_eq!(parsed["error"]["code"], "INVALID_PARAMS");
            }
            _ => panic!("expected text content"),
        }
    }
    #[test]
    fn test_wave4_jsonrpc_parse_invalid_request_and_strict_ids() {
        let tools = vec![json!({"name": "blender_session"})];
        match classify_and_handle_control("{not json", &tools) {
            ControlAction::Respond(resp) => {
                assert_eq!(resp.id, Value::Null);
                assert_eq!(resp.error.unwrap().code, -32700);
            }
            other => panic!("expected parse error, got {:?}", other),
        }

        let invalid_cases = [
            (json!([{"jsonrpc": "2.0", "id": 1, "method": "ping"}]).to_string(), Value::Null),
            (json!({"jsonrpc": "2.0", "id": 2}).to_string(), json!(2)),
            (json!({"jsonrpc": "1.0", "id": 3, "method": "ping"}).to_string(), json!(3)),
            (json!({"jsonrpc": "2.0", "id": null, "method": "ping"}).to_string(), Value::Null),
            (json!({"jsonrpc": "2.0", "id": {"a": 1}, "method": "ping"}).to_string(), Value::Null),
            (json!({"jsonrpc": "2.0", "id": [1], "method": "ping"}).to_string(), Value::Null),
            (json!({"jsonrpc": "2.0", "id": true, "method": "ping"}).to_string(), Value::Null),
            (json!({"jsonrpc": "2.0", "id": 1.5, "method": "ping"}).to_string(), Value::Null),
        ];
        for (line, expected_id) in invalid_cases {
            match classify_and_handle_control(&line, &tools) {
                ControlAction::Respond(resp) => {
                    assert_eq!(resp.id, expected_id, "line={}", line);
                    assert_eq!(resp.error.unwrap().code, -32600, "line={}", line);
                }
                other => panic!("line={} got {:?}", line, other),
            }
        }

        for (line, expected_id) in [
            (json!({"id": 3, "method": "ping"}).to_string(), json!(3)),
            (json!({"jsonrpc": "2.0", "id": -5, "method": "ping"}).to_string(), json!(-5)),
            (json!({"jsonrpc": "2.0", "id": "abc", "method": "ping"}).to_string(), json!("abc")),
            (json!({"jsonrpc": "2.0", "id": 18446744073709551615u64, "method": "ping"}).to_string(), json!(18446744073709551615u64)),
        ] {
            match classify_and_handle_control(&line, &tools) {
                ControlAction::Respond(resp) => {
                    assert_eq!(resp.id, expected_id, "line={}", line);
                    assert!(resp.error.is_none(), "line={}", line);
                    assert_eq!(resp.result.unwrap(), json!({}));
                }
                other => panic!("line={} got {:?}", line, other),
            }
        }

        assert_eq!(
            classify_and_handle_control(
                r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#,
                &tools
            ),
            ControlAction::Ignore
        );
        assert_eq!(
            classify_and_handle_control(
                r#"{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":99}}"#,
                &tools
            ),
            ControlAction::Cancelled(json!(99))
        );
        match classify_and_handle_control(r#"{"jsonrpc":"2.0","id":4,"method":"bogus"}"#, &tools) {
            ControlAction::Respond(resp) => assert_eq!(resp.error.unwrap().code, -32601),
            other => panic!("expected method not found, got {:?}", other),
        }
    }

}
