use std::io::Read;
use std::thread;

use serde::Deserialize;
use serde_json::json;
use tiny_http::{Header, Method, Request, Response, Server, StatusCode};

use crate::audio_control::set_app_volume;
use crate::config::Config;
use crate::win_system::{get_clipboard_text, set_clipboard_text};

const MAX_BODY_BYTES: usize = 256 * 1024;

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct VolumeRequest {
    #[serde(default)]
    pub app: Option<String>,
    #[serde(default)]
    pub level: Option<f32>,
    #[serde(default)]
    pub delta: Option<f32>,
    #[serde(default)]
    pub mute: Option<bool>,
}

#[derive(Debug, Clone, Deserialize, PartialEq)]
pub struct ClipboardRequest {
    pub text: String,
}

pub fn parse_volume_request(body: &str) -> Result<VolumeRequest, String> {
    let req: VolumeRequest =
        serde_json::from_str(body).map_err(|e| format!("Invalid volume JSON: {e}"))?;
    if req.level.is_none() && req.delta.is_none() && req.mute.is_none() {
        return Err("At least one of level, delta, or mute is required".to_string());
    }
    Ok(req)
}

pub fn parse_clipboard_request(body: &str) -> Result<ClipboardRequest, String> {
    serde_json::from_str(body).map_err(|e| format!("Invalid clipboard JSON: {e}"))
}

/// Constant-time bearer header check against expected token.
pub fn is_authorized(auth_header: Option<&str>, expected_token: Option<&str>) -> bool {
    let Some(expected) = expected_token else {
        return true;
    };
    let Some(header) = auth_header else {
        return false;
    };
    let Some(provided) = header
        .strip_prefix("Bearer ")
        .or_else(|| header.strip_prefix("bearer "))
    else {
        return false;
    };
    constant_time_eq(provided.trim().as_bytes(), expected.as_bytes())
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

pub fn spawn_control_server(config: Config) {
    thread::Builder::new()
        .name("kova-control-http".into())
        .spawn(move || {
            // Never expose unauthenticated control on a non-loopback address.
            let bind_target = if config.control_token.is_some() {
                config.control_bind.clone()
            } else {
                eprintln!(
                    "[kova] No KOVA_PC_MCP_TOKEN or .windows-mcp auth_key found; binding control server to loopback only."
                );
                config.control_fallback_bind.clone()
            };

            let (server, bound_addr) = match Server::http(&bind_target) {
                Ok(s) => (s, bind_target),
                Err(err) => {
                    eprintln!(
                        "[kova] Control server failed to bind {bind_target} ({err}); falling back to {}",
                        config.control_fallback_bind
                    );
                    match Server::http(&config.control_fallback_bind) {
                        Ok(s) => (s, config.control_fallback_bind.clone()),
                        Err(err2) => {
                            eprintln!(
                                "[kova] Control server failed to bind fallback {}: {err2}",
                                config.control_fallback_bind
                            );
                            return;
                        }
                    }
                }
            };

            eprintln!("[kova] Control HTTP server listening on http://{bound_addr}");
            for request in server.incoming_requests() {
                handle_request(request, config.control_token.as_deref());
            }
        })
        .expect("failed to spawn control server thread");
}

fn handle_request(mut req: Request, expected_token: Option<&str>) {
    let auth_header = req
        .headers()
        .iter()
        .find(|h| h.field.equiv("Authorization"))
        .map(|h| h.value.as_str());

    if !is_authorized(auth_header, expected_token) {
        respond_json(req, 401, &json!({ "error": "Unauthorized" }));
        return;
    }

    let path = req.url().split('?').next().unwrap_or("/");
    match (req.method(), path) {
        (Method::Get, "/health") => {
            respond_json(req, 200, &json!({ "status": "ok", "device": "pc" }));
        }
        (Method::Post, "/volume") => {
            let body = match read_body(&mut req) {
                Ok(b) => b,
                Err(e) => {
                    respond_json(req, 400, &json!({ "error": e }));
                    return;
                }
            };
            match parse_volume_request(&body) {
                Ok(vreq) => match set_app_volume(
                    vreq.app.as_deref(),
                    vreq.level,
                    vreq.delta,
                    vreq.mute,
                ) {
                    Ok(res) => respond_json(req, 200, &json!(res)),
                    Err(e) => respond_json(req, 500, &json!({ "error": e })),
                },
                Err(e) => respond_json(req, 400, &json!({ "error": e })),
            }
        }
        (Method::Get, "/clipboard") => match get_clipboard_text() {
            Ok(text) => respond_json(req, 200, &json!({ "text": text })),
            Err(e) => respond_json(req, 500, &json!({ "error": e })),
        },
        (Method::Post, "/clipboard") => {
            let body = match read_body(&mut req) {
                Ok(b) => b,
                Err(e) => {
                    respond_json(req, 400, &json!({ "error": e }));
                    return;
                }
            };
            match parse_clipboard_request(&body) {
                Ok(creq) => match set_clipboard_text(&creq.text) {
                    Ok(()) => respond_json(req, 200, &json!({ "status": "ok" })),
                    Err(e) => respond_json(req, 500, &json!({ "error": e })),
                },
                Err(e) => respond_json(req, 400, &json!({ "error": e })),
            }
        }
        _ => {
            respond_json(req, 404, &json!({ "error": "Not found" }));
        }
    }
}

fn read_body(req: &mut Request) -> Result<String, String> {
    let mut buf = String::new();
    req.as_reader()
        .take(MAX_BODY_BYTES as u64)
        .read_to_string(&mut buf)
        .map_err(|e| format!("Failed reading request body: {e}"))?;
    Ok(buf)
}

fn respond_json(req: Request, status: u16, value: &serde_json::Value) {
    let payload = value.to_string();
    let header = Header::from_bytes(&b"Content-Type"[..], &b"application/json"[..]).unwrap();
    let response = Response::from_string(payload)
        .with_status_code(StatusCode(status))
        .with_header(header);
    let _ = req.respond(response);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_valid_volume_request() {
        let req = parse_volume_request(r#"{"app":"RocketLeague","delta":-0.3}"#).unwrap();
        assert_eq!(req.app.as_deref(), Some("RocketLeague"));
        assert_eq!(req.delta, Some(-0.3));
        assert_eq!(req.level, None);
        assert_eq!(req.mute, None);
    }

    #[test]
    fn rejects_empty_volume_request() {
        assert!(parse_volume_request(r#"{"app":"Spotify"}"#).is_err());
    }

    #[test]
    fn parses_clipboard_request() {
        let req = parse_clipboard_request(r#"{"text":"hello kova"}"#).unwrap();
        assert_eq!(req.text, "hello kova");
    }

    #[test]
    fn validates_bearer_auth_header() {
        assert!(is_authorized(Some("Bearer abc123"), Some("abc123")));
        assert!(is_authorized(Some("bearer abc123"), Some("abc123")));
        assert!(!is_authorized(Some("Bearer wrong"), Some("abc123")));
        assert!(!is_authorized(None, Some("abc123")));
        assert!(!is_authorized(Some("Basic abc123"), Some("abc123")));
        assert!(is_authorized(None, None));
    }
}
