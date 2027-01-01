//! Stripe billing integration for Herald tiers.
//!
//! Stripe handles: receipts, failed payment emails, dunning, retries.
//! Signed checkout and cancellation events change tiers. Relay operators
//! can also run `herald-server set-tier CUSTOMER_ID TIER` on the relay.
//! `POST /account/tier` is reserved and always responds with HTTP 403.

use axum::body::Bytes;
use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::IntoResponse;
use axum::Json;
use hmac::{Hmac, Mac};
use redis::AsyncCommands;
use serde_json::json;
use sha2::Sha256;

use crate::auth;
use crate::config::Tier;
use crate::error::HeraldError;
use crate::state::AppState;

// =============================================================================
// Stripe Price Constants (created via API, live in Stripe)
// =============================================================================

// New dedicated Herald Stripe account (separate from personal)
pub const PRICE_STANDARD: &str = "price_1THyznBWDEkTlwUGAizP6VIB"; // $9/mo
pub const PRICE_PRO: &str = "price_1THyzoBWDEkTlwUGsbVMwX1u"; // $29/mo
pub const PRICE_ENTERPRISE: &str = "price_1THyzoBWDEkTlwUGCoBk8JgK"; // $99/mo

fn tier_to_price(tier: &str) -> Option<&'static str> {
    match tier {
        "standard" => Some(PRICE_STANDARD),
        "pro" => Some(PRICE_PRO),
        "enterprise" => Some(PRICE_ENTERPRISE),
        _ => None,
    }
}

fn tier_price_label(tier: &str) -> &'static str {
    match tier {
        "standard" => "$9/mo",
        "pro" => "$29/mo",
        "enterprise" => "$99/mo",
        _ => "free",
    }
}

// =============================================================================
// Tier changes from signed Stripe events and the local set-tier command
// =============================================================================

/// Validated arguments for the relay operator's local command.
pub struct TierChangeRequest<'a> {
    pub customer_id: &'a str,
    pub tier: Tier,
}

fn tier_name(tier: Tier) -> &'static str {
    match tier {
        Tier::Free => "free",
        Tier::Standard => "standard",
        Tier::Pro => "pro",
        Tier::Enterprise => "enterprise",
    }
}

// Find a candidate to update in Rust so that JSON fields other than the tier
// survive unchanged. The atomic write below checks uniqueness at commit time.
async fn legacy_candidate(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
) -> Result<Option<String>, HeraldError> {
    #[derive(serde::Deserialize)]
    struct Owner {
        customer_id: String,
    }

    let mut cursor = 0_u64;
    loop {
        let (next, keys): (u64, Vec<String>) = redis::cmd("SCAN")
            .arg(cursor)
            .arg("MATCH")
            .arg("apikey:*")
            .arg("COUNT")
            .arg(100)
            .query_async(conn)
            .await?;
        if !keys.is_empty() {
            let records: Vec<Option<Vec<u8>>> = conn.mget(&keys).await?;
            for (key, record) in keys.iter().zip(records) {
                let Some(api_key) = key.strip_prefix("apikey:").filter(|k| !k.is_empty()) else {
                    continue;
                };
                let Some(owner) =
                    record.and_then(|bytes| serde_json::from_slice::<Owner>(&bytes).ok())
                else {
                    continue;
                };
                if owner.customer_id == customer_id {
                    return Ok(Some(api_key.to_owned()));
                }
            }
        }
        if next == 0 {
            return Ok(None);
        }
        cursor = next;
    }
}

