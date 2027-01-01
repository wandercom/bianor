//! Stripe billing integration for Herald tiers.
//!
//! Stripe handles: receipts, failed payment emails, dunning, retries.
//! Herald handles: tier upgrade once a checkout session is paid,
//! tier downgrade on customer.subscription.deleted.
//! Relay operators can also run `herald-server set-tier CUSTOMER_ID TIER`.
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
use crate::config::{Config, Tier};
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
// Tier Upgrade (Redis — used by both Stripe webhook and API)
// =============================================================================

/// The records that hold a customer's tier, as they should be for `new_tier`:
/// tier:{customer_id}, and the account JSON in apikey:{api_key} if there is one.
async fn tier_records(
    conn: &mut redis::aio::ConnectionManager,
    customer_id: &str,
    new_tier: Tier,
) -> Result<Vec<(String, String)>, HeraldError> {
    let tier_str = match new_tier {
        Tier::Free => "free",
        Tier::Standard => "standard",
        Tier::Pro => "pro",
        Tier::Enterprise => "enterprise",
    };

    let mut records = vec![(format!("tier:{customer_id}"), tier_str.to_string())];

    // Also update account JSON if api key exists
    let api_key: Option<String> = redis::cmd("GET")
        .arg(format!("customer_apikey:{customer_id}"))
        .query_async(conn)
        .await?;

    if let Some(key) = api_key {
        let account_key = format!("apikey:{key}");
        let stored: Option<String> = conn.get(&account_key).await?;
        // Keep created_at and every other field of the account.
        let mut account = match stored {
            Some(json) => serde_json::from_str(&json)
                .map_err(|_| HeraldError::Internal("invalid account record".into()))?,
            None => json!({}),
        };
        account["customer_id"] = customer_id.into();
        account["tier"] = tier_str.into();
        records.push((account_key, account.to_string()));
    }

    Ok(records)
}

/// The relay operator's own change. Both records change in one write.
pub async fn upgrade_tier(
    conn: &mut redis::aio::ConnectionManager,
    customer_id: &str,
    new_tier: Tier,
) -> Result<(), HeraldError> {
    let records = tier_records(conn, customer_id, new_tier).await?;
    let _: () = conn.mset(&records).await?;
    tracing::info!(customer_id, "tier updated");
    Ok(())
}

/// Decides on one billing event. Events may arrive in any order, in copies and
/// at the same time. Answers 1 when the tier changed.
///
/// Redis runs a script alone but doesn't undo it when a command in it fails. So
/// everything is read and decided first, every write can be repeated with the
/// same outcome, and the receipt comes last. Without a receipt the event isn't
/// answered as handled, and its next delivery finishes the work.
///
/// An account with no billing record became paid before there were such records.
/// The end of a subscription lowers its tier.
///
/// KEYS: receipt, ended subscription, customer's billing record, tier records.
/// ARGV: seconds to keep, subscription, created, paid or ended, tier values.
const APPLY_EVENT: &str = r#"
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
local current = redis.call('HGET', KEYS[3], 'subscription')
local paid = ARGV[4] == 'paid'
local applies
if paid then
  local age = tonumber(ARGV[3]) - tonumber(redis.call('HGET', KEYS[3], 'created') or 0)
  applies = redis.call('EXISTS', KEYS[2]) == 0
    and (age > 0 or age == 0 and ARGV[2] >= (current or ''))
else
  applies = not current or current == ARGV[2]
  redis.call('SET', KEYS[2], 1, 'EX', ARGV[1])
