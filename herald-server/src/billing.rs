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

// Registration writes the account and its reverse mapping separately. On a
// missing mapping, look for one unambiguous account, never a tier record alone.
async fn legacy_api_key(
    conn: &mut redis::aio::MultiplexedConnection,
    customer_id: &str,
) -> Result<Option<String>, HeraldError> {
    #[derive(serde::Deserialize)]
    struct Owner {
        customer_id: String,
    }

    let mut cursor = 0_u64;
    let mut found = None;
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
                if owner.customer_id != customer_id {
                    continue;
                }
                // SCAN may return the same key more than once.
                if found.as_deref().is_some_and(|other| other != api_key) {
                    return Err(HeraldError::Internal("ambiguous account mapping".into()));
                }
                found = Some(api_key.to_owned());
            }
        }
        if next == 0 {
            return Ok(found);
        }
        cursor = next;
    }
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
        None => legacy_api_key(conn, customer_id)
            .await?
            .ok_or_else(unknown)?,
    };
    let account_key = format!("apikey:{api_key}");
    let stored: Option<String> = conn.get(&account_key).await?;
    let mut account: serde_json::Value = serde_json::from_str(&stored.ok_or_else(unknown)?)
        .map_err(|_| HeraldError::Internal("invalid account record".into()))?;
    if account["customer_id"].as_str() != Some(customer_id) {
        return Err(unknown());
    }
    // Never overwrite a mapping created while the scan was running.
    if missing_mapping && !conn.set_nx::<_, _, bool>(&reverse_key, &api_key).await? {
        return Err(HeraldError::Internal("account mapping changed".into()));
    }

    // Preserve created_at and any other account fields. MSET publishes both
    // views of the tier in one write, after validating the reverse mapping.
    let tier = tier_name(new_tier);
    account["tier"] = tier.into();
    let _: () = conn
        .mset(&[
            (account_key, account.to_string()),
            (format!("tier:{customer_id}"), tier.to_string()),
        ])
        .await?;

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