// Registration can publish a different key while the scan is running. Check
// the mapping and the exact record we validated in the same Redis operation
// that makes the repaired mapping and both views of the tier visible.
async fn repair_and_set_tier(
    conn: &mut redis::aio::MultiplexedConnection,
    keys: [&str; 3],
    customer_id: &str,
    stored: &str,
    values: [&str; 3],
) -> redis::RedisResult<i32> {
    const REPAIR: &str = r#"
        local mapping, account, limit = unpack(KEYS)
        local customer, original, api_key, updated, tier = unpack(ARGV)
        if redis.call('EXISTS', mapping) ~= 0 or redis.call('GET', account) ~= original then
            return 0
        end

        -- A registration may have stored its account since the scan but
        -- not yet published its reverse mapping.
        local cursor = '0'
        repeat
            local page = redis.call('SCAN', cursor, 'MATCH', 'apikey:*', 'COUNT', 100)
            cursor = page[1]
            if #page[2] > 0 then
                local records = redis.call('MGET', unpack(page[2]))
                for i, key in ipairs(page[2]) do
                    if key ~= account and key ~= 'apikey:' and records[i] then
                        local ok, other = pcall(cjson.decode, records[i])
                        if ok and type(other) == 'table' and other.customer_id == customer then
                            return -1
                        end
                    end
                end
            end
        until cursor == '0'

        redis.call('MSET', mapping, api_key, account, updated, limit, tier)
        return 1
    "#;
    let mut repair = redis::cmd("EVAL");
    repair
        .arg(REPAIR)
        .arg(keys.len())
        .arg(&keys)
        .arg(customer_id)
        .arg(stored)
        .arg(&values);
    #[cfg(test)]
    if let Some(result) = tests::eval_on_fixture(conn, &repair, keys).await? {
        return Ok(result);
    }
    repair.query_async(conn).await
}

/// Change an existing account's tier and its ingestion limit together.
pub async fn upgrade_tier(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
    new_tier: Tier,
) -> Result<(), HeraldError> {
    let unknown = || HeraldError::NotFound("unknown account".into());
    let reverse_key = format!("customer_apikey:{customer_id}");
    let mapping: Option<String> = conn.get(&reverse_key).await?;
    let missing_mapping = mapping.is_none();
    let api_key = match mapping {
        Some(key) if !key.is_empty() => key,
        Some(_) => return Err(unknown()),
        None => legacy_candidate(conn, customer_id)
            .await?
            .ok_or_else(unknown)?,
    };
    let account_key = format!("apikey:{api_key}");
    let stored: Option<String> = conn.get(&account_key).await?;
    let stored = stored.ok_or_else(unknown)?;
    let mut account: serde_json::Value = serde_json::from_str(&stored)
        .map_err(|_| HeraldError::Internal("invalid account record".into()))?;
    if account["customer_id"].as_str() != Some(customer_id) {
        return Err(unknown());
    }

    // Preserve created_at and any other account fields.
    let tier_key = format!("tier:{customer_id}");
    let tier = tier_name(new_tier);
    account["tier"] = tier.into();
    let updated = account.to_string();
    if missing_mapping {
        let result = repair_and_set_tier(
            conn,
            [&reverse_key, &account_key, &tier_key],
            customer_id,
            &stored,
            [&api_key, &updated, tier],
        )
        .await?;
        match result {
            1 => (),
            -1 => return Err(HeraldError::Internal("ambiguous account mapping".into())),
            _ => return Err(HeraldError::Internal("account mapping changed".into())),
        }
    } else {
        let _: () = conn
            .mset(&[(account_key, updated.as_str()), (tier_key, tier)])
            .await?;
    }

    tracing::info!(tier, "tier updated");
    Ok(())
}

/// Parse the tier names shared by checkout metadata and the local command.
pub fn parse_tier(s: &str) -> Result<Tier, HeraldError> {
    match s {
        "free" => Ok(Tier::Free),
        "standard" => Ok(Tier::Standard),
        "pro" => Ok(Tier::Pro),
        "enterprise" => Ok(Tier::Enterprise),
        _ => Err(HeraldError::BadRequest("invalid tier".into())),
    }
}

// =============================================================================
// GET /account/billing — current tier + upgrade options
// =============================================================================