end
if applies then
  if paid then redis.call('HSET', KEYS[3], 'subscription', ARGV[2], 'created', ARGV[3]) end
  local records = {}
  for i = 4, #KEYS do
    records[#records + 1] = KEYS[i]
    records[#records + 1] = ARGV[i + 1]
  end
  redis.call('MSET', unpack(records))
end
redis.call('SET', KEYS[1], 1, 'EX', ARGV[1])
return applies and 1 or 0
"#;

/// Apply a signed billing event: `Some(tier)` for a settled payment, `None` for
/// the end of a subscription.
async fn apply_event(
    conn: &mut redis::aio::ConnectionManager,
    event: &serde_json::Value,
    customer_id: &str,
    subscription: &str,
    paid_tier: Option<Tier>,
) -> Result<(), HeraldError> {
    let id = event["id"]
        .as_str()
        .ok_or_else(|| HeraldError::BadRequest("missing event id".into()))?;
    let created = event["created"]
        .as_i64()
        .ok_or_else(|| HeraldError::BadRequest("missing event time".into()))?;
    let kind = if paid_tier.is_some() { "paid" } else { "ended" };
    let records = tier_records(conn, customer_id, paid_tier.unwrap_or(Tier::Free)).await?;

    let mut script = redis::cmd("EVAL");
    script
        .arg(APPLY_EVENT)
        .arg(3 + records.len())
        .arg(format!("stripe_event:{id}"))
        .arg(format!("stripe_ended:{subscription}"))
        .arg(format!("stripe_customer:{customer_id}"));
    for (key, _) in &records {
        script.arg(key);
    }
    script.arg(HANDLED_EVENT_SECS).arg(subscription).arg(created).arg(kind);
    for (_, value) in &records {
        script.arg(value);
    }
    let changed: bool = script.query_async(conn).await?;
    tracing::info!(customer_id, kind, changed, "billing event handled");
    Ok(())
}

/// Parse the tier names shared by checkout metadata and the local command.
pub fn parse_tier(s: &str) -> Result<Tier, HeraldError> {
    match s {
        "free" => Ok(Tier::Free),
        "standard" => Ok(Tier::Standard),
        "pro" => Ok(Tier::Pro),
        "enterprise" => Ok(Tier::Enterprise),
        _ => Err(HeraldError::BadRequest(format!("invalid tier: {s}"))),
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

    let stripe_key = state.config.stripe_api_key.as_ref().ok_or_else(|| {
        HeraldError::Internal("billing not configured".into())
    })?;

    let current_tier = match account.tier {
        Tier::Free => "free",
        Tier::Standard => "standard",
        Tier::Pro => "pro",
        Tier::Enterprise => "enterprise",
    };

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
                    &state.config.stripe_api_url,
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
        HeraldError::BadRequest("tier changes require a signed payment or a local relay command".into()),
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
    let webhook_secret = state.config.stripe_webhook_secret.as_ref().ok_or_else(|| {
        HeraldError::Internal("stripe webhook secret not configured".into())
    })?;

    // Verify Stripe signature
    let sig_header = headers
        .get("stripe-signature")
        .and_then(|v| v.to_str().ok())
        .ok_or_else(|| HeraldError::Unauthorized("missing stripe-signature".into()))?;

    verify_stripe_signature(&body, sig_header, webhook_secret, chrono::Utc::now().timestamp())?;

    // Parse event
    let event: serde_json::Value = serde_json::from_slice(&body)
        .map_err(|e| HeraldError::BadRequest(format!("invalid event JSON: {e}")))?;

    let event_type = event["type"].as_str().unwrap_or("");
    let mut conn = state.redis.clone();

    match event_type {
        // A delayed payment method completes the session unpaid, and a second
        // event follows once the money has arrived.
        "checkout.session.completed" | "checkout.session.async_payment_succeeded" => {
            let session = &event["data"]["object"];
            if session["payment_status"].as_str() != Some("paid") {
                tracing::info!("checkout not paid yet, tier unchanged");
                return Ok(StatusCode::OK);
            }
            let customer_id = session["client_reference_id"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing client_reference_id".into()))?;
            let tier = session["metadata"]["herald_tier"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing herald_tier metadata".into()))?;

            let subscription = session["subscription"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing subscription".into()))?;

            let new_tier = parse_tier(tier)?;
            apply_event(&mut conn, &event, customer_id, subscription, Some(new_tier)).await?;
        }
        "customer.subscription.deleted" => {
            // Subscription cancelled (failed payments, manual cancel, etc.)
            // Downgrade to Free
            let subscription = &event["data"]["object"];
            let id = subscription["id"]
                .as_str()
                .ok_or_else(|| HeraldError::BadRequest("missing subscription id".into()))?;
            let customer_id = match subscription["metadata"]["herald_customer_id"].as_str() {
                Some(customer_id) => Some(customer_id.to_string()),
                None => subscriber(&state.config, id).await?,
            };
            if let Some(customer_id) = customer_id {
                apply_event(&mut conn, &event, &customer_id, id, None).await?;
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

/// Create a Stripe Checkout session for upgrading to a paid tier.
async fn create_checkout_session(
    api_url: &str,
    api_key: &str,
    base_url: &str,
    customer_id: &str,
    tier: &str,
    price_id: &str,
) -> Result<String, HeraldError> {
    let client = reqwest::Client::new();

    let params = [
        ("mode", "subscription"),
        ("client_reference_id", customer_id),
        ("line_items[0][price]", price_id),
        ("line_items[0][quantity]", "1"),
        ("metadata[herald_tier]", tier),
        ("metadata[herald_customer_id]", customer_id),
        // Stripe keeps session and subscription metadata apart. The cancellation
        // event carries only the subscription's.
        ("subscription_data[metadata][herald_customer_id]", customer_id),
        ("success_url", &format!("{base_url}/docs?upgraded={tier}")),
        ("cancel_url", &format!("{base_url}/docs")),
    ];

    let resp = client
        .post(format!("{api_url}/v1/checkout/sessions"))
        .basic_auth(api_key, None::<&str>)
        .form(&params)
        .send()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe request failed: {e}")))?;

    let body: serde_json::Value = resp
        .json()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe response parse failed: {e}")))?;

    body["url"]
        .as_str()
        .map(|s| s.to_string())
        .ok_or_else(|| {
            let err = body["error"]["message"].as_str().unwrap_or("unknown error");
            HeraldError::Internal(format!("stripe checkout failed: {err}"))
        })
}

/// The customer whose checkout began a subscription, for subscriptions that are
/// older than `subscription_data[metadata]` above. None when it isn't Herald's.
async fn subscriber(config: &Config, subscription: &str) -> Result<Option<String>, HeraldError> {
    let api_key = config
        .stripe_api_key
        .as_deref()
        .ok_or_else(|| HeraldError::Internal("billing not configured".into()))?;
    // An error here answers 500, and Stripe delivers the event again.
    let sessions: serde_json::Value = reqwest::Client::new()
        .get(format!("{}/v1/checkout/sessions", config.stripe_api_url))
        .basic_auth(api_key, None::<&str>)
        .query(&[("subscription", subscription)])
        .send()
        .await
        .and_then(|response| response.error_for_status())
        .map_err(|e| HeraldError::Internal(format!("stripe request failed: {e}")))?
        .json()
        .await
        .map_err(|e| HeraldError::Internal(format!("stripe response parse failed: {e}")))?;
    Ok(sessions["data"][0]["client_reference_id"].as_str().map(Into::into))
}

/// How long a handled event is remembered: 30 days, as long as Stripe keeps one.
const HANDLED_EVENT_SECS: u64 = 30 * 24 * 60 * 60;

/// Stripe signs every delivery, retries included, with the time it was sent.
/// This is the tolerance of Stripe's own libraries.
const SIGNATURE_TOLERANCE_SECS: u64 = 300;

/// Verify Stripe webhook signature (v1 scheme).
fn verify_stripe_signature(
    payload: &[u8],
    sig_header: &str,
    secret: &str,
    now: i64,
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

    let ts = timestamp.ok_or_else(|| {
        HeraldError::Unauthorized("missing timestamp in stripe signature".into())
    })?;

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
    if !signatures.iter().any(|s| *s == expected) {
        return Err(HeraldError::Unauthorized("stripe signature mismatch".into()));
    }
    match ts.parse::<i64>() {
        Ok(sent) if now.abs_diff(sent) <= SIGNATURE_TOLERANCE_SECS => Ok(()),
        _ => Err(HeraldError::Unauthorized("stripe signature too old".into())),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn tier_endpoint_always_refuses() {
        let response = set_tier().await.into_response();
        assert_eq!(response.status(), StatusCode::FORBIDDEN);
        let body = axum::body::to_bytes(response.into_body(), 4096).await.unwrap();
        let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
        assert!(body.to_string().contains("signed payment"), "{body}");
    }

    #[test]
    fn a_signature_is_good_only_near_its_own_time() {
        let sign = |ts: &str| {
            let mut mac = Hmac::<Sha256>::new_from_slice(b"fixture").unwrap();
            mac.update(format!("{ts}.{{}}").as_bytes());
            format!("t={ts},v1={}", hex::encode(mac.finalize().into_bytes()))
        };
        let check = |header: &str, now| verify_stripe_signature(b"{}", header, "fixture", now);
        for now in [700, 1000, 1300] {
            assert!(check(&sign("1000"), now).is_ok(), "{now}");
        }
        for now in [699, 1301] {
            assert!(check(&sign("1000"), now).is_err(), "{now}");
        }
        assert!(check(&sign("soon"), 1000).is_err());
        assert!(check(&sign("1000").replace("t=1000", "t=1001"), 1000).is_err());
    }
}
