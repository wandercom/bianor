mod auth;
mod billing;
mod config;
mod crypto;
mod error;
mod queue;
mod routes;
mod state;
mod stripe;

use std::time::Duration;

use axum::extract::State;
use axum::http::StatusCode;
use axum::routing::{get, post};
use axum::Router;
use redis::AsyncCommands;
use tower_http::trace::TraceLayer;
use tracing_subscriber::EnvFilter;

use crate::config::Config;
use crate::state::AppState;

/// The relay operator's local commands: `set-tier CUSTOMER_ID TIER` and `paid-accounts`.
async fn run_command(args: &[String]) -> Result<(), &'static str> {
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let change = match args[..] {
        ["set-tier", customer_id, tier] => Some((
            customer_id,
            billing::parse_tier(tier)
                .map_err(|_| "expected tier free, standard, pro or enterprise")?,
        )),
        ["paid-accounts"] => None,
        _ => return Err("usage: herald-server [set-tier CUSTOMER_ID TIER | paid-accounts]"),
    };

    // Match Config::from_env's Redis default without loading server secrets.
    let url = std::env::var("HERALD_REDIS_URL").unwrap_or_else(|_| "redis://127.0.0.1/".into());
    let client = redis::Client::open(url).map_err(|_| "invalid Redis URL")?;
    let mut conn = redis::aio::ConnectionManager::new(client)
        .await
        .map_err(|_| "failed to connect to Redis")?;
    let Some((customer_id, tier)) = change else {
        let (lines, settled) = billing::paid_accounts(&mut conn, &Config::from_env())
            .await
            .map_err(|_| "failed to compare accounts with Stripe")?;
        for line in lines {
            println!("{line}");
        }
        return if settled { Ok(()) } else { Err("some accounts couldn't be compared") };
    };
    match conn.exists(format!("customer_apikey:{customer_id}")).await {
        Ok(true) => {}
        Ok(false) => return Err("unknown account"),
        Err(_) => return Err("failed to read the account"),
    }
    billing::upgrade_tier(&mut conn, customer_id, tier)
        .await
        .map_err(|_| "failed to update tier")
}

#[tokio::main]
async fn main() {
    // Initialize structured logging
    tracing_subscriber::fmt()
        .with_env_filter(
            EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
        )
        .json()
        .init();

    let args: Vec<String> = std::env::args().skip(1).collect();
    if !args.is_empty() {
        if let Err(message) = run_command(&args).await {
            eprintln!("{message}");
            std::process::exit(1);
        }
        return;
    }

    let config = Config::from_env();

    tracing::info!(
        listen_addr = %config.listen_addr,
        "starting herald-server"
    );

    // Connect to Redis
    let redis_client =
        redis::Client::open(config.redis_url.as_str()).expect("invalid Redis URL");
    let redis_conn = redis::aio::ConnectionManager::new(redis_client)
        .await
        .expect("failed to connect to Redis");

    let state = AppState {
        redis: redis_conn,
        config: config.clone(),
    };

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

    // Build the router
    let app = Router::new()
        .merge(routes::family::router())
        // Account registration (no auth — returns API key)
        .route("/register", post(routes::register::register))
        // Billing and tier management
        .route("/account/billing", get(billing::get_billing))
        .route("/account/tier", post(billing::set_tier))
        .route("/stripe/webhook", post(billing::stripe_webhook))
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
        .layer(TraceLayer::new_for_http())
        .with_state(state);

    let listener = tokio::net::TcpListener::bind(&config.listen_addr)
        .await
        .expect("failed to bind");

    tracing::info!(addr = %config.listen_addr, "herald-server listening");

    axum::serve(listener, app).await.expect("server error");
}

async fn health_check(State(state): State<AppState>) -> (StatusCode, &'static str) {
    let mut conn = state.redis.clone();
    match tokio::time::timeout(
        Duration::from_secs(2),
        redis::cmd("PING").query_async::<String>(&mut conn),
    )
    .await
    {
        Ok(Ok(reply)) if reply == "PONG" => (StatusCode::OK, "ok"),
        _ => (StatusCode::SERVICE_UNAVAILABLE, "storage unavailable"),
    }
}