pub async fn get_billing(
    State(state): State<AppState>,
    headers: HeaderMap,
) -> Result<impl IntoResponse, HeraldError> {
    let key = auth::extract_bearer_from_headers(&headers)?;
    let mut conn = state.redis.clone();
    let account = auth::lookup_account(&mut conn, &key).await?;

    let stripe_key = state
        .config
        .stripe_api_key
        .as_ref()
        .ok_or_else(|| HeraldError::Internal("billing not configured".into()))?;

    let current_tier = tier_name(account.tier);

    // Build upgrade options (only tiers above current)
    let all_tiers = ["standard", "pro", "enterprise"];
    let current_idx = match current_tier {
        "standard" => 1,
        "pro" => 2,
        "enterprise" => 3,
        _ => 0,
    };

    let mut upgrade_options = Vec::new();
    for (i, tier) in all_tiers.iter().enumerate() {
        if i + 1 > current_idx {
            if let Some(price_id) = tier_to_price(tier) {
                // Create Stripe Checkout session
                match create_checkout_session(
                    stripe_key,
                    &state.config.base_url,
                    &account.customer_id,
                    tier,
                    price_id,
                )
                .await
                {
                    Ok(url) => {
                        upgrade_options.push(json!({
                            "tier": tier,
                            "price": tier_price_label(tier),
                            "checkout_url": url,
                        }));
                    }
                    Err(e) => {
                        tracing::warn!(tier = tier, error = %e, "failed to create checkout session");
                    }
                }
            }
        }
    }

    Ok(Json(json!({
        "customer_id": account.customer_id,
        "tier": current_tier,
        "upgrade_options": upgrade_options,
    })))
}

/// Reserve POST /account/tier so it can never fall through to webhook ingestion.
pub async fn set_tier() -> impl IntoResponse {
    // HeraldError has no Forbidden variant. Keep its invalid_request envelope
    // and let the outer Axum status override the default 400.
    (
        StatusCode::FORBIDDEN,
        HeraldError::BadRequest(
            "tier changes require a signed payment or a local relay command".into(),
        ),
    )
}

// =============================================================================
// POST /stripe/webhook — Stripe event handler
// =============================================================================

