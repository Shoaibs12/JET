//! Minimal loopback HTTP client for talking to the Python backend.
//!
//! Deliberately std-only (`TcpStream`): the shell only needs
//! `GET /health` (status polling: hands-free mode, mute, quiet hours,
//! greeting) and `POST /api/handsfree/mute` (tray Mute toggle), so pulling
//! in reqwest/tokio would cost idle RAM on the 8 GB target for nothing.

use std::io::{Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::time::Duration;

use serde_json::Value;

use crate::sidecar::{BACKEND_HOST, BACKEND_PORT};

const CONNECT_TIMEOUT: Duration = Duration::from_millis(700);
const IO_TIMEOUT: Duration = Duration::from_millis(1200);

fn request(method: &str, path: &str, body: Option<&str>) -> Option<(u16, Value)> {
    let addr: SocketAddr = format!("{BACKEND_HOST}:{BACKEND_PORT}").parse().ok()?;
    let mut stream = TcpStream::connect_timeout(&addr, CONNECT_TIMEOUT).ok()?;
    let _ = stream.set_read_timeout(Some(IO_TIMEOUT));
    let _ = stream.set_write_timeout(Some(IO_TIMEOUT));

    let body = body.unwrap_or("");
    let req = format!(
        "{method} {path} HTTP/1.1\r\n\
         Host: {BACKEND_HOST}:{BACKEND_PORT}\r\n\
         Content-Type: application/json\r\n\
         Content-Length: {}\r\n\
         Connection: close\r\n\
         \r\n\
         {body}",
        body.len()
    );
    stream.write_all(req.as_bytes()).ok()?;

    let mut raw = String::new();
    stream.read_to_string(&mut raw).ok()?;
    parse_http_response(&raw)
}

/// Parse a raw HTTP/1.1 response into `(status, json_body)`.
/// Handles both `Content-Length` and `Transfer-Encoding: chunked`
/// (uvicorn uses the former for JSONResponse, but be liberal).
pub fn parse_http_response(raw: &str) -> Option<(u16, Value)> {
    let (head, body) = raw.split_once("\r\n\r\n")?;
    let status: u16 = head
        .lines()
        .next()?
        .split_whitespace()
        .nth(1)?
        .parse()
        .ok()?;
    let chunked = head
        .to_ascii_lowercase()
        .contains("transfer-encoding: chunked");
    let body_text = if chunked {
        dechunk(body)
    } else {
        body.to_string()
    };
    let json: Value = serde_json::from_str(body_text.trim()).ok()?;
    Some((status, json))
}

fn dechunk(body: &str) -> String {
    // Byte-based: chunk boundaries can split multi-byte UTF-8 (e.g. the
    // degree sign in greeting weather text), so never slice the &str.
    let bytes = body.as_bytes();
    let mut out: Vec<u8> = Vec::new();
    let mut rest = bytes;
    loop {
        let Some(nl) = rest.windows(2).position(|w| w == b"\r\n") else {
            break;
        };
        let size_line = String::from_utf8_lossy(&rest[..nl]);
        let Ok(size) = usize::from_str_radix(size_line.trim(), 16) else {
            break;
        };
        if size == 0 {
            break;
        }
        let after = &rest[nl + 2..];
        let take = size.min(after.len());
        out.extend_from_slice(&after[..take]);
        rest = after[take..].strip_prefix(b"\r\n").unwrap_or(&after[take..]);
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// `GET /health` — `Some(json)` only when the backend answers 200 with
/// `{"status": "ok", ...}` (server.py `health()`).
pub fn get_health() -> Option<Value> {
    let (status, json) = request("GET", "/health", None)?;
    if status == 200 && json.get("status").and_then(Value::as_str) == Some("ok") {
        Some(json)
    } else {
        None
    }
}

/// `POST /api/handsfree/mute` with `{"muted": bool}` (server.py
/// `handsfree_mute_api`). Returns the flat hands-free status dict.
pub fn post_mute(muted: bool) -> Option<Value> {
    let body = serde_json::json!({ "muted": muted }).to_string();
    let (status, json) = request("POST", "/api/handsfree/mute", Some(&body))?;
    if status == 200 {
        Some(json)
    } else {
        None
    }
}

/// Hands-free fields the shell cares about, extracted from `/health`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct HandsFreeStatus {
    /// wake | wait_command | recording | barge_in | processing |
    /// muted | quiet_hours | disabled (core/wake.py `get_status()`).
    pub mode: String,
    pub muted: bool,
    pub quiet_paused: bool,
    pub conversation_active: bool,
    /// Startup greeting: fired this boot, and why not if it did not.
    pub greeting_fired: bool,
    pub greeting_reason: String,
}

impl HandsFreeStatus {
    pub fn from_health(health: &Value) -> Self {
        let hf = health.get("hands_free").cloned().unwrap_or(Value::Null);
        let greeting = health.get("greeting").cloned().unwrap_or(Value::Null);
        Self {
            mode: hf
                .get("mode")
                .and_then(Value::as_str)
                .unwrap_or("disabled")
                .to_string(),
            muted: hf.get("muted").and_then(Value::as_bool).unwrap_or(false),
            quiet_paused: hf
                .get("quiet_paused")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            conversation_active: hf
                .get("conversation_active")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            greeting_fired: greeting
                .get("fired")
                .and_then(Value::as_bool)
                .unwrap_or(false),
            greeting_reason: greeting
                .get("reason")
                .and_then(Value::as_str)
                .unwrap_or("pending")
                .to_string(),
        }
    }

    /// True while JET is actively engaged (wake heard / listening /
    /// thinking / speaking over barge-in) — the mini-orb expands for this.
    pub fn is_active(&self) -> bool {
        matches!(
            self.mode.as_str(),
            "wait_command" | "recording" | "processing" | "barge_in"
        ) || self.conversation_active
    }

    /// True when no greeting will be spoken this boot, so the boot orb can
    /// shrink without waiting for speech to finish.
    pub fn greeting_settled_without_speech(&self) -> bool {
        matches!(
            self.greeting_reason.as_str(),
            "already_greeted_this_boot" | "disabled_in_config" | "quiet_hours"
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_health_response() {
        let raw = "HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n{\"status\": \"ok\"}";
        let (status, json) = parse_http_response(raw).expect("parse");
        assert_eq!(status, 200);
        assert_eq!(json["status"], "ok");
    }

    #[test]
    fn parses_chunked_response() {
        let raw = "HTTP/1.1 200 OK\r\ntransfer-encoding: chunked\r\n\r\n\
                   e\r\n{\"status\":\"ok\"}\r\n0\r\n\r\n";
        let (_, json) = parse_http_response(raw).expect("parse");
        assert_eq!(json["status"], "ok");
    }

    #[test]
    fn active_modes_expand_the_orb() {
        let health = serde_json::json!({
            "hands_free": {"mode": "recording", "muted": false, "quiet_paused": false,
                           "conversation_active": false},
            "greeting": {"fired": true, "reason": "greeted"}
        });
        let st = HandsFreeStatus::from_health(&health);
        assert!(st.is_active());
        assert!(!st.greeting_settled_without_speech());
    }
}
