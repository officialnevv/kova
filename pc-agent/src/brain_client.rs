use std::io::Read;
use std::time::Duration;

use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Deserialize)]
pub struct AskResponse {
    pub speech: Option<String>,
    pub subtitle: String,
    #[serde(default)]
    pub image_url: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct NotificationItem {
    pub id: i64,
    pub title: String,
    pub body: String,
    #[serde(default)]
    pub delivered: bool,
}

#[derive(Debug, Deserialize)]
struct PendingNotificationsResponse {
    notifications: Vec<NotificationItem>,
}

#[derive(Serialize)]
struct AskPayload<'a> {
    text: &'a str,
    source: &'a str,
}

#[derive(Serialize)]
struct TtsPayload<'a> {
    text: &'a str,
}

#[derive(Serialize)]
struct PresencePayload<'a> {
    device: &'a str,
    active: bool,
    fullscreen: bool,
    idle_seconds: u64,
}

#[derive(Clone)]
pub struct BrainClient {
    base_url: String,
    agent: ureq::Agent,
}

impl BrainClient {
    pub fn new(base_url: String) -> Self {
        let agent = ureq::AgentBuilder::new()
            .timeout_connect(Duration::from_secs(4))
            .timeout(Duration::from_secs(30))
            .build();
        Self { base_url, agent }
    }

    pub fn ask(&self, text: &str) -> Result<AskResponse, String> {
        let url = format!("{}/ask", self.base_url);
        let resp = self
            .agent
            .post(&url)
            .send_json(serde_json::to_value(AskPayload { text, source: "pc" }).unwrap())
            .map_err(|e| format!("POST /ask failed: {e}"))?;
        resp.into_json::<AskResponse>()
            .map_err(|e| format!("Invalid /ask JSON: {e}"))
    }

    pub fn tts(&self, text: &str) -> Result<Vec<u8>, String> {
        let url = format!("{}/tts", self.base_url);
        let resp = self
            .agent
            .post(&url)
            .send_json(serde_json::to_value(TtsPayload { text }).unwrap())
            .map_err(|e| format!("POST /tts failed: {e}"))?;
        let mut bytes = Vec::new();
        resp.into_reader()
            .take(10 * 1024 * 1024)
            .read_to_end(&mut bytes)
            .map_err(|e| format!("Failed reading /tts audio: {e}"))?;
        if bytes.is_empty() {
            return Err("Brain /tts returned empty audio".to_string());
        }
        Ok(bytes)
    }

    pub fn report_presence(
        &self,
        active: bool,
        fullscreen: bool,
        idle_seconds: u64,
    ) -> Result<(), String> {
        let url = format!("{}/presence", self.base_url);
        self.agent
            .post(&url)
            .timeout(Duration::from_secs(5))
            .send_json(
                serde_json::to_value(PresencePayload {
                    device: "pc",
                    active,
                    fullscreen,
                    idle_seconds,
                })
                .unwrap(),
            )
            .map(|_| ())
            .map_err(|e| format!("POST /presence failed: {e}"))
    }

    pub fn poll_pending_notifications(&self) -> Result<Vec<NotificationItem>, String> {
        let url = format!("{}/notifications/pending?target=pc", self.base_url);
        let resp = self
            .agent
            .get(&url)
            .timeout(Duration::from_secs(5))
            .call()
            .map_err(|e| format!("GET /notifications/pending failed: {e}"))?;
        let parsed = resp
            .into_json::<PendingNotificationsResponse>()
            .map_err(|e| format!("Invalid /notifications/pending JSON: {e}"))?;
        Ok(parsed.notifications)
    }

    pub fn ack_notification(&self, id: i64) -> Result<(), String> {
        let url = format!("{}/notifications/{id}/ack", self.base_url);
        self.agent
            .post(&url)
            .timeout(Duration::from_secs(5))
            .call()
            .map(|_| ())
            .map_err(|e| format!("POST /notifications/{id}/ack failed: {e}"))
    }
}
