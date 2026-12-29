//! Pretty Book Search - Phase 1: identity.
//!
//! This binary currently does one job: sign people in against
//! Audiobookshelf and record who they are, so that every request and every
//! follow created from here on carries a real owner. The request pipeline
//! arrives in Phase 2; see docs/REWRITE-DESIGN.md.

mod abs;
mod domain;

use axum::{
    extract::State,
    http::{header, StatusCode},
    response::{IntoResponse, Response},
    routing::{get, post},
    Json, Router,
};
use base64::Engine;
use rand::RngCore;
use serde::{Deserialize, Serialize};
use sqlx::sqlite::{SqliteConnectOptions, SqlitePoolOptions};
use sqlx::SqlitePool;
use std::sync::Arc;
use time::{Duration, OffsetDateTime};

use abs::{AbsClient, AbsError};

const SESSION_COOKIE: &str = "pbs_session";
const SESSION_DAYS: i64 = 30;

#[derive(Clone)]
struct AppState {
    db: SqlitePool,
    abs: AbsClient,
}

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info,sqlx=warn".into()),
        )
        .init();

    let db_path = std::env::var("PBS_DB").unwrap_or_else(|_| "/data/pbs.db".into());
    let abs_url = std::env::var("PBS_ABS_URL")
        .map_err(|_| anyhow::anyhow!("PBS_ABS_URL must be set (the Audiobookshelf base URL)"))?;
    let bind = std::env::var("PBS_BIND").unwrap_or_else(|_| "0.0.0.0:8080".into());

    let opts = SqliteConnectOptions::new()
        .filename(&db_path)
        .create_if_missing(true)
        .foreign_keys(true)
        .busy_timeout(std::time::Duration::from_secs(10));

    let db = SqlitePoolOptions::new().max_connections(8).connect_with(opts).await?;
    sqlx::migrate!("./migrations").run(&db).await?;
    tracing::info!(%db_path, "schema ready");

    let state = Arc::new(AppState { db, abs: AbsClient::new(abs_url) });

    let app = Router::new()
        .route("/api/health", get(health))
        .route("/api/auth/login", post(login))
        .route("/api/auth/logout", post(logout))
        .route("/api/me", get(me))
        .with_state(state);

    let listener = tokio::net::TcpListener::bind(&bind).await?;
    tracing::info!(%bind, "listening");
    axum::serve(listener, app)
        .with_graceful_shutdown(async {
            let _ = tokio::signal::ctrl_c().await;
        })
        .await?;
    Ok(())
}

// ---------------------------------------------------------------- errors

struct ApiError(StatusCode, String);

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.0, Json(serde_json::json!({ "error": self.1 }))).into_response()
    }
}

impl From<sqlx::Error> for ApiError {
    fn from(e: sqlx::Error) -> Self {
        tracing::error!(error = %e, "database error");
        ApiError(StatusCode::INTERNAL_SERVER_ERROR, "database error".into())
    }
}

// ---------------------------------------------------------------- handlers

#[derive(Serialize)]
struct Health {
    ok: bool,
    phase: &'static str,
}

async fn health() -> Json<Health> {
    Json(Health { ok: true, phase: "1-identity" })
}

#[derive(Deserialize)]
struct LoginBody {
    username: String,
    password: String,
}

#[derive(Serialize)]
struct MeBody {
    id: String,
    username: String,
    is_admin: bool,
}

async fn login(
    State(st): State<Arc<AppState>>,
    Json(body): Json<LoginBody>,
) -> Result<Response, ApiError> {
    let user = st
        .abs
        .authenticate(&body.username, &body.password)
        .await
        .map_err(|e| match e {
            // A rejected password and an unreachable identity provider are
            // different facts and are reported differently (R6).
            AbsError::BadCredentials => ApiError(StatusCode::UNAUTHORIZED, e.to_string()),
            AbsError::Unreachable(_) => ApiError(StatusCode::SERVICE_UNAVAILABLE, e.to_string()),
            other => ApiError(StatusCode::BAD_GATEWAY, other.to_string()),
        })?;

    let now = OffsetDateTime::now_utc();
    let now_s = fmt_ts(now);

    sqlx::query(
        "INSERT INTO users (id, username, is_admin, first_seen_at, last_seen_at)
         VALUES (?1, ?2, ?3, ?4, ?4)
         ON CONFLICT(id) DO UPDATE SET username = excluded.username,
                                       is_admin = excluded.is_admin,
                                       last_seen_at = excluded.last_seen_at",
    )
    .bind(user.id.as_str())
    .bind(&user.username)
    .bind(user.is_admin as i64)
    .bind(&now_s)
    .execute(&st.db)
    .await?;

    let token = new_token();
    let expires = now + Duration::days(SESSION_DAYS);
    sqlx::query("INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?1,?2,?3,?4)")
        .bind(&token)
        .bind(user.id.as_str())
        .bind(&now_s)
        .bind(fmt_ts(expires))
        .execute(&st.db)
        .await?;

    tracing::info!(user = %user.id, "signed in");

    let cookie = format!(
        "{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={}",
        SESSION_DAYS * 86_400
    );
    Ok((
        StatusCode::OK,
        [(header::SET_COOKIE, cookie)],
        Json(MeBody { id: user.id.to_string(), username: user.username, is_admin: user.is_admin }),
    )
        .into_response())
}

async fn logout(
    State(st): State<Arc<AppState>>,
    headers: axum::http::HeaderMap,
) -> Result<Response, ApiError> {
    if let Some(tok) = session_token(&headers) {
        sqlx::query("DELETE FROM sessions WHERE token = ?1").bind(&tok).execute(&st.db).await?;
    }
    let cleared = format!("{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0");
    Ok((StatusCode::OK, [(header::SET_COOKIE, cleared)], Json(serde_json::json!({"ok": true})))
        .into_response())
}

async fn me(
    State(st): State<Arc<AppState>>,
    headers: axum::http::HeaderMap,
) -> Result<Json<MeBody>, ApiError> {
    let who = current_user(&st, &headers)
        .await?
        .ok_or_else(|| ApiError(StatusCode::UNAUTHORIZED, "not signed in".into()))?;
    Ok(Json(who))
}

// ---------------------------------------------------------------- helpers

async fn current_user(st: &AppState, headers: &axum::http::HeaderMap) -> Result<Option<MeBody>, ApiError> {
    let Some(tok) = session_token(headers) else { return Ok(None) };
    let now = fmt_ts(OffsetDateTime::now_utc());

    let row: Option<(String, String, i64)> = sqlx::query_as(
        "SELECT u.id, u.username, u.is_admin
           FROM sessions s JOIN users u ON u.id = s.user_id
          WHERE s.token = ?1 AND s.expires_at > ?2",
    )
    .bind(&tok)
    .bind(&now)
    .fetch_optional(&st.db)
    .await?;

    Ok(row.map(|(id, username, is_admin)| MeBody { id, username, is_admin: is_admin != 0 }))
}

fn session_token(headers: &axum::http::HeaderMap) -> Option<String> {
    let raw = headers.get(header::COOKIE)?.to_str().ok()?;
    raw.split(';')
        .filter_map(|p| p.trim().split_once('='))
        .find(|(k, _)| *k == SESSION_COOKIE)
        .map(|(_, v)| v.to_string())
}

fn new_token() -> String {
    let mut b = [0u8; 32];
    rand::thread_rng().fill_bytes(&mut b);
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(b)
}

fn fmt_ts(t: OffsetDateTime) -> String {
    t.format(&time::format_description::well_known::Rfc3339).expect("rfc3339")
}