pub async fn stripe_webhook(
    State(state): State<AppState>,
    headers: HeaderMap,
    body: Bytes,
) -> Result<impl IntoResponse, HeraldError> {
    let webhook_secret = state
        .config
        .stripe_webhook_secret
        .as_ref()
        .ok_or_else(|| HeraldError::Internal("stripe webhook secret not configured".into()))?;

    // Verify Stripe signature
    let sig_header = headers
        .get("stripe-signature")
        .and_then(|v| v.to_str().ok())
        .ok_or_else(|| HeraldError::Unauthorized("missing stripe-signature".into()))?;

    verify_stripe_signature(&body, sig_header, webhook_secret)?;

    // Parse event
    let event: serde_json::Value = serde_json::from_slice(&body)
        .map_err(|e| HeraldError::BadRequest(format!("invalid event JSON: {e}")))?;

    let event_type = event["type"].as_str().unwrap_or("");
    let mut conn = state.redis.clone();

    match event_type {
        "checkout.session.completed" => {
            let session = &event["data"]["object"];
            let customer_id = session["client_reference_id"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing client_reference_id".into()))?;
            let tier = session["metadata"]["herald_tier"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing herald_tier metadata".into()))?;

            let new_tier = parse_tier(tier)?;
            upgrade_tier(&mut conn, customer_id, new_tier).await?;
            tracing::info!(
                customer_id = customer_id,
                tier = tier,
                "stripe checkout completed — tier upgraded"
            );
        }
        "customer.subscription.deleted" => {
            // Subscription cancelled (failed payments, manual cancel, etc.)
            // Downgrade to Free
            let subscription = &event["data"]["object"];
            if let Some(customer_id) = subscription["metadata"]["herald_customer_id"].as_str() {
                upgrade_tier(&mut conn, customer_id, Tier::Free).await?;
                tracing::info!(
                    customer_id = customer_id,
                    "subscription deleted — downgraded to free"
                );
            }
        }
        _ => {
            tracing::debug!(event_type = event_type, "unhandled stripe event");
        }
    }

    Ok(StatusCode::OK)
}

// =============================================================================
// Stripe Helpers
// =============================================================================

/// Stripe keeps Checkout Session and Subscription metadata separate.
pub(super) fn checkout_params(
    base_url: &str,
    customer_id: &str,
    tier: &str,
    price_id: &str,
) -> std::collections::BTreeMap<&'static str, String> {
    std::collections::BTreeMap::from([
        ("mode", "subscription".into()),
        ("client_reference_id", customer_id.into()),
        ("line_items[0][price]", price_id.into()),
        ("line_items[0][quantity]", "1".into()),
        ("metadata[herald_tier]", tier.into()),
        ("metadata[herald_customer_id]", customer_id.into()),
        (
            "subscription_data[metadata][herald_customer_id]",
            customer_id.into(),
        ),
        ("success_url", format!("{base_url}/docs?upgraded={tier}")),
        ("cancel_url", format!("{base_url}/docs")),
    ])
}

/// Create a Stripe Checkout session for upgrading to a paid tier.
async fn create_checkout_session(
    api_key: &str,
    base_url: &str,
    customer_id: &str,
    tier: &str,
    price_id: &str,
) -> Result<String, HeraldError> {
    let params = checkout_params(base_url, customer_id, tier, price_id);
    let resp = reqwest::Client::new()
        .post("https://api.stripe.com/v1/checkout/sessions")
        .basic_auth(api_key, None::<&str>)
        .form(&params)
        .send()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe request failed: {e}")))?;

    let status = resp.status();
    let body: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe response parse failed: {e}")))?;

    // An error message from the provider can echo the supplied credentials.
    body["url"]
        .as_str()
        .map(str::to_owned)
        .ok_or_else(|| HeraldError::Internal(format!("stripe checkout failed (HTTP {status})")))
}

/// Verify Stripe webhook signature (v1 scheme).
fn verify_stripe_signature(
    payload: &[u8],
    sig_header: &str,
    secret: &str,
) -> Result<(), HeraldError> {
    // Parse sig header: t=timestamp,v1=signature
    let mut timestamp = None;
    let mut signatures = Vec::new();

    for part in sig_header.split(',') {
        if let Some(ts) = part.strip_prefix("t=") {
            timestamp = Some(ts);
        } else if let Some(sig) = part.strip_prefix("v1=") {
            signatures.push(sig);
        }
    }

    let ts = timestamp
        .ok_or_else(|| HeraldError::Unauthorized("missing timestamp in stripe signature".into()))?;

    if signatures.is_empty() {
        return Err(HeraldError::Unauthorized("missing v1 signature".into()));
    }

    // Compute expected signature: HMAC-SHA256(secret, "timestamp.payload")
    let signed_payload = format!("{ts}.{}", String::from_utf8_lossy(payload));
    let mut mac = Hmac::<Sha256>::new_from_slice(secret.as_bytes())
        .map_err(|e| HeraldError::Internal(format!("hmac init: {e}")))?;
    mac.update(signed_payload.as_bytes());
    let expected = hex::encode(mac.finalize().into_bytes());

    // Check if any v1 signature matches
    if signatures.iter().any(|s| *s == expected) {
        Ok(())
    } else {
        Err(HeraldError::Unauthorized(
            "stripe signature mismatch".into(),
        ))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::Config;
    use crate::routes::register::register;
    use redis::aio::MultiplexedConnection;
    use redis::{Cmd, Value};
    use std::path::PathBuf;
    use std::process::{Child, Command, Stdio};
    use std::time::Duration;
    use tokio::sync::Barrier;

    // Exercise the actual Redis write on a private socket with no TCP listener
    // or persistence. Each test owns a fresh database.
    struct TestRedis {
        child: Child,
        dir: PathBuf,
    }

    impl TestRedis {
        async fn start() -> (Self, MultiplexedConnection) {
            let dir = std::env::temp_dir().join(format!("redis-{:016x}", rand::random::<u64>()));
            std::fs::create_dir(&dir).unwrap();
            let socket = dir.join("db.sock");
            let child = Command::new("redis-server")
                .current_dir(&dir)
                .args(["--port", "0", "--save", "", "--appendonly", "no"])
                .args(["--loglevel", "warning", "--unixsocket"])
                .arg(&socket)
                .stdout(Stdio::piped())
                .spawn()
                .expect("start a private redis-server");
            let mut server = Self { child, dir };
            let client = redis::Client::open(format!("redis+unix://{}", socket.display())).unwrap();
            for _ in 0..200 {
                if let Ok(conn) = client.get_multiplexed_async_connection().await {
                    return (server, conn);
                }
                if let Some(status) = server.child.try_wait().unwrap() {
                    let log = std::io::read_to_string(server.child.stdout.take().unwrap()).unwrap();
                    panic!("Redis exited with {status}\n{log}");
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            panic!("Redis did not start");
        }
    }

    impl Drop for TestRedis {
        fn drop(&mut self) {
            let _ = self.child.kill();
            let _ = self.child.wait();
            let _ = std::fs::remove_file(self.dir.join("db.sock"));
            let _ = std::fs::remove_dir(&self.dir);
        }
    }

    async fn scan(
        conn: &mut MultiplexedConnection,
        pattern: &str,
    ) -> redis::RedisResult<Vec<String>> {
        let mut iter = conn.scan_match(pattern).await?;
        let mut keys = Vec::new();
        while let Some(key) = iter.next_item().await {
            keys.push(key);
        }
        Ok(keys)
    }

    // main.rs's in-memory Redis accepts CLIENT commands with a blanket OK
    // (Redis returns an integer ID) and has no EVAL. Run the same script on
    // its snapshot and reflect all effects, including any unintended writes.
    pub(super) async fn eval_on_fixture(
        conn: &mut MultiplexedConnection,
        repair: &Cmd,
        keys: [&str; 3],
    ) -> redis::RedisResult<Option<i32>> {
        let id: Value = redis::cmd("CLIENT").arg("ID").query_async(conn).await?;
        if id != Value::Okay {
            return Ok(None);
        }
        let (_server, mut db) = TestRedis::start().await;
        let mut inputs = scan(conn, "apikey:*").await?;
        inputs.extend([keys[0].to_owned(), keys[2].to_owned()]);
        let records: Vec<Option<Vec<u8>>> = conn.mget(&inputs).await?;
        let snapshot: Vec<_> = inputs
            .into_iter()
            .zip(records)
            .filter_map(|(key, record)| record.map(|value| (key, value)))
            .collect();
        db.mset::<_, _, ()>(&snapshot).await?;
        let result = repair.query_async(&mut db).await;
        let outputs = scan(&mut db, "*").await?;
        assert!(snapshot.iter().all(|(key, _)| outputs.contains(key)));
        let values: Vec<Vec<u8>> = db.mget(&outputs).await?;
        let records: Vec<_> = outputs.into_iter().zip(values).collect();
        conn.mset::<_, _, ()>(&records).await?;
        result.map(Some)
    }

    enum Pause {
        AfterLookup,
        AfterWrite,
    }

    async fn race<T>(
        mut conn: MultiplexedConnection,
        pause: Pause,
        registration: impl std::future::Future<Output = T>,
    ) -> (Result<(), HeraldError>, T) {
        let gate = Barrier::new(2);
        let billing = async {
            let mut probe = conn.clone();
            let mut repair = tokio_test::task::spawn(upgrade_tier(&mut conn, "sample", Tier::Pro));
            // Drive one Redis round trip per poll. Probes on the same
            // connection run after the command sent by that poll.
            loop {
                tokio_test::assert_pending!(repair.poll());
                let ready = match pause {
                    Pause::AfterLookup => {
                        // The first MGET reads the candidate from the scan.
                        let stats: String = redis::cmd("INFO")
                            .arg("commandstats")
                            .query_async(&mut probe)
                            .await
                            .unwrap();
                        stats.contains("cmdstat_mget:")
                    }
                    Pause::AfterWrite => probe.exists("customer_apikey:sample").await.unwrap(),
                };
                if ready {
                    break;
                }
            }
            gate.wait().await;
            gate.wait().await;
            repair.await
        };
        let register = async {
            gate.wait().await;
            let observed = registration.await;
            gate.wait().await;
            observed
        };
        tokio::time::timeout(Duration::from_secs(5), async {
            tokio::join!(billing, register)
        })
        .await
        .expect("billing and registration must both finish")
    }

    async fn legacy_account() -> (TestRedis, MultiplexedConnection) {
        let (server, mut conn) = TestRedis::start().await;
        auth::register_account(&mut conn, "old-key", "sample", Tier::Free, 123)
            .await
            .unwrap();
        (server, conn)
    }

    async fn register_sample(redis: MultiplexedConnection) -> (StatusCode, String) {
        let state = AppState {
            redis,
            config: Config {
                redis_url: String::new(),
                listen_addr: String::new(),
                service_encryption_key: [0; 32],
                register_secret: None,
                stripe_api_key: None,
                stripe_webhook_secret: None,
                base_url: String::new(),
            },
        };
        let response = register(
            State(state),
            HeaderMap::new(),
            Bytes::from_static(br#"{"customer_id":"sample"}"#),
        )
        .await
        .unwrap()
        .into_response();
        let (parts, body) = response.into_parts();
        let bytes = axum::body::to_bytes(body, 4096).await.unwrap();
        let account: serde_json::Value = serde_json::from_slice(&bytes).unwrap();
        (
            parts.status,
            account["api_key"].as_str().unwrap().to_owned(),
        )
    }

    async fn assert_registration_won(conn: &mut MultiplexedConnection, key: &str) {
        assert_ne!(key, "old-key");
        let stored: String = conn.get("customer_apikey:sample").await.unwrap();
        assert_eq!(stored, key);
        for api_key in ["old-key", key] {
            let account = auth::lookup_account(conn, api_key).await.unwrap();
            assert_eq!(account.tier, Tier::Free);
        }
        assert!(!conn.exists::<_, bool>("tier:sample").await.unwrap());
    }

    #[tokio::test]
    async fn registration_winning_the_race_prevents_legacy_tier_changes() {
        let (_server, mut conn) = legacy_account().await;
        let (result, (status, key)) = race(
            conn.clone(),
            Pause::AfterLookup,
            register_sample(conn.clone()),
        )
        .await;
        assert_eq!(status, StatusCode::CREATED);
        assert!(
            matches!(result, Err(HeraldError::Internal(msg)) if msg == "account mapping changed")
        );
        assert_registration_won(&mut conn, &key).await;
    }

    #[tokio::test]
    async fn registration_sees_the_repaired_key_and_both_tiers_together() {
        let (_server, mut conn) = legacy_account().await;
        // Exercise more than one page of the ownership check.
        let others: Vec<_> = (0..210)
            .map(|n| {
                let record = json!({
                    "customer_id": format!("other-{n}"), "tier": "free", "created_at": n
                });
                (format!("apikey:other-{n}"), record.to_string())
            })
            .collect();
        conn.mset::<_, _, ()>(&others).await.unwrap();
        let (result, ()) = race(conn.clone(), Pause::AfterWrite, async {
            let (status, key) = register_sample(conn.clone()).await;
            assert_eq!(status, StatusCode::OK);
            assert_eq!(key, "old-key");
            let account = auth::lookup_account(&mut conn, &key).await.unwrap();
            assert_eq!(account.tier, Tier::Pro);
            assert_eq!(account.created_at, 123);
            assert_eq!(conn.get::<_, String>("tier:sample").await.unwrap(), "pro");
        })
        .await;
        result.unwrap();
    }

    #[tokio::test]
    async fn registration_between_its_two_writes_makes_the_owner_ambiguous() {
        let (_server, mut conn) = legacy_account().await;
        let mut registration = tokio_test::task::spawn(register_sample(conn.clone()));
        let (result, ()) = race(conn.clone(), Pause::AfterLookup, async {
            // Poll the real handler one Redis round trip at a time. The
            // shared connection orders each probe after the handler's write.
            loop {
                tokio_test::assert_pending!(registration.poll());
                let keys = scan(&mut conn, "apikey:*").await.unwrap();
                if keys.iter().any(|key| key != "apikey:old-key") {
                    break;
                }
            }
            assert!(!conn
                .exists::<_, bool>("customer_apikey:sample")
                .await
                .unwrap());
        })
        .await;
        assert!(
            matches!(result, Err(HeraldError::Internal(msg)) if msg == "ambiguous account mapping")
        );
        assert!(!conn
            .exists::<_, bool>("customer_apikey:sample")
            .await
            .unwrap());
        let (status, key) = registration.await;
        assert_eq!(status, StatusCode::CREATED);
        assert_registration_won(&mut conn, &key).await;
    }
}
