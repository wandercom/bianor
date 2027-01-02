mod auth;
mod config;
mod crypto;
mod error;
mod queue;
mod routes;
mod state;

use std::process::ExitCode;
use std::time::Duration;

use axum::extract::State;
use axum::http::StatusCode;
use axum::routing::{get, post};
use axum::Router;
use tower_http::trace::TraceLayer;
use tracing_subscriber::EnvFilter;

use crate::config::Config;
use crate::state::AppState;

#[tokio::main]
async fn main() -> ExitCode {
    // Initialize structured logging
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .json()
        .init();

    match run().await {
        Ok(()) => ExitCode::SUCCESS,
        Err(message) => {
            eprintln!("{message}");
            ExitCode::FAILURE
        }
    }
}

async fn run() -> Result<(), &'static str> {
    // An argument is a mistake, never a second server beside the running one.
    if std::env::args_os().len() > 1 {
        return Err("herald-server takes no arguments");
    }

    let config = Config::from_env();
    let redis = redis::Client::open(config.redis_url.as_str())
        .map_err(|_| "invalid Redis URL")?
        .get_multiplexed_async_connection()
        .await
        .map_err(|_| "failed to connect to Redis")?;
    let state = AppState { redis, config };
    tracing::info!(listen_addr = %state.config.listen_addr, "starting herald-server");

    // Start the reaper background task
    let reaper_state = state.clone();
    tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(10));
        loop {
            interval.tick().await;
            let mut conn = reaper_state.redis.clone();
            if let Err(e) = queue::reap_expired(&mut conn, 3).await {
                tracing::error!(error = %e, "reaper error");
            }
        }
    });

    let listener = tokio::net::TcpListener::bind(&state.config.listen_addr)
        .await
        .expect("failed to bind");

    tracing::info!(addr = %state.config.listen_addr, "herald-server listening");
    axum::serve(listener, router(state))
        .await
        .expect("server error");
    Ok(())
}

fn router(state: AppState) -> Router {
    Router::new()
        // Account registration (no auth — returns API key)
        .route("/register", post(routes::register::register))
        // Inbound webhook ingestion (no auth — providers POST freely)
        .route(
            "/{customer_id}/{endpoint_name}",
            post(routes::ingest::ingest_webhook),
        )
        // Agent polling and management (auth required) — resource-oriented paths
        .route(
            "/endpoints/{endpoint_name}/messages",
            get(routes::agent::poll_messages),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/ack",
            post(routes::agent::batch_ack_messages),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/ack",
            post(routes::agent::ack_message),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/nack",
            post(routes::agent::nack_message),
        )
        .route(
            "/endpoints/{endpoint_name}/messages/{message_id}/heartbeat",
            post(routes::agent::heartbeat),
        )
        // WebSocket streaming
        .route(
            "/endpoints/{endpoint_name}/stream",
            get(routes::websocket::websocket_handler),
        )
        // Health check (landing page + docs moved to jmcentire/herald-tools,
        // served from herald.tools/ — this app now serves only the API at
        // proxy.herald.tools/...)
        .route("/health", get(health_check))
        // A query string can contain credentials even on a rejected request.
        .layer(
            TraceLayer::new_for_http().make_span_with(|request: &axum::extract::Request| {
                tracing::debug_span!(
                    "request",
                    method = %request.method(),
                    uri = %request.uri().path(),
                    version = ?request.version(),
                )
            }),
        )
        .with_state(state)
}

async fn health_check(State(mut state): State<AppState>) -> (StatusCode, &'static str) {
    queue_health(&mut state.redis).await
}

async fn queue_health(conn: &mut impl redis::aio::ConnectionLike) -> (StatusCode, &'static str) {
    // Leave time for the HTTP response within Fly's five-second deadline.
    let ping = redis::cmd("PING");
    match tokio::time::timeout(Duration::from_secs(2), ping.query_async::<String>(conn)).await {
        Ok(Ok(reply)) if reply == "PONG" => (StatusCode::OK, "ok"),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "unavailable"),
    }
}

#[cfg(test)]
mod health_behavior {
    use super::*;
    use redis::{Cmd, Pipeline, RedisFuture, Value};

    enum FakeRedis {
        Connected,
        Disconnected,
        Silent,
    }

    impl redis::aio::ConnectionLike for FakeRedis {
        fn req_packed_command<'a>(&'a mut self, cmd: &'a Cmd) -> RedisFuture<'a, Value> {
            assert_eq!(
                cmd.get_packed_command(),
                redis::cmd("PING").get_packed_command()
            );
            Box::pin(async move {
                match self {
                    Self::Connected => Ok(Value::SimpleString("PONG".into())),
                    Self::Disconnected => Err((
                        redis::ErrorKind::IoError,
                        "disconnected from redis://fake:secret@example.invalid",
                    )
                        .into()),
                    Self::Silent => std::future::pending().await,
                }
            })
        }

        fn req_packed_commands<'a>(
            &'a mut self,
            _: &'a Pipeline,
            _: usize,
            _: usize,
        ) -> RedisFuture<'a, Vec<Value>> {
            panic!("unexpected pipeline")
        }

        fn get_db(&self) -> i64 {
            0
        }
    }

    #[tokio::test]
    async fn health_handler_reports_disconnect() {
        use axum::body::{to_bytes, Body};
        use axum::handler::Handler;
        use tokio::io::AsyncWriteExt;

        // Acknowledge the two CLIENT SETINFO commands, then close the queue.
        let (client, mut server) = tokio::io::duplex(4096);
        server.write_all(b"+OK\r\n+OK\r\n").await.unwrap();
        let (redis, driver) =
            redis::aio::MultiplexedConnection::new(&redis::RedisConnectionInfo::default(), client)
                .await
                .unwrap();
        drop(server);
        tokio::spawn(driver);

        let state = AppState {
            redis,
            config: Config {
                redis_url: "redis://fake:secret@example.invalid".into(),
                listen_addr: String::new(),
                service_encryption_key: [0; 32],
                register_secret: None,
            },
        };
        let request = http::Request::get("/health").body(Body::empty()).unwrap();
        let response = get(health_check).call(request, state).await;
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        let body = to_bytes(response.into_body(), 1024).await.unwrap();
        assert_eq!(&body[..], b"unavailable");
    }

    #[tokio::test]
    async fn pong_returns_ok() {
        assert_eq!(
            queue_health(&mut FakeRedis::Connected).await,
            (StatusCode::OK, "ok")
        );
    }

    #[tokio::test]
    async fn disconnect_returns_unavailable_without_credentials() {
        assert_eq!(
            queue_health(&mut FakeRedis::Disconnected).await,
            (StatusCode::SERVICE_UNAVAILABLE, "unavailable")
        );
    }

    #[tokio::test]
    async fn silent_queue_returns_unavailable_before_deployment_timeout() {
        let response =
            tokio::time::timeout(Duration::from_secs(5), queue_health(&mut FakeRedis::Silent))
                .await
                .expect("deployment deadline exceeded");
        assert_eq!(response.0, StatusCode::SERVICE_UNAVAILABLE);
    }
}
