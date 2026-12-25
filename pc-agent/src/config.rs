use std::env;
use std::fs;
use std::path::PathBuf;

pub const DEFAULT_BRAIN_URL: &str = "http://100.71.26.49:8000";
pub const DEFAULT_CONTROL_BIND: &str = "100.67.152.18:8766";
pub const FALLBACK_CONTROL_BIND: &str = "127.0.0.1:8766";
pub const DEFAULT_PRESENCE_INTERVAL_SECS: u64 = 15;
pub const DEFAULT_IDLE_ACTIVE_THRESHOLD_SECS: u64 = 120;
pub const DEFAULT_FOLLOWUP_WINDOW_SECS: u64 = 6;
pub const DEFAULT_DUCK_FACTOR: f32 = 0.55;

#[derive(Debug, Clone)]
pub struct Config {
    pub brain_url: String,
    pub models_dir: PathBuf,
    pub control_bind: String,
    pub control_fallback_bind: String,
    pub control_token: Option<String>,
    pub presence_interval_secs: u64,
    pub idle_active_threshold_secs: u64,
    pub followup_window_secs: u64,
    pub duck_factor: f32,
}

impl Config {
    pub fn from_env() -> Self {
        let brain_url = env::var("KOVA_BRAIN_URL")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .map(|v| normalize_url(&v))
            .unwrap_or_else(|| DEFAULT_BRAIN_URL.to_string());

        let models_dir = env::var("KOVA_MODELS_DIR")
            .ok()
            .filter(|v| !v.trim().is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(default_models_dir);

        let control_bind = env::var("KOVA_PC_CONTROL_BIND")
            .ok()
            .map(|v| v.trim().to_string())
            .filter(|v| !v.is_empty())
            .unwrap_or_else(|| DEFAULT_CONTROL_BIND.to_string());

        let control_token = resolve_control_token(
            env::var("KOVA_PC_MCP_TOKEN").ok().as_deref(),
            &default_windows_mcp_config_path(),
        );

        Self {
            brain_url,
            models_dir,
            control_bind,
            control_fallback_bind: FALLBACK_CONTROL_BIND.to_string(),
            control_token,
            presence_interval_secs: DEFAULT_PRESENCE_INTERVAL_SECS,
            idle_active_threshold_secs: DEFAULT_IDLE_ACTIVE_THRESHOLD_SECS,
            followup_window_secs: DEFAULT_FOLLOWUP_WINDOW_SECS,
            duck_factor: DEFAULT_DUCK_FACTOR,
        }
    }
}

pub fn normalize_url(raw: &str) -> String {
    raw.trim().trim_end_matches('/').to_string()
}

pub fn default_models_dir() -> PathBuf {
    if let Ok(local_app_data) = env::var("LOCALAPPDATA") {
        if !local_app_data.trim().is_empty() {
            return PathBuf::from(local_app_data).join("Kova").join("models");
        }
    }
    PathBuf::from("models")
}

pub fn default_windows_mcp_config_path() -> PathBuf {
    if let Ok(profile) = env::var("USERPROFILE") {
        if !profile.trim().is_empty() {
            let candidate = PathBuf::from(profile)
                .join(".windows-mcp")
                .join("config.toml");
            if candidate.exists() {
                return candidate;
            }
        }
    }
    PathBuf::from(r"C:\Users\user0\.windows-mcp\config.toml")
}

pub fn resolve_control_token(
    env_token: Option<&str>,
    windows_mcp_config: &PathBuf,
) -> Option<String> {
    if let Some(tok) = env_token.map(str::trim).filter(|s| !s.is_empty()) {
        return Some(tok.to_string());
    }
    let contents = fs::read_to_string(windows_mcp_config).ok()?;
    parse_windows_mcp_token(&contents)
}

/// Parse bearer auth key from `[server]` section of `.windows-mcp/config.toml`.
pub fn parse_windows_mcp_token(toml_text: &str) -> Option<String> {
    let mut in_server_section = false;
    let mut fallback: Option<String> = None;

    for raw_line in toml_text.lines() {
        let line = raw_line.split('#').next().unwrap_or("").trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            let section = line[1..line.len() - 1].trim();
            in_server_section = section.eq_ignore_ascii_case("server");
            continue;
        }
        let Some((key, val)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        if !matches!(key, "auth_key" | "token" | "bearer_token") {
            continue;
        }
        let val = val.trim().trim_matches('"').trim_matches('\'').trim();
        if val.is_empty() {
            continue;
        }
        if in_server_section && key == "auth_key" {
            return Some(val.to_string());
        }
        if in_server_section {
            fallback = Some(val.to_string());
        } else if fallback.is_none() {
            fallback = Some(val.to_string());
        }
    }

    fallback
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_trailing_slashes() {
        assert_eq!(
            normalize_url("  http://100.71.26.49:8000///  "),
            "http://100.71.26.49:8000"
        );
    }

    #[test]
    fn parses_auth_key_from_windows_mcp_toml() {
        let sample = r#"
[server]
host = "100.67.152.18"
auth_key = "secret-test-key" # inline comment
stateless_http = true

[security]
ip_allowlist = ["100.71.26.49"]
"#;
        assert_eq!(
            parse_windows_mcp_token(sample).as_deref(),
            Some("secret-test-key")
        );
    }

    #[test]
    fn env_token_overrides_file() {
        let missing = PathBuf::from("nonexistent_file.toml");
        assert_eq!(
            resolve_control_token(Some("  env-tok  "), &missing).as_deref(),
            Some("env-tok")
        );
    }

    #[test]
    fn ignores_blank_toml_token() {
        let sample = "[server]\nauth_key = \"\"\n";
        assert_eq!(parse_windows_mcp_token(sample), None);
    }
}
