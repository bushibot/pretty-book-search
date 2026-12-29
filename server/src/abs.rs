//! Audiobookshelf as the identity provider.
//!
//! The household already has ABS accounts. Phase 1 adds no new accounts and
//! no new passwords: a person signs in with the credentials they already
//! use, and this service never stores a password of its own.

use crate::domain::UserId;
use serde::Deserialize;

#[derive(Debug, Clone)]
pub struct AbsClient {
    base: String,
    http: reqwest::Client,
}

#[derive(Debug, thiserror::Error)]
pub enum AbsError {
    #[error("audiobookshelf is unreachable: {0}")]
    Unreachable(String),
    #[error("those credentials were not accepted")]
    BadCredentials,
    #[error("audiobookshelf returned an account this service cannot use: {0}")]
    UnusableAccount(String),
    #[error("unexpected response from audiobookshelf (HTTP {0})")]
    Unexpected(u16),
}

#[derive(Debug, Clone)]
pub struct AbsUser {
    pub id: UserId,
    pub username: String,
    pub is_admin: bool,
}

#[derive(Deserialize)]
struct LoginEnvelope {
    user: LoginUser,
}

#[derive(Deserialize)]
struct LoginUser {
    id: String,
    username: String,
    #[serde(rename = "type")]
    kind: Option<String>,
}

impl AbsClient {
    pub fn new(base: impl Into<String>) -> Self {
        let base = base.into().trim_end_matches('/').to_string();
        let http = reqwest::Client::builder()
            .timeout(std::time::Duration::from_secs(15))
            .build()
            .expect("http client");
        Self { base, http }
    }

    /// Verify a username and password against Audiobookshelf.
    ///
    /// The password is forwarded once and never retained. A failure to reach
    /// ABS is reported as unreachable, distinct from a rejected credential -
    /// conflating the two is how an outage comes to look like a typo (R6).
    pub async fn authenticate(&self, username: &str, password: &str) -> Result<AbsUser, AbsError> {
        let resp = self
            .http
            .post(format!("{}/login", self.base))
            .json(&serde_json::json!({ "username": username, "password": password }))
            .send()
            .await
            .map_err(|e| AbsError::Unreachable(e.to_string()))?;

        match resp.status().as_u16() {
            200 => {}
            401 | 403 => return Err(AbsError::BadCredentials),
            other => return Err(AbsError::Unexpected(other)),
        }

        let env: LoginEnvelope = resp
            .json()
            .await
            .map_err(|e| AbsError::Unreachable(e.to_string()))?;

        let id = UserId::new(env.user.id)
            .map_err(|e| AbsError::UnusableAccount(e.to_string()))?;

        Ok(AbsUser {
            is_admin: env.user.kind.as_deref() == Some("root")
                || env.user.kind.as_deref() == Some("admin"),
            username: env.user.username,
            id,
        })
    }

    /// Liveness of the identity provider, for the settings Test button.
    pub async fn ping(&self) -> Result<(), AbsError> {
        let resp = self
            .http
            .get(format!("{}/ping", self.base))
            .send()
            .await
            .map_err(|e| AbsError::Unreachable(e.to_string()))?;
        if resp.status().is_success() {
            Ok(())
        } else {
            Err(AbsError::Unexpected(resp.status().as_u16()))
        }
    }
}
